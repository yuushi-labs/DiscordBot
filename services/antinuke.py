"""アンチ Nuke（監査ログの危険操作判定）の純粋関数。"""

from __future__ import annotations

from collections.abc import Sequence

from services import tuning

THRESHOLDS: dict[str, int] = {
    "channel_delete": tuning.ANTINUKE_CHANNEL_DELETE_THRESHOLD,
    "channel_create": tuning.ANTINUKE_CHANNEL_CREATE_THRESHOLD,
    "role_delete": tuning.ANTINUKE_ROLE_DELETE_THRESHOLD,
    "role_create": tuning.ANTINUKE_ROLE_CREATE_THRESHOLD,
    "ban": tuning.ANTINUKE_BAN_THRESHOLD,
    "kick": tuning.ANTINUKE_KICK_THRESHOLD,
    "admin_grant": tuning.ANTINUKE_ADMIN_GRANT_THRESHOLD,
}

DANGEROUS_ACTIONS: frozenset[str] = frozenset(THRESHOLDS)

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
    return THRESHOLDS.get(action)


def is_dangerous(action: str) -> bool:
    return action in DANGEROUS_ACTIONS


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


def is_admin_grant(before_administrator: bool, after_administrator: bool) -> bool:
    """管理者権限が新たに付与されたか。"""
    return after_administrator and not before_administrator


def role_update_adds_dangerous_permission(before: dict[str, bool], after: dict[str, bool]) -> str | None:
    """ロール更新で新たに付与された危険権限の名前を返す（無ければ None）。"""
    for name in DANGEROUS_PERMISSION_NAMES:
        if after.get(name, False) and not before.get(name, False):
            return name
    return None


def role_update_adds_administrator(before: dict[str, bool], after: dict[str, bool]) -> bool:
    """ロール更新で `administrator` が新たに付与されたか（Anti-Nuke の検知対象）。

    `manage_guild` などの権限追加も危険ではあるが、既存ロールへの通常の権限変更で
    「管理者の付与」と同じしきい値（1 回）の処罰が発動しないよう、ここでは
    `administrator` だけを対象にする（第 1 弾受け入れ条件の「管理者付与」）。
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
        "role_strip": "危険な権限を剥奪し、タイムアウトしました",
        "role_strip_partial": "危険な権限は剥奪しましたが、タイムアウトに失敗しました",
        "failed": "権限剥奪に失敗しました（未処置）",
    }.get(result, result)
