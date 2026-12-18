"""リマインダー Cog の配信・通知ボタン・コマンドの境界。

`services/reminders.py` の単体テスト（`tests/test_reminders.py`）は DB の振る舞いだけを
見ており、Cog 側の「DM を送れないのでチャンネルへ切り替える」「送信先が消えている」
「送信中に取り消された通知を取り下げる」「スヌーズ・完了の二重操作」といった
配信経路の分岐は実行されていなかった。ここでは偽のチャンネル・ユーザーで
`_deliver()` と通知ボタンを直接呼び、記録（送信済み・再試行）が残ることを固定する。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import reminders as reminders_module
from services import reminders as reminder_service

GUILD = 700
CHANNEL_ID = 800
USER_ID = 42


def _reminder(**kwargs) -> reminder_service.Reminder:
    base = {
        "id": 11,
        "guild_id": GUILD,
        "channel_id": CHANNEL_ID,
        "user_id": USER_ID,
        "content": "牛乳を買う",
        "due_at": datetime.now(UTC).isoformat(),
        "created_at": datetime.now(UTC).isoformat(),
    }
    base.update(kwargs)
    return reminder_service.Reminder(**base)


def _message(message_id: int = 900) -> MagicMock:
    message = MagicMock(spec=discord.Message)
    message.id = message_id
    message.edit = AsyncMock()
    message.delete = AsyncMock()
    return message


def _channel(*, messageable: bool = True) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel) if messageable else MagicMock(spec=discord.StageChannel)
    channel.id = CHANNEL_ID
    channel.mention = f"<#{CHANNEL_ID}>"
    channel.send = AsyncMock(return_value=_message())
    return channel


def _user() -> MagicMock:
    user = MagicMock(spec=discord.User)
    user.id = USER_ID
    user.send = AsyncMock(return_value=_message())
    return user


def _interaction(*, db, user_id: int = USER_ID, message=None, message_id: int = 900) -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        message=message if message is not None else _message(message_id),
        client=SimpleNamespace(db=db),
        response=SimpleNamespace(
            send_message=AsyncMock(),
            is_done=lambda: False,
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _ctx(*, db, author_id: int = USER_ID) -> SimpleNamespace:
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD),
        channel=SimpleNamespace(id=CHANNEL_ID, mention=f"<#{CHANNEL_ID}>"),
        author=SimpleNamespace(id=author_id, display_name="ゆうし"),
        bot=SimpleNamespace(db=db),
        interaction=None,
    )
    ctx.reply = AsyncMock()
    ctx.send = AsyncMock()
    return ctx


async def _create_due_reminder(db, content: str = "牛乳を買う") -> reminder_service.Reminder:
    """期限が過ぎた未送信のリマインダーを作る（`create()` は 1 秒未満を受け付けないため `now` を過去にする）。"""
    return await reminder_service.create(
        db,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        user_id=USER_ID,
        content=content,
        seconds=1,
        now=datetime.now(UTC) - timedelta(minutes=5),
    )


async def _due_ids(db) -> list[int]:
    """いま配信対象になっているリマインダーの ID（`retry_later()` が入っていれば空になる）。"""
    return [item.id for item in await reminder_service.due(db)]


async def _stored(db, reminder_id: int) -> reminder_service.Reminder | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
        row = await cursor.fetchone()
        await cursor.close()
    return reminder_service._row(row) if row else None


async def _store_sent_reminder(db, *, message_id: int = 900, user_id: int = USER_ID) -> None:
    """通知済みのリマインダーを 1 件作る（ボタン操作の対象）。"""
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=user_id, content="牛乳を買う", seconds=60
    )
    await reminder_service.mark_sent(db, created.id, message_id)


# --- タイムスタンプ表示 ---------------------------------------------------


def test_timestamp_formats_iso_and_keeps_unreadable_values():
    iso = "2026-12-18T10:00:00+00:00"
    assert reminders_module._timestamp(iso).startswith("<t:")
    assert reminders_module._timestamp("いつか") == "いつか"


# --- 通知のボタン（スヌーズ・完了） ---------------------------------------


async def test_reminder_buttons_refuse_a_call_without_a_message(bot, db):
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db, message=None)
    interaction.message = None
    await view.snooze_short(interaction)
    assert interaction.response.send_message.await_args.kwargs["embed"].title == "操作できません"


async def test_reminder_buttons_report_a_missing_reminder(bot, db):
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db, message_id=12345)
    await view.complete(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "リマインダーが見つかりません"


async def test_reminder_buttons_refuse_other_peoples_notifications(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db, user_id=999)
    await view.complete(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "操作できません"
    assert "本人だけ" in (embed.description or "")


async def test_reminder_buttons_report_an_already_finished_notification(bot, db):
    await _store_sent_reminder(db)
    await reminder_service.complete(db, 900, USER_ID)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    await view.snooze_long(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "すでに操作済みです"


async def test_snooze_creates_a_new_reminder_and_marks_the_message(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    await view.snooze_short(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "10 分後に再通知します" in (embed.title or "")
    assert interaction.message.edit.await_args.kwargs["view"] is None
    assert "スヌーズ済み" in interaction.message.edit.await_args.kwargs["content"]


async def test_snooze_long_uses_one_hour(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    await view.snooze_long(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "1 時間後に再通知します" in (embed.title or "")


async def test_snooze_reports_a_rejected_duration(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    await view._snooze(interaction, 0, "0 秒")
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "スヌーズできません"


async def test_snooze_reports_when_the_reminder_was_taken_meanwhile(bot, db):
    # 通知は未完了のまま置き、`_reminder_for()` の事前チェックを通したうえで
    # `snooze()` が None（読んでから再登録するまでに完了された）を返す状況を作る。
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    original = reminders_module.reminder_service.snooze
    fake = AsyncMock(return_value=None)
    reminders_module.reminder_service.snooze = fake
    try:
        await view.snooze_short(interaction)
    finally:
        reminders_module.reminder_service.snooze = original
    fake.assert_awaited_once_with(db, 900, USER_ID, 600)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "すでに操作済みです"


async def test_snooze_survives_a_failed_message_update(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    interaction.message.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    await view.snooze_short(interaction)
    assert "10 分後に再通知します" in (interaction.response.send_message.await_args.kwargs["embed"].title or "")


async def test_complete_marks_the_notification_done(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    await view.complete(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "完了しました"
    assert interaction.message.edit.await_args.kwargs["content"].startswith("✅ 完了:")


async def test_complete_reports_when_the_reminder_was_taken_meanwhile(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    original = reminders_module.reminder_service.complete
    reminders_module.reminder_service.complete = AsyncMock(return_value=False)
    try:
        await view.complete(interaction)
    finally:
        reminders_module.reminder_service.complete = original
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "すでに操作済みです"


async def test_complete_survives_a_failed_message_update(bot, db):
    await _store_sent_reminder(db)
    view = reminders_module.ReminderActionsView()
    interaction = _interaction(db=db)
    interaction.message.edit = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message"))
    await view.complete(interaction)
    assert interaction.response.send_message.await_args.kwargs["embed"].title == "完了しました"


# --- 配信ループ（_deliver） ----------------------------------------------


def _cog(bot) -> reminders_module.Reminders:
    return bot.get_cog("Reminders")


async def test_deliver_sends_a_dm_when_requested(bot, db):
    cog = _cog(bot)
    user = _user()
    bot.get_user = MagicMock(return_value=user)
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=60, dm=True
    )
    await cog._deliver(_reminder(id=created.id, dm=True))
    assert user.send.await_count == 1
    # 実 DB の行が「送信済み＋メッセージ ID」になり、二重送信の対象から外れる。
    assert (await reminder_service.list_active(db, USER_ID)) == []
    stored = await reminder_service.get_by_message(db, 900)
    assert stored is not None and stored.id == created.id


async def test_deliver_falls_back_to_the_channel_when_the_dm_is_blocked(bot, db):
    cog = _cog(bot)
    blocked = _user()
    blocked.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Cannot send"))
    bot.get_user = MagicMock(return_value=blocked)
    channel = _channel()
    bot.get_channel = MagicMock(return_value=channel)
    await cog._deliver(_reminder(dm=True))
    assert channel.send.await_count == 1


async def test_deliver_fetches_the_user_when_the_cache_misses(bot, db):
    cog = _cog(bot)
    user = _user()
    bot.get_user = MagicMock(return_value=None)
    bot.fetch_user = AsyncMock(return_value=user)
    await cog._deliver(_reminder(dm=True))
    bot.fetch_user.assert_awaited_once_with(USER_ID)
    assert user.send.await_count == 1


async def test_deliver_falls_back_to_the_channel_when_the_dm_fails(bot, db):
    cog = _cog(bot)
    user = _user()
    user.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    bot.get_user = MagicMock(return_value=user)
    channel = _channel()
    bot.get_channel = MagicMock(return_value=channel)
    await cog._deliver(_reminder(dm=True))
    assert channel.send.await_count == 1


async def test_deliver_marks_a_reminder_whose_channel_is_gone(bot, db):
    cog = _cog(bot)
    bot.get_channel = MagicMock(return_value=None)
    bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    assert await reminder_service.list_active(db, USER_ID) == []


async def test_deliver_marks_a_reminder_when_the_channel_is_not_messageable(bot, db):
    cog = _cog(bot)
    bot.get_channel = MagicMock(return_value=MagicMock(spec=discord.CategoryChannel))
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    assert await reminder_service.list_active(db, USER_ID) == []


async def test_deliver_retries_when_the_channel_lookup_fails(bot, db):
    cog = _cog(bot)
    bot.get_channel = MagicMock(return_value=None)
    bot.fetch_channel = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    # 一覧に残るだけでは「再試行が予約された」ことを示さないため、配信対象から外れたことまで見る。
    stored = await _stored(db, created.id)
    assert stored is not None and stored.next_attempt_at is not None
    assert await _due_ids(db) == []


async def test_deliver_marks_a_reminder_when_the_channel_is_forbidden(bot, db):
    cog = _cog(bot)
    bot.get_channel = MagicMock(return_value=None)
    bot.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    assert await reminder_service.list_active(db, USER_ID) == []


async def test_deliver_marks_a_reminder_whose_message_vanished(bot, db):
    cog = _cog(bot)
    channel = _channel()
    channel.send = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))
    bot.get_channel = MagicMock(return_value=channel)
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    assert await reminder_service.list_active(db, USER_ID) == []


async def test_deliver_retries_when_the_bot_lacks_permission(bot, db):
    cog = _cog(bot)
    channel = _channel()
    channel.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Cannot send"))
    bot.get_channel = MagicMock(return_value=channel)
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    stored = await _stored(db, created.id)
    assert stored is not None and stored.next_attempt_at is not None
    assert await _due_ids(db) == []


async def test_deliver_retries_after_an_http_error(bot, db):
    cog = _cog(bot)
    channel = _channel()
    channel.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    bot.get_channel = MagicMock(return_value=channel)
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    stored = await _stored(db, created.id)
    assert stored is not None and stored.next_attempt_at is not None
    assert await _due_ids(db) == []


async def test_deliver_records_the_message_id(bot, db):
    cog = _cog(bot)
    channel = _channel()
    bot.get_channel = MagicMock(return_value=channel)
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=1
    )
    await cog._deliver(_reminder(id=created.id))
    stored = await reminder_service.get_by_message(db, 900)
    assert stored is not None and stored.id == created.id


async def test_mark_sent_deletes_a_notification_cancelled_meanwhile(bot, db):
    cog = _cog(bot)
    message = _message()
    marked = await cog._mark_sent(_reminder(), message, is_dm=False)
    assert marked is None
    message.delete.assert_awaited_once()


async def test_mark_sent_edits_when_the_delete_fails(bot, db):
    cog = _cog(bot)
    message = _message()
    message.delete = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    await cog._mark_sent(_reminder(), message, is_dm=False)
    assert message.edit.await_args.kwargs["view"] is None
    assert "取り消されました" in message.edit.await_args.kwargs["content"]


async def test_mark_sent_gives_up_when_the_notice_cannot_be_cleaned(bot, db):
    cog = _cog(bot)
    message = _message()
    message.delete = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message"))
    message.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    await cog._mark_sent(_reminder(), message, is_dm=False)


async def test_reminder_loop_survives_a_failed_lookup(bot, db):
    cog = _cog(bot)
    original = reminders_module.reminder_service.due
    reminders_module.reminder_service.due = AsyncMock(side_effect=RuntimeError("boom"))
    try:
        await cog.reminder_loop()
    finally:
        reminders_module.reminder_service.due = original


async def test_reminder_loop_retries_a_failed_delivery(bot, db):
    cog = _cog(bot)
    created = await _create_due_reminder(db)
    cog._deliver = AsyncMock(side_effect=RuntimeError("boom"))
    await cog.reminder_loop()
    # `due()` のリースだけでも一覧には残るため、再試行の予約（`next_attempt_at`）が入り
    # 次の周回の対象から外れたことまで確かめる。
    stored = await _stored(db, created.id)
    assert stored is not None and stored.next_attempt_at is not None
    assert await _due_ids(db) == []


async def test_reminder_loop_logs_a_failed_retry_bookkeeping(bot, db, caplog):
    cog = _cog(bot)
    await _create_due_reminder(db)
    cog._deliver = AsyncMock(side_effect=RuntimeError("boom"))
    original = reminders_module.reminder_service.retry_later
    reminders_module.reminder_service.retry_later = AsyncMock(side_effect=RuntimeError("boom"))
    try:
        with caplog.at_level(logging.ERROR, logger="cogs.reminders"):
            await cog.reminder_loop()
    finally:
        reminders_module.reminder_service.retry_later = original
    # 記録に失敗したことがログに残る（黙って握りつぶさない）。
    assert any("再試行時刻の保存に失敗しました" in record.getMessage() for record in caplog.records)


async def test_before_reminder_loop_waits_until_ready(bot, db):
    cog = _cog(bot)
    bot.wait_until_ready = AsyncMock()
    await cog.before_reminder_loop()
    bot.wait_until_ready.assert_awaited_once()


# --- コマンド -------------------------------------------------------------


async def test_remind_without_a_subcommand_explains_the_usage(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.remind.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "リマインダーの使い方"


async def test_set_reminder_rejects_an_unreadable_duration(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.set_reminder.callback(cog, ctx, "いつか", content="牛乳を買う")
    assert ctx.reply.await_args.kwargs["embed"].title == "時間の指定を確認してください"


async def test_set_reminder_reports_the_registration_limit(bot, db):
    cog = _cog(bot)
    original = reminders_module.reminder_service.create
    reminders_module.reminder_service.create = AsyncMock(
        side_effect=ValueError("同時に登録できるリマインダーは 25 件までです。")
    )
    try:
        ctx = _ctx(db=db)
        await cog.set_reminder.callback(cog, ctx, "10m", content="牛乳を買う")
    finally:
        reminders_module.reminder_service.create = original
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "登録できません"
    assert "25 件" in (embed.description or "")


async def test_set_reminder_registers_a_channel_reminder(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.set_reminder.callback(cog, ctx, "10m", content="牛乳を買う")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "リマインダーを登録しました"
    values = {field.name: field.value for field in embed.fields}
    assert values["通知先"] == "このチャンネル"
    assert values["内容"] == "牛乳を買う"


async def test_set_reminder_registers_a_dm_reminder(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.set_reminder.callback(cog, ctx, "1h30m", content="牛乳を買う", destination="dm")
    embed = ctx.reply.await_args.kwargs["embed"]
    values = {field.name: field.value for field in embed.fields}
    assert values["通知先"] == "DM（届かない場合はこのチャンネル）"
    # 応答の文言だけでなく、保存された行が DM になっていることまで確かめる。
    active = await reminder_service.list_active(db, USER_ID)
    assert len(active) == 1 and active[0].dm is True


async def test_list_reminders_explains_an_empty_list(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.list_reminders.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.fields[0].name == "予定なし"


async def test_list_reminders_shows_the_registered_items(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    for index in range(2):
        await reminder_service.create(
            db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content=f"用事{index}", seconds=600 + index
        )
    await cog.list_reminders.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    names = [field.name for field in embed.fields]
    assert len(names) == 2
    assert "登録数: 2 件" in (embed.description or "")
    assert any("チャンネル" in field.value for field in embed.fields)


async def test_list_reminders_splits_a_long_list_into_pages(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    for index in range(25):
        await reminder_service.create(
            db,
            guild_id=GUILD,
            channel_id=CHANNEL_ID,
            user_id=USER_ID,
            content=f"用事{index} " + "あ" * 400,
            seconds=600 + index,
        )
    await cog.list_reminders.callback(cog, ctx)
    first = ctx.reply.await_args.kwargs["embed"]
    assert "ページ" in (first.description or "")
    second = ctx.send.await_args.kwargs["embed"]
    assert "ページ" in (second.description or "")
    assert ctx.send.await_count >= 2


async def test_cancel_reports_an_unknown_number(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.cancel.callback(cog, ctx, 99)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "取り消せません"


async def test_cancel_removes_the_reminder(bot, db):
    cog = _cog(bot)
    created = await reminder_service.create(
        db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=USER_ID, content="牛乳を買う", seconds=600
    )
    ctx = _ctx(db=db)
    await cog.cancel.callback(cog, ctx, created.id)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "取り消しました"
    assert await reminder_service.list_active(db, USER_ID) == []


async def test_reminder_loop_uses_the_lease_of_an_expired_row(bot, db):
    """`due()` が拾った行だけを送る（キャンセル済みは送らない）。"""
    cog = _cog(bot)
    created = await _create_due_reminder(db)
    await reminder_service.cancel(db, created.id, USER_ID)
    channel = _channel()
    bot.get_channel = MagicMock(return_value=channel)
    await cog.reminder_loop()
    channel.send.assert_not_awaited()


def test_reminder_due_dates_are_in_the_past_for_the_loop():
    reminder = _reminder(due_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())
    assert reminder.due_datetime is not None
    assert reminder.due_datetime <= datetime.now(UTC)
