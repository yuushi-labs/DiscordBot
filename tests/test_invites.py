"""招待トラッカー（`services/invites.py`・`cogs/invites.py`）のテスト。

- スキーマ v38 への移行（既存データを保ったまま `invite_tracker_settings` / `invite_cache` /
  `invite_uses` が増える）
- 設定（既定 OFF・Fake 判定日数 1〜30 日・新規アカウント 0〜90 日・`revision` による同時編集検出）
- 招待の帰属は推測しない（キャッシュ欠落・権限不足・レート制限・複数候補・一時招待の消失・
  バニティ URL・招待者不明）
- 招待キャッシュ（置き換え・作成/削除イベント）
- 参加記録と退出（Fake / left）・新規アカウントの参考指標・ランキング・集計・履歴リセット
- Cog のイベント（OFF では何もしない・ログ通知は非公開チャンネルだけ）と `/invites` の各サブコマンド
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

from cogs.invites import RESET_KIND, Invites
from services import database as database_module
from services import invites as invites_service
from services import logging as audit_service
from services import view_state
from services.revision import RevisionConflict

GUILD = 7100
OTHER_GUILD = 7200
LOG_CHANNEL = 9100
PUBLIC_CHANNEL = 9101
BOT_ID = 99
INVITER = 555
INVITER2 = 556


# --------------------------------------------------------------------------- #
# テスト用の部品
# --------------------------------------------------------------------------- #
class _PrivateChannel(discord.TextChannel):
    """`isinstance(channel, discord.TextChannel)` を通す非公開（または公開）チャンネル。"""

    def __init__(self, channel_id: int = LOG_CHANNEL, *, public: bool = False, guild_id: int = GUILD) -> None:
        self.id = channel_id
        self.name = "invite-log"
        self._public = public
        self.guild = SimpleNamespace(id=guild_id)
        self.default_role = SimpleNamespace(permissions=SimpleNamespace(view_channel=public))
        self.sent: list[tuple[tuple, dict]] = []
        self.send_error: Exception | None = None

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def permissions_for(self, member) -> SimpleNamespace:
        if member is self.default_role or getattr(member, "id", None) == 1:
            return SimpleNamespace(view_channel=self._public)
        return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)

    async def send(self, *args, **kwargs) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((args, kwargs))


class FakeGuild:
    def __init__(
        self,
        channels: list | None = None,
        *,
        guild_id: int = GUILD,
        manage_guild: bool = True,
        vanity: str | None = None,
    ) -> None:
        self.id = guild_id
        self.name = "テストサーバー"
        self.channels = list(channels or [])
        self.me = SimpleNamespace(
            id=BOT_ID,
            guild_permissions=SimpleNamespace(manage_guild=manage_guild, administrator=False),
        )
        self.default_role = SimpleNamespace(id=1, permissions=SimpleNamespace(view_channel=False))
        self.vanity_url_code = vanity
        self.invites_result: list[SimpleNamespace] = []
        self.invites_error: Exception | None = None
        self.invites = AsyncMock(side_effect=self._invites)
        self.vanity_result: SimpleNamespace | None = None
        self.vanity_error: Exception | None = None
        self.vanity_invite = AsyncMock(side_effect=self._vanity_invite)
        self.fetch_channel_error: Exception | None = None
        self.fetch_channel = AsyncMock(side_effect=self._fetch_channel)

    async def _invites(self) -> list[SimpleNamespace]:
        if self.invites_error is not None:
            raise self.invites_error
        return list(self.invites_result)

    async def _vanity_invite(self) -> SimpleNamespace | None:
        if self.vanity_error is not None:
            raise self.vanity_error
        return self.vanity_result

    async def _fetch_channel(self, channel_id: int):
        if self.fetch_channel_error is not None:
            raise self.fetch_channel_error
        channel = self.get_channel(channel_id)
        if channel is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown channel")
        return channel

    def get_channel(self, channel_id: int):
        return next((channel for channel in self.channels if channel.id == channel_id), None)


class FakeBot:
    def __init__(self, db, guilds: list[FakeGuild]) -> None:
        self.db = db
        self.guilds = list(guilds)
        self.added_views: list[object] = []

    def add_view(self, view: object) -> None:
        self.added_views.append(view)


def _invite(
    code: str,
    *,
    uses: int = 0,
    inviter_id: int | None = INVITER,
    inviter_name: str = "招待者A",
    max_uses: int = 0,
    max_age: int = 0,
    temporary: bool = False,
    channel_id: int = 1234,
    created_at: datetime | None = None,
    guild_id: int | None = GUILD,
) -> SimpleNamespace:
    inviter = None
    if inviter_id is not None:
        inviter = SimpleNamespace(id=inviter_id, display_name=inviter_name, name=inviter_name)
    channel = SimpleNamespace(id=channel_id)
    return SimpleNamespace(
        code=code,
        inviter=inviter,
        uses=uses,
        max_uses=max_uses,
        max_age=max_age,
        temporary=temporary,
        channel=channel,
        created_at=created_at or datetime(2026, 12, 1, tzinfo=UTC),
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        guild_id=guild_id,
    )


def _member(
    guild: FakeGuild,
    user_id: int = 200,
    *,
    name: str = "参加者",
    created_at: datetime | None = None,
    bot: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        bot=bot,
        display_name=name,
        guild=guild,
        created_at=created_at or datetime(2026, 1, 1, tzinfo=UTC),
        created_at_iso=(created_at or datetime(2026, 1, 1, tzinfo=UTC)).isoformat(),
    )


class _Ctx:
    def __init__(self, guild: FakeGuild, *, author_id: int = 7) -> None:
        self.guild = guild
        self.author = SimpleNamespace(id=author_id, __str__=lambda _self: "管理者")
        self.interaction = None
        self.sent: list[discord.Embed] = []
        self.views: list[object] = []
        self._next_message_id = 900001

    async def send(self, content=None, *, embed=None, view=None, **kwargs) -> SimpleNamespace:
        self.sent.append(embed)
        if view is not None:
            self.views.append(view)
        self._next_message_id += 1
        return SimpleNamespace(id=self._next_message_id)

    async def reply(self, content=None, *, embed=None, **kwargs) -> None:
        self.sent.append(embed)

    async def defer(self, *args, **kwargs) -> None:
        return None


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    if embed.footer and embed.footer.text:
        parts.append(embed.footer.text)
    return "\n".join(parts)


def _cog(db, guild: FakeGuild) -> tuple[Invites, FakeBot]:
    fake_bot = FakeBot(db, [guild])
    return Invites(fake_bot), fake_bot  # type: ignore[arg-type]


async def _enable(db, guild_id: int = GUILD, **fields) -> None:
    await invites_service.save_config(db, guild_id, enabled=True, updated_by=1, **fields)


async def _enable_audit(db, guild_id: int = GUILD) -> None:
    await audit_service.save_config(db, guild_id, updated_by=1, log_channel_id=999, enabled=True)


async def _audit_events(db, guild_id: int = GUILD) -> list[SimpleNamespace]:
    cursor = await db.conn.execute(
        "SELECT event_type, detail FROM audit_log_events WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [SimpleNamespace(event_type=row["event_type"], detail=str(row["detail"])) for row in rows]


# --------------------------------------------------------------------------- #
# スキーマ v39 への移行
# --------------------------------------------------------------------------- #
async def test_migrate_from_v38_adds_invite_tables_and_keeps_data(tmp_path):
    """v38 の DB を開いても既存の設定を保ったまま、招待トラッカーの表が増える。"""
    import aiosqlite

    path = tmp_path / "v38.db"
    conn = await aiosqlite.connect(path)
    try:
        for version, script in database_module.MIGRATIONS:
            if version > 38:
                break
            await conn.executescript(script)
        await conn.execute("INSERT INTO schema_version (version) VALUES (38)")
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
        assert database_module.SCHEMA_VERSION >= 39
        cursor = await database.conn.execute("SELECT preset FROM guild_settings WHERE guild_id = 7")
        assert (await cursor.fetchone())["preset"] == "strict"
        await cursor.close()
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"invite_tracker_settings", "invite_cache", "invite_uses"} <= tables
        # 新規ギルドは既定 OFF（行を作らない）。
        config = await invites_service.get_config(database, 1)
        assert config.enabled is False
        assert config.fake_days == invites_service.DEFAULT_FAKE_DAYS
        assert config.new_account_days == invites_service.DEFAULT_NEW_ACCOUNT_DAYS
        assert config.revision == 0
        assert await invites_service.list_cache(database, 1) == []
        assert await invites_service.recent_uses(database, 1) == []
    finally:
        await database.close()


def test_invites_migration_is_registered() -> None:
    migrations = dict(database_module.MIGRATIONS)
    assert migrations[39] is database_module.SCHEMA_V39
    assert "invite_tracker_settings" in database_module.SCHEMA_V39
    assert "invite_cache" in database_module.SCHEMA_V39
    assert "invite_uses" in database_module.SCHEMA_V39


# --------------------------------------------------------------------------- #
# 検証・純粋関数
# --------------------------------------------------------------------------- #
def test_validate_fake_and_new_account_days() -> None:
    assert invites_service.validate_fake_days(1) == 1
    assert invites_service.validate_fake_days("30") == 30
    for bad in (0, -1, 31, "abc", None, True, 1.5):
        with pytest.raises(ValueError, match="Fake 判定日数"):
            invites_service.validate_fake_days(bad)

    assert invites_service.validate_new_account_days(0) == 0
    assert invites_service.validate_new_account_days("90") == 90
    for bad in (-1, 91, "abc", None, False, 2.5):
        with pytest.raises(ValueError, match="新規アカウント"):
            invites_service.validate_new_account_days(bad)


def test_normalize_invite_and_labels() -> None:
    payload = invites_service.normalize_invite(
        {
            "code": " abc ",
            "inviter_id": "555",
            "inviter_name": " 招待者 ",
            "uses": "3",
            "max_uses": None,
            "max_age": 0,
            "temporary": True,
            "channel_id": 12,
            "created_at": "2026-12-01T00:00:00+00:00",
        }
    )
    assert payload is not None
    assert payload["code"] == "abc"
    assert payload["inviter_id"] == 555
    assert payload["inviter_name"] == "招待者"
    assert payload["uses"] == 3
    assert payload["temporary"] == 1
    assert invites_service.normalize_invite({"code": "   "}) is None
    assert invites_service.normalize_invite("not a mapping") is None  # type: ignore[arg-type]

    assert invites_service.resolution_label("invite") == "招待コード"
    assert invites_service.resolution_label("vanity") == "バニティ URL"
    assert invites_service.resolution_label("unknown") == "特定できません"
    assert invites_service.state_label("fake") == "Fake（短期離脱）"
    assert "レート制限" in invites_service.detail_label("rate_limited")
    assert invites_service.detail_label("no_delta")


def test_detect_used_invite_never_guesses() -> None:
    cached = [
        invites_service.CachedInvite(guild_id=GUILD, code="aaa", inviter_id=INVITER, inviter_name="A", uses=2),
        invites_service.CachedInvite(guild_id=GUILD, code="bbb", inviter_id=INVITER2, inviter_name="B", uses=1),
        invites_service.CachedInvite(guild_id=GUILD, code="vanity1", inviter_id=None, uses=4),
        invites_service.CachedInvite(
            guild_id=GUILD, code="temp", inviter_id=INVITER, inviter_name="A", uses=0, temporary=True
        ),
    ]
    # キャッシュが無い → cache_miss（推測しない）
    result = invites_service.detect_used_invite([], [{"code": "aaa", "uses": 10, "inviter_id": INVITER}])
    assert result.resolution == "unknown" and result.detail == "cache_miss"
    assert result.invite_code is None and result.inviter_id is None

    def _fresh(*, aaa: int = 2, bbb: int = 1, vanity: int = 4, temp: int = 0) -> list[dict]:
        # 既定はキャッシュと同じ使用数（差分なし）。
        return [
            {"code": "aaa", "uses": aaa, "inviter_id": INVITER, "inviter_name": "A"},
            {"code": "bbb", "uses": bbb, "inviter_id": INVITER2, "inviter_name": "B"},
            {"code": "vanity1", "uses": vanity},
            {"code": "temp", "uses": temp, "temporary": True},
        ]

    # 1 件だけ使用数が増えた → その招待に帰属
    result = invites_service.detect_used_invite(cached, _fresh(aaa=3))
    assert result.resolution == "invite"
    assert result.invite_code == "aaa"
    assert result.inviter_id == INVITER
    assert result.inviter_name == "A"

    # バニティ URL の使用数が増えた → 招待者なしの vanity
    result = invites_service.detect_used_invite(cached, _fresh(vanity=5), vanity_code="vanity1")
    assert result.resolution == "vanity"
    assert result.invite_code == "vanity1"
    assert result.inviter_id is None

    # 複数の招待で増えた → ambiguous（どちらにも帰属しない）
    result = invites_service.detect_used_invite(cached, _fresh(aaa=3, bbb=2))
    assert result.resolution == "unknown" and result.detail == "ambiguous"
    assert result.invite_code is None

    # どれも増えていない → no_delta
    result = invites_service.detect_used_invite(cached, _fresh())
    assert result.resolution == "unknown" and result.detail == "no_delta"

    # 一時招待が消えていて使用数も増えていない → invite_gone
    vanished = [item for item in _fresh() if item["code"] != "temp"]
    result = invites_service.detect_used_invite(cached, vanished)
    assert result.resolution == "unknown" and result.detail == "invite_gone"

    # 招待コードは分かっても招待者が分からない → inviter_unknown（コードだけ残す）
    no_inviter = _fresh(aaa=3)
    del no_inviter[0]["inviter_id"]
    result = invites_service.detect_used_invite(cached, no_inviter)
    assert result.resolution == "unknown" and result.detail == "inviter_unknown"
    assert result.invite_code == "aaa"
    assert result.inviter_id is None

    # キャッシュに無い新しい招待は候補にしない（使用数が増えていても推測しない）
    new_invite = [*_fresh(aaa=3)[:1], {"code": "new1", "uses": 99, "inviter_id": INVITER2}]
    result = invites_service.detect_used_invite(cached, new_invite)
    assert result.resolution == "invite" and result.invite_code == "aaa"


def test_is_new_account_threshold() -> None:
    now = datetime(2026, 12, 25, tzinfo=UTC)
    created = (now - timedelta(days=3)).isoformat()
    assert invites_service.is_new_account(created, new_account_days=7, now=now) is True
    assert invites_service.is_new_account(created, new_account_days=3, now=now) is False
    assert invites_service.is_new_account(created, new_account_days=0, now=now) is False
    assert invites_service.is_new_account("not-a-date", new_account_days=7, now=now) is False
    assert invites_service.is_new_account(None, new_account_days=7, now=now) is False


# --------------------------------------------------------------------------- #
# 設定
# --------------------------------------------------------------------------- #
async def test_config_defaults_and_revision_conflict(db) -> None:
    config = await invites_service.get_config(db, GUILD)
    assert config.enabled is False
    assert config.log_channel_id is None
    assert config.fake_days == 1
    assert config.new_account_days == 7
    assert config.revision == 0
    # 読み取りだけでは行を作らない。
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM invite_tracker_settings WHERE guild_id = ?", (GUILD,))
    assert (await cursor.fetchone())["n"] == 0
    await cursor.close()

    saved, changes = await invites_service.save_config(
        db, GUILD, enabled=True, fake_days=3, new_account_days=14, updated_by=7, expected_revision=0
    )
    assert saved.enabled is True and saved.revision == 1
    assert changes["enabled"] == {"old": False, "new": True}
    assert changes["fake_days"] == {"old": 1, "new": 3}
    assert changes["new_account_days"] == {"old": 7, "new": 14}

    # 同じ内容では書き込まず revision も進めない。
    same, same_changes = await invites_service.save_config(
        db, GUILD, enabled=True, fake_days=3, new_account_days=14, expected_revision=1
    )
    assert same_changes == {}
    assert same.revision == 1

    # 古い revision は拒否する。
    with pytest.raises(RevisionConflict):
        await invites_service.save_config(db, GUILD, enabled=False, expected_revision=0)

    # 範囲外の値は保存しない。
    with pytest.raises(ValueError, match="Fake 判定日数"):
        await invites_service.save_config(db, GUILD, fake_days=99)
    with pytest.raises(ValueError, match="新規アカウント"):
        await invites_service.save_config(db, GUILD, new_account_days=120)
    with pytest.raises(ValueError, match="ON/OFF"):
        await invites_service.save_config(db, GUILD, enabled="yes")  # type: ignore[arg-type]

    enabled = await invites_service.enabled_configs(db)
    assert [item.guild_id for item in enabled] == [GUILD]


async def test_save_config_log_channel_set_and_clear(db) -> None:
    saved, changes = await invites_service.save_config(db, GUILD, log_channel_id=LOG_CHANNEL)
    assert saved.log_channel_id == LOG_CHANNEL
    assert changes["log_channel_id"] == {"old": None, "new": LOG_CHANNEL}
    # 指定しなければ（未変更の項目だけなら）書き込まない。
    same, no_changes = await invites_service.save_config(db, GUILD)
    assert same.log_channel_id == LOG_CHANNEL and no_changes == {}
    # None で解除できる。
    cleared, cleared_changes = await invites_service.save_config(db, GUILD, log_channel_id=None)
    assert cleared.log_channel_id is None
    assert cleared_changes["log_channel_id"] == {"old": LOG_CHANNEL, "new": None}
    with pytest.raises(ValueError, match="ログチャンネル"):
        await invites_service.save_config(db, GUILD, log_channel_id="abc")


# --------------------------------------------------------------------------- #
# 招待キャッシュ
# --------------------------------------------------------------------------- #
async def test_cache_replace_upsert_and_delete(db) -> None:
    count = await invites_service.replace_cache(
        db,
        GUILD,
        [
            {"code": "aaa", "inviter_id": INVITER, "inviter_name": "A", "uses": 2},
            {"code": "bbb", "inviter_id": INVITER2, "inviter_name": "B", "uses": 1, "temporary": True},
        ],
    )
    assert count == 2
    cached = {item.code: item for item in await invites_service.list_cache(db, GUILD)}
    assert cached["aaa"].uses == 2 and cached["aaa"].inviter_id == INVITER
    assert cached["bbb"].temporary is True

    # 作成イベントの追加・更新。
    assert await invites_service.upsert_cached_invite(
        db, GUILD, {"code": "ccc", "inviter_id": INVITER, "inviter_name": "A", "uses": 0}
    )
    assert await invites_service.upsert_cached_invite(
        db, GUILD, {"code": "aaa", "inviter_id": INVITER, "inviter_name": "A", "uses": 5}
    )
    cached = {item.code: item for item in await invites_service.list_cache(db, GUILD)}
    assert set(cached) == {"aaa", "bbb", "ccc"}
    assert cached["aaa"].uses == 5
    assert await invites_service.upsert_cached_invite(db, GUILD, {"code": ""}) is False

    # 削除イベント。
    assert await invites_service.delete_cached_invite(db, GUILD, "bbb") is True
    assert await invites_service.delete_cached_invite(db, GUILD, "bbb") is False
    assert {item.code for item in await invites_service.list_cache(db, GUILD)} == {"aaa", "ccc"}

    # 置き換えで一覧に無い招待は消える。
    await invites_service.replace_cache(db, GUILD, [{"code": "aaa", "uses": 5, "inviter_id": INVITER}])
    assert {item.code for item in await invites_service.list_cache(db, GUILD)} == {"aaa"}


# --------------------------------------------------------------------------- #
# 参加・退出の記録
# --------------------------------------------------------------------------- #
async def test_record_join_disabled_does_nothing(db) -> None:
    use = await invites_service.record_join(
        db, GUILD, user_id=200, fresh_invites=[{"code": "aaa", "uses": 1, "inviter_id": INVITER}]
    )
    assert use is None
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM invite_uses")
    assert (await cursor.fetchone())["n"] == 0
    await cursor.close()
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM invite_cache")
    assert (await cursor.fetchone())["n"] == 0
    await cursor.close()


async def test_record_join_cache_miss_then_attribute(db) -> None:
    await _enable(db)
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    # 1 人目: キャッシュが空 → unknown（cache_miss）。このときキャッシュが作られる。
    first = await invites_service.record_join(
        db,
        GUILD,
        user_id=201,
        user_name="一人目",
        account_created_at=(now - timedelta(days=100)).isoformat(),
        fresh_invites=[{"code": "aaa", "uses": 1, "inviter_id": INVITER, "inviter_name": "A"}],
        now=now,
    )
    assert first is not None
    assert first.resolution == "unknown" and first.resolution_detail == "cache_miss"
    assert first.state == "regular" and first.new_account is False
    assert {item.code for item in await invites_service.list_cache(db, GUILD)} == {"aaa"}

    # 2 人目: aaa の uses が 1 → 2 に増えた → 招待コードと招待者を特定。
    second = await invites_service.record_join(
        db,
        GUILD,
        user_id=202,
        user_name="二人目",
        account_created_at=(now - timedelta(days=2)).isoformat(),
        fresh_invites=[{"code": "aaa", "uses": 2, "inviter_id": INVITER, "inviter_name": "A"}],
        now=now + timedelta(minutes=1),
    )
    assert second is not None
    assert second.resolution == "invite"
    assert second.invite_code == "aaa"
    assert second.inviter_id == INVITER
    assert second.inviter_name == "A"
    assert second.new_account is True
    # キャッシュは最新の uses に更新されている。
    cached = await invites_service.list_cache(db, GUILD)
    assert cached[0].uses == 2

    # find_latest_use / recent_uses / summary / leaderboard。
    latest = await invites_service.find_latest_use(db, GUILD, 202)
    assert latest is not None and latest.user_id == 202
    recent = await invites_service.recent_uses(db, GUILD, limit=10)
    assert [item.user_id for item in recent] == [202, 201]
    summary = await invites_service.summary(db, GUILD)
    assert summary.tracked == 2
    assert summary.attributed == 1
    assert summary.unknown == 1
    assert summary.regular == 2
    assert summary.new_accounts == 1
    board = await invites_service.leaderboard(db, GUILD)
    assert len(board) == 1
    assert board[0].inviter_id == INVITER
    assert board[0].total == 1 and board[0].regular == 1
    assert await invites_service.count_inviters(db, GUILD) == 1


async def test_record_join_unfetchable_records_unknown_without_touching_cache(db) -> None:
    await _enable(db)
    await invites_service.replace_cache(
        db, GUILD, [{"code": "aaa", "uses": 1, "inviter_id": INVITER, "inviter_name": "A"}]
    )
    for index, detail in enumerate(("no_manage_guild", "rate_limited", "fetch_failed")):
        use = await invites_service.record_join(db, GUILD, user_id=301 + index, fresh_invites=None, fetch_detail=detail)
        assert use is not None
        assert use.resolution == "unknown"
        assert use.resolution_detail == detail
        assert use.invite_code is None and use.inviter_id is None
    # 取得できなかった参加ではキャッシュを消さない（次の参加で差分を取れる）。
    cached = await invites_service.list_cache(db, GUILD)
    assert len(cached) == 1 and cached[0].uses == 1
    assert (await invites_service.get_config(db, GUILD)).baseline_untrusted is True

    # 取得できなかった間に増えた使用数は、次の成功した参加にも帰属させない（基準を作り直す）。
    rebuilt = await invites_service.record_join(
        db,
        GUILD,
        user_id=310,
        fresh_invites=[{"code": "aaa", "uses": 5, "inviter_id": INVITER, "inviter_name": "A"}],
    )
    assert rebuilt is not None
    assert rebuilt.resolution == "unknown" and rebuilt.resolution_detail == "baseline_reset"
    assert rebuilt.invite_code is None and rebuilt.inviter_id is None
    # この時点で基準は作り直され、印が外れる（キャッシュは最新の uses=5）。
    saved_config = await invites_service.get_config(db, GUILD)
    assert saved_config.baseline_untrusted is False
    cached = await invites_service.list_cache(db, GUILD)
    assert cached[0].uses == 5

    # 次の参加から差分で帰属できる。
    attributed = await invites_service.record_join(
        db,
        GUILD,
        user_id=311,
        fresh_invites=[{"code": "aaa", "uses": 6, "inviter_id": INVITER, "inviter_name": "A"}],
    )
    assert attributed is not None
    assert attributed.resolution == "invite" and attributed.inviter_id == INVITER


async def test_record_join_is_idempotent_while_member_is_active(db) -> None:
    await _enable(db)
    await invites_service.replace_cache(
        db, GUILD, [{"code": "aaa", "uses": 0, "inviter_id": INVITER, "inviter_name": "A"}]
    )
    first = await invites_service.record_join(
        db, GUILD, user_id=320, fresh_invites=[{"code": "aaa", "uses": 1, "inviter_id": INVITER}]
    )
    assert first is not None and first.resolution == "invite"
    # 在籍中の同じメンバーの参加イベントが重複しても、新しい行を作らない。
    duplicate = await invites_service.record_join(
        db, GUILD, user_id=320, fresh_invites=[{"code": "aaa", "uses": 2, "inviter_id": INVITER}]
    )
    assert duplicate is None
    summary = await invites_service.summary(db, GUILD)
    assert summary.tracked == 1 and summary.regular == 1
    # 退出したあとの再参加は新しい行として記録できる（履歴は残る）。
    await invites_service.record_leave(db, GUILD, 320)
    rejoined = await invites_service.record_join(
        db, GUILD, user_id=320, fresh_invites=[{"code": "aaa", "uses": 3, "inviter_id": INVITER}]
    )
    assert rejoined is not None and rejoined.state == "regular"
    summary = await invites_service.summary(db, GUILD)
    assert summary.tracked == 2 and summary.regular == 1 and summary.fake + summary.left == 1


async def test_replace_cache_never_lowers_uses(db) -> None:
    await invites_service.replace_cache(
        db, GUILD, [{"code": "aaa", "uses": 5, "inviter_id": INVITER, "inviter_name": "A"}]
    )
    # 並行して届いた古い一覧（uses が小さい）でキャッシュを戻さない。
    await invites_service.replace_cache(
        db, GUILD, [{"code": "aaa", "uses": 2, "inviter_id": INVITER, "inviter_name": "A"}]
    )
    cached = await invites_service.list_cache(db, GUILD)
    assert cached[0].uses == 5
    assert cached[0].inviter_id == INVITER
    # 古い一覧のあとに届いた次の参加も、幻の差分 +1 で誤って帰属されない。
    detection = invites_service.detect_used_invite(cached, [{"code": "aaa", "uses": 5, "inviter_id": INVITER}])
    assert detection.resolution == "unknown" and detection.detail == "no_delta"
    # 招待者情報が欠けた新しい一覧でも、前の招待者を残す。
    await invites_service.replace_cache(db, GUILD, [{"code": "aaa", "uses": 5}])
    cached = await invites_service.list_cache(db, GUILD)
    assert cached[0].inviter_id == INVITER and cached[0].inviter_name == "A"


async def test_record_leave_marks_fake_or_left(db) -> None:
    await _enable(db, fake_days=2)
    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    await invites_service.replace_cache(db, GUILD, [{"code": "aaa", "uses": 0, "inviter_id": INVITER}])
    join1 = await invites_service.record_join(
        db, GUILD, user_id=401, fresh_invites=[{"code": "aaa", "uses": 0, "inviter_id": INVITER}], now=t0
    )
    assert join1 is not None and join1.state == "regular"
    # 1 日後の退出 → Fake（2 日未満）。
    left1 = await invites_service.record_leave(db, GUILD, 401, now=t0 + timedelta(days=1))
    assert left1 is not None and left1.state == "fake"
    assert left1.left_at is not None

    # すでに退出済みなら二重に更新しない。
    assert await invites_service.record_leave(db, GUILD, 401, now=t0 + timedelta(days=2)) is None

    # 3 日後の退出 → left。
    await invites_service.record_join(
        db, GUILD, user_id=402, fresh_invites=[{"code": "aaa", "uses": 0, "inviter_id": INVITER}], now=t0
    )
    left2 = await invites_service.record_leave(db, GUILD, 402, now=t0 + timedelta(days=3))
    assert left2 is not None and left2.state == "left"

    # 記録が無いメンバーの退出は None。
    assert await invites_service.record_leave(db, GUILD, 999, now=t0) is None

    summary = await invites_service.summary(db, GUILD)
    assert summary.fake == 1 and summary.left == 1 and summary.regular == 0

    # OFF にすると退出を記録しない（既存の記録も変えない）。
    await invites_service.save_config(db, GUILD, enabled=False)
    await invites_service.record_join(
        db, GUILD, user_id=403, fresh_invites=[{"code": "aaa", "uses": 0, "inviter_id": INVITER}], now=t0
    )
    assert await invites_service.record_leave(db, GUILD, 403, now=t0 + timedelta(hours=1)) is None


async def test_leaderboard_orders_by_regular_and_reset_history(db) -> None:
    await _enable(db)
    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    await invites_service.replace_cache(
        db,
        GUILD,
        [
            {"code": "a1", "uses": 0, "inviter_id": INVITER, "inviter_name": "A"},
            {"code": "b1", "uses": 0, "inviter_id": INVITER2, "inviter_name": "B"},
        ],
    )
    # A: 2 人（うち 1 人は Fake で退出）、B: 1 人（在籍）。
    for user_id, code, inviter_id, name in (
        (501, "a1", INVITER, "A"),
        (502, "a1", INVITER, "A"),
        (503, "b1", INVITER2, "B"),
    ):
        uses = 1 if user_id == 501 else (2 if user_id == 502 else 1)
        await invites_service.record_join(
            db,
            GUILD,
            user_id=user_id,
            fresh_invites=[
                {"code": code, "uses": uses, "inviter_id": inviter_id, "inviter_name": name},
                *(
                    [{"code": "b1", "uses": 0, "inviter_id": INVITER2, "inviter_name": "B"}]
                    if code == "a1"
                    else [
                        {"code": "a1", "uses": 2 if user_id == 503 else 0, "inviter_id": INVITER, "inviter_name": "A"}
                    ]
                ),
            ],
            now=t0 + timedelta(minutes=user_id),
        )
    await invites_service.record_leave(db, GUILD, 501, now=t0 + timedelta(hours=1))
    board = await invites_service.leaderboard(db, GUILD)
    # 在籍（有効）はどちらも 1。合計が多い A が先になる。
    assert [row.inviter_id for row in board] == [INVITER, INVITER2]
    assert board[0].total == 2 and board[0].fake == 1 and board[0].regular == 1
    assert board[1].regular == 1 and board[1].total == 1

    # reset は履歴だけ消し、キャッシュと設定は残す。古い revision は拒否。
    config = await invites_service.get_config(db, GUILD)
    with pytest.raises(RevisionConflict):
        await invites_service.reset_history(db, GUILD, expected_revision=config.revision + 1)
    deleted = await invites_service.reset_history(db, GUILD, expected_revision=config.revision)
    assert deleted == 3
    assert await invites_service.recent_uses(db, GUILD) == []
    assert len(await invites_service.list_cache(db, GUILD)) == 2
    assert (await invites_service.get_config(db, GUILD)).enabled is True


# --------------------------------------------------------------------------- #
# Cog: イベントとログ通知
# --------------------------------------------------------------------------- #
def test_invites_commands_are_hybrid_group_with_expected_subcommands(bot) -> None:
    group = bot.get_command("invites")
    assert isinstance(group, commands.HybridGroup)
    assert group.invoke_without_command is True
    names = {command.name for command in group.commands}
    assert {"status", "toggle", "settings", "who", "leaderboard", "reset"} <= names
    tree_group = bot.tree.get_command("invites")
    assert tree_group is not None
    assert {"status", "toggle", "settings", "who", "leaderboard", "reset"} <= {
        command.name for command in tree_group.commands
    }
    for command in [group, *group.commands]:
        assert command.description
        assert any("\u3040" <= char <= "\u9fff" for char in command.description)


async def test_cog_load_registers_persistent_reset_view(db) -> None:
    guild = FakeGuild()
    cog, fake_bot = _cog(db, guild)
    await cog.cog_load()
    assert len(fake_bot.added_views) == 1
    view = fake_bot.added_views[0]
    assert view.timeout is None
    assert {child.custom_id for child in view.children} == {"invites:reset:confirm", "invites:reset:cancel"}


async def test_cog_does_nothing_when_off(db) -> None:
    channel = _PrivateChannel(LOG_CHANNEL)
    guild = FakeGuild([channel])
    guild.invites_result = [_invite("aaa", uses=5)]
    cog, _ = _cog(db, guild)
    member = _member(guild, 200)

    await cog.on_member_join(member)  # type: ignore[arg-type]
    await cog.on_member_remove(member)  # type: ignore[arg-type]
    await cog.on_ready()
    await cog.on_invite_create(_invite("aaa", uses=5))  # type: ignore[arg-type]
    await cog.on_invite_delete(_invite("aaa"))  # type: ignore[arg-type]

    assert guild.invites.await_count == 0
    assert channel.sent == []
    assert await invites_service.recent_uses(db, GUILD) == []
    assert await invites_service.list_cache(db, GUILD) == []


async def test_cog_join_attributes_and_notifies_private_log_channel(db) -> None:
    channel = _PrivateChannel(LOG_CHANNEL)
    guild = FakeGuild([channel])
    await _enable(db, log_channel_id=LOG_CHANNEL)
    await invites_service.replace_cache(
        db, GUILD, [{"code": "aaa", "uses": 1, "inviter_id": INVITER, "inviter_name": "招待者A"}]
    )
    cog, _ = _cog(db, guild)
    guild.invites_result = [_invite("aaa", uses=2, inviter_id=INVITER, inviter_name="招待者A")]
    member = _member(guild, 210, name="新入り")

    await cog.on_member_join(member)  # type: ignore[arg-type]

    use = await invites_service.find_latest_use(db, GUILD, 210)
    assert use is not None and use.resolution == "invite" and use.inviter_id == INVITER
    assert len(channel.sent) == 1
    (args, kwargs) = channel.sent[0]
    embed = kwargs["embed"]
    text = _text(embed)
    assert "メンバー参加" in text
    assert "招待者A" in text
    allowed = kwargs["allowed_mentions"]
    assert not (allowed.everyone or allowed.users or allowed.roles or allowed.replied_user)
    assert args == ()

    # 退出（1 日未満）→ Fake として記録され、ログにも出る。
    await cog.on_member_remove(member)  # type: ignore[arg-type]
    updated = await invites_service.find_latest_use(db, GUILD, 210)
    assert updated is not None and updated.state == "fake"
    assert len(channel.sent) == 2
    leave_embed = channel.sent[1][1]["embed"]
    assert "メンバー退出" in _text(leave_embed)
    assert "Fake" in _text(leave_embed)

    # Bot は記録しない。
    bot_member = _member(guild, 211, bot=True)
    await cog.on_member_join(bot_member)  # type: ignore[arg-type]
    await cog.on_member_remove(bot_member)  # type: ignore[arg-type]
    assert await invites_service.find_latest_use(db, GUILD, 211) is None
    assert len(channel.sent) == 2


async def test_cog_join_records_unknown_without_permission_or_rate_limited(db) -> None:
    channel = _PrivateChannel(LOG_CHANNEL)
    await _enable(db, log_channel_id=LOG_CHANNEL)

    # 権限不足（manage_guild なし）→ guild.invites() を呼ばず unknown。
    guild_no_perm = FakeGuild([channel], manage_guild=False)
    cog, _ = _cog(db, guild_no_perm)
    await cog.on_member_join(_member(guild_no_perm, 220))  # type: ignore[arg-type]
    assert guild_no_perm.invites.await_count == 0
    use = await invites_service.find_latest_use(db, GUILD, 220)
    assert use is not None and use.resolution == "unknown" and use.resolution_detail == "no_manage_guild"

    # 429 → rate_limited。キャッシュは消さない。
    guild = FakeGuild([channel])
    await invites_service.replace_cache(db, GUILD, [{"code": "aaa", "uses": 1, "inviter_id": INVITER}])
    guild.invites_error = discord.HTTPException(SimpleNamespace(status=429, reason="Too Many Requests"), "rate")
    cog, _ = _cog(db, guild)
    await cog.on_member_join(_member(guild, 221))  # type: ignore[arg-type]
    use = await invites_service.find_latest_use(db, GUILD, 221)
    assert use is not None and use.resolution_detail == "rate_limited"
    assert len(await invites_service.list_cache(db, GUILD)) == 1

    # Forbidden → no_manage_guild。
    guild.invites_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    await cog.on_member_join(_member(guild, 222))  # type: ignore[arg-type]
    use = await invites_service.find_latest_use(db, GUILD, 222)
    assert use is not None and use.resolution_detail == "no_manage_guild"

    # その他の HTTP エラー → fetch_failed。
    guild.invites_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    await cog.on_member_join(_member(guild, 223))  # type: ignore[arg-type]
    use = await invites_service.find_latest_use(db, GUILD, 223)
    assert use is not None and use.resolution_detail == "fetch_failed"


async def test_cog_log_notification_requires_private_channel(db) -> None:
    public = _PrivateChannel(PUBLIC_CHANNEL, public=True)
    guild = FakeGuild([public])
    await _enable(db, log_channel_id=PUBLIC_CHANNEL)
    await invites_service.replace_cache(db, GUILD, [{"code": "aaa", "uses": 0, "inviter_id": INVITER}])
    cog, _ = _cog(db, guild)
    guild.invites_result = [_invite("aaa", uses=1, inviter_id=INVITER)]
    await cog.on_member_join(_member(guild, 230))  # type: ignore[arg-type]
    # 記録は残るが、公開チャンネルには送らない。
    assert await invites_service.find_latest_use(db, GUILD, 230) is not None
    assert public.sent == []

    # チャンネルが消えている・送信エラーでも記録や他の処理を落とさない。
    await _enable(db, log_channel_id=99999)
    await cog.on_member_join(_member(guild, 231))  # type: ignore[arg-type]
    assert await invites_service.find_latest_use(db, GUILD, 231) is not None

    private = _PrivateChannel(LOG_CHANNEL)
    await _enable(db, log_channel_id=LOG_CHANNEL)
    guild.channels.append(private)
    private.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="err"), "boom")
    await cog.on_member_join(_member(guild, 232))  # type: ignore[arg-type]
    assert await invites_service.find_latest_use(db, GUILD, 232) is not None


async def test_cog_invite_create_delete_events_only_when_enabled(db) -> None:
    guild = FakeGuild()
    cog, _ = _cog(db, guild)
    invite = _invite("new1", uses=0, inviter_id=INVITER)
    # OFF の間はキャッシュしない。
    await cog.on_invite_create(invite)  # type: ignore[arg-type]
    assert await invites_service.list_cache(db, GUILD) == []

    await _enable(db)
    await cog.on_invite_create(invite)  # type: ignore[arg-type]
    cached = await invites_service.list_cache(db, GUILD)
    assert [item.code for item in cached] == ["new1"]
    assert cached[0].inviter_id == INVITER and cached[0].uses == 0

    await cog.on_invite_delete(invite)  # type: ignore[arg-type]
    assert await invites_service.list_cache(db, GUILD) == []

    # guild の無い招待（不明）は何もしない。
    await cog.on_invite_create(SimpleNamespace(code="x", guild=None, guild_id=None))  # type: ignore[arg-type]
    await cog.on_invite_delete(SimpleNamespace(code="x", guild=None, guild_id=None))  # type: ignore[arg-type]


async def test_cog_on_ready_and_guild_join_refresh_only_enabled(db) -> None:
    enabled_guild = FakeGuild(guild_id=GUILD)
    disabled_guild = FakeGuild(guild_id=OTHER_GUILD)
    enabled_guild.invites_result = [_invite("aaa", uses=3, inviter_id=INVITER)]
    disabled_guild.invites_result = [_invite("bbb", uses=1, inviter_id=INVITER2)]
    await _enable(db, GUILD)
    cog, _ = _cog(db, enabled_guild)
    cog.bot.guilds = [enabled_guild, disabled_guild]  # type: ignore[attr-defined]

    await cog.on_ready()
    assert enabled_guild.invites.await_count == 1
    assert disabled_guild.invites.await_count == 0
    cached = await invites_service.list_cache(db, GUILD)
    assert [item.code for item in cached] == ["aaa"] and cached[0].uses == 3

    # サーバー参加時も OFF なら触らない。ON なら用意する。
    await cog.on_guild_join(disabled_guild)  # type: ignore[arg-type]
    assert disabled_guild.invites.await_count == 0
    await _enable(db, OTHER_GUILD)
    await cog.on_guild_join(disabled_guild)  # type: ignore[arg-type]
    assert disabled_guild.invites.await_count == 1
    assert [item.code for item in await invites_service.list_cache(db, OTHER_GUILD)] == ["bbb"]


async def test_cog_on_guild_join_sends_setup_guidance_even_when_tracker_off(db) -> None:
    channel = _PrivateChannel(channel_id=9300)
    guild = FakeGuild(channels=[channel], guild_id=OTHER_GUILD)
    guild.system_channel = channel  # type: ignore[attr-defined]
    guild.text_channels = [channel]  # type: ignore[attr-defined]
    cog, _ = _cog(db, guild)

    await cog.on_guild_join(guild)  # type: ignore[arg-type]

    assert guild.invites.await_count == 0  # トラッカー OFF の更新はしない
    assert len(channel.sent) == 1
    embed = channel.sent[0][1]["embed"]
    text = _text(embed)
    assert "/setup" in text
    assert "7ページ" in text
    assert "お試し監視" in text


async def test_cog_on_guild_join_guidance_falls_back_to_writable_channel(db) -> None:
    system_channel = _PrivateChannel(channel_id=9301)
    fallback = _PrivateChannel(channel_id=9302)
    guild = FakeGuild(channels=[system_channel, fallback], guild_id=OTHER_GUILD)
    guild.system_channel = system_channel  # type: ignore[attr-defined]
    guild.text_channels = [system_channel, fallback]  # type: ignore[attr-defined]

    system_channel.permissions_for = lambda _member: SimpleNamespace(  # type: ignore[method-assign]
        view_channel=True, send_messages=False, embed_links=False
    )
    fallback.permissions_for = lambda _member: SimpleNamespace(  # type: ignore[method-assign]
        view_channel=True, send_messages=True, embed_links=True
    )
    cog, _ = _cog(db, guild)

    await cog.on_guild_join(guild)  # type: ignore[arg-type]

    assert system_channel.sent == []
    assert len(fallback.sent) == 1


async def test_cog_on_guild_join_guidance_skips_when_bot_cannot_view(db) -> None:
    channel = _PrivateChannel(channel_id=9303)
    guild = FakeGuild(channels=[channel], guild_id=OTHER_GUILD)
    guild.system_channel = channel  # type: ignore[attr-defined]
    guild.text_channels = [channel]  # type: ignore[attr-defined]
    channel.permissions_for = lambda _member: SimpleNamespace(  # type: ignore[method-assign]
        view_channel=False, send_messages=True, embed_links=True
    )
    cog, _ = _cog(db, guild)

    await cog.on_guild_join(guild)  # type: ignore[arg-type]

    assert channel.sent == []


async def test_cog_refresh_cache_reports_failure_reasons(db) -> None:
    guild = FakeGuild(manage_guild=False)
    cog, _ = _cog(db, guild)
    ok, problem = await cog.refresh_cache(guild)
    assert ok is False and "サーバー管理" in str(problem)

    guild = FakeGuild()
    guild.invites_error = discord.HTTPException(SimpleNamespace(status=429, reason="rate"), "rate")
    cog, _ = _cog(db, guild)
    ok, problem = await cog.refresh_cache(guild)
    assert ok is False and "レート制限" in str(problem)

    guild.invites_error = discord.HTTPException(SimpleNamespace(status=500, reason="err"), "err")
    ok, problem = await cog.refresh_cache(guild)
    assert ok is False and "取得できませんでした" in str(problem)

    guild.invites_error = None
    guild.invites_result = [_invite("aaa", uses=1, inviter_id=INVITER)]
    ok, problem = await cog.refresh_cache(guild)
    assert ok is True and problem is None
    assert [item.code for item in await invites_service.list_cache(db, GUILD)] == ["aaa"]


# --------------------------------------------------------------------------- #
# Cog: コマンド
# --------------------------------------------------------------------------- #
async def test_invites_status_toggle_settings_commands(db) -> None:
    private = _PrivateChannel(LOG_CHANNEL)
    guild = FakeGuild([private])
    guild.invites_result = [_invite("aaa", uses=2, inviter_id=INVITER)]
    cog, _ = _cog(db, guild)
    await _enable_audit(db)
    ctx = _Ctx(guild)

    await cog.status_command.callback(cog, ctx)
    text = _text(ctx.sent[-1])
    assert "招待トラッカー" in text
    assert "OFF" in text
    assert "記録した参加: 0 件" in text

    # toggle（省略で反転）→ ON。有効化時にキャッシュを用意する。
    await cog.toggle_command.callback(cog, ctx, None)
    assert (await invites_service.get_config(db, GUILD)).enabled is True
    assert "ON にしました" in _text(ctx.sent[-1])
    assert guild.invites.await_count == 1
    assert [item.code for item in await invites_service.list_cache(db, GUILD)] == ["aaa"]

    # 同じ状態を明示すると「変更はありません」。
    await cog.toggle_command.callback(cog, ctx, "on")
    assert "変更はありません" in _text(ctx.sent[-1])

    # 不正な state。
    await cog.toggle_command.callback(cog, ctx, "weird")
    assert "切り替えできません" in _text(ctx.sent[-1])

    # settings（引数なし）は現在の設定を表示。
    await cog.settings_command.callback(cog, ctx, None, False, None, None)
    assert "Fake 判定: 1 日以内の退出" in _text(ctx.sent[-1])

    # settings でログチャンネル・Fake 判定日数・新規アカウント日数を変更。
    await cog.settings_command.callback(cog, ctx, private, False, 3, 14)
    saved = await invites_service.get_config(db, GUILD)
    assert saved.log_channel_id == LOG_CHANNEL
    assert saved.fake_days == 3 and saved.new_account_days == 14
    assert "設定を保存しました" in _text(ctx.sent[-1])

    # 公開チャンネルは拒否。
    public = _PrivateChannel(PUBLIC_CHANNEL, public=True)
    guild.channels.append(public)
    await cog.settings_command.callback(cog, ctx, public, False, None, None)
    assert "公開チャンネル" in _text(ctx.sent[-1])
    assert (await invites_service.get_config(db, GUILD)).log_channel_id == LOG_CHANNEL

    # チャンネル指定と解除は同時にできない。
    await cog.settings_command.callback(cog, ctx, private, True, None, None)
    assert "同時にできません" in _text(ctx.sent[-1])

    # 範囲外の日数は拒否。
    await cog.settings_command.callback(cog, ctx, None, False, 31, None)
    assert "Fake 判定日数" in _text(ctx.sent[-1])
    await cog.settings_command.callback(cog, ctx, None, False, None, 91)
    assert "新規アカウント" in _text(ctx.sent[-1])

    # 同じ値なら変更なし。
    await cog.settings_command.callback(cog, ctx, None, False, 3, 14)
    assert "変更はありません" in _text(ctx.sent[-1])

    # 解除できる。
    await cog.settings_command.callback(cog, ctx, None, True, None, None)
    assert (await invites_service.get_config(db, GUILD)).log_channel_id is None

    events = await _audit_events(db)
    types = [event.event_type for event in events]
    assert types.count("invite_admin_action") >= 3
    assert "ON にした" in events[0].detail
    assert "設定を変更" in events[1].detail


async def test_invites_who_leaderboard_and_reset_commands(db) -> None:
    guild = FakeGuild()
    await _enable(db)
    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    await invites_service.replace_cache(
        db, GUILD, [{"code": "aaa", "uses": 0, "inviter_id": INVITER, "inviter_name": "招待者A"}]
    )
    await invites_service.record_join(
        db,
        GUILD,
        user_id=601,
        user_name="新入り",
        fresh_invites=[{"code": "aaa", "uses": 1, "inviter_id": INVITER, "inviter_name": "招待者A"}],
        now=t0,
    )
    cog, fake_bot = _cog(db, guild)
    await _enable_audit(db)
    ctx = _Ctx(guild)
    member = SimpleNamespace(id=601, __str__=lambda _self: "新入り")

    await cog.who_command.callback(cog, ctx, member)
    text = _text(ctx.sent[-1])
    assert "招待コード" in text
    assert "招待者A" in text
    assert "aaa" in text

    # 記録の無いメンバー。
    await cog.who_command.callback(cog, ctx, SimpleNamespace(id=999, __str__=lambda _self: "不明"))
    assert "見つかりません" in _text(ctx.sent[-1])

    # leaderboard。
    await cog.leaderboard_command.callback(cog, ctx)
    board_text = _text(ctx.sent[-1])
    assert "招待者ランキング" in board_text
    assert "招待者A" in board_text
    assert "在籍 1" in board_text

    # reset コマンドは確認ボタン付きの Embed を出し、view_state に pending を保存する。
    await cog.reset_command.callback(cog, ctx)
    assert _text(ctx.sent[-1]).startswith("⚠️ 招待履歴のリセット")
    assert isinstance(ctx.views[-1], discord.ui.View)
    state = await view_state.get(db, ctx._next_message_id)
    assert state is not None and state.kind == RESET_KIND
    assert state.payload.get("status") == view_state.STATUS_PENDING
    # 押すまでは削除しない。
    assert len(await invites_service.recent_uses(db, GUILD)) == 1
    assert fake_bot.added_views == []


async def test_invites_leaderboard_warns_when_off_and_empty(db) -> None:
    guild = FakeGuild()
    cog, _ = _cog(db, guild)
    ctx = _Ctx(guild)
    await cog.leaderboard_command.callback(cog, ctx)
    assert "OFF" in _text(ctx.sent[-1])

    await _enable(db)
    await cog.leaderboard_command.callback(cog, ctx)
    assert "まだ招待を特定できた参加者がいません" in _text(ctx.sent[-1])


async def test_cog_quick_departure_before_join_record_is_marked_fake(db) -> None:
    """参加の記録より先に退出イベントが届いても、在籍のまま残さず Fake にする。"""
    channel = _PrivateChannel(LOG_CHANNEL)
    guild = FakeGuild([channel])
    await _enable(db, log_channel_id=LOG_CHANNEL)
    await invites_service.replace_cache(
        db, GUILD, [{"code": "aaa", "uses": 0, "inviter_id": INVITER, "inviter_name": "招待者A"}]
    )
    cog, _ = _cog(db, guild)
    guild.invites_result = [_invite("aaa", uses=1, inviter_id=INVITER, inviter_name="招待者A")]
    member = _member(guild, 240, name="すぐ出る人")

    # 招待一覧の取得を待っている間に退出した（退出イベントが先に届いた）。
    await cog.on_member_remove(member)  # type: ignore[arg-type]
    assert (GUILD, 240) in cog._pending_leaves
    assert await invites_service.find_latest_use(db, GUILD, 240) is None

    await cog.on_member_join(member)  # type: ignore[arg-type]
    use = await invites_service.find_latest_use(db, GUILD, 240)
    assert use is not None
    assert use.resolution == "invite" and use.inviter_id == INVITER
    assert use.state == "fake" and use.left_at is not None
    # 覚えていた退出は消費され、退出の内容（Fake）を含む通知になる。
    assert (GUILD, 240) not in cog._pending_leaves
    assert len(channel.sent) == 1
    assert "Fake" in _text(channel.sent[0][1]["embed"])


async def test_cog_vanity_invite_is_fetched_and_labelled(db) -> None:
    """バニティ URL の使用数は別 API の招待から取り、増えていれば招待者なしの vanity にする。"""
    guild = FakeGuild(vanity="vanity1")
    await _enable(db)
    await invites_service.replace_cache(
        db,
        GUILD,
        [
            {"code": "aaa", "uses": 1, "inviter_id": INVITER, "inviter_name": "A"},
            {"code": "vanity1", "uses": 4},
        ],
    )
    guild.invites_result = [_invite("aaa", uses=1, inviter_id=INVITER, inviter_name="A")]
    guild.vanity_result = _invite("vanity1", uses=5, inviter_id=None)
    cog, _ = _cog(db, guild)
    await cog.on_member_join(_member(guild, 250))  # type: ignore[arg-type]
    use = await invites_service.find_latest_use(db, GUILD, 250)
    assert use is not None
    assert use.resolution == "vanity"
    assert use.invite_code == "vanity1" and use.inviter_id is None
    assert guild.vanity_invite.await_count == 1

    # バニティ招待を取得できないときは推測せず unknown（no_delta）にする。
    guild.vanity_error = discord.HTTPException(SimpleNamespace(status=500, reason="err"), "boom")
    guild.invites_result = [_invite("aaa", uses=1, inviter_id=INVITER, inviter_name="A")]
    await cog.on_member_join(_member(guild, 251))  # type: ignore[arg-type]
    use = await invites_service.find_latest_use(db, GUILD, 251)
    assert use is not None and use.resolution == "unknown" and use.resolution_detail == "no_delta"


async def test_cog_log_notification_aborts_when_fresh_channel_fetch_fails(db) -> None:
    """送信直前に取り直せない（権限・削除など）ときは、キャッシュが非公開に見えても送らない。"""
    channel = _PrivateChannel(LOG_CHANNEL)
    guild = FakeGuild([channel])
    await _enable(db, log_channel_id=LOG_CHANNEL)
    await invites_service.replace_cache(db, GUILD, [{"code": "aaa", "uses": 0, "inviter_id": INVITER}])
    guild.invites_result = [_invite("aaa", uses=1, inviter_id=INVITER)]
    guild.fetch_channel_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    cog, _ = _cog(db, guild)
    await cog.on_member_join(_member(guild, 260))  # type: ignore[arg-type]
    assert await invites_service.find_latest_use(db, GUILD, 260) is not None
    assert channel.sent == []


async def test_toggle_command_survives_refresh_cache_error(db) -> None:
    """有効化は保存できたが、キャッシュ準備で例外が起きても失敗の応答にせず警告を出す。"""
    guild = FakeGuild()
    cog, _ = _cog(db, guild)
    cog.refresh_cache = AsyncMock(side_effect=RuntimeError("db locked"))  # type: ignore[method-assign]
    ctx = _Ctx(guild)
    await cog.toggle_command.callback(cog, ctx, None)
    assert (await invites_service.get_config(db, GUILD)).enabled is True
    text = _text(ctx.sent[-1])
    assert "ON にしました" in text
    assert "招待キャッシュを用意できませんでした" in text
