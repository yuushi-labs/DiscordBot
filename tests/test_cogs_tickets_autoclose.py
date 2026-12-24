"""チケット自動クローズ（無反応 N 時間で事前通知 → 猶予 M 時間後にクローズ）の Cog 側テスト。

- 既定 OFF（opt-in）では何もしない
- 活動（メッセージ）で最終活動時刻が更新され、事前通知が取り消される（Bot・Webhook は無視）
- 事前通知 → 猶予後の自動クローズ（会話ログ保存・監査ログ・チャンネル削除）
- チャンネル削除・権限不足・会話ログ取得失敗は安全にスキップして監査ログに残す（連投しない）
- `/ticket autoclose` の status / on / off / set とクランプ
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs.tickets import autoclose as autoclose_module
from cogs.tickets.autoclose import run_autoclose_pass, seed_known_channels
from services import dashboard, guild_settings
from services import tickets as ticket_service

GUILD = 700
CHANNEL_ID = 1400
LOG_CHANNEL = 1300
CREATOR = 5
STAFF = 7
BOT_ID = 999


def _at(hours: float = 0) -> datetime:
    return datetime(2026, 12, 24, 0, 0, tzinfo=UTC) + timedelta(hours=hours)


class FakeHistory:
    """`channel.history()` の非同期イテレータ（途中で失敗する版も作れる）。"""

    def __init__(self, messages: list[SimpleNamespace], *, error: Exception | None = None) -> None:
        self._messages = list(messages)
        self._error = error
        self._index = 0

    def __aiter__(self) -> FakeHistory:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self._index >= len(self._messages):
            if self._error is not None:
                error, self._error = self._error, None
                raise error
            raise StopAsyncIteration
        message = self._messages[self._index]
        self._index += 1
        return message


class FakeChannel(discord.TextChannel):
    """`discord.TextChannel` を継承した偽チャンネル（権限・送信・削除・履歴を記録する）。"""

    def __init__(
        self,
        channel_id: int,
        name: str,
        guild: FakeGuild,
        *,
        permissions: discord.Permissions | None = None,
        private: bool = True,
        messages: list[SimpleNamespace] | None = None,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.category_id = None
        self._permissions = permissions or discord.Permissions(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
            manage_channels=True,
            manage_messages=True,
        )
        self.private = private
        self.sent: list[dict[str, object]] = []
        self.deleted: list[str | None] = []
        self.messages = list(messages or [])
        self.history_error: Exception | None = None
        self.send_error: Exception | None = None
        self.delete_error: Exception | None = None

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.text

    @property
    def overwrites(self):  # type: ignore[override]
        return {}

    def permissions_for(self, target) -> discord.Permissions:  # type: ignore[override]
        if target is getattr(self.guild, "default_role", None):
            return discord.Permissions(
                view_channel=not self.private,
                send_messages=True,
                embed_links=True,
                read_message_history=True,
            )
        return self._permissions

    def history(self, limit: int = 50, oldest_first: bool = True) -> FakeHistory:
        return FakeHistory(self.messages[:limit], error=self.history_error)

    async def send(self, **kwargs) -> SimpleNamespace:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(kwargs)
        return SimpleNamespace(id=len(self.sent))

    async def delete(self, reason: str | None = None) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(reason)


class FakeGuild:
    """自動クローズの処理が必要とするサーバーの偽物。"""

    def __init__(self, guild_id: int = GUILD) -> None:
        self.id = guild_id
        self.name = "テストサーバー"
        self.default_role = SimpleNamespace(id=guild_id)
        self.me = SimpleNamespace(id=BOT_ID)
        self.owner = None
        self.members: list[object] = []
        self.channels: dict[int, object] = {}
        self.fetched: dict[int, object] = {}

    def get_channel(self, channel_id: int | None):
        if channel_id is None:
            return None
        return self.channels.get(int(channel_id))

    async def fetch_channel(self, channel_id: int):
        channel_id = int(channel_id)
        if channel_id in self.fetched:
            value = self.fetched[channel_id]
            if isinstance(value, Exception):
                raise value
            return value
        channel = self.channels.get(channel_id)
        if channel is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown channel")
        return channel

    def get_member(self, member_id: int):
        return None


def _history_message(author_id: int, name: str, content: str) -> SimpleNamespace:
    return SimpleNamespace(
        author=SimpleNamespace(id=author_id, display_name=name),
        created_at=datetime(2026, 12, 24, 0, 30, tzinfo=UTC),
        content=content,
        attachments=[],
    )


def _message(
    guild: FakeGuild,
    channel: FakeChannel,
    *,
    author_id: int = CREATOR,
    bot: bool = False,
    webhook_id: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        author=SimpleNamespace(id=author_id, bot=bot, display_name="作成者"),
        webhook_id=webhook_id,
        content="続けます",
    )


def _embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


@pytest.fixture
def world(bot, db, monkeypatch):
    guild = FakeGuild()
    channel = FakeChannel(
        CHANNEL_ID,
        "ticket-0001-creator",
        guild,
        messages=[_history_message(CREATOR, "作成者", "ログインできません")],
    )
    log_channel = FakeChannel(LOG_CHANNEL, "mod-log", guild, private=True)
    guild.channels = {CHANNEL_ID: channel, LOG_CHANNEL: log_channel}
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if int(guild_id) == GUILD else None)
    bot._connection.user = SimpleNamespace(id=BOT_ID)
    cog = bot.get_cog("Tickets")
    assert cog is not None
    cog._ticket_channel_ids.clear()
    cog._ticket_channel_cache_overflow = False
    cog._autoclose_skip_audited.clear()
    return SimpleNamespace(guild=guild, channel=channel, log=log_channel, cog=cog)


async def _open(db, *, channel_id: int = CHANNEL_ID, user_id: int = CREATOR) -> ticket_service.Ticket:
    ticket = await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=channel_id, user_id=user_id)
    assert ticket is not None
    return ticket


async def _pin_activity(db, hours: float = 0, *, channel_id: int = CHANNEL_ID) -> str:
    value = _at(hours).isoformat()
    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id = ?", (value, channel_id))
    return value


# --------------------------------------------------------------------------- #
# 既定 OFF・基本フロー
# --------------------------------------------------------------------------- #
async def test_loop_does_nothing_when_autoclose_is_off(world, db):
    await _open(db)
    await _pin_activity(db, 0)
    await run_autoclose_pass(world.cog, now=_at(100))
    assert world.channel.sent == []
    assert world.channel.deleted == []
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"


async def test_warning_is_sent_after_inactivity_and_mentions_only_the_creator(world, db):
    await _open(db)
    baseline = await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=2, grace_hours=1)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)

    await run_autoclose_pass(world.cog, now=_at(1.5))
    assert world.channel.sent == []
    await run_autoclose_pass(world.cog, now=_at(2))

    assert len(world.channel.sent) == 1
    sent = world.channel.sent[0]
    assert "まもなく自動で閉じます" in _embed_text(sent["embed"])
    assert sent["content"] == f"<@{CREATOR}>"
    mentions = sent["allowed_mentions"]
    assert mentions.everyone is False
    assert mentions.roles is False
    assert [int(user.id) for user in mentions.users] == [CREATOR]
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None
    assert stored.autoclose_warned_at == _at(2).isoformat()
    assert stored.last_activity_at == baseline
    logs = await dashboard.list_logs(db, GUILD)
    assert any(log.action == "ticket.autoclose.warned" for log in logs)


async def test_message_activity_resets_warning_and_bot_messages_are_ignored(world, db):
    await _open(db)
    await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=2, grace_hours=1)
    await run_autoclose_pass(world.cog, now=_at(2))
    warned = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert warned is not None and warned.autoclose_warned_at == _at(2).isoformat()

    # Bot や Webhook の投稿（事前通知そのもの）では活動をリセットしない。
    await world.cog.on_message(_message(world.guild, world.channel, bot=True))
    await world.cog.on_message(_message(world.guild, world.channel, webhook_id=77))
    still = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert still is not None and still.autoclose_warned_at == _at(2).isoformat()

    # 作成者（またはスタッフ）のメッセージで最終活動時刻を更新し、事前通知を解除する。
    await world.cog.on_message(_message(world.guild, world.channel, author_id=CREATOR))
    touched = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert touched is not None
    assert touched.autoclose_warned_at is None
    assert touched.last_activity_at != _at(0).isoformat()
    # メッセージを受け取ったチャンネルは ID で覚えておく（名前が変わっても活動を拾う）。
    assert CHANNEL_ID in world.cog._ticket_channel_ids


async def test_grace_period_then_close_saves_transcript_deletes_channel_and_audits(world, db):
    await _open(db)
    await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=2, grace_hours=1)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)

    await run_autoclose_pass(world.cog, now=_at(2))
    assert len(world.channel.sent) == 1
    # 猶予時間（1 時間）の途中では閉じない。
    await run_autoclose_pass(world.cog, now=_at(2.5))
    assert world.channel.deleted == []
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"

    await run_autoclose_pass(world.cog, now=_at(3))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None
    assert stored.status == "closed"
    assert stored.closed_by == BOT_ID
    assert world.channel.deleted, "閉じたチケットのチャンネルを削除する"
    # 会話ログは非公開のログチャンネルへ 1 回だけ送る。
    assert len(world.log.sent) == 1
    log_sent = world.log.sent[0]
    assert "自動クローズ" in _embed_text(log_sent["embed"])
    assert log_sent["file"] is not None
    logs = await dashboard.list_logs(db, GUILD)
    closed_logs = [log for log in logs if log.action == "ticket.autoclose.closed"]
    assert len(closed_logs) == 1
    assert closed_logs[0].detail["channel_id"] == CHANNEL_ID
    # 終了後は何度回しても再処理しない。
    await run_autoclose_pass(world.cog, now=_at(10))
    assert len(world.log.sent) == 1
    assert len(world.channel.deleted) == 1


# --------------------------------------------------------------------------- #
# 安全側のスキップ（誤クローズ防止）
# --------------------------------------------------------------------------- #
async def test_deleted_channel_is_closed_in_db_and_audited_as_skipped(world, db):
    await _open(db)
    await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    world.guild.channels.pop(CHANNEL_ID)
    world.guild.fetched[CHANNEL_ID] = discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"), "unknown channel"
    )

    await run_autoclose_pass(world.cog, now=_at(2))

    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None
    assert stored.status == "closed"
    assert stored.closed_by is None
    logs = await dashboard.list_logs(db, GUILD)
    skips = [log for log in logs if log.action == "ticket.autoclose.skipped"]
    assert len(skips) == 1
    assert skips[0].detail["reason"] == "channel_missing"
    assert skips[0].detail["stage"] == "warn"


async def test_missing_permission_skips_without_closing_and_audits_only_once(world, db):
    await _open(db)
    await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    world.channel._permissions = discord.Permissions(view_channel=True, send_messages=False)

    await run_autoclose_pass(world.cog, now=_at(2))
    await run_autoclose_pass(world.cog, now=_at(2.5))

    assert world.channel.sent == []
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open" and stored.autoclose_warned_at is None
    logs = await dashboard.list_logs(db, GUILD)
    skips = [log for log in logs if log.action == "ticket.autoclose.skipped"]
    assert len(skips) == 1, "同じ対象・理由のスキップを毎周期で監査ログへ連投しない"
    assert skips[0].detail["reason"] == "missing_permission"
    assert "send_messages" in skips[0].detail["message"]


async def test_failed_transcript_keeps_ticket_open_and_channel_alive(world, db):
    await _open(db)
    baseline = await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    assert await ticket_service.mark_autoclose_warned(db, CHANNEL_ID, at=_at(1).isoformat(), expected_activity=baseline)
    world.channel.history_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing access")

    await run_autoclose_pass(world.cog, now=_at(3))

    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"
    assert world.channel.deleted == []
    assert world.log.sent == []
    logs = await dashboard.list_logs(db, GUILD)
    skips = [log for log in logs if log.action == "ticket.autoclose.skipped"]
    assert skips and skips[0].detail["reason"] == "transcript_failed"
    assert skips[0].detail["stage"] == "close"


async def test_close_permission_missing_skips_close_stage(world, db):
    await _open(db)
    baseline = await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    assert await ticket_service.mark_autoclose_warned(db, CHANNEL_ID, at=_at(1).isoformat(), expected_activity=baseline)
    world.channel._permissions = discord.Permissions(
        view_channel=True, send_messages=True, read_message_history=True, manage_channels=False
    )

    await run_autoclose_pass(world.cog, now=_at(3))

    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"
    assert world.channel.deleted == []
    logs = await dashboard.list_logs(db, GUILD)
    skips = [log for log in logs if log.action == "ticket.autoclose.skipped"]
    assert skips and skips[0].detail["reason"] == "missing_permission"
    assert "manage_channels" in skips[0].detail["message"]


async def test_warning_send_failure_keeps_ticket_open_and_audits_send_failed(world, db):
    await _open(db)
    await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    world.channel.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")

    await run_autoclose_pass(world.cog, now=_at(2))

    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open" and stored.autoclose_warned_at is None
    logs = await dashboard.list_logs(db, GUILD)
    skips = [log for log in logs if log.action == "ticket.autoclose.skipped"]
    assert skips and skips[0].detail["reason"] == "send_failed"


async def test_delete_failure_after_close_is_audited_and_ticket_stays_closed(world, db):
    await _open(db)
    baseline = await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    assert await ticket_service.mark_autoclose_warned(db, CHANNEL_ID, at=_at(1).isoformat(), expected_activity=baseline)
    world.channel.delete_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")

    await run_autoclose_pass(world.cog, now=_at(3))

    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "closed"
    assert stored.autoclose_state == "pending_delete"
    # 会話ログは保存済み（削除に失敗しても再送しない）。
    assert len(world.log.sent) == 1
    logs = await dashboard.list_logs(db, GUILD)
    skips = [log for log in logs if log.action == "ticket.autoclose.skipped"]
    assert skips and skips[0].detail["reason"] == "delete_failed"
    # しばらく（30 分）は再試行しない。
    world.channel.delete_error = None
    await run_autoclose_pass(world.cog, now=_at(3.25))
    assert world.channel.deleted == []
    # 再試行の時刻が来たら、会話ログを再送せずチャンネル削除だけ再試行する。
    await run_autoclose_pass(world.cog, now=_at(3.5))
    assert len(world.log.sent) == 1
    assert len(world.channel.deleted) == 1
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.autoclose_state == ""


async def test_guild_missing_or_not_text_channel_is_skipped_safely(world, db):
    await _open(db)
    await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    # サーバーが見つからない（Bot が退出済み）→ 閉じずにスキップ。
    world.guild.channels.pop(CHANNEL_ID)
    original_get_guild = world.cog.bot.get_guild
    world.cog.bot.get_guild = lambda guild_id: None  # type: ignore[method-assign]
    await run_autoclose_pass(world.cog, now=_at(2))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"

    # テキストチャンネルではない（種別違い）→ スキップ。
    world.cog.bot.get_guild = original_get_guild  # type: ignore[method-assign]
    world.guild.channels[CHANNEL_ID] = SimpleNamespace(id=CHANNEL_ID)
    await run_autoclose_pass(world.cog, now=_at(2.5))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"
    logs = await dashboard.list_logs(db, GUILD)
    reasons = [log.detail["reason"] for log in logs if log.action == "ticket.autoclose.skipped"]
    assert "guild_missing" in reasons
    assert "not_text_channel" in reasons


async def test_renamed_channel_activity_is_tracked_after_seed_from_db(world, db):
    """名前が変わったチケットチャンネルでも、再起動後に DB から復元して活動を拾う。"""
    await _open(db)
    await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=2, grace_hours=1)
    await run_autoclose_pass(world.cog, now=_at(2))
    warned = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert warned is not None and warned.autoclose_warned_at == _at(2).isoformat()

    # 再起動相当: メモリの ID を消してチャンネル名も変える。
    world.cog._ticket_channel_ids.clear()
    world.cog._ticket_channel_cache_overflow = False
    world.channel.name = "renamed-support"
    await seed_known_channels(world.cog)
    assert CHANNEL_ID in world.cog._ticket_channel_ids

    await world.cog.on_message(_message(world.guild, world.channel, author_id=CREATOR))
    touched = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert touched is not None
    assert touched.autoclose_warned_at is None
    assert touched.last_activity_at != _at(0).isoformat()


async def test_activity_during_transcript_collection_cancels_auto_close(world, db, monkeypatch):
    await _open(db)
    baseline = await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    assert await ticket_service.mark_autoclose_warned(db, CHANNEL_ID, at=_at(1).isoformat(), expected_activity=baseline)

    async def collect_then_reply(channel):
        await ticket_service.touch_activity(db, CHANNEL_ID, at=_at(3).isoformat())
        return [], True, False

    monkeypatch.setattr(autoclose_module, "_collect_messages", collect_then_reply)
    await run_autoclose_pass(world.cog, now=_at(3))

    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None
    assert stored.status == "open"
    assert stored.autoclose_warned_at is None
    assert stored.autoclose_state == ""
    assert world.channel.deleted == []


async def test_disable_during_transcript_collection_cancels_auto_close(world, db, monkeypatch):
    await _open(db)
    baseline = await _pin_activity(db, 0)
    await ticket_service.update_autoclose_settings(db, GUILD, enabled=True, inactivity_hours=1, grace_hours=1)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    assert await ticket_service.mark_autoclose_warned(db, CHANNEL_ID, at=_at(1).isoformat(), expected_activity=baseline)

    async def collect_then_disable(channel):
        await ticket_service.update_autoclose_settings(db, GUILD, enabled=False)
        return [], True, False

    monkeypatch.setattr(autoclose_module, "_collect_messages", collect_then_disable)
    await run_autoclose_pass(world.cog, now=_at(3))

    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None
    assert stored.status == "open"
    assert stored.autoclose_state == ""
    assert world.channel.deleted == []


# --------------------------------------------------------------------------- #
# `/ticket autoclose` コマンド
# --------------------------------------------------------------------------- #
async def test_autoclose_command_status_on_set_off_and_clamp(bot, db):
    cog = bot.get_cog("Tickets")
    assert cog is not None
    guild = SimpleNamespace(id=GUILD)

    class Author:
        id = STAFF
        name = "tester"

        def __str__(self) -> str:
            return "tester#1"

    def make_ctx():
        return SimpleNamespace(
            bot=bot,
            guild=guild,
            channel=None,
            author=Author(),
            reply=AsyncMock(),
            interaction=None,
        )

    status_ctx = make_ctx()
    await cog.autoclose.callback(cog, status_ctx, "status", None, None)
    text = _embed_text(status_ctx.reply.await_args.kwargs["embed"])
    assert "無効（既定 OFF）" in text
    assert "48 時間" in text and "24 時間" in text

    on_ctx = make_ctx()
    await cog.autoclose.callback(cog, on_ctx, "on", 0, 9999)
    text = _embed_text(on_ctx.reply.await_args.kwargs["embed"])
    assert "自動クローズの設定を保存しました" in text
    assert "1 時間" in text and "720 時間" in text
    assert "範囲に丸めました" in text
    stored = await ticket_service.get_autoclose_settings(db, GUILD)
    assert stored.enabled is True
    assert stored.inactivity_hours == 1
    assert stored.grace_hours == 720
    assert stored.revision == 1
    logs = await dashboard.list_logs(db, GUILD)
    assert any(log.action == "ticket.autoclose" and log.actor == "tester#1" for log in logs)

    # `set` は有効状態を変えずに時間だけ変える。
    set_ctx = make_ctx()
    await cog.autoclose.callback(cog, set_ctx, "set", 12, None)
    stored = await ticket_service.get_autoclose_settings(db, GUILD)
    assert stored.enabled is True
    assert stored.inactivity_hours == 12
    assert stored.grace_hours == 720
    assert stored.revision == 2

    off_ctx = make_ctx()
    await cog.autoclose.callback(cog, off_ctx, "off", None, None)
    stored = await ticket_service.get_autoclose_settings(db, GUILD)
    assert stored.enabled is False
    assert stored.revision == 3

    same_ctx = make_ctx()
    await cog.autoclose.callback(cog, same_ctx, "off", None, None)
    text = _embed_text(same_ctx.reply.await_args.kwargs["embed"])
    assert "変更はありません" in text

    bad_ctx = make_ctx()
    await cog.autoclose.callback(cog, bad_ctx, "unknown", None, None)
    text = _embed_text(bad_ctx.reply.await_args.kwargs["embed"])
    assert "操作を確認してください" in text

    set_empty_ctx = make_ctx()
    await cog.autoclose.callback(cog, set_empty_ctx, "set", None, None)
    text = _embed_text(set_empty_ctx.reply.await_args.kwargs["embed"])
    assert "時間を指定してください" in text

    # `status` / `off` に時間を付けたときは、設定を変えずにエラーにする。
    status_hours_ctx = make_ctx()
    await cog.autoclose.callback(cog, status_hours_ctx, "status", 12, None)
    text = _embed_text(status_hours_ctx.reply.await_args.kwargs["embed"])
    assert "時間は指定できません" in text
    off_hours_ctx = make_ctx()
    await cog.autoclose.callback(cog, off_hours_ctx, "off", 9999, None)
    text = _embed_text(off_hours_ctx.reply.await_args.kwargs["embed"])
    assert "時間は指定できません" in text
    final = await ticket_service.get_autoclose_settings(db, GUILD)
    assert final.inactivity_hours == 12
    assert final.revision == 3
