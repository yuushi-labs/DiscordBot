"""Muse 監査（2026-12-10）の指摘に対する回帰テスト。

権限昇格の防止・毒入り行の防御・競合/再入・期限判定など、
これまでテストで捕まらなかった帯を対象にする。
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from cogs.ui import (
    member_outranks,
    parse_message_id,
    role_assign_problem,
    role_is_dangerous,
)
from services import (
    antinuke,
    antispam,
    detections,
    giveaway,
    guild_settings,
    heat,
    moderation,
    polls,
    reminders,
    tags,
    tickets,
    view_state,
)
from services.database import Database
from services.search import like_pattern


def _role(
    *,
    name: str = "ロール",
    position: int = 10,
    permissions: int = 0,
    managed: bool = False,
    default: bool = False,
) -> SimpleNamespace:
    perms = SimpleNamespace(
        administrator=bool(permissions & (1 << 3)),
        manage_guild=bool(permissions & (1 << 5)),
        manage_roles=bool(permissions & (1 << 28)),
        manage_channels=bool(permissions & (1 << 4)),
        manage_webhooks=bool(permissions & (1 << 29)),
        ban_members=bool(permissions & (1 << 2)),
        kick_members=bool(permissions & (1 << 1)),
        moderate_members=bool(permissions & (1 << 40)),
        mention_everyone=bool(permissions & (1 << 17)),
        manage_threads=bool(permissions & (1 << 34)),
    )
    return SimpleNamespace(
        name=name,
        position=position,
        id=position,
        managed=managed,
        permissions=perms,
        mention=f"<@&{position}>",
        is_default=lambda: default,
    )


def _guild(bot_position: int = 50, owner_id: int = 1) -> MagicMock:
    guild = MagicMock()
    guild.owner_id = owner_id
    guild.me = MagicMock()
    guild.me.top_role = _role(name="Bot", position=bot_position)
    guild.me.guild_permissions.manage_roles = True
    return guild


def _member(position: int, *, owner: bool = False):
    member = MagicMock(spec=discord.Member)
    member.id = 1 if owner else 99
    member.top_role = _role(name="実行者", position=position)
    member.mention = "<@99>"
    member.guild = SimpleNamespace(owner_id=1)
    return member


# --------------------------------------------------------------------------- #
# 権限昇格の防止（#1〜#5）
# --------------------------------------------------------------------------- #
def test_dangerous_role_is_detected_and_blocked_for_self_assignment():
    role = _role(permissions=1 << 3)  # administrator
    assert role_is_dangerous(role)
    problem = role_assign_problem(_guild(), role, actor=_member(10), allow_dangerous=False)
    assert problem is not None and "危険な権限" in problem


def test_role_above_actor_is_blocked_even_for_manage_roles_holder():
    role = _role(position=40)
    problem = role_assign_problem(_guild(bot_position=50), role, actor=_member(10), allow_dangerous=True)
    assert problem is not None and "最上位ロール" in problem


def test_owner_can_assign_above_his_top_role():
    role = _role(position=40)
    assert role_assign_problem(_guild(), role, actor=_member(1, owner=True), allow_dangerous=True) is None


def test_everyone_and_managed_roles_are_rejected():
    assert "everyone" in (role_assign_problem(_guild(), _role(default=True), actor=_member(40)) or "")
    assert "外部連携" in (role_assign_problem(_guild(), _role(managed=True), actor=_member(40)) or "")


def test_target_above_actor_cannot_be_punished():
    target = SimpleNamespace(id=5, top_role=_role(position=30), mention="<@5>")
    target.guild = SimpleNamespace(owner_id=1)
    assert member_outranks(_member(10), target) is not None
    assert member_outranks(_member(40), target) is None


def test_parse_message_id_rejects_huge_and_short_values():
    assert parse_message_id("123456789012345678") == 123456789012345678
    with pytest.raises(ValueError):
        parse_message_id("123")
    with pytest.raises(ValueError):
        parse_message_id("9" * 30)
    with pytest.raises(ValueError):
        parse_message_id("abc")


# --------------------------------------------------------------------------- #
# 毒入り行・型検証（#6・#15・#16）
# --------------------------------------------------------------------------- #
async def test_guild_settings_rejects_wrong_types(db):
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, log_channel_id="not-a-number")
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, admin_role_ids="123")  # 文字列は分解しない
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, quarantine_role_id=0)
    # 壊れた行が残っていても設定取得は落ちない
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO guild_settings (guild_id, log_channel_id, admin_role_ids, overrides, updated_at)"
            " VALUES (2, 'oops', '[1,2]', '{\"decay_per_minute\": -5, \"weights\": {\"invite\": \"NaN\"}}', 'x')"
            " ON CONFLICT(guild_id) DO UPDATE SET log_channel_id = 'oops'"
        )
    settings = await guild_settings.get_settings(db, 2)
    assert settings.log_channel_id is None
    assert "decay_per_minute" not in settings.overrides
    assert "weights" not in settings.overrides


async def test_heat_sanitize_drops_negative_decay_and_nan_weights():
    cleaned = heat.sanitize_overrides({"decay_per_minute": -5, "weights": {"invite": float("nan"), "link": 2}})
    assert "decay_per_minute" not in cleaned
    assert cleaned["weights"] == {"link": 2.0}


async def test_guild_settings_validate_overrides_limits_keys(db):
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, overrides={"unknown": 1})
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, overrides={"weights": {"not-a-signal": 1}})


async def test_guild_settings_validate_overrides_enforces_shared_caps(db):
    # Modal・ダッシュボードと共有する上限を、保存層でも拒否する（経路で検証が食い違わない）。
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, overrides={"decay_per_minute": heat.MAX_DECAY_PER_MINUTE + 1})
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, overrides={"weights": {"invite": heat.MAX_WEIGHT + 1}})
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, overrides={"thresholds": {"delete": heat.MAX_THRESHOLD + 1}})
    # 上限ちょうどの減衰量・配点は保存できる。
    await guild_settings.update_settings(
        db,
        1,
        overrides={
            "decay_per_minute": heat.MAX_DECAY_PER_MINUTE,
            "weights": {"invite": heat.MAX_WEIGHT},
        },
    )


# --------------------------------------------------------------------------- #
# 検知の解除（#9）
# --------------------------------------------------------------------------- #
async def test_release_requires_matching_guild_and_user(db):
    detection_id = await detections.record(
        db, guild_id=1, user_id=10, rule="rapid", heat=5, action="timeout", dry_run=False
    )
    assert not await detections.release_and_reset_heat(db, detection_id, guild_id=2, user_id=10, released_by=1)
    assert not await detections.release_and_reset_heat(db, detection_id, guild_id=1, user_id=11, released_by=1)
    assert await detections.release_and_reset_heat(db, detection_id, guild_id=1, user_id=10, released_by=1)
    assert not await detections.release_and_reset_heat(db, detection_id, guild_id=1, user_id=10, released_by=1)


# --------------------------------------------------------------------------- #
# view_state（#12）
# --------------------------------------------------------------------------- #
async def test_view_state_claim_and_release_generation(db):
    await view_state.save(db, message_id=1, guild_id=1, kind="ban_confirm", payload={})
    with pytest.raises(ValueError):
        await view_state.claim(db, 1, "ban_confirm", status="pending")
    state = await view_state.claim(db, 1, "ban_confirm")
    assert state is not None
    token = state.payload.get("claim_token")
    assert token
    assert await view_state.claim(db, 1, "ban_confirm") is None  # 二重取得しない
    assert await view_state.release_claim(db, 1, token="wrong-token") is False
    assert await view_state.release_claim(db, 1, token=token) is True


async def test_view_state_save_does_not_rewind_executing_status(db):
    await view_state.save(db, message_id=2, guild_id=1, kind="ban_confirm", payload={"user_id": 5})
    await view_state.claim(db, 2, "ban_confirm")
    await view_state.save(db, message_id=2, guild_id=1, kind="ban_confirm", payload={"reason": "更新"})
    current = await view_state.get(db, 2)
    assert view_state.status_of(current) == view_state.STATUS_EXECUTING
    assert current.payload["reason"] == "更新"


# --------------------------------------------------------------------------- #
# リマインダーのリース（#13）
# --------------------------------------------------------------------------- #
async def test_reminder_due_claims_rows_once(db):
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    await reminders.create(
        db, guild_id=1, channel_id=2, user_id=3, content="a", seconds=10, now=now - timedelta(minutes=1)
    )
    await reminders.create(
        db, guild_id=1, channel_id=2, user_id=3, content="b", seconds=10, now=now - timedelta(minutes=1)
    )
    first = await reminders.due(db, now=now, limit=10)
    second = await reminders.due(db, now=now, limit=10)
    assert len(first) == 2
    assert second == []  # リース中は同じ行を返さない


# --------------------------------------------------------------------------- #
# データベースのネスト検出（#14）
# --------------------------------------------------------------------------- #
async def test_nested_transaction_is_rejected_immediately(db):
    with pytest.raises(RuntimeError):
        async with db.transaction():
            # 同じタスク内で write()（内部で transaction() を開く）を呼ぶとデッドロックせず例外になる。
            await db.write("SELECT 1")


async def test_backup_to_uses_a_separate_connection(db, tmp_path):
    """バックアップは独立した接続で取る（書き込み中でも完了し、コミット済みだけを含む）。

    共有接続の書き込みロックを長く取ると、判断用の読み取り（`db.read()`）が
    バックアップの完了まで待ってしまう（2026-12-12・Qodo 指摘）。
    """
    import asyncio

    from services.database import Database

    started = asyncio.Event()
    release = asyncio.Event()

    async def hold_transaction() -> None:
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO guild_settings (guild_id, preset, dry_run, updated_at)
                VALUES (7, 'strict', 0, '2026-01-01T00:00:00+00:00')
                """
            )
            started.set()
            await release.wait()

    holder = asyncio.create_task(hold_transaction())
    await started.wait()
    try:
        # 書き込みトランザクション中でも完了する（未コミットの行は含まない）。
        path = await asyncio.wait_for(db.backup_to(tmp_path / "backup.db"), timeout=5)
        assert path.exists()
        copy = Database(path)
        await copy.connect()
        try:
            cursor = await copy.conn.execute("SELECT COUNT(*) AS count FROM guild_settings")
            row = await cursor.fetchone()
            await cursor.close()
        finally:
            await copy.close()
        assert int(row["count"]) == 0, "未コミットの書き込みをバックアップに含めない"
    finally:
        release.set()
        await holder


