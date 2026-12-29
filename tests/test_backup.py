"""サーバー構成バックアップ（`backup`）のサービスと Cog のテスト。

- スキーマ v16 への移行（既存スナップショットを壊さない・旧行も読める）
- 最大 3 枠（手動は自動で押し出さない・自動は古い自動だけ消す・満杯なら見送り）
- 定期自動保存（既定 OFF・変更なしスキップ・間隔の下限/上限・期限判定）
- payload のハッシュ・サイズ上限・削除
- スナップショットに保存する項目（topic / slowmode / nsfw / VC の bitrate・人数上限・managed）
- コマンドの権限（削除はサーバーオーナー限定・作成/一覧/設定は manage_guild）
"""

from __future__ import annotations

import ast
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest
from discord.ext import commands

import main as main_module
from cogs import backup as backup_cog
from cogs.ui import snapshot_payload
from services import backup
from services import database as database_module
from services import logging as audit_service

ROOT = Path(__file__).resolve().parents[1]
GUILD = 100
OTHER_GUILD = 200


# --------------------------------------------------------------------------- #
# スキーマ v16 への移行
# --------------------------------------------------------------------------- #
async def test_migrate_from_v15_keeps_old_snapshots_and_adds_columns(tmp_path):
    """v15 の DB を開いても、旧形式のスナップショットを読める（列は既定値で増える）。"""
    path = tmp_path / "v15.db"
    payload = {
        "guild": {"id": 5, "name": "旧サーバー"},
        "roles": [{"id": 1, "name": "管理者"}, {"id": 2, "name": "メンバー"}],
        "channels": [{"id": 3, "name": "general", "type": "text"}],
    }
    conn = await aiosqlite.connect(path)
    for version, script in database_module.MIGRATIONS:
        if version > 15:
            break
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (15)")
    await conn.execute(
        "INSERT INTO backups (guild_id, created_at, payload) VALUES (?, ?, ?)",
        (5, "2026-12-01T00:00:00+00:00", json.dumps(payload, ensure_ascii=False)),
    )
    await conn.commit()
    await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        snapshots = await backup.list_snapshots(database, 5)
        assert len(snapshots) == 1
        old = snapshots[0]
        assert old.kind == backup.KIND_MANUAL
        assert old.created_by is None
        assert old.schema_version is None
        # 旧行でも payload から件数・ハッシュ・サイズを導出して一覧・詳細に出せる。
        assert old.role_count == 2
        assert old.channel_count == 1
        assert old.payload_hash == backup.payload_hash(payload)
        assert old.size_bytes and old.size_bytes > 0
        assert old.payload == payload
        assert (await backup.get_config(database, 5)).auto_enabled is False
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# 基本の CRUD・ハッシュ・サイズ
# --------------------------------------------------------------------------- #
async def test_create_list_and_latest(db):
    first = await backup.create_snapshot(db, guild_id=GUILD, payload={"name": "first"}, created_by=11)
    second = await backup.create_snapshot(db, guild_id=GUILD, payload={"name": "second"})
    assert first.id < second.id
    assert second.kind == backup.KIND_MANUAL
    assert second.created_by is None
    assert second.schema_version == backup.SNAPSHOT_SCHEMA_VERSION
    assert second.size_bytes == len(backup.canonical_json({"name": "second"}).encode("utf-8"))

    snapshots = await backup.list_snapshots(db, GUILD)
    assert [item.id for item in snapshots] == [second.id, first.id]
    latest = await backup.latest(db, GUILD)
    assert latest is not None
    assert latest.id == second.id
    assert latest.payload == {"name": "second"}
    assert await backup.count_snapshots(db, GUILD) == 2


async def test_latest_none_for_unknown_guild(db):
    assert await backup.latest(db, 123) is None
    assert await backup.get_snapshot(db, 123, 1) is None


def test_hash_is_stable_and_ignores_key_order():
    assert backup.payload_hash({"a": 1, "b": 2}) == backup.payload_hash({"b": 2, "a": 1})
    assert backup.payload_hash({"a": 1}) != backup.payload_hash({"a": 2})
    assert len(backup.payload_hash({})) == 64


