"""期間文字列（`10m` / `2h` / `1d` / `1h30m`）の解析と表示。

リマインダー・抽選の期限指定で共用する。Discord に依存しない純粋関数だけを置く。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_UNIT_SECONDS: dict[str, int] = {"s": 1, "m": 60, "h": 60 * 60, "d": 24 * 60 * 60}
_PART_RE = re.compile(r"(\d{1,6})\s*([smhd])", re.IGNORECASE)

# 実用上の下限・上限（短すぎる期限・極端に長い期限をはじく）。
MIN_SECONDS = 10
MAX_SECONDS = 365 * 24 * 60 * 60


@dataclass(slots=True, frozen=True)
class Duration:
    seconds: int

    @property
    def text(self) -> str:
        return format_duration(self.seconds)


def parse_duration(
    text: str,
    *,
    minimum: int = MIN_SECONDS,
    maximum: int = MAX_SECONDS,
) -> int:
    """`10m` などの期間文字列を秒数へ変換する。

    複数単位の組み合わせ（`1h30m`）に対応する。空文字・未知の単位・
    下限未満・上限超過は `ValueError`（日本語メッセージ）にする。
    """
    raw = (text or "").strip().lower()
    if not raw:
        raise ValueError("期間を指定してください（例: `10m`、`2h`、`1d`）。")
    if not raw[0].isdigit():
        raise ValueError("期間は数字と単位で指定してください（例: `10m`、`2h`、`1d`）。")

    total = 0
    position = 0
    matched = False
    for match in _PART_RE.finditer(raw):
        if match.start() != position:
            raise ValueError("期間の書き方を確認してください（例: `10m`、`1h30m`）。")
        value = int(match.group(1))
        total += value * _UNIT_SECONDS[match.group(2).lower()]
        position = match.end()
        matched = True
    if not matched or position != len(raw):
        raise ValueError("期間は `10m` / `2h` / `1d` の形式で指定してください。")
    if total < minimum:
        raise ValueError(f"期間は {format_duration(minimum)} 以上で指定してください。")
    if total > maximum:
        raise ValueError(f"期間は {format_duration(maximum)} 以内で指定してください。")
    return total


def format_duration(seconds: int) -> str:
    """秒数を日本語の期間表記（`1日2時間` など）へ変換する。"""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}秒"
    parts: list[str] = []
    for unit, size in (("日", 86400), ("時間", 3600), ("分", 60)):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value}{unit}")
    if seconds and not parts:
        parts.append(f"{seconds}秒")
    return "".join(parts[:2])