# --------------------------------------------------------------------------- #
# 再作成の競合（#11）
# --------------------------------------------------------------------------- #
async def test_poll_recreate_does_not_resurrect_ended_poll(db):
    from services.polls import PollOption

    now = datetime(2026, 12, 10, tzinfo=UTC)
    await polls.create(
        db,
        message_id=100,
        guild_id=1,
        channel_id=2,
        author_id=3,
        title="t",
        options=[PollOption("a", "A"), PollOption("b", "B")],
        duration_seconds=60,
        now=now,
    )
    await polls.end(db, 100)
    again = await polls.create(
        db,
        message_id=100,
        guild_id=1,
        channel_id=2,
        author_id=3,
        title="t2",
        options=[PollOption("a", "X"), PollOption("b", "Y")],
        duration_seconds=60,
        now=now,
    )
    assert again.ended is True
    assert again.title == "t"


async def test_giveaway_recreate_keeps_ended_state(db):
    now = datetime(2026, 12, 10, tzinfo=UTC)
    await giveaway.create(db, message_id=200, guild_id=1, channel_id=2, host_id=3, prize="p", seconds=60, now=now)
    await giveaway.finish(db, 200)
    again = await giveaway.create(
        db, message_id=200, guild_id=1, channel_id=2, host_id=3, prize="q", seconds=60, now=now
    )
    assert again.ended is True
    assert again.prize == "p"


