"""オーナー専用コマンド（Cog の個別ロード / アンロード / リロード・同期・再起動・自己更新）。"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    error_embed,
    field,
    group_command,
    hybrid_command,
    hybrid_group,
    info_embed,
    personal_reply,
    success_embed,
)
from services import update as update_service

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


def _env_sync_field(embed: discord.Embed, result: update_service.EnvSyncResult, *, note: str = "") -> None:
    """`.env` の自動補完の結果を、追加したキー名だけで 1 フィールドにする（値は絶対に出さない）。"""
    if not result.ok:
        field(
            embed,
            "`.env` の自動補完",
            f"{result.summary}\n既存の設定は変更していません。必要なら `.env.example` を見て手で追加してください。",
            inline=False,
        )
        return
    if result.skipped:
        # `.env` が無いときの作成案内など（何も追加しなかったが伝えるべきこと）。
        field(embed, "`.env` の自動補完", result.summary, inline=False)
        return
    if result.added_keys:
        keys = [f"`{name}`" for name in result.added_keys[:20]]
        if len(result.added_keys) > 20:
            keys.append(f"ほか {len(result.added_keys) - 20} 項目")
        body = "既存の値は変更せず、不足していた項目だけを追加しました。\n" + "\n".join(keys)
        if note:
            body += f"\n{note}"
        field(embed, "追加した .env 項目", body, inline=False)
    if result.malformed_keys:
        # 値は出さず、追加できなかったキー名だけを知らせる。
        names = [f"`{name}`" for name in result.malformed_keys[:20]]
        if len(result.malformed_keys) > 20:
            names.append(f"ほか {len(result.malformed_keys) - 20} 項目")
        field(
            embed,
            "`.env` に追加できなかった項目",
            "`.env.example` の項目が自動追加できない形式です（値のクォートが閉じていない／環境変数名に使えない文字がある）。手で確認してください。\n"
            + "\n".join(names),
            inline=False,
        )


class Owner(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    @hybrid_group(name="cog", description="Cog の管理（Bot オーナー専用）", invoke_without_command=True)
    @commands.is_owner()
    async def manage(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed("Cog 管理", "`.!cog list` / `.!cog reload <name>` のように実行してください。"),
                mention_author=False,
            )

    @group_command(manage, name="list", description="現在ロード中の Cog 一覧を表示します。")
    @commands.is_owner()
    async def list_cogs(self, ctx: commands.Context) -> None:
        names = sorted(self.bot.extensions)
        body = "\n".join(f"• `{name}`" for name in names) or "なし"
        await ctx.reply(embed=info_embed("ロード中の Cog", body), mention_author=False)

    @group_command(manage, name="load", description="指定した Cog をロードします。")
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

    @group_command(manage, name="unload", description="指定した Cog をアンロードします。")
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

    @group_command(manage, name="reload", description="指定した Cog をリロードします。")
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

    @hybrid_command(name="sync", description="スラッシュコマンドを同期します（Bot オーナー専用）。")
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

    @hybrid_command(name="restart", description="Bot と Web サーバーをきれいに再起動します（Bot オーナー専用）。")
    @commands.is_owner()
    async def restart_command(self, ctx: commands.Context) -> None:
        """接続を切ってプロセスを入れ替える（systemd / 直実行の両方に対応）。"""
        await personal_reply(
            ctx,
            embed=info_embed(
                "再起動しています…",
                "Web サーバー（ポート 8080）も止めてから入れ替えます。\n"
                "数秒で接続が切れ、自動で再接続します（ラズパイの `systemd` と直接実行のどちらでも動きます）。",
            ),
        )
        logger.warning("オーナーからの要求で Bot を再起動します（user=%s）", ctx.author.id)
        await self.bot.restart(delay=1.0)

    @hybrid_command(
        name="update", description="最新コードを取得し、更新があれば自動で再起動します（Bot オーナー専用）。"
    )
    @commands.is_owner()
    async def update_command(self, ctx: commands.Context) -> None:
        # `git pull` に時間がかかるので、先に「処理中」を返す（3 秒タイムアウト対策）。
        await ctx.defer()
        result = await update_service.git_pull()
        if not result.ok:
            await ctx.send(
                embed=error_embed(
                    "更新できませんでした",
                    f"{result.summary}\n再起動はしていません。\n\n{_clip(result.detail, 900)}",
                )
            )
            return
        # 新しいバージョンで追加された設定項目を、既存の値を壊さず `.env` に補う。
        # ファイル I/O（fsync）でイベントループを止めないよう、スレッドで実行する。
        try:
            env_sync = await asyncio.to_thread(update_service.sync_env_from_example)
        except Exception:
            # 補完の失敗で、依存の更新や再起動まで止めない。
            logger.exception("`.env` の自動補完で予期しないエラーが発生しました")
            env_sync = update_service.EnvSyncResult(
                ok=False, summary="`.env` の自動補完で予期しないエラーが発生しました（既存の設定は変更していません）"
            )
        if result.already_latest:
            embed = info_embed("すでに最新です", "`git pull --ff-only` で変更はありませんでした。")
            _env_sync_field(embed, env_sync, note="追加した項目は次回の起動から有効になります。")
            await ctx.send(embed=embed)
            return

        embed = success_embed("最新のコードに更新しました", "依存関係を確認してから自動で再起動します。")
        field(embed, "コミット", result.commit_range or "不明", inline=False)
        if result.changed_files:
            files = [f"`{name}`" for name in result.changed_files[:20]]
            if len(result.changed_files) > 20:
                files.append(f"ほか {len(result.changed_files) - 20} ファイル")
            field(embed, "変更されたファイル", "\n".join(files), inline=False)
        _env_sync_field(embed, env_sync, note="追加した項目は再起動後に有効になります。")
        if result.requirements_changed:
            install = await update_service.install_requirements()
            field(embed, "依存パッケージ", install.summary, inline=False)
            if not install.ok:
                embed.title = "更新しましたが、依存パッケージの更新に失敗しました"
                embed.colour = discord.Color.orange()
                field(embed, "pip の出力", _clip(install.detail, 800), inline=False)
                await ctx.send(embed=embed)
                return  # 足りない依存で再起動しない（手で直してもらう）
        await ctx.send(embed=embed)
        logger.warning("オーナーからの要求でコードを更新して再起動します（user=%s）", ctx.author.id)
        await self.bot.restart(delay=1.5)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Owner(bot))
