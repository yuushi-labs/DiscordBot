"""Bot スナップショット（辞書）からロール・チャンネル設定を検証する純粋関数。

`services/` は `discord` を import しないため、`main.py` の `bot_bridge` が渡す
辞書（`roles` に `permissions` / `managed` / `is_default` / `position` を含む）を
受け取って判定する。Web と Bot で同じルール（dangerous permission の並び）を共有する。
"""

from __future__ import annotations

from typing import Any

from services import tuning

ADMINISTRATOR = 1 << 3
MANAGE_GUILD = 1 << 5
MANAGE_ROLES = 1 << 28

# Discord の権限ビット（スナップショットの `permissions` 整数を解釈するため）。
PERMISSION_BITS: dict[str, int] = {
    "administrator": ADMINISTRATOR,
    "manage_guild": MANAGE_GUILD,
    "manage_roles": MANAGE_ROLES,
    "manage_channels": 1 << 4,
    "manage_webhooks": 1 << 29,
    "ban_members": 1 << 2,
    "kick_members": 1 << 1,
    "moderate_members": 1 << 40,
    "mention_everyone": 1 << 17,
    "manage_threads": 1 << 34,
}

# 投稿先として扱うチャンネル種別（アナウンスチャンネルは `news`）。
TEXT_CHANNEL_TYPES = frozenset({"text", "news"})


class RoleValidationError(ValueError):
    """設定できないロール・チャンネル（呼び出し側で 400 にする）。"""


def permission_names(permissions: int) -> list[str]:
    return [name for name in tuning.DANGEROUS_ROLE_PERMISSIONS if permissions & PERMISSION_BITS[name]]


def guild_permissions(guild: dict[str, Any] | None) -> int:
    if not guild:
        return 0
    try:
        return int(guild.get("permissions") or 0)
    except (TypeError, ValueError):
        return 0


def can_change_role_settings(guild: dict[str, Any] | None, *, dev: bool) -> bool:
    """ロール系設定を変えてよいか（ADMINISTRATOR または MANAGE_GUILD + MANAGE_ROLES）。"""
    if dev:
        return True
    permissions = guild_permissions(guild)
    if permissions & ADMINISTRATOR:
        return True
    return bool(permissions & MANAGE_GUILD) and bool(permissions & MANAGE_ROLES)


def can_assign_role_hierarchy(guild: dict[str, Any] | None, *, dev: bool) -> bool:
    """自動付与・隔離ロールのように「Bot が実際に付ける」設定を変えてよいか。

    OAuth のギルド一覧には実行者のロール一覧が無いため、実行者が対象より上位かを
    Web からは検証できない。そのため、この種の設定は管理者（ADMINISTRATOR）だけに許す。
    """
    if dev:
        return True
    return bool(guild_permissions(guild) & ADMINISTRATOR)


def _role_problem(
    role: dict[str, Any],
    *,
    allow_dangerous: bool,
    check_bot_hierarchy: bool,
    bot_top: int | None,
) -> str | None:
    name = role.get("name") or role.get("id")
    if role.get("is_default"):
        return f"`@everyone` は設定できません（{name}）。"
    if role.get("managed"):
        return f"`{name}` は外部連携のロールのため設定できません。"
    try:
        permissions = int(role.get("permissions") or 0)
    except (TypeError, ValueError):
        permissions = 0
    dangerous = permission_names(permissions)
    if dangerous and not allow_dangerous:
        return f"`{name}` は危険な権限（{', '.join(dangerous)}）を持つため設定できません。"
    if check_bot_hierarchy and bot_top is not None:
        try:
            position = int(role.get("position") or 0)
        except (TypeError, ValueError):
            position = 0
        if position >= bot_top:
            return f"`{name}` は Bot の最上位ロール以上にあるため付与できません。"
    return None


def snapshot_roles(snapshot: dict[str, Any] | None) -> tuple[dict[int, dict[str, Any]] | None, int | None]:
    """スナップショットからロール表と Bot の最上位ロール位置を返す。"""
    if snapshot is None:
        return None, None
    roles: dict[int, dict[str, Any]] = {}
    for role in snapshot.get("roles") or []:
        try:
            roles[int(role.get("id"))] = role
        except (TypeError, ValueError):
            continue
    try:
        top = int(snapshot.get("bot_top_role_position"))
    except (TypeError, ValueError):
        top = None
    return roles, top


