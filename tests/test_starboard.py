"""スターボード（`starboard`）のサービスと Cog のテスト。

- 設定（既定 OFF・しきい値・絵文字・転載先の自動除外）と転載対象の明示許可制
- スターの記録（自己スター・Bot の除外、1 人 1 票）と取り消し
- 転載の確保 → 送信 → 記録（二重投稿の防止・落ちた送信の取り直し）
- 公開・非 NSFW の検証（許可時と実行直前の両方）
- メンション無効化の強制（AST）とスキーマ v18 への移行
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import discord
import pytest

from services import database as database_module
from services import starboard as starboard_service

ROOT = Path(__file__).resolve().parents[1]
GUILD = 100
CHANNEL = 10
OTHER_CHANNEL = 11
BOARD = 20
AUTHOR = 5
BOT_ID = 1


# --------------------------------------------------------------------------- #
# スキーマ v18 への移行
# --------------------------------------------------------------------------- #
async def test_migrate_from_v15_adds_starboard_tables_and_keeps_data(tmp_path):
    """v15 の DB を開いても既存のスティッキーを保ったまま、スターボードの表が増える。"""
    import aiosqlite

    path = tmp_path / "v15.db"
    conn = await aiosqlite.connect(path)
    try:
        for version, script in database_module.MIGRATIONS:
            if version > 15:
                break
            await conn.executescript(script)
        await conn.execute("INSERT INTO schema_version (version) VALUES (15)")
        await conn.execute("INSERT INTO sticky_config (guild_id, updated_at) VALUES (7, 'x')")
        await conn.commit()
    finally:
        await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        cursor = await database.conn.execute("SELECT COUNT(*) AS n FROM sticky_config")
        assert (await cursor.fetchone())["n"] == 1
        await cursor.close()
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"starboard_config", "starboard_channels", "starboard_stars", "starboard_entries"} <= tables
        # 新規ギルドは既定 OFF（行を作らない）。
        assert await starboard_service.has_config(database, 1) is False
        config = await starboard_service.get_config(database, 1)
        assert config.enabled is False
        assert config.emoji == starboard_service.DEFAULT_EMOJI
        assert config.threshold == starboard_service.DEFAULT_THRESHOLD
    finally:
        await database.close()


def test_starboard_migration_is_registered() -> None:
    # スターボードは v18 として登録されている（あとから別の移行が増えても壊れない）。
    migrations = dict(database_module.MIGRATIONS)
    assert migrations[18] is database_module.SCHEMA_V18
    assert "starboard_config" in database_module.SCHEMA_V18


# --------------------------------------------------------------------------- #
# 値の検証・純粋関数
# --------------------------------------------------------------------------- #
def test_threshold_is_bounded() -> None:
    assert starboard_service.validate_threshold("4") == 4
    assert starboard_service.validate_threshold(starboard_service.MIN_THRESHOLD) == 1
    assert starboard_service.validate_threshold(starboard_service.MAX_THRESHOLD) == 25
    with pytest.raises(ValueError):
        starboard_service.validate_threshold(0)
    with pytest.raises(ValueError):
        starboard_service.validate_threshold(starboard_service.MAX_THRESHOLD + 1)
    with pytest.raises(ValueError):
        starboard_service.validate_threshold(True)
    with pytest.raises(ValueError):
        starboard_service.validate_threshold(2.5)
    with pytest.raises(ValueError):
        starboard_service.validate_threshold(None)


def test_emoji_is_normalized_and_matched() -> None:
    assert starboard_service.normalize_emoji(" ⭐ ") == "⭐"
    assert starboard_service.normalize_emoji("<:star:123456789012345678>") == "star:123456789012345678"
    assert starboard_service.normalize_emoji("<a:blob:123456789012345678>") == "blob:123456789012345678"
    with pytest.raises(ValueError):
        starboard_service.normalize_emoji("")
    with pytest.raises(ValueError):
        starboard_service.normalize_emoji("a b")
    with pytest.raises(ValueError):
        starboard_service.normalize_emoji("あ" * (starboard_service.MAX_EMOJI_LENGTH + 1))
    # リアクションの絵文字は `str()` と同じ形（カスタムは `name:id`）で比較する。
    assert starboard_service.matches_emoji("⭐", "⭐")
    assert starboard_service.matches_emoji("star:123456789012345678", "<:star:123456789012345678>")
    assert not starboard_service.matches_emoji("⭐", "🔥")
    assert not starboard_service.matches_emoji("", "⭐")


def test_channel_problem_allows_only_public_non_nsfw_text() -> None:
    assert starboard_service.channel_problem(is_text=True, nsfw=False, everyone_can_view=True) is None
    assert starboard_service.is_safe_target(is_text=True, nsfw=False, everyone_can_view=True) is True
    for problem in (
        starboard_service.channel_problem(is_text=False, nsfw=False, everyone_can_view=True),
        starboard_service.channel_problem(is_text=True, nsfw=True, everyone_can_view=True),
        starboard_service.channel_problem(is_text=True, nsfw=False, everyone_can_view=False),
    ):
        assert problem is not None
        assert "転載" in problem or "NSFW" in problem
    assert starboard_service.is_safe_target(is_text=True, nsfw=False, everyone_can_view=False) is False


def test_qualifies_reactor_excludes_self_and_bots() -> None:
    assert starboard_service.qualifies_reactor(reactor_id=8, reactor_is_bot=False, author_id=AUTHOR, bot_id=BOT_ID)
    # 投稿者本人の自己スター・Bot・この Bot 自身は数えない。
    assert not starboard_service.qualifies_reactor(
        reactor_id=AUTHOR, reactor_is_bot=False, author_id=AUTHOR, bot_id=BOT_ID
    )
    assert not starboard_service.qualifies_reactor(reactor_id=9, reactor_is_bot=True, author_id=AUTHOR, bot_id=BOT_ID)
    assert not starboard_service.qualifies_reactor(
        reactor_id=BOT_ID, reactor_is_bot=False, author_id=AUTHOR, bot_id=BOT_ID
    )
    # 分からない相手は数えない（fail-closed）。
    assert not starboard_service.qualifies_reactor(
        reactor_id=None, reactor_is_bot=False, author_id=AUTHOR, bot_id=BOT_ID
    )
    assert not starboard_service.qualifies_reactor(reactor_id=8, reactor_is_bot=False, author_id=None, bot_id=BOT_ID)


def test_clip_content_and_image_urls() -> None:
    assert starboard_service.clip_content("  hello  ") == "hello"
    assert starboard_service.clip_content(None) == ""
    clipped = starboard_service.clip_content("あ" * (starboard_service.MAX_CONTENT_LENGTH + 10))
    assert len(clipped) == starboard_service.MAX_CONTENT_LENGTH
    assert clipped.endswith("…")
    urls = starboard_service.image_urls(
        [
            {"url": "https://cdn.example/a.png", "content_type": "image/png"},
            {"url": "https://cdn.example/b.txt", "content_type": "text/plain"},
            {"url": "https://cdn.example/c.jpg", "content_type": "image/jpeg"},
            {"url": "https://cdn.example/d.gif", "content_type": None},
            "not-a-dict",
        ]
    )
    assert urls == ["https://cdn.example/a.png", "https://cdn.example/c.jpg"]


def test_describe_change_is_japanese() -> None:
    assert "ON" in starboard_service.describe_change("enabled", {"old": False, "new": True})
    assert "未設定" in starboard_service.describe_change("board_channel_id", {"old": None, "new": 30})
    assert "しきい値" in starboard_service.describe_change("threshold", {"old": 3, "new": 5})
    assert "絵文字" in starboard_service.describe_change("emoji", {"old": "⭐", "new": "🔥"})


# --------------------------------------------------------------------------- #
# 設定
# --------------------------------------------------------------------------- #
async def test_config_is_off_by_default_and_not_written(db) -> None:
    config = await starboard_service.get_config(db, GUILD)
    assert config.enabled is False
    assert config.active is False
    assert config.emoji == starboard_service.DEFAULT_EMOJI
    assert config.threshold == starboard_service.DEFAULT_THRESHOLD
    assert await starboard_service.has_config(db, GUILD) is False


async def test_save_config_records_changes_and_updated_by(db) -> None:
    config, changes = await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=7)
    assert changes["board_channel_id"] == {"old": None, "new": BOARD}
    assert config.board_channel_id == BOARD
    assert config.updated_by == 7
    assert config.updated_at is not None
    # 変化のない保存では書き込まない（updated_by も動かさない）。
    same, changes = await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=8)
    assert changes == {}
    assert same.updated_by == 7
    assert (await starboard_service.get_config(db, GUILD)).board_channel_id == BOARD


async def test_save_config_rejects_unknown_and_invalid_fields(db) -> None:
    with pytest.raises(ValueError):
        await starboard_service.save_config(db, GUILD, unknown=1)
    with pytest.raises(ValueError):
        await starboard_service.save_config(db, GUILD, enabled="yes")
    with pytest.raises(ValueError):
        await starboard_service.save_config(db, GUILD, threshold=0)
    with pytest.raises(ValueError):
        await starboard_service.save_config(db, GUILD, emoji="")
    # 転載先が無いまま ON にはできない（何も動かない状態を作らない）。
    with pytest.raises(ValueError):
        await starboard_service.save_config(db, GUILD, enabled=True)


async def test_enabling_requires_a_board_channel(db) -> None:
    await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=7)
    config, changes = await starboard_service.save_config(db, GUILD, enabled=True, updated_by=7)
    assert config.active is True
    assert changes["enabled"] == {"old": False, "new": True}


async def test_setting_the_board_channel_removes_it_from_the_allowlist(db) -> None:
    assert await starboard_service.allow_channel(db, GUILD, BOARD, actor_id=7)
    assert await starboard_service.is_allowed(db, GUILD, BOARD) is True
    await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=7)
    assert await starboard_service.is_allowed(db, GUILD, BOARD) is False


async def test_touch_config_keeps_the_switch_off(db) -> None:
    await starboard_service.touch_config(db, GUILD, updated_by=7)
    config = await starboard_service.get_config(db, GUILD)
    assert config.enabled is False
    assert config.updated_by == 7


# --------------------------------------------------------------------------- #
# 転載対象（明示許可制）
# --------------------------------------------------------------------------- #
async def test_allow_and_disallow_channels(db) -> None:
    assert await starboard_service.allow_channel(db, GUILD, CHANNEL, actor_id=7) is True
    # 同じチャンネルの二重許可は False。
    assert await starboard_service.allow_channel(db, GUILD, CHANNEL, actor_id=7) is False
    assert await starboard_service.is_allowed(db, GUILD, OTHER_CHANNEL) is False
    assert await starboard_service.list_allowed(db, GUILD) == [CHANNEL]
    assert await starboard_service.disallow_channel(db, GUILD, CHANNEL) is True
    assert await starboard_service.disallow_channel(db, GUILD, CHANNEL) is False
    assert await starboard_service.is_allowed(db, GUILD, CHANNEL) is False


async def test_board_channel_cannot_be_allowed(db) -> None:
    await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=7)
    with pytest.raises(ValueError):
        await starboard_service.allow_channel(db, GUILD, BOARD, actor_id=7)


async def test_allowed_channels_are_capped(db, monkeypatch) -> None:
    monkeypatch.setattr(starboard_service, "MAX_ALLOWED_CHANNELS", 2)
    assert await starboard_service.allow_channel(db, GUILD, CHANNEL)
    assert await starboard_service.allow_channel(db, GUILD, OTHER_CHANNEL)
    with pytest.raises(ValueError):
        await starboard_service.allow_channel(db, GUILD, 12)


# --------------------------------------------------------------------------- #
# スターの記録
# --------------------------------------------------------------------------- #
async def test_stars_are_one_per_user_and_can_be_removed(db) -> None:
    assert await starboard_service.add_star(db, GUILD, 500, 7, "⭐") is True
    # 同じ人の付け直しは 1 票のまま。
    assert await starboard_service.add_star(db, GUILD, 500, 7, "⭐") is False
    assert await starboard_service.add_star(db, GUILD, 500, 8, "⭐") is True
    assert await starboard_service.add_star(db, GUILD, 500, 9, "🔥") is True
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 2
    assert await starboard_service.count_stars(db, GUILD, 500, "🔥") == 1
    assert await starboard_service.remove_star(db, GUILD, 500, 8, "⭐") is True
    assert await starboard_service.remove_star(db, GUILD, 500, 8, "⭐") is False
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1


async def test_add_stars_bulk_and_clear(db) -> None:
    await starboard_service.add_stars(db, GUILD, 500, [7, 8, 8, 9], "⭐")
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 3
    assert await starboard_service.clear_stars(db, GUILD, 500, emoji="🔥") == 0
    assert await starboard_service.clear_stars(db, GUILD, 500, emoji="⭐") == 3
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    await starboard_service.add_star(db, GUILD, 501, 7, "⭐")
    assert await starboard_service.clear_stars(db, GUILD, 501) == 1


# --------------------------------------------------------------------------- #
# 転載の記録（二重投稿の防止）
# --------------------------------------------------------------------------- #
def _claim(**overrides):
    payload = {
        "source_message_id": 500,
        "source_channel_id": CHANNEL,
        "author_id": AUTHOR,
        "star_count": 3,
    }
    payload.update(overrides)
    return payload


async def test_claim_post_complete_and_release(db) -> None:
    token = await starboard_service.claim_post(db, GUILD, **_claim())
    assert token
    # 送信中の行がある間は、別の確保はできない（二重投稿を防ぐ）。
    assert await starboard_service.claim_post(db, GUILD, **_claim()) is None
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None
    assert entry.posted is False
    assert (
        await starboard_service.complete_post(
            db,
            GUILD,
            500,
            token=token,
            board_message_id=900,
            board_channel_id=BOARD,
            star_count=3,
        )
        is True
    )
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True
    assert entry.board_message_id == 900
    # 記録済みのメッセージは、あとから確保も取り消しもできない。
    assert await starboard_service.claim_post(db, GUILD, **_claim()) is None
    assert await starboard_service.release_claim(db, GUILD, 500, token=token) is False


async def test_release_claim_removes_only_unposted_rows(db) -> None:
    token = await starboard_service.claim_post(db, GUILD, **_claim())
    assert token
    # 持っていないトークンでは取り消せない（古い送信が新しい確保を消さない）。
    assert await starboard_service.release_claim(db, GUILD, 500, token="other") is False
    assert await starboard_service.release_claim(db, GUILD, 500, token=token) is True
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_stale_claim_is_taken_over(db) -> None:
    now = datetime.now(UTC)
    first = await starboard_service.claim_post(db, GUILD, **_claim(), now=now)
    assert first
    # 送信中の行がある間は取り直さない。
    assert await starboard_service.claim_post(db, GUILD, **_claim(), now=now + timedelta(seconds=5)) is None
    # 猶予を過ぎた「送信中」は落ちた送信とみなして取り直す（永久に転載できない状態を残さない）。
    later = now + timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 10)
    second = await starboard_service.claim_post(db, GUILD, **_claim(star_count=4), now=later)
    assert second and second != first
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.star_count == 4
    # 取り直したあと、古い確保では完了・取り消しができない（新しい確保を壊さない）。
    assert (
        await starboard_service.complete_post(
            db, GUILD, 500, token=first, board_message_id=900, board_channel_id=BOARD, star_count=4
        )
        is False
    )
    assert await starboard_service.release_claim(db, GUILD, 500, token=first) is False
    assert (
        await starboard_service.complete_post(
            db, GUILD, 500, token=second, board_message_id=901, board_channel_id=BOARD, star_count=4
        )
        is True
    )


async def test_entries_can_be_listed_and_counted(db) -> None:
    token_500 = await starboard_service.claim_post(db, GUILD, **_claim(source_message_id=500))
    assert token_500
    # 送信中の確保は「転載済み」として数えない（管理画面で未送信を公開済みに見せない）。
    assert await starboard_service.count_entries(db, GUILD) == 0
    assert await starboard_service.list_entries(db, GUILD) == []
    await starboard_service.complete_post(
        db, GUILD, 500, token=token_500, board_message_id=900, board_channel_id=BOARD, star_count=3
    )
    assert await starboard_service.claim_post(db, GUILD, **_claim(source_message_id=501))
    assert await starboard_service.count_entries(db, GUILD) == 1
    entries = await starboard_service.list_entries(db, GUILD)
    assert {entry.source_message_id for entry in entries} == {500}
    assert await starboard_service.set_entry_star_count(db, GUILD, 500, 9) is True
    assert (await starboard_service.get_entry(db, GUILD, 500)).star_count == 9
    assert await starboard_service.delete_entry(db, GUILD, 500) is True
    assert await starboard_service.get_entry(db, GUILD, 500) is None


# --------------------------------------------------------------------------- #
# Cog: テスト用の最小限の Discord オブジェクト
# --------------------------------------------------------------------------- #
class _FakeTextChannel(discord.TextChannel):
    """`discord.TextChannel` の型を満たす最小限のチャンネル（`__init__` は呼ばない）。"""

    def __init__(  # noqa: PLR0913 - テスト用の詰め合わせ
        self,
        channel_id: int,
        *,
        guild: SimpleNamespace,
        name: str = "general",
        nsfw: bool = False,
        everyone_can_view: bool = True,
        message: SimpleNamespace | None = None,
        send_error: Exception | None = None,
        overwrites: dict | None = None,
        history: list[SimpleNamespace] | None = None,
        history_error: Exception | None = None,
        can_read_history: bool = True,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.nsfw = nsfw
        self._overwrite_map = overwrites or {}
        self._category = None
        self._everyone_can_view = everyone_can_view
        self._message = message
        self._send_error = send_error
        self._history = history or []
        self._history_error = history_error
        self._can_read_history = can_read_history
        self.sent: list[dict] = []
        self.deleted: list[int] = []
        self._next_id = 9000

    @property
    def category(self):
        return self._category

    @property
    def overwrites(self) -> dict:
        """テスト用に、上書きの有無だけを差し替えられるようにする。"""
        return self._overwrite_map

    async def history(self, limit: int = 100):  # noqa: ANN201 - discord のシグネチャに合わせる
        if self._history_error is not None:
            raise self._history_error
        for posted in self._history[:limit]:
            yield posted

    def permissions_for(self, member) -> SimpleNamespace:  # noqa: ANN001 - discord のシグネチャに合わせる
        if getattr(member, "id", None) == getattr(self.guild, "id", None):
            return SimpleNamespace(view_channel=self._everyone_can_view)
        return SimpleNamespace(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            manage_messages=True,
            read_message_history=self._can_read_history,
        )

    async def fetch_message(self, message_id: int) -> SimpleNamespace:
        if self._message is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
        return self._message

    async def send(self, *args, **kwargs) -> SimpleNamespace:
        if self._send_error is not None:
            raise self._send_error
        self.sent.append(kwargs)
        self._next_id += 1
        posted = SimpleNamespace(id=self._next_id, delete=None)

        async def _delete() -> None:
            self.deleted.append(posted.id)

        posted.delete = _delete
        return posted


class _FakeReaction:
    """通常リアクションとスーパーリアクションを分けて返す最小限のリアクション。"""

    def __init__(
        self,
        emoji: str,
        users: list[SimpleNamespace],
        *,
        burst_users: list[SimpleNamespace] | None = None,
    ) -> None:
        self.emoji = emoji
        self._users = users
        self._burst_users = burst_users or []

    @property
    def count(self) -> int:
        return len(self._users) + len(self._burst_users)

    def users(self, limit: int | None = None, type: object | None = None):  # noqa: ANN201,A002
        burst = getattr(discord, "ReactionType", None)
        source = self._burst_users if burst is not None and type is burst.burst else self._users

        async def generator():
            for user in source[: limit or len(source)]:
                yield user

        return generator()


def _fake_message(
    message_id: int = 500,
    *,
    author_id: int = AUTHOR,
    content: str = "すごいメッセージ",
    reactions: list[_FakeReaction] | None = None,
    attachments: list[SimpleNamespace] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        author=SimpleNamespace(id=author_id, bot=False, __str__=lambda self: "投稿者"),
        content=content,
        created_at=datetime.now(UTC),
        jump_url=f"https://discord.com/channels/{GUILD}/{CHANNEL}/{message_id}",
        attachments=attachments or [],
        reactions=reactions or [],
        guild=SimpleNamespace(id=GUILD),
    )


def _fake_guild(*, channel: _FakeTextChannel, board: _FakeTextChannel, members: dict | None = None):
    members = members or {}
    guild = SimpleNamespace(
        id=GUILD,
        me=SimpleNamespace(id=BOT_ID),
        default_role=SimpleNamespace(id=GUILD),
        get_channel=lambda channel_id: {channel.id: channel, board.id: board}.get(channel_id),
        get_member=lambda user_id: members.get(user_id),
    )

    async def fetch_member(user_id: int) -> SimpleNamespace:
        if user_id not in members:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")
        return members[user_id]

    guild.fetch_member = fetch_member
    return guild


@contextlib.contextmanager
def _patched_bot(cog, guild):
    """`bot.get_guild()` と `bot.user` をテスト用のギルドに差し替える。"""
    original = cog.bot.get_guild
    cog.bot.get_guild = lambda guild_id: guild
    try:
        with patch.object(type(cog.bot), "user", new_callable=PropertyMock) as user:
            user.return_value = SimpleNamespace(id=BOT_ID, bot=True)
            yield
    finally:
        cog.bot.get_guild = original


def _payload(
    *,
    user_id: int = 7,
    message_id: int = 500,
    channel_id: int = CHANNEL,
    emoji: object = "⭐",
    guild_id: int | None = GUILD,
) -> SimpleNamespace:
    return SimpleNamespace(
        guild_id=guild_id,
        channel_id=channel_id,
        message_id=message_id,
        user_id=user_id,
        emoji=emoji,
    )


async def _configured(db, *, threshold: int = 1, emoji: str = "⭐", channel_id: int = CHANNEL) -> None:
    await starboard_service.save_config(
        db, GUILD, board_channel_id=BOARD, threshold=threshold, emoji=emoji, updated_by=7
    )
    await starboard_service.allow_channel(db, GUILD, channel_id, actor_id=7)
    await starboard_service.save_config(db, GUILD, enabled=True, updated_by=7)


# --------------------------------------------------------------------------- #
# Cog: リアクションの受信
# --------------------------------------------------------------------------- #
async def test_reaction_below_threshold_only_records_a_star(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=3)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1
    assert await starboard_service.get_entry(db, GUILD, 500) is None
    assert board.sent == []


async def test_reaction_at_threshold_posts_once(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=2)
    reactors = [SimpleNamespace(id=7, bot=False)]
    message = _fake_message(reactions=[_FakeReaction("⭐", reactors)])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(
        channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False), 8: SimpleNamespace(id=8, bot=False)}
    )
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(user_id=7))
        assert board.sent == []
        reactors.append(SimpleNamespace(id=8, bot=False))
        await cog.on_raw_reaction_add(_payload(user_id=8))
        # 同じ人の連続イベントでも二重投稿しない。
        await cog.on_raw_reaction_add(_payload(user_id=8))
    assert len(board.sent) == 1
    sent = board.sent[0]
    mentions = sent["allowed_mentions"]
    assert not mentions.everyone and not mentions.roles and not mentions.users
    assert sent["embed"].description == "すごいメッセージ"
    assert sent["embed"].url.endswith("/500")
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True
    assert entry.board_channel_id == BOARD
    assert entry.star_count == 2


async def test_self_star_and_bot_reactions_are_ignored(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(author_id=AUTHOR)
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(
        channel=channel,
        board=board,
        members={
            AUTHOR: SimpleNamespace(id=AUTHOR, bot=False),
            7: SimpleNamespace(id=7, bot=True),
        },
    )
    with _patched_bot(cog, guild):
        # 自己スター。
        await cog.on_raw_reaction_add(_payload(user_id=AUTHOR))
        # Bot のリアクション。
        await cog.on_raw_reaction_add(_payload(user_id=7))
        # この Bot 自身。
        await cog.on_raw_reaction_add(_payload(user_id=BOT_ID))
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    assert board.sent == []


async def test_other_and_wrong_emoji_are_ignored(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message()
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(emoji="🔥"))
        await cog.on_raw_reaction_add(_payload(channel_id=99))
        await cog.on_raw_reaction_add(_payload(channel_id=BOARD))
        await cog.on_raw_reaction_add(_payload(guild_id=None))
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    assert board.sent == []


async def test_disabled_guild_writes_nothing(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, threshold=1, updated_by=7)
    await starboard_service.allow_channel(db, GUILD, CHANNEL, actor_id=7)
    message = _fake_message()
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    assert await starboard_service.get_entry(db, GUILD, 500) is None
    assert board.sent == []


async def test_private_and_nsfw_channels_are_never_reposted(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message()
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild_holder = SimpleNamespace(id=GUILD)
    # 許可した後に非公開化された（実行直前の再確認で止まる）。
    private = _FakeTextChannel(CHANNEL, guild=guild_holder, message=message, everyone_can_view=False)
    guild = _fake_guild(channel=private, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    assert board.sent == []

    # NSFW にされたチャンネル。
    nsfw = _FakeTextChannel(OTHER_CHANNEL, guild=guild_holder, message=message, nsfw=True)
    await starboard_service.allow_channel(db, GUILD, OTHER_CHANNEL, actor_id=7)
    guild = _fake_guild(channel=nsfw, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(channel_id=OTHER_CHANNEL))
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    assert board.sent == []


async def test_publish_rechecks_the_channel_right_before_posting(bot, db, monkeypatch) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message()
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    # 1 回目（受信時）は問題なし、2 回目（送信直前）に非公開へ変わった。
    answers = iter([None, "非公開チャンネルです"])
    monkeypatch.setattr(cog, "_target_problem", lambda channel, guild: next(answers, "非公開チャンネルです"))
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_forbidden_send_keeps_the_claim_for_recovery(bot, db) -> None:
    """拒否の応答だけでは「送れていない」と決められないので、記録を残して次に履歴で確かめる。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", send_error=forbidden)
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is False
    assert entry.attempt_at is not None


