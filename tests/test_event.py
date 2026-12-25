from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from services import event as event_service

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _future(minutes: int = 60) -> str:
    """`NOW` から `minutes` 分後（UTC）の開始日時を作る。"""
    return (NOW + timedelta(minutes=minutes)).isoformat()


async def _enable(db, guild_id: int = 2, **kwargs) -> event_service.EventSettings:
    settings, _ = await event_service.save_settings(db, guild_id, enabled=True, **kwargs)
    return settings


async def _create(db, **overrides) -> event_service.Event:
    params = {
        "guild_id": 2,
        "channel_id": 3,
        "message_id": 10,
        "host_id": 4,
        "title": "映画の同時視聴",
        "starts_at": _future(60),
        "now": NOW,
    }
    params.update(overrides)
    return await event_service.create_event(db, **params)


async def test_settings_default_off_and_save_revision(db):
    settings = await event_service.get_settings(db, 2)
    assert settings.enabled is False
    assert settings.reminder_minutes == event_service.DEFAULT_REMINDER_MINUTES
    assert settings.timezone == "Asia/Tokyo"
    assert settings.revision == 0

    saved, changes = await event_service.save_settings(
        db, 2, enabled=True, reminder_minutes=30, timezone="Asia/Tokyo", updated_by=99
    )
    assert saved.enabled is True
    assert saved.reminder_minutes == 30
    assert saved.revision == 1
    assert saved.updated_by == 99
    assert set(changes) == {"enabled", "reminder_minutes"}

    # 同じ内容なら変化なしで revision も進まない。
    same, no_changes = await event_service.save_settings(db, 2, enabled=True, reminder_minutes=30)
    assert no_changes == {}
    assert same.revision == 1

    # 古い revision での保存は拒否される（楽観ロック）。
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, reminder_minutes=10, expected_revision=0)
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, reminder_minutes=10, expected_revision="x")


async def test_settings_validation(db):
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, enabled="yes")  # type: ignore[arg-type]
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, reminder_minutes=-1)
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, reminder_minutes=2000)
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, reminder_minutes=True)  # type: ignore[arg-type]
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, timezone="Mars/Olympus")
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, timezone="")


def test_cleaners_validate_inputs():
    assert event_service.clean_title("  映画  ") == "映画"
    assert event_service.clean_description("") == ""
    assert event_service.clean_description("a\r\nb") == "a\nb"
    assert event_service.clean_capacity(None) == 0
    assert event_service.clean_capacity("") == 0
    assert event_service.clean_capacity("１０") == 10
    assert event_service.clean_reminder_minutes("15") == 15
    assert event_service.clean_reminder_minutes("") == 0

    for bad in ("", "   "):
        with pytest.raises(event_service.EventError):
            event_service.clean_title(bad)
    with pytest.raises(event_service.EventError):
        event_service.clean_title("あ" * (event_service.MAX_TITLE + 1))
    with pytest.raises(event_service.EventError):
        event_service.clean_title("改行\nあり")
    with pytest.raises(event_service.EventError):
        event_service.clean_description("x" * (event_service.MAX_DESCRIPTION + 1))
    with pytest.raises(event_service.EventError):
        event_service.clean_description("制御\x00文字")
    with pytest.raises(event_service.EventError):
        event_service.clean_capacity(101)
    with pytest.raises(event_service.EventError):
        event_service.clean_capacity(-1)
    with pytest.raises(event_service.EventError):
        event_service.clean_capacity("abc")
    with pytest.raises(event_service.EventError):
        event_service.clean_capacity(True)
    with pytest.raises(event_service.EventError):
        event_service.clean_reminder_minutes(1441)
    with pytest.raises(event_service.EventError):
        event_service.clean_reminder_minutes(False)
    with pytest.raises(event_service.EventError):
        event_service.clean_reminder_minutes("x")