async def test_ticket_panel_recreate_keeps_counter(db):
    await tickets.create_panel(db, message_id=300, guild_id=1, channel_id=2)
    assert await tickets.next_number(db, 300) == 1
    again = await tickets.create_panel(db, message_id=300, guild_id=1, channel_id=2)
    assert again.counter == 1


# --------------------------------------------------------------------------- #
# タグの乗っ取り（#10）
# --------------------------------------------------------------------------- #
async def test_tag_overwrite_requires_author_or_moderator(db):
    await tags.set_tag(db, guild_id=1, name="rule", content="A", author_id=10)
    with pytest.raises(ValueError):
        await tags.set_tag(db, guild_id=1, name="rule", content="B", author_id=11, overwrite_allowed=False)
    updated = await tags.set_tag(db, guild_id=1, name="rule", content="C", author_id=11, overwrite_allowed=True)
    assert updated.content == "C"


def test_tag_variables_are_not_expanded_twice():
    text = tags.render_variables("{user}", user="{server}", mention="@x", server="S", channel="#c")
    assert text == "{server}"  # ユーザー名の中の {server} を再展開しない


# --------------------------------------------------------------------------- #
# 荒らし対策ロジック（#21）
# --------------------------------------------------------------------------- #
def test_invite_detection_has_boundaries():
    assert antispam.extract_invite_codes("discord.gg/abc") == ["abc"]
    assert antispam.extract_invite_codes("notdiscord.gg/abc") == []
    assert antispam.extract_invite_codes("evil-discord.gg/abc") == []
    assert antispam.extract_invite_codes("https://www.discord.gg/abc") == ["abc"]
    signals = antispam.detect_signals("discord.gg/abc https://example.com", own_invite_codes=set())
    kinds = {signal.kind for signal in signals}
    assert {"invite", "link"} <= kinds


