from __future__ import annotations

import sqlite3

import pytest

from services.database import SCHEMA_VERSION

EXPECTED_TABLES = {
    "schema_version",
    "guild_settings",
    "heat_state",
    "punishments",
    "detections",
    "setup_sessions",
    "view_states",
    "backups",
    "backup_config",
    "backup_restore_links",
    "lockdowns",
    "rolepanel_panels",
    "welcome_settings",
    "ticket_panels",
    "tickets",
    "ticket_autoclose_settings",
    "ticket_web_reply_settings",
    "polls",
    "poll_votes",
    "reminders",
    "tags",
    "afk_states",
    "announcements",
    "giveaways",
    "giveaway_entries",
    "dashboard_audit_logs",
    "command_stats",
    "web_sessions",
    "app_meta",
    "ai_usage_cycles",
    "ai_reservations",
    "ai_detections",
    "audit_log_config",
    "audit_log_events",
    "level_config",
    "level_users",
    "level_rewards",
    "level_pending_rewards",
    "sticky_config",
    "sticky_messages",
    "sticky_role_settings",
    "sticky_role_snapshots",
    "starboard_config",
    "starboard_channels",
    "suggestion_settings",
    "suggestions",
    "suggestion_votes",
    "starboard_stars",
    "starboard_entries",
    "channel_guards",
    "bot_guard_events",
    "verify_settings",
    "verify_challenges",
    "verify_web_requests",
    "tempvoice_settings",
    "temp_voice_channels",
    "warn_rules",
    "warn_rule_firings",
    "setup_assets",
    "setup_blocked",
    "radar_settings",
    "radar_bands",
    "radar_incidents",
    "radar_evidence",
    "radar_join_events",
    "radar_audit_logs",
    "radar_releases",
    "radar_network_settings",
    "radar_network_signals",
    "radar_network_appeals",
    "radar_network_audit_logs",
    "counter_config",
    "stat_counters",
    "ngword_settings",
    "ngword_entries",
    "invite_tracker_settings",
    "invite_cache",
    "invite_uses",
    "temp_role_settings",
    "temp_roles",
    "ngword_automod",
    "autoresponder_settings",
    "autoresponder_rules",
    "event_settings",
    "events",
    "event_rsvps",
}


async def test_wal_mode_enabled(db):
    assert (await db.pragma("journal_mode")).lower() == "wal"


async def test_busy_timeout(db):
    assert await db.pragma("busy_timeout") == "5000"


async def test_foreign_keys(db):
    assert await db.pragma("foreign_keys") == "1"


def test_schema_version_and_table_count_are_pinned():
    # ドキュメント（README / services/README / SPEC）と同時に更新する。
    assert SCHEMA_VERSION == 46
    assert len(EXPECTED_TABLES) == 86


async def test_schema_version(db):
    assert await db.schema_version() == SCHEMA_VERSION


async def test_rolepanel_updated_at_column_exists(db):
    cursor = await db.conn.execute("PRAGMA table_info(rolepanel_panels)")
    columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert "updated_at" in columns


async def test_panic_incident_actions_columns_exist(db):
    cursor = await db.conn.execute("PRAGMA table_info(guild_settings)")
    settings_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(lockdowns)")
    lockdown_columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert {"panic_incident_actions_enabled", "panic_incident_actions_hours"} <= settings_columns
    assert "incident_actions" in lockdown_columns


async def test_ticket_autoclose_schema_exists(db):
    cursor = await db.conn.execute("PRAGMA table_info(tickets)")
    ticket_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(ticket_autoclose_settings)")
    autoclose_columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert {
        "last_activity_at",
        "autoclose_warned_at",
        "autoclose_state",
        "autoclose_claimed_at",
        "autoclose_retry_at",
    } <= ticket_columns
    assert {
        "guild_id",
        "enabled",
        "inactivity_hours",
        "grace_hours",
        "revision",
        "updated_at",
        "updated_by",
    } <= autoclose_columns


