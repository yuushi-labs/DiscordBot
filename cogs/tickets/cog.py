"""`cogs.tickets` の Cog（Mixin を合成し、永続 View の登録とライフサイクルを持つ）。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from discord.ext import commands

from .commands import TicketCommandsMixin
from .views import TicketCloseView, TicketControlView, TicketPanelView, TicketUnclaimView

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class Tickets(TicketCommandsMixin, commands.Cog):
    """サポートチケット（パネル設置・担当・終了）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 同じパネルの「保存 → 再描画」を直列化し、古い内容が見た目に残らないようにする。
        self._panel_locks: dict[int, asyncio.Lock] = {}
        # ロックを使っている（待っている）人数。0 になったら辞書から外して増え続けないようにする。
        self._panel_lock_users: dict[int, int] = {}

    @asynccontextmanager
    async def _panel_lock(self, message_id: int) -> AsyncIterator[None]:
        """パネル（メッセージ ID）単位で保存と再描画を直列化する。"""
        key = int(message_id)
        # `setdefault` は 1 回の呼び出しで取得と作成を行う。ここから `async with` までに
        # `await` が無いため、同じイベントループ上で別のタスクが割り込んで別のロックを
        # 作ることはない（取得と作成が分かれていない）。
        lock = self._panel_locks.setdefault(key, asyncio.Lock())
        self._panel_lock_users[key] = self._panel_lock_users.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            # 待っている人がいれば 0 にならないので、解放直後に別の利用者が来ても取り違えない。
            self._panel_lock_users[key] -= 1
            if self._panel_lock_users[key] <= 0:
                self._panel_lock_users.pop(key, None)
                self._panel_locks.pop(key, None)

    async def cog_load(self) -> None:
        self.bot.add_view(TicketPanelView())
        self.bot.add_view(TicketControlView())
        self.bot.add_view(TicketUnclaimView())
        self.bot.add_view(TicketCloseView())