def textable_channels(snapshot: dict[str, Any]) -> set[int]:
    return {
        int(item.get("id")) for item in snapshot.get("channels") or [] if str(item.get("type")) in TEXT_CHANNEL_TYPES
    }


def _unchanged(fields: dict[str, Any], current: Any, keys: frozenset[str]) -> dict[str, Any]:
    if current is None:
        return fields
    return {key: value for key, value in fields.items() if key in keys and getattr(current, key, None) != value}


def validate_role_and_channel_fields(
    snapshot: dict[str, Any] | None,
    fields: dict[str, Any],
    *,
    current: Any = None,
) -> None:
    """保存前のロール・チャンネル設定を Bot のスナップショットと照合する。

    - 存在しない ID、`@everyone`、外部連携（`managed`）ロールを拒否
    - 自動付与・隔離ロールは「危険な権限を持たない」「Bot より下」のロールだけ許可
    - 管理者/除外ロールは @everyone・administrator を拒否
    - ログチャンネルは実在するテキスト/アナウンスチャンネルだけ許可
    - 変わっていない値は検証しない（フォームが常に送る項目で保存を止めない）
    """
    keys = frozenset({"admin_role_ids", "exempt_role_ids", "quarantine_role_id", "auto_role_ids", "log_channel_id"})
    fields = _unchanged(fields, current, keys)
    if not fields:
        return
    roles, bot_top = snapshot_roles(snapshot)
    if snapshot is None or roles is None:
        raise RoleValidationError("Bot がこのサーバーに参加していないため、ロール・チャンネルの設定を検証できません。")

    def check(role_id: int, *, allow_dangerous: bool, check_bot_hierarchy: bool) -> None:
        role = roles.get(int(role_id))
        if role is None:
            raise RoleValidationError(f"ロール `{role_id}` はこのサーバーに存在しません。")
        if problem := _role_problem(
            role, allow_dangerous=allow_dangerous, check_bot_hierarchy=check_bot_hierarchy, bot_top=bot_top
        ):
            raise RoleValidationError(problem)

    for key in ("admin_role_ids", "exempt_role_ids"):
        for role_id in fields.get(key) or []:
            check(role_id, allow_dangerous=False, check_bot_hierarchy=False)
    for key in ("auto_role_ids", "quarantine_role_id"):
        value = fields.get(key)
        ids = value if isinstance(value, list) else ([value] if value else [])
        for role_id in ids:
            check(role_id, allow_dangerous=False, check_bot_hierarchy=True)
    if (
        "log_channel_id" in fields
        and fields["log_channel_id"] is not None
        and int(fields["log_channel_id"]) not in textable_channels(snapshot)
    ):
        raise RoleValidationError("ログチャンネルはこのサーバーのテキストチャンネルから選んでください。")


def validate_welcome_fields(snapshot: dict[str, Any] | None, fields: dict[str, Any], *, current: Any = None) -> None:
    """welcome 設定のチャンネル・自動ロールをスナップショットと照合する。"""
    keys = frozenset({"channel_id", "auto_role_ids"})
    fields = _unchanged(fields, current, keys)
    if not fields:
        return
    roles, bot_top = snapshot_roles(snapshot)
    if snapshot is None or roles is None:
        raise RoleValidationError("Bot がこのサーバーに参加していないため、チャンネル・ロールの設定を検証できません。")
    if (
        "channel_id" in fields
        and fields["channel_id"] is not None
        and int(fields["channel_id"]) not in textable_channels(snapshot)
    ):
        raise RoleValidationError("通知チャンネルはこのサーバーのテキストチャンネルから選んでください。")
    for role_id in fields.get("auto_role_ids") or []:
        role = roles.get(int(role_id))
        if role is None:
            raise RoleValidationError(f"ロール `{role_id}` はこのサーバーに存在しません。")
        if problem := _role_problem(role, allow_dangerous=False, check_bot_hierarchy=True, bot_top=bot_top):
            raise RoleValidationError(problem)
