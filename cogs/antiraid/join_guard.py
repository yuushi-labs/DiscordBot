"""アンチレイド（参加急増・JoinGate による新規/不審アカウントの隔離・タイムアウト）。"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

import discord
from discord.ext import commands

from cogs.ui import field, warning_embed
from services import detections, moderation, raid, tuning
from services.guild_settings import get_settings

from .base import AntiRaidBase

logger = logging.getLogger(__name__)


class RaidMixin(AntiRaidBase):
    """参加イベント（`on_member_join`）でのレイド・JoinGate 判定。"""

    # -- アンチレイド -------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            await self._handle_bot_join(member)
            return
        settings = await get_settings(self.bot.db, member.guild.id)
        exempt = settings.exempt_role_set
        if exempt and any(role.id in exempt for role in member.roles):
            return
        now = time.monotonic()
        joins = self._joins[member.guild.id]
        joins.append(now)
        while joins and now - joins[0] > tuning.RAID_JOIN_WINDOW_SECONDS:
            joins.popleft()

        is_raid = raid.is_raid(list(joins), now)
        age_days = (datetime.now(UTC) - member.created_at).total_seconds() / 86400
        reasons = raid.join_gate_reasons(age_days, member.avatar is not None, str(member))
        if not is_raid and not reasons:
            return
        # 設定取得中に自動ロールが付与された場合も、判定前に除外する。
        exempt = settings.exempt_role_set
        if exempt and any(role.id in exempt for role in member.roles):
            return

        rule = "raid" if is_raid else "join_gate"
        action = "quarantine" if settings.quarantine_role_id else "timeout"
        applied = True
        history_action: str | None = None
        expires_at: str | None = None
        if not settings.dry_run:
            try:
                if settings.quarantine_role_id:
                    applied_kind = await self._quarantine(member, settings)
                    if applied_kind == "timeout":
                        action = "timeout"
                        history_action = moderation.ACTION_TIMEOUT
                        expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
                    else:
                        history_action = moderation.ACTION_QUARANTINE
                else:
                    await member.timeout(
                        timedelta(minutes=tuning.TIMEOUT_MINUTES), reason="JoinGate: 新規/不審アカウント"
                    )
                    history_action = moderation.ACTION_TIMEOUT
                    expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
            except discord.HTTPException:
                logger.warning("JoinGate の処置に失敗しました user=%s", member.id)
                applied = False
            else:
                # 成功した自動処置だけを処罰履歴へ残す。
                if history_action is not None:
                    await self._notify_punishment(
                        member,
                        action=history_action,
                        rule="JoinGate（参加ゲート）" if rule == "join_gate" else "参加急増（レイド）",
                        detail="\n".join(reasons) or "短時間の参加急増",
                        duration_text=(
                            f"{tuning.TIMEOUT_MINUTES}分間" if history_action == moderation.ACTION_TIMEOUT else None
                        ),
                    )
                    await moderation.record(
                        self.bot.db,
                        guild_id=member.guild.id,
                        user_id=member.id,
                        moderator_id=None,
                        action=history_action,
                        reason="JoinGate: レイド参加" if rule == "raid" else "JoinGate: 新規/不審アカウント",
                        expires_at=expires_at,
                    )

        detection_id = await detections.record(
            self.bot.db,
            guild_id=member.guild.id,
            user_id=member.id,
            rule=rule,
            heat=0.0,
            action=action if applied else "failed",
            dry_run=settings.dry_run,
            channel_id=settings.log_channel_id,
        )
        embed = warning_embed(
            "🚨 参加ゲート検知（お試し監視）" if settings.dry_run else "🚨 参加ゲート検知",
            f"対象: {member.mention}（{member}）",
        )
        field(embed, "判定", "参加急増（レイド）" if is_raid else "不審なアカウント", inline=False)
        field(embed, "理由", "\n".join(reasons) or "短時間の参加急増", inline=False)
        field(
            embed,
            "動作",
            "処罰せずログのみ"
            if settings.dry_run
            else (f"処置: `{action}`" if applied else "処置に失敗しました（未処置）"),
            inline=False,
        )
        await self._send_alert(
            member.guild,
            settings,
            embed,
            {"detection_id": detection_id, "user_id": member.id, "stage": action if applied else "failed"},
        )