async def test_antinuke_extra_trigger_columns_exist(db):
    cursor = await db.conn.execute("PRAGMA table_info(guild_settings)")
    settings_columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert {"antinuke_extra_detection_enabled", "antinuke_extra_punish_enabled"} <= settings_columns


async def test_invite_tracker_schema_exists(db):
    cursor = await db.conn.execute("PRAGMA table_info(invite_tracker_settings)")
    settings_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(invite_cache)")
    cache_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(invite_uses)")
    uses_columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert {
        "guild_id",
        "enabled",
        "log_channel_id",
        "fake_days",
        "new_account_days",
        "baseline_untrusted",
        "revision",
        "updated_at",
        "updated_by",
    } <= settings_columns
    assert {
        "guild_id",
        "code",
        "inviter_id",
        "inviter_name",
        "uses",
        "max_uses",
        "max_age",
        "temporary",
        "channel_id",
        "created_at",
        "updated_at",
    } <= cache_columns
    assert {
        "id",
        "guild_id",
        "user_id",
        "user_name",
        "account_created_at",
        "invite_code",
        "inviter_id",
        "inviter_name",
        "resolution",
        "resolution_detail",
        "new_account",
        "state",
        "joined_at",
        "left_at",
        "created_at",
    } <= uses_columns


async def test_v40_rolepanel_style_and_temp_role_tables_exist(db):
    cursor = await db.conn.execute("PRAGMA table_info(rolepanel_panels)")
    panel_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(temp_role_settings)")
    settings_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(temp_roles)")
    role_columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert {"style", "revision"} <= panel_columns
    assert {"guild_id", "enabled", "max_days", "revision", "updated_at", "updated_by"} <= settings_columns
    assert {
        "id",
        "guild_id",
        "user_id",
        "role_id",
        "granted_by",
        "granted_at",
        "expires_at",
        "status",
        "attempts",
        "last_attempt_at",
        "next_attempt_at",
        "last_error",
        "revoked_at",
    } <= role_columns


async def test_v43_ticket_form_and_web_reply_columns_exist(db):
    cursor = await db.conn.execute("PRAGMA table_info(ticket_panels)")
    panel_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(tickets)")
    ticket_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(ticket_web_reply_settings)")
    reply_columns = {row["name"] for row in await cursor.fetchall()}
    cursor = await db.conn.execute("PRAGMA table_info(ngword_automod)")
    automod_columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert {"form_questions", "revision"} <= panel_columns
    assert "form_answers" in ticket_columns
    assert {"guild_id", "enabled", "revision", "updated_at", "updated_by"} <= reply_columns
    assert {"guild_id", "enabled", "rule_id"} <= automod_columns


async def test_v44_audit_log_event_categories_column_exists(db):
    cursor = await db.conn.execute("PRAGMA table_info(audit_log_config)")
    columns = {row["name"] for row in await cursor.fetchall()}
    await cursor.close()
    assert "event_categories" in columns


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


async def test_migrate_from_v2_keeps_existing_data(tmp_path):
    """第 1 弾の v2 DB を開いたとき、既存行を保ったまま最新スキーマへ移行する。"""
    import aiosqlite

    from services.database import SCHEMA_V1, SCHEMA_V2, Database

    path = tmp_path / "v2.db"
    conn = await aiosqlite.connect(path)
    for script in (SCHEMA_V1, SCHEMA_V2):
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (2)")
    await conn.execute("INSERT INTO guild_settings (guild_id, updated_at) VALUES (42, 'x')")
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()

    assert await database.schema_version() == SCHEMA_VERSION
    assert (await database.pragma("journal_mode")).lower() == "wal"
    cursor = await database.conn.execute("SELECT COUNT(*) AS n FROM guild_settings")
    row = await cursor.fetchone()
    await cursor.close()
    assert row["n"] == 1
    cursor = await database.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='giveaway_entries'"
    )
    assert await cursor.fetchone() is not None
    await cursor.close()
    cursor = await database.conn.execute("SELECT ephemeral_public_commands FROM guild_settings WHERE guild_id = 42")
    assert (await cursor.fetchone())["ephemeral_public_commands"] == 0
    await cursor.close()
    await database.close()