# --------------------------------------------------------------------------- #
# 最大 3 枠
# --------------------------------------------------------------------------- #
async def test_manual_is_limited_to_three_slots(db):
    for index in range(backup.MAX_SLOTS):
        await backup.create_snapshot(db, guild_id=GUILD, payload={"n": index})
    with pytest.raises(backup.BackupLimitReached) as excinfo:
        await backup.create_snapshot(db, guild_id=GUILD, payload={"n": 99})
    # 案内どおり `/backup delete` を促す（現在の件数も出す）。
    assert "/backup delete" in str(excinfo.value)
    assert "現在 3 件" in str(excinfo.value)
    assert await backup.count_snapshots(db, GUILD) == backup.MAX_SLOTS


async def test_auto_replaces_only_the_oldest_auto_backup(db):
    manual_one = await backup.create_snapshot(db, guild_id=GUILD, payload={"n": 1})
    old_auto = await backup.create_snapshot(db, guild_id=GUILD, payload={"n": 2}, kind=backup.KIND_AUTO)
    manual_two = await backup.create_snapshot(db, guild_id=GUILD, payload={"n": 3})
    config, _ = await backup.save_config(db, GUILD, auto_enabled=True, updated_by=7)
    assert config.auto_enabled is True

    result = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 4})
    assert result.status == backup.AUTO_CREATED
    assert result.backup is not None
    remaining = {item.id for item in await backup.list_snapshots(db, GUILD, limit=10)}
    assert remaining == {manual_one.id, manual_two.id, result.backup.id}
    # 手動は消えず、古い自動だけが消える。
    assert await backup.get_snapshot(db, GUILD, old_auto.id) is None
    assert await backup.slot_counts(db, GUILD) == (2, 1)


async def test_auto_is_skipped_when_all_slots_are_manual(db):
    for index in range(backup.MAX_SLOTS):
        await backup.create_snapshot(db, guild_id=GUILD, payload={"n": index})
    await backup.save_config(db, GUILD, auto_enabled=True, updated_by=7)
    before = {item.id for item in await backup.list_snapshots(db, GUILD, limit=10)}

    result = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 99})
    assert result.status == backup.AUTO_BLOCKED
    assert result.backup is None
    assert "/backup delete" in (result.reason or "")
    after = {item.id for item in await backup.list_snapshots(db, GUILD, limit=10)}
    assert before == after
    config = await backup.get_config(db, GUILD)
    assert config.last_skip_reason == backup.SKIP_MANUAL_FULL
    assert config.last_skip_at is not None
    # 見送り直後は、同じ間隔の中で再試行しない（毎時の再通知を防ぐ）。
    assert await backup.due_guilds(db, now=datetime.now(UTC) + timedelta(hours=1)) == []


async def test_legacy_rows_over_the_slot_limit_are_trimmed_by_auto(db):
    """旧バージョンで 3 件を超えた行が残っていても、自動保存は古い自動だけを消して 3 枠に戻す。"""
    first = await backup.create_snapshot(db, guild_id=GUILD, payload={"n": 1})
    second = await backup.create_snapshot(db, guild_id=GUILD, payload={"n": 2})
    # 旧バージョンで保存された「自動」2 件を直接入れる（当時は上限が無かった）。
    legacy_ids = []
    for index, created_at in enumerate(("2026-11-01T00:00:00+00:00", "2026-11-02T00:00:00+00:00")):
        await db.write(
            "INSERT INTO backups (guild_id, created_at, payload, kind) VALUES (?, ?, ?, 'auto')",
            (GUILD, created_at, json.dumps({"legacy": index})),
        )
        latest = await backup.latest(db, GUILD, kind=backup.KIND_AUTO)
        assert latest is not None
        legacy_ids.append(latest.id)
    assert await backup.count_snapshots(db, GUILD) == 4
    assert len(await backup.list_snapshots(db, GUILD, limit=10)) == 4

    await backup.save_config(db, GUILD, auto_enabled=True, updated_by=7)
    result = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 99})
    assert result.status == backup.AUTO_CREATED
    assert await backup.count_snapshots(db, GUILD) == backup.MAX_SLOTS
    for legacy_id in legacy_ids:
        assert await backup.get_snapshot(db, GUILD, legacy_id) is None  # 古い自動は消える
    assert await backup.get_snapshot(db, GUILD, first.id) is not None  # 手動は残る
    assert await backup.get_snapshot(db, GUILD, second.id) is not None


