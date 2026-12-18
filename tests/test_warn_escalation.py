"""警告の累積オート処置（`services/warn_escalation.py`・`cogs/admin/`）のテスト。

- ルールの追加・変更・削除・しきい値の一意性・入力の検証
- 対象期間内の警告回数の数え方と、発動する 1 ルールの選び方（未発動・高いしきい値）
- 同じルールを同じ人に二度発動しない（同時の警告でも 1 回だけ。失敗した段階だけやり直す）
- `/warn` からの自動処置（タイムアウト・キック・BAN）と、安全保護（所有者・Bot・階層・管理者/Mod・除外）
- ドライランでは処置せず、警告の記録そのものは壊さない
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from services import guild_settings, moderation, warn_escalation
from services.database import Database

GUILD = 4242
USER = 777
BOT_ID = 500
OWNER_ID = 1


# --------------------------------------------------------------------------- #
# 入力の解釈
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("text", "seconds"),
    [("30秒", 30), ("10分", 600), ("1時間", 3600), ("1時間30分", 5400), ("90", 5400), ("10m", 600), ("2h", 7200)],
)
def test_parse_duration_text(text: str, seconds: int) -> None:
    assert warn_escalation.parse_duration_text(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "10分10分", "1時間x"])
def test_parse_duration_text_rejects_garbage(text: str) -> None:
    with pytest.raises(warn_escalation.WarnRuleError):
        warn_escalation.parse_duration_text(text)


def test_huge_digits_are_rejected_with_a_japanese_error() -> None:
    """4301 桁の入力でも英語の `int()` 例外を出さない（整数変換の上限を固定した子プロセスで確認）。

    親プロセスの `PYTHONINTMAXSTRDIGITS=0`（上限なし）に左右されないよう、上限を明示した
    子プロセスで確かめる（テストの結果が実行環境の設定で変わらない）。
    """
    script = (
        "from services import warn_escalation\n"
        "cases = ((warn_escalation.parse_duration_text, 'タイムアウトの長さ'), "
        "(warn_escalation.parse_window_text, '対象期間'))\n"
        "for parse, field in cases:\n"
        "    try:\n"
        "        parse('9' * 4301)\n"
        "    except warn_escalation.WarnRuleError as error:\n"
        "        assert field in str(error), (parse.__name__, str(error))\n"
        "        assert 'int' not in str(error), (parse.__name__, str(error))\n"
        "        continue\n"
        "    raise SystemExit(f'WarnRuleError ではありません: {parse.__name__}')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "PYTHONINTMAXSTRDIGITS": "4300"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("text", "days"), [("全期間", 0), ("all", 0), ("", 0), ("7", 7), ("7日", 7), ("7d", 7), ("30日間", 30)]
)
def test_parse_window_text(text: str, days: int) -> None:
    assert warn_escalation.parse_window_text(text) == days


def test_parse_window_text_rejects_garbage() -> None:
    with pytest.raises(warn_escalation.WarnRuleError):
        warn_escalation.parse_window_text("先月")


def test_threshold_and_window_reject_booleans_and_non_numbers() -> None:
    """`True` は `int` の派生なので、素通しすると「警告 1 回」として保存されてしまう。

    数字として読めない値も（`None` を含め）英語の `int()` 例外ではなく日本語の案内で断る。
    """
    for value in (True, False):
        with pytest.raises(warn_escalation.WarnRuleError, match="しきい値は数字で指定してください"):
            warn_escalation.validate_threshold(value)
    for value in (None, "3.5", "三回"):
        with pytest.raises(warn_escalation.WarnRuleError, match="しきい値は数字で指定してください"):
            warn_escalation.validate_threshold(value)
    with pytest.raises(warn_escalation.WarnRuleError, match="対象期間は数字で指定してください"):
        warn_escalation.validate_window_days(True)
    with pytest.raises(warn_escalation.WarnRuleError, match="対象期間は数字で指定してください"):
        warn_escalation.validate_window_days("7日")
    # 前後の空白は許す（チャットで「3 」のように送られても取り違えない）。
    assert warn_escalation.validate_threshold(" 3 ") == 3
    assert warn_escalation.validate_window_days(" 7 ") == 7


def test_validate_duration_falls_back_to_zero_for_non_timeout_actions() -> None:
    """タイムアウト以外の処置は長さを持たない（数字でない値が残っていても 0 として扱う）。"""
    assert warn_escalation.validate_duration("abc", "kick", given=True) == 0
    assert warn_escalation.validate_duration("", "ban") == 0
    assert warn_escalation.validate_duration(None, "ban") == 0
    # Discord の上限（28 日）を超えるタイムアウトは日数で案内して断る。
    with pytest.raises(warn_escalation.WarnRuleError, match="28 日以内"):
        warn_escalation.validate_duration(warn_escalation.MAX_TIMEOUT_SECONDS + 1, "timeout")


def test_parse_duration_rejects_an_unknown_unit() -> None:
    with pytest.raises(warn_escalation.WarnRuleError, match="単位は 秒・分・時間"):
        warn_escalation.parse_duration(10, "weeks")
    # 既定は分、前後の空白・大文字も受ける。
    assert warn_escalation.parse_duration("10", None) == 600
    assert warn_escalation.parse_duration(2, " HOURS ") == 7200
    assert warn_escalation.parse_duration(30, "seconds") == 30


def test_format_duration_is_human_readable() -> None:
    assert warn_escalation.format_duration(0) == ""
    assert warn_escalation.format_duration(30) == "30 秒"
    assert warn_escalation.format_duration(90) == "1 分 30 秒"
    assert warn_escalation.format_duration(5400) == "1 時間 30 分"
    assert warn_escalation.format_duration(90000) == "1 日 1 時間"


# --------------------------------------------------------------------------- #
# ルールの保存
# --------------------------------------------------------------------------- #
async def test_create_rule_defaults_to_disabled(db: Database) -> None:
    rule = await warn_escalation.create_rule(
        db,
        guild_id=GUILD,
        threshold=3,
        window_days=7,
        action="timeout",
        duration_seconds=600,
    )
    assert rule.enabled is False
    assert rule.threshold == 3 and rule.window_days == 7
    assert rule.action == "timeout" and rule.duration_seconds == 600
    assert rule.revision == 1 and rule.fire_count == 0
    assert rule.label == "警告 3 回（直近 7 日）→ タイムアウト（10 分）"


async def test_create_rule_validates_its_input(db: Database) -> None:
    with pytest.raises(warn_escalation.WarnRuleError, match="しきい値"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=0, action="kick")
    with pytest.raises(warn_escalation.WarnRuleError, match="処置"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="mute")
    with pytest.raises(warn_escalation.WarnRuleError, match="タイムアウトの長さ"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="timeout")
    with pytest.raises(warn_escalation.WarnRuleError, match="タイムアウトは"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="timeout", duration_seconds=10)
    with pytest.raises(warn_escalation.WarnRuleError, match="対象期間"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick", window_days=999)
    # キックにタイムアウトの長さを明示するのは取り違えなので断る。
    with pytest.raises(warn_escalation.WarnRuleError, match="タイムアウト以外"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick", duration_seconds=600)
    kick = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    assert kick.duration_seconds == 0


async def test_rules_are_unique_per_threshold_and_limited(db: Database) -> None:
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    with pytest.raises(warn_escalation.WarnRuleError, match="すでにあります"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="ban")
    # 別のギルドなら同じしきい値を作れる。
    await warn_escalation.create_rule(db, guild_id=GUILD + 1, threshold=3, action="kick")
    for threshold in range(4, 3 + warn_escalation.MAX_RULES_PER_GUILD):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=threshold, action="kick")
    with pytest.raises(warn_escalation.WarnRuleError, match="までです"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=50, action="kick")


async def test_concurrent_create_rule_keeps_one_rule_per_threshold(db: Database) -> None:
    """同じしきい値を同時に作ろうとしても、残るのは 1 件だけで、もう一方は日本語のエラーになる。

    事前の重複確認と INSERT は同じ書き込みトランザクションの中で行うため、同時の作成でも
    一意索引に触れずに 1 件へ収束する（500 で落ちない）。
    """

    async def create(action: str) -> object:
        return await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action=action)

    results = await asyncio.gather(create("kick"), create("ban"), return_exceptions=True)
    created = [item for item in results if isinstance(item, warn_escalation.WarnRule)]
    rejected = [item for item in results if isinstance(item, Exception)]
    assert len(created) == 1, "同時でも同じしきい値のルールは 1 件だけ"
    assert len(rejected) == 1
    assert isinstance(rejected[0], warn_escalation.WarnRuleError)
    assert "すでにあります" in str(rejected[0])
    assert [rule.threshold for rule in await warn_escalation.list_rules(db, GUILD)] == [3]


async def test_create_rule_reports_a_unique_index_conflict_in_japanese(db: Database) -> None:
    """一意索引で止められた INSERT も、500 や生の `IntegrityError` ではなく `WarnRuleError` にする。

    事前の重複確認をすり抜けた競合（別プロセスが同時に作った等）に備えた防御。ここでは
    索引を (guild_id, action) まで縛った配備を再現し、しきい値が違っても索引に触れる状況を作る。
    """
    await db.write("CREATE UNIQUE INDEX warn_rules_guild_action ON warn_rules (guild_id, action)")
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    with pytest.raises(warn_escalation.WarnRuleError, match="すでにあります"):
        await warn_escalation.create_rule(db, guild_id=GUILD, threshold=5, action="kick")
    # 失敗した INSERT は残さない（ロールバックされる）。
    assert [rule.threshold for rule in await warn_escalation.list_rules(db, GUILD)] == [3]


async def test_update_rule_reports_a_missing_rule(db: Database) -> None:
    """削除済み・別ギルドのルールを更新しようとしたら、黙って作らずエラーで返す。"""
    with pytest.raises(warn_escalation.WarnRuleError, match="見つかりません"):
        await warn_escalation.update_rule(db, GUILD, 999_999, threshold=3)
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    with pytest.raises(warn_escalation.WarnRuleError, match="見つかりません"):
        await warn_escalation.update_rule(db, GUILD + 1, rule.id, threshold=4)
    stored = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert stored is not None and stored.threshold == 3 and stored.revision == 1


async def test_update_changes_only_the_given_fields_and_bumps_the_revision(db: Database) -> None:
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="timeout", duration_seconds=600)
    updated, changes = await warn_escalation.update_rule(db, GUILD, rule.id, threshold=5, action="kick", enabled=True)
    assert updated.threshold == 5 and updated.action == "kick" and updated.duration_seconds == 0
    assert updated.enabled is True and updated.revision == 2
    assert set(changes) == {"threshold", "action", "duration_seconds", "enabled"}
    assert "しきい値: 3 回 → 5 回" in warn_escalation.describe_changes(updated, changes)
    # 何も変わらない保存では世代を進めない。
    same, changes = await warn_escalation.update_rule(db, GUILD, rule.id, threshold=5)
    assert changes == {} and same.revision == 2


async def test_describe_changes_reads_numeric_values_of_any_shape() -> None:
    """変更点の表示は、整数・小数・数字の文字列が混ざっても壊れない（型チェックの副産物）。"""
    rule = warn_escalation.WarnRule(
        id=1,
        guild_id=GUILD,
        threshold=3,
        window_days=7,
        action="timeout",
        duration_seconds=600,
        reason="",
        enabled=True,
        revision=1,
        fire_count=0,
        last_fired_at=None,
        created_at="",
        updated_at="",
    )
    changes: dict[str, dict[str, object]] = {
        "duration_seconds": {"old": 3600.0, "new": "600"},
        "window_days": {"old": 0, "new": 7.0},
        "threshold": {"old": "3", "new": 5},
    }
    lines = warn_escalation.describe_changes(rule, changes)
    assert "タイムアウトの長さ: 1 時間 → 10 分" in lines
    assert "対象期間: 全期間 → 直近 7.0 日" in lines
    assert "しきい値: 3 回 → 5 回" in lines
    # 読めない値は 0 として扱う（`なし`・`全期間`）。
    broken = warn_escalation.describe_changes(rule, {"duration_seconds": {"old": "abc", "new": None}})
    assert "タイムアウトの長さ: なし → なし" in broken
    # 無限大（`inf` / `1e400`）でも例外にしない。
    endless = warn_escalation.describe_changes(rule, {"duration_seconds": {"old": "inf", "new": "1e400"}})
    assert "タイムアウトの長さ: なし → なし" in endless


async def test_update_refuses_a_stale_revision_and_duplicate_threshold(db: Database) -> None:
    first = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    second = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=5, action="ban")
    await warn_escalation.update_rule(db, GUILD, first.id, reason="方針変更")
    with pytest.raises(warn_escalation.WarnRuleError, match="変更されました"):
        await warn_escalation.update_rule(db, GUILD, first.id, threshold=4, expected_revision=first.revision)
    with pytest.raises(warn_escalation.WarnRuleError, match="すでにあります"):
        await warn_escalation.update_rule(db, GUILD, second.id, threshold=3)
    stored = await warn_escalation.get_rule(db, GUILD, first.id)
    assert stored is not None and stored.threshold == 3 and stored.reason == "方針変更"


async def test_delete_rule_keeps_the_guild_boundary(db: Database) -> None:
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    assert await warn_escalation.delete_rule(db, GUILD + 1, rule.id) is False
    assert await warn_escalation.delete_rule(db, GUILD, rule.id) is True
    assert await warn_escalation.get_rule(db, GUILD, rule.id) is None


async def test_delete_rule_only_deletes_a_matching_revision(db: Database) -> None:
    """読んだ世代のままのときだけ消す（別の管理者の変更を古い削除で消さない）。"""
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    await warn_escalation.update_rule(db, GUILD, rule.id, reason="別の管理者の変更")
    assert await warn_escalation.delete_rule(db, GUILD, rule.id, expected_revision=1) is False
    stored = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert stored is not None and stored.revision == 2 and stored.reason == "別の管理者の変更"
    assert await warn_escalation.delete_rule(db, GUILD, rule.id, expected_revision=2) is True
    assert await warn_escalation.get_rule(db, GUILD, rule.id) is None


# --------------------------------------------------------------------------- #
# 警告回数の集計と発動ルールの選択
# --------------------------------------------------------------------------- #
async def _warn(db: Database, *, user_id: int = USER, minutes_ago: int = 0) -> None:
    await moderation.record(
        db,
        guild_id=GUILD,
        user_id=user_id,
        moderator_id=1,
        action=moderation.ACTION_WARN,
        reason="テスト",
    )
    if minutes_ago:
        stamp = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
        # いま足した 1 行だけを過去にずらす（同じユーザーの他の記録は動かさない）。
        await db.write(
            "UPDATE punishments SET created_at = ? WHERE id = ("
            "SELECT MAX(id) FROM punishments WHERE guild_id = ? AND user_id = ? AND action = ?)",
            (stamp, GUILD, user_id, moderation.ACTION_WARN),
        )


async def test_count_warnings_respects_the_window(db: Database) -> None:
    await moderation.record(db, guild_id=GUILD, user_id=USER, moderator_id=1, action="warn", reason="古い")
    await db.write(
        "UPDATE punishments SET created_at = ? WHERE guild_id = ? AND user_id = ?",
        ((datetime.now(UTC) - timedelta(days=40)).isoformat(), GUILD, USER),
    )
    await _warn(db)
    assert await warn_escalation.count_warnings(db, GUILD, USER) == 2
    assert await warn_escalation.count_warnings(db, GUILD, USER, window_days=30) == 1
    # ほかのユーザー・ほかの処置は数えない。
    await moderation.record(db, guild_id=GUILD, user_id=USER + 1, moderator_id=1, action="warn", reason="x")
    await moderation.record(db, guild_id=GUILD, user_id=USER, moderator_id=1, action="kick", reason="x")
    assert await warn_escalation.count_warnings(db, GUILD, USER) == 2


async def test_plan_picks_the_highest_satisfied_rule_that_has_not_fired(db: Database) -> None:
    low = await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=3, action="timeout", duration_seconds=600, enabled=True
    )
    high = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=5, action="kick", enabled=True)
    disabled = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="ban", enabled=False)
    assert disabled.enabled is False
    for _ in range(2):
        await _warn(db)
    assert await warn_escalation.plan(db, GUILD, USER) is None, "しきい値に届いていない"
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None and picked.rule.id == low.id and picked.warn_count == 3
    # 3 回の段階を発動済みにすると、5 回に達するまでは何も選ばれない（OFF の BAN も選ばない）。
    firing_id = await warn_escalation.claim(db, picked, user_id=USER)
    assert firing_id is not None
    assert await warn_escalation.finish(db, firing_id, status="applied", rule_id=low.id) is True
    assert await warn_escalation.plan(db, GUILD, USER) is None
    await _warn(db)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None and picked.rule.id == high.id and picked.warn_count == 5
    await _warn(db)
    await _warn(db)
    stored = await warn_escalation.get_rule(db, GUILD, low.id)
    assert stored is not None and stored.fire_count == 1 and stored.last_fired_at is not None


async def test_plan_without_enabled_rules_returns_nothing(db: Database) -> None:
    """ルールが 0 件・すべて OFF のときは何も選ばない（作成しただけでは発動しない）。"""
    assert await warn_escalation.plan(db, GUILD, USER) is None
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="ban", enabled=False)
    await _warn(db)
    assert await warn_escalation.plan(db, GUILD, USER) is None, "OFF のルールはしきい値に達しても選ばない"
    # 同じしきい値のルールを ON にすると選ばれる（OFF だったことだけが理由で外れていない）。
    rule = (await warn_escalation.list_rules(db, GUILD))[0]
    await warn_escalation.update_rule(db, GUILD, rule.id, enabled=True)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None and picked.rule.id == rule.id and picked.warn_count == 1


async def test_plan_honours_the_window_per_rule(db: Database) -> None:
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=2, action="kick", window_days=7, enabled=True)
    await _warn(db, minutes_ago=60 * 24 * 30)
    await _warn(db, minutes_ago=60 * 24 * 30)
    assert await warn_escalation.plan(db, GUILD, USER) is None, "期間外の警告は数えない"
    await _warn(db)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None and picked.warn_count == 2


# --------------------------------------------------------------------------- #
# 二重発動の防止
# --------------------------------------------------------------------------- #
async def test_the_same_rule_fires_only_once_per_user(db: Database) -> None:
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    for _ in range(2):
        await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None
    first = await warn_escalation.claim(db, picked, user_id=USER)
    assert first is not None
    assert await warn_escalation.claim(db, picked, user_id=USER) is None, "同じ段階は二度確保できない"
    assert await warn_escalation.finish(db, first, status="applied", rule_id=rule.id) is True
    assert await warn_escalation.finish(db, first, status="applied", rule_id=rule.id) is False, "結果は一度だけ"
    # 発動済みなので、次の警告では同じルールを選ばない。
    assert await warn_escalation.plan(db, GUILD, USER) is None
    # 別のユーザーには発動できる。
    await _warn(db, user_id=USER + 1)
    other = await warn_escalation.plan(db, GUILD, USER + 1)
    assert other is not None and await warn_escalation.claim(db, other, user_id=USER + 1) is not None


async def test_concurrent_claims_fire_only_once(db: Database) -> None:
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="ban", enabled=True)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None

    async def claim() -> int | None:
        return await warn_escalation.claim(db, picked, user_id=USER)

    results = await asyncio.gather(claim(), claim(), claim())
    assert len([item for item in results if item is not None]) == 1, "同時でも確保できるのは 1 件だけ"


async def test_claim_recounts_the_warnings_in_the_window(db: Database) -> None:
    """`plan()` と確保の間に警告が期間外になっていたら、しきい値に届かないので確保しない。"""
    rule = await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=2, window_days=7, action="kick", enabled=True
    )
    await _warn(db)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None and picked.warn_count == 2
    # 確保の前に 2 件とも対象期間外へ移す（`plan()` の件数は古い）。
    await db.write(
        "UPDATE punishments SET created_at = ? WHERE guild_id = ? AND user_id = ? AND action = ?",
        ((datetime.now(UTC) - timedelta(days=30)).isoformat(), GUILD, USER, moderation.ACTION_WARN),
    )
    assert await warn_escalation.claim(db, picked, user_id=USER, expected_revision=rule.revision) is None
    assert await warn_escalation.firings_for_user(db, GUILD, USER) == []


async def test_claim_records_the_recounted_warning_count(db: Database) -> None:
    """確保の時点で数え直した警告回数を発動記録に残す（`plan()` の古い件数ではない）。"""
    rule = await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=2, window_days=7, action="kick", enabled=True
    )
    await _warn(db)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None and picked.warn_count == 2
    # 確保までの間に、もう 1 件警告が増えた。
    await _warn(db)
    firing_id = await warn_escalation.claim(db, picked, user_id=USER, expected_revision=rule.revision)
    assert firing_id is not None
    firings = await warn_escalation.firings_for_user(db, GUILD, USER)
    assert [firing.warn_count for firing in firings] == [3]


async def test_a_failed_stage_can_be_retried_once(db: Database) -> None:
    rule = await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None
    first = await warn_escalation.claim(db, picked, user_id=USER)
    assert first is not None
    assert await warn_escalation.finish(db, first, status="failed", reason="Bot の権限不足") is True
    # 失敗した段階は、次の警告でもう一度選ばれる（成功したらそれきり）。
    again = await warn_escalation.plan(db, GUILD, USER)
    assert again is not None and again.rule.id == rule.id
    second = await warn_escalation.claim(db, again, user_id=USER)
    assert second is not None and second != first
    assert await warn_escalation.finish(db, second, status="applied", rule_id=rule.id) is True
    assert await warn_escalation.plan(db, GUILD, USER) is None


async def test_finish_counts_the_rule_of_the_firing_even_without_a_rule_id(db: Database) -> None:
    """`rule_id` を省略しても、確保した発動行のルールの `fire_count` / `last_fired_at` を進める。"""
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None
    firing_id = await warn_escalation.claim(db, picked, user_id=USER, expected_revision=rule.revision)
    assert firing_id is not None
    assert await warn_escalation.finish(db, firing_id, status="applied", reason="実行しました") is True

    latest = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert latest is not None
    assert latest.fire_count == 1, "発動行のルールに加算する"
    assert latest.last_fired_at is not None
    firings = await warn_escalation.firings_for_user(db, GUILD, USER)
    assert [firing.status for firing in firings] == ["applied"]


async def test_finish_refuses_a_rule_id_that_does_not_match_the_firing(db: Database) -> None:
    """別のルールの `rule_id` を渡したら拒否し、どちらの集計も発動の状態も変えない。"""
    first = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    second = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=2, action="ban", enabled=True)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None and picked.rule.id == first.id
    firing_id = await warn_escalation.claim(db, picked, user_id=USER, expected_revision=first.revision)
    assert firing_id is not None

    with pytest.raises(warn_escalation.WarnRuleError):
        await warn_escalation.finish(db, firing_id, status="applied", reason="実行しました", rule_id=second.id)

    unchanged_first = await warn_escalation.get_rule(db, GUILD, first.id)
    unchanged_second = await warn_escalation.get_rule(db, GUILD, second.id)
    assert unchanged_first is not None and unchanged_second is not None
    assert (unchanged_first.fire_count, unchanged_second.fire_count) == (0, 0), "どちらの集計も変えない"
    assert unchanged_first.last_fired_at is None
    firings = await warn_escalation.firings_for_user(db, GUILD, USER)
    assert [firing.status for firing in firings] == ["claimed"], "発動の状態も変えない"

    # 正しいルールを渡せば、そのまま結果を記録できる。
    assert await warn_escalation.finish(db, firing_id, status="applied", rule_id=first.id) is True
    assert (await warn_escalation.get_rule(db, GUILD, first.id)).fire_count == 1


async def test_abandon_removes_only_a_claimed_firing(db: Database) -> None:
    """中止した確保は消して、次の警告で同じ段階をやり直せる（結果の入った行は消さない）。"""
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None
    firing_id = await warn_escalation.claim(db, picked, user_id=USER)
    assert firing_id is not None
    assert await warn_escalation.abandon(db, firing_id) is True
    assert await warn_escalation.firings_for_user(db, GUILD, USER) == []
    # 記録が残らないので、次の警告で同じ段階を確保できる（試行枠も消費しない）。
    again = await warn_escalation.plan(db, GUILD, USER)
    assert again is not None
    settled = await warn_escalation.claim(db, again, user_id=USER)
    assert settled is not None
    assert await warn_escalation.finish(db, settled, status="applied") is True
    assert await warn_escalation.abandon(db, settled) is False, "結果の入った行は消さない"


async def test_skipped_stage_is_not_retried(db: Database) -> None:
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None
    firing_id = await warn_escalation.claim(db, picked, user_id=USER)
    assert firing_id is not None
    assert await warn_escalation.finish(db, firing_id, status="skipped", reason="サーバー所有者") is True
    assert await warn_escalation.plan(db, GUILD, USER) is None, "見送った段階はやり直さない"
    firings = await warn_escalation.firings_for_user(db, GUILD, USER)
    assert [item.status for item in firings] == ["skipped"]
    assert firings[0].reason == "サーバー所有者"


# --------------------------------------------------------------------------- #
# 監査ログ・Cog（`/warn` からの自動処置）
# --------------------------------------------------------------------------- #
class _Positioned:
    """`discord.Role` の位置比較（`top_role >= me.top_role`）を再現する。"""

    def __init__(self, position: int) -> None:
        self.position = position

    def __ge__(self, other: object) -> bool:
        return self.position >= getattr(other, "position", 0)

    def __lt__(self, other: object) -> bool:
        return self.position < getattr(other, "position", 0)


def _guild(*, me_permissions: discord.Permissions | None = None, owner_id: int = OWNER_ID) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "テストサーバー"
    guild.owner_id = owner_id
    me = MagicMock(spec=discord.Member)
    me.id = BOT_ID
    me.top_role = _Positioned(50)
    me.guild_permissions = (
        me_permissions
        if me_permissions is not None
        else discord.Permissions(moderate_members=True, kick_members=True, ban_members=True)
    )
    guild.me = me
    guild.get_channel = MagicMock(return_value=None)
    guild.ban = AsyncMock()
    return guild


def _member(
    *,
    member_id: int = USER,
    position: int = 5,
    permissions: discord.Permissions | None = None,
    role_ids: tuple[int, ...] = (),
    bot: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = bot
    member.name = f"user{member_id}"
    member.mention = f"<@{member_id}>"
    member.top_role = _Positioned(position)
    member.guild_permissions = permissions or discord.Permissions.none()
    member.roles = [SimpleNamespace(id=role_id) for role_id in role_ids]
    member.timeout = AsyncMock()
    member.kick = AsyncMock()
    member.send = AsyncMock()
    return member


def _attach(guild: MagicMock, *members: MagicMock) -> MagicMock:
    """`_fresh_escalation_target` 用に、ギルドのメンバー取得を差し替える。"""
    mapping = {member.id: member for member in members}
    guild.get_member = MagicMock(side_effect=lambda user_id: mapping.get(user_id))
    guild.fetch_member = AsyncMock(side_effect=lambda user_id: mapping[user_id])
    return guild


def _ctx(bot, guild: MagicMock, actor: MagicMock) -> SimpleNamespace:
    return SimpleNamespace(
        bot=bot,
        guild=guild,
        author=actor,
        interaction=None,
        defer=AsyncMock(),
        send=AsyncMock(),
        reply=AsyncMock(),
    )


async def _loaded_admin_module():
    return sys.modules["cogs.admin"]


async def test_escalation_helpers_refuse_unusable_targets() -> None:
    """階層・Bot 自身などは、処置の前に理由を返す（fail-closed）。"""
    from cogs.admin import escalation_bot_permission_problem, escalation_target_problem

    guild = _guild()
    settings = guild_settings.GuildSettings(guild_id=GUILD)
    assert escalation_target_problem(guild, _member(member_id=OWNER_ID), settings) is not None
    assert escalation_target_problem(guild, _member(member_id=BOT_ID, position=50), settings) is not None
    assert escalation_target_problem(guild, _member(position=80), settings) is not None, "Bot より上位"
    assert escalation_target_problem(guild, _member(position=50), settings) is not None, "Bot と同位"
    assert escalation_target_problem(guild, _member(permissions=discord.Permissions(manage_guild=True)), settings)
    assert escalation_target_problem(guild, _member(bot=True), settings) is not None
    assert escalation_target_problem(guild, _member(), settings) is None

    assert escalation_bot_permission_problem(guild, "kick") is None
    weak = _guild(me_permissions=discord.Permissions.none())
    assert escalation_bot_permission_problem(weak, "kick") is not None
    assert escalation_bot_permission_problem(weak, "timeout") is not None


async def test_warn_escalates_when_the_threshold_is_reached(bot, db: Database) -> None:
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    ctx = _ctx(bot, guild, actor)
    await warn_escalation.create_rule(
        db,
        guild_id=GUILD,
        threshold=3,
        action="timeout",
        duration_seconds=600,
        reason="荒らし行為の繰り返し",
        enabled=True,
    )

    for _ in range(2):
        await cog.warn.callback(cog, ctx, member, "荒らし")
    member.timeout.assert_not_awaited()

    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.timeout.assert_awaited_once()
    args, kwargs = member.timeout.await_args
    assert args[0] == timedelta(seconds=600), "ルールの長さでタイムアウトする"
    assert kwargs["reason"] == "荒らし行為の繰り返し", "ルールの理由を処置に使う"
    embed = ctx.send.await_args.kwargs["embed"]
    assert "自動処置を実行しました" in embed.description
    assert member.send.await_count == 4, "警告 3 通と自動処置の 1 通を本人へ知らせる"
    assert "タイムアウト" in member.send.await_args.kwargs["embed"].title

    # 処置は履歴にも残る（`/history` と同じ経路。実行者は自動なので None）。
    records = await moderation.history_for_user(db, GUILD, USER)
    assert [record.action for record in records] == ["timeout", "warn", "warn", "warn"]
    assert records[0].expires_at is not None
    # 4 回目の警告では、同じ段階を二度発動しない。
    ctx.send.reset_mock()
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.timeout.assert_awaited_once()
    assert "自動処置" not in ctx.send.await_args.kwargs["embed"].description


async def test_warn_kicks_and_bans_with_the_rule_action(bot, db: Database) -> None:
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    kick_target = _member(member_id=USER)
    _attach(guild, kick_target)
    await cog.warn.callback(cog, _ctx(bot, guild, actor), kick_target, "スパム")
    kick_target.kick.assert_awaited_once()

    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=2, action="ban", enabled=True)
    ban_target = _member(member_id=USER + 1)
    _attach(guild, kick_target, ban_target)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, ban_target, "荒らし")
    guild.ban.assert_not_awaited()
    await cog.warn.callback(cog, ctx, ban_target, "荒らし")
    guild.ban.assert_awaited_once()
    assert guild.ban.await_args.args[0] is ban_target


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("DM の応答がありません"),
        ConnectionResetError("接続を切断されました"),
        OSError("通信できません"),
        # aiohttp の通信エラーは `OSError` でも `discord.HTTPException` でもない（CodeRabbit）。
        aiohttp.ServerDisconnectedError(),
    ],
)
async def test_a_failed_warning_dm_does_not_stop_the_warning_and_the_escalation(
    bot, db: Database, error: Exception
) -> None:
    """初回の警告 DM の通信失敗（タイムアウト・切断）でも、警告の記録と自動処置を止めない。

    前までは `discord.HTTPException` しか捕まえていなかったため、`TimeoutError` などが
    警告の保存後に起きると、自動処置・成功応答・監査ログまで到達しなかった。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )
    member.send = AsyncMock(side_effect=error)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")

    assert member.timeout.await_count == 1, "初回 DM の失敗で自動処置を飛ばさない"
    embed = ctx.send.await_args.kwargs["embed"]
    assert "警告を記録しました" in embed.title
    assert "本人への DM: 送信できませんでした" in embed.description
    assert "自動処置を実行しました" in embed.description
    records = await moderation.history_for_user(db, GUILD, USER)
    assert [record.action for record in records] == ["timeout", "warn"], "警告と処置の両方が履歴に残る"
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == [warn_escalation.STATUS_APPLIED]


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("予告 DM の応答がありません"),
        ConnectionResetError("接続を切断されました"),
        OSError("通信できません"),
        aiohttp.ServerDisconnectedError(),
    ],
)
async def test_a_failed_pre_notice_dm_still_applies_the_kick_or_ban(bot, db: Database, error: Exception) -> None:
    """キック・BAN の予告 DM の通信失敗でも、処置は 1 回だけ実行して `applied` にする。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    member.send = AsyncMock(side_effect=error)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "スパム")

    assert member.kick.await_count == 1, "予告 DM の失敗で処置を飛ばさない"
    assert ctx.send.await_args.kwargs["embed"].description.count("自動処置を実行しました") == 1
    assert "予告 DM を送れませんでした" in ctx.send.await_args.kwargs["embed"].description
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == [warn_escalation.STATUS_APPLIED]


async def test_escalation_never_touches_the_owner_or_staff(bot, db: Database) -> None:
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    actor = _member(member_id=9, position=60, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    settings = await guild_settings.update_settings(db, GUILD, admin_role_ids=[11], exempt_role_ids=[12])

    owner = _member(member_id=OWNER_ID, position=1)
    admin_role = _member(member_id=USER + 1, position=5, role_ids=(11,))
    exempt = _member(member_id=USER + 2, position=5, role_ids=(12,))
    administrator = _member(member_id=USER + 3, position=5, permissions=discord.Permissions(administrator=True))
    for target in (owner, admin_role, exempt, administrator):
        ctx = _ctx(bot, guild, actor)
        target.send.reset_mock()
        await cog.warn.callback(cog, ctx, target, "誤爆")
        target.kick.assert_not_awaited()
        assert "自動処置は見送りました" in ctx.send.await_args.kwargs["embed"].description

    firings = await warn_escalation.recent_firings(db, GUILD)
    assert {firing.status for firing in firings} == {"skipped"}
    assert len(firings) == 4
    # 見送った段階はやり直さない（次の警告でも処置しない）。
    again = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, again, owner, "誤爆")
    owner.kick.assert_not_awaited()
    assert "自動処置" not in again.send.await_args.kwargs["embed"].description
    assert settings.admin_role_set == {11} and settings.exempt_role_set == {12}


async def test_escalation_respects_the_dry_run_and_retries_after_it_is_off(bot, db: Database) -> None:
    cog = bot.get_cog("Admin")
    guild = _guild()
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    member = _member()
    _attach(guild, member)
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )
    # 新規ギルドの既定はお試し監視モード（ドライラン）ON。
    settings = await guild_settings.update_settings(db, GUILD, dry_run=True)
    assert settings.dry_run is True
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.timeout.assert_not_awaited()
    assert "ドライラン" in ctx.send.await_args.kwargs["embed"].description
    assert await warn_escalation.recent_firings(db, GUILD) == [], "ドライランでは確保しない"

    await guild_settings.update_settings(db, GUILD, dry_run=False)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.timeout.assert_awaited_once()


async def test_a_dry_run_switched_on_while_fetching_the_member_stops_the_action(bot, db: Database) -> None:
    """処置の直前のメンバー取得（`fetch_member()`）の間にドライランへ切り替えても、処置しない。

    処置 API（`timeout` / `kick` / `ban`）を呼ぶ直前に最新の設定を読み直すので、古い
    `dry_run=False` のまま処置を始めない。Discord には何も要求していないので、確保は
    取り消して発動の記録も残さない（ドライランを外したあとの次の警告でやり直せる）。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    switched = False

    async def fetch_member(_user_id: int) -> MagicMock:
        nonlocal switched
        if not switched:
            switched = True
            # 取得を待つ間に、Web からドライランが ON にされた。
            await guild_settings.update_settings(db, GUILD, dry_run=True)
        return member

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_not_awaited()
    member.timeout.assert_not_awaited()
    assert "ドライランに切り替わった" in ctx.send.await_args.kwargs["embed"].description
    assert await warn_escalation.recent_firings(db, GUILD) == [], "中止した確保は記録に残さない"

    # ドライランを外したあとの次の警告では、同じ段階をあらためて発動できる。
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild.fetch_member = AsyncMock(return_value=member)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_awaited_once()