async def test_migrate_from_v3_adds_ux_columns_and_keeps_data(tmp_path):
    """v3 の DB を開いても既存のチケット・設定を保ったまま最新スキーマへ移行する。"""
    import aiosqlite

    from services.database import SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, Database

    path = tmp_path / "v3.db"
    conn = await aiosqlite.connect(path)
    for script in (SCHEMA_V1, SCHEMA_V2, SCHEMA_V3):
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (3)")
    await conn.execute(
        "INSERT INTO tickets (guild_id, channel_id, user_id, status, created_at) VALUES (1, 2, 3, 'open', 'x')"
    )
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()

    assert await database.schema_version() == SCHEMA_VERSION
    cursor = await database.conn.execute("SELECT claimed_by, claimed_at FROM tickets WHERE channel_id = 2")
    row = await cursor.fetchone()
    await cursor.close()
    assert row["claimed_by"] is None
    cursor = await database.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='dashboard_audit_logs'"
    )
    assert await cursor.fetchone() is not None
    await cursor.close()
    await database.close()


async def test_migrate_from_v4_adds_poll_deadline_and_afk_mentions(tmp_path):
    """v4 の DB を開いても既存の投票・AFK を保ったまま v5（ends_at / mention_count）へ移行する。"""
    import aiosqlite

    from services.database import SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, Database

    path = tmp_path / "v4.db"
    conn = await aiosqlite.connect(path)
    for script in (SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4):
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (4)")
    await conn.execute(
        """
        INSERT INTO polls (message_id, guild_id, channel_id, author_id, title, options, created_at)
        VALUES (10, 1, 2, 3, 'お昼', '[]', 'x')
        """
    )
    await conn.execute("INSERT INTO afk_states (guild_id, user_id, reason, since) VALUES (1, 5, '勉強中', 'x')")
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()

    assert await database.schema_version() == SCHEMA_VERSION
    cursor = await database.conn.execute("SELECT title, ends_at FROM polls WHERE message_id = 10")
    row = await cursor.fetchone()
    await cursor.close()
    assert row["title"] == "お昼"
    assert row["ends_at"] is None
    cursor = await database.conn.execute(
        "SELECT reason, mention_count FROM afk_states WHERE guild_id = 1 AND user_id = 5"
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row["reason"] == "勉強中"
    assert row["mention_count"] == 0
    await database.close()


async def test_migrate_from_v7_adds_ephemeral_public_commands(tmp_path):
    """v7 の DB を開いても既存の設定を保ったまま v8（ephemeral_public_commands）へ移行する。"""
    import aiosqlite

    from services.database import SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, Database

    path = tmp_path / "v7.db"
    conn = await aiosqlite.connect(path)
    for script in (SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7):
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (7)")
    await conn.execute(
        "INSERT INTO guild_settings (guild_id, preset, dry_run, updated_at) VALUES (9, 'strict', 0, 'x')"
    )
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()

    assert await database.schema_version() == SCHEMA_VERSION
    cursor = await database.conn.execute(
        "SELECT preset, dry_run, ephemeral_public_commands FROM guild_settings WHERE guild_id = 9"
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row["preset"] == "strict"
    assert row["dry_run"] == 0
    # 既存ギルドはこれまでの挙動（全員に表示）を保つ。
    assert row["ephemeral_public_commands"] == 0
    await database.close()


async def test_migrate_from_v8_adds_web_sessions_and_keeps_data(tmp_path):
    """v8 の DB を開いても既存データを保ったまま v9（web_sessions / app_meta）へ移行する。"""
    import aiosqlite

    from services.database import (
        SCHEMA_V1,
        SCHEMA_V2,
        SCHEMA_V3,
        SCHEMA_V4,
        SCHEMA_V5,
        SCHEMA_V6,
        SCHEMA_V7,
        SCHEMA_V8,
        Database,
    )

    path = tmp_path / "v8.db"
    conn = await aiosqlite.connect(path)
    for script in (SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8):
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (8)")
    await conn.execute(
        "INSERT INTO guild_settings (guild_id, preset, dry_run, updated_at) VALUES (9, 'strict', 0, 'x')"
    )
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == SCHEMA_VERSION
        cursor = await database.conn.execute("SELECT preset, dry_run FROM guild_settings WHERE guild_id = 9")
        row = await cursor.fetchone()
        await cursor.close()
        assert row["preset"] == "strict"
        assert row["dry_run"] == 0
        cursor = await database.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('web_sessions', 'app_meta')"
        )
        names = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert names == {"web_sessions", "app_meta"}
    finally:
        await database.close()


async def test_migrate_is_idempotent_when_run_twice(db):
    """マイグレーションを繰り返しても失敗せず、既存のセッションも消えない。"""
    from services import sessions as session_store

    await session_store.create(db, "keep-me", user_id="1", name="テスト", csrf="x")
    await db.migrate()
    assert await db.schema_version() == SCHEMA_VERSION
    stored = await session_store.get(db, "keep-me")
    assert stored is not None


async def test_migrate_from_v39_adds_rolepanel_style_and_temp_roles(tmp_path):
    """v39 の DB を開いたとき、既存のロールパネルと招待トラッカーを保ったまま v40 の列とテーブルを追加する。"""
    import aiosqlite

    from services import rolepanel
    from services.database import MIGRATIONS, Database, _statements

    path = tmp_path / "v39.db"
    conn = await aiosqlite.connect(path)
    for version, sql in MIGRATIONS:
        if version > 39:
            break
        for statement in _statements(sql):
            await conn.execute(statement)
    await conn.execute("DELETE FROM schema_version")
    await conn.execute("INSERT INTO schema_version (version) VALUES (39)")
    await conn.execute(
        "INSERT INTO rolepanel_panels (message_id, guild_id, channel_id, short_id, title, description, mode,"
        " role_ids, created_at, updated_at) VALUES (10, 1, 2, 1, '色ロール', '', 'multi', '[5, 6]', 't', 't')"
    )
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == SCHEMA_VERSION
        panel = await rolepanel.get_panel(database, 10)
        assert panel is not None
        assert panel.style == "select"
        assert panel.revision == 0
        assert panel.role_ids == [5, 6]
        cursor = await database.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('temp_role_settings', 'temp_roles')"
        )
        names = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert names == {"temp_role_settings", "temp_roles"}
    finally:
        await database.close()


