from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services import reminders


async def test_create_and_list(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    reminder = await reminders.create(
        db,
        guild_id=1,
        channel_id=2,
        user_id=3,
        content="牛乳を買う",
        seconds=600,
        now=now,
    )
    assert reminder.due_at == (now + timedelta(minutes=10)).isoformat()
    items = await reminders.list_active(db, 3)
    assert [item.id for item in items] == [reminder.id]
    assert await reminders.list_active(db, 4) == []


async def test_content_validation_and_limit(db):
    with pytest.raises(ValueError):
        await reminders.create(db, guild_id=1, channel_id=2, user_id=3, content="  ", seconds=60)
    with pytest.raises(ValueError):
        reminders.due_iso(0)
    for index in range(reminders.MAX_ACTIVE_PER_USER):
        await reminders.create(db, guild_id=1, channel_id=2, user_id=9, content=f"n{index}", seconds=60)
    with pytest.raises(ValueError):
        await reminders.create(db, guild_id=1, channel_id=2, user_id=9, content="over", seconds=60)


async def test_due_and_mark_sent(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    await reminders.create(db, guild_id=1, channel_id=2, user_id=3, content="あとで", seconds=60, now=now)
    assert await reminders.due(db, now=now) == []
    due = await reminders.due(db, now=now + timedelta(seconds=61))
    assert len(due) == 1
    assert await reminders.mark_sent(db, due[0].id) is True
    assert await reminders.mark_sent(db, due[0].id) is False
    assert await reminders.due(db, now=now + timedelta(days=1)) == []


async def test_cancel_only_own_and_once(db):
    reminder = await reminders.create(db, guild_id=1, channel_id=2, user_id=3, content="x", seconds=60)
    assert await reminders.cancel(db, reminder.id, 4) is False
    assert await reminders.cancel(db, reminder.id, 3) is True
    assert await reminders.cancel(db, reminder.id, 3) is False
    assert await reminders.list_active(db, 3) == []


async def test_cancel_after_sent(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    reminder = await reminders.create(db, guild_id=1, channel_id=2, user_id=3, content="x", seconds=60, now=now)
    due = await reminders.due(db, now=now + timedelta(minutes=2))
    await reminders.mark_sent(db, due[0].id)
    assert await reminders.cancel(db, reminder.id, 3) is False
