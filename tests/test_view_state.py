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


async def test_claim_is_exclusive(db):
    import asyncio

    await view_state.save(db, message_id=5, guild_id=1, kind="ban_confirm", payload={"user_id": 9})
    results = await asyncio.gather(
        view_state.claim(db, 5, "ban_confirm"),
        view_state.claim(db, 5, "ban_confirm"),
    )
    claimed = [state for state in results if state is not None]
    assert len(claimed) == 1
    assert claimed[0].payload["status"] == "executing"

    # 実行中はキャンセルできない。
    assert await view_state.claim(db, 5, "ban_confirm", status="canceled") is None
    # 失敗時は pending に戻して再試行できる。
    assert await view_state.release_claim(db, 5) is True
    assert (await view_state.claim(db, 5, "ban_confirm", status="canceled")) is not None


async def test_claim_rejects_wrong_kind(db):
    await view_state.save(db, message_id=6, guild_id=1, kind="kick_confirm", payload={})
    assert await view_state.claim(db, 6, "ban_confirm") is None
