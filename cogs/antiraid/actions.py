"""段階的処置（警告・タイムアウト・隔離・キック・BAN）と隔離ロールの付与。"""

from __future__ import annotations

import logging
from datetime import timedelta

import discord

from cogs.ui import role_channel_overwrite_problem, role_hierarchy_problem, role_is_dangerous, warning_embed
from services import heat, moderation, tuning
from services.guild_settings import GuildSettings

from .base import AntiRaidBase
from .constants import _DM_STAGES, _STAGE_ACTIONS, _STAGE_LABELS

logger = logging.getLogger(__name__)


class ActionMixin(AntiRaidBase):
    """隔離ロールの付与と、Heat の段階に応じた処置の実行。"""

    async def _quarantine(self, member: discord.Member, settings: GuildSettings) -> str:
        """隔離ロールを付与する。ロールが無い/消えている場合はタイムアウトで代用し、実際の処置を返す。"""
        guild = member.guild
        role_id = settings.quarantine_role_id
        if role_id and (role_id in settings.admin_role_set or role_id in settings.exempt_role_set):
            # 設定の重なりが後から生じた場合（旧データ・手動編集）は隔離ロールとして使わない。
            logger.warning(
                "隔離ロールが管理者/除外ロールと重なっているため、タイムアウトで代用します: guild=%s", guild.id
            )
            role_id = None
        if role_id:
            role = guild.get_role(role_id)
            # 設定後に権限が変わった・Bot より上へ移動した隔離ロールは使わない（付与直前の再検証）。
            if role is not None and (
                role_hierarchy_problem(guild, role) is not None
                or role_is_dangerous(role)
                or role_channel_overwrite_problem(guild, role) is not None
            ):
                logger.warning(
                    "隔離ロールが危険な権限を持つか Bot より上にあるため、タイムアウトで代用します: guild=%s role=%s",
                    guild.id,
                    role_id,
                )
                role = None
            if role is not None:
                # ロールを付けるだけでは既存チャンネルで投稿できてしまうため、各チャンネルに拒否上書きを入れる。
                for channel in guild.text_channels:
                    try:
                        overwrite = channel.overwrites_for(role)
                        for name in tuning.QUARANTINE_DENY_PERMISSIONS:
                            setattr(overwrite, name, False)
                        await channel.set_permissions(role, overwrite=overwrite, reason="荒らし対策: 隔離")
                    except discord.HTTPException:
                        logger.warning("隔離の権限上書きに失敗しました channel=%s", channel.id)
                await member.add_roles(role, reason="荒らし対策: 隔離")
                return "quarantine"
        await member.timeout(
            timedelta(minutes=tuning.TIMEOUT_MINUTES), reason="荒らし対策: 隔離（ロール未設定のためタイムアウト）"
        )
        return "timeout"

    async def _apply_action(
        self,
        message: discord.Message,
        member: discord.Member,
        settings: GuildSettings,
        stage: heat.Stage,
        *,
        rule: str = "",
        detail: str = "",
        notice: str | None = None,
    ) -> str | None:
        """段階的処置を実行し、実際に行った処置名を返す（失敗は `None`）。

        隔離ロールが使えずタイムアウトで代用した場合は `timeout` を返す
        （検知記録・通知も実際の処置にそろえる）。成功した処置は履歴にも残す。
        """
        assert message.guild is not None
        deleted = True
        try:
            await message.delete()
        except discord.NotFound:
            deleted = True  # すでに削除済みなら目的は達成している
        except discord.HTTPException:
            deleted = False
            logger.warning("スパムメッセージを削除できませんでした message=%s", message.id)

        if stage is heat.Stage.DELETE:
            # 削除できなかったのに「削除で処置した」と記録・通知しない。
            return "delete" if deleted else None

        reason = f"荒らし対策: {_STAGE_LABELS.get(stage, stage)}"
        action = str(stage)  # 実際の処置名（隔離→タイムアウトの代用で変わる）
        action_key = _STAGE_ACTIONS.get(stage)
        if stage is heat.Stage.TIMEOUT:
            duration_text: str | None = f"{tuning.TIMEOUT_MINUTES}分間"
        elif stage is heat.Stage.QUARANTINE and not settings.quarantine_role_id:
            # 隔離ロール未設定のときはタイムアウトで代用する。
            duration_text = f"{tuning.TIMEOUT_MINUTES}分間"
        else:
            duration_text = None
        # Kick / BAN は追放後には DM を送れないため、実行前に伝える。
        if stage in _DM_STAGES and stage in (heat.Stage.KICK, heat.Stage.BAN):
            assert action_key is not None
            # 実行前の通知なので「受けました」と断定しない（失敗する可能性がある）。
            await self._notify_punishment(
                member,
                action=action_key,
                rule=rule,
                detail=detail,
                duration_text=duration_text,
                upcoming=True,
            )
        expires_at = None
        try:
            if stage is heat.Stage.WARN:
                await message.channel.send(
                    embed=warning_embed(
                        "警告",
                        notice or f"{member.mention} スパム行為を検知しました。繰り返すと処置が強くなります。",
                    )
                )
            elif stage is heat.Stage.TIMEOUT:
                await member.timeout(timedelta(minutes=tuning.TIMEOUT_MINUTES), reason=reason)
                expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
            elif stage is heat.Stage.QUARANTINE:
                applied_kind = await self._quarantine(member, settings)
                if applied_kind == "timeout":
                    # 隔離ロールが無い/消えている場合は実際の処置（タイムアウト）で記録・通知する。
                    action = str(heat.Stage.TIMEOUT)
                    action_key = moderation.ACTION_TIMEOUT
                    duration_text = f"{tuning.TIMEOUT_MINUTES}分間"
                    expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
            elif stage is heat.Stage.KICK:
                await member.kick(reason=reason)
            elif stage is heat.Stage.BAN:
                await member.ban(reason=reason)
        except discord.HTTPException:
            logger.warning("段階的処置に失敗しました user=%s stage=%s", member.id, stage)
            return None

        if stage in _DM_STAGES and stage not in (heat.Stage.KICK, heat.Stage.BAN):
            assert action_key is not None
            # タイムアウト・隔離は処置できたことを確かめてから伝える。
            await self._notify_punishment(
                member, action=action_key, rule=rule, detail=detail, duration_text=duration_text
            )

        if action_key is not None:
            await moderation.record(
                self.bot.db,
                guild_id=message.guild.id,
                user_id=member.id,
                moderator_id=None,
                action=action_key,
                reason=reason,
                expires_at=expires_at,
                message_id=message.id,
            )
        return action