async def test_unknown_send_failure_keeps_the_claim_for_retry(bot, db) -> None:
    """5xx・タイムアウトなど届いたか分からない失敗は、記録を残して次の機会に履歴で確かめる。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    unavailable = discord.HTTPException(SimpleNamespace(status=503, reason="Service Unavailable"), "boom")
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", send_error=unavailable)
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is False
    assert entry.attempt_at is not None
    assert entry.pending_channel_id == BOARD


async def test_missing_board_permissions_skip_the_post(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message()
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    guild = _fake_guild(channel=channel, board=channel, members={7: SimpleNamespace(id=7, bot=False)})
    # 転載先が存在しない（削除された）ケース。
    guild.get_channel = lambda channel_id: channel if channel_id == CHANNEL else None
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_stale_sending_row_does_not_block_a_later_post(bot, db) -> None:
    """落ちた送信の「送信中」が残っていても、猶予を過ぎていれば次のリアクションで転載できる。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    assert await starboard_service.claim_post(
        db,
        GUILD,
        source_message_id=500,
        source_channel_id=CHANNEL,
        author_id=AUTHOR,
        star_count=1,
        now=stale,
    )
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert len(board.sent) == 1
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True


async def test_stars_from_before_the_start_are_reconciled_from_the_message(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=2)
    reactions = [
        _FakeReaction(
            "⭐",
            [
                SimpleNamespace(id=AUTHOR, bot=False),
                SimpleNamespace(id=BOT_ID, bot=True),
                SimpleNamespace(id=7, bot=False),
                SimpleNamespace(id=8, bot=False),
            ],
        )
    ]
    message = _fake_message(reactions=reactions)
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={8: SimpleNamespace(id=8, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(user_id=8))
    # 記録済み（8）＋拾い直した 7。投稿者本人と Bot は数えない。
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 2
    assert len(board.sent) == 1


async def test_reaction_remove_and_clear_update_the_entry(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=2)
    message = _fake_message(
        reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False), SimpleNamespace(id=8, bot=False)])]
    )
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    members = {7: SimpleNamespace(id=7, bot=False), 8: SimpleNamespace(id=8, bot=False)}
    guild = _fake_guild(channel=channel, board=board, members=members)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(user_id=7))
        await cog.on_raw_reaction_add(_payload(user_id=8))
        assert len(board.sent) == 1
        await cog.on_raw_reaction_remove(_payload(user_id=7))
        entry = await starboard_service.get_entry(db, GUILD, 500)
        assert entry is not None and entry.star_count == 1
        await cog.on_raw_reaction_clear(_payload())
        entry = await starboard_service.get_entry(db, GUILD, 500)
        assert entry is not None and entry.star_count == 0


