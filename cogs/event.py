"""イベント募集（`/event`）— 参加・仮参加・キャンセル待ち・開始前リマインド（Step 3-⑪ 第 1 弾）。

- ギルドごとの**明示的な opt-in（既定 OFF）**。OFF のギルドでは作成・新規の参加を受け付けない。
- 募集メッセージには **参加する / 仮参加 / 取り消す** のボタン（永続 View）を付け、押されたら
  `services/event.py` で参加状態を更新して Embed（人数・参加者）を更新する。定員に空きが
  できたらキャンセル待ちの古い順に 1 人ずつ繰り上げ、DM で知らせる。
- 20 秒ごとの `tasks.loop` が (1) 開始時刻を過ぎた受付中のイベントの自動締切と募集メッセージの
  更新、(2) 開始前リマインド（`reminder_minutes` 分前・1 回だけ）を行う。
- `/event create` は実行したチャンネル（または指定チャンネル）に募集を投稿する。実行者が
  主催者（host）で、変更・締切・中止・リマインドは主催者か `manage_guild` 権限の人だけができる。
- Web ダッシュボード（`web/routes/event.py`）からも設定・作成・締切・中止・リマインドができる
  （`main.web_action` の `event.create` / `event.close` / `event.cancel` / `event.remind`）。
- 第 1 弾の範囲外（将来拡張）: Discord Scheduled Events への同時登録、専用 VC（TempVoice 連携）、
  定期募集（毎週など）、テンプレート、参加者ロールの自動付与、チーム分け、ゲーム ID の共有。

判定・DB 操作は `services/event.py`（Discord 非依存）。この Cog は Discord の UI・コマンド・
送信だけを持つ。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeGuard

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    autocomplete_allowed,
    embed_usable_problem,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    personal_reply,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from cogs.ui import parse_toggle_state as _parse_toggle_state
from services import event as event_service
from services import logging as audit_service
from services import timeutil, view_state

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

CANCEL_KIND = "event_cancel"
# 同じイベントメッセージの表示更新を直列化する（連打・締切と参加が同時でも上書きしない）。
_DISPLAY_LOCKS: dict[int, asyncio.Lock] = {}
# 一覧（`/event list`）に並べる上限。
LIST_LIMIT = 10
# 参加者一覧を Embed に載せる上限（それ以上は「ほか N 人」）。
ATTENDEE_PREVIEW = 20
# 同じイベントのリマインド送信（自動・手動）を直列化する（送信前に reminded_at を記録して競合を防ぐ）。
_REMINDER_LOCKS: dict[int, asyncio.Lock] = {}
# 手動リマインドの最短間隔（連続メンションの抑止。自動送信の直後も含む）。
MANUAL_REMINDER_COOLDOWN_SECONDS = 300
# 1 通のメッセージに収めるメンション本文の上限（Discord の 2000 文字より余裕をみる）。
MENTION_CONTENT_LIMIT = 1900


def _display_lock(event_id: int) -> asyncio.Lock:
    lock = _DISPLAY_LOCKS.get(event_id)
    if lock is None:
        lock = asyncio.Lock()
        _DISPLAY_LOCKS[event_id] = lock
    return lock


def _reminder_lock(event_id: int) -> asyncio.Lock:
    lock = _REMINDER_LOCKS.get(event_id)
    if lock is None:
        lock = asyncio.Lock()
        _REMINDER_LOCKS[event_id] = lock
    return lock


def _manual_reminder_problem(event: event_service.Event, now: datetime) -> str | None:
    """手動リマインドを送れない理由（中止・開始時刻の経過・直前の送信からの間隔）。"""
    if event.is_cancelled:
        return "中止されたイベントにはリマインドを送れません。"
    start = timeutil.parse_datetime(event.starts_at)
    if start is not None and start <= now:
        return "開始時刻を過ぎたイベントにはリマインドを送れません。"
    reminded = timeutil.parse_datetime(event.reminded_at)
    if reminded is not None and (now - reminded).total_seconds() < MANUAL_REMINDER_COOLDOWN_SECONDS:
        return "前回のリマインドから 5 分以内は再送できません。少し待ってください。"
    return None


def _safe_text(value: Any) -> str:
    """利用者由来の文字列を Embed・本文に入れる前に無害化する（メンション・マークダウン）。"""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def _timestamp(iso: str | None, *, style: str = "F") -> str:
    if not iso:
        return "—"
    try:
        moment = datetime.fromisoformat(str(iso))
    except ValueError:
        return _safe_text(iso)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return f"<t:{int(moment.timestamp())}:{style}>"


def _parse_event_id(value: Any) -> int:
    text = str(value or "").strip().lstrip("#")
    if not text.isdigit():
        raise ValueError("イベント ID は数字で指定してください（`/event list` で確認できます）。")
    return int(text)


def _has_manage_guild(member: Any) -> bool:
    permissions = getattr(member, "guild_permissions", None)
    if permissions is None:
        return False
    return bool(getattr(permissions, "manage_guild", False) or getattr(permissions, "administrator", False))


def _can_manage_event(member: Any, event: event_service.Event) -> bool:
    return int(getattr(member, "id", 0)) == int(event.host_id) or _has_manage_guild(member)


def _can_fetch_message(channel: object) -> TypeGuard[discord.abc.Messageable]:
    return hasattr(channel, "fetch_message")


def event_embed(
    event: event_service.Event,
    counts: event_service.RsvpCounts,
    participants: dict[str, list[int]] | None = None,
) -> discord.Embed:
    """イベント募集の Embed（状態・開始日時・人数・参加者）。"""
    embed = info_embed(f"📅 {_safe_text(event.title)}")
    if event.is_cancelled:
        embed.color = discord.Color.dark_grey()
    status = event_service.STATUS_LABELS.get(event.status, event.status)
    embed.description = f"{status} ・ 主催: <@{event.host_id}>"
    field(embed, "🕒 開始", f"{_timestamp(event.starts_at)}（{_timestamp(event.starts_at, style='R')}）", inline=True)
    if event.capacity > 0:
        field(embed, "👥 参加", f"{counts.going} / {event.capacity} 人", inline=True)
    else:
        field(embed, "👥 参加", f"{counts.going} 人（定員なし）", inline=True)
    field(embed, "🤔 仮参加", f"{counts.maybe} 人", inline=True)
    if event.capacity > 0:
        field(embed, "⏳ キャンセル待ち", f"{counts.waitlist} 人", inline=True)
    field(
        embed,
        "⏰ リマインド",
        f"開始 {event.reminder_minutes} 分前" if event.reminder_minutes > 0 else "なし",
        inline=True,
    )
    if event.description:
        field(embed, "📝 説明", _safe_text(event.description), inline=False)
    going = (participants or {}).get(event_service.RSVP_GOING, [])
    if going:
        shown = [f"<@{user_id}>" for user_id in going[:ATTENDEE_PREVIEW]]
        more = len(going) - len(shown)
        value = " ".join(shown) + (f"\nほか {more} 人" if more > 0 else "")
        field(embed, "🙋 参加者", value, inline=False)
    elif event.is_open:
        field(embed, "参加方法", "下の **参加する** ボタンを押してください。", inline=False)
    if event.is_cancelled:
        embed.set_footer(text="このイベントは中止されました。")
    elif event.status == event_service.STATUS_CLOSED:
        embed.set_footer(text="受付は締め切られました。")
    elif event.capacity > 0 and counts.going >= event.capacity:
        embed.set_footer(text="定員に達しました。参加するとキャンセル待ちに登録されます。")
    return embed


async def refresh_event_message(client: discord.Client, event_id: int) -> bool:
    """元の募集メッセージの Embed と View を最新の状態にする。"""
    async with _display_lock(event_id):
        db = getattr(client, "db", None)
        if db is None:
            return False
        event = await event_service.get_event(db, event_id)
        if event is None or event.message_id is None:
            return False
        channel = client.get_channel(event.channel_id)
        if channel is None:
            try:
                channel = await client.fetch_channel(event.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.warning("イベントのチャンネルを取得できませんでした: %s", event.channel_id)
                return False
        if channel is None or not _can_fetch_message(channel):
            return False
        try:
            message = await channel.fetch_message(event.message_id)
            counts = await event_service.counts(db, event.id)
            participants = await event_service.participants(db, event.id)
            await message.edit(
                embed=event_embed(event, counts, participants),
                view=EventRsvpView() if event.is_open else None,
            )
            with contextlib.suppress(Exception):
                await event_service.clear_display_pending(db, event.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("イベントメッセージを更新できませんでした: %s", event.message_id)
            return False
    return True


async def _notify_promoted(client: discord.Client, event: event_service.Event, promoted: list[int]) -> None:
    """キャンセル待ちから繰り上がった人へ DM で知らせる（送れない人は黙ってスキップ）。"""
    for user_id in promoted:
        try:
            get_user = getattr(client, "get_user", None)
            user = get_user(user_id) if get_user else None
            if user is None:
                fetch_user = getattr(client, "fetch_user", None)
                user = await fetch_user(user_id) if fetch_user else None
            if user is None:
                continue
            await user.send(
                embed=success_embed(
                    "🎉 キャンセル待ちから繰り上がりました",
                    f"イベント「{_safe_text(event.title)}」の参加が確定しました。\n"
                    f"開始: {_timestamp(event.starts_at)}\nサーバー: `{event.guild_id}`",
                )
            )
        except (discord.Forbidden, discord.NotFound, discord.HTTPException, AttributeError):
            logger.info("キャンセル待ち繰り上げの DM を送れませんでした: %s", user_id)


class EventRsvpView(discord.ui.View):
    """イベント募集の参加ボタン（永続 View）。対象はメッセージ ID から DB で引く。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _handle(self, interaction: discord.Interaction, action: str) -> None:
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        event = await event_service.get_event_by_message(db, interaction.message.id)
        if event is None:
            await interaction.response.send_message(
                embed=error_embed("イベントが見つかりません", "この募集は登録されていません。"), ephemeral=True
            )
            return
        result = await event_service.set_rsvp(db, event.id, interaction.user.id, action)
        if result.code == event_service.RESULT_MISSING:
            await interaction.response.send_message(
                embed=error_embed("イベントが見つかりません", "この募集は登録されていません。"), ephemeral=True
            )
            return
        if result.code == event_service.RESULT_CLOSED:
            await interaction.response.send_message(
                embed=warning_embed(
                    "受付は終了しています", "このイベントは締切・中止されたか、開始時刻を過ぎています。"
                ),
                ephemeral=True,
            )
            return
        if result.code == event_service.RESULT_DISABLED:
            await interaction.response.send_message(
                embed=warning_embed(
                    "イベント募集は無効です",
                    "管理者が `/event toggle on` で有効にするまで、新規の参加は受け付けていません。",
                ),
                ephemeral=True,
            )
            return
        embed = self._result_embed(action, result, event)
        await interaction.response.send_message(embed=embed, ephemeral=True)
        if result.promoted:
            await _notify_promoted(interaction.client, event, result.promoted)
        await refresh_event_message(interaction.client, event.id)

    def _result_embed(self, action: str, result: event_service.RsvpResult, event: event_service.Event) -> discord.Embed:
        counts = result.counts
        capacity = f"/{event.capacity}" if event.capacity > 0 else ""
        summary = f"参加: **{counts.going}{capacity} 人** ・ 仮参加: {counts.maybe} 人"
        if event.capacity > 0:
            summary += f" ・ キャンセル待ち: {counts.waitlist} 人"
        if action == event_service.ACTION_CANCEL:
            if result.code == event_service.RESULT_NOT_JOINED:
                return info_embed("登録されていません", f"このイベントにはまだ参加していません。\n{summary}")
            lines = ["参加を取り消しました。"]
            if result.promoted:
                lines.append(f"キャンセル待ちの {len(result.promoted)} 人を繰り上げました。")
            lines.append(summary)
            return success_embed("参加を取り消しました", "\n".join(lines))
        if result.code == event_service.RESULT_ALREADY:
            return info_embed("すでに参加しています", f"参加はそのままです。\n{summary}")
        if result.state == event_service.RSVP_WAITLIST:
            position = f"（順番: **{result.position} 番目**）" if result.position else ""
            return warning_embed(
                "キャンセル待ちに登録しました",
                f"定員（{event.capacity} 人）に達しているため、空きが出たら DM でお知らせします。{position}\n{summary}",
            )
        if result.state == event_service.RSVP_MAYBE:
            return success_embed(
                "仮参加を登録しました",
                f"「行けたら行く」の登録です。参加に変えるときは **参加する** を押してください。\n{summary}",
            )
        return success_embed(
            "参加を登録しました",
            f"開始までお待ちください。取り消すときは **取り消す** を押してください。\n{summary}",
        )

    @discord.ui.button(label="参加する", style=discord.ButtonStyle.success, emoji="🙋", custom_id="event:join")
    async def join_event(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._handle(interaction, event_service.ACTION_GOING)

    @discord.ui.button(label="仮参加", style=discord.ButtonStyle.primary, emoji="🤔", custom_id="event:maybe")
    async def maybe_event(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._handle(interaction, event_service.ACTION_MAYBE)

    @discord.ui.button(label="取り消す", style=discord.ButtonStyle.secondary, emoji="🚪", custom_id="event:leave")
    async def leave_event(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._handle(interaction, event_service.ACTION_CANCEL)


class EventCancelConfirmView(discord.ui.View):
    """`/event cancel` の確認 Button（永続・状態は `view_states` に保存する）。"""

    def __init__(self, cog: Event) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    async def _target(self, interaction: discord.Interaction) -> tuple[view_state.ViewState | None, int]:
        message = interaction.message
        if message is None:
            return None, 0
        state = await view_state.get(interaction.client.db, message.id)  # type: ignore[attr-defined]
        if state is None:
            return None, 0
        try:
            return state, int(state.payload.get("event_id") or 0)
        except (TypeError, ValueError):
            return state, 0

    @staticmethod
    def _operator_problem(interaction: discord.Interaction, state: view_state.ViewState) -> str | None:
        """押した人が確認を開いた本人かを確かめる（権限は中止の実行時に毎回確かめ直す）。"""
        if interaction.guild is None:
            return "この操作はサーバー内でのみ行えます。"
        actor_id = state.payload.get("actor_id")
        if actor_id is not None and int(actor_id) != interaction.user.id:
            return "この確認を開いた本人だけが操作できます。"
        return None

    @discord.ui.button(label="中止する", style=discord.ButtonStyle.danger, custom_id="event:cancel:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        state, event_id = await self._target(interaction)
        if state is None or not event_id:
            await interaction.response.send_message(
                embed=error_embed("中止できません", "この確認は期限切れか、すでに処理済みです。"), ephemeral=True
            )
            return
        if problem := self._operator_problem(interaction, state):
            await interaction.response.send_message(embed=error_embed("中止できません", problem), ephemeral=True)
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        message = interaction.message
        assert message is not None
        current = await event_service.get_event(db, event_id)
        if current is None or current.guild_id != (interaction.guild.id if interaction.guild else 0):
            await interaction.response.send_message(
                embed=warning_embed("見つかりません", "このイベントはもう存在しません。"), ephemeral=True
            )
            return
        member = interaction.user
        if int(member.id) != current.host_id and not _has_manage_guild(member):
            # 確認を開いたあとに権限を失った管理者でも、主催者でもなければ中止させない。
            await interaction.response.send_message(
                embed=error_embed("中止できません", "中止には主催者か「サーバー管理」権限が必要です。"), ephemeral=True
            )
            return
        claimed = await view_state.claim(db, message.id, CANCEL_KIND)
        if claimed is None:
            await interaction.response.send_message(
                embed=warning_embed("すでに処理中です", "この確認はほかの操作で処理されました。"), ephemeral=True
            )
            return
        try:
            updated = await event_service.cancel_event(db, event_id, by_id=interaction.user.id)
        except Exception:
            await view_state.release_claim(db, message.id)
            logger.exception("イベントを中止できませんでした id=%s", event_id)
            await interaction.response.send_message(
                embed=error_embed("中止できません", "時間をおいて、もう一度やり直してください。"), ephemeral=True
            )
            return
        if updated is None or not updated.is_cancelled:
            await view_state.release_claim(db, message.id)
            await interaction.response.send_message(
                embed=warning_embed("見つかりません", "このイベントはもう存在しません。"), ephemeral=True
            )
            return
        await interaction.response.edit_message(
            embed=success_embed("イベントを中止しました", f"「{_safe_text(updated.title)}」を中止しました。"),
            view=None,
        )
        await view_state.delete(db, message.id)
        await self.cog.record_event(
            updated.guild_id,
            event_type="event_admin_action",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            target_id=updated.id,
            detail={"summary": f"イベントを中止: {updated.title}", "event_id": updated.id},
        )
        await refresh_event_message(interaction.client, updated.id)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="event:cancel:abort")
    async def abort(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        state, event_id = await self._target(interaction)
        if state is None:
            await interaction.response.edit_message(embed=info_embed("中止をやめました"), view=None)
            return
        if problem := self._operator_problem(interaction, state):
            await interaction.response.send_message(embed=error_embed("操作できません", problem), ephemeral=True)
            return
        await interaction.response.edit_message(
            embed=info_embed("中止をやめました", "イベントはそのまま受付中です。"), view=None
        )
        await view_state.delete(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined, union-attr]


class Event(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_load(self) -> None:
        self._views = [EventRsvpView(), EventCancelConfirmView(self)]
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        if self.event_loop.is_running():
            self.event_loop.cancel()
        for view in self._views:
            view.stop()
        self._views.clear()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.event_loop.is_running():
            self.event_loop.start()

    # -- バックグラウンドのループ ---------------------------------------------
    @tasks.loop(seconds=20)
    async def event_loop(self) -> None:
        now = datetime.now(UTC)
        try:
            due = await event_service.due_reminders(self.bot.db, now=now)
        except Exception:
            logger.exception("イベントのリマインド確認に失敗しました")
            due = []
        for event in due:
            try:
                claimed = await event_service.claim_reminder(self.bot.db, event.id, now=now)
            except Exception:
                logger.exception("イベントのリマインド送信権を取れませんでした: %s", event.id)
                continue
            if not claimed:
                continue
            try:
                async with _reminder_lock(event.id):
                    fresh = await event_service.get_event(self.bot.db, event.id)
                    result = await self._send_reminder(fresh) if fresh is not None else "failed"
            except Exception:
                logger.exception("イベントのリマインド送信に失敗しました: %s", event.id)
                with contextlib.suppress(Exception):
                    await event_service.release_reminder(self.bot.db, event.id)
                continue
            if result in ("failed", "no_targets"):
                # 送れなかった・参加者がまだいなかった回は、次の周期で再確認できるように戻す
                # （途中まで送れた分の進捗は DB に残るので、送り済みの人を重ねてメンションしない）。
                with contextlib.suppress(Exception):
                    await event_service.release_reminder(self.bot.db, event.id)
        try:
            await event_service.close_due(self.bot.db, now=now)
        except Exception:
            logger.exception("イベントの自動締切に失敗しました")
        # 表示の更新に失敗した募集メッセージ（自動締切・編集・中止など）を成功するまで再試行する。
        try:
            pending = await event_service.pending_display_events(self.bot.db)
        except Exception:
            logger.exception("表示未反映のイベントを確認できませんでした")
            pending = []
        for event in pending:
            try:
                await refresh_event_message(self.bot, event.id)
            except Exception:
                logger.exception("イベントメッセージの再更新に失敗しました: %s", event.id)

    @event_loop.before_loop
    async def before_event_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _send_reminder(self, event: event_service.Event) -> str:
        """参加者（going）に開始前リマインドを送る。戻り値は sent / no_targets / failed。

        参加者が多いときは 2000 文字の上限に収まるようメンションを分割して順に送る。
        送り終えた人数は `events.reminder_sent_count` に残し、途中で失敗して再試行するときは
        未送信の人だけに送る（送信済みの人を重ねてメンションしない）。
        """
        channel = self.bot.get_channel(event.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(event.channel_id)
            except (discord.NotFound, discord.Forbidden):
                return "failed"
            except discord.HTTPException:
                logger.exception("リマインド先のチャンネルを取得できませんでした: %s", event.channel_id)
                return "failed"
        if not isinstance(channel, discord.abc.Messageable):
            return "failed"
        going = await event_service.attendees(self.bot.db, event.id, event_service.RSVP_GOING)
        if not going:
            return "no_targets"
        start_index = min(max(0, event.reminder_sent_count), len(going))
        remaining = going[start_index:]
        if not remaining:
            return "sent"
        header = (
            f"⏰ イベント「{_safe_text(event.title)}」の開始が近づいています。"
            if start_index == 0
            else f"⏰ イベント「{_safe_text(event.title)}」のリマインド（続き）"
        )
        chunks: list[list[int]] = []
        current: list[int] = []
        used = len(header) + 1
        for user_id in remaining:
            mention = f"<@{user_id}>"
            extra = len(mention) + (1 if current else 0)
            if current and used + extra > MENTION_CONTENT_LIMIT:
                chunks.append(current)
                current = []
                used = 0
                extra = len(mention)
            current.append(user_id)
            used += extra
        if current:
            chunks.append(current)
        for index, chunk in enumerate(chunks):
            mentions = " ".join(f"<@{user_id}>" for user_id in chunk)
            content = f"{header}\n{mentions}" if index == 0 else mentions
            kwargs: dict[str, Any] = {
                "content": content,
                "allowed_mentions": discord.AllowedMentions(
                    users=[discord.Object(id=user_id) for user_id in chunk], roles=False, everyone=False
                ),
            }
            if index == 0:
                kwargs["embed"] = info_embed(
                    f"⏰ まもなく「{_safe_text(event.title)}」",
                    f"開始: {_timestamp(event.starts_at)}（{_timestamp(event.starts_at, style='R')}）\n"
                    f"参加者: {len(going)} 人",
                )
            try:
                await channel.send(**kwargs)
            except discord.HTTPException:
                logger.exception("イベントのリマインドを送信できませんでした: %s", event.id)
                return "failed"
            await event_service.advance_reminder_progress(self.bot.db, event.id, len(chunk))
        return "sent"

    async def _send_manual_reminder(self, event: event_service.Event) -> tuple[str, str | None]:
        """手動リマインド（コマンド・Web 共通）。戻り値は (結果コード, 送れない理由)。

        自動送信と同じイベント単位のロックで直列化し、送信の前に `reminded_at` を記録して
        自動送信と競合しないようにする。進捗は 0 に戻して全員へ送り直す。
        """
        now = datetime.now(UTC)
        async with _reminder_lock(event.id):
            fresh = await event_service.get_event(self.bot.db, event.id)
            if fresh is None:
                return "missing", "イベントが見つかりません。"
            problem = _manual_reminder_problem(fresh, now)
            if problem is not None:
                return "blocked", problem
            await event_service.reset_reminder_progress(self.bot.db, fresh.id)
            await event_service.mark_reminded(self.bot.db, fresh.id, now=now)
            fresh = await event_service.get_event(self.bot.db, fresh.id) or fresh
            result = await self._send_reminder(fresh)
            if result != "sent":
                # 送れなかった回は未送信に戻して、次の自動・手動送信で再試行できるようにする。
                with contextlib.suppress(Exception):
                    await event_service.release_reminder(self.bot.db, fresh.id)
            return result, None

    # -- 共通ヘルパー ---------------------------------------------------------
    async def record_event(
        self,
        guild_id: int,
        *,
        event_type: str,
        actor_id: int | None,
        actor_name: str | None,
        target_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """詳細監査ログが ON のギルドだけ記録する（記録の失敗で結果を変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type=event_type,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=target_id,
                    detail=detail or {},
                ),
            )
        except Exception:
            logger.exception("イベント募集の監査記録に失敗しました guild=%s", guild_id)

    async def _defer(self, ctx: commands.Context) -> None:
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer()

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        await personal_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _defer_admin(self, ctx: commands.Context) -> None:
        """管理向け設定コマンドの保留（`ephemeral=True`。チャンネルに流さず実行者だけに見せる）。"""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply_admin(self, ctx: commands.Context, embed: discord.Embed) -> None:
        """管理向け設定コマンドの返信（スラッシュでは実行者だけに表示する）。"""
        await personal_reply(
            ctx,
            embed=embed,
            force_ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _target_event(
        self, ctx: commands.Context, raw_id: str
    ) -> tuple[event_service.Event | None, discord.Embed | None]:
        """コマンドの対象イベントを取り出す（無い・別ギルドならエラー Embed）。"""
        try:
            event_id = _parse_event_id(raw_id)
        except ValueError as error:
            return None, error_embed("イベント ID が正しくありません", str(error))
        event = await event_service.get_event(self.bot.db, event_id)
        if event is None or ctx.guild is None or event.guild_id != ctx.guild.id:
            return None, error_embed("イベントが見つかりません", f"`#{event_id}` はこのサーバーにありません。")
        return event, None

    async def _event_id_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None or not autocomplete_allowed(interaction):
            return []
        rows = await event_service.list_events(self.bot.db, interaction.guild.id, limit=25)
        needle = current.strip().lstrip("#").lower()
        choices: list[app_commands.Choice[str]] = []
        for event in rows:
            label = event_service.STATUS_LABELS.get(event.status, event.status)
            name = f"#{event.id} {event.title}（{label.split()[1] if ' ' in label else label}）"
            if needle and needle not in name.lower() and needle not in str(event.id):
                continue
            choices.append(app_commands.Choice(name=name[:100], value=str(event.id)))
        return choices

    # -- コマンド -------------------------------------------------------------
    @hybrid_group(
        name="event",
        description="イベント募集（参加・仮参加・キャンセル待ち・開始前リマインド）を行います。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def event_group(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        settings = await event_service.get_settings(self.bot.db, ctx.guild.id)
        state = "🟢 ON" if settings.enabled else "⚪ OFF"
        upcoming = [
            event
            for event in await event_service.list_events(self.bot.db, ctx.guild.id, include_cancelled=False, limit=25)
            if event.status == event_service.STATUS_OPEN
        ]
        embed = info_embed(
            "📅 イベント募集",
            f"状態: **{state}** ・ 既定のリマインド: "
            + (f"{settings.reminder_minutes} 分前" if settings.reminder_minutes > 0 else "なし")
            + f" ・ タイムゾーン: `{settings.timezone}`\n受付中のイベント: {len(upcoming)} 件",
        )
        field(
            embed,
            "使い方",
            "`/event create タイトル 開始日時 [定員] [説明]` で募集を投稿します。\n"
            "例: `/event create 映画の同時視聴 2026-12-26 21:00 4 ネタバレなしで`\n"
            "`/event list` で一覧、`/event close` `/event cancel` `/event edit` `/event remind` は主催者か管理者が使えます。",
            inline=False,
        )
        if not settings.enabled:
            embed.set_footer(
                text="イベント募集は OFF です。/event toggle state:on（サーバー管理権限）で有効にできます。"
            )
        await self._reply(ctx, embed)

    @group_command(event_group, name="status", description="イベント募集の設定と受付中の一覧を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def status_command(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        await self._defer_admin(ctx)
        settings = await event_service.get_settings(self.bot.db, ctx.guild.id)
        summary = await event_service.summary(self.bot.db, ctx.guild.id)
        embed = info_embed("📅 イベント募集の状態", f"状態: **{'🟢 ON' if settings.enabled else '⚪ OFF'}**")
        field(
            embed,
            "設定",
            "既定のリマインド: "
            + (f"{settings.reminder_minutes} 分前" if settings.reminder_minutes > 0 else "なし")
            + f"\nタイムゾーン: `{settings.timezone}`",
            inline=False,
        )
        field(
            embed,
            "件数",
            f"全 {summary.total} 件 ・ 受付中 {summary.open} 件 ・ これから始まるもの {summary.upcoming} 件",
            inline=False,
        )
        await self._reply_admin(ctx, embed)

    @group_command(event_group, name="toggle", description="イベント募集の ON/OFF を切り替えます（サーバー管理権限）。")
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def toggle_command(self, ctx: commands.Context, state: str | None = None) -> None:
        if ctx.guild is None:
            return
        await self._defer_admin(ctx)
        try:
            wanted = _parse_toggle_state(state)
        except ValueError as error:
            await self._reply_admin(ctx, error_embed("切り替えできません", str(error)))
            return
        try:
            # `state` 省略（反転）はトランザクション内で最新の値から反転する（同時操作で反転が消えない）。
            saved, changes = await event_service.save_settings(
                self.bot.db,
                ctx.guild.id,
                enabled=wanted,
                flip_enabled=wanted is None,
                updated_by=ctx.author.id,
            )
        except ValueError as error:
            await self._reply_admin(ctx, error_embed("切り替えできません", str(error)))
            return
        if not changes:
            await self._reply_admin(
                ctx,
                info_embed("変更はありません", f"イベント募集は **{'ON' if saved.enabled else 'OFF'}** のままです。"),
            )
            return
        before = "ON" if changes["enabled"]["old"] else "OFF"
        after = "ON" if saved.enabled else "OFF"
        await self.record_event(
            ctx.guild.id,
            event_type="event_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={
                "summary": f"イベント募集を {after} にした",
                "changes": [f"イベント募集: {before} → {after}"],
            },
        )
        if saved.enabled:
            embed = success_embed(
                "📅 イベント募集を ON にしました",
                "`/event create タイトル 開始日時 [定員] [説明]` で募集を投稿できます。\n"
                "OFF の間は作成・新規の参加を受け付けません。",
            )
        else:
            embed = success_embed(
                "📅 イベント募集を OFF にしました",
                "既存のイベントは残ります（新規の作成・参加は止まり、参加の取り消しと主催者・管理者の締切／中止はできます）。",
            )
        await self._reply_admin(ctx, embed)

    @group_command(event_group, name="reminder", description="既定の開始前リマインドの分数を設定します（0 でなし）。")
    @app_commands.describe(minutes=f"何分前にリマインドするか（0 でなし・1〜{event_service.MAX_REMINDER_MINUTES}）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def reminder_command(self, ctx: commands.Context, minutes: int) -> None:
        if ctx.guild is None:
            return
        await self._defer_admin(ctx)
        try:
            saved, changes = await event_service.save_settings(
                self.bot.db, ctx.guild.id, reminder_minutes=minutes, updated_by=ctx.author.id
            )
        except ValueError as error:
            await self._reply_admin(ctx, error_embed("変更できません", str(error)))
            return
        if not changes:
            await self._reply_admin(
                ctx, info_embed("変更はありません", f"既定のリマインドは {saved.reminder_minutes} 分前のままです。")
            )
            return
        line = (
            f"既定のリマインド: {changes['reminder_minutes']['old']} 分前 → {changes['reminder_minutes']['new']} 分前"
        )
        await self.record_event(
            ctx.guild.id,
            event_type="event_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={"summary": "イベントの既定リマインドを変更", "changes": [line]},
        )
        await self._reply_admin(ctx, success_embed("📅 リマインドの設定を保存しました", line))

    @group_command(event_group, name="timezone", description="開始日時の解釈に使うタイムゾーンを設定します。")
    @app_commands.describe(timezone="IANA のタイムゾーン名（例: Asia/Tokyo）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def timezone_command(self, ctx: commands.Context, timezone: str) -> None:
        if ctx.guild is None:
            return
        await self._defer_admin(ctx)
        try:
            saved, changes = await event_service.save_settings(
                self.bot.db, ctx.guild.id, timezone=timezone, updated_by=ctx.author.id
            )
        except ValueError as error:
            await self._reply_admin(ctx, error_embed("変更できません", str(error)))
            return
        if not changes:
            await self._reply_admin(
                ctx, info_embed("変更はありません", f"タイムゾーンは `{saved.timezone}` のままです。")
            )
            return
        line = f"タイムゾーン: `{changes['timezone']['old']}` → `{changes['timezone']['new']}`"
        await self.record_event(
            ctx.guild.id,
            event_type="event_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={"summary": "イベントのタイムゾーンを変更", "changes": [line]},
        )
        await self._reply_admin(ctx, success_embed("📅 タイムゾーンを保存しました", line))

    @group_command(event_group, name="create", description="イベント募集を投稿します（参加ボタン付き）。")
    @app_commands.describe(
        title="イベント名（100 文字以内）",
        starts_at="開始日時（例: 2026-12-26 21:00。サーバーのタイムゾーンで解釈）",
        capacity=f"定員（0 で無制限・1〜{event_service.MAX_CAPACITY} 人）",
        description="説明（任意・1000 文字以内）",
        channel="投稿先のテキストチャンネル（省略すると実行したチャンネル）",
        reminder_minutes="開始の何分前にリマインドするか（0 でなし・省略するとサーバーの既定値）",
    )
    @commands.guild_only()
    async def create_command(
        self,
        ctx: commands.Context,
        title: str,
        starts_at: str,
        capacity: int = 0,
        description: str | None = None,
        channel: discord.TextChannel | None = None,
        reminder_minutes: int | None = None,
    ) -> None:
        guild = ctx.guild
        if guild is None:
            return
        settings = await event_service.get_settings(self.bot.db, guild.id)
        if not settings.enabled:
            await self._reply(
                ctx,
                warning_embed(
                    "イベント募集は無効です",
                    "管理者が `/event toggle state:on` で有効にしてから作成してください。",
                ),
            )
            return
        try:
            event_service.clean_title(title)
            event_service.clean_capacity(capacity)
            if description is not None:
                event_service.clean_description(description)
            if reminder_minutes is not None:
                event_service.clean_reminder_minutes(reminder_minutes)
            event_service.parse_starts_at(starts_at, timezone=settings.timezone)
        except ValueError as error:
            await self._reply(ctx, error_embed("作成できません", str(error)))
            return
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await self._reply(
                ctx, error_embed("作成できません", "テキストチャンネルで実行するか、投稿先を指定してください。")
            )
            return
        if problem := embed_usable_problem(target, ctx.author, who="あなた"):
            await self._reply(ctx, error_embed("作成できません", problem))
            return
        if problem := embed_usable_problem(target, guild.me, who="Bot"):
            await self._reply(ctx, error_embed("作成できません", problem))
            return
        await self._defer(ctx)
        placeholder = await target.send(
            embed=info_embed("📅 イベントを準備しています…", "募集メッセージを投稿しています。"),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            event = await event_service.create_event(
                self.bot.db,
                guild_id=guild.id,
                channel_id=target.id,
                message_id=placeholder.id,
                host_id=ctx.author.id,
                title=title,
                starts_at=starts_at,
                description=description or "",
                capacity=capacity,
                reminder_minutes=reminder_minutes,
            )
        except ValueError as error:
            with contextlib.suppress(discord.HTTPException):
                await placeholder.delete()
            await self._reply(ctx, error_embed("作成できません", str(error)))
            return
        except Exception:
            logger.exception("イベントの登録に失敗しました guild=%s", guild.id)
            with contextlib.suppress(discord.HTTPException):
                await placeholder.delete()
            await self._reply(ctx, error_embed("作成できません", "時間をおいて、もう一度お試しください。"))
            return
        try:
            counts = await event_service.counts(self.bot.db, event.id)
            participants = await event_service.participants(self.bot.db, event.id)
            await placeholder.edit(embed=event_embed(event, counts, participants), view=EventRsvpView())
        except Exception:
            logger.exception("イベントの募集メッセージを更新できませんでした: %s", placeholder.id)
            with contextlib.suppress(Exception):
                await event_service.delete_event(self.bot.db, event.id)
            with contextlib.suppress(discord.HTTPException):
                await placeholder.delete()
            await self._reply(ctx, error_embed("作成できません", "募集メッセージの投稿に失敗しました。"))
            return
        await self.record_event(
            guild.id,
            event_type="event_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=event.id,
            detail={"summary": f"イベントを作成: {event.title}", "event_id": event.id},
        )
        await self._reply(
            ctx,
            success_embed(
                "📅 イベント募集を投稿しました",
                f"{target.mention} に投稿しました（イベント ID: `#{event.id}`）。\n"
                f"開始: {_timestamp(event.starts_at)}（{_timestamp(event.starts_at, style='R')}）",
            ),
        )

    @group_command(event_group, name="list", description="これから始まるイベントの一覧を表示します。")
    @commands.guild_only()
    async def list_command(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        await self._defer(ctx)
        rows = await event_service.list_events(
            self.bot.db, ctx.guild.id, include_cancelled=False, limit=event_service.MAX_EVENT_LIST
        )
        upcoming = [event for event in rows if not event.is_cancelled][:LIST_LIMIT]
        embed = info_embed("📅 イベント一覧", f"表示: {len(upcoming)} 件（開始が近い順）")
        if not upcoming:
            embed.add_field(
                name="イベントなし",
                value="`/event create タイトル 2026-12-26 21:00` で募集を投稿できます。",
                inline=False,
            )
        for event in upcoming:
            counts = await event_service.counts(self.bot.db, event.id)
            capacity = f"/{event.capacity}" if event.capacity > 0 else ""
            field(
                embed,
                f"#{event.id} {_safe_text(event.title)}",
                f"状態: {event_service.STATUS_LABELS.get(event.status, event.status)}\n"
                f"開始: {_timestamp(event.starts_at)}（{_timestamp(event.starts_at, style='R')}）\n"
                f"参加: {counts.going}{capacity} 人 ・ 仮参加: {counts.maybe} 人\n"
                f"主催: <@{event.host_id}>",
                inline=False,
            )
        await self._reply(ctx, embed)

    @group_command(event_group, name="edit", description="受付中のイベントの内容を変更します（主催者か管理者）。")
    @app_commands.describe(
        event_id="イベント ID（`/event list` で確認）",
        title="新しいイベント名（変更しないなら省略）",
        starts_at="新しい開始日時（変更しないなら省略）",
        capacity="新しい定員（0 で無制限・変更しないなら省略）",
        description="新しい説明（変更しないなら省略）",
        reminder_minutes="リマインドの分数（0 でなし・変更しないなら省略）",
    )
    @app_commands.autocomplete(event_id=_event_id_autocomplete)
    @commands.guild_only()
    async def edit_command(
        self,
        ctx: commands.Context,
        event_id: str,
        title: str | None = None,
        starts_at: str | None = None,
        capacity: int | None = None,
        description: str | None = None,
        reminder_minutes: int | None = None,
    ) -> None:
        if ctx.guild is None:
            return
        event, problem = await self._target_event(ctx, event_id)
        if problem is not None or event is None:
            await self._reply(ctx, problem or error_embed("変更できません"))
            return
        if not _can_manage_event(ctx.author, event):
            await self._reply(
                ctx, error_embed("変更できません", "主催者か「サーバー管理」権限を持つ人だけが変更できます。")
            )
            return
        kwargs: dict[str, Any] = {}
        if title is not None:
            kwargs["title"] = title
        if starts_at is not None:
            kwargs["starts_at"] = starts_at
        if capacity is not None:
            kwargs["capacity"] = capacity
        if description is not None:
            kwargs["description"] = description
        if reminder_minutes is not None:
            kwargs["reminder_minutes"] = reminder_minutes
        if not kwargs:
            await self._reply(
                ctx,
                error_embed(
                    "変更内容がありません", "タイトル・開始日時・定員・説明・リマインドのどれかを指定してください。"
                ),
            )
            return
        await self._defer(ctx)
        try:
            updated, promoted = await event_service.update_event(self.bot.db, event.id, **kwargs)
        except ValueError as error:
            await self._reply(ctx, error_embed("変更できません", str(error)))
            return
        applied = await refresh_event_message(self.bot, updated.id)
        if promoted:
            await _notify_promoted(self.bot, updated, promoted)
        await self.record_event(
            ctx.guild.id,
            event_type="event_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=updated.id,
            detail={"summary": f"イベントを変更: {updated.title}", "event_id": updated.id},
        )
        lines = [f"変更した項目: {', '.join(kwargs.keys())}"]
        if promoted:
            lines.append(f"キャンセル待ちの {len(promoted)} 人を繰り上げました。")
        if not applied:
            lines.append(
                "⚠️ 設定は保存しましたが見出しの更新に失敗しました（Bot の権限・チャンネルを確認してください）。"
            )
        await self._reply(ctx, success_embed("📅 イベントを変更しました", "\n".join(lines)))

    @group_command(
        event_group, name="close", description="受付中のイベントの参加受付を締め切ります（主催者か管理者）。"
    )
    @app_commands.describe(event_id="イベント ID（`/event list` で確認）")
    @app_commands.autocomplete(event_id=_event_id_autocomplete)
    @commands.guild_only()
    async def close_command(self, ctx: commands.Context, event_id: str) -> None:
        if ctx.guild is None:
            return
        event, problem = await self._target_event(ctx, event_id)
        if problem is not None or event is None:
            await self._reply(ctx, problem or error_embed("締切できません"))
            return
        if not _can_manage_event(ctx.author, event):
            await self._reply(
                ctx, error_embed("締切できません", "主催者か「サーバー管理」権限を持つ人だけが締め切れます。")
            )
            return
        if event.status != event_service.STATUS_OPEN:
            await self._reply(
                ctx,
                warning_embed(
                    "すでに受付中ではありません", f"状態: {event_service.STATUS_LABELS.get(event.status, event.status)}"
                ),
            )
            return
        await self._defer(ctx)
        updated = await event_service.close_event(self.bot.db, event.id)
        if updated is None:
            await self._reply(ctx, error_embed("締切できません", "イベントが見つかりません。"))
            return
        applied = await refresh_event_message(self.bot, updated.id)
        await self.record_event(
            ctx.guild.id,
            event_type="event_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=updated.id,
            detail={"summary": f"イベントを締切: {updated.title}", "event_id": updated.id},
        )
        lines = [f"「{_safe_text(updated.title)}」の参加受付を締め切りました。"]
        if not applied:
            lines.append("⚠️ 見出しの更新に失敗しました（Bot の権限・チャンネルを確認してください）。")
        await self._reply(ctx, success_embed("📅 イベントを締め切りました", "\n".join(lines)))

    @group_command(event_group, name="cancel", description="イベントを中止します（主催者か管理者・確認あり）。")
    @app_commands.describe(event_id="イベント ID（`/event list` で確認）")
    @app_commands.autocomplete(event_id=_event_id_autocomplete)
    @commands.guild_only()
    async def cancel_command(self, ctx: commands.Context, event_id: str) -> None:
        if ctx.guild is None:
            return
        event, problem = await self._target_event(ctx, event_id)
        if problem is not None or event is None:
            await self._reply(ctx, problem or error_embed("中止できません"))
            return
        if not _can_manage_event(ctx.author, event):
            await self._reply(
                ctx, error_embed("中止できません", "主催者か「サーバー管理」権限を持つ人だけが中止できます。")
            )
            return
        if event.is_cancelled:
            await self._reply(
                ctx, warning_embed("すでに中止されています", f"「{_safe_text(event.title)}」は中止済みです。")
            )
            return
        embed = warning_embed(
            "このイベントを中止しますか？",
            f"「{_safe_text(event.title)}」を中止します。参加者への通知は募集メッセージの表示だけで、元に戻せません。",
        )
        message = await ctx.reply(
            embed=embed,
            view=EventCancelConfirmView(self),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind=CANCEL_KIND,
            payload={"event_id": event.id, "actor_id": ctx.author.id},
        )

    @group_command(
        event_group, name="remind", description="参加者に開始前のリマインドを今すぐ送ります（主催者か管理者）。"
    )
    @app_commands.describe(event_id="イベント ID（`/event list` で確認）")
    @app_commands.autocomplete(event_id=_event_id_autocomplete)
    @commands.cooldown(2, 60, commands.BucketType.user)
    @commands.guild_only()
    async def remind_command(self, ctx: commands.Context, event_id: str) -> None:
        if ctx.guild is None:
            return
        event, problem = await self._target_event(ctx, event_id)
        if problem is not None or event is None:
            await self._reply(ctx, problem or error_embed("送信できません"))
            return
        if not _can_manage_event(ctx.author, event):
            await self._reply(
                ctx, error_embed("送信できません", "主催者か「サーバー管理」権限を持つ人だけが送れます。")
            )
            return
        await self._defer(ctx)
        result, reason = await self._send_manual_reminder(event)
        if result == "blocked":
            await self._reply(ctx, warning_embed("送信できません", reason or "いまは送信できません。"))
            return
        if result == "missing":
            await self._reply(ctx, error_embed("送信できません", "イベントが見つかりません。"))
            return
        if result == "no_targets":
            await self._reply(
                ctx, warning_embed("参加者がいません", "リマインドの送信先になる「参加」がまだありません。")
            )
            return
        if result == "failed":
            await self._reply(
                ctx,
                error_embed(
                    "送信できません", "募集チャンネルに送れませんでした（Bot の権限・チャンネルを確認してください）。"
                ),
            )
            return
        await self.record_event(
            ctx.guild.id,
            event_type="event_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=event.id,
            detail={"summary": f"イベントのリマインドを送信: {event.title}", "event_id": event.id},
        )
        await self._reply(
            ctx, success_embed("⏰ リマインドを送信しました", f"「{_safe_text(event.title)}」の参加者に送信しました。")
        )

    # -- Web ダッシュボード用 ---------------------------------------------------
    async def _find_channel(self, channel_id: int) -> Any:
        channel = self.bot.get_channel(int(channel_id))
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden):
            return None
        except discord.HTTPException:
            logger.exception("イベントのチャンネルを取得できませんでした channel=%s", channel_id)
            return None

    async def web_create(
        self,
        guild_id: int,
        *,
        channel_id: int,
        title: str,
        starts_at: str,
        capacity: int = 0,
        reminder_minutes: int | None = None,
        description: str = "",
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> dict[str, Any]:
        """Web からイベント募集を投稿する（`/event create` と同じ検証・投稿）。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        settings = await event_service.get_settings(self.bot.db, guild.id)
        if not settings.enabled:
            return {"ok": False, "reason": "イベント募集が無効です。先に設定を ON にしてください。"}
        try:
            event_service.clean_title(title)
            event_service.clean_description(description)
            event_service.clean_capacity(capacity)
            if reminder_minutes is not None:
                event_service.clean_reminder_minutes(reminder_minutes)
            event_service.parse_starts_at(starts_at, timezone=settings.timezone)
        except ValueError as error:
            return {"ok": False, "reason": str(error)}
        channel = await self._find_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return {"ok": False, "reason": "投稿先にはテキストチャンネルを指定してください。"}
        if getattr(channel.guild, "id", None) != guild.id:
            return {"ok": False, "reason": "投稿先は、このサーバーのテキストチャンネルから選んでください。"}
        if actor_id:
            member = guild.get_member(int(actor_id))
            if member is None:
                return {"ok": False, "reason": "実行者をこのサーバーで確認できません。画面を再読み込みしてください。"}
            if problem := embed_usable_problem(channel, member, who="実行者"):
                return {"ok": False, "reason": problem}
        if problem := embed_usable_problem(channel, guild.me, who="Bot"):
            return {"ok": False, "reason": problem}
        try:
            placeholder = await channel.send(
                embed=info_embed("📅 イベントを準備しています…", "募集メッセージを投稿しています。"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.exception("イベントの募集メッセージを投稿できませんでした channel=%s", channel_id)
            return {"ok": False, "reason": "募集メッセージを投稿できませんでした（Bot の権限を確認してください）。"}
        try:
            event = await event_service.create_event(
                self.bot.db,
                guild_id=guild.id,
                channel_id=channel.id,
                message_id=placeholder.id,
                host_id=int(actor_id) if actor_id else self.bot.user.id if self.bot.user else 0,
                title=title,
                starts_at=starts_at,
                description=description,
                capacity=capacity,
                reminder_minutes=reminder_minutes,
            )
        except ValueError as error:
            with contextlib.suppress(discord.HTTPException):
                await placeholder.delete()
            return {"ok": False, "reason": str(error)}
        except Exception:
            logger.exception("Web からのイベント登録に失敗しました guild=%s", guild.id)
            with contextlib.suppress(discord.HTTPException):
                await placeholder.delete()
            return {"ok": False, "reason": "イベントを作成できませんでした。"}
        try:
            counts = await event_service.counts(self.bot.db, event.id)
            participants = await event_service.participants(self.bot.db, event.id)
            await placeholder.edit(embed=event_embed(event, counts, participants), view=EventRsvpView())
        except Exception:
            logger.exception("Web からのイベント投稿の描画に失敗しました: %s", placeholder.id)
            with contextlib.suppress(Exception):
                await event_service.delete_event(self.bot.db, event.id)
            with contextlib.suppress(discord.HTTPException):
                await placeholder.delete()
            return {"ok": False, "reason": "募集メッセージの投稿に失敗しました。"}
        await self.record_event(
            guild.id,
            event_type="event_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=event.id,
            detail={"summary": f"イベントを作成: {event.title}", "event_id": event.id},
        )
        return {"ok": True, "event_id": event.id, "message_id": placeholder.id}

    async def _web_target(
        self, guild_id: int, event_id: int
    ) -> tuple[event_service.Event | None, dict[str, Any] | None]:
        event = await event_service.get_event(self.bot.db, int(event_id))
        if event is None or event.guild_id != int(guild_id):
            return None, {"ok": False, "reason": "このサーバーのイベントが見つかりません。"}
        return event, None

    async def web_close(
        self,
        guild_id: int,
        event_id: int,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        event, problem = await self._web_target(guild_id, event_id)
        if problem is not None or event is None:
            return problem or {"ok": False, "reason": "イベントが見つかりません。"}
        if event.status != event_service.STATUS_OPEN:
            return {"ok": False, "reason": "すでに受付中ではありません（中止済みかもしれません）。"}
        try:
            updated = await event_service.close_event(self.bot.db, event.id, expected_revision=expected_revision)
        except ValueError as error:
            return {"ok": False, "reason": str(error)}
        if updated is None:
            return {"ok": False, "reason": "イベントが見つかりません。"}
        applied = await refresh_event_message(self.bot, updated.id)
        await self.record_event(
            int(guild_id),
            event_type="event_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=updated.id,
            detail={"summary": f"イベントを締切: {updated.title}", "event_id": updated.id},
        )
        return {"ok": True, "applied": applied, "event_id": updated.id}

    async def web_cancel(
        self,
        guild_id: int,
        event_id: int,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        event, problem = await self._web_target(guild_id, event_id)
        if problem is not None or event is None:
            return problem or {"ok": False, "reason": "イベントが見つかりません。"}
        try:
            updated = await event_service.cancel_event(
                self.bot.db, event.id, by_id=actor_id, expected_revision=expected_revision
            )
        except ValueError as error:
            return {"ok": False, "reason": str(error)}
        if updated is None:
            return {"ok": False, "reason": "イベントが見つかりません。"}
        if not updated.is_cancelled:
            return {"ok": False, "reason": "イベントを中止できませんでした。"}
        applied = await refresh_event_message(self.bot, updated.id)
        await self.record_event(
            int(guild_id),
            event_type="event_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=updated.id,
            detail={"summary": f"イベントを中止: {updated.title}", "event_id": updated.id},
        )
        return {"ok": True, "applied": applied, "event_id": updated.id}

    async def web_remind(
        self,
        guild_id: int,
        event_id: int,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> dict[str, Any]:
        event, problem = await self._web_target(guild_id, event_id)
        if problem is not None or event is None:
            return problem or {"ok": False, "reason": "イベントが見つかりません。"}
        result, reason = await self._send_manual_reminder(event)
        if result == "blocked":
            return {"ok": False, "reason": reason or "いまは送信できません。"}
        if result == "missing":
            return {"ok": False, "reason": "イベントが見つかりません。"}
        if result == "no_targets":
            return {"ok": False, "reason": "参加者（「参加」）がまだいません。"}
        if result == "failed":
            return {"ok": False, "reason": "募集チャンネルに送れませんでした（Bot の権限を確認してください）。"}
        await self.record_event(
            int(guild_id),
            event_type="event_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=event.id,
            detail={"summary": f"イベントのリマインドを送信: {event.title}", "event_id": event.id},
        )
        return {"ok": True, "sent": True, "event_id": event.id}


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Event(bot))