async def test_migrate_from_v42_adds_ticket_form_and_web_reply_settings(tmp_path):
    """v42 の DB を開いたとき、既存のチケットパネル・チケットと自動応答テーブルを保ったまま v43 の列とテーブルを追加する。"""
    import aiosqlite

    from services import tickets as ticket_service
    from services.database import MIGRATIONS, Database, _statements

    path = tmp_path / "v42.db"
    conn = await aiosqlite.connect(path)
    for version, sql in MIGRATIONS:
        if version > 42:
            break
        for statement in _statements(sql):
            await conn.execute(statement)
    await conn.execute("DELETE FROM schema_version")
    await conn.execute("INSERT INTO schema_version (version) VALUES (42)")
    await conn.execute("INSERT INTO ngword_automod (guild_id, enabled, synced_count) VALUES (1, 0, 2)")
    await conn.execute("INSERT INTO autoresponder_settings (guild_id, enabled, cooldown_seconds) VALUES (1, 1, 10)")
    await conn.execute(
        "INSERT INTO autoresponder_rules (guild_id, trigger_type, trigger, match_key, reply, enabled, hits,"
        " created_at, updated_at) VALUES (1, 'contains', '申請方法', '申請方法', 'こちら', 1, 3, 't', 't')"
    )
    await conn.execute(
        "INSERT INTO ticket_panels (message_id, guild_id, channel_id, category_id, support_role_ids, title, description,"
        " counter, created_at) VALUES (10, 1, 2, NULL, '[5]', '古いパネル', '', 3, 't')"
    )
    await conn.execute(
        "INSERT INTO tickets (guild_id, channel_id, user_id, status, created_at, last_activity_at)"
        " VALUES (1, 100, 7, 'open', 't', 't')"
    )
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == SCHEMA_VERSION
        panel = await ticket_service.get_panel(database, 10)
        assert panel is not None
        assert panel.title == "古いパネル"
        assert panel.counter == 3
        assert panel.form_questions == []
        assert panel.revision == 0
        ticket = await ticket_service.get_by_channel(database, 100)
        assert ticket is not None
        assert ticket.form_answers == []
        settings = await ticket_service.get_web_reply_settings(database, 1)
        assert settings.enabled is False
        assert settings.revision == 0
        cursor = await database.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name = 'ticket_web_reply_settings'"
        )
        rows = await cursor.fetchall()
        await cursor.close()
        assert [row["name"] for row in rows] == ["ticket_web_reply_settings"]
        cursor = await database.conn.execute("SELECT synced_count FROM ngword_automod WHERE guild_id = 1")
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None and row["synced_count"] == 2
        cursor = await database.conn.execute("SELECT enabled FROM autoresponder_settings WHERE guild_id = 1")
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None and row["enabled"] == 1
        cursor = await database.conn.execute("SELECT hits, reply FROM autoresponder_rules WHERE guild_id = 1")
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None and row["hits"] == 3 and row["reply"] == "こちら"
    finally:
        await database.close()


