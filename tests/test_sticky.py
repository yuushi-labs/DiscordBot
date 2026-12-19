"""スティッキーメッセージ（`sticky`）のサービスと Cog のテスト。

- 設定・登録・一時停止・一時停止解除（`services/sticky.py`）
- 再投稿の判定（デバウンス・再投稿間隔の下限・最新メッセージの判定）
- 投稿 ID の compare-and-set（重複投稿を残さない）
- メッセージ受信時の opt-in・Bot 自身の投稿の除外（`cogs/sticky/`）
- 送信の `AllowedMentions.none()` の強制（AST）
- スキーマ v14 への移行
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import discord
import pytest

from services import database as database_module
from services import sticky as sticky_service

ROOT = Path(__file__).resolve().parents[1]
STICKY_DIR = ROOT / "cogs" / "sticky"
GUILD = 100
OTHER_GUILD = 200
CHANNEL = 10
OTHER_CHANNEL = 11


# --------------------------------------------------------------------------- #
# スキーマ v14 への移行
# --------------------------------------------------------------------------- #
async def test_migrate_from_v13_adds_sticky_tables_and_keeps_data(tmp_path):
    """v13 の DB を開いても既存のレベル設定を保ったまま、スティッキーの表が増える。"""
    import aiosqlite

    path = tmp_path / "v13.db"
    conn = await aiosqlite.connect(path)
    for version, script in database_module.MIGRATIONS:
        if version > 13:
            break
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (13)")
    await conn.execute("INSERT INTO level_config (guild_id, updated_at) VALUES (7, 'x')")
    await conn.commit()
    await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        cursor = await database.conn.execute("SELECT COUNT(*) AS n FROM level_config")
        assert (await cursor.fetchone())["n"] == 1
        await cursor.close()
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"sticky_config", "sticky_messages"} <= tables
        # 新規ギルドは既定 OFF（行を作らない）。
        assert await sticky_service.has_config(database, 1) is False
        assert (await sticky_service.get_config(database, 1)).enabled is False
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# 値の検証
# --------------------------------------------------------------------------- #
def test_debounce_and_interval_are_bounded():
    assert sticky_service.validate_debounce("7") == 7
    assert sticky_service.validate_debounce(sticky_service.MIN_DEBOUNCE_SECONDS) == (
        sticky_service.MIN_DEBOUNCE_SECONDS
    )
    with pytest.raises(ValueError):
        sticky_service.validate_debounce(sticky_service.MIN_DEBOUNCE_SECONDS - 1)
    with pytest.raises(ValueError):
        sticky_service.validate_debounce(sticky_service.MAX_DEBOUNCE_SECONDS + 1)
    with pytest.raises(ValueError):
        sticky_service.validate_debounce(True)

    assert sticky_service.validate_interval("30") == 30
    # 短すぎる再投稿間隔（連投で貼り直し続ける）は拒否する。
    with pytest.raises(ValueError):
        sticky_service.validate_interval(sticky_service.MIN_REPOST_INTERVAL_SECONDS - 1)
    with pytest.raises(ValueError):
        sticky_service.validate_interval(sticky_service.MAX_REPOST_INTERVAL_SECONDS + 1)
    with pytest.raises(ValueError):
        sticky_service.validate_interval(None)


def test_content_validation_rejects_empty_and_too_long():
    assert sticky_service.validate_content("  hello  ") == "hello"
    assert sticky_service.validate_content("a\nb") == "a\nb"
    with pytest.raises(ValueError):
        sticky_service.validate_content("   ")
    with pytest.raises(ValueError):
        sticky_service.validate_content("あ" * (sticky_service.MAX_CONTENT_LENGTH + 1))
    with pytest.raises(ValueError):
        sticky_service.validate_content(None)
    assert sticky_service.validate_content("あ" * sticky_service.MAX_CONTENT_LENGTH)


# --------------------------------------------------------------------------- #
# 設定（既定 OFF・変更履歴）
# --------------------------------------------------------------------------- #
async def test_config_is_off_by_default_and_not_written(db):
    config = await sticky_service.get_config(db, GUILD)
    assert config.enabled is False
    assert config.debounce_seconds == sticky_service.DEFAULT_DEBOUNCE_SECONDS
    assert config.min_interval_seconds == sticky_service.DEFAULT_MIN_INTERVAL_SECONDS
    assert await sticky_service.has_config(db, GUILD) is False


async def test_save_config_records_changes_and_updated_by(db):
    config, changes = await sticky_service.save_config(db, GUILD, updated_by=7, enabled=True)
    assert config.enabled is True
    assert changes == {"enabled": {"old": False, "new": True}}
    assert config.updated_by == 7
    assert config.updated_at is not None

    # 同じ値なら書き込まない（updated_at / updated_by を動かさない）。
    same, no_changes = await sticky_service.save_config(db, GUILD, updated_by=99, enabled=True)
    assert no_changes == {}
    assert same.updated_by == 7
    assert same.updated_at == config.updated_at

    updated, changes = await sticky_service.save_config(db, GUILD, updated_by=8, debounce_seconds=9)
    assert changes == {"debounce_seconds": {"old": sticky_service.DEFAULT_DEBOUNCE_SECONDS, "new": 9}}
    assert updated.debounce_seconds == 9
    assert updated.updated_by == 8


async def test_save_config_rejects_unknown_and_invalid_fields(db):
    with pytest.raises(ValueError):
        await sticky_service.save_config(db, GUILD, unknown_field=1)
    with pytest.raises(ValueError):
        await sticky_service.save_config(db, GUILD, enabled="yes")
    with pytest.raises(ValueError):
        await sticky_service.save_config(db, GUILD, debounce_seconds=0)
    with pytest.raises(ValueError):
        await sticky_service.save_config(db, GUILD, min_interval_seconds=1)
    assert await sticky_service.has_config(db, GUILD) is False  # 失敗では行を作らない


async def test_touch_config_keeps_the_switch_off(db):
    await sticky_service.touch_config(db, GUILD, updated_by=5)
    config = await sticky_service.get_config(db, GUILD)
    assert config.enabled is False
    assert config.updated_by == 5


# --------------------------------------------------------------------------- #
# 登録・削除・一時停止
# --------------------------------------------------------------------------- #
async def test_upsert_sticky_creates_then_updates_without_losing_message_id(db):
    sticky, created, changes = await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "はじめの本文", actor_id=3)
    assert created is True
    assert changes == {}
    assert sticky.content == "はじめの本文"
    assert sticky.paused is False
    assert sticky.last_message_id is None
    assert sticky.created_by == 3

    # 本文が同じなら書き込まない。
    same, created_again, no_changes = await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "はじめの本文")
    assert created_again is False
    assert no_changes == {}
    assert same.updated_at == sticky.updated_at

    # 投稿済みのメッセージ ID は本文を変えても保持する（次の再投稿で古い 1 件を消す）。
    assert await sticky_service.record_post(db, GUILD, CHANNEL, message_id=555, expected_last_message_id=None)
    updated, created_again, changes = await sticky_service.upsert_sticky(
        db, GUILD, CHANNEL, "あたらしい本文", actor_id=4
    )
    assert created_again is False
    assert changes == {"content": {"old": "はじめの本文", "new": "あたらしい本文"}}
    assert updated.content == "あたらしい本文"
    assert updated.last_message_id == 555
    assert updated.updated_by == 4


async def test_upsert_sticky_rejects_invalid_channel_and_content(db):
    with pytest.raises(ValueError):
        await sticky_service.upsert_sticky(db, GUILD, 0, "本文")
    with pytest.raises(ValueError):
        await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "")
    assert await sticky_service.count_stickies(db, GUILD) == 0


async def test_upsert_sticky_enforces_per_guild_limit(db):
    for index in range(sticky_service.MAX_STICKIES_PER_GUILD):
        await sticky_service.upsert_sticky(db, GUILD, 1000 + index, f"本文 {index}")
    with pytest.raises(ValueError):
        await sticky_service.upsert_sticky(db, GUILD, 9999, "これ以上は登録できない")
    # 既存の更新は上限に引っかからない。
    _, created, changes = await sticky_service.upsert_sticky(db, GUILD, 1000, "更新した本文")
    assert created is False
    assert changes
    # 別のギルドは独立して数えられる。
    await sticky_service.upsert_sticky(db, OTHER_GUILD, 4242, "別ギルド")


async def test_remove_sticky_returns_the_posted_message_id(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(db, GUILD, CHANNEL, message_id=777, expected_last_message_id=None)
    removed = await sticky_service.remove_sticky(db, GUILD, CHANNEL)
    assert removed is not None
    assert removed.last_message_id == 777
    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is None
    assert await sticky_service.remove_sticky(db, GUILD, CHANNEL) is None


async def test_set_paused_targets_one_channel_or_the_whole_guild(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文 A")
    await sticky_service.upsert_sticky(db, GUILD, OTHER_CHANNEL, "本文 B")

    changed = await sticky_service.set_paused(db, GUILD, CHANNEL, paused=True, actor_id=9)
    assert changed == [CHANNEL]
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).paused is True
    assert (await sticky_service.get_sticky(db, GUILD, OTHER_CHANNEL)).paused is False
    # すでに一時停止なら空。
    assert await sticky_service.set_paused(db, GUILD, CHANNEL, paused=True) == []

    changed = await sticky_service.set_paused(db, GUILD, None, paused=True)
    assert changed == [OTHER_CHANNEL]
    changed = await sticky_service.set_paused(db, GUILD, None, paused=False)
    assert set(changed) == {CHANNEL, OTHER_CHANNEL}
    # 未登録のチャンネルは何もしない。
    assert await sticky_service.set_paused(db, GUILD, 9999, paused=True) == []


async def test_load_guild_groups_stickies_by_channel(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文 A")
    await sticky_service.upsert_sticky(db, GUILD, OTHER_CHANNEL, "本文 B")
    await sticky_service.upsert_sticky(db, OTHER_GUILD, CHANNEL, "別ギルド")
    state = await sticky_service.load_guild(db, GUILD)
    assert state.config.enabled is False
    assert set(state.stickies) == {CHANNEL, OTHER_CHANNEL}
    assert state.active(CHANNEL) is not None
    await sticky_service.set_paused(db, GUILD, CHANNEL, paused=True)
    state = await sticky_service.load_guild(db, GUILD)
    assert state.active(CHANNEL) is None


# --------------------------------------------------------------------------- #
# 再投稿の判定
# --------------------------------------------------------------------------- #
async def test_record_post_is_compare_and_set(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    assert await sticky_service.record_post(db, GUILD, CHANNEL, message_id=100, expected_last_message_id=None)
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.last_message_id == 100
    assert sticky.post_count == 1
    assert sticky.last_posted_at is not None

    # 同じ前提（last_message_id が None）ではもう記録できない（別経路の投稿を上書きしない）。
    assert not await sticky_service.record_post(db, GUILD, CHANNEL, message_id=101, expected_last_message_id=None)
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).last_message_id == 100

    assert await sticky_service.record_post(db, GUILD, CHANNEL, message_id=102, expected_last_message_id=100)
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.last_message_id == 102
    assert sticky.post_count == 2

    # 一時停止された行には記録しない（呼び出し側が貼った 1 件を消す）。
    await sticky_service.set_paused(db, GUILD, CHANNEL, paused=True)
    assert not await sticky_service.record_post(db, GUILD, CHANNEL, message_id=103, expected_last_message_id=102)


async def test_clear_last_message_only_for_the_expected_id(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(db, GUILD, CHANNEL, message_id=100, expected_last_message_id=None)
    assert not await sticky_service.clear_last_message(db, GUILD, CHANNEL, expected_last_message_id=999)
    assert await sticky_service.clear_last_message(db, GUILD, CHANNEL, expected_last_message_id=100)
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).last_message_id is None


async def test_next_wait_seconds_respects_the_minimum_interval(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    # 未投稿ならすぐ投稿してよい。
    assert sticky_service.next_wait_seconds(sticky, min_interval_seconds=20) == 0.0

    await sticky_service.record_post(db, GUILD, CHANNEL, message_id=100, expected_last_message_id=None)
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    wait = sticky_service.next_wait_seconds(sticky, min_interval_seconds=20)
    assert 0 < wait <= 20

    old = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    sticky.last_posted_at = old
    assert sticky_service.next_wait_seconds(sticky, min_interval_seconds=20) == 0.0
    sticky.last_posted_at = "こわれた値"
    assert sticky_service.next_wait_seconds(sticky, min_interval_seconds=20) == 0.0


def test_is_already_last_skips_when_the_sticky_is_the_latest_message():
    sticky = sticky_service.StickyMessage(guild_id=GUILD, channel_id=CHANNEL, last_message_id=50)
    assert sticky_service.is_already_last(sticky, latest_message_id=50)
    assert not sticky_service.is_already_last(sticky, latest_message_id=51)
    assert not sticky_service.is_already_last(sticky, latest_message_id=None)
    empty = sticky_service.StickyMessage(guild_id=GUILD, channel_id=CHANNEL)
    assert not sticky_service.is_already_last(empty, latest_message_id=50)


def test_should_track_skips_bots_webhooks_system_and_the_sticky_itself():
    config = sticky_service.StickyConfig(guild_id=GUILD, enabled=True)
    sticky = sticky_service.StickyMessage(guild_id=GUILD, channel_id=CHANNEL, last_message_id=50)

    def track(**overrides):
        values = {"is_bot": False, "is_webhook": False, "is_system": False, "message_id": 51}
        values.update(overrides)
        return sticky_service.should_track(config, sticky, **values)

    assert track() is True
    # 機能が OFF・未登録・一時停止なら対象外。
    assert (
        sticky_service.should_track(
            sticky_service.StickyConfig(guild_id=GUILD),
            sticky,
            is_bot=False,
            is_webhook=False,
            is_system=False,
            message_id=51,
        )
        is False
    )
    assert (
        sticky_service.should_track(config, None, is_bot=False, is_webhook=False, is_system=False, message_id=51)
        is False
    )
    paused = sticky_service.StickyMessage(guild_id=GUILD, channel_id=CHANNEL, paused=True)
    assert (
        sticky_service.should_track(config, paused, is_bot=False, is_webhook=False, is_system=False, message_id=51)
        is False
    )
    # Bot 自身のスティッキー投稿（および他の Bot・Webhook・システム）では動かない。
    assert track(is_bot=True) is False
    assert track(is_webhook=True) is False
    assert track(is_system=True) is False
    assert track(message_id=50) is False


def test_describe_change_is_japanese():
    assert sticky_service.describe_change("enabled", {"old": False, "new": True}) == "スティッキー機能: OFF → ON"
    assert sticky_service.describe_change("debounce_seconds", {"old": 5, "new": 8}) == "デバウンス: 5 秒 → 8 秒"
    assert sticky_service.describe_change("content", {"old": "abc", "new": "abcd"}) == "本文: 3 文字 → 4 文字"


# --------------------------------------------------------------------------- #
# Cog（メッセージ受信時の opt-in・Bot の除外）
# --------------------------------------------------------------------------- #
def _message(
    *,
    guild_id: int | None = GUILD,
    channel_id: int = CHANNEL,
    message_id: int = 1,
    is_bot: bool = False,
    is_system: bool = False,
    webhook_id: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        channel=SimpleNamespace(id=channel_id),
        author=SimpleNamespace(id=5, bot=is_bot),
        webhook_id=webhook_id,
        is_system=lambda: is_system,
    )


async def test_on_message_does_nothing_while_disabled(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    cog.forget_guild(GUILD)
    await cog.on_message(_message())
    assert cog._tasks == {}


async def test_on_message_schedules_only_active_stickies(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.upsert_sticky(db, GUILD, OTHER_CHANNEL, "本文 B")
    await sticky_service.set_paused(db, GUILD, OTHER_CHANNEL, paused=True)
    cog.forget_guild(GUILD)

    # 未登録のチャンネル・DM では予約しない。
    await cog.on_message(_message(channel_id=999))
    await cog.on_message(_message(guild_id=None))
    assert cog._tasks == {}

    # Bot・Webhook・システムメッセージ、スティッキー自身の投稿では予約しない。
    await cog.on_message(_message(is_bot=True))
    await cog.on_message(_message(webhook_id=88))
    await cog.on_message(_message(is_system=True))
    assert cog._tasks == {}

    # 通常のメッセージでは、有効なチャンネルだけデバウンスを予約する。
    await cog.on_message(_message())
    assert set(cog._tasks) == {CHANNEL}
    task = cog._tasks[CHANNEL]
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_on_message_ignores_the_sticky_message_itself(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(db, GUILD, CHANNEL, message_id=42, expected_last_message_id=None)
    cog.forget_guild(GUILD)
    await cog.on_message(_message(message_id=42, is_bot=False))
    # 本文が貼り直し対象の 1 件そのものなら再帰しない（Bot 以外でも同じ ID は無視）。
    assert cog._tasks == {}


async def test_new_messages_replace_the_pending_debounce(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    cog.forget_guild(GUILD)
    await cog.on_message(_message(message_id=1))
    first = cog._tasks[CHANNEL]
    await cog.on_message(_message(message_id=2))
    second = cog._tasks[CHANNEL]
    assert first is not second
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert first.cancelled()
    second.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await second


async def test_cog_unload_cancels_pending_timers(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    cog.forget_guild(GUILD)
    await cog.on_message(_message())
    task = cog._tasks[CHANNEL]
    await cog.cog_unload()
    assert cog._tasks == {}
    assert task.cancelled() or task.done()


async def test_channel_delete_removes_the_sticky(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await cog.on_guild_channel_delete(SimpleNamespace(id=CHANNEL, guild=SimpleNamespace(id=GUILD)))
    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is None


# --------------------------------------------------------------------------- #
# メンション無効化（AST）
# --------------------------------------------------------------------------- #
def _name_of(node: ast.AST) -> str:
    """`discord.AllowedMentions.none` のような属性参照を文字列にする。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name_of(node.value)}.{node.attr}"
    return ""


