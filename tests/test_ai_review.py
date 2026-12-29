"""AI 判定の Cog 連携（足切り・ドライラン・処置の上限・ログ）のテスト。"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services import ai_moderation, detections, guild_settings, heat, moderation
from services.ai_moderation import AiOutcome, Judgment

GUIld = 99
CHANNEL = 11


def _member(*, administrator: bool = False, member_id: int = 42):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = False
    member.roles = []
    member.guild_permissions = discord.Permissions(administrator=administrator, send_messages=True)
    member.mention = f"<@{member_id}>"
    member.timeout = AsyncMock()
    member.send = AsyncMock()
    return member


def _log_channel():
    channel = MagicMock(spec=discord.TextChannel)
    sent = MagicMock()
    sent.id = 777
    channel.send = AsyncMock(return_value=sent)
    return channel


def _message(content: str, *, author=None, channel_id: int = CHANNEL):
    guild = MagicMock()
    guild.id = GUIld
    guild.name = "永山テストサーバー"
    guild.vanity_url_code = None
    guild.invites = AsyncMock(return_value=[])
    guild.get_channel = MagicMock(return_value=_log_channel())
    message = MagicMock()
    message.id = 500
    message.guild = guild
    message.author = author or _member()
    message.content = content
    message.mentions = []
    message.role_mentions = []
    message.mention_everyone = False
    message.channel = MagicMock()
    message.channel.id = channel_id
    message.channel.send = AsyncMock()
    message.delete = AsyncMock()
    return message


def _outcome(*, score: int, category: str = "harassment", confidence: float = 0.9, band="out", heat_value=8.0):
    judgment = Judgment(
        score=score, category=category, confidence=confidence, model="jev-1.14.0", input_tokens=100, latency_ms=5
    )
    settings = guild_settings.GuildSettings(guild_id=GUIld)
    band, heat_value, action, reason = ai_moderation.decide(judgment, settings, min_confidence=0.6)
    return AiOutcome(status="judged", judgment=judgment, band=band, heat=heat_value, action=action, reason=reason)


def _cog(bot):
    cog = bot.get_cog("AntiRaid")
    cog.ai.config = ai_moderation.AiConfig(api_key="test-key")
    cog.ai.reset_runtime_state()
    return cog


async def _enable(db, *, dry_run: bool = False, **fields):
    return await guild_settings.update_settings(
        db,
        GUIld,
        ai_moderation_enabled=True,
        ai_dry_run=dry_run,
        dry_run=False,
        log_channel_id=555,
        **fields,
    )


async def test_ai_disabled_by_default(bot, db):
    cog = _cog(bot)
    cog.ai.evaluate = AsyncMock()
    message = _message("これは普通の会話です")
    await cog.on_message(message)
    cog.ai.evaluate.assert_not_called()


async def test_ai_skips_exempt_and_moderators(bot, db):
    cog = _cog(bot)
    await guild_settings.update_settings(db, GUIld, ai_moderation_enabled=True, exempt_role_ids=[321])
    cog.ai.evaluate = AsyncMock()
    exempt_member = _member()
    exempt_member.roles = [MagicMock(id=321)]
    await cog.on_message(_message("普通の会話です", author=exempt_member))
    await cog.on_message(_message("普通の会話です", author=_member(administrator=True)))
    cog.ai.evaluate.assert_not_called()


async def test_ai_skips_excluded_channels(bot, db):
    cog = _cog(bot)
    await _enable(db, ai_excluded_channel_ids=[CHANNEL])
    cog.ai.evaluate = AsyncMock()
    await cog.on_message(_message("これは普通の会話です"))
    cog.ai.evaluate.assert_not_called()


async def test_ai_skips_messages_with_local_signals(bot, db):
    """リンク・連投など既存のローカル検知に当たった投稿は AI に送らない。"""
    cog = _cog(bot)
    await _enable(db)
    cog.ai.evaluate = AsyncMock()
    await cog.on_message(_message("https://example.com/page"))
    cog.ai.evaluate.assert_not_called()


async def test_ai_dry_run_only_logs(bot, db):
    cog = _cog(bot)
    await _enable(db, dry_run=True)
    cog.ai.evaluate = AsyncMock(return_value=_outcome(score=90))
    message = _message("お前は無能だ、消えろ")
    await cog.on_message(message)

    message.delete.assert_not_awaited()
    message.author.timeout.assert_not_awaited()
    # Heat も加算しない（シャドウ判定）。
    assert await heat.get_heat(db, GUIld, message.author.id) == 0.0
    rows = await detections.recent(db, guild_id=GUIld)
    assert rows and rows[0].action == "log_only" and rows[0].dry_run is True
    cursor = await db.conn.execute("SELECT * FROM ai_detections WHERE guild_id = ?", (GUIld,))
    ai_rows = await cursor.fetchall()
    await cursor.close()
    assert ai_rows and ai_rows[0]["score"] == 90 and ai_rows[0]["dry_run"] == 1


async def test_ai_out_band_deletes_and_times_out(bot, db):
    cog = _cog(bot)
    await _enable(db, dry_run=False)
    cog.ai.evaluate = AsyncMock(return_value=_outcome(score=90))
    message = _message("お前は無能だ、消えろ")
    await cog.on_message(message)

    message.delete.assert_awaited()
    message.author.timeout.assert_awaited()
    rows = await detections.recent(db, guild_id=GUIld)
    assert rows and rows[0].action == "timeout" and rows[0].dry_run is False
    history = await moderation.history_for_user(db, GUIld, message.author.id)
    assert history and history[0].action == moderation.ACTION_TIMEOUT
    assert await heat.get_heat(db, GUIld, message.author.id) >= 7.99


async def test_ai_gray_band_only_adds_heat(bot, db, monkeypatch):
    # CI 負荷で add → get_heat の間に時間が経っても、減衰（1.0/分）で閾値を外さないように時刻を固定する。
    frozen = datetime.now(UTC)
    monkeypatch.setattr(heat, "_now", lambda: frozen)
    cog = _cog(bot)
    await _enable(db, dry_run=False)
    cog.ai.evaluate = AsyncMock(return_value=_outcome(score=50, band="gray"))
    message = _message("少しきつい言い方かもしれません")
    await cog.on_message(message)

    message.delete.assert_not_awaited()
    message.author.timeout.assert_not_awaited()
    rows = await detections.recent(db, guild_id=GUIld)
    assert rows and rows[0].action == "ai_heat"
    assert await heat.get_heat(db, GUIld, message.author.id) == pytest.approx(3.0, rel=1e-3)


async def test_ai_never_kicks_or_bans_even_with_unsafe_action(bot, db):
    """保存済みの設定が壊れていても、AI から Kick / BAN は実行しない。"""
    cog = _cog(bot)
    await guild_settings.update_settings(db, GUIld, ai_moderation_enabled=True, ai_dry_run=False, dry_run=False)
    settings = await guild_settings.get_settings(db, GUIld)
    settings.ai_out_action = "ban"  # 手作業で壊れた値を模擬
    cog.ai.evaluate = AsyncMock(return_value=_outcome(score=95))
    message = _message("消えろ")
    await cog._ai_review(message, settings)
    assert message.author.timeout.await_count == 1
    assert not hasattr(message.author, "ban") or not message.author.ban.called


async def test_settings_disabled_during_evaluation_are_respected(bot, db):
    """判定待機中に `/ai off` されたら、古い設定で処罰しない。"""
    cog = _cog(bot)
    await _enable(db, dry_run=False)

    async def fake_evaluate(guild_id, settings, text):
        await guild_settings.update_settings(db, GUIld, ai_moderation_enabled=False)
        return _outcome(score=90)

    cog.ai.evaluate = fake_evaluate
    message = _message("お前は無能だ、消えろ")
    await cog.on_message(message)
    message.delete.assert_not_awaited()
    message.author.timeout.assert_not_awaited()
    assert await detections.recent(db, guild_id=GUIld) == []


async def test_thresholds_changed_during_evaluation_are_respected(bot, db):
    """判定待機中にしきい値が上がったら、最新のしきい値で帯を計算し直す。"""
    cog = _cog(bot)
    await _enable(db, dry_run=False)

    async def fake_evaluate(guild_id, settings, text):
        await guild_settings.update_settings(db, GUIld, ai_out_threshold=99, ai_gray_threshold=98)
        return _outcome(score=90)

    cog.ai.evaluate = fake_evaluate
    message = _message("お前は無能だ、消えろ")
    await cog.on_message(message)
    message.delete.assert_not_awaited()
    assert await detections.recent(db, guild_id=GUIld) == []


async def test_alert_embed_shows_the_resolved_model(bot, db):
    from cogs.antiraid import _ai_alert_embed

    embed = _ai_alert_embed(_member(), _outcome(score=90), heat=8.0, stage="timeout", dry_run=False)
    fields = {field.name: field.value for field in embed.fields}
    assert fields["モデル"] == "jev-1.14.0"
    assert fields["悪質度"] == "90/100"


async def test_ai_band_none_is_not_logged(bot, db):
    cog = _cog(bot)
    await _enable(db, dry_run=False)
    outcome = _outcome(score=10, category="safe", confidence=0.95)
    cog.ai.evaluate = AsyncMock(return_value=outcome)
    await cog._ai_review(_message("今日はいい天気ですね"), await guild_settings.get_settings(db, GUIld))
    rows = await detections.recent(db, guild_id=GUIld)
    assert rows == []


async def test_setup_step5_draft_round_trip(bot, db):
    """`/setup` の下書き（AI 設定）が保存され、ダッシュボードへ反映される。"""
    from cogs import setup

    await guild_settings.update_settings(db, GUIld, preset="standard")
    settings = await guild_settings.get_settings(db, GUIld)
    draft = setup._draft_from_settings(settings)
    assert draft["ai_moderation_enabled"] is False
    assert draft["ai_dry_run"] is True

    draft.update(
        ai_moderation_enabled=True,
        ai_dry_run=False,
        ai_out_threshold=80,
        ai_gray_threshold=30,
        ai_out_action="warn",
        ai_min_confidence=0.7,
        ai_excluded_channel_ids=[CHANNEL],
    )
    updated = await setup._apply_draft(bot, GUIld, draft)
    assert updated.ai_moderation_enabled is True
    assert updated.ai_dry_run is False
    assert updated.ai_out_threshold == 80
    assert updated.ai_gray_threshold == 30
    assert updated.ai_out_action == "warn"
    assert updated.ai_min_confidence == pytest.approx(0.7)
    assert updated.ai_excluded_channel_ids == [CHANNEL]


def test_step5_embed_discloses_external_sending():
    from cogs import setup

    embed = setup.step5_embed(
        {
            "ai_moderation_enabled": True,
            "ai_dry_run": True,
            "ai_gray_threshold": 40,
            "ai_out_threshold": 70,
            "ai_gray_heat": 3.0,
            "ai_out_heat": 8.0,
            "ai_out_action": "timeout",
            "ai_excluded_channel_ids": [],
        }
    )
    data = embed.to_dict()
    text = "\n".join(f"{field.get('name')}:{field.get('value')}" for field in data.get("fields", []))
    text += "\n" + str(data.get("title", "")) + "\n" + str(data.get("description", ""))
    assert "TypeSafe" in text and "Jev AI" in text
    assert "Kick / BAN" in text
    assert "いつでも OFF" in text
