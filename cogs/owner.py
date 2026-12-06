"""オーナー専用コマンド（Cog の個別ロード / アンロード / リロード・同期）。"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed, info_embed, success_embed

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

_NAME_RE = re.compile(r"[a-z_][a-z0-9_]*")


def _extension_error_hint(error: commands.ExtensionError) -> str:
    """Cog 操作の失敗理由を、例外全文を出さずに日本語で分類する。"""
    if isinstance(error, commands.ExtensionAlreadyLoaded):
        return "その Cog はすでに読み込まれています。"
    if isinstance(error, commands.ExtensionNotLoaded):
        return "その Cog は読み込まれていません。`cog list` で確認してください。"
    if isinstance(error, commands.ExtensionNotFound):
        return "その名前の Cog ファイルが見つかりません。"
    if isinstance(error, commands.NoEntryPointError):
        return "Cog に `setup()` 関数がありません。実装を確認してください。"
    return "Cog の読み込み中にエラーが発生しました。詳しくは Bot のログを確認してください。"


class Owner(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    @commands.hybrid_group(name="cog", description="Cog の管理（Bot オーナー専用）", invoke_without_command=True)
    @commands.is_owner()
    async def manage(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed("Cog 管理", "`.!cog list` / `.!cog reload <name>` のように実行してください。"),
                mention_author=False,
            )

    @manage.command(name="list", description="現在ロード中の Cog 一覧を表示します。")
    @commands.is_owner()
    async def list_cogs(self, ctx: commands.Context) -> None:
        names = sorted(self.bot.extensions)
        body = "\n".join(f"• `{name}`" for name in names) or "なし"
        await ctx.reply(embed=info_embed("ロード中の Cog", body), mention_author=False)

    @manage.command(name="load", description="指定した Cog をロードします。")
    @app_commands.describe(name="Cog 名（例: admin → cogs/admin.py）")
    @commands.is_owner()
    async def load_cog(self, ctx: commands.Context, name: str) -> None:
        if not _NAME_RE.fullmatch(name):
            await ctx.reply(
                embed=error_embed("Cog 名が不正です", "英小文字・数字・アンダースコアのみ使えます。"),
                mention_author=False,
            )
            return
        await ctx.defer()
        try:
            await self.bot.load_extension(f"cogs.{name}")
        except commands.ExtensionError as exc:
            logger.exception("Cog のロードに失敗しました: cogs.%s", name)
            await ctx.send(embed=error_embed("ロードに失敗しました", _extension_error_hint(exc)))
            return
        await ctx.send(embed=success_embed("ロード完了", f"`cogs.{name}` を読み込みました。"))

    @manage.command(name="unload", description="指定した Cog をアンロードします。")
    @app_commands.describe(name="Cog 名（例: admin → cogs/admin.py）")
    @commands.is_owner()
    async def unload_cog(self, ctx: commands.Context, name: str) -> None:
        if not _NAME_RE.fullmatch(name):
            await ctx.reply(
                embed=error_embed("Cog 名が不正です", "英小文字・数字・アンダースコアのみ使えます。"),
                mention_author=False,
            )
            return
        await ctx.defer()
        try:
            await self.bot.unload_extension(f"cogs.{name}")
        except commands.ExtensionError as exc:
            logger.exception("Cog のアンロードに失敗しました: cogs.%s", name)
            await ctx.send(embed=error_embed("アンロードに失敗しました", _extension_error_hint(exc)))
            return
        await ctx.send(embed=success_embed("アンロード完了", f"`cogs.{name}` を停止しました。"))

    @manage.command(name="reload", description="指定した Cog をリロードします。")
    @app_commands.describe(name="Cog 名（例: admin → cogs/admin.py）")
    @commands.is_owner()
    async def reload_cog(self, ctx: commands.Context, name: str) -> None:
        if not _NAME_RE.fullmatch(name):
            await ctx.reply(
                embed=error_embed("Cog 名が不正です", "英小文字・数字・アンダースコアのみ使えます。"),
                mention_author=False,
            )
            return
        await ctx.defer()
        try:
            await self.bot.reload_extension(f"cogs.{name}")
        except commands.ExtensionError as exc:
            logger.exception("Cog のリロードに失敗しました: cogs.%s", name)
            await ctx.send(embed=error_embed("リロードに失敗しました", _extension_error_hint(exc)))
            return
        await ctx.send(embed=success_embed("リロード完了", f"`cogs.{name}` を再読み込みしました。"))

    @commands.hybrid_command(name="sync", description="スラッシュコマンドを同期します（Bot オーナー専用）。")
    @commands.is_owner()
    async def sync(self, ctx: commands.Context) -> None:
        await ctx.defer()
        lines: list[str] = []
        dev_guild_id = getattr(getattr(self.bot, "settings", None), "dev_guild_id", None)
        if dev_guild_id is not None:
            guild = discord.Object(id=dev_guild_id)
            self.bot.tree.copy_global_to(guild=guild)
            guild_synced = await self.bot.tree.sync(guild=guild)
            lines.append(f"開発ギルド（{dev_guild_id}）: {len(guild_synced)} 件")
        global_synced = await self.bot.tree.sync()
        lines.append(f"グローバル: {len(global_synced)} 件")
        await ctx.send(embed=success_embed("同期完了", "\n".join(lines)))


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Owner(bot))
