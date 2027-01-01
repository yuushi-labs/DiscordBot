"""詳細監査ログ（`logging`）のサービス・安全要件のテスト。

SPEC 9.12 のうち、次の点を機械的に固定する。

- 既定は OFF（設定するまで DB 記録も送信もしない）
- 本文の保存は明示 opt-in。OFF では本文を残さない
- 保持日数 1〜30 日・期限切れの自動削除
- ログ送信先の公開チャンネル拒否
- 監査ログの実行者は厳密一致した 1 件だけ（推測しない）
"""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services import database as database_module
from services import logging as audit_service
from services.database import Database

ROOT = Path(__file__).resolve().parents[1]
GUILD = 111


def _config(**kwargs) -> audit_service.LoggingConfig:
    base = dict(guild_id=GUILD, enabled=True, log_channel_id=999, record_content=False)
    base.update(kwargs)
    return audit_service.LoggingConfig(**base)


async def _enabled(db: Database, **fields) -> audit_service.LoggingConfig:
    config, _ = await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=999, enabled=True, **fields)
    return config


# --------------------------------------------------------------------------- #
# 既定値・設定の保存
# --------------------------------------------------------------------------- #
async def test_default_config_is_off_and_not_written(db: Database):
    config = await audit_service.get_config(db, GUILD)
    assert config.enabled is False
    assert config.log_channel_id is None
    assert config.record_content is False
    assert config.retention_days == audit_service.DEFAULT_RETENTION_DAYS == 14
    assert config.excluded_channel_ids == []
    assert await audit_service.has_config(db, GUILD) is False
    assert await audit_service.count_events(db, GUILD) == 0


async def test_enable_requires_log_channel(db: Database):
    with pytest.raises(ValueError, match="ログ送信先チャンネルが未設定"):
        await audit_service.save_config(db, GUILD, updated_by=7, enabled=True)
    assert await audit_service.has_config(db, GUILD) is False


async def test_save_config_records_who_changed_it(db: Database):
    config, changes = await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=999, enabled=True)
    assert config.enabled is True
    assert config.updated_by == 7
    assert config.updated_at is not None
    assert set(changes) == {"enabled", "log_channel_id"}
    assert changes["enabled"] == {"old": False, "new": True}

    # 変化が無ければ updated_at / updated_by を動かさない。
    same, no_changes = await audit_service.save_config(db, GUILD, updated_by=8, enabled=True)
    assert no_changes == {}
    assert same.updated_by == 7
    assert same.updated_at == config.updated_at


async def test_retention_is_limited_to_1_30_days(db: Database):
    for bad in (0, 31, -1, "abc", True):
        with pytest.raises(ValueError):
            audit_service.validate_retention(bad)
    assert audit_service.validate_retention(1) == 1
    assert audit_service.validate_retention("30") == 30
    with pytest.raises(ValueError):
        await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=999, retention_days=31)


async def test_boolean_settings_require_real_booleans(db: Database):
    with pytest.raises(ValueError, match="True / False"):
        await audit_service.save_config(db, GUILD, updated_by=7, enabled="false")
    with pytest.raises(ValueError, match="True / False"):
        await audit_service.save_config(db, GUILD, updated_by=7, record_content="yes")


async def test_excluded_channels_dedupe_and_drop_log_channel(db: Database):
    config, _ = await audit_service.save_config(
        db, GUILD, updated_by=7, log_channel_id=999, excluded_channel_ids=[5, 6, 5]
    )
    assert config.excluded_channel_ids == [5, 6]
    # ログ送信先は除外一覧に二重に持たない（常に対象外）。
    config, _ = await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[5, 6, 999])
    assert config.excluded_channel_ids == [5, 6]
    with pytest.raises(ValueError):
        await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids="56")


async def test_broken_retention_value_falls_back_to_default(db: Database):
    await _enabled(db)
    await db.write("UPDATE audit_log_config SET retention_days = 999 WHERE guild_id = ?", (GUILD,))
    assert (await audit_service.get_config(db, GUILD)).retention_days == 14