def test_sticky_cog_always_sends_with_allowed_mentions_none():
    """スティッキーの送信・返信はすべて `AllowedMentions.none()` を明示している。"""
    sends: list[tuple[Path, ast.Call]] = []
    for path in sorted(STICKY_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        sends.extend(
            (path, node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "send"
        )
    assert sends, "cogs/sticky/ に送信処理が見つかりません"
    for path, call in sends:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
        mentions = keywords.get("allowed_mentions")
        assert mentions is not None, f"allowed_mentions がない送信: {path.name} 行 {call.lineno}"
        assert isinstance(mentions, ast.Call), f"allowed_mentions が呼び出しでない: {path.name} 行 {call.lineno}"
        assert _name_of(mentions.func) == "discord.AllowedMentions.none", f"{path.name} 行 {call.lineno}"


def test_sticky_cog_documents_custom_ids_in_catalog():
    catalog = (ROOT / "cogs" / "README.md").read_text(encoding="utf-8")
    for path in sorted(STICKY_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for custom_id in set(re.findall(r'custom_id="([^"]+)"', source)):
            assert f"`{custom_id}`" in catalog, custom_id


# --------------------------------------------------------------------------- #
# 貼り直しの流れ（送信・削除・間隔の下限）
# --------------------------------------------------------------------------- #
class _FakeChannel:
    """`_post()` が使う最小限のチャンネル（送信・削除・権限・最新メッセージ）。"""

    def __init__(
        self,
        channel_id: int = CHANNEL,
        *,
        last_message_id: int | None = None,
        can_send: bool = True,
        can_embed: bool = True,
        can_manage: bool = True,
        can_read_history: bool = True,
        delete_error: Exception | None = None,
        send_error: Exception | None = None,
        sent_delete_error: Exception | None = None,
    ) -> None:
        self.id = channel_id
        self.last_message_id = last_message_id
        self.sent: list[dict] = []
        self.deleted: list[int] = []
        self._can_send = can_send
        self._can_embed = can_embed
        self._can_manage = can_manage
        self._can_read_history = can_read_history
        self._delete_error = delete_error
        self._send_error = send_error
        self._sent_delete_error = sent_delete_error
        self._next_id = 5000

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def permissions_for(self, member) -> SimpleNamespace:
        return SimpleNamespace(
            send_messages=self._can_send,
            embed_links=self._can_embed,
            manage_messages=self._can_manage,
            read_message_history=self._can_read_history,
        )

    def get_partial_message(self, message_id: int) -> SimpleNamespace:
        async def delete() -> None:
            if self._delete_error is not None:
                raise self._delete_error
            self.deleted.append(message_id)

        return SimpleNamespace(id=message_id, delete=delete)

    async def send(self, content: str | None = None, *, embed=None, allowed_mentions=None) -> SimpleNamespace:
        if self._send_error is not None:
            raise self._send_error
        self.sent.append({"content": content, "embed": embed, "allowed_mentions": allowed_mentions})
        self._next_id += 1
        message_id = self._next_id

        async def delete() -> None:
            if self._sent_delete_error is not None:
                raise self._sent_delete_error
            self.sent_deleted = getattr(self, "sent_deleted", [])
            self.sent_deleted.append(message_id)

        message = SimpleNamespace(id=message_id, delete=delete)
        self.last_message_id = message_id
        return message


def _fake_guild() -> SimpleNamespace:
    return SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: None)


def _no_mentions(mentions) -> bool:
    return mentions is not None and mentions.everyone is False and mentions.roles is False and mentions.users is False


async def test_post_sends_an_embed_without_mentions_and_records_the_id(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "固定の本文")
    channel = _FakeChannel()

    message = await cog._post(_fake_guild(), channel)

    assert message is not None
    # 本文は Embed の説明文に入れ、プレーンテキストでは送らない（SPEC 9.14）。
    assert channel.sent[0]["content"] is None
    embed = channel.sent[0]["embed"]
    assert embed.description == "固定の本文"
    assert embed.title == "📌 固定メッセージ"
    assert embed.footer.text == "このメッセージは常に最新の下に表示されます"
    assert _no_mentions(channel.sent[0]["allowed_mentions"])
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.last_message_id == message.id
    assert sticky.post_count == 1


async def test_post_deletes_the_previous_message_first(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        posted_at=datetime.now(UTC) - timedelta(seconds=120),
        expected_last_message_id=None,
    )
    channel = _FakeChannel(last_message_id=901)

    message = await cog._post(_fake_guild(), channel)

    assert channel.deleted == [900]
    assert message is not None
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.last_message_id == message.id
    assert sticky.post_count == 2


async def test_post_skips_when_the_sticky_is_already_the_latest(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    # 最短間隔を過ぎた状態にする（間隔待ちで終わらず、最新 ID の判定まで進む）。
    await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        posted_at=datetime.now(UTC) - timedelta(seconds=120),
        expected_last_message_id=None,
    )
    channel = _FakeChannel(last_message_id=900)

    assert await cog._post(_fake_guild(), channel) is None
    assert channel.sent == []
    assert channel.deleted == []


async def test_post_respects_the_minimum_interval(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True, min_interval_seconds=3600)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(db, GUILD, CHANNEL, message_id=900, expected_last_message_id=None)
    channel = _FakeChannel(last_message_id=901)

    # 直前に投稿したばかりなので貼り直さない（次の新着で再開する）。
    assert await cog._post(_fake_guild(), channel) is None
    assert channel.sent == []


async def test_post_does_not_duplicate_when_the_old_message_cannot_be_deleted(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        posted_at=datetime.now(UTC) - timedelta(seconds=120),
        expected_last_message_id=None,
    )
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    channel = _FakeChannel(last_message_id=901, delete_error=forbidden)

    # 古い 1 件を消せないときは、重複を避けるために投稿しない。
    assert await cog._post(_fake_guild(), channel) is None
    assert channel.sent == []
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).last_message_id == 900


async def test_post_stops_before_deleting_when_embed_links_is_missing(bot, db):
    """Embed を送れないチャンネルでは、古い 1 件を消す前に自動停止する。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        posted_at=datetime.now(UTC) - timedelta(seconds=120),
        expected_last_message_id=None,
    )
    channel = _FakeChannel(last_message_id=901, can_embed=False)

    assert await cog._post(_fake_guild(), channel) is None
    assert channel.deleted == []
    assert channel.sent == []
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.paused is True
    assert sticky.paused_reason and "リンクの埋め込み" in sticky.paused_reason


async def test_post_skips_when_send_permission_is_missing(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    channel = _FakeChannel(can_send=False)

    assert await cog._post(_fake_guild(), channel) is None
    assert channel.sent == []


async def test_debounce_waits_before_posting(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True, debounce_seconds=1)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    cog.forget_guild(GUILD)
    channel = _FakeChannel()

    started = time.monotonic()
    await cog._debounce_and_post(_fake_guild(), channel)
    elapsed = time.monotonic() - started

    assert elapsed >= 1.0
    assert len(channel.sent) == 1


async def test_debounce_does_nothing_while_disabled(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    cog.forget_guild(GUILD)
    channel = _FakeChannel()

    await cog._debounce_and_post(_fake_guild(), channel)

    assert channel.sent == []


# --------------------------------------------------------------------------- #
# チャンネル削除・権限喪失で自動的に止まる
# --------------------------------------------------------------------------- #
async def test_set_paused_records_and_clears_the_reason(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.set_paused(db, GUILD, CHANNEL, paused=True, reason="権限がないため自動停止")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.paused is True
    assert sticky.paused_reason == "権限がないため自動停止"

    await sticky_service.set_paused(db, GUILD, CHANNEL, paused=False)
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.paused is False
    assert sticky.paused_reason is None


async def test_permission_loss_on_delete_auto_pauses_the_sticky(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        posted_at=datetime.now(UTC) - timedelta(seconds=120),
        expected_last_message_id=None,
    )
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    channel = _FakeChannel(last_message_id=901, delete_error=forbidden)

    assert await cog._post(_fake_guild(), channel) is None
    assert channel.sent == []
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.paused is True
    assert sticky.paused_reason and "メッセージの管理" in sticky.paused_reason
    # 自動停止したチャンネルでは、新着が来ても予約しない（再試行ループを止める）。
    # キャッシュは自動停止の側で無効化されるので、ここでは触らずに確かめる。
    await cog.on_message(_message())
    assert cog._tasks == {}


async def test_permission_loss_on_send_auto_pauses_the_sticky(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    channel = _FakeChannel(send_error=forbidden)

    assert await cog._post(_fake_guild(), channel) is None
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.paused is True
    assert sticky.paused_reason and "送信する権限" in sticky.paused_reason


async def test_missing_channel_removes_the_registration(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    # チャンネルが消えている（guild.get_channel が None）。
    channel = _FakeChannel(
        send_error=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")
    )

    assert await cog._post(_fake_guild(), channel) is None
    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is None


async def test_temporary_not_found_keeps_the_registration(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    channel = _FakeChannel(
        send_error=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
    )
    guild = _fake_guild()
    guild.get_channel = lambda channel_id: channel  # チャンネル自体は存在する

    assert await cog._post(guild, channel) is None
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky is not None
    assert sticky.paused is False


def test_post_channel_problem_reports_missing_permissions(bot):
    cog = bot.get_cog("Sticky")
    channel = _FakeChannel()
    assert cog._post_channel_problem(SimpleNamespace(me=None), channel) is not None
    guild = SimpleNamespace(me=SimpleNamespace(id=1))
    assert cog._post_channel_problem(guild, channel) is None
    assert "送る権限" in cog._post_channel_problem(guild, _FakeChannel(can_send=False))
    assert "メッセージの管理" in cog._post_channel_problem(guild, _FakeChannel(can_manage=False))


# --------------------------------------------------------------------------- #
# 本文の更新（force）・登録の世代
# --------------------------------------------------------------------------- #
async def test_force_republishes_updated_content(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "旧本文")
    await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        posted_at=datetime.now(UTC) - timedelta(seconds=120),
        expected_last_message_id=None,
    )
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "新本文")
    channel = _FakeChannel(last_message_id=900)

    # 通常の新着と同じ扱いでは、最新が自分なので何もしない。
    assert await cog._post(_fake_guild(), channel) is None
    assert channel.sent == []

    # 本文を更新した直後は force で貼り直す（古い本文を残さない）。
    message = await cog._post(_fake_guild(), channel, force=True)
    assert channel.deleted == [900]
    assert message is not None
    assert channel.sent[0]["embed"].description == "新本文"


async def test_remove_requires_the_confirmed_registration(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    # 確認を出したあとに作り直された登録は消さない。
    assert await sticky_service.remove_sticky(db, GUILD, CHANNEL, expected_created_at="ちがう世代") is None
    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is not None
    removed = await sticky_service.remove_sticky(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    assert removed is not None


async def test_record_post_rejects_a_recreated_registration(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "旧世代")
    first = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    await sticky_service.remove_sticky(db, GUILD, CHANNEL)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "新世代")
    second = await sticky_service.get_sticky(db, GUILD, CHANNEL)

    # 作り直された登録（last_message_id は NULL）に、古い世代の投稿 ID は記録しない。
    assert not await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        expected_last_message_id=None,
        expected_created_at=first.created_at,
    )
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).last_message_id is None
    assert await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=901,
        expected_last_message_id=None,
        expected_created_at=second.created_at,
    )


async def test_post_discards_the_message_when_recording_fails(bot, db, monkeypatch):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    channel = _FakeChannel()

    async def boom(*args, **kwargs):
        raise RuntimeError("書き込みに失敗しました")

    monkeypatch.setattr(sticky_service, "record_post", boom)

    assert await cog._post(_fake_guild(), channel) is None
    # 記録できなかった 1 件は残さない（古い 1 件を消したあとの二重を防ぐ）。
    assert len(channel.sent_deleted) == 1
    assert channel.sent_deleted[0] == 5001  # send() で発行したメッセージの ID
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).last_message_id is None


async def test_force_intent_survives_a_replacement(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "旧本文")
    await sticky_service.record_post(
        db,
        GUILD,
        CHANNEL,
        message_id=900,
        posted_at=datetime.now(UTC) - timedelta(seconds=120),
        expected_last_message_id=None,
    )
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "新本文")
    channel = _FakeChannel(last_message_id=900)
    cog.forget_guild(GUILD)

    # 本文更新の強制予約を、通常の新着の予約が置き換えても意図は残る。
    cog._schedule(_fake_guild(), channel, debounce=False, force=True)
    cog._schedule(_fake_guild(), channel, debounce=False)
    assert CHANNEL in cog._force_channels

    task = cog._tasks[CHANNEL]
    await asyncio.wait_for(task, timeout=5)
    assert channel.deleted == [900]
    assert channel.sent[0]["embed"].description == "新本文"
    assert CHANNEL not in cog._force_channels


async def test_undelatable_unrecorded_message_auto_pauses(bot, db, monkeypatch):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    channel = _FakeChannel(sent_delete_error=forbidden)

    async def boom(*args, **kwargs):
        raise RuntimeError("書き込みに失敗しました")

    monkeypatch.setattr(sticky_service, "record_post", boom)

    assert await cog._post(_fake_guild(), channel) is None
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.paused is True
    assert sticky.paused_reason and "5001" in sticky.paused_reason


async def test_active_claim_keeps_another_owners_protection(db):
    from services import view_state

    view_state.mark_active(db, 42, token="A")
    view_state.mark_active(db, 42, token="B")
    # 先に取得していた A が終わっても、B の保護は外さない。
    view_state.unmark_active(db, 42, token="A")
    assert 42 in db.active_claims
    view_state.unmark_active(db, 42, token="B")
    assert 42 not in db.active_claims


# --------------------------------------------------------------------------- #
# 送信途中で止まった投稿の照合（pending_since）
# --------------------------------------------------------------------------- #
class _HistoryChannel(_FakeChannel):
    """`history()` で直近のメッセージを返すチャンネル（`after` も受ける）。"""

    def __init__(self, messages: list, *, history_error: Exception | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._messages = messages
        self._history_error = history_error
        self.history_calls: list[dict] = []

    def history(self, limit: int = 10, **kwargs):
        self.history_calls.append({"limit": limit, **kwargs})
        if self._history_error is not None:

            async def failing():
                raise self._history_error
                yield  # pragma: no cover

            return failing()
        after = kwargs.get("after")

        async def iterate():
            for message in self._messages:
                if after is not None and message.created_at < after:
                    continue
                yield message

        return iterate()


class _FakeTextChannel(discord.TextChannel):
    """`isinstance(channel, discord.TextChannel)` を通す最小限のテスト用チャンネル。"""

    def __init__(self, channel_id: int = CHANNEL, *, can_send: bool = True, can_manage: bool = True) -> None:
        self.id = channel_id
        self._can_send = can_send
        self._can_manage = can_manage

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def permissions_for(self, member) -> SimpleNamespace:
        return SimpleNamespace(send_messages=self._can_send, embed_links=True, manage_messages=self._can_manage)


class _Ctx:
    """コマンドのテストに必要な範囲だけの `commands.Context`。"""

    def __init__(self, guild, channel, *, author_id: int = 7) -> None:
        self.guild = guild
        self.channel = channel
        self.author = SimpleNamespace(id=author_id)
        self.interaction = None
        self.sent: list[discord.Embed] = []

    async def send(self, embed=None, **kwargs) -> None:
        self.sent.append(embed)


@contextlib.contextmanager
def _patched_guild(cog, guild, *, bot_user_id: int = 1):
    """`bot.get_guild()` と `bot.user` をテスト用のギルドに差し替える。"""
    original = cog.bot.get_guild
    cog.bot.get_guild = lambda guild_id: guild
    try:
        with patch.object(type(cog.bot), "user", new_callable=PropertyMock) as user:
            user.return_value = SimpleNamespace(id=bot_user_id)
            yield
    finally:
        cog.bot.get_guild = original


def _bot_message(message_id: int, content: str = "本文", *, seconds_ago: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        author=SimpleNamespace(id=1),
        content=content,
        created_at=datetime.now(UTC) - timedelta(seconds=seconds_ago),
    )


def _bot_embed_message(message_id: int, text: str, *, seconds_ago: int = 0) -> SimpleNamespace:
    """Embed だけで貼られたスティッキー（Embed 化後の投稿）。"""
    return SimpleNamespace(
        id=message_id,
        author=SimpleNamespace(id=1),
        content="",
        embeds=[SimpleNamespace(description=text, title="📌 固定メッセージ")],
        created_at=datetime.now(UTC) - timedelta(seconds=seconds_ago),
    )


async def test_record_post_clears_pending_and_keeps_updated_at(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    before = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=before.created_at)
    sending = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sending.pending_since is not None
    assert await sticky_service.record_post(db, GUILD, CHANNEL, message_id=900, expected_last_message_id=None)
    after = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert after.pending_since is None
    # 自動の貼り直しは「誰がいつ変えたか」を動かさない。
    assert after.updated_at == before.updated_at


async def test_begin_send_respects_pause_and_generation(db):
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert not await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at="ちがう世代")
    await sticky_service.set_paused(db, GUILD, CHANNEL, paused=True)
    assert not await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)


async def test_post_clears_the_sending_mark_when_the_send_fails(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    channel = _FakeChannel(send_error=forbidden)

    assert await cog._post(_fake_guild(), channel) is None
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.pending_since is None
    assert sticky.paused is True


async def test_reconcile_adopts_the_message_posted_before_the_stop(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    # 送信は成功したが、記録の前にプロセスが止まった状態を作る。
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    channel = _HistoryChannel([_bot_message(700)])
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)
    with patch.object(type(bot), "user", new_callable=PropertyMock) as user:
        user.return_value = SimpleNamespace(id=1)
        cog.bot.get_guild = lambda guild_id: guild
        try:
            await cog._reconcile_sending()
        finally:
            del cog.bot.get_guild

    adopted = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert adopted.last_message_id == 700
    assert adopted.pending_since is None
    assert adopted.post_count == 1
    assert await sticky_service.pending_channels(db) == []


async def test_reconcile_adopts_an_embed_only_post(bot, db):
    """Embed 化後の投稿（本文が空で Embed にだけ本文がある）も照合して引き継ぐ。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, content="本文", expected_created_at=sticky.created_at)
    channel = _HistoryChannel([_bot_embed_message(701, "本文")])
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)
    with patch.object(type(bot), "user", new_callable=PropertyMock) as user:
        user.return_value = SimpleNamespace(id=1)
        cog.bot.get_guild = lambda guild_id: guild
        try:
            await cog._reconcile_sending()
        finally:
            del cog.bot.get_guild

    adopted = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert adopted.last_message_id == 701
    assert adopted.pending_since is None


