"""荒らし対策: Heat 式アンチスパム・アンチレイド（JoinGate / `/panic`）・Anti-Nuke。"""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from cogs.ui import (
    ensure_moderator,
    error_embed,
    field,
    info_embed,
    member_is_moderator,
    moderator_only,
    success_embed,
    warning_embed,
)
from services import antinuke, antispam, detections, heat, moderation, raid, tuning, view_state
from services.guild_settings import GuildSettings, get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

_AUDIT_ACTIONS = {
    discord.AuditLogAction.channel_delete: "channel_delete",
    discord.AuditLogAction.role_delete: "role_delete",
    discord.AuditLogAction.ban: "ban",
    discord.AuditLogAction.kick: "kick",
}


def _alert_embed(
    member: discord.Member,
    *,
    rule: str,
    total_heat: float,
    stage: str,
    dry_run: bool,
    detail: str = "",
) -> discord.Embed:
    title = "🚨 荒らし検知（お試し監視）" if dry_run else "🚨 荒らし検知"
    action = "処罰せずログのみ（本番ならこの段階を実行）" if dry_run else f"処置: `{stage}`"
    embed = warning_embed(title, f"対象: {member.mention}（{member}）")
    field(embed, "検知項目", rule, inline=True)
    field(embed, "Heat", f"{total_heat:.1f}", inline=True)
    field(embed, "段階", stage, inline=True)
    if detail:
        field(embed, "詳細", detail, inline=False)
    field(embed, "動作", action, inline=False)
    return embed


async def _restore_channels(guild: discord.Guild, previous: dict[str, Any]) -> int:
    restored = 0
    for channel_id, value in previous.items():
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
            continue
        try:
            await channel.set_permissions(guild.default_role, send_messages=value, reason="緊急ロックダウン解除")
            restored += 1
        except discord.HTTPException:
            logger.warning("チャンネル権限の復元に失敗しました channel=%s", channel_id)
    return restored


class DetectionReleaseView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="誤検知として解除", style=discord.ButtonStyle.secondary, custom_id="antiraid:alert:release"
    )
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await view_state.get(self.bot.db, interaction.message.id)
        if state is None or state.kind != "detection_alert":
            await interaction.response.send_message(
                embed=error_embed("解除できません", "この検知ログの情報が見つかりません。"), ephemeral=True
            )
            return
        detection_id = int(state.payload["detection_id"])
        user_id = int(state.payload["user_id"])
        released = await detections.mark_released(self.bot.db, detection_id, interaction.user.id)
        if not released:
            await interaction.response.send_message(
                embed=info_embed("解除済みです", "この検知はすでに解除されています。"), ephemeral=True
            )
            return

        member = interaction.guild.get_member(user_id)
        if member is not None:
            settings = await get_settings(self.bot.db, interaction.guild.id)
            try:
                if member.is_timed_out():
                    await member.timeout(None, reason=f"誤検知のため解除（{interaction.user.id}）")
                role_id = settings.quarantine_role_id
                if role_id and member.get_role(role_id) is not None:
                    role = interaction.guild.get_role(role_id)
                    if role is not None:
                        await member.remove_roles(role, reason="誤検知のため解除")
            except discord.HTTPException:
                logger.warning("誤検知解除の処置に失敗しました user=%s", user_id)

        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=success_embed("誤検知として解除しました", f"対象: <@{user_id}> の処置を解除しました。"),
            view=None,
        )


class PanicPanelView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="緊急ロックダウンを解除", style=discord.ButtonStyle.success, custom_id="antiraid:panic:off"
    )
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await view_state.get(self.bot.db, interaction.message.id)
        if state is None or state.kind != "panic_panel":
            await interaction.response.send_message(
                embed=error_embed("解除できません", "このパネルの状態が見つかりません。"), ephemeral=True
            )
            return
        restored = await _restore_channels(interaction.guild, state.payload.get("channels", {}))
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。"),
            view=None,
        )