async def test_allow_disabled_still_requires_log_channel(db: Database):
    """OFF 操作の記録経路でも、送信先が無ければ保存しない。"""
    stale = await _enabled(db)
    await audit_service.save_config(db, GUILD, updated_by=7, enabled=False, log_channel_id=None)
    event = audit_service.LogEvent(event_type="settings_update")
    assert await audit_service.record_event(db, stale, event, allow_disabled=True) is None
    assert await audit_service.count_events(db, GUILD) == 0


async def test_classify_member_leave_prefers_ban_then_kick():
    now = datetime.now(UTC)
    candidates = [_candidate(action="kick"), _candidate(action="ban", user_id=88)]
    decision = audit_service.classify_member_leave(candidates, target_id=10, happened_at=now)
    assert decision.kind == "ban"

    kick_only = audit_service.classify_member_leave([_candidate(action="kick")], target_id=10, happened_at=now)
    assert kick_only.kind == "kick" and kick_only.actor_id == 77 and kick_only.verified is True

    leave = audit_service.classify_member_leave([], target_id=10, happened_at=now)
    assert leave.kind == "leave" and leave.actor_id is None and leave.verified is True
    # 監査ログを読み切れていない場合はキックと断定しない。
    unverified = audit_service.classify_member_leave([], target_id=10, happened_at=now, complete=False)
    assert unverified.kind == "leave" and unverified.verified is False


async def test_redact_event_strips_content_and_body_details():
    event = audit_service.LogEvent(
        event_type="message_edit",
        content="あとの本文",
        detail={"before_content": "まえの本文", "summary": "編集", "text": "text"},
    )
    safe = audit_service.redact_event(event, record_content=False)
    assert safe.content is None
    assert safe.detail == {"summary": "編集"}
    # ON のときはそのまま（表示前にエスケープするのは Cog 側）。
    assert audit_service.redact_event(event, record_content=True).content == "あとの本文"


async def test_excluded_add_and_remove_use_latest_list(db: Database):
    await _enabled(db, excluded_channel_ids=[501])
    config, changes = await audit_service.save_config(db, GUILD, updated_by=7, exclude_add=502)
    assert config.excluded_channel_ids == [501, 502]
    assert changes["excluded_channel_ids"] == {"old": [501], "new": [501, 502]}
    config, _ = await audit_service.save_config(db, GUILD, updated_by=7, exclude_remove=501)
    assert config.excluded_channel_ids == [502]
    with pytest.raises(ValueError):
        await audit_service.save_config(db, GUILD, updated_by=7, exclude_add=999)


async def test_warning_text_updates_but_dm_is_throttled(db: Database):
    await _enabled(db)
    assert await audit_service.set_warning(db, GUILD, "1 回目の警告") is True
    assert await audit_service.set_warning(db, GUILD, "2 回目の警告") is False
    config = await audit_service.get_config(db, GUILD)
    assert config.last_warning == "2 回目の警告"
    # DM の間隔を過ぎれば再度通知する。
    assert await audit_service.set_warning(db, GUILD, "3 回目の警告", cooldown_seconds=0) is True


async def test_monitors_channel_excludes_log_channel_and_exclusions(db: Database):
    config = _config(excluded_channel_ids=[5])
    assert config.monitors_channel(10) is True
    assert config.monitors_channel(5) is False
    assert config.monitors_channel(config.log_channel_id) is False
    assert _config(enabled=False).monitors_channel(10) is False


# --------------------------------------------------------------------------- #
# 記録と本文の opt-in
# --------------------------------------------------------------------------- #
async def test_record_event_does_nothing_when_disabled(db: Database):
    config = await audit_service.get_config(db, GUILD)
    event = audit_service.LogEvent(event_type="message_delete", content="secret")
    assert await audit_service.record_event(db, config, event) is None
    assert await audit_service.count_events(db, GUILD) == 0


async def test_record_event_uses_live_settings(db: Database):
    """設定を読んだ後に OFF にされても、古い ON の設定で記録しない。"""
    stale = await _enabled(db)
    await audit_service.save_config(db, GUILD, updated_by=8, enabled=False)
    event = audit_service.LogEvent(event_type="member_join")
    assert await audit_service.record_event(db, stale, event) is None
    assert await audit_service.count_events(db, GUILD) == 0
    # OFF にした操作自体は、OFF 確定後でも記録できる（送信はしない）。
    assert await audit_service.record_event(db, stale, event, allow_disabled=True) is not None
    assert await audit_service.count_events(db, GUILD) == 1


