"""ウェルカムメッセージ（`/welcome`）— 入退室メッセージと自動ロール。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import ensure_action, error_embed, field, info_embed, parse_role_ids, success_embed
from services import welcome as welcome_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def settings_embed(settings: welcome_service.WelcomeSettings, guild: discord.Guild) -> discord.Embed:
    embed = info_embed(
        "ウェルカム設定",
        "入室・退室メッセージと自動ロールの設定です。下のボタンでテスト送信・ON/OFF を切り替えられます。",
    )
    channel = guild.get_channel(settings.channel_id) if settings.channel_id else None
    field(embed, "通知チャンネル", channel.mention if channel else "未設定", inline=True)
    field(embed, "状態", "✅ 有効" if settings.enabled else "⏸️ 無効", inline=True)
    field(
        embed,
        "自動付与ロール",
        " ".join(
            role.mention if (role := guild.get_role(role_id)) else f"`{role_id}`" for role_id in settings.auto_role_ids
        )
        or "なし",
        inline=False,
    )
    field(embed, "入室メッセージ", settings.join_message, inline=False)
    field(embed, "退室メッセージ", settings.leave_message, inline=False)
    field(
        embed,
        "使えるプレースホルダー",
        "`{user}`（名前） `{mention}`（メンション） `{server}`（サーバー名） `{count}`（メンバー数）",
        inline=False,
    )
    return embed


class WelcomeView(discord.ui.View):
    """ウェルカム設定パネルの永続 View（`cog_load()` で登録する）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

        preview = discord.ui.Button(
            label="テスト送信",
            style=discord.ButtonStyle.primary,
            emoji="📨",
            custom_id="welcome:preview",
            row=0,
        )
        preview.callback = self.send_preview  # type: ignore[method-assign]
        self.add_item(preview)

        toggle = discord.ui.Button(
            label="ON / OFF",
            style=discord.ButtonStyle.secondary,
            emoji="🔁",
            custom_id="welcome:toggle",
            row=0,
        )
        toggle.callback = self.toggle_enabled  # type: ignore[method-assign]
        self.add_item(toggle)

    async def send_preview(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="設定の変更"):
            return
        if interaction.guild is None:
            return
        settings = await welcome_service.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        channel = interaction.guild.get_channel(settings.channel_id) if settings.channel_id else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("送信できません", "通知チャンネルが未設定か、テキストチャンネルではありません。"),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        text = welcome_service.render(
            settings.join_message,
            user=interaction.user.display_name,
            mention=interaction.user.mention,
            server=interaction.guild.name,
            count=interaction.guild.member_count or len(interaction.guild.members),
        )
        try:
            await channel.send(
                content=f"-# テスト送信（入室メッセージ）\n{text}",
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except discord.HTTPException:
            logger.exception("ウェルカムのテスト送信に失敗しました")
            await interaction.followup.send(
                embed=error_embed("送信できません", "チャンネルの権限を確認してください。"), ephemeral=True
            )
            return
        await interaction.followup.send(
            embed=success_embed("テスト送信しました", f"{channel.mention} に送信しました。"), ephemeral=True
        )

    async def toggle_enabled(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="設定の変更"):
            return
        if interaction.guild is None:
            return
        settings = await welcome_service.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        updated = await welcome_service.update_settings(
            interaction.client.db,  # type: ignore[attr-defined]
            interaction.guild.id,
            enabled=not settings.enabled,
        )
        await interaction.response.edit_message(embed=settings_embed(updated, interaction.guild))
        await interaction.followup.send(
            embed=success_embed(
                "設定を変更しました",
                "ウェルカムを有効にしました。" if updated.enabled else "ウェルカムを無効にしました。",
            ),
            ephemeral=True,
        )


class Welcome(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(WelcomeView())

    @commands.hybrid_group(
        name="welcome",
        description="入室・退室メッセージと自動ロールを設定します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def welcome(self, ctx: commands.Context) -> None:
        settings = await welcome_service.get_settings(self.bot.db, ctx.guild.id)  # type: ignore[union-attr]
        await ctx.reply(
            embed=settings_embed(settings, ctx.guild),  # type: ignore[arg-type]
            view=WelcomeView(),
            mention_author=False,
        )

    @welcome.command(name="setup", description="ウェルカムの通知先・メッセージ・自動ロールを設定します。")
    @app_commands.describe(
        channel="入退室メッセージを送るチャンネル",
        join_message="入室メッセージ（{user} {mention} {server} {count} が使えます）",
        leave_message="退室メッセージ（同じプレースホルダーが使えます）",
        auto_roles="自動で付けるロール（メンション・ID・名前をカンマかスペース区切り）",
        enabled="設定した瞬間から有効にするか",
    )
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def setup(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel,
        join_message: str | None = None,
        leave_message: str | None = None,
        auto_roles: str | None = None,
        enabled: bool = True,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        fields: dict[str, object] = {"channel_id": channel.id, "enabled": enabled}
        if join_message:
            fields["join_message"] = join_message
        if leave_message:
            fields["leave_message"] = leave_message
        if auto_roles is not None:
            roles, missing = parse_role_ids(auto_roles, guild)
            if missing:
                await ctx.reply(
                    embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                    mention_author=False,
                )
                return
            fields["auto_role_ids"] = [role.id for role in roles]
        try:
            settings = await welcome_service.update_settings(self.bot.db, guild.id, **fields)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        await ctx.reply(
            embed=settings_embed(settings, guild),
            view=WelcomeView(),
            mention_author=False,
        )

    @welcome.command(name="status", description="現在のウェルカム設定を表示します。")
    @commands.guild_only()
    async def status(self, ctx: commands.Context) -> None:
        settings = await welcome_service.get_settings(self.bot.db, ctx.guild.id)  # type: ignore[union-attr]
        await ctx.reply(
            embed=settings_embed(settings, ctx.guild),  # type: ignore[arg-type]
            view=WelcomeView(),
            mention_author=False,
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self._announce(member, joined=True)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self._announce(member, joined=False)

    async def _announce(self, member: discord.Member, *, joined: bool) -> None:
        guild = member.guild
        try:
            settings = await welcome_service.get_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("ウェルカム設定の取得に失敗しました")
            return
        if not settings.enabled:
            return

        if joined and settings.auto_role_ids:
            roles = [role for role_id in settings.auto_role_ids if (role := guild.get_role(role_id))]
            if roles:
                try:
                    await member.add_roles(*roles, reason="自動付与ロール（ウェルカム設定）")
                except discord.Forbidden:
                    logger.warning("自動ロールを付与できませんでした: guild=%s user=%s", guild.id, member.id)
                except discord.HTTPException:
                    logger.exception("自動ロールの付与に失敗しました")

        channel = guild.get_channel(settings.channel_id) if settings.channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return
        template = settings.join_message if joined else settings.leave_message
        text = welcome_service.render(
            template,
            user=member.display_name,
            mention=member.mention,
            server=guild.name,
            count=guild.member_count or len(guild.members),
        )
        try:
            await channel.send(
                content=text,
                allowed_mentions=discord.AllowedMentions(users=joined),
            )
        except discord.HTTPException:
            logger.warning("ウェルカムメッセージを送信できませんでした: guild=%s channel=%s", guild.id, channel.id)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Welcome(bot))