# --------------------------------------------------------------------------- #
# 定期自動保存
# --------------------------------------------------------------------------- #
async def test_auto_save_is_off_by_default_and_writes_nothing(db):
    result = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 1})
    assert result.status == backup.AUTO_DISABLED
    assert await backup.count_snapshots(db, GUILD) == 0
    config = await backup.get_config(db, GUILD)
    assert config.auto_enabled is False
    assert config.interval_hours == backup.DEFAULT_INTERVAL_HOURS
    assert config.updated_at is None


async def test_auto_save_skips_when_payload_is_unchanged(db):
    await backup.save_config(db, GUILD, auto_enabled=True, updated_by=7)
    first_at = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
    first = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 1}, now=first_at)
    assert first.status == backup.AUTO_CREATED
    assert first.backup is not None

    second_at = first_at + timedelta(hours=24)
    second = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 1}, now=second_at)
    assert second.status == backup.AUTO_UNCHANGED
    assert await backup.count_snapshots(db, GUILD) == 1
    config = await backup.get_config(db, GUILD)
    assert config.last_auto_hash == first.backup.payload_hash
    assert config.last_skip_reason == backup.SKIP_UNCHANGED
    # 「確認した時刻」は進める（次に変更があったとき保存できるように）。
    assert config.last_auto_at is not None and config.last_auto_at.startswith("2026-12-13")

    third = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 2}, now=second_at + timedelta(hours=24))
    assert third.status == backup.AUTO_CREATED


async def test_payload_over_the_limit_is_rejected(db):
    huge = {"blob": "x" * (backup.MAX_PAYLOAD_BYTES + 10)}
    with pytest.raises(backup.PayloadTooLarge):
        await backup.create_snapshot(db, guild_id=GUILD, payload=huge)
    assert await backup.count_snapshots(db, GUILD) == 0

    await backup.save_config(db, GUILD, auto_enabled=True, updated_by=7)
    result = await backup.create_auto_snapshot(db, guild_id=GUILD, payload=huge)
    assert result.status == backup.AUTO_TOO_LARGE
    assert await backup.count_snapshots(db, GUILD) == 0
    assert (await backup.get_config(db, GUILD)).last_skip_reason == backup.SKIP_TOO_LARGE


async def test_interval_is_bounded_and_saved_with_changes(db):
    for value in (backup.MIN_INTERVAL_HOURS - 1, backup.MAX_INTERVAL_HOURS + 1, "abc"):
        with pytest.raises(ValueError):
            await backup.save_config(db, GUILD, interval_hours=value)  # type: ignore[arg-type]

    config, changes = await backup.save_config(db, GUILD, auto_enabled=True, interval_hours=6, updated_by=42)
    assert config.auto_enabled is True
    assert config.interval_hours == 6
    assert set(changes) == {"auto_enabled", "interval_hours"}
    assert config.updated_by == 42 and config.updated_at

    # 同じ値なら書き込まない（更新時刻も進めない）。
    again, no_changes = await backup.save_config(db, GUILD, auto_enabled=True, interval_hours=6, updated_by=99)
    assert no_changes == {}
    assert again.updated_by == 42
    assert await backup.get_config(db, GUILD) == again