async def test_clear_emoji_only_clears_the_configured_emoji(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=3)
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=_fake_message())
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    await starboard_service.add_star(db, GUILD, 500, 7, "⭐")
    await starboard_service.add_star(db, GUILD, 500, 7, "🔥")
    payload = _payload()
    payload.emoji = "🔥"
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_clear_emoji(payload)
    # 設定と違う絵文字のクリアでは、⭐ の記録は消えない。
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1


async def test_deleted_source_message_clears_the_stars(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=3)
    await starboard_service.add_star(db, GUILD, 500, 7, "⭐")
    await cog.on_raw_message_delete(SimpleNamespace(guild_id=GUILD, message_id=500))
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0


# --------------------------------------------------------------------------- #
# メンション無効化（AST）
# --------------------------------------------------------------------------- #
def _name_of(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name_of(node.value)}.{node.attr}"
    return ""


def test_starboard_cog_always_sends_with_allowed_mentions_none() -> None:
    """転載・返信の送信はすべて `AllowedMentions.none()` を明示している。"""
    tree = ast.parse((ROOT / "cogs" / "starboard.py").read_text(encoding="utf-8"))
    sends = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "send"
    ]
    assert sends, "cogs/starboard.py に送信処理が見つかりません"
    for call in sends:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
        mentions = keywords.get("allowed_mentions")
        assert mentions is not None, f"allowed_mentions がない送信: 行 {call.lineno}"
        assert isinstance(mentions, ast.Call), f"allowed_mentions が呼び出しでない: 行 {call.lineno}"
        assert _name_of(mentions.func) == "discord.AllowedMentions.none", f"行 {call.lineno}"


