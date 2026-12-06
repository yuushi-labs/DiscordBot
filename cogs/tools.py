"""便利ツール（`/dice` `/choose` `/coinflip` `/embed`）— 軽い乱数と Embed 作成。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import ensure_action, error_embed, info_embed, success_embed
from services import tools as tools_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class EmbedModal(discord.ui.Modal, title="Embed を作成"):
    """お知らせ用 Embed の入力フォーム。"""

    title_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="タイトル",
        placeholder="お知らせのタイトル",
        max_length=tools_service.MAX_TITLE,
        required=False,
    )
    description_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="本文",
        style=discord.TextStyle.paragraph,
        placeholder="本文（マークダウン可）",
        max_length=tools_service.MAX_DESCRIPTION,
        required=True,
    )
    color_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="色（16 進数・任意）",
        placeholder="#5865F2",
        max_length=8,
        required=False,
    )
    footer_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="フッター（任意）",
        placeholder="フッターの文字",
        max_length=200,
        required=False,
    )

    def __init__(self, *, channel: discord.TextChannel) -> None:
        super().__init__(timeout=300)
        self.target_channel = channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="Embed の投稿"):
            return
        try:
            content = tools_service.normalize_embed(
                title=str(self.title_input.value or ""),
                description=str(self.description_input.value or ""),
                color=str(self.color_input.value or "") or None,
                footer=str(self.footer_input.value or "") or None,
            )
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("作成できません", str(error)), ephemeral=True)
            return
        embed = discord.Embed(
            title=content.title or None,
            description=content.description or None,
            color=discord.Color(content.color) if content.color is not None else None,
        )
        if content.footer:
            embed.set_footer(text=content.footer)
        try:
            await self.target_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("Embed の投稿に失敗しました")
            await interaction.response.send_message(
                embed=error_embed("投稿できません", "チャンネルの権限を確認してください。"), ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=success_embed("Embed を投稿しました", f"{self.target_channel.mention} に送信しました。"),
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("Embed Modal でエラーが発生しました", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message(
                embed=error_embed("エラーが発生しました", "入力内容を確認して、もう一度お試しください。"),
                ephemeral=True,
            )


class EmbedOpenView(discord.ui.View):
    """Embed 作成フォームを開くボタン（永続 View）。"""

    def __init__(self, channel: discord.TextChannel | None = None) -> None:
        super().__init__(timeout=None)
        self.target_channel = channel
        open_modal = discord.ui.Button(
            label="Embed を作成",
            style=discord.ButtonStyle.primary,
            emoji="🖼️",
            custom_id="tools:embed:open",
        )
        open_modal.callback = self.open_modal  # type: ignore[method-assign]
        self.add_item(open_modal)

    async def open_modal(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="Embed の投稿"):
            return
        channel = self.target_channel or interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("作成できません", "テキストチャンネルで実行してください。"), ephemeral=True
            )
            return
        await interaction.response.send_modal(EmbedModal(channel=channel))


class Tools(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(EmbedOpenView())

    @commands.hybrid_command(name="dice", description="サイコロを振ります（例: 2d6、1d20+3）。")
    @app_commands.describe(notation="サイコロの指定（省略すると 1d6）")
    async def dice(self, ctx: commands.Context, notation: str = "1d6") -> None:
        try:
            result = tools_service.roll_dice(notation)
        except ValueError as error:
            await ctx.reply(embed=error_embed("振れません", str(error)), mention_author=False)
            return
        embed = info_embed(f"🎲 {result.notation} の結果: **{result.total}**", f"出目: {result.detail}")
        embed.set_footer(text=f"{ctx.author.display_name} のダイス")
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="choose", description="候補から 1 つをランダムに選びます。")
    @app_commands.describe(options="候補（`|` または改行で区切り、2〜10 個）")
    async def choose(self, ctx: commands.Context, *, options: str) -> None:
        try:
            picked = tools_service.choose(options)
        except ValueError as error:
            await ctx.reply(embed=error_embed("選べません", str(error)), mention_author=False)
            return
        await ctx.reply(
            embed=info_embed("🎯 選んだ結果", f"**{discord.utils.escape_markdown(picked)}**"), mention_author=False
        )

    @commands.hybrid_command(name="coinflip", description="コインを投げて表か裏を返します。")
    async def coinflip(self, ctx: commands.Context) -> None:
        result = tools_service.flip_coin()
        await ctx.reply(embed=info_embed("🪙 コイントス", f"結果は **{result}** です。"), mention_author=False)

    @commands.hybrid_command(name="embed", description="Embed（お知らせ用の装飾メッセージ）を作成します。")
    @app_commands.describe(channel="投稿先のチャンネル（省略すると実行したチャンネル）")
    @commands.has_guild_permissions(manage_messages=True)
    async def embed(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("作成できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        view = EmbedOpenView(target)
        await ctx.reply(
            embed=info_embed(
                "Embed を作成",
                f"下のボタンから入力フォームを開きます。投稿先: {target.mention}",
            ),
            view=view,
            mention_author=False,
        )


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Tools(bot))