async def test_due_guilds_respects_interval_and_skip_time(db):
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    blocked_guild = 300
    await backup.save_config(db, GUILD, auto_enabled=True, interval_hours=6, updated_by=1)
    await backup.save_config(db, OTHER_GUILD, auto_enabled=False, updated_by=1)

    # 未実行のギルドは期限が来ている。
    assert await backup.due_guilds(db, now=now) == [GUILD]

    await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 1}, now=now - timedelta(hours=7))
    assert await backup.due_guilds(db, now=now) == [GUILD]

    await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 2}, now=now - timedelta(hours=1))
    assert await backup.due_guilds(db, now=now) == []

    # 見送ったギルドも、見送りから間隔が経つまでは再試行しない。
    await backup.save_config(db, blocked_guild, auto_enabled=True, interval_hours=6, updated_by=1)
    for index in range(backup.MAX_SLOTS):
        await backup.create_snapshot(db, guild_id=blocked_guild, payload={"n": index})
    skipped = await backup.create_auto_snapshot(
        db, guild_id=blocked_guild, payload={"n": 9}, now=now - timedelta(hours=1)
    )
    assert skipped.status == backup.AUTO_BLOCKED
    assert await backup.due_guilds(db, now=now) == []

    assert set(await backup.due_guilds(db, now=now + timedelta(hours=6))) == {GUILD, blocked_guild}


async def test_next_due_at_is_none_while_disabled(db):
    config = await backup.get_config(db, GUILD)
    assert config.next_due_at() is None
    await backup.save_config(db, GUILD, auto_enabled=True, updated_by=1)
    await backup.create_auto_snapshot(
        db, guild_id=GUILD, payload={"n": 1}, now=datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    )
    config = await backup.get_config(db, GUILD)
    assert config.next_due_at() == "2026-12-13T00:00:00+00:00"


def test_describe_change_is_japanese():
    assert "ON" in backup.describe_change("auto_enabled", {"before": False, "after": True})
    assert "6 時間" in backup.describe_change("interval_hours", {"before": 24, "after": 6})


# --------------------------------------------------------------------------- #
# 削除
# --------------------------------------------------------------------------- #
async def test_delete_snapshot_only_touches_its_own_guild(db):
    mine = await backup.create_snapshot(db, guild_id=GUILD, payload={"n": 1})
    theirs = await backup.create_snapshot(db, guild_id=OTHER_GUILD, payload={"n": 2})

    assert await backup.delete_snapshot(db, GUILD, theirs.id) is None
    assert await backup.get_snapshot(db, OTHER_GUILD, theirs.id) is not None

    deleted = await backup.delete_snapshot(db, GUILD, mine.id)
    assert deleted is not None and deleted.id == mine.id
    assert await backup.get_snapshot(db, GUILD, mine.id) is None


# --------------------------------------------------------------------------- #
# スナップショットの項目
# --------------------------------------------------------------------------- #
def _fake_guild() -> SimpleNamespace:
    def channel(**kwargs: object) -> SimpleNamespace:
        base = {
            "id": 1,
            "name": "general",
            "type": "text",
            "position": 0,
            "category_id": None,
            "overwrites": {},
            "topic": None,
            "slowmode_delay": None,
            "nsfw": None,
            "bitrate": None,
            "user_limit": None,
        }
        base.update(kwargs)
        return SimpleNamespace(**base)

    role = SimpleNamespace(
        id=9,
        name="Member",
        position=1,
        permissions=SimpleNamespace(value=1024),
        color=SimpleNamespace(value=0),
        hoist=False,
        mentionable=True,
        managed=False,
    )
    return SimpleNamespace(
        id=GUILD,
        name="テスト",
        channels=[
            channel(id=11, name="general", topic="ルール", slowmode_delay=10, nsfw=False),
            channel(id=12, name="ボイス", type="voice", position=1, bitrate=64000, user_limit=5),
        ],
        roles=[role],
    )


def test_snapshot_payload_saves_topic_slowmode_nsfw_and_voice_settings():
    payload = snapshot_payload(_fake_guild())
    text, voice = payload["channels"]
    assert text["topic"] == "ルール"
    assert text["slowmode_delay"] == 10
    assert text["nsfw"] is False
    assert voice["bitrate"] == 64000
    assert voice["user_limit"] == 5
    assert payload["roles"][0]["managed"] is False
    # 保存した payload はそのまま 3 枠のバックアップに使える。
    assert backup.payload_size(payload) > 0


