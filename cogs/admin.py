"""管理: モデレーション・履歴・監査ログ・構成バックアップ。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    ensure_moderator,
    error_embed,
    field,
    info_embed,
    moderator_only,
    safe_reason,
    snapshot_payload,
    success_embed,
    warning_embed,
)
from services import moderation, tuning, view_state
from services.backup import create_snapshot
from services.guild_settings import get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

COLOR_DELETE = discord.Color.dark_red()


class ReasonModal(discord.ui.Modal, title="理由を入力"):
    def __init__(self, bot: DiscordBot, *, message_id: int, label: str) -> None:
        super().__init__(timeout=None, custom_id="admin:reason:modal")
        self.bot = bot
        self.message_id = message_id
        self.reason_input = discord.ui.TextInput(
            label=f"{label} の理由", style=discord.TextStyle.paragraph, required=False, max_length=400
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await view_state.get(self.bot.db, self.message_id)
        if state is None:
            await interaction.response.send_message(
                embed=error_embed("この確認は無効です", "もう一度コマンドを実行してください。"), ephemeral=True
            )
            return
        reason = safe_reason(str(self.reason_input.value or ""), default="")
        await view_state.save(
            self.bot.db,
            message_id=self.message_id,
            guild_id=state.guild_id,
            kind=state.kind,
            payload={**state.payload, "reason": reason},
        )
        await interaction.response.send_message(
            embed=success_embed("理由を更新しました", "「実行」を押すとこの理由で処置します。"), ephemeral=True
        )


async def _confirm_state(bot: DiscordBot, interaction: discord.Interaction, kind: str):
    state = await view_state.get(bot.db, interaction.message.id)
    if state is None or state.kind != kind:
        await interaction.response.send_message(
            embed=error_embed("この確認は無効です", "もう一度コマンドを実行してください。"), ephemeral=True
        )
        return None
    return state


async def _finish_confirm(bot: DiscordBot, interaction: discord.Interaction, embed: discord.Embed) -> None:
    await view_state.delete(bot.db, interaction.message.id)
    await interaction.response.edit_message(embed=embed, view=None)


# --------------------------------------------------------------------------- #
# 確認 View（永続）
# --------------------------------------------------------------------------- #
class BanConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="BAN を実行", style=discord.ButtonStyle.danger, custom_id="admin:ban:execute")
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await _confirm_state(self.bot, interaction, "ban_confirm")
        if state is None:
            return
        user_id = int(state.payload["user_id"])
        reason = state.payload.get("reason") or "理由なし"
        member = interaction.guild.get_member(user_id)
        try:
            if member is not None:
                await member.ban(reason=reason)
            else:
                await interaction.guild.ban(discord.Object(id=user_id), reason=reason)
        except discord.Forbidden:
            await interaction.response.send_message(
                embed=error_embed("BAN できませんでした", "Bot の権限不足か、対象のロールが Bot より上位です。"),
                ephemeral=True,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=interaction.guild.id,
            user_id=user_id,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_BAN,
            reason=reason,
            message_id=interaction.message.id,
        )
        await _finish_confirm(self.bot, interaction, success_embed("BAN を実行しました", f"対象: <@{user_id}>"))

    @discord.ui.button(label="理由を入力", style=discord.ButtonStyle.secondary, custom_id="admin:ban:reason")
    async def reason(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        await interaction.response.send_modal(ReasonModal(self.bot, message_id=interaction.message.id, label="BAN"))

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:ban:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        await _finish_confirm(self.bot, interaction, info_embed("キャンセルしました", "BAN は実行していません。"))


class KickConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="キックを実行", style=discord.ButtonStyle.danger, custom_id="admin:kick:execute")
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await _confirm_state(self.bot, interaction, "kick_confirm")
        if state is None:
            return
        user_id = int(state.payload["user_id"])
        reason = state.payload.get("reason") or "理由なし"
        member = interaction.guild.get_member(user_id)
        if member is None:
            await _finish_confirm(
                self.bot, interaction, error_embed("キックできませんでした", "対象はすでにサーバーにいません。")
            )
            return
        try:
            await member.kick(reason=reason)
        except discord.Forbidden:
            await interaction.response.send_message(
                embed=error_embed("キックできませんでした", "Bot の権限不足か、対象のロールが Bot より上位です。"),
                ephemeral=True,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=interaction.guild.id,
            user_id=user_id,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_KICK,
            reason=reason,
            message_id=interaction.message.id,
        )
        await _finish_confirm(self.bot, interaction, success_embed("キックを実行しました", f"対象: <@{user_id}>"))

    @discord.ui.button(label="理由を入力", style=discord.ButtonStyle.secondary, custom_id="admin:kick:reason")
    async def reason(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        await interaction.response.send_modal(ReasonModal(self.bot, message_id=interaction.message.id, label="キック"))

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:kick:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        await _finish_confirm(self.bot, interaction, info_embed("キャンセルしました", "キックは実行していません。"))


class PurgeConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="削除を実行", style=discord.ButtonStyle.danger, custom_id="admin:purge:execute")
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await _confirm_state(self.bot, interaction, "purge_confirm")
        if state is None:
            return
        channel = interaction.guild.get_channel(int(state.payload["channel_id"]))
        count = int(state.payload["count"])
        member_id = state.payload.get("member_id")
        if not isinstance(channel, discord.TextChannel):
            await _finish_confirm(
                self.bot, interaction, error_embed("削除できませんでした", "対象チャンネルが見つかりません。")
            )
            return
        check = None
        if member_id is not None:
            author_id = int(member_id)

            def check(message: discord.Message) -> bool:
                return message.author.id == author_id

        try:
            deleted = await channel.purge(limit=count, check=check, reason="一括削除")
        except discord.Forbidden:
            await interaction.response.send_message(
                embed=error_embed("削除できませんでした", "Bot に「メッセージの管理」権限がありません。"),
                ephemeral=True,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=interaction.guild.id,
            user_id=int(member_id) if member_id is not None else 0,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_PURGE,
            reason=f"{channel.mention} から {len(deleted)} 件",
            message_id=interaction.message.id,
        )
        await _finish_confirm(
            self.bot, interaction, success_embed("一括削除しました", f"{len(deleted)} 件を削除しました。")
        )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:purge:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        await _finish_confirm(self.bot, interaction, info_embed("キャンセルしました", "削除は実行していません。"))


class LockConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="ロックを実行", style=discord.ButtonStyle.danger, custom_id="admin:lock:execute")
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await _confirm_state(self.bot, interaction, "lock_confirm")
        if state is None:
            return
        channel = interaction.guild.get_channel(int(state.payload["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            await _finish_confirm(
                self.bot, interaction, error_embed("ロックできませんでした", "対象チャンネルが見つかりません。")
            )
            return
        try:
            await channel.set_permissions(
                interaction.guild.default_role, send_messages=False, reason="チャンネルロック"
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                embed=error_embed("ロックできませんでした", "Bot に「チャンネルの管理」権限がありません。"),
                ephemeral=True,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=interaction.guild.id,
            user_id=0,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_LOCK,
            reason=channel.mention,
            message_id=interaction.message.id,
        )
        await _finish_confirm(
            self.bot, interaction, success_embed("ロックしました", f"{channel.mention} をロックしました。")
        )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:lock:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        await _finish_confirm(self.bot, interaction, info_embed("キャンセルしました", "ロックは実行していません。"))


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #
class Admin(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(BanConfirmView(self.bot))
        self.bot.add_view(KickConfirmView(self.bot))
        self.bot.add_view(PurgeConfirmView(self.bot))
        self.bot.add_view(LockConfirmView(self.bot))

    # -- ログ ---------------------------------------------------------------
    async def _log(self, guild: discord.Guild, embed: discord.Embed) -> None:
        settings = await get_settings(self.bot.db, guild.id)
        if settings.log_channel_id is None:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            logger.warning("ログの送信に失敗しました guild=%s", guild.id)

    async def _log_punishment(
        self, guild: discord.Guild, action: str, user_id: int, moderator_id: int, reason: str
    ) -> None:
        embed = warning_embed(
            f"処罰: {moderation.ACTION_LABELS.get(action, action)}",
            f"対象: <@{user_id}>\n実行者: <@{moderator_id}>\n理由: {safe_reason(reason)}",
        )
        await self._log(guild, embed)

    # -- モデレーション -----------------------------------------------------
    @commands.hybrid_command(name="warn", description="メンバーに警告を記録し、本人へ通知します。")
    @app_commands.describe(member="対象メンバー", reason="警告の理由")
    @commands.guild_only()
    @moderator_only()
    async def warn(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        reason_text = safe_reason(reason)
        await moderation.record(
            self.bot.db,
            guild_id=ctx.guild.id,
            user_id=member.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_WARN,
            reason=reason_text,
        )
        notified = True
        try:
            await member.send(
                embed=warning_embed(
                    "警告を受けました",
                    f"サーバー: {ctx.guild.name}\n理由: {reason_text}",
                )
            )
        except discord.HTTPException:
            notified = False
        await ctx.reply(
            embed=warning_embed(
                "警告を記録しました",
                f"対象: {member.mention}\n理由: {reason_text}\n本人への DM: {'送信済み' if notified else '送信できませんでした'}",
            ),
            mention_author=False,
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_WARN, member.id, ctx.author.id, reason_text)

    @commands.hybrid_command(name="timeout", description="メンバーにタイムアウト（ミュート）を付与します。")
    @app_commands.describe(member="対象メンバー", minutes="タイムアウトの長さ（分）", reason="理由")
    @commands.guild_only()
    @moderator_only()
    @commands.bot_has_guild_permissions(moderate_members=True)
    async def timeout(
        self,
        ctx: commands.Context,
        member: discord.Member,
        minutes: int,
        reason: str | None = None,
    ) -> None:
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("処置できません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        minutes = moderation.clamp_timeout_minutes(minutes)
        if minutes <= 0:
            await ctx.reply(embed=error_embed("期間が不正です", "1 分以上を指定してください。"), mention_author=False)
            return
        reason_text = safe_reason(reason)
        try:
            await member.timeout(timedelta(minutes=minutes), reason=reason_text)
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("タイムアウトできませんでした", "Bot の権限を確認してください。"),
                mention_author=False,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=ctx.guild.id,
            user_id=member.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_TIMEOUT,
            reason=reason_text,
            expires_at=moderation.expiry_after(minutes * 60),
        )
        await ctx.reply(
            embed=success_embed(
                "タイムアウトしました", f"対象: {member.mention}\n期間: {minutes} 分\n理由: {reason_text}"
            ),
            mention_author=False,
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_TIMEOUT, member.id, ctx.author.id, reason_text)

    @commands.hybrid_command(name="kick", description="メンバーをキックします（確認 Button 付き）。")
    @app_commands.describe(member="対象メンバー", reason="理由（あとから Modal でも入力できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(kick_members=True)
    @commands.bot_has_guild_permissions(kick_members=True)
    async def kick(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("キックできません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        reason_text = safe_reason(reason)
        embed = warning_embed(
            "キックの確認",
            f"対象: {member.mention}\n理由: {reason_text}\n\n「キックを実行」を押すと実行します。",
        )
        message = await ctx.send(embed=embed, view=KickConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="kick_confirm",
            payload={"user_id": member.id, "reason": reason_text},
        )

    @commands.hybrid_command(name="ban", description="メンバーを BAN します（確認 Button 付き）。")
    @app_commands.describe(member="対象メンバー", reason="理由（あとから Modal でも入力できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(ban_members=True)
    @commands.bot_has_guild_permissions(ban_members=True)
    async def ban(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("BAN できません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        reason_text = safe_reason(reason)
        embed = warning_embed(
            "BAN の確認",
            f"対象: {member.mention}\n理由: {reason_text}\n\n「BAN を実行」を押すと実行します。",
        )
        message = await ctx.send(embed=embed, view=BanConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="ban_confirm",
            payload={"user_id": member.id, "reason": reason_text},
        )

    @commands.hybrid_command(name="unban", description="BAN を解除します。")
    @app_commands.describe(user="BAN 解除するユーザー", reason="理由")
    @commands.guild_only()
    @commands.has_guild_permissions(ban_members=True)
    @commands.bot_has_guild_permissions(ban_members=True)
    async def unban(
        self,
        ctx: commands.Context,
        user: discord.User,
        reason: str | None = None,
    ) -> None:
        reason_text = safe_reason(reason)
        try:
            await ctx.guild.unban(user, reason=reason_text)
        except discord.NotFound:
            await ctx.reply(
                embed=error_embed("BAN されていません", "このユーザーは BAN されていない可能性があります。"),
                mention_author=False,
            )
            return
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("解除できませんでした", "Bot の権限を確認してください。"), mention_author=False
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=ctx.guild.id,
            user_id=user.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_UNBAN,
            reason=reason_text,
        )
        await ctx.reply(
            embed=success_embed("BAN を解除しました", f"対象: {user.mention}\n理由: {reason_text}"),
            mention_author=False,
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_UNBAN, user.id, ctx.author.id, reason_text)

    @commands.hybrid_command(name="purge", description="メッセージを一括削除します（確認 Button 付き）。")
    @app_commands.describe(count="削除する件数（最大 100）", member="このユーザーの発言だけを削除")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @commands.bot_has_guild_permissions(manage_messages=True)
    async def purge(
        self,
        ctx: commands.Context,
        count: int,
        member: discord.Member | None = None,
    ) -> None:
        count = max(1, min(count, tuning.PURGE_MAX))
        target = f"{member.mention} の" if member else ""
        embed = warning_embed(
            "一括削除の確認",
            f"対象: {ctx.channel.mention} の{target}直近 {count} 件\n\n「削除を実行」を押すと削除します。",
        )
        message = await ctx.send(embed=embed, view=PurgeConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="purge_confirm",
            payload={
                "channel_id": ctx.channel.id,
                "count": count,
                "member_id": member.id if member else None,
            },
        )

    @commands.hybrid_command(name="slowmode", description="チャンネルの低速モードを設定します。")
    @app_commands.describe(seconds="秒数（0 で解除、最大 21600）", channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def slowmode(
        self,
        ctx: commands.Context,
        seconds: int,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or ctx.channel
        seconds = max(0, min(seconds, 21600))
        try:
            await target.edit(slowmode_delay=seconds, reason=f"低速モード設定（{ctx.author.id}）")
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("設定できませんでした", "Bot に「チャンネルの管理」権限がありません。"),
                mention_author=False,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=ctx.guild.id,
            user_id=0,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_SLOWMODE,
            reason=f"{target.mention}: {seconds} 秒",
        )
        await ctx.reply(
            embed=success_embed("低速モードを設定しました", f"{target.mention}: {seconds} 秒"),
            mention_author=False,
        )

    @commands.hybrid_command(name="lock", description="チャンネルをロックします（確認 Button 付き）。")
    @app_commands.describe(channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def lock(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or ctx.channel
        embed = warning_embed(
            "ロックの確認",
            f"対象: {target.mention}\n`@everyone` の送信権限を剥奪します。\n\n「ロックを実行」を押すと実行します。",
        )
        message = await ctx.send(embed=embed, view=LockConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="lock_confirm",
            payload={"channel_id": target.id},
        )

    @commands.hybrid_command(name="unlock", description="チャンネルのロックを解除します。")
    @app_commands.describe(channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def unlock(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or ctx.channel
        try:
            await target.set_permissions(ctx.guild.default_role, send_messages=None, reason="チャンネルロック解除")
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("解除できませんでした", "Bot に「チャンネルの管理」権限がありません。"),
                mention_author=False,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=ctx.guild.id,
            user_id=0,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_UNLOCK,
            reason=target.mention,
        )
        await ctx.reply(embed=success_embed("ロックを解除しました", target.mention), mention_author=False)

    @commands.hybrid_command(name="history", description="メンバーの警告・処罰履歴を表示します。")
    @app_commands.describe(member="履歴を表示するメンバー")
    @commands.guild_only()
    @moderator_only()
    async def history(self, ctx: commands.Context, member: discord.Member) -> None:
        records = await moderation.history_for_user(self.bot.db, ctx.guild.id, member.id, limit=10)
        if not records:
            await ctx.reply(
                embed=info_embed("履歴なし", f"{member.mention} の履歴はありません。"), mention_author=False
            )
            return
        lines = [
            f"• {discord.utils.format_dt(datetime.fromisoformat(record.created_at), 'f')} "
            f"{moderation.ACTION_LABELS.get(record.action, record.action)} — {safe_reason(record.reason)}"
            for record in records
        ]
        embed = info_embed("処罰履歴", f"対象: {member.mention}\n\n" + "\n".join(lines))
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="backup", description="サーバー構成のスナップショットを保存します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def backup(self, ctx: commands.Context) -> None:
        snapshot_id = await create_snapshot(self.bot.db, guild_id=ctx.guild.id, payload=snapshot_payload(ctx.guild))
        await ctx.reply(
            embed=success_embed("構成バックアップを保存しました", f"スナップショット ID: `{snapshot_id}`"),
            mention_author=False,
        )

    # -- 監査ログ -----------------------------------------------------------
    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        embed = discord.Embed(
            title="メッセージ削除",
            description=f"チャンネル: {message.channel.mention}\n投稿者: {message.author.mention}",
            color=COLOR_DELETE,
        )
        if message.content:
            field(embed, "内容", message.content[:1000], inline=False)
        await self._log(message.guild, embed)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        embed = info_embed(
            "メッセージ編集",
            f"チャンネル: {after.channel.mention}\n投稿者: {after.author.mention}\n[メッセージへ飛ぶ]({after.jump_url})",
        )
        field(embed, "変更前", before.content[:1000] or "（なし）", inline=False)
        field(embed, "変更後", after.content[:1000] or "（なし）", inline=False)
        await self._log(after.guild, embed)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        created = discord.utils.format_dt(member.created_at, "f")
        embed = success_embed(
            "メンバー参加", f"{member.mention}（{member}）が参加しました。\nアカウント作成: {created}"
        )
        await self._log(member.guild, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        embed = warning_embed("メンバー退出", f"{member.mention}（{member}）が退出しました。")
        await self._log(member.guild, embed)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, info_embed("チャンネル作成", f"{channel.mention}（{channel.name}）"))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, warning_embed("チャンネル削除", f"`{channel.name}`"))

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        await self._log(role.guild, info_embed("ロール作成", f"{role.mention}（{role.name}）"))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self._log(role.guild, warning_embed("ロール削除", f"`{role.name}`"))


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Admin(bot))
