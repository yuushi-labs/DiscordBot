from __future__ import annotations

from datetime import UTC, datetime, timedelta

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