async def test_migrate_from_v43_adds_audit_log_event_categories(tmp_path):
    """v43 の DB を開いたとき、既存の監査ログ設定を保ったまま v44 の種別列を追加する。"""
    import aiosqlite

    from services import logging as audit_service
    from services.database import MIGRATIONS, Database, _statements

    path = tmp_path / "v43.db"
    conn = await aiosqlite.connect(path)
    for version, sql in MIGRATIONS:
        if version > 43:
            break
        for statement in _statements(sql):
            await conn.execute(statement)
    await conn.execute("DELETE FROM schema_version")
    await conn.execute("INSERT INTO schema_version (version) VALUES (43)")
    await conn.execute(
        "INSERT INTO audit_log_config (guild_id, enabled, log_channel_id, excluded_channel_ids,"
        " record_content, retention_days, updated_at, updated_by) VALUES (1, 1, 999, '[10]', 0, 7, 't', 7)"
    )
    await conn.commit()
    await conn.close()

    database = Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == SCHEMA_VERSION
        config = await audit_service.get_config(database, 1)
        assert config.enabled is True
        assert config.log_channel_id == 999
        assert config.retention_days == 7
        # 既存のギルドは追加イベントの種別をすべて OFF（挙動が変わらない）で引き継ぐ。
        assert config.event_categories == []
        saved, changes = await audit_service.save_config(
            database, 1, updated_by=7, event_categories=["voice", "invite"]
        )
        assert saved.event_categories == ["voice", "invite"]
        assert changes["event_categories"] == {"old": [], "new": ["voice", "invite"]}
    finally:
        await database.close()