# --------------------------------------------------------------------------- #
# 追加の回帰テスト（Qodo レビューの指摘）
# --------------------------------------------------------------------------- #
def test_partial_emoji_objects_match_the_configured_emoji() -> None:
    """raw イベントの絵文字は `PartialEmoji` で届く（文字列ではない）。"""
    unicode_emoji = discord.PartialEmoji(name="⭐")
    custom_emoji = discord.PartialEmoji(name="star", id=123456789012345678)
    assert starboard_service.matches_emoji("⭐", unicode_emoji)
    assert starboard_service.matches_emoji("star:123456789012345678", custom_emoji)
    assert starboard_service.emoji_key(custom_emoji) == "star:123456789012345678"
    assert not starboard_service.matches_emoji("🔥", unicode_emoji)


async def test_reaction_event_with_partial_emoji_posts(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(emoji=discord.PartialEmoji(name="⭐")))
    assert len(board.sent) == 1


async def test_channel_with_explicit_view_deny_is_rejected(bot, db) -> None:
    """`@everyone` が見られても、ロール単位で見られない人がいるチャンネルは転載しない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message()
    denied = SimpleNamespace(view_channel=False)
    channel = _FakeTextChannel(
        CHANNEL,
        guild=SimpleNamespace(id=GUILD),
        message=message,
        overwrites={"role-777": denied},
    )
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0


async def test_publish_is_cancelled_when_the_rules_change_during_the_claim(bot, db, monkeypatch) -> None:
    """確保のあとでしきい値が変わったら、古い数で転載しない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    original = starboard_service.claim_post

    async def claim_then_raise_threshold(*args, **kwargs):
        token = await original(*args, **kwargs)
        await starboard_service.save_config(db, GUILD, threshold=5, updated_by=7)
        return token

    monkeypatch.setattr(starboard_service, "claim_post", claim_then_raise_threshold)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    # 見送った確保は残さない（次のリアクションで正しいしきい値で判定できる）。
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_publish_is_cancelled_when_the_channel_becomes_private_during_the_claim(bot, db, monkeypatch) -> None:
    """確保のあと（DB を待つ間）に非公開化されたら送らない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    original = starboard_service.claim_post

    async def claim_then_go_private(*args, **kwargs):
        token = await original(*args, **kwargs)
        channel._everyone_can_view = False
        return token

    monkeypatch.setattr(starboard_service, "claim_post", claim_then_go_private)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_bulk_delete_clears_stars(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=3)
    await starboard_service.add_star(db, GUILD, 500, 7, "⭐")
    await starboard_service.add_star(db, GUILD, 501, 8, "⭐")
    await cog.on_raw_bulk_message_delete(SimpleNamespace(guild_id=GUILD, message_ids=[500, 501]))
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    assert await starboard_service.count_stars(db, GUILD, 501, "⭐") == 0


async def test_stale_votes_are_pruned_before_posting(bot, db) -> None:
    """記録に残った票でも、いまリアクションが無ければ転載しない（数え直して置き換える）。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=2)
    for user_id in (7, 8, 9):
        await starboard_service.add_star(db, GUILD, 500, user_id, "⭐")
    # 実際のリアクションは 1 人（8）だけ（停止中に 7・9 が外した）。
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=8, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={8: SimpleNamespace(id=8, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(user_id=8))
    assert board.sent == []
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1


async def test_super_reactions_are_counted(bot, db) -> None:
    """通常リアクションとスーパーリアクションは同じ 1 票として数える。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=2)
    reaction = _FakeReaction(
        "⭐",
        [SimpleNamespace(id=7, bot=False)],
        burst_users=[SimpleNamespace(id=8, bot=False)],
    )
    message = _fake_message(reactions=[reaction])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(user_id=7))
    assert len(board.sent) == 1
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 2


async def test_recovery_adopts_an_existing_board_post(bot, db) -> None:
    """送信のあと記録の前に落ちた場合、転載先の既存の投稿を引き継いで二重にしない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    existing = SimpleNamespace(
        id=700,
        author=SimpleNamespace(id=BOT_ID),
        embeds=[SimpleNamespace(url=message.jump_url)],
    )
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history=[existing])
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    token = await starboard_service.claim_post(
        db,
        GUILD,
        source_message_id=500,
        source_channel_id=CHANNEL,
        author_id=AUTHOR,
        star_count=1,
        now=stale,
    )
    assert token
    # 送信はしたが ID を記録できなかった状態（試行時刻と転載先が残っている）。
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=stale)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True
    assert entry.board_message_id == 700


