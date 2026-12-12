"""スターボード（`starboard`）のサービスと Cog のテスト。

- 設定（既定 OFF・しきい値・絵文字・転載先の自動除外）と転載対象の明示許可制
- スターの記録（自己スター・Bot の除外、1 人 1 票）と取り消し
- 転載の確保 → 送信 → 記録（二重投稿の防止・落ちた送信の取り直し）
- 公開・非 NSFW の検証（許可時と実行直前の両方）
- メンション無効化の強制（AST）とスキーマ v16 への移行
"""

from __future__ import annotations

import ast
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
# スキーマ v16 への移行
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


def test_schema_version_is_bumped() -> None:
    assert database_module.SCHEMA_VERSION == 16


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
    assert await starboard_service.claim_post(db, GUILD, **_claim()) is True
    # 送信中の行がある間は、別の確保はできない（二重投稿を防ぐ）。
    assert await starboard_service.claim_post(db, GUILD, **_claim()) is False
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None
    assert entry.posted is False
    assert (
        await starboard_service.complete_post(
            db, GUILD, 500, board_message_id=900, board_channel_id=BOARD, star_count=3
        )
        is True
    )
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.posted is True
    assert entry.board_message_id == 900
    # 記録済みのメッセージは、あとから確保も取り消しもできない。
    assert await starboard_service.claim_post(db, GUILD, **_claim()) is False
    assert await starboard_service.release_claim(db, GUILD, 500) is False


async def test_release_claim_removes_only_unposted_rows(db) -> None:
    assert await starboard_service.claim_post(db, GUILD, **_claim()) is True
    assert await starboard_service.release_claim(db, GUILD, 500) is True
    assert await starboard_service.get_entry(db, GUILD, 500) is None


async def test_stale_claim_is_taken_over(db) -> None:
    now = datetime.now(UTC)
    assert await starboard_service.claim_post(db, GUILD, **_claim(), now=now) is True
    # 送信中の行がある間は取り直さない。
    assert await starboard_service.claim_post(db, GUILD, **_claim(), now=now + timedelta(seconds=5)) is False
    # 猶予を過ぎた「送信中」は落ちた送信とみなして取り直す（永久に転載できない状態を残さない）。
    later = now + timedelta(seconds=starboard_service.CLAIM_STALE_SECONDS + 10)
    assert await starboard_service.claim_post(db, GUILD, **_claim(star_count=4), now=later) is True
    entry = await starboard_service.get_entry(db, GUILD, 500)
    assert entry is not None and entry.star_count == 4


async def test_entries_can_be_listed_and_counted(db) -> None:
    assert await starboard_service.claim_post(db, GUILD, **_claim(source_message_id=500)) is True
    assert await starboard_service.claim_post(db, GUILD, **_claim(source_message_id=501)) is True
    await starboard_service.complete_post(db, GUILD, 500, board_message_id=900, board_channel_id=BOARD, star_count=3)
    assert await starboard_service.count_entries(db, GUILD) == 2
    entries = await starboard_service.list_entries(db, GUILD)
    assert {entry.source_message_id for entry in entries} == {500, 501}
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
    ) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.nsfw = nsfw
        self._everyone_can_view = everyone_can_view
        self._message = message
        self._send_error = send_error
        self.sent: list[dict] = []
        self.deleted: list[int] = []
        self._next_id = 9000

    def permissions_for(self, member) -> SimpleNamespace:  # noqa: ANN001 - discord のシグネチャに合わせる
        if getattr(member, "id", None) == getattr(self.guild, "id", None):
            return SimpleNamespace(view_channel=self._everyone_can_view)
        return SimpleNamespace(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            manage_messages=True,
            read_message_history=True,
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
    def __init__(self, emoji: str, users: list[SimpleNamespace]) -> None:
        self.emoji = emoji
        self._users = users

    @property
    def count(self) -> int:
        return len(self._users)

    def users(self, limit: int | None = None):  # noqa: ANN201 - discord のシグネチャに合わせる
        async def generator():
            for user in self._users[: limit or len(self._users)]:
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
    emoji: str = "⭐",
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
    message = _fake_message()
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
    message = _fake_message()
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard")
    guild = _fake_guild(
        channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False), 8: SimpleNamespace(id=8, bot=False)}
    )
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload(user_id=7))
        assert board.sent == []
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


async def test_send_failure_releases_the_claim(bot, db) -> None:
    cog = bot.get_cog("Starboard")
    await _configured(db, threshold=1)
    message = _fake_message()
    channel = _FakeTextChannel(CHANNEL, guild=SimpleNamespace(id=GUILD), message=message)
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    board = _FakeTextChannel(BOARD, guild=SimpleNamespace(id=GUILD), name="starboard", send_error=forbidden)
    guild = _fake_guild(channel=channel, board=board, members={7: SimpleNamespace(id=7, bot=False)})
    with _patched_bot(cog, guild):
        await cog.on_raw_reaction_add(_payload())
    # 確保を残すと、次にリアクションが来ても転載できない（次の受信で再挑戦できる）。
    assert await starboard_service.get_entry(db, GUILD, 500) is None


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
    assert (
        await starboard_service.claim_post(
            db,
            GUILD,
            source_message_id=500,
            source_channel_id=CHANNEL,
            author_id=AUTHOR,
            star_count=1,
            now=stale,
        )
        is True
    )
    message = _fake_message()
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
    message = _fake_message()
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