async def test_a_dry_run_switched_on_after_the_recheck_returns_does_not_stop_the_started_firing(
    bot, db: Database, monkeypatch
) -> None:
    """`recheck()` が**呼出元に返った後**〜処置 API の開始前の競合（TOCTOU の境界）。

    確定点（`recheck()` の成功）を**またぐ**形で競合を作る。`recheck()` の戻り値を待つ別タスクが、
    Web からの保存と同じように `dry_run=True` へ切り替え、処置 API はそのタスクの完了を待ってから
    呼ばれる（＝切り替えは `recheck()` の返却後、Discord に処置を要求する直前）。開始済みのその 1 件は
    実行され、続く `/warn` は新しい設定どおり止まる・確保もしないことを確かめる。
    `recheck()` のあとに新しい設定の読み直しを足すと、このテストは「開始済みの 1 件が実行されない」で落ちる。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    recheck_returned = asyncio.Event()
    switched = asyncio.Event()
    order: list[str] = []
    dry_run_at_action: list[bool] = []
    original_recheck = warn_escalation.recheck

    async def recheck_then_signal(database: Database, guild_id: int, rule: warn_escalation.WarnRule):
        stopped, reason, settings = await original_recheck(database, guild_id, rule)
        if stopped is None:
            # 確定点の通過（この戻り値が呼出元に返ったあとが競合の窓）。
            order.append("recheck")
            recheck_returned.set()
        return stopped, reason, settings

    async def switch_dry_run_on() -> None:
        # `recheck()` が呼出元へ返ったのを待ってから、Web からの保存と同じように設定を変える。
        await recheck_returned.wait()
        order.append("dry_run")
        await guild_settings.update_settings(db, GUILD, dry_run=True)
        switched.set()

    # `recheck()` の返却直後（確定点の通過後、処置 API の開始前）に、別タスクへ制御を渡す。
    # 実際の環境では Web の保存がこのタイミングに入り得る（＝ここが競合の窓）。
    original_stop = type(cog)._stop_escalation_if_changed

    async def stop_then_let_the_switch_run(self_cog, *args: object, **kwargs: object):
        line = await original_stop(self_cog, *args, **kwargs)
        if line is None:
            await asyncio.wait_for(switched.wait(), 5)
        return line

    async def timeout_right_before_the_request(*_args: object, **_kwargs: object) -> None:
        # 処置 API の開始地点。切り替えは済んでいる（`recheck()` 返却後〜ここまで）。
        settings = await guild_settings.get_settings(db, GUILD)
        dry_run_at_action.append(settings.dry_run)
        order.append("timeout")

    monkeypatch.setattr(warn_escalation, "recheck", recheck_then_signal)
    monkeypatch.setattr(type(cog), "_stop_escalation_if_changed", stop_then_let_the_switch_run)
    member.timeout = AsyncMock(side_effect=timeout_right_before_the_request)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=2, action="ban", enabled=True)

    switch_task = asyncio.create_task(switch_dry_run_on())
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    await switch_task
    assert order == ["recheck", "dry_run", "timeout"], order
    assert dry_run_at_action == [True], "処置 API の開始時にはドライランへ切り替わっている（確定点の後に切替）"
    assert member.timeout.await_count == 1, "確定点を通過したその 1 件は実行される"
    assert "自動処置を実行しました" in ctx.send.await_args.kwargs["embed"].description
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [(firing.status, firing.action) for firing in firings] == [("applied", "timeout")]

    # 続く `/warn` は新しい設定（ドライラン）どおり止まり、確保もしない。
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    guild.ban.assert_not_awaited()
    description = ctx.send.await_args.kwargs["embed"].description
    assert "ドライラン中のため自動処置は行いません" in description
    assert "警告 2 回" in description, "次の段階（BAN）の予定は出る"
    assert order == ["recheck", "dry_run", "timeout"], "次の `/warn` は最終確認まで進まない（新しい設定で止まる）"
    assert len(await warn_escalation.recent_firings(db, GUILD)) == 1, "新しい設定のあとは確保もしない"


async def test_a_timeout_rechecks_the_settings_right_before_the_action(bot, db: Database) -> None:
    """タイムアウト（予告 DM をしない経路）でも、処置 API の直前に設定を確かめ直す。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    switched = False

    async def fetch_member(_user_id: int) -> MagicMock:
        nonlocal switched
        if not switched:
            switched = True
            # メンバーを取得する間に、Web からドライランが ON にされた。
            await guild_settings.update_settings(db, GUILD, dry_run=True)
        return member

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.timeout.assert_not_awaited()
    assert "ドライランに切り替わった" in ctx.send.await_args.kwargs["embed"].description
    assert await warn_escalation.recent_firings(db, GUILD) == []


