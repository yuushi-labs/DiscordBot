from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from services import giveaway


async def test_create_and_get(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    item = await giveaway.create(
        db,
        message_id=1,
        guild_id=2,
        channel_id=3,
        host_id=4,
        prize="Amazon ギフト",
        seconds=3600,
        winners=2,
        now=now,
    )
    assert item.ends_at == (now + timedelta(hours=1)).isoformat()
    stored = await giveaway.get(db, 1)
    assert stored is not None
    assert stored.prize == "Amazon ギフト"
    assert stored.winners == 2


async def test_validation(db):
    with pytest.raises(ValueError):
        await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="  ", seconds=60)
    with pytest.raises(ValueError):
        await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=0)
    with pytest.raises(ValueError):
        await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=60, winners=0)


async def test_join_and_finish(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    await giveaway.create(db, message_id=1, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=60, now=now)
    assert await giveaway.join(db, 1, 10) == "joined"
    assert await giveaway.join(db, 1, 10) == "already"
    assert await giveaway.join(db, 99, 10) == "missing"
    assert await giveaway.entry_count(db, 1) == 1
    assert await giveaway.entries(db, 1) == [10]

    due = await giveaway.due(db, now=now + timedelta(minutes=2))
    assert len(due) == 1
    assert await giveaway.finish(db, 1) is True
    assert await giveaway.finish(db, 1) is False
    assert await giveaway.join(db, 1, 11) == "ended"


def test_pick_winners():
    rng = random.Random(0)
    winners = giveaway.pick_winners([1, 2, 3, 4], 2, rng=rng)
    assert len(winners) == 2
    assert len(set(winners)) == 2
    assert set(winners) <= {1, 2, 3, 4}
    assert sorted(giveaway.pick_winners([1, 2], 5)) == [1, 2]
    assert giveaway.pick_winners([], 3) == []
    assert sorted(giveaway.pick_winners([1, 1, 2], 2)) == [1, 2]


async def test_required_role_and_probability(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    item = await giveaway.create(
        db,
        message_id=5,
        guild_id=2,
        channel_id=3,
        host_id=4,
        prize="x",
        seconds=60,
        required_role_id=99,
        now=now,
    )
    assert item.required_role_id == 99
    assert giveaway.has_required_role([1, 2], item) is False
    assert giveaway.has_required_role([1, 99], item) is True
    assert giveaway.probability(4, 1) == 25.0
    assert giveaway.probability(0, 1) == 0.0
    assert giveaway.probability(2, 5) == 100.0


async def test_update_and_reroll_excludes_previous_winners(db):
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    await giveaway.create(db, message_id=6, guild_id=2, channel_id=3, host_id=4, prize="x", seconds=60, now=now)
    for user_id in (1, 2, 3):
        await giveaway.join(db, 6, user_id)

    updated = await giveaway.update(db, 6, prize="新しい景品", winners=1, extend_seconds=600, now=now)
    assert updated is not None
    assert updated.prize == "新しい景品"
    assert updated.winners == 1
    assert updated.ends_datetime == now + timedelta(minutes=11)

    await giveaway.finish(db, 6)
    winners = giveaway.pick_winners(await giveaway.entries(db, 6), 1, rng=random.Random(0))
    await giveaway.save_winners(db, 6, winners)
    rerolled = await giveaway.reroll(db, 6, rng=random.Random(1))
    assert len(rerolled) == 1
    assert rerolled[0] not in winners
    saved = await giveaway.get(db, 6)
    assert saved is not None
    assert saved.winner_ids == [*winners, *rerolled]
    second = await giveaway.reroll(db, 6, rng=random.Random(2))
    assert second
    assert second[0] not in winners and second[0] not in rerolled
    assert await giveaway.update(db, 6, prize="y") is None
