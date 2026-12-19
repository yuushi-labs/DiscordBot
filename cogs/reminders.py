"""リマインダー（`/remind`）— 指定時間後にメンションで通知する。"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    ephemeral_public_enabled,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    personal_reply,
    success_embed,
    warning_embed,
)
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


class ReminderActionsView(discord.ui.View):
    """通知メッセージのスヌーズ・完了ボタン（永続）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

        snooze_short: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="+10分",
            style=discord.ButtonStyle.primary,
            emoji="⏰",
            custom_id="reminders:snooze_short",
        )
        snooze_short.callback = self.snooze_short  # type: ignore[method-assign, assignment]
        self.add_item(snooze_short)

        snooze_long: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="+1時間",
            style=discord.ButtonStyle.primary,
            emoji="⏰",
            custom_id="reminders:snooze_long",
        )
        snooze_long.callback = self.snooze_long  # type: ignore[method-assign, assignment]
        self.add_item(snooze_long)

        done: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="完了",
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id="reminders:complete",
        )
        done.callback = self.complete  # type: ignore[method-assign, assignment]
        self.add_item(done)

    async def _reminder_for(
        self, interaction: discord.Interaction[DiscordBot]
    ) -> tuple[reminder_service.Reminder, discord.Message] | None:
        message = interaction.message
        if message is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return None
        reminder = await reminder_service.get_by_message(interaction.client.db, message.id)
        if reminder is None:
            await interaction.response.send_message(
                embed=error_embed("リマインダーが見つかりません", "すでに削除されている可能性があります。"),
                ephemeral=True,
            )
            return None
        if reminder.user_id != interaction.user.id:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このリマインダーの通知は本人だけが操作できます。"),
                ephemeral=True,
            )
            return None
        if reminder.completed_at is not None:
            await interaction.response.send_message(
                embed=warning_embed("すでに操作済みです", "この通知は完了またはスヌーズ済みです。"), ephemeral=True
            )
            return None
        return reminder, message

    async def snooze_short(self, interaction: discord.Interaction[DiscordBot]) -> None:
        await self._snooze(interaction, 10 * 60, "10 分")

    async def snooze_long(self, interaction: discord.Interaction[DiscordBot]) -> None:
        await self._snooze(interaction, 60 * 60, "1 時間")

    async def _snooze(self, interaction: discord.Interaction[DiscordBot], seconds: int, label: str) -> None:
        target = await self._reminder_for(interaction)
        if target is None:
            return
        reminder, message = target
        try:
            created = await reminder_service.snooze(
                interaction.client.db,
                message.id,
                interaction.user.id,
                seconds,
            )
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("スヌーズできません", str(error)), ephemeral=True)
            return
        if created is None:
            await interaction.response.send_message(
                embed=warning_embed("すでに操作済みです", "この通知は完了またはスヌーズ済みです。"), ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=success_embed(
                f"{label}後に再通知します",
                f"{_timestamp(created.due_at)} に同じ内容で通知します（番号: `{created.id}`）。",
            ),
            ephemeral=True,
        )
        try:
            await message.edit(
                content=f"⏰ リマインダー: {reminder.content}\n-# {label}後に再通知します（スヌーズ済み）",
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("スヌーズ後の通知メッセージ更新に失敗しました")

    async def complete(self, interaction: discord.Interaction[DiscordBot]) -> None:
        target = await self._reminder_for(interaction)
        if target is None:
            return
        reminder, message = target
        done = await reminder_service.complete(interaction.client.db, message.id, interaction.user.id)
        if not done:
            await interaction.response.send_message(
                embed=warning_embed("すでに操作済みです", "この通知は完了またはスヌーズ済みです。"), ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=success_embed("完了しました", "おつかれさまでした。"), ephemeral=True
        )
        try:
            await message.edit(
                content=f"✅ 完了: {reminder.content}",
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("完了後の通知メッセージ更新に失敗しました")


class Reminders(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        # ループの開始は on_ready（接続後）に行う。オフラインのテストでは起動しない。
        self.bot.add_view(ReminderActionsView())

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
            try:
                await self._deliver(reminder)
            except Exception:
                # 1 件の失敗でループ全体を止めない。しばらく再試行を待って後続を処理する。
                logger.exception("リマインダーの送信処理に失敗しました: %s", reminder.id)
                try:
                    await reminder_service.retry_later(self.bot.db, reminder.id)
                except Exception:
                    logger.exception("リマインダーの再試行時刻の保存に失敗しました: %s", reminder.id)

    async def _deliver(self, reminder: reminder_service.Reminder) -> None:
        """1 件のリマインダーを送信し、送信済みを記録する。"""
        # メンションは登録者本人だけを許可する（本文中のメンションで他の人を呼ばない）。
        allowed = discord.AllowedMentions(users=[discord.Object(id=reminder.user_id)], roles=False, everyone=False)
        content = f"<@{reminder.user_id}> ⏰ リマインダー: {reminder.content}"
        if reminder.dm:
            try:
                user = self.bot.get_user(reminder.user_id) or await self.bot.fetch_user(reminder.user_id)
                message = await user.send(content=content, view=ReminderActionsView(), allowed_mentions=allowed)
                await self._mark_sent(reminder, message, is_dm=True)
                return
            except (discord.Forbidden, discord.NotFound):
                logger.info("DM を送れないためチャンネルへ切り替えます: %s", reminder.id)
            except discord.HTTPException:
                # DM だけの失敗はチャンネルへの送信を試す（どちらも失敗したら再試行）。
                logger.exception("リマインダーの DM 送信に失敗しました: %s", reminder.id)
        channel = self.bot.get_channel(reminder.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(reminder.channel_id)
            except (discord.NotFound, discord.Forbidden):
                logger.warning("リマインダーの送信先が見つかりません: %s", reminder.channel_id)
                await reminder_service.mark_sent(self.bot.db, reminder.id)
                return
            except discord.HTTPException:
                logger.exception("リマインダーの送信先取得に失敗しました")
                await reminder_service.retry_later(self.bot.db, reminder.id)
                return
        if not isinstance(channel, discord.abc.Messageable):
            await reminder_service.mark_sent(self.bot.db, reminder.id)
            return
        try:
            message = await channel.send(
                content=content,
                view=ReminderActionsView(),
                allowed_mentions=allowed,
            )
        except discord.NotFound:
            logger.warning("リマインダーの送信先が見つかりません: %s", reminder.id)
            await reminder_service.mark_sent(self.bot.db, reminder.id)
            return
        except discord.Forbidden:
            # 権限が一時的に失われた可能性があるため、上限付きで再試行する
            # （上限時は retry_later() が終了状態を記録する）。
            logger.warning("リマインダーを送信できません（権限不足）: %s", reminder.id)
            await reminder_service.retry_later(self.bot.db, reminder.id)
            return
        except discord.HTTPException:
            logger.exception("リマインダーの送信に失敗しました: %s", reminder.id)
            await reminder_service.retry_later(self.bot.db, reminder.id)
            return
        await self._mark_sent(reminder, message, is_dm=False)

    async def _mark_sent(self, reminder: reminder_service.Reminder, message: discord.Message, *, is_dm: bool) -> None:
        """送信済みを記録する。送信中に取り消された場合は、送ってしまった通知を取り消す。"""
        marked = await reminder_service.mark_sent(self.bot.db, reminder.id, message.id)
        if marked:
            return
        logger.info("送信中に取り消されたリマインダーを取り下げます: %s", reminder.id)
        try:
            await message.delete()
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            try:
                await message.edit(content="（このリマインダーは取り消されました）", view=None)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                logger.warning("取り消し済み通知の後始末に失敗しました: %s", reminder.id)

    @reminder_loop.before_loop
    async def before_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()

    @hybrid_group(
        name="remind",
        description="指定した時間後にメンションでリマインドします。",
        invoke_without_command=True,
    )
    async def remind(self, ctx: commands.Context) -> None:
        await personal_reply(
            ctx,
            embed=info_embed(
                "リマインダーの使い方",
                "`/remind set 10m 牛乳を買う` のように登録します。\n"
                "`/remind list` で一覧、`/remind cancel <番号>` で取り消せます。\n"
                "期間は `30s` / `10m` / `2h` / `1d` / `1h30m` の形式です。",
            ),
            mention_author=False,
        )

    @group_command(remind, name="set", description="リマインダーを登録します。")
    @app_commands.describe(
        when="通知までの時間（例: 10m、2h、1d、1h30m）",
        content="通知する内容",
        destination="通知先（このチャンネル / DM）",
    )
    @app_commands.choices(
        destination=[
            app_commands.Choice(name="このチャンネル", value="channel"),
            app_commands.Choice(name="DM（送れないときはチャンネル）", value="dm"),
        ]
    )
    async def set_reminder(
        self,
        ctx: commands.Context,
        when: str,
        *,
        content: str,
        destination: str = "channel",
    ) -> None:
        try:
            seconds = duration.parse_duration(when)
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("時間の指定を確認してください", str(error)))
            return
        try:
            reminder = await reminder_service.create(
                self.bot.db,
                guild_id=ctx.guild.id if ctx.guild else None,
                channel_id=ctx.channel.id,
                user_id=ctx.author.id,
                content=content,
                seconds=seconds,
                dm=destination == "dm",
            )
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("登録できません", str(error)))
            return
        embed = success_embed(
            "リマインダーを登録しました",
            f"{_timestamp(reminder.due_at)} に通知します（番号: `{reminder.id}`）。",
        )
        field(embed, "内容", reminder.content, inline=False)
        field(embed, "通知までの時間", duration.format_duration(seconds), inline=True)
        field(embed, "通知先", "DM（届かない場合はこのチャンネル）" if reminder.dm else "このチャンネル", inline=True)
        await personal_reply(ctx, embed=embed)

    @group_command(remind, name="list", description="自分が登録しているリマインダーの一覧を表示します。")
    async def list_reminders(self, ctx: commands.Context) -> None:
        ephemeral = await ephemeral_public_enabled(ctx)
        items = await reminder_service.list_active(self.bot.db, ctx.author.id)
        embed = info_embed(
            "あなたのリマインダー", f"登録数: {len(items)} 件（最大 {reminder_service.MAX_ACTIVE_PER_USER} 件）"
        )
        if not items:
            embed.add_field(name="予定なし", value="`/remind set 10m 内容` で登録できます。", inline=False)
            await personal_reply(ctx, embed=embed)
            return
        # Discord の Embed は全体 6000 文字までなので、合計文字数でページを分ける。
        pages: list[list[tuple[str, str]]] = [[]]
        used = len(embed.title or "") + len(embed.description or "")
        for reminder in items:
            due = datetime.fromisoformat(reminder.due_at)
            remain = max(0, int((due - datetime.now(UTC)).total_seconds()))
            name = f"#{reminder.id} — {_timestamp(reminder.due_at)}"
            value = f"{reminder.content}\n残り: {duration.format_duration(remain)}" + (
                " ・ 通知先: DM" if reminder.dm else " ・ 通知先: チャンネル"
            )
            if pages[-1] and used + len(name) + len(value) > 5500:
                pages.append([])
                used = len(embed.title or "") + len(embed.description or "")
            pages[-1].append((name, value))
            used += len(name) + len(value)
        for index, page in enumerate(pages, start=1):
            page_embed = embed if index == 1 else info_embed("あなたのリマインダー")
            if len(pages) > 1:
                page_embed.description = f"登録数: {len(items)} 件（{index}/{len(pages)} ページ）"
            for name, value in page:
                page_embed.add_field(name=name, value=value, inline=False)
            if index == 1:
                await personal_reply(ctx, embed=page_embed)
            else:
                await ctx.send(embed=page_embed, ephemeral=ephemeral)

    async def reminder_number_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        """自分のリマインダー番号を内容つきで補完する。"""
        items = await reminder_service.list_active(self.bot.db, interaction.user.id)
        needle = current.strip().lower()
        choices: list[app_commands.Choice[int]] = []
        for item in items:
            name = f"#{item.id} {item.content}"
            if needle and needle not in name.lower() and needle not in str(item.id):
                continue
            choices.append(app_commands.Choice(name=name[:100], value=item.id))
        return choices[:25]

    @group_command(remind, name="cancel", description="リマインダーを取り消します。")
    @app_commands.describe(number="取り消すリマインダーの番号（/remind list で確認）")
    @app_commands.autocomplete(number=reminder_number_autocomplete)
    async def cancel(self, ctx: commands.Context, number: int) -> None:
        canceled = await reminder_service.cancel(self.bot.db, number, ctx.author.id)
        if not canceled:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "取り消せません", f"`#{number}` のリマインダーが見つかりません（自分のものだけ取り消せます）。"
                ),
                mention_author=False,
            )
            return
        await personal_reply(ctx, embed=success_embed("取り消しました", f"リマインダー `#{number}` を削除しました。"))


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Reminders(bot))
