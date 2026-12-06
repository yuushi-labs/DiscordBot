from __future__ import annotations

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
