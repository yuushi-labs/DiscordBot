"""AFK（`/afk`）— 離席中を登録し、メンションされたら自動で返事をする。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed, hybrid_command, info_embed, personal_reply, success_embed
from services import afk as afk_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def display_reason(reason: str | None) -> str:
    """利用者が入力した理由を、Embed に出す直前に安全な 1 行へ整える。

    理由は誰でも入力できるため、改行とマークダウン（太字・見出し・引用・コード・
    リンク）をそのまま出すと、Bot の通知を装った見た目や、埋め込みの行の偽装ができる。
    表示のときだけ 1 行にまとめ、マークダウン（太字・引用・コード・リンク）と
    メンション（`<@123>` / `@everyone`）を崩し、保存する値（`services/afk.py`）は変えない。
    """
    text = " ".join(str(reason or "").split())
    if not text:
        return afk_service.DEFAULT_REASON
    # メンション（`<@123>` / `<@&123>`）も無効化する。Embed は ping しないが、
    # 生の `<@123>` が並ぶと壊れた表示になるため、`escape_mentions` で崩す。
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text))


class Afk(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    @hybrid_command(name="afk", description="離席中を登録します（メンションされたら自動で返事をします）。")
    @app_commands.describe(reason="離席の理由（任意）")
    @commands.guild_only()
    async def afk(self, ctx: commands.Context, *, reason: str | None = None) -> None:
        assert ctx.guild is not None
        try:
            state = await afk_service.set_afk(self.bot.db, ctx.guild.id, ctx.author.id, reason)
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("登録できません", str(error)), mention_author=False)
            return
        embed = success_embed("離席中に設定しました", "メンションされたときに離席中と理由を自動で返します。")
        embed.add_field(name="理由", value=display_reason(state.reason), inline=False)
        embed.add_field(name="解除", value="このサーバーで通常のメッセージを送ると自動で解除されます。", inline=False)
        await personal_reply(ctx, embed=embed, mention_author=False)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        author = message.author
        if not isinstance(author, discord.Member):
            return
        # `/afk` 自身は解除の対象にしない（登録した直後に消えるのを防ぐ）。
        text = message.content.strip()
        first = text.split(maxsplit=1)[0] if text else ""
        if first == ".!afk":
            return
        if self.bot.user is not None and text.startswith(f"{self.bot.user.mention} afk"):
            return

        # AFK でない人のメッセージで毎回書き込みトランザクションを取らない
        # （接続は 1 本なので、無関係な書き込みを待たせてしまう）。
        previous = None
        try:
            if await afk_service.get_afk(self.bot.db, message.guild.id, author.id) is not None:
                previous = await afk_service.clear_afk(self.bot.db, message.guild.id, author.id)
        except Exception:
            logger.exception("AFK 状態の解除に失敗しました")
            previous = None

        if previous is not None:
            try:
                await message.channel.send(
                    embed=success_embed(
                        "おかえりなさい！",
                        f"{author.mention} さんの AFK を解除しました（理由: {display_reason(previous.reason)}）。\n"
                        f"{afk_service.summary(previous)}",
                    ),
                    allowed_mentions=discord.AllowedMentions(users=False),
                )
            except discord.HTTPException:
                logger.warning("AFK 解除の通知に失敗しました")

        if not message.mentions:
            return
        lines: list[str] = []
        for member in message.mentions:
            if member.bot or member.id == author.id:
                continue
            try:
                state = await afk_service.get_afk(self.bot.db, message.guild.id, member.id)
            except Exception:
                logger.exception("AFK 状態の取得に失敗しました")
                continue
            if state is not None:
                try:
                    count = await afk_service.increment_mention(self.bot.db, message.guild.id, member.id)
                except Exception:
                    logger.exception("AFK のメンション件数を更新できませんでした")
                    count = state.mention_count
                suffix = f"（離席中に {count} 件メンションされています）" if count else ""
                lines.append(f"{member.mention} は離席中です（理由: {display_reason(state.reason)}）{suffix}")
        if not lines:
            return
        try:
            await message.reply(
                embed=info_embed("離席中のメンバー", "\n".join(lines)),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("AFK の自動返信に失敗しました")


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Afk(bot))