async def test_a_dry_run_switched_on_while_notifying_the_target_stops_the_action(bot, db: Database) -> None:
    """本人への予告 DM を待つ間にドライランへ切り替えても、処置 API を呼ばない。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    sends = 0

    async def send(*_args: object, **_kwargs: object) -> None:
        nonlocal sends
        sends += 1
        if sends == 2:
            # 1 通目は警告の DM、2 通目がキックの予告。その間にドライランが ON になった。
            await guild_settings.update_settings(db, GUILD, dry_run=True)

    member.send = AsyncMock(side_effect=send)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_not_awaited()
    assert "ドライランに切り替わった" in ctx.send.await_args.kwargs["embed"].description
    assert await warn_escalation.recent_firings(db, GUILD) == []


async def test_a_rule_switched_off_just_before_the_action_stops_it(bot, db: Database) -> None:
    """処置の直前にルールが OFF・変更・削除されていたら、古い判定で処置しない。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    switched = False

    async def fetch_member(_user_id: int) -> MagicMock:
        nonlocal switched
        if not switched:
            switched = True
            # 取得を待つ間に、別の管理者がルールを OFF にした。
            await warn_escalation.update_rule(db, GUILD, rule.id, enabled=False, expected_revision=rule.revision)
        return member

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_not_awaited()
    assert "ルールが変更された" in ctx.send.await_args.kwargs["embed"].description
    assert await warn_escalation.recent_firings(db, GUILD) == [], "処置していない確保は記録に残さない"


