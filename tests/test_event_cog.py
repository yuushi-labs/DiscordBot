"""イベント募集 Cog（`/event`・参加ボタン・確認ボタン・ループ・Web 用メソッド）のテスト。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.event import (
    CANCEL_KIND,
    EventCancelConfirmView,
    EventRsvpView,
    event_embed,
    refresh_event_message,
)
from services import event as event_service
from services import logging as audit_service
from services import view_state

from .test_cogs_embed_and_mention_invariants import assert_embed_within_limits
from .test_rolepanel_ux import _channel, _guild, _member

GUILD_ID = 1
CHANNEL_ID = 2
HOST_ID = 7
MESSAGE_ID = 987654321098765432
MEMBER_ID = 10


def _future(minutes: int = 60, *, base: datetime | None = None) -> str:
    return ((base or datetime.now(UTC)) + timedelta(minutes=minutes)).isoformat()


def _ctx(*, guild, channel, author) -> SimpleNamespace:
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        author=author,
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
        interaction=None,
    )


def _client(db, *, channel=None, users: dict[int, MagicMock] | None = None) -> SimpleNamespace:
    users = users or {}
    channels = {channel.id: channel} if channel is not None else {}

    def get_channel(channel_id):
        return channels.get(channel_id)

    async def fetch_channel(channel_id):
        if channel_id in channels:
            return channels[channel_id]
        raise discord.NotFound(MagicMock(status=404, reason="Not Found"), "not found")

    async def fetch_user(user_id):
        if user_id in users:
            return users[user_id]
        raise discord.NotFound(MagicMock(status=404, reason="Not Found"), "not found")

    return SimpleNamespace(
        db=db,
        get_channel=get_channel,
        fetch_channel=fetch_channel,
        get_user=users.get,
        fetch_user=fetch_user,
    )


def _interaction(*, user, guild, client, message_id: int | None = MESSAGE_ID) -> SimpleNamespace:
    response = SimpleNamespace(
        is_done=lambda: False,
        defer=AsyncMock(),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    return SimpleNamespace(
        user=user,
        guild=guild,
        client=client,
        data={},
        response=response,
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
        message=SimpleNamespace(id=message_id) if message_id is not None else None,
    )


async def _setup_event(db, *, capacity: int = 2, message_id: int | None = MESSAGE_ID, minutes: int = 60):
    await event_service.save_settings(db, GUILD_ID, enabled=True)
    return await event_service.create_event(
        db,
        guild_id=GUILD_ID,
        channel_id=CHANNEL_ID,
        message_id=message_id,
        host_id=HOST_ID,
        title="映画の同時視聴",
        starts_at=_future(minutes),
        capacity=capacity,
        reminder_minutes=15,
        description="ネタバレなし",
    )


def _cog(bot):
    return bot.get_cog("Event")


async def _make_started(db, event_id: int) -> None:
    """開始日時の検証を通したあとで、DB の開始時刻を過去にずらす（自動締切のテスト用）。"""
    await db.write(
        "UPDATE events SET starts_at = ? WHERE id = ?",
        ((datetime.now(UTC) - timedelta(minutes=1)).isoformat(), event_id),
    )


def _button(view, custom_id: str):
    return next(child for child in view.children if getattr(child, "custom_id", None) == custom_id)


# --------------------------------------------------------------------------- #
# Embed
# --------------------------------------------------------------------------- #
def test_event_embed_with_max_lengths_fits_limits():
    event = event_service.Event(
        id=1,
        guild_id=1,
        channel_id=2,
        message_id=3,
        host_id=4,
        title="あ" * event_service.MAX_TITLE,
        description="い" * event_service.MAX_DESCRIPTION,
        starts_at=_future(),
        capacity=100,
        reminder_minutes=1440,
        status=event_service.STATUS_OPEN,
    )
    counts = event_service.RsvpCounts(going=25, maybe=3, waitlist=2)
    participants = {"going": list(range(10**17, 10**17 + 25)), "maybe": [], "waitlist": []}
    embed = event_embed(event, counts, participants)
    assert_embed_within_limits(embed, label="event")
    assert "25 / 100 人" in [field.value for field in embed.fields]
    assert any("ほか 5 人" in (field.value or "") for field in embed.fields)

    from dataclasses import replace

    cancelled = replace(event, status=event_service.STATUS_CANCELLED)
    cancelled_embed = event_embed(cancelled, counts)
    assert "中止" in (cancelled_embed.description or "")
    assert cancelled_embed.footer.text == "このイベントは中止されました。"


# --------------------------------------------------------------------------- #
# 参加ボタン（永続 View）
# --------------------------------------------------------------------------- #
async def test_button_going_maybe_waitlist_and_cancel_with_promotion(bot, db):
    event = await _setup_event(db, capacity=1)
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    promoted_user = MagicMock()
    promoted_user.send = AsyncMock()
    client = _client(db, channel=channel, users={11: promoted_user})
    view = EventRsvpView()
    guild = _guild([])

    first = _member(MEMBER_ID)
    interaction = _interaction(user=first, guild=guild, client=client)
    await _button(view, "event:join").callback(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "参加を登録しました" in embed.title
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    # メッセージの Embed が更新される。
    edited = channel.fetch_message.return_value.edit.await_args.kwargs
    assert isinstance(edited["view"], EventRsvpView)

    # 2 人目は定員なのでキャンセル待ち。
    second = _member(11)
    wait_interaction = _interaction(user=second, guild=guild, client=client)
    await _button(view, "event:join").callback(wait_interaction)
    embed = wait_interaction.response.send_message.await_args.kwargs["embed"]
    assert "キャンセル待ち" in embed.title
    assert "1 番目" in (embed.description or "")

    # 同じ人が押し直しても重複しない。
    again = _interaction(user=first, guild=guild, client=client)
    await _button(view, "event:join").callback(again)
    assert "すでに参加しています" in again.response.send_message.await_args.kwargs["embed"].title

    # 仮参加の登録。
    third = _member(13)
    maybe = _interaction(user=third, guild=guild, client=client)
    await _button(view, "event:maybe").callback(maybe)
    assert "仮参加を登録しました" in maybe.response.send_message.await_args.kwargs["embed"].title

    # 参加者が取り消すと、キャンセル待ちの人が繰り上がって DM が届く。
    leave = _interaction(user=first, guild=guild, client=client)
    await _button(view, "event:leave").callback(leave)
    assert "参加を取り消しました" in leave.response.send_message.await_args.kwargs["embed"].title
    promoted_user.send.assert_awaited_once()
    assert [user_id for user_id in await event_service.attendees(db, event.id, "going")] == [11]
    assert await event_service.attendees(db, event.id, "waitlist") == []

    # 登録していない人の取り消し。
    nobody = _interaction(user=_member(99), guild=guild, client=client)
    await _button(view, "event:leave").callback(nobody)
    assert "登録されていません" in nobody.response.send_message.await_args.kwargs["embed"].title


async def test_button_rejects_missing_closed_disabled_and_deleted_message(bot, db):
    guild = _guild([])
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    client = _client(db, channel=channel)
    view = EventRsvpView()
    user = _member(MEMBER_ID)

    # 登録されていないメッセージ。
    unknown = _interaction(user=user, guild=guild, client=client, message_id=123)
    await _button(view, "event:join").callback(unknown)
    assert "見つかりません" in unknown.response.send_message.await_args.kwargs["embed"].title

    # interaction.message が無い。
    no_message = _interaction(user=user, guild=guild, client=client, message_id=None)
    await _button(view, "event:join").callback(no_message)
    assert "操作できません" in no_message.response.send_message.await_args.kwargs["embed"].title

    event = await _setup_event(db)
    await event_service.close_event(db, event.id)
    closed = _interaction(user=user, guild=guild, client=client)
    await _button(view, "event:join").callback(closed)
    assert "受付は終了しています" in closed.response.send_message.await_args.kwargs["embed"].title

    reopened = await _setup_event(db, message_id=MESSAGE_ID + 1)
    await event_service.save_settings(db, GUILD_ID, enabled=False)
    disabled = _interaction(user=user, guild=guild, client=client, message_id=MESSAGE_ID + 1)
    await _button(view, "event:maybe").callback(disabled)
    assert "無効" in disabled.response.send_message.await_args.kwargs["embed"].title
    assert reopened.id


async def test_refresh_event_message_handles_missing_and_errors(bot, db):
    event = await _setup_event(db)
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    channel.fetch_message.side_effect = discord.NotFound(MagicMock(status=404, reason="Not Found"), "x")
    client = _client(db, channel=channel)
    assert await refresh_event_message(client, event.id) is False  # type: ignore[arg-type]

    # チャンネルが取得できない。
    client2 = _client(db, channel=None)
    assert await refresh_event_message(client2, event.id) is False  # type: ignore[arg-type]
    # DB が無い・イベントが無い。
    assert await refresh_event_message(SimpleNamespace(db=None), event.id) is False  # type: ignore[arg-type]
    assert await refresh_event_message(client, 999) is False  # type: ignore[arg-type]

    # 締切済みは View を外す。
    channel.fetch_message.side_effect = None
    await event_service.close_event(db, event.id)
    assert await refresh_event_message(client, event.id) is True  # type: ignore[arg-type]
    assert channel.fetch_message.return_value.edit.await_args.kwargs["view"] is None


# --------------------------------------------------------------------------- #
# 中止の確認ボタン
# --------------------------------------------------------------------------- #
async def test_cancel_confirm_view_confirms_and_aborts(bot, db):
    cog = _cog(bot)
    event = await _setup_event(db)
    view = EventCancelConfirmView(cog)
    guild = _guild([])
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    client = _client(db, channel=channel)
    actor = _member(HOST_ID)
    other = _member(60)
    message_id = 4242
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD_ID,
        kind=CANCEL_KIND,
        payload={"event_id": event.id, "actor_id": HOST_ID},
    )

    # 別人は押せない。
    stranger = _interaction(user=other, guild=guild, client=client, message_id=message_id)
    await _button(view, "event:cancel:abort").callback(stranger)
    assert "本人だけ" in stranger.response.send_message.await_args.kwargs["embed"].description

    # やめる → 状態が消えて中止されない。
    abort = _interaction(user=actor, guild=guild, client=client, message_id=message_id)
    await _button(view, "event:cancel:abort").callback(abort)
    assert abort.response.edit_message.await_args.kwargs["view"] is None
    assert await view_state.get(db, message_id) is None
    assert (await event_service.get_event(db, event.id)).status == event_service.STATUS_OPEN  # type: ignore[union-attr]

    # もう一度状態を入れて、今度は中止する。
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD_ID,
        kind=CANCEL_KIND,
        payload={"event_id": event.id, "actor_id": HOST_ID},
    )
    confirm = _interaction(user=actor, guild=guild, client=client, message_id=message_id)
    await _button(view, "event:cancel:confirm").callback(confirm)
    assert confirm.response.edit_message.await_args.kwargs["view"] is None
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.status == event_service.STATUS_CANCELLED
    assert await view_state.get(db, message_id) is None

    # 期限切れ（状態なし）はエラー。
    stale = _interaction(user=actor, guild=guild, client=client, message_id=message_id)
    await _button(view, "event:cancel:confirm").callback(stale)
    assert "期限切れ" in stale.response.send_message.await_args.kwargs["embed"].description
    no_message = _interaction(user=actor, guild=guild, client=client, message_id=None)
    await _button(view, "event:cancel:abort").callback(no_message)
    assert "中止をやめました" in no_message.response.edit_message.await_args.kwargs["embed"].title


async def test_cancel_confirm_rejects_duplicate_missing_and_revoked_permission(bot, db):
    cog = _cog(bot)
    guild = _guild([])
    client = _client(db, channel=_channel(CHANNEL_ID, sent_message_id=MESSAGE_ID))
    view = EventCancelConfirmView(cog)
    event = await _setup_event(db)
    host = _member(HOST_ID, manage_roles=False)
    message_id = 5555
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD_ID,
        kind=CANCEL_KIND,
        payload={"event_id": event.id, "actor_id": HOST_ID},
    )
    # 実行中（claim 済み）は二重に押せない。
    await view_state.claim(db, message_id, CANCEL_KIND)
    dup = _interaction(user=host, guild=guild, client=client, message_id=message_id)
    await _button(view, "event:cancel:confirm").callback(dup)
    assert "処理中" in dup.response.send_message.await_args.kwargs["embed"].title

    # イベントが存在しない。
    await view_state.save(
        db,
        message_id=message_id + 1,
        guild_id=GUILD_ID,
        kind=CANCEL_KIND,
        payload={"event_id": 9999, "actor_id": HOST_ID},
    )
    missing = _interaction(user=host, guild=guild, client=client, message_id=message_id + 1)
    await _button(view, "event:cancel:confirm").callback(missing)
    assert "見つかりません" in missing.response.send_message.await_args.kwargs["embed"].title

    # 確認を開いたあとに権限を失った（主催者でも manage_guild でもない）実行者は中止できない。
    other = _member(60, manage_roles=False)
    await view_state.save(
        db,
        message_id=message_id + 2,
        guild_id=GUILD_ID,
        kind=CANCEL_KIND,
        payload={"event_id": event.id, "actor_id": 60},
    )
    revoked = _interaction(user=other, guild=guild, client=client, message_id=message_id + 2)
    await _button(view, "event:cancel:confirm").callback(revoked)
    assert "サーバー管理" in revoked.response.send_message.await_args.kwargs["embed"].description
    assert (await event_service.get_event(db, event.id)).status == event_service.STATUS_OPEN  # type: ignore[union-attr]

    # 権限を持つ管理者は（開いた本人でなくても）中止できる。
    admin = _member(70, manage_roles=False)
    admin.guild_permissions = SimpleNamespace(administrator=False, manage_guild=True)
    admin_confirm = _interaction(user=admin, guild=guild, client=client, message_id=message_id + 2)
    await _button(view, "event:cancel:abort").callback(admin_confirm)
    assert "本人だけ" in admin_confirm.response.send_message.await_args.kwargs["embed"].description


# --------------------------------------------------------------------------- #
# コマンド
# --------------------------------------------------------------------------- #
async def test_group_usage_and_status(bot, db):
    cog = _cog(bot)
    guild = _guild([])
    channel = _channel(CHANNEL_ID)
    author = _member(HOST_ID)
    ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.event_group.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "イベント募集" in embed.title
    assert "OFF" in embed.description

    await event_service.save_settings(db, GUILD_ID, enabled=True, reminder_minutes=20, timezone="Asia/Tokyo")
    ctx2 = _ctx(guild=guild, channel=channel, author=author)
    await cog.status_command.callback(cog, ctx2)
    text = ctx2.reply.await_args.kwargs["embed"].fields[0].value
    assert "20 分前" in text


async def test_toggle_reminder_timezone_commands(bot, db):
    cog = _cog(bot)
    guild = _guild([])
    channel = _channel(CHANNEL_ID)
    author = _member(HOST_ID)

    ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.toggle_command.callback(cog, ctx, "on")
    assert "ON にしました" in ctx.reply.await_args.kwargs["embed"].title
    assert (await event_service.get_settings(db, GUILD_ID)).enabled is True

    same = _ctx(guild=guild, channel=channel, author=author)
    await cog.toggle_command.callback(cog, same, "on")
    assert "変更はありません" in same.reply.await_args.kwargs["embed"].title

    # state 省略で反転。
    off = _ctx(guild=guild, channel=channel, author=author)
    await cog.toggle_command.callback(cog, off, None)
    assert "OFF にしました" in off.reply.await_args.kwargs["embed"].title

    bad = _ctx(guild=guild, channel=channel, author=author)
    await cog.toggle_command.callback(cog, bad, "maybe")
    assert "切り替えできません" in bad.reply.await_args.kwargs["embed"].title

    rem = _ctx(guild=guild, channel=channel, author=author)
    await cog.reminder_command.callback(cog, rem, 30)
    assert "30 分前" in rem.reply.await_args.kwargs["embed"].description
    rem_same = _ctx(guild=guild, channel=channel, author=author)
    await cog.reminder_command.callback(cog, rem_same, 30)
    assert "変更はありません" in rem_same.reply.await_args.kwargs["embed"].title
    rem_bad = _ctx(guild=guild, channel=channel, author=author)
    await cog.reminder_command.callback(cog, rem_bad, 5000)
    assert "変更できません" in rem_bad.reply.await_args.kwargs["embed"].title

    tz = _ctx(guild=guild, channel=channel, author=author)
    await cog.timezone_command.callback(cog, tz, "UTC")
    assert "UTC" in tz.reply.await_args.kwargs["embed"].description
    tz_same = _ctx(guild=guild, channel=channel, author=author)
    await cog.timezone_command.callback(cog, tz_same, "UTC")
    assert "変更はありません" in tz_same.reply.await_args.kwargs["embed"].title
    tz_bad = _ctx(guild=guild, channel=channel, author=author)
    await cog.timezone_command.callback(cog, tz_bad, "Bad/Zone")
    assert "変更できません" in tz_bad.reply.await_args.kwargs["embed"].title


async def test_create_command_success_and_failures(bot, db):
    cog = _cog(bot)
    guild = _guild([])
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    author = _member(HOST_ID)

    # OFF のときは作成できない。
    off_ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.create_command.callback(cog, off_ctx, "映画", "2099-01-01 21:00")
    assert "無効" in off_ctx.reply.await_args.kwargs["embed"].title

    await event_service.save_settings(db, GUILD_ID, enabled=True, timezone="UTC")
    # 入力エラー。
    bad_ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.create_command.callback(cog, bad_ctx, "映画", "明日")
    assert "作成できません" in bad_ctx.reply.await_args.kwargs["embed"].title

    # 成功。
    starts = _future(75)[:16].replace("T", " ")
    ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.create_command.callback(cog, ctx, "映画の同時視聴", starts, 3, "ネタバレなし", channel, 10)
    assert "投稿しました" in ctx.reply.await_args.kwargs["embed"].title
    channel.send.assert_awaited_once()
    edited = channel.send.return_value.edit.await_args.kwargs
    assert {child.custom_id for child in edited["view"].children} == {"event:join", "event:maybe", "event:leave"}
    events = await event_service.list_events(db, GUILD_ID)
    assert len(events) == 1
    assert events[0].title == "映画の同時視聴"
    assert events[0].capacity == 3

    # 投稿先がテキストチャンネルでない。
    non_text = MagicMock()
    non_text_ctx = SimpleNamespace(
        guild=guild,
        channel=non_text,
        author=author,
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
        interaction=None,
    )
    await cog.create_command.callback(cog, non_text_ctx, "タイトル", starts)
    assert "テキストチャンネル" in non_text_ctx.reply.await_args.kwargs["embed"].description

    # 投稿に失敗したら登録と投稿を取り消す。
    failed_message = MagicMock()
    failed_message.id = MESSAGE_ID + 99
    failed_message.edit = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Server Error"), "x")
    )
    failed_message.delete = AsyncMock()
    channel.send.return_value = failed_message
    fail_ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.create_command.callback(cog, fail_ctx, "失敗するイベント", starts, 0, None, channel, None)
    assert "投稿に失敗" in fail_ctx.reply.await_args.kwargs["embed"].description
    assert len(await event_service.list_events(db, GUILD_ID)) == 1


async def test_list_edit_close_cancel_remind_commands(bot, db):
    cog = _cog(bot)
    guild = _guild([])
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None
    author = _member(HOST_ID)
    other = _member(80)

    # 空の一覧。
    empty = _ctx(guild=guild, channel=channel, author=author)
    await cog.list_command.callback(cog, empty)
    assert empty.reply.await_args.kwargs["embed"].fields[0].name == "イベントなし"

    event = await _setup_event(db, capacity=2)

    listed = _ctx(guild=guild, channel=channel, author=author)
    await cog.list_command.callback(cog, listed)
    embed = listed.reply.await_args.kwargs["embed"]
    assert any("映画の同時視聴" in (field.name or "") for field in embed.fields)

    # 他人は変更できない。
    denied = _ctx(guild=guild, channel=channel, author=other)
    await cog.edit_command.callback(cog, denied, str(event.id), title="乗っ取り")
    assert "変更できません" in denied.reply.await_args.kwargs["embed"].title

    # ID が数字でない・存在しない。
    bad_id = _ctx(guild=guild, channel=channel, author=author)
    await cog.edit_command.callback(cog, bad_id, "abc")
    assert "正しくありません" in bad_id.reply.await_args.kwargs["embed"].title
    missing = _ctx(guild=guild, channel=channel, author=author)
    await cog.close_command.callback(cog, missing, "999")
    assert "見つかりません" in missing.reply.await_args.kwargs["embed"].title

    no_fields = _ctx(guild=guild, channel=channel, author=author)
    await cog.edit_command.callback(cog, no_fields, str(event.id))
    assert "変更内容がありません" in no_fields.reply.await_args.kwargs["embed"].title

    edited = _ctx(guild=guild, channel=channel, author=author)
    await cog.edit_command.callback(cog, edited, str(event.id), title="新しい名前", capacity=5)
    assert "変更しました" in edited.reply.await_args.kwargs["embed"].title
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.title == "新しい名前" and stored.capacity == 5

    edit_err = _ctx(guild=guild, channel=channel, author=author)
    await cog.edit_command.callback(cog, edit_err, str(event.id), capacity=1000)
    assert "変更できません" in edit_err.reply.await_args.kwargs["embed"].title

    # リマインド（参加者がいないとき）。
    no_targets = _ctx(guild=guild, channel=channel, author=author)
    await cog.remind_command.callback(cog, no_targets, str(event.id))
    assert "参加者がいません" in no_targets.reply.await_args.kwargs["embed"].title

    await event_service.set_rsvp(db, event.id, MEMBER_ID, "going")
    reminded = _ctx(guild=guild, channel=channel, author=author)
    await cog.remind_command.callback(cog, reminded, str(event.id))
    assert "リマインドを送信しました" in reminded.reply.await_args.kwargs["embed"].title
    assert channel.send.await_count >= 1

    # 締切 → もう一度は警告。
    closed = _ctx(guild=guild, channel=channel, author=author)
    await cog.close_command.callback(cog, closed, str(event.id))
    assert "締め切りました" in closed.reply.await_args.kwargs["embed"].title
    again = _ctx(guild=guild, channel=channel, author=author)
    await cog.close_command.callback(cog, again, str(event.id))
    assert "すでに受付中ではありません" in again.reply.await_args.kwargs["embed"].title

    # 中止は確認メッセージを出して状態を保存する。
    cancel_ctx = _ctx(guild=guild, channel=channel, author=author)
    cancel_ctx.reply = AsyncMock(return_value=SimpleNamespace(id=7777))
    await cog.cancel_command.callback(cog, cancel_ctx, str(event.id))
    state = await view_state.get(db, 7777)
    assert state is not None and state.kind == CANCEL_KIND
    assert state.payload["event_id"] == event.id

    await event_service.cancel_event(db, event.id, by_id=HOST_ID)
    cancelled = _ctx(guild=guild, channel=channel, author=author)
    await cog.cancel_command.callback(cog, cancelled, str(event.id))
    assert "すでに中止" in cancelled.reply.await_args.kwargs["embed"].title
    remind_cancelled = _ctx(guild=guild, channel=channel, author=author)
    await cog.remind_command.callback(cog, remind_cancelled, str(event.id))
    assert "送信できません" in remind_cancelled.reply.await_args.kwargs["embed"].title
    assert "中止された" in (remind_cancelled.reply.await_args.kwargs["embed"].description or "")


async def test_autocomplete_and_help_embed(bot, db):
    cog = _cog(bot)
    event = await _setup_event(db)
    guild = _guild([])
    interaction = SimpleNamespace(guild=guild, permissions=SimpleNamespace(administrator=True, manage_guild=False))
    choices = await cog._event_id_autocomplete(interaction, "")
    assert any(choice.value == str(event.id) for choice in choices)
    assert await cog._event_id_autocomplete(interaction, "zzz") == []
    assert await cog._event_id_autocomplete(SimpleNamespace(guild=None), "") == []


# --------------------------------------------------------------------------- #
# ループと送信
# --------------------------------------------------------------------------- #
async def test_loop_sends_reminder_and_closes_due(bot, db, monkeypatch):
    cog = _cog(bot)
    event = await _setup_event(db, minutes=5)
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    sent = AsyncMock()
    channel.send = sent
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None
    await event_service.set_rsvp(db, event.id, MEMBER_ID, "going")

    await cog.event_loop.coro(cog)

    # 送信された（参加者だけメンション・roles/everyone は無効）。
    assert sent.await_count == 1
    kwargs = sent.await_args.kwargs
    assert kwargs["allowed_mentions"].everyone is False
    assert kwargs["allowed_mentions"].roles is False
    assert [user.id for user in kwargs["allowed_mentions"].users] == [MEMBER_ID]
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.reminded_at is not None

    # 2 回目は二重送信しない。
    await cog.event_loop.coro(cog)
    assert sent.await_count == 1

    # 失敗したときは送信権を戻す（次の周期で再試行できる）。
    failing = await _setup_event(db, message_id=MESSAGE_ID + 1, minutes=5)
    await event_service.set_rsvp(db, failing.id, MEMBER_ID, "going")
    sent.side_effect = discord.HTTPException(MagicMock(status=500, reason="Server Error"), "x")
    await cog.event_loop.coro(cog)
    stored_fail = await event_service.get_event(db, failing.id)
    assert stored_fail is not None and stored_fail.reminded_at is None


async def test_loop_errors_do_not_stop_and_before_loop(bot, db, monkeypatch):
    cog = _cog(bot)
    monkeypatch.setattr(event_service, "due_reminders", AsyncMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr(event_service, "close_due", AsyncMock(side_effect=RuntimeError("boom")))
    await cog.event_loop.coro(cog)  # 例外を外へ出さない
    bot.wait_until_ready = AsyncMock()
    await cog.before_event_loop()


async def test_send_reminder_edge_cases(bot, db):
    cog = _cog(bot)
    event = await _setup_event(db, minutes=5)
    # チャンネルが無い → failed。
    bot.get_channel = lambda channel_id: None
    bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "x"))
    assert await cog._send_reminder(event) == "failed"
    # チャンネルが Messageable でない → failed。
    bot.fetch_channel = AsyncMock(return_value=SimpleNamespace())
    assert await cog._send_reminder(event) == "failed"
    # 参加者がいない → no_targets。
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    bot.fetch_channel = AsyncMock(return_value=channel)
    assert await cog._send_reminder(event) == "no_targets"


async def test_cog_load_unload(bot):
    cog = _cog(bot)
    assert len(cog._views) == 2
    await cog.cog_unload()
    assert cog._views == []


# --------------------------------------------------------------------------- #
# Web 用メソッド
# --------------------------------------------------------------------------- #
async def test_web_create_and_actions(bot, db):
    cog = _cog(bot)
    guild = _guild([])
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    channel.guild = guild
    bot.get_guild = lambda guild_id: guild if guild_id == GUILD_ID else None
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None
    bot.fetch_channel = AsyncMock(return_value=channel)
    author = _member(HOST_ID)
    guild.get_member = lambda member_id: author if member_id == HOST_ID else None
    guild.members = [author]

    # OFF では作成できない。
    result = await cog.web_create(
        GUILD_ID, channel_id=CHANNEL_ID, title="映画", starts_at=_future(60), actor_id=HOST_ID, actor_name="主催者"
    )
    assert result["ok"] is False

    await event_service.save_settings(db, GUILD_ID, enabled=True, timezone="UTC")
    # 入力エラー。
    bad = await cog.web_create(GUILD_ID, channel_id=CHANNEL_ID, title="", starts_at=_future(60), actor_id=HOST_ID)
    assert bad["ok"] is False
    # 実行者が見つからない。
    missing_member = await cog.web_create(
        GUILD_ID, channel_id=CHANNEL_ID, title="映画", starts_at=_future(60), actor_id=999
    )
    assert missing_member["ok"] is False
    # 投稿先がテキストチャンネルでない。
    bot.get_channel = lambda channel_id: None
    bot.fetch_channel = AsyncMock(return_value=SimpleNamespace())
    not_text = await cog.web_create(
        GUILD_ID, channel_id=CHANNEL_ID, title="映画", starts_at=_future(60), actor_id=HOST_ID
    )
    assert not_text["ok"] is False
    bot.get_channel = lambda channel_id: channel

    created = await cog.web_create(
        GUILD_ID,
        channel_id=CHANNEL_ID,
        title="Web のイベント",
        starts_at=_future(60),
        capacity=2,
        reminder_minutes=10,
        description="説明",
        actor_id=HOST_ID,
        actor_name="主催者",
    )
    assert created["ok"] is True
    event = await event_service.get_event(db, created["event_id"])
    assert event is not None and event.title == "Web のイベント"

    # 別ギルドのイベントには触れない。
    assert (await cog.web_close(999, event.id))["ok"] is False
    assert (await cog.web_cancel(999, event.id))["ok"] is False
    assert (await cog.web_remind(999, event.id))["ok"] is False

    # 締切（revision 不一致は拒否）。
    stale = await cog.web_close(GUILD_ID, event.id, expected_revision=0)
    assert stale["ok"] is False
    closed = await cog.web_close(GUILD_ID, event.id, actor_id=HOST_ID, expected_revision=event.revision)
    assert closed["ok"] is True and closed["applied"] is True
    again = await cog.web_close(GUILD_ID, event.id, actor_id=HOST_ID)
    assert again["ok"] is False

    # 中止。
    event2 = await event_service.get_event(db, event.id)
    assert event2 is not None
    cancelled = await cog.web_cancel(GUILD_ID, event.id, actor_id=HOST_ID, expected_revision=event2.revision)
    assert cancelled["ok"] is True
    cancel_missing = await cog.web_cancel(GUILD_ID, 999, actor_id=HOST_ID)
    assert cancel_missing["ok"] is False

    # リマインド：中止済みは拒否、参加者なしは拒否、参加者がいれば送る。
    assert (await cog.web_remind(GUILD_ID, event.id))["ok"] is False
    event3 = await _setup_event(db, message_id=MESSAGE_ID + 5, minutes=30)
    await event_service.set_rsvp(db, event3.id, MEMBER_ID, "going")
    no_user = await cog.web_remind(GUILD_ID, event3.id)
    assert no_user["ok"] is True
    assert (await cog.web_remind(GUILD_ID, 999))["ok"] is False


async def test_record_event_writes_when_logging_enabled(bot, db):
    cog = _cog(bot)
    await audit_service.save_config(db, GUILD_ID, enabled=True, log_channel_id=555, record_content=False, updated_by=1)
    await cog.record_event(
        GUILD_ID,
        event_type="event_admin_action",
        actor_id=HOST_ID,
        actor_name="主催者",
        target_id=1,
        detail={"summary": "テスト"},
    )
    cursor = await db.conn.execute("SELECT event_type FROM audit_log_events WHERE guild_id = ?", (GUILD_ID,))
    rows = await cursor.fetchall()
    await cursor.close()
    assert [row["event_type"] for row in rows] == ["event_admin_action"]

    # 記録の失敗で例外を外に出さない。
    await cog.record_event(999, event_type="event_admin_action", actor_id=1, actor_name="x")


async def test_web_remind_failure_and_no_targets(bot, db):
    cog = _cog(bot)
    event = await _setup_event(db, minutes=30)
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None
    # 参加者なし。
    no_targets = await cog.web_remind(GUILD_ID, event.id)
    assert no_targets["ok"] is False and "参加者" in no_targets["reason"]
    await event_service.set_rsvp(db, event.id, MEMBER_ID, "going")
    # チャンネルへ送れない。
    bot.get_channel = lambda channel_id: None
    bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "x"))
    failed = await cog.web_remind(GUILD_ID, event.id)
    assert failed["ok"] is False and "送れませんでした" in failed["reason"]


# 参加ボタンの同時押しでも人数が壊れない（トランザクションで直列化）。
async def test_concurrent_rsvp_does_not_overflow_capacity(db):
    await event_service.save_settings(db, GUILD_ID, enabled=True)
    event = await event_service.create_event(
        db,
        guild_id=GUILD_ID,
        channel_id=CHANNEL_ID,
        message_id=MESSAGE_ID,
        host_id=HOST_ID,
        title="同時",
        starts_at=_future(60),
        capacity=1,
    )
    results = await asyncio.gather(
        *[event_service.set_rsvp(db, event.id, user_id, "going") for user_id in range(100, 106)]
    )
    assert sum(1 for result in results if result.state == "going") == 1
    assert sum(1 for result in results if result.state == "waitlist") == 5
    counts = await event_service.counts(db, event.id)
    assert counts.going == 1 and counts.waitlist == 5


# --------------------------------------------------------------------------- #
# レビュー指摘の回帰テスト
# --------------------------------------------------------------------------- #
async def test_large_event_reminder_is_chunked_under_content_limit(bot, db):
    """100 人規模のイベントでも 2000 文字の上限に収まるよう分割して全員に届ける。"""
    cog = _cog(bot)
    event = await _setup_event(db, capacity=100, minutes=5)
    for index in range(100):
        await event_service.set_rsvp(db, event.id, 10**17 + index, "going")
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    sent = AsyncMock()
    channel.send = sent
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None

    assert await cog._send_reminder(event) == "sent"
    assert sent.await_count >= 2
    mentioned: list[int] = []
    for call in sent.await_args_list:
        content = call.kwargs["content"]
        assert len(content) <= 2000
        users = [obj.id for obj in call.kwargs["allowed_mentions"].users]
        assert call.kwargs["allowed_mentions"].everyone is False
        assert call.kwargs["allowed_mentions"].roles is False
        for user_id in users:
            assert f"<@{user_id}>" in content
        mentioned.extend(users)
    assert sorted(mentioned) == sorted(10**17 + index for index in range(100))
    assert sent.await_args_list[0].kwargs.get("embed") is not None
    assert sent.await_args_list[1].kwargs.get("embed") is None
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.reminder_sent_count == 100


async def test_chunked_reminder_retry_only_sends_remaining_people(bot, db):
    """途中で失敗したら進捗を残し、再試行では未送信の人だけに送る。"""
    cog = _cog(bot)
    event = await _setup_event(db, capacity=100, minutes=5)
    for index in range(100):
        await event_service.set_rsvp(db, event.id, 10**17 + index, "going")
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    calls: list[list[int]] = []
    attempts = {"count": 0}

    async def flaky_send(**kwargs):
        attempts["count"] += 1
        if attempts["count"] == 2:
            raise discord.HTTPException(MagicMock(status=500, reason="Server Error"), "x")
        calls.append([obj.id for obj in kwargs["allowed_mentions"].users])

    channel.send = AsyncMock(side_effect=flaky_send)
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None

    assert await cog._send_reminder(event) == "failed"
    assert len(calls) == 1
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and 0 < stored.reminder_sent_count < 100
    first_batch = stored.reminder_sent_count

    retried = await cog._send_reminder(stored)
    assert retried == "sent"
    all_mentioned = [user_id for batch in calls for user_id in batch]
    assert len(all_mentioned) == 100
    assert len(set(all_mentioned)) == 100
    assert first_batch == len(calls[0])
    final = await event_service.get_event(db, event.id)
    assert final is not None and final.reminder_sent_count == 100


async def test_loop_releases_claim_when_no_targets_or_exception(bot, db, monkeypatch):
    """参加者 0 人や例外で送れなかった回は未送信に戻し、あとから参加した人にも届く。"""
    cog = _cog(bot)
    event = await _setup_event(db, minutes=5)
    bot.get_channel = lambda channel_id: None
    bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "x"))
    await cog.event_loop.coro(cog)
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.reminded_at is None  # 参加者 0 人でも消費しない

    # あとから参加した人がいれば次の周期で送れる。
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None
    await event_service.set_rsvp(db, event.id, MEMBER_ID, "going")
    await cog.event_loop.coro(cog)
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.reminded_at is not None

    # 送信中に想定外の例外が起きても送信権を戻す。
    failing = await _setup_event(db, message_id=MESSAGE_ID + 5, minutes=5)
    await event_service.set_rsvp(db, failing.id, MEMBER_ID, "going")
    monkeypatch.setattr(cog, "_send_reminder", AsyncMock(side_effect=RuntimeError("boom")))
    await cog.event_loop.coro(cog)
    stored_fail = await event_service.get_event(db, failing.id)
    assert stored_fail is not None and stored_fail.reminded_at is None


async def test_loop_retries_pending_display_update(bot, db):
    """自動締切後にメッセージ更新へ失敗しても、次の周期で再試行して未反映の印を下ろす。"""
    cog = _cog(bot)
    event = await _setup_event(db, minutes=30)
    await _make_started(db, event.id)
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    channel.fetch_message.side_effect = discord.HTTPException(MagicMock(status=500, reason="Server Error"), "x")
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None

    await cog.event_loop.coro(cog)
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.status == event_service.STATUS_CLOSED
    assert stored.display_pending is True

    channel.fetch_message.side_effect = None
    await cog.event_loop.coro(cog)
    stored = await event_service.get_event(db, event.id)
    assert stored is not None and stored.display_pending is False


async def test_manual_reminder_has_cooldown_and_rejects_started_or_cancelled(bot, db):
    cog = _cog(bot)
    event = await _setup_event(db, minutes=30)
    await event_service.set_rsvp(db, event.id, MEMBER_ID, "going")
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    bot.get_channel = lambda channel_id: channel if channel_id == CHANNEL_ID else None
    guild = _guild([])
    author = _member(HOST_ID)

    first = await cog.web_remind(GUILD_ID, event.id)
    assert first["ok"] is True
    # 直後の再送はコマンド・Web のどちらも拒否される。
    second = await cog.web_remind(GUILD_ID, event.id)
    assert second["ok"] is False and "5 分以内" in second["reason"]

    ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.remind_command.callback(cog, ctx, str(event.id))
    assert "送信できません" in ctx.reply.await_args.kwargs["embed"].title
    assert "5 分以内" in (ctx.reply.await_args.kwargs["embed"].description or "")

    # 開始時刻を過ぎたイベントには送れない。
    started = await _setup_event(db, message_id=MESSAGE_ID + 5, minutes=30)
    await _make_started(db, started.id)
    blocked = await cog.web_remind(GUILD_ID, started.id)
    assert blocked["ok"] is False and "開始時刻" in blocked["reason"]

    # 中止済みにも送れない。
    cancelled_event = await _setup_event(db, message_id=MESSAGE_ID + 6, minutes=30)
    await event_service.cancel_event(db, cancelled_event.id, by_id=HOST_ID)
    cancelled = await cog.web_remind(GUILD_ID, cancelled_event.id)
    assert cancelled["ok"] is False and "中止" in cancelled["reason"]


async def test_edit_command_notifies_promoted_waitlist(bot, db):
    cog = _cog(bot)
    event = await _setup_event(db, capacity=1)
    await event_service.set_rsvp(db, event.id, 11, "going")
    await event_service.set_rsvp(db, event.id, 12, "going")
    promoted_user = MagicMock()
    promoted_user.send = AsyncMock()
    bot.get_user = lambda user_id: promoted_user if user_id == 12 else None
    bot.get_channel = lambda channel_id: None
    bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "x"))
    guild = _guild([])
    channel = _channel(CHANNEL_ID, sent_message_id=MESSAGE_ID)
    author = _member(HOST_ID)

    ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.edit_command.callback(cog, ctx, str(event.id), capacity=2)
    assert "変更しました" in ctx.reply.await_args.kwargs["embed"].title
    assert "1 人を繰り上げました" in (ctx.reply.await_args.kwargs["embed"].description or "")
    promoted_user.send.assert_awaited_once()
    assert await event_service.attendees(db, event.id, "going") == [11, 12]


async def test_toggle_command_records_correct_before_state(bot, db):
    cog = _cog(bot)
    await audit_service.save_config(db, GUILD_ID, enabled=True, log_channel_id=555, record_content=False, updated_by=1)
    guild = _guild([])
    channel = _channel(CHANNEL_ID)
    author = _member(HOST_ID)
    ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.toggle_command.callback(cog, ctx, None)
    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? AND event_type = 'event_admin_action' ORDER BY id DESC LIMIT 1",
        (GUILD_ID,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None and "OFF → ON" in str(row["detail"])
