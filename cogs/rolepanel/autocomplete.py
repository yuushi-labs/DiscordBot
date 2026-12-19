"""`panel_id` のオートコンプリート。"""

from __future__ import annotations

import logging

import discord
from discord import app_commands

from cogs.ui import _clip
from services import rolepanel as rolepanel_service

from .permissions import can_manage_roles, panel_access_problem

logger = logging.getLogger(__name__)


async def panel_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """`panel_id` の候補（`{専用ID}: {タイトル}`）を返す。

    オートコンプリートはコマンドの権限チェックを通らないため、ここでも
    「ロールの管理」権限と、パネルの元チャンネルの閲覧権限を確認する。
    """
    guild = interaction.guild
    db = getattr(interaction.client, "db", None)
    if guild is None or db is None:
        return []
    if not can_manage_roles(interaction.user):
        return []
    choices: list[app_commands.Choice[str]] = []
    after_short_id = 0
    page_size = 50
    try:
        # 先に件数で切らず、検索してから閲覧できるものだけを 25 件集める。
        # 閲覧できないパネルばかりのページでも、次のページへ進んで候補を探す。
        while len(choices) < 25:
            page = await rolepanel_service.search_panels(
                db, guild.id, current, limit=page_size, after_short_id=after_short_id
            )
            if not page:
                break
            after_short_id = max(panel.short_id for panel in page)
            for panel in page:
                if panel_access_problem(guild, panel, interaction.user) is not None:
                    continue
                choices.append(
                    app_commands.Choice(name=_clip(f"{panel.short_id}: {panel.title}", 100), value=str(panel.short_id))
                )
                if len(choices) >= 25:
                    break
            if len(page) < page_size:
                break
    except Exception:  # noqa: BLE001 - 候補が出ないだけでコマンド自体は動かす
        logger.exception("ロールパネルの候補を取得できませんでした guild=%s", getattr(guild, "id", None))
        return []
    return choices