class AntiRaid(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._recent: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(
            lambda: deque(maxlen=tuning.RECENT_HISTORY + 2)
        )
        self._last_stage: dict[tuple[int, int], str] = {}
        self._joins: dict[int, deque[float]] = defaultdict(deque)
        self._audit_counts: dict[tuple[int, int, str], deque[float]] = defaultdict(deque)
        self._audit_cooldown: dict[tuple[int, int, str], float] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(DetectionReleaseView(self.bot))
        self.bot.add_view(PanicPanelView(self.bot))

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
        try:
            message = await channel.send(embed=embed, view=DetectionReleaseView(self.bot))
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

    async def _apply_action(
        self, message: discord.Message, member: discord.Member, settings: GuildSettings, stage: heat.Stage
    ) -> None:
        try:
            await message.delete()
        except discord.HTTPException:
            logger.warning("スパムメッセージを削除できませんでした message=%s", message.id)

        try:
            if stage is heat.Stage.WARN:
                await message.channel.send(
                    embed=warning_embed(
                        "警告", f"{member.mention} スパム行為を検知しました。繰り返すと処置が強くなります。"
                    )
                )
            elif stage is heat.Stage.TIMEOUT:
                await member.timeout(timedelta(minutes=tuning.TIMEOUT_MINUTES), reason="荒らし対策: タイムアウト")
            elif stage is heat.Stage.QUARANTINE:
                await self._quarantine(member, settings)
            elif stage is heat.Stage.KICK:
                await member.kick(reason="荒らし対策: キック")
            elif stage is heat.Stage.BAN:
                await member.ban(reason="荒らし対策: BAN")
        except discord.HTTPException:
            logger.warning("段階的処置に失敗しました user=%s stage=%s", member.id, stage)

    async def _quarantine(self, member: discord.Member, settings: GuildSettings) -> None:
        role_id = settings.quarantine_role_id
        if role_id:
            role = member.guild.get_role(role_id)
            if role is not None:
                await member.add_roles(role, reason="荒らし対策: 隔離")
                return
        await member.timeout(
            timedelta(minutes=tuning.TIMEOUT_MINUTES), reason="荒らし対策: 隔離（ロール未設定のためタイムアウト）"
        )

    # -- アンチスパム -------------------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not isinstance(message.author, discord.Member):
            return
        settings = await get_settings(self.bot.db, message.guild.id)
        exempt = set(settings.exempt_role_ids)
        if exempt and any(role.id in exempt for role in message.author.roles):
            return
        if member_is_moderator(message.author, settings):
            return

        key = (message.guild.id, message.author.id)
        history = self._recent[key]
        now = time.monotonic()
        signals = antispam.detect_signals(
            message.content,
            mention_count=len(message.mentions) + len(message.role_mentions),
            everyone=message.mention_everyone,
        )
        rapid = antispam.detect_rapid([stamp for stamp, _ in history] + [now], now)
        if rapid is not None:
            signals.append(rapid)
        similar = antispam.detect_similar([content for _, content in history], message.content)
        if similar is not None:
            signals.append(similar)
        history.append((now, message.content))

        if not signals:
            return

        weights = heat.weights_for(settings.overrides)
        total_heat, stage = await heat.register_violation(
            self.bot.db,
            message.guild.id,
            message.author.id,
            antispam.total_weight(signals, weights),
            preset=settings.preset,
            overrides=settings.overrides,
        )
        if stage is heat.Stage.NONE:
            self._last_stage.pop(key, None)
            return

        action = str(stage)
        if not settings.dry_run:
            await self._apply_action(message, message.author, settings, stage)

        detection_id = await detections.record(
            self.bot.db,
            guild_id=message.guild.id,
            user_id=message.author.id,
            rule=antispam.combine_rule(signals),
            heat=total_heat,
            action=action,
            dry_run=settings.dry_run,
            channel_id=message.channel.id,
            message_id=message.id,
        )

        previous_stage = self._last_stage.get(key)
        self._last_stage[key] = action
        if previous_stage == action:
            return
        embed = _alert_embed(
            message.author,
            rule=antispam.combine_rule(signals),
            total_heat=total_heat,
            stage=action,
            dry_run=settings.dry_run,
            detail=" / ".join(signal.detail for signal in signals if signal.detail),
        )
        await self._send_alert(
            message.guild,
            settings,
            embed,
            {
                "detection_id": detection_id,
                "user_id": message.author.id,
                "stage": action,
                "channel_id": message.channel.id,
            },
        )

    # -- アンチレイド -------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        settings = await get_settings(self.bot.db, member.guild.id)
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

        rule = "raid" if is_raid else "join_gate"
        action = "quarantine" if settings.quarantine_role_id else "timeout"
        if not settings.dry_run:
            try:
                if settings.quarantine_role_id:
                    await self._quarantine(member, settings)
                else:
                    await member.timeout(
                        timedelta(minutes=tuning.TIMEOUT_MINUTES), reason="JoinGate: 新規/不審アカウント"
                    )
            except discord.HTTPException:
                logger.warning("JoinGate の処置に失敗しました user=%s", member.id)

        detection_id = await detections.record(
            self.bot.db,
            guild_id=member.guild.id,
            user_id=member.id,
            rule=rule,
            heat=0.0,
            action=action,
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
            "処罰せずログのみ" if settings.dry_run else f"処置: `{action}`",
            inline=False,
        )
        await self._send_alert(
            member.guild,
            settings,
            embed,
            {"detection_id": detection_id, "user_id": member.id, "stage": action},
        )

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

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        if entry.guild is None or entry.user_id is None:
            return
        if self.bot.user is not None and entry.user_id == self.bot.user.id:
            return
        guild = entry.guild
        member = guild.get_member(entry.user_id)
        if member is not None and member.bot:
            return
        settings = await get_settings(self.bot.db, guild.id)
        if member is not None:
            exempt = set(settings.exempt_role_ids)
            if exempt and any(role.id in exempt for role in member.roles):
                return

        action = _AUDIT_ACTIONS.get(entry.action)
        if action is None and self._admin_granted(entry, guild):
            action = "admin_grant"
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
        if not antinuke.is_over_threshold(action, len(stamps)):
            return
        count = len(stamps)
        self._audit_cooldown[key] = now
        stamps.clear()

        action_taken = "dry_run"
        if not settings.dry_run and member is not None:
            try:
                safe_roles = [
                    role
                    for role in member.roles
                    if not role.is_default()
                    and not (
                        role.permissions.administrator
                        or role.permissions.manage_guild
                        or role.permissions.manage_roles
                        or role.permissions.manage_channels
                        or role.permissions.ban_members
                        or role.permissions.kick_members
                    )
                ]
                await member.edit(roles=safe_roles, reason=f"Anti-Nuke: {action}")
                await member.timeout(timedelta(days=tuning.MAX_TIMEOUT_DAYS), reason=f"Anti-Nuke: {action}")
                action_taken = "role_strip"
            except discord.HTTPException:
                logger.warning("Anti-Nuke の権限剥奪に失敗しました user=%s", entry.user_id)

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
        embed = error_embed(
            "🚨 Anti-Nuke 検知",
            f"実行者: <@{entry.user_id}>\n操作: `{action}`（{tuning.ANTINUKE_WINDOW_SECONDS} 秒以内）\n"
            f"動作: {'処罰せずログのみ' if settings.dry_run else '権限を剥奪しタイムアウトしました'}",
        )
        await self._notify_owner(embed)
        if settings.log_channel_id is not None:
            channel = guild.get_channel(settings.log_channel_id)
            if isinstance(channel, discord.TextChannel):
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

    # -- /panic -------------------------------------------------------------
    @commands.hybrid_group(
        name="panic", description="緊急ロックダウン（新規投稿の遮断）を操作します。", invoke_without_command=True
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def panic(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed("緊急ロックダウン", "`.!panic on` で開始、`.!panic off` で解除します。"),
                mention_author=False,
            )

    @panic.command(name="on", description="全テキストチャンネルをロックし、緊急ロックダウンを開始します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_on(self, ctx: commands.Context) -> None:
        await ctx.defer()
        previous: dict[str, Any] = {}
        for channel in ctx.guild.text_channels:
            overwrite = channel.overwrites_for(ctx.guild.default_role)
            previous[str(channel.id)] = overwrite.send_messages
            try:
                await channel.set_permissions(ctx.guild.default_role, send_messages=False, reason="緊急ロックダウン")
            except discord.HTTPException:
                logger.warning("チャンネルのロックに失敗しました channel=%s", channel.id)
        embed = error_embed(
            "🚨 緊急ロックダウンを開始しました",
            f"{len(previous)} 件のテキストチャンネルで `@everyone` の送信を停止しました。\n"
            "解除するには下のボタンか `/panic off` を使います。",
        )
        message = await ctx.send(embed=embed, view=PanicPanelView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="panic_panel",
            payload={"channels": previous},
        )
        await moderation.record(
            self.bot.db,
            guild_id=ctx.guild.id,
            user_id=0,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_LOCK,
            reason="緊急ロックダウン",
        )

    @panic.command(name="off", description="緊急ロックダウンを解除します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_off(self, ctx: commands.Context) -> None:
        await ctx.defer()
        state = await view_state.latest_by_kind(self.bot.db, ctx.guild.id, "panic_panel")
        if state is None:
            await ctx.send(embed=info_embed("ロックダウン中ではありません", "解除する対象がありません。"))
            return
        restored = await _restore_channels(ctx.guild, state.payload.get("channels", {}))
        await view_state.delete(self.bot.db, state.message_id)
        await ctx.send(embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。"))

    # -- /antiraid status ---------------------------------------------------
    @commands.hybrid_group(name="antiraid", description="荒らし対策の状態を確認します。", invoke_without_command=True)
    @commands.guild_only()
    @moderator_only()
    async def antiraid(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed("荒らし対策", "`.!antiraid status` で設定と最近の検知を表示します。"),
                mention_author=False,
            )

    @antiraid.command(name="status", description="荒らし対策の設定と最近の検知を表示します。")
    @commands.guild_only()
    @moderator_only()
    async def status(self, ctx: commands.Context) -> None:
        settings = await get_settings(self.bot.db, ctx.guild.id)
        recent = await detections.recent(self.bot.db, ctx.guild.id, limit=5)
        embed = info_embed("荒らし対策の状態", f"プリセット: `{settings.preset}`")
        field(embed, "ドライラン", "ON" if settings.dry_run else "OFF", inline=True)
        field(
            embed,
            "ログチャンネル",
            f"<#{settings.log_channel_id}>" if settings.log_channel_id else "未設定",
            inline=True,
        )
        field(
            embed,
            "隔離ロール",
            f"<@&{settings.quarantine_role_id}>" if settings.quarantine_role_id else "未設定",
            inline=True,
        )
        if recent:
            lines = [
                f"• {discord.utils.format_dt(datetime.fromisoformat(item.created_at), 'R')} "
                f"<@{item.user_id}> `{item.rule}` → `{item.action}`"
                for item in recent
            ]
            field(embed, "最近の検知", "\n".join(lines), inline=False)
        else:
            field(embed, "最近の検知", "なし", inline=False)
        await ctx.reply(embed=embed, mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(AntiRaid(bot))