def test_parse_starts_at_accepts_jst_and_offsets():
    # オフセット無しは Asia/Tokyo で解釈する。
    parsed = event_service.parse_starts_at("2026-12-26 21:00", timezone="Asia/Tokyo", now=NOW)
    assert parsed == "2026-12-26T12:00:00+00:00"
    # スラッシュ・全角・Z 付きも受け付ける。
    assert event_service.parse_starts_at("2026/12/26 21:00", timezone="Asia/Tokyo", now=NOW) == parsed
    assert event_service.parse_starts_at("２０２６－１２－２６　２１：００", timezone="Asia/Tokyo", now=NOW) == parsed
    assert event_service.parse_starts_at("2026-12-26T12:00:00Z", now=NOW) == parsed
    assert event_service.parse_starts_at("2026-12-26T21:00:00+09:00", now=NOW) == parsed
    # 別のタイムゾーンならその時刻で解釈する。
    assert event_service.parse_starts_at("2026-12-26 07:00", timezone="America/New_York", now=NOW) == parsed
    # タイムゾーンが壊れていても既定（Asia/Tokyo）に戻って落ちない。
    assert event_service.parse_starts_at("2026-12-26 21:00", timezone="Not/AZone", now=NOW) == parsed


def test_parse_starts_at_rejects_bad_values():
    with pytest.raises(event_service.EventError):
        event_service.parse_starts_at("", now=NOW)
    with pytest.raises(event_service.EventError):
        event_service.parse_starts_at("明日の夜", now=NOW)
    with pytest.raises(event_service.EventError):
        event_service.parse_starts_at("2026-12-25 12:00", timezone="Asia/Tokyo", now=NOW)
    with pytest.raises(event_service.EventError):
        event_service.parse_starts_at("2028-01-01 00:00", timezone="Asia/Tokyo", now=NOW)


async def test_create_event_requires_opt_in_and_respects_limits(db):
    with pytest.raises(event_service.EventError):
        await _create(db)
    await _enable(db)
    created = await _create(db)
    assert created.status == event_service.STATUS_OPEN
    assert created.capacity == 0
    assert created.reminder_minutes == 15
    assert created.revision == 1
    assert created.description == ""

    # 同じメッセージ ID は一意。
    with pytest.raises(sqlite3.IntegrityError):
        await _create(db, title="別イベント")

    # 1 ホストの同時開催は 5 件まで。
    for index in range(4):
        await _create(db, message_id=20 + index, title=f"イベント{index}")
    with pytest.raises(event_service.EventError):
        await _create(db, message_id=99, title="多すぎ")
    # 別のホストは作れる（ギルド上限 25 まで）。
    others = 0
    for index in range(20):
        try:
            await _create(db, message_id=100 + index, host_id=50 + index, title=f"他{index}")
            others += 1
        except event_service.EventError:
            break
    assert others == 20
    assert await event_service.count_active(db, 2) == 25
    with pytest.raises(event_service.EventError):
        await _create(db, message_id=999, host_id=999, title="ギルド上限")


async def test_create_event_uses_guild_defaults_and_validates(db):
    await _enable(db, reminder_minutes=20)
    created = await _create(db, capacity=3, description="説明", starts_at="2026-12-25 22:00")
    assert created.reminder_minutes == 20
    assert created.capacity == 3
    assert created.starts_at == "2026-12-25T13:00:00+00:00"
    override = await _create(db, message_id=11, reminder_minutes=0)
    assert override.reminder_minutes == 0
    with pytest.raises(event_service.EventError):
        await _create(db, message_id=12, title="")
    with pytest.raises(event_service.EventError):
        await _create(db, message_id=12, starts_at="invalid")


