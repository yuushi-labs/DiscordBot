from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.giveaway import Giveaway
from services import giveaway


async def test_create_and_get(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    item = await giveaway.create(
        db,
        message_id=1,
        guild_id=2,
        channel_id=3,
        host_id=4,
        prize="Amazon ギフト",
        seconds=3600,
        winners=2,
        now=now,
    )
    assert item.ends_at == (now + timedelta(hours=1)).isoformat()
    stored = await giveaway.get(db, 1)
    assert stored is not None
    assert stored.prize == "Amazon ギフト"
    assert stored.winners == 2


async def test_validation(db):
    with pytest.raises(ValueError):
        await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="  ", seconds=60)
    with pytest.raises(ValueError):
        await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=0)
    with pytest.raises(ValueError):
        await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=60, winners=0)


async def test_join_and_finish(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=60, now=now)
    assert await giveaway.join(db, 1, 10, now=now) == "joined"
    assert await giveaway.join(db, 1, 10, now=now) == "already"
    assert await giveaway.join(db, 99, 10) == "missing"
    assert await giveaway.entry_count(db, 1) == 1
    assert await giveaway.entries(db, 1) == [10]

    due = await giveaway.due(db, now=now + timedelta(minutes=2))
    assert len(due) == 1
    assert await giveaway.finish(db, 1) is True
    assert await giveaway.finish(db, 1) is False
    assert await giveaway.join(db, 1, 11, now=now) == "ended"