def test_message_matches_accepts_content_and_embed_descriptions():
    """照合は本文（旧仕様）と Embed の説明文（Embed 化後）のどちらでも一致を認める。"""
    from cogs.sticky import message_matches

    assert message_matches(_bot_message(1, "本文"), "本文") is True
    assert message_matches(_bot_embed_message(2, " Embedded 本文 "), "Embedded 本文") is True
    # 本文が別でも、Embed の説明文が一致していれば貼ったスティッキーとして扱う。
    sticky_like = SimpleNamespace(
        content="別の文", embeds=[SimpleNamespace(description="本文", title="📌 固定メッセージ", footer=None)]
    )
    assert message_matches(sticky_like, "本文") is True
    assert message_matches(SimpleNamespace(content="", embeds=[]), "本文") is False
    # 同じ Bot の別の Embed 投稿（`/embed` のお知らせなど）は、本文が同じでも引き継がない。
    news = SimpleNamespace(
        content="", embeds=[SimpleNamespace(description="本文", title="お知らせ", footer=SimpleNamespace(text=""))]
    )
    assert message_matches(news, "本文") is False


async def test_reconcile_clears_the_mark_when_no_message_matches(bot, db):
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    channel = _HistoryChannel([_bot_message(700, "ちがう本文")])
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)
    with patch.object(type(bot), "user", new_callable=PropertyMock) as user:
        user.return_value = SimpleNamespace(id=1)
        cog.bot.get_guild = lambda guild_id: guild
        try:
            await cog._reconcile_sending()
        finally:
            del cog.bot.get_guild

    cleared = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert cleared.last_message_id is None
    assert cleared.pending_since is None


