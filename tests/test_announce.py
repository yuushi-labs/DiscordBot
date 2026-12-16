"""定期アナウンス（`services/announce.py`・`cogs/announce.py`）のテスト。

- 時刻の解釈（日本語・英語）とタイムゾーン（夏時間）の計算
- 保存・更新・削除・上限・重複した名前
- 同じ回を二度送らない冪等キー（`claim_slot`）
- Cog の送信（`AllowedMentions.none()`・送信回数・次回の繰り上げ）
"""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.announce import Announce
from services import announce as announce_service
from services.database import Database

ROOT = Path(__file__).resolve().parents[1]
GUILD = 111
CHANNEL = 555


# --------------------------------------------------------------------------- #
# 時刻の解釈
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("09:00", "daily 09:00"),
        ("daily 09:00", "daily 09:00"),
        ("毎日 09:00", "daily 09:00"),
        ("weekly mon 09:00", "weekly mon 09:00"),
        ("weekly 月 09:00", "weekly mon 09:00"),
        ("毎週月 09:00", "weekly mon 09:00"),
        ("毎週月曜日 09:00", "weekly mon 09:00"),
        ("毎週 金曜 18:30", "weekly fri 18:30"),
        ("毎日09:00", "daily 09:00"),
        ("毎週月曜09:00", "weekly mon 09:00"),
        ("daily09:00", "daily 09:00"),
        ("weeklymon09:00", "weekly mon 09:00"),
    ],
)
def test_parse_schedule_accepts_japanese_and_english(text: str, expected: str) -> None:
    assert announce_service.parse_schedule(text).text == expected


@pytest.mark.parametrize(
    "text",
    ["", "25:00", "9:0", "毎週 09:00", "daily mon 09:00", "毎日 月 09:00", "everyday 09:00", "毎週foo 09:00"],
)
def test_parse_schedule_rejects_invalid_values(text: str) -> None:
    with pytest.raises(ValueError):
        announce_service.parse_schedule(text)


def test_validate_timezone_accepts_iana_names_and_rejects_garbage() -> None:
    assert announce_service.validate_timezone("Asia/Tokyo") == "Asia/Tokyo"
    assert announce_service.validate_timezone("") == announce_service.DEFAULT_TIMEZONE
    with pytest.raises(ValueError, match="タイムゾーン"):
        announce_service.validate_timezone("Tokyo/Japan")


# --------------------------------------------------------------------------- #
# 次回の計算（タイムゾーン・夏時間）
# --------------------------------------------------------------------------- #
def test_next_run_at_daily_uses_the_configured_timezone() -> None:
    schedule = announce_service.parse_schedule("毎日 09:00")
    # 2026-12-14 23:00 UTC = 2026-12-15 08:00 JST → 次の 09:00 JST は 15 日 00:00 UTC。
    before = announce_service.next_run_at(schedule, "Asia/Tokyo", now=datetime(2026, 12, 14, 23, 0, tzinfo=UTC))
    assert before == "2026-12-15T00:00:00+00:00"
    # ちょうど 09:00 JST なら「今より後」なので翌日。
    after = announce_service.next_run_at(schedule, "Asia/Tokyo", now=datetime(2026, 12, 15, 0, 0, tzinfo=UTC))
    assert after == "2026-12-16T00:00:00+00:00"


def test_next_run_at_weekly_picks_the_next_weekday() -> None:
    schedule = announce_service.parse_schedule("毎週月曜 09:00")
    # 2026-12-15 は火曜日。次の月曜は 12-21（09:00 JST = 00:00 UTC）。
    assert (
        announce_service.next_run_at(schedule, "Asia/Tokyo", now=datetime(2026, 12, 15, 3, 0, tzinfo=UTC))
        == "2026-12-21T00:00:00+00:00"
    )
    # 月曜の 09:00 JST を過ぎていれば翌週。
    assert (
        announce_service.next_run_at(schedule, "Asia/Tokyo", now=datetime(2026, 12, 21, 0, 30, tzinfo=UTC))
        == "2026-12-28T00:00:00+00:00"
    )