async def test_deleting_a_channel_releases_its_allowance(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    await starboard_service.allow_channel(db, GUILD, OTHER_CHANNEL, actor_id=7)
    await cog.on_guild_channel_delete(SimpleNamespace(id=OTHER_CHANNEL, guild=SimpleNamespace(id=GUILD)))
    assert await starboard_service.is_allowed(db, GUILD, OTHER_CHANNEL) is False


async def test_opt_out_while_waiting_does_not_record_the_star(bot, db, monkeypatch) -> None:
    """ロックを待つ間に OFF にされたら、そのリアクションは記録しない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    original = starboard_service.get_config
    calls = {"count": 0}

    async def config_then_disable(database, guild_id):
        config = await original(database, guild_id)
        calls["count"] += 1
        if calls["count"] == 1:
            await starboard_service.save_config(database, guild_id, enabled=False, updated_by=7)
        return config

    monkeypatch.setattr(starboard_service, "get_config", config_then_disable)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert calls["count"] >= 2
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0
    assert board.sent == []


async def test_recovery_does_not_post_when_history_is_unreadable(bot, db) -> None:
    """送信結果が不明なうえ履歴も読めないときは、二重を避けて送らない（確保は残す）。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history_error=forbidden)
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    token = await starboard_service.claim_post(
        db,
        GUILD,
        source_message_id=500,
        source_channel_id=CHANNEL,
        author_id=AUTHOR,
        star_count=1,
        now=stale,
    )
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=stale)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is False


