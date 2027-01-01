"""`/setup` 拡張の Cog 本体（`/setup` コマンドと永続 View の登録・解除）。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from cogs.ui import hybrid_command
from services import setup_sessions, tuning
from services.guild_settings import get_settings, has_settings

from .constants import _AI_KEYS, _BASE_KEYS
from .embeds import step1_embed
from .sessions import _draft_from_settings
from .views_ai import Step5View
from .views_checklist import ChecklistView
from .views_pages import LegacyDashboardView, Step6View, Step7View
from .views_welcome import WelcomeSetupView
from .views_wizard import Step1View, Step2View, Step3View, Step4View

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #
class Setup(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_load(self) -> None:
        self._views = [
            Step1View(self.bot),
            Step2View(self.bot),
            Step3View(self.bot),
            Step4View(self.bot),
            Step5View(self.bot),
            Step6View(self.bot),
            Step7View(self.bot),
            LegacyDashboardView(self.bot),
            ChecklistView(self.bot),
            WelcomeSetupView(self.bot),
        ]
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        # DB の接続状態にかかわらず、既存ボタンから操作できないよう View を止める。
        for view in self._views:
            view.stop()
        self._views.clear()
        if not self.bot.db.connected:
            return
        try:
            await setup_sessions.cleanup_old(self.bot.db)
        except Exception:  # noqa: BLE001 - 終了処理を止めない
            logger.exception("古いセットアップセッションの掃除に失敗しました")

    @hybrid_command(name="setup", description="日本語の 7 ページで Bot を設定します。", aliases=["init"])
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def setup_command(self, ctx: commands.Context) -> None:
        # スラッシュ実行時は本人だけに見える画面にする。プレフィックス実行時は
        # Discord の仕様で全員に表示されるため、1ページ目で注意喚起する。
        interaction = getattr(ctx, "interaction", None)
        await ctx.defer(ephemeral=interaction is not None)
        assert ctx.guild is not None
        configured = await has_settings(self.bot.db, ctx.guild.id)
        settings = await get_settings(self.bot.db, ctx.guild.id)
        draft = _draft_from_settings(settings)
        if not configured:
            # 新規はプリセットを明示的に選んでもらう（既定値で勝手に進めない）。
            draft["preset"] = None
            draft["dry_run"] = tuning.DEFAULT_DRY_RUN
        # 古い基準（以前のセッションの `_settings_base` / `_ai_base`）を引き継がず、
        # 開始時点の値を基準にする（触っていない項目を「変更」と読み違えない）。
        draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
        draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
        page = 7 if configured else 1
        step = "finish" if configured else "preset"
        if configured:
            from . import paging

            embed, view = await paging.render_page(self.bot, ctx.guild, page, draft)
        else:
            embed, view = step1_embed(draft), Step1View(self.bot, preset=None)
        # 先に View なしで送信し、セッションを保存してから操作を有効にする。
        if interaction is not None:
            message = await interaction.followup.send(embed=embed, ephemeral=True, wait=True)
        else:
            message = await ctx.send(embed=embed)
        await setup_sessions.create(self.bot.db, message_id=message.id, guild_id=ctx.guild.id, step=step, draft=draft)
        await message.edit(view=view)