async def test_migrate_from_v45_adds_event_tables(tmp_path):
    """v45 の DB を開いたとき、既存の設定を保ったまま v46 のイベント募集テーブルを追加する。"""
    import aiosqlite

    from services import event as event_service
    from services.database import MIGRATIONS, Database, _statements

    path = tmp_path / "v45.db"
    conn = await aiosqlite.connect(path)
    for version, sql in MIGRATIONS:
        if version > 45:
            break
        for statement in _statements(sql):
            await conn.execute(statement)
    await conn.execute("DELETE FROM schema_version")
    await conn.execute("INSERT INTO schema_version (version) VALUES (45)")
    await conn.execute(
        "INSERT INTO giveaways (message_id, guild_id, channel_id, host_id, prize, winners, ends_at, created_at)"
        " VALUES (1, 2, 3, 4, '景品', 1, '2099-01-01T00:00:00+00:00', 't')"
    )
    await conn.commit()
    # v45 にはイベント募集のテーブルはまだ無い（v46 で新規作成する）。
    cursor = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='events'")
    assert await cursor.fetchone() is None
    await cursor.close()
    await conn.close()

    database = Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == SCHEMA_VERSION
        # 既存のデータは残る。
        cursor = await database.conn.execute("SELECT prize FROM giveaways WHERE message_id = 1")
        row = await cursor.fetchone()
        await cursor.close()
        assert row["prize"] == "景品"
        # 新しいテーブルには v46 の列がある。
        cursor = await database.conn.execute("PRAGMA table_info(events)")
        columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {
            "message_id",
            "starts_at",
            "capacity",
            "reminder_minutes",
            "status",
            "reminded_at",
            "revision",
        } <= columns
        cursor = await database.conn.execute("PRAGMA table_info(event_rsvps)")
        rsvp_columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"event_id", "user_id", "state", "created_at", "updated_at"} <= rsvp_columns
        # 既存ギルドの設定は既定 OFF で始まる。
        settings = await event_service.get_settings(database, 2)
        assert settings.enabled is False
        assert settings.revision == 0
        # 新しいテーブルに作成・参加できる。
        from datetime import UTC, datetime, timedelta

        await event_service.save_settings(database, 2, enabled=True)
        later = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
        event = await event_service.create_event(
            database,
            guild_id=2,
            channel_id=3,
            message_id=10,
            host_id=4,
            title="移行テスト",
            starts_at=later,
        )
        result = await event_service.set_rsvp(database, event.id, 5, "going")
        assert result.code == event_service.RESULT_OK
    finally:
        await database.close()


async def test_migrate_from_v44_adds_verify_web_requests(tmp_path):
    """v44 の DB を開いたとき、既存の認証設定を保ったまま v45 の Web 認証待ちを追加する。"""
    import aiosqlite

    from services import verify as verify_service
    from services.database import MIGRATIONS, Database, _statements

    path = tmp_path / "v44.db"
    conn = await aiosqlite.connect(path)
    for version, sql in MIGRATIONS:
        if version > 44:
            break
        for statement in _statements(sql):
            await conn.execute(statement)
    await conn.execute("DELETE FROM schema_version")
    await conn.execute("INSERT INTO schema_version (version) VALUES (44)")
    await conn.execute(
        "INSERT INTO verify_settings (guild_id, enabled, mode, channel_id, verified_role_id, title, description,"
        " created_at, updated_at, updated_by) VALUES (1, 1, 'button', 555, 10, '', '', 't', 't', 7)"
    )
    await conn.commit()
    # v44 には Web 認証待ちのテーブルはまだ無い（v45 で新規作成する）。
    cursor = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='verify_web_requests'")
    await cursor.fetchone()
    await cursor.close()
    await conn.close()

    database = Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == SCHEMA_VERSION
        settings = await verify_service.get_settings(database, 1)
        assert settings.enabled is True
        assert settings.mode == "button"
        assert settings.verified_role_id == 10
        # 新しいテーブルには v45 の列（claimed_at）まである。
        cursor = await database.conn.execute("PRAGMA table_info(verify_web_requests)")
        columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"token_hash", "settings_version", "requested_at", "expires_at", "claimed_at"} <= columns
        # 既存ギルドの認証待ちは空で移行される。
        assert await verify_service.count_web_requests(database, 1) == 0
        # 新しいテーブルに発行・検証・予約・確定できる。
        token, request = await verify_service.issue_web_request(
            database, 1, 42, settings.version, "secret", ttl_seconds=600
        )
        assert await verify_service.count_web_requests(database, 1) == 1
        assert verify_service.request_is_active(request) is True
        assert await verify_service.validate_web_token(database, token, "secret") is not None
        reserved = await verify_service.reserve_web_token(database, token, "secret")
        assert reserved is not None
        assert await verify_service.release_web_token(database, token) is True
        assert await verify_service.reserve_web_token(database, token, "secret") is not None
        assert await verify_service.finalize_web_token(database, token) is True
        assert await verify_service.finalize_web_token(database, token) is False
        assert await verify_service.count_web_requests(database, 1) == 0
    finally:
        await database.close()