async def test_cancelled_recovery_keeps_the_pending_row(bot, db, monkeypatch) -> None:
    """送信結果が不明な行は、見送っても消さない（次の転載で二重にしない）。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    stale_token = await starboard_service.claim_post(
        db,
        GUILD,
        source_message_id=500,
        source_channel_id=CHANNEL,
        author_id=AUTHOR,
        star_count=1,
        now=stale,
    )
    assert stale_token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=stale_token, board_channel_id=BOARD, now=stale)
    original = starboard_service.claim_post

    async def claim_then_raise_threshold(*args, **kwargs):
        token = await original(*args, **kwargs)
        await starboard_service.save_config(db, GUILD, threshold=5, updated_by=7)
        return token

    monkeypatch.setattr(starboard_service, "claim_post", claim_then_raise_threshold)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    assert await starboard_service.get_entry(db, GUILD, 500) is not None


async def test_history_search_reports_absent_only_when_it_can_be_sure(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    message = _fake_message()
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history=[])
    with _patched_bot(cog, _fake_guild(channel=board, board=board)):
        state, found = await cog._find_existing_post(board, message, attempt_at=None)
    assert (state, found) == ("absent", None)


async def test_history_without_read_permission_is_not_conclusive(bot, db) -> None:
    """履歴を読む権限が無いと Discord は空の履歴を返す。「無い」と決めつけない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(
        BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history=[], can_read_history=False
    )
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    token = await starboard_service.claim_post(
        db, GUILD, source_message_id=500, source_channel_id=CHANNEL, author_id=AUTHOR, star_count=1, now=stale
    )
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=stale)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is False


async def test_board_change_during_recovery_does_not_send_to_the_old_board(bot, db, monkeypatch) -> None:
    """履歴を調べている間に転載先が変わったら、古い転載先へは送らない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    token = await starboard_service.claim_post(
        db, GUILD, source_message_id=500, source_channel_id=CHANNEL, author_id=AUTHOR, star_count=1, now=stale
    )
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=stale)
    original_find = cog._find_existing_post

    async def find_then_move_board(*args, **kwargs):
        state, found = await original_find(*args, **kwargs)
        await starboard_service.save_config(db, GUILD, board_channel_id=OTHER_CHANNEL, updated_by=7)
        return state, found

    monkeypatch.setattr(cog, "_find_existing_post", find_then_move_board)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    # 前回の転載先に投稿が無いことは確かめられたので、確保は外して次のリアクションで
    # 新しい転載先に送れるようにする（古い転載先へは送らない）。
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_recovery_searches_the_original_destination(bot, db) -> None:
    """転載先が変わっていても、前回送った転載先に既存の投稿があれば引き継ぐ。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    existing = SimpleNamespace(
        id=700,
        author=SimpleNamespace(id=BOT_ID),
        embeds=[SimpleNamespace(url=message.jump_url)],
    )
    old_board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history=[existing])
    new_board = _FakeTextChannel(OTHER_CHANNEL, guild=SimpleNamespace(id=GUILD), name="starboard2")
    guild = _fake_guild(channel=channel, board=old_board, members={7: SimpleNamespace(id=7, bot=False)})
    guild.get_channel = lambda channel_id: {
        channel.id: channel,
        old_board.id: old_board,
        new_board.id: new_board,
    }.get(channel_id)
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    token = await starboard_service.claim_post(
        db, GUILD, source_message_id=500, source_channel_id=CHANNEL, author_id=AUTHOR, star_count=1, now=stale
    )
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=stale)
    await starboard_service.save_config(db, GUILD, board_channel_id=OTHER_CHANNEL, updated_by=7)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert new_board.sent == []
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True
    assert entry.board_message_id == 700
    assert entry.board_channel_id == BOARD


async def test_attempt_time_is_kept_across_reclaims(db) -> None:
    """取り直しても、最初に送った可能性のある時刻と転載先を失わない。"""
    now = datetime.now(UTC)
    token = await starboard_service.claim_post(db, GUILD, **_claim(), now=now)
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=now)
    first = await starboard_service.get_entry(db, GUILD, 500)
    assert first is not None and first.attempt_at is not None
    later = now + timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 10)
    token2 = await starboard_service.claim_post(db, GUILD, **_claim(), now=later)
    assert token2
    second = await starboard_service.get_entry(db, GUILD, 500)
    assert second is not None
    assert second.attempt_at == first.attempt_at
    assert second.pending_channel_id == BOARD


async def test_mark_attempt_without_reset_keeps_attempt_pair(db) -> None:
    """`reset=False` では、別の転載先で呼び直しても試行時刻と転載先のペアがずれない。"""
    now = datetime.now(UTC)
    token = await starboard_service.claim_post(db, GUILD, **_claim(), now=now)
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=now)
    later = now + timedelta(seconds=10)
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=OTHER_CHANNEL, now=later)
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None
    assert entry.attempt_at == now.isoformat()
    assert entry.pending_channel_id == BOARD
    # `reset=True` のときだけ、今回の転載先・時刻で置き換わる。
    assert await starboard_service.mark_attempt(
        db, GUILD, 500, token=token, board_channel_id=OTHER_CHANNEL, now=later, reset=True
    )
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None
    assert entry.attempt_at == later.isoformat()
    assert entry.pending_channel_id == OTHER_CHANNEL


async def test_final_check_failure_clears_the_unsent_attempt(bot, db, monkeypatch) -> None:
    """送信直前に崩れたら、送っていない試行の記録を残さない（確保も外す）。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    original_state = cog._state_problem
    calls = {"count": 0}
    seen_attempts: list[bool] = []
    original_mark = starboard_service.mark_attempt

    async def record_attempt(*args, **kwargs):
        marked = await original_mark(*args, **kwargs)
        entry = await starboard_service.get_entry(db, GUILD, 500)
        seen_attempts.append(bool(entry and entry.attempt_at))
        return marked

    async def state_problem(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] >= 3:
            return "転載対象から外されました", None
        return await original_state(*args, **kwargs)

    monkeypatch.setattr(cog, "_state_problem", state_problem)
    monkeypatch.setattr(starboard_service, "mark_attempt", record_attempt)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    # 送信直前の判定の前に試行が記録され、判定で崩れたあとは取り消されている。
    assert seen_attempts == [True]
    assert board.sent == []
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_recovery_after_absence_replaces_the_attempt_with_the_new_board(bot, db) -> None:
    """前回の転載先に投稿が無いと確かめたら、今回の試行（転載先）で置き換える。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    old_board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history=[])
    new_board = _FakeTextChannel(OTHER_CHANNEL, guild=SimpleNamespace(id=GUILD), name="starboard2")
    guild = _fake_guild(channel=channel, board=old_board, members={7: SimpleNamespace(id=7, bot=False)})
    guild.get_channel = lambda channel_id: {
        channel.id: channel,
        old_board.id: old_board,
        new_board.id: new_board,
    }.get(channel_id)
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    token = await starboard_service.claim_post(
        db, GUILD, source_message_id=500, source_channel_id=CHANNEL, author_id=AUTHOR, star_count=1, now=stale
    )
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=stale)
    await starboard_service.save_config(db, GUILD, board_channel_id=OTHER_CHANNEL, updated_by=7)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert len(new_board.sent) == 1
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True
    assert entry.board_channel_id == OTHER_CHANNEL