def test_out_of_scope_is_documented():
    for item in ("メッセージ履歴", "メンバーのロール付与", "BAN", "招待", "Webhook", "絵文字"):
        assert item in backup.OUT_OF_SCOPE_TEXT
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    for item in ("メッセージ履歴", "メンバーのロール付与", "BAN", "招待", "Webhook", "絵文字"):
        assert item in spec


# --------------------------------------------------------------------------- #
# Cog・コマンドの権限
# --------------------------------------------------------------------------- #
def _command_source_text() -> str:
    """`cogs/backup/` パッケージの全モジュールを連結したソース。"""
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / "cogs" / "backup").glob("*.py")))


def _command_functions() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """パッケージ内の全関数（権限デコレータの確認用）。"""
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for path in sorted((ROOT / "cogs" / "backup").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(node.name, node)
    return functions


def _decorator_names(node: ast.FunctionDef) -> set[str]:
    names: set[str] = set()
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute):
            names.add(target.attr)
        elif isinstance(target, ast.Name):
            names.add(target.id)
    return names


def test_delete_command_is_guild_owner_only_and_others_need_manage_guild():
    functions = _command_functions()
    delete = functions["delete_command"]
    names = _decorator_names(delete)
    assert "guild_owner_only" in names
    assert "is_owner" not in names  # Bot オーナーではない（サーバーオーナー）
    for name in (
        "create_command",
        "list_command",
        "show_command",
        "auto_toggle",
        "auto_on",
        "auto_off",
        "auto_interval",
    ):
        assert "has_guild_permissions" in _decorator_names(functions[name]), name


def test_delete_view_is_persistent_and_checks_owner_every_press():
    source = _command_source_text()
    assert "timeout=None" in source
    assert "backup:delete:confirm" in source and "backup:delete:cancel" in source
    # 押されたときに、その場の guild.owner_id で再確認する。
    assert "interaction.user.id != interaction.guild.owner_id" in source


def test_backup_commands_are_registered_as_hybrid(bot):
    cog = bot.get_cog("Backup")
    assert cog is not None
    names = {command.qualified_name for command in cog.walk_commands()}
    assert {
        "backup",
        "backup create",
        "backup list",
        "backup show",
        "backup delete",
        "backup auto",
        "backup auto status",
        "backup auto toggle",
        "backup auto on",
        "backup auto off",
        "backup auto interval",
    } <= names
    for command in cog.walk_commands():
        assert isinstance(command, (commands.HybridCommand, commands.HybridGroup)), command.qualified_name


def test_auto_loop_runs_hourly_and_waits_for_ready(bot):
    cog = bot.get_cog("Backup")
    assert cog.auto_save_loop.hours == 1
    # 起動前（ログイン前）は開始しない。`on_ready` で開始する。
    assert not cog.auto_save_loop.is_running()
    assert callable(cog.on_ready)


# --------------------------------------------------------------------------- #
# レビュー指摘の回帰テスト
# --------------------------------------------------------------------------- #
async def test_auto_save_recreates_after_the_only_auto_backup_is_deleted(db):
    """残余の自動バックアップが無いときは、設定の古いハッシュで「変更なし」にしない。"""
    await backup.save_config(db, GUILD, auto_enabled=True, updated_by=7)
    first = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 1})
    assert first.status == backup.AUTO_CREATED
    assert first.backup is not None
    assert await backup.delete_snapshot(db, GUILD, first.backup.id) is not None
    assert await backup.count_snapshots(db, GUILD) == 0

    again = await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 1})
    assert again.status == backup.AUTO_CREATED
    assert again.backup is not None
    assert await backup.count_snapshots(db, GUILD) == 1


