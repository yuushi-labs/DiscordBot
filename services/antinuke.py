"""アンチ Nuke（監査ログの危険操作判定）の純粋関数。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from services import tuning

# 従来のトリガー（検知とあわせて、ドライランでなければ実行者の危険ロール剥奪＋タイムアウトを行う）。
THRESHOLDS: dict[str, int] = {
    "channel_delete": tuning.ANTINUKE_CHANNEL_DELETE_THRESHOLD,
    "channel_create": tuning.ANTINUKE_CHANNEL_CREATE_THRESHOLD,
    "role_delete": tuning.ANTINUKE_ROLE_DELETE_THRESHOLD,
    "role_create": tuning.ANTINUKE_ROLE_CREATE_THRESHOLD,
    "ban": tuning.ANTINUKE_BAN_THRESHOLD,
    "kick": tuning.ANTINUKE_KICK_THRESHOLD,
    "admin_grant": tuning.ANTINUKE_ADMIN_GRANT_THRESHOLD,
}

# 追加トリガー（Step 2-⑩）。既定は「検知＋アラート通知のみ」で、自動処罰はギルド単位の
# 明示 opt-in（`guild_settings.antinuke_extra_punish_enabled`）かつドライラン OFF のときだけ。
# 正規の管理者（オーナー・`administrator`・管理者/Mod ロール・除外ロール）と Bot 自身は
# 検知の対象にしない（`is_trusted_actor()`）。`manage_guild` だけの実行者は、この操作の
# 実行に必要な権限でもあるため検知は行うが、自動処罰の対象にはしない
# （`can_punish_extra_actor()`）。
EXTRA_THRESHOLDS: dict[str, int] = {
    "webhook_create": tuning.ANTINUKE_WEBHOOK_CREATE_THRESHOLD,
    "webhook_delete": tuning.ANTINUKE_WEBHOOK_DELETE_THRESHOLD,
    "member_prune": tuning.ANTINUKE_PRUNE_THRESHOLD,
    "role_perm_grant": tuning.ANTINUKE_ROLE_PERM_GRANT_THRESHOLD,
    "invite_delete": tuning.ANTINUKE_INVITE_DELETE_THRESHOLD,
    "guild_update": tuning.ANTINUKE_GUILD_UPDATE_THRESHOLD,
}

DANGEROUS_ACTIONS: frozenset[str] = frozenset(THRESHOLDS) | frozenset(EXTRA_THRESHOLDS)
EXTRA_ACTIONS: frozenset[str] = frozenset(EXTRA_THRESHOLDS)

# 通知・履歴に出す操作の日本語名。
ACTION_LABELS: dict[str, str] = {
    "channel_delete": "チャンネル削除",
    "channel_create": "チャンネル作成",
    "role_delete": "ロール削除",
    "role_create": "ロール作成",
    "ban": "BAN",
    "kick": "Kick",
    "admin_grant": "管理者権限の付与",
    "webhook_create": "Webhook の作成",
    "webhook_delete": "Webhook の削除",
    "member_prune": "メンバーの一括キック（Prune）",
    "role_perm_grant": "ロールへの危険な権限の付与",
    "invite_delete": "招待の削除",
    "guild_update": "サーバー設定の変更（名前・アイコン等）",
}

# `guild_update` で検知の対象にするサーバー設定（属性名, 日本語ラベル）。
# 権限やシステムチャンネルなど日常的に変わる設定は誤検知になるため対象外にする。
GUILD_UPDATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("name", "サーバー名"),
    ("icon", "アイコン"),
    ("banner", "バナー"),
    ("splash", "スプラッシュ"),
    ("discovery_splash", "スプラッシュ"),
    ("vanity_url_code", "バニティ URL"),
)

# 権限剥奪で外す危険権限（管理者・サーバー管理・ロール/チャンネル管理・BAN/Kick など）。
# Webhook 作成・タイムアウト・スレッド管理・全体メンションも荒らしの手段になるため含める。
DANGEROUS_PERMISSION_NAMES: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "ban_members",
    "kick_members",
    "moderate_members",
    "manage_threads",
    "mention_everyone",
)


def threshold_for(action: str) -> int | None:
    threshold = THRESHOLDS.get(action)
    if threshold is not None:
        return threshold
    return EXTRA_THRESHOLDS.get(action)


def is_dangerous(action: str) -> bool:
    return action in DANGEROUS_ACTIONS


def is_extra_trigger(action: str) -> bool:
    """追加トリガー（既定は検知＋通知のみ）か。"""
    return action in EXTRA_ACTIONS


def describe_action(action: str) -> str:
    """操作の日本語名（未知の値はそのまま返す）。"""
    return ACTION_LABELS.get(action, action)


def is_over_threshold(action: str, count_in_window: int) -> bool:
    threshold = threshold_for(action)
    return threshold is not None and count_in_window >= threshold


def recent_count(timestamps: Sequence[float], now: float, window: int) -> int:
    """直近 `window` 秒に収まる操作回数を返す（未来のタイムスタンプは数えない）。"""
    return sum(1 for stamp in timestamps if 0 <= now - stamp <= window)


def should_trigger(action: str, timestamps: Sequence[float], now: float, window: int) -> tuple[bool, int]:
    """時間窓の回数から発動するかを判定し、(発動するか, 回数) を返す。"""
    count = recent_count(timestamps, now, window)
    return is_over_threshold(action, count), count


def is_trusted_actor(
    *,
    actor_id: int | None,
    guild_owner_id: int | None,
    has_administrator: bool,
    role_ids: Iterable[int],
    admin_role_ids: Iterable[int],
    exempt_role_ids: Iterable[int],
) -> bool:
    """追加トリガーで「正規の管理者」として検知の対象外にしてよい実行者か。

    オーナー・`administrator` 権限・管理者/Mod ロール（`admin_role_ids`）・除外ロール
    （`exempt_role_ids`）を信頼する（Bot 自身は呼び出し側で除外）。実行者を特定できない
    場合は除外しない。

    `manage_guild` だけでは信頼に数えない: `guild_update`（サーバー設定の変更）・
    `member_prune`・`invite_delete`・`role_perm_grant` は `manage_guild` / `manage_roles` を
    持つ実行者が行う操作で、`manage_guild` を信頼に数えるとこれらの検知が一度も動かない。
    `manage_guild` だけの実行者は検知・通知は行うが、自動処罰の対象にはしない
    （`can_punish_extra_actor()`）。
    """
    if actor_id is None:
        return False
    if guild_owner_id is not None and actor_id == guild_owner_id:
        return True
    if has_administrator:
        return True
    roles = set(role_ids)
    if not roles:
        return False
    return bool(roles & (set(admin_role_ids) | set(exempt_role_ids)))


def can_punish_extra_actor(
    *,
    actor_id: int | None,
    guild_owner_id: int | None,
    has_administrator: bool,
    has_manage_guild: bool,
    role_ids: Iterable[int],
    admin_role_ids: Iterable[int],
    exempt_role_ids: Iterable[int],
) -> bool:
    """追加トリガーの自動処罰（opt-in）の対象にしてよい実行者か。

    正規の管理者（オーナー・`administrator` / `manage_guild`・管理者/Mod ロール・除外ロール）は
    絶対に自動処罰しない（`manage_guild` だけの実行者も、検知しても `alert_only` に落とす）。
    """
    if actor_id is None:
        return False
    if guild_owner_id is not None and actor_id == guild_owner_id:
        return False
    if has_administrator or has_manage_guild:
        return False
    roles = set(role_ids)
    return not (roles & (set(admin_role_ids) | set(exempt_role_ids)))


def changed_guild_fields(before: Any, after: Any) -> list[str]:
    """`guild_update` の before/after から、検知対象のサーバー設定の変更点（日本語ラベル）を返す。

    `AuditLogDiff` は変更された項目だけを属性に持つため、存在するかどうかで判定する。
    権限やシステムチャンネルなど対象外の項目だけが変わった場合は空リスト（検知しない）。
    """
    labels: list[str] = []
    for attr, label in GUILD_UPDATE_FIELDS:
        if hasattr(before, attr) or hasattr(after, attr):
            labels.append(label)
    return labels


def is_admin_grant(before_administrator: bool, after_administrator: bool) -> bool:
    """管理者権限が新たに付与されたか。"""
    return after_administrator and not before_administrator


def role_update_adds_dangerous_permissions(before: dict[str, bool], after: dict[str, bool]) -> list[str]:
    """ロール更新で新たに付与された危険権限の名前をすべて返す（無ければ空リスト）。"""
    return [name for name in DANGEROUS_PERMISSION_NAMES if after.get(name, False) and not before.get(name, False)]


def role_update_adds_dangerous_permission(before: dict[str, bool], after: dict[str, bool]) -> str | None:
    """ロール更新で新たに付与された危険権限の名前を 1 つ返す（無ければ None）。"""
    permissions = role_update_adds_dangerous_permissions(before, after)
    return permissions[0] if permissions else None


def role_update_adds_administrator(before: dict[str, bool], after: dict[str, bool]) -> bool:
    """ロール更新で `administrator` が新たに付与されたか（Anti-Nuke の検知対象）。

    `manage_guild` などの権限追加も危険ではあるが、既存ロールへの通常の権限変更で
    「管理者の付与」と同じしきい値（1 回）の処罰が発動しないよう、ここでは
    `administrator` だけを対象にする（第 1 弾受け入れ条件の「管理者付与」）。
    `administrator` 以外の危険権限の新規付与は、追加トリガー `role_perm_grant`
    （既定は検知＋通知のみ）として別に扱う。
    """
    return bool(after.get("administrator", False)) and not bool(before.get("administrator", False))


def is_safe_role(permissions: dict[str, bool]) -> bool:
    """権限剥奪後も残してよいロールか（危険権限を持たないか）。"""
    return not any(permissions.get(name, False) for name in DANGEROUS_PERMISSION_NAMES)


def action_result(*, role_stripped: bool, timed_out: bool) -> str:
    """Anti-Nuke の処置結果を、実際に成功した内容で表す。

    - `role_strip`: 権限剥奪とタイムアウトの両方に成功
    - `role_strip_partial`: 権限剥奪だけ成功（タイムアウトに失敗）
    - `failed`: 権限剥奪に失敗（未処置）
    """
    if not role_stripped:
        return "failed"
    return "role_strip" if timed_out else "role_strip_partial"


def describe_action_result(result: str) -> str:
    """通知・履歴用の日本語説明。"""
    return {
        "dry_run": "処罰せずログのみ",
        "alert_only": "検知のみ（アラート通知のみ・処罰なし）",
        "role_strip": "危険な権限を剥奪し、タイムアウトしました",
        "role_strip_partial": "危険な権限は剥奪しましたが、タイムアウトに失敗しました",
        "failed": "権限剥奪に失敗しました（未処置）",
    }.get(result, result)
