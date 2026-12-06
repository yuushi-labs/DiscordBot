from __future__ import annotations

from datetime import datetime

from services import moderation


async def test_record_and_history_order(db):
    first = await moderation.record(
        db, guild_id=1, user_id=2, moderator_id=3, action=moderation.ACTION_WARN, reason="1 回目"
    )
    second = await moderation.record(
        db, guild_id=1, user_id=2, moderator_id=3, action=moderation.ACTION_TIMEOUT, reason="2 回目"
    )
    assert first < second
    history = await moderation.history_for_user(db, 1, 2)
    assert [record.id for record in history] == [second, first]
    assert history[0].action == moderation.ACTION_TIMEOUT
    assert history[0].reason == "2 回目"


async def test_history_is_scoped_to_guild_and_user(db):
    await moderation.record(db, guild_id=1, user_id=2, moderator_id=3, action=moderation.ACTION_WARN)
    await moderation.record(db, guild_id=2, user_id=2, moderator_id=3, action=moderation.ACTION_WARN)
    await moderation.record(db, guild_id=1, user_id=99, moderator_id=3, action=moderation.ACTION_WARN)
    assert len(await moderation.history_for_user(db, 1, 2)) == 1
    assert len(await moderation.recent(db, 1)) == 2


def test_timeout_clamp_to_28_days():
    max_seconds = 28 * 24 * 60 * 60
    assert moderation.clamp_timeout_seconds(10**9) == max_seconds
    assert moderation.clamp_timeout_minutes(10**9) == max_seconds // 60
    assert moderation.clamp_timeout_seconds(-5) == 0


def test_expiry_after_is_future():
    expires = datetime.fromisoformat(moderation.expiry_after(60))
    assert expires > datetime.fromisoformat(moderation.expiry_after(0))


async def test_enforced_actions(db):
    await moderation.record(db, guild_id=1, user_id=2, moderator_id=None, action=moderation.ACTION_WARN)
    await moderation.record(db, guild_id=1, user_id=2, moderator_id=None, action=moderation.ACTION_TIMEOUT)
    assert await moderation.enforced_actions(db, 1, 2) == {"warn", "timeout"}
    assert await moderation.enforced_actions(db, 1, 3) == set()
