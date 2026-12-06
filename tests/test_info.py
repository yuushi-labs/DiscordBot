from __future__ import annotations

from services import info, moderation


async def test_db_latency_is_non_negative(db):
    value = await info.db_latency_ms(db)
    assert value >= 0


async def test_punishment_summary(db):
    await moderation.record(db, guild_id=1, user_id=2, moderator_id=3, action="warn", reason="テスト")
    await moderation.record(db, guild_id=1, user_id=2, moderator_id=3, action="ban", reason="テスト")
    await moderation.record(db, guild_id=1, user_id=4, moderator_id=3, action="warn", reason="テスト")

    summary = await info.punishment_summary(db, 1, 2)
    assert summary.total == 2
    assert summary.warnings == 1
    assert summary.last_at is not None

    empty = await info.punishment_summary(db, 1, 999)
    assert empty.total == 0
    assert empty.last_at is None


def test_format_uptime():
    assert info.format_uptime(5) == "5秒"
    assert info.format_uptime(65) == "1分"
    assert info.format_uptime(3665) == "1時間 1分"
    assert info.format_uptime(90065) == "1日 1時間 1分"
    assert info.format_uptime(-1) == "0秒"