async def test_clear_attempt_only_for_the_owner(db) -> None:
    token = await starboard_service.claim_post(db, GUILD, **_claim())
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD)
    assert await starboard_service.clear_attempt(db, GUILD, 500, token="other") is False
    assert await starboard_service.clear_attempt(db, GUILD, 500, token=token) is True
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.attempt_at is None and entry.pending_channel_id is None


async def test_publish_state_reads_config_and_allowance_together(db) -> None:
    assert await starboard_service.get_publish_state(db, GUILD, CHANNEL) is None
    await _configured(db, threshold=2, emoji="🔥")
    state = await starboard_service.get_publish_state(db, GUILD, CHANNEL)
    assert state is not None
    assert state.active is True
    assert state.allowed is True
    assert state.board_channel_id == BOARD
    assert state.emoji == "🔥"
    assert state.threshold == 2
    other = await starboard_service.get_publish_state(db, GUILD, OTHER_CHANNEL)
    assert other is not None and other.allowed is False


async def test_recount_counts_a_user_who_left_one_of_two_reaction_types(bot, db) -> None:
    """同じ人が通常＋スーパーの両方にいても、数え直しを「読めていない」と誤判定しない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    user = SimpleNamespace(id=7, bot=False)
    reaction = _FakeReaction("⭐", [user], burst_users=[user])
    message = _fake_message(reactions=[reaction])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert len(board.sent) == 1
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1


async def test_publish_state_does_not_see_uncommitted_allowance(db) -> None:
    """あとで取り消される（未コミットの）許可を、転載の判断に使わない。"""
    import asyncio as _asyncio

    await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=7)
    started = _asyncio.Event()
    release = _asyncio.Event()

    async def writer() -> None:
        try:
            async with db.transaction() as conn:
                await conn.execute(
                    "INSERT INTO starboard_channels (guild_id, channel_id, added_at) VALUES (?, ?, ?)",
                    (GUILD, CHANNEL, "2026-12-12T00:00:00+00:00"),
                )
                started.set()
                await release.wait()
                raise RuntimeError("rollback")
        except RuntimeError:
            return

    task = _asyncio.create_task(writer())
    try:
        await started.wait()
        read_task = _asyncio.create_task(starboard_service.get_publish_state(db, GUILD, CHANNEL))
        try:
            await _asyncio.sleep(0.05)
            assert not read_task.done(), "未コミットの書き込みを待たずに読んでいます"
            release.set()
            state = await _asyncio.wait_for(read_task, timeout=5)
        finally:
            release.set()
            if not read_task.done():
                read_task.cancel()
                with contextlib.suppress(BaseException):
                    await read_task
        assert state is not None and state.allowed is False
    finally:
        release.set()
        await _asyncio.wait_for(task, timeout=5)


async def test_nested_reads_do_not_hang(db) -> None:
    """同じタスクのネストした read() はロックを取り直さずに読める。"""
    import asyncio as _asyncio

    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 AS n")
        await cursor.fetchone()
        await cursor.close()
        async with db.read() as inner:
            cursor = await _asyncio.wait_for(inner.execute("SELECT 2 AS n"), timeout=2)
            row = await cursor.fetchone()
            await cursor.close()
    assert row["n"] == 2


async def test_child_task_read_inside_a_transaction_is_refused(db) -> None:
    """トランザクション中の子タスクから read() を呼ぶと、未コミットの値を読まずに断る。"""
    with pytest.raises(RuntimeError):
        async with db.transaction():
            await asyncio.create_task(starboard_service.get_config(db, GUILD))


async def test_removing_one_reaction_type_keeps_the_vote(db) -> None:
    """通常とスーパーの両方を付けている人が片方だけ外しても、票は消えない。"""
    assert await starboard_service.add_star(db, GUILD, 500, 7, "⭐")
    assert await starboard_service.add_star(db, GUILD, 500, 7, "⭐", reaction_type=starboard_service.REACTION_BURST)
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1
    assert await starboard_service.remove_star(db, GUILD, 500, 7, "⭐")
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1
    assert await starboard_service.remove_star(db, GUILD, 500, 7, "⭐", reaction_type=starboard_service.REACTION_BURST)
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0


async def test_replace_stars_records_reaction_types(db) -> None:
    await starboard_service.add_star(db, GUILD, 500, 9, "⭐")
    replaced = await starboard_service.replace_stars(
        db,
        GUILD,
        500,
        {starboard_service.REACTION_NORMAL: [7, 9], starboard_service.REACTION_BURST: [8, 9]},
        "⭐",
    )
    assert replaced == 3
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 3
    # 通常だけ外しても、スーパーが残っている 9 の票は残る。
    assert await starboard_service.remove_star(db, GUILD, 500, 9, "⭐")
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 3


async def test_invalid_board_channel_id_is_not_saved_as_unset(db) -> None:
    await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=7)
    for invalid in (0, -1, "abc"):
        with pytest.raises(ValueError):
            await starboard_service.save_config(db, GUILD, board_channel_id=invalid, updated_by=7)
    assert (await starboard_service.get_config(db, GUILD)).board_channel_id == BOARD
    # 明示の None だけが「未設定」。
    await starboard_service.save_config(db, GUILD, board_channel_id=None, updated_by=7)
    assert (await starboard_service.get_config(db, GUILD)).board_channel_id is None


async def test_allow_is_idempotent_even_at_the_cap(db, monkeypatch) -> None:
    monkeypatch.setattr(starboard_service, "MAX_ALLOWED_CHANNELS", 2)
    assert await starboard_service.allow_channel(db, GUILD, CHANNEL)
    assert await starboard_service.allow_channel(db, GUILD, OTHER_CHANNEL)
    # 上限に達していても、すでに許可済みならエラーにせず「許可済み」を返す。
    assert await starboard_service.allow_channel(db, GUILD, CHANNEL) is False
    with pytest.raises(ValueError):
        await starboard_service.allow_channel(db, GUILD, 12)


async def test_no_reactions_at_all_means_no_votes(bot, db) -> None:
    """取得できたメッセージにリアクションが無ければ、古い票で転載しない（0 票に直す）。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=2)
    for user_id in (7, 8, 9):
        await starboard_service.add_star(db, GUILD, 500, user_id, "⭐")
    message = _fake_message(reactions=[])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert board.sent == []
    assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 0