async def test_rsvp_going_maybe_and_cancel(db):
    await _enable(db)
    event = await _create(db, capacity=2, message_id=None)

    first = await event_service.set_rsvp(db, event.id, 10, "going", now=NOW)
    assert first.code == event_service.RESULT_OK and first.state == "going"
    assert first.counts.going == 1
    again = await event_service.set_rsvp(db, event.id, 10, "going", now=NOW)
    assert again.code == event_service.RESULT_ALREADY
    maybe = await event_service.set_rsvp(db, event.id, 11, "maybe", now=NOW)
    assert maybe.state == "maybe" and maybe.counts.maybe == 1
    # 仮参加から参加への変更は枠を使う。
    changed = await event_service.set_rsvp(db, event.id, 11, "going", now=NOW)
    assert changed.state == "going" and changed.counts.going == 2

    # 3 人目はキャンセル待ち（順番 1 番目）。
    wait = await event_service.set_rsvp(db, event.id, 12, "going", now=NOW)
    assert wait.state == "waitlist" and wait.position == 1
    wait2 = await event_service.set_rsvp(db, event.id, 13, "going", now=NOW)
    assert wait2.state == "waitlist" and wait2.position == 2

    # 参加者が取り消すと、キャンセル待ちのいちばん古い人が繰り上がる。
    left = await event_service.set_rsvp(db, event.id, 10, "cancel", now=NOW)
    assert left.code == event_service.RESULT_LEFT
    assert left.promoted == [12]
    assert left.counts.going == 2 and left.counts.waitlist == 1
    assert await event_service.attendees(db, event.id, "going") == [11, 12]
    assert await event_service.attendees(db, event.id, "waitlist") == [13]

    # 参加から仮参加に変えても枠が空くので、残りの待ちも繰り上がる。
    down = await event_service.set_rsvp(db, event.id, 11, "maybe", now=NOW)
    assert down.promoted == [13]
    assert down.counts.going == 2 and down.counts.maybe == 1 and down.counts.waitlist == 0

    # 登録していない人の取り消し。
    nobody = await event_service.set_rsvp(db, event.id, 77, "cancel", now=NOW)
    assert nobody.code == event_service.RESULT_NOT_JOINED

    parts = await event_service.participants(db, event.id)
    assert parts == {"going": [12, 13], "maybe": [11], "waitlist": []}
    counts = await event_service.counts(db, event.id)
    assert (counts.going, counts.maybe, counts.waitlist) == (2, 1, 0)


async def test_rsvp_unlimited_has_no_waitlist(db):
    await _enable(db)
    event = await _create(db, capacity=0, message_id=None)
    for user_id in range(10, 20):
        result = await event_service.set_rsvp(db, event.id, user_id, "going", now=NOW)
        assert result.state == "going"
    assert (await event_service.counts(db, event.id)).going == 10


async def test_rsvp_rejects_closed_cancelled_started_and_disabled(db):
    await _enable(db)
    event = await _create(db, message_id=None)
    # 存在しないイベント。
    assert (await event_service.set_rsvp(db, 999, 10, "going", now=NOW)).code == event_service.RESULT_MISSING
    with pytest.raises(event_service.EventError):
        await event_service.set_rsvp(db, event.id, 10, "bogus", now=NOW)

    # 開始時刻を過ぎたイベントは締切扱い。
    late = await event_service.set_rsvp(db, event.id, 10, "going", now=NOW + timedelta(hours=2))
    assert late.code == event_service.RESULT_CLOSED

    # OFF にすると新規の参加は止まるが、すでに参加している人の取り消しはできる。
    await event_service.set_rsvp(db, event.id, 10, "going", now=NOW)
    await event_service.save_settings(db, 2, enabled=False)
    disabled = await event_service.set_rsvp(db, event.id, 11, "going", now=NOW)
    assert disabled.code == event_service.RESULT_DISABLED
    left = await event_service.set_rsvp(db, event.id, 10, "cancel", now=NOW)
    assert left.code == event_service.RESULT_LEFT

    await event_service.save_settings(db, 2, enabled=True)
    await event_service.close_event(db, event.id, now=NOW)
    closed = await event_service.set_rsvp(db, event.id, 10, "going", now=NOW)
    assert closed.code == event_service.RESULT_CLOSED
    await event_service.cancel_event(db, event.id, by_id=4, now=NOW)
    cancelled = await event_service.set_rsvp(db, event.id, 10, "going", now=NOW)
    assert cancelled.code == event_service.RESULT_CLOSED


