"""不正な Bot 追加の監視（監査ログでの実行者特定・許可判定・Bot の停止と実行者への処置）。"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import discord

from cogs.ui import error_embed, field, private_log_channel_problem
from services import antinuke, bot_guard, detections, moderation, tuning
from services.guild_settings import GuildSettings, get_settings

from .base import AntiRaidBase
from .constants import _describe_guard_actions
from .helpers import _permission_map

logger = logging.getLogger(__name__)


class BotGuardMixin(AntiRaidBase):
    """不正な Bot 追加の監視（`anti_bot_add_enabled`）と、ガード共通の権限判定。"""

    # -- 不正な Bot 追加・外部 Bot/Webhook 監視 -----------------------------
    def _bot_has_permission(self, guild: discord.Guild, permission: str) -> bool:
        """Bot 自身がギルド全体の権限を持っているか（管理者は全権限を持つものとして扱う）。"""
        me = getattr(guild, "me", None)
        permissions = getattr(me, "guild_permissions", None)
        if permissions is None:
            return False
        return bool(getattr(permissions, "administrator", False) or getattr(permissions, permission, False))

    def _channel_permission(self, channel: Any, member: Any, permission: str) -> bool:
        """チャンネルでの実効権限（スレッドは親の上書きを含む）を持っているか。"""
        if channel is None or member is None:
            return False
        try:
            permissions = channel.permissions_for(member)
        except (AttributeError, TypeError):
            return False
        if permissions is None:
            return False
        return bool(getattr(permissions, "administrator", False) or getattr(permissions, permission, False))

    def _bot_can_act_on(self, member: Any, guild: discord.Guild) -> bool:
        """Bot がこのメンバーをキック・タイムアウトできる階層か。

        同じ position のロールは Discord が ID で順序を決めるため、position だけで比べず ID でも比べる。
        """
        me = getattr(guild, "me", None)
        if me is None:
            return False
        bot_top_role = getattr(me, "top_role", None)
        member_top_role = getattr(member, "top_role", None)
        if bot_top_role is None or member_top_role is None:
            return False
        return bot_guard.role_is_below_target(
            position=int(getattr(member_top_role, "position", 0)),
            role_id=int(getattr(member_top_role, "id", 0)),
            other_position=int(getattr(bot_top_role, "position", 0)),
            other_role_id=int(getattr(bot_top_role, "id", 0)),
        )

    async def _find_bot_add_audit_entry(
        self,
        guild: discord.Guild,
        bot_id: int,
        *,
        joined_at: datetime | None = None,
        delay: float | None = None,
        attempts: int | None = None,
    ) -> Any:
        """監査ログから、この Bot を追加した実行者を特定する。

        監査ログは反映が少し遅れるため、少し待ってから対象 ID の一致を数回まで確認する。
        **今回の参加時刻より前の記録**（再参加前の古い追加）は使わない。古い記録しか見えない
        あいだは再試行し、一致しなければ `None` を返す（推測で実行者を確定しない）。
        """
        wait = tuning.ANTIBOT_AUDIT_DELAY_SECONDS if delay is None else delay
        max_attempts = tuning.ANTIBOT_AUDIT_ATTEMPTS if attempts is None else attempts
        action = discord.AuditLogAction.bot_add
        now = datetime.now(UTC)
        reference = joined_at.astimezone(UTC) if joined_at is not None else now
        skew = timedelta(seconds=tuning.ANTIBOT_AUDIT_CLOCK_SKEW_SECONDS)
        for _attempt in range(max(1, max_attempts)):
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async for entry in guild.audit_logs(limit=10, action=action):
                    if entry.action is not action:
                        continue
                    target = getattr(entry, "target", None)
                    if target is None or getattr(target, "id", None) != bot_id:
                        continue
                    created = getattr(entry, "created_at", None)
                    if created is not None:
                        created = created.astimezone(UTC)
                        # 今回の参加より前の追加記録は、別のメンバーシップのもの。
                        if created < reference - skew:
                            continue
                        if abs((now - created).total_seconds()) > tuning.ANTIBOT_AUDIT_MAX_AGE_SECONDS:
                            continue
                    return getattr(entry, "user", None)
            except discord.Forbidden:
                logger.info("監査ログを読む権限がないため、Bot 追加の実行者を特定できません guild=%s", guild.id)
                return None
            except discord.HTTPException:
                logger.warning("監査ログの取得に失敗しました guild=%s", guild.id)
        return None

    async def _strip_dangerous_roles(
        self,
        member: discord.Member,
        guild: discord.Guild,
        settings: GuildSettings,
    ) -> tuple[list[int], str | None]:
        """再追加を行った実行者から、Bot より下位の危険権限ロールだけを剥離する。

        剥離したロール ID と、失敗した理由（対象が無いだけなら `None`）を返す。
        ロール一覧の丸ごと置き換え（`member.edit`）は他の変更を巻き戻すため使わず、
        対象のロールだけを `remove_roles` で外す。
        """
        me = getattr(guild, "me", None)
        bot_top_role = getattr(me, "top_role", None)
        if bot_top_role is None:
            return [], "Bot のロールを取得できないため、危険権限ロールを剥離できませんでした"
        protected = settings.admin_role_set | settings.exempt_role_set
        infos = [
            bot_guard.RoleInfo(
                role_id=role.id,
                position=role.position,
                is_default=role.is_default(),
                managed=role.managed,
                dangerous=not antinuke.is_safe_role(_permission_map(role.permissions)),
                protected=role.id in protected,
            )
            for role in member.roles
        ]
        strip_ids = set(
            bot_guard.dangerous_role_ids_to_strip(
                infos,
                bot_position=int(getattr(bot_top_role, "position", 0)),
                bot_role_id=int(getattr(bot_top_role, "id", 0)),
            )
        )
        targets = [role for role in member.roles if role.id in strip_ids]
        if not targets:
            return [], None
        removed: list[int] = []
        failed: list[int] = []
        for role in targets:
            # ロールは 1 件ずつ外す（途中で失敗しても、外せた分は履歴に残す）。
            try:
                await member.remove_roles(role, reason="不正な Bot の再追加: 危険権限ロールの剥離")
            except discord.HTTPException:
                logger.warning("実行者の危険権限ロールを剥離できませんでした user=%s role=%s", member.id, role.id)
                failed.append(role.id)
            else:
                removed.append(role.id)
        if failed and removed:
            return sorted(removed), f"危険権限ロールの一部（{len(failed)} 件）を剥離できませんでした"
        if failed:
            return [], "実行者の危険権限ロールを剥離できませんでした"
        return sorted(removed), None

    async def _send_guard_log(
        self,
        guild: discord.Guild,
        settings: GuildSettings,
        embed: discord.Embed,
    ) -> bool:
        """不正 Bot・Webhook の検知を管理ログへ送る（解除ボタンは付けない）。"""
        if settings.log_channel_id is None:
            return False
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return False
        if problem := private_log_channel_problem(channel, guild, guild.me):
            logger.warning("不正 Bot・Webhook 検知のログ送信を中止しました guild=%s: %s", guild.id, problem)
            return False
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("不正 Bot・Webhook 検知のログ送信に失敗しました guild=%s", guild.id)
            return False
        return True

    async def _apply_actor_action(
        self,
        actor_member: discord.Member,
        *,
        repeat: bool,
        settings: GuildSettings,
        performed: list[str],
        failed: list[str],
    ) -> None:
        """Bot を追加した実行者へタイムアウト（再追加なら危険権限ロール剥離）を行う。"""
        desired_until = datetime.now(UTC) + timedelta(minutes=tuning.ANTIBOT_ACTOR_TIMEOUT_MINUTES)
        existing_until = getattr(actor_member, "timed_out_until", None)
        if existing_until is not None and existing_until > desired_until:
            # すでに長いタイムアウトがかかっている場合、短い期限で上書きしない。
            failed.append("実行者はすでに長いタイムアウト中のため、タイムアウトは変更しませんでした")
        else:
            try:
                await actor_member.timeout(
                    timedelta(minutes=tuning.ANTIBOT_ACTOR_TIMEOUT_MINUTES),
                    reason="不正な Bot の追加",
                )
                performed.append("actor_timeout")
            except discord.HTTPException:
                failed.append("実行者のタイムアウトに失敗しました")
        if repeat:
            stripped, strip_failure = await self._strip_dangerous_roles(actor_member, actor_member.guild, settings)
            if stripped:
                performed.append("role_strip")
            if strip_failure:
                failed.append(strip_failure)
        if "actor_timeout" in performed:
            await self._notify_punishment(
                actor_member,
                action=moderation.ACTION_TIMEOUT,
                rule="不正な Bot の追加",
                duration_text=f"{tuning.ANTIBOT_ACTOR_TIMEOUT_MINUTES}分間",
            )
            await moderation.record(
                self.bot.db,
                guild_id=actor_member.guild.id,
                user_id=actor_member.id,
                moderator_id=None,
                action=moderation.ACTION_TIMEOUT,
                reason="不正な Bot の追加（Anti-Bot Add）",
                expires_at=moderation.expiry_after(tuning.ANTIBOT_ACTOR_TIMEOUT_MINUTES * 60),
            )

    async def _handle_bot_join(self, member: discord.Member) -> None:
        """`anti_bot_add_enabled` が ON のギルドで、許可外の Bot 追加を段階的に止める。

        実行者がオーナー・管理者・管理者/Mod ロール・除外ロールなら正規の追加として通す。
        実行者の特定は監査ログの対象 ID 一致だけで行い、特定できなければ Bot だけを止める。
        ドライランでも同じ判定で「本番なら何をするか」を組み立ててログに出す。
        """
        guild = member.guild
        if self.bot.user is not None and member.id == self.bot.user.id:
            return
        settings = await get_settings(self.bot.db, guild.id)
        if member.id in settings.allowed_bot_id_set or not settings.anti_bot_add_enabled:
            return

        actor = await self._find_bot_add_audit_entry(
            guild,
            member.id,
            joined_at=getattr(member, "joined_at", None),
        )
        actor_id = getattr(actor, "id", None) if actor is not None else None
        # 自 Bot が追加した Bot は対象外（自分自身を処置しようとしない）。
        if self.bot.user is not None and actor_id == self.bot.user.id:
            return
        # 監査ログを待つ間に設定が変わっていたら、最新の設定で判断し直す（古い判定で処置しない）。
        settings = await get_settings(self.bot.db, guild.id)
        if member.id in settings.allowed_bot_id_set or not settings.anti_bot_add_enabled:
            return

        actor_member = guild.get_member(actor_id) if actor_id is not None else None
        actor_permissions = getattr(actor_member, "guild_permissions", None)
        trusted = bot_guard.is_trusted_actor(
            actor_id=actor_id,
            guild_owner_id=getattr(guild, "owner_id", None),
            has_manage_guild=bool(actor_permissions is not None and actor_permissions.manage_guild),
            has_administrator=bool(actor_permissions is not None and actor_permissions.administrator),
            role_ids=[role.id for role in getattr(actor_member, "roles", [])],
            admin_role_ids=settings.admin_role_set,
            exempt_role_ids=settings.exempt_role_set,
        )
        if trusted:
            logger.info("正規の Bot 追加として許可しました guild=%s bot=%s actor=%s", guild.id, member.id, actor_id)
            return

        prior = await bot_guard.count_events(
            self.bot.db,
            guild_id=guild.id,
            kind=bot_guard.KIND_BOT_ADD,
            target_id=member.id,
            window_hours=tuning.ANTIBOT_REPEAT_WINDOW_HOURS,
        )
        repeat = prior > 0
        owner_id = getattr(guild, "owner_id", None)
        dry_run = settings.dry_run
        # 実行できる処置の計画（ドライランの表示にも同じ判定を使う）。
        can_stop_bot = self._bot_can_act_on(member, guild)
        can_ban = self._bot_has_permission(guild, "ban_members")
        actor_actable = actor_member is not None and actor_id != owner_id and self._bot_can_act_on(actor_member, guild)
        planned: list[str] = []
        blockers: list[str] = []
        if not can_stop_bot:
            blockers.append("Bot を停止できません（Bot の階層・権限が不足）")
        else:
            planned.append("bot_ban" if repeat and can_ban else "bot_kick")
        if planned:
            if actor_id is None:
                blockers.append("実行者を特定できませんでした（Bot のみ停止）")
            elif actor_id == owner_id:
                blockers.append("実行者はサーバー所有者のため処置しません")
            elif actor_member is None:
                blockers.append("実行者のメンバー情報を取得できませんでした（Bot のみ停止）")
            elif not actor_actable:
                blockers.append("実行者を処置できません（Bot の階層が不足）")
            else:
                planned.append("actor_timeout")
                if repeat:
                    planned.append("role_strip")

        performed: list[str] = []
        failed: list[str] = []
        if dry_run:
            action = "dry_run"
        else:
            stopped = False
            if can_stop_bot:
                if repeat and can_ban:
                    try:
                        await member.ban(reason="不正な Bot の再追加", delete_message_days=0)
                        performed.append("bot_ban")
                        stopped = True
                        await moderation.record(
                            self.bot.db,
                            guild_id=guild.id,
                            user_id=member.id,
                            moderator_id=None,
                            action=moderation.ACTION_BAN,
                            reason="許可外の Bot の再追加（Anti-Bot Add）",
                        )
                    except discord.HTTPException:
                        failed.append("Bot の BAN に失敗しました（キックで代用）")
                if not stopped:
                    try:
                        await member.kick(reason="許可外の Bot 追加")
                        performed.append("bot_kick")
                        stopped = True
                        await moderation.record(
                            self.bot.db,
                            guild_id=guild.id,
                            user_id=member.id,
                            moderator_id=None,
                            action=moderation.ACTION_KICK,
                            reason="許可外の Bot 追加（Anti-Bot Add）",
                        )
                    except discord.HTTPException:
                        failed.append("Bot のキックに失敗しました（未処置）")
            if stopped and actor_actable and actor_member is not None:
                await self._apply_actor_action(
                    actor_member,
                    repeat=repeat,
                    settings=settings,
                    performed=performed,
                    failed=failed,
                )
            action = "+".join(performed) if performed else "failed"
            await bot_guard.record_event(
                self.bot.db,
                guild_id=guild.id,
                kind=bot_guard.KIND_BOT_ADD,
                target_id=member.id,
                actor_id=actor_id,
                channel_id=settings.log_channel_id,
                detail=action,
            )

        detection_action = "dry_run:" + "+".join(planned) if dry_run and planned else action
        await detections.record(
            self.bot.db,
            guild_id=guild.id,
            user_id=member.id,
            rule="antibot:bot_add",
            heat=0.0,
            action=detection_action,
            dry_run=dry_run,
            channel_id=settings.log_channel_id,
        )
        title = "🤖 不正な Bot 追加を検知（お試し監視）" if dry_run else "🤖 不正な Bot 追加を検知"
        embed = error_embed(title, f"Bot: {member.mention}（{discord.utils.escape_markdown(str(member))}）")
        field(
            embed,
            "実行者",
            f"<@{actor_id}>" if actor_id is not None else "不明（監査ログから特定できません）",
            inline=True,
        )
        field(embed, "再追加", "あり" if repeat else "なし", inline=True)
        field(
            embed,
            "Bot の停止",
            "BAN" if "bot_ban" in performed else ("キック" if "bot_kick" in performed else "なし"),
            inline=True,
        )
        field(
            embed,
            "動作",
            f"本番なら: {_describe_guard_actions(planned)}" if dry_run else _describe_guard_actions(performed),
            inline=False,
        )
        notes: list[str] = []
        for note in blockers + failed:
            if note not in notes:
                notes.append(note)
        if notes:
            field(embed, "未実行・失敗", "\n".join(notes), inline=False)
        await self._send_guard_log(guild, settings, embed)
