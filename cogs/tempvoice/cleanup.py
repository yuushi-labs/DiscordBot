"""起動時の孤児掃除（`on_ready` で 1 回だけ・再接続では点検できなかったギルドだけ再試行）。"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import discord
from discord.ext import commands

from services import tempvoice as tempvoice_service

from .base import TempVoiceBase
from .constants import ChannelLookup

logger = logging.getLogger(__name__)


class StartupCleanupMixin(TempVoiceBase):
    """起動時の掃除の開始・再試行と、DB の部屋の点検。"""

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """起動時（再接続で複数回呼ばれても 1 回だけ）孤児の部屋を掃除する。

        掃除が終わったあとの `on_ready`（再接続）ではやり直さない。やり直すと、
        `delete_when_empty=False` で残している空室が、ただの再接続で消されてしまう。
        """
        if self._startup_done or (self._startup_task is not None and not self._startup_task.done()):
            return
        self._startup_task = asyncio.create_task(self.run_startup_cleanup())

    async def run_startup_cleanup(self) -> None:
        """起動時の掃除を走らせ、終わったことを覚えておく。

        設定の読み込みなどで点検できなかったギルドが残ったときは「終わった」ことにせず、
        次の `on_ready`（再接続）でそのギルドだけをやり直す（DB が一時的に使えないだけで
        掃除を諦めない。終わったギルドをやり直して、あとで空になった部屋を消さない）。
        """
        if self._startup_started_at is None:
            # 起動後に作られた部屋は、再試行の空室削除の対象にしない（作った時の設定を尊重する）。
            self._startup_started_at = datetime.now(UTC)
        # Bot から外れたギルドは、いつまでも再試行を待たずに諦める（掃除を「終わった」ことにする）。
        retrying = bool(self._cleanup_retry_guilds)
        self._cleanup_retry_guilds &= {guild.id for guild in self.bot.guilds}
        targets = None
        if retrying:
            # 再試行は、点検できなかったギルドだけ（すべて外れていたら何もせず終える。
            # 全ギルドの走査に戻すと、終わったギルドの空室まで消してしまう）。
            targets = [guild for guild in self.bot.guilds if guild.id in self._cleanup_retry_guilds]
        try:
            await self.sync_orphans(targets)
        except Exception:  # noqa: BLE001 - 掃除の失敗で Bot を止めない
            logger.exception("起動時の孤児掃除に失敗しました（次の再接続で再試行します）")
            return
        if self._cleanup_retry_guilds:
            return  # 点検できなかったギルドが残っている（次の再接続でやり直す）
        self._startup_done = True

    async def sync_orphans(self, guilds: list[discord.Guild] | None = None) -> dict[str, int]:
        """起動時に DB の部屋を点検し、孤児を掃除する（戻り値は件数）。"""
        targets = guilds if guilds is not None else list(self.bot.guilds)
        removed = 0
        kept = 0
        for guild in targets:
            try:
                settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
                rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
            except Exception:  # noqa: BLE001 - 1 ギルドの失敗で残りの掃除を止めない
                # 読めなかったギルドは、次の再接続でこのギルドだけやり直す。
                logger.exception("孤児掃除の準備に失敗しました guild=%s（次の再接続で再試行します）", guild.id)
                self._cleanup_retry_guilds.add(guild.id)
                continue
            self._cleanup_retry_guilds.discard(guild.id)
            for room in rooms:
                try:
                    async with self._room_lock(room.channel_id):
                        state, live = await self.lookup_voice_channel(guild, room.channel_id)
                        if state is ChannelLookup.UNKNOWN:
                            # 取得できなかっただけで、実在するチャンネルかもしれない。記録は消さない。
                            logger.warning(
                                "孤児かどうか確認できないため記録を残します guild=%s channel=%s",
                                guild.id,
                                room.channel_id,
                            )
                            kept += 1
                            continue
                        if state is ChannelLookup.MISSING:
                            await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                            self.forget_all_arrivals(room.channel_id)
                            await self.delete_panel(guild, room)
                            removed += 1
                            continue
                        members = self.human_members(live)
                        if members:
                            if room.owner_id not in {member.id for member in members}:
                                updated = await self.reassign_owner_if_needed(guild, room, members)
                                if updated is not None:
                                    # 起動時に譲ったときも、パネルを新しい部屋主で更新する。
                                    await self.refresh_panel(guild, updated, channel=live)
                            kept += 1
                            continue
                        # 設定が無い（削除済み）なら、記録だけ残った 0 人の部屋は junk として消す。
                        if settings.configured and not settings.cleanup_on_startup:
                            kept += 1
                            continue
                        if self.created_after_startup(room):
                            # 起動後に作られた部屋は、退出時に残す設定（`delete_when_empty=False`）を尊重する。
                            kept += 1
                            continue
                        if await self.delete_empty_room(guild, room, reason="自動ボイスチャンネル: 起動時の孤児掃除"):
                            removed += 1
                        else:
                            kept += 1
                except Exception:  # noqa: BLE001 - 1 室の失敗で残りの掃除を止めない
                    logger.exception("孤児掃除に失敗しました guild=%s channel=%s", guild.id, room.channel_id)
                    kept += 1
        if removed:
            logger.info("自動ボイスチャンネルの孤児を掃除しました removed=%s kept=%s", removed, kept)
        return {"removed": removed, "kept": kept}

    def created_after_startup(self, room: tempvoice_service.TempRoom) -> bool:
        """起動時の掃除を始めたあとに作られた部屋か（再試行の空室削除から外す）。"""
        if self._startup_started_at is None:
            return False
        try:
            created = datetime.fromisoformat(room.created_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)  # 古い記録はタイムゾーン無し（UTC として扱う）
            return created > self._startup_started_at
        except (TypeError, ValueError):
            return False
