"""`giveaway` / `polls` / `reminders` の期限判定・ページング・境界値。

自動締切のループは「壊れた期限の行」や 200 行を超える候補で止まらないことが要件なので、
その境界（ページの切り替わり・期限ちょうど・リース）を固定する。仕様は変えない。
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from services import giveaway, polls, reminders

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


async def _insert_giveaway(conn, message_id: int, ends_at: str, *, ended: int = 0) -> None:
    await conn.execute(
        """
        INSERT INTO giveaways
            (message_id, guild_id, channel_id, host_id, prize, winners, ends_at, ended, created_at, required_role_id)
        VALUES (?, 1, 2, 3, 'x', 1, ?, ?, ?, NULL)
        """,
        (message_id, ends_at, ended, NOW.isoformat()),
    )


async def test_due_pages_past_two_hundred_rows_that_are_not_due(db):
    future = (NOW + timedelta(hours=1)).isoformat()
    past = (NOW - timedelta(minutes=1)).isoformat()
    async with db.transaction() as conn:
        for message_id in range(1, 201):
            await _insert_giveaway(conn, message_id, future)
        await _insert_giveaway(conn, 201, past)
    due = await giveaway.due(db, now=NOW)
    assert [item.message_id for item in due] == [201]


async def test_due_skips_rows_with_a_broken_deadline_without_blocking_later_rows(db):
    past = (NOW - timedelta(minutes=1)).isoformat()
    async with db.transaction() as conn:
        await _insert_giveaway(conn, 1, "壊れた期限")
        await _insert_giveaway(conn, 2, past)
        await _insert_giveaway(conn, 3, past, ended=1)
    due = await giveaway.due(db, now=NOW)
    assert [item.message_id for item in due] == [2]


async def test_due_treats_the_deadline_itself_as_due_and_honours_the_limit(db):
    async with db.transaction() as conn:
        await _insert_giveaway(conn, 1, NOW.isoformat())
        await _insert_giveaway(conn, 2, (NOW - timedelta(seconds=1)).isoformat())
    assert [item.message_id for item in await giveaway.due(db, now=NOW, limit=1)] == [1]
    assert len(await giveaway.due(db, now=NOW, limit=0)) == 1  # 0 は 1 に丸める


async def test_finish_and_pick_persists_winners_once(db):
    async with db.transaction() as conn:
        await _insert_giveaway(conn, 10, (NOW - timedelta(seconds=1)).isoformat())
    await giveaway.join(db, 10, 100, now=NOW - timedelta(minutes=5))
    await giveaway.join(db, 10, 200, now=NOW - timedelta(minutes=5))

    finished, winners, count = await giveaway.finish_and_pick(db, 10, rng=random.Random(1))
    assert finished is True
    assert count == 2
    assert winners and set(winners) <= {100, 200}

    stored = await giveaway.get(db, 10)
    assert stored is not None and stored.ended is True
    assert stored.winner_ids == winners

    # 2 回目は締切済みなので、当選者を引き直さない（保存済みをそのまま返す）。
    again = await giveaway.finish_and_pick(db, 10, rng=random.Random(2))
    assert again == (False, winners, 2)


async def test_finish_and_pick_respects_a_deadline_change(db):
    original = (NOW - timedelta(seconds=1)).isoformat()
    async with db.transaction() as conn:
        await _insert_giveaway(conn, 11, original)
    await giveaway.join(db, 11, 100, now=NOW - timedelta(minutes=5))
    scanned = await giveaway.due(db, now=NOW)
    assert [item.message_id for item in scanned] == [11]

    # 締切の走査（`due()`）のあとに主催者が延長した状況。走査時の期限（古い方）では締め切らない。
    extended = (NOW + timedelta(minutes=30)).isoformat()
    async with db.transaction() as conn:
        await conn.execute("UPDATE giveaways SET ends_at = ? WHERE message_id = 11", (extended,))

    assert await giveaway.finish_and_pick(db, 11, expected_ends_at=scanned[0].ends_at) == (False, [], 1)
    stored = await giveaway.get(db, 11)
    assert stored is not None and stored.ended is False and stored.ends_at == extended

    # 延長後の期限で走査し直したときは、その期限を渡せば締め切れる（走査結果を使い回さない）。
    rescanned = await giveaway.due(db, now=NOW + timedelta(minutes=31))
    assert [item.message_id for item in rescanned] == [11]
    finished, winners, count = await giveaway.finish_and_pick(db, 11, expected_ends_at=rescanned[0].ends_at)
    assert finished is True and count == 1 and winners == [100]


async def test_finish_and_pick_without_entries_closes_without_winners(db):
    async with db.transaction() as conn:
        await _insert_giveaway(conn, 12, (NOW - timedelta(seconds=1)).isoformat())
    assert await giveaway.finish_and_pick(db, 12) == (True, [], 0)
    stored = await giveaway.get(db, 12)
    assert stored is not None and stored.ended is True and stored.winner_ids == []


async def test_finish_and_pick_for_a_missing_giveaway(db):
    assert await giveaway.finish_and_pick(db, 999) == (False, [], 0)


def test_pure_helpers_boundaries():
    assert giveaway.probability(0, 3) == 0.0
    assert giveaway.probability(-1, 3) == 0.0
    assert giveaway.probability(4, 1) == 25.0
    assert giveaway.probability(4, 9) == 100.0  # 当選人数 > 参加者でも 100% までに丸める
    # JSON の `true` はユーザー ID 1 にしない（`bool` は ID ではない）。
    assert giveaway._parse_ids('[1, "2", true, "x", null]') == [1, 2]  # noqa: SLF001
    assert giveaway._parse_ids("壊れた") == []  # noqa: SLF001
    assert giveaway._parse_ids(None) == []  # noqa: SLF001

    item = giveaway.Giveaway(
        message_id=1, guild_id=1, channel_id=1, host_id=1, prize="x", winners=1, ends_at=NOW.isoformat()
    )
    assert giveaway.has_required_role([], item) is True
    item.required_role_id = 5
    assert giveaway.has_required_role([], item) is False
    assert giveaway.has_required_role([5, 6], item) is True

    with pytest.raises(ValueError):
        giveaway.clean_prize("   ")
    with pytest.raises(ValueError):
        giveaway.clean_prize("x" * 201)
    with pytest.raises(ValueError):
        giveaway.clean_winners(0)
    with pytest.raises(ValueError):
        giveaway.clean_winners(21)
    assert giveaway.clean_winners(20) == 20


async def test_join_and_leave_stop_at_the_deadline(db):
    async with db.transaction() as conn:
        await _insert_giveaway(conn, 20, (NOW - timedelta(seconds=1)).isoformat())
    assert await giveaway.join(db, 20, 100, now=NOW) == "ended"
    assert await giveaway.leave(db, 20, 100, now=NOW) == "ended"
    assert await giveaway.leave(db, 999, 100, now=NOW) == "missing"


async def test_join_is_idempotent_and_leave_reports_a_missing_entry(db):
    async with db.transaction() as conn:
        await _insert_giveaway(conn, 21, (NOW + timedelta(hours=1)).isoformat())
    assert await giveaway.join(db, 21, 100, now=NOW) == "joined"
    assert await giveaway.join(db, 21, 100, now=NOW) == "already"
    assert await giveaway.leave(db, 21, 100, now=NOW) == "left"
    assert await giveaway.leave(db, 21, 100, now=NOW) == "not_joined"
    assert await giveaway.entries(db, 21) == []


# --- polls ---------------------------------------------------------------


async def _insert_poll(conn, message_id: int, ends_at: str | None, *, ended: int = 0) -> None:
    await conn.execute(
        """
        INSERT INTO polls (message_id, guild_id, channel_id, author_id, title, options, multiple, anonymous,
                           ended, created_at, ends_at)
        VALUES (?, 1, 2, 3, 't', '[{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]', 0, 0, ?, ?, ?)
        """,
        (message_id, ended, NOW.isoformat(), ends_at),
    )


async def test_poll_due_pages_and_skips_broken_deadlines(db):
    future = (NOW + timedelta(hours=1)).isoformat()
    past = (NOW - timedelta(minutes=1)).isoformat()
    async with db.transaction() as conn:
        for message_id in range(1, 201):
            await _insert_poll(conn, message_id, future)
        await _insert_poll(conn, 201, "壊れた期限")
        await _insert_poll(conn, 202, past)
    due = await polls.due(db, now=NOW)
    assert [poll.message_id for poll in due] == [202]


async def test_poll_without_deadline_is_never_due(db):
    async with db.transaction() as conn:
        await _insert_poll(conn, 1, None)
        await _insert_poll(conn, 2, (NOW - timedelta(days=1)).isoformat(), ended=1)
    assert await polls.due(db, now=NOW) == []


def test_result_lines_without_votes_does_not_divide_by_zero():
    poll = polls.Poll(
        message_id=1,
        guild_id=1,
        channel_id=1,
        author_id=1,
        title="t",
        options=[polls.PollOption(id="a", label="A"), polls.PollOption(id="b", label="B")],
    )
    assert polls.result_lines(poll, {}, total=0) == [("A", 0, 0.0), ("B", 0, 0.0)]


def test_poll_expired_handles_missing_and_naive_values():
    poll = polls.Poll(message_id=1, guild_id=1, channel_id=1, author_id=1, title="t")
    assert polls.poll_expired(poll, now=NOW) is False
    poll.ends_at = "壊れた"
    assert polls.poll_expired(poll, now=NOW) is False
    poll.ends_at = (NOW - timedelta(seconds=1)).isoformat()
    assert polls.poll_expired(poll, now=NOW) is True
    # タイムゾーンの無い値は UTC として読む（読めないなら「締切なし」ではなく期限切れ側に倒す）。
    poll.ends_at = (NOW - timedelta(seconds=1)).replace(tzinfo=None).isoformat()
    assert polls.poll_expired(poll, now=NOW) is True
    poll.ends_at = (NOW + timedelta(seconds=1)).replace(tzinfo=None).isoformat()
    assert polls.poll_expired(poll, now=NOW) is False


# --- reminders -----------------------------------------------------------


async def _insert_reminder(conn, due_at: str, *, retry_count: int = 0, next_attempt_at: str | None = None) -> int:
    cursor = await conn.execute(
        """
        INSERT INTO reminders (guild_id, channel_id, user_id, content, due_at, created_at, canceled, dm,
                               retry_count, next_attempt_at)
        VALUES (1, 2, 300, 'c', ?, ?, 0, 0, ?, ?)
        """,
        (due_at, NOW.isoformat(), retry_count, next_attempt_at),
    )
    return int(cursor.lastrowid or 0)


async def test_reminder_due_takes_a_lease_so_the_same_row_is_not_claimed_twice(db):
    async with db.transaction() as conn:
        reminder_id = await _insert_reminder(conn, (NOW - timedelta(minutes=1)).isoformat())
    claimed = await reminders.due(db, now=NOW)
    assert [item.id for item in claimed] == [reminder_id]
    # 予約（リース）中は 2 回目のループに渡さない。
    assert await reminders.due(db, now=NOW) == []
    # リースが切れれば再び拾える。
    assert [item.id for item in await reminders.due(db, now=NOW + timedelta(seconds=reminders.LEASE_SECONDS + 1))] == [
        reminder_id
    ]


async def test_reminder_due_pages_past_rows_with_unparsable_deadlines(db):
    """壊れた期限が候補の枠（1 ページ 200 行）を埋めても、後の期限到来分を拾う。"""
    future = (NOW + timedelta(hours=1)).isoformat()
    async with db.transaction() as conn:
        await _insert_reminder(conn, "壊れた期限")
        for _ in range(199):
            await _insert_reminder(conn, future)
        reminder_id = await _insert_reminder(conn, (NOW - timedelta(minutes=1)).isoformat())
    assert [item.id for item in await reminders.due(db, now=NOW)] == [reminder_id]


async def test_reminder_due_excludes_exhausted_retries(db):
    due_at = (NOW - timedelta(minutes=1)).isoformat()
    async with db.transaction() as conn:
        await _insert_reminder(conn, due_at, retry_count=reminders.MAX_SEND_RETRIES + 1)
        # 上限ちょうどの行は最後の再試行として対象に残す。
        last_chance = await _insert_reminder(conn, due_at, retry_count=reminders.MAX_SEND_RETRIES)
    assert [item.id for item in await reminders.due(db, now=NOW)] == [last_chance]


async def test_retry_later_counts_up_then_gives_up(db):
    async with db.transaction() as conn:
        reminder_id = await _insert_reminder(conn, (NOW - timedelta(minutes=1)).isoformat())
    for _ in range(reminders.MAX_SEND_RETRIES):
        assert await reminders.retry_later(db, reminder_id, seconds=60) is True
    # 上限に達したら諦めて終了状態にする（未送信のまま一覧に残さない）。
    assert await reminders.retry_later(db, reminder_id, seconds=60) is False
    assert await reminders.due(db, now=NOW + timedelta(days=1)) == []
    cursor = await db.conn.execute("SELECT sent_at, completed_at FROM reminders WHERE id = ?", (reminder_id,))
    row = await cursor.fetchone()
    await cursor.close()
    assert row["sent_at"] is not None and row["completed_at"] is not None


async def test_retry_later_for_a_sent_or_missing_reminder(db):
    assert await reminders.retry_later(db, 999) is False
    async with db.transaction() as conn:
        reminder_id = await _insert_reminder(conn, (NOW - timedelta(minutes=1)).isoformat())
    assert await reminders.mark_sent(db, reminder_id) is True
    assert await reminders.retry_later(db, reminder_id) is False


def test_reminder_input_validation():
    assert reminders.clean_content("  hello  ") == "hello"
    with pytest.raises(ValueError):
        reminders.clean_content("   ")
    with pytest.raises(ValueError):
        reminders.clean_content("x" * (reminders.MAX_CONTENT + 1))
    with pytest.raises(ValueError):
        reminders.due_iso(0, now=NOW)
    assert reminders.due_iso(1, now=NOW) > NOW.isoformat()


async def test_reminder_limit_per_user(db):
    async with db.transaction() as conn:
        for _ in range(reminders.MAX_ACTIVE_PER_USER):
            await _insert_reminder(conn, (NOW + timedelta(hours=1)).isoformat())
    with pytest.raises(ValueError):
        await reminders.create(db, guild_id=1, channel_id=2, user_id=300, content="c", seconds=60, now=NOW)
