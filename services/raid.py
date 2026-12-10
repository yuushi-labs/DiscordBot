"""アンチレイド（参加急増の判定・JoinGate の条件判定）の純粋関数。"""

from __future__ import annotations

from services import tuning


def is_raid(
    join_timestamps: list[float],
    now: float,
    *,
    window: int | None = None,
    threshold: int | None = None,
) -> bool:
    """直近 `window` 秒の参加数がしきい値以上ならレイドとみなす。"""
    window = tuning.RAID_JOIN_WINDOW_SECONDS if window is None else window
    threshold = tuning.RAID_JOIN_THRESHOLD if threshold is None else threshold
    recent = [t for t in join_timestamps if 0 <= now - t <= window]
    return len(recent) >= threshold


def join_gate_reasons(
    account_age_days: float,
    has_avatar: bool,
    username: str,
    *,
    min_age_days: int | None = None,
    require_avatar: bool | None = None,
    suspicious_patterns: tuple[str, ...] | None = None,
) -> list[str]:
    """JoinGate の条件に引っかかった理由を返す（空なら問題なし）。"""
    min_age_days = tuning.JOIN_MIN_ACCOUNT_AGE_DAYS if min_age_days is None else min_age_days
    require_avatar = tuning.JOIN_REQUIRE_AVATAR if require_avatar is None else require_avatar
    patterns = tuning.SUSPICIOUS_NAME_PATTERNS if suspicious_patterns is None else suspicious_patterns

    reasons: list[str] = []
    if account_age_days < min_age_days:
        reasons.append(f"新規アカウント（作成から {account_age_days:.1f} 日 / {min_age_days} 日未満）")
    if require_avatar and not has_avatar:
        reasons.append("アイコン未設定")
    lowered = username.lower()
    if any(pattern in lowered for pattern in patterns):
        reasons.append("名前に不審なリンク")
    return reasons


def should_quarantine(reasons: list[str]) -> bool:
    return bool(reasons)