async def test_record_event_requires_log_channel(db: Database):
    config = audit_service.LoggingConfig(guild_id=GUILD, enabled=True)
    assert await audit_service.record_event(db, config, audit_service.LogEvent(event_type="member_join")) is None
    assert await audit_service.count_events(db, GUILD) == 0


async def test_content_is_not_stored_when_opt_in_is_off(db: Database):
    config = await _enabled(db, record_content=False)
    await audit_service.record_event(
        db,
        config,
        audit_service.LogEvent(
            event_type="message_edit",
            actor_id=1,
            actor_name="投稿者",
            channel_id=10,
            message_id=20,
            content="あとから書き換えた本文",
            detail={"before_content": "元の本文", "summary": "編集"},
        ),
    )
    cursor = await db.conn.execute("SELECT * FROM audit_log_events WHERE guild_id = ?", (GUILD,))
    row = await cursor.fetchone()
    await cursor.close()
    assert row["content"] is None
    assert "before_content" not in row["detail"]
    assert row["channel_id"] == 10
    assert row["message_id"] == 20
    assert row["actor_id"] == 1
    assert "編集" in row["detail"]


async def test_content_is_stored_when_opt_in_is_on(db: Database):
    config = await _enabled(db, record_content=True)
    await audit_service.record_event(
        db,
        config,
        audit_service.LogEvent(event_type="message_delete", channel_id=10, message_id=20, content="消えた本文"),
    )
    cursor = await db.conn.execute("SELECT content FROM audit_log_events WHERE guild_id = ?", (GUILD,))
    row = await cursor.fetchone()
    await cursor.close()
    assert row["content"] == "消えた本文"


# --------------------------------------------------------------------------- #
# 保持期間とクリーンアップ
# --------------------------------------------------------------------------- #
async def _backdate(db: Database, event_id: int, days: int) -> None:
    stamp = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    await db.write("UPDATE audit_log_events SET created_at = ? WHERE id = ?", (stamp, event_id))


async def test_cleanup_removes_rows_past_retention(db: Database):
    config = await _enabled(db, retention_days=7)
    old_id = await audit_service.record_event(db, config, audit_service.LogEvent(event_type="member_join"))
    new_id = await audit_service.record_event(db, config, audit_service.LogEvent(event_type="member_leave"))
    await _backdate(db, old_id, 8)

    assert await audit_service.cleanup_expired(db, guild_id=GUILD) == 1
    cursor = await db.conn.execute("SELECT id FROM audit_log_events ORDER BY id")
    remaining = [row["id"] for row in await cursor.fetchall()]
    await cursor.close()
    assert remaining == [new_id]


async def test_cleanup_uses_each_guild_retention(db: Database):
    short, _ = await audit_service.save_config(
        db, GUILD, updated_by=7, log_channel_id=1, enabled=True, retention_days=1
    )
    long, _ = await audit_service.save_config(
        db, GUILD + 1, updated_by=7, log_channel_id=2, enabled=True, retention_days=30
    )
    short_id = await audit_service.record_event(db, short, audit_service.LogEvent(event_type="member_join"))
    long_id = await audit_service.record_event(db, long, audit_service.LogEvent(event_type="member_join"))
    await _backdate(db, short_id, 5)
    await _backdate(db, long_id, 5)

    assert await audit_service.cleanup_expired(db) == 1
    assert await audit_service.count_events(db, GUILD) == 0
    assert await audit_service.count_events(db, GUILD + 1) == 1


async def test_recording_also_deletes_expired_rows(db: Database):
    config = await _enabled(db, retention_days=1)
    old_id = await audit_service.record_event(db, config, audit_service.LogEvent(event_type="member_join"))
    await _backdate(db, old_id, 3)
    await audit_service.record_event(db, config, audit_service.LogEvent(event_type="member_leave"))
    assert await audit_service.count_events(db, GUILD) == 1


# --------------------------------------------------------------------------- #
# 実行者は推測しない
# --------------------------------------------------------------------------- #
def _candidate(
    *,
    action: str = "kick",
    target_id: int | None = 10,
    seconds_ago: float = 0.0,
    user_id: int = 77,
    user_name: str = "モデレーター",
    count: int | None = None,
) -> dict:
    moment = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return {
        "action": action,
        "target_id": target_id,
        "created_at": moment.isoformat(),
        "user_id": user_id,
        "user_name": user_name,
        "count": count,
    }