async def test_reconcile_finds_the_message_beyond_the_recent_ten(bot, db):
    """停止中に新着が 10 件以上あっても、印より後の自分の投稿を見つけて引き継ぐ。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    # 自分の投稿（少し前）のあとに、ほかの人の新着が 15 件並ぶ。
    messages = [_bot_message(800 + index, "新着") for index in range(15)] + [_bot_message(700, "本文", seconds_ago=30)]
    channel = _HistoryChannel(messages)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._reconcile_channel(GUILD, CHANNEL) is True

    adopted = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert adopted.last_message_id == 700
    assert adopted.pending_since is None


async def test_reconcile_keeps_the_mark_when_history_fails(bot, db):
    """履歴を取れないときは印を残す（投稿 ID を復旧できるまで貼り直さない）。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    channel = _HistoryChannel([], history_error=error)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._reconcile_channel(GUILD, CHANNEL) is False

    kept = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert kept.pending_since is not None
    assert kept.last_message_id is None


async def test_post_waits_until_the_pending_send_is_reconciled(bot, db):
    """未確定の送信が残っていて照合できない間は、新しい投稿をしない（二重を防ぐ）。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    channel = _HistoryChannel([], history_error=error)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._post(guild, channel) is None

    assert channel.sent == []
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).pending_since is not None


async def test_post_reconciles_a_pending_mark_before_posting(bot, db):
    """未確定の送信が見つかったら引き継ぎ、同じ本文を貼り直さない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    channel = _HistoryChannel([_bot_message(700)], last_message_id=700)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._post(guild, channel) is None

    assert channel.sent == []
    adopted = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert adopted.last_message_id == 700
    assert adopted.pending_since is None


