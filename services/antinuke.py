"""アンチ Nuke（監査ログの危険操作判定）の純粋関数。"""

from __future__ import annotations

from services import tuning

THRESHOLDS: dict[str, int] = {
    "channel_delete": tuning.ANTINUKE_CHANNEL_DELETE_THRESHOLD,
    "role_delete": tuning.ANTINUKE_ROLE_DELETE_THRESHOLD,
    "ban": tuning.ANTINUKE_BAN_THRESHOLD,
    "kick": tuning.ANTINUKE_KICK_THRESHOLD,
    "admin_grant": tuning.ANTINUKE_ADMIN_GRANT_THRESHOLD,
}

DANGEROUS_ACTIONS: frozenset[str] = frozenset(THRESHOLDS)


def threshold_for(action: str) -> int | None:
    return THRESHOLDS.get(action)


def is_dangerous(action: str) -> bool:
    return action in DANGEROUS_ACTIONS


def is_over_threshold(action: str, count_in_window: int) -> bool:
    threshold = threshold_for(action)
    return threshold is not None and count_in_window >= threshold


def is_admin_grant(before_administrator: bool, after_administrator: bool) -> bool:
    """管理者権限が新たに付与されたか。"""
    return after_administrator and not before_administrator
