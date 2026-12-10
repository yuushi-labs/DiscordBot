"""Bot スナップショット（辞書）からロール・チャンネル設定を検証する純粋関数。

`services/` は `discord` を import しないため、`main.py` の `bot_bridge` が渡す
辞書（`roles` に `permissions` / `managed` / `is_default` / `position` を含む）を
受け取って判定する。Web と Bot で同じルール（dangerous permission の並び）を共有する。

壊れた・項目の欠けたスナップショットでは設定を許可しない（fail-closed）。
判定できないことを「危険ではない」と読み替えないため、必須項目が無い場合は
`RoleValidationError` にして保存を止める。
"""

from __future__ import annotations

from typing import Any

from services import tuning

ADMINISTRATOR = 1 << 3
MANAGE_GUILD = 1 << 5
MANAGE_ROLES = 1 << 28

# Discord の権限ビット（スナップショットの `permissions` 整数を解釈するため）。
# `tuning.DANGEROUS_ROLE_PERMISSIONS` の全項目がここに無いと検出できないので、
# 追加時は両方をそろえる（テストで一致を確認している）。
PERMISSION_BITS: dict[str, int] = {
    "administrator": ADMINISTRATOR,
    "manage_guild": MANAGE_GUILD,
    "manage_roles": MANAGE_ROLES,
    "manage_channels": 1 << 4,
    "manage_webhooks": 1 << 29,
    "manage_messages": 1 << 13,
    "manage_nicknames": 1 << 27,
    "manage_threads": 1 << 34,
    "manage_expressions": 1 << 30,
    "manage_events": 1 << 33,
    "view_audit_log": 1 << 7,
    "create_instant_invite": 1 << 0,
    "ban_members": 1 << 2,
    "kick_members": 1 << 1,
    "moderate_members": 1 << 40,
    "mute_members": 1 << 22,
    "deafen_members": 1 << 23,
    "move_members": 1 << 24,
    "mention_everyone": 1 << 17,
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


def _strict_int(value: Any) -> int | None:
    """スナップショットの数値を厳密に読む（欠落・bool・文字列は `None`）。

    Bot 側（`main.py`）は常に整数を渡す。文字列を許すと、壊れた・細工された
    スナップショットで権限や位置を検証できてしまうため受け付けない。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _role_problem(
    role: dict[str, Any],
    *,
    allow_dangerous: bool,
    check_bot_hierarchy: bool,
    bot_top: int | None,
) -> str | None:
    """1 つのロールを検証する（判定に必要な項目が欠けていれば拒否する）。"""
    name = role.get("name") or role.get("id")
    is_default = role.get("is_default")
    managed = role.get("managed")
    if not isinstance(is_default, bool) or not isinstance(managed, bool) or "permissions" not in role:
        # 壊れたスナップショットで「危険ではない」と誤判定しない（fail-closed）。
        return f"`{name}` の権限情報を確認できないため設定できません（Bot を再起動してください）。"
    if is_default:
        return f"`@everyone` は設定できません（{name}）。"
    if managed:
        return f"`{name}` は外部連携のロールのため設定できません。"
    permissions = _strict_int(role.get("permissions"))
    if permissions is None or permissions < 0:
        return f"`{name}` の権限情報を確認できないため設定できません（Bot を再起動してください）。"
    dangerous = permission_names(permissions)
    if dangerous and not allow_dangerous:
        return f"`{name}` は危険な権限（{', '.join(dangerous)}）を持つため設定できません。"
    if check_bot_hierarchy:
        position = _strict_int(role.get("position"))
        if position is None:
            return f"`{name}` の位置を確認できないため付与できません（Bot を再起動してください）。"
        if bot_top is None:
            return "Bot の最上位ロールを確認できないため設定できません（Bot を再起動してください）。"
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


ROLE_GROUP_LABELS: dict[str, str] = {
    "admin_role_ids": "管理者/Mod ロール",
    "exempt_role_ids": "除外ロール",
    "quarantine_role_id": "隔離ロール",
    "auto_role_ids": "自動付与ロール",
    "panel_role_ids": "ロールパネルのロール",
}

# 保存時に重なりを禁止する組み合わせ。
# - 予約ロール（管理者/Mod・除外・隔離）と配布ロール（自動付与・パネル）
# - 隔離ロールと管理者/Mod・除外（隔離された本人が特権・免除を持つ）
# 管理者/Mod と除外の重なり、自動付与とパネルの重なり（入室時に付与し、
# パネルで外せる普通のロール）は正当な使い方なので許可する。
_RESERVED_GROUPS: tuple[str, ...] = ("admin_role_ids", "exempt_role_ids", "quarantine_role_id")
_DISTRIBUTED_GROUPS: tuple[str, ...] = ("auto_role_ids", "panel_role_ids")


def _group_ids(groups: dict[str, list[int]], key: str) -> set[int]:
    values: set[int] = set()
    for role_id in groups.get(key) or []:
        try:
            values.add(int(role_id))
        except (TypeError, ValueError):
            continue
    return values


def _conflicting_roles(groups: dict[str, list[int]]) -> list[tuple[int, str, str]]:
    """重なっている `(role_id, 左の項目, 右の項目)` を決まった順で返す。"""
    ids = {key: _group_ids(groups, key) for key in (*_RESERVED_GROUPS, *_DISTRIBUTED_GROUPS)}
    found: list[tuple[int, str, str]] = []
    for left in _RESERVED_GROUPS:
        for right in _DISTRIBUTED_GROUPS:
            found.extend((role_id, left, right) for role_id in sorted(ids[left] & ids[right]))
    quarantine = ids["quarantine_role_id"]
    for right in ("admin_role_ids", "exempt_role_ids"):
        found.extend((role_id, "quarantine_role_id", right) for role_id in sorted(quarantine & ids[right]))
    return found


def overlap_problem(groups: dict[str, list[int]], *, changed: set[str] | None = None) -> str | None:
    """同じロールが「予約ロール」と「配布ロール」の両方にないか（あれば理由を返す）。

    パネルロールを管理者ロールに指定すると利用者全員が Bot 内モデレーターになり、
    隔離ロールが管理者/除外と同一だと隔離された本人がモデレーター／免除者になる。
    `changed` を渡すと、その項目が関わる重なりだけを問題にする（未変更の旧データで
    無関係な設定の保存を止めないため）。
    """
    for role_id, left, right in _conflicting_roles(groups):
        if changed is not None and left not in changed and right not in changed:
            continue
        return (
            f"同じロール（ID `{role_id}`）を「{ROLE_GROUP_LABELS[left]}」と「{ROLE_GROUP_LABELS[right]}」の"
            "両方に指定できません。片方の設定から外してください。"
        )
    return None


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
        # 参照用ロール（Bot が付与しない）は危険権限を許す。
        # 管理者ロールに administrator 付きロールを指定できないと、正当な管理者を
        # 免除・モデレーター扱いにできなくなる（setup と Web のポリシーをそろえる）。
        for role_id in fields.get(key) or []:
            check(role_id, allow_dangerous=True, check_bot_hierarchy=False)
    for key in ("auto_role_ids", "quarantine_role_id"):
        value = fields.get(key)
        ids = value if isinstance(value, list) else ([value] if value else [])
        for role_id in ids:
            check(role_id, allow_dangerous=False, check_bot_hierarchy=True)
    if {"admin_role_ids", "exempt_role_ids", "quarantine_role_id"} & set(fields) and current is not None:
        groups = {
            "admin_role_ids": list(fields.get("admin_role_ids", current.admin_role_ids)),
            "exempt_role_ids": list(fields.get("exempt_role_ids", current.exempt_role_ids)),
            "quarantine_role_id": (
                [fields["quarantine_role_id"]]
                if fields.get("quarantine_role_id")
                else (
                    []
                    if "quarantine_role_id" in fields
                    else ([current.quarantine_role_id] if current.quarantine_role_id else [])
                )
            ),
        }
        if problem := overlap_problem(groups, changed=set(fields)):
            raise RoleValidationError(problem)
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
