"""Embed に出す文字列の整形（利用者由来の値を無害化し、上限に収める）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import discord

from services import backup as backup_service

from .constants import PREVIEW_NAME_LIMIT


def _safe_text(value: Any) -> str:
    """利用者由来の表示名を Embed に入れる前に無害化する。"""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def _format_time(value: str | None) -> str:
    if not value:
        return "—"
    try:
        return discord.utils.format_dt(datetime.fromisoformat(value), "f")
    except (TypeError, ValueError):
        return "—"


def _format_size(size: int | None) -> str:
    if size is None:
        return "—"
    if size < 1024:
        return f"{size} B"
    return f"{size / 1024:.1f} KB"


def _format_hash(value: str | None) -> str:
    return f"`{value[:16]}…`" if value else "—（旧形式）"


def _kind_badge(kind: str) -> str:
    return "🖐️ 手動" if kind == backup_service.KIND_MANUAL else "🕒 自動"


def _created_by(value: int | None) -> str:
    return f"<@{value}>" if value else "—（記録なし）"


def _channel_breakdown(payload: dict[str, Any]) -> str:
    """payload のチャンネル種別の件数を「テキスト 3 / ボイス 2」の形にする。"""
    labels = {
        "text": "テキスト",
        "voice": "ボイス",
        "category": "カテゴリ",
        "stage_voice": "ステージ",
        "news": "お知らせ",
        "forum": "フォーラム",
    }
    counts: dict[str, int] = {}
    channels = payload.get("channels")
    if not isinstance(channels, list):
        return "—"
    for channel in channels:
        if not isinstance(channel, dict):
            continue
        kind = str(channel.get("type") or "unknown")
        counts[kind] = counts.get(kind, 0) + 1
    if not counts:
        return "なし"
    return " / ".join(f"{labels.get(kind, kind)} {count}" for kind, count in sorted(counts.items()))


def _remaining_slots(manual: int, auto: int) -> str:
    total = manual + auto
    return f"手動 {manual} / 自動 {auto}（合計 {total}/{backup_service.MAX_SLOTS}）"


def _joined_names(names: list[str], limit: int = PREVIEW_NAME_LIMIT) -> str:
    """名前を「A、B、C …ほか N 件」の形にする（多すぎても 1 行に収める）。"""
    shown = [_safe_text(name) for name in names[:limit]]
    text = "、".join(shown)
    if len(names) > limit:
        text += f" …ほか {len(names) - limit} 件"
    return text or "なし"


def _named_list(items: list[Any], limit: int = PREVIEW_NAME_LIMIT) -> str:
    return _joined_names([item.name for item in items], limit)


def _limited_lines(lines: list[str], limit: int) -> str:
    """行を上限まで並べ、残りは「…ほか N 件」にする。"""
    shown = lines[:limit]
    text = "\n".join(shown)
    if len(lines) > len(shown):
        text += f"\n…ほか {len(lines) - len(shown)} 件"
    return text or "なし"