def test_select_audit_actor_accepts_exact_single_match():
    candidates = [_candidate(), _candidate(action="ban", target_id=10, user_id=88)]
    match = audit_service.select_audit_actor(candidates, action="kick", target_id=10, happened_at=datetime.now(UTC))
    assert match is not None and match["user_id"] == 77


def test_select_audit_actor_rejects_everything_else():
    now = datetime.now(UTC)
    # 対象が違う
    assert (
        audit_service.select_audit_actor([_candidate(target_id=11)], action="kick", target_id=10, happened_at=now)
        is None
    )
    # 種別が違う
    assert (
        audit_service.select_audit_actor([_candidate(action="ban")], action="kick", target_id=10, happened_at=now)
        is None
    )
    # 時刻が許容差を超えてずれている
    assert (
        audit_service.select_audit_actor([_candidate(seconds_ago=30)], action="kick", target_id=10, happened_at=now)
        is None
    )
    # 複数一致したら誰かを犯人扱いしない
    assert (
        audit_service.select_audit_actor(
            [_candidate(), _candidate(user_id=99)], action="kick", target_id=10, happened_at=now
        )
        is None
    )
    # 一括削除は件数まで一致しないと採用しない
    assert (
        audit_service.select_audit_actor(
            [_candidate(action="message_bulk_delete", target_id=10, count=3)],
            action="message_bulk_delete",
            target_id=10,
            happened_at=now,
            count=5,
        )
        is None
    )
    # 対象不明のイベントでは実行者を決めない
    assert (
        audit_service.select_audit_actor([_candidate(target_id=None)], action="kick", target_id=None, happened_at=now)
        is None
    )
    # 取得上限まで読み切れず、見えていない候補があり得るときも決めない
    assert (
        audit_service.select_audit_actor([_candidate()], action="kick", target_id=10, happened_at=now, complete=False)
        is None
    )


def test_select_audit_actor_ignores_broken_candidates():
    now = datetime.now(UTC)
    broken = [{"action": "kick", "target_id": "x", "created_at": "not-a-date", "user_id": 1}]
    assert audit_service.select_audit_actor(broken, action="kick", target_id=10, happened_at=now) is None


# --------------------------------------------------------------------------- #
# 送信先の公開チェック・メンション無効化
# --------------------------------------------------------------------------- #
def _fake_channel(*, public: bool, can_send: bool = True, can_embed: bool = True) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 999
    channel.name = "audit-log"
    channel.mention = "#audit-log"
    channel.guild.id = GUILD
    channel.permissions_for.return_value = SimpleNamespace(
        view_channel=public, send_messages=can_send, embed_links=can_embed
    )
    return channel


def test_log_channel_problem_blocks_public_channels():
    from cogs.logging import log_channel_problem

    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.default_role = MagicMock(spec=discord.Role)
    problem = log_channel_problem(_fake_channel(public=True), guild)
    assert problem is not None and "非公開" in problem
    assert log_channel_problem(_fake_channel(public=False), guild) is None


def test_log_channel_problem_checks_everyone_not_the_bot():
    """公開判定は `@everyone` の権限で行う（Bot が閲覧できるかではない）。"""
    from cogs.logging import log_channel_problem

    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.default_role = MagicMock(spec=discord.Role)
    me = MagicMock(spec=discord.Member)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 999
    channel.name = "audit-log"
    channel.mention = "#audit-log"
    channel.guild.id = GUILD
    channel.permissions_for.side_effect = lambda target: SimpleNamespace(
        view_channel=target is guild.default_role, send_messages=True, embed_links=True
    )
    problem = log_channel_problem(channel, guild, me)
    assert problem is not None and "非公開" in problem
    # `@everyone` には問い合わせ、Bot には問い合わせない（公開判定は 1 回だけ）。
    assert [call.args[0] for call in channel.permissions_for.call_args_list] == [guild.default_role]


