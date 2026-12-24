"""スティッキーロール（`services/sticky_roles.py`・`cogs/sticky_roles.py`）のテスト。

- 設定の既定（OFF・selected・30 日）と検証・revision・監査
- 退出時スナップショットの保存・取得・消費（1 回きり）・期限切れ・上限
- 復元してよいロールの選び方（`select_role_ids`）と安全性の再検証
- 危険権限・`managed`・`@everyone`・Bot 階層より上・予約ロール（管理者/除外/隔離）を復元しない
- 隔離中・タイムアウト中は保存しない（モデレーション逃れの防止）
- 削除済みロール・`Forbidden`・HTTP エラーでも再参加処理を落とさず監査ログに残す
- DS v34 へのマイグレーションと Cog のコマンド・永続 View
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import discord
import pytest

from cogs import sticky_roles as sticky_roles_cog
from services import database as database_module
from services import guild_settings
from services import logging as audit_service
from services import sticky_roles as sticky_service
from services import temp_roles as temp_service
from services.guild_settings import GuildSettings

GUILD = 9001
USER = 5001
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- #
# スキーマ v34 への移行
# --------------------------------------------------------------------------- #
async def test_migrate_from_v33_adds_sticky_role_tables_and_keeps_data(tmp_path):
    path = tmp_path / "v33.db"
    conn = await aiosqlite.connect(path)
    for version, script in database_module.MIGRATIONS:
        if version > 33:
            break
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (33)")
    await conn.execute("INSERT INTO guild_settings (guild_id, admin_role_ids, updated_at) VALUES (7, '[11]', 'x')")
    await conn.commit()
    await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        assert database_module.SCHEMA_VERSION >= 34
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"sticky_role_settings", "sticky_role_snapshots"} <= tables
        cursor = await database.conn.execute("SELECT admin_role_ids FROM guild_settings WHERE guild_id = 7")
        row = await cursor.fetchone()
        await cursor.close()
        assert row["admin_role_ids"] == "[11]"
        # 新規ギルドは既定 OFF（行を作らない）。
        assert await sticky_service.has_settings(database, GUILD) is False
        settings = await sticky_service.get_settings(database, GUILD)
        assert settings.enabled is False
        assert settings.mode == sticky_service.MODE_SELECTED
        assert settings.retention_days == sticky_service.DEFAULT_RETENTION_DAYS
        assert settings.role_ids == []
        assert settings.excluded_role_ids == []
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# 設定と検証
# --------------------------------------------------------------------------- #
def test_validation_bounds():
    assert sticky_service.validate_retention_days(1) == 1
    assert sticky_service.validate_retention_days("90") == 90
    with pytest.raises(ValueError):
        sticky_service.validate_retention_days(0)
    with pytest.raises(ValueError):
        sticky_service.validate_retention_days(91)
    with pytest.raises(ValueError):
        sticky_service.validate_retention_days(True)
    with pytest.raises(ValueError):
        sticky_service.validate_retention_days("abc")

    assert sticky_service.validate_mode("selected") == "selected"
    assert sticky_service.validate_mode(" ALL_SAFE ") == "all_safe"
    with pytest.raises(ValueError):
        sticky_service.validate_mode("everything")

    assert sticky_service.normalize_role_ids([5, "5", 6], field_name="対象ロール") == [5, 6]
    assert sticky_service.normalize_role_ids([], field_name="対象ロール") == []
    assert sticky_service.normalize_role_ids(None, field_name="対象ロール") == []
    with pytest.raises(ValueError):
        sticky_service.normalize_role_ids("5,6", field_name="対象ロール")
    with pytest.raises(ValueError):
        sticky_service.normalize_role_ids([True], field_name="対象ロール")
    with pytest.raises(ValueError):
        sticky_service.normalize_role_ids([0], field_name="対象ロール")
    with pytest.raises(ValueError):
        sticky_service.normalize_role_ids(list(range(1, sticky_service.MAX_ROLES + 2)), field_name="対象ロール")


async def test_config_is_off_by_default_and_not_written(db):
    assert await sticky_service.has_settings(db, GUILD) is False
    settings = await sticky_service.get_settings(db, GUILD)
    assert settings.enabled is False
    assert settings.mode == sticky_service.MODE_SELECTED
    assert settings.retention_days == 30
    assert await sticky_service.has_settings(db, GUILD) is False


async def test_update_settings_partial_changes_and_audit(db):
    changes: dict[str, tuple[object, object]] = {}
    audit = {"actor": "tester", "actor_id": 12, "action": "stickyroles.update", "detail": {"k": "v"}}
    updated = await sticky_service.update_settings(
        db,
        GUILD,
        enabled=True,
        mode="all_safe",
        role_ids=[10, 11, 10],
        excluded_role_ids=[12],
        retention_days=14,
        audit=audit,
        changes=changes,
    )
    assert updated.enabled is True
    assert updated.mode == "all_safe"
    assert updated.role_ids == [10, 11]
    assert updated.excluded_role_ids == [12]
    assert updated.retention_days == 14
    assert updated.updated_by == 12
    assert changes["enabled"] == (False, True)
    assert changes["mode"] == ("selected", "all_safe")
    assert changes["role_ids"] == ([], [10, 11])
    assert changes["retention_days"] == (30, 14)

    cursor = await db.conn.execute(
        "SELECT actor, action, detail FROM dashboard_audit_logs WHERE guild_id = ?", (GUILD,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row["actor"] == "tester"
    assert row["action"] == "stickyroles.update"
    assert json.loads(row["detail"]) == {"k": "v"}

    # 指定しなかった項目は保持する。
    same = await sticky_service.update_settings(db, GUILD, mode="selected")
    assert same.enabled is True
    assert same.mode == "selected"
    assert same.role_ids == [10, 11]


async def test_update_settings_rejects_unknown_and_invalid(db):
    with pytest.raises(ValueError):
        await sticky_service.update_settings(db, GUILD, unknown=1)
    with pytest.raises(ValueError):
        await sticky_service.update_settings(db, GUILD, mode="x")
    with pytest.raises(ValueError):
        await sticky_service.update_settings(db, GUILD, retention_days=0)
    with pytest.raises(ValueError):
        await sticky_service.update_settings(db, GUILD, enabled="yes")


async def test_update_settings_checks_revision_and_expectations(db):
    first = await sticky_service.update_settings(db, GUILD, enabled=False, expected_revision="absent")
    with pytest.raises(sticky_service.RevisionConflict):
        await sticky_service.update_settings(db, GUILD, enabled=True, expected_revision="absent")
    updated = await sticky_service.update_settings(db, GUILD, enabled=True, expected_revision=first.updated_at)
    assert updated.enabled is True

    with pytest.raises(ValueError):
        await sticky_service.update_settings(db, GUILD, role_ids=[5], expect_role_ids=[6])
    with pytest.raises(ValueError):
        await sticky_service.update_settings(db, GUILD, enabled=False, expect_enabled=False)
    # 並び順だけの違いは同じとみなす。
    await sticky_service.update_settings(db, GUILD, role_ids=[5, 6])
    ok = await sticky_service.update_settings(db, GUILD, role_ids=[6, 5], expect_role_ids=[5, 6])
    assert ok.role_ids == [6, 5]


# --------------------------------------------------------------------------- #
# 純粋関数: 復元してよいロールの選び方
# --------------------------------------------------------------------------- #
def _settings(**kwargs: Any) -> sticky_service.StickyRoleSettings:
    base: dict[str, Any] = {"guild_id": GUILD}
    base.update(kwargs)
    return sticky_service.StickyRoleSettings(**base)


def test_select_role_ids_respects_enabled_mode_excluded_and_eligibility():
    saved = [1, 2, 3, 4, 5]
    eligible = {1, 2, 3, 4}
    # OFF なら何も復元しない。
    assert (
        sticky_service.select_role_ids(saved, _settings(enabled=False, role_ids=[1]), eligible_role_ids=eligible) == []
    )
    # selected は対象ロールだけ。
    selected = _settings(enabled=True, mode="selected", role_ids=[2, 4])
    assert sticky_service.select_role_ids(saved, selected, eligible_role_ids=eligible) == [2, 4]
    # 除外ロールは最優先（対象ロール・all_safe の両方）。
    selected_excluded = _settings(enabled=True, mode="selected", role_ids=[2, 4], excluded_role_ids=[4])
    assert sticky_service.select_role_ids(saved, selected_excluded, eligible_role_ids=eligible) == [2]
    all_safe = _settings(enabled=True, mode="all_safe", excluded_role_ids=[1])
    # eligible に含まれない安全でないロールは返さない。
    assert sticky_service.select_role_ids(saved, all_safe, eligible_role_ids=eligible) == [2, 3, 4]
    # 重複は 1 回だけ・保存順。
    assert sticky_service.select_role_ids([3, 2, 3], all_safe, eligible_role_ids=eligible) == [3, 2]


# --------------------------------------------------------------------------- #
# スナップショットの保存・消費・期限・上限
# --------------------------------------------------------------------------- #
async def test_snapshot_save_get_take_and_delete(db):
    saved = await sticky_service.save_snapshot(db, GUILD, USER, [1, 2, 2], retention_days=7, now=NOW)
    assert saved is not None
    assert saved.role_ids == [1, 2]
    assert saved.expires_at == (NOW + timedelta(days=7)).isoformat()
    assert await sticky_service.count_snapshots(db, GUILD, now=NOW) == 1

    fetched = await sticky_service.get_snapshot(db, GUILD, USER, now=NOW)
    assert fetched is not None and fetched.role_ids == [1, 2]
    # get は消さない。
    assert await sticky_service.get_snapshot(db, GUILD, USER, now=NOW) is not None

    taken = await sticky_service.take_snapshot(db, GUILD, USER, now=NOW)
    assert taken is not None and taken.role_ids == [1, 2]
    # take は 1 回きり（重複イベントで二重に復元しない）。
    assert await sticky_service.take_snapshot(db, GUILD, USER, now=NOW) is None
    assert await sticky_service.get_snapshot(db, GUILD, USER, now=NOW) is None
    assert await sticky_service.count_snapshots(db, GUILD, now=NOW) == 0

    await sticky_service.save_snapshot(db, GUILD, USER, [3], now=NOW)
    assert await sticky_service.delete_snapshot(db, GUILD, USER) is True
    assert await sticky_service.delete_snapshot(db, GUILD, USER) is False


async def test_snapshot_empty_target_removes_existing(db):
    await sticky_service.save_snapshot(db, GUILD, USER, [1], now=NOW)
    assert await sticky_service.save_snapshot(db, GUILD, USER, [], now=NOW) is None
    assert await sticky_service.get_snapshot(db, GUILD, USER, now=NOW) is None


async def test_snapshot_expires_and_purges(db):
    await sticky_service.save_snapshot(db, GUILD, USER, [1], retention_days=1, now=NOW)
    later = NOW + timedelta(days=1, seconds=1)
    assert await sticky_service.get_snapshot(db, GUILD, USER, now=later) is None
    assert await sticky_service.count_snapshots(db, GUILD, now=later) == 0
    assert await sticky_service.expired_guild_ids(db, now=later) == [GUILD]
    # 期限切れの take は消して None を返す。
    assert await sticky_service.take_snapshot(db, GUILD, USER, now=later) is None
    assert await sticky_service.get_snapshot(db, GUILD, USER, now=NOW) is None

    await sticky_service.save_snapshot(db, GUILD, USER, [1], retention_days=1, now=NOW)
    assert await sticky_service.purge_expired(db, now=later) == 1
    assert await sticky_service.count_snapshots(db, GUILD, now=later) == 0


async def test_snapshot_save_prunes_expired_and_caps_rows(db, monkeypatch):
    monkeypatch.setattr(sticky_service, "MAX_SNAPSHOTS_PER_GUILD", 3)
    await sticky_service.save_snapshot(db, GUILD, 1, [10], retention_days=1, now=NOW)
    # 期限切れは保存時に掃除される。
    await sticky_service.save_snapshot(db, GUILD, 2, [11], retention_days=30, now=NOW + timedelta(days=2))
    assert await sticky_service.get_snapshot(db, GUILD, 1, now=NOW + timedelta(days=2)) is None
    # 上限を超えたら古い行から消える。
    base = NOW + timedelta(days=3)
    for offset, user_id in enumerate((3, 4, 5, 6)):
        await sticky_service.save_snapshot(
            db, GUILD, user_id, [20 + offset], retention_days=30, now=base + timedelta(seconds=offset)
        )
    assert await sticky_service.count_snapshots(db, GUILD, now=base + timedelta(minutes=1)) == 3
    # いちばん古い user 2 は消え、新しい 4・5・6 が残る。
    assert await sticky_service.get_snapshot(db, GUILD, 2, now=base + timedelta(minutes=1)) is None
    for user_id in (4, 5, 6):
        assert await sticky_service.get_snapshot(db, GUILD, user_id, now=base + timedelta(minutes=1)) is not None


# --------------------------------------------------------------------------- #
# Cog のテスト用ヘルパー
# --------------------------------------------------------------------------- #
class FakeRole:
    def __init__(
        self,
        role_id: int,
        name: str,
        *,
        position: int = 1,
        permissions: int = 0,
        managed: bool = False,
        default: bool = False,
    ) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self._default = default
        self.permissions = discord.Permissions(permissions)

    def is_default(self) -> bool:
        return self._default

    @property
    def mention(self) -> str:
        return f"<@&{self.id}>"


class FakeGuild:
    def __init__(self, roles: list[FakeRole], *, bot_top: int = 100, bot_manage_roles: bool = True) -> None:
        self.id = GUILD
        self.name = "テストサーバー"
        self.roles = list(roles)
        self.channels: list[Any] = []
        self.owner_id = 1
        self._roles = {role.id: role for role in roles}
        self.default_role = next(
            (role for role in roles if role.is_default()), FakeRole(GUILD, "@everyone", default=True)
        )
        self.me = SimpleNamespace(
            id=999,
            top_role=FakeRole(999, "Moriq", position=bot_top),
            guild_permissions=discord.Permissions(manage_roles=bot_manage_roles),
        )

    def get_role(self, role_id: int) -> FakeRole | None:
        return self._roles.get(int(role_id))


def _actor(
    *,
    manage_guild: bool = True,
    manage_roles: bool = True,
    guild: FakeGuild | None = None,
    top_position: int = 120,
    administrator: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = 2
    member.bot = False
    member.top_role = FakeRole(2, "user-top", position=top_position)
    member.guild_permissions = discord.Permissions(
        administrator=administrator, manage_guild=manage_guild, manage_roles=manage_roles
    )
    member.guild = guild
    member.mention = "<@2>"
    member.__str__ = lambda self: "実行者#0002"  # type: ignore[method-assign]
    return member


def _member(roles: list[FakeRole], *, guild: FakeGuild, timed_out_until: datetime | None = None) -> SimpleNamespace:
    member = SimpleNamespace(
        id=USER,
        bot=False,
        guild=guild,
        roles=list(roles),
        timed_out_until=timed_out_until,
        mention=f"<@{USER}>",
        display_name="対象メンバー",
        add_roles=AsyncMock(),
    )
    return member


def _ctx(bot, guild: FakeGuild, author: MagicMock) -> SimpleNamespace:
    return SimpleNamespace(
        bot=bot,
        guild=guild,
        author=author,
        interaction=None,
        reply=AsyncMock(),
        message=MagicMock(),
        channel=MagicMock(),
        prefix=".!",
    )


async def _enable_logging(db) -> None:
    await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=999, enabled=True)


async def _events(db, event_type: str | None = None) -> list[dict[str, Any]]:
    query = "SELECT * FROM audit_log_events WHERE guild_id = ?"
    params: list[Any] = [GUILD]
    if event_type is not None:
        query += " AND event_type = ?"
        params.append(event_type)
    query += " ORDER BY id ASC"
    cursor = await db.conn.execute(query, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        {
            "event_type": row["event_type"],
            "actor_id": row["actor_id"],
            "target_id": row["target_id"],
            "detail": json.loads(row["detail"] or "{}"),
        }
        for row in rows
    ]


def _cog(bot):
    cog = bot.get_cog("StickyRoles")
    assert cog is not None
    return cog


def _subcommand(bot, name: str):
    group = bot.get_command("stickyroles")
    assert group is not None
    command = group.get_command(name)
    assert command is not None
    return command


# --------------------------------------------------------------------------- #
# 退出時の保存（安全フィルタ・隔離/タイムアウト除外）
# --------------------------------------------------------------------------- #
async def test_leave_saves_only_allowed_and_safe_roles(bot, db):
    allowed = FakeRole(10, "一般")
    not_listed = FakeRole(11, "未指定")
    excluded = FakeRole(12, "ミュート")
    dangerous = FakeRole(13, "管理者", permissions=discord.Permissions(administrator=True).value)
    managed = FakeRole(14, "連携", managed=True)
    above = FakeRole(15, "Botより上", position=100)
    admin_reserved = FakeRole(16, "管理者/Mod")
    exempt_reserved = FakeRole(17, "除外")
    quarantine_reserved = FakeRole(18, "隔離")
    everyone = FakeRole(GUILD, "@everyone", position=0, default=True)
    guild = FakeGuild(
        [
            allowed,
            not_listed,
            excluded,
            dangerous,
            managed,
            above,
            admin_reserved,
            exempt_reserved,
            quarantine_reserved,
            everyone,
        ]
    )
    await guild_settings.update_settings(
        db,
        GUILD,
        admin_role_ids=[admin_reserved.id],
        exempt_role_ids=[exempt_reserved.id],
        quarantine_role_id=quarantine_reserved.id,
    )
    await sticky_service.update_settings(
        db,
        GUILD,
        enabled=True,
        mode="selected",
        role_ids=[
            allowed.id,
            excluded.id,
            dangerous.id,
            managed.id,
            above.id,
            admin_reserved.id,
            quarantine_reserved.id,
        ],
        excluded_role_ids=[excluded.id],
    )
    member = _member(
        [everyone, allowed, not_listed, excluded, dangerous, managed, above, admin_reserved, exempt_reserved],
        guild=guild,
    )
    await _cog(bot).on_member_remove(member)

    snapshot = await sticky_service.get_snapshot(db, GUILD, USER)
    assert snapshot is not None
    assert snapshot.role_ids == [allowed.id]
    assert snapshot.expires_at


async def test_leave_all_safe_mode_excludes_excluded_and_unsafe(bot, db):
    safe = FakeRole(10, "一般")
    excluded = FakeRole(12, "ミュート")
    dangerous = FakeRole(13, "管理者", permissions=discord.Permissions(manage_guild=True).value)
    guild = FakeGuild([safe, excluded, dangerous])
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe", excluded_role_ids=[excluded.id])
    member = _member([safe, excluded, dangerous], guild=guild)
    await _cog(bot).on_member_remove(member)
    snapshot = await sticky_service.get_snapshot(db, GUILD, USER)
    assert snapshot is not None
    assert snapshot.role_ids == [safe.id]


async def test_leave_is_noop_when_disabled_or_bot(bot, db):
    safe = FakeRole(10, "一般")
    guild = FakeGuild([safe])
    await sticky_service.update_settings(db, GUILD, role_ids=[safe.id])  # 既定 OFF
    await _cog(bot).on_member_remove(_member([safe], guild=guild))
    assert await sticky_service.count_snapshots(db, GUILD) == 0

    await sticky_service.update_settings(db, GUILD, enabled=True)
    robot = _member([safe], guild=guild)
    robot.bot = True
    await _cog(bot).on_member_remove(robot)
    assert await sticky_service.count_snapshots(db, GUILD) == 0


async def test_leave_skips_quarantined_and_timed_out_members(bot, db):
    safe = FakeRole(10, "一般")
    quarantine = FakeRole(18, "隔離")
    guild = FakeGuild([safe, quarantine])
    await guild_settings.update_settings(db, GUILD, quarantine_role_id=quarantine.id)
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    cog = _cog(bot)

    quarantined = _member([safe, quarantine], guild=guild)
    await cog.on_member_remove(quarantined)
    assert await sticky_service.count_snapshots(db, GUILD) == 0

    timed_out = _member([safe], guild=guild, timed_out_until=datetime.now(UTC) + timedelta(hours=1))
    await cog.on_member_remove(timed_out)
    assert await sticky_service.count_snapshots(db, GUILD) == 0

    # 期限切れのタイムアウトは対象外（通常どおり保存する）。
    expired_timeout = _member([safe], guild=guild, timed_out_until=datetime.now(UTC) - timedelta(hours=1))
    await cog.on_member_remove(expired_timeout)
    snapshot = await sticky_service.get_snapshot(db, GUILD, USER)
    assert snapshot is not None and snapshot.role_ids == [safe.id]


# --------------------------------------------------------------------------- #
# 再参加時の復元（成功・スキップ・失敗・フェイルセーフ）
# --------------------------------------------------------------------------- #
async def test_join_restores_eligible_roles_and_audits(bot, db):
    await _enable_logging(db)
    allowed = FakeRole(10, "一般")
    second = FakeRole(11, "常連")
    not_listed = FakeRole(12, "未指定")
    excluded = FakeRole(13, "ミュート")
    guild = FakeGuild([allowed, second, not_listed, excluded])
    await sticky_service.update_settings(
        db,
        GUILD,
        enabled=True,
        mode="selected",
        role_ids=[allowed.id, second.id, excluded.id],
        excluded_role_ids=[excluded.id],
    )
    # 退出時点の保存（許可・安全なロールだけが保存されている想定）。
    await sticky_service.save_snapshot(db, GUILD, USER, [allowed.id, second.id, not_listed.id, excluded.id])
    member = _member([], guild=guild)
    await _cog(bot).on_member_join(member)

    added = [call.args[0].id for call in member.add_roles.await_args_list]
    assert added == [allowed.id, second.id]
    for call in member.add_roles.await_args_list:
        assert call.kwargs["reason"] == sticky_roles_cog.RESTORE_REASON
    # 復元後は保存を消費している。
    assert await sticky_service.count_snapshots(db, GUILD) == 0

    events = await _events(db, "sticky_role_restore")
    assert len(events) == 1
    assert events[0]["detail"]["result"].startswith("2 件を復元")
    assert events[0]["detail"]["roles_added"] == ["一般", "常連"]
    assert events[0]["target_id"] == USER


async def test_join_revalidates_and_skips_unsafe_or_deleted_roles(bot, db):
    await _enable_logging(db)
    allowed = FakeRole(10, "一般")
    became_dangerous = FakeRole(11, "元安全", permissions=discord.Permissions(ban_members=True).value)
    reserved = FakeRole(12, "管理者/Mod")
    deleted_id = 13
    guild = FakeGuild([allowed, became_dangerous, reserved])
    await guild_settings.update_settings(db, GUILD, admin_role_ids=[reserved.id])
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [allowed.id, became_dangerous.id, reserved.id, deleted_id])
    member = _member([], guild=guild)
    await _cog(bot).on_member_join(member)

    added = [call.args[0].id for call in member.add_roles.await_args_list]
    assert added == [allowed.id]

    events = await _events(db, "sticky_role_restore")
    assert len(events) == 1
    skipped = "\n".join(events[0]["detail"]["skipped_roles"])
    assert "元安全" in skipped and "管理者/Mod" in skipped and f"ID {deleted_id}" in skipped


async def test_join_survives_forbidden_and_http_errors_and_records_failure(bot, db):
    await _enable_logging(db)
    good = FakeRole(10, "一般")
    forbidden_role = FakeRole(11, "権限不足")
    http_role = FakeRole(12, "HTTP失敗")
    guild = FakeGuild([good, forbidden_role, http_role])
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [forbidden_role.id, http_role.id, good.id])

    async def add_roles(role, *, reason=None):
        if role.id == forbidden_role.id:
            raise discord.Forbidden(MagicMock(status=403), "Missing Permissions")
        if role.id == http_role.id:
            raise discord.HTTPException(MagicMock(status=500), "Server Error")
        return None

    member = _member([], guild=guild)
    member.add_roles = AsyncMock(side_effect=add_roles)
    # 例外を外へ出さず、後続のロールを続ける。
    await _cog(bot).on_member_join(member)

    attempted = [call.args[0].id for call in member.add_roles.await_args_list]
    assert attempted == [forbidden_role.id, http_role.id, good.id]
    events = await _events(db, "sticky_role_restore")
    assert len(events) == 1
    detail = events[0]["detail"]
    assert detail["roles_added"] == ["一般"]
    failed = "\n".join(detail["failed_roles"])
    assert "権限不足" in failed and "HTTP 500" in failed
    # 一時的な失敗（権限不足・HTTP エラー）の分は、あとで手動復元できるよう保存を残す。
    retry = await sticky_service.get_snapshot(db, GUILD, USER)
    assert retry is not None and retry.role_ids == [forbidden_role.id, http_role.id]


async def test_join_with_disabled_feature_keeps_snapshot_without_restoring(bot, db):
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    await sticky_service.update_settings(db, GUILD, enabled=False, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [role.id])
    member = _member([], guild=guild)
    await _cog(bot).on_member_join(member)
    member.add_roles.assert_not_awaited()
    # 機能が OFF のあいだは保存を消さない（あとで有効にして手動復元できる）。
    assert await sticky_service.count_snapshots(db, GUILD) == 1


async def test_join_fails_closed_when_guild_settings_unreadable_and_keeps_snapshot(bot, db, monkeypatch):
    await _enable_logging(db)
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [role.id])

    async def broken(_db, _guild_id):
        raise RuntimeError("boom")

    # `bot.load_extension()` が読み込んだ Cog 側のモジュール辞書を差し替える。
    cog = _cog(bot)
    function = getattr(cog.on_member_join, "__func__", cog.on_member_join)
    monkeypatch.setitem(function.__globals__, "get_guild_settings", broken)
    member = _member([], guild=guild)
    await cog.on_member_join(member)
    member.add_roles.assert_not_awaited()
    # 判定できないときは復元せず、保存を残して手動復元できるようにする。
    assert await sticky_service.count_snapshots(db, GUILD) == 1
    assert await _events(db, "sticky_role_restore") == []


async def test_join_skips_and_keeps_snapshot_when_member_is_quarantined_or_timed_out(bot, db):
    role = FakeRole(10, "一般")
    quarantine = FakeRole(18, "隔離")
    guild = FakeGuild([role, quarantine])
    await guild_settings.update_settings(db, GUILD, quarantine_role_id=quarantine.id)
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    cog = _cog(bot)

    await sticky_service.save_snapshot(db, GUILD, USER, [role.id])
    member = _member([quarantine], guild=guild)
    await cog.on_member_join(member)
    member.add_roles.assert_not_awaited()
    assert await sticky_service.count_snapshots(db, GUILD) == 1

    timed_out = _member([], guild=guild, timed_out_until=datetime.now(UTC) + timedelta(hours=1))
    await cog.on_member_join(timed_out)
    timed_out.add_roles.assert_not_awaited()
    assert await sticky_service.count_snapshots(db, GUILD) == 1


async def test_join_stops_restoring_when_member_becomes_quarantined_during_restore(bot, db):
    await _enable_logging(db)
    first = FakeRole(10, "一般")
    second = FakeRole(11, "常連")
    quarantine = FakeRole(18, "隔離")
    guild = FakeGuild([first, second, quarantine])
    await guild_settings.update_settings(db, GUILD, quarantine_role_id=quarantine.id)
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [first.id, second.id])

    member = _member([], guild=guild)

    async def add_roles(role, *, reason=None):
        # 別のリスナー（AntiRaid など）が隔離ロールを付けたことにする。
        member.roles.append(quarantine)

    member.add_roles = AsyncMock(side_effect=add_roles)
    await _cog(bot).on_member_join(member)
    # 最初の 1 件は付与、隔離に気づいた時点で残りは中断して再試行用に保存する。
    attempted = [call.args[0].id for call in member.add_roles.await_args_list]
    assert attempted == [first.id]
    snapshot = await sticky_service.get_snapshot(db, GUILD, USER)
    assert snapshot is not None and snapshot.role_ids == [second.id]
    events = await _events(db, "sticky_role_restore")
    assert any("隔離中またはタイムアウト中" in line for line in events[0]["detail"]["skipped_roles"])


# --------------------------------------------------------------------------- #
# コマンド
# --------------------------------------------------------------------------- #
async def test_toggle_command_and_capabilities(bot, db):
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    await sticky_service.update_settings(db, GUILD, role_ids=[role.id], mode="selected")
    author = _actor(guild=guild)
    ctx = _ctx(bot, guild, author)
    toggle = _subcommand(bot, "toggle")

    await toggle.callback(_cog(bot), ctx, "on")
    assert (await sticky_service.get_settings(db, GUILD)).enabled is True
    events = await _events(db, "sticky_role_admin_action")
    assert not events  # 監査ログが OFF のギルドでは書かない

    await toggle.callback(_cog(bot), ctx, "on")
    # すでに ON なら「変更ありません」。
    assert "変更ありません" in ctx.reply.await_args.kwargs["embed"].title

    await toggle.callback(_cog(bot), ctx, "off")
    assert (await sticky_service.get_settings(db, GUILD)).enabled is False

    # 有効化には manage_roles が必要。
    weak = _actor(manage_guild=True, manage_roles=False, guild=guild)
    await toggle.callback(_cog(bot), _ctx(bot, guild, weak), "on")
    assert (await sticky_service.get_settings(db, GUILD)).enabled is False


async def test_mode_allow_exclude_retention_commands(bot, db):
    role_a = FakeRole(10, "一般")
    role_b = FakeRole(11, "常連")
    dangerous = FakeRole(12, "管理者", permissions=discord.Permissions(administrator=True).value)
    admin_role = FakeRole(13, "管理者/Mod")
    guild = FakeGuild([role_a, role_b, dangerous, admin_role])
    await guild_settings.update_settings(db, GUILD, admin_role_ids=[admin_role.id])
    author = _actor(guild=guild)
    cog = _cog(bot)

    # allow: 安全なロールだけ通る（ロール名で指定する）。
    ctx = _ctx(bot, guild, author)
    await _subcommand(bot, "allow").callback(cog, ctx, "一般 常連")
    assert (await sticky_service.get_settings(db, GUILD)).role_ids == [10, 11]

    ctx = _ctx(bot, guild, author)
    await _subcommand(bot, "allow").callback(cog, ctx, "管理者 管理者/Mod")
    assert (await sticky_service.get_settings(db, GUILD)).role_ids == [10, 11]
    assert "対象ロールにできないロールがあります" in ctx.reply.await_args.kwargs["embed"].title

    # 空で解除。
    await _subcommand(bot, "allow").callback(cog, _ctx(bot, guild, author), "")
    assert (await sticky_service.get_settings(db, GUILD)).role_ids == []

    # exclude はどのロールでも設定できる。
    await _subcommand(bot, "exclude").callback(cog, _ctx(bot, guild, author), "常連")
    assert (await sticky_service.get_settings(db, GUILD)).excluded_role_ids == [11]
    await _subcommand(bot, "exclude").callback(cog, _ctx(bot, guild, author), None)
    assert (await sticky_service.get_settings(db, GUILD)).excluded_role_ids == []

    # retention の境界。
    ctx = _ctx(bot, guild, author)
    await _subcommand(bot, "retention").callback(cog, ctx, 91)
    assert "設定を確認してください" in ctx.reply.await_args.kwargs["embed"].title
    await _subcommand(bot, "retention").callback(cog, _ctx(bot, guild, author), 14)
    assert (await sticky_service.get_settings(db, GUILD)).retention_days == 14

    # mode の切替（無効中は自由、有効中に all_safe へは階層と manage_roles が必要）。
    ctx = _ctx(bot, guild, author)
    await _subcommand(bot, "mode").callback(cog, ctx, "all_safe")
    assert (await sticky_service.get_settings(db, GUILD)).mode == "all_safe"
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="selected")
    weak = _actor(manage_guild=True, manage_roles=False, guild=guild)
    ctx = _ctx(bot, guild, weak)
    await _subcommand(bot, "mode").callback(cog, ctx, "all_safe")
    assert (await sticky_service.get_settings(db, GUILD)).mode == "selected"
    assert "ロールの管理" in ctx.reply.await_args.kwargs["embed"].description
    # manage_roles はあるが Bot より下の階層の人は all_safe へ切り替えられない。
    low = _actor(manage_guild=True, manage_roles=True, guild=guild, top_position=50)
    ctx = _ctx(bot, guild, low)
    await _subcommand(bot, "mode").callback(cog, ctx, "all_safe")
    assert (await sticky_service.get_settings(db, GUILD)).mode == "selected"
    assert "Bot の最上位ロール以上" in ctx.reply.await_args.kwargs["embed"].description
    ctx = _ctx(bot, guild, author)
    await _subcommand(bot, "mode").callback(cog, ctx, "all_safe")
    assert (await sticky_service.get_settings(db, GUILD)).mode == "all_safe"


async def test_toggle_all_safe_requires_hierarchy(bot, db):
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    await sticky_service.update_settings(db, GUILD, mode="all_safe")
    toggle = _subcommand(bot, "toggle")
    cog = _cog(bot)
    # manage_roles はあるが Bot より下の階層の人は all_safe を有効にできない。
    low = _actor(manage_guild=True, manage_roles=True, guild=guild, top_position=50)
    ctx = _ctx(bot, guild, low)
    await toggle.callback(cog, ctx, "on")
    assert (await sticky_service.get_settings(db, GUILD)).enabled is False
    assert "Bot の最上位ロール以上" in ctx.reply.await_args.kwargs["embed"].description
    # 管理者（Administrator）なら階層に関係なく有効にできる。
    admin = _actor(manage_guild=True, manage_roles=True, guild=guild, top_position=1, administrator=True)
    await toggle.callback(cog, _ctx(bot, guild, admin), "on")
    assert (await sticky_service.get_settings(db, GUILD)).enabled is True


async def test_leave_with_no_eligible_roles_clears_older_snapshot(bot, db):
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="selected", role_ids=[role.id])
    await _cog(bot).on_member_remove(_member([role], guild=guild))
    assert await sticky_service.count_snapshots(db, GUILD) == 1
    # 対象ロールを外したあとの退出では、前回の保存を消す（古いロールを戻さない）。
    await sticky_service.update_settings(db, GUILD, role_ids=[])
    await _cog(bot).on_member_remove(_member([role], guild=guild))
    assert await sticky_service.count_snapshots(db, GUILD) == 0
    # 機能が OFF のあいだの退出でも古い保存を消す。
    await sticky_service.update_settings(db, GUILD, role_ids=[role.id])
    await _cog(bot).on_member_remove(_member([role], guild=guild))
    assert await sticky_service.count_snapshots(db, GUILD) == 1
    await sticky_service.update_settings(db, GUILD, enabled=False)
    await _cog(bot).on_member_remove(_member([role], guild=guild))
    assert await sticky_service.count_snapshots(db, GUILD) == 0


async def test_manual_restore_refuses_moderated_member_and_checks_hierarchy(bot, db):
    low_role = FakeRole(10, "一般", position=5)
    high_role = FakeRole(11, "上のロール", position=50)
    quarantine = FakeRole(18, "隔離")
    guild = FakeGuild([low_role, high_role, quarantine])
    await guild_settings.update_settings(db, GUILD, quarantine_role_id=quarantine.id)
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="selected", role_ids=[10, 11])
    cog = _cog(bot)

    # 隔離中は保存を消さずに拒否する。
    await sticky_service.save_snapshot(db, GUILD, USER, [low_role.id])
    target = _member([quarantine], guild=guild)
    ctx = _ctx(bot, guild, _actor(guild=guild))
    await _subcommand(bot, "restore").callback(cog, ctx, target)
    assert "隔離中" in ctx.reply.await_args.kwargs["embed"].description
    assert await sticky_service.count_snapshots(db, GUILD) == 1

    # 実行者より上のロールはスキップする（manage_roles を持っていても階層が上）。
    await sticky_service.save_snapshot(db, GUILD, USER, [low_role.id, high_role.id])
    mid = _actor(guild=guild, top_position=30)
    target = _member([], guild=guild)
    ctx = _ctx(bot, guild, mid)
    await _subcommand(bot, "restore").callback(cog, ctx, target)
    added = [call.args[0].id for call in target.add_roles.await_args_list]
    assert added == [low_role.id]
    embed = ctx.reply.await_args.kwargs["embed"]
    skipped_values = [item.value for item in embed.fields if item.name == "スキップしたロール"]
    assert skipped_values and "上のロール" in skipped_values[0]

    # all_safe の手動復元は Bot 以上の階層を持つ人だけ。
    await sticky_service.update_settings(db, GUILD, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [low_role.id])
    low = _actor(guild=guild, top_position=50)
    ctx = _ctx(bot, guild, low)
    target = _member([], guild=guild)
    await _subcommand(bot, "restore").callback(cog, ctx, target)
    assert "Bot の最上位ロール以上" in ctx.reply.await_args.kwargs["embed"].description
    assert await sticky_service.count_snapshots(db, GUILD) == 1


def test_public_problem_hides_private_channel_names():
    assert sticky_service.public_problem(None) == ""
    assert sticky_service.public_problem("危険な権限（`administrator`）を持つため付与できません。") == (
        "危険な権限（`administrator`）を持つため付与できません。"
    )
    problem = "`ロール` は非公開チャンネル（#secret-staff）を閲覧できる上書きが付いているため設定できません。"
    summary = sticky_service.public_problem(problem)
    assert summary == sticky_service.CHANNEL_PROBLEM_SUMMARY
    assert "secret-staff" not in summary


async def test_restore_command_manual(bot, db):
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    author = _actor(guild=guild)
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [role.id])
    target = _member([], guild=guild)
    ctx = _ctx(bot, guild, author)
    await _subcommand(bot, "restore").callback(_cog(bot), ctx, target)

    target.add_roles.assert_awaited_once()
    assert target.add_roles.await_args.kwargs["reason"] == sticky_roles_cog.MANUAL_RESTORE_REASON
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "スティッキーロールの手動復元"

    # 2 回目は保存済みが無いので案内だけ。
    ctx2 = _ctx(bot, guild, author)
    await _subcommand(bot, "restore").callback(_cog(bot), ctx2, target)
    assert "保存済みのロールがありません" in ctx2.reply.await_args.kwargs["embed"].title


async def test_status_command_shows_panel_and_view(bot, db):
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    await sticky_service.update_settings(db, GUILD, role_ids=[role.id])
    ctx = _ctx(bot, guild, _actor(guild=guild))
    await _subcommand(bot, "status").callback(_cog(bot), ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "スティッキーロール設定"
    assert any(child.custom_id == "stickyroles:toggle" for child in ctx.reply.await_args.kwargs["view"].children)


# --------------------------------------------------------------------------- #
# 永続 View の ON/OFF
# --------------------------------------------------------------------------- #
def _interaction(bot, guild: FakeGuild, user: MagicMock) -> SimpleNamespace:
    return SimpleNamespace(
        client=bot,
        guild=guild,
        user=user,
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock(), is_done=lambda: False),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def test_view_toggle_requires_permission_and_switches(bot, db):
    role = FakeRole(10, "一般")
    guild = FakeGuild([role])
    await sticky_service.update_settings(db, GUILD, mode="selected", role_ids=[role.id])
    view = sticky_roles_cog.StickyRolesView()

    # manage_guild なしは拒否。
    weak = _actor(manage_guild=False, guild=guild)
    interaction = _interaction(bot, guild, weak)
    await view.toggle_enabled(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "権限がありません" in embed.title
    assert (await sticky_service.get_settings(db, GUILD)).enabled is False

    # manage_guild ありは ON → パネルを描き直す。
    ok_user = _actor(guild=guild)
    interaction = _interaction(bot, guild, ok_user)
    await view.toggle_enabled(interaction)
    assert (await sticky_service.get_settings(db, GUILD)).enabled is True
    interaction.response.edit_message.assert_awaited_once()
    assert interaction.followup.send.await_args.kwargs["embed"].title == "設定を変更しました"


async def test_cleanup_loop_purges_expired(bot, db):
    await sticky_service.save_snapshot(
        db, GUILD, USER, [1], retention_days=1, now=datetime.now(UTC) - timedelta(days=2)
    )
    cog = _cog(bot)
    # ループの本体だけを直接呼び出して期限切れの掃除を確かめる（タスクは起動しない）。
    await cog.cleanup_loop.coro(cog)
    assert await sticky_service.count_snapshots(db, GUILD) == 0


def test_sticky_roles_role_helpers():
    safe = FakeRole(10, "一般")
    dangerous = FakeRole(11, "管理者", permissions=discord.Permissions(administrator=True).value)
    above = FakeRole(12, "上", position=100)
    guild = FakeGuild([safe, dangerous, above])
    settings = GuildSettings(guild_id=GUILD)
    assert sticky_roles_cog.restore_block_problem(guild, safe, settings) is None
    assert sticky_roles_cog.restore_block_problem(guild, dangerous, settings) is not None
    assert sticky_roles_cog.restore_block_problem(guild, above, settings) is not None
    assert (
        sticky_roles_cog.restore_block_problem(guild, safe, GuildSettings(guild_id=GUILD, admin_role_ids=[10]))
        is not None
    )


async def test_leave_does_not_save_temp_roles(bot, db):
    """期限付きロールはスティッキーロールに保存しない（期限を無視した復元を防ぐ）。"""
    safe = FakeRole(10, "一般")
    temp = FakeRole(11, "期限付き")
    guild = FakeGuild([safe, temp])
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    await temp_service.grant(
        db, guild_id=GUILD, user_id=USER, role_id=temp.id, granted_by=7, duration_seconds=3600, now=NOW
    )
    await _cog(bot).on_member_remove(_member([safe, temp], guild=guild))
    snapshot = await sticky_service.get_snapshot(db, GUILD, USER)
    assert snapshot is not None
    assert snapshot.role_ids == [safe.id]


async def test_join_does_not_restore_roles_with_active_temp_record(bot, db):
    """古い保存に期限付きロールが残っていても、有効な期限付きの記録がある役割は復元しない。"""
    safe = FakeRole(10, "一般")
    temp = FakeRole(11, "期限付き")
    guild = FakeGuild([safe, temp])
    await sticky_service.update_settings(db, GUILD, enabled=True, mode="all_safe")
    await sticky_service.save_snapshot(db, GUILD, USER, [safe.id, temp.id])
    await temp_service.grant(
        db, guild_id=GUILD, user_id=USER, role_id=temp.id, granted_by=7, duration_seconds=3600, now=NOW
    )
    member = _member([], guild=guild)
    await _cog(bot).on_member_join(member)
    added = [call.args[0].id for call in member.add_roles.await_args_list]
    assert added == [safe.id]
