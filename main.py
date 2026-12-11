"""エントリポイント。起動・Cog 列挙・setup_hook・Web ダッシュボードの同時起動を担う。"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import Any

import discord
import uvicorn
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import channel_overwrite_entries, error_embed
from config.settings import Settings, load_settings
from services import bot_bridge, command_stats
from services.database import Database
from web.config import WebSettings

logger = logging.getLogger(__name__)

INITIAL_COGS: tuple[str, ...] = (
    "cogs.owner",
    "cogs.help",
    "cogs.setup",
    "cogs.admin",
    "cogs.logging",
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

# systemd（`Restart=on-failure`）に「異常終了 → 再起動」と伝えるための終了コード。
RESTART_EXIT_CODE = 42
# 再起動時に Web サーバーが止まるのを待つ上限（秒）。
WEB_SHUTDOWN_TIMEOUT = 10.0


def restart_process(
    *,
    env: Mapping[str, str] | None = None,
    argv: Sequence[str] | None = None,
    executable: str | None = None,
    exit_func: Any = None,
    exec_func: Any = None,
) -> str:
    """プロセスを確実に再起動する（戻り値は選んだ方法。テスト用に差し替え可能）。

    - systemd 配下（`INVOCATION_ID` / `JOURNAL_STREAM` あり）: `Restart=on-failure` で
      再起動されるよう、正常終了ではないコード（`RESTART_EXIT_CODE`）で終了する。
      `Restart=always` にしている場合はどのコードでも再起動される。
    - それ以外（`python main.py` の直実行など）: `os.execv` で同じプロセスを置き換える。
      ポートを閉じたあとに呼ぶ前提なので、待ち受けの競合は起きない。
    """
    environment = os.environ if env is None else env
    arguments = list(sys.argv if argv is None else argv)
    program = executable or sys.executable
    leave = exit_func or sys.exit
    replace = exec_func or os.execv
    if environment.get("INVOCATION_ID") or environment.get("JOURNAL_STREAM"):
        leave(RESTART_EXIT_CODE)
        return "systemd"
    replace(program, [program, *arguments])
    return "exec"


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


def bridge_snapshot(bot: commands.Bot) -> dict[str, Any]:
    """Web ダッシュボードへ渡す Bot の状態（`services/` は discord に依存しない）。"""
    latency = bot.latency
    guilds: list[dict[str, Any]] = []
    for guild in bot.guilds:
        me = guild.me
        # ロールごとのチャンネル権限上書き（非公開チャンネルの閲覧などを Web 側で検証する）。
        role_overwrites = channel_overwrite_entries(guild)
        guilds.append(
            {
                "id": guild.id,
                "name": guild.name,
                "member_count": guild.member_count,
                # Web 側で「Bot が付けられるロールか」を判定するために最上位ロールの位置を渡す。
                "bot_top_role_position": me.top_role.position if me is not None else None,
                "bot_permissions": me.guild_permissions.value if me is not None else 0,
                "channels": [
                    {"id": channel.id, "name": channel.name, "type": str(channel.type)} for channel in guild.channels
                ],
                "roles": [
                    {
                        "id": role.id,
                        "name": role.name,
                        "position": role.position,
                        "color": role.color.value,
                        # 危険権限・外部連携・@everyone の判定に使う（値は公開情報）。
                        "permissions": role.permissions.value,
                        "managed": role.managed,
                        "is_default": role.is_default(),
                        # チャンネル単位の上書き（カテゴリ合成済み）。権限の昇格判定に使う。
                        "channel_overwrites": {
                            str(channel_id): {"allow": allow, "private": private}
                            for channel_id, (allow, private) in role_overwrites.get(role.id, {}).items()
                        },
                    }
                    for role in reversed(guild.roles)
                ],
            }
        )
    return {
        "ready": bot.is_ready(),
        "user": str(bot.user) if bot.user else None,
        "guilds": guilds,
        "latency_ms": round(latency * 1000) if math.isfinite(latency) else None,
    }


def build_web_server(
    web_settings: WebSettings,
    *,
    ready_event: asyncio.Event | None = None,
    forwarded_allow_ips: str | None = None,
) -> uvicorn.Server | None:
    """`WEB_ENABLED=false` なら `None`。テストからも組み立てを確認できるよう関数に切り出す。

    リバースプロキシ（Cloudflare Tunnel など）配下では `X-Forwarded-Proto` を信頼しないと
    リクエストが `http` と判定され、Cookie の `Secure` / OAuth2 の戻り先の判定が
    環境によって変わってしまう。そのため接続元の許可を明示する。
    """
    if not web_settings.enabled:
        return None
    from web.app import create_app

    config = uvicorn.Config(
        create_app(settings=web_settings, ready_event=ready_event),
        host=web_settings.host,
        port=web_settings.port,
        log_level="warning",
        lifespan="on",
        proxy_headers=True,
        forwarded_allow_ips=forwarded_allow_ips or web_settings.forwarded_allow_ips,
    )
    return uvicorn.Server(config)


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
        # Web ダッシュボードが同じ DB に接続する前に、マイグレーション完了を伝える。
        self.db_ready = asyncio.Event()
        # `/restart` `/update` 用: 併走している Web サーバーの実体と、再起動の要求フラグ。
        self.web_server: uvicorn.Server | None = None
        self.restart_requested: bool = False

    async def setup_hook(self) -> None:
        self.tree.on_error = self.on_tree_error
        await self.db.connect()
        self.db_ready.set()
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
        if not self.bridge_loop.is_running():
            self.bridge_loop.start()

    @tasks.loop(seconds=20)
    async def bridge_loop(self) -> None:
        """Web ダッシュボード向けの状態スナップショットを定期的に更新する。"""
        bot_bridge.set_snapshot(bridge_snapshot(self))

    @bridge_loop.before_loop
    async def before_bridge_loop(self) -> None:
        await self.wait_until_ready()

    async def close(self) -> None:
        if self.bridge_loop.is_running():
            self.bridge_loop.cancel()
        await self.db.close()
        await super().close()

    async def restart(self, *, delay: float = 1.0) -> None:
        """Bot と Web サーバーを閉じてからプロセスを再起動する（`/restart` `/update` 用）。

        先に `should_exit` を立てて uvicorn を正常終了させ（待ち受けポートを解放）、
        `close()` で Bot の接続・DB を閉じる。実際の再起動は `main()` が
        `restart_process()`（systemd は `Restart=on-failure`、直実行は `os.execv`）で行う。
        """
        self.restart_requested = True
        if delay > 0:
            # 応答の Embed を送り切ってから落とす。
            await asyncio.sleep(delay)
        if self.web_server is not None:
            self.web_server.should_exit = True
        await self.close()

    async def _record_command(self, command_name: str | None, guild_id: int | None, *, success: bool) -> None:
        if not command_name or not self.db.connected:
            return
        try:
            await command_stats.record(self.db, guild_id=guild_id, command=command_name, success=success)
        except Exception:
            logger.exception("コマンド実行統計の記録に失敗しました: %s", command_name)

    async def on_command_completion(self, ctx: commands.Context) -> None:
        # スラッシュ実行は `on_app_command_completion` でも通知されるため、二重計上を避ける。
        if ctx.interaction is not None:
            return
        await self._record_command(
            ctx.command.qualified_name if ctx.command else None,
            ctx.guild.id if ctx.guild else None,
            success=True,
        )

    async def on_app_command_completion(
        self, interaction: discord.Interaction, command: app_commands.Command | app_commands.ContextMenu
    ) -> None:
        await self._record_command(command.qualified_name, interaction.guild_id, success=True)

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """スラッシュ実行のチェック失敗・引数エラーはここに来る。"""
        await self._record_command(
            interaction.command.qualified_name if interaction.command else None,
            interaction.guild_id,
            success=False,
        )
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
        await self._record_command(
            ctx.command.qualified_name if ctx.command else None,
            ctx.guild.id if ctx.guild else None,
            success=False,
        )
        embed = command_error_embed(error)
        if isinstance(error, commands.CommandInvokeError):
            logger.exception("コマンド内で例外が発生しました", exc_info=error.original)
        else:
            logger.info("コマンドエラー: %r", error)
        try:
            if ctx.interaction is not None:
                # スラッシュ／ハイブリッド実行のエラーは、実行した本人だけに見せる
                # （チャンネルに内部エラーを晒さない）。
                if ctx.interaction.response.is_done():
                    await ctx.interaction.followup.send(embed=embed, ephemeral=True)
                else:
                    await ctx.interaction.response.send_message(embed=embed, ephemeral=True)
            else:
                await ctx.reply(embed=embed, mention_author=False)
        except discord.HTTPException:
            logger.exception("エラー Embed の送信に失敗しました")


async def run_bot_and_web(bot: DiscordBot, settings: Settings) -> None:
    """Bot と Web ダッシュボードを同じイベントループで並行起動する。

    どちらかが終わったら、もう一方も **正常終了** させてから戻る（`/restart` で
    Web の待ち受けポートを確実に閉じてからプロセスを入れ替えるため）。
    """
    web_server = build_web_server(
        WebSettings.from_settings(settings),
        ready_event=bot.db_ready,
        forwarded_allow_ips=settings.web_forwarded_allow_ips,
    )
    # `/restart` から Web サーバーを止められるように持たせる。
    bot.web_server = web_server
    bot_task: asyncio.Task[Any] = asyncio.create_task(bot.start(settings.token), name="discord-bot")
    tasks_set: set[asyncio.Task[Any]] = {bot_task}
    if web_server is not None:
        tasks_set.add(asyncio.create_task(web_server.serve(), name="web-dashboard"))
        logger.info("Web ダッシュボードを起動しました: http://%s:%s", settings.web_host, settings.web_port)
    else:
        logger.info("WEB_ENABLED=false のため Web ダッシュボードは起動しません。")
    try:
        done, pending = await asyncio.wait(tasks_set, return_when=asyncio.FIRST_COMPLETED)
        if web_server is not None and not getattr(web_server, "should_exit", False):
            # uvicorn に正常終了を指示し、待ち受けポートを閉じさせる。
            web_server.should_exit = True
        if pending:
            finished, still_pending = await asyncio.wait(pending, timeout=WEB_SHUTDOWN_TIMEOUT)
            for task in still_pending:
                task.cancel()
            for task in still_pending:
                with suppress(asyncio.CancelledError):
                    await task
            done |= finished
        for task in done:
            exception = task.exception()
            if exception is not None:
                raise exception
    finally:
        for task in tasks_set:
            if not task.done():
                task.cancel()


async def main() -> None:
    settings = load_settings()
    discord.utils.setup_logging(level=settings.log_level)
    bot = DiscordBot(settings=settings, db=Database(settings.db_path))
    async with bot:
        await run_bot_and_web(bot, settings)
    if bot.restart_requested:
        # Bot・Web（ポート 8080）は閉じた状態なので、そのままプロセスを入れ替える。
        logger.info("再起動します（Web サーバーは停止済み）")
        restart_process()


if __name__ == "__main__":
    asyncio.run(main())