async def test_escalation_reports_a_missing_bot_permission_and_retries(bot, db: Database) -> None:
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild(me_permissions=discord.Permissions.none())
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    member = _member()
    _attach(guild, member)
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_not_awaited()
    assert "自動処置に失敗しました" in ctx.send.await_args.kwargs["embed"].description
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["failed"]

    # 権限を直したあとの次の警告では、同じ段階をもう一度だけ試す。
    guild.me.guild_permissions = discord.Permissions(kick_members=True)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_awaited_once()


async def test_warn_still_records_the_warning_when_the_rule_lookup_fails(bot, db: Database, monkeypatch) -> None:
    cog = bot.get_cog("Admin")
    guild = _guild()
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    member = _member()
    _attach(guild, member)

    async def boom(*_args, **_kwargs):
        raise RuntimeError("DB が壊れた")

    monkeypatch.setattr(warn_escalation, "plan", boom)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert ctx.send.await_args.kwargs["embed"].title == "警告を記録しました"
    records = await moderation.history_for_user(db, GUILD, USER)
    assert [record.action for record in records] == ["warn"]


async def test_warn_records_the_escalation_in_the_audit_log(bot, db: Database) -> None:
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=555)
    cog = bot.get_cog("Admin")
    guild = _guild()
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    member = _member()
    _attach(guild, member)
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    await cog.warn.callback(cog, _ctx(bot, guild, actor), member, "荒らし")
    cursor = await db.conn.execute(
        "SELECT * FROM audit_log_events WHERE guild_id = ? AND event_type = ?", (GUILD, "warn_escalation")
    )
    rows = await cursor.fetchall()
    await cursor.close()
    assert rows and int(rows[0]["target_id"]) == USER


