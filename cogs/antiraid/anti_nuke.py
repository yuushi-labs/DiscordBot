"""Anti-Nuke（監査ログの危険操作を検知し、実行者から危険権限ロールを剥離してタイムアウト）。"""

from __future__ import annotations

import logging
import time
from datetime import timedelta

import discord
from discord.ext import commands

from cogs.ui import error_embed, private_log_channel_problem
from services import antinuke, detections, moderation, tuning
from services.guild_settings import get_settings

from .base import AntiRaidBase
from .constants import _AUDIT_ACTIONS
from .helpers import _diff_map, _permission_map

logger = logging.getLogger(__name__)


class AntiNukeMixin(AntiRaidBase):
    """監査ログの危険操作（チャンネル/ロール削除・BAN/Kick・管理者付与）の検知と処置。"""

    # -- アンチ Nuke --------------------------------------------------------
    def _admin_granted(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> bool:
        if entry.action is not discord.AuditLogAction.member_role_update:
            return False
        before = {role.id for role in (entry.before.roles or [])} if entry.before else set()
        after = {role.id for role in (entry.after.roles or [])} if entry.after else set()
        for role_id in after - before:
            role = guild.get_role(role_id)
            if role is not None and role.permissions.administrator:
                return True
        return False

    def _audit_action(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> str | None:
        action = _AUDIT_ACTIONS.get(entry.action)
        if action is not None:
            return action
        if entry.action is discord.AuditLogAction.member_role_update and self._admin_granted(entry, guild):
            return "admin_grant"
        if entry.action is discord.AuditLogAction.role_update:
            # ロール名だけの変更では差分に `permissions` が無い（discord.py は変更分だけを入れる）。
            # 権限の変更がある場合だけ、管理者権限の付与を「管理者付与」として検知する。
            before_permissions = getattr(entry.before, "permissions", None) if entry.before else None
            after_permissions = getattr(entry.after, "permissions", None) if entry.after else None
            if (
                before_permissions is not None
                and after_permissions is not None
                and antinuke.role_update_adds_administrator(_diff_map(before_permissions), _diff_map(after_permissions))
            ):
                return "admin_grant"
        return None

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        if entry.guild is None or entry.user_id is None:
            return
        if self.bot.user is not None and entry.user_id == self.bot.user.id:
            return
        guild = entry.guild
        # サーバー所有者は処罰できない（剥奪しても意味がなく、復旧もできない）。
        if entry.user_id == guild.owner_id:
            return
        member = guild.get_member(entry.user_id)
        settings = await get_settings(self.bot.db, guild.id)
        if member is not None:
            exempt = settings.exempt_role_set
            if exempt and any(role.id in exempt for role in member.roles):
                return

        action = self._audit_action(entry, guild)
        if action is None or not antinuke.is_dangerous(action):
            return

        key = (guild.id, entry.user_id, action)
        now = time.monotonic()
        if now - self._audit_cooldown.get(key, 0.0) < 60:
            return
        stamps = self._audit_counts[key]
        stamps.append(now)
        while stamps and now - stamps[0] > tuning.ANTINUKE_WINDOW_SECONDS:
            stamps.popleft()
        triggered, count = antinuke.should_trigger(action, list(stamps), now, tuning.ANTINUKE_WINDOW_SECONDS)
        if not triggered:
            return
        self._audit_cooldown[key] = now
        stamps.clear()

        action_taken = "dry_run"
        role_stripped = False
        timed_out = False
        if not settings.dry_run and member is None:
            action_taken = "failed"
        if not settings.dry_run and member is not None:
            try:
                safe_roles = [
                    role
                    for role in member.roles
                    if role.is_default() or antinuke.is_safe_role(_permission_map(role.permissions))
                ]
                await member.edit(roles=safe_roles, reason=f"Anti-Nuke: {action}")
                role_stripped = True
            except discord.HTTPException:
                logger.warning("Anti-Nuke の権限剥奪に失敗しました user=%s", entry.user_id)
            if role_stripped:
                try:
                    await member.timeout(timedelta(days=tuning.MAX_TIMEOUT_DAYS), reason=f"Anti-Nuke: {action}")
                    timed_out = True
                except discord.HTTPException:
                    logger.warning("Anti-Nuke のタイムアウトに失敗しました user=%s", entry.user_id)
                if timed_out:
                    await self._notify_punishment(
                        member,
                        action=moderation.ACTION_TIMEOUT,
                        rule="Anti-Nuke（サーバー破壊操作）",
                        detail=f"操作: {action}（{tuning.ANTINUKE_WINDOW_SECONDS} 秒以内に {count} 回）",
                        duration_text=f"{tuning.MAX_TIMEOUT_DAYS}日間",
                    )
            action_taken = antinuke.action_result(role_stripped=role_stripped, timed_out=timed_out)

        await detections.record(
            self.bot.db,
            guild_id=guild.id,
            user_id=entry.user_id,
            rule=f"antinuke:{action}",
            heat=float(count),
            action=action_taken,
            dry_run=settings.dry_run,
            channel_id=settings.log_channel_id,
        )
        if not settings.dry_run and role_stripped:
            # 実際に処置できたときだけ処罰履歴へ残す（ドライラン・失敗は残さない）。
            await moderation.record(
                self.bot.db,
                guild_id=guild.id,
                user_id=entry.user_id,
                moderator_id=None,
                action=moderation.ACTION_ANTINUKE,
                reason=f"Anti-Nuke: {action}（{antinuke.describe_action_result(action_taken)}）",
            )

        embed = error_embed(
            "🚨 Anti-Nuke 検知",
            f"実行者: <@{entry.user_id}>\n操作: `{action}`（{tuning.ANTINUKE_WINDOW_SECONDS} 秒以内に {count} 回）\n"
            f"動作: {antinuke.describe_action_result(action_taken)}",
        )
        await self._notify_owner(embed)
        if settings.log_channel_id is not None:
            channel = guild.get_channel(settings.log_channel_id)
            if isinstance(channel, discord.TextChannel):
                if problem := private_log_channel_problem(channel, guild, guild.me):
                    logger.warning("Anti-Nuke ログの送信を中止しました guild=%s: %s", guild.id, problem)
                else:
                    try:
                        await channel.send(embed=embed)
                    except discord.HTTPException:
                        logger.warning("Anti-Nuke ログの送信に失敗しました guild=%s", guild.id)

    async def _notify_owner(self, embed: discord.Embed) -> None:
        try:
            application = self.bot.application or await self.bot.application_info()
            owner = getattr(application, "owner", None)
            if owner is not None:
                await owner.send(embed=embed)
        except discord.HTTPException:
            logger.warning("オーナーへの DM 通知に失敗しました（ログチャンネルへ出力します）")
