"""サーバー統計カウンター（`services/counters.py`・`cogs/counters.py`）のテスト。

- スキーマ v34 への移行（既存データを保ったまま `counter_config` / `stat_counters` が増える）
- テンプレート・チャンネル名・更新間隔の検証（100 文字・`{count}`・最短 10 分）
- ギルド単位の opt-in（既定 OFF）・最大 5 個・同じチャンネルの重複禁止・revision による同時編集検出
- 値が変わったときだけ編集・10 分の編集クールダウン（レート制限）
- 権限不足・HTTP エラー・429 の記録と、連続失敗による自動停止
- `/counter` の各サブコマンド（add / list / remove / toggle / update）と監査ログ
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

from cogs.counters import Counters
from cogs.ui import counter_stats_snapshot
from services import counters as counters_service
from services import database as database_module
from services import logging as audit_service
from services.revision import RevisionConflict

GUILD = 4242
CHANNEL = 5555
CHANNEL2 = 5556
BOT_ID = 1


# --------------------------------------------------------------------------- #
# テスト用の部品
# --------------------------------------------------------------------------- #
class FakeChannel:
    """`channel.edit(name=...)` と `permissions_for()` だけを持つチャンネル。"""

    def __init__(
        self,
        channel_id: int = CHANNEL,
        name: str = "🔊 counter",
        *,
        channel_type: str = "voice",
        manage: bool = True,
        author_manage: bool = True,
        normalize: bool = False,
        edit_error: Exception | None = None,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.type = channel_type
        self.mention = f"<#{channel_id}>"
        self._manage = manage
        self._author_manage = author_manage
        self._normalize = normalize
        self.edit_error = edit_error
        self.edit = AsyncMock(side_effect=self._edit)

    async def _edit(self, *, name: str | None = None, reason: str | None = None) -> FakeChannel:
        if self.edit_error is not None:
            raise self.edit_error
        if name is not None:
            # テキストチャンネルは Discord が小文字・ハイフン区切りに正規化して保存する。
            self.name = name.lower().replace(" ", "-") if self._normalize else name
        return self

    def permissions_for(self, member) -> SimpleNamespace:
        if getattr(member, "id", None) == BOT_ID:
            return SimpleNamespace(manage_channels=self._manage, administrator=False)
        return SimpleNamespace(manage_channels=self._author_manage, administrator=False)


def _guild(
    channels: list[FakeChannel] | None = None,
    *,
    humans: int = 2,
    bots: int = 1,
    approximate_presence_count: int | None = None,
    premium_subscription_count: int = 2,
    roles: list[SimpleNamespace] | None = None,
) -> SimpleNamespace:
    channel_list = list(channels or [])
    members = [SimpleNamespace(id=100 + index, bot=False) for index in range(humans)]
    members += [SimpleNamespace(id=900 + index, bot=True) for index in range(bots)]
    return SimpleNamespace(
        id=GUILD,
        name="テスト",
        channels=channel_list,
        members=members,
        member_count=humans + bots,
        approximate_presence_count=approximate_presence_count,
        premium_subscription_count=premium_subscription_count,
        roles=list(roles or []),
        me=SimpleNamespace(id=BOT_ID),
        get_channel=lambda channel_id: next((c for c in channel_list if c.id == channel_id), None),
    )


class FakeBot:
    def __init__(self, db, guild: SimpleNamespace) -> None:
        self.db = db
        self._guild = guild
        self.fetch_guild = AsyncMock()
        self.is_ready = lambda: False
        self.wait_until_ready = AsyncMock()

    def get_guild(self, guild_id: int):
        return self._guild if guild_id == self._guild.id else None


class _Ctx:
    def __init__(self, guild, *, author_id: int = 7) -> None:
        self.guild = guild
        self.author = SimpleNamespace(id=author_id, __str__=lambda _self: "管理者")
        self.interaction = None
        self.sent: list[discord.Embed] = []
        self.replied: list[discord.Embed] = []

    async def send(self, content=None, *, embed=None, **kwargs) -> None:
        self.sent.append(embed)

    async def reply(self, content=None, *, embed=None, **kwargs) -> None:
        self.replied.append(embed)

    async def defer(self, *args, **kwargs) -> None:
        return None


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    if embed.footer and embed.footer.text:
        parts.append(embed.footer.text)
    return "\n".join(parts)


async def _enable_audit(db, guild_id: int = GUILD) -> None:
    await audit_service.save_config(db, guild_id, updated_by=1, log_channel_id=999, enabled=True)


async def _audit_events(db, guild_id: int = GUILD) -> list[SimpleNamespace]:
    cursor = await db.conn.execute(
        "SELECT event_type, detail FROM audit_log_events WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [SimpleNamespace(event_type=row["event_type"], detail=str(row["detail"])) for row in rows]


async def _add_ready(db, *, kind: str = "members", template: str | None = None):
    """ギルドを ON にしてカウンターを 1 個追加する（テストの準備）。"""
    await counters_service.save_config(db, GUILD, enabled=True, updated_by=1)
    return await counters_service.add_counter(db, GUILD, CHANNEL, kind, template, actor_id=1)


# --------------------------------------------------------------------------- #
# スキーマ v34 への移行
# --------------------------------------------------------------------------- #
async def test_migrate_from_v34_adds_counter_tables_and_keeps_data(tmp_path):
    """v34 の DB を開いても既存の設定を保ったまま、統計カウンターの表が増える。"""
    import aiosqlite

    path = tmp_path / "v34.db"
    conn = await aiosqlite.connect(path)
    try:
        for version, script in database_module.MIGRATIONS:
            if version > 34:
                break
            await conn.executescript(script)
        await conn.execute("INSERT INTO schema_version (version) VALUES (34)")
        await conn.execute(
            "INSERT INTO guild_settings (guild_id, preset, dry_run, updated_at) VALUES (7, 'strict', 0, 'x')"
        )
        await conn.commit()
    finally:
        await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        assert database_module.SCHEMA_VERSION >= 35
        cursor = await database.conn.execute("SELECT preset FROM guild_settings WHERE guild_id = 7")
        assert (await cursor.fetchone())["preset"] == "strict"
        await cursor.close()
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"counter_config", "stat_counters", "sticky_role_settings", "sticky_role_snapshots"} <= tables
        # 新規ギルドは既定 OFF（行を作らない）。
        config = await counters_service.get_config(database, 1)
        assert config.enabled is False
        assert config.interval_seconds == counters_service.DEFAULT_INTERVAL_SECONDS
        assert config.revision == 0
        assert await counters_service.list_counters(database, 1) == []
    finally:
        await database.close()


def test_counters_migration_is_registered() -> None:
    migrations = dict(database_module.MIGRATIONS)
    assert migrations[35] is database_module.SCHEMA_V35
    assert "counter_config" in database_module.SCHEMA_V35
    assert "stat_counters" in database_module.SCHEMA_V35


# --------------------------------------------------------------------------- #
# 値の検証・純粋関数
# --------------------------------------------------------------------------- #
def test_kind_and_template_validation() -> None:
    assert counters_service.validate_kind("MEMBERS") == "members"
    with pytest.raises(ValueError, match="種類"):
        counters_service.validate_kind("unknown")

    assert counters_service.validate_template(" 👥  メンバー: {count} ") == "👥 メンバー: {count}"
    for bad, message in (
        (None, "入力"),
        ("", "入力"),
        ("メンバー", "{count}"),
        ("a\n{count}", "改行"),
        ("{name} {count}", "`{count}` だけ"),
        ("あ" * 101 + "{count}", "100 文字"),
    ):
        with pytest.raises(ValueError, match=message):
            counters_service.validate_template(bad)
    # 既定のテンプレートはすべて検証を通る。
    for kind, template in counters_service.DEFAULT_TEMPLATES.items():
        assert counters_service.validate_kind(kind) == kind
        assert counters_service.validate_template(template) == template


def test_render_name_formats_and_limits() -> None:
    assert counters_service.render_name("👥 メンバー: {count}", 1234) == "👥 メンバー: 1,234"
    # 制御文字・改行は空白にして詰める。
    assert counters_service.render_name("a\nb {count}", 1) == "a b 1"
    # 100 文字を超える名前は切り詰める。
    assert len(counters_service.render_name("あ" * 98 + "x{count}", 123)) == 100
    for bad in (None, True, -1, "abc"):
        with pytest.raises(ValueError):
            counters_service.render_name("{count}", bad)
    with pytest.raises(ValueError):
        counters_service.sanitize_channel_name(" \n ")
    assert counters_service.format_count(None) == "—"
    assert counters_service.format_count(1234) == "1,234"
    assert counters_service.kind_label("members") == "メンバー数"
    assert counters_service.kind_label("weird") == "weird"


def test_render_name_preserves_full_count_when_long_template() -> None:
    """長いテンプレートでも `{count}` の桁を切らずに 100 文字以内に収める。"""
    rendered = counters_service.render_name("あ" * 93 + "{count}", 1234567)
    assert len(rendered) == 100
    assert rendered.endswith("1,234,567")
    assert rendered.count("1,234,567") == 1
    # 複数の `{count}` もすべて完全な値を保つ。
    multi = counters_service.render_name("あ" * 50 + "{count} / {count}", 1234)
    assert len(multi) <= 100
    assert multi.count("1,234") == 2
    # 値が大きすぎて 100 文字に収まらないことはない（20 桁でも入る）。
    assert counters_service.render_name("x {count}", 12345678901234567890).endswith("12,345,678,901,234,567,890")


def test_interval_and_cooldown_boundaries() -> None:
    assert counters_service.validate_interval_seconds(600) == 600
    assert counters_service.validate_interval_seconds("86400") == 86400
    for bad in (599, 86401, True, 600.5, None, "abc"):
        with pytest.raises(ValueError, match="更新間隔"):
            counters_service.validate_interval_seconds(bad)
    assert counters_service.validate_interval_minutes("15") == 900
    assert counters_service.validate_interval_minutes(10) == 600
    for bad in ("9", "1441", True, None, "abc", 10.5):
        with pytest.raises(ValueError, match="更新間隔"):
            counters_service.validate_interval_minutes(bad)
    assert counters_service.interval_minutes(900) == 15
    assert counters_service.format_interval(900) == "15 分"
    assert counters_service.format_interval(3600) == "1 時間"
    assert counters_service.format_interval(5400) == "1 時間 30 分"

    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    counter = counters_service.Counter(
        id=1,
        guild_id=GUILD,
        channel_id=CHANNEL,
        kind="members",
        template="x {count}",
        last_edit_at=(now - timedelta(seconds=300)).isoformat(),
    )
    assert counters_service.edit_cooldown_remaining(counter, now=now) == 300
    counter.last_edit_at = (now - timedelta(seconds=600)).isoformat()
    assert counters_service.edit_cooldown_remaining(counter, now=now) == 0
    counter.last_edit_at = None
    assert counters_service.edit_cooldown_remaining(counter, now=now) == 0
    counter.last_edit_at = "broken"
    assert counters_service.edit_cooldown_remaining(counter, now=now) == 0


def test_channel_type_problem_and_snapshot_stats() -> None:
    assert counters_service.channel_type_problem("voice") is None
    assert counters_service.channel_type_problem("text") is None
    assert "ボイス" in (counters_service.channel_type_problem("category") or "")

    empty = counters_service.stats_from_snapshot(None)
    assert set(empty) == set(counters_service.KINDS)
    assert all(value is None for value in empty.values())

    snapshot = {
        "counter_stats": {
            "members": 10,
            "humans": 8,
            "bots": 2,
            "online": 4,
            "boosts": 3,
            "channels": 7,
            "roles": 5,
        }
    }
    assert counters_service.stats_from_snapshot(snapshot) == {
        "members": 10,
        "humans": 8,
        "bots": 2,
        "online": 4,
        "boosts": 3,
        "channels": 7,
        "roles": 5,
    }
    # 古いスナップショットでも、確実に分かるものだけ埋める。
    legacy = counters_service.stats_from_snapshot({"member_count": 5, "channels": [{"id": 1}], "roles": [{}, {}]})
    assert legacy["members"] == 5
    assert legacy["channels"] == 1
    assert legacy["roles"] == 2
    assert legacy["online"] is None


def test_counter_stats_snapshot_reads_guild_values() -> None:
    guild = _guild(
        [FakeChannel(CHANNEL), FakeChannel(CHANNEL2)],
        humans=3,
        bots=2,
        approximate_presence_count=4,
        premium_subscription_count=6,
        roles=[SimpleNamespace(id=1), SimpleNamespace(id=2), SimpleNamespace(id=3)],
    )
    stats = counter_stats_snapshot(guild)
    assert stats == {
        "members": 5,
        "humans": 3,
        "bots": 2,
        "online": 4,
        "boosts": 6,
        "channels": 2,
        "roles": 3,
    }
    # 値が無いギルドでも例外にしない（None を返す）。
    bare = counter_stats_snapshot(SimpleNamespace(id=1))
    assert bare["members"] is None
    assert bare["online"] is None


# --------------------------------------------------------------------------- #
# 設定・CRUD
# --------------------------------------------------------------------------- #
async def test_config_defaults_and_revision_conflict(db) -> None:
    current = await counters_service.get_config(db, GUILD)
    assert (current.enabled, current.interval_seconds, current.revision) == (False, 900, 0)

    saved, changes = await counters_service.save_config(db, GUILD, enabled=True, updated_by=7)
    assert saved.enabled is True
    assert saved.revision == 1
    assert changes == {"enabled": {"old": False, "new": True}}
    assert [item.guild_id for item in await counters_service.enabled_configs(db)] == [GUILD]

    # 同じ値では書き込まない（世代も進めない）。
    same, no_changes = await counters_service.save_config(db, GUILD, enabled=True, updated_by=7)
    assert no_changes == {}
    assert same.revision == 1

    saved, changes = await counters_service.save_config(db, GUILD, interval_seconds=1800, updated_by=7)
    assert saved.interval_seconds == 1800
    assert saved.revision == 2
    assert changes == {"interval_seconds": {"old": 900, "new": 1800}}

    # 古い世代からの保存は拒否する。
    with pytest.raises(RevisionConflict):
        await counters_service.save_config(db, GUILD, enabled=False, expected_revision=1)
    saved, _ = await counters_service.save_config(db, GUILD, enabled=False, expected_revision=2)
    assert saved.enabled is False
    assert saved.revision == 3

    with pytest.raises(ValueError):
        await counters_service.save_config(db, GUILD, enabled="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await counters_service.save_config(db, GUILD, interval_seconds=60)


async def test_counter_crud_limits_and_revision(db) -> None:
    created = await counters_service.add_counter(db, GUILD, CHANNEL, "members", actor_id=7)
    assert created.kind == "members"
    assert created.template == counters_service.DEFAULT_TEMPLATES["members"]
    assert created.enabled is True
    assert (await counters_service.get_config(db, GUILD)).revision == 1

    # 同じチャンネルは 2 回登録できない。
    with pytest.raises(ValueError, match="すでにカウンター"):
        await counters_service.add_counter(db, GUILD, CHANNEL, "bots", actor_id=7)

    for offset in range(1, counters_service.MAX_COUNTERS_PER_GUILD):
        await counters_service.add_counter(db, GUILD, CHANNEL + offset, "members", actor_id=7)
    assert await counters_service.count_counters(db, GUILD) == counters_service.MAX_COUNTERS_PER_GUILD
    with pytest.raises(ValueError, match="最大"):
        await counters_service.add_counter(db, GUILD, 9001, "members", actor_id=7)

    # 更新（種類・テンプレート）。
    updated, changes = await counters_service.update_counter(
        db, GUILD, CHANNEL, kind="bots", template="🤖 Bots {count}", actor_id=7
    )
    assert updated.kind == "bots"
    assert updated.template == "🤖 Bots {count}"
    assert set(changes) == {"kind", "template"}
    _, no_changes = await counters_service.update_counter(db, GUILD, CHANNEL, kind="bots", template="🤖 Bots {count}")
    assert no_changes == {}
    with pytest.raises(ValueError, match="登録されていません"):
        await counters_service.update_counter(db, GUILD, 9999, template="x {count}")

    # 個別 ON/OFF（ON に戻すと失敗回数・自動停止をリセット）。
    await counters_service.mark_failure(db, created.id, error="boom", at="2026-12-24T00:00:00+00:00")
    toggled, toggle_changes = await counters_service.set_counter_enabled(db, GUILD, CHANNEL, False, actor_id=7)
    assert toggled.enabled is False
    assert toggle_changes == {"enabled": {"old": True, "new": False}}
    _, same = await counters_service.set_counter_enabled(db, GUILD, CHANNEL, False, actor_id=7)
    assert same == {}
    resumed, _ = await counters_service.set_counter_enabled(db, GUILD, CHANNEL, True, actor_id=7)
    assert resumed.enabled is True
    assert resumed.failure_count == 0
    assert resumed.auto_disabled is False
    assert resumed.last_error is None
    with pytest.raises(ValueError):
        await counters_service.set_counter_enabled(db, GUILD, CHANNEL, "on")  # type: ignore[arg-type]

    # 古い世代からの操作は拒否する。
    stale = (await counters_service.get_config(db, GUILD)).revision - 1
    with pytest.raises(RevisionConflict):
        await counters_service.add_counter(db, GUILD, 9200, "roles", actor_id=7, expected_revision=stale)
    with pytest.raises(RevisionConflict):
        await counters_service.update_counter(db, GUILD, CHANNEL, template="x {count}", expected_revision=stale)
    with pytest.raises(RevisionConflict):
        await counters_service.set_counter_enabled(db, GUILD, CHANNEL, False, expected_revision=stale)
    with pytest.raises(RevisionConflict):
        await counters_service.remove_counter(db, GUILD, CHANNEL, expected_revision=stale)

    assert await counters_service.get_counter(db, GUILD, CHANNEL) is not None
    assert await counters_service.remove_counter(db, GUILD, CHANNEL, actor_id=7) is True
    assert await counters_service.remove_counter(db, GUILD, CHANNEL, actor_id=7) is False
    assert len(await counters_service.list_counters(db, GUILD)) == counters_service.MAX_COUNTERS_PER_GUILD - 1

    for bad_channel in (0, None, True, "abc"):
        with pytest.raises(ValueError):
            await counters_service.add_counter(db, GUILD, bad_channel, "members")
    with pytest.raises(ValueError):
        await counters_service.add_counter(db, GUILD, 9300, "weird")
    with pytest.raises(ValueError):
        await counters_service.add_counter(db, GUILD, 9301, "members", "no placeholder")


async def test_stopping_auto_disabled_counter_preserves_failure_reason(db) -> None:
    """自動停止したカウンターに OFF を送っても、失敗回数・自動停止・理由を消さない。"""
    await counters_service.save_config(db, GUILD, enabled=True, updated_by=1)
    created = await counters_service.add_counter(db, GUILD, CHANNEL, "members", actor_id=1)
    for _ in range(counters_service.MAX_CONSECUTIVE_FAILURES):
        await counters_service.mark_failure(db, created.id, error="no permission", at="2026-12-24T00:00:00+00:00")
    before = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert before is not None and before.auto_disabled is True and before.enabled is False
    revision_before = (await counters_service.get_config(db, GUILD)).revision

    after, changes = await counters_service.set_counter_enabled(db, GUILD, CHANNEL, False, actor_id=1)
    assert changes == {}
    assert after.auto_disabled is True
    assert after.failure_count == counters_service.MAX_CONSECUTIVE_FAILURES
    assert after.last_error == "no permission"
    assert (await counters_service.get_config(db, GUILD)).revision == revision_before

    # ON に戻すと失敗状態をリセットする。
    resumed, changes = await counters_service.set_counter_enabled(db, GUILD, CHANNEL, True, actor_id=1)
    assert changes == {"enabled": {"old": False, "new": True}}
    assert resumed.enabled is True and resumed.auto_disabled is False
    assert resumed.failure_count == 0 and resumed.last_error is None


async def test_mark_results_and_auto_disable(db) -> None:
    counter = await _add_ready(db)
    at = "2026-12-24T00:00:00+00:00"

    await counters_service.mark_edited(db, counter.id, value=10, name="👥 メンバー: 10", at=at)
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None
    assert (saved.last_value, saved.last_name) == (10, "👥 メンバー: 10")
    assert saved.last_edit_at == at
    assert saved.last_checked_at == at

    # レート制限の観測は確認時刻だけを動かす（反映済みの値・名前と最終編集時刻は変えない）。
    later = "2026-12-24T00:05:00+00:00"
    await counters_service.mark_observed(db, counter.id, at=later)
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None
    assert saved.last_value == 10
    assert saved.last_name == "👥 メンバー: 10"
    assert saved.last_edit_at == at
    assert saved.last_checked_at == later

    # 失敗 1 回 → 成功でリセット → 3 回連続で自動停止。
    updated, auto = await counters_service.mark_failure(db, counter.id, error="boom", at=later)
    assert updated is not None and auto is False
    assert updated.failure_count == 1
    assert updated.enabled is True
    await counters_service.mark_checked(db, counter.id, value=11, name="👥 メンバー: 11", at=later)
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None
    assert saved.failure_count == 0 and saved.last_error is None

    for _ in range(counters_service.MAX_CONSECUTIVE_FAILURES - 1):
        _, auto = await counters_service.mark_failure(db, counter.id, error="no permission", at=later)
        assert auto is False
    updated, auto = await counters_service.mark_failure(db, counter.id, error="no permission", at=later)
    assert auto is True
    assert updated is not None
    assert updated.auto_disabled is True
    assert updated.enabled is False
    assert updated.failure_count == counters_service.MAX_CONSECUTIVE_FAILURES
    # すでに自動停止済みなら「この呼び出しで停止した」は False のまま。
    _, auto_again = await counters_service.mark_failure(db, counter.id, error="no permission", at=later)
    assert auto_again is False

    # 編集を試みた失敗は last_edit_at も動かす。
    await counters_service.set_counter_enabled(db, GUILD, CHANNEL, True)
    attempt_at = "2026-12-24T01:00:00+00:00"
    updated, _ = await counters_service.mark_failure(
        db, counter.id, error="HTTP 429", at=attempt_at, edit_attempted=True
    )
    assert updated is not None
    assert updated.last_edit_at == attempt_at

    assert await counters_service.mark_failure(db, 999999, error="x", at=later) == (None, False)


# --------------------------------------------------------------------------- #
# Cog: ループと更新の条件
# --------------------------------------------------------------------------- #
def _cog(db, guild: SimpleNamespace) -> tuple[Counters, FakeBot]:
    bot = FakeBot(db, guild)
    return Counters(bot), bot  # type: ignore[arg-type]


async def test_cog_does_nothing_when_guild_is_off(db) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter")
    guild = _guild([channel])
    cog, _ = _cog(db, guild)
    await counters_service.add_counter(db, GUILD, CHANNEL, "members", actor_id=1)

    assert await cog.update_guild(GUILD) == []
    channel.edit.assert_not_awaited()


async def test_cog_skips_edit_when_value_unchanged(db) -> None:
    channel = FakeChannel(CHANNEL, "👥 メンバー: 3")
    guild = _guild([channel], humans=2, bots=1)
    cog, _ = _cog(db, guild)
    await _add_ready(db)

    results = await cog.update_guild(GUILD)
    assert [result.status for result in results] == ["unchanged"]
    channel.edit.assert_not_awaited()
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None and saved.last_value == 3 and saved.last_checked_at is not None


async def test_cog_edits_only_when_value_changed_and_respects_cooldown(db) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter")
    guild = _guild([channel], humans=2, bots=1)
    cog, _ = _cog(db, guild)
    await _add_ready(db)

    results = await cog.update_guild(GUILD)
    assert [result.status for result in results] == ["edited"]
    channel.edit.assert_awaited_once()
    assert channel.edit.await_args.kwargs["name"] == "👥 メンバー: 3"
    assert "reason" in channel.edit.await_args.kwargs

    # 名前が一致するようになったので、次は編集しない。
    await cog.update_guild(GUILD)
    assert channel.edit.await_count == 1

    # 値が変わっても、前回の編集から 10 分経っていなければ見送る。
    guild.member_count = 4
    guild.members.append(SimpleNamespace(id=101, bot=False))
    results = await cog.update_guild(GUILD)
    assert [result.status for result in results] == ["rate_limited"]
    assert channel.edit.await_count == 1
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    # まだ名前は変わっていないので、反映済みの値は 3 のまま。
    assert saved is not None and saved.last_value == 3
    assert saved.last_checked_at is not None

    # 11 分前に編集していたことにすると、また編集できる。
    old = (datetime.now(UTC) - timedelta(seconds=660)).isoformat()
    await db.write(
        "UPDATE stat_counters SET last_edit_at = ? WHERE guild_id = ? AND channel_id = ?", (old, GUILD, CHANNEL)
    )
    results = await cog.update_guild(GUILD)
    assert [result.status for result in results] == ["edited"]
    assert channel.edit.await_count == 2
    assert channel.name == "👥 メンバー: 4"


async def test_cog_text_channel_normalized_name_is_not_renamed_every_cycle(db) -> None:
    """テキストチャンネルの正規化（小文字・空白→ハイフン）で毎回編集し直さない。"""
    channel = FakeChannel(CHANNEL, "old-name", channel_type="text", normalize=True)
    guild = _guild([channel], humans=2, bots=1)
    cog, _ = _cog(db, guild)
    await _add_ready(db, template="Members {count}")

    results = await cog.update_guild(GUILD)
    assert results[0].status == "edited"
    assert channel.name == "members-3"
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None and saved.last_name == "members-3"

    # 10 分以上経っても、値が同じでチャンネル名が前回のままなら編集しない。
    old = (datetime.now(UTC) - timedelta(seconds=660)).isoformat()
    await db.write(
        "UPDATE stat_counters SET last_edit_at = ? WHERE guild_id = ? AND channel_id = ?", (old, GUILD, CHANNEL)
    )
    results = await cog.update_guild(GUILD)
    assert results[0].status == "unchanged"
    assert channel.edit.await_count == 1

    # 誰かが名前を変えたら、次はカウンターの名前に戻す。
    channel.name = "manual-rename"
    results = await cog.update_guild(GUILD)
    assert results[0].status == "edited"
    assert channel.name == "members-3"
    assert channel.edit.await_count == 2


async def test_single_channel_manual_update_does_not_delay_other_counters(db) -> None:
    """1 チャンネルだけの手動更新でギルド全体の定期確認が遅れない。"""
    first = FakeChannel(CHANNEL, "old1")
    second = FakeChannel(CHANNEL2, "old2")
    guild = _guild([first, second], humans=2, bots=1)
    cog, _ = _cog(db, guild)
    await _add_ready(db)
    await counters_service.add_counter(db, GUILD, CHANNEL2, "members", actor_id=1)

    # 1 チャンネルだけ手動更新する。
    results = await cog.update_guild(GUILD, channel_id=CHANNEL, manual=True)
    assert [result.channel_id for result in results] == [CHANNEL]
    assert CHANNEL not in cog._last_cycle
    # ギルドはまだ確認時刻になっておらず、次のループで残りを更新できる。
    config = await counters_service.get_config(db, GUILD)
    assert cog._guild_due(config, now=time_monotonic_plus(1.0)) is True
    await cog.counter_loop.coro(cog)
    assert second.edit.await_count == 1
    assert first.edit.await_count == 1
    assert GUILD in cog._last_cycle


def time_monotonic_plus(seconds: float) -> float:
    import time

    return time.monotonic() + seconds


async def test_counter_web_stats_uses_cached_values_only(db) -> None:
    """Web のプレビュー用の値は、更新ループが集めたキャッシュだけを返す。"""
    channel = FakeChannel(CHANNEL, "old")
    guild = _guild([channel], humans=3, bots=1)
    cog, _ = _cog(db, guild)
    assert cog.web_stats(GUILD) is None
    await _add_ready(db)
    await cog.update_guild(GUILD)
    stats = cog.web_stats(GUILD)
    assert stats is not None
    assert stats["members"] == 4 and stats["humans"] == 3 and stats["bots"] == 1
    # 返り値を書き換えてもキャッシュは変わらない。
    stats["members"] = 999
    assert (cog.web_stats(GUILD) or {}).get("members") == 4
    # ギルドを OFF にして更新するとキャッシュを片付ける。
    await counters_service.save_config(db, GUILD, enabled=False, updated_by=1)
    assert await cog.update_guild(GUILD) == []
    assert cog.web_stats(GUILD) is None


async def test_guild_due_uses_minimum_interval(db) -> None:
    guild = _guild([])
    cog, _ = _cog(db, guild)
    config = counters_service.CounterConfig(guild_id=GUILD, enabled=True, interval_seconds=600)
    assert cog._guild_due(config, now=1000.0) is True
    cog._last_cycle[GUILD] = 1000.0
    assert cog._guild_due(config, now=1599.0) is False
    assert cog._guild_due(config, now=1600.0) is True
    # 設定が 10 分未満でも下限 10 分を守る。
    short = counters_service.CounterConfig(guild_id=GUILD, enabled=True, interval_seconds=60)
    assert cog._guild_due(short, now=1599.0) is False
    longer = counters_service.CounterConfig(guild_id=GUILD, enabled=True, interval_seconds=1800)
    assert cog._guild_due(longer, now=2799.0) is False
    assert cog._guild_due(longer, now=2800.0) is True


async def test_cog_missing_permission_fails_and_auto_disables_with_audit(db) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter", manage=False)
    guild = _guild([channel])
    cog, _ = _cog(db, guild)
    await _enable_audit(db)
    await _add_ready(db)

    for _ in range(counters_service.MAX_CONSECUTIVE_FAILURES):
        results = await cog.update_guild(GUILD)
        assert [result.status for result in results] == ["failed"]
    channel.edit.assert_not_awaited()
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None
    assert saved.auto_disabled is True
    assert saved.enabled is False
    assert saved.failure_count == counters_service.MAX_CONSECUTIVE_FAILURES
    assert "チャンネルの管理" in (saved.last_error or "")
    events = [event for event in await _audit_events(db) if event.event_type == "counter_error"]
    # 最初の失敗と自動停止の 2 件だけ（毎回の失敗で埋めない）。
    assert len(events) == 2
    assert "自動停止" in events[-1].detail

    # 自動停止したカウンターは次の回から対象外。
    assert await cog.update_guild(GUILD) == []


async def test_cog_forbidden_and_http_errors_are_recorded(db) -> None:
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    channel = FakeChannel(CHANNEL, "🔊 counter", edit_error=forbidden)
    guild = _guild([channel])
    cog, _ = _cog(db, guild)
    await _add_ready(db)

    results = await cog.update_guild(GUILD)
    assert results[0].status == "failed"
    assert "チャンネルの管理" in results[0].detail
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None
    assert saved.last_error is not None and "チャンネルの管理" in saved.last_error
    assert saved.last_edit_at is not None
    assert saved.failure_count == 1

    # 429 はレート制限の文言にして、次の回に回す。
    limited = discord.HTTPException(SimpleNamespace(status=429, reason="Too Many Requests"), "slow down")
    channel.edit_error = limited
    await db.write("UPDATE stat_counters SET last_edit_at = NULL WHERE guild_id = ?", (GUILD,))
    results = await cog.update_guild(GUILD)
    assert results[0].status == "failed"
    assert "429" in results[0].detail
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None and saved.failure_count == 2

    # それ以外の HTTP エラーも理由にステータスを出す。
    channel.edit_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    await db.write("UPDATE stat_counters SET last_edit_at = NULL WHERE guild_id = ?", (GUILD,))
    results = await cog.update_guild(GUILD)
    assert results[0].status == "failed"
    assert "500" in results[0].detail
    assert await counters_service.get_counter(db, GUILD, CHANNEL) is not None


async def test_cog_missing_channel_bad_type_and_online_fetch(db) -> None:
    # チャンネルが消えている。
    guild = _guild([])
    cog, _ = _cog(db, guild)
    await _add_ready(db)
    results = await cog.update_guild(GUILD)
    assert results[0].status == "failed"
    assert "チャンネルが見つかりません" in results[0].detail

    # カウンターに使えない種類（カテゴリ）。
    category = FakeChannel(CHANNEL, "📁 cat", channel_type="category")
    guild = _guild([category])
    cog, _ = _cog(db, guild)
    results = await cog.update_guild(GUILD)
    assert results[0].status == "failed"
    assert "使えるのは" in results[0].detail
    category.edit.assert_not_awaited()

    # オンライン数はキャッシュに無ければ fetch_guild で取る。
    channel = FakeChannel(CHANNEL, "🟢 オンライン: 1")
    guild = _guild([channel], approximate_presence_count=None)
    cog, bot = _cog(db, guild)
    await counters_service.update_counter(db, GUILD, CHANNEL, kind="online", template="🟢 オンライン: {count}")
    bot.fetch_guild.return_value = SimpleNamespace(approximate_presence_count=12)
    results = await cog.update_guild(GUILD)
    assert results[0].status == "edited"
    assert channel.name == "🟢 オンライン: 12"
    bot.fetch_guild.assert_awaited_once_with(GUILD, with_counts=True)

    # 取得できなければ失敗として記録する（0 人と誤表示しない）。
    channel2 = FakeChannel(CHANNEL2, "🟢 オンライン: 1")
    guild = _guild([channel, channel2], approximate_presence_count=None)
    cog, bot = _cog(db, guild)
    await counters_service.add_counter(db, GUILD, CHANNEL2, "online", actor_id=1)
    bot.fetch_guild.side_effect = discord.HTTPException(SimpleNamespace(status=500, reason="error"), "boom")
    results = await cog.update_guild(GUILD, channel_id=CHANNEL2)
    assert results[0].status == "failed"
    assert "オンライン数" in results[0].detail


async def test_cog_one_failure_does_not_stop_other_counters(db) -> None:
    channel = FakeChannel(CHANNEL2, "🔊 second")
    guild = _guild([channel])
    cog, _ = _cog(db, guild)
    await _add_ready(db)  # CHANNEL は存在しない（失敗する）
    await counters_service.add_counter(db, GUILD, CHANNEL2, "members", actor_id=1)

    results = await cog.update_guild(GUILD)
    assert [result.status for result in results] == ["failed", "edited"]
    assert channel.edit.await_count == 1


async def test_cog_boosts_channels_roles_and_humans_values(db) -> None:
    channel = FakeChannel(CHANNEL, "old")
    guild = _guild([channel], humans=3, bots=1, roles=[SimpleNamespace(id=1), SimpleNamespace(id=2)])
    guild.premium_subscription_count = 5
    cog, _ = _cog(db, guild)
    await _add_ready(db, template="👤 人数: {count}")

    stats = await cog._guild_stats(guild, need_online=False)
    assert stats["members"] == 4
    assert stats["humans"] == 3
    assert stats["bots"] == 1
    assert stats["boosts"] == 5
    assert stats["channels"] == 1
    assert stats["roles"] == 2

    results = await cog.update_guild(GUILD)
    assert results[0].status == "edited"
    assert channel.name == "👤 人数: 4"


# --------------------------------------------------------------------------- #
# コマンド（`/counter`）
# --------------------------------------------------------------------------- #
def test_counter_commands_are_hybrid_group_with_expected_subcommands(bot) -> None:
    group = bot.get_command("counter")
    assert isinstance(group, commands.HybridGroup)
    assert group.invoke_without_command is True
    names = {command.name for command in group.commands}
    assert {"list", "add", "remove", "toggle", "update"} <= names
    tree_group = bot.tree.get_command("counter")
    assert tree_group is not None
    assert {"list", "add", "remove", "toggle", "update"} <= {command.name for command in tree_group.commands}
    # コマンドの説明は日本語。
    for command in [group, *group.commands]:
        assert command.description
        assert any("\u3040" <= char <= "\u9fff" for char in command.description)


async def test_counter_add_list_and_remove_commands(db) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter")
    guild = _guild([channel])
    cog, _ = _cog(db, guild)
    await _enable_audit(db)
    ctx = _Ctx(guild)

    await cog.list_command.callback(cog, ctx)
    assert "まだカウンターは登録されていません" in _text(ctx.sent[-1])
    assert "OFF" in _text(ctx.sent[-1])

    await cog.add_command.callback(cog, ctx, channel, "members", None)
    created_text = _text(ctx.sent[-1])
    assert "追加しました" in created_text
    assert "上書きされます" in created_text
    assert "ギルド全体は OFF" in created_text
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None and saved.kind == "members"
    # 追加しただけではギルド全体は ON にならない（明示 opt-in）。
    assert (await counters_service.get_config(db, GUILD)).enabled is False

    # 同じチャンネルは重複できない。
    await cog.add_command.callback(cog, ctx, channel, "bots", None)
    assert "追加できません" in _text(ctx.sent[-1])

    # テンプレートが不正なら追加しない。
    channel2 = FakeChannel(CHANNEL2, "🔊 two")
    guild.channels.append(channel2)
    await cog.add_command.callback(cog, ctx, channel2, "members", "no placeholder")
    assert "追加できません" in _text(ctx.sent[-1])
    assert await counters_service.get_counter(db, GUILD, CHANNEL2) is None

    # 権限の無いチャンネルは追加できない。
    blocked = FakeChannel(7777, "🔇 blocked", manage=False)
    guild.channels.append(blocked)
    await cog.add_command.callback(cog, ctx, blocked, "members", None)
    assert "チャンネルの管理" in _text(ctx.sent[-1])

    await cog.list_command.callback(cog, ctx)
    listed = _text(ctx.sent[-1])
    assert f"<#{CHANNEL}>" in listed
    assert "メンバー数" in listed
    assert "上書きされます" in listed

    # 削除。
    await cog.remove_command.callback(cog, ctx, channel)
    assert "削除しました" in _text(ctx.sent[-1])
    assert await counters_service.get_counter(db, GUILD, CHANNEL) is None
    await cog.remove_command.callback(cog, ctx, channel)
    assert "見つかりません" in _text(ctx.sent[-1])

    events = await _audit_events(db)
    assert [event.event_type for event in events] == ["counter_admin_action", "counter_admin_action"]
    assert "追加" in events[0].detail
    assert "削除" in events[1].detail


async def test_counter_add_requires_author_channel_permission(db) -> None:
    """実行者がそのチャンネルを管理できない（チャンネル権限の上書きで拒否）なら追加できない。"""
    channel = FakeChannel(CHANNEL, "🔊 no-perm", manage=True, author_manage=False)
    guild = _guild([channel])
    cog, _ = _cog(db, guild)
    ctx = _Ctx(guild)
    await cog.add_command.callback(cog, ctx, channel, "members", None)
    assert "チャンネルの管理" in _text(ctx.sent[-1])
    assert await counters_service.get_counter(db, GUILD, CHANNEL) is None


async def test_counter_toggle_guild_and_single_counter(db) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter")
    guild = _guild([channel])
    cog, _ = _cog(db, guild)
    await counters_service.add_counter(db, GUILD, CHANNEL, "members", actor_id=1)
    ctx = _Ctx(guild)

    await cog.toggle_command.callback(cog, ctx, None, None)
    assert (await counters_service.get_config(db, GUILD)).enabled is True
    assert "OFF → ON" in _text(ctx.sent[-1])

    await cog.toggle_command.callback(cog, ctx, "on", None)
    assert "変更はありません" in _text(ctx.sent[-1])

    await cog.toggle_command.callback(cog, ctx, "maybe", None)
    assert "切り替えできません" in _text(ctx.sent[-1])
    assert (await counters_service.get_config(db, GUILD)).enabled is True

    # チャンネルを指定するとそのカウンターだけを切り替える。
    await cog.toggle_command.callback(cog, ctx, None, channel)
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None and saved.enabled is False
    assert "OFF にしました" in _text(ctx.sent[-1])
    await cog.toggle_command.callback(cog, ctx, "on", channel)
    saved = await counters_service.get_counter(db, GUILD, CHANNEL)
    assert saved is not None and saved.enabled is True
    assert "ON に戻しました" in _text(ctx.sent[-1])
    await cog.toggle_command.callback(cog, ctx, "on", channel)
    assert "変更はありません" in _text(ctx.sent[-1])

    # 登録していないチャンネル。
    other = FakeChannel(CHANNEL2, "🔊 other")
    await cog.toggle_command.callback(cog, ctx, None, other)
    assert "登録されていません" in _text(ctx.sent[-1])

    # ギルド全体を OFF に戻す。
    await cog.toggle_command.callback(cog, ctx, None, None)
    assert (await counters_service.get_config(db, GUILD)).enabled is False
    assert "ON → OFF" in _text(ctx.sent[-1])


async def test_counter_update_command_reports_results(db) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter")
    guild = _guild([channel], humans=2, bots=1)
    cog, _ = _cog(db, guild)
    ctx = _Ctx(guild)

    await cog.update_command.callback(cog, ctx, None)
    assert "OFF です" in _text(ctx.sent[-1])

    await _add_ready(db)
    await cog.update_command.callback(cog, ctx, None)
    assert "更新しました" in _text(ctx.sent[-1])
    assert "👥 メンバー: 3" in _text(ctx.sent[-1])

    # 2 回目は値が変わっていないので「変更なし」。
    await cog.update_command.callback(cog, ctx, None)
    assert "変更なし" in _text(ctx.sent[-1])

    # 登録されていないチャンネルを指定したとき。
    other = FakeChannel(9999, "🔊 other")
    await cog.update_command.callback(cog, ctx, other)
    assert "登録されていません" in _text(ctx.sent[-1])

    # 失敗時は警告の見出し。
    channel.edit_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    guild.member_count = 5
    guild.members.append(SimpleNamespace(id=102, bot=False))
    guild.members.append(SimpleNamespace(id=103, bot=False))
    await db.write("UPDATE stat_counters SET last_edit_at = NULL WHERE guild_id = ?", (GUILD,))
    await cog.update_command.callback(cog, ctx, None)
    assert "一部失敗" in _text(ctx.sent[-1])
    assert "チャンネルの管理" in _text(ctx.sent[-1])


async def test_counter_update_command_rate_limited_message(db) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter")
    guild = _guild([channel], humans=2, bots=1)
    cog, _ = _cog(db, guild)
    await _add_ready(db)
    ctx = _Ctx(guild)
    await cog.update_command.callback(cog, ctx, None)
    assert "更新しました" in _text(ctx.sent[-1])

    guild.member_count = 4
    guild.members.append(SimpleNamespace(id=101, bot=False))
    await cog.update_command.callback(cog, ctx, None)
    assert "レート制限のため見送り" in _text(ctx.sent[-1])


def test_counter_cog_loads_and_handles_lifecycle():
    """`cog_load` / `cog_unload` がループの二重起動をせず、状態を片付ける。"""
    import asyncio

    guild = _guild([])

    class _Bot:
        db = None
        wait_until_ready = AsyncMock()

        def is_ready(self) -> bool:
            return False

        def get_guild(self, _guild_id):
            return guild

    cog = Counters(_Bot())  # type: ignore[arg-type]
    asyncio.run(cog.cog_load())
    cog._last_cycle[GUILD] = 1.0
    cog._locks[GUILD] = asyncio.Lock()
    asyncio.run(cog.cog_unload())
    assert cog._last_cycle == {}
    assert cog._locks == {}


async def test_counter_loop_processes_only_due_guilds(db, monkeypatch) -> None:
    channel = FakeChannel(CHANNEL, "🔊 counter")
    guild = _guild([channel], humans=2, bots=1)
    cog, _ = _cog(db, guild)
    await _add_ready(db)

    # ループ本体を直接 1 回呼ぶ。
    await cog.counter_loop.coro(cog)
    assert channel.edit.await_count == 1
    # 直後は 10 分経っていないので、もう 1 回呼んでも編集しない。
    await cog.counter_loop.coro(cog)
    assert channel.edit.await_count == 1

    # 確認に失敗しても例外を外に出さない（次の回で再試行）。
    async def broken(_db):
        raise RuntimeError("db down")

    monkeypatch.setattr(counters_service, "enabled_configs", broken)
    await cog.counter_loop.coro(cog)