def test_next_run_at_follows_daylight_saving_changes() -> None:
    """夏時間のある地域では、同じ「09:00」でも UTC の時刻が切り替わる。"""
    schedule = announce_service.parse_schedule("毎日 09:00")
    # 2027-03-14 がアメリカの夏時間の開始（EST → EDT）。
    before_switch = announce_service.next_run_at(
        schedule, "America/New_York", now=datetime(2027, 3, 13, 12, 0, tzinfo=UTC)
    )
    assert before_switch == "2027-03-13T14:00:00+00:00"  # 09:00 EST
    after_switch = announce_service.next_run_at(
        schedule, "America/New_York", now=datetime(2027, 3, 14, 0, 0, tzinfo=UTC)
    )
    assert after_switch == "2027-03-14T13:00:00+00:00"  # 09:00 EDT


def test_slot_key_returns_the_current_occurrence_and_the_next_one() -> None:
    schedule = announce_service.parse_schedule("毎日 09:00")
    slot, next_at = announce_service.slot_key(schedule, "Asia/Tokyo", now=datetime(2026, 12, 15, 3, 0, tzinfo=UTC))
    # キーはその回の実際の時刻（UTC）。ローカル時刻だけだと、タイムゾーンを変えたときに
    # 別の回が同じキーになってしまう。
    assert slot == "2026-12-15T00:00:00+00:00"
    assert next_at == "2026-12-16T00:00:00+00:00"
    # 予定時刻の直後でも、その回のキーは同じ（二重送信を防ぐ）。
    same_slot, _ = announce_service.slot_key(schedule, "Asia/Tokyo", now=datetime(2026, 12, 15, 3, 5, tzinfo=UTC))
    assert same_slot == slot
    # タイムゾーンを変えると、同じローカル時刻（09:00）でも別の回として区別される
    # （日本時間の 09:00 = 00:00 UTC と、UTC の 09:00 は別の回）。
    other = announce_service.parse_schedule("毎日 09:00")
    utc_slot, utc_next = announce_service.slot_key(other, "UTC", now=datetime(2026, 12, 15, 3, 0, tzinfo=UTC))
    assert utc_slot == "2026-12-14T09:00:00+00:00" and utc_slot != slot
    assert utc_next == "2026-12-15T09:00:00+00:00"


# --------------------------------------------------------------------------- #
# 保存・更新・削除
# --------------------------------------------------------------------------- #
async def test_create_defaults_to_disabled(db: Database) -> None:
    item = await announce_service.create(
        db,
        guild_id=GUILD,
        name="朝のあいさつ",
        channel_id=CHANNEL,
        when="毎日 09:00",
        content="おはようございます！",
        timezone="Asia/Tokyo",
    )
    assert item.enabled is False
    assert item.next_run_at is None
    assert item.schedule == "daily 09:00"
    assert item.timezone == "Asia/Tokyo"
    assert item.sent_count == 0


async def test_create_enabled_sets_the_next_run(db: Database) -> None:
    item = await announce_service.create(
        db,
        guild_id=GUILD,
        name="週次",
        channel_id=CHANNEL,
        when="毎週金曜 18:30",
        content="今週のお知らせ",
        enabled=True,
    )
    assert item.enabled is True
    assert item.next_run_at is not None
    assert item.parsed_schedule.weekday == 4


async def test_create_rejects_duplicate_names_and_invalid_input(db: Database) -> None:
    await announce_service.create(
        db, guild_id=GUILD, name="same", channel_id=CHANNEL, when="毎日 09:00", content="本文"
    )
    with pytest.raises(ValueError, match="すでにあります"):
        await announce_service.create(
            db, guild_id=GUILD, name="same", channel_id=CHANNEL, when="毎日 10:00", content="本文"
        )
    with pytest.raises(ValueError, match="本文"):
        await announce_service.create(
            db, guild_id=GUILD, name="empty", channel_id=CHANNEL, when="毎日 09:00", content=""
        )
    with pytest.raises(ValueError, match="タイムゾーン"):
        await announce_service.create(
            db,
            guild_id=GUILD,
            name="zone",
            channel_id=CHANNEL,
            when="毎日 09:00",
            content="本文",
            timezone="Nowhere/Land",
        )


async def test_create_is_limited_per_guild(db: Database) -> None:
    for index in range(announce_service.MAX_ANNOUNCEMENTS_PER_GUILD):
        await announce_service.create(
            db, guild_id=GUILD, name=f"n{index}", channel_id=CHANNEL, when="毎日 09:00", content="本文"
        )
    with pytest.raises(ValueError, match="までです"):
        await announce_service.create(
            db, guild_id=GUILD, name="over", channel_id=CHANNEL, when="毎日 09:00", content="本文"
        )