def test_reaction_type_reads_payload_type_not_event_type() -> None:
    """リアクションの種類は `payload.type`（`event_type` は追加/取り消しの別）。"""
    from cogs import starboard as starboard_cog

    burst = discord.ReactionType.burst
    normal = discord.ReactionType.normal
    assert (
        starboard_cog._reaction_type(SimpleNamespace(type=burst, event_type="REACTION_ADD"))
        == starboard_service.REACTION_BURST
    )
    assert (
        starboard_cog._reaction_type(SimpleNamespace(type=normal, event_type="REACTION_REMOVE"))
        == starboard_service.REACTION_NORMAL
    )


async def test_super_and_normal_from_one_user_count_once(bot, db) -> None:
    """同じ人が通常＋スーパーを付け、通常だけ外しても票は残る。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    burst = discord.ReactionType.burst
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
        burst_payload = _payload()
        burst_payload.type = burst
        burst_payload.event_type = "REACTION_ADD"
        await cog.on_raw_reaction_add(burst_payload)
        assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1
        # 通常リアクションだけ外す（スーパーは残っている）。
        normal_payload = _payload()
        normal_payload.type = discord.ReactionType.normal
        normal_payload.event_type = "REACTION_REMOVE"
        await cog.on_raw_reaction_remove(normal_payload)
        assert await starboard_service.count_stars(db, GUILD, 500, "⭐") == 1


async def test_vote_write_is_guarded_by_the_live_config(db) -> None:
    """書き込みと同じトランザクションで、ON・許可・絵文字を確かめる。"""
    assert await starboard_service.add_star(db, GUILD, 500, 7, "⭐", require_channel_id=CHANNEL) is None
    await _configured(db, threshold=1)
    assert await starboard_service.add_star(db, GUILD, 500, 7, "⭐", require_channel_id=CHANNEL) is True
    # 転載対象から外したら書かない。
    await starboard_service.disallow_channel(db, GUILD, CHANNEL)
    assert await starboard_service.add_star(db, GUILD, 500, 8, "⭐", require_channel_id=CHANNEL) is None
    assert (
        await starboard_service.replace_stars(
            db, GUILD, 500, {starboard_service.REACTION_NORMAL: [9]}, "⭐", require_channel_id=CHANNEL
        )
        is None
    )


async def test_fractional_ids_are_rejected(db) -> None:
    await starboard_service.save_config(db, GUILD, board_channel_id=BOARD, updated_by=7)
    with pytest.raises(ValueError):
        await starboard_service.save_config(db, GUILD, board_channel_id=12.9, updated_by=7)
    assert (await starboard_service.get_config(db, GUILD)).board_channel_id == BOARD


async def test_bulk_delete_clears_many_messages(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=3)
    for message_id in (500, 501, 502):
        await starboard_service.add_star(db, GUILD, message_id, 7, "⭐")
    await cog.on_raw_bulk_message_delete(SimpleNamespace(guild_id=GUILD, message_ids=[500, 501, 502]))
    for message_id in (500, 501, 502):
        assert await starboard_service.count_stars(db, GUILD, message_id, "⭐") == 0


async def test_old_handler_does_not_delete_an_adopted_post(bot, db, monkeypatch) -> None:
    """別の確保が記録した投稿を、古い処理が「記録できなかった」と消してしまわない。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    original_complete = starboard_service.complete_post

    async def complete_then_report_loss(*args, **kwargs):
        # 別の確保が同じ投稿を記録した状態にしてから「記録できなかった」を返す。
        await original_complete(*args, **kwargs)
        return False

    monkeypatch.setattr(starboard_service, "complete_post", complete_then_report_loss)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert len(board.sent) == 1
    assert board.deleted == []
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True


async def test_duplicate_post_is_deleted_when_another_post_is_recorded(bot, db, monkeypatch) -> None:
    """別の投稿が記録されているときだけ、自分が送った重複を消す。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    original_complete = starboard_service.complete_post

    async def complete_with_other_post(*args, **kwargs):
        # 別の投稿（999）が記録済みの状態にしてから「記録できなかった」を返す。
        await original_complete(
            *args,
            **{**kwargs, "board_message_id": 999},
        )
        return False

    monkeypatch.setattr(starboard_service, "complete_post", complete_with_other_post)
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert len(board.sent) == 1
    assert board.deleted, "重複した投稿が消されていません"


async def test_duplicate_reposts_left_by_a_reload_are_removed(bot, db) -> None:
    """リロード前の送信が遅れて届いても、同じ元メッセージの重複は 1 件に片付ける。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)

    async def old_delete() -> None:
        board.deleted.append(555)

    old_post = SimpleNamespace(
        id=555,
        author=SimpleNamespace(id=BOT_ID),
        embeds=[SimpleNamespace(url=message.jump_url)],
        delete=old_delete,
    )
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history=[old_post])
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    assert len(board.sent) == 1
    assert 555 in board.deleted
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True
    assert entry.board_message_id != 555


async def test_duplicate_in_the_previous_board_is_removed_after_a_move(bot, db) -> None:
    """転載先を変えたとき、前回の転載先に残った重複も片付ける。"""
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message(reactions=[_FakeReaction("⭐", [SimpleNamespace(id=7, bot=False)])])
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)

    async def old_delete() -> None:
        old_board.deleted.append(600)

    old_post = SimpleNamespace(
        id=600,
        author=SimpleNamespace(id=BOT_ID),
        embeds=[SimpleNamespace(url=message.jump_url)],
        delete=old_delete,
    )
    old_board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", history=[old_post])
    new_board = _FakeTextChannel(OTHER_CHANNEL, guild=SimpleNamespace(id=GUILD), name="starboard2")
    guild = _fake_guild(channel=channel, board=old_board, members={7: SimpleNamespace(id=7, bot=False)})
    guild.get_channel = lambda channel_id: {
        channel.id: channel,
        old_board.id: old_board,
        new_board.id: new_board,
    }.get(channel_id)
    stale = datetime.now(UTC) - timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 5)
    token = await starboard_service.claim_post(
        db, GUILD, source_message_id=500, source_channel_id=CHANNEL, author_id=AUTHOR, star_count=1, now=stale
    )
    assert token
    assert await starboard_service.mark_attempt(db, GUILD, 500, token=token, board_channel_id=BOARD, now=stale)
    # 前回の転載先の履歴を空にして「無い」と判定させる（そのあとに遅れて重複が届く想定）。
    old_board._history = []
    await starboard_service.save_config(db, GUILD, board_channel_id=OTHER_CHANNEL, updated_by=7)
    with _patched_bot(cog, guild):
        # 履歴の確認中に古い投稿が現れる状況を、確認後に差し込む。
        original_find = cog._find_existing_post

        async def find_then_show_old_copy(*args, **kwargs):
            state, found = await original_find(*args, **kwargs)
            old_board._history = [old_post]
            return state, found

        cog._find_existing_post = find_then_show_old_copy
        try:
            await cog.on_raw_reaction_add(_payload())
        finally:
            del cog._find_existing_post
    assert len(new_board.sent) == 1
    assert 600 in old_board.deleted
