"""投票ボタンの失敗時の応答・リマインダー一覧の上限・配信のフォールバック。

- 投票のボタンは `defer()` したあとに DB／表示更新をする。そこで例外が出ても
  「アプリが応答しませんでした」にせず、日本語のエラー（または記録済みの成功）を返す。
- `/remind list` は最大 25 件・1 件 500 文字まで登録できる。Embed の上限
  （1 フィールド 1024 文字・25 フィールド・全体 6000 文字）に収まるようページ分けする。
- リマインダーの DM が送れないときはチャンネルへ切り替え、どちらも失敗したら再試行に回す。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import polls as polls_cog
from cogs import reminders as reminders_cog
from services import polls as poll_service
from services import reminders as reminder_service

GUILD = 700
CHANNEL_ID = 800
MESSAGE_ID = 123456789012345678


def _member(member_id: int = 1) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.guild_permissions = discord.Permissions(administrator=True)
    member.roles = []
    return member


def _interaction(bot, *, user=None, message_id: int = MESSAGE_ID) -> SimpleNamespace:
    return SimpleNamespace(
        client=bot,
        user=user or _member(),
        guild=SimpleNamespace(id=GUILD),
        guild_id=GUILD,
        channel=SimpleNamespace(id=CHANNEL_ID, mention=f"<#{CHANNEL_ID}>"),
        message=SimpleNamespace(id=message_id, edit=AsyncMock()),
        data={"custom_id": "poll:vote:a"},
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=lambda: False,
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _assert_embed_within_limits(embed: discord.Embed) -> None:
    assert len(embed.title or "") <= 256
    assert len(embed.description or "") <= 4096
    assert len(embed.fields) <= 25
    total = len(embed.title or "") + len(embed.description or "")
    for field in embed.fields:
        assert len(field.name) <= 256
        assert len(field.value) <= 1024, field.name
        total += len(field.name) + len(field.value)
    assert total <= 6000, total


# --------------------------------------------------------------------------- #
# 投票（ボタン）
# --------------------------------------------------------------------------- #
async def _create_poll(db, *, multiple: bool = False, anonymous: bool = False) -> poll_service.Poll:
    return await poll_service.create(
        db,
        message_id=MESSAGE_ID,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        author_id=1,
        title="昼ごはん",
        options=poll_service.parse_options("ラーメン|カレー|パン"),
        multiple=multiple,
        anonymous=anonymous,
    )


async def test_vote_records_and_updates_display(bot, db):
    await _create_poll(db)
    view = polls_cog.PollView()
    interaction = _interaction(bot)

    await view.vote(interaction)

    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_awaited_once()
    interaction.followup.send.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "受け付けました" in _text(embed)
    assert await poll_service.votes_of(db, MESSAGE_ID, 1) == ["a"]


async def test_vote_answers_in_japanese_when_the_database_fails(bot, db, monkeypatch):
    await _create_poll(db)
    view = polls_cog.PollView()
    interaction = _interaction(bot)

    async def _boom(*args, **kwargs):
        raise RuntimeError("db is locked")

    monkeypatch.setattr(poll_service, "toggle_vote", _boom)

    await view.vote(interaction)  # 例外を外に出さない

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.color == discord.Color.red()
    assert "時間をおいて" in _text(embed)
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True


async def test_vote_still_reports_success_when_only_the_display_update_fails(bot, db):
    await _create_poll(db)
    view = polls_cog.PollView()
    interaction = _interaction(bot)
    interaction.edit_original_response.side_effect = discord.HTTPException(
        SimpleNamespace(status=404, reason="Not Found"), "unknown message"
    )

    await view.vote(interaction)

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "受け付けました" in _text(embed)
    # 票は記録されている
    assert await poll_service.votes_of(db, MESSAGE_ID, 1) == ["a"]


async def test_vote_on_ended_poll_is_refused(bot, db):
    await _create_poll(db)
    await poll_service.end(db, MESSAGE_ID)
    view = polls_cog.PollView()
    interaction = _interaction(bot)

    await view.vote(interaction)

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "締め切られています" in _text(embed)


async def test_vote_for_unknown_option_is_refused(bot, db):
    await _create_poll(db)
    view = polls_cog.PollView()
    interaction = _interaction(bot)
    interaction.data = {"custom_id": "poll:vote:z"}

    await view.vote(interaction)

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "その選択肢は存在しません" in _text(embed)


async def test_reset_votes_answers_in_japanese_when_the_database_fails(bot, db, monkeypatch):
    await _create_poll(db)
    await poll_service.toggle_vote(db, MESSAGE_ID, 1, "a")
    view = polls_cog.PollView()
    interaction = _interaction(bot)

    async def _boom(*args, **kwargs):
        raise RuntimeError("db is locked")

    monkeypatch.setattr(poll_service, "clear_votes", _boom)

    await view.reset_votes(interaction)

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.color == discord.Color.red()
    assert "取り消せません" in _text(embed)


async def test_reset_votes_without_a_vote_says_so(bot, db):
    await _create_poll(db)
    view = polls_cog.PollView()
    interaction = _interaction(bot)

    await view.reset_votes(interaction)

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "まだ投票していません" in _text(embed)


async def test_end_poll_by_other_member_without_permissions_is_refused(bot, db):
    await _create_poll(db)
    view = polls_cog.PollView()
    unprivileged = _member(member_id=5)
    unprivileged.guild_permissions = discord.Permissions.none()
    interaction = _interaction(bot, user=unprivileged)

    await view.end_poll(interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "権限がありません" in _text(embed)
    interaction.response.defer.assert_not_awaited()


async def test_end_poll_keeps_every_poll_embed_within_limits(bot, db):
    await _create_poll(db, anonymous=False)
    for user_id in range(1, 40):
        await poll_service.toggle_vote(db, MESSAGE_ID, user_id, "a")
    view = polls_cog.PollView()
    interaction = _interaction(bot)

    await view.end_poll(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    _assert_embed_within_limits(embed)
    assert embed.fields
    assert embed.footer.text.startswith("投票者数: 39 人")


# --------------------------------------------------------------------------- #
# リマインダー
# --------------------------------------------------------------------------- #
def _ctx(*, user_id: int = 1) -> SimpleNamespace:
    author = MagicMock(spec=discord.Member)
    author.id = user_id
    author.display_name = "実行者"
    return SimpleNamespace(
        guild=SimpleNamespace(id=GUILD),
        channel=SimpleNamespace(id=CHANNEL_ID),
        author=author,
        bot=SimpleNamespace(db=None),
        interaction=None,
        reply=AsyncMock(),
        send=AsyncMock(),
    )


async def test_list_reminders_pages_long_content_within_embed_limits(bot, db):
    cog: reminders_cog.Reminders = bot.get_cog("Reminders")
    for index in range(reminder_service.MAX_ACTIVE_PER_USER):
        await reminder_service.create(
            db,
            guild_id=GUILD,
            channel_id=CHANNEL_ID,
            user_id=1,
            content=f"{index:02d}" + "あ" * (reminder_service.MAX_CONTENT - 2),
            seconds=3600,
        )
    ctx = _ctx()

    await cog.list_reminders.callback(cog, ctx)

    embeds: list[discord.Embed] = [call.kwargs["embed"] for call in ctx.reply.await_args_list]
    embeds += [call.kwargs["embed"] for call in ctx.send.await_args_list]
    assert embeds, "一覧が返っていない"
    for embed in embeds:
        _assert_embed_within_limits(embed)
    joined = "\n".join(_text(embed) for embed in embeds)
    for index in range(reminder_service.MAX_ACTIVE_PER_USER):
        assert f"#{index + 1}" in joined, index
    assert "ページ)" in joined or "登録数: 25 件" in joined


async def test_list_reminders_without_items_explains_how_to_add(bot, db):
    cog: reminders_cog.Reminders = bot.get_cog("Reminders")
    ctx = _ctx()

    await cog.list_reminders.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "予定なし" in _text(embed)


def _bot_for_delivery(db, *, channel):
    bot = SimpleNamespace(
        db=db,
        get_user=lambda user_id: (_ for _ in ()).throw(discord.NotFound(SimpleNamespace(status=404, reason="x"), "no")),
        fetch_user=AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="x"), "no")),
        get_channel=lambda channel_id: channel,
        fetch_channel=AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="x"), "no")),
    )
    return bot


async def test_deliver_falls_back_to_the_channel_when_dm_fails(db):
    reminder = await reminder_service.create(
        db,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        user_id=1,
        content="@everyone の本文 <@2>",
        seconds=60,
        dm=True,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock(return_value=MagicMock(id=555))
    cog = reminders_cog.Reminders(_bot_for_delivery(db, channel=channel))

    await cog._deliver(reminder)

    assert channel.send.await_args is not None
    sent = channel.send.await_args.kwargs
    # メンションは登録者本人だけを許可する（本文中の @everyone・他人は飛ばさない）
    allowed = sent["allowed_mentions"]
    assert allowed.everyone is False
    assert allowed.roles is False
    assert [user.id for user in allowed.users] == [1]
    stored = await reminder_service.get_by_message(db, 555)
    assert stored is not None and stored.dm is True


async def test_deliver_schedules_a_retry_when_the_channel_is_forbidden(db):
    reminder = await reminder_service.create(
        db,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        user_id=1,
        content="x",
        seconds=60,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no"))
    cog = reminders_cog.Reminders(_bot_for_delivery(db, channel=channel))

    await cog._deliver(reminder)
    # 送信済みにはせず、再試行待ちの時刻と回数が入る（次の周期で拾い直せる）
    active = await reminder_service.list_active(db, 1)
    assert [item.id for item in active] == [reminder.id]
    assert active[0].retry_count == 1
    assert active[0].next_attempt_at is not None
    assert active[0].sent_at is None
    # すぐには再送しない（待ち時間の間は due に出ない）
    assert await reminder_service.due(db, now=datetime.now(UTC)) == []


async def test_snooze_and_complete_are_owner_only(bot, db):
    reminder = await reminder_service.create(
        db,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        user_id=1,
        content="牛乳",
        seconds=60,
    )
    await reminder_service.mark_sent(db, reminder.id, 4321)
    view = reminders_cog.ReminderActionsView()
    other = _interaction(bot, user=_member(member_id=9), message_id=4321)

    await view.complete(other)

    embed = other.response.send_message.await_args.kwargs["embed"]
    assert "本人だけ" in _text(embed)
    stored = await reminder_service.get_by_message(db, 4321)
    assert stored is not None and stored.completed_at is None


async def test_snooze_creates_a_new_reminder_for_the_owner(bot, db):
    reminder = await reminder_service.create(
        db,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        user_id=1,
        content="牛乳",
        seconds=60,
    )
    await reminder_service.mark_sent(db, reminder.id, 4321)
    view = reminders_cog.ReminderActionsView()
    interaction = _interaction(bot, user=_member(member_id=1), message_id=4321)

    await view.snooze_short(interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "10 分後に再通知" in _text(embed)
    active = await reminder_service.list_active(db, 1)
    # 元の通知はスヌーズ済みとして終了し、再通知の 1 件だけが残る
    assert len(active) == 1
    assert active[0].id != reminder.id
    assert active[0].content == "牛乳"