async def test_warnrule_commands_add_edit_toggle_and_remove(bot, db: Database, monkeypatch) -> None:
    cog = bot.get_cog("Admin")
    guild = _guild()
    actor = _member(
        member_id=9,
        position=40,
        permissions=discord.Permissions(manage_guild=True, moderate_members=True, kick_members=True, ban_members=True),
    )
    ctx = _ctx(bot, guild, actor)

    await cog.warnrule_add.callback(cog, ctx, 3, "timeout", "10分", "30日", "荒らし行為")
    rules = await warn_escalation.list_rules(db, GUILD)
    assert len(rules) == 1
    rule = rules[0]
    assert (rule.threshold, rule.window_days, rule.action, rule.duration_seconds) == (3, 30, "timeout", 600)
    assert rule.enabled is False and rule.reason == "荒らし行為"
    assert "OFF" in ctx.reply.await_args.kwargs["embed"].title

    # キックにタイムアウトの長さを指定するのは取り違えなので断る。
    await cog.warnrule_add.callback(cog, ctx, 6, "kick", "10分")
    assert "タイムアウト以外" in ctx.reply.await_args.kwargs["embed"].description
    assert len(await warn_escalation.list_rules(db, GUILD)) == 1

    await cog.warnrule_edit.callback(cog, ctx, rule.id, 5, "ban", None, "全期間", None)
    edited = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert edited is not None
    assert (edited.threshold, edited.action, edited.duration_seconds, edited.window_days) == (5, "ban", 0, 0)

    await cog.warnrule_toggle.callback(cog, ctx, rule.id, "on")
    stored = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert stored is not None and stored.enabled is True
    assert "OFF → ON" in ctx.reply.await_args.kwargs["embed"].description

    shown: list[discord.Embed] = []

    async def capture(_ctx, **_kwargs):
        shown.append(_kwargs["embed"])

    monkeypatch.setattr(sys.modules["cogs.admin.warn_rules"], "personal_reply", capture)
    await cog.warnrule_list.callback(cog, ctx)
    assert "警告 5 回" in "\n".join(f"{field.name} {field.value}" for field in shown[-1].fields)

    await cog.warnrule_remove.callback(cog, ctx, rule.id)
    assert await warn_escalation.list_rules(db, GUILD) == []
    await cog.warnrule_remove.callback(cog, ctx, rule.id)
    assert "見つかりません" in ctx.reply.await_args.kwargs["embed"].description


async def test_warnrule_requires_the_permission_of_its_own_action(bot, db: Database) -> None:
    """ "サーバー管理" だけでは BAN のルールを作れない（自動処置は Bot の権限で動くため）。"""
    cog = bot.get_cog("Admin")
    guild = _guild()
    manager = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    ctx = _ctx(bot, guild, manager)

    await cog.warnrule_add.callback(cog, ctx, 3, "ban")
    assert "「メンバーをBAN」の権限がない" in ctx.reply.await_args.kwargs["embed"].description
    assert await warn_escalation.list_rules(db, GUILD) == []

    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="ban")
    await cog.warnrule_toggle.callback(cog, ctx, rule.id, "on")
    assert "「メンバーをBAN」の権限がない" in ctx.reply.await_args.kwargs["embed"].description
    stored = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert stored is not None and stored.enabled is False

    # 処置を自分で実行できる権限があれば操作できる。
    manager.guild_permissions = discord.Permissions(manage_guild=True, ban_members=True)
    await cog.warnrule_toggle.callback(cog, ctx, rule.id, "on")
    toggled = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert toggled is not None and toggled.enabled is True

    # 削除も同じ（BAN のルールは BAN の権限がないと消せない）。
    manager.guild_permissions = discord.Permissions(manage_guild=True)
    await cog.warnrule_remove.callback(cog, ctx, rule.id)
    assert "「メンバーをBAN」の権限がない" in ctx.reply.await_args.kwargs["embed"].description
    assert len(await warn_escalation.list_rules(db, GUILD)) == 1, "権限がないと削除できない"
    manager.guild_permissions = discord.Permissions(manage_guild=True, ban_members=True)
    await cog.warnrule_remove.callback(cog, ctx, rule.id)
    assert await warn_escalation.list_rules(db, GUILD) == []


async def test_a_stage_stops_after_two_failed_attempts(db: Database) -> None:
    """失敗のやり直しは 1 回まで（権限が直らないまま警告のたびに試し続けない）。"""
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    await _warn(db)
    for _ in range(warn_escalation.MAX_ATTEMPTS):
        picked = await warn_escalation.plan(db, GUILD, USER)
        assert picked is not None
        firing_id = await warn_escalation.claim(db, picked, user_id=USER)
        assert firing_id is not None
        await warn_escalation.finish(db, firing_id, status="failed", reason="Bot の権限不足")
    await _warn(db)
    assert await warn_escalation.plan(db, GUILD, USER) is None, "2 回失敗した段階は打ち切る"
    assert len(await warn_escalation.firings_for_user(db, GUILD, USER)) == warn_escalation.MAX_ATTEMPTS


async def test_claim_revalidates_the_rule(db: Database) -> None:
    """選んだあとにルールが OFF・変更・削除されたら発動しない。"""
    rule = await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )
    await _warn(db)
    picked = await warn_escalation.plan(db, GUILD, USER)
    assert picked is not None
    # OFF にされた。
    await warn_escalation.update_rule(db, GUILD, rule.id, enabled=False)
    assert await warn_escalation.claim(db, picked, user_id=USER) is None
    # ON に戻しても、処置が変わっていたら確保しない。
    await warn_escalation.update_rule(db, GUILD, rule.id, enabled=True, action="ban")
    assert await warn_escalation.claim(db, picked, user_id=USER) is None, "選んだときと処置が違う"
    # 世代が違えば確保しない（本文・理由だけの変更でも）。
    latest = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert latest is not None
    fresh = await warn_escalation.plan(db, GUILD, USER)
    assert fresh is not None
    await warn_escalation.update_rule(db, GUILD, rule.id, reason="方針変更")
    assert await warn_escalation.claim(db, fresh, user_id=USER, expected_revision=fresh.rule.revision) is None
    # 削除されたら確保しない。
    newest = await warn_escalation.plan(db, GUILD, USER)
    assert newest is not None
    await warn_escalation.delete_rule(db, GUILD, rule.id)
    assert await warn_escalation.claim(db, newest, user_id=USER) is None


async def test_a_stale_claim_is_uncertain_and_not_retried(db: Database) -> None:
    """処理が中断して `claimed` のまま残った回は、結果不明として自動でやり直さない。

    処置が Discord に届いていた可能性があるので、同じ段階を二度処置しない。
    """
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    await _warn(db)
    old = (datetime.now(UTC) - timedelta(seconds=warn_escalation.STALE_CLAIM_SECONDS + 60)).isoformat()
    await db.write(
        "INSERT INTO warn_rule_firings (guild_id, rule_id, user_id, threshold, warn_count, action,"
        " duration_seconds, status, reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)",
        (GUILD, rule.id, USER, 1, 1, "kick", 0, "claimed", old, old),
    )
    assert await warn_escalation.plan(db, GUILD, USER) is None, "中断した回は自動でやり直さない"
    firings = await warn_escalation.firings_for_user(db, GUILD, USER)
    assert [item.status for item in firings] == ["uncertain"]
    assert "結果不明" in firings[0].reason
    # 確保を直接試しても、結果不明の段階は二度確保できない（二重処置しない）。
    stored = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert stored is not None
    escalation = warn_escalation.Escalation(rule=stored, warn_count=1)
    assert await warn_escalation.claim(db, escalation, user_id=USER) is None


async def test_escalation_does_not_shorten_a_longer_timeout(bot, db: Database) -> None:
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    member = _member()
    _attach(guild, member)
    member.timed_out_until = datetime.now(UTC) + timedelta(days=3)
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert not member.timeout.await_count, "短いタイムアウトで解除を早めない"
    assert "自動処置に失敗しました" in ctx.send.await_args.kwargs["embed"].description
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["failed"]
    assert "より長いタイムアウト" in firings[0].reason


