from __future__ import annotations

import sqlite3

import pytest

EXPECTED_TABLES = {
    "schema_version",
    "guild_settings",
    "heat_state",
    "punishments",
    "detections",
    "setup_sessions",
    "view_states",
    "backups",
    "lockdowns",
    "rolepanel_panels",
    "welcome_settings",
    "ticket_panels",
    "tickets",
    "polls",
    "poll_votes",
    "reminders",
    "tags",
    "afk_states",
    "giveaways",
    "giveaway_entries",
}


async def test_wal_mode_enabled(db):
    assert (await db.pragma("journal_mode")).lower() == "wal"


async def test_busy_timeout(db):
    assert await db.pragma("busy_timeout") == "5000"


async def test_foreign_keys(db):
    assert await db.pragma("foreign_keys") == "1"


async def test_schema_version(db):
    assert await db.schema_version() == 3


async def test_expected_tables_created(db):
    cursor = await db.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    tables = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert tables == EXPECTED_TABLES


async def test_pragma_name_is_allowlisted(db):
    with pytest.raises(ValueError):
        await db.pragma("journal_mode; DROP TABLE guild_settings")


async def test_transaction_rollback(db):
    with pytest.raises(RuntimeError):
        async with db.transaction() as conn:
            await conn.execute("INSERT INTO guild_settings (guild_id, updated_at) VALUES (1, 'x')")
            raise RuntimeError("boom")
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM guild_settings")
    row = await cursor.fetchone()
    await cursor.close()
    assert row["n"] == 0


async def test_backup_to_creates_consistent_copy(db, tmp_path):
    await db.conn.execute("INSERT INTO guild_settings (guild_id, updated_at) VALUES (7, 'x')")
    await db.conn.commit()
    target = tmp_path / "backup.db"
    path = await db.backup_to(target)
    assert path.exists()
    with sqlite3.connect(path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM guild_settings").fetchone()[0]
    assert count == 1
