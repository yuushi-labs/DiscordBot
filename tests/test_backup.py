from __future__ import annotations

from services import backup


async def test_create_list_and_latest(db):
    first = await backup.create_snapshot(db, guild_id=1, payload={"name": "first"})
    second = await backup.create_snapshot(db, guild_id=1, payload={"name": "second"})
    assert first < second

    snapshots = await backup.list_snapshots(db, 1)
    assert len(snapshots) == 2
    latest = await backup.latest(db, 1)
    assert latest is not None
    assert latest.id == second
    assert latest.payload == {"name": "second"}


async def test_latest_none_for_unknown_guild(db):
    assert await backup.latest(db, 123) is None
