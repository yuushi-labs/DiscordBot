"""`cogs.tickets` の Cog（Mixin を合成し、永続 View の登録とライフサイクルを持つ）。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import discord
from discord.ext import commands, tasks

from .autoclose import AUTOCLOSE_INTERVAL_SECONDS, handle_message_activity, run_autoclose_pass, seed_known_channels
from .commands import TicketCommandsMixin
from .forms import PendingTicketForm, clear_pending_forms
from .views import TicketCloseView, TicketControlView, TicketPanelView, TicketUnclaimView, handle_form_interaction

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
        # 自動クローズで見たチケットチャンネル（名前が変わっても活動を拾うため）。
        # 起動・リロード時は DB の開いているチケットから復元し、上限を超えたら DB で確認する。
        self._ticket_channel_ids: set[int] = set()
        self._ticket_channel_cache_overflow = False
        # スキップの監査ログを連投しないための印（同じ対象・段階・理由は 1 回だけ）。
        self._autoclose_skip_audited: set[tuple[int, str, str]] = set()
        # Web ダッシュボードからの返信の連続送信を抑える送信時刻（送信者の ID → monotonic 秒）。
        self._web_reply_history: dict[str, list[float]] = {}
        # 事前フォームの Modal を開いた人の保留状態（(guild_id, user_id) → パネルと質問のスナップショット）。
        self._pending_ticket_forms: dict[tuple[int, int], PendingTicketForm] = {}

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
        await seed_known_channels(self)
        # Cog をリロードしたとき（`on_ready` はもう来ない）も自動クローズを再開する。
        if self.bot.is_ready() and not self.ticket_autoclose_loop.is_running():
            self.ticket_autoclose_loop.start()

    async def cog_unload(self) -> None:
        if self.ticket_autoclose_loop.is_running():
            self.ticket_autoclose_loop.cancel()
        clear_pending_forms(self._pending_ticket_forms)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.ticket_autoclose_loop.is_running():
            self.ticket_autoclose_loop.start()

    @tasks.loop(seconds=AUTOCLOSE_INTERVAL_SECONDS)
    async def ticket_autoclose_loop(self) -> None:
        await run_autoclose_pass(self)

    @ticket_autoclose_loop.before_loop
    async def before_ticket_autoclose_loop(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        await handle_message_activity(self, message)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """事前フォームの Modal 提出を、登録の寿命に依存せず受け付ける（`views.handle_form_interaction`）。"""
        await handle_form_interaction(self, interaction)
