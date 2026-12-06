"""チケット（`/ticket`）— 問い合わせ用チャンネルをボタンで作成・管理する。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed, field, info_embed, parse_role_ids, success_embed
from services import guild_settings
from services import tickets as ticket_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def panel_embed() -> discord.Embed:
    embed = info_embed(
        "サポートチケット",
        "お問い合わせ・ご相談がある場合は下の **チケットを作成** ボタンを押してください。\n"
        "専用のチャンネルが作成され、スタッフが対応します。",
    )
    embed.add_field(
        name="使い方",
        value="1. ボタンを押す\n2. 専用チャンネルで要件を書く\n3. 解決したら「チケットを閉じる」",
        inline=False,
    )
    embed.set_footer(text="チケットは 1 人 1 件まで作成できます。")
    return embed


def closed_embed(ticket: ticket_service.Ticket) -> discord.Embed:
    return info_embed(
        "チケットを閉じました",
        f"作成者: <@{ticket.user_id}>\nチャンネル: `{ticket.channel_id}`",
    ).set_footer(text=f"チケット ID: {ticket.id}")


class TicketPanelView(discord.ui.View):
    """チケット作成パネルの永続 View。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        create = discord.ui.Button(
            label="チケットを作成",
            style=discord.ButtonStyle.primary,
            emoji="🎫",
            custom_id="tickets:panel:create",
        )
        create.callback = self.create_ticket  # type: ignore[method-assign]
        self.add_item(create)

    async def create_ticket(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("作成できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
            )
            return
        panel = await ticket_service.get_panel(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined]
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/ticket panel` で作り直してください。"), ephemeral=True
            )
            return
        existing = await ticket_service.get_open_by_user(
            interaction.client.db, interaction.guild.id, interaction.user.id
        )  # type: ignore[attr-defined]
        if existing is not None:
            channel = interaction.guild.get_channel(existing.channel_id)
            await interaction.response.send_message(
                embed=error_embed(
                    "すでにチケットがあります",
                    f"開いているチケット: {channel.mention if channel else f'`{existing.channel_id}`'}\n"
                    "解決したらそのチャンネルで「チケットを閉じる」を押してください。",
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        number = await ticket_service.next_number(interaction.client.db, panel.message_id)  # type: ignore[attr-defined]
        if not number:
            await interaction.followup.send(
                embed=error_embed("作成できません", "パネルの設定が見つかりません。"), ephemeral=True
            )
            return
        if guild.me is None:
            await interaction.followup.send(
                embed=error_embed("作成できません", "Bot のメンバー情報を取得できませんでした。"), ephemeral=True
            )
            return
        category = guild.get_channel(panel.category_id) if panel.category_id else None
        overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True,
                manage_messages=True,
            ),
        }
        for role_id in panel.support_role_ids:
            role = guild.get_role(role_id)
            if role is not None:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                )
        try:
            channel = await guild.create_text_channel(
                ticket_service.channel_name(interaction.user.name, number),
                category=category if isinstance(category, discord.CategoryChannel) else None,
                overwrites=overwrites,
                topic=f"サポートチケット #{number} / 作成者: {interaction.user} ({interaction.user.id})",
                reason=f"チケット作成: {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                embed=error_embed("作成できません", "Bot に「チャンネルの管理」権限がありません。"), ephemeral=True
            )
            return
        except discord.HTTPException:
            logger.exception("チケットチャンネルの作成に失敗しました")
            await interaction.followup.send(
                embed=error_embed("作成できません", "時間をおいて再試行してください。"), ephemeral=True
            )
            return

        ticket = await ticket_service.open_ticket(
            interaction.client.db,  # type: ignore[attr-defined]
            guild_id=guild.id,
            channel_id=channel.id,
            user_id=interaction.user.id,
        )
        if ticket is None:
            await channel.delete(reason="チケットの重複作成を防ぐため取り消し")
            await interaction.followup.send(
                embed=error_embed("作成できません", "すでに開いているチケットがあります。"), ephemeral=True
            )
            return

        embed = info_embed(
            f"チケット #{number}",
            f"{interaction.user.mention} さん、お問い合わせありがとうございます。\n"
            "このチャンネルで要件を書いてください。スタッフが確認します。\n"
            "解決したら下の **チケットを閉じる** を押してください。",
        )
        try:
            await channel.send(
                content=interaction.user.mention,
                embed=embed,
                view=TicketControlView(),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except discord.HTTPException:
            logger.warning("チケットの案内メッセージを送信できませんでした: %s", channel.id)

        await self._log(interaction, opened=True, channel=channel, ticket=ticket)
        await interaction.followup.send(
            embed=success_embed("チケットを作成しました", f"{channel.mention} で対応します。"), ephemeral=True
        )

    async def _log(
        self,
        interaction: discord.Interaction,
        *,
        opened: bool,
        channel: discord.TextChannel,
        ticket: ticket_service.Ticket,
    ) -> None:
        if interaction.guild is None:
            return
        try:
            settings = await guild_settings.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("ログチャンネル設定の取得に失敗しました")
            return
        log_channel = interaction.guild.get_channel(settings.log_channel_id) if settings.log_channel_id else None
        if not isinstance(log_channel, discord.TextChannel):
            return
        title = "🎫 チケット作成" if opened else "🔒 チケット終了"
        embed = info_embed(
            title,
            f"作成者: <@{ticket.user_id}>\nチャンネル: `{channel.name}` (`{channel.id}`)\nチケット ID: `{ticket.id}`",
        )
        try:
            await log_channel.send(embed=embed)
        except discord.HTTPException:
            logger.warning("チケットログの送信に失敗しました")


class TicketControlView(discord.ui.View):
    """チケットチャンネル内の操作ボタン（永続）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        close = discord.ui.Button(
            label="チケットを閉じる",
            style=discord.ButtonStyle.danger,
            emoji="🔒",
            custom_id="tickets:close:request",
        )
        close.callback = self.request_close  # type: ignore[method-assign]
        self.add_item(close)

    async def request_close(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        ticket = await ticket_service.get_by_channel(interaction.client.db, interaction.channel.id)  # type: ignore[attr-defined]
        if ticket is None or ticket.status != "open":
            await interaction.response.send_message(
                embed=error_embed("チケットが見つかりません", "このチャンネルはチケットではありません。"),
                ephemeral=True,
            )
            return
        if not await _can_close(interaction, ticket):
            return
        await interaction.response.send_message(
            embed=info_embed(
                "チケットを閉じますか？",
                f"このチャンネル（`{interaction.channel.name}`）は削除されます。元に戻せません。",
            ),
            view=TicketCloseView(),
            ephemeral=True,
        )


class TicketCloseView(discord.ui.View):
    """チケットを閉じる確認（永続）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        confirm = discord.ui.Button(
            label="閉じる",
            style=discord.ButtonStyle.danger,
            custom_id="tickets:close:confirm",
        )
        confirm.callback = self.confirm_close  # type: ignore[method-assign]
        self.add_item(confirm)

        cancel = discord.ui.Button(
            label="キャンセル",
            style=discord.ButtonStyle.secondary,
            custom_id="tickets:close:cancel",
        )
        cancel.callback = self.cancel_close  # type: ignore[method-assign]
        self.add_item(cancel)

    async def confirm_close(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        channel = interaction.channel
        ticket = await ticket_service.get_by_channel(interaction.client.db, channel.id)  # type: ignore[attr-defined]
        if ticket is None or ticket.status != "open":
            await interaction.response.send_message(
                embed=error_embed("すでに閉じています", "このチケットは終了済みです。"), ephemeral=True
            )
            return
        if not await _can_close(interaction, ticket):
            return

        closed = await ticket_service.close_ticket(interaction.client.db, channel.id, interaction.user.id)  # type: ignore[attr-defined]
        await interaction.response.send_message(
            embed=success_embed("チケットを閉じます", "チャンネルを削除します。ご利用ありがとうございました。"),
            ephemeral=True,
        )
        await _log_close(interaction, ticket if closed is None else closed, channel)
        try:
            await channel.delete(reason=f"チケット終了（{interaction.user}）")
        except discord.HTTPException:
            logger.warning("チケットチャンネルを削除できませんでした: %s", channel.id)

    async def cancel_close(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            embed=info_embed("キャンセルしました", "チケットはそのまま残っています。"), view=None
        )


async def _can_close(interaction: discord.Interaction, ticket: ticket_service.Ticket) -> bool:
    """チケット作成者か、チャンネル管理権限を持つ人だけ閉じられる。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
        return False
    member = interaction.user
    if member.id == ticket.user_id:
        return True
    if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
        return True
    try:
        settings = await guild_settings.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
    except Exception:
        logger.exception("ギルド設定の取得に失敗しました")
        return False
    if any(role.id in set(settings.admin_role_ids) for role in member.roles):
        return True
    await interaction.response.send_message(
        embed=error_embed("権限がありません", "チケットを閉じられるのは作成者かスタッフだけです。"), ephemeral=True
    )
    return False


async def _log_close(
    interaction: discord.Interaction,
    ticket: ticket_service.Ticket,
    channel: discord.abc.GuildChannel,
) -> None:
    if interaction.guild is None:
        return
    try:
        settings = await guild_settings.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
    except Exception:
        logger.exception("ログチャンネル設定の取得に失敗しました")
        return
    log_channel = interaction.guild.get_channel(settings.log_channel_id) if settings.log_channel_id else None
    if not isinstance(log_channel, discord.TextChannel):
        return
    embed = info_embed(
        "🔒 チケット終了",
        f"作成者: <@{ticket.user_id}>\nチャンネル: `{channel.name}` (`{channel.id}`)\n"
        f"閉じた人: {interaction.user.mention}\nチケット ID: `{ticket.id}`",
    )
    try:
        await log_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        logger.warning("チケット終了ログの送信に失敗しました")


class Tickets(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(TicketPanelView())
        self.bot.add_view(TicketControlView())
        self.bot.add_view(TicketCloseView())

    @commands.hybrid_group(
        name="ticket",
        description="サポートチケットのパネル設置・対応を行います。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def ticket(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "チケットの使い方",
                "`/ticket panel` でパネルを設置します。\n"
                "`/ticket add` でメンバーを追加、`/ticket close` でこのチャンネルのチケットを閉じます。",
            ),
            mention_author=False,
        )

    @ticket.command(name="panel", description="チケット作成ボタン付きのパネルを設置します。")
    @app_commands.describe(
        channel="パネルを投稿するチャンネル（省略すると実行したチャンネル）",
        category="作成するチケットのカテゴリ（任意）",
        support_roles="対応スタッフのロール（メンション・ID・名前をカンマかスペース区切り）",
    )
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        category: discord.CategoryChannel | None = None,
        support_roles: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("設置できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        roles, missing = parse_role_ids(support_roles or "", guild)
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        message = await target.send(embed=panel_embed(), view=TicketPanelView())
        panel = await ticket_service.create_panel(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            channel_id=target.id,
            category_id=category.id if category else None,
            support_role_ids=[role.id for role in roles],
        )
        embed = success_embed("チケットパネルを設置しました", f"{target.mention} に投稿しました。")
        field(embed, "メッセージ ID", f"`{message.id}`", inline=True)
        field(embed, "カテゴリ", category.name if category else "未指定", inline=True)
        field(embed, "サポートロール", f"{len(panel.support_role_ids)} 個", inline=True)
        await ctx.reply(embed=embed, mention_author=False)

    @ticket.command(name="add", description="このチケットにメンバーを追加します。")
    @app_commands.describe(member="追加するメンバー")
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def add(self, ctx: commands.Context, member: discord.Member) -> None:
        if ctx.channel is None:
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if not isinstance(ctx.channel, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("追加できません", "テキストチャンネルではありません。"), mention_author=False
            )
            return
        try:
            await ctx.channel.set_permissions(
                member,
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                reason=f"チケットへ追加（{ctx.author}）",
            )
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("追加できません", "Bot に「チャンネルの管理」権限がありません。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed("メンバーを追加しました", f"{member.mention} がこのチケットを閲覧できます。"),
            mention_author=False,
        )

    @ticket.command(name="close", description="このチャンネルのチケットを閉じます（確認あり）。")
    async def close(self, ctx: commands.Context) -> None:
        if ctx.channel is None:
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if not isinstance(ctx.author, discord.Member):
            return
        if ctx.author.id != ticket.user_id and not (
            ctx.author.guild_permissions.administrator or ctx.author.guild_permissions.manage_channels
        ):
            await ctx.reply(
                embed=error_embed("権限がありません", "チケットを閉じられるのは作成者かスタッフだけです。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=info_embed(
                "チケットを閉じますか？",
                f"このチャンネル（`{ctx.channel.name}`）は削除されます。元に戻せません。",
            ),
            view=TicketCloseView(),
            mention_author=False,
        )

    @ticket.command(name="status", description="このサーバーのチケット状況を表示します。")
    @commands.has_guild_permissions(manage_channels=True)
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        count = await ticket_service.open_count(self.bot.db, guild.id)
        await ctx.reply(
            embed=info_embed("チケット状況", f"現在開いているチケット: **{count}** 件"),
            mention_author=False,
        )


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Tickets(bot))