async def test_resume_schedules_a_forced_republish(bot, db, monkeypatch):
    """/sticky resume は最新メッセージが自分でも貼り直す（一時停止中の本文変更を反映）。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.set_paused(db, GUILD, CHANNEL, paused=True)
    channel = _FakeTextChannel()
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)
    ctx = _Ctx(guild, channel)
    scheduled: list[dict] = []
    monkeypatch.setattr(cog, "_schedule", lambda guild, channel, **kwargs: scheduled.append((guild, channel, kwargs)))

    await cog._set_paused(ctx, channel, paused=False)

    assert len(scheduled) == 1
    assert scheduled[0][2] == {"debounce": False, "force": True}
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).paused is False


async def test_resume_ignores_a_channel_that_is_not_paused(bot, db, monkeypatch):
    """再開の対象は「登録済みかつ一時停止中」だけ（未登録・再開済みは理由も表示しない）。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    channel = _FakeTextChannel()
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)
    ctx = _Ctx(guild, channel)
    scheduled: list[dict] = []
    monkeypatch.setattr(cog, "_schedule", lambda guild, channel, **kwargs: scheduled.append((guild, channel, kwargs)))

    await cog._set_paused(ctx, channel, paused=False)

    assert scheduled == []
    assert ctx.sent and "変更はありません" in (ctx.sent[0].title or "")


