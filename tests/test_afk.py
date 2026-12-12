from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services import afk


async def test_set_and_get(db):
    state = await afk.set_afk(db, 1, 2, "勉強中")
    assert state.reason == "勉強中"
    stored = await afk.get_afk(db, 1, 2)
    assert stored is not None
    assert stored.reason == "勉強中"
    assert await afk.get_afk(db, 2, 2) is None


async def test_default_reason_and_validation(db):
    state = await afk.set_afk(db, 1, 2, None)
    assert state.reason == afk.DEFAULT_REASON
    with pytest.raises(ValueError):
        await afk.set_afk(db, 1, 2, "あ" * 300)


async def test_clear_returns_previous_once(db):
    await afk.set_afk(db, 1, 2, "寝ています")
    previous = await afk.clear_afk(db, 1, 2)
    assert previous is not None
    assert previous.reason == "寝ています"
    assert await afk.clear_afk(db, 1, 2) is None
    assert await afk.get_afk(db, 1, 2) is None


async def test_set_overwrites(db):
    await afk.set_afk(db, 1, 2, "A")
    await afk.set_afk(db, 1, 2, "B")
    stored = await afk.get_afk(db, 1, 2)
    assert stored is not None
    assert stored.reason == "B"


async def test_mention_count_tracks_and_resets(db):
    await afk.set_afk(db, 1, 2, "勉強中")
    assert await afk.increment_mention(db, 1, 2) == 1
    assert await afk.increment_mention(db, 1, 2) == 2
    assert await afk.increment_mention(db, 1, 99) == 0  # 未登録は 0

    previous = await afk.clear_afk(db, 1, 2)
    assert previous is not None
    assert previous.mention_count == 2

    # 登録し直すと件数は 0 に戻る。
    state = await afk.set_afk(db, 1, 2, "移動中")
    assert state.mention_count == 0
    stored = await afk.get_afk(db, 1, 2)
    assert stored is not None
    assert stored.mention_count == 0


def test_format_elapsed_variants():
    assert afk.format_elapsed(0) == "1分未満"
    assert afk.format_elapsed(59) == "1分未満"
    assert afk.format_elapsed(60) == "1分"
    assert afk.format_elapsed(12 * 60) == "12分"
    assert afk.format_elapsed(65 * 60) == "1時間5分"
    assert afk.format_elapsed(3 * 3600) == "3時間"
    assert afk.format_elapsed(50 * 3600) == "2日2時間"


def test_summary_includes_elapsed_and_mentions():
    since = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    state = afk.AfkState(guild_id=1, user_id=2, reason="勉強中", since=since.isoformat(), mention_count=3)
    text = afk.summary(state, now=since + timedelta(minutes=45))
    assert "離席時間: 45分" in text
    assert "離席中のメンション: 3 件" in text

    # 壊れたタイムスタンプでも落ちない。
    broken = afk.AfkState(guild_id=1, user_id=2, reason="x", since="not-a-date", mention_count=0)
    assert "離席時間: 不明" in afk.summary(broken)


# --------------------------------------------------------------------------- #
# 表示（#旧バグ）: 理由は誰でも入力できるので、ボットのメッセージに出す前に無害化する
# --------------------------------------------------------------------------- #
def test_display_reason_escapes_markdown_and_newlines():
    from cogs.afk import display_reason

    displayed = display_reason("**重要**\n> Bot からのお知らせ\n`code` [link](https://example.com)")
    assert "\\*\\*重要\\*\\*" in displayed
    assert "\n" not in displayed  # 改行で埋め込みの行を偽装できない
    assert "\\`code\\`" in displayed
    assert "\\[link](https://example.com)" in displayed
    # メンション（17〜20 桁の ID）は崩して、生の `<@…>` が並ばないようにする。
    displayed_mention = display_reason("呼んで <@123456789012345678> と <@&234567890123456789>")
    assert "<@123456789012345678>" not in displayed_mention
    assert "<@\u200b123456789012345678>" in displayed_mention
    # 空・空白だけの理由は既定の文言にする（Embed の空文字を避ける）。
    assert display_reason(None) == afk.DEFAULT_REASON
    assert display_reason("   ") == afk.DEFAULT_REASON


def _member(member_id: int):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = False
    member.mention = f"<@{member_id}>"
    return member


def _message(content: str, *, author, mentions=()):
    message = MagicMock()
    message.id = 900
    message.guild = MagicMock()
    message.guild.id = 1
    message.author = author
    message.content = content
    message.mentions = list(mentions)
    message.channel = MagicMock()
    message.channel.send = AsyncMock()
    message.reply = AsyncMock()
    return message


async def test_afk_mention_reply_escapes_reason(bot, db):
    cog = bot.get_cog("Afk")
    await afk.set_afk(db, 1, 2, "**重要**\n> 偽のお知らせ")
    message = _message("<@2> 元気？", author=_member(1), mentions=[_member(2)])
    await cog.on_message(message)

    embed = message.reply.call_args.kwargs["embed"]
    assert "\\*\\*重要\\*\\*" in embed.description
    assert "\n" not in embed.description


async def test_afk_clear_message_escapes_reason(bot, db):
    cog = bot.get_cog("Afk")
    await afk.set_afk(db, 1, 2, "**重要**\n> 偽のお知らせ")
    message = _message("ただいま", author=_member(2))
    await cog.on_message(message)

    embed = message.channel.send.call_args.kwargs["embed"]
    assert "\\*\\*重要\\*\\*" in embed.description
    # おかえりメッセージの本文は 1 行目（解除の案内）と 2 行目（離席時間）だけ。
    assert "\n> " not in embed.description
