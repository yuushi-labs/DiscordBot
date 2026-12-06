from __future__ import annotations

from services import detections


async def test_record_and_get(db):
    detection_id = await detections.record(
        db,
        guild_id=1,
        user_id=2,
        rule="invite",
        heat=5.0,
        action="delete",
        dry_run=True,
        channel_id=10,
        message_id=20,
    )
    detection = await detections.get(db, detection_id)
    assert detection is not None
    assert detection.rule == "invite"
    assert detection.heat == 5.0
    assert detection.dry_run is True
    assert detection.released_at is None


async def test_mark_released_only_once(db):
    detection_id = await detections.record(
        db, guild_id=1, user_id=2, rule="emoji", heat=2.0, action="warn", dry_run=False
    )
    assert await detections.mark_released(db, detection_id, 99) is True
    detection = await detections.get(db, detection_id)
    assert detection.released_at is not None
    assert detection.released_by == 99
    assert await detections.mark_released(db, detection_id, 100) is False


async def test_recent(db):
    for index in range(3):
        await detections.record(db, guild_id=1, user_id=index, rule="link", heat=1.0, action="delete", dry_run=False)
    recent = await detections.recent(db, 1)
    assert len(recent) == 3