def test_log_channel_problem_checks_bot_permissions():
    from cogs.logging import log_channel_problem

    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.default_role = MagicMock(spec=discord.Role)
    channel = _fake_channel(public=False, can_send=False)
    me = MagicMock(spec=discord.Member)
    # @everyone は閲覧不可、Bot は送信不可。
    channel.permissions_for.side_effect = lambda target: SimpleNamespace(
        view_channel=False, send_messages=False, embed_links=True
    )
    problem = log_channel_problem(channel, guild, me)
    assert problem is not None and "メッセージを送信" in problem


def test_log_channel_problem_rejects_non_text_channel():
    from cogs.logging import log_channel_problem

    guild = MagicMock(spec=discord.Guild)
    voice = MagicMock(spec=discord.VoiceChannel)
    problem = log_channel_problem(voice, guild)
    assert problem is not None and "テキストチャンネル" in problem


def test_every_send_in_logging_cog_disables_mentions():
    """ログ送信は本文・表示名によるメンション誤爆を防ぐため、常に所有メンション無効。"""
    tree = ast.parse((ROOT / "cogs" / "logging.py").read_text(encoding="utf-8"))
    sends = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "send":
            continue
        # `ctx.send` は管理者への返信（Embed）であり、ログ送信ではない。
        if isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx":
            continue
        sends += 1
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        value = keywords.get("allowed_mentions")
        assert isinstance(value, ast.Call), "allowed_mentions を明示してください"
        assert isinstance(value.func, ast.Attribute) and value.func.attr == "none"
        assert isinstance(value.func.value, ast.Attribute) and value.func.value.attr == "AllowedMentions"
    assert sends >= 3, "送信箇所が見つかりません"


def test_log_embed_hides_content_when_absent():
    from cogs.logging import event_embed

    embed = event_embed(audit_service.LogEvent(event_type="message_delete", channel_id=1, message_id=2))
    names = [field.name for field in embed.fields]
    assert "本文" not in names
    assert "実行者" in names and "チャンネル" in names

    with_content = event_embed(
        audit_service.LogEvent(event_type="message_delete", channel_id=1, message_id=2, content="本文あり")
    )
    assert "本文あり" in [field.value for field in with_content.fields]
    assert any("不明（未特定）" in field.value for field in with_content.fields)


# --------------------------------------------------------------------------- #
# イベント受信（raw イベント・除外・Bot 投稿）
# --------------------------------------------------------------------------- #
async def _capture_events(bot, db, monkeypatch) -> list:
    """Cog の `_emit` を差し替え、受信したイベントだけを集める。"""
    await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    events: list[audit_service.LogEvent] = []

    async def fake_emit(guild, config, event, **kwargs):
        events.append(event)

    monkeypatch.setattr(cog, "_emit", fake_emit)
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.unavailable = False
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)
    return cog, events


