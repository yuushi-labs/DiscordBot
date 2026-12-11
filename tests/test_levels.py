"""レベル・XP（`levels`）のサービスと Cog のテスト。

- XP 関数・設定・バッファ・フラッシュ・ランキング・報酬ロール（`services/levels.py`）
- 報酬ロールの付与直前の再検証（`services/role_validation.py`）
- メッセージ受信時の opt-in・除外・クールダウン（`cogs/levels.py`）
- スキーマ v13 への移行
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cogs.ui import guild_validation_snapshot
from services import levels as levels_service
from services import role_validation
from services.database import SCHEMA_VERSION, Database

GUILD = 100
OTHER_GUILD = 200


# --------------------------------------------------------------------------- #
# XP とレベルの計算
# --------------------------------------------------------------------------- #
def test_xp_thresholds_are_cumulative_and_increasing():
    assert levels_service.xp_for_level(0) == 0
    assert levels_service.xp_for_level(1) == 100
    assert levels_service.xp_for_level(2) == 250
    assert levels_service.xp_for_level(3) == 450
    thresholds = [levels_service.xp_for_level(level) for level in range(0, 50)]
    assert thresholds == sorted(thresholds)
    assert len(set(thresholds)) == len(thresholds)


def test_level_for_xp_round_trips_the_thresholds():
    for level in range(0, 60):
        threshold = levels_service.xp_for_level(level)
        assert levels_service.level_for_xp(threshold) == level
        if level > 0:
            assert levels_service.level_for_xp(threshold - 1) == level - 1


def test_level_for_xp_is_capped_and_never_negative():
    assert levels_service.level_for_xp(-5) == 0
    assert levels_service.level_for_xp(0) == 0
    huge = levels_service.xp_for_level(levels_service.MAX_LEVEL) * 10
    assert levels_service.level_for_xp(huge) == levels_service.MAX_LEVEL


def test_level_progress_reports_xp_inside_the_level():
    level, into, need = levels_service.level_progress(100 + 50)
    assert level == 1
    assert into == 50
    assert need == 150  # Lv1 → Lv2 は 250 - 100

    level, into, need = levels_service.level_progress(levels_service.xp_for_level(levels_service.MAX_LEVEL))
    assert level == levels_service.MAX_LEVEL
    assert (into, need) == (0, 0)


def test_validation_rejects_unsafe_values():
    with pytest.raises(ValueError):
        levels_service.validate_cooldown(levels_service.MIN_COOLDOWN_SECONDS - 1)
    with pytest.raises(ValueError):
        levels_service.validate_cooldown(levels_service.MAX_COOLDOWN_SECONDS + 1)
    with pytest.raises(ValueError):
        levels_service.validate_cooldown(True)
    assert levels_service.validate_cooldown("30") == 30

    with pytest.raises(ValueError):
        levels_service.validate_xp_range(30, 10)
    with pytest.raises(ValueError):
        levels_service.validate_xp_range(0, 10)
    with pytest.raises(ValueError):
        levels_service.validate_xp_range(10, levels_service.MAX_XP_PER_MESSAGE + 1)
    assert levels_service.validate_xp_range("5", "15") == (5, 15)

    with pytest.raises(ValueError):
        levels_service.validate_level(0)
    with pytest.raises(ValueError):
        levels_service.validate_level(levels_service.MAX_LEVEL + 1)
    assert levels_service.validate_level("12") == 12

    with pytest.raises(ValueError):
        levels_service.validate_xp_amount(-1)
    with pytest.raises(ValueError):
        levels_service.validate_xp_amount(levels_service.MAX_XP_AMOUNT + 1)


# --------------------------------------------------------------------------- #
# 設定（既定 OFF）
# --------------------------------------------------------------------------- #
async def test_config_defaults_to_off_without_writing_a_row(db):
    config = await levels_service.get_config(db, GUILD)
    assert config.enabled is False
    assert config.cooldown_seconds == levels_service.DEFAULT_COOLDOWN_SECONDS
    assert config.xp_min == levels_service.DEFAULT_XP_MIN
    assert config.xp_max == levels_service.DEFAULT_XP_MAX
    assert config.notify_enabled is False
    assert await levels_service.has_config(db, GUILD) is False
    assert await levels_service.count_users(db, GUILD) == 0


async def test_config_saves_changes_with_updater_and_ignores_noop(db):
    config, changes = await levels_service.save_config(db, GUILD, updated_by=7, enabled=True)
    assert config.enabled is True
    assert config.updated_by == 7
    assert config.updated_at
    assert "enabled" in changes

    same, no_changes = await levels_service.save_config(db, GUILD, updated_by=9, enabled=True)
    assert no_changes == {}
    assert same.updated_by == 7  # 変化が無ければ updated_by も動かさない

    with pytest.raises(ValueError):
        await levels_service.save_config(db, GUILD, cooldown_seconds=1)
    with pytest.raises(ValueError):
        await levels_service.save_config(db, GUILD, xp_min=50, xp_max=10)
    with pytest.raises(ValueError):
        await levels_service.save_config(db, GUILD, unknown_field=1)


async def test_excluded_channels_are_added_and_removed_one_by_one(db):
    await levels_service.save_config(db, GUILD, exclude_add=11)
    config, _ = await levels_service.save_config(db, GUILD, exclude_add=12)
    assert config.excluded_channel_ids == [11, 12]

    config, _ = await levels_service.save_config(db, GUILD, exclude_remove=11)
    assert config.excluded_channel_ids == [12]

    with pytest.raises(ValueError):
        await levels_service.save_config(db, GUILD, exclude_add=13, exclude_remove=12)


# --------------------------------------------------------------------------- #
# バッファとフラッシュ
# --------------------------------------------------------------------------- #
def test_buffer_accumulates_per_user_and_guild():
    buffer = levels_service.XPBuffer()
    buffer.add(GUILD, 1, 10, channel_id=5)
    buffer.add(GUILD, 1, 15, channel_id=6)
    buffer.add(OTHER_GUILD, 1, 20)
    assert buffer.pending_xp(GUILD, 1) == 25
    assert buffer.guild_pending(GUILD) == {1: 25}
    assert buffer.size() == 2
    assert buffer.total_xp() == 45
    assert buffer.add(GUILD, 2, 0) is False

    assert buffer.clear_user(GUILD, 1) is True
    assert buffer.pending_xp(GUILD, 1) == 0
    assert buffer.clear_guild(OTHER_GUILD) == 1
    assert buffer.size() == 0


def test_buffer_restore_puts_failed_entries_back():
    buffer = levels_service.XPBuffer()
    buffer.add(GUILD, 1, 10, channel_id=5)
    drained = buffer.drain()
    buffer.add(GUILD, 1, 7)
    buffer.restore(drained)
    assert buffer.pending_xp(GUILD, 1) == 17


async def test_flush_writes_batched_rows_and_reports_level_ups(db):
    await levels_service.save_config(db, GUILD, enabled=True)
    buffer = levels_service.XPBuffer()
    buffer.add(GUILD, 1, 120, channel_id=55)
    buffer.add(GUILD, 1, 30)
    buffer.add(GUILD, 2, 40)

    level_ups = await levels_service.flush(db, buffer)

    assert buffer.size() == 0
    user = await levels_service.get_user(db, GUILD, 1)
    assert (user.xp, user.level, user.messages) == (150, 1, 2)
    other = await levels_service.get_user(db, GUILD, 2)
    assert (other.xp, other.level) == (40, 0)
    assert [entry.user_id for entry in level_ups] == [1]
    assert level_ups[0].old_level == 0
    assert level_ups[0].new_level == 1
    assert level_ups[0].channel_id == 55


async def test_flush_can_cross_several_levels_at_once(db):
    await levels_service.save_config(db, GUILD, enabled=True)
    buffer = levels_service.XPBuffer()
    buffer.add(GUILD, 1, 2120)
    level_ups = await levels_service.flush(db, buffer)
    assert len(level_ups) == 1
    assert level_ups[0].new_level == levels_service.level_for_xp(2120) == 7
    assert level_ups[0].levels_gained == 7


async def test_flush_writes_nothing_for_disabled_or_unconfigured_guilds(db):
    await levels_service.save_config(db, GUILD, enabled=False)
    buffer = levels_service.XPBuffer()
    buffer.add(GUILD, 1, 500)
    buffer.add(OTHER_GUILD, 1, 500)  # 設定行そのものが無い

    level_ups = await levels_service.flush(db, buffer)

    assert level_ups == []
    assert buffer.size() == 0
    assert await levels_service.count_users(db, GUILD) == 0
    assert await levels_service.count_users(db, OTHER_GUILD) == 0


async def test_flush_restores_the_buffer_when_the_write_fails(tmp_path):
    buffer = levels_service.XPBuffer()
    buffer.add(GUILD, 1, 50)
    closed = Database(tmp_path / "closed.db")  # connect() していない

    with pytest.raises(RuntimeError):
        await levels_service.flush(closed, buffer)
    assert buffer.pending_xp(GUILD, 1) == 50


# --------------------------------------------------------------------------- #
# 参照（/rank・/leaderboard）
# --------------------------------------------------------------------------- #
async def test_rank_position_counts_higher_xp_only(db):
    await levels_service.set_xp(db, GUILD, 1, 500)
    await levels_service.set_xp(db, GUILD, 2, 1000)
    await levels_service.set_xp(db, GUILD, 3, 1000)
    assert await levels_service.rank_position(db, GUILD, 1000) == 1
    assert await levels_service.rank_position(db, GUILD, 500) == 3
    assert await levels_service.rank_position(db, GUILD, 0) == 0


async def test_leaderboard_includes_unflushed_xp(db):
    await levels_service.set_xp(db, GUILD, 1, 300)
    await levels_service.set_xp(db, GUILD, 2, 200)
    pending = {2: 500, 3: 900}
    entries, total, pages = await levels_service.leaderboard(db, GUILD, page=1, pending=pending)
    assert [entry.user_id for entry in entries] == [3, 2, 1]
    assert entries[0].xp == 900
    assert entries[1].xp == 700
    assert total == 3
    assert pages == 1


async def test_leaderboard_pages_and_empty_guild(db):
    empty, total, pages = await levels_service.leaderboard(db, GUILD, page=1)
    assert (empty, total, pages) == ([], 0, 1)

    for user_id in range(1, 26):
        await levels_service.set_xp(db, GUILD, user_id, user_id * 10)
    entries, total, pages = await levels_service.leaderboard(db, GUILD, page=2)
    assert total == 25
    assert pages == 3
    assert entries[0].rank == 11
    assert entries[0].user_id == 15


# --------------------------------------------------------------------------- #
# 管理者による XP の編集・リセット
# --------------------------------------------------------------------------- #
async def test_set_add_and_reset_xp(db):
    user, old_level = await levels_service.set_xp(db, GUILD, 1, 260)
    assert (user.xp, user.level, old_level) == (260, 2, 0)

    user, old_level = await levels_service.add_xp(db, GUILD, 1, -300)
    assert user.xp == 0
    assert old_level == 2
    assert user.level == 0

    user, _ = await levels_service.add_xp(db, GUILD, 2, 50)
    assert user.xp == 50
    with pytest.raises(ValueError):
        await levels_service.add_xp(db, GUILD, 2, levels_service.MAX_XP_AMOUNT + 1)

    assert await levels_service.reset_user(db, GUILD, 2) is True
    assert (await levels_service.get_user(db, GUILD, 2)).xp == 0
    assert await levels_service.reset_user(db, GUILD, 2) is False

    await levels_service.add_xp(db, GUILD, 3, 10)
    assert await levels_service.reset_guild(db, GUILD) == 2


# --------------------------------------------------------------------------- #
# 報酬ロールの設定
# --------------------------------------------------------------------------- #
async def test_reward_roles_are_upserted_and_removed(db):
    reward, previous = await levels_service.set_reward(db, GUILD, 5, 9001, created_by=7)
    assert (reward.level, reward.role_id, previous) == (5, 9001, None)

    reward, previous = await levels_service.set_reward(db, GUILD, 5, 9002, created_by=8)
    assert previous == 9001
    assert (await levels_service.rewards(db, GUILD))[0].role_id == 9002

    await levels_service.set_reward(db, GUILD, 10, 9003)
    between = await levels_service.rewards_between(db, GUILD, from_level=6, to_level=10)
    assert [item.level for item in between] == [10]
    assert await levels_service.count_rewards(db, GUILD) == 2

    assert await levels_service.remove_reward(db, GUILD, 5) is True
    assert await levels_service.remove_reward(db, GUILD, 5) is False

    with pytest.raises(ValueError):
        await levels_service.set_reward(db, GUILD, 0, 9004)


# --------------------------------------------------------------------------- #
# 付与直前の再検証（services/role_validation.py）
# --------------------------------------------------------------------------- #
def _role(
    role_id: int,
    *,
    permissions: int = 0,
    position: int = 1,
    managed: bool = False,
    is_default: bool = False,
    overwrites: dict | None = None,
    name: str = "role",
) -> dict:
    return {
        "id": role_id,
        "name": name,
        "permissions": permissions,
        "position": position,
        "managed": managed,
        "is_default": is_default,
        "channel_overwrites": overwrites or {},
    }


def _snapshot(roles: list[dict], *, bot_top: int = 10, channels: list[dict] | None = None) -> dict:
    return {"roles": roles, "bot_top_role_position": bot_top, "channels": channels or []}


def test_reward_role_problem_accepts_a_plain_role():
    snapshot = _snapshot([_role(9001, name="Lv5")])
    assert role_validation.reward_role_problem(snapshot, 9001) is None


def test_reward_role_problem_rejects_dangerous_managed_and_everyone():
    snapshot = _snapshot(
        [
            _role(1, permissions=role_validation.ADMINISTRATOR, name="admin"),
            _role(2, managed=True, name="bot-role"),
            _role(3, is_default=True, name="@everyone"),
        ]
    )
    assert "危険な権限" in (role_validation.reward_role_problem(snapshot, 1) or "")
    assert "外部連携" in (role_validation.reward_role_problem(snapshot, 2) or "")
    assert "@everyone" in (role_validation.reward_role_problem(snapshot, 3) or "")


def test_reward_role_problem_rejects_hierarchy_reserved_and_missing_roles():
    snapshot = _snapshot([_role(9001, position=10, name="high")], bot_top=10)
    assert "Bot の最上位ロール以上" in (role_validation.reward_role_problem(snapshot, 9001) or "")

    snapshot = _snapshot([_role(9001, name="Mod")])
    problem = role_validation.reward_role_problem(snapshot, 9001, reserved_role_ids={9001: "管理者/Mod ロール"})
    assert "管理者/Mod ロール" in (problem or "")

    assert "存在しません" in (role_validation.reward_role_problem(snapshot, 1234) or "")


def test_reward_role_problem_detects_private_channel_overwrites():
    snapshot = _snapshot(
        [
            _role(
                9001,
                name="peek",
                overwrites={"555": {"allow": role_validation.VIEW_CHANNEL, "private": True}},
            )
        ],
        channels=[{"id": 555, "name": "secret", "type": "text"}],
    )
    assert "非公開チャンネル" in (role_validation.reward_role_problem(snapshot, 9001) or "")


def test_reward_role_problem_fails_closed_on_broken_snapshots():
    assert role_validation.reward_role_problem(None, 9001)
    broken = {"roles": [{"id": 9001, "name": "x"}], "bot_top_role_position": 10}
    assert role_validation.reward_role_problem(broken, 9001)


def test_guild_validation_snapshot_shape_matches_web_bridge():
    """Web ダッシュボードへ渡す辞書と同じ形（ロール・チャンネル・Bot 階層）を作る。"""
    guild = SimpleNamespace(
        id=GUILD,
        name="テスト",
        member_count=3,
        me=None,
        channels=[],
        roles=[],
        default_role=SimpleNamespace(permissions=SimpleNamespace(view_channel=True)),
    )
    snapshot = guild_validation_snapshot(guild)
    assert set(snapshot) == {
        "id",
        "name",
        "member_count",
        "bot_top_role_position",
        "bot_permissions",
        "channels",
        "roles",
    }
    assert snapshot["bot_top_role_position"] is None


# --------------------------------------------------------------------------- #
# Cog: メッセージ受信（opt-in・除外・クールダウン・ファーム対策）
# --------------------------------------------------------------------------- #
def _message(
    *,
    guild_id: int = GUILD,
    user_id: int = 1,
    channel_id: int = 10,
    parent_id: int | None = None,
    content: str = "こんにちは",
    is_bot: bool = False,
    is_system: bool = False,
    webhook_id: int | None = None,
) -> SimpleNamespace:
    author = SimpleNamespace(id=user_id, bot=is_bot)
    channel = SimpleNamespace(id=channel_id, parent_id=parent_id)
    message = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        author=author,
        channel=channel,
        content=content,
        webhook_id=webhook_id,
        is_system=lambda: is_system,
    )
    return message


def _cog(bot):
    cog = bot.get_cog("Levels")
    assert cog is not None
    return cog


async def test_on_message_does_nothing_while_disabled(bot, db):
    cog = _cog(bot)
    await cog.on_message(_message())
    assert cog.buffer.size() == 0
    assert await levels_service.count_users(db, GUILD) == 0


async def test_on_message_accumulates_xp_when_enabled(bot, db):
    cog = _cog(bot)
    await levels_service.save_config(db, GUILD, enabled=True, cooldown_seconds=5)
    await cog.on_message(_message())
    assert cog.buffer.size() == 1
    pending = cog.buffer.pending_xp(GUILD, 1)
    assert levels_service.DEFAULT_XP_MIN <= pending <= levels_service.DEFAULT_XP_MAX


async def test_on_message_ignores_bots_webhooks_system_and_commands(bot, db):
    cog = _cog(bot)
    await levels_service.save_config(db, GUILD, enabled=True, cooldown_seconds=5)
    await cog.on_message(_message(is_bot=True))
    await cog.on_message(_message(webhook_id=99))
    await cog.on_message(_message(is_system=True))
    await cog.on_message(_message(content=".!rank"))
    await cog.on_message(_message(guild_id=None))  # DM
    assert cog.buffer.size() == 0


async def test_on_message_respects_cooldown_and_excluded_channels(bot, db):
    cog = _cog(bot)
    await levels_service.save_config(db, GUILD, enabled=True, cooldown_seconds=60, exclude_add=10)
    await cog.on_message(_message(channel_id=10))
    assert cog.buffer.size() == 0

    await cog.on_message(_message(user_id=2, channel_id=11))
    first = cog.buffer.pending_xp(GUILD, 2)
    await cog.on_message(_message(user_id=2, channel_id=11))
    assert cog.buffer.pending_xp(GUILD, 2) == first  # 2 通目はクールダウンで数えない

    # スレッドは親チャンネルの除外設定に従う
    await levels_service.save_config(db, GUILD, exclude_add=20)
    cog.forget_config(GUILD)
    await cog.on_message(_message(user_id=3, channel_id=21, parent_id=20))
    assert cog.buffer.pending_xp(GUILD, 3) == 0


async def test_disabling_clears_pending_xp(bot, db):
    cog = _cog(bot)
    await levels_service.save_config(db, GUILD, enabled=True)
    cog.buffer.add(GUILD, 1, 80)
    sent = AsyncMock()
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD),
        author=SimpleNamespace(id=7, __str__=lambda self: "管理者"),
        interaction=None,
        send=sent,
    )
    await cog._save(ctx, enabled=False)
    assert cog.buffer.pending_xp(GUILD, 1) == 0
    assert (await levels_service.get_config(db, GUILD)).enabled is False
    assert sent.await_count == 1


async def test_flush_loop_body_grants_rewards_and_skips_unsafe_roles(bot, db):
    """レベルアップ時に、危険権限を持つ報酬ロールは付与せずスキップする。"""
    cog = _cog(bot)
    await levels_service.save_config(db, GUILD, enabled=True)
    await levels_service.set_reward(db, GUILD, 1, 9001)
    cog.buffer.add(GUILD, 1, 150, channel_id=55)

    granted: list[int] = []
    member = SimpleNamespace(
        id=1, roles=[], add_roles=AsyncMock(side_effect=lambda role, reason=None: granted.append(role.id))
    )
    guild = SimpleNamespace(
        id=GUILD,
        name="テスト",
        me=None,
        get_member=lambda user_id: member,
        fetch_member=AsyncMock(return_value=member),
        get_role=lambda role_id: None,
        get_channel=lambda channel_id: None,
    )
    cog.bot.get_guild = lambda guild_id: guild
    cog._snapshots[GUILD] = (
        _snapshot([_role(9001, permissions=role_validation.ADMINISTRATOR, name="admin")]),
        10**9,
    )

    await asyncio.wait_for(cog._flush(), timeout=5)

    assert granted == []
    user = await levels_service.get_user(db, GUILD, 1)
    assert user.level == 1
    assert cog.buffer.size() == 0


# --------------------------------------------------------------------------- #
# スキーマ v13 への移行
# --------------------------------------------------------------------------- #
async def test_migration_from_v12_adds_level_tables(tmp_path, monkeypatch):
    from services import database as database_module

    old_migrations = tuple(item for item in database_module.MIGRATIONS if item[0] <= 12)
    monkeypatch.setattr(database_module, "MIGRATIONS", old_migrations)
    path = tmp_path / "legacy.db"
    legacy = Database(path)
    await legacy.connect()
    assert await legacy.schema_version() == 12
    await legacy.conn.execute(
        """
        INSERT INTO guild_settings (guild_id, preset, dry_run, log_channel_id, updated_at)
        VALUES (7, 'strict', 0, 555, '2026-01-01T00:00:00+00:00')
        """
    )
    await legacy.conn.commit()
    await legacy.close()
    monkeypatch.undo()

    upgraded = Database(path)
    await upgraded.connect()
    try:
        assert await upgraded.schema_version() == SCHEMA_VERSION
        cursor = await upgraded.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'level_%'"
        )
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert tables == {"level_config", "level_users", "level_rewards"}
        # 既存のギルド設定は移行で消えない
        cursor = await upgraded.conn.execute("SELECT preset, log_channel_id FROM guild_settings WHERE guild_id = 7")
        row = await cursor.fetchone()
        await cursor.close()
        assert (row["preset"], row["log_channel_id"]) == ("strict", 555)
        # 移行直後は全ギルドでレベル機能が OFF
        assert (await levels_service.get_config(upgraded, 7)).enabled is False
    finally:
        await upgraded.close()
