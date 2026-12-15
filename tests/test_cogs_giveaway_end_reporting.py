"""`/giveaway end` の結果表示（本当に締め切れたかを偽らない）と再抽選の境界。

`_finish()` は「締切権を取れなかった（すでに終了・延長された・行が消えた）」場合に
`None` を返す。以前はこれを「当選者 0 人で終了しました」と成功表示していたため、
自動締切や Web から先に終わっていたときに、当選者がいるのに 0 人と誤解させていた。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.giveaway import Giveaway
from services import giveaway

GUILD = 700
CHANNEL_ID = 900
MID = 123456789012345678
MID_STR = str(MID)


def _guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "テストサーバー"
    guild.me = MagicMock(spec=discord.Member)
    guild.me.id = 500
    guild.get_role.return_value = None
    return guild


def _channel(guild: MagicMock) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL_ID
    channel.name = "chat"
    channel.mention = f"<#{CHANNEL_ID}>"
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    channel.send = AsyncMock(return_value=MagicMock(id=900))
    return channel


def _wire_users(bot) -> None:
    """当選者への DM を実際の HTTP に出さない（`fetch_user` は接続できない）。"""
    user = SimpleNamespace(send=AsyncMock())
    bot.get_user = lambda _user_id: user


def _ctx(guild: MagicMock, channel: MagicMock) -> SimpleNamespace:
    author = MagicMock(spec=discord.Member)
    author.id = 1
    author.display_name = "実行者"
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        author=author,
        interaction=None,
        defer=AsyncMock(),
        reply=AsyncMock(),
    )


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


async def _create_running(db, *, message_id: int = MID) -> None:
    await giveaway.create(
        db,
        message_id=message_id,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        host_id=1,
        prize="景品",
        seconds=3600,
    )


async def test_end_reports_success_with_the_real_winner_count(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    bot.get_channel = lambda _channel_id: channel
    _wire_users(bot)
    await _create_running(db)
    await giveaway.join(db, MID, 11)
    await giveaway.join(db, MID, 12)
    ctx = _ctx(guild, channel)

    await cog.end.callback(cog, ctx, MID_STR)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "当選者: 1 人" in _text(embed)
    stored = await giveaway.get(db, MID)
    assert stored is not None and stored.ended is True


async def test_end_does_not_claim_success_when_already_finished_elsewhere(bot, db):
    """確認した直後に自動締切・Web が先に終えていた場合、成功（当選者 0 人）と偽らない。"""
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    bot.get_channel = lambda _channel_id: channel
    _wire_users(bot)
    await _create_running(db)
    await giveaway.join(db, MID, 11)

    original = giveaway.finish_and_pick

    async def _raced(db_, message_id, **kwargs):
        # `/giveaway end` の事前確認のあと、締切権を取る前に別経路が終えた状況
        await giveaway.finish(db_, message_id)
        await giveaway.save_winners(db_, message_id, [11])
        return False, [11], 1

    giveaway.finish_and_pick = _raced
    try:
        ctx = _ctx(guild, channel)
        await cog.end.callback(cog, ctx, MID_STR)
    finally:
        giveaway.finish_and_pick = original

    embed = ctx.reply.await_args.kwargs["embed"]
    text = _text(embed)
    assert "すでに終了しています" in text
    assert "当選者は 1 人" in text
    assert f"`/giveaway reroll {MID_STR}`" in text
    assert "当選者: 0 人" not in text


async def test_end_reports_error_when_the_giveaway_disappeared(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    bot.get_channel = lambda _channel_id: channel
    await _create_running(db)
    ctx = _ctx(guild, channel)

    # 読んだ直後に消えた（終了処理の前に誰かが削除した）状況
    original_finish = giveaway.finish_and_pick
    original_get = giveaway.get

    async def _vanishing_finish(db_, message_id, **kwargs):
        await giveaway.remove(db_, message_id)
        return False, [], 0

    giveaway.finish_and_pick = _vanishing_finish
    try:
        await cog.end.callback(cog, ctx, MID_STR)
    finally:
        giveaway.finish_and_pick = original_finish
        assert giveaway.get is original_get

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "終了できません" in _text(embed)


async def test_end_reports_retry_when_the_finish_is_blocked(bot, db):
    """延長直後などで締切権を取れなかった（まだ開催中に戻っている）場合は再試行を案内する。"""
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    bot.get_channel = lambda _channel_id: channel
    _wire_users(bot)
    await _create_running(db)
    ctx = _ctx(guild, channel)

    original_finish = giveaway.finish_and_pick

    async def _blocked(db_, message_id, **kwargs):
        return False, [], 0

    giveaway.finish_and_pick = _blocked
    try:
        await cog.end.callback(cog, ctx, MID_STR)
    finally:
        giveaway.finish_and_pick = original_finish

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "終了できませんでした" in _text(embed)
    stored = await giveaway.get(db, MID)
    assert stored is not None and stored.ended is False


async def test_reroll_reports_nothing_to_pick(bot, db):
    """全員が当選済みなら、再抽選できないことを伝える。"""
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    bot.get_channel = lambda _channel_id: channel
    _wire_users(bot)
    await _create_running(db)
    await giveaway.join(db, MID, 11)
    await giveaway.finish_and_pick(db, MID)
    ctx = _ctx(guild, channel)

    await cog.reroll.callback(cog, ctx, MID_STR)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "再抽選できません" in _text(embed)


async def test_reroll_reports_other_guild(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    bot.get_channel = lambda _channel_id: channel
    await giveaway.create(
        db,
        message_id=MID + 1,
        guild_id=GUILD + 1,
        channel_id=CHANNEL_ID,
        host_id=1,
        prize="景品",
        seconds=3600,
    )
    await giveaway.finish_and_pick(db, MID + 1)
    ctx = _ctx(guild, channel)

    await cog.reroll.callback(cog, ctx, str(MID + 1))

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "このサーバーの抽選ではありません" in _text(embed)


async def test_reroll_requires_an_ended_giveaway(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    bot.get_channel = lambda _channel_id: channel
    await _create_running(db)
    ctx = _ctx(guild, channel)

    await cog.reroll.callback(cog, ctx, MID_STR)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "まだ開催中です" in _text(embed)
    ctx.defer.assert_not_awaited()


async def test_end_requires_manage_guild_and_known_message_id(bot, db):
    cog: Giveaway = bot.get_cog("Giveaway")
    guild, channel = _guild(), _channel(_guild())
    channel.guild = guild
    await _create_running(db)
    ctx = _ctx(guild, channel)

    await cog.end.callback(cog, ctx, "not-a-number")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "メッセージ ID が正しくありません" in _text(embed)

    ctx.reply.reset_mock()
    await cog.end.callback(cog, ctx, str(MID + 5))
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "抽選が見つかりません" in _text(embed)


async def test_finish_is_idempotent_after_extension(db):
    """延長で期限が変わっていたら、古い期限の締切は何も変えない（当選者も上書きしない）。"""
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    await giveaway.create(
        db,
        message_id=MID + 2,
        guild_id=GUILD,
        channel_id=CHANNEL_ID,
        host_id=1,
        prize="景品",
        seconds=600,
        now=now,
    )
    await giveaway.join(db, MID + 2, 11, now=now)
    original_ends_at = (await giveaway.get(db, MID + 2)).ends_at
    await giveaway.update(db, MID + 2, extend_seconds=600)
    await giveaway.join(db, MID + 2, 12, now=now)

    finished, winners, entries = await giveaway.finish_and_pick(db, MID + 2, expected_ends_at=original_ends_at)
    assert finished is False
    assert winners == []
    assert entries == 2
    still_running = await giveaway.get(db, MID + 2)
    assert still_running is not None and still_running.ended is False
