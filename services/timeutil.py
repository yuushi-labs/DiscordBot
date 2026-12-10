"""日時の解釈・比較の共通処理（タイムゾーン表記の揺れでも期限判定を誤らない）。

`+09:00` 付きの期限を UTC の現在時刻と辞書式比較すると、期限を過ぎても
「まだ来ていない」と判定される。保存値は UTC に正規化し、比較は必ず
`datetime`（aware）へ変換してから行う。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

# 入力できる期間の上限（`timedelta` の OverflowError を防ぐ）。
MAX_DURATION_SECONDS = 365 * 24 * 60 * 60


def parse_datetime(value: Any, *, default_tz=UTC) -> datetime | None:
    """ISO 8601 文字列（または datetime）を aware な UTC の datetime にする。

    タイムゾーン表記が無い値は `default_tz`（既定 UTC）として扱う。壊れた値は `None`。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    try:
        return parsed.astimezone(UTC)
    except (OverflowError, ValueError):
        return None


def to_utc_iso(value: Any, *, default_tz=UTC) -> str | None:
    """保存用に UTC の ISO 8601 文字列へ正規化する（解釈できなければ `None`）。"""
    parsed = parse_datetime(value, default_tz=default_tz)
    return parsed.isoformat() if parsed is not None else None


def clamp_seconds(value: Any, *, minimum: int = 1, maximum: int = MAX_DURATION_SECONDS) -> int:
    """秒数を実用範囲に丸める（巨大値で `timedelta` が Overflow しないように）。"""
    try:
        # 巨大な int でも float を経由せずに丸める（`float(10**400)` の Overflow を避ける）。
        seconds = int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            seconds = int(float(value))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("秒数は数値で指定してください。") from exc
    return max(minimum, min(seconds, maximum))


def iso_after(seconds: float, *, now: datetime | None = None) -> str:
    """今から `seconds` 秒後（UTC）の ISO 8601 文字列。"""
    base = parse_datetime(now) or datetime.now(UTC)
    clamped = max(0, min(int(seconds), MAX_DURATION_SECONDS))
    return (base + timedelta(seconds=clamped)).isoformat()
