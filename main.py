"""エントリポイント。起動・Cog 列挙・setup_hook のみを担う。"""

from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed
from config.settings import Settings, load_settings
from services.database import Database

logger = logging.getLogger(__name__)

INITIAL_COGS: tuple[str, ...] = (
    "cogs.owner",
    "cogs.help",
    "cogs.setup",
    "cogs.admin",
    "cogs.antiraid",
    "cogs.rolepanel",
    "cogs.welcome",
    "cogs.tickets",
    "cogs.polls",
    "cogs.reminders",
    "cogs.tags",
    "cogs.afk",
    "cogs.giveaway",
    "cogs.tools",
    "cogs.info",
)


def command_error_embed(error: commands.CommandError) -> discord.Embed:
    if isinstance(error, commands.NotOwner):
        return error_embed("オーナー専用です", "このコマンドは Bot オーナーだけが実行できます。")
    if isinstance(error, commands.BotMissingPermissions):
        return error_embed("Bot の権限が不足しています", f"必要な権限: `{', '.join(error.missing_permissions)}`")
    if isinstance(error, commands.MissingPermissions):
        return error_embed("権限がありません", f"必要な権限: `{', '.join(error.missing_permissions)}`")
    if isinstance(error, commands.CheckFailure):
        return error_embed("権限がありません", "このコマンドを実行する権限がありません。")
    if isinstance(error, commands.MemberNotFound):
        return error_embed("メンバーが見つかりません", "対象のメンバーを指定し直してください。")
    if isinstance(error, commands.MissingRequiredArgument):
        return error_embed("引数が足りません", f"`{error.param.name}` を指定してください。")
    if isinstance(error, commands.BadArgument):
        # 例外全文（内部の型名など）は出さず、固定の案内にする。
        return error_embed("引数が正しくありません", "指定した値の形式や対象を確認して、もう一度実行してください。")
    if isinstance(error, commands.CommandOnCooldown):
        return error_embed("少し待ってください", f"あと {error.retry_after:.1f} 秒で再実行できます。")
    if isinstance(error, commands.CommandInvokeError):
        if isinstance(error.original, discord.Forbidden):
            return error_embed("Discord に拒否されました", "Bot の権限やロールの位置を確認してください。")
        if isinstance(error.original, discord.NotFound):
            return error_embed("対象が見つかりません", "すでに削除・退出している可能性があります。")
    return error_embed(
        "エラーが発生しました", "時間をおいて再試行してください。詳しくは Bot のログを確認してください。"
    )


class DiscordBot(commands.Bot):
    def __init__(self, *, settings: Settings, db: Database) -> None:
        intents = discord.Intents.default()
        # 特権インテント。Discord Developer Portal 側でも ON にしないと届かない。
        intents.members = True
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(".!"),
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            help_command=None,  # 既定 help はハイブリッドでないため無効化
        )
        self.settings = settings
        self.db = db

    async def setup_hook(self) -> None:
        self.tree.on_error = self.on_tree_error
        await self.db.connect()
        for extension in INITIAL_COGS:
            await self.load_extension(extension)
            logger.info("Cog をロードしました: %s", extension)
        if self.settings.dev_guild_id is not None:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info("開発ギルドへ即時同期しました: %s (%d 件)", self.settings.dev_guild_id, len(synced))

    async def on_ready(self) -> None:
        logger.info("ログインしました: %s (id=%s)", self.user, getattr(self.user, "id", None))

    async def close(self) -> None:
        await self.db.close()
        await super().close()

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """スラッシュ実行のチェック失敗・引数エラーはここに来る。"""
        if isinstance(error, app_commands.CommandInvokeError):
            original = error.original
            if isinstance(original, commands.CommandError):
                embed = command_error_embed(original)
            elif isinstance(original, discord.Forbidden):
                embed = error_embed("Discord に拒否されました", "Bot の権限やロールの位置を確認してください。")
            else:
                logger.exception("スラッシュコマンドで例外が発生しました", exc_info=original)
                embed = error_embed("エラーが発生しました", "時間をおいて再試行してください。")
        elif isinstance(error, app_commands.CheckFailure):
            embed = error_embed("権限がありません", "このコマンドを実行する権限がありません。")
        elif isinstance(error, app_commands.CommandOnCooldown):
            embed = error_embed("少し待ってください", f"あと {error.retry_after:.1f} 秒で再実行できます。")
        else:
            logger.error("スラッシュコマンドのエラー: %r", error)
            embed = error_embed("エラーが発生しました", "時間をおいて再試行してください。")

        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        """プレフィックス実行と、ハイブリッドコマンドの実行時例外はここに来る。"""
        if isinstance(error, commands.CommandNotFound):
            return
        embed = command_error_embed(error)
        if isinstance(error, commands.CommandInvokeError):
            logger.exception("コマンド内で例外が発生しました", exc_info=error.original)
        else:
            logger.info("コマンドエラー: %r", error)
        try:
            if ctx.interaction is not None and ctx.interaction.response.is_done():
                await ctx.send(embed=embed)
            else:
                await ctx.reply(embed=embed, mention_author=False)
        except discord.HTTPException:
            logger.exception("エラー Embed の送信に失敗しました")


async def main() -> None:
    settings = load_settings()
    discord.utils.setup_logging(level=settings.log_level)
    bot = DiscordBot(settings=settings, db=Database(settings.db_path))
    async with bot:
        await bot.start(settings.token)


if __name__ == "__main__":
    asyncio.run(main())
