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
MANAGE_CHANNELS = 1 << 4
MANAGE_GUILD = 1 << 5
MANAGE_ROLES = 1 << 28
MANAGE_MESSAGES = 1 << 13
# チャンネル権限の上書きで「非公開チャンネルの閲覧」を判定するためのビット。
# 危険権限リスト（`tuning.DANGEROUS_ROLE_PERMISSIONS`）とは別扱いにする。
VIEW_CHANNEL = 1 << 10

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


def merge_channel_allow(category: tuple[int, int] | None, channel: tuple[int, int]) -> int:
    """カテゴリとチャンネル個別の上書き `(allow, deny)` を合成し、実際に許可されるビットを返す。

    Discord はチャンネル個別の上書きをカテゴリより優先する。そのため、チャンネルが許可した
    ビットは常に残し、カテゴリの許可はチャンネルが拒否していない分だけ残す。
    """
    category_allow, category_deny = category or (0, 0)
    channel_allow, channel_deny = channel
    return channel_allow | (category_allow & ~channel_deny)


def channel_access_problem(
    role_name: str,
    entries: dict[int, tuple[int, bool]],
    *,
    channel_names: dict[int, str] | None = None,
    limit: int = 3,
    allow_private_channels: bool = False,
) -> str | None:
    """チャンネル権限の上書きで「危険な権限」「非公開チャンネルの閲覧」が付いていないか。

    `entries` は「チャンネル ID -> (実際に許可されるビット, そのチャンネルが @everyone に
    非公開か)」。ロール全体の権限（`permissions`）では判定できない、チャンネル単位の
    権限昇格（非公開チャンネルの閲覧・チャンネル内のメッセージ管理など）を検出する。
    判定に使う値が欠けている・型が違う場合は、呼び出し側で fail-closed に扱う。

    `allow_private_channels=True` は、**認証済みロール**のように「非公開チャンネルを
    見せるのが目的」のロールだけが使う（未認証の隔離 → 認証で本参加、の構成）。
    危険な権限の上書きは、この指定でも拒否する。
    """
    names = channel_names or {}

    def _label(channel_id: int) -> str:
        return f"#{names[channel_id]}" if channel_id in names else f"`{channel_id}`"

    def _join(items: list[str]) -> str:
        shown = "、".join(items[:limit])
        if len(items) > limit:
            shown += f" 他{len(items) - limit}件"
        return shown

    dangerous: list[str] = []
    private: list[str] = []
    for channel_id in sorted(entries):
        allow, is_private = entries[channel_id]
        if allowed := permission_names(allow):
            dangerous.append(f"{_label(channel_id)}: {', '.join(allowed)}")
            continue
        if is_private and allow & VIEW_CHANNEL:
            private.append(_label(channel_id))
    if dangerous:
        return (
            f"`{role_name}` はチャンネル権限の上書きで危険な権限（{_join(dangerous)}）を持つため設定できません。"
            "Discord のチャンネル設定で、このロールの上書きを外してください。"
        )
    if private and not allow_private_channels:
        return (
            f"`{role_name}` は非公開チャンネル（{_join(private)}）を閲覧できる上書きが付いているため設定できません。"
            "Discord のチャンネル設定で、このロールの上書きを外してください。"
        )
    return None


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


def can_manage_tickets(guild: dict[str, Any] | None, *, dev: bool) -> bool:
    """チケットパネルを設置・編集してよいか（Bot の `_can_manage_tickets()` と同じ基準）。

    Bot 側は `administrator` または `manage_channels` を持つ人にパネルの設置・編集を
    許している（サポートロールは付与ではなくチャンネル権限の参照ロール）。
    """
    return can_manage_channels(guild, dev=dev)


def can_manage_channels(guild: dict[str, Any] | None, *, dev: bool) -> bool:
    """チャンネルを作る・並べる機能の設定を変えてよいか（ADMINISTRATOR または MANAGE_CHANNELS）。

    自動ボイスチャンネル（`/tempvoice setup` は `manage_channels` を要求する）と
    チケットパネルで共通の基準。
    """
    if dev:
        return True
    permissions = guild_permissions(guild)
    return bool(permissions & ADMINISTRATOR) or bool(permissions & MANAGE_CHANNELS)


