"""NGワードの Discord 純正 AutoMod 同期（Step 2-⑥）のテスト。

- キーワード変換（ASCII 英数字は単語単位・日本語/記号は `*語*` の部分一致・使えない文字と文字数超過はスキップ）
- 上限の厳守（KEYWORD ルール 6 個・ギルド全体 1000 語・1 語 60 文字・除外ロール 20 件・除外チャンネル 50 件）
  と、スキップ理由ごとの件数・例の集計（勝手に切り詰めない）
- 手動で作成された AutoMod ルールを守る判断（保存 ID のルールが管理タグ/作成者と一致しなければ触れない等）
- 同期設定・同期状態の読み書き（既定 OFF・revision・監査・成功/失敗/削除の記録）と v38 → v40 の移行（招待トラッカーの v39 を経由）
- Cog の同期実行（権限不足・作成/更新/削除・HTTP エラー時のフェイルセーフ・NGワード本体を変えないこと）
- `/filter automod` のコマンド（status / sync / toggle / remove）と自動同期・`main.web_action`
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import discord
import pytest

import main
from services import database as database_module
from services import guild_settings, ngword, ngword_automod
from services import logging as audit_service

GUILD = 9001
BOT_ID = 999
USER = 5001
BOT_RULE_ID = 4242
MANUAL_RULE_ID = 7777
LOG_CHANNEL = 555
ROLE_A = 101
ROLE_B = 102
CHANNEL_A = 556


# --------------------------------------------------------------------------- #
# キーワード変換と計画（純粋関数）
# --------------------------------------------------------------------------- #
def test_keyword_for_ascii_words_is_whole_word_and_japanese_is_wrapped():
    assert ngword_automod.keyword_for("discord") == ("discord", None)
    assert ngword_automod.keyword_for("bad word") == ("bad word", None)
    # ASCII の記号を含む語は部分一致（どこかに含まれる）にする。
    assert ngword_automod.keyword_for("discord.gg") == ("*discord.gg*", None)
    # 日本語など非 ASCII を含む語は Moriq の照合キー（正規化後の語句）で部分一致にする。
    assert ngword_automod.keyword_for("ばか", "ばか") == ("*ばか*", None)
    assert ngword_automod.keyword_for("ば・か", "ばか") == ("*ばか*", None)
    assert ngword_automod.keyword_for("ばーか", "ばか") == ("*ばか*", None)
    assert ngword_automod.keyword_for("バカ", "ばか") == ("*ばか*", None)
    assert ngword_automod.keyword_for("ＤＩＳＣＯＲＤ", "discord") == ("*discord*", None)
    # match_key が無ければ原文を使う。
    assert ngword_automod.keyword_for("ばか") == ("*ばか*", None)


def test_keyword_for_skips_unsupported_and_too_long():
    assert ngword_automod.keyword_for("") == (None, ngword_automod.SKIP_UNSUPPORTED)
    # ワイルドカードやバックスラッシュは意味が変わるので同期しない。
    assert ngword_automod.keyword_for("ba*ka") == (None, ngword_automod.SKIP_UNSUPPORTED)
    assert ngword_automod.keyword_for("ba\\ka") == (None, ngword_automod.SKIP_UNSUPPORTED)
    assert ngword_automod.keyword_for("ば\nか") == (None, ngword_automod.SKIP_UNSUPPORTED)
    assert ngword_automod.keyword_for("ば\u200bか") == (None, ngword_automod.SKIP_UNSUPPORTED)
    # 60 文字を超える語はスキップ（日本語は前後の * を含めて 60 文字以内）。
    assert ngword_automod.keyword_for("x" * 60) == ("x" * 60, None)
    assert ngword_automod.keyword_for("x" * 61) == (None, ngword_automod.SKIP_TOO_LONG)
    assert ngword_automod.keyword_for("あ" * 59) == (None, ngword_automod.SKIP_TOO_LONG)
    assert ngword_automod.keyword_for("あ" * 58) == ("*" + "あ" * 58 + "*", None)


def _entry(entry_id: int = 1, *, kind: str = ngword.KIND_WORD, pattern: str = "ばか") -> ngword.NgwordEntry:
    key = ngword.normalize_word(pattern) if kind == ngword.KIND_WORD else pattern
    return ngword.NgwordEntry(
        id=entry_id, guild_id=GUILD, kind=kind, pattern=pattern, match_key=key, created_at="x", created_by=None
    )


def test_build_keyword_plan_counts_each_skip_reason_with_examples():
    entries = [
        _entry(1, pattern="ばか"),
        _entry(2, pattern="discord"),
        _entry(3, kind=ngword.KIND_REGEX, pattern=r"discord\\.gg/\\w+"),
        _entry(4, kind=ngword.KIND_REGEX, pattern=r"http[s]?://"),
        _entry(5, pattern="ba*ka"),
        _entry(6, pattern="x" * 61),
        # 崩し書きの語は正規化後の語句で同期するため、すでに「ばか」と重なる。
        _entry(7, pattern="ばーか"),
    ]
    plan = ngword_automod.build_keyword_plan(entries)
    assert plan.keywords == ["*ばか*", "discord"]
    assert plan.skipped == {
        ngword_automod.SKIP_REGEX: 2,
        ngword_automod.SKIP_UNSUPPORTED: 1,
        ngword_automod.SKIP_TOO_LONG: 1,
        ngword_automod.SKIP_DUPLICATE: 1,
    }
    assert plan.skipped_count == 5
    detail = plan.skipped_detail()
    regex_item = next(item for item in detail if item["reason"] == ngword_automod.SKIP_REGEX)
    assert regex_item["count"] == 2
    assert len(regex_item["examples"]) == 2
    assert all(label for label in ngword_automod.SKIP_REASON_LABELS.values())


def test_build_keyword_plan_dedupes_and_clamps_per_rule_limit():
    entries = [_entry(1, pattern="ばか"), _entry(2, pattern="ばか")]
    plan = ngword_automod.build_keyword_plan(entries)
    assert plan.keywords == ["*ばか*"]
    assert plan.skipped == {ngword_automod.SKIP_DUPLICATE: 1}

    # 1000 語の上限は 1 つの KEYWORD ルールごと（`limit`）。収まらない語は limit でスキップする。
    many = [_entry(index, pattern=f"word{index}") for index in range(1, 5)]
    plan = ngword_automod.build_keyword_plan(many, limit=1)
    assert plan.keywords == ["word1"]
    assert plan.skipped == {ngword_automod.SKIP_LIMIT: 3}

    # 上限が 0 なら 1 語も同期しない（切り詰めずスキップとして数える）。
    plan = ngword_automod.build_keyword_plan(many, limit=0)
    assert plan.keywords == []
    assert plan.skipped == {ngword_automod.SKIP_LIMIT: 4}
    assert ngword_automod.MAX_KEYWORDS_TOTAL == 1000


def test_build_keyword_plan_examples_are_capped():
    entries = [_entry(index, pattern=f"x{index}*") for index in range(1, 10)]
    plan = ngword_automod.build_keyword_plan(entries)
    assert plan.skipped == {ngword_automod.SKIP_UNSUPPORTED: 9}
    assert len(plan.examples[ngword_automod.SKIP_UNSUPPORTED]) == ngword_automod.MAX_SKIP_EXAMPLES


def _rule(
    rule_id: int,
    *,
    name: str = ngword_automod.AUTOMOD_RULE_NAME,
    creator_id: int = BOT_ID,
    trigger_type: discord.AutoModRuleTriggerType = discord.AutoModRuleTriggerType.keyword,
    keywords: tuple[str, ...] = (),
) -> ngword_automod.ExistingRule:
    return ngword_automod.ExistingRule(
        id=rule_id,
        name=name,
        creator_id=creator_id,
        trigger_type=trigger_type.value,
        keywords=keywords,
    )


def test_resolve_managed_rule_only_touches_the_bots_own_tagged_rule():
    managed = _rule(BOT_RULE_ID, keywords=("*ばか*",))
    manual = _rule(MANUAL_RULE_ID, name="手動のNGワード", creator_id=500, keywords=("ng",))
    rules = [managed, manual]

    # 保存 ID が Bot の管理ルールを指す → 編集対象。
    found, problem = ngword_automod.resolve_managed_rule(rules, stored_rule_id=BOT_RULE_ID, bot_user_id=BOT_ID)
    assert problem is None and found is not None and found.id == BOT_RULE_ID

    # 保存 ID が手動ルール（名前も作成者も違う）を指す → 何も触らずエラー。
    found, problem = ngword_automod.resolve_managed_rule(rules, stored_rule_id=MANUAL_RULE_ID, bot_user_id=BOT_ID)
    assert found is None
    assert problem == ngword_automod.MANAGED_RULE_MISMATCH

    # 名前が同じでも作成者が管理者なら管理ルールとみなさない。
    fake_tag = _rule(8000, creator_id=500)
    found, problem = ngword_automod.resolve_managed_rule([fake_tag], stored_rule_id=8000, bot_user_id=BOT_ID)
    assert found is None and problem == ngword_automod.MANAGED_RULE_MISMATCH

    # 保存 ID のルールが消えている → 新規作成（None, None）。
    assert ngword_automod.resolve_managed_rule(rules, stored_rule_id=123456, bot_user_id=BOT_ID) == (None, None)

    # ID 未保存なら、管理タグ＋Bot 作成のルールがちょうど 1 つのときだけ引き継ぐ。
    adopted, problem = ngword_automod.resolve_managed_rule(rules, stored_rule_id=None, bot_user_id=BOT_ID)
    assert problem is None and adopted is not None and adopted.id == BOT_RULE_ID
    assert ngword_automod.resolve_managed_rule([manual], stored_rule_id=None, bot_user_id=BOT_ID) == (None, None)
    assert ngword_automod.resolve_managed_rule([], stored_rule_id=None, bot_user_id=BOT_ID) == (None, None)

    # 同じ名前・Bot 作成のルールが複数 → どのルールか決められないのでエラー。
    duplicate = _rule(9000)
    found, problem = ngword_automod.resolve_managed_rule([managed, duplicate], stored_rule_id=None, bot_user_id=BOT_ID)
    assert found is None and problem == ngword_automod.MULTIPLE_MANAGED_RULES

    # KEYWORD 以外のトリガーは対象にしない。
    spam = _rule(9100, trigger_type=discord.AutoModRuleTriggerType.spam)
    assert not spam.is_managed_by(BOT_ID)
    assert ngword_automod.resolve_managed_rule([spam], stored_rule_id=9100, bot_user_id=BOT_ID)[1] is not None


def test_rule_slot_problem_and_keyword_rule_count():
    managed = _rule(BOT_RULE_ID, keywords=("a", "b"))
    manual = _rule(MANUAL_RULE_ID, name="manual", creator_id=500, keywords=("x", "y", "z"))
    spam = _rule(9100, trigger_type=discord.AutoModRuleTriggerType.spam)
    rules = [managed, manual, spam]
    assert ngword_automod.keyword_rule_count(rules) == 2

    # KEYWORD ルールが 6 個に達していたら新規作成はできない（更新は可能）。
    keyword_rules = [_rule(1000 + index, name="manual", creator_id=500) for index in range(6)]
    problem = ngword_automod.rule_slot_problem(keyword_rules, creating=True)
    assert problem is not None and "6" in problem
    assert ngword_automod.rule_slot_problem(keyword_rules, creating=False) is None
    assert ngword_automod.rule_slot_problem(keyword_rules[:5], creating=True) is None


def test_build_exempt_plan_dedupes_drops_everyone_and_clamps_to_discord_limits():
    roles = [GUILD, ROLE_A, ROLE_B, ROLE_A] + list(range(200, 225))
    channels = list(range(300, 360))
    plan = ngword_automod.build_exempt_plan(
        guild_id=GUILD, excluded_role_ids=roles, admin_role_ids=[ROLE_B], excluded_channel_ids=channels
    )
    assert GUILD not in plan.role_ids
    assert plan.role_ids[0] == ROLE_A and plan.role_ids[1] == ROLE_B
    assert len(plan.role_ids) == ngword_automod.MAX_EXEMPT_ROLES
    assert plan.dropped_roles == len(set(roles)) - 1 - ngword_automod.MAX_EXEMPT_ROLES
    assert len(plan.channel_ids) == ngword_automod.MAX_EXEMPT_CHANNELS
    assert plan.dropped_channels == len(channels) - ngword_automod.MAX_EXEMPT_CHANNELS


def test_build_rule_payload_uses_management_tag_and_block_message():
    payload = ngword_automod.build_rule_payload(["*ばか*", "discord"], enabled=False, alert_channel_id=LOG_CHANNEL)
    assert payload.name == ngword_automod.AUTOMOD_RULE_NAME
    assert payload.keywords == ["*ばか*", "discord"]
    assert payload.enabled is False
    assert payload.alert_channel_id == LOG_CHANNEL
    assert len(payload.custom_message) <= ngword_automod.MAX_BLOCK_MESSAGE_LENGTH


# --------------------------------------------------------------------------- #
# DB: 設定・同期状態・移行
# --------------------------------------------------------------------------- #
async def test_migrate_from_v38_adds_ngword_automod_and_keeps_data(tmp_path):
    path = tmp_path / "v38.db"
    conn = await aiosqlite.connect(path)
    try:
        for version, script in database_module.MIGRATIONS:
            if version > 38:
                break
            await conn.executescript(script)
        await conn.execute("INSERT INTO schema_version (version) VALUES (38)")
        await conn.execute("INSERT INTO guild_settings (guild_id, admin_role_ids, updated_at) VALUES (7, '[11]', 'x')")
        await conn.execute(
            "INSERT INTO ngword_settings (guild_id, enabled, action, updated_at) VALUES (7, 1, 'warn', 'x')"
        )
        await conn.commit()
    finally:
        await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        assert database_module.SCHEMA_VERSION >= 41
        cursor = await database.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        assert "ngword_automod" in tables
        cursor = await database.conn.execute("SELECT admin_role_ids FROM guild_settings WHERE guild_id = 7")
        row = await cursor.fetchone()
        await cursor.close()
        assert row["admin_role_ids"] == "[11]"
        assert await ngword.has_settings(database, 7) is True
        # 既存の NGワード設定は残り、AutoMod 同期は既定 OFF で行を作らない。
        assert (await ngword.get_settings(database, 7)).enabled is True
        assert await ngword_automod.has_settings(database, GUILD) is False
        settings = await ngword_automod.get_settings(database, GUILD)
        assert settings.enabled is False
        assert settings.rule_id is None
        assert settings.synced_count == 0
        assert settings.skipped_detail == []
    finally:
        await database.close()


async def test_automod_settings_default_off_and_update_with_revision_and_audit(db):
    assert await ngword_automod.has_settings(db, GUILD) is False
    current = await ngword_automod.get_settings(db, GUILD)
    assert current.enabled is False and current.rule_id is None

    changes: dict[str, tuple[object, object]] = {}
    updated = await ngword_automod.update_settings(
        db,
        GUILD,
        enabled=True,
        expected_revision="absent",
        changes=changes,
        audit={
            "actor": "tester",
            "actor_id": 7,
            "action": "filter.automod_toggle",
            "detail": {"changes": {"enabled": True}},
        },
    )
    assert updated.enabled is True
    assert changes == {"enabled": (False, True)}
    assert await ngword_automod.has_settings(db, GUILD) is True

    with pytest.raises(ValueError):
        await ngword_automod.update_settings(db, GUILD, enabled="yes")

    # 古い revision での保存は拒否される。
    from services.revision import RevisionConflict

    with pytest.raises(RevisionConflict):
        await ngword_automod.update_settings(db, GUILD, enabled=False, expected_revision="stale")

    cursor = await db.conn.execute("SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id", (GUILD,))
    actions = [row["action"] for row in await cursor.fetchall()]
    await cursor.close()
    assert actions == ["filter.automod_toggle"]


async def test_record_sync_success_failure_and_removed_keep_state_safely(db):
    await ngword_automod.update_settings(db, GUILD, enabled=True)
    before = await ngword_automod.get_settings(db, GUILD)

    skipped = [{"reason": ngword_automod.SKIP_REGEX, "count": 2, "examples": ["(a+)"]}]
    await ngword_automod.record_sync_success(db, GUILD, rule_id=BOT_RULE_ID, synced_count=5, skipped_detail=skipped)
    after = await ngword_automod.get_settings(db, GUILD)
    assert after.rule_id == BOT_RULE_ID
    assert after.synced_count == 5 and after.skipped_count == 2
    assert after.skipped_detail == skipped
    assert after.last_synced_at is not None and after.last_error is None
    # 同期結果の記録は設定の世代（updated_at）と自動同期の設定を変えない。
    assert after.enabled is True
    assert after.updated_at == before.updated_at

    await ngword_automod.record_sync_failure(db, GUILD, error="Discord API で失敗しました（HTTP 500）。" * 30)
    failed = await ngword_automod.get_settings(db, GUILD)
    assert failed.last_error is not None and len(failed.last_error) <= ngword_automod.MAX_ERROR_LENGTH
    assert failed.last_attempt_at is not None
    # 失敗しても前回の成功状態は残す。
    assert failed.rule_id == BOT_RULE_ID and failed.synced_count == 5 and failed.last_synced_at == after.last_synced_at
    assert failed.updated_at == before.updated_at

    await ngword_automod.record_rule_removed(db, GUILD)
    removed = await ngword_automod.get_settings(db, GUILD)
    assert removed.rule_id is None
    assert removed.synced_count == 0 and removed.skipped_count == 0
    assert removed.last_error is None
    assert removed.enabled is True

    # 行が無い状態での失敗・成功も、既定値のまま記録できる（enabled は OFF のまま）。
    await ngword_automod.record_sync_failure(db, 1234, error="x")
    row = await ngword_automod.get_settings(db, 1234)
    assert row.enabled is False and row.last_error == "x"
    # 壊れた skipped_detail は空として扱う。
    async with db.transaction() as conn:
        await conn.execute("UPDATE ngword_automod SET skipped_detail = 'not-json' WHERE guild_id = ?", (1234,))
    assert (await ngword_automod.get_settings(db, 1234)).skipped_detail == []


# --------------------------------------------------------------------------- #
# Cog: 同期の実行
# --------------------------------------------------------------------------- #
def _log_channel():
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = LOG_CHANNEL
    channel.mention = f"<#{LOG_CHANNEL}>"
    channel.permissions_for = MagicMock(
        return_value=discord.Permissions(view_channel=False, send_messages=True, embed_links=True)
    )
    return channel


def _guild(*, manage_guild: bool = True, with_log_channel: bool = False):
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "永山テストサーバー"
    guild.default_role = SimpleNamespace(id=GUILD)
    guild.me = SimpleNamespace(id=BOT_ID, guild_permissions=discord.Permissions(manage_guild=manage_guild))
    log_channel = _log_channel() if with_log_channel else None
    if log_channel is not None:
        log_channel.guild = guild
        guild.get_channel = MagicMock(return_value=log_channel)
    else:
        guild.get_channel = MagicMock(return_value=None)
    guild.fetch_automod_rules = AsyncMock(return_value=[])
    guild.create_automod_rule = AsyncMock(return_value=SimpleNamespace(id=BOT_RULE_ID))
    return guild


def _discord_rule(
    rule_id: int,
    *,
    name: str = ngword_automod.AUTOMOD_RULE_NAME,
    creator_id: int = BOT_ID,
    trigger_type: discord.AutoModRuleTriggerType = discord.AutoModRuleTriggerType.keyword,
    keywords: tuple[str, ...] = (),
):
    rule = MagicMock()
    rule.id = rule_id
    rule.name = name
    rule.creator_id = creator_id
    rule.trigger = SimpleNamespace(type=trigger_type, keyword_filter=list(keywords))
    rule.edit = AsyncMock(return_value=SimpleNamespace(id=rule_id))
    rule.delete = AsyncMock()
    return rule


def _cog(bot):
    cog = bot.get_cog("AntiRaid")
    assert cog is not None
    return cog


@pytest.fixture
def _bot_user(bot):
    bot._connection.user = SimpleNamespace(id=BOT_ID)
    yield
    bot._connection.user = None


async def _prepare_filter(db, *, enabled: bool = True, words: str = "ばか\ndiscord", excluded_roles=None):
    await ngword.update_settings(
        db,
        GUILD,
        enabled=enabled,
        excluded_role_ids=excluded_roles or [],
        excluded_channel_ids=[CHANNEL_A],
    )
    await ngword.add_words(db, GUILD, words)


async def test_automod_sync_requires_manage_guild_and_records_error(bot, db, _bot_user):
    await _prepare_filter(db)
    guild = _guild(manage_guild=False)
    cog = _cog(bot)
    report = await cog.automod_sync(guild, actor_id=USER, actor_name="管理者")
    assert report.ok is False
    assert "サーバー管理" in (report.error or "")
    guild.fetch_automod_rules.assert_not_awaited()
    guild.create_automod_rule.assert_not_awaited()
    saved = await ngword_automod.get_settings(db, GUILD)
    assert saved.last_error is not None and "サーバー管理" in saved.last_error
    assert saved.rule_id is None and saved.synced_count == 0
    # NGワード本体は変わらない。
    assert (await ngword.get_settings(db, GUILD)).enabled is True
    assert len(await ngword.list_entries(db, GUILD)) == 2


async def test_automod_sync_creates_dedicated_rule_with_actions_and_exemptions(bot, db, _bot_user):
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=LOG_CHANNEL, enabled=True)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL, dry_run=False)
    await ngword.update_settings(
        db,
        GUILD,
        enabled=True,
        action="heat",
        excluded_role_ids=[ROLE_A],
        excluded_channel_ids=[CHANNEL_A],
    )
    await ngword.add_words(db, GUILD, "ばか\ndiscord\nba*ka")
    await ngword.add_regex(db, GUILD, r"discord\\.gg/\\w+")
    guild = _guild(with_log_channel=True)
    cog = _cog(bot)
    report = await cog.automod_sync(guild, actor_id=USER, actor_name="管理者")

    assert report.ok is True and report.action == "created"
    assert report.rule_id == BOT_RULE_ID
    assert report.synced_count == 2
    assert report.skipped_count == 2  # 正規表現 1 + 使えない文字 1
    # 日本語を含む語は正規化後の語句で同期し、崩し書きは Moriq 側でのみ捕捉することを補足に出す。
    assert any("崩し書き" in note for note in report.notes)
    guild.create_automod_rule.assert_awaited_once()
    kwargs = guild.create_automod_rule.await_args.kwargs
    assert kwargs["name"] == ngword_automod.AUTOMOD_RULE_NAME
    assert kwargs["event_type"] is discord.AutoModRuleEventType.message_send
    assert kwargs["enabled"] is True
    assert kwargs["trigger"].type is discord.AutoModRuleTriggerType.keyword
    assert kwargs["trigger"].keyword_filter == ["*ばか*", "discord"]
    actions = kwargs["actions"]
    assert actions[0].type is discord.AutoModRuleActionType.block_message
    assert actions[0].custom_message == ngword_automod.BLOCK_MESSAGE
    # 非公開の検知ログチャンネルがあるときだけアラート通知も付ける。
    assert actions[1].type is discord.AutoModRuleActionType.send_alert_message
    assert actions[1].channel_id == LOG_CHANNEL
    assert [obj.id for obj in kwargs["exempt_roles"]] == [ROLE_A]
    assert [obj.id for obj in kwargs["exempt_channels"]] == [CHANNEL_A]

    saved = await ngword_automod.get_settings(db, GUILD)
    assert saved.rule_id == BOT_RULE_ID
    assert saved.synced_count == 2 and saved.skipped_count == 2
    assert saved.last_error is None and saved.last_synced_at is not None
    assert {item["reason"] for item in saved.skipped_detail} == {
        ngword_automod.SKIP_REGEX,
        ngword_automod.SKIP_UNSUPPORTED,
    }
    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? AND event_type = 'ngword_admin_action' ORDER BY id",
        (GUILD,),
    )
    details = [json.loads(row["detail"]) for row in await cursor.fetchall()]
    await cursor.close()
    assert any("Discord AutoMod と同期" in str(item.get("summary")) for item in details)


async def test_automod_sync_disabled_filter_creates_disabled_rule_without_alert(bot, db, _bot_user):
    await _prepare_filter(db, enabled=False)
    guild = _guild(with_log_channel=False)
    cog = _cog(bot)
    report = await cog.automod_sync(guild)
    assert report.ok is True
    kwargs = guild.create_automod_rule.await_args.kwargs
    assert kwargs["enabled"] is False  # ルールの有効/無効はフィルタの ON/OFF に合わせる
    assert [action.type for action in kwargs["actions"]] == [discord.AutoModRuleActionType.block_message]
    assert any("無効（OFF）" in note for note in report.notes)


async def test_automod_sync_dry_run_keeps_rule_disabled_and_resync_enables_it(bot, db, _bot_user):
    # 全体ドライランが ON（既定）でフィルタ ON の間は、Discord のルールも無効にする。
    await guild_settings.update_settings(db, GUILD, dry_run=True)
    await _prepare_filter(db, words="discord")
    guild = _guild()
    cog = _cog(bot)
    report = await cog.automod_sync(guild)
    assert report.ok is True and report.action == "created"
    assert guild.create_automod_rule.await_args.kwargs["enabled"] is False
    assert any("ドライラン" in note for note in report.notes)

    # ドライランを OFF にして再同期すると、同じ管理ルールが有効になる。
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    own = _discord_rule(BOT_RULE_ID, keywords=("discord",))
    guild.fetch_automod_rules = AsyncMock(return_value=[own])
    report = await cog.automod_sync(guild)
    assert report.ok is True and report.action == "updated"
    own.edit.assert_awaited_once()
    assert own.edit.await_args.kwargs["enabled"] is True
    assert not any("ドライラン" in note for note in report.notes)


async def test_automod_sync_never_touches_manual_rules(bot, db, _bot_user):
    await _prepare_filter(db)
    manual = _discord_rule(MANUAL_RULE_ID, name="管理者の手動ルール", creator_id=500, keywords=("manual",))
    guild = _guild()
    guild.fetch_automod_rules = AsyncMock(return_value=[manual])
    cog = _cog(bot)

    # 保存 ID が手動ルールを指していたら、エラーにして何も触らない。
    await ngword_automod.record_sync_success(db, GUILD, rule_id=MANUAL_RULE_ID, synced_count=1)
    report = await cog.automod_sync(guild)
    assert report.ok is False and report.error == ngword_automod.MANAGED_RULE_MISMATCH
    manual.edit.assert_not_awaited()
    manual.delete.assert_not_awaited()
    guild.create_automod_rule.assert_not_awaited()

    # 保存 ID が無ければ、手動ルールには触れず新しい専用ルールを作る。
    async with db.transaction() as conn:
        await conn.execute("UPDATE ngword_automod SET rule_id = NULL WHERE guild_id = ?", (GUILD,))
    report = await cog.automod_sync(guild)
    assert report.ok is True and report.action == "created"
    manual.edit.assert_not_awaited()
    manual.delete.assert_not_awaited()
    assert guild.create_automod_rule.await_count == 1


async def test_automod_sync_updates_own_rule_and_respects_rule_limit(bot, db, _bot_user):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    await _prepare_filter(db)
    own = _discord_rule(BOT_RULE_ID, keywords=("old",))
    manual_rules = [
        _discord_rule(1000 + index, name=f"手動 {index}", creator_id=500, keywords=("x",)) for index in range(5)
    ]
    guild = _guild()
    guild.fetch_automod_rules = AsyncMock(return_value=[own, *manual_rules])
    await ngword_automod.record_sync_success(db, GUILD, rule_id=BOT_RULE_ID, synced_count=1)
    cog = _cog(bot)
    report = await cog.automod_sync(guild)
    assert report.ok is True and report.action == "updated"
    own.edit.assert_awaited_once()
    guild.create_automod_rule.assert_not_awaited()
    for rule in manual_rules:
        rule.edit.assert_not_awaited()
        rule.delete.assert_not_awaited()
    # 他の KEYWORD ルールの語数とは独立に、管理ルールへ自分の語を同期する。
    assert report.synced_count == 2
    assert own.edit.await_args.kwargs["enabled"] is True

    # 専用ルールが無く、すでに KEYWORD ルールが 6 個 → 新規作成しない（既存ルールも触らない）。
    six_manual = [
        _discord_rule(2000 + index, name=f"手動 {index}", creator_id=500, keywords=("x",)) for index in range(6)
    ]
    guild2 = _guild()
    guild2.fetch_automod_rules = AsyncMock(return_value=six_manual)
    async with db.transaction() as conn:
        await conn.execute("UPDATE ngword_automod SET rule_id = NULL WHERE guild_id = ?", (GUILD,))
    report = await cog.automod_sync(guild2)
    assert report.ok is False and "6" in (report.error or "")
    guild2.create_automod_rule.assert_not_awaited()
    for rule in six_manual:
        rule.edit.assert_not_awaited()
        rule.delete.assert_not_awaited()


async def test_automod_sync_counts_keywords_per_rule_not_across_manual_rules(bot, db, _bot_user):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    await _prepare_filter(db, words="word1\nword2\nword3")
    # 手動の KEYWORD ルールが 999 語を使っていても、1000 語の上限はルールごとなので全語同期する。
    manual = _discord_rule(
        MANUAL_RULE_ID, name="手動", creator_id=500, keywords=tuple(f"k{index}" for index in range(999))
    )
    guild = _guild()
    guild.fetch_automod_rules = AsyncMock(return_value=[manual])
    cog = _cog(bot)
    report = await cog.automod_sync(guild)
    assert report.ok is True and report.synced_count == 3
    kwargs = guild.create_automod_rule.await_args.kwargs
    assert kwargs["trigger"].keyword_filter == ["word1", "word2", "word3"]
    assert report.skipped_count == 0
    manual.edit.assert_not_awaited()


async def test_automod_sync_fails_when_exemptions_exceed_discord_limits(bot, db, _bot_user):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    await ngword.update_settings(db, GUILD, enabled=True, excluded_role_ids=[5000 + index for index in range(21)])
    await ngword.add_words(db, GUILD, "ばか")
    guild = _guild()
    cog = _cog(bot)
    report = await cog.automod_sync(guild)
    assert report.ok is False
    assert "除外ロール" in (report.error or "") and "20" in (report.error or "")
    guild.create_automod_rule.assert_not_awaited()
    saved = await ngword_automod.get_settings(db, GUILD)
    assert saved.rule_id is None and saved.last_error is not None
    # NGワード本体は変わらない。
    assert [entry.pattern for entry in await ngword.list_entries(db, GUILD)] == ["ばか"]

    # 除外ロールを上限（20 件）以内に戻すと同期できる。
    await ngword.update_settings(db, GUILD, excluded_role_ids=[5000 + index for index in range(20)])
    report = await cog.automod_sync(guild)
    assert report.ok is True and report.synced_count == 1
    assert len(guild.create_automod_rule.await_args.kwargs["exempt_roles"]) == 20


async def test_automod_sync_deletes_only_own_rule_when_nothing_to_sync(bot, db, _bot_user):
    await ngword.update_settings(db, GUILD, enabled=True)
    await ngword.add_regex(db, GUILD, r"discord\\.gg/\\w+")  # 正規表現は同期対象外 → 語が 0 件
    own = _discord_rule(BOT_RULE_ID, keywords=("旧",))
    manual = _discord_rule(MANUAL_RULE_ID, name="手動", creator_id=500, keywords=("ng",))
    guild = _guild()
    guild.fetch_automod_rules = AsyncMock(return_value=[own, manual])
    await ngword_automod.record_sync_success(db, GUILD, rule_id=BOT_RULE_ID, synced_count=1)
    cog = _cog(bot)
    report = await cog.automod_sync(guild)
    assert report.ok is True and report.action == "deleted"
    own.delete.assert_awaited_once()
    manual.delete.assert_not_awaited()
    manual.edit.assert_not_awaited()
    saved = await ngword_automod.get_settings(db, GUILD)
    assert saved.rule_id is None and saved.synced_count == 0
    assert saved.skipped_count == 1 and saved.skipped_detail[0]["reason"] == ngword_automod.SKIP_REGEX


async def test_automod_sync_http_error_is_fail_safe_and_keeps_ngword_intact(bot, db, _bot_user):
    await _prepare_filter(db)
    guild = _guild()
    response = MagicMock()
    response.status = 500
    guild.create_automod_rule = AsyncMock(side_effect=discord.HTTPException(response, "boom"))
    cog = _cog(bot)
    report = await cog.automod_sync(guild)
    assert report.ok is False and "HTTP 500" in (report.error or "")
    saved = await ngword_automod.get_settings(db, GUILD)
    assert saved.rule_id is None and saved.last_error is not None and "HTTP 500" in saved.last_error
    # NGワード本体・設定は壊れていない。
    assert (await ngword.get_settings(db, GUILD)).enabled is True
    assert [entry.pattern for entry in await ngword.list_entries(db, GUILD)] == ["ばか", "discord"]

    # 403 も権限不足の理由にして安全に失敗する。
    guild2 = _guild()
    guild2.fetch_automod_rules = AsyncMock(side_effect=discord.Forbidden(response, "missing perms"))
    report = await cog.automod_sync(guild2)
    assert report.ok is False and "サーバー管理" in (report.error or "")


async def test_automod_remove_deletes_only_managed_rule(bot, db, _bot_user):
    own = _discord_rule(BOT_RULE_ID, keywords=("ばか",))
    manual = _discord_rule(MANUAL_RULE_ID, name="手動", creator_id=500, keywords=("ng",))
    guild = _guild()
    guild.fetch_automod_rules = AsyncMock(return_value=[own, manual])
    await ngword_automod.record_sync_success(db, GUILD, rule_id=BOT_RULE_ID, synced_count=1)
    cog = _cog(bot)
    report = await cog.automod_remove(guild, actor_id=USER, actor_name="管理者")
    assert report.ok is True and report.action == "deleted"
    own.delete.assert_awaited_once()
    manual.delete.assert_not_awaited()
    saved = await ngword_automod.get_settings(db, GUILD)
    assert saved.rule_id is None and saved.last_error is None
    # 2 回目は Discord 側から管理ルールが消えている想定 → 対象なし（手動ルールは残る）。
    guild.fetch_automod_rules = AsyncMock(return_value=[manual])
    report2 = await cog.automod_remove(guild)
    assert report2.ok is True and report2.action == "unchanged"
    manual.delete.assert_not_awaited()

    # 保存 ID が残っているのに Discord 上に無い → 保存状態（ルール ID・件数）を片付ける。
    await ngword_automod.record_sync_success(db, GUILD, rule_id=999999, synced_count=4)
    before = await ngword_automod.get_settings(db, GUILD)
    report3 = await cog.automod_remove(guild)
    assert report3.ok is True and report3.action == "unchanged"
    assert any("片付け" in note for note in report3.notes)
    cleared = await ngword_automod.get_settings(db, GUILD)
    assert cleared.rule_id is None and cleared.synced_count == 0
    assert cleared.last_synced_at == before.last_synced_at  # 前回の成功時刻は残す
    manual.delete.assert_not_awaited()


async def test_autosync_after_change_only_runs_when_enabled(bot, db, _bot_user):
    await _prepare_filter(db)
    guild = _guild()
    cog = _cog(bot)
    # 既定 OFF: 何もしない。
    assert await cog.automod_autosync_after_change(guild) is None
    guild.fetch_automod_rules.assert_not_awaited()

    await ngword_automod.update_settings(db, GUILD, enabled=True)
    line = await cog.automod_autosync_after_change(guild)
    assert line is not None and "2 語" in line
    guild.create_automod_rule.assert_awaited_once()

    # 失敗したときは理由を返し、例外にしない。
    guild2 = _guild(manage_guild=False)
    line = await cog.automod_autosync_after_change(guild2)
    assert line is not None and "失敗" in line


# --------------------------------------------------------------------------- #
# `/filter automod` コマンド
# --------------------------------------------------------------------------- #
class _Ctx:
    def __init__(self, guild, *, author=None) -> None:
        self.guild = guild
        self.author = author if author is not None else _command_member()
        self.channel = SimpleNamespace(id=CHANNEL_A, mention=f"<#{CHANNEL_A}>")
        self.interaction = None
        self.invoked_subcommand = None
        self.replied: list[discord.Embed] = []
        self.defer_count = 0

    async def reply(self, content=None, *, embed=None, **kwargs) -> None:
        self.replied.append(embed)

    async def send(self, content=None, *, embed=None, **kwargs) -> None:
        self.replied.append(embed)

    async def defer(self, **kwargs) -> None:
        self.defer_count += 1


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


@pytest.fixture
def _patch_cog_guild_fetch(bot):
    """コマンドのテストでは Cog が `bot.get_guild` 経由ではなく `ctx.guild` を使うため、何もしない。"""
    yield


def test_filter_automod_commands_are_exposed(bot):
    group = bot.get_command("filter")
    assert group is not None
    automod_group = group.get_command("automod")
    assert automod_group is not None
    assert sorted(sub.name for sub in automod_group.commands) == ["remove", "status", "sync", "toggle"]


async def test_filter_automod_status_and_toggle_commands(bot, db, _bot_user, monkeypatch):
    await _prepare_filter(db)
    fake_guild = _guild()

    # コマンドは `ctx.guild`（SimpleNamespace）ではなく Discord の Guild を使うので、Cog の同期を差し替える。
    cog = _cog(bot)
    calls: list[dict] = []

    async def fake_sync(guild_arg, *, actor_id=None, actor_name=None):
        calls.append({"guild": guild_arg, "actor_id": actor_id})
        return await original_sync(guild_arg, actor_id=actor_id, actor_name=actor_name)

    original_sync = cog.automod_sync
    monkeypatch.setattr(cog, "automod_sync", fake_sync)
    # `ctx.guild` を本物の Guild モックにすると `_command_guild` の id が失われるため、
    # 同期呼び出しだけを本物の Guild モックへ向ける薄いラッパーにする。
    real_ctx_guild = MagicMock()
    real_ctx_guild.id = GUILD
    real_ctx_guild.name = "永山テストサーバー"
    real_ctx_guild.me = fake_guild.me
    real_ctx_guild.get_channel = fake_guild.get_channel
    real_ctx_guild.fetch_automod_rules = fake_guild.fetch_automod_rules
    real_ctx_guild.create_automod_rule = fake_guild.create_automod_rule
    ctx = _Ctx(real_ctx_guild)

    await cog.filter_automod_status.callback(cog, ctx)
    text = _embed_text(ctx.replied[-1])
    assert "Discord AutoMod 同期" in text
    assert "OFF（既定）" in text
    assert "未作成" in text

    # toggle on → 応答を先に defer してから、設定が保存され直ちに 1 回同期される。
    await cog.filter_automod_toggle.callback(cog, ctx, "on")
    assert ctx.defer_count >= 1
    assert calls and calls[-1]["actor_id"] == ctx.author.id
    assert (await ngword_automod.get_settings(db, GUILD)).enabled is True
    assert "ON にしました" in _embed_text(ctx.replied[-1])
    fake_guild.create_automod_rule.assert_awaited_once()

    await cog.filter_automod_toggle.callback(cog, ctx, "on")
    assert "変更ありません" in _embed_text(ctx.replied[-1])

    await cog.filter_automod_toggle.callback(cog, ctx, "maybe")
    assert "設定を確認してください" in _embed_text(ctx.replied[-1])

    # sync コマンドは今すぐ同期して結果を返す。
    await cog.filter_automod_sync.callback(cog, ctx)
    assert "同期" in _embed_text(ctx.replied[-1])

    # status に同期済みの件数とルール ID が出る。
    await cog.filter_automod_status.callback(cog, ctx)
    text = _embed_text(ctx.replied[-1])
    assert "ON" in text and str(BOT_RULE_ID) in text and "2 語" in text

    # toggle off は設定だけ変えて、管理ルールは残す。
    await cog.filter_automod_toggle.callback(cog, ctx, "off")
    assert (await ngword_automod.get_settings(db, GUILD)).enabled is False
    assert (await ngword_automod.get_settings(db, GUILD)).rule_id == BOT_RULE_ID
    assert "OFF にしました" in _embed_text(ctx.replied[-1])

    # remove は管理ルールだけを削除する。
    own_rule = _discord_rule(BOT_RULE_ID, keywords=("*ばか*",))
    real_ctx_guild.fetch_automod_rules = AsyncMock(return_value=[own_rule])
    await cog.filter_automod_remove.callback(cog, ctx)
    assert "削除しました" in _embed_text(ctx.replied[-1])
    own_rule.delete.assert_awaited_once()
    assert (await ngword_automod.get_settings(db, GUILD)).rule_id is None


async def test_filter_status_shows_automod_state(bot, db):
    await _prepare_filter(db)
    cog = _cog(bot)
    ctx = _Ctx(_command_guild())
    await cog.filter_status.callback(cog, ctx)
    assert "Discord AutoMod 同期" in _embed_text(ctx.replied[-1])
    assert "未同期" in _embed_text(ctx.replied[-1])


async def test_ngword_add_remove_and_exclude_trigger_autosync_when_enabled(bot, db, _bot_user, monkeypatch):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    await ngword.update_settings(db, GUILD, enabled=True)
    await ngword_automod.update_settings(db, GUILD, enabled=True)
    cog = _cog(bot)
    fake_guild = _guild()
    ctx_guild = SimpleNamespace(
        id=GUILD, name="永山テストサーバー", get_channel=fake_guild.get_channel, me=fake_guild.me
    )
    # コマンドが扱う `ctx.guild` でも同期できるよう、Cog の同期に使う Guild を差し替える。
    original_sync = cog.automod_sync
    synced: list[object] = []

    async def sync_with_fake_guild(guild_arg, *, actor_id=None, actor_name=None):
        synced.append(guild_arg)
        return await original_sync(fake_guild, actor_id=actor_id, actor_name=actor_name)

    monkeypatch.setattr(cog, "automod_sync", sync_with_fake_guild)
    ctx = _Ctx(ctx_guild)

    await cog.filter_add.callback(cog, ctx, word="ばか", regex=False)
    assert len(synced) == 1
    assert "Discord AutoMod 自動同期" in _embed_text(ctx.replied[-1])
    fake_guild.create_automod_rule.assert_awaited_once()

    # 正規表現の追加では自動同期しない（キーワードが変わらないため）。
    await cog.filter_add.callback(cog, ctx, word=r"discord\\.gg/\\w+", regex=True)
    assert len(synced) == 1

    # 除外の変更でも自動同期する。
    role = SimpleNamespace(id=ROLE_A, mention=f"<@&{ROLE_A}>")
    await cog.filter_exclude.callback(cog, ctx, role, None, "on")
    assert len(synced) == 2

    # 単語の削除でも自動同期する。
    await cog.filter_remove.callback(cog, ctx, word="ばか")
    assert len(synced) == 3

    # フィルタの ON/OFF でも自動同期する（Discord ルールの有効/無効を合わせる）。
    await ngword.add_words(db, GUILD, "あほ")
    await cog.filter_toggle.callback(cog, ctx, "off")
    assert len(synced) == 4
    assert fake_guild.create_automod_rule.await_args.kwargs["enabled"] is False


# --------------------------------------------------------------------------- #
# main.web_action（Web からの同期・削除）
# --------------------------------------------------------------------------- #
async def test_web_action_ngword_automod_sync_and_remove(bot, db, _bot_user):
    await _prepare_filter(db)
    cog = _cog(bot)
    fake_guild = _guild()
    web_bot = SimpleNamespace(
        db=db,
        get_cog=lambda name: cog if name == "AntiRaid" else None,
        is_ready=lambda: True,
        get_guild=lambda guild_id: fake_guild if guild_id == GUILD else None,
    )
    result = await main.web_action(
        web_bot, "ngword.automod_sync", {"guild_id": GUILD, "actor_id": 7, "actor_name": "tester"}
    )
    assert result["ok"] is True
    assert result["action"] == "created"
    assert result["rule_id"] == BOT_RULE_ID
    assert result["synced_count"] == 2
    assert result["skipped_count"] == 0

    # Bot 未起動は理由を返す（例外にしない）。
    not_ready = SimpleNamespace(is_ready=lambda: False, get_guild=web_bot.get_guild, get_cog=web_bot.get_cog)
    result = await main.web_action(not_ready, "ngword.automod_sync", {"guild_id": GUILD})
    assert result["ok"] is False and "接続" in result["reason"]

    # 参加していないサーバーは理由を返す。
    result = await main.web_action(web_bot, "ngword.automod_remove", {"guild_id": 1})
    assert result["ok"] is False and "参加していません" in result["reason"]

    # 管理ルールの削除は削除対象のルールがあるときだけ行う。
    own = _discord_rule(BOT_RULE_ID, keywords=("*ばか*",))
    fake_guild.fetch_automod_rules = AsyncMock(return_value=[own])
    result = await main.web_action(web_bot, "ngword.automod_remove", {"guild_id": GUILD, "actor_id": 7})
    assert result["ok"] is True and result["action"] == "deleted"
    own.delete.assert_awaited_once()
