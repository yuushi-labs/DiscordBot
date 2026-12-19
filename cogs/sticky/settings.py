"""設定の表示・保存と、設定変更の監査記録。"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord.ext import commands

from cogs.ui import error_embed, field, info_embed
from services import logging as audit_service
from services import sticky as sticky_service

from .base import StickyBase

logger = logging.getLogger(__name__)


class SettingsMixin(StickyBase):
    """`/sticky status` の Embed と、設定の保存・監査記録。"""

    def _status_embed(
        self,
        config: sticky_service.StickyConfig,
        stickies: list[sticky_service.StickyMessage],
    ) -> discord.Embed:
        embed = info_embed(
            "📌 スティッキーメッセージ（sticky）",
            "チャンネルの下部に残る固定メッセージです（既定 OFF）。",
        )
        field(embed, "状態", "ON（新着のたびに貼り直します）" if config.enabled else "OFF（何もしません）")
        field(embed, "デバウンス", f"{config.debounce_seconds} 秒")
        field(embed, "再投稿間隔の下限", f"{config.min_interval_seconds} 秒")
        paused = sum(1 for sticky in stickies if sticky.paused)
        field(embed, "登録チャンネル", f"{len(stickies)} 件（一時停止 {paused} 件）")
        if config.updated_at:
            who = f"<@{config.updated_by}>" if config.updated_by else "不明"
            field(embed, "最終変更", f"{config.updated_at}\n{who}", inline=False)
        return embed

    async def _show_status(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        state = await self._guild_state(ctx.guild.id, fresh=True)
        await self._reply(ctx, self._status_embed(state.config, list(state.stickies.values())))

    async def _save(self, ctx: commands.Context, **fields: Any) -> tuple[sticky_service.StickyConfig, dict] | None:
        if ctx.guild is None:
            return None
        try:
            config, changes = await sticky_service.save_config(
                self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
            )
        except ValueError as exc:
            await self._reply(ctx, error_embed("設定を保存できませんでした", str(exc)))
            return None
        self.forget_guild(ctx.guild.id)
        if changes:
            await self._record_settings_change(ctx, changes)
        return config, changes

    def _describe_changes(self, changes: dict[str, dict[str, Any]]) -> list[str]:
        return [sticky_service.describe_change(key, values) for key, values in changes.items()]

    async def _record_settings_change(self, ctx: commands.Context, changes: dict[str, dict[str, Any]]) -> None:
        """設定変更を監査記録に残す（詳細監査ログが OFF のギルドでは書き込まない）。"""
        if ctx.guild is None:
            return
        try:
            config = await audit_service.get_config(self.bot.db, ctx.guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="settings_update",
                    actor_id=ctx.author.id,
                    actor_name=str(ctx.author),
                    detail={"changes": self._describe_changes(changes)},
                ),
            )
        except Exception:
            logger.exception("スティッキー設定の変更を監査記録に残せませんでした guild=%s", ctx.guild.id)
