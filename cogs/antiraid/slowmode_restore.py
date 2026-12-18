"""分散スパム検知で設定した一時スローモードの自動復元（定期タスク・履歴の掃除）。"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

import discord
from discord.ext import commands, tasks

from services import slowmode, timeutil, tuning

from .base import AntiRaidBase
from .constants import _CHANNEL_HISTORY_IDLE_SECONDS

logger = logging.getLogger(__name__)


class SlowmodeMixin(AntiRaidBase):
    """一時スローモードの復元タスクと、使われなくなった履歴の掃除。"""

    # -- 一時スローモードの自動復元 ------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self._slowmode_restore.is_running():
            self._slowmode_restore.start()

    @tasks.loop(seconds=tuning.SLOWMODE_RESTORE_CHECK_SECONDS)
    async def _slowmode_restore(self) -> None:
        try:
            await self.restore_slowmodes()
        except Exception:
            # タスクが例外で止まると、以降どのチャンネルも復元されなくなる。
            logger.exception("一時スローモードの自動復元タスクでエラーが発生しました")

    async def restore_slowmodes(self, *, now: datetime | None = None) -> int:
        """復元予定時刻を過ぎた一時スローモードを元の秒数に戻す（再起動後も動く）。

        戻せないチャンネルは記録を閉じ、失敗が繰り返されないようにする（404 は削除済み、
        403 は権限喪失で、どちらも再試行しても変わらない）。
        """
        try:
            guards = await slowmode.due(self.bot.db, now=now)
        except Exception:
            logger.exception("一時スローモードの復元待ちを取得できませんでした")
            return 0
        current = timeutil.parse_datetime(now) or datetime.now(UTC)
        restored = 0
        for guard in guards:
            try:
                done = await self._restore_guard(guard, now=current)
            except Exception:
                # 想定外の失敗が 1 件あっても、他のチャンネルの復元は続ける。
                logger.exception("一時スローモードの復元中にエラーが発生しました channel=%s", guard.channel_id)
                continue
            if done:
                restored += 1
        self._prune_channel_history()
        return restored

    async def _restore_guard(self, guard: slowmode.ChannelGuard, *, now: datetime) -> bool:
        """1 件の一時スローモードを戻す。戻せた（又は閉じてよいと判断した）ら True。

        キャッシュに無いチャンネルは API で取り直す（ギルドが一時的に利用できないだけの
        ことがあり、そこで諦めると 10 秒のまま残ってしまう）。権限不足・接続断は
        記録を残して次の周期で再試行し、一定時間たっても戻せないときだけ諦める。
        """
        try:
            # キャッシュは古いことがある（編集直後の遅延・再接続）。復元の判断は API の値で行う。
            channel = await self.bot.fetch_channel(guard.channel_id)
        except discord.NotFound:
            await self._close_guard(guard)
            return False
        except (discord.Forbidden, discord.HTTPException, OSError):
            logger.warning("チャンネルを取得できないため復元を保留します channel=%s", guard.channel_id)
            return await self._abandon_stale_guard(guard, now=now)
        current = max(0, int(getattr(channel, "slowmode_delay", 0) or 0))
        if not slowmode.still_ours(guard, current):
            # モデレーターが後から変えた値は上書きしない（自動復元だけ閉じる）。
            logger.info("スローモードが変更済みのため自動復元しません channel=%s", guard.channel_id)
            await self._close_guard(guard)
            return False
        if not isinstance(
            channel,
            (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.ForumChannel, discord.Thread),
        ):
            await self._close_guard(guard)
            return False
        try:
            await channel.edit(
                slowmode_delay=slowmode.restore_delay(guard),
                reason="荒らし対策: 一時スローモードの自動復元",
            )
        except discord.NotFound:
            await self._close_guard(guard)
            return False
        except discord.Forbidden:
            logger.warning("権限がないため一時スローモードを戻せませんでした channel=%s", guard.channel_id)
            return await self._abandon_stale_guard(guard, now=now)
        except (discord.HTTPException, OSError):
            # 一時的な失敗は次回の周期で再試行する（24 時間たっても戻せなければ諦める）。
            logger.warning("一時スローモードの復元に失敗しました（再試行します） channel=%s", guard.channel_id)
            return await self._abandon_stale_guard(guard, now=now)
        await self._close_guard(guard)
        return True

    async def _close_guard(self, guard: slowmode.ChannelGuard) -> None:
        """復元待ちを閉じる（DB 失敗でタスク全体を止めない）。"""
        try:
            await slowmode.finish(self.bot.db, guard.channel_id)
        except Exception:
            logger.exception("一時スローモードの記録を閉じられませんでした channel=%s", guard.channel_id)

    async def _abandon_stale_guard(self, guard: slowmode.ChannelGuard, *, now: datetime) -> bool:
        """権限不足などが続いたガードを、一定時間後に諦めて閉じるか判定する。"""
        applied_at = timeutil.parse_datetime(guard.applied_at)
        if applied_at is None or (now - applied_at).total_seconds() >= tuning.SLOWMODE_RESTORE_MAX_AGE_SECONDS:
            logger.warning(
                "一時スローモードを戻せないまま期限を過ぎたため諦めます channel=%s（元 %s 秒）",
                guard.channel_id,
                guard.original_delay,
            )
            await self._close_guard(guard)
            return False
        return False

    def _prune_channel_history(self) -> None:
        """使われなくなったチャンネルの履歴・クラスタ記録をメモリから捨てる。"""
        now = time.monotonic()
        idle = [
            key
            for key, posts in self._channel_recent.items()
            if not posts or now - posts[-1].timestamp > _CHANNEL_HISTORY_IDLE_SECONDS
        ]
        for key in idle:
            self._channel_recent.pop(key, None)
        # 後回し中の加算（`_deferred_cross`）は判定中のハンドラが持つので、時刻で消さない。
        for alert_key, stamp in list(self._cross_alert.items()):
            if now - stamp > _CHANNEL_HISTORY_IDLE_SECONDS:
                self._cross_alert.pop(alert_key, None)
        for heat_key, stamp in list(self._cross_heat.items()):
            if now - stamp > _CHANNEL_HISTORY_IDLE_SECONDS:
                self._cross_heat.pop(heat_key, None)
