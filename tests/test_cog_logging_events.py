"""詳細監査ログ（`cogs/logging.py`）の失敗時の振る舞いが変わる分岐のテスト。

カバレッジ ratchet 第 4 弾。次の点を固定する。

- 送信・警告・実行者照合で起きた失敗を握りつぶさず、正しく安全側に倒すこと
  （記録は残す／送らない／オーナー DM の失敗で他の出来事を止めない）
- 各 Discord イベント（メンバー参加・退出・キック・BAN・タイムアウト・ロール変更・
  チャンネル／ロール変更）が監査記録を残す条件と、除外・Bot・設定 OFF での振る舞い
- 設定コマンド（channel / content / retention / exclude / include / test / status）の
  検証・拒否・保存と、設定変更の監査記録

Discord のオブジェクトは API を呼ばない偽物で置き換え、DB は実物を使う。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.logging import (
    _actor_text,
    _describe_change,
    _format_config_value,
    _record_content_enabled,
    _summary_text,
    event_embed,
)
from services import logging as audit_service

GUILD = 111
LOG_CHANNEL = 999
CHANNEL = 10


# --------------------------------------------------------------------------- #
# 偽の Discord オブジェクト
# --------------------------------------------------------------------------- #
class _PrivateChannel(discord.TextChannel):
    """`isinstance(channel, discord.TextChannel)` を通す非公開（または公開）チャンネル。"""

    def __init__(
        self,
        channel_id: int = LOG_CHANNEL,
        *,
        public: bool = False,
        can_send: bool = True,
        can_embed: bool = True,
        guild_id: int = GUILD,
    ) -> None:
        self.id = channel_id
        self.name = "audit-log"
        self._public = public
        self._can_send = can_send
        self._can_embed = can_embed
        self.guild = SimpleNamespace(id=guild_id)
        self.default_role = SimpleNamespace(permissions=SimpleNamespace(view_channel=public))
        self.sent_messages: list[tuple[tuple, dict]] = []
        self.send_error: Exception | None = None

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def permissions_for(self, member) -> SimpleNamespace:
        if member is self.default_role:
            return SimpleNamespace(view_channel=self._public)
        return SimpleNamespace(
            view_channel=True,
            send_messages=self._can_send,
            embed_links=self._can_embed,
        )

    async def send(self, *args, **kwargs) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent_messages.append((args, kwargs))


def _guild(
    channel=None,
    *,
    owner=None,
    channels: list | None = None,
    me=None,
) -> SimpleNamespace:
    available = list(channels or [])
    if channel is not None and channel not in available:
        available.append(channel)
    return SimpleNamespace(
        id=GUILD,
        name="テストサーバー",
        unavailable=False,
        member_count=3,
        owner=owner,
        owner_id=1,
        me=me if me is not None else SimpleNamespace(id=9999),
        default_role=channel.default_role if channel is not None else None,
        get_channel=lambda channel_id: next((c for c in available if c.id == channel_id), None),
        audit_logs=_audit_logs_factory([]),
    )


def _ctx(guild, *, author_id: int = 7, interaction=None) -> SimpleNamespace:
    sent: list[discord.Embed] = []
    deferred: list[bool] = []

    async def send(content=None, *, embed=None, **kwargs) -> None:
        sent.append(embed)

    async def defer(*_args, **_kwargs) -> None:
        deferred.append(True)

    return SimpleNamespace(
        guild=guild,
        author=SimpleNamespace(id=author_id, mention=f"<@{author_id}>", __str__=lambda _self: "管理者"),
        interaction=interaction,
        send=send,
        defer=defer,
        sent=sent,
        deferred=deferred,
    )


def _embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _event(**kwargs) -> audit_service.LogEvent:
    return audit_service.LogEvent(**kwargs)


def _audit_logs_factory(entries: list) -> SimpleNamespace:
    """`guild.audit_logs()` の非同期イテレータを返す関数を作る。"""

    def audit_logs(**_kwargs):
        async def iterator():
            for entry in entries:
                yield entry

        return iterator()

    return audit_logs


async def _enabled(db, **fields) -> audit_service.LoggingConfig:
    config, _ = await audit_service.save_config(
        db, GUILD, updated_by=7, log_channel_id=LOG_CHANNEL, enabled=True, **fields
    )
    return config


async def _stored_events(db) -> list:
    cursor = await db.conn.execute("SELECT * FROM audit_log_events WHERE guild_id = ?", (GUILD,))
    rows = await cursor.fetchall()
    await cursor.close()
    return list(rows)


# --------------------------------------------------------------------------- #
# 表示用の整形
# --------------------------------------------------------------------------- #
def test_format_config_value_covers_every_setting_kind():
    assert _format_config_value("enabled", True) == "ON"
    assert _format_config_value("enabled", False) == "OFF"
    assert _format_config_value("record_content", True) == "ON"
    assert _format_config_value("record_content", False) == "OFF"
    assert _format_config_value("log_channel_id", 55) == "<#55>"
    assert _format_config_value("log_channel_id", None) == "未設定"
    assert _format_config_value("retention_days", 7) == "7 日"
    assert _format_config_value("excluded_channel_ids", [1, 2]) == "2 件"
    assert _format_config_value("excluded_channel_ids", None) == "0 件"
    # 未知のキーはメンションとマークダウンを無害化する。
    assert "@everyone" not in _format_config_value("other", "<@everyone> **太字**")
    assert "\\" in _format_config_value("other", "**太字**")


def test_describe_change_shows_added_and_removed_excluded_channels():
    assert _describe_change("excluded_channel_ids", {"old": [1, 2], "new": [2, 3]}) == "追加 <#3> / 解除 <#1>（2 件）"
    assert _describe_change("excluded_channel_ids", {"old": [1], "new": [1]}) == "変更なし（1 件）"
    assert _describe_change("excluded_channel_ids", {"old": None, "new": [5]}) == "追加 <#5>（1 件）"
    assert _describe_change("retention_days", {"old": 14, "new": 30}) == "保持日数: 14 日 → 30 日"
    assert _describe_change("unknown_key", {"old": "a", "new": "b"}) == "unknown_key: a → b"


def test_actor_text_and_summary_text_edge_cases():
    assert _actor_text(_event(event_type="x", actor_id=5, actor_name=None)) == "名前不明 (`5`)"
    assert "不明（未特定）" in _actor_text(_event(event_type="x"))
    assert _summary_text([]) == "—"
    assert _summary_text(["<@everyone>", "**太字**"]) == "<@\u200beveryone>\n\\*\\*太字\\*\\*"
    assert _summary_text("単純な文字列") == "単純な文字列"


def test_event_embed_handles_unknown_event_and_skips_empty_details():
    embed = event_embed(
        _event(
            event_type="unknown_kind",
            actor_id=5,
            actor_name="**実行者**",
            target_id=20,
            target_name="対象",
            channel_id=CHANNEL,
            message_id=30,
            content="本文 <@everyone>",
            detail={
                "summary": "概要",
                "changes": ["名前: a → b", "色: 1 → 2"],
                "roles_added": ["RoleA"],
                "roles_removed": [],
                "unknown_detail": "出さない",
                "level": 3,
            },
        )
    )
    text = _embed_text(embed)
    assert embed.title == "📝 監査イベント"
    assert "**実行者**" not in text  # マークダウンは無害化される
    assert "\\*\\*実行者\\*\\*" in text
    assert "不明（未特定）" not in text
    assert "対象" in text and "`20`" in text
    assert "<#10>" in text and "30" in text
    assert "概要" in text and "RoleA" in text
    assert "unknown_detail" not in text and "出さない" not in text
    assert "本文" in text and "<@everyone>" not in text
    assert "レベル" in text


def test_event_embed_with_unknown_actor_and_id_only_target():
    embed = event_embed(_event(event_type="member_join", target_id=20))
    text = _embed_text(embed)
    assert "不明（未特定）" in text
    assert "名前不明 (`20`)" in text


# --------------------------------------------------------------------------- #
# 記録・送信・警告
# --------------------------------------------------------------------------- #
async def test_emit_records_and_skips_delivery_when_deliver_is_false(bot, db, monkeypatch):
    config = await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    channel = _PrivateChannel()
    guild = _guild(channel)

    # 正常路: 実 SQLite に 1 件保存され、deliver=False で送信されない
    await cog._emit(guild, config, _event(event_type="member_join"), deliver=False)
    rows = await _stored_events(db)
    assert len(rows) == 1 and rows[0]["event_type"] == "member_join"
    assert channel.sent_messages == []

    # 保存に失敗しても配送を続けず、例外も伝播させない
    broken_record = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(audit_service, "record_event", broken_record)
    await cog._emit(guild, config, _event(event_type="member_join"), deliver=False)
    broken_record.assert_awaited_once()
    assert channel.sent_messages == []


async def test_emit_returns_when_live_config_cannot_be_read(bot, db, monkeypatch):
    config = await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    channel = _PrivateChannel()
    guild = _guild(channel)

    async def broken_get(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(audit_service, "get_config", broken_get)
    await cog._emit(guild, config, _event(event_type="member_join"))
    assert channel.sent_messages == []


async def test_emit_does_not_send_when_live_config_was_disabled(bot, db):
    config = await _enabled(db)
    await audit_service.save_config(db, GUILD, updated_by=7, enabled=False)
    cog = bot.get_cog("AuditLogging")
    channel = _PrivateChannel()
    guild = _guild(channel)
    await cog._emit(guild, config, _event(event_type="member_join"))
    assert channel.sent_messages == []


async def test_emit_warns_and_stops_when_channel_is_missing_or_public(bot, db, monkeypatch):
    config = await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    warned: list[str] = []

    async def fake_warn(_guild, _config, reason):
        warned.append(reason)

    monkeypatch.setattr(cog, "_warn", fake_warn)

    missing_guild = _guild()
    await cog._emit(missing_guild, config, _event(event_type="member_join"))
    assert "見つかりません" in warned[-1]

    public = _PrivateChannel(public=True)
    public_guild = _guild(public)
    await cog._emit(public_guild, config, _event(event_type="member_join"))
    assert "公開チャンネル" in warned[-1]
    assert public.sent_messages == []


async def test_emit_redacts_content_when_record_content_is_off_and_handles_send_error(bot, db):
    await _enabled(db, record_content=False)
    config = await audit_service.get_config(db, GUILD)
    cog = bot.get_cog("AuditLogging")
    channel = _PrivateChannel()
    guild = _guild(channel)

    await cog._emit(guild, config, _event(event_type="message_delete", content="秘密の本文"))
    assert len(channel.sent_messages) == 1
    embed = channel.sent_messages[0][1]["embed"]
    assert "秘密の本文" not in _embed_text(embed)

    channel.send_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    await cog._emit(guild, config, _event(event_type="message_delete"))
    channel.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="error"), "boom")
    await cog._emit(guild, config, _event(event_type="message_delete"))
    assert len(channel.sent_messages) == 1


async def test_emit_sends_content_when_record_content_is_on(bot, db):
    await _enabled(db, record_content=True)
    config = await audit_service.get_config(db, GUILD)
    cog = bot.get_cog("AuditLogging")
    channel = _PrivateChannel()
    guild = _guild(channel)
    await cog._emit(guild, config, _event(event_type="message_delete", content="記録する本文"))
    embed = channel.sent_messages[0][1]["embed"]
    assert "記録する本文" in _embed_text(embed)


async def test_warn_swallows_db_error_and_skips_owner_when_not_notified(bot, db, monkeypatch):
    config = await _enabled(db)
    cog = bot.get_cog("AuditLogging")

    async def broken_set(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(audit_service, "set_warning", broken_set)
    await cog._warn(_guild(), config, "理由")

    async def not_notified(*_args, **_kwargs):
        return False

    monkeypatch.setattr(audit_service, "set_warning", not_notified)
    owner = SimpleNamespace(send=AsyncMock())
    await cog._warn(_guild(owner=owner), config, "理由")
    owner.send.assert_not_awaited()


async def test_warn_sends_owner_dm_from_cache_or_fetch(bot, db, monkeypatch):
    config = await _enabled(db)
    cog = bot.get_cog("AuditLogging")

    async def notify(*_args, **_kwargs):
        return True

    monkeypatch.setattr(audit_service, "set_warning", notify)

    owner = SimpleNamespace(send=AsyncMock())
    await cog._warn(_guild(owner=owner), config, "理由")
    assert owner.send.await_count == 1
    embed = owner.send.await_args.kwargs["embed"]
    assert "詳細監査ログの送信を停止しました" in embed.title
    assert "理由" in embed.description
    assert "テストサーバー" in embed.description

    # キャッシュにオーナーが無ければ fetch_user で取得する。
    fetched = SimpleNamespace(send=AsyncMock())
    bot.fetch_user = AsyncMock(return_value=fetched)
    await cog._warn(_guild(owner=None), config, "理由")
    bot.fetch_user.assert_awaited_with(1)
    assert fetched.send.await_count == 1

    # 取得失敗・送信失敗でも例外にしない。
    bot.fetch_user = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="NotFound"), "x"))
    await cog._warn(_guild(owner=None), config, "理由")

    failing = SimpleNamespace(
        send=AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no"))
    )
    await cog._warn(_guild(owner=failing), config, "理由")


# --------------------------------------------------------------------------- #
# 監査ログの照合
# --------------------------------------------------------------------------- #
def _entry(
    *,
    action: discord.AuditLogAction = discord.AuditLogAction.kick,
    target_id: int = 10,
    created_at: datetime | None = None,
    user_id: int = 77,
    before: list | None = None,
    after: list | None = None,
) -> MagicMock:
    entry = MagicMock()
    entry.action = action
    entry.target = SimpleNamespace(id=target_id)
    entry.created_at = created_at or datetime.now(UTC)
    entry.user_id = user_id
    entry.user = f"モデレーター{user_id}"
    entry.extra = SimpleNamespace(count=None)
    entry.before = before or []
    entry.after = after or []
    return entry


async def test_audit_candidates_require_change_filters_entries_without_the_change(bot):
    cog = bot.get_cog("AuditLogging")
    now = datetime.now(UTC)
    entries = [
        _entry(action=discord.AuditLogAction.member_role_update, target_id=10, created_at=now, after=[("nick", None)]),
        _entry(action=discord.AuditLogAction.member_role_update, target_id=20, created_at=now, after=[("roles", None)]),
    ]
    candidates, complete = await cog._audit_candidates(
        _guild_with_audit(entries),
        discord.AuditLogAction.member_role_update,
        require_change="roles",
        happened_at=now,
    )
    assert complete is True
    assert [candidate["target_id"] for candidate in candidates] == [20]


def _guild_with_audit(entries: list) -> SimpleNamespace:
    guild = _guild()
    guild.audit_logs = _audit_logs_factory(entries)
    return guild


async def test_audit_candidates_handles_discord_and_unexpected_errors(bot):
    cog = bot.get_cog("AuditLogging")
    guild = _guild()

    def raising_factory(exc: Exception):
        def audit_logs(**_kwargs):
            async def iterator():
                raise exc
                yield  # pragma: no cover

            return iterator()

        return audit_logs

    guild.audit_logs = raising_factory(discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no"))
    assert await cog._audit_candidates(guild) == ([], False)
    guild.audit_logs = raising_factory(RuntimeError("broken"))
    assert await cog._audit_candidates(guild) == ([], False)


async def test_audit_actor_returns_none_when_no_candidate_matches(bot):
    cog = bot.get_cog("AuditLogging")
    guild = _guild_with_audit([])
    assert await cog._audit_actor(guild, discord.AuditLogAction.kick, 10) == (None, None)


# --------------------------------------------------------------------------- #
# イベント受信
# --------------------------------------------------------------------------- #
async def _capture_events(bot, db, monkeypatch):
    await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    events: list[audit_service.LogEvent] = []

    async def fake_emit(guild, config, event, **kwargs):
        events.append(event)

    monkeypatch.setattr(cog, "_emit", fake_emit)
    return cog, events


async def test_raw_message_delete_records_attachments_and_skips_unavailable(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    guild = _guild()
    guild.unavailable = True
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)
    payload = MagicMock(spec=discord.RawMessageDeleteEvent)
    payload.guild_id = GUILD
    payload.channel_id = CHANNEL
    payload.message_id = 20
    payload.cached_message = None
    await cog.on_raw_message_delete(payload)
    assert events == []

    guild.unavailable = False
    author = MagicMock(spec=discord.Member)
    author.bot = False
    author.id = 42
    author.__str__ = lambda _self: "投稿者"
    message = MagicMock(spec=discord.Message)
    message.author = author
    message.content = None
    message.created_at = datetime.now(UTC)
    message.attachments = [1, 2]
    payload.cached_message = message
    await cog.on_raw_message_delete(payload)
    assert len(events) == 1
    assert events[0].detail["attachments"] == "2 件"
    assert events[0].content is None


async def test_raw_bulk_delete_skips_empty_bots_and_handles_partial_cache(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    guild = _guild()
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)
    payload = MagicMock(spec=discord.RawBulkMessageDeleteEvent)
    payload.guild_id = GUILD
    payload.channel_id = CHANNEL
    payload.message_ids = set()
    payload.cached_messages = []
    await cog.on_raw_bulk_message_delete(payload)
    assert events == []

    bot_message = MagicMock(spec=discord.Message)
    bot_message.author = SimpleNamespace(bot=True)
    payload.message_ids = {1}
    payload.cached_messages = [bot_message]
    await cog.on_raw_bulk_message_delete(payload)
    assert events == []

    human = MagicMock(spec=discord.Message)
    human.author = SimpleNamespace(bot=False)
    payload.message_ids = {1, 2}
    payload.cached_messages = [human]
    await cog.on_raw_bulk_message_delete(payload)
    assert [e.event_type for e in events] == ["message_bulk_delete"]
    assert "1 件は Bot のキャッシュに無い" in events[0].detail["notice"]


async def test_raw_message_edit_ignores_non_content_and_records_uncached_notice(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    guild = _guild()
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)
    payload = MagicMock(spec=discord.RawMessageUpdateEvent)
    payload.guild_id = GUILD
    payload.channel_id = CHANNEL
    payload.message_id = 20
    payload.data = {"embeds": [1]}
    payload.cached_message = None
    await cog.on_raw_message_edit(payload)
    assert events == []

    payload.data = {"content": "新しい本文"}
    await cog.on_raw_message_edit(payload)
    assert [e.event_type for e in events] == ["message_edit"]
    assert "取得できませんでした" in events[0].detail["notice"]
    assert events[0].content == "新しい本文"

    # キャッシュがある場合: 投稿者が Bot なら記録しない、変更前が空なら before_content を付けない。
    author = MagicMock(spec=discord.Member)
    author.bot = True
    cached = MagicMock(spec=discord.Message)
    cached.author = author
    cached.content = ""
    payload.cached_message = cached
    await cog.on_raw_message_edit(payload)
    assert len(events) == 1

    author.bot = False
    await cog.on_raw_message_edit(payload)
    assert len(events) == 2
    assert "before_content" not in events[1].detail


async def test_member_join_records_and_skips_bots(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    member = MagicMock(spec=discord.Member)
    member.id = 30
    member.bot = False
    member.created_at = datetime.now(UTC)
    member.guild = _guild()
    member.guild.member_count = 5
    member.__str__ = lambda _self: "参加者"
    await cog.on_member_join(member)
    assert [e.event_type for e in events] == ["member_join"]
    assert events[0].target_id == 30
    assert events[0].detail["member_count"] == 5

    member.bot = True
    await cog.on_member_join(member)
    assert len(events) == 1


async def test_member_remove_classifies_kick_ban_and_leave(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    member = MagicMock(spec=discord.Member)
    member.id = 30
    member.bot = False
    member.guild = _guild()
    member.__str__ = lambda _self: "退出者"

    async def candidates_leave(*_args, **_kwargs):
        return [], True

    monkeypatch.setattr(cog, "_audit_candidates", candidates_leave)
    await cog.on_member_remove(member)
    assert [e.event_type for e in events] == ["member_leave"]
    assert events[0].detail == {}

    async def candidates_unverified(*_args, **_kwargs):
        return [], False

    monkeypatch.setattr(cog, "_audit_candidates", candidates_unverified)
    await cog.on_member_remove(member)
    assert events[-1].event_type == "member_leave"
    assert "キックかどうかは分かりません" in events[-1].detail["notice"]

    now = datetime.now(UTC)

    async def candidates_kick(*_args, **_kwargs):
        return [
            {"action": "kick", "target_id": 30, "created_at": now.isoformat(), "user_id": 77, "user_name": "A"}
        ], True

    monkeypatch.setattr(cog, "_audit_candidates", candidates_kick)
    await cog.on_member_remove(member)
    assert events[-1].event_type == "member_kick"
    assert events[-1].actor_id == 77

    async def candidates_ban(*_args, **_kwargs):
        return [
            {"action": "ban", "target_id": 30, "created_at": now.isoformat(), "user_id": 77, "user_name": "A"}
        ], True

    monkeypatch.setattr(cog, "_audit_candidates", candidates_ban)
    before = len(events)
    await cog.on_member_remove(member)
    assert len(events) == before, "BAN は on_member_ban が記録するので重複させない"

    member.bot = True
    monkeypatch.setattr(cog, "_audit_candidates", candidates_leave)
    await cog.on_member_remove(member)
    assert len(events) == before


async def test_member_ban_and_unban_record_with_actor(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    guild = _guild()
    user = SimpleNamespace(id=44, __str__=lambda _self: "対象ユーザー")

    calls: list[tuple[str, int]] = []

    async def fake_actor(_guild, action, target_id, **_kwargs):
        calls.append((action.name, target_id))
        return 88, f"実行者-{action.name}"

    monkeypatch.setattr(cog, "_audit_actor", fake_actor)
    await cog.on_member_ban(guild, user)
    await cog.on_member_unban(guild, user)
    assert [e.event_type for e in events] == ["member_ban", "member_unban"]
    assert events[0].actor_id == 88 and events[0].target_id == 44
    assert calls == [("ban", 44), ("unban", 44)]

    # 監査ログが無効なら記録しない（照合も呼ばない）。
    await audit_service.save_config(db, GUILD, updated_by=7, enabled=False)
    await cog.on_member_ban(guild, user)
    assert len(events) == 2
    assert len(calls) == 2


async def test_member_update_records_timeout_release_and_role_changes(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    guild = _guild()
    role_a = MagicMock()
    role_a.id = 1
    role_a.name = "RoleA"
    role_b = MagicMock()
    role_b.id = 2
    role_b.name = "RoleB"
    before = SimpleNamespace(
        guild=guild,
        id=30,
        bot=False,
        timed_out_until=None,
        roles=[role_a],
        __str__=lambda _self: "メンバー",
    )
    after = SimpleNamespace(
        guild=guild,
        id=30,
        bot=False,
        timed_out_until=datetime.now(UTC) + timedelta(hours=1),
        roles=[role_b],
        __str__=lambda _self: "メンバー",
    )
    calls: list[tuple[str, int, str | None]] = []

    async def fake_actor(_guild, action, target_id, **kwargs):
        calls.append((action.name, target_id, kwargs.get("require_change")))
        return 55, "モデレーター"

    monkeypatch.setattr(cog, "_audit_actor", fake_actor)
    await cog.on_member_update(before, after)
    assert [e.event_type for e in events] == ["member_timeout", "member_roles"]
    assert "duration" in events[0].detail
    assert events[1].detail["roles_added"] == ["RoleB"]
    assert events[1].detail["roles_removed"] == ["RoleA"]
    assert ("member_update", 30, "timed_out_until") in calls
    assert ("member_role_update", 30, "roles") in calls
    assert all(target_id == 30 for _, target_id, _ in calls)

    # タイムアウト解除
    before2 = SimpleNamespace(
        guild=guild, id=30, bot=False, timed_out_until=datetime.now(UTC), roles=[], __str__=lambda _self: "メンバー"
    )
    after2 = SimpleNamespace(
        guild=guild, id=30, bot=False, timed_out_until=None, roles=[], __str__=lambda _self: "メンバー"
    )
    await cog.on_member_update(before2, after2)
    assert events[-1].event_type == "member_timeout_release"

    # 変化なし・Bot は記録しない。
    before3 = SimpleNamespace(guild=guild, id=30, bot=False, timed_out_until=None, roles=[], __str__=lambda _self: "x")
    after3 = SimpleNamespace(guild=guild, id=30, bot=False, timed_out_until=None, roles=[], __str__=lambda _self: "x")
    count = len(events)
    await cog.on_member_update(before3, after3)
    after3.bot = True
    await cog.on_member_update(before2, after3)
    assert len(events) == count


async def test_channel_create_delete_update_record_changes_and_actors(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    guild = _guild()

    def channel(name: str, **extra) -> SimpleNamespace:
        base = dict(
            id=CHANNEL,
            name=name,
            guild=guild,
            topic=None,
            nsfw=False,
            slowmode_delay=0,
            bitrate=64000,
            user_limit=0,
            overwrites={},
        )
        base.update(extra)
        return SimpleNamespace(**base)

    actor_calls: list[tuple[str, int]] = []

    async def fake_actor(_guild, action, target_id, **_kwargs):
        actor_calls.append((action.name, target_id))
        return 66, f"実行者-{action.name}"

    monkeypatch.setattr(cog, "_audit_actor", fake_actor)
    await cog.on_guild_channel_create(channel("new"))
    assert [e.event_type for e in events] == ["channel_create"]
    assert events[0].target_name == "new"
    assert ("channel_create", CHANNEL) in actor_calls

    await cog.on_guild_channel_delete(channel("old"))
    assert events[-1].event_type == "channel_delete"
    assert ("channel_delete", CHANNEL) in actor_calls

    # 除外チャンネルは記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, exclude_add=CHANNEL)
    count = len(events)
    await cog.on_guild_channel_delete(channel("old"))
    assert len(events) == count
    await audit_service.save_config(db, GUILD, updated_by=7, exclude_remove=CHANNEL)

    before = channel("before")
    same = channel("before")
    await cog.on_guild_channel_update(before, same)
    assert len(events) == count, "変化が無ければ記録しない"

    changed = channel("after", topic="トピック", nsfw=True, slowmode_delay=5, bitrate=128000, user_limit=3)
    await cog.on_guild_channel_update(before, changed)
    assert events[-1].event_type == "channel_update"
    assert ("channel_update", CHANNEL) in actor_calls
    detail = "\n".join(events[-1].detail["changes"])
    assert "名前" in detail and "トピック" in detail and "NSFW" in detail
    assert "低速モード" in detail and "ビットレート" in detail and "人数上限" in detail

    # 権限上書きだけの変更は overwrite_* から実行者を引く
    overwrite_calls = []

    async def fake_overwrite(_guild, _channel_id, _moment):
        overwrite_calls.append(_channel_id)
        return 77, "上書き実行者"

    monkeypatch.setattr(cog, "_overwrite_actor", fake_overwrite)
    before_overwrite = channel("same", overwrites={"a": 1})
    after_overwrite = channel("same", overwrites={"a": 2})
    await cog.on_guild_channel_update(before_overwrite, after_overwrite)
    assert events[-1].actor_id == 77
    assert "権限の上書きを変更" in events[-1].detail["changes"]
    assert overwrite_calls == [CHANNEL]

    # 基本変更と上書き変更が同時で実行者が一致するときは残す
    async def fake_same_actor(_guild, _action, _target_id, **_kwargs):
        return 66, "実行者"

    monkeypatch.setattr(cog, "_audit_actor", fake_same_actor)

    async def fake_same_overwrite(_guild, _channel_id, _moment):
        overwrite_calls.append(_channel_id)
        return 66, "実行者"

    monkeypatch.setattr(cog, "_overwrite_actor", fake_same_overwrite)
    await cog.on_guild_channel_update(before, channel("after", overwrites={"a": 2}))
    assert events[-1].actor_id == 66

    # 実行者が食い違うときは未特定にする
    async def fake_other_overwrite(_guild, _channel_id, _moment):
        overwrite_calls.append(_channel_id)
        return 77, "別の人"

    monkeypatch.setattr(cog, "_overwrite_actor", fake_other_overwrite)
    await cog.on_guild_channel_update(before, channel("after", overwrites={"a": 3}))
    assert events[-1].actor_id is None
    assert overwrite_calls == [CHANNEL, CHANNEL, CHANNEL]


async def test_role_create_delete_update_record_changes(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    guild = _guild()

    def role(name: str, *, colour=0, permissions=0, hoist=False, mentionable=False, role_id=50) -> SimpleNamespace:
        return SimpleNamespace(
            id=role_id,
            name=name,
            guild=guild,
            colour=colour,
            permissions=SimpleNamespace(value=permissions),
            hoist=hoist,
            mentionable=mentionable,
        )

    role_calls: list[tuple[str, int]] = []

    async def fake_actor(_guild, action, target_id, **_kwargs):
        role_calls.append((action.name, target_id))
        return 70, f"実行者-{action.name}"

    monkeypatch.setattr(cog, "_audit_actor", fake_actor)
    await cog.on_guild_role_create(role("new"))
    await cog.on_guild_role_delete(role("old"))
    assert [e.event_type for e in events] == ["role_create", "role_delete"]
    assert role_calls == [("role_create", 50), ("role_delete", 50)]

    same = role("same")
    await cog.on_guild_role_update(same, role("same"))
    assert len(events) == 2, "変化が無ければ記録しない"
    assert len(role_calls) == 2

    changed = role("renamed", colour=123, permissions=8, hoist=True, mentionable=True)
    await cog.on_guild_role_update(same, changed)
    assert events[-1].event_type == "role_update"
    assert role_calls[-1] == ("role_update", 50)
    detail = "\n".join(events[-1].detail["changes"])
    assert "名前" in detail and "色" in detail and "権限" in detail
    assert "メンバー一覧での表示" in detail and "メンション可否" in detail


async def test_events_do_nothing_when_logging_is_disabled(bot, db, monkeypatch):
    cog = bot.get_cog("AuditLogging")
    emitted: list = []

    async def fake_emit(*args, **kwargs):
        emitted.append(args)

    monkeypatch.setattr(cog, "_emit", fake_emit)
    guild = _guild()
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)
    # 送信先は設定済みで、明示的に OFF の状態を作る（ギルド不明・送信先未設定で終了しないように）
    await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=LOG_CHANNEL, enabled=True)
    await audit_service.save_config(db, GUILD, updated_by=7, enabled=False)
    config = await audit_service.get_config(db, GUILD)
    assert config.enabled is False and config.log_channel_id == LOG_CHANNEL
    await cog.on_member_ban(guild, SimpleNamespace(id=1, __str__=lambda _self: "x"))
    await cog.on_member_unban(guild, SimpleNamespace(id=1, __str__=lambda _self: "x"))
    await cog.on_guild_role_create(SimpleNamespace(guild=guild, id=1, name="r"))
    await cog.on_guild_channel_create(SimpleNamespace(guild=guild, id=1, name="c"))
    await cog.on_raw_message_delete(
        SimpleNamespace(guild_id=GUILD, channel_id=CHANNEL, message_id=1, cached_message=None)
    )
    assert emitted == []


# --------------------------------------------------------------------------- #
# 設定コマンド
# --------------------------------------------------------------------------- #
async def test_logging_defer_skips_when_interaction_is_already_answered(bot):
    cog = bot.get_cog("AuditLogging")
    done = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True), defer=AsyncMock())
    pending = SimpleNamespace(response=SimpleNamespace(is_done=lambda: False), defer=AsyncMock())

    ctx_done = SimpleNamespace(interaction=done, defer=AsyncMock())
    await cog._defer(ctx_done)
    ctx_done.defer.assert_not_awaited()

    ctx_pending = SimpleNamespace(interaction=pending, defer=AsyncMock())
    await cog._defer(ctx_pending)
    ctx_pending.defer.assert_awaited_once()

    ctx_prefix = SimpleNamespace(interaction=None, defer=AsyncMock())
    await cog._defer(ctx_prefix)
    ctx_prefix.defer.assert_not_awaited()


async def test_logging_status_command_handles_count_failure(bot, db, monkeypatch):
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(_guild())

    async def broken_count(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(audit_service, "count_events", broken_count)
    await cog.status_command(ctx)
    assert "取得できませんでした" in _embed_text(ctx.sent[-1])

    # private command body with no guild simply returns
    no_guild = _ctx(None)
    await cog.logging_group(no_guild)
    assert no_guild.sent == []


async def test_logging_status_embed_shows_all_config_fields(bot, db):
    cog = bot.get_cog("AuditLogging")
    await _enabled(
        db,
        excluded_channel_ids=[11, 12],
        record_content=True,
        retention_days=5,
    )
    await audit_service.set_warning(db, GUILD, "警告文")
    config = await audit_service.get_config(db, GUILD)
    embed = cog._status_embed(_guild(), config, 3, change_note="変更あり")
    text = _embed_text(embed)
    assert "変更あり" in text
    assert "ON" in text
    assert "<#11>" in text and "<#12>" in text
    assert "3 件" in text
    assert "ON（以後の" in text and "5 日" in text
    assert "警告文" in text
    assert "最終変更" in text and "<@7>" in text


async def test_logging_save_reports_validation_error_and_ignores_no_guild(bot, db):
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(_guild())
    await cog._save(ctx, enabled=True)  # 送信先が未設定なので ValueError
    assert "設定を保存できませんでした" in _embed_text(ctx.sent[-1])
    assert (await audit_service.get_config(db, GUILD)).enabled is False

    no_guild = _ctx(None)
    await cog._save(no_guild, enabled=True)
    assert no_guild.sent == []


async def test_logging_save_emits_settings_update_and_status(bot, db):
    channel = _PrivateChannel()
    guild = _guild(channel)
    await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(guild)

    await cog.content_command(ctx, True)
    assert (await audit_service.get_config(db, GUILD)).record_content is True
    rows = await _stored_events(db)
    assert any("本文の記録: OFF → ON" in str(row["detail"]) for row in rows)
    assert len(channel.sent_messages) == 1  # 設定変更をログチャンネルへも送る
    assert "詳細監査ログ" in _embed_text(ctx.sent[-1])

    # OFF への変更は直前まで ON だった設定で記録する（allow_disabled）
    await cog.disable_command(ctx)
    rows = await _stored_events(db)
    assert any("監査ログ: ON → OFF" in str(row["detail"]) for row in rows)


async def test_logging_content_rejects_unknown_values_without_saving(bot, db):
    """タイプミスを False として保存しない（プレフィックスの引数エラーを明示する）。"""
    await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(_guild())
    await cog.content_command(ctx, "banana")
    assert "本文の記録を変更できません" in _embed_text(ctx.sent[-1])
    assert (await audit_service.get_config(db, GUILD)).record_content is False
    # bool 変換が受け付けていた表記は引き続き使える。
    assert _record_content_enabled("enable") is True
    assert _record_content_enabled("metadata") is False


async def test_logging_apply_enabled_handles_same_state_and_missing_channel(bot, db):
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(_guild())
    await cog.enable_command(ctx)
    assert "未設定" in _embed_text(ctx.sent[-1])

    # すでに OFF で OFF 指定は変更なし
    await cog.disable_command(ctx)
    assert "変更はありません" in _embed_text(ctx.sent[-1])

    # 送信先が削除されている場合
    await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=LOG_CHANNEL)
    await cog.enable_command(ctx)
    assert "見つかりません" in _embed_text(ctx.sent[-1])

    # 無効ギルドでは何もしない
    no_guild = _ctx(None)
    await cog._apply_enabled(no_guild, enabled=True)
    assert no_guild.sent == []


async def test_logging_channel_command_rejects_public_and_saves_private(bot, db):
    cog = bot.get_cog("AuditLogging")
    public = _PrivateChannel(public=True)
    ctx = _ctx(_guild(public))
    await cog.channel_command(ctx, public)
    assert "公開チャンネル" in _embed_text(ctx.sent[-1])
    assert (await audit_service.get_config(db, GUILD)).log_channel_id is None

    private = _PrivateChannel()
    private_guild = _guild(private)
    ctx2 = _ctx(private_guild)
    await cog.channel_command(ctx2, private)
    assert (await audit_service.get_config(db, GUILD)).log_channel_id == LOG_CHANNEL

    no_guild = _ctx(None)
    await cog.channel_command(no_guild, private)
    assert no_guild.sent == []


async def test_logging_retention_command_rejects_out_of_range_and_saves(bot, db):
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(_guild())
    await cog.retention_command(ctx, 31)
    assert "保持日数" in _embed_text(ctx.sent[-1])
    assert (await audit_service.get_config(db, GUILD)).retention_days == 14

    await cog.retention_command(ctx, 7)
    assert (await audit_service.get_config(db, GUILD)).retention_days == 7


async def test_logging_exclude_and_include_commands(bot, db):
    channel = _PrivateChannel()
    guild = _guild(channel)
    await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(guild)

    # ログ送信先自身は除外できない
    await cog.exclude_command(ctx, channel)
    assert "除外できません" in _embed_text(ctx.sent[-1])

    other = SimpleNamespace(id=555, mention="<#555>")
    await cog.exclude_command(ctx, other)
    assert (await audit_service.get_config(db, GUILD)).excluded_channel_ids == [555]

    # すでに除外済み
    await cog.exclude_command(ctx, other)
    assert "すでに除外されています" in _embed_text(ctx.sent[-1])

    # 除外されていないチャンネルの include
    never = SimpleNamespace(id=777, mention="<#777>")
    await cog.include_command(ctx, never)
    assert "除外されていません" in _embed_text(ctx.sent[-1])

    await cog.include_command(ctx, other)
    assert (await audit_service.get_config(db, GUILD)).excluded_channel_ids == []

    no_guild = _ctx(None)
    await cog.exclude_command(no_guild, other)
    await cog.include_command(no_guild, other)
    assert no_guild.sent == []


async def test_logging_test_command_reports_missing_public_and_send_failures(bot, db):
    cog = bot.get_cog("AuditLogging")
    ctx = _ctx(_guild())
    await cog.test_command(ctx)
    assert "ログ送信先が未設定" in _embed_text(ctx.sent[-1])

    guild = _guild()
    await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=LOG_CHANNEL)
    ctx2 = _ctx(guild)
    await cog.test_command(ctx2)
    assert "見つかりません" in _embed_text(ctx2.sent[-1])

    public = _PrivateChannel(public=True)
    public_guild = _guild(public)
    ctx3 = _ctx(public_guild)
    await cog.test_command(ctx3)
    assert "中止しました" in _embed_text(ctx3.sent[-1])

    private = _PrivateChannel()
    private_guild = _guild(private)
    ctx4 = _ctx(private_guild)
    await cog.test_command(ctx4)
    assert "テスト送信しました" in _embed_text(ctx4.sent[-1])
    assert len(private.sent_messages) == 1

    private.send_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    ctx5 = _ctx(private_guild)
    await cog.test_command(ctx5)
    assert "失敗しました" in _embed_text(ctx5.sent[-1])

    no_guild = _ctx(None)
    await cog.test_command(no_guild)
    assert no_guild.sent == []


async def test_logging_cleanup_loop_handles_success_and_failure(bot, monkeypatch):
    cog = bot.get_cog("AuditLogging")

    async def zero(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(audit_service, "cleanup_expired", zero)
    await cog.cleanup_loop.coro(cog)

    async def deleted(*_args, **_kwargs):
        return 2

    monkeypatch.setattr(audit_service, "cleanup_expired", deleted)
    await cog.cleanup_loop.coro(cog)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(audit_service, "cleanup_expired", broken)
    await cog.cleanup_loop.coro(cog)  # 例外を外に出さない


async def test_logging_cog_load_starts_cleanup_only_when_ready(bot, monkeypatch):
    cog = bot.get_cog("AuditLogging")
    started: list[bool] = []

    class _FakeLoop:
        def is_running(self) -> bool:
            return False

        def start(self) -> None:
            started.append(True)

        def cancel(self) -> None:
            return None

    monkeypatch.setattr(cog, "cleanup_loop", _FakeLoop())
    monkeypatch.setattr(cog.bot, "is_ready", lambda: True)
    await cog.cog_load()
    assert started == [True]

    # すでに動作中のとき・未接続のときは開始しない
    class _RunningLoop(_FakeLoop):
        def is_running(self) -> bool:
            return True

    monkeypatch.setattr(cog, "cleanup_loop", _RunningLoop())
    await cog.cog_load()
    monkeypatch.setattr(cog.bot, "is_ready", lambda: False)
    monkeypatch.setattr(cog, "cleanup_loop", _FakeLoop())
    await cog.cog_load()
    assert started == [True]
    await cog.cog_unload()
    await cog.on_ready()
    assert started == [True, True]