async def test_next_due_at_uses_the_newer_of_save_and_skip(db):
    """成功した保存より新しい見送りがあれば、次回はその見送りから数える。"""
    now = datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    await backup.save_config(db, GUILD, auto_enabled=True, interval_hours=6, updated_by=1)
    await backup.create_auto_snapshot(db, guild_id=GUILD, payload={"n": 1}, now=now)
    huge = {"blob": "x" * (backup.MAX_PAYLOAD_BYTES + 10)}
    oversized = await backup.create_auto_snapshot(db, guild_id=GUILD, payload=huge, now=now + timedelta(hours=8))
    assert oversized.status == backup.AUTO_TOO_LARGE

    config = await backup.get_config(db, GUILD)
    assert config.last_skip_at is not None
    # 画面の「次回の予定」は、スケジューラと同じく見送り（8 時間後）を基準にする。
    assert config.next_due_at() == (now + timedelta(hours=8 + 6)).isoformat()
    assert await backup.due_guilds(db, now=now + timedelta(hours=9)) == []


async def test_oversized_attempt_does_not_touch_disabled_config(db):
    """OFF にされたギルドでは、サイズ超過でも見送り状態を書き換えない。"""
    await backup.save_config(db, GUILD, auto_enabled=False, updated_by=1)
    huge = {"blob": "x" * (backup.MAX_PAYLOAD_BYTES + 10)}
    result = await backup.create_auto_snapshot(db, guild_id=GUILD, payload=huge)
    assert result.status == backup.AUTO_DISABLED
    config = await backup.get_config(db, GUILD)
    assert config.last_skip_at is None
    assert config.last_skip_reason is None


def test_hash_ignores_channel_and_overwrite_order():
    overwrites = [
        {"target_id": 5, "target_type": "role", "allow": 1024, "deny": 0},
        {"target_id": 7, "target_type": "role", "allow": 0, "deny": 2048},
    ]
    one = {
        "channels": [
            {"id": 11, "name": "a", "position": 0, "overwrites": overwrites},
            {"id": 12, "name": "b", "position": 1, "overwrites": []},
        ],
        "roles": [{"id": 3, "name": "r"}, {"id": 1, "name": "@everyone"}],
    }
    reordered = {
        "roles": [{"id": 1, "name": "@everyone"}, {"id": 3, "name": "r"}],
        "channels": [
            {"id": 12, "name": "b", "position": 1, "overwrites": []},
            {"id": 11, "name": "a", "position": 0, "overwrites": list(reversed(overwrites))},
        ],
    }
    assert backup.payload_hash(one) == backup.payload_hash(reordered)
    # 権限のビットが変われば別の構成。
    changed_bits = {
        **one,
        "channels": [
            {
                "id": 11,
                "name": "a",
                "position": 0,
                "overwrites": [dict(overwrites[0], allow=2048), overwrites[1]],
            },
            {"id": 12, "name": "b", "position": 1, "overwrites": []},
        ],
    }
    assert backup.payload_hash(one) != backup.payload_hash(changed_bits)
    # 位置が変われば別の構成として扱う。
    changed = {
        "channels": [
            {"id": 11, "name": "a", "position": 1},
            {"id": 12, "name": "b", "position": 0},
        ],
        "roles": one["roles"],
    }
    assert backup.payload_hash(one) != backup.payload_hash(changed)


def _patch_cog_module(monkeypatch, name: str, value) -> None:
    """`cogs.backup` パッケージ内で `name` を持つモジュールすべてを差し替える。

    パッケージ分割後は関数が自分のモジュールのグローバルを見るため、呼び出し元の
    モジュールだけを差し替えると Cog まで届かない。
    """
    targets = [
        module
        for key, module in list(sys.modules.items())
        if (key == "cogs.backup" or key.startswith("cogs.backup.")) and hasattr(module, name)
    ]
    assert targets, name
    for module in targets:
        monkeypatch.setattr(module, name, value)


