"""荒らし対策 Cog の共通通知（検知ログの送信・処罰内容の DM・招待コードの取得）。"""

from __future__ import annotations

import logging
import time
from typing import Any

import discord

from cogs.ui import private_log_channel_problem, warning_embed
from services import punishment_notice, view_state
from services.guild_settings import GuildSettings

from .base import AntiRaidBase
from .views_release import DetectionReleaseView

logger = logging.getLogger(__name__)


class NotificationMixin(AntiRaidBase):
    """処罰 DM・検知ログ送信・自サーバーの招待コード取得。"""

    async def _notify_punishment(
        self,
        member: discord.Member,
        *,
        action: str,
        rule: str,
        detail: str | None = None,
        duration_text: str | None = None,
        upcoming: bool = False,
    ) -> bool:
        """処罰内容を対象メンバーへ DM で伝える（DM 拒否などでも処置は続行する）。"""
        guild_name = getattr(getattr(member, "guild", None), "name", "") or "サーバー"
        notice = punishment_notice.build_notice(
            guild_name=guild_name,
            action=action,
            rule=rule,
            detail=detail,
            duration_text=duration_text,
            upcoming=upcoming,
        )
        try:
            await member.send(
                embed=warning_embed(notice.title, notice.description),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.info("処罰の DM を送れませんでした user=%s action=%s", getattr(member, "id", 0), action)
            return False
        return True

    # -- 共通 ---------------------------------------------------------------
    async def _send_alert(
        self,
        guild: discord.Guild,
        settings: GuildSettings,
        embed: discord.Embed,
        payload: dict[str, Any],
    ) -> None:
        if settings.log_channel_id is None:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        # 検知ログには投稿者・本文が入る。公開チャンネルへは送らない（解除ボタンも置かない）。
        if problem := private_log_channel_problem(channel, guild, guild.me):
            logger.warning("検知ログの送信を中止しました guild=%s: %s", guild.id, problem)
            return
        try:
            message = await channel.send(embed=embed, view=DetectionReleaseView(self))
        except discord.HTTPException:
            logger.warning("検知ログの送信に失敗しました guild=%s", guild.id)
            return
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind="detection_alert",
            payload=payload,
        )

    async def _send_notice(self, guild: discord.Guild, settings: GuildSettings, embed: discord.Embed) -> bool:
        """検知ログへ View なしで通知する（複数人のクラスタ通知など、解除ボタンを持たせないもの）。"""
        if settings.log_channel_id is None:
            return False
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return False
        if problem := private_log_channel_problem(channel, guild, guild.me):
            logger.warning("検知ログへの通知を中止しました guild=%s: %s", guild.id, problem)
            return False
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("検知ログへの通知に失敗しました guild=%s", guild.id)
            return False
        return True

    async def _own_invite_codes(self, guild: discord.Guild) -> tuple[set[str], bool]:
        """自サーバーの招待コード（5 分キャッシュ）と、一覧を取得できたか。

        取得に失敗したときはバニティ URL だけの不完全な集合になる。招待コードを
        「自サーバーのものではない」と決めつけないよう、呼び出し側は 2 つ目の戻り値を見る。
        """
        cached = self._invite_cache.get(guild.id)
        now = time.monotonic()
        if cached is not None and now - cached[0] < 300:
            return cached[1], cached[2]
        codes: set[str] = set()
        if guild.vanity_url_code:
            codes.add(guild.vanity_url_code)
        verified = True
        try:
            for invite in await guild.invites():
                codes.add(invite.code)
        except discord.HTTPException:
            verified = False
            logger.debug("招待一覧を取得できませんでした guild=%s", guild.id)
        self._invite_cache[guild.id] = (now, codes, verified)
        return codes, verified