async def test_raw_message_delete_records_uncached_message(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    payload = MagicMock(spec=discord.RawMessageDeleteEvent)
    payload.guild_id = GUILD
    payload.channel_id = 10
    payload.message_id = 20
    payload.cached_message = None
    await cog.on_raw_message_delete(payload)
    assert [event.event_type for event in events] == ["message_delete"]
    assert events[0].message_id == 20 and events[0].channel_id == 10
    assert events[0].content is None
    assert "取得できませんでした" in events[0].detail["notice"]


async def test_raw_message_delete_records_cached_content_and_skips_bots(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    author = MagicMock(spec=discord.Member)
    author.bot = False
    author.id = 42
    author.__str__ = lambda self: "投稿者"
    message = MagicMock(spec=discord.Message)
    message.author = author
    message.content = "消えた本文"
    message.created_at = datetime.now(UTC)
    message.attachments = []
    payload = MagicMock(spec=discord.RawMessageDeleteEvent)
    payload.guild_id = GUILD
    payload.channel_id = 10
    payload.message_id = 20
    payload.cached_message = message
    await cog.on_raw_message_delete(payload)
    assert events[0].content == "消えた本文"

    author.bot = True
    await cog.on_raw_message_delete(payload)
    assert len(events) == 1, "Bot の投稿は記録しない"


async def test_raw_message_delete_skips_excluded_and_log_channels(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    await audit_service.save_config(db, GUILD, updated_by=7, exclude_add=10)
    payload = MagicMock(spec=discord.RawMessageDeleteEvent)
    payload.guild_id = GUILD
    payload.channel_id = 10
    payload.message_id = 20
    payload.cached_message = None
    await cog.on_raw_message_delete(payload)
    assert events == []
    # ログ送信先自身も監視しない（無限ループ防止）。
    payload.channel_id = 999
    await cog.on_raw_message_delete(payload)
    assert events == []


async def test_raw_bulk_delete_uses_gateway_message_ids(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)

    async def fake_actor(*args, **kwargs):
        assert kwargs.get("count") == 3
        return 7, "モデレーター"

    monkeypatch.setattr(cog, "_audit_actor", fake_actor)
    payload = MagicMock(spec=discord.RawBulkMessageDeleteEvent)
    payload.guild_id = GUILD
    payload.channel_id = 10
    payload.message_ids = {1, 2, 3}
    payload.cached_messages = []
    await cog.on_raw_bulk_message_delete(payload)
    assert [event.event_type for event in events] == ["message_bulk_delete"]
    assert events[0].detail["count"] == "3 件"
    assert events[0].actor_id == 7
    assert "3 件は Bot のキャッシュに無い" in events[0].detail["notice"]


async def test_raw_message_edit_skips_unchanged_content(bot, db, monkeypatch):
    cog, events = await _capture_events(bot, db, monkeypatch)
    author = MagicMock(spec=discord.Member)
    author.bot = False
    author.id = 42
    author.__str__ = lambda self: "投稿者"
    cached = MagicMock(spec=discord.Message)
    cached.author = author
    cached.content = "同じ本文"
    payload = MagicMock(spec=discord.RawMessageUpdateEvent)
    payload.guild_id = GUILD
    payload.channel_id = 10
    payload.message_id = 20
    payload.data = {"content": "同じ本文"}
    payload.cached_message = cached
    await cog.on_raw_message_edit(payload)
    assert events == []
    payload.data = {"content": "新しい本文"}
    await cog.on_raw_message_edit(payload)
    assert [event.event_type for event in events] == ["message_edit"]
    assert events[0].content == "新しい本文"
    assert events[0].detail["before_content"] == "同じ本文"


# --------------------------------------------------------------------------- #
# 監査ログの照合（時間窓と取得上限）
# --------------------------------------------------------------------------- #
def _audit_entry(
    *,
    action: discord.AuditLogAction,
    target_id: int,
    created_at: datetime,
    user_id: int = 77,
    count: int | None = None,
) -> MagicMock:
    entry = MagicMock()
    entry.action = action
    entry.target = SimpleNamespace(id=target_id)
    entry.created_at = created_at
    entry.user_id = user_id
    entry.user = f"モデレーター{user_id}"
    entry.extra = SimpleNamespace(count=count)
    entry.before = {}
    entry.after = {}
    return entry


def _audit_guild(entries: list[MagicMock]) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD

    def audit_logs(**kwargs):
        async def iterator():
            for entry in entries:
                yield entry

        return iterator()

    guild.audit_logs = audit_logs
    return guild


async def test_audit_window_ignores_older_entries_beyond_the_limit(bot):
    """同じ種別の古い項目が多くても、窓内の一致 1 件だけで実行者を特定できる。"""
    now = datetime.now(UTC)
    entries = [_audit_entry(action=discord.AuditLogAction.kick, target_id=10, created_at=now)]
    entries += [
        _audit_entry(
            action=discord.AuditLogAction.kick,
            target_id=100 + index,
            created_at=now - timedelta(minutes=1 + index),
        )
        for index in range(20)
    ]
    cog = bot.get_cog("AuditLogging")
    candidates, complete = await cog._audit_candidates(_audit_guild(entries), happened_at=now)
    assert complete is True
    assert [candidate["target_id"] for candidate in candidates] == [10]
    assert await cog._audit_actor(_audit_guild(entries), discord.AuditLogAction.kick, 10, happened_at=now) == (
        77,
        "モデレーター77",
    )


async def test_audit_window_reports_incomplete_when_limit_is_hit(bot):
    """窓内だけで取得上限に達したら、実行者は未特定にする。"""
    now = datetime.now(UTC)
    entries = [
        _audit_entry(action=discord.AuditLogAction.kick, target_id=100 + index, created_at=now) for index in range(10)
    ]
    cog = bot.get_cog("AuditLogging")
    _candidates, complete = await cog._audit_candidates(_audit_guild(entries), happened_at=now)
    assert complete is False
    assert await cog._audit_actor(_audit_guild(entries), discord.AuditLogAction.kick, 10, happened_at=now) == (
        None,
        None,
    )


async def test_overwrite_changes_use_overwrite_audit_actions(bot):
    """権限上書きの実行者は `overwrite_*` から取り、別操作の実行者を流用しない。"""
    cog = bot.get_cog("AuditLogging")
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    calls: list[str] = []

    async def fake_actor(_guild, action, _target_id, **_kwargs):
        calls.append(action.name)
        if action is discord.AuditLogAction.overwrite_update:
            return 5, "上書きした人"
        return None, None

    cog._audit_actor = fake_actor
    assert await cog._overwrite_actor(guild, 10, datetime.now(UTC)) == (5, "上書きした人")
    assert calls == ["overwrite_create", "overwrite_update", "overwrite_delete"]

    async def conflicting_actor(_guild, action, _target_id, **_kwargs):
        if action is discord.AuditLogAction.overwrite_create:
            return 5, "A"
        if action is discord.AuditLogAction.overwrite_delete:
            return 6, "B"
        return None, None

    cog._audit_actor = conflicting_actor
    assert await cog._overwrite_actor(guild, 10, datetime.now(UTC)) == (None, None)


async def test_sending_and_disabling_are_serialized(bot, db, monkeypatch):
    """送信中の無効化は送信の完了を待つ（古い ON のまま送らない）。"""
    await _enabled(db)
    cog = bot.get_cog("AuditLogging")
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.unavailable = False
    guild.default_role = MagicMock(spec=discord.Role)
    guild.me = MagicMock(spec=discord.Member)
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_send(*_args, **_kwargs):
        started.set()
        await release.wait()

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 999
    channel.name = "audit-log"
    channel.mention = "#audit-log"
    channel.guild.id = GUILD
    channel.send = blocking_send
    channel.permissions_for.return_value = SimpleNamespace(view_channel=False, send_messages=True, embed_links=True)
    guild.get_channel.return_value = channel

    config = await audit_service.get_config(db, GUILD)
    send_task = asyncio.create_task(cog._emit(guild, config, audit_service.LogEvent(event_type="member_join")))
    await started.wait()

    ctx = MagicMock()
    ctx.interaction = None  # プレフィックス実行（返信は ctx.send）
    ctx.guild = guild
    ctx.author.id = 7
    ctx.author.__str__ = lambda self: "管理者"
    ctx.send = AsyncMock()
    disable_task = asyncio.create_task(cog._save(ctx, enabled=False))
    await asyncio.sleep(0.05)
    assert not disable_task.done(), "送信中の OFF は送信の完了を待つ"
    assert (await audit_service.get_config(db, GUILD)).enabled is True

    release.set()
    await asyncio.gather(send_task, disable_task)
    assert (await audit_service.get_config(db, GUILD)).enabled is False


# --------------------------------------------------------------------------- #
# スキーマ v12 への移行
# --------------------------------------------------------------------------- #
async def test_migration_from_v11_adds_audit_tables(tmp_path, monkeypatch):
    old_migrations = tuple(item for item in database_module.MIGRATIONS if item[0] <= 11)
    monkeypatch.setattr(database_module, "MIGRATIONS", old_migrations)
    path = tmp_path / "legacy.db"
    legacy = Database(path)
    await legacy.connect()
    assert await legacy.schema_version() == 11
    # 既存の設定行が移行で消えないことを、後で値ごと確認する。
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
        assert await upgraded.schema_version() == database_module.SCHEMA_VERSION
        cursor = await upgraded.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'audit_log_%'"
        )
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert tables == {"audit_log_config", "audit_log_events"}
        # 既存データは値ごとそのまま（移行で消さない）。
        cursor = await upgraded.conn.execute(
            "SELECT preset, dry_run, log_channel_id FROM guild_settings WHERE guild_id = 7"
        )
        row = await cursor.fetchone()
        await cursor.close()
        assert (row["preset"], row["dry_run"], row["log_channel_id"]) == ("strict", 0, 555)
        assert (await audit_service.get_config(upgraded, GUILD)).enabled is False
    finally:
        await upgraded.close()
