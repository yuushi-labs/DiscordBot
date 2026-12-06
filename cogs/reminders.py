"""リマインダー（`/remind`）— 指定時間後にメンションで通知する。"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import error_embed, field, info_embed, success_embed
from services import duration
from services import reminders as reminder_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def _timestamp(iso: str) -> str:
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    return f"<t:{int(moment.timestamp())}:R>"


class Reminders(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        # ループの開始は on_ready（接続後）に行う。オフラインのテストでは起動しない。
        return None

    async def cog_unload(self) -> None:
        if self.reminder_loop.is_running():
            self.reminder_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.reminder_loop.is_running():
            self.reminder_loop.start()

    @tasks.loop(seconds=20)
    async def reminder_loop(self) -> None:
        try:
            due = await reminder_service.due(self.bot.db)
        except Exception:
            logger.exception("リマインダーの期限確認に失敗しました")
            return
        for reminder in due:
            channel = self.bot.get_channel(reminder.channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(reminder.channel_id)
                except (discord.NotFound, discord.Forbidden):
                    logger.warning("リマインダーの送信先が見つかりません: %s", reminder.channel_id)
                    await reminder_service.mark_sent(self.bot.db, reminder.id)
                    continue
                except discord.HTTPException:
                    logger.exception("リマインダーの送信先取得に失敗しました")
                    continue
            if not isinstance(channel, discord.abc.Messageable):
                await reminder_service.mark_sent(self.bot.db, reminder.id)
                continue
            try:
                await channel.send(
                    content=f"<@{reminder.user_id}> ⏰ リマインダー: {reminder.content}",
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
            except (discord.Forbidden, discord.NotFound):
                logger.warning("リマインダーを送信できません: %s", reminder.id)
            except discord.HTTPException:
                logger.exception("リマインダーの送信に失敗しました: %s", reminder.id)
                continue
            await reminder_service.mark_sent(self.bot.db, reminder.id)

    @reminder_loop.before_loop
    async def before_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()

    @commands.hybrid_group(
        name="remind",
        description="指定した時間後にメンションでリマインドします。",
        invoke_without_command=True,
    )
    async def remind(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "リマインダーの使い方",
                "`/remind set 10m 牛乳を買う` のように登録します。\n"
                "`/remind list` で一覧、`/remind cancel <番号>` で取り消せます。\n"
                "期間は `30s` / `10m` / `2h` / `1d` / `1h30m` の形式です。",
            ),
            mention_author=False,
        )

    @remind.command(name="set", description="リマインダーを登録します。")
    @app_commands.describe(when="通知までの時間（例: 10m、2h、1d、1h30m）", content="通知する内容")
    async def set_reminder(self, ctx: commands.Context, when: str, *, content: str) -> None:
        try:
            seconds = duration.parse_duration(when)
        except ValueError as error:
            await ctx.reply(embed=error_embed("時間の指定を確認してください", str(error)), mention_author=False)
            return
        try:
            reminder = await reminder_service.create(
                self.bot.db,
                guild_id=ctx.guild.id if ctx.guild else None,
                channel_id=ctx.channel.id,
                user_id=ctx.author.id,
                content=content,
                seconds=seconds,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("登録できません", str(error)), mention_author=False)
            return
        embed = success_embed(
            "リマインダーを登録しました",
            f"{_timestamp(reminder.due_at)} に通知します（番号: `{reminder.id}`）。",
        )
        field(embed, "内容", reminder.content, inline=False)
        field(embed, "通知までの時間", duration.format_duration(seconds), inline=True)
        await ctx.reply(embed=embed, mention_author=False)

    @remind.command(name="list", description="自分が登録しているリマインダーの一覧を表示します。")
    async def list_reminders(self, ctx: commands.Context) -> None:
        items = await reminder_service.list_active(self.bot.db, ctx.author.id)
        embed = info_embed("あなたのリマインダー", f"登録数: {len(items)} 件")
        if not items:
            embed.add_field(name="予定なし", value="`/remind set 10m 内容` で登録できます。", inline=False)
        for reminder in items[:25]:
            due = datetime.fromisoformat(reminder.due_at)
            remain = max(0, int((due - datetime.now(UTC)).total_seconds()))
            embed.add_field(
                name=f"#{reminder.id} — {_timestamp(reminder.due_at)}",
                value=f"{reminder.content}\n残り: {duration.format_duration(remain)}",
                inline=False,
            )
        await ctx.reply(embed=embed, mention_author=False)

    @remind.command(name="cancel", description="リマインダーを取り消します。")
    @app_commands.describe(number="取り消すリマインダーの番号（/remind list で確認）")
    async def cancel(self, ctx: commands.Context, number: int) -> None:
        canceled = await reminder_service.cancel(self.bot.db, number, ctx.author.id)
        if not canceled:
            await ctx.reply(
                embed=error_embed(
                    "取り消せません", f"`#{number}` のリマインダーが見つかりません（自分のものだけ取り消せます）。"
                ),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed("取り消しました", f"リマインダー `#{number}` を削除しました。"), mention_author=False
        )


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Reminders(bot))
