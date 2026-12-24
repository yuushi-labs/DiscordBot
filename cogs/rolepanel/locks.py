"""パネル単位の更新ロックと、最新の行を読み直して描画する処理。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import discord

from services import rolepanel as rolepanel_service

from .base import RolePanelBase, _RefreshLock
from .embeds import panel_embed
from .views import RolePanelView
from .views_buttons import RolePanelButtonView

logger = logging.getLogger(__name__)


class RefreshMixin(RolePanelBase):
    """パネルごとの表示更新を直列化する。"""

    def panel_view(
        self, panel: rolepanel_service.RolePanel | None = None, guild: discord.Guild | None = None
    ) -> discord.ui.View:
        """この Cog の直列化された更新処理を渡したパネル View を作る（操作方式で切り替える）。"""
        if panel is not None and panel.style == "button":
            return RolePanelButtonView(panel, guild, refresh=self._refresh_message)
        return RolePanelView(panel, guild, refresh=self._refresh_message)

    @asynccontextmanager
    async def _panel_lock(self, guild_id: int, short_id: int) -> AsyncIterator[None]:
        """パネル（ギルド＋専用ID）単位の操作を直列化する。

        メッセージ ID ではなく**パネルの身元**でロックするので、再投稿でメッセージ ID が
        変わっても同じロックになる（再投稿の途中に別の再投稿や設定変更が割り込まない）。
        `locked()` だけを見て「未使用」と判断すると、解放直後〜待ち人の取得前を取り違えて
        同じパネルに 2 本のロックができてしまうため、利用者（待ち人を含む）を数え、
        0 になったときだけエントリを外す。
        """
        key = (int(guild_id), int(short_id))
        entry = self._refresh_locks.get(key)
        if entry is None:
            entry = _RefreshLock()
            self._refresh_locks[key] = entry
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users <= 0 and self._refresh_locks.get(key) is entry:
                del self._refresh_locks[key]

    async def _refresh_locked(self, guild: discord.Guild, panel: rolepanel_service.RolePanel) -> bool:
        """ロックを持ったまま、最新の行を読み直してパネルの表示を更新する（成功したかを返す）。"""
        latest = await rolepanel_service.get_panel(self.bot.db, panel.message_id)
        if latest is None:
            # 削除・再投稿で登録が無くなったメッセージは描画しない（古い写しで復活させない）。
            return False
        channel = guild.get_channel(latest.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return False
        try:
            message = channel.get_partial_message(latest.message_id)
            await message.edit(embed=panel_embed(latest, guild), view=self.panel_view(latest, guild))
        except discord.HTTPException:
            logger.warning("ロールパネルのメッセージ更新に失敗しました: %s", latest.message_id)
            return False
        return True

    async def _refresh_message(self, guild: discord.Guild, panel: rolepanel_service.RolePanel) -> bool:
        """パネルのメッセージ（Embed と View）を今の設定で更新する。成功したかを返す。

        同じパネルの操作を直列化し、**ロックを取ってから最新の行を読み直して**描画する。
        古いスナップショットで描画した表示が、あとから新しい表示を上書きしない。
        """
        async with self._panel_lock(panel.guild_id, panel.short_id):
            return await self._refresh_locked(guild, panel)