async def test_update_event_and_revision(db):
    await _enable(db)
    event = await _create(db, capacity=2, message_id=None)
    await event_service.set_rsvp(db, event.id, 10, "going", now=NOW)
    await event_service.set_rsvp(db, event.id, 11, "going", now=NOW)

    unchanged, promoted = await event_service.update_event(db, event.id, now=NOW)
    assert unchanged.revision == event.revision and promoted == []

    updated, _ = await event_service.update_event(
        db,
        event.id,
        title="新しい名前",
        description="新しい説明",
        capacity=3,
        reminder_minutes=30,
        starts_at=_future(120),
        now=NOW,
    )
    assert updated.title == "新しい名前"
    assert updated.description == "新しい説明"
    assert updated.capacity == 3
    assert updated.reminder_minutes == 30
    assert updated.starts_at == _future(120)
    assert updated.revision == event.revision + 1

    # 定員を現在の参加者より少なくできない。
    with pytest.raises(event_service.EventError):
        await event_service.update_event(db, event.id, capacity=1, now=NOW)
    # 説明は空文字で消せる。
    cleared, _ = await event_service.update_event(db, event.id, description="", now=NOW)
    assert cleared.description == ""
    # 楽観ロック。
    with pytest.raises(event_service.EventError):
        await event_service.update_event(db, event.id, title="x", expected_revision=0, now=NOW)
    with pytest.raises(event_service.EventError):
        await event_service.update_event(db, 999, title="x", now=NOW)
    await event_service.close_event(db, event.id, now=NOW)
    with pytest.raises(event_service.EventError):
        await event_service.update_event(db, event.id, title="x", now=NOW)


async def test_close_cancel_delete_event(db):
    await _enable(db)
    event = await _create(db, message_id=None)
    assert await event_service.close_event(db, 999) is None
    closed = await event_service.close_event(db, event.id, now=NOW)
    assert closed is not None and closed.status == event_service.STATUS_CLOSED and closed.closed_at
    again = await event_service.close_event(db, event.id, now=NOW)
    assert again is not None and again.revision == closed.revision  # 変化なし
    with pytest.raises(event_service.EventError):
        await event_service.close_event(db, event.id, expected_revision=0)

    assert await event_service.cancel_event(db, 999, by_id=1) is None
    cancelled = await event_service.cancel_event(db, event.id, by_id=4, now=NOW)
    assert cancelled is not None and cancelled.status == event_service.STATUS_CANCELLED
    assert cancelled.cancelled_by == 4
    again_cancel = await event_service.cancel_event(db, event.id, by_id=4, now=NOW)
    assert again_cancel is not None and again_cancel.revision == cancelled.revision
    with pytest.raises(event_service.EventError):
        await event_service.cancel_event(db, event.id, expected_revision=0)

    await event_service.set_rsvp(db, event.id, 10, "going", now=NOW)
    assert await event_service.delete_event(db, event.id) is True
    assert await event_service.delete_event(db, event.id) is False
    assert await event_service.get_event(db, event.id) is None
    assert await event_service.get_event_by_message(db, 10) is None


async def test_list_events_orders_upcoming_and_past(db):
    await _enable(db)
    past = await _create(db, message_id=1, title="過去", starts_at=_future(30), now=NOW)
    soon = await _create(db, message_id=2, title="近い", starts_at=_future(90))
    later = await _create(db, message_id=3, title="あと", starts_at=_future(300))
    cancelled = await _create(db, message_id=4, title="中止", starts_at=_future(10))
    await event_service.cancel_event(db, cancelled.id, by_id=4, now=NOW)
    await _enable(db, guild_id=99)
    await _create(db, message_id=5, guild_id=99, title="別ギルド")

    now = NOW + timedelta(minutes=60)
    ordered = await event_service.list_events(db, 2, now=now)
    assert [item.title for item in ordered] == ["近い", "あと", "過去", "中止"]
    visible = await event_service.list_events(db, 2, now=now, include_cancelled=False)
    assert [item.title for item in visible] == ["近い", "あと", "過去"]
    assert past.id != soon.id != later.id

    summary = await event_service.summary(db, 2, now=now)
    assert summary.total == 4
    assert summary.upcoming == 2  # 中止は数えない
    assert summary.open == 3  # 過去は自動締切前なので open のまま