def can_manage_guild(guild: dict[str, Any] | None, *, dev: bool) -> bool:
    """サーバー全体の設定（お知らせ・抽選など）を変えてよいか（ADMINISTRATOR または MANAGE_GUILD）。

    ダッシュボードは元々 `ADMINISTRATOR` / `MANAGE_GUILD` を持つギルドしか開けないが、
    画面を開いたあとに権限を外された場合も含めて、保存のたびにこの基準で確かめる。
    """
    if dev:
        return True
    permissions = guild_permissions(guild)
    return bool(permissions & ADMINISTRATOR) or bool(permissions & MANAGE_GUILD)


def can_use_permission(guild: dict[str, Any] | None, permission: str, *, dev: bool) -> bool:
    """その操作に必要な Discord 権限を持っているか（管理者は全権限を持つものとして扱う）。

    自動処置のように Bot の権限で実行される操作を設定させるとき、実行者にも同じ権限を
    求めるために使う（`MANAGE_GUILD` だけの人が BAN の設定を作れないようにする）。
    """
    if dev:
        return True
    bit = PERMISSION_BITS.get(permission)
    if bit is None:
        return False
    permissions = guild_permissions(guild)
    return bool(permissions & ADMINISTRATOR) or bool(permissions & bit)


def can_manage_messages(guild: dict[str, Any] | None, *, dev: bool) -> bool:
    """タグの上書き・削除を「メッセージの管理」で許してよいか（Bot の `/tag` と同じ基準）。"""
    if dev:
        return True
    permissions = guild_permissions(guild)
    return bool(permissions & ADMINISTRATOR) or bool(permissions & MANAGE_MESSAGES)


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