class _ReloadedSticky:
    """再読み込み後の Cog を模した別クラス（旧 View から委譲できることの確認用）。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def delete_sticky(self, guild_id, channel_id, *, actor_id=None, **kwargs):
        self.calls.append((guild_id, channel_id, actor_id, kwargs))
        return True


async def test_confirm_delegates_to_the_currently_loaded_cog(bot, db):
    """再読み込み前の View でも、クラスが違う現在の Cog に削除を委譲できる。"""
    from cogs.sticky import StickyRemoveView
    from services import view_state

    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    message_id = 4242
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD,
        kind="sticky_remove",
        payload={"channel_id": CHANNEL, "created_at": sticky.created_at},
    )
    state = await view_state.claim(db, message_id, "sticky_remove")
    assert state is not None

    reloaded = _ReloadedSticky()
    replies: list[discord.Embed] = []

    async def followup_send(embed=None, **kwargs):
        replies.append(embed)

    async def edit_original_response(embed=None, **kwargs):
        replies.append(embed)

    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD),
        message=SimpleNamespace(id=message_id),
        user=SimpleNamespace(id=7),
        client=SimpleNamespace(get_cog=lambda name: reloaded),
        followup=SimpleNamespace(send=followup_send),
        edit_original_response=edit_original_response,
    )
    view = StickyRemoveView(cog)

    await view._delete(interaction, db, state)

    assert len(reloaded.calls) == 1
    assert reloaded.calls[0][:3] == (GUILD, CHANNEL, 7)
    assert reloaded.calls[0][3]["expected_created_at"] == sticky.created_at
    assert replies and "削除しました" in (replies[-1].title or "")


async def test_finish_state_marks_the_confirmation_done_when_delete_fails(bot, db, monkeypatch):
    """確認行を消せなくても `executing` のまま残さず、再起動時の「結果不明」にしない。"""
    from cogs.sticky import StickyRemoveView
    from services import view_state

    cog = bot.get_cog("Sticky")
    view = StickyRemoveView(cog)
    message_id = 4343
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD,
        kind="sticky_remove",
        payload={"channel_id": CHANNEL},
    )
    assert await view_state.claim(db, message_id, "sticky_remove") is not None

    async def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(view_state, "delete", boom)

    # 終了状態にできたので、後始末としては成功として扱う。
    assert await view._finish_state(db, message_id) is True
    assert await view_state.recover_interrupted(db) == 0
    state = await view_state.get(db, message_id)
    assert view_state.status_of(state) == view_state.STATUS_CANCELED
    # 再実行の対象にも戻らない。
    assert await view_state.claim(db, message_id, "sticky_remove") is None


async def test_disable_does_not_cancel_a_reservation_made_while_waiting(bot, db, monkeypatch):
    """OFF の待機中に始まった ON は、直列化されて OFF の取消に巻き込まれない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    channel = _FakeTextChannel()
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)
    ctx = _Ctx(guild, channel)

    waiting = asyncio.Event()
    release = asyncio.Event()

    async def fake_wait(guild_id):
        # disable が「進行中の貼り直しを待つ」地点に来たことを知らせる。
        waiting.set()
        await release.wait()

    monkeypatch.setattr(cog, "_wait_guild_posts", fake_wait)
    saves: list[bool] = []
    original_save_config = sticky_service.save_config

    async def recording_save_config(db_, guild_id, **fields):
        if "enabled" in fields:
            saves.append(bool(fields["enabled"]))
        return await original_save_config(db_, guild_id, **fields)

    monkeypatch.setattr(sticky_service, "save_config", recording_save_config)
    scheduled: list[dict] = []
    monkeypatch.setattr(cog, "_schedule", lambda guild, channel, **kwargs: scheduled.append(kwargs))

    disable = asyncio.create_task(cog.disable_command(ctx))
    await asyncio.wait_for(waiting.wait(), timeout=5)
    # OFF は保存済みで、まだ待っている。
    assert saves == [False]
    assert (await sticky_service.get_config(db, GUILD)).enabled is False

    enable = asyncio.create_task(cog.enable_command(ctx))
    # ON がロックを要求して進めないことを確かめる（OFF の処理が終わるまで ON は保存しない）。
    for _ in range(5):
        await asyncio.sleep(0)
    assert saves == [False]
    assert (await sticky_service.get_config(db, GUILD)).enabled is False

    release.set()
    await asyncio.wait_for(disable, timeout=5)
    await asyncio.wait_for(enable, timeout=5)

    assert saves == [False, True]
    assert (await sticky_service.get_config(db, GUILD)).enabled is True
    # ON が作った予約は取り消されず、強制の意図も残っている。
    assert scheduled and scheduled[-1].get("force") is True


