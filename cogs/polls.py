"""投票・アンケート（`/poll`）— ボタン式のアンケートを投稿し、その場で集計する。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import error_embed, field, info_embed, success_embed, warning_embed
from services import duration as duration_service
from services import polls as poll_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

OPTION_LABELS = ("A", "B", "C", "D", "E")
AUTO_CLOSE_MIN_SECONDS = 60
AUTO_CLOSE_MAX_SECONDS = 30 * 24 * 60 * 60


def _timestamp(iso: str) -> str:
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    return f"<t:{int(moment.timestamp())}:R>"


def bar(count: int, total: int, *, width: int = 12) -> str:
    if total <= 0:
        return "░" * width
    filled = max(1, round(count / total * width)) if count else 0
    return "█" * filled + "░" * (width - filled)


def poll_embed(
    poll: poll_service.Poll,
    counts: dict[str, int],
    *,
    voters: dict[str, list[int]] | None = None,
    total: int = 0,
    ended: bool = False,
) -> discord.Embed:
    state = "🔒 締め切りました" if ended else "🟢 投票受付中"
    mode = "複数選択可" if poll.multiple else "1 つだけ"
    visibility = "匿名" if poll.anonymous else "投票者を表示"
    embed = info_embed(poll.title, f"{state} ・ {mode} ・ {visibility}")
    for index, option in enumerate(poll.options):
        value = counts.get(option.id, 0)
        percent = (value / total * 100) if total else 0.0
        lines = [f"{bar(value, total)} **{value} 票** ({percent:.0f}%)"]
        if not poll.anonymous and voters:
            names = voters.get(option.id, [])
            if names:
                shown = "、".join(f"<@{user_id}>" for user_id in names[:15])
                if len(names) > 15:
                    shown += f" ほか {len(names) - 15} 人"
                lines.append(shown)
        embed.add_field(
            name=f"{OPTION_LABELS[index]}. {option.label}",
            value="\n".join(lines),
            inline=False,
        )
    embed.set_footer(text=f"投票者数: {total} 人" + (" ・ 締切済み" if ended else ""))
    if poll.ends_at:
        field(
            embed,
            "締切",
            _timestamp(poll.ends_at) + ("（終了）" if ended else ""),
            inline=True,
        )
    return embed


class PollView(discord.ui.View):
    """投票の永続 View（`cog_load()` で登録する）。"""

    def __init__(self, poll: poll_service.Poll | None = None) -> None:
        super().__init__(timeout=None)
        ended = poll is not None and poll.ended
        options = poll.options if poll is not None else []

        def label_for(index: int) -> str:
            if index < len(options):
                return f"{OPTION_LABELS[index]}. {options[index].label}"[:80]
            return f"選択肢 {OPTION_LABELS[index]}"

        button_a = discord.ui.Button(
            label=label_for(0),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:a",
            row=0,
            disabled=len(options) <= 0 or ended,
        )
        button_a.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_a)

        button_b = discord.ui.Button(
            label=label_for(1),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:b",
            row=0,
            disabled=len(options) <= 1 or ended,
        )
        button_b.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_b)

        button_c = discord.ui.Button(
            label=label_for(2),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:c",
            row=0,
            disabled=len(options) <= 2 or ended,
        )
        button_c.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_c)

        button_d = discord.ui.Button(
            label=label_for(3),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:d",
            row=1,
            disabled=len(options) <= 3 or ended,
        )
        button_d.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_d)

        button_e = discord.ui.Button(
            label=label_for(4),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:e",
            row=1,
            disabled=len(options) <= 4 or ended,
        )
        button_e.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_e)

        mine = discord.ui.Button(
            label="自分の投票を確認",
            style=discord.ButtonStyle.secondary,
            emoji="📊",
            custom_id="poll:mine",
            row=2,
        )
        mine.callback = self.show_my_votes  # type: ignore[method-assign]
        self.add_item(mine)

        reset = discord.ui.Button(
            label="投票を取り消す",
            style=discord.ButtonStyle.secondary,
            emoji="↩️",
            custom_id="poll:reset",
            row=2,
            disabled=ended,
        )
        reset.callback = self.reset_votes  # type: ignore[method-assign]
        self.add_item(reset)

        end = discord.ui.Button(
            label="締め切る",
            style=discord.ButtonStyle.danger,
            emoji="🔒",
            custom_id="poll:end",
            row=2,
            disabled=ended,
        )
        end.callback = self.end_poll  # type: ignore[method-assign]
        self.add_item(end)

    async def show_my_votes(self, interaction: discord.Interaction) -> None:
        if interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        poll = await poll_service.get(db, interaction.message.id)
        if poll is None:
            await interaction.response.send_message(
                embed=error_embed("投票が見つかりません", "このアンケートは登録されていません。"), ephemeral=True
            )
            return
        chosen = await poll_service.votes_of(db, interaction.message.id, interaction.user.id)
        labels = [f"• {option.label}" for option in poll.options if option.id in chosen]
        embed = info_embed(
            "📊 あなたの投票",
            "\n".join(labels) if labels else "まだ投票していません。下のボタンから選んでください。",
        )
        if poll.multiple:
            embed.set_footer(text="複数選択のアンケートです。「投票を取り消す」で全部取り消せます。")
        else:
            embed.set_footer(text="「投票を取り消す」で投票を取り消せます。")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def reset_votes(self, interaction: discord.Interaction) -> None:
        if interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        poll = await poll_service.get(db, interaction.message.id)
        if poll is None:
            await interaction.response.send_message(
                embed=error_embed("投票が見つかりません", "このアンケートは登録されていません。"), ephemeral=True
            )
            return
        removed = await poll_service.clear_votes(db, interaction.message.id, interaction.user.id)
        if not removed:
            await interaction.response.send_message(
                embed=warning_embed(
                    "取り消せません",
                    "投票していないか、このアンケートは締め切られています。"
                    if poll.ended
                    else "あなたはまだ投票していません。",
                ),
                ephemeral=True,
            )
            return
        counts = await poll_service.counts(db, interaction.message.id)
        voters = await poll_service.voters(db, interaction.message.id)
        total = await poll_service.total_voters(db, interaction.message.id)
        await interaction.response.edit_message(
            embed=poll_embed(poll, counts, voters=voters, total=total, ended=poll.ended),
            view=PollView(poll),
        )
        await interaction.followup.send(
            embed=success_embed("投票を取り消しました", f"{removed} 票を取り消しました。"), ephemeral=True
        )

    async def vote(self, interaction: discord.Interaction) -> None:
        custom_id = (interaction.data or {}).get("custom_id", "")
        option_id = custom_id.rsplit(":", 1)[-1]
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("投票できません"), ephemeral=True)
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        poll = await poll_service.get(db, interaction.message.id)
        if poll is None:
            await interaction.response.send_message(
                embed=error_embed("投票が見つかりません", "このアンケートは登録されていません。"), ephemeral=True
            )
            return
        result = await poll_service.toggle_vote(db, interaction.message.id, interaction.user.id, option_id)
        if result == "invalid":
            await interaction.response.send_message(
                embed=error_embed("投票できません", "その選択肢は存在しません。"), ephemeral=True
            )
            return
        if result == "ended":
            await interaction.response.send_message(
                embed=warning_embed("締め切られています", "このアンケートはすでに終了しています。"), ephemeral=True
            )
            return
        counts = await poll_service.counts(db, interaction.message.id)
        voters = await poll_service.voters(db, interaction.message.id)
        total = await poll_service.total_voters(db, interaction.message.id)
        await interaction.response.edit_message(
            embed=poll_embed(poll, counts, voters=voters, total=total, ended=poll.ended),
            view=PollView(poll),
        )
        option = next((item for item in poll.options if item.id == option_id), None)
        label = f"「{option.label}」" if option else ""
        message = f"{label}への投票を受け付けました。" if result == "added" else f"{label}への投票を取り消しました。"
        await interaction.followup.send(embed=success_embed("投票しました", message), ephemeral=True)

    async def end_poll(self, interaction: discord.Interaction) -> None:
        if interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        poll = await poll_service.get(db, interaction.message.id)
        if poll is None or poll.ended:
            await interaction.response.send_message(
                embed=warning_embed("締め切られています", "このアンケートはすでに終了しています。"), ephemeral=True
            )
            return
        member = interaction.user
        allowed = member.id == poll.author_id or (
            isinstance(member, discord.Member)
            and (member.guild_permissions.administrator or member.guild_permissions.manage_messages)
        )
        if not allowed:
            await interaction.response.send_message(
                embed=error_embed(
                    "権限がありません", "締め切れるのは作成者か「メッセージの管理」権限を持つ人だけです。"
                ),
                ephemeral=True,
            )
            return
        ended_poll = await poll_service.end(db, interaction.message.id)
        if ended_poll is None:
            await interaction.response.send_message(
                embed=warning_embed("締め切られています", "このアンケートはすでに終了しています。"), ephemeral=True
            )
            return
        counts = await poll_service.counts(db, interaction.message.id)
        voters = await poll_service.voters(db, interaction.message.id)
        total = await poll_service.total_voters(db, interaction.message.id)
        await interaction.response.edit_message(
            embed=poll_embed(ended_poll, counts, voters=voters, total=total, ended=True),
            view=PollView(ended_poll),
        )
        await interaction.followup.send(embed=success_embed("締め切りました"), ephemeral=True)


class Polls(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(PollView())

    async def cog_unload(self) -> None:
        if self.poll_loop.is_running():
            self.poll_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.poll_loop.is_running():
            self.poll_loop.start()

    @tasks.loop(seconds=20)
    async def poll_loop(self) -> None:
        """期限到来した投票を自動で締め切り、Embed とボタンを更新する。"""
        try:
            due = await poll_service.due(self.bot.db)
        except Exception:
            logger.exception("投票の期限確認に失敗しました")
            return
        for poll in due:
            await self._close_due(poll.message_id)

    @poll_loop.before_loop
    async def before_poll_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _close_due(self, message_id: int) -> None:
        ended = await poll_service.end(self.bot.db, message_id)
        if ended is None:
            return
        counts = await poll_service.counts(self.bot.db, message_id)
        voters = await poll_service.voters(self.bot.db, message_id)
        total = await poll_service.total_voters(self.bot.db, message_id)
        channel = self.bot.get_channel(ended.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(ended.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.warning("投票チャンネルを取得できませんでした: %s", ended.channel_id)
                return
        if channel is None or not hasattr(channel, "fetch_message"):
            return
        try:
            message = await channel.fetch_message(message_id)  # type: ignore[attr-defined]
            await message.edit(
                embed=poll_embed(ended, counts, voters=voters, total=total, ended=True),
                view=PollView(ended),
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("投票メッセージを締切時に更新できませんでした: %s", message_id)

    @commands.hybrid_command(name="poll", description="ボタン式の投票・アンケートを作成します。")
    @app_commands.describe(
        title="アンケートのタイトル",
        options="選択肢（`|` または改行で区切って 2〜5 個）",
        multiple="複数選択を許可するか",
        anonymous="匿名投票にするか（投票者を表示しない）",
        duration="自動締切までの時間（例: 30m、2h。省略すると手動で締め切ります）",
    )
    @commands.guild_only()
    async def poll(
        self,
        ctx: commands.Context,
        title: str,
        options: str,
        multiple: bool = False,
        anonymous: bool = False,
        duration: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            parsed = poll_service.parse_options(options)
            poll_service.clean_title(title)
            seconds = (
                duration_service.parse_duration(
                    duration, minimum=AUTO_CLOSE_MIN_SECONDS, maximum=AUTO_CLOSE_MAX_SECONDS
                )
                if duration is not None and duration.strip()
                else None
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("作成できません", str(error)), mention_author=False)
            return
        preview = poll_service.Poll(
            message_id=0,
            guild_id=guild.id,
            channel_id=ctx.channel.id,
            author_id=ctx.author.id,
            title=poll_service.clean_title(title),
            options=parsed,
            multiple=multiple,
            anonymous=anonymous,
            ends_at=(poll_service.deadline_after(seconds) if seconds is not None else None),
        )
        message = await ctx.reply(
            embed=poll_embed(preview, {}, total=0),
            view=PollView(preview),
            mention_author=False,
        )
        poll = await poll_service.create(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            channel_id=ctx.channel.id,
            author_id=ctx.author.id,
            title=title,
            options=parsed,
            multiple=multiple,
            anonymous=anonymous,
            duration_seconds=seconds,
        )
        try:
            await message.edit(embed=poll_embed(poll, {}, total=0), view=PollView(poll))
        except discord.HTTPException:
            logger.warning("投票メッセージの更新に失敗しました: %s", message.id)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Polls(bot))