async def test_warnrule_changes_are_audited(bot, db: Database) -> None:
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=555)
    cog = bot.get_cog("Admin")
    guild = _guild()
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True, kick_members=True))
    ctx = _ctx(bot, guild, actor)
    await cog.warnrule_add.callback(cog, ctx, 3, "kick")
    rule = (await warn_escalation.list_rules(db, GUILD))[0]
    await cog.warnrule_toggle.callback(cog, ctx, rule.id, "on")
    await cog.warnrule_remove.callback(cog, ctx, rule.id)
    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? AND event_type = ? ORDER BY id",
        (GUILD, "warn_rule_admin_action"),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    assert len(rows) == 3
    assert "追加" in rows[0]["detail"] and "ON" in rows[1]["detail"] and "削除" in rows[2]["detail"]


async def test_update_normalizes_the_action_before_comparing(db: Database) -> None:
    """`TIMEOUT` のような大文字も受け、処置を変えたときだけ前の長さを引き継がない。"""
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="timeout", duration_seconds=600)
    same, changes = await warn_escalation.update_rule(db, GUILD, rule.id, action="TIMEOUT", reason="方針")
    assert same.action == "timeout" and same.duration_seconds == 600
    assert set(changes) == {"reason"}, "処置が同じなら長さは引き継ぐ"
    with pytest.raises(warn_escalation.WarnRuleError, match="タイムアウト以外"):
        await warn_escalation.update_rule(db, GUILD, rule.id, action="kick", duration_seconds=600)
    switched, changes = await warn_escalation.update_rule(db, GUILD, rule.id, action="kick")
    assert switched.duration_seconds == 0 and "duration_seconds" in changes


async def test_a_member_who_left_is_skipped_even_if_cached(bot, db: Database) -> None:
    """REST が「いない」と答えたら、キャッシュに残っていても処置しない。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    guild.get_member = MagicMock(return_value=member)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown member"))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    ctx = _ctx(bot, guild, _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True)))
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_not_awaited()
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["skipped"]
    assert "退出" in firings[0].reason


async def test_warnrule_remove_refuses_a_stale_revision(bot, db: Database) -> None:
    """読んだ世代と違う（別の管理者が先に変更した）削除は拒否する。"""
    cog = bot.get_cog("Admin")
    guild = _guild()
    actor = _member(
        member_id=9,
        position=40,
        permissions=discord.Permissions(manage_guild=True, kick_members=True),
    )
    ctx = _ctx(bot, guild, actor)
    rule = await warn_escalation.create_rule(db, guild_id=GUILD, threshold=3, action="kick")
    await warn_escalation.update_rule(db, GUILD, rule.id, reason="別の管理者の変更")

    await cog.warnrule_remove.callback(cog, ctx, rule.id, revision=1)
    assert "変更されました" in ctx.reply.await_args.kwargs["embed"].description
    stored = await warn_escalation.get_rule(db, GUILD, rule.id)
    assert stored is not None and stored.revision == 2, "古い世代の削除では消さない"

    await cog.warnrule_remove.callback(cog, ctx, rule.id, revision=2)
    assert await warn_escalation.get_rule(db, GUILD, rule.id) is None


@pytest.mark.parametrize(
    "error",
    [
        discord.HTTPException(MagicMock(status=503), "Service Unavailable"),
        # `aiohttp` の通信エラーは `OSError` でも `HTTPException` でもない（応答が届いたか不明）。
        aiohttp.ServerDisconnectedError(),
    ],
)
async def test_a_lost_response_after_the_action_is_uncertain_and_not_retried(
    bot, db: Database, error: Exception
) -> None:
    """処置が成功したあとの応答喪失（5xx・接続断）は「結果不明」にし、次の警告で二重に処置しない。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    member.timeout = AsyncMock(side_effect=error)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert "結果が不明" in ctx.send.await_args.kwargs["embed"].description
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["uncertain"]

    # 次の警告でも自動では再実行しない（タイムアウトの延長・DM の重複を起こさない）。
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert member.timeout.await_count == 1
    assert "自動処置" not in ctx.send.await_args.kwargs["embed"].description
    assert len(await warn_escalation.recent_firings(db, GUILD)) == 1


async def test_a_cancel_during_the_action_is_uncertain_and_not_retried(bot, db: Database) -> None:
    """処置 API の実行中のキャンセルも「結果不明」（自動でやり直さない）。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    member.kick = AsyncMock(side_effect=asyncio.CancelledError())
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    with pytest.raises(asyncio.CancelledError):
        await cog.warn.callback(cog, _ctx(bot, guild, actor), member, "荒らし")
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["uncertain"]
    assert "結果不明" in firings[0].reason

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert member.kick.await_count == 1, "結果不明の段階は自動でやり直さない"


LOG_CHANNEL = 9090


def _log_channel(guild: MagicMock, channel_id: int = LOG_CHANNEL) -> MagicMock:
    """非公開のログチャンネル（処罰ログ・監査の送信先）を差し替える。

    `guild.get_channel()` / `guild.fetch_channel()` は、**設定した ID で照会されたときだけ**
    そのチャンネルを返す（実装が別の ID を照会しても、送信のアサーションが通らないように）。
    """
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.guild = guild

    def permissions_for(target: object) -> discord.Permissions:
        if target is guild.me:
            # Bot 自身には送信と埋め込みの権限がある（公開判定には使わない）。
            return discord.Permissions(view_channel=False, send_messages=True, embed_links=True)
        return discord.Permissions(view_channel=False)

    channel.permissions_for = MagicMock(side_effect=permissions_for)
    channel.send = AsyncMock()

    def get_channel(query: int) -> MagicMock | None:
        return channel if query == channel_id else None

    async def fetch_channel(query: int) -> MagicMock | None:
        return channel if query == channel_id else None

    guild.get_channel = MagicMock(side_effect=get_channel)
    guild.fetch_channel = AsyncMock(side_effect=fetch_channel)
    return channel


async def test_a_cancel_during_the_post_action_dm_keeps_the_punishment_log(bot, db: Database) -> None:
    """処置後 DM の最中のキャンセルでも、必須の処罰ログは先に残っている。

    処置・履歴・発動 `applied` を確定したあと、任意の処置後 DM（`member.send`）を
    `await` している最中に中断されても、処罰ログは失われない（応答だけが飛ぶ）。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=LOG_CHANNEL)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    channel = _log_channel(guild, LOG_CHANNEL)
    events: list[str] = []
    dm_count = 0
    channel.send = AsyncMock(side_effect=lambda **_: events.append("log"))

    async def _dm(*_args, **_kwargs) -> None:
        # 1 通目は警告の DM（成功）、2 通目は処置後の DM（ここで中断される）。
        nonlocal dm_count
        dm_count += 1
        if dm_count > 1:
            events.append("dm:post")
            raise asyncio.CancelledError()
        events.append("dm:warn")

    member.send = AsyncMock(side_effect=_dm)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    ctx = _ctx(bot, guild, actor)
    with pytest.raises(asyncio.CancelledError):
        await cog.warn.callback(cog, ctx, member, "荒らし")

    # 1. 中断は握りつぶさず、そのまま上位へ渡す。
    assert events == ["dm:warn", "log", "dm:post"], "処罰ログは処置後 DM より先に記録される"
    # 2. 処置は 1 回だけ実行され、警告・timeout の履歴と発動 `applied` が残る。
    assert member.timeout.await_count == 1
    records = await moderation.history_for_user(db, GUILD, USER)
    assert [record.action for record in records] == ["timeout", "warn"]
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == [warn_escalation.STATUS_APPLIED]
    # 3. 処罰ログ（処罰ログチャンネルへの記録）は失われていない。
    channel.send.assert_awaited_once()
    embed = channel.send.await_args.kwargs["embed"]
    assert embed.title == "処罰: タイムアウト"
    assert f"<@{USER}>" in embed.description
    # 4. キャンセルのため `/warn` の応答は送られない（境界）。
    ctx.send.assert_not_awaited()


