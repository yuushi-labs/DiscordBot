from __future__ import annotations

from services import view_state


async def test_save_get_overwrite_delete(db):
    await view_state.save(db, message_id=1, guild_id=2, kind="ban_confirm", payload={"user_id": 5})
    state = await view_state.get(db, 1)
    assert state is not None
    assert state.kind == "ban_confirm"
    assert state.payload == {"user_id": 5}

    await view_state.save(db, message_id=1, guild_id=2, kind="ban_confirm", payload={"user_id": 6})
    state = await view_state.get(db, 1)
    assert state is not None
    assert state.payload == {"user_id": 6}

    await view_state.delete(db, 1)
    assert await view_state.get(db, 1) is None


async def test_latest_by_kind(db):
    await view_state.save(db, message_id=1, guild_id=1, kind="panic_panel", payload={"v": 1})
    await view_state.save(db, message_id=2, guild_id=1, kind="detection_alert", payload={"v": 2})
    latest = await view_state.latest_by_kind(db, 1, "panic_panel")
    assert latest is not None
    assert latest.message_id == 1
    assert await view_state.latest_by_kind(db, 1, "missing") is None