async def test_prefix_typo_does_not_create_a_backup(bot, db, monkeypatch):
    """.!backup ls のような打ち間違いで保存しない（未一致のサブコマンドは案内だけ）。"""
    cog = bot.get_cog("Backup")
    calls: list[str] = []

    async def fake_create(ctx):
        calls.append("create")

    async def fake_reply(ctx, *_args, **_kwargs):
        calls.append("reply")

    monkeypatch.setattr(cog, "_create", fake_create)
    _patch_cog_module(monkeypatch, "personal_reply", fake_reply)

    ctx = SimpleNamespace(guild=SimpleNamespace(id=GUILD), subcommand_passed="ls", interaction=None)
    await cog.backup_group.callback(cog, ctx)
    assert calls == ["reply"]

    # 引数なしの .!backup は従来どおり作成する。
    ctx = SimpleNamespace(guild=SimpleNamespace(id=GUILD), subcommand_passed=None, interaction=None)
    await cog.backup_group.callback(cog, ctx)
    assert calls == ["reply", "create"]


async def test_list_pages_reach_every_backup(bot, db, monkeypatch):
    """旧バージョンの超過分も、ページ送りで最後の ID まで確認できる。"""
    for index in range(12):
        await db.write(
            "INSERT INTO backups (guild_id, created_at, payload) VALUES (?, ?, ?)",
            (GUILD, f"2026-11-{index + 1:02d}T00:00:00+00:00", json.dumps({"n": index})),
        )
    cog = bot.get_cog("Backup")
    embeds: list[object] = []

    async def capture(ctx, *_args, **kwargs):
        embeds.append(kwargs["embed"])

    _patch_cog_module(monkeypatch, "personal_reply", capture)
    ctx = SimpleNamespace(guild=SimpleNamespace(id=GUILD), interaction=None)

    await cog.list_command.callback(cog, ctx, 1)
    first = embeds[-1]
    assert "`#12`" in first.description
    assert "1/2 ページ" in str(first.fields)

    await cog.list_command.callback(cog, ctx, 2)
    second = embeds[-1]
    assert "`#2`" in second.description and "`#1`" in second.description
    assert "2/2 ページ" in str(second.fields)
    # 1 ページ目に出ていない古い ID も、2 ページ目で確認できる。
    assert "`#1`" not in first.description


async def test_create_records_audit_even_if_the_reply_fails(bot, db, monkeypatch):
    """返信が失敗しても、保存できた時点で監査記録を残す。"""
    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999, updated_by=1)
    cog = bot.get_cog("Backup")
    guild = _fake_guild()
    guild.id = GUILD

    async def noop(*_args, **_kwargs):
        return None

    async def boom(*_args, **_kwargs):
        raise RuntimeError("reply failed")

    _patch_cog_module(monkeypatch, "personal_reply", boom)
    ctx = SimpleNamespace(
        guild=guild,
        author=SimpleNamespace(id=7, __str__=lambda self: "管理者"),
        defer=noop,
        interaction=None,
    )
    with pytest.raises(RuntimeError):
        await cog._create(ctx)
    assert await audit_service.count_events(db, GUILD) == 1


async def test_dashboard_creation_uses_the_shared_audit_helper(db):
    """`/setup` ダッシュボードからの作成も、コマンドと同じ `backup_create` を記録する。

    記録は Cog の外（`services/backup.py`）に置き、Cog を再読み込みしても参照が古くならない。
    """
    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999, updated_by=1)
    snapshot = await backup.create_snapshot(db, guild_id=GUILD, payload={"roles": [], "channels": []})
    await backup.record_created(db, GUILD, snapshot, actor_id=7, actor_name="管理者")
    assert await audit_service.count_events(db, GUILD) == 1
    setup_source = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted((ROOT / "cogs" / "setup").glob("*.py"))
    )
    assert "record_created(" in setup_source
    assert "from cogs.backup import" not in setup_source


async def test_record_audit_returns_none_when_logging_is_off(db):
    """監査ログが OFF のギルドでは設定を返さない（通知の宛先に使わせない）。"""
    snapshot = await backup.create_snapshot(db, guild_id=GUILD, payload={"roles": [], "channels": []})
    assert await backup.record_created(db, GUILD, snapshot, actor_id=1, actor_name="管理者") is None
    assert await backup.record_audit(db, GUILD, "backup_delete", detail={}) is None
    # 記録の直前に設定を読み直してから通知する（古い宛先に送らない）。
    source = _command_source_text()
    assert "live = await audit_service.get_config" in source