async def test_reconcile_matches_the_content_sent_before_the_stop(bot, db):
    """送信後に本文が変わっていても、送信時の本文で照合して投稿を引き継ぐ。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "旧本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, content="旧本文", expected_created_at=sticky.created_at)
    # 送信のあと（記録の前）に本文を変えた。
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "新本文")
    channel = _HistoryChannel([_bot_message(700, "旧本文")])
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._reconcile_channel(GUILD, CHANNEL) is True

    adopted = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert adopted.last_message_id == 700
    assert adopted.pending_since is None
    assert adopted.content == "新本文"


async def test_reconcile_keeps_the_mark_without_history_permission(bot, db):
    """履歴の閲覧権限が無いと履歴は空で返る。「投稿なし」と取り違えない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    channel = _HistoryChannel([], can_read_history=False)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._reconcile_channel(GUILD, CHANNEL) is False

    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).pending_since is not None


async def test_reconcile_keeps_the_mark_when_the_history_is_truncated(bot, db):
    """上限（200 件）を超えて遡る必要があるときは、印を残して貼り直しを止める。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    # 200 件の中に自分の投稿らしきものが 1 件あっても、見きれていない以上は引き継がない。
    messages = [_bot_message(800 + index, "新着") for index in range(199)] + [_bot_message(700)]
    messages += [_bot_message(999)]
    channel = _HistoryChannel(messages)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._reconcile_channel(GUILD, CHANNEL) is False

    kept = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert kept.last_message_id is None
    assert kept.pending_since is not None
    # 削除確認には「見つからなかった」ではなく「特定できなかった」と伝える。
    assert "200" in cog._reconcile_notes[CHANNEL]


async def test_post_waits_for_the_interval_after_adopting(bot, db):
    """引き継いだ投稿がさっきのものなら、最短間隔を空けるまで貼り直さない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True, min_interval_seconds=3600)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    channel = _HistoryChannel([_bot_message(700, seconds_ago=5)])
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._post(guild, channel, force=True) is None

    assert channel.sent == []
    adopted = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert adopted.last_message_id == 700
    assert adopted.pending_since is None


async def test_remove_refuses_while_the_send_is_unresolved(bot, db):
    """送信途中の投稿を照合できない間は、登録を消さない（孤児の投稿を残さない）。"""
    from cogs.sticky import SendingUnresolved

    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    channel = _HistoryChannel([], history_error=error)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild), pytest.raises(SendingUnresolved):
        await cog.delete_sticky(GUILD, CHANNEL, actor_id=7, actor_name="管理者")

    kept = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert kept is not None
    assert kept.pending_since is not None


def test_schema_v15_adds_pending_content():
    """v15 で送信時の本文（`pending_content`）を持てる。"""
    assert database_module.SCHEMA_VERSION >= 15
    versions = dict(database_module.MIGRATIONS)
    assert "pending_content" in versions[15]


async def test_post_keeps_the_mark_when_the_send_result_is_unclear(bot, db):
    """5xx など「届いたか分からない」失敗では印を残し、次に照合してから貼る。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    channel = _FakeChannel(send_error=error)

    assert await cog._post(_fake_guild(), channel) is None
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert sticky.pending_since is not None
    assert sticky.pending_content == "本文"
    assert channel.sent == []


async def test_post_clears_the_mark_after_discarding_an_unrecorded_message(bot, db, monkeypatch):
    """記録できなかった 1 件を消せたら、送信の印も残さない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    channel = _FakeChannel()

    async def not_recorded(*args, **kwargs):
        return False

    monkeypatch.setattr(sticky_service, "record_post", not_recorded)

    assert await cog._post(_fake_guild(), channel) is None
    assert channel.sent_deleted
    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).pending_since is None