async def test_a_cancel_during_the_audit_log_keeps_the_punishment_log(bot, db: Database, monkeypatch) -> None:
    """監査ログの最中のキャンセルでも、必須の処罰ログは先に残っている。

    発動 `applied` を確定したあとの後続処理には、必須の処罰ログ（`_log_punishment()`）と
    任意の詳細監査ログ（`_audit_escalation()`）がある。監査ログの `await` 中に中断されても
    処罰ログは失わないよう、順序は「確定 → 処罰ログ → 監査」で固定する（監査の中断が
    必須の記録を巻き込まない）。キャンセルは握りつぶさず再送出し、失われるのは応答だけ。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=LOG_CHANNEL)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    channel = _log_channel(guild, LOG_CHANNEL)
    events: list[str] = []
    channel.send = AsyncMock(side_effect=lambda **_: events.append("log"))

    async def _dm(*_args, **_kwargs) -> None:
        # 警告の DM（成功）。処置後の DM には到達しない（監査の中断で止まる）。
        events.append("dm:warn")

    member.send = AsyncMock(side_effect=_dm)

    async def _cancel_audit(*_args, **_kwargs) -> None:
        # 故障注入: 詳細監査ログの記録中にキャンセルが届いた場合（Cue の再現手順）。
        events.append("audit")
        raise asyncio.CancelledError()

    monkeypatch.setattr(cog, "_audit_escalation", _cancel_audit)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    ctx = _ctx(bot, guild, actor)
    with pytest.raises(asyncio.CancelledError):
        await cog.warn.callback(cog, ctx, member, "荒らし")

    # 1. 処罰ログは監査ログの `await` より先に残り、キャンセルは再送出される。
    assert events == ["dm:warn", "log", "audit"], "処罰ログは監査ログより先に記録される"
    # 2. 処置は 1 回だけ実行され、警告・timeout の履歴と発動 `applied` が残る。
    assert member.timeout.await_count == 1
    records = await moderation.history_for_user(db, GUILD, USER)
    assert [record.action for record in records] == ["timeout", "warn"]
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == [warn_escalation.STATUS_APPLIED]
    # 3. 処罰ログは 1 回だけ（監査の中断で二重ログにもならない）。
    channel.send.assert_awaited_once()
    embed = channel.send.await_args.kwargs["embed"]
    assert embed.title == "処罰: タイムアウト"
    assert f"<@{USER}>" in embed.description
    # 4. キャンセルのため `/warn` の応答は送られない（境界）。
    ctx.send.assert_not_awaited()


async def _deliver_cancellation() -> None:
    """`task.cancel()` のキャンセルがコルーチンに届くまでイベントループを回す。"""
    for _ in range(10):
        await asyncio.sleep(0)


async def test_a_cancel_during_the_commit_keeps_the_applied_status_and_the_log(bot, db: Database, monkeypatch) -> None:
    """発動 `applied` の確定（`warn_escalation.finish()`）の `await` 中に中断されても、
    確定と処罰ログは最後まで残る（`claimed` のまま放置も、ログの欠落も起きない）。

    故障注入は「確定の処理をゲートで止めて、外からタスクをキャンセルする」決定的なもの。
    中断は後回しにされて必須の記録が済み、`/warn` の応答だけが失われる（キャンセルは再送出）。
    次の警告でも同じ段階を自動でやり直さない。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=LOG_CHANNEL)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    channel = _log_channel(guild, LOG_CHANNEL)
    events: list[str] = []
    channel.send = AsyncMock(side_effect=lambda **_: events.append("log"))
    member.send = AsyncMock(side_effect=lambda *_args, **_kwargs: events.append("dm:warn"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db,
        guild_id=GUILD,
        threshold=1,
        action="timeout",
        duration_seconds=600,
        reason="荒らし行為の繰り返し",
        enabled=True,
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    real_finish = warn_escalation.finish

    async def _gated_finish(*args, **kwargs):
        # 発動の確定の `await` の中で止まる（ここでキャンセルが届く）。
        entered.set()
        await release.wait()
        saved = await real_finish(*args, **kwargs)
        events.append("commit")
        return saved

    monkeypatch.setattr(warn_escalation, "finish", _gated_finish)

    ctx = _ctx(bot, guild, actor)
    task = asyncio.ensure_future(cog.warn.callback(cog, ctx, member, "荒らし"))
    await asyncio.wait_for(entered.wait(), timeout=10)
    task.cancel()
    await _deliver_cancellation()
    # 1. 中断されても必須の記録の処理は止まらず、完了を待っている（二重には走らない）。
    assert not task.done(), "確定の最中のキャンセルで、必須の記録を打ち切らない"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 2. 処置は 1 回だけ実行され、警告・timeout の履歴と発動 `applied` が残る。
    assert member.timeout.await_count == 1
    records = await moderation.history_for_user(db, GUILD, USER)
    assert [record.action for record in records] == ["timeout", "warn"]
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == [warn_escalation.STATUS_APPLIED], "`claimed` のまま残さない"
    assert firings[0].reason == "荒らし行為の繰り返し", "自動処置の理由が確定に入る"
    # 3. 確定のあとに処罰ログが 1 回だけ残る（中断で欠けない・二重にもならない）。
    assert events == ["dm:warn", "commit", "log"]
    channel.send.assert_awaited_once()
    assert channel.send.await_args.kwargs["embed"].title == "処罰: タイムアウト"
    # 4. キャンセルのため `/warn` の応答は送られない。
    ctx.send.assert_not_awaited()

    # 5. 次の警告でも自動処置はやり直さない（`applied` を確定できている）。
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert member.timeout.await_count == 1, "確定済みの段階を二重に処置しない"
    assert (
        len([firing for firing in await warn_escalation.recent_firings(db, GUILD) if firing.status == "applied"]) == 1
    )


async def test_a_cancel_during_the_punishment_log_completes_the_log_and_the_status(bot, db: Database) -> None:
    """処罰ログの送信（`channel.send()`）の `await` 中に中断されても、送信は最後まで進み、
    発動 `applied` と処罰ログの両方が 1 回ずつ残る。

    故障注入は「処罰ログの送信をゲートで止めて、外からタスクをキャンセルする」決定的なもの。
    送信の途中で打ち切るとログが欠け、補完で送り直すと二重になるため、中断を後回しにして
    1 回だけ完了させる（`/warn` の応答だけが失われる）。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=LOG_CHANNEL)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    channel = _log_channel(guild, LOG_CHANNEL)
    events: list[str] = []
    member.send = AsyncMock(side_effect=lambda *_args, **_kwargs: events.append("dm:warn"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _gated_send(*_args, **_kwargs) -> None:
        # 処罰ログの送信の `await` の中で止まる（ここでキャンセルが届く）。
        entered.set()
        await release.wait()
        events.append("log")

    channel.send = AsyncMock(side_effect=_gated_send)

    ctx = _ctx(bot, guild, actor)
    task = asyncio.ensure_future(cog.warn.callback(cog, ctx, member, "荒らし"))
    await asyncio.wait_for(entered.wait(), timeout=10)
    # キャンセルの時点で発動 `applied` は確定済み（処罰ログだけが未完了）。
    assert [firing.status for firing in await warn_escalation.recent_firings(db, GUILD)] == ["applied"]
    task.cancel()
    await _deliver_cancellation()
    # 1. 中断されても送信は打ち切らず、完了を待っている。
    assert not task.done(), "処罰ログの送信中のキャンセルで、必須のログを打ち切らない"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 2. 発動 `applied` は 1 回だけ、処罰ログも 1 回だけ残る（欠けも二重もない）。
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == [warn_escalation.STATUS_APPLIED]
    assert events == ["dm:warn", "log"]
    channel.send.assert_awaited_once()
    embed = channel.send.await_args.kwargs["embed"]
    assert embed.title == "処罰: タイムアウト"
    assert f"<@{USER}>" in embed.description
    # 3. 処置は 1 回だけで、警告・timeout の履歴は残る。
    assert member.timeout.await_count == 1
    records = await moderation.history_for_user(db, GUILD, USER)
    assert [record.action for record in records] == ["timeout", "warn"]
    # 4. キャンセルのため `/warn` の応答は送られない。
    ctx.send.assert_not_awaited()

    # 5. 次の警告でも自動処置はやり直さない。
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert member.timeout.await_count == 1


async def test_repeated_cancellations_still_wait_for_the_mandatory_records(bot, db: Database, monkeypatch) -> None:
    """キャンセルが繰り返し届いても、必須の記録（確定・処罰ログ）が済むまで待つ。

    2 回目・3 回目のキャンセルで待機を打ち切ると、内側の確定タスクが未完了のまま
    `/warn` だけが終わってしまう（`/restart` などで送信中の処罰ログが欠ける原因）。
    内側がキャンセルされたときだけ、完了としては扱わずに待機を終える。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=LOG_CHANNEL)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    channel = _log_channel(guild, LOG_CHANNEL)
    events: list[str] = []
    channel.send = AsyncMock(side_effect=lambda **_: events.append("log"))
    member.send = AsyncMock(side_effect=lambda *_args, **_kwargs: events.append("dm:warn"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    real_finish = warn_escalation.finish

    async def _gated_finish(*args, **kwargs):
        entered.set()
        await release.wait()
        saved = await real_finish(*args, **kwargs)
        events.append("commit")
        return saved

    monkeypatch.setattr(warn_escalation, "finish", _gated_finish)

    ctx = _ctx(bot, guild, actor)
    task = asyncio.ensure_future(cog.warn.callback(cog, ctx, member, "荒らし"))
    await asyncio.wait_for(entered.wait(), timeout=10)
    for _ in range(3):
        task.cancel()
        await _deliver_cancellation()
        assert not task.done(), "キャンセルが繰り返されても、必須の記録の完了を待ち続ける"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert events == ["dm:warn", "commit", "log"]
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == [warn_escalation.STATUS_APPLIED]
    channel.send.assert_awaited_once()
    assert member.timeout.await_count == 1
    ctx.send.assert_not_awaited()


async def test_cog_unload_waits_for_a_pending_mandatory_log(bot, db: Database, monkeypatch) -> None:
    """終了処理（`cog_unload()`）は、送信中の必須の記録の完了を待ってから DB を閉じる。

    `/restart` などでプロセスが終わると `asyncio.run()` が残りのタスクをキャンセルするため、
    何も待たなければ送信中の処罰ログが欠ける。上限（`FINALIZE_DRAIN_TIMEOUT`）を超えたら
    諦めてログに残す。
    """
    admin_module = sys.modules["cogs.admin.cog"]
    monkeypatch.setattr(admin_module, "FINALIZE_DRAIN_TIMEOUT", 10.0)
    cog = bot.get_cog("Admin")
    release = asyncio.Event()
    finished: list[str] = []

    async def _pending_log() -> str:
        await release.wait()
        finished.append("log")
        return ""

    task = asyncio.create_task(_pending_log())
    cog._finalize_tasks.add(task)
    task.add_done_callback(cog._finalize_tasks.discard)

    unload = asyncio.ensure_future(cog.cog_unload())
    await _deliver_cancellation()
    assert not unload.done(), "送信中の必須の記録があるうちは終了しない"
    release.set()
    await unload
    assert finished == ["log"], "送信を終えてから終了する"
    assert cog._finalize_tasks == set(), "終わったタスクは保持しない"


async def test_a_kick_escalation_logs_once_and_has_no_post_action_dm(bot, db: Database) -> None:
    """キック・BAN のエスカレーションは予告 DM だけを処置の前に送り、処置後の DM は持たない。

    処置後の DM が無いので、確定後の順序（処罰ログ → 任意の DM）にズレる余地がないことを
    件数で固定する（将来処置後の DM を足すときも、処罰ログより後になる）。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=LOG_CHANNEL)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    channel = _log_channel(guild, LOG_CHANNEL)
    dm_titles: list[str] = []
    log_titles: list[str] = []

    async def _dm(*_args, **kwargs) -> None:
        dm_titles.append(kwargs["embed"].title)

    def _log(**kwargs) -> None:
        log_titles.append(kwargs["embed"].title)

    member.send = AsyncMock(side_effect=_dm)
    channel.send = AsyncMock(side_effect=_log)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "スパム")

    assert member.kick.await_count == 1
    # 警告の DM とキックの予告 DM だけ（処置後の「キックを受けました」は送らない）。
    assert dm_titles == ["警告を受けました", "キックのお知らせ"]
    # キックの処罰ログは、警告の処罰ログ（`/warn` の最後）より先に、1 回だけ出る。
    assert log_titles == ["処罰: キック", "処罰: 警告"]
    assert "自動処置を実行しました" in ctx.send.await_args.kwargs["embed"].description


async def test_a_rest_failure_does_not_use_the_cached_member(bot, db: Database) -> None:
    """REST が一時失敗（5xx）したら、キャッシュの Member で処置を続けず fail-closed で見送る。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    # キャッシュにはいるが、REST は失敗する（直前の保護ロール変更を見落とし得る）。
    guild.get_member = MagicMock(return_value=member)
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=503), "Service Unavailable"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_not_awaited()
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["failed"], "処置は飛んでいないのでやり直せる失敗"
    assert "メンバー情報を取得できない" in firings[0].reason

    # REST が戻れば、次の警告で確かめ直して処置する。
    guild.fetch_member = AsyncMock(return_value=member)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_awaited_once()


async def test_a_not_found_from_the_action_is_skipped_and_not_retried(bot, db: Database) -> None:
    """REST 確認後に退出して処置 API が NotFound を返したら、恒久的に見送る（再試行しない）。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    member.kick = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Member"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert "見送りました" in ctx.send.await_args.kwargs["embed"].description
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["skipped"]
    assert "退出" in firings[0].reason

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert member.kick.await_count == 1, "見送った段階はやり直さない"


async def test_a_dry_run_switched_on_during_a_failed_fetch_abandons_the_claim(bot, db: Database) -> None:
    """メンバー取得の待機中にドライランへ切り替わり、その取得も失敗したら、失敗ではなく取り消す。

    処置は飛んでいないので、失敗（試行枠の消費）ではなく `abandon()` にして、ドライランを
    OFF に戻したあとの次の警告で同じ段階をやり直せるようにする。
    """
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)

    async def fetch_member(_user_id: int) -> MagicMock:
        # 取得を待つ間に、Web からドライランが ON にされた。そのうえ取得は一時エラーで終わる。
        await guild_settings.update_settings(db, GUILD, dry_run=True)
        raise discord.HTTPException(MagicMock(status=503), "Service Unavailable")

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    member.kick.assert_not_awaited()
    description = ctx.send.await_args.kwargs["embed"].description
    assert "ドライランに切り替わった" in description
    assert "発動の記録を取り消せませんでした" not in description
    assert await warn_escalation.recent_firings(db, GUILD) == [], "取り消したので試行枠を消費しない"

    # ドライランを OFF に戻せば、次の警告で同じ段階を（試行枠を使わずに）やり直せる。
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild.fetch_member = AsyncMock(return_value=member)
    await cog.warn.callback(cog, _ctx(bot, guild, actor), member, "荒らし")
    member.kick.assert_awaited_once()


async def test_a_protection_role_added_after_the_checked_read_stops_the_action(bot, db: Database, monkeypatch) -> None:
    """保護設定を読んだあと・最終確認までの間に除外ロールが追加されたら見送る（fail-closed）。

    最終確認（`recheck()`）は、ドライラン・ルールと同じ読み取りで管理者/除外ロールも読み、
    取得済みのメンバーと突き合わせ直す。
    """
    admin_module = sys.modules["cogs.admin.escalation"]
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member(role_ids=(12,))
    _attach(guild, member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    original = admin_module.get_settings
    calls = 0

    async def get_settings_then_add_exempt(database: Database, guild_id: int):
        nonlocal calls
        settings = await original(database, guild_id)
        calls += 1
        if calls == 3:
            # 保護判定に使った読み取り（3 回目）のあと、最終確認の前に Web で除外ロールが追加された。
            await guild_settings.update_settings(db, guild_id, exempt_role_ids=[12])
        return settings

    monkeypatch.setattr(admin_module, "get_settings", get_settings_then_add_exempt)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert calls >= 3, "保護判定の読み取りは行っている"
    member.timeout.assert_not_awaited()
    description = ctx.send.await_args.kwargs["embed"].description
    assert "自動処置は見送りました" in description
    assert "除外ロール" in description
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["skipped"], "保護対象はやり直さない"


async def test_the_reply_does_not_promise_a_retry_after_the_last_attempt(bot, db: Database) -> None:
    """メンバー取得の失敗が続き試行の上限に達したら、「次の警告でやり直します」と言わない。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=503), "Service Unavailable"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    replies: list[str] = []
    for _ in range(warn_escalation.MAX_ATTEMPTS):
        ctx = _ctx(bot, guild, actor)
        await cog.warn.callback(cog, ctx, member, "荒らし")
        replies.append(ctx.send.await_args.kwargs["embed"].description)
    assert "次の警告でやり直します" in replies[0]
    assert "次の警告でやり直します" not in replies[1]
    assert "試行の上限に達したため、自動ではやり直しません" in replies[1]
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["failed", "failed"]


async def test_a_failed_fetch_without_a_saved_record_does_not_promise_a_retry(bot, db: Database, monkeypatch) -> None:
    """取得失敗の発動記録も保存できなかったら（`claimed` が残る）、次の警告でやり直すと言わない。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild()
    member = _member()
    _attach(guild, member)
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=503), "Service Unavailable"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    async def boom(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError("DB が壊れた")

    monkeypatch.setattr(warn_escalation, "finish", boom)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    description = ctx.send.await_args.kwargs["embed"].description
    assert "発動の記録を保存できませんでした" in description
    assert "次の警告でやり直します" not in description, "`claimed` のまま残るので再試行は選ばれない"
    assert "次の警告で自動ではやり直しません" in description


async def test_warnrule_list_is_ephemeral_on_slash(bot, db: Database) -> None:
    """`/warnrule list` は対象のメンションと結果不明の理由を含むので、スラッシュでは実行者だけに出す。"""
    cog = bot.get_cog("Admin")
    guild = _guild()
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    ctx = _ctx(bot, guild, actor)
    ctx.interaction = object()  # スラッシュ実行
    await cog.warnrule_list.callback(cog, ctx)
    assert ctx.reply.await_args.kwargs["ephemeral"] is True


# 結果不明の通知は、送る直前に REST で宛先を取り直して非公開を確かめる（`_log_channel()`）。


def _uncertain_embed(channel: MagicMock) -> discord.Embed:
    """ログチャンネルに送ったうちの「結果不明（要確認）」の Embed（ほかの通知と混ざらない）。"""
    embeds = [
        call.kwargs["embed"]
        for call in channel.send.await_args_list
        if call.kwargs.get("embed") is not None and "結果不明（要確認）" in (call.kwargs["embed"].title or "")
    ]
    assert len(embeds) == 1, "結果不明の通知は 1 通だけ送る"
    return embeds[0]


async def test_an_uncertain_firing_is_reported_for_manual_check(bot, db: Database) -> None:
    """結果不明は、ログチャンネルと詳細監査ログに「対象・処置・理由・確認」を残す。"""
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=555)
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=555)
    guild = _guild()
    channel = _log_channel(guild, 555)
    member = _member()
    _attach(guild, member)
    member.kick = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=502), "Bad Gateway"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", reason="荒らし行為", enabled=True)

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    assert "結果が不明" in ctx.send.await_args.kwargs["embed"].description

    # ログチャンネル: 結果不明・対象・処置・理由・確認のお願いが読める。
    embed = _uncertain_embed(channel)
    assert str(USER) in embed.description and "キック" in embed.description
    assert "荒らし行為" in embed.description
    assert "確認してください" in embed.description
    assert "自動ではやり直しません" in embed.description

    # 詳細監査ログ: 状態（結果不明・要確認）と確認の案内が残る。
    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? AND event_type = ? ORDER BY id DESC LIMIT 1",
        (GUILD, "warn_escalation"),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert "結果不明（要確認）" in row["detail"]
    assert "確認してください" in row["detail"]

    # Web の直近発動にも、状態と理由が出る（運用側が追える）。
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert firings[0].status_label == "結果不明（要確認）"
    assert "確認してください" in firings[0].reason


async def test_an_uncertain_firing_shows_the_fallback_reason_everywhere(bot, db: Database) -> None:
    """ルールの理由が空のときは、処置 API に渡したフォールバックの理由を発動記録・監査ログ・
    ログチャンネルの Embed・`/warn` の応答の **4 出力すべてで同じように**出す
    （実際の処置と違う「理由なし」にしない）。"""
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=555)
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=555)
    guild = _guild()
    channel = _log_channel(guild, 555)
    member = _member()
    _attach(guild, member)
    member.timeout = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=502), "Bad Gateway"))
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    # ルールの理由は空。処置 API にはフォールバックの理由を渡す。
    await warn_escalation.create_rule(
        db, guild_id=GUILD, threshold=1, action="timeout", duration_seconds=600, enabled=True
    )

    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    fallback = "警告の累積（1 回）"
    assert member.timeout.await_args.kwargs["reason"] == fallback, "処置 API にはフォールバックの理由"

    # `/warn` の応答（4 出力目): 結果不明でも、処置に使った理由を同じように出す。
    reply = ctx.send.await_args.kwargs["embed"].description
    assert "結果が不明" in reply
    assert f"理由: {fallback}" in reply
    assert "理由なし" not in reply

    # 発動記録: 結果不明で、処置に使った理由も残る。
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["uncertain"]
    assert fallback in firings[0].reason

    # 詳細監査ログ: 同じフォールバックの理由が残る。
    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? AND event_type = ? ORDER BY id DESC LIMIT 1",
        (GUILD, "warn_escalation"),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert fallback in row["detail"]
    assert "理由なし" not in row["detail"]

    # ログチャンネルの Embed: 同じフォールバックの理由を出す。
    embed = _uncertain_embed(channel)
    assert fallback in embed.description
    assert "理由なし" not in embed.description


async def test_an_action_before_the_call_fails_retryably_without_alarming(bot, db: Database) -> None:
    """処置 API を呼ぶ前の失敗（Bot 権限不足）は従来どおり「失敗」（自動でやり直す）。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild(me_permissions=discord.Permissions.none())
    member = _member()
    _attach(guild, member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)
    await cog.warn.callback(cog, _ctx(bot, guild, actor), member, "荒らし")
    firings = await warn_escalation.recent_firings(db, GUILD)
    assert [firing.status for firing in firings] == ["failed"], "権限不足は処置が飛んでいないのでやり直せる"


async def test_a_save_failure_is_reported_in_the_reply(bot, db: Database, monkeypatch) -> None:
    """発動の結果を保存できなくても、警告の成功表示は保ったまま応答に追記する。"""
    cog = bot.get_cog("Admin")
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    guild = _guild(me_permissions=discord.Permissions.none())
    member = _member()
    _attach(guild, member)
    actor = _member(member_id=9, position=40, permissions=discord.Permissions(manage_guild=True))
    await warn_escalation.create_rule(db, guild_id=GUILD, threshold=1, action="kick", enabled=True)

    async def boom(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError("DB が壊れた")

    monkeypatch.setattr(warn_escalation, "finish", boom)
    ctx = _ctx(bot, guild, actor)
    await cog.warn.callback(cog, ctx, member, "荒らし")
    description = ctx.send.await_args.kwargs["embed"].description
    assert ctx.send.await_args.kwargs["embed"].title == "警告を記録しました", "警告の記録そのものは壊さない"
    assert "自動処置に失敗しました" in description
    assert "発動の記録を保存できませんでした" in description, "保存できなかったことを応答に残す"
