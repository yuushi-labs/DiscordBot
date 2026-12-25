"""`AntiRaid` Cog 本体（状態の初期化・永続 View の登録・定期タスクの開始と解除）。"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from contextlib import suppress
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from services import ai_moderation, antispam, tuning, view_state

from .actions import ActionMixin
from .ai_review import AiReviewMixin
from .anti_nuke import AntiNukeMixin
from .automod import AutomodSyncMixin
from .commands import CommandsMixin
from .filter import FilterMixin
from .join_guard import RaidMixin
from .notifications import NotificationMixin
from .panic import PanicCommandsMixin, PanicConfirmView, PanicPanelView
from .slowmode_restore import SlowmodeMixin
from .spam import AntispamMixin
from .views_release import DetectionReleaseView
from .webhook_guard import WebhookGuardMixin

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class AntiRaid(
    AntispamMixin,
    AiReviewMixin,
    ActionMixin,
    WebhookGuardMixin,
    RaidMixin,
    AntiNukeMixin,
    SlowmodeMixin,
    NotificationMixin,
    PanicCommandsMixin,
    CommandsMixin,
    FilterMixin,
    AutomodSyncMixin,
    commands.Cog,
):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._recent: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(
            lambda: deque(maxlen=tuning.RECENT_HISTORY + 2)
        )
        # チャンネル単位の直近投稿（複数人の分散スパム判定用。プロセス内メモリ）。
        self._channel_recent: dict[tuple[int, int], deque[antispam.ChannelPost]] = defaultdict(
            lambda: deque(maxlen=tuning.CHANNEL_HISTORY_MAX)
        )
        # 同じ顔ぶれのクラスタで通知を繰り返さないための記録（チャンネル + 顔ぶれ単位）。
        self._cross_alert: dict[tuple[int, int, frozenset[int]], float] = {}
        # 分散スパムで Heat を加算した時刻（ユーザー単位。同じ人に繰り返し加算しない）。
        self._cross_heat: dict[tuple[int, int], float] = {}
        # 個人単位の判定がまだ終わっていない投稿者（その人の処置段階をクラスタの Heat で
        # 押し上げないよう、加算を後回しにする）。重なった処理で消し合わないよう件数で持つ。
        self._pending_local: dict[tuple[int, int], int] = {}
        self._deferred_cross: dict[tuple[int, int], tuple[float, int]] = {}
        self._last_stage: dict[tuple[int, int], str] = {}
        self._joins: dict[int, deque[float]] = defaultdict(deque)
        self._audit_counts: dict[tuple[int, int, str], deque[float]] = defaultdict(deque)
        self._audit_cooldown: dict[tuple[int, int, str], float] = {}
        self._invite_cache: dict[int, tuple[float, set[str], bool]] = {}
        # NGワードの検知通知を出した時刻（ギルド + ユーザー単位のクールダウン）。
        self._ngword_alert: dict[tuple[int, int], float] = {}
        # Discord AutoMod 同期の同時実行を防ぐギルド単位のロック。
        self._automod_locks: dict[int, asyncio.Lock] = {}
        self._views: list[discord.ui.View] = []
        # Jev AI（TypeSafe）による補助判定。API キー未設定・ギルド未 opt-in なら何もしない。
        self.ai = ai_moderation.AiModerator(self.bot.db)

    async def cog_load(self) -> None:
        # 再起動前に実行中のまま残った確認（結果不明）を `interrupted` へ移し、
        # 二重処置せずに「結果を確認してください」と案内できるようにする。
        # 起動時に未精算の AI 仮予約（通信中の再起動など）を安全側で確定計上する。
        try:
            await self.ai.startup_recovery()
        except Exception:
            logger.warning("AI 仮予約の回収に失敗しました（起動は続行します）", exc_info=True)
        moved = await view_state.recover_interrupted(self.bot.db)
        if moved:
            logger.info("中断した確認を %s 件復旧しました", moved)
        self._views = [DetectionReleaseView(self), PanicPanelView(self.bot), PanicConfirmView(self.bot)]
        for view in self._views:
            self.bot.add_view(view)
        # 接続済みの Bot に読み込み直したときは `on_ready` が来ないため、ここでも開始する
        # （reload で復元タスクが止まったままにならないように）。
        if self.bot.is_ready() and not self._slowmode_restore.is_running():
            self._slowmode_restore.start()

    async def cog_unload(self) -> None:
        if self._slowmode_restore.is_running():
            self._slowmode_restore.cancel()
        for view in self._views:
            view.stop()
        self._views.clear()
        # 未精算の仮予約は次回起動時に回収される。HTTP クライアントだけ閉じる。
        with suppress(Exception):
            await self.ai.client.aclose()

    def forget_stage(self, guild_id: int, user_id: int) -> None:
        self._last_stage.pop((guild_id, user_id), None)