async def test_leave_cancels_entry_and_updates_count(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    await giveaway.create(db, message_id=7, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=600, now=now)
    assert await giveaway.join(db, 7, 10, now=now) == "joined"
    assert await giveaway.join(db, 7, 11, now=now) == "joined"
    assert await giveaway.entry_count(db, 7) == 2

    # 間違えて参加した人はワンタップで辞退でき、当選確率の元になる人数も減る。
    assert await giveaway.leave(db, 7, 10, now=now) == "left"
    assert await giveaway.entry_count(db, 7) == 1
    assert await giveaway.entries(db, 7) == [11]
    assert await giveaway.leave(db, 7, 10, now=now) == "not_joined"
    assert await giveaway.leave(db, 7, 99, now=now) == "not_joined"
    assert await giveaway.leave(db, 999, 10) == "missing"

    # 辞退したあと、もう一度参加できる。
    assert await giveaway.join(db, 7, 10, now=now) == "joined"
    assert await giveaway.entry_count(db, 7) == 2

    await giveaway.finish(db, 7)
    assert await giveaway.leave(db, 7, 10, now=now) == "ended"
    assert await giveaway.entry_count(db, 7) == 2


async def test_refresh_message_updates_entry_count_and_buttons():
    """参加・辞退のたびに元の抽選メッセージの Embed を即時更新する。"""
    from cogs.giveaway import GiveawayView, refresh_giveaway_message

    item = giveaway.Giveaway(
        message_id=1,
        guild_id=2,
        channel_id=3,
        host_id=4,
        prize="景品",
        winners=1,
        ends_at=datetime(2026, 12, 7, 0, 0, tzinfo=UTC).isoformat(),
        created_at="2026-12-06T00:00:00+00:00",
    )

    class FakeMessage:
        id = 1
        guild = None

        def __init__(self) -> None:
            self.edited: dict | None = None

        async def edit(self, **kwargs) -> None:
            self.edited = kwargs

    class FakeChannel:
        def __init__(self, message: FakeMessage) -> None:
            self.message = message

        async def fetch_message(self, message_id: int) -> FakeMessage:
            return self.message

    class FakeClient:
        def __init__(self, channel: FakeChannel) -> None:
            self.channel = channel

        def get_channel(self, channel_id: int) -> FakeChannel:
            return self.channel

    message = FakeMessage()
    assert await refresh_giveaway_message(FakeClient(FakeChannel(message)), item, entries=3) is True  # type: ignore[arg-type]
    assert message.edited is not None
    assert isinstance(message.edited["view"], GiveawayView)
    embed = message.edited["embed"]
    assert any(field.value == "3 人" for field in embed.fields)

    # 締切後は参加ボタンを外す。
    item.ended = True
    await refresh_giveaway_message(FakeClient(FakeChannel(message)), item, entries=3)  # type: ignore[arg-type]
    assert message.edited is not None
    assert message.edited["view"] is None


def test_pick_winners():
    rng = random.Random(0)
    winners = giveaway.pick_winners([1, 2, 3, 4], 2, rng=rng)
    assert len(winners) == 2
    assert len(set(winners)) == 2
    assert set(winners) <= {1, 2, 3, 4}
    assert sorted(giveaway.pick_winners([1, 2], 5)) == [1, 2]
    assert giveaway.pick_winners([], 3) == []
    assert sorted(giveaway.pick_winners([1, 1, 2], 2)) == [1, 2]


async def test_required_role_and_probability(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    item = await giveaway.create(
        db,
        message_id=5,
        guild_id=2,
        channel_id=3,
        host_id=4,
        prize="x",
        seconds=60,
        required_role_id=99,
        now=now,
    )
    assert item.required_role_id == 99
    assert giveaway.has_required_role([1, 2], item) is False
    assert giveaway.has_required_role([1, 99], item) is True
    assert giveaway.probability(4, 1) == 25.0
    assert giveaway.probability(0, 1) == 0.0
    assert giveaway.probability(2, 5) == 100.0


async def test_update_and_reroll_excludes_previous_winners(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    await giveaway.create(db, message_id=6, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=60, now=now)
    for user_id in (1, 2, 3):
        await giveaway.join(db, 6, user_id, now=now)

    updated = await giveaway.update(db, 6, prize="新しい景品", winners=1, extend_seconds=600, now=now)
    assert updated is not None
    assert updated.prize == "新しい景品"
    assert updated.winners == 1
    assert updated.ends_datetime == now + timedelta(minutes=11)

    await giveaway.finish(db, 6)
    winners = giveaway.pick_winners(await giveaway.entries(db, 6), 1, rng=random.Random(0))
    await giveaway.save_winners(db, 6, winners)
    rerolled = await giveaway.reroll(db, 6, rng=random.Random(1))
    assert len(rerolled) == 1
    assert rerolled[0] not in winners
    saved = await giveaway.get(db, 6)
    assert saved is not None
    assert saved.winner_ids == [*winners, *rerolled]
    second = await giveaway.reroll(db, 6, rng=random.Random(2))
    assert second
    assert second[0] not in winners and second[0] not in rerolled
    assert await giveaway.update(db, 6, prize="y") is None


# --------------------------------------------------------------------------- #
# Web からの開始・編集（所属ギルド・権限・失敗時の後始末）
# --------------------------------------------------------------------------- #
GUILD = 2
CHANNEL_ID = 3


def _guild(guild_id: int = GUILD) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "テストサーバー"
    guild.me = MagicMock(spec=discord.Member)
    guild.me.id = 500
    guild.get_role.return_value = None
    return guild


def _channel(
    guild: MagicMock, *, view: bool = True, send: bool = True, embed: bool = True, message: MagicMock | None = None
) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL_ID
    channel.name = "chat"
    channel.mention = f"<#{CHANNEL_ID}>"
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=view, send_messages=send, embed_links=embed)
    sent = message or MagicMock()
    sent.id = 900
    if message is None:
        sent.edit = AsyncMock()
        sent.delete = AsyncMock()
    channel.send = AsyncMock(return_value=sent)
    channel.permissions_for.side_effect = None
    return channel


def _member(member_id: int = 1) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    return member


def _wire(bot, guild: MagicMock, channel: MagicMock) -> None:
    bot.get_guild = lambda _guild_id: guild
    bot.get_channel = lambda _channel_id: channel


async def test_web_create_rejects_a_channel_from_another_guild(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    other_guild = _guild(999)
    channel = _channel(other_guild)
    _wire(bot, guild, channel)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=1, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is False
    assert "このサーバー" in result["reason"]
    channel.send.assert_not_awaited()
    assert await giveaway.get(db, 900) is None


async def test_web_create_rejects_a_member_who_cannot_see_the_channel(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    channel = _channel(guild)
    channel.permissions_for.side_effect = lambda member: SimpleNamespace(
        view_channel=member is guild.me, send_messages=True, embed_links=True
    )
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=1, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is False
    assert "権限がありません" in result["reason"]
    channel.send.assert_not_awaited()


async def test_web_create_rolls_back_when_the_final_edit_fails(bot, db):
    """描画に失敗したら登録と準備中の投稿を取り消す（生きている抽選を残さない）。"""
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    message = MagicMock()
    message.id = 900
    message.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    message.delete = AsyncMock()
    channel = _channel(guild, message=message)
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=1, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is False
    assert "投稿に失敗" in result["reason"]
    assert await giveaway.get(db, 900) is None, "DB の抽選を残さない"
    message.delete.assert_awaited_once()


async def test_web_create_accepts_a_channel_in_the_guild(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    channel = _channel(guild)
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=2, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is True
    stored = await giveaway.get(db, result["message_id"])
    assert stored is not None and stored.guild_id == GUILD and stored.winners == 2


async def test_web_edit_reports_when_the_message_cannot_be_updated(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    await giveaway.create(
        db, message_id=900, guild_id=GUILD, channel_id=CHANNEL_ID, host_id=1, prize="景品", seconds=3600
    )
    bot.get_channel = lambda _channel_id: None

    result = await cog.web_edit(GUILD, 900, prize="新しい景品")

    assert result["ok"] is True
    assert result["applied"] is False, "Discord の表示を更新できなかったことを伝える"
    stored = await giveaway.get(db, 900)
    assert stored is not None and stored.prize == "新しい景品"


# --------------------------------------------------------------------------- #
# 準備中（開催前）の登録・有効化と、失敗したときの孤児
# --------------------------------------------------------------------------- #
async def test_prepared_giveaway_is_not_due_until_activated(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    prepared = await giveaway.create(
        db, message_id=950, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=60, now=now, ended=True
    )
    assert prepared.ended is True
    # 描画に失敗したまま終わっても、締切処理の対象（0 人当選の結果）にならない。
    assert await giveaway.due(db, now=now + timedelta(minutes=5)) == []
    assert await giveaway.join(db, 950, 10, now=now) == "ended"

    assert await giveaway.activate(db, 950) is True
    due = await giveaway.due(db, now=now + timedelta(minutes=5))
    assert [row.message_id for row in due] == [950]
    # 開催中に戻す処理は 1 回だけ（終了済みの抽選を再び開催中にしない）。
    assert await giveaway.activate(db, 950) is False
    assert await giveaway.activate(db, 12345) is False


async def test_web_create_leaves_no_active_orphan_when_the_db_removal_fails(bot, db, monkeypatch):
    """DB の削除に失敗しても、あとから 0 人当選の締切が走る有効な孤児を残さない。"""
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    message = MagicMock()
    message.id = 900
    message.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    message.delete = AsyncMock()
    channel = _channel(guild, message=message)
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)

    async def broken_remove(_db, _message_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(giveaway, "remove", broken_remove)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=1, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is False
    assert "投稿に失敗" in result["reason"]
    stored = await giveaway.get(db, 900)
    assert stored is None or stored.ended is True, "開催中の孤児を残さない"
    assert [row.message_id for row in await giveaway.due(db, now=datetime.now(UTC) + timedelta(days=1))] == []
    message.delete.assert_awaited_once()


async def test_web_create_requires_embed_links_from_the_actor(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    channel = _channel(guild)
    channel.permissions_for.side_effect = lambda member: SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=member is guild.me
    )
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=1, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is False
    assert "実行者" in result["reason"] and "埋め込みリンク" in result["reason"]
    channel.send.assert_not_awaited()
    assert await giveaway.get(db, 900) is None


async def test_web_create_requires_embed_links_from_the_bot(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    channel = _channel(guild)
    channel.permissions_for.side_effect = lambda member: SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=member is not guild.me
    )
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=1, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is False
    assert "Bot" in result["reason"] and "埋め込みリンク" in result["reason"]
    channel.send.assert_not_awaited()


def _start_ctx(guild: MagicMock, channel: MagicMock) -> SimpleNamespace:
    author = _member()
    author.display_name = "実行者"
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        author=author,
        defer=AsyncMock(),
        reply=AsyncMock(),
    )


async def test_start_command_reports_embed_permission_shortage(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    channel = _channel(guild)
    channel.permissions_for.side_effect = lambda member: SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=member is guild.me
    )
    _wire(bot, guild, channel)
    ctx = _start_ctx(guild, channel)

    await cog.start.callback(cog, ctx, "30m", "景品", 1)

    channel.send.assert_not_awaited()
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "あなた" in embed.description and "埋め込みリンク" in embed.description


async def test_start_command_activates_the_giveaway_after_the_draw(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    channel = _channel(guild)
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)
    ctx = _start_ctx(guild, channel)

    await cog.start.callback(cog, ctx, "30m", "景品", 2)

    sent = channel.send.return_value
    stored = await giveaway.get(db, sent.id)
    assert stored is not None
    assert stored.ended is False, "描画に成功した抽選だけを開催中にする"
    assert stored.winners == 2
    assert sent.edit.await_args.kwargs["embed"].description.startswith("🟢 参加受付中")


async def test_start_command_leaves_no_active_orphan_when_the_draw_fails(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    message = MagicMock()
    message.id = 901
    message.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    message.delete = AsyncMock()
    channel = _channel(guild, message=message)
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)
    ctx = _start_ctx(guild, channel)

    await cog.start.callback(cog, ctx, "30m", "景品", 1)

    assert "投稿に失敗" in ctx.reply.await_args.kwargs["embed"].description
    stored = await giveaway.get(db, 901)
    assert stored is None, "描画に失敗した登録を取り消す"
    message.delete.assert_awaited_once()


async def test_web_create_discards_when_the_activation_fails(bot, db, monkeypatch):
    """描画後の有効化が失敗しても、開催中表示のまま使えない抽選を残さない。"""
    cog: Giveaway = bot.get_cog("Giveaway")
    guild = _guild()
    channel = _channel(guild)
    guild.get_member.return_value = _member()
    _wire(bot, guild, channel)

    async def broken_activate(_db, _message_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(giveaway, "activate", broken_activate)

    result = await cog.web_create(
        GUILD, channel_id=CHANNEL_ID, prize="景品", winners=1, seconds=3600, actor_id=1, actor_name="実行者"
    )

    assert result["ok"] is False
    assert await giveaway.get(db, 900) is None, "有効化できなかった登録を取り消す"
    channel.send.return_value.delete.assert_awaited_once()