async def test_reminders_due_claim_and_release(db):
    await _enable(db)
    soon = await _create(db, message_id=1, reminder_minutes=15, starts_at=_future(20))
    later = await _create(db, message_id=2, reminder_minutes=15, starts_at=_future(60))
    no_reminder = await _create(db, message_id=3, reminder_minutes=0, starts_at=_future(20))
    cancelled = await _create(db, message_id=4, reminder_minutes=15, starts_at=_future(20))
    await event_service.cancel_event(db, cancelled.id, by_id=4, now=NOW)

    # 開始 15 分前を過ぎたものだけが対象（中止・リマインドなしは除く）。
    due = await event_service.due_reminders(db, now=NOW + timedelta(minutes=10))
    assert [item.id for item in due] == [soon.id]
    assert event_service.reminder_due_at(no_reminder) is None
    assert event_service.reminder_due_at(later) == event_service.timeutil.parse_datetime(later.starts_at) - timedelta(
        minutes=15
    )

    # 開始時刻を過ぎたら対象から外れる。
    assert await event_service.due_reminders(db, now=NOW + timedelta(minutes=30)) == []

    # 送信権は 1 回だけ。失敗したら release_reminder で戻せる。
    assert await event_service.claim_reminder(db, soon.id, now=NOW + timedelta(minutes=10)) is True
    assert await event_service.claim_reminder(db, soon.id, now=NOW + timedelta(minutes=10)) is False
    await event_service.release_reminder(db, soon.id)
    assert await event_service.claim_reminder(db, soon.id, now=NOW + timedelta(minutes=10)) is True
    stored = await event_service.get_event(db, soon.id)
    assert stored is not None and stored.reminded_at is not None

    # 手動送信の記録。
    await event_service.mark_reminded(db, later.id, now=NOW)
    stored_later = await event_service.get_event(db, later.id)
    assert stored_later is not None and stored_later.reminded_at is not None


async def test_close_due_closes_started_events(db):
    await _enable(db)
    started = await _create(db, message_id=1, starts_at=_future(30))
    upcoming = await _create(db, message_id=2, starts_at=_future(120))
    later = NOW + timedelta(minutes=60)
    closed = await event_service.close_due(db, now=later)
    assert [item.id for item in closed] == [started.id]
    assert closed[0].status == event_service.STATUS_CLOSED
    assert closed[0].revision == started.revision + 1
    stored = await event_service.get_event(db, started.id)
    assert stored is not None and stored.status == event_service.STATUS_CLOSED and stored.closed_at
    assert await event_service.close_due(db, now=later) == []
    stored_upcoming = await event_service.get_event(db, upcoming.id)
    assert stored_upcoming is not None and stored_upcoming.status == event_service.STATUS_OPEN


async def test_update_starts_at_resets_reminded_at(db):
    await _enable(db)
    event = await _create(db, message_id=None, starts_at=_future(30), reminder_minutes=15)
    await event_service.claim_reminder(db, event.id, now=NOW + timedelta(minutes=20))
    assert (await event_service.get_event(db, event.id)).reminded_at is not None  # type: ignore[union-attr]
    moved, _ = await event_service.update_event(db, event.id, starts_at=_future(300), now=NOW + timedelta(minutes=20))
    assert moved.reminded_at is None


async def test_waitlist_order_is_by_time_joined_not_first_rsvp(db):
    """maybe で先に登録していた人が、满員後に参加へ変えても待ち行列の先頭には割り込めない。"""
    await _enable(db)
    event = await _create(db, capacity=1, message_id=None)
    early = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    await event_service.set_rsvp(db, event.id, 10, "going", now=early)
    await event_service.set_rsvp(db, event.id, 11, "maybe", now=early + timedelta(minutes=1))
    # 11 は先に maybe だったが、待ち行列には 12 のほうが先に並ぶ。
    await event_service.set_rsvp(db, event.id, 12, "going", now=early + timedelta(minutes=2))
    joined = await event_service.set_rsvp(db, event.id, 11, "going", now=early + timedelta(minutes=3))
    assert joined.state == "waitlist"
    assert joined.position == 2  # 12 の後ろ
    assert await event_service.attendees(db, event.id, "waitlist") == [12, 11]

    # 10 が抜けると、先に待っていた 12 が繰り上がる。
    left = await event_service.set_rsvp(db, event.id, 10, "cancel", now=early + timedelta(minutes=4))
    assert left.promoted == [12]
    assert await event_service.attendees(db, event.id, "going") == [12]
    assert await event_service.attendees(db, event.id, "waitlist") == [11]

    # 待ち行列にいる人が取り消して並び直すと、末尾になる。
    await event_service.set_rsvp(db, event.id, 13, "going", now=early + timedelta(minutes=5))
    assert await event_service.attendees(db, event.id, "waitlist") == [11, 13]
    await event_service.set_rsvp(db, event.id, 11, "cancel", now=early + timedelta(minutes=6))
    await event_service.set_rsvp(db, event.id, 11, "going", now=early + timedelta(minutes=7))
    assert await event_service.attendees(db, event.id, "waitlist") == [13, 11]