def _lenient_int(value: Any) -> int | None:
    """スナップショットの ID を整数で読む（`int()` が通る値だけ、それ以外は `None`）。

    権限や位置の検証に使う `_strict_int()` と違い、ID は突き合わせと表示にしか使わないため、
    JSON 由来の数値文字列も受け付ける（数値にならない `None`・空文字・その他の不正値は `None`）。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _channel_entries(role: dict[str, Any]) -> dict[int, tuple[int, bool]] | None:
    """スナップショットの `channel_overwrites` を検証して `channel_access_problem` 用に直す。

    欠落・型不正は `None`（＝判定できない）として返し、呼び出し側で fail-closed にする。
    """
    raw = role.get("channel_overwrites")
    if not isinstance(raw, dict):
        return None
    entries: dict[int, tuple[int, bool]] = {}
    for raw_channel_id, value in raw.items():
        try:
            channel_id = int(raw_channel_id)
        except (TypeError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        allow = _strict_int(value.get("allow"))
        is_private = value.get("private")
        if allow is None or allow < 0 or not isinstance(is_private, bool):
            return None
        entries[channel_id] = (allow, is_private)
    return entries


def _role_problem(
    role: dict[str, Any],
    *,
    allow_dangerous: bool,
    check_bot_hierarchy: bool,
    bot_top: int | None,
    channel_names: dict[int, str] | None = None,
    allow_private_channels: bool = False,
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
    if not allow_dangerous:
        entries = _channel_entries(role)
        if entries is None:
            return f"`{name}` のチャンネル権限を確認できないため設定できません（Bot を再起動してください）。"
        if problem := channel_access_problem(
            str(name), entries, channel_names=channel_names, allow_private_channels=allow_private_channels
        ):
            return problem
    return None


def snapshot_roles(snapshot: dict[str, Any] | None) -> tuple[dict[int, dict[str, Any]] | None, int | None]:
    """スナップショットからロール表と Bot の最上位ロール位置を返す。"""
    if snapshot is None:
        return None, None
    roles: dict[int, dict[str, Any]] = {}
    for role in snapshot.get("roles") or []:
        role_id = _lenient_int(role.get("id"))
        if role_id is None:
            continue
        roles[role_id] = role
    top = _lenient_int(snapshot.get("bot_top_role_position"))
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
    "verify_role_ids": "認証パネルのロール",
    "verify_unverified_role_ids": "認証パネルで外す未認証ロール",
}

# 保存時に重なりを禁止する組み合わせ。
# - 予約ロール（管理者/Mod・除外・隔離）と配布ロール（自動付与・パネル・認証）
# - 隔離ロールと管理者/Mod・除外（隔離された本人が特権・免除を持つ）
# 管理者/Mod と除外の重なり、自動付与とパネル（・認証）の重なり（入室時に付与し、
# パネルで外せる普通のロール）は正当な使い方なので許可する。
_RESERVED_GROUPS: tuple[str, ...] = (
    "admin_role_ids",
    "exempt_role_ids",
    "quarantine_role_id",
    # 認証時に外すロール（隔離ロールと重なると認証で隔離が解除されるため予約扱い）。
    "verify_unverified_role_ids",
)
_DISTRIBUTED_GROUPS: tuple[str, ...] = ("auto_role_ids", "panel_role_ids", "verify_role_ids")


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
    # 予約ロールどうしの危険な重なり（隔離中の人が特権・免除・認証での解除を持たない）。
    reserved_pairs: tuple[tuple[str, str], ...] = (
        ("quarantine_role_id", "admin_role_ids"),
        ("quarantine_role_id", "exempt_role_ids"),
        ("quarantine_role_id", "verify_unverified_role_ids"),
        ("verify_unverified_role_ids", "admin_role_ids"),
        ("verify_unverified_role_ids", "exempt_role_ids"),
    )
    for left_key, right_key in reserved_pairs:
        found.extend((role_id, left_key, right_key) for role_id in sorted(ids[left_key] & ids[right_key]))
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


def overlap_problems(groups: dict[str, list[int]], *, changed: set[str] | None = None) -> dict[str, str]:
    """重なりの理由を**項目ごと**に返す（部分適用で、直すべき項目に理由を寄せる）。

    `overlap_problem()` と同じ判定を、重なりに関わっている項目のキーへ配る。同じロールを
    隔離と管理者/除外の両方に指定したときは、**任意の隔離ロール側**に寄せる（管理者/除外の
    変更は保存できる）。隔離が変わっていなければ、変わっている側（管理者/除外）へ寄せる。
    """
    problems: dict[str, str] = {}
    for role_id, left, right in _conflicting_roles(groups):
        keys = [key for key in (left, right) if changed is None or key in changed]
        if not keys:
            continue
        target = "quarantine_role_id" if "quarantine_role_id" in keys else keys[0]
        problems.setdefault(
            target,
            f"同じロール（ID `{role_id}`）を「{ROLE_GROUP_LABELS[left]}」と「{ROLE_GROUP_LABELS[right]}」の"
            "両方に指定できません。片方の設定から外してください。",
        )
    return problems


def ids_equal(left: Any, right: Any) -> bool:
    """ID の並びを順序に依存せず比較する。

    複数選択（`<select multiple>`）は画面の並び順（ロール一覧の順）で送られるため、
    保存値と並び順が違うだけの送信を「変更」と読み替えない。ID の集合として同じなら
    同じ設定として扱う（追加・削除があれば `False`）。
    """
    if isinstance(left, (list, tuple, set)) or isinstance(right, (list, tuple, set)):

        def as_set(value: Any) -> set[str]:
            if value is None:
                return set()
            items = value if isinstance(value, (list, tuple, set)) else [value]
            return {str(item) for item in items}

        return as_set(left) == as_set(right)
    return left == right


def _unchanged(fields: dict[str, Any], current: Any, keys: frozenset[str]) -> dict[str, Any]:
    if current is None:
        return fields
    return {
        key: value for key, value in fields.items() if key in keys and not ids_equal(getattr(current, key, None), value)
    }


def flag_enabled(value: Any) -> bool:
    """フォーム（文字列）・JSON（真偽値）のどちらでも「ON」を判定する。

    認可（管理者限定か）と保存（実際に保存する値）で同じ判定を使わないと、
    `"TRUE"` のような値を認可側だけ ON・保存側 OFF と読めてしまうため公開している。
    """
    if isinstance(value, str):
        value = value.strip().lower()
    return value in (True, 1, "1", "true", "on", "yes")


def _id_present(value: Any) -> bool:
    """ID が設定されているか（空文字・0・None は未設定、不正値は安全側で「あり」）。"""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 0
    text = str(value).strip()
    if not text:
        return False
    if text.isdigit():
        return int(text) > 0
    return True


def dry_run_disable_needs_admin(current: Any, fields: dict[str, Any]) -> bool:
    """ドライランを ON→OFF（隔離の実発動）にする操作を管理者限定にすべきか。

    隔離ロールを設定したまま `dry_run` だけを解除する経路は、ロール自体が未変更のため
    これまでの「変更されたロールだけ検証する」判定を素通りしてしまう。隔離が実際に
    動き出すこの切替は、既存の隔離ロールがある場合に限り `ADMINISTRATOR` を要求する。
    """
    if "dry_run" not in fields or flag_enabled(fields.get("dry_run")):
        return False
    if current is None or not getattr(current, "dry_run", False):
        return False
    return _id_present(fields.get("quarantine_role_id", getattr(current, "quarantine_role_id", None)))


def _channel_names(snapshot: dict[str, Any] | None) -> dict[int, str]:
    names: dict[int, str] = {}
    for item in (snapshot or {}).get("channels") or []:
        if not isinstance(item, dict):
            continue
        channel_id = _lenient_int(item.get("id"))
        if channel_id is None:
            continue
        names[channel_id] = str(item.get("name") or item.get("id"))
    return names


def validate_dry_run_release(
    snapshot: dict[str, Any] | None,
    quarantine_role_id: int,
    *,
    admin_role_ids: list[int] | tuple[int, ...] = (),
    exempt_role_ids: list[int] | tuple[int, ...] = (),
) -> None:
    """ドライラン解除（隔離の実発動）直前に、設定済みの隔離ロールを再検証する。

    `quarantine_role_id` を変えないまま `dry_run` を OFF にすると、ロールが未変更のため
    これまでの「変わった値だけ検証する」判定を素通りする。危険な権限・チャンネル上書き・
    Bot 階層・管理者/除外ロールとの重なりを本番と同じ基準で確認する。

    Web の保存前検証と、`services/guild_settings.update_settings()` の書き込みトランザクション
    内（保存直前の最新状態）の両方から呼び、認可判定と保存の間に設定が変わっても抜けないようにする。
    """
    roles, bot_top = snapshot_roles(snapshot)
    if snapshot is None or roles is None:
        raise RoleValidationError(
            "Bot がこのサーバーに参加していないため、本番（隔離の実発動）へ切り替える前の隔離ロールを検証できません。"
        )
    try:
        role_id = int(quarantine_role_id)
    except (TypeError, ValueError):
        raise RoleValidationError("隔離ロールの ID を確認できないため、本番へ切り替えられません。") from None
    role = roles.get(role_id)
    if role is None:
        raise RoleValidationError(
            f"隔離ロール `{role_id}` はこのサーバーに存在しません。隔離ロールを選び直してから本番へ切り替えてください。"
        )
    if problem := _role_problem(
        role,
        allow_dangerous=False,
        check_bot_hierarchy=True,
        bot_top=bot_top,
        channel_names=_channel_names(snapshot),
    ):
        raise RoleValidationError(f"本番（お試し監視 OFF）に切り替える前に隔離ロールを確認してください。\n{problem}")
    groups = {
        "admin_role_ids": list(admin_role_ids),
        "exempt_role_ids": list(exempt_role_ids),
        "quarantine_role_id": [role_id],
    }
    if problem := overlap_problem(groups):
        raise RoleValidationError(
            f"本番（お試し監視 OFF）に切り替える前に隔離ロールの重なりを確認してください。\n{problem}"
        )


def reward_role_problem(
    snapshot: dict[str, Any] | None,
    role_id: int,
    *,
    reserved_role_ids: dict[int, str] | None = None,
) -> str | None:
    """レベル報酬ロールとして付与してよいか（付与のたびに呼ぶ再検証）。

    登録時だけでなく実際に付与するたびに、危険権限・チャンネル権限の上書き・
    Bot のロール階層・`managed` / `@everyone` を Bot のスナップショットから確認する。
    問題があれば理由を返し、呼び出し側は付与をスキップしてログ・監査記録を残す。
    判定に必要な項目が欠けたスナップショットは fail-closed（付与しない）。
    """
    roles, bot_top = snapshot_roles(snapshot)
    if snapshot is None or roles is None:
        return "Bot がこのサーバーに参加していないため、報酬ロールを検証できません。"
    try:
        target_id = int(role_id)
    except (TypeError, ValueError):
        return "報酬ロールの ID を確認できません。"
    role = roles.get(target_id)
    if role is None:
        return f"ロール `{target_id}` はこのサーバーに存在しません（削除された可能性があります）。"
    label = str(role.get("name") or target_id)
    reserved = (reserved_role_ids or {}).get(target_id)
    if reserved:
        return f"`{label}` は{reserved}に指定されているため、報酬ロールとして付与できません。"
    return _role_problem(
        role,
        allow_dangerous=False,
        check_bot_hierarchy=True,
        bot_top=bot_top,
        channel_names=_channel_names(snapshot),
    )


def _validate_dry_run_disable(
    snapshot: dict[str, Any] | None,
    fields: dict[str, Any],
    current: Any,
) -> None:
    """ドライラン解除時に、設定済みの隔離ロールをあらためて検証する（未変更でも通す）。"""
    quarantine_raw = fields.get("quarantine_role_id", current.quarantine_role_id)
    admin_ids = fields.get("admin_role_ids", current.admin_role_ids)
    exempt_ids = fields.get("exempt_role_ids", current.exempt_role_ids)
    validate_dry_run_release(
        snapshot,
        quarantine_raw,
        admin_role_ids=list(admin_ids or []),
        exempt_role_ids=list(exempt_ids or []),
    )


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
      （スナップショットが `private` を持つ場合、`@everyone` が閲覧できる公開チャンネルは拒否）
    - 変わっていない値は検証しない（フォームが常に送る項目で保存を止めない）
    - ただしドライランを OFF にするときは、未変更の隔離ロールも再検証する
    """
    keys = frozenset({"admin_role_ids", "exempt_role_ids", "quarantine_role_id", "auto_role_ids", "log_channel_id"})
    disable_dry_run = current is not None and dry_run_disable_needs_admin(current, fields)
    fields = _unchanged(fields, current, keys)
    if disable_dry_run:
        _validate_dry_run_disable(snapshot, fields, current)
    if not fields:
        return
    roles, bot_top = snapshot_roles(snapshot)
    if snapshot is None or roles is None:
        raise RoleValidationError("Bot がこのサーバーに参加していないため、ロール・チャンネルの設定を検証できません。")
    channel_names = _channel_names(snapshot)

    def check(role_id: int, *, allow_dangerous: bool, check_bot_hierarchy: bool) -> None:
        role = roles.get(int(role_id))
        if role is None:
            raise RoleValidationError(f"ロール `{role_id}` はこのサーバーに存在しません。")
        if problem := _role_problem(
            role,
            allow_dangerous=allow_dangerous,
            check_bot_hierarchy=check_bot_hierarchy,
            bot_top=bot_top,
            channel_names=channel_names,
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
    if "log_channel_id" in fields and fields["log_channel_id"] is not None:
        # チケットの会話ログ・処罰の記録はログチャンネルへ送られる。`@everyone` が閲覧できる
        # 公開チャンネルを選ぶと非公開の会話が全員に見えるため拒否する（Bot 側の `/setup` と同じ規則）。
        # 古いブリッジ（`private` を持たないスナップショット）では判定できないので、その場合は
        # 送信直前の再確認（`cogs/tickets.py`）で守る。
        entry = next(
            (
                item
                for item in snapshot.get("channels") or []
                if int(item.get("id") or 0) == int(fields["log_channel_id"])
            ),
            None,
        )
        if entry is not None and "private" in entry and entry.get("private") is not True:
            raise RoleValidationError(
                "ログチャンネルには、`@everyone` が閲覧できない非公開チャンネルを指定してください"
                "（チケットの会話ログや処罰の記録が公開されるため）。"
            )


def grant_role_problem(
    snapshot: dict[str, Any] | None,
    role_id: Any,
    *,
    label: str = "ロールパネル",
    allow_private_channels: bool = False,
) -> str | None:
    """Web から「利用者に配るロール」に指定してよいかを 1 件ずつ判定する。

    Bot 側の `cogs/ui.role_assign_problem()` と同じ基準（`@everyone`・外部連携の
    `managed`・危険な権限・チャンネル権限の上書き・Bot の階層）を、`bot_bridge` の
    スナップショットで判定する。実行者自身のロール階層は OAuth のギルド一覧からは
    分からないため、ここでは見ない（Web は配布ロールの変更を `ADMINISTRATOR` に限る）。

    問題があれば利用者向けの理由を返す。判定に必要な項目が欠けたスナップショットは
    fail-closed（設定させない）。
    """
    roles, bot_top = snapshot_roles(snapshot)
    if snapshot is None or roles is None:
        return f"Bot がこのサーバーに参加していないため、{label}のロールを検証できません。"
    try:
        target_id = int(role_id)
    except (TypeError, ValueError):
        return f"{label}のロール ID を確認できません。"
    role = roles.get(target_id)
    if role is None:
        return f"ロール `{target_id}` はこのサーバーに存在しません（削除された可能性があります）。"
    return _role_problem(
        role,
        allow_dangerous=False,
        check_bot_hierarchy=True,
        bot_top=bot_top,
        channel_names=_channel_names(snapshot),
        allow_private_channels=allow_private_channels,
    )


def grant_role_problems(
    snapshot: dict[str, Any] | None,
    role_ids: list[int] | tuple[int, ...],
    *,
    label: str = "ロールパネル",
    allow_private_channels: bool = False,
) -> list[str]:
    """配布ロールの一覧を検証し、問題のある理由を並べて返す（空なら保存してよい）。"""
    problems: list[str] = []
    for role_id in role_ids:
        if problem := grant_role_problem(snapshot, role_id, label=label, allow_private_channels=allow_private_channels):
            problems.append(problem)
    return problems


def private_channel_grants(snapshot: dict[str, Any] | None, role_id: Any) -> list[str]:
    """そのロールが上書きで閲覧できる「非公開チャンネル」の名前（認証済みロールの注意表示用）。"""
    roles, _ = snapshot_roles(snapshot)
    try:
        target_id = int(role_id)
    except (TypeError, ValueError):
        return []
    role = (roles or {}).get(target_id)
    if role is None:
        return []
    entries = _channel_entries(role)
    if not entries:
        return []
    names = _channel_names(snapshot)
    channels: list[str] = []
    for channel_id, (allow, is_private) in sorted(entries.items()):
        if is_private and allow & VIEW_CHANNEL:
            channels.append(f"#{names[channel_id]}" if channel_id in names else f"`{channel_id}`")
    return channels


def private_log_channel_problem(
    snapshot: dict[str, Any] | None,
    channel_id: Any,
    *,
    label: str = "ログチャンネル",
) -> str | None:
    """Web から非公開ログの送信先に指定してよいチャンネルかを判定する。

    Bot 側の `cogs/ui.private_log_channel_problem()` と同じ規則を、`bot_bridge` の
    スナップショット（チャンネルの `private`）で判定する。

    - `@everyone` が閲覧できる公開チャンネルは拒否する（会話ログ・処罰記録が漏れるため）
    - 閲覧権限を確認できない（`private` が無い・`None`・型違い）場合も拒否する（fail-closed）
    - Bot のスナップショットが無い（Bot 未参加・未接続）場合も拒否する

    問題があれば利用者向けの理由を返す（送信先に使えるときは `None`）。
    """
    if snapshot is None:
        return (
            f"Bot がこのサーバーに参加していないため、{label}の公開・非公開を確認できません。"
            f"{label}には、`@everyone` が閲覧できない非公開チャンネルを指定してください。"
        )
    try:
        target_id = int(channel_id)
    except (TypeError, ValueError):
        return f"{label}の ID を確認できません。"

    def _matches(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        return _lenient_int(item.get("id")) == target_id

    entry = next((item for item in snapshot.get("channels") or [] if _matches(item)), None)
    if entry is None:
        return f"{label} `{target_id}` はこのサーバーに見つかりません（削除された可能性があります）。"
    if str(entry.get("type")) not in TEXT_CHANNEL_TYPES:
        return f"{label}には、サーバー内のテキストチャンネルを指定してください。"
    is_private = entry.get("private")
    if is_private is not True:
        if is_private is False:
            return (
                f"`#{entry.get('name') or target_id}` は `@everyone` が閲覧できる公開チャンネルです。"
                f"チケットの会話ログや処罰の記録には非公開の情報が含まれるため、{label}には"
                "`@everyone` の「チャンネルを見る」を拒否した非公開チャンネルを指定してください。"
            )
        # `private` が無い・`None` は「確認できない」＝公開として扱う（fail-closed）。
        return (
            f"`#{entry.get('name') or target_id}` の閲覧権限を確認できませんでした。"
            f"{label}には、`@everyone` が閲覧できない非公開チャンネルを指定してください。"
        )
    return None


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
        if problem := _role_problem(
            role,
            allow_dangerous=False,
            check_bot_hierarchy=True,
            bot_top=bot_top,
            channel_names=_channel_names(snapshot),
        ):
            raise RoleValidationError(problem)
