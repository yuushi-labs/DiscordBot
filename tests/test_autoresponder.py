"""キーワード自動応答（`services/autoresponder.py`・`cogs/autorespond.py`）のテスト。

- トリガー検証（部分一致・完全一致・前方一致・安全な正規表現・ReDoS 拒否・長さ/制御文字）
- 照合（正規化・最初に一致した 1 件・無効ルール・1 メッセージ 1 回）と変数展開
- 設定（既定 OFF・revision・クールダウンのクランプ・除外/許可ロール・監査）
- ルール（追加・重複・上限・変更・削除・別ギルドの分離）
- Cog 側: Bot/Webhook/DM 無視、`AllowedMentions.none()`、クールダウン（チャンネル/ユーザー）、
  除外ロール/チャンネル（スレッドは親）、許可ロール、ドライラン、NGワードとの競合回避、
  ヒット数・詳細監査ログ、OFF のキャッシュ、HTTP 失敗で落ちないこと
- `/autorespond` コマンド（status / toggle / add / remove / list / cooldown / exclude / allow / test）
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import autorespond as autorespond_cog
from services import autoresponder, guild_settings, ngword
from services import logging as audit_service

GUILD = 9100
OTHER_GUILD = 9200
USER = 5100
OTHER_USER = 5101
CHANNEL = 110
OTHER_CHANNEL = 111
LOG_CHANNEL = 555
AUDIT_CHANNEL = 556
RULE_ROLE = 70
EXCLUDED_ROLE = 71
REQUIRED_ROLE = 72


# --------------------------------------------------------------------------- #
# 検証・照合（サービス）
# --------------------------------------------------------------------------- #
def test_validate_trigger_types_and_plain_normalization():
    assert autoresponder.validate_trigger_type(" EXACT ") == "exact"
    with pytest.raises(ValueError):
        autoresponder.validate_trigger_type("glob")
    # NFKC・空白圧縮・大文字小文字のそろえ。
    display, key = autoresponder.validate_trigger("contains", "  申請方法  ")
    assert display == "申請方法"
    assert key == "申請方法"
    _, key = autoresponder.validate_trigger("exact", "Ｈｅｌｌｏ　ＷＯＲＬＤ")
    assert key == "hello world"
    # 1 文字は完全一致だけ許可（部分一致・前方一致は誤爆しやすいので拒否）。
    assert autoresponder.validate_trigger("exact", "!")[1] == "!"
    with pytest.raises(ValueError):
        autoresponder.validate_trigger("contains", "あ")
    with pytest.raises(ValueError):
        autoresponder.validate_trigger("startswith", "a")
    with pytest.raises(ValueError):
        autoresponder.validate_trigger("contains", "改行\nあり")
    with pytest.raises(ValueError):
        autoresponder.validate_trigger("contains", "ゼロ幅\u200bあり")
    with pytest.raises(ValueError):
        autoresponder.validate_trigger("contains", "x" * (autoresponder.MAX_TRIGGER_LENGTH + 1))
    with pytest.raises(ValueError):
        autoresponder.validate_trigger("contains", "   ")
    with pytest.raises(ValueError):
        autoresponder.validate_trigger("contains", 123)  # type: ignore[arg-type]


def test_validate_trigger_regex_reuses_ngword_safety_check():
    display, key = autoresponder.validate_trigger("regex", " 申請\\d+ ")
    assert display == "申請\\d+"
    assert key == "申請\\d+"
    dangerous = ["(a+)+", "(a*)*", "(a|ab)+", r"(a)\1", r"\w*\w*", "a{1,100}", "(", "x" * 120]
    for pattern in dangerous:
        with pytest.raises(ValueError):
            autoresponder.validate_trigger("regex", pattern)


def test_clean_reply_and_clamp_cooldown():
    assert autoresponder.clean_reply("  こんにちは\r\n世界  ") == "こんにちは\n世界"
    for bad in ("", "   ", "制御\x00あり", "x" * (autoresponder.MAX_REPLY_LENGTH + 1), 123):
        with pytest.raises(ValueError):
            autoresponder.clean_reply(bad)
    assert autoresponder.clamp_cooldown(-5) == 0
    assert autoresponder.clamp_cooldown(10) == 10
    assert autoresponder.clamp_cooldown("99999") == autoresponder.MAX_COOLDOWN_SECONDS
    for bad in (True, "abc", None):
        with pytest.raises(ValueError):
            autoresponder.clamp_cooldown(bad)


def _rule(
    rule_id: int = 1,
    *,
    trigger_type: str = "contains",
    trigger: str = "申請方法",
    reply: str = "こちらから",
    enabled: bool = True,
) -> autoresponder.AutoresponderRule:
    _, key = autoresponder.validate_trigger(trigger_type, trigger)
    return autoresponder.AutoresponderRule(
        id=rule_id,
        guild_id=GUILD,
        trigger_type=trigger_type,
        trigger=trigger,
        match_key=key,
        reply=reply,
        enabled=enabled,
    )


def test_matching_plain_types_with_normalization():
    contains = _rule(1, trigger_type="contains", trigger="申請方法")
    assert autoresponder.matches_rule(contains, "申請方法を教えてください")
    assert autoresponder.matches_rule(contains, "　申請方法　を教えて")
    assert not autoresponder.matches_rule(contains, "料理の方法")

    exact = _rule(2, trigger_type="exact", trigger="Help Me")
    assert autoresponder.matches_rule(exact, "  ｈｅｌｐ   ｍｅ  ")
    assert not autoresponder.matches_rule(exact, "please help me")
    assert not autoresponder.matches_rule(exact, "help me!")

    starts = _rule(3, trigger_type="startswith", trigger="申請")
    assert autoresponder.matches_rule(starts, "申請方法を教えて")
    assert not autoresponder.matches_rule(starts, "途中で申請する")

    assert not autoresponder.matches_rule(contains, "")


def test_matching_regex_and_unsafe_saved_regex_is_not_used():
    regex = _rule(1, trigger_type="regex", trigger=r"申請\s*(方法|フォーム)")
    assert autoresponder.matches_rule(regex, "申請 フォームはどこ")
    assert not autoresponder.matches_rule(regex, "申請書類")
    # 保存済みのパターンが危険な構造でも、照合時に再確認して使わない。
    unsafe = autoresponder.AutoresponderRule(
        id=2, guild_id=GUILD, trigger_type="regex", trigger="((a+))+", match_key="((a+))+", reply="x"
    )
    assert not autoresponder.matches_rule(unsafe, "a" * 50)


def test_find_match_returns_first_enabled_match_only():
    disabled = _rule(1, trigger="申請", enabled=False)
    first = _rule(2, trigger="申請方法")
    second = _rule(3, trigger="方法")
    assert autoresponder.find_match([disabled, first, second], "申請方法") is first
    assert autoresponder.find_match([disabled], "申請") is None
    assert autoresponder.find_match([first], "無関係") is None


def test_find_match_truncates_to_ngword_scan_limit_and_preview_reports_disabled_rule():
    rule = _rule(1, trigger="申請方法")
    # NGワードと同じ上限（2000 文字）で切るので、それより後ろの語には一致しない。
    assert autoresponder.find_match([rule], "あ" * ngword.MAX_SCAN_CHARS + "申請方法") is None
    assert autoresponder.find_match([rule], "あ" * (ngword.MAX_SCAN_CHARS - 4) + "申請方法") is rule
    settings = autoresponder.AutoresponderSettings(guild_id=GUILD, enabled=True)
    disabled = _rule(2, trigger="申請方法", enabled=False)
    result = autoresponder.preview(settings, [disabled], "申請方法")
    assert result["matched"] is False
    assert result["disabled_rule"] is disabled
    matched = autoresponder.preview(settings, [rule], "申請方法")
    assert matched["matched"] is True and matched["disabled_rule"] is None


def test_render_reply_uses_tag_variables_and_caps_length():
    rendered = autoresponder.render_reply(
        "{user} / {mention} / {server} / {channel}",
        user="ゆうし",
        mention="<@1>",
        server="永山サーバー",
        channel="<#9>",
    )
    assert rendered == "ゆうし / <@1> / 永山サーバー / <#9>"
    assert "{unknown}" in autoresponder.render_reply("{unknown}", user="u", mention="m", server="s", channel="c")
    # 展開後の上限は Discord の 1 メッセージ上限（2000 文字）。
    assert (
        len(autoresponder.render_reply("あ" * 5000, user="u", mention="m", server="s", channel="c"))
        == autoresponder.MAX_RENDERED_REPLY_LENGTH
    )
    # 1800 文字を超えても 2000 文字以内なら、変数展開で末尾が切られずに全部残る。
    template = "あ" * 1790 + "{user}"
    rendered = autoresponder.render_reply(
        template, user="ゆうし", mention="<@1>", server="永山サーバー", channel="<#9>"
    )
    assert rendered == "あ" * 1790 + "ゆうし"
    assert len(rendered) == 1793
    # 2000 文字を超える展開だけが 2000 文字に切り詰められる。
    oversized = autoresponder.render_reply(
        "あ" * 1995 + "{user}", user="ゆうしさんです", mention="<@1>", server="s", channel="c"
    )
    assert len(oversized) == autoresponder.MAX_RENDERED_REPLY_LENGTH


def test_channel_excluded_and_author_blocked():
    settings = autoresponder.AutoresponderSettings(
        guild_id=GUILD,
        excluded_channel_ids=[CHANNEL],
        excluded_role_ids=[EXCLUDED_ROLE],
        required_role_ids=[REQUIRED_ROLE],
    )
    assert autoresponder.channel_excluded(settings, channel_id=CHANNEL)
    assert autoresponder.channel_excluded(settings, channel_id=999, parent_id=CHANNEL)
    assert not autoresponder.channel_excluded(settings, channel_id=999, parent_id=888)
    # 除外ロールは誰でもブロック。
    assert autoresponder.author_blocked(settings, {EXCLUDED_ROLE, REQUIRED_ROLE})
    # 許可ロールがあるときは持っていない人をブロック。
    assert autoresponder.author_blocked(settings, {RULE_ROLE})
    assert not autoresponder.author_blocked(settings, {REQUIRED_ROLE})
    # 許可ロールが空なら誰でも通す。
    plain = autoresponder.AutoresponderSettings(guild_id=GUILD)
    assert not autoresponder.author_blocked(plain, set())


# --------------------------------------------------------------------------- #
# DB（設定・ルール・移行）
# --------------------------------------------------------------------------- #
async def test_settings_default_off_and_update_with_revision_audit(db):
    assert await autoresponder.has_settings(db, GUILD) is False
    settings = await autoresponder.get_settings(db, GUILD)
    assert settings.enabled is False
    assert settings.cooldown_seconds == autoresponder.DEFAULT_COOLDOWN_SECONDS
    assert settings.revision == 0
    assert await autoresponder.has_settings(db, GUILD) is False

    changes: dict[str, tuple[object, object]] = {}
    saved = await autoresponder.update_settings(
        db,
        GUILD,
        enabled=True,
        cooldown_seconds=99999,
        excluded_role_ids=[EXCLUDED_ROLE],
        excluded_channel_ids=[CHANNEL],
        required_role_ids=[REQUIRED_ROLE],
        expected_revision=0,
        changes=changes,
        audit={
            "actor": "tester",
            "actor_id": 12,
            "action": "autoresponder.update",
            "detail": {"before": {}, "changes": {"enabled": True}},
        },
    )
    assert saved.enabled is True
    assert saved.cooldown_seconds == autoresponder.MAX_COOLDOWN_SECONDS
    assert saved.revision == 1
    assert saved.excluded_role_ids == [EXCLUDED_ROLE]
    assert saved.excluded_channel_ids == [CHANNEL]
    assert saved.required_role_ids == [REQUIRED_ROLE]
    assert saved.updated_by == 12
    assert changes["enabled"] == (False, True)
    assert "cooldown_seconds" in changes

    # 古い revision での保存は RevisionConflict。
    with pytest.raises(autoresponder.RevisionConflict):  # type: ignore[attr-defined]
        await autoresponder.update_settings(db, GUILD, enabled=False, expected_revision=0)
    again = await autoresponder.get_settings(db, GUILD)
    assert again.enabled is True and again.revision == 1

    cursor = await db.conn.execute("SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id", (GUILD,))
    rows = await cursor.fetchall()
    await cursor.close()
    assert [row["action"] for row in rows] == ["autoresponder.update"]


async def test_settings_rejects_everyone_and_invalid_values(db):
    with pytest.raises(ValueError):
        await autoresponder.update_settings(db, GUILD, excluded_role_ids=[GUILD])
    with pytest.raises(ValueError):
        await autoresponder.update_settings(db, GUILD, required_role_ids=[GUILD])
    with pytest.raises(ValueError):
        await autoresponder.update_settings(db, GUILD, cooldown_seconds="abc")
    with pytest.raises(ValueError):
        await autoresponder.update_settings(db, GUILD, cooldown_seconds=True)
    with pytest.raises(ValueError):
        await autoresponder.update_settings(db, GUILD, enabled="maybe")
    with pytest.raises(ValueError):
        await autoresponder.update_settings(db, GUILD, unknown_key=1)
    assert await autoresponder.has_settings(db, GUILD) is False


async def test_rule_crud_bumps_revision_and_isolates_guilds(db):
    rule = await autoresponder.add_rule(
        db, GUILD, trigger_type="contains", trigger="申請方法", reply="こちら {user}", created_by=USER
    )
    assert rule.id >= 1 and rule.enabled is True and rule.hits == 0
    settings = await autoresponder.get_settings(db, GUILD)
    assert settings.revision == 1
    assert settings.enabled is False  # ルール追加だけでは ON にしない

    # 重複（正規化して同じ）は拒否。
    with pytest.raises(ValueError):
        await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="申請方法", reply="x")
    with pytest.raises(ValueError):
        await autoresponder.add_rule(
            db, GUILD, trigger_type="contains", trigger="申請方法", reply="x", expected_revision=0
        )
    # 古い revision での追加は競合。
    with pytest.raises(autoresponder.RevisionConflict):  # type: ignore[attr-defined]
        await autoresponder.add_rule(db, GUILD, trigger_type="exact", trigger="hello", reply="x", expected_revision=0)
    # 別ギルドでは見えず、取り出せず、削除できない。
    assert await autoresponder.get_rule(db, OTHER_GUILD, rule.id) is None
    assert await autoresponder.remove_rule(db, OTHER_GUILD, rule.id) is None
    assert await autoresponder.list_rules(db, OTHER_GUILD) == []

    current = await autoresponder.get_settings(db, GUILD)
    updated = await autoresponder.update_rule(
        db,
        GUILD,
        rule.id,
        trigger_type="startswith",
        trigger="申請",
        reply="変更後",
        enabled=False,
        updated_by=USER,
        expected_revision=current.revision,
    )
    assert updated is not None
    assert updated.trigger_type == "startswith"
    assert updated.match_key == "申請"
    assert updated.reply == "変更後"
    assert updated.enabled is False
    assert (await autoresponder.get_settings(db, GUILD)).revision == current.revision + 1

    current = await autoresponder.get_settings(db, GUILD)
    removed = await autoresponder.remove_rule(db, GUILD, rule.id, updated_by=USER, expected_revision=current.revision)
    assert removed is not None and removed.id == rule.id
    assert await autoresponder.list_rules(db, GUILD) == []
    assert (await autoresponder.get_settings(db, GUILD)).revision == current.revision + 1
    assert await autoresponder.update_rule(db, GUILD, 999, reply="x") is None


async def test_rule_add_enforces_max_rules(db, monkeypatch):
    monkeypatch.setattr(autoresponder, "MAX_RULES_PER_GUILD", 2)
    await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="ひとつめ", reply="a")
    await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="ふたつめ", reply="b")
    with pytest.raises(ValueError):
        await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="みっつめ", reply="c")
    assert len(await autoresponder.list_rules(db, GUILD)) == 2


async def test_increment_hits(db):
    rule = await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="申請方法", reply="x")
    await autoresponder.increment_hits(db, GUILD, rule.id)
    await autoresponder.increment_hits(db, GUILD, rule.id)
    fetched = await autoresponder.get_rule(db, GUILD, rule.id)
    assert fetched is not None and fetched.hits == 2


async def test_noop_settings_and_rule_saves_do_not_bump_revision_or_audit(db):
    saved = await autoresponder.update_settings(
        db, GUILD, enabled=True, cooldown_seconds=20, audit={"actor": "tester", "actor_id": 1, "detail": {}}
    )
    changes: dict[str, tuple[object, object]] = {}
    again = await autoresponder.update_settings(
        db,
        GUILD,
        enabled=True,
        cooldown_seconds=20,
        expected_revision=saved.revision,
        changes=changes,
        audit={"actor": "tester", "actor_id": 1, "detail": {}},
    )
    assert again.revision == saved.revision == 1
    assert changes == {}
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM dashboard_audit_logs WHERE guild_id = ?", (GUILD,))
    row = await cursor.fetchone()
    await cursor.close()
    assert int(row["n"]) == 1  # 変わらない保存では監査ログを増やさない

    rule = await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="申請方法", reply="こちら")
    current = await autoresponder.get_settings(db, GUILD)
    same = await autoresponder.update_rule(
        db,
        GUILD,
        rule.id,
        trigger_type="contains",
        trigger="申請方法",
        reply="こちら",
        enabled=True,
        expected_revision=current.revision,
        audit={"actor": "tester", "actor_id": 1, "detail": {}},
    )
    assert same is not None and same.updated_at == rule.updated_at
    assert (await autoresponder.get_settings(db, GUILD)).revision == current.revision


async def test_migrate_from_v41_adds_autoresponder_tables_and_keeps_data(tmp_path):
    import aiosqlite

    from services import database as database_module

    path = tmp_path / "v41.db"
    conn = await aiosqlite.connect(path)
    for version, script in database_module.MIGRATIONS:
        if version > 41:
            break
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (41)")
    await conn.execute("INSERT INTO guild_settings (guild_id, admin_role_ids, updated_at) VALUES (7, '[11]', 'x')")
    await conn.execute("INSERT INTO ngword_automod (guild_id, enabled) VALUES (7, 1)")
    await conn.commit()
    await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        assert database_module.SCHEMA_VERSION >= 42
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"autoresponder_settings", "autoresponder_rules"} <= tables
        cursor = await database.conn.execute("SELECT enabled FROM ngword_automod WHERE guild_id = 7")
        row = await cursor.fetchone()
        await cursor.close()
        assert row["enabled"] == 1
        assert await autoresponder.has_settings(database, GUILD) is False
        settings = await autoresponder.get_settings(database, GUILD)
        assert settings.enabled is False and settings.revision == 0
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# Cog: メッセージ受信時の判定
# --------------------------------------------------------------------------- #
def _member(member_id: int = USER, *, role_ids: tuple[int, ...] = (), bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = bot
    member.roles = [SimpleNamespace(id=role_id) for role_id in role_ids]
    member.display_name = "ゆうし"
    member.mention = f"<@{member_id}>"
    member.guild_permissions = discord.Permissions.none()
    return member


def _channel(channel_id: int = CHANNEL, *, parent_id: int | None = None) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.parent_id = parent_id
    return channel


def _message(
    content: str,
    *,
    author: MagicMock,
    channel: MagicMock,
    message_id: int = 500,
    guild: object | None = None,
    webhook_id: int | None = None,
    message_type: discord.MessageType = discord.MessageType.default,
) -> MagicMock:
    message = MagicMock()
    message.id = message_id
    message.guild = guild if guild is not None else SimpleNamespace(id=GUILD, name="永山テストサーバー")
    message.author = author
    message.content = content
    message.webhook_id = webhook_id
    message.type = message_type
    message.channel = channel
    message.reply = AsyncMock()
    return message


@pytest.fixture
def _fixed_clock(bot, monkeypatch):
    """`bot` のあとに読み込まれた実際の Cog モジュールの単調時計を差し替える。"""
    cog = bot.get_cog("Autoresponder")
    assert cog is not None
    module = sys.modules[type(cog).__module__]
    clock = {"now": 1000.0}
    monkeypatch.setattr(module, "_monotonic", lambda: clock["now"])
    return clock


def _cog(bot) -> autorespond_cog.Autoresponder:
    cog = bot.get_cog("Autoresponder")
    assert cog is not None
    return cog


async def _enable(
    db,
    *,
    dry_run: bool = False,
    cooldown: int = 10,
    trigger_type: str = "contains",
    trigger: str = "申請方法",
    reply: str = "こちらから申請してください（{user}・{server}・{channel}）",
    enabled: bool = True,
    excluded_role_ids: list[int] | None = None,
    excluded_channel_ids: list[int] | None = None,
    required_role_ids: list[int] | None = None,
) -> autoresponder.AutoresponderRule:
    await guild_settings.update_settings(db, GUILD, dry_run=dry_run)
    await autoresponder.update_settings(
        db,
        GUILD,
        enabled=True,
        cooldown_seconds=cooldown,
        excluded_role_ids=excluded_role_ids or [],
        excluded_channel_ids=excluded_channel_ids or [],
        required_role_ids=required_role_ids or [],
    )
    return await autoresponder.add_rule(
        db, GUILD, trigger_type=trigger_type, trigger=trigger, reply=reply, enabled=enabled
    )


async def _audit_events(db, event_type: str) -> list[dict]:
    cursor = await db.conn.execute(
        "SELECT event_type, content, detail FROM audit_log_events WHERE guild_id = ? AND event_type = ? ORDER BY id",
        (GUILD, event_type),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        {"event_type": row["event_type"], "content": row["content"], "detail": json.loads(row["detail"] or "{}")}
        for row in rows
    ]


async def test_cog_off_by_default_does_nothing(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    await autoresponder.update_settings(db, GUILD, enabled=False)
    await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="申請方法", reply="こちら")
    cog = _cog(bot)
    message = _message("申請方法を教えて", author=_member(), channel=_channel())
    await cog.on_message(message)
    message.reply.assert_not_awaited()


async def test_cog_replies_once_with_allowed_mentions_none_and_counts_hit(bot, db):
    rule = await _enable(db)
    cog = _cog(bot)
    cog.invalidate_cache()
    channel = _channel()
    message = _message("申請方法を教えてください", author=_member(), channel=channel)
    await cog.on_message(message)
    message.reply.assert_awaited_once()
    args, kwargs = message.reply.call_args
    assert args[0] == "こちらから申請してください（ゆうし・永山テストサーバー・<#110>）"
    assert kwargs["mention_author"] is False
    mentions = kwargs["allowed_mentions"]
    assert isinstance(mentions, discord.AllowedMentions)
    assert mentions.everyone is False and mentions.users is False and mentions.roles is False
    fetched = await autoresponder.get_rule(db, GUILD, rule.id)
    assert fetched is not None and fetched.hits == 1


async def test_cog_ignores_bots_webhooks_and_dms(bot, db):
    await _enable(db)
    cog = _cog(bot)
    cog.invalidate_cache()
    bot_msg = _message("申請方法", author=_member(bot=True), channel=_channel())
    await cog.on_message(bot_msg)
    bot_msg.reply.assert_not_awaited()

    hook_msg = _message("申請方法", author=_member(), channel=_channel(), webhook_id=12345)
    await cog.on_message(hook_msg)
    hook_msg.reply.assert_not_awaited()

    dm_msg = _message("申請方法", author=_member(), channel=_channel(), guild=None)
    dm_msg.guild = None
    await cog.on_message(dm_msg)
    dm_msg.reply.assert_not_awaited()

    system_msg = _message("申請方法", author=_member(), channel=_channel(), message_type=discord.MessageType.pins_add)
    await cog.on_message(system_msg)
    system_msg.reply.assert_not_awaited()

    reply_msg = _message("申請方法", author=_member(), channel=_channel(), message_type=discord.MessageType.reply)
    await cog.on_message(reply_msg)
    reply_msg.reply.assert_awaited_once()


async def test_cog_cooldown_blocks_same_channel_and_same_user(bot, db, _fixed_clock):
    await _enable(db, cooldown=10)
    cog = _cog(bot)
    cog.invalidate_cache()
    author = _member()
    channel = _channel()
    first = _message("申請方法", author=author, channel=channel, message_id=1)
    await cog.on_message(first)
    first.reply.assert_awaited_once()

    # 同じユーザー・同じチャンネルはクールダウン中。
    second = _message("申請方法", author=author, channel=channel, message_id=2)
    await cog.on_message(second)
    second.reply.assert_not_awaited()

    # 同じチャンネル・別のユーザーもクールダウン中（チャンネル単位）。
    other_user = _message("申請方法", author=_member(OTHER_USER), channel=channel, message_id=3)
    await cog.on_message(other_user)
    other_user.reply.assert_not_awaited()

    # 同じユーザー・別のチャンネルもクールダウン中（ユーザー単位）。
    other_channel = _channel(OTHER_CHANNEL)
    same_user_other_channel = _message("申請方法", author=author, channel=other_channel, message_id=4)
    await cog.on_message(same_user_other_channel)
    same_user_other_channel.reply.assert_not_awaited()

    # クールダウンを過ぎたら返信する。
    _fixed_clock["now"] += 11
    after = _message("申請方法", author=author, channel=channel, message_id=5)
    await cog.on_message(after)
    after.reply.assert_awaited_once()


async def test_cog_cooldown_zero_disables_cooldown(bot, db):
    await _enable(db, cooldown=0)
    cog = _cog(bot)
    cog.invalidate_cache()
    for idx in range(3):
        message = _message("申請方法", author=_member(), channel=_channel(), message_id=100 + idx)
        await cog.on_message(message)
        message.reply.assert_awaited_once()


async def test_cog_respects_excluded_and_required_roles_and_channels(bot, db):
    await _enable(
        db, excluded_role_ids=[EXCLUDED_ROLE], excluded_channel_ids=[OTHER_CHANNEL], required_role_ids=[REQUIRED_ROLE]
    )
    cog = _cog(bot)
    cog.invalidate_cache()

    # 除外ロールを持つ人は拒否（許可ロールも持っていても除外が優先）。
    excluded = _message("申請方法", author=_member(role_ids=(EXCLUDED_ROLE, REQUIRED_ROLE)), channel=_channel())
    await cog.on_message(excluded)
    excluded.reply.assert_not_awaited()

    # 許可ロールを持たない人は拒否。
    not_allowed = _message("申請方法", author=_member(role_ids=(RULE_ROLE,)), channel=_channel())
    await cog.on_message(not_allowed)
    not_allowed.reply.assert_not_awaited()

    # 除外チャンネルは拒否。
    excluded_channel = _message("申請方法", author=_member(role_ids=(REQUIRED_ROLE,)), channel=_channel(OTHER_CHANNEL))
    await cog.on_message(excluded_channel)
    excluded_channel.reply.assert_not_awaited()

    # スレッドは親チャンネルが除外なら拒否。
    thread = _message(
        "申請方法", author=_member(role_ids=(REQUIRED_ROLE,)), channel=_channel(999, parent_id=OTHER_CHANNEL)
    )
    await cog.on_message(thread)
    thread.reply.assert_not_awaited()

    # 許可ロールを持ち、除外されていないチャンネルなら返信。
    allowed = _message("申請方法", author=_member(role_ids=(REQUIRED_ROLE,)), channel=_channel())
    await cog.on_message(allowed)
    allowed.reply.assert_awaited_once()


async def test_cog_dry_run_records_only_and_does_not_send(bot, db):
    rule = await _enable(db, dry_run=True)
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=AUDIT_CHANNEL, enabled=True)
    cog = _cog(bot)
    cog.invalidate_cache()
    message = _message("申請方法", author=_member(), channel=_channel())
    await cog.on_message(message)
    message.reply.assert_not_awaited()
    fetched = await autoresponder.get_rule(db, GUILD, rule.id)
    assert fetched is not None and fetched.hits == 0
    events = await _audit_events(db, "autoresponder_dry_run")
    assert len(events) == 1
    assert events[0]["detail"]["rule_id"] == rule.id
    assert events[0]["detail"]["dry_run"] is True
    assert "ドライラン" in events[0]["detail"]["summary"]


async def test_cog_dry_run_does_not_consume_cooldown(bot, db):
    await _enable(db, dry_run=True)
    cog = _cog(bot)
    cog.invalidate_cache()
    dry_message = _message("申請方法", author=_member(), channel=_channel(), message_id=1)
    await cog.on_message(dry_message)
    dry_message.reply.assert_not_awaited()
    assert cog._cooldowns == {}

    # ドライランを OFF にした直後でも、ドライラン中の一致がクールダウンを消費していない。
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog.invalidate_cache()
    live = _message("申請方法", author=_member(), channel=_channel(), message_id=2)
    await cog.on_message(live)
    live.reply.assert_awaited_once()


async def test_cog_reply_records_detail_audit_event(bot, db):
    rule = await _enable(db)
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=AUDIT_CHANNEL, enabled=True)
    cog = _cog(bot)
    cog.invalidate_cache()
    message = _message("申請方法", author=_member(), channel=_channel(), message_id=777)
    await cog.on_message(message)
    message.reply.assert_awaited_once()
    events = await _audit_events(db, "autoresponder_reply")
    assert len(events) == 1
    assert events[0]["detail"]["rule_id"] == rule.id
    assert events[0]["detail"]["trigger_type"] == "contains"
    assert events[0]["detail"]["dry_run"] is False
    # 投稿本文は詳細監査ログに残さない。
    assert "申請方法を教えて" not in json.dumps(events[0], ensure_ascii=False)


async def test_cog_skips_when_ngword_matches(bot, db):
    await _enable(db, trigger="申請方法", reply="こちら")
    await ngword.update_settings(db, GUILD, enabled=True)
    await ngword.add_words(db, GUILD, "ばか")
    cog = _cog(bot)
    cog.invalidate_cache()
    message = _message("ばか 申請方法", author=_member(), channel=_channel())
    await cog.on_message(message)
    message.reply.assert_not_awaited()


async def test_cog_first_match_only_and_disabled_rule_skipped(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    await autoresponder.update_settings(db, GUILD, enabled=True, cooldown_seconds=0)
    await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="申請", reply="無効", enabled=False)
    first = await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="申請方法", reply="1番目")
    await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="方法", reply="2番目")
    cog = _cog(bot)
    cog.invalidate_cache()
    message = _message("申請方法", author=_member(), channel=_channel())
    await cog.on_message(message)
    message.reply.assert_awaited_once()
    assert message.reply.call_args.args[0] == "1番目"
    fetched = await autoresponder.get_rule(db, GUILD, first.id)
    assert fetched is not None and fetched.hits == 1

    # 無効ルールにしか一致しない投稿は無視。
    disabled_only = _message("申請だけ", author=_member(OTHER_USER), channel=_channel(OTHER_CHANNEL))
    # 「申請方法」ルールには一致しないが「方法」ルール（有効）には一致するので、別の無効ルールのみのギルドで確認する。
    await autoresponder.update_rule(db, GUILD, first.id, enabled=False)
    await autoresponder.update_settings(db, GUILD, enabled=False)
    cog.invalidate_cache()
    await cog.on_message(disabled_only)
    disabled_only.reply.assert_not_awaited()


async def test_cog_off_cache_expires_after_ttl(bot, db, _fixed_clock):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    await autoresponder.update_settings(db, GUILD, enabled=False)
    await autoresponder.add_rule(db, GUILD, trigger_type="contains", trigger="申請方法", reply="こちら")
    cog = _cog(bot)
    cog.invalidate_cache()
    first = _message("申請方法", author=_member(), channel=_channel(), message_id=1)
    await cog.on_message(first)
    first.reply.assert_not_awaited()  # OFF の結果がキャッシュされる

    # 別経路（Web など）で ON にしても、TTL の間は古いキャッシュで判定する。
    await autoresponder.update_settings(db, GUILD, enabled=True)
    second = _message("申請方法", author=_member(), channel=_channel(), message_id=2)
    await cog.on_message(second)
    second.reply.assert_not_awaited()

    _fixed_clock["now"] += autorespond_cog.CACHE_TTL_SECONDS + 1
    third = _message("申請方法", author=_member(), channel=_channel(), message_id=3)
    await cog.on_message(third)
    third.reply.assert_awaited_once()


async def test_cog_http_failure_does_not_count_hit(bot, db):
    rule = await _enable(db)
    cog = _cog(bot)
    cog.invalidate_cache()
    message = _message("申請方法", author=_member(), channel=_channel(), message_id=1)
    message.reply = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=403, reason="Forbidden"), "boom"))
    await cog.on_message(message)
    fetched = await autoresponder.get_rule(db, GUILD, rule.id)
    assert fetched is not None and fetched.hits == 0
    # 失敗した返信はクールダウンを消費しない（同じチャンネル・同じユーザーの次の投稿で再試行できる）。
    retry = _message("申請方法", author=_member(), channel=_channel(), message_id=2)
    await cog.on_message(retry)
    retry.reply.assert_awaited_once()


async def test_cog_skips_when_ngword_lookup_fails_and_does_not_cache_failure(bot, db, monkeypatch):
    await _enable(db, trigger="申請方法", reply="こちら")
    await ngword.update_settings(db, GUILD, enabled=True)
    await ngword.add_words(db, GUILD, "ばか")
    cog = _cog(bot)
    cog.invalidate_cache()
    original = ngword.list_entries

    async def failing(*args, **kwargs):
        raise RuntimeError("DB 読み込み失敗")

    monkeypatch.setattr(ngword, "list_entries", failing)
    blocked = _message("申請方法", author=_member(), channel=_channel(), message_id=1)
    await cog.on_message(blocked)
    blocked.reply.assert_not_awaited()  # NGワードと競合するか判定できないので返信しない
    assert cog._cache.get(GUILD) is None  # 失敗した結果はキャッシュしない

    monkeypatch.setattr(ngword, "list_entries", original)
    retry = _message("申請方法", author=_member(), channel=_channel(), message_id=2)
    await cog.on_message(retry)
    retry.reply.assert_awaited_once()


async def test_cog_ngword_exemptions_do_not_suppress_autoresponder(bot, db):
    await _enable(db, trigger="申請方法", reply="こちら", excluded_channel_ids=[OTHER_CHANNEL])
    await ngword.update_settings(
        db, GUILD, enabled=True, excluded_channel_ids=[OTHER_CHANNEL], excluded_role_ids=[EXCLUDED_ROLE]
    )
    await ngword.add_words(db, GUILD, "ばか")
    await guild_settings.update_settings(db, GUILD, dry_run=False, exempt_role_ids=[RULE_ROLE])
    cog = _cog(bot)
    cog.invalidate_cache()

    # NGワードの対象外（除外ロール）でも、自動応答側は反応する。
    exempt_member = _message("ばか 申請方法", author=_member(role_ids=(EXCLUDED_ROLE,), bot=False), channel=_channel())
    # 参加者が NGワードの除外ロールを持つ場合、NGワードは動かないので自動応答は返信する。
    await cog.on_message(exempt_member)
    exempt_member.reply.assert_awaited_once()

    # 荒らし対策の除外ロールを持つメンバーも NGワードの対象外。
    cog.invalidate_cache()
    cog._cooldowns.clear()
    exempt_role = _message("ばか 申請方法", author=_member(role_ids=(RULE_ROLE,), bot=False), channel=_channel())
    await cog.on_message(exempt_role)
    exempt_role.reply.assert_awaited_once()

    # NGワードが実際に適用される投稿（対象チャンネル・除外なし）は従来どおり自動応答を抑し込む。
    cog.invalidate_cache()
    cog._cooldowns.clear()
    applicable = _message("ばか 申請方法", author=_member(), channel=_channel())
    await cog.on_message(applicable)
    applicable.reply.assert_not_awaited()


# --------------------------------------------------------------------------- #
# `/autorespond` コマンド
# --------------------------------------------------------------------------- #
def _ctx(*, author=None) -> SimpleNamespace:
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD, name="永山テストサーバー"),
        channel=SimpleNamespace(id=CHANNEL, mention=f"<#{CHANNEL}>", parent_id=None),
        author=author if author is not None else _member(),
        bot=SimpleNamespace(db=None),
        interaction=None,
        reply=AsyncMock(),
        send=AsyncMock(),
    )
    return ctx


def _embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    if embed.footer and embed.footer.text:
        parts.append(embed.footer.text)
    return "\n".join(parts)


async def test_command_status_shows_current_settings(bot, db):
    await _enable(db, dry_run=True)
    cog = _cog(bot)
    ctx = _ctx()
    await cog.autorespond_status.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    text = _embed_text(embed)
    assert "✅ 有効" in text
    assert "1 / 50 件" in text
    assert "10 秒" in text
    assert "ON（記録のみ・送信しません）" in text


async def test_command_toggle_enables_and_disables(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.autorespond_toggle.callback(cog, ctx, "on")
    settings = await autoresponder.get_settings(db, GUILD)
    assert settings.enabled is True
    assert "有効にしました" in _embed_text(ctx.reply.await_args.kwargs["embed"])

    ctx2 = _ctx()
    await cog.autorespond_toggle.callback(cog, ctx2, "off")
    assert (await autoresponder.get_settings(db, GUILD)).enabled is False
    assert "無効にしました" in _embed_text(ctx2.reply.await_args.kwargs["embed"])

    # すでに OFF のときは変更なし。
    ctx3 = _ctx()
    await cog.autorespond_toggle.callback(cog, ctx3, "off")
    assert "変更ありません" in _embed_text(ctx3.reply.await_args.kwargs["embed"])
    # 不正な状態はエラー。
    ctx4 = _ctx()
    await cog.autorespond_toggle.callback(cog, ctx4, "maybe")
    assert "設定を確認してください" in _embed_text(ctx4.reply.await_args.kwargs["embed"])


async def test_command_add_list_remove(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.autorespond_add.callback(cog, ctx, "contains", "申請方法", reply="こちら {channel} から")
    rules = await autoresponder.list_rules(db, GUILD)
    assert len(rules) == 1
    assert rules[0].trigger == "申請方法"
    assert rules[0].reply == "こちら {channel} から"
    add_text = _embed_text(ctx.reply.await_args.kwargs["embed"])
    assert "ルールを追加しました" in add_text
    assert "まだ自動応答は OFF です" in add_text

    # 重複はエラー。
    dup_ctx = _ctx()
    await cog.autorespond_add.callback(cog, dup_ctx, "contains", "申請方法", reply="x")
    assert "追加できません" in _embed_text(dup_ctx.reply.await_args.kwargs["embed"])

    # 危険な正規表現は拒否。
    regex_ctx = _ctx()
    await cog.autorespond_add.callback(cog, regex_ctx, "regex", "(a+)+", reply="x")
    assert "追加できません" in _embed_text(regex_ctx.reply.await_args.kwargs["embed"])

    list_ctx = _ctx()
    await cog.autorespond_list.callback(cog, list_ctx)
    list_text = _embed_text(list_ctx.reply.await_args.kwargs["embed"])
    assert f"#{rules[0].id}" in list_text
    assert "部分一致" in list_text

    # 削除（存在しない番号→エラー）。
    missing_ctx = _ctx()
    await cog.autorespond_remove.callback(cog, missing_ctx, 999)
    assert "見つかりません" in _embed_text(missing_ctx.reply.await_args.kwargs["embed"])

    del_ctx = _ctx()
    await cog.autorespond_remove.callback(cog, del_ctx, rules[0].id)
    assert "削除しました" in _embed_text(del_ctx.reply.await_args.kwargs["embed"])
    assert await autoresponder.list_rules(db, GUILD) == []


async def test_command_cooldown_clamps_and_updates(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.autorespond_cooldown.callback(cog, ctx, 30)
    assert (await autoresponder.get_settings(db, GUILD)).cooldown_seconds == 30
    assert "30 秒" in _embed_text(ctx.reply.await_args.kwargs["embed"])

    clamp_ctx = _ctx()
    await cog.autorespond_cooldown.callback(cog, clamp_ctx, -50)
    assert (await autoresponder.get_settings(db, GUILD)).cooldown_seconds == 0
    clamp_ctx2 = _ctx()
    await cog.autorespond_cooldown.callback(cog, clamp_ctx2, 99999)
    assert (await autoresponder.get_settings(db, GUILD)).cooldown_seconds == autoresponder.MAX_COOLDOWN_SECONDS
    assert "クランプ" in _embed_text(clamp_ctx2.reply.await_args.kwargs["embed"])


async def test_command_exclude_and_allow(bot, db):
    cog = _cog(bot)
    role = SimpleNamespace(id=RULE_ROLE, mention="<@&70>")
    channel = SimpleNamespace(id=OTHER_CHANNEL, mention=f"<#{OTHER_CHANNEL}>")

    ctx = _ctx()
    await cog.autorespond_exclude.callback(cog, ctx, role=role, channel=channel, state="on")
    settings = await autoresponder.get_settings(db, GUILD)
    assert settings.excluded_role_ids == [RULE_ROLE]
    assert settings.excluded_channel_ids == [OTHER_CHANNEL]
    text = _embed_text(ctx.reply.await_args.kwargs["embed"])
    assert "除外に追加しました" in text

    # もう一度 on → 変更なし。
    ctx2 = _ctx()
    await cog.autorespond_exclude.callback(cog, ctx2, role=role, channel=None, state="on")
    assert "変更ありません" in _embed_text(ctx2.reply.await_args.kwargs["embed"])

    # off で除外から削除。
    ctx3 = _ctx()
    await cog.autorespond_exclude.callback(cog, ctx3, role=None, channel=channel, state="off")
    assert (await autoresponder.get_settings(db, GUILD)).excluded_channel_ids == []

    # 引数なしは状態表示。
    ctx4 = _ctx()
    await cog.autorespond_exclude.callback(cog, ctx4)
    assert "自動応答（Auto-Responder）" in _embed_text(ctx4.reply.await_args.kwargs["embed"])

    # @everyone は除外ロールに指定できない。
    everyone = SimpleNamespace(id=GUILD, mention="@everyone")
    ctx5 = _ctx()
    await cog.autorespond_exclude.callback(cog, ctx5, role=everyone, channel=None, state="on")
    assert "指定できません" in _embed_text(ctx5.reply.await_args.kwargs["embed"])

    # 許可ロールの追加・表示・削除。
    allow_ctx = _ctx()
    await cog.autorespond_allow.callback(cog, allow_ctx, role=role, state="on")
    assert (await autoresponder.get_settings(db, GUILD)).required_role_ids == [RULE_ROLE]
    assert "許可に追加しました" in _embed_text(allow_ctx.reply.await_args.kwargs["embed"])

    show_ctx = _ctx()
    await cog.autorespond_allow.callback(cog, show_ctx)
    assert "<@&70>" in _embed_text(show_ctx.reply.await_args.kwargs["embed"])

    allow_off = _ctx()
    await cog.autorespond_allow.callback(cog, allow_off, role=role, state="off")
    assert (await autoresponder.get_settings(db, GUILD)).required_role_ids == []
    assert "全員に反応します" in _embed_text(allow_off.reply.await_args.kwargs["embed"])

    everyone_ctx = _ctx()
    await cog.autorespond_allow.callback(cog, everyone_ctx, role=everyone, state="on")
    assert "指定できません" in _embed_text(everyone_ctx.reply.await_args.kwargs["embed"])


async def test_command_test_reports_match_and_dry_run(bot, db):
    await _enable(db, dry_run=True)
    cog = _cog(bot)
    ctx = _ctx()
    await cog.autorespond_test.callback(cog, ctx, text="申請方法を教えて")
    embed = ctx.reply.await_args.kwargs["embed"]
    text = _embed_text(embed)
    assert "一致しました" in text
    assert "申請方法" in text
    assert "ドライラン ON のため記録のみ" in text
    ephemeral = ctx.reply.await_args.kwargs["ephemeral"]
    assert ephemeral is False  # プレフィックス実行（interaction なし）は通常返信

    no_match_ctx = _ctx()
    await cog.autorespond_test.callback(cog, no_match_ctx, text="関係のない文章")
    assert "一致しませんでした" in _embed_text(no_match_ctx.reply.await_args.kwargs["embed"])

    # 無効（OFF）のルールにだけ一致する場合は、そのことを案内する。
    rules = await autoresponder.list_rules(db, GUILD)
    current = await autoresponder.get_settings(db, GUILD)
    await autoresponder.update_rule(db, GUILD, rules[0].id, enabled=False, expected_revision=current.revision)
    disabled_ctx = _ctx()
    await cog.autorespond_test.callback(cog, disabled_ctx, text="申請方法を教えて")
    disabled_text = _embed_text(disabled_ctx.reply.await_args.kwargs["embed"])
    assert "無効（OFF）のルールに一致しました" in disabled_text
    assert "有効にすると返信します" in disabled_text

    too_long_ctx = _ctx()
    await cog.autorespond_test.callback(cog, too_long_ctx, text="あ" * (autoresponder.MAX_TEST_CHARS + 1))
    assert "長すぎます" in _embed_text(too_long_ctx.reply.await_args.kwargs["embed"])


async def test_command_group_without_subcommand_shows_status(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.autorespond_group.callback(cog, ctx)
    assert "自動応答（Auto-Responder）" in _embed_text(ctx.reply.await_args.kwargs["embed"])