async def test_raising_capacity_or_unlimited_promotes_waitlist(db):
    """定員を増やした・無制限にしたときは待ち行列を古い順に繰り上げて返す。"""
    await _enable(db)
    event = await _create(db, capacity=1, message_id=None)
    now = NOW
    await event_service.set_rsvp(db, event.id, 10, "going", now=now)
    await event_service.set_rsvp(db, event.id, 11, "going", now=now + timedelta(seconds=1))
    await event_service.set_rsvp(db, event.id, 12, "going", now=now + timedelta(seconds=2))

    raised, promoted = await event_service.update_event(db, event.id, capacity=2, now=now + timedelta(minutes=1))
    assert promoted == [11]
    assert await event_service.attendees(db, event.id, "going") == [10, 11]
    assert await event_service.attendees(db, event.id, "waitlist") == [12]
    assert raised.capacity == 2

    unlimited, promoted_all = await event_service.update_event(db, event.id, capacity=0, now=now + timedelta(minutes=2))
    assert promoted_all == [12]
    assert await event_service.attendees(db, event.id, "waitlist") == []
    assert unlimited.capacity == 0
    assert await event_service.update_event(db, event.id, capacity=0, now=now)  # 変化なしは空


async def test_list_events_keeps_upcoming_after_many_past_events(db):
    """過去のイベントが 50 件を超えても、これから始まるイベントは一覧に残る。"""
    await _enable(db)
    base = NOW - timedelta(days=60)
    for index in range(60):
        started = base + timedelta(hours=index)
        past = await _create(
            db,
            message_id=1000 + index,
            title=f"過去{index}",
            starts_at=started.isoformat(),
            now=started - timedelta(hours=2),
        )
        await event_service.close_event(db, past.id, now=started + timedelta(minutes=1))
    upcoming = await _create(db, message_id=2000, title="未来のイベント", starts_at=_future(120), now=NOW)
    listed = await event_service.list_events(db, 2, limit=5, now=NOW)
    assert listed[0].id == upcoming.id
    assert len(listed) == 5
    # 過去分は新しい順に並ぶ。
    assert listed[1].title == "過去59"
    summary = await event_service.summary(db, 2, now=NOW)
    assert summary.total == 61
    assert summary.upcoming == 1
    assert summary.open == 1


async def test_reminder_progress_and_display_pending_helpers(db):
    await _enable(db)
    event = await _create(db, message_id=None, starts_at=_future(30))
    assert event.reminder_sent_count == 0 and event.display_pending is False
    assert await event_service.advance_reminder_progress(db, event.id, 20) == 20
    assert await event_service.advance_reminder_progress(db, event.id, 5) == 25
    await event_service.reset_reminder_progress(db, event.id)
    assert (await event_service.get_event(db, event.id)).reminder_sent_count == 0  # type: ignore[union-attr]

    closed = await event_service.close_event(db, event.id, now=NOW)
    assert closed is not None and closed.display_pending is True
    pending = await event_service.pending_display_events(db)
    assert [item.id for item in pending] == [event.id]
    await event_service.clear_display_pending(db, event.id)
    assert await event_service.pending_display_events(db) == []
    assert (await event_service.get_event(db, event.id)).display_pending is False  # type: ignore[union-attr]


async def test_settings_flip_enabled_is_atomic(db):
    await event_service.save_settings(db, 2, enabled=False)
    flipped, changes = await event_service.save_settings(db, 2, flip_enabled=True)
    assert flipped.enabled is True
    assert changes["enabled"] == {"old": False, "new": True}
    flipped2, _ = await event_service.save_settings(db, 2, flip_enabled=True)
    assert flipped2.enabled is False
    with pytest.raises(event_service.EventError):
        await event_service.save_settings(db, 2, enabled=True, flip_enabled=True)
