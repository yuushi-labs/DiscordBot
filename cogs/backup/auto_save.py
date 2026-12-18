"""定期自動保存のループ（期限が来たギルドだけを保存する）。"""

from __future__ import annotations

import logging

import discord
from discord.ext import commands, tasks

from cogs.ui import snapshot_payload, tempvoice_room_ids, warning_embed
from services import backup as backup_service

from .audit import audit_event
from .base import BackupMixinBase
from .constants import AUTO_CHECK_HOURS
from .formatting import _safe_text

logger = logging.getLogger(__name__)


class AutoSaveMixin(BackupMixinBase):
    """定期自動保存のループと、その結果の監査記録。"""

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.auto_save_loop.is_running():
            self.auto_save_loop.start()

    @tasks.loop(hours=AUTO_CHECK_HOURS)
    async def auto_save_loop(self) -> None:
        """期限が来たギルドの自動保存を 1 時間おきに確認する（保存可否はギルド設定）。"""
        try:
            due = await backup_service.due_guilds(self.bot.db)
        except Exception:
            logger.exception("自動保存の期限を確認できませんでした")
            return
        for guild_id in due:
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.unavailable:
                # Bot が抜けたギルドの設定は残る（再参加したら再開できる）。触らない。
                continue
            try:
                payload = snapshot_payload(guild, exclude_channel_ids=await tempvoice_room_ids(self.bot.db, guild.id))
                result = await backup_service.create_auto_snapshot(self.bot.db, guild_id=guild.id, payload=payload)
            except Exception:
                logger.exception("自動保存に失敗しました guild=%s", guild.id)
                continue
            if result.status == backup_service.AUTO_CREATED and result.backup is not None:
                logger.info("構成バックアップを自動保存しました guild=%s id=%s", guild.id, result.backup.id)
            elif result.status in (backup_service.AUTO_BLOCKED, backup_service.AUTO_TOO_LARGE):
                logger.warning("自動保存を見送りました guild=%s status=%s", guild.id, result.status)
            await self._record_auto_result(guild, result)

    @auto_save_loop.before_loop
    async def before_auto_save_loop(self) -> None:
        await self.bot.wait_until_ready()

    # -- 監査ログ -------------------------------------------------------------
    async def _record_auto_result(self, guild: discord.Guild, result: backup_service.AutoSaveResult) -> None:
        if result.status == backup_service.AUTO_CREATED and result.backup is not None:
            backup = result.backup
            await audit_event(
                self.bot,
                guild,
                "backup_auto_saved",
                actor_id=self.bot.user.id if self.bot.user else None,
                actor_name=str(self.bot.user) if self.bot.user else None,
                detail={
                    "backup_id": backup.id,
                    "roles": backup.role_count,
                    "channels": backup.channel_count,
                    "size": backup.size_bytes,
                },
            )
            return
        if result.status not in (backup_service.AUTO_BLOCKED, backup_service.AUTO_TOO_LARGE):
            # 変更なし（保存しない）・OFF は通知しない（毎時うるさくなるため）。
            return
        await audit_event(
            self.bot,
            guild,
            "backup_auto_skipped",
            actor_id=self.bot.user.id if self.bot.user else None,
            actor_name=str(self.bot.user) if self.bot.user else None,
            detail={"status": result.status, "reason": result.reason},
            notify=warning_embed(
                "🕒 定期自動保存を見送りました",
                f"サーバー「{_safe_text(guild.name)}」の構成バックアップを自動保存できませんでした。\n\n"
                f"{result.reason or ''}\n\n"
                "`/backup list` と `/backup auto status` で状態を確認できます。",
            ),
        )