def test_generic_check_failure_stays_japanese_and_custom_message_is_used():
    generic = main_module.command_error_embed(commands.CheckFailure())
    assert "このコマンドを実行する権限がありません。" in generic.description
    custom = main_module.command_error_embed(backup_cog.GuildOwnerOnly("サーバーオーナーだけが行えます。"))
    assert custom.description == "サーバーオーナーだけが行えます。"


def test_unexpected_error_guides_retry_and_permission_error_lists_japanese_labels():
    # 予期しないエラーは番号付きの再試行手順を案内する（U4-02）。
    fallback = main_module.command_error_embed(commands.CommandError("boom"))
    assert "1)" in fallback.description and "2)" in fallback.description and "3)" in fallback.description
    assert fallback.description == main_module.UNEXPECTED_ERROR_GUIDANCE

    # スラッシュコマンドの Bot 権限不足も日本語ラベルで案内する（U4-01）。
    slash_error = main_module.command_error_embed(
        commands.BotMissingPermissions(["manage_guild", "ban_members"])
    )
    assert "Bot の権限が不足しています" in slash_error.title
    assert "サーバー管理" in slash_error.description and "メンバーをBAN" in slash_error.description
    assert "manage_guild" not in slash_error.description

    # 案内文は 3 か所（汎用フォールバックと on_tree_error の 2 か所）で定数を共有する。
    source = main_module.__file__ and open(main_module.__file__, encoding="utf-8").read()
    assert source is not None and source.count("UNEXPECTED_ERROR_GUIDANCE") == 4


def _function_node(name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    try:
        return _command_functions()[name]
    except KeyError as exc:
        raise AssertionError(f"{name} が見つかりません") from exc


def _defer_is_ephemeral(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "defer"
            and any(keyword.arg == "ephemeral" for keyword in sub.keywords)
        ):
            return True
    return False


def test_private_replies_defer_as_ephemeral():
    """「実行した人だけに表示」のギルドで、defer が公開のまま残らないようにする。"""
    assert _defer_is_ephemeral(_function_node("_create"))
    assert _defer_is_ephemeral(_function_node("delete_command"))


async def test_show_keeps_the_highest_roles_when_names_are_long(bot, db, monkeypatch):
    """名前が長くて 1024 文字に収まらないときも、位置の高いロールから順に完全な名前で見せる。"""
    roles = [{"id": index, "name": f"ロール{index}-" + "あ" * 90, "position": index} for index in range(1, 31)]
    snapshot = await backup.create_snapshot(db, guild_id=GUILD, payload={"roles": roles, "channels": []})
    cog = bot.get_cog("Backup")
    embeds: list[object] = []

    async def capture(ctx, *_args, **kwargs):
        embeds.append(kwargs["embed"])

    _patch_cog_module(monkeypatch, "personal_reply", capture)
    ctx = SimpleNamespace(guild=SimpleNamespace(id=GUILD), interaction=None)
    await cog.show_command.callback(cog, ctx, snapshot.id)
    embed = embeds[-1]
    role_field = next(item for item in embed.fields if item.name.startswith("ロール名"))
    names = role_field.value.split("、")
    assert names[0].startswith("ロール30-")  # 最上位から並ぶ
    assert "ロール1-" not in role_field.value  # 下位は上限まで
    assert len(names) < 15  # 文字数の上限で 15 件より少なくなる
    assert all(not name.endswith("…") for name in names)  # 途中で切れた名前が無い
    assert len(set(names)) == len(names)
    # 表示した件数とラベルの件数が一致する。
    assert f"{len(names)} 件" in role_field.name
    assert len(role_field.value) <= 1024


def test_owner_is_rechecked_after_claiming_the_confirmation():
    source = _command_source_text()
    # 押されたとき（`_ensure_guild_owner`）と、取得したあとの削除直前の 2 回確認する。
    assert source.count("interaction.user.id != interaction.guild.owner_id") >= 2