async def test_update_changes_only_the_given_fields_and_reports_changes(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    updated, changes = await announce_service.update(
        db, GUILD, item.id, content="新しい本文", title="見出し", enabled=False
    )
    assert updated.content == "新しい本文"
    assert updated.title == "見出し"
    assert updated.name == "name"  # 名前は変えない
    assert updated.schedule == "daily 09:00"
    assert updated.enabled is False and updated.next_run_at is None
    assert set(changes) == {"content", "title", "enabled"}


async def test_update_keeps_the_next_run_when_only_the_content_changes(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    before = item.next_run_at
    updated, changes = await announce_service.update(db, GUILD, item.id, content="別の本文")
    assert updated.next_run_at == before, "本文だけの変更で次の回を今からずらさない"
    assert set(changes) == {"content"}


async def test_update_rejects_duplicate_renames(db: Database) -> None:
    await announce_service.create(db, guild_id=GUILD, name="a", channel_id=CHANNEL, when="毎日 09:00", content="本文")
    other = await announce_service.create(
        db, guild_id=GUILD, name="b", channel_id=CHANNEL, when="毎日 09:00", content="本文"
    )
    with pytest.raises(ValueError, match="すでにあります"):
        await announce_service.update(db, GUILD, other.id, name="a")


async def test_delete_removes_only_the_target_guild(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文"
    )
    assert await announce_service.delete(db, GUILD + 1, item.id) is False
    assert await announce_service.delete(db, GUILD, item.id) is True
    assert await announce_service.get(db, GUILD, item.id) is None


# --------------------------------------------------------------------------- #
# 冪等キー（同じ回を二度送らない）
# --------------------------------------------------------------------------- #
async def test_claim_slot_allows_one_send_per_occurrence(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    assert (
        await announce_service.claim_slot(db, item.id, slot="2026-12-15T09:00", next_at="2026-12-16T00:00:00+00:00")
        is True
    )
    assert (
        await announce_service.claim_slot(db, item.id, slot="2026-12-15T09:00", next_at="2026-12-16T00:00:00+00:00")
        is False
    ), "同じ回は二度確保できない"
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.sent_count == 0, "確保しただけでは送信回数に数えない"
    assert stored.last_sent_at is None
    assert stored.next_run_at == "2026-12-16T00:00:00+00:00"
    assert await announce_service.mark_sent(db, item.id, slot="2026-12-15T09:00") is True
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None and stored.sent_count == 1 and stored.last_sent_at is not None
    # 同じ回をもう一度記録しても二重に数えない（`last_sent_slot` が同じなら冪等）。
    assert await announce_service.mark_sent(db, item.id, slot="2026-12-15T09:00") is False
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None and stored.sent_count == 1, "同じ回は 1 回しか数えない"
    assert stored.last_sent_slot == "2026-12-15T09:00"
    assert await announce_service.mark_sent(db, item.id, slot="2026-12-14T09:00") is False
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None and stored.sent_count == 1, "確保していない回は数えない"
    # 次の回は確保でき、その回の記録は 1 回だけ増える。
    assert (
        await announce_service.claim_slot(db, item.id, slot="2026-12-16T09:00", next_at="2026-12-17T00:00:00+00:00")
        is True
    )
    assert await announce_service.mark_sent(db, item.id, slot="2026-12-16T09:00") is True
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None and stored.sent_count == 2, "回ごとの記録は 1 回ずつ増える"
    assert stored.last_sent_slot == "2026-12-16T09:00"


async def test_claim_slot_refuses_disabled_or_changed_rows(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    # 画面（一覧）を読んだあとに OFF にされた。
    await announce_service.update(db, GUILD, item.id, enabled=False)
    assert (
        await announce_service.claim_slot(db, item.id, slot="2026-12-15T09:00", next_at="2026-12-16T00:00:00+00:00")
        is False
    )
    # ON に戻しても、読んだときの次回時刻と違えば確保しない（時刻を変えた後に古い回を送らない）。
    await announce_service.update(db, GUILD, item.id, enabled=True)
    current = await announce_service.get(db, GUILD, item.id)
    assert current is not None
    assert (
        await announce_service.claim_slot(
            db,
            item.id,
            slot="2026-12-15T09:00",
            next_at="2026-12-16T00:00:00+00:00",
            expected_next_at="2020-01-01T00:00:00+00:00",
        )
        is False
    )
    assert (
        await announce_service.claim_slot(
            db,
            item.id,
            slot="2026-12-15T09:00",
            next_at="2026-12-16T00:00:00+00:00",
            expected_next_at=current.next_run_at,
        )
        is True
    )


async def test_slot_key_looks_back_to_the_last_weekly_slot(db: Database) -> None:
    """停止で水曜日に遅れた月曜の回を、翌週の月曜の枠として消費しない。"""
    schedule = announce_service.parse_schedule("毎週月曜 09:00")
    # 2026-12-16 は水曜日。直近の月曜は 12-14。
    slot, next_at = announce_service.slot_key(schedule, "Asia/Tokyo", now=datetime(2026, 12, 16, 3, 0, tzinfo=UTC))
    assert slot == "2026-12-14T00:00:00+00:00"
    assert next_at == "2026-12-21T00:00:00+00:00"


async def test_mark_error_records_the_reason_without_touching_the_next_run(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    current = await announce_service.get(db, GUILD, item.id)
    assert current is not None and current.next_run_at is not None
    assert (
        await announce_service.mark_error(
            db, item.id, "権限がありません\n2 行目", next_at=current.next_run_at, slot="slot"
        )
        is False
    ), "確保していない回（slot 違い）は記録しない"
    assert (
        await announce_service.mark_error(db, item.id, "権限がありません\n2 行目", next_at=current.next_run_at) is True
    )
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.last_error == "権限がありません 2 行目"
    assert stored.next_run_at == current.next_run_at


async def test_mark_error_does_not_overwrite_a_newer_schedule(db: Database) -> None:
    """送信待ちの間に時刻を変えたら、古い送信の失敗で新しい次回を書き戻さない。"""
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    claimed = await announce_service.get(db, GUILD, item.id)
    assert claimed is not None and claimed.next_run_at is not None
    await announce_service.claim_slot(
        db, item.id, slot="2026-12-15T09:00", next_at=claimed.next_run_at, expected_next_at=claimed.next_run_at
    )
    await announce_service.update(db, GUILD, item.id, when="毎日 18:00")
    latest = await announce_service.get(db, GUILD, item.id)
    assert latest is not None and latest.next_run_at != claimed.next_run_at
    assert (
        await announce_service.mark_error(
            db, item.id, "古い送信の失敗", next_at=claimed.next_run_at, slot="2026-12-15T09:00"
        )
        is False
    )
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.next_run_at == latest.next_run_at, "新しい次回を古い値で上書きしない"
    assert stored.last_error == ""


async def test_due_returns_only_enabled_rows_that_are_past_due(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="due", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    await db.write(
        "UPDATE announcements SET next_run_at = ? WHERE id = ?",
        ((datetime.now(UTC) - timedelta(minutes=1)).isoformat(), item.id),
    )
    due = await announce_service.due(db)
    assert [row.id for row in due] == [item.id]
    readonly = await announce_service.create(
        db, guild_id=GUILD, name="off", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=False
    )
    await db.write(
        "UPDATE announcements SET next_run_at = ? WHERE id = ?",
        ((datetime.now(UTC) - timedelta(minutes=1)).isoformat(), readonly.id),
    )
    assert [row.id for row in await announce_service.due(db)] == [item.id], "OFF は送らない"


# --------------------------------------------------------------------------- #
# Cog（送信・メンション無効化・二重送信の防止）
# --------------------------------------------------------------------------- #
def _fake_channel() -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL
    channel.name = "announce"
    channel.mention = f"<#{CHANNEL}>"
    channel.guild.id = GUILD
    channel.guild.me = MagicMock(spec=discord.Member)
    channel.guild.me.id = 500
    permissions = MagicMock()
    permissions.send_messages = True
    permissions.embed_links = True
    channel.permissions_for.return_value = permissions
    channel.send = AsyncMock()
    return channel


async def test_deliver_sends_once_and_advances_the_schedule(bot, db: Database, monkeypatch) -> None:
    cog: Announce = bot.get_cog("Announce")
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    channel = _fake_channel()
    monkeypatch.setattr(bot, "get_channel", lambda _channel_id: channel)
    # 「今回の回」を決める計算を固定する（実時刻に依存させない。日をまたぐと落ちるため）。
    fixed_now = datetime(2026, 12, 14, 0, 0, 30, tzinfo=UTC)
    monkeypatch.setattr(announce_service, "now_utc", lambda: fixed_now)

    assert await cog.deliver(item) is True
    channel.send.assert_awaited_once()
    kwargs = channel.send.await_args.kwargs
    mentions = kwargs["allowed_mentions"]
    assert not mentions.everyone and not mentions.roles and not mentions.users
    assert kwargs["embed"].description == "本文"

    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.sent_count == 1
    assert stored.last_slot
    # 毎日 09:00（Asia/Tokyo）の回を記録する（日付は固定した時刻で決まるので時刻だけを確かめる）。
    slot = datetime.fromisoformat(stored.last_slot)
    assert (slot.hour, slot.minute, slot.second) == (0, 0, 0), "JST 09:00 = UTC 00:00 の回"
    # 実時計と比べると、固定した回から 2 日経ったところで落ちる。基準も固定した時刻にする。
    assert abs((fixed_now - slot).total_seconds()) < 2 * 86400
    assert stored.last_sent_at is not None
    assert stored.next_run_at is not None and stored.next_run_at > fixed_now.isoformat()

    # 同じ回をもう一度処理しても送らない（再起動・ループの重複でも二重投稿しない）。
    assert await cog.deliver(stored) is False
    channel.send.assert_awaited_once()


async def test_deliver_records_an_error_when_the_channel_is_missing(bot, db: Database, monkeypatch) -> None:
    cog: Announce = bot.get_cog("Announce")
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    monkeypatch.setattr(bot, "get_channel", lambda _channel_id: None)

    async def missing(_channel_id: int):
        raise discord.NotFound(MagicMock(status=404), "unknown channel")

    monkeypatch.setattr(bot, "fetch_channel", missing)
    assert await cog.deliver(item) is False
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert "見つかりません" in stored.last_error
    assert stored.next_run_at is not None, "失敗しても次の回へ進め、連投しない"
    assert stored.sent_count == 0 and stored.last_sent_at is None, "送れていない回を送信済みにしない"


def test_announce_cog_always_sends_with_allowed_mentions_none() -> None:
    tree = ast.parse((ROOT / "cogs" / "announce.py").read_text(encoding="utf-8"))

    def name_of(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{name_of(node.value)}.{node.attr}"
        return ""

    sends = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "send"
    ]
    assert sends, "cogs/announce.py に送信処理が見つかりません"
    for call in sends:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
        mentions = keywords.get("allowed_mentions")
        assert mentions is not None, f"allowed_mentions がない送信: 行 {call.lineno}"
        assert isinstance(mentions, ast.Call)
        assert name_of(mentions.func) == "discord.AllowedMentions.none", f"行 {call.lineno}"


def test_announce_custom_ids_are_documented() -> None:
    source = (ROOT / "cogs" / "announce.py").read_text(encoding="utf-8")
    catalog = (ROOT / "cogs" / "README.md").read_text(encoding="utf-8")
    for custom_id in set(re.findall(r'custom_id="([^"]+)"', source)):
        assert f"`{custom_id}`" in catalog, custom_id


# --------------------------------------------------------------------------- #
# 設定の世代（revision）と、確認〜送信の間に入った変更
# --------------------------------------------------------------------------- #
async def test_update_bumps_the_revision_only_when_a_setting_changes(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    assert item.revision == 1
    # 何も変わらない保存では世代を進めない（次回も動かさない）。
    same, changes = await announce_service.update(db, GUILD, item.id, content="本文")
    assert changes == {}
    assert same.revision == 1 and same.next_run_at == item.next_run_at
    # 本文・見出し・名前だけの編集でも世代は進む（next_run_at は変えない）。
    edited, changes = await announce_service.update(db, GUILD, item.id, title="新しい見出し")
    assert changes["title"] == {"old": "", "new": "新しい見出し"}
    assert edited.revision == 2
    assert edited.next_run_at == item.next_run_at, "見出しだけの編集で次の回をずらさない"
    toggled, changes = await announce_service.update(db, GUILD, item.id, enabled=True)
    assert changes == {}, "同じ値への ON は変更ではない"
    assert toggled.revision == 2


async def test_claim_slot_refuses_a_stale_revision(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    await announce_service.update(db, GUILD, item.id, title="新しい見出し")
    assert (
        await announce_service.claim_slot(
            db,
            item.id,
            slot="2026-12-15T09:00",
            next_at="2026-12-16T00:00:00+00:00",
            expected_next_at=item.next_run_at,
            expected_revision=item.revision,
        )
        is False
    ), "読んだあとに設定が変わっていたら確保しない"
    latest = await announce_service.get(db, GUILD, item.id)
    assert latest is not None
    assert (
        await announce_service.claim_slot(
            db,
            latest.id,
            slot="2026-12-15T09:00",
            next_at="2026-12-16T00:00:00+00:00",
            expected_next_at=latest.next_run_at,
            expected_revision=latest.revision,
        )
        is True
    )


async def test_mark_error_keeps_the_new_config_after_a_title_only_edit(db: Database) -> None:
    """`next_run_at` を変えない編集のあとに、古い送信の失敗が新しい状態を上書きしない。"""
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    claim = await announce_service.get(db, GUILD, item.id)
    assert claim is not None and claim.next_run_at is not None
    assert (
        await announce_service.claim_slot(
            db,
            claim.id,
            slot="2026-12-15T09:00",
            next_at=claim.next_run_at,
            expected_next_at=claim.next_run_at,
            expected_revision=claim.revision,
        )
        is True
    )
    # 送信を待っている間に見出しと名前だけを変えた（next_run_at も last_slot も同じ）。
    await announce_service.update(db, GUILD, item.id, title="新しい見出し", name="新しい名前")
    latest = await announce_service.get(db, GUILD, item.id)
    assert latest is not None
    assert latest.next_run_at == claim.next_run_at and latest.last_slot == "2026-12-15T09:00"
    assert (
        await announce_service.mark_error(
            db,
            item.id,
            "古い送信の失敗",
            next_at=claim.next_run_at,
            slot="2026-12-15T09:00",
            revision=claim.revision,
        )
        is False
    ), "同じ next_run_at / last_slot でも、設定の世代が違えば記録しない"
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.last_error == ""
    assert stored.title == "新しい見出し"
    # 世代を揃えれば記録できる（条件そのものは緩めていない）。
    assert (
        await announce_service.mark_error(
            db,
            item.id,
            "送信の失敗",
            next_at=latest.next_run_at,
            slot="2026-12-15T09:00",
            revision=latest.revision,
        )
        is True
    )


async def test_mark_sent_does_not_count_a_stale_send_after_an_edit(db: Database) -> None:
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    claim = await announce_service.get(db, GUILD, item.id)
    assert claim is not None and claim.next_run_at is not None
    assert (
        await announce_service.claim_slot(
            db,
            claim.id,
            slot="2026-12-15T09:00",
            next_at=claim.next_run_at,
            expected_next_at=claim.next_run_at,
            expected_revision=claim.revision,
        )
        is True
    )
    await announce_service.update(db, GUILD, item.id, content="新しい本文")
    assert await announce_service.mark_sent(db, item.id, slot="2026-12-15T09:00", revision=claim.revision) is False, (
        "編集前の世代の送信記録は残さない"
    )
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None and stored.sent_count == 0 and stored.last_sent_slot is None


async def test_deliver_sends_the_title_edited_between_the_check_and_the_send(bot, db: Database, monkeypatch) -> None:
    """権限の確認から送信までの間の見出し・名前の編集も、最新の内容で送る。"""
    cog: Announce = bot.get_cog("Announce")
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    channel = _fake_channel()
    monkeypatch.setattr(bot, "get_channel", lambda _channel_id: channel)
    original = cog._resolve_channel

    async def resolve_then_edit(channel_id: int):
        # 確保・最新行の確認のあと、`channel.send()` の直前に入る編集を再現する。
        await announce_service.update(db, GUILD, item.id, title="新しい見出し", name="新しい名前")
        return await original(channel_id)

    monkeypatch.setattr(cog, "_resolve_channel", resolve_then_edit)

    assert await cog.deliver(item) is True
    channel.send.assert_awaited_once()
    assert channel.send.await_args.kwargs["embed"].title == "新しい見出し"
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.last_slot is not None, "送った回は確保済み"
    # 送ったのは編集後の内容なので、送信の記録も編集後の世代に対して行う。
    assert stored.sent_count == 1
    assert stored.last_sent_slot == stored.last_slot


async def test_deliver_skips_when_disabled_right_before_the_send(bot, db: Database, monkeypatch) -> None:
    """確認と送信の間に OFF にされたら送らない（エラーも新しい設定に書かない）。"""
    cog: Announce = bot.get_cog("Announce")
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    channel = _fake_channel()
    monkeypatch.setattr(bot, "get_channel", lambda _channel_id: channel)
    original = cog._resolve_channel

    async def resolve_then_disable(channel_id: int):
        await announce_service.update(db, GUILD, item.id, enabled=False)
        return await original(channel_id)

    monkeypatch.setattr(cog, "_resolve_channel", resolve_then_disable)

    assert await cog.deliver(item) is False
    channel.send.assert_not_awaited()
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.enabled is False
    assert stored.last_error == ""


async def test_deliver_completes_a_send_already_started_when_turned_off(bot, db: Database, monkeypatch) -> None:
    """送信を始めた後に OFF にされても、その 1 件は送り切る（取り消せない。SPEC 9.21）。

    直前のテストは「確認と `channel.send()` の間」に OFF にされた場合（送らない）だが、
    `channel.send()` に入った後は取り消す手段がない。ここでは送信そのもの
    （`channel.send` のゲート）の中で OFF にして、**送信開始後**の変更では 1 件が
    送り切られることを決定的に確かめる。
    """
    cog: Announce = bot.get_cog("Announce")
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    channel = _fake_channel()
    monkeypatch.setattr(bot, "get_channel", lambda _channel_id: channel)
    state: dict[str, object] = {}

    async def send_then_turn_off(*_args, **_kwargs) -> MagicMock:
        # 最終の `get()` はもう通っている（送信は始まっている）。ここでの OFF は
        # 送信を取り消せない。
        after, _changes = await announce_service.update(db, GUILD, item.id, enabled=False)
        state["enabled"] = after.enabled
        state["revision"] = after.revision
        return MagicMock(spec=discord.Message)

    channel.send = AsyncMock(side_effect=send_then_turn_off)

    assert await cog.deliver(item) is True, "送信を始めた後の OFF で、その 1 件を失敗にしない"
    channel.send.assert_awaited_once()
    assert state == {"enabled": False, "revision": 2}, "送信中に OFF が入った（前提の確認）"
    assert channel.send.await_args.kwargs["embed"].description == "本文"

    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.enabled is False
    assert stored.last_slot is not None, "送り切った回は確保済み（二重投稿しない）"
    # 送信の記録は「実際に送った内容の世代」に付ける。送信中に設定が変わったので、
    # 新しい設定の行は送信済みにしない（世代が違う古い送信の結果を書き込まない）。
    assert stored.sent_count == 0 and stored.last_sent_slot is None
    assert stored.next_run_at is None

    # ON に戻しても、送り切った回を送り直さない（確保した回は消費済み）。
    await announce_service.update(db, GUILD, item.id, enabled=True)
    reenabled = await announce_service.get(db, GUILD, item.id)
    assert reenabled is not None and reenabled.last_slot == stored.last_slot
    assert (
        await announce_service.claim_slot(
            db, item.id, slot=stored.last_slot, next_at=stored.last_slot, expected_revision=reenabled.revision
        )
        is False
    ), "送り切った回は、もう一度確保できない"
    channel.send.assert_awaited_once()


async def test_weekly_schedule_accepts_partially_spaced_forms() -> None:
    """`weekly mon09:00` / `毎週 月曜09:00` のように区切りが一部だけでも受ける。"""
    for text in ("weekly mon09:00", "毎週 月曜09:00", "weeklymon09:00", "毎週月曜09:00", "weekly mon 09:00"):
        assert announce_service.parse_schedule(text).text == "weekly mon 09:00", text
    for text in ("daily09:00", "毎日 09:00", "毎日09:00", "daily 09:00"):
        assert announce_service.parse_schedule(text).text == "daily 09:00", text


async def test_timezone_change_does_not_block_the_next_occurrence(db: Database, monkeypatch) -> None:
    """日本時間の回を送ったあとに UTC へ変えても、次の回（09:00 UTC）を送れる。

    `update()` は時刻・タイムゾーンの変更で次回をそのときの実時刻から計算し直す（本番の
    挙動）ので、実時刻がその日の 09:00 UTC を過ぎると期待値が翌日になる。テストが壁時計に
    依存して落ちないよう、`next_run_at()` の既定の時刻だけを「日本時間 09:00 の回（00:00 UTC）を
    送った直後」に固定する（明示の `now` を渡す呼び出しは今までどおり）。
    """
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    schedule = item.parsed_schedule
    after_slot = datetime(2026, 12, 15, 0, 0, 30, tzinfo=UTC)
    # 2026-12-15 00:00 UTC（日本時間 09:00）の回を確保して送る。
    slot, next_at = announce_service.slot_key(schedule, item.timezone, now=after_slot)
    assert slot == "2026-12-15T00:00:00+00:00"
    assert await announce_service.claim_slot(db, item.id, slot=slot, next_at=next_at, expected_revision=item.revision)
    assert await announce_service.mark_sent(db, item.id, slot=slot, revision=item.revision)

    original_next_run_at = announce_service.next_run_at

    def _next_run_at_right_after_the_slot(
        schedule: announce_service.Schedule, timezone: str, *, now: datetime | None = None
    ) -> str:
        return original_next_run_at(schedule, timezone, now=now or after_slot)

    monkeypatch.setattr(announce_service, "next_run_at", _next_run_at_right_after_the_slot)

    # 同じ日のうちにタイムゾーンを UTC へ変える（次の回は 09:00 UTC）。
    edited, _ = await announce_service.update(db, GUILD, item.id, timezone="UTC")
    assert edited.next_run_at == "2026-12-15T09:00:00+00:00"
    next_slot, next_next = announce_service.slot_key(
        edited.parsed_schedule, edited.timezone, now=datetime(2026, 12, 15, 9, 0, 30, tzinfo=UTC)
    )
    assert next_slot == "2026-12-15T09:00:00+00:00" and next_slot != slot, "別の回として区別する"
    assert (
        await announce_service.claim_slot(
            db,
            item.id,
            slot=next_slot,
            next_at=next_next,
            expected_next_at=edited.next_run_at,
            expected_revision=edited.revision,
        )
        is True
    ), "タイムゾーンを変えた後も、次の回を取りこぼさずに送れる"
    due = await announce_service.due(db, now=datetime(2026, 12, 15, 9, 1, tzinfo=UTC))
    assert due == [], "確保した回が取得対象に残り続けない"


async def test_update_refuses_a_stale_revision(db: Database) -> None:
    """読んだときの世代と違えば保存しない（古い画面で先の変更を上書きしない）。"""
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    await announce_service.update(db, GUILD, item.id, when="毎日 18:00")
    with pytest.raises(announce_service.AnnounceError, match="変更されました"):
        await announce_service.update(db, GUILD, item.id, title="古い画面の見出し", expected_revision=item.revision)
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.schedule == "daily 18:00" and stored.title == "", "先に保存された変更を残す"
    latest, changes = await announce_service.update(
        db, GUILD, item.id, title="新しい見出し", expected_revision=stored.revision
    )
    assert changes["title"]["new"] == "新しい見出し"
    assert latest.title == "新しい見出し"


async def test_deliver_skips_when_the_channel_changes_before_the_check(bot, db: Database, monkeypatch) -> None:
    """確保したあとに投稿先が変わっていたら、その回は見送る（送信直前の判定と揃える）。"""
    cog: Announce = bot.get_cog("Announce")
    item = await announce_service.create(
        db, guild_id=GUILD, name="name", channel_id=CHANNEL, when="毎日 09:00", content="本文", enabled=True
    )
    channel = _fake_channel()
    monkeypatch.setattr(bot, "get_channel", lambda _channel_id: channel)
    original_claim = announce_service.claim_slot

    async def claim_then_move(*args, **kwargs):
        claimed = await original_claim(*args, **kwargs)
        if claimed:
            await announce_service.update(db, GUILD, item.id, channel_id=CHANNEL + 1)
        return claimed

    monkeypatch.setattr(announce_service, "claim_slot", claim_then_move)

    assert await cog.deliver(item) is False
    channel.send.assert_not_awaited()
    stored = await announce_service.get(db, GUILD, item.id)
    assert stored is not None
    assert stored.channel_id == CHANNEL + 1
    assert stored.last_error == "", "投稿先が変わっただけならエラーにしない"
