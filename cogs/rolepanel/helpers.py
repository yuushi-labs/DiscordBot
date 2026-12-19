"""実行した人だけの応答・セレクト値の取り出し・失敗通知の共通ヘルパー。"""

from __future__ import annotations

import logging
from typing import Any

import discord

logger = logging.getLogger(__name__)


def _selected_values(interaction: discord.Interaction) -> list[str]:
    """セレクトで選ばれた値を取り出す（`interaction.data` は型が広いので辞書にしてから読む）。"""
    raw = interaction.data
    data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    values = data.get("values")
    return [str(value) for value in values] if isinstance(values, list) else []


async def _respond_ephemeral(
    interaction: discord.Interaction,
    embed: discord.Embed,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """実行した人だけのメッセージを、状態に応じて更新する（返信済み・保留中でも落ちない）。"""
    if interaction.response.is_done():
        try:
            await interaction.edit_original_response(embed=embed, view=view)
            return
        except discord.HTTPException:
            logger.warning("実行した人だけのメッセージを更新できませんでした", exc_info=True)
        extra: dict[str, Any] = {"view": view} if view is not None else {}
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
            **extra,
        )
        return
    await interaction.response.edit_message(embed=embed, view=view)


async def send_failure_notice(interaction: discord.Interaction, embed: discord.Embed) -> None:
    """失敗を実行者だけに伝える（まだ応答していない Interaction でも送れるようにする）。"""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.response.send_message(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
    except discord.HTTPException:
        logger.warning("失敗の通知を送れませんでした", exc_info=True)