def test_future_timestamps_are_ignored():
    assert antispam.detect_rapid([200.0], now=100.0, window=8, threshold=1) is None
    assert antinuke.recent_count([200.0, 99.0], now=100.0, window=10) == 1


# --------------------------------------------------------------------------- #
# 数字の異常値（#36）
# --------------------------------------------------------------------------- #
def test_clamp_timeout_handles_inf_and_nan():
    assert moderation.clamp_timeout_seconds(math.inf) == 0
    assert moderation.clamp_timeout_seconds(math.nan) == 0
    assert moderation.clamp_timeout_seconds(-5) == 0


def test_like_pattern_escapes_wildcards():
    assert like_pattern("100%") == "%100\\%%"
    assert like_pattern("a_b") == "%a\\_b%"


async def test_audit_search_finds_japanese_action_labels(db):
    """画面に出ている日本語ラベル（管理設定の保存）でも監査ログを探せる。"""
    from services import dashboard

    await dashboard.record(db, guild_id=1, actor="alice", action="settings.update", detail={})
    await dashboard.record(db, guild_id=1, actor="bob", action="welcome.update", detail={})
    found = await dashboard.list_logs(db, 1, query="管理設定の保存")
    assert [log.actor for log in found] == ["alice"]


async def test_like_search_treats_percent_as_literal(db):
    from services import dashboard

    await dashboard.record(db, guild_id=1, actor="alice", action="settings.update", detail={"note": "100%"})
    await dashboard.record(db, guild_id=1, actor="bob", action="settings.update", detail={})
    found = await dashboard.list_logs(db, 1, query="100%")
    assert [log.actor for log in found] == ["alice"]


# --------------------------------------------------------------------------- #
# セッションの保存方法（#18）
# --------------------------------------------------------------------------- #
async def test_sessions_store_hash_and_encrypt_token(tmp_path):
    from services import sessions

    database = Database(tmp_path / "sessions.db")
    await database.connect()
    try:
        await sessions.create(
            database,
            "raw-session-id",
            user_id="1",
            name="n",
            csrf="c",
            access_token="super-secret-token",
            token_key="server-secret",
        )
        cursor = await database.conn.execute("SELECT session_id, access_token FROM web_sessions")
        row = await cursor.fetchone()
        await cursor.close()
        assert row["session_id"] != "raw-session-id"
        assert "super-secret-token" not in row["access_token"]
        stored = await sessions.get(database, "raw-session-id", token_key="server-secret")
        assert stored is not None and stored.access_token == "super-secret-token"
        # 鍵が違うと復号できない（トークンを渡さない）
        assert await sessions.get(database, "raw-session-id", token_key="wrong") is not None
        wrong = await sessions.get(database, "raw-session-id", token_key="wrong")
        assert wrong.access_token is None
    finally:
        await database.close()


async def test_sessions_treat_legacy_plaintext_token_as_missing(tmp_path):
    """旧形式（平文）のトークンは読まず、DB の行も書き換えない（クリーン切替）。"""
    from services import sessions

    database = Database(tmp_path / "legacy-sessions.db")
    await database.connect()
    try:
        key = "server-secret"
        await sessions.create(
            database,
            "raw-session-id",
            user_id="1",
            name="n",
            csrf="c",
            access_token="new-token",
            token_key=key,
        )
        # 旧版が書いた行を再現する（`enc:v2:` でない平文のトークン）。
        stored_key = sessions.session_key("raw-session-id")
        await database.write(
            "UPDATE web_sessions SET access_token = ? WHERE session_id = ?",
            ("legacy-plain-token", stored_key),
        )
        loaded = await sessions.get(database, "raw-session-id", token_key=key)
        assert loaded is not None
        # 平文はもはや復号結果にならない（Web 側は再ログインを求める）。
        assert loaded.access_token is None

        cursor = await database.conn.execute(
            "SELECT access_token FROM web_sessions WHERE session_id = ?", (stored_key,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        # 平文を `enc:v2:` で再暗号化して上書きしない。
        assert row["access_token"] == "legacy-plain-token"
    finally:
        await database.close()
