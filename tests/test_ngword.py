"""NGワードフィルタ（`services/ngword.py`・`cogs/antiraid/filter.py`）のテスト。

- 日本語の崩し書き正規化（NFKC・ゼロ幅・スペース/記号挟み・長音・カナ統一）と
  英単語の境界判定、コードブロック・カスタム絵文字・メンションの除外
- 単語・正規表現の検証（長さ・本数・重複・危険な正規表現の拒否）
- 設定（既定 OFF・revision・除外ロール/CH・監査）と登録の追加/削除/上限
- Cog 側: 既定 OFF・ドライラン・削除のみ・警告・Heat加算（初回 BAN 防止）・
  除外ロール/チャンネル（スレッドは親）・通知クールダウン・本文を保存しないこと
- `/filter` のコマンド（status / toggle / action / add / remove / list / test / exclude）
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import discord
import pytest

from cogs import antiraid as antiraid_pkg
from services import database as database_module
from services import detections, guild_settings, heat, moderation, ngword
from services import logging as audit_service

GUILD = 9001
USER = 5001
CHANNEL = 11
LOG_CHANNEL = 555
AUDIT_CHANNEL = 556


def _entry(
    entry_id: int = 1,
    *,
    kind: str = ngword.KIND_WORD,
    pattern: str = "ばか",
    match_key: str | None = None,
) -> ngword.NgwordEntry:
    key = (
        match_key
        if match_key is not None
        else (ngword.normalize_word(pattern) if kind == ngword.KIND_WORD else pattern)
    )
    return ngword.NgwordEntry(
        id=entry_id,
        guild_id=GUILD,
        kind=kind,
        pattern=pattern,
        match_key=key,
        created_at="2026-12-24T00:00:00+00:00",
        created_by=None,
    )


# --------------------------------------------------------------------------- #
# 正規化と照合（サービス）
# --------------------------------------------------------------------------- #
def test_normalize_word_handles_japanese_obfuscation():
    assert ngword.normalize_word("ＤＩＳＣＯＲＤ") == "discord"
    assert ngword.normalize_word("d i s c o r d . g g") == "discordgg"
    assert ngword.normalize_word("discord[.]gg") == "discordgg"
    assert ngword.normalize_word("ば\u200bか") == "ばか"
    assert ngword.normalize_word("ばーか") == "ばか"
    assert ngword.normalize_word("バカ") == "ばか"
    assert ngword.normalize_word("ば・か") == "ばか"
    assert ngword.normalize_word("ば🎉か") == "ばか"
    assert ngword.normalize_word("ば　か") == "ばか"


def test_normalize_text_has_compact_and_regex_forms():
    normalized = ngword.normalize_text("Ｄｉｓｃｏｒｄ．ｇｇ／abc")
    assert normalized.compact == "discordggabc"
    # 正規表現用は空白・記号を残し、全角→半角・小文字化だけ行う。
    assert normalized.regex_text == "discord.gg/abc"
    assert len(normalized.index_map) == len(normalized.compact)


def test_obfuscated_words_match_after_normalization():
    entries = [_entry(pattern="discord.gg"), _entry(2, pattern="ばか")]
    for text in ("discord.gg/abc", "d i s c o r d . g g", "discord[.]gg", "ＤＩＳＣＯＲＤ．ＧＧ"):
        matched = ngword.match_entries(entries, text)
        assert matched is not None and matched.pattern == "discord.gg", text
    for text in ("ばか", "ばーか", "バカ", "ば・か", "ば🎉か"):
        matched = ngword.match_entries(entries, text)
        assert matched is not None and matched.pattern == "ばか", text


def test_ascii_word_does_not_match_inside_longer_word():
    entries = [_entry(pattern="ass")]
    assert ngword.match_entries(entries, "class") is None
    assert ngword.match_entries(entries, "grass") is None
    assert ngword.match_entries(entries, "ass!") is not None
    assert ngword.match_entries(entries, "you ass") is not None
    assert ngword.match_entries(entries, "ＡＳＳ") is not None


def test_japanese_word_matches_as_substring():
    entries = [_entry(pattern="ばか")]
    assert ngword.match_entries(entries, "あほばかです") is not None
    assert ngword.match_entries(entries, "ばか") is not None


def test_code_blocks_custom_emoji_and_mentions_are_ignored():
    entries = [_entry(pattern="ばか")]
    assert ngword.match_entries(entries, "```python\nばか\n```") is None
    # 閉じられていないコードフェンスは Discord の表示と同じく末尾まで対象外。
    assert ngword.match_entries(entries, "```\nばか") is None
    assert ngword.match_entries(entries, "本文\n```python\nばか") is None
    # インラインコードは逆引用符で囲むだけのすり抜けを防ぐため判定する。
    assert ngword.match_entries(entries, "`ばか`") is not None
    assert ngword.match_entries(entries, "<:baka:123456789012345678>") is None
    assert ngword.match_entries(entries, "<@123456789012345678>") is None
    # 絵文字を挟んだ崩し書きは一致する（絵文字は区切りとして消える）。
    assert ngword.match_entries(entries, "ば<:x:123456789012345678>か") is not None
    # ふつうの本文は一致する。
    assert ngword.match_entries(entries, "これはばかです") is not None
    # コードブロックの外にあれば一致する。
    assert ngword.match_entries(entries, "```code``` ばか") is not None


def test_regex_matches_on_normalized_text_and_ignores_code_blocks():
    entries = [_entry(kind=ngword.KIND_REGEX, pattern=r"discord\.gg/\w+", match_key=r"discord\.gg/\w+")]
    assert ngword.match_entries(entries, "Ｄｉｓｃｏｒｄ．ｇｇ／abc") is not None
    assert ngword.match_entries(entries, "```discord.gg/abc```") is None
    assert ngword.match_entries(entries, "discord.gg/") is None


def test_words_are_checked_before_regexes():
    entries = [
        _entry(1, kind=ngword.KIND_REGEX, pattern="ばか", match_key="ばか"),
        _entry(2, kind=ngword.KIND_WORD, pattern="ばか"),
    ]
    matched = ngword.match_entries(entries, "ばか")
    assert matched is not None and matched.kind == ngword.KIND_WORD


def test_empty_content_and_no_entries_do_not_match():
    assert ngword.match_entries([], "ばか") is None
    assert ngword.match_entries([_entry()], "") is None
    assert ngword.match_entries([_entry()], "   ") is None


def test_strip_non_content_truncates_long_input():
    assert ngword.strip_non_content("あ" * (ngword.MAX_INPUT_CHARS + 100)) == "あ" * min(
        ngword.MAX_SCAN_CHARS, ngword.MAX_INPUT_CHARS
    )


def test_normalize_preview_returns_compact_and_regex_forms():
    word_form, regex_form = ngword.normalize_preview("ばーか Discord.GG")
    assert word_form == "ばかdiscordgg"
    assert regex_form == "ばーか discord.gg"


# --------------------------------------------------------------------------- #
# 検証
# --------------------------------------------------------------------------- #
def test_validate_word_bounds_and_normalization():
    assert ngword.validate_word("  ばか ") == ("ばか", "ばか")
    assert ngword.validate_word("バカ") == ("バカ", "ばか")
    # 記号・空白を除くと 2 文字以上なら登録できる（崩し書き対策）。
    assert ngword.validate_word("ば・か") == ("ば・か", "ばか")
    for bad in ("", "   ", "あ", "a", "・", "x" * (ngword.MAX_WORD_LENGTH + 1)):
        with pytest.raises(ValueError):
            ngword.validate_word(bad)
    for bad in ("ば\nか", "ばか\u200b", "\u0000ばか"):
        with pytest.raises(ValueError):
            ngword.validate_word(bad)
    with pytest.raises(ValueError):
        ngword.validate_word(123)  # type: ignore[arg-type]


def test_validate_regex_rejects_dangerous_or_invalid_patterns():
    assert ngword.validate_regex(" discord\\.gg/ ") == ("discord\\.gg/", "discord\\.gg/")
    # 全角文字は NFKC で半角にそろえる。
    assert ngword.validate_regex("ＤＩＳＣＯＲＤ") == ("ＤＩＳＣＯＲＤ", "DISCORD")
    dangerous = [
        "(a+)+",
        "(a*)*",
        "(a|ab)+",
        "(?:a+)+",
        "(a+){2,}",
        "(?P<n>a+)+",
        "(a)\\1",
        r"\1",
        r"(?P=n)",
        "a{1,100}",
        "a{0,}",
        "(",
        "ば\nか",
        "ばか\u200b",
        "x" * (ngword.MAX_REGEX_LENGTH + 1),
        # 入れ子の繰り返し（多段のグループ・選択を含む）
        "((a+))+",
        "(?:a|b)+",
        "((ab)*)*",
        "(x(a+))+",
        # 隣り合う繰り返し（曖昧な原子が続く）
        r"\w*\w*",
        r"\w+\d+",
        "a?a?b",
        ".*.*x",
        "a?" * 48 + "b",
        ".*.*.*.*",
        # 量指定子の過多（空白で区切っても 4 個まで）
        r"a?\s+b?\s+c?\s+d?\s+e?",
    ]
    for pattern in dangerous:
        with pytest.raises(ValueError):
            ngword.validate_regex(pattern)
    # 安全な正規表現は通る。
    for pattern in (
        "(abc)+",
        "(?:abc)+",
        "(?=.*x)y",
        "ば[かー]?",
        "[a-z]{2,10}",
        "(?i)ばか",
        r"https?://\S+",
        r"\d+\s+\w+",
        ".*ばか.*",
        "a+b?",
        "a?b?",
    ):
        assert ngword.validate_regex(pattern)[0] == pattern


def test_regex_safety_problem_messages():
    assert "後方参照" in (ngword.regex_safety_problem(r"(a)\1") or "")
    assert "入れ子の繰り返し" in (ngword.regex_safety_problem("(a+)+") or "")
    assert "隣り合う繰り返し" in (ngword.regex_safety_problem(r"\w*\w*") or "")
    assert "4 個まで" in (ngword.regex_safety_problem(r"a?\s+b?\s+c?\s+d?\s+e?") or "")
    assert "繰り返し回数" in (ngword.regex_safety_problem("a{1,100}") or "")
    assert "構文" in (ngword.regex_safety_problem("(") or "")
    assert ngword.regex_safety_problem("(abc)+") is None
    assert ngword.regex_safety_problem(r"\d+\s+\w+") is None


def test_unsafe_saved_regex_is_not_used_for_matching():
    # 保存済みのパターンが危険な構造でも、照合時に再確認して使わない。
    entry = _entry(1, kind=ngword.KIND_REGEX, pattern="((a+))+", match_key="((a+))+")
    assert ngword.match_entries([entry], "a" * 50) is None


def test_parse_word_input_splits_lines_and_skips_blank():
    assert ngword.parse_word_input(" ばか \n\n 死ね\r\n") == ["ばか", "死ね"]
    assert ngword.parse_word_input("   ") == []


# --------------------------------------------------------------------------- #
# DB（スキーマ v35 と設定・登録）
# --------------------------------------------------------------------------- #
async def test_migrate_from_v35_adds_ngword_tables_and_keeps_data(tmp_path):
    path = tmp_path / "v35.db"
    conn = await aiosqlite.connect(path)
    for version, script in database_module.MIGRATIONS:
        if version > 35:
            break
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (35)")
    await conn.execute("INSERT INTO guild_settings (guild_id, admin_role_ids, updated_at) VALUES (7, '[11]', 'x')")
    await conn.commit()
    await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION >= 36
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert {"ngword_settings", "ngword_entries"} <= tables
        cursor = await database.conn.execute("SELECT admin_role_ids FROM guild_settings WHERE guild_id = 7")
        row = await cursor.fetchone()
        await cursor.close()
        assert row["admin_role_ids"] == "[11]"
        assert await ngword.has_settings(database, GUILD) is False
        settings = await ngword.get_settings(database, GUILD)
        assert settings.enabled is False
        assert settings.action == ngword.ACTION_DELETE
        assert settings.excluded_role_ids == []
        assert settings.excluded_channel_ids == []
    finally:
        await database.close()


async def test_settings_are_off_by_default_and_not_written(db):
    assert await ngword.has_settings(db, GUILD) is False
    settings = await ngword.get_settings(db, GUILD)
    assert settings.enabled is False
    assert settings.action == ngword.ACTION_DELETE
    assert await ngword.has_settings(db, GUILD) is False


async def test_update_settings_partial_changes_and_audit(db):
    changes: dict[str, tuple[object, object]] = {}
    audit = {"actor": "tester", "actor_id": 12, "action": "filter.update", "detail": {"k": "v"}}
    saved = await ngword.update_settings(
        db,
        GUILD,
        enabled=True,
        action="heat",
        excluded_role_ids=[50, "50", 51],
        excluded_channel_ids=[CHANNEL],
        audit=audit,
        changes=changes,
    )
    assert saved.enabled is True
    assert saved.action == "heat"
    assert saved.excluded_role_ids == [50, 51]
    assert saved.excluded_channel_ids == [CHANNEL]
    assert saved.updated_by == 12
    assert changes["enabled"] == (False, True)
    assert changes["action"] == ("delete", "heat")
    assert changes["excluded_role_ids"] == ([], [50, 51])
    cursor = await db.conn.execute("SELECT action FROM dashboard_audit_logs WHERE guild_id = ?", (GUILD,))
    rows = await cursor.fetchall()
    await cursor.close()
    assert [row["action"] for row in rows] == ["filter.update"]
    # 部分更新: 指定しない項目は保持される。
    updated = await ngword.update_settings(db, GUILD, enabled=False)
    assert updated.enabled is False
    assert updated.action == "heat"
    assert updated.excluded_role_ids == [50, 51]
    assert updated.excluded_channel_ids == [CHANNEL]


async def test_update_settings_rejects_invalid_values(db):
    with pytest.raises(ValueError):
        await ngword.update_settings(db, GUILD, action="ban")
    with pytest.raises(ValueError):
        await ngword.update_settings(db, GUILD, unknown="x")
    with pytest.raises(ValueError):
        await ngword.update_settings(db, GUILD, enabled="yes")
    with pytest.raises(ValueError):
        await ngword.update_settings(db, GUILD, excluded_role_ids=[GUILD])
    with pytest.raises(ValueError):
        await ngword.update_settings(db, GUILD, excluded_role_ids=[True])
    with pytest.raises(ValueError):
        await ngword.update_settings(db, GUILD, excluded_channel_ids=["abc"])
    with pytest.raises(ValueError):
        await ngword.update_settings(db, GUILD, excluded_role_ids=list(range(1, ngword.MAX_EXCLUDED_ROLES + 2)))


async def test_update_settings_revision_conflict(db):
    saved = await ngword.update_settings(db, GUILD, enabled=True)
    with pytest.raises(ngword.RevisionConflict):
        await ngword.update_settings(db, GUILD, enabled=False, expected_revision="stale")
    assert (await ngword.get_settings(db, GUILD)).updated_at == saved.updated_at


async def test_add_words_bulk_duplicates_rejected_and_audit(db):
    payload = "\n".join(["ばか", "バカ", "ばーか", "あ", "discord.gg", "x" * 101])
    result = await ngword.add_words(
        db,
        GUILD,
        payload,
        created_by=7,
        audit={"actor": "web", "actor_id": "7", "action": "filter.words_add", "detail": {"added": 2}},
    )
    assert [entry.pattern for entry in result.added] == ["ばか", "discord.gg"]
    # 正規化して同じになる語（バカ・ばーか）は重複として扱う。
    assert result.duplicates == ["バカ", "ばーか"]
    assert len(result.rejected) == 2
    entries = await ngword.list_entries(db, GUILD)
    assert [entry.match_key for entry in entries] == ["ばか", "discordgg"]
    assert await ngword.count_entries(db, GUILD) == {"word": 2, "regex": 0, "total": 2}
    cursor = await db.conn.execute("SELECT action FROM dashboard_audit_logs WHERE guild_id = ?", (GUILD,))
    rows = await cursor.fetchall()
    await cursor.close()
    assert [row["action"] for row in rows] == ["filter.words_add"]


async def test_add_words_requires_input_and_enforces_cap(db):
    with pytest.raises(ValueError):
        await ngword.add_words(db, GUILD, "   \n  ")
    await ngword.add_words(db, GUILD, "\n".join(f"word{i}" for i in range(ngword.MAX_WORDS - 1)))
    result = await ngword.add_words(db, GUILD, "追加語一\n追加語二")
    assert [entry.pattern for entry in result.added] == ["追加語一"]
    assert len(result.rejected) == 1
    assert str(ngword.MAX_WORDS) in result.rejected[0][1]


async def test_add_regex_validation_duplicate_and_cap(db):
    entry = await ngword.add_regex(
        db,
        GUILD,
        r"discord\.gg/\w+",
        created_by=3,
        audit={"actor": "web", "actor_id": "3", "action": "filter.regex_add"},
    )
    assert entry.kind == ngword.KIND_REGEX
    assert entry.match_key == r"discord\.gg/\w+"
    with pytest.raises(ValueError):
        await ngword.add_regex(db, GUILD, r"discord\.gg/\w+")
    with pytest.raises(ValueError):
        await ngword.add_regex(db, GUILD, "(a+)+")
    for index in range(ngword.MAX_REGEXES - 1):
        await ngword.add_regex(db, GUILD, f"pattern{index}")
    with pytest.raises(ValueError):
        await ngword.add_regex(db, GUILD, "one-too-many")
    counts = await ngword.count_entries(db, GUILD)
    assert counts == {"word": 0, "regex": ngword.MAX_REGEXES, "total": ngword.MAX_REGEXES}


async def test_remove_entry_and_remove_by_value(db):
    await ngword.add_words(db, GUILD, "ばか\n死ね")
    await ngword.add_regex(db, GUILD, "discord\\.gg")
    entries = await ngword.list_entries(db, GUILD)
    word_entry = next(entry for entry in entries if entry.kind == ngword.KIND_WORD)
    regex_entry = next(entry for entry in entries if entry.kind == ngword.KIND_REGEX)

    # 別ギルドからは削除できない。
    assert await ngword.remove_entry(db, GUILD + 1, word_entry.id) is None
    removed = await ngword.remove_entry(db, GUILD, word_entry.id)
    assert removed is not None and removed.pattern == "ばか"
    assert await ngword.remove_entry(db, GUILD, word_entry.id) is None

    # 崩し書き（バカ）でも正規化して削除できる。
    assert await ngword.remove_by_value(db, GUILD, "バカ") is None
    removed_regex = await ngword.remove_by_value(db, GUILD, "discord\\.gg")
    assert removed_regex is not None and removed_regex.id == regex_entry.id
    assert await ngword.remove_by_value(db, GUILD, "not-registered") is None
    assert len(await ngword.list_entries(db, GUILD)) == 1


# --------------------------------------------------------------------------- #
# Cog: 検知（既定 OFF・ドライラン・処置・除外）
# --------------------------------------------------------------------------- #
_CHANNELS: dict[int, object] = {}


def _member(member_id: int, *, role_ids: tuple[int, ...] = ()):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = False
    member.roles = [SimpleNamespace(id=role_id) for role_id in role_ids]
    member.guild_permissions = discord.Permissions(send_messages=True)
    member.mention = f"<@{member_id}>"
    member.timeout = AsyncMock()
    member.send = AsyncMock()
    return member


def _log_channel():
    channel = MagicMock(spec=discord.TextChannel)
    sent = MagicMock()
    sent.id = 777
    channel.id = LOG_CHANNEL
    channel.send = AsyncMock(return_value=sent)
    channel.permissions_for = MagicMock(
        return_value=discord.Permissions(view_channel=False, send_messages=True, embed_links=True)
    )
    return channel


def _channel(*, excluded_audit_channel: bool = False):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL
    channel.mention = f"<#{CHANNEL}>"
    channel.send = AsyncMock()
    channel.permissions_for = MagicMock(return_value=discord.Permissions(send_messages=True))
    guild = MagicMock()
    guild.id = GUILD
    guild.name = "永山テストサーバー"
    guild.vanity_url_code = None
    guild.invites = AsyncMock(return_value=[])
    guild.me = MagicMock()
    guild.me.guild_permissions = discord.Permissions(manage_channels=True)
    log_channel = _log_channel()
    audit_channel = _log_channel()
    audit_channel.id = AUDIT_CHANNEL
    audit_channel.send = AsyncMock()

    def _get_channel(channel_id: int):
        if channel_id == LOG_CHANNEL:
            return log_channel
        if channel_id == AUDIT_CHANNEL:
            return audit_channel
        return None

    guild.get_channel = MagicMock(side_effect=_get_channel)
    log_channel.guild = guild
    audit_channel.guild = guild
    channel.guild = guild
    _CHANNELS[CHANNEL] = channel
    return channel


def _message(content: str, *, author, channel, message_id: int = 500):
    message = MagicMock()
    message.id = message_id
    message.guild = channel.guild
    message.author = author
    message.content = content
    message.mentions = []
    message.role_mentions = []
    message.mention_everyone = False
    message.channel = channel
    message.delete = AsyncMock()
    return message


@pytest.fixture(autouse=True)
def _fixed_monotonic(monkeypatch):
    import cogs.antiraid.filter as filter_module

    clock = {"now": 1000.0}
    monkeypatch.setattr(filter_module, "_monotonic", lambda: clock["now"])
    return clock


def _cog(bot):
    cog = bot.get_cog("AntiRaid")
    assert cog is not None
    return cog


async def _enable(
    db,
    *,
    action: str = "delete",
    dry_run: bool = False,
    excluded_role_ids: list[int] | None = None,
    excluded_channel_ids: list[int] | None = None,
    words: str = "ばか",
) -> None:
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL, dry_run=dry_run)
    await ngword.update_settings(
        db,
        GUILD,
        enabled=True,
        action=action,
        excluded_role_ids=excluded_role_ids or [],
        excluded_channel_ids=excluded_channel_ids or [],
    )
    await ngword.add_words(db, GUILD, words)


async def _recent_detections(db):
    return await detections.recent(db, GUILD, limit=20)


async def test_filter_off_by_default_does_nothing(bot, db):
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL, dry_run=False)
    await ngword.update_settings(db, GUILD, enabled=False)
    await ngword.add_words(db, GUILD, "ばか")
    cog = _cog(bot)
    channel = _channel()
    message = _message("ばか", author=_member(USER), channel=channel)
    await cog.on_message(message)
    message.delete.assert_not_awaited()
    assert await _recent_detections(db) == []
    assert await heat.get_heat(db, GUILD, USER) == 0.0
    assert channel.send.await_count == 0


async def test_dry_run_records_only_and_does_not_punish(bot, db):
    await _enable(db, action="warn", dry_run=True)
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=AUDIT_CHANNEL, enabled=True)
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    message = _message("前後の文 ばーか 秘密の文章", author=author, channel=channel)
    await cog.on_message(message)

    message.delete.assert_not_awaited()
    author.timeout.assert_not_awaited()
    assert await heat.get_heat(db, GUILD, USER) == 0.0
    rows = await _recent_detections(db)
    assert len(rows) == 1
    assert rows[0].rule == "ngword"
    assert rows[0].action == "log_only"
    assert rows[0].dry_run is True
    assert rows[0].heat == 0.0
    # 検知ログ（非公開 CH）にはお試し監視の通知が 1 回送られる。
    log = channel.guild.get_channel(LOG_CHANNEL)
    assert log.send.await_count == 1
    embed = log.send.await_args.kwargs["embed"]
    assert "お試し監視" in embed.title
    fields = " ".join(f"{field.name}:{field.value}" for field in embed.fields)
    assert "ばか" in fields
    # 詳細監査ログに検知イベントが残るが、本文は保存しない。
    cursor = await db.conn.execute(
        "SELECT content, detail FROM audit_log_events WHERE guild_id = ? AND event_type = 'ngword_detection'",
        (GUILD,),
    )
    audit_rows = await cursor.fetchall()
    await cursor.close()
    assert len(audit_rows) == 1
    assert audit_rows[0]["content"] is None
    detail = json.loads(audit_rows[0]["detail"])
    assert detail["matched"] == "ばか"
    assert detail["dry_run"] == "ON"
    assert "秘密の文章" not in json.dumps(detail, ensure_ascii=False)


async def test_action_delete_only_removes_message(bot, db):
    await _enable(db, action="delete", dry_run=False)
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    message = _message("ばか", author=author, channel=channel)
    await cog.on_message(message)

    message.delete.assert_awaited_once()
    assert await heat.get_heat(db, GUILD, USER) == 0.0
    rows = await _recent_detections(db)
    assert len(rows) == 1 and rows[0].action == "delete" and rows[0].dry_run is False
    # 削除のみでは警告も DM もしない。
    channel.send.assert_not_awaited()
    author.send.assert_not_awaited()


async def test_action_warn_removes_message_and_records_warning(bot, db):
    await _enable(db, action="warn", dry_run=False)
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    message = _message("ばか", author=author, channel=channel)
    await cog.on_message(message)

    message.delete.assert_awaited_once()
    assert channel.send.await_count == 1
    assert await heat.get_heat(db, GUILD, USER) == 0.0
    history = await moderation.history_for_user(db, GUILD, USER)
    assert [item.action for item in history] == ["warn"]
    rows = await _recent_detections(db)
    assert rows[0].action == "warn"


async def test_action_heat_adds_heat_and_escalates_stepwise(bot, db, _fixed_monotonic):
    await _enable(db, action="heat", dry_run=False)
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    # Step 4 の標準しきい値: 削除 4 / 警告 7。NGワードの配点は 3.0。
    await cog.on_message(_message("ばか", author=author, channel=channel, message_id=501))
    assert await heat.get_heat(db, GUILD, USER) == pytest.approx(3.0, abs=0.1)
    rows = await _recent_detections(db)
    assert rows[0].action == "delete"  # 3.0 は削除しきい値未満だが、一致した投稿は削除する
    assert channel.send.await_count == 0

    # 減衰しないよう同じ時刻でもう一度（Heat 6.0 → まだ削除）。
    await cog.on_message(_message("ばか", author=author, channel=channel, message_id=502))
    assert await heat.get_heat(db, GUILD, USER) == pytest.approx(6.0, abs=0.1)

    # 3 回目（Heat 9.0 ≥ 警告 7.0）で警告が付く。
    await cog.on_message(_message("ばか", author=author, channel=channel, message_id=503))
    assert await heat.get_heat(db, GUILD, USER) == pytest.approx(9.0, abs=0.1)
    rows = await _recent_detections(db)
    assert rows[0].action == "warn"
    assert channel.send.await_count == 1
    history = await moderation.history_for_user(db, GUILD, USER)
    assert [item.action for item in history] == ["warn"]


async def test_action_heat_never_bans_on_first_violation(bot, db):
    # 全段階しきい値を 1 にして BAN 水準まで一気に届く設定にしても、初回は警告までに丸める。
    await guild_settings.update_settings(
        db,
        GUILD,
        log_channel_id=LOG_CHANNEL,
        dry_run=False,
        overrides={
            "thresholds": {"delete": 1, "warn": 1, "timeout": 1, "quarantine": 1, "kick": 1, "ban": 1},
        },
    )
    await ngword.update_settings(db, GUILD, enabled=True, action="heat")
    await ngword.add_words(db, GUILD, "ばか")
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    message = _message("ばか", author=author, channel=channel)
    await cog.on_message(message)

    message.delete.assert_awaited_once()
    rows = await _recent_detections(db)
    assert rows[0].action == "warn"  # BAN にはならない
    author.timeout.assert_not_awaited()
    history = await moderation.history_for_user(db, GUILD, USER)
    assert [item.action for item in history] == ["warn"]


async def test_excluded_role_and_channel_are_ignored(bot, db):
    excluded_role = 7001
    await _enable(db, action="delete", dry_run=False, excluded_role_ids=[excluded_role], excluded_channel_ids=[999])
    cog = _cog(bot)
    channel = _channel()
    # 除外ロールを持つ人。
    role_message = _message("ばか", author=_member(USER, role_ids=(excluded_role,)), channel=channel)
    await cog.on_message(role_message)
    role_message.delete.assert_not_awaited()
    assert await _recent_detections(db) == []

    # 除外チャンネル（チャンネル ID を差し替え）。
    excluded_channel = _channel()
    excluded_channel.id = 999
    _CHANNELS[999] = excluded_channel
    channel_message = _message("ばか", author=_member(USER + 1), channel=excluded_channel)
    await cog.on_message(channel_message)
    channel_message.delete.assert_not_awaited()
    assert await _recent_detections(db) == []

    # スレッドは親チャンネルが除外なら対象外。
    thread = MagicMock(spec=discord.Thread)
    thread.id = 5000
    thread.parent_id = 999
    thread.guild = channel.guild
    thread.mention = "<#5000>"
    thread_message = _message("ばか", author=_member(USER + 2), channel=thread)
    thread_message.channel = thread
    await cog.on_message(thread_message)
    thread_message.delete.assert_not_awaited()
    assert await _recent_detections(db) == []

    # 除外されていない人・チャンネルは通常どおり削除する。
    normal_message = _message("ばか", author=_member(USER + 3), channel=channel)
    await cog.on_message(normal_message)
    normal_message.delete.assert_awaited_once()


async def test_admin_and_exempt_roles_are_ignored(bot, db):
    exempt_role = 8001
    await _enable(db, action="delete", dry_run=False)
    await guild_settings.update_settings(
        db, GUILD, log_channel_id=LOG_CHANNEL, dry_run=False, exempt_role_ids=[exempt_role]
    )
    cog = _cog(bot)
    channel = _channel()
    exempt_message = _message("ばか", author=_member(USER, role_ids=(exempt_role,)), channel=channel)
    await cog.on_message(exempt_message)
    exempt_message.delete.assert_not_awaited()

    # 管理者（manage_guild を持つメンバー）は対象外。
    admin = _member(USER + 1)
    admin.guild_permissions = discord.Permissions(manage_guild=True)
    admin_message = _message("ばか", author=admin, channel=channel)
    await cog.on_message(admin_message)
    admin_message.delete.assert_not_awaited()

    # Bot の投稿は対象外。
    bot_author = _member(USER + 2)
    bot_author.bot = True
    bot_message = _message("ばか", author=bot_author, channel=channel)
    await cog.on_message(bot_message)
    bot_message.delete.assert_not_awaited()
    assert await _recent_detections(db) == []


async def test_alert_cooldown_records_every_hit_but_notifies_once(bot, db, _fixed_monotonic):
    await _enable(db, action="delete", dry_run=False, words="ばか\nあほ\nぼけ")
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    log = channel.guild.get_channel(LOG_CHANNEL)
    # 別の語を使い、連投・類似文のスパム検知が重ならないようにする。
    await cog.on_message(_message("ばか", author=author, channel=channel, message_id=601))
    await cog.on_message(_message("あほ", author=author, channel=channel, message_id=602))
    rows = await _recent_detections(db)
    assert len(rows) == 2 and all(row.rule == "ngword" for row in rows)
    assert log.send.await_count == 1
    # クールダウンを過ぎるとまた通知する。
    _fixed_monotonic["now"] += 60
    await cog.on_message(_message("ぼけ", author=author, channel=channel, message_id=603))
    rows = await _recent_detections(db)
    assert len(rows) == 3 and all(row.rule == "ngword" for row in rows)
    assert log.send.await_count == 2


async def test_regex_entry_detects_and_message_without_match_passes_through(bot, db):
    await _enable(db, action="delete", dry_run=False, words="あほ")
    await ngword.add_regex(db, GUILD, "ばか\\d+")
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    regex_message = _message("これは ばか123 です", author=author, channel=channel, message_id=701)
    await cog.on_message(regex_message)
    regex_message.delete.assert_awaited_once()
    rows = await _recent_detections(db)
    assert rows[0].rule == "ngword"

    # 一致しない通常の投稿では何もしない。
    plain = _message("こんにちは", author=_member(USER + 1), channel=channel, message_id=702)
    await cog.on_message(plain)
    plain.delete.assert_not_awaited()
    assert len(await _recent_detections(db)) == 1


# --------------------------------------------------------------------------- #
# `/filter` コマンド
# --------------------------------------------------------------------------- #
class _Ctx:
    def __init__(self, guild, *, author=None, channel=None) -> None:
        self.guild = guild
        self.author = author if author is not None else _command_member()
        self.channel = channel if channel is not None else SimpleNamespace(id=CHANNEL, mention=f"<#{CHANNEL}>")
        self.interaction = None
        self.replied: list[discord.Embed] = []
        self.sent: list[discord.Embed] = []

    async def reply(self, content=None, *, embed=None, **kwargs) -> None:
        self.replied.append(embed)

    async def send(self, content=None, *, embed=None, **kwargs) -> None:
        self.sent.append(embed)


def _command_member(member_id: int = 1):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.__str__ = lambda _self: "管理者"  # type: ignore[method-assign]
    member.guild_permissions = discord.Permissions(manage_guild=True)
    member.roles = []
    return member


def _command_guild():
    return SimpleNamespace(id=GUILD, name="永山テストサーバー")


def _embed_text(embed: discord.Embed | None) -> str:
    if embed is None:
        return ""
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


async def test_filter_command_group_exposes_all_subcommands(bot):
    group = bot.get_command("filter")
    assert group is not None
    assert sorted(sub.name for sub in group.commands) == [
        "action",
        "add",
        "automod",
        "exclude",
        "list",
        "remove",
        "status",
        "test",
        "toggle",
    ]


async def test_filter_commands_toggle_action_status_and_audit(bot, db):
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=AUDIT_CHANNEL, enabled=True)
    cog = _cog(bot)
    ctx = _Ctx(_command_guild())

    await cog.filter_status.callback(cog, ctx)
    assert "無効（既定）" in _embed_text(ctx.replied[-1])

    await cog.filter_toggle.callback(cog, ctx, "on")
    settings = await ngword.get_settings(db, GUILD)
    assert settings.enabled is True
    assert "有効にしました" in _embed_text(ctx.replied[-1])
    # 同じ状態をもう一度 → 変更なし。
    await cog.filter_toggle.callback(cog, ctx, "on")
    assert "変更ありません" in _embed_text(ctx.replied[-1])

    await cog.filter_action.callback(cog, ctx, "heat")
    settings = await ngword.get_settings(db, GUILD)
    assert settings.action == "heat"
    assert "Heat" in _embed_text(ctx.replied[-1])
    await cog.filter_action.callback(cog, ctx, "unknown")
    assert "設定を確認してください" in _embed_text(ctx.replied[-1])
    await cog.filter_toggle.callback(cog, ctx, "maybe")
    assert "設定を確認してください" in _embed_text(ctx.replied[-1])

    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? AND event_type = 'ngword_admin_action' ORDER BY id",
        (GUILD,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    assert len(rows) == 2
    summaries = [json.loads(row["detail"])["summary"] for row in rows]
    assert any("有効にしました" in text for text in summaries)
    assert any("Heat" in text for text in summaries)

    await cog.filter_status.callback(cog, ctx)
    text = _embed_text(ctx.replied[-1])
    assert "✅ 有効" in text
    assert "削除＋Heat加算" in text


async def test_filter_commands_add_list_remove_and_test(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=True)
    cog = _cog(bot)
    ctx = _Ctx(_command_guild())

    await cog.filter_add.callback(cog, ctx, word="ばか", regex=False)
    assert "追加しました" in _embed_text(ctx.replied[-1])
    # 崩し書きの同じ語は重複として案内する。
    await cog.filter_add.callback(cog, ctx, word="バーカ", regex=False)
    assert "すでに登録されています" in _embed_text(ctx.replied[-1])
    # 短すぎる語は拒否する。
    await cog.filter_add.callback(cog, ctx, word="あ", regex=False)
    assert "追加できません" in _embed_text(ctx.replied[-1])

    # 正規表現: 危険なものは拒否、安全なものは追加。
    await cog.filter_add.callback(cog, ctx, word="(a+)+", regex=True)
    assert "入れ子の繰り返し" in _embed_text(ctx.replied[-1])
    await cog.filter_add.callback(cog, ctx, word="discord\\.gg/\\w+", regex=True)
    assert "正規表現を追加しました" in _embed_text(ctx.replied[-1])

    await cog.filter_list.callback(cog, ctx)
    text = _embed_text(ctx.replied[-1])
    assert "ばか" in text and "discord\\.gg/\\w+" in text
    entries = await ngword.list_entries(db, GUILD)
    assert len(entries) == 2

    # テスト（プレビュー）: 崩し書きでも一致し、無効中であることを示す。
    await cog.filter_test.callback(cog, ctx, text="これはバーカです")
    preview = _embed_text(ctx.replied[-1])
    assert "一致" in preview
    assert "ばか" in preview
    assert "無効（OFF）" in preview  # フィルタはまだ OFF

    # 正規表現も正規化した本文（全角→半角・小文字化）に照合する。
    await cog.filter_test.callback(cog, ctx, text="ＤＩＳＣＯＲＤ．ＧＧ／abc")
    regex_preview = _embed_text(ctx.replied[-1])
    assert "一致" in regex_preview
    assert "正規表現" in regex_preview
    assert "discord.gg/abc" in regex_preview

    await cog.filter_test.callback(cog, ctx, text="こんにちは")
    assert "一致しませんでした" in _embed_text(ctx.replied[-1])

    await cog.filter_test.callback(cog, ctx, text="あ" * (ngword.MAX_TEST_CHARS + 1))
    assert "1000 文字以内" in _embed_text(ctx.replied[-1])

    # 削除（表記ゆれは正規化して照合）。
    await cog.filter_remove.callback(cog, ctx, word="バカ")
    assert "削除しました" in _embed_text(ctx.replied[-1])
    await cog.filter_remove.callback(cog, ctx, word="バカ")
    assert "見つかりません" in _embed_text(ctx.replied[-1])
    assert len(await ngword.list_entries(db, GUILD)) == 1


async def test_filter_test_preview_reports_exclusions_and_dry_run(bot, db):
    excluded_role = 8100
    await _enable(db, action="warn", dry_run=False, excluded_role_ids=[excluded_role], excluded_channel_ids=[CHANNEL])
    cog = _cog(bot)
    # 実行者のチャンネルが除外 → 対象外と案内する。
    ctx = _Ctx(_command_guild())
    await cog.filter_test.callback(cog, ctx, text="ばか")
    text = _embed_text(ctx.replied[-1])
    assert "一致" in text and "対象外" in text
    # 除外されていないチャンネル・実行者なら本番の処置を案内する。
    ctx2 = _Ctx(
        _command_guild(),
        author=_command_member(2),
        channel=SimpleNamespace(id=2222, mention="<#2222>"),
    )
    await cog.filter_test.callback(cog, ctx2, text="ばか")
    text2 = _embed_text(ctx2.replied[-1])
    assert "削除＋警告" in text2 and "本番なら" in text2
    # ドライラン ON なら記録のみと案内する。
    await guild_settings.update_settings(db, GUILD, dry_run=True)
    await cog.filter_test.callback(cog, ctx2, text="ばか")
    assert "ドライラン ON" in _embed_text(ctx2.replied[-1])


async def test_filter_exclude_command(bot, db):
    cog = _cog(bot)
    ctx = _Ctx(_command_guild())
    role = SimpleNamespace(id=70, mention="<@&70>")
    channel = SimpleNamespace(id=80, mention="<#80>")
    everyone = SimpleNamespace(id=GUILD, mention="@everyone")

    await cog.filter_exclude.callback(cog, ctx, None, None, None)
    assert "NGワード" in _embed_text(ctx.replied[-1])

    await cog.filter_exclude.callback(cog, ctx, role, None, None)
    settings = await ngword.get_settings(db, GUILD)
    assert settings.excluded_role_ids == [70]
    assert "追加しました" in _embed_text(ctx.replied[-1])

    await cog.filter_exclude.callback(cog, ctx, None, channel, None)
    settings = await ngword.get_settings(db, GUILD)
    assert settings.excluded_channel_ids == [80]

    # state を省略すると切り替え（外れる）。
    await cog.filter_exclude.callback(cog, ctx, role, None, None)
    settings = await ngword.get_settings(db, GUILD)
    assert settings.excluded_role_ids == []

    # すでに同じ状態での指定は変更なし。
    await cog.filter_exclude.callback(cog, ctx, role, None, "on")
    await cog.filter_exclude.callback(cog, ctx, role, None, "on")
    assert "変更ありません" in _embed_text(ctx.replied[-1])

    # @everyone は拒否する。
    await cog.filter_exclude.callback(cog, ctx, everyone, None, "on")
    assert "@everyone" in _embed_text(ctx.replied[-1])
    await cog.filter_exclude.callback(cog, ctx, role, None, "maybe")
    assert "設定を確認してください" in _embed_text(ctx.replied[-1])


def test_antiraid_package_reexports_ngword_embeds():
    assert callable(antiraid_pkg._ngword_alert_embed)
    assert callable(antiraid_pkg._ngword_status_embed)
    assert callable(antiraid_pkg._ngword_list_embed)
    assert callable(antiraid_pkg._ngword_test_embed)


# --------------------------------------------------------------------------- #
# 編集後の本文・スパム判定との連携（Qodo レビュー対応）
# --------------------------------------------------------------------------- #
async def test_message_edit_is_checked_by_ngword_filter(bot, db):
    await _enable(db, action="delete", dry_run=False)
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    before = _message("こんにちは", author=author, channel=channel, message_id=801)
    after = _message("こんにちは ばか", author=author, channel=channel, message_id=801)
    await cog.on_message_edit(before, after)
    after.delete.assert_awaited_once()
    rows = await _recent_detections(db)
    assert len(rows) == 1 and rows[0].rule == "ngword"

    # 本文が変わっていなければ判定しない。
    unchanged = _message("ばか", author=_member(USER + 1), channel=channel, message_id=802)
    await cog.on_message_edit(unchanged, unchanged)
    assert len(await _recent_detections(db)) == 1

    # 管理者（manage_guild）・Bot の編集は対象外。
    admin = _member(USER + 2)
    admin.guild_permissions = discord.Permissions(manage_guild=True)
    admin_before = _message("こんにちは", author=admin, channel=channel, message_id=803)
    admin_after = _message("ばか", author=admin, channel=channel, message_id=803)
    await cog.on_message_edit(admin_before, admin_after)
    admin_after.delete.assert_not_awaited()
    bot_author = _member(USER + 3)
    bot_author.bot = True
    bot_before = _message("こんにちは", author=bot_author, channel=channel, message_id=804)
    bot_after = _message("ばか", author=bot_author, channel=channel, message_id=804)
    await cog.on_message_edit(bot_before, bot_after)
    bot_after.delete.assert_not_awaited()
    assert len(await _recent_detections(db)) == 1


async def test_delete_only_match_still_runs_spam_detection(bot, db):
    # 削除のみ（delete）で一致しても、スパム判定は打ち切らず Heat 加算へ続ける。
    await _enable(db, action="delete", dry_run=False)
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    message = _message("ばか", author=author, channel=channel, message_id=811)
    message.mentions = [MagicMock() for _ in range(6)]  # 大量メンションのシグナル
    await cog.on_message(message)

    assert await heat.get_heat(db, GUILD, USER) > 0.0
    key = (GUILD, USER)
    assert len(cog._recent[key]) == 1
    assert len(cog._channel_recent[(GUILD, CHANNEL)]) == 1
    rows = await _recent_detections(db)
    assert [row.rule for row in rows] == ["ngword"]

    # Heat が積み上がって段階的処置のしきい値に届くと、スパム検知も記録される。
    second = _message("ばか ばか", author=author, channel=channel, message_id=812)
    second.mentions = [MagicMock() for _ in range(6)]
    await cog.on_message(second)
    rows = await _recent_detections(db)
    rules = [row.rule for row in rows]
    assert "ngword" in rules
    assert any(rule != "ngword" for rule in rules), rules
    assert len(cog._recent[key]) == 2
    assert len(cog._channel_recent[(GUILD, CHANNEL)]) == 2


async def test_dry_run_match_records_history_and_runs_spam_detection(bot, db):
    # 全体ドライラン中は処置しないが、投稿を履歴・時間窓に残してスパム判定も続ける。
    await _enable(db, action="delete", dry_run=True)
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=AUDIT_CHANNEL, enabled=True)
    cog = _cog(bot)
    channel = _channel()
    author = _member(USER)
    first = _message("ばか", author=author, channel=channel, message_id=821)
    first.mentions = [MagicMock() for _ in range(6)]
    await cog.on_message(first)
    second = _message("ばか", author=author, channel=channel, message_id=822)
    await cog.on_message(second)

    first.delete.assert_not_awaited()
    second.delete.assert_not_awaited()
    key = (GUILD, USER)
    assert len(cog._recent[key]) == 2
    assert len(cog._channel_recent[(GUILD, CHANNEL)]) == 2
    rows = await _recent_detections(db)
    ngword_rows = [row for row in rows if row.rule == "ngword"]
    spam_rows = [row for row in rows if row.rule != "ngword"]
    assert len(ngword_rows) == 2
    assert ngword_rows[0].action == "log_only" and ngword_rows[0].dry_run is True
    assert spam_rows, "ドライランでもスパム判定（大量メンション等）が記録される"
    assert all(row.dry_run is True for row in spam_rows)
    # ドライランでは Heat を加算したことによる実処置（削除・タイムアウト等）はしない。
    author.timeout.assert_not_awaited()


async def test_filter_add_keeps_multi_word_phrase(bot, db):
    cog = _cog(bot)
    ctx = _Ctx(_command_guild())
    await cog.filter_add.callback(cog, ctx, word="死ね 野郎", regex=False)
    entries = await ngword.list_entries(db, GUILD)
    assert [entry.pattern for entry in entries] == ["死ね 野郎"]
    assert entries[0].match_key == "死ね野郎"
    assert ngword.match_entries(entries, "この 死ね　野郎 です") is not None