async def test_reconcile_keeps_the_mark_when_the_guild_is_not_cached(bot, db):
    """サーバーがキャッシュに無いだけで、印を消さない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)

    with _patched_guild(cog, None):
        assert await cog._reconcile_channel(GUILD, CHANNEL) is False

    assert (await sticky_service.get_sticky(db, GUILD, CHANNEL)).pending_since is not None


async def test_remove_deletes_via_partial_messageable_when_the_channel_is_uncached(bot, db, monkeypatch):
    """チャンネルがキャッシュに無くても、投稿 ID を失わずに消す。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    await sticky_service.record_post(db, GUILD, CHANNEL, message_id=900, expected_last_message_id=None)
    deleted: list[int] = []

    class _Messageable:
        def get_partial_message(self, message_id: int):
            async def delete() -> None:
                deleted.append(message_id)

            return SimpleNamespace(id=message_id, delete=delete)

    async def missing_channel(channel_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")

    guild = SimpleNamespace(
        id=GUILD,
        me=SimpleNamespace(id=1),
        get_channel=lambda channel_id: None,
        fetch_channel=missing_channel,
    )
    monkeypatch.setattr(cog.bot, "get_partial_messageable", lambda channel_id: _Messageable())
    monkeypatch.setattr(cog.bot, "get_guild", lambda guild_id: guild)

    assert await cog.delete_sticky(GUILD, CHANNEL, actor_id=7) is True
    assert deleted == [900]
    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is None


async def test_remove_force_clears_an_unresolved_marker(bot, db):
    """管理者が force を選んだときは、照合できなくても登録と印を消す。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    channel = _HistoryChannel([], history_error=error)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog.delete_sticky(GUILD, CHANNEL, actor_id=7, allow_unresolved=True) is True

    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is None


async def test_list_stays_within_the_embed_limit(bot, db, monkeypatch):
    """登録が上限まであり本文も長くても、Embed の合計文字数の上限を超えない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    for index in range(sticky_service.MAX_STICKIES_PER_GUILD):
        await sticky_service.upsert_sticky(db, GUILD, CHANNEL + index, "長い本文" * 40)
    channel = _FakeTextChannel()
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)
    ctx = _Ctx(guild, channel)
    monkeypatch.setattr(cog, "_slash", staticmethod(lambda ctx: True))

    # 25 件すべてが収まるときは、省略の案内を出さずに最後の 1 件まで表示する。
    await cog.list_command(ctx)
    embed = ctx.sent[0]
    assert len(embed) <= 6000
    assert len(embed.fields) == sticky_service.MAX_STICKIES_PER_GUILD
    assert all(field.name != "ほか" for field in embed.fields)

    # 予算が足りないときは、入るところまで表示して残りを件数で伝える。
    # 拡張機能として読み込まれた Cog のモジュール（sys.modules とは別の実体になりうる）を
    # 直接書き換える。`from cogs import sticky` では古いモジュールを掴むことがある。
    globals_ = cog.list_command.callback.__globals__
    monkeypatch.setitem(globals_, "LIST_EMBED_BUDGET", 800)
    ctx.sent.clear()
    await cog.list_command(ctx)
    limited = ctx.sent[0]
    assert len(limited) <= 6000
    assert any(field.name == "ほか" for field in limited.fields)


async def test_prune_removes_a_channel_deleted_while_offline(bot, db, monkeypatch):
    """オフライン中に消えたチャンネルの登録を、起動時に片付ける。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")

    async def missing_channel(channel_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")

    guild = SimpleNamespace(
        id=GUILD,
        me=SimpleNamespace(id=1),
        get_channel=lambda channel_id: None,
        fetch_channel=missing_channel,
    )
    monkeypatch.setattr(cog.bot, "get_guild", lambda guild_id: guild)

    await cog._prune_guild_missing_channels(guild)

    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is None


async def test_prune_keeps_a_channel_that_is_only_missing_from_the_cache(bot, db):
    """キャッシュに無いだけで存在するチャンネルは消さない。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")

    async def found_channel(channel_id):
        return _FakeTextChannel(channel_id)

    guild = SimpleNamespace(
        id=GUILD,
        me=SimpleNamespace(id=1),
        get_channel=lambda channel_id: None,
        fetch_channel=found_channel,
    )

    await cog._prune_guild_missing_channels(guild)

    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is not None


async def test_reconcile_does_not_guess_between_identical_messages(bot, db):
    """同じ本文の投稿が複数あるときは、取り違えないよう引き継がない（印を残す）。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, expected_created_at=sticky.created_at)
    channel = _HistoryChannel([_bot_message(701), _bot_message(700)])
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild):
        assert await cog._reconcile_channel(GUILD, CHANNEL) is False

    kept = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert kept.last_message_id is None
    assert kept.pending_since is not None
    # 削除確認には「見つからなかった」ではなく「特定できなかった」と伝える。
    assert "複数" in cog._reconcile_notes[CHANNEL]


async def test_prune_runs_for_a_disabled_guild(bot, db):
    """機能が OFF でも、消えたチャンネルの登録は片付ける（上限の枠を無駄に使わない）。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")

    async def missing_channel(channel_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")

    guild = SimpleNamespace(
        id=GUILD,
        me=SimpleNamespace(id=1),
        get_channel=lambda channel_id: None,
        fetch_channel=missing_channel,
    )

    await cog._prune_guild_missing_channels(guild)

    assert await sticky_service.get_sticky(db, GUILD, CHANNEL) is None


async def test_force_remove_keeps_the_marker_when_deletion_fails(bot, db, monkeypatch):
    """force でも、投稿を消せなかったときは印を残す（次の貼り直しで二重にしない）。"""
    cog = bot.get_cog("Sticky")
    await sticky_service.save_config(db, GUILD, enabled=True)
    await sticky_service.upsert_sticky(db, GUILD, CHANNEL, "本文")
    sticky = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert await sticky_service.begin_send(db, GUILD, CHANNEL, content="本文", expected_created_at=sticky.created_at)
    # 送信済みの投稿 ID がある状態にする（印も残したまま）。
    await db.write(
        "UPDATE sticky_messages SET last_message_id = ? WHERE guild_id = ? AND channel_id = ?",
        (900, GUILD, CHANNEL),
    )
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    channel = _FakeChannel(delete_error=forbidden)
    guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=1), get_channel=lambda channel_id: channel)

    with _patched_guild(cog, guild), pytest.raises(discord.Forbidden):
        await cog.delete_sticky(GUILD, CHANNEL, actor_id=7, allow_unresolved=True)

    kept = await sticky_service.get_sticky(db, GUILD, CHANNEL)
    assert kept is not None
    assert kept.pending_since is not None
    assert kept.pending_content == "本文"
