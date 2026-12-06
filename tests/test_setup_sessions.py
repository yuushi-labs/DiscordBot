from __future__ import annotations

from services import setup_sessions


async def test_create_get_update_delete(db):
    session = await setup_sessions.create(db, message_id=10, guild_id=1, step="preset", draft={"a": 1})
    assert session.draft == {"a": 1}

    loaded = await setup_sessions.get(db, 10)
    assert loaded is not None
    assert loaded.step == "preset"

    updated = await setup_sessions.update(db, 10, step="log", draft={"b": 2})
    assert updated is not None
    assert updated.step == "log"
    assert updated.draft == {"a": 1, "b": 2}

    await setup_sessions.delete(db, 10)
    assert await setup_sessions.get(db, 10) is None


async def test_update_missing_session_returns_none(db):
    assert await setup_sessions.update(db, 999, step="log") is None


async def test_cleanup_old_removes_stale(db):
    await setup_sessions.create(db, message_id=1, guild_id=1, step="preset")
    await setup_sessions.create(db, message_id=2, guild_id=1, step="preset")
    await db.conn.execute("UPDATE setup_sessions SET updated_at = '2000-01-01T00:00:00+00:00' WHERE message_id = 1")
    await db.conn.commit()
    removed = await setup_sessions.cleanup_old(db, hours=24)
    assert removed == 1
    assert await setup_sessions.get(db, 1) is None
    assert await setup_sessions.get(db, 2) is not None


async def test_parallel_updates_merge(db):
    import asyncio

    await setup_sessions.create(db, message_id=20, guild_id=1, step="preset", draft={})
    await asyncio.gather(
        setup_sessions.update(db, 20, draft={"a": 1}),
        setup_sessions.update(db, 20, draft={"b": 2}),
        setup_sessions.update(db, 20, step="log"),
    )
    session = await setup_sessions.get(db, 20)
    assert session is not None
    assert session.draft == {"a": 1, "b": 2}
    assert session.step == "log"
