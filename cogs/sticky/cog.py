"""`cogs.sticky` の Cog（Mixin を合成し、永続 View の登録とライフサイクルを持つ）。"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from services import sticky as sticky_service

from .admin_actions import AdminActionMixin
from .cache import CacheMixin
from .commands import CommandsMixin
from .posting import PostingMixin
from .reconcile import ReconcileMixin
from .responses import ResponseMixin
from .settings import SettingsMixin
from .views import StickyRemoveView
from .web import WebMixin

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class Sticky(
    CommandsMixin,
    WebMixin,
    AdminActionMixin,
    PostingMixin,
    ReconcileMixin,
    SettingsMixin,
    ResponseMixin,
    CacheMixin,
    commands.Cog,
):
    """チャンネルの下部に残る固定メッセージ（スティッキー）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # チャンネルごとの保留中デバウンスタスク（新しい新着が来たら前のものを取り消す）。
        self._tasks: dict[int, asyncio.Task[None]] = {}
        # 取り消し対象をギルド単位で探すための対応表（チャンネル ID → ギルド ID）。
        self._task_guilds: dict[int, int] = {}
        # チャンネルごとのロック（二重投稿・競合を防ぐ）。
        self._locks: dict[int, asyncio.Lock] = {}
        # 送信中の貼り直し（予約が置き換えられて `_tasks` から外れた分も、終わるまで追跡する）。
        self._inflight: dict[asyncio.Task[discord.Message | None], int] = {}
        # 本文の更新などで「最新メッセージが自分でも貼り直す」予約が残っているチャンネル
        # （予約が新しい新着で置き換えられても、意図を失わないように別に持つ）。
        self._force_channels: set[int] = set()
        # ギルド設定とスティッキーの短いキャッシュ。
        self._cache: dict[int, tuple[sticky_service.GuildStickies, float]] = {}
        # Web からの保存で破棄したあとに古い読み取りが書き戻さないための世代番号。
        self._cache_epoch: dict[int, int] = {}
        # 照合できなかった理由（チャンネル ID → 理由）。削除確認の案内に使う。
        self._reconcile_notes: dict[int, str] = {}
        # ギルドごとの設定変更（ON/OFF）と予約・取消のロック。
        # 「OFF を読む → 別の管理者が ON にして予約 → 古い OFF の処理がその予約を取り消す」
        # という競合を、同じギルドの設定変更を直列化して防ぐ。
        self._config_locks: dict[int, asyncio.Lock] = {}

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        self.bot.add_view(StickyRemoveView(self))

    async def cog_unload(self) -> None:
        """保留中のデバウンスタイマーをクリーンに停止する（再読み込みで二重に走らせない）。"""
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 置き換えられて `_tasks` から外れた送信中の 1 件も、終わるまで待つ
        # （再読み込み後に古い送信と新しい送信が重なって二重にならないように）。
        inflight = list(self._inflight)
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
        self._tasks.clear()
        self._task_guilds.clear()
        self._inflight.clear()
        self._force_channels.clear()
        self._locks.clear()
        self._config_locks.clear()
        self._reconcile_notes.clear()
        self._cache.clear()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # 送信の途中で止まった投稿を照合して引き継ぐ（再起動後に二重に貼らない）。
        await self._reconcile_sending()
        # オフライン中に消えたチャンネルの登録を片付ける（上限と一覧を埋めない）。
        await self._prune_missing_channels()
