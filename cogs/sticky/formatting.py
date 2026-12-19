"""Embed に出す文字列の整形（無害化・チャンネル表記・1 行プレビュー）。"""

from __future__ import annotations

from typing import Any

import discord

from cogs.ui import _clip


def _safe_text(value: Any) -> str:
    """利用者由来の表示名・本文を Embed に入れる前に無害化する。"""
    text = discord.utils.escape_mentions(str(value))
    return discord.utils.escape_markdown(text)


def _mention_channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "未設定"


def _preview(content: str, *, limit: int = 60) -> str:
    """本文の 1 行プレビュー（改行は ` / ` にまとめる）。"""
    flattened = " / ".join(part.strip() for part in content.splitlines() if part.strip())
    return _clip(flattened or "（空）", limit)
