"""投票・アンケート（`/poll`）— ボタン式のアンケートを投稿し、その場で集計する。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeGuard

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import bot_db, error_embed, field, hybrid_command, info_embed, success_embed, warning_embed
from services import duration as duration_service
from services import polls as poll_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 同じ投票メッセージの表示更新を締切処理と直列化する（古い状態で終了表示を上書きしない）。
_DISPLAY_LOCKS: dict[int, asyncio.Lock] = {}


def _display_lock(message_id: int) -> asyncio.Lock:
    lock = _DISPLAY_LOCKS.get(message_id)
    if lock is None:
        lock = asyncio.Lock()
        _DISPLAY_LOCKS[message_id] = lock
    return lock


# 締切は済んだが表示更新に失敗した投票（次の周期で再試行する）。
_PENDING_DISPLAY: set[int] = set()


def _can_fetch_message(channel: object) -> TypeGuard[discord.abc.Messageable]:
    """メッセージを取得できるチャンネルか（テストの差し替えでも動くよう `hasattr` で見る）。"""
    return hasattr(channel, "fetch_message")


async def _refresh_ended(client: DiscordBot, message_id: int) -> bool:
    """締切済みの投票の表示を更新する（失敗したら次の周期で再試行）。"""
    db = client.db
    poll = await poll_service.get(db, message_id)
    if poll is None:
        _PENDING_DISPLAY.discard(message_id)
        return True
    async with _display_lock(message_id):
        counts, voters, total = await poll_service.snapshot(db, message_id)
        latest = await poll_service.get(db, message_id) or poll
        channel = client.get_channel(latest.channel_id)
        if channel is None:
            try:
                channel = await client.fetch_channel(latest.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.warning("投票チャンネルを取得できませんでした: %s", latest.channel_id)
                _PENDING_DISPLAY.add(message_id)
                return False
        if channel is None or not _can_fetch_message(channel):
            _PENDING_DISPLAY.discard(message_id)
            return True
        try:
            message = await channel.fetch_message(message_id)
            await message.edit(
                embed=poll_embed(latest, counts, voters=voters, total=total, ended=True),
                view=PollView(latest),
            )
        except (discord.NotFound, discord.Forbidden):
            _PENDING_DISPLAY.discard(message_id)
        except discord.HTTPException:
            logger.warning("投票メッセージを締切時に更新できませんでした: %s", message_id)
            _PENDING_DISPLAY.add(message_id)
            return False
    _PENDING_DISPLAY.discard(message_id)
    return True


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


def _can_close(member: Any, poll: poll_service.Poll) -> bool:
    """アンケートを締め切れる人か（作成者か、`manage_messages` を持つモデレーター）。"""
    if member.id == poll.author_id:
        return True
    return isinstance(member, discord.Member) and bool(
        member.guild_permissions.administrator or member.guild_permissions.manage_messages
    )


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

        button_a: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=label_for(0),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:a",
            row=0,
            disabled=len(options) <= 0 or ended,
        )
        button_a.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_a)

        button_b: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=label_for(1),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:b",
            row=0,
            disabled=len(options) <= 1 or ended,
        )
        button_b.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_b)

        button_c: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=label_for(2),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:c",
            row=0,
            disabled=len(options) <= 2 or ended,
        )
        button_c.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_c)

        button_d: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=label_for(3),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:d",
            row=1,
            disabled=len(options) <= 3 or ended,
        )
        button_d.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_d)

        button_e: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=label_for(4),
            style=discord.ButtonStyle.primary,
            custom_id="poll:vote:e",
            row=1,
            disabled=len(options) <= 4 or ended,
        )
        button_e.callback = self.vote  # type: ignore[method-assign]
        self.add_item(button_e)

        mine: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="自分の投票を確認",
            style=discord.ButtonStyle.secondary,
            emoji="📊",
            custom_id="poll:mine",
            row=2,
        )
        mine.callback = self.show_my_votes  # type: ignore[method-assign]
        self.add_item(mine)

        reset: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="投票を取り消す",
            style=discord.ButtonStyle.secondary,
            emoji="↩️",
            custom_id="poll:reset",
            row=2,
            disabled=ended,
        )
        reset.callback = self.reset_votes  # type: ignore[method-assign]
        self.add_item(reset)

        end: discord.ui.Button[discord.ui.View] = discord.ui.Button(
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
        db = bot_db(interaction)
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
        db = bot_db(interaction)
        poll = await poll_service.get(db, interaction.message.id)
        if poll is None:
            await interaction.response.send_message(
                embed=error_embed("投票が見つかりません", "このアンケートは登録されていません。"), ephemeral=True
            )
            return
        # 表示ロックを待つ前に応答を保留する（3 秒の応答期限を超えないように）。
        await interaction.response.defer()
        try:
            removed = await poll_service.clear_votes(db, interaction.message.id, interaction.user.id)
        except Exception:
            logger.exception("投票の取り消しに失敗しました: %s", interaction.message.id)
            await interaction.followup.send(
                embed=error_embed("取り消せません", "時間をおいて、もう一度お試しください。"), ephemeral=True
            )
            return
        if not removed:
            if poll.ended or poll_service.poll_expired(poll):
                message = "このアンケートは締め切られています。"
            else:
                message = "あなたはまだ投票していません。"
            await interaction.followup.send(embed=warning_embed("取り消せません", message), ephemeral=True)
            return
        try:
            async with _display_lock(interaction.message.id):
                counts, voters, total = await poll_service.snapshot(db, interaction.message.id)
                latest = await poll_service.get(db, interaction.message.id) or poll
                await interaction.edit_original_response(
                    embed=poll_embed(latest, counts, voters=voters, total=total, ended=latest.ended),
                    view=PollView(latest),
                )
        except Exception:
            # 取り消しは記録済み。表示の更新だけ失敗しても、無応答にしない。
            logger.exception("投票の集計表示を更新できませんでした: %s", interaction.message.id)
        await interaction.followup.send(
            embed=success_embed("投票を取り消しました", f"{removed} 票を取り消しました。"), ephemeral=True
        )

    async def vote(self, interaction: discord.Interaction) -> None:
        raw_data = interaction.data
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
        custom_id = str(data.get("custom_id", ""))
        option_id = custom_id.rsplit(":", 1)[-1]
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("投票できません"), ephemeral=True)
            return
        db = bot_db(interaction)
        poll = await poll_service.get(db, interaction.message.id)
        if poll is None:
            await interaction.response.send_message(
                embed=error_embed("投票が見つかりません", "このアンケートは登録されていません。"), ephemeral=True
            )
            return
        # 表示ロックを待つ前に応答を保留する（3 秒の応答期限を超えないように）。
        await interaction.response.defer()
        try:
            result = await poll_service.toggle_vote(db, interaction.message.id, interaction.user.id, option_id)
        except Exception:
            # DB の失敗などで無応答のままにしない（defer 済みなので followup で返す）。
            logger.exception("投票の記録に失敗しました: %s", interaction.message.id)
            await interaction.followup.send(
                embed=error_embed("投票できません", "時間をおいて、もう一度お試しください。"), ephemeral=True
            )
            return
        if result == "invalid":
            await interaction.followup.send(
                embed=error_embed("投票できません", "その選択肢は存在しません。"), ephemeral=True
            )
            return
        if result == "ended":
            await interaction.followup.send(
                embed=warning_embed("締め切られています", "このアンケートはすでに終了しています。"), ephemeral=True
            )
            return
        try:
            async with _display_lock(interaction.message.id):
                counts, voters, total = await poll_service.snapshot(db, interaction.message.id)
                latest = await poll_service.get(db, interaction.message.id) or poll
                await interaction.edit_original_response(
                    embed=poll_embed(latest, counts, voters=voters, total=total, ended=latest.ended),
                    view=PollView(latest),
                )
        except Exception:
            # 票は記録済み。集計表示の更新だけ失敗した場合は、次に誰かが押したときに直るので
            # 投票自体は成功として伝える（メッセージが削除されていても無応答にしない）。
            logger.exception("投票の集計表示を更新できませんでした: %s", interaction.message.id)
        option = next((item for item in poll.options if item.id == option_id), None)
        label = f"「{option.label}」" if option else ""
        message = f"{label}への投票を受け付けました。" if result == "added" else f"{label}への投票を取り消しました。"
        await interaction.followup.send(embed=success_embed("投票しました", message), ephemeral=True)

    async def end_poll(self, interaction: discord.Interaction) -> None:
        if interaction.message is None:
            return
        db = bot_db(interaction)
        poll = await poll_service.get(db, interaction.message.id)
        if poll is None:
            await interaction.response.send_message(
                embed=error_embed("投票が見つかりません", "このアンケートは登録されていません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if poll.ended:
            await interaction.response.send_message(
                embed=warning_embed("締め切られています", "このアンケートはすでに終了しています。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if not _can_close(interaction.user, poll):
            await interaction.response.send_message(
                embed=error_embed(
                    "権限がありません", "締め切れるのは作成者か「メッセージの管理」権限を持つ人だけです。"
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # いきなり締め切らず、押した人にだけ見える確認画面を出す（モバイルの誤タップで終了しないように）。
        embed = warning_embed(
            "このアンケートを締め切りますか？",
            f"「{poll.title}」\n"
            f"選択肢 {len(poll.options)} 個 ・ {'複数選択可' if poll.multiple else '1 つだけ'} ・ "
            f"{'匿名' if poll.anonymous else '投票者を表示'}\n"
            "締め切ると投票の受付を終了して結果を確定します。**あとから再開することはできません。**",
        )
        embed.set_footer(text="この確認はあなただけに表示されています。")
        await interaction.response.send_message(
            embed=embed,
            view=PollEndConfirmView(poll_message=interaction.message),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class PollEndConfirmView(discord.ui.View):
    """アンケート締め切りの確認（実行者だけに表示する・状態は保存しない）。

    `poll:end` を押したときに、そのアンケートのメッセージを持たせたこの View を
    エフェメラルな確認画面として送る。確認のメッセージは実行者だけの一時的なものなので
    `view_states` には保存せず、押された時点でアンケートと権限を確かめ直す。
    再起動後などで対象のアンケートが分からないとき（`poll_message` が無い）は、
    二重に締め切らず、期限切れとして案内だけを返す。
    """

    def __init__(self, *, poll_message: Any | None = None) -> None:
        super().__init__(timeout=None)
        self.poll_message = poll_message

    @discord.ui.button(label="アンケートを締め切る", style=discord.ButtonStyle.danger, custom_id="poll:end:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        poll_message = self.poll_message
        if poll_message is None:
            await interaction.response.send_message(
                embed=warning_embed(
                    "この確認は期限切れです",
                    "もう一度、アンケートの「締め切る」ボタンからやり直してください。",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        db = bot_db(interaction)
        poll = await poll_service.get(db, poll_message.id)
        if poll is None:
            await interaction.response.edit_message(
                embed=error_embed("投票が見つかりません", "このアンケートは登録されていません。"), view=None
            )
            return
        if poll.ended:
            await interaction.response.edit_message(
                embed=warning_embed("締め切られています", "このアンケートはすでに終了しています。"), view=None
            )
            return
        if not _can_close(interaction.user, poll):
            await interaction.response.edit_message(
                embed=error_embed(
                    "権限がありません", "締め切れるのは作成者か「メッセージの管理」権限を持つ人だけです。"
                )
            )
            return
        # 締切は記録済みで表示の更新だけ失敗してもよいよう、先に応答を保留する（3 秒ルール）。
        await interaction.response.defer()
        ended_poll = await poll_service.end(db, poll_message.id)
        if ended_poll is None:
            await interaction.followup.send(
                embed=warning_embed("締め切られています", "このアンケートはすでに終了しています。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # アンケートのメッセージを直接更新する（メッセージの再取得に依存しない）。
        # 更新に失敗したら保留へ登録し、期限ループの再試行に任せる。
        _PENDING_DISPLAY.add(poll_message.id)
        try:
            async with _display_lock(poll_message.id):
                counts, voters, total = await poll_service.snapshot(db, poll_message.id)
                latest = await poll_service.get(db, poll_message.id) or ended_poll
                await poll_message.edit(
                    embed=poll_embed(latest, counts, voters=voters, total=total, ended=True),
                    view=PollView(latest),
                )
        except Exception:
            logger.exception("投票の締切表示を更新できませんでした: %s", poll_message.id)
        else:
            _PENDING_DISPLAY.discard(poll_message.id)
        # 確認画面は結果に変えてボタンを外す（押し直しても何も起きない）。
        with contextlib.suppress(discord.HTTPException):
            await interaction.edit_original_response(
                embed=success_embed("締め切りました", f"「{poll.title}」のアンケートを締め切りました。"),
                view=None,
            )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="poll:end:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        with contextlib.suppress(discord.HTTPException):
            await interaction.response.edit_message(
                embed=info_embed("締め切りをやめました", "アンケートはそのまま投票を受け付けています。"),
                view=None,
            )


class Polls(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_load(self) -> None:
        # `PollEndConfirmView()`（対象なし）は、再起動後に残った確認画面の押し直しを
        # 「期限切れ」として受け止めるための登録（画面そのものはエフェメラルで保存しない）。
        self._views = [PollView(), PollEndConfirmView()]
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        if self.poll_loop.is_running():
            self.poll_loop.cancel()
        for view in self._views:
            view.stop()
        self._views.clear()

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
            try:
                await self._close_due(poll.message_id)
            except Exception:
                # 1 件の失敗で期限ループを止めない（次回の周期で再試行される）。
                logger.exception("投票の自動締切に失敗しました: %s", poll.message_id)
        for message_id in list(_PENDING_DISPLAY):
            try:
                await _refresh_ended(self.bot, message_id)
            except Exception:
                logger.exception("投票の締切表示の再試行に失敗しました: %s", message_id)

    @poll_loop.before_loop
    async def before_poll_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _close_due(self, message_id: int) -> None:
        ended = await poll_service.end(self.bot.db, message_id)
        if ended is None:
            return
        # 表示更新（DB 例外を含む）に失敗しても次の周期で再試行できるよう、先に保留へ登録する。
        _PENDING_DISPLAY.add(message_id)
        await _refresh_ended(self.bot, message_id)

    @hybrid_command(name="poll", description="ボタン式の投票・アンケートを作成します。")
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
        try:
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
        except Exception:
            # 登録できなかった投票メッセージを残さない（ボタンが無効なまま残るため）。
            logger.exception("投票の登録に失敗しました")
            with contextlib.suppress(discord.HTTPException):
                await message.edit(
                    embed=error_embed("投票を作成できませんでした", "登録に失敗しました。もう一度お試しください。"),
                    view=None,
                )
            return
        try:
            await message.edit(embed=poll_embed(poll, {}, total=0), view=PollView(poll))
        except discord.HTTPException:
            logger.warning("投票メッセージの更新に失敗しました: %s", message.id)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Polls(bot))
