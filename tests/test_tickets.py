from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services import dashboard, tickets
from services.revision import RevisionConflict


async def test_panel_and_counter(db):
    await tickets.create_panel(db, message_id=10, guild_id=1, channel_id=2, support_role_ids=[3, 3])
    panel = await tickets.get_panel(db, 10)
    assert panel is not None
    assert panel.support_role_ids == [3]
    assert await tickets.next_number(db, 10) == 1
    assert await tickets.next_number(db, 10) == 2
    assert await tickets.next_number(db, 999) == 0


async def test_open_one_ticket_per_user(db):
    ticket = await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    assert ticket is not None
    assert ticket.status == "open"
    assert await tickets.open_ticket(db, guild_id=1, channel_id=101, user_id=7) is None

    found = await tickets.get_open_by_user(db, 1, 7)
    assert found is not None
    assert found.channel_id == 100
    assert await tickets.open_count(db, 1) == 1


async def test_close_ticket_once(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=200, user_id=8)
    closed = await tickets.close_ticket(db, 200, 9)
    assert closed is not None
    assert closed.status == "closed"
    assert closed.closed_by == 9
    assert await tickets.close_ticket(db, 200, 9) is None
    assert await tickets.open_count(db, 1) == 0
    # 閉じたあとは同じユーザーが新しいチケットを開ける。
    assert await tickets.open_ticket(db, guild_id=1, channel_id=201, user_id=8) is not None


async def test_get_by_channel_unknown(db):
    assert await tickets.get_by_channel(db, 404) is None


def test_channel_name_sanitises():
    assert tickets.channel_name("Yuushi#1234", 7) == "ticket-0007-yuushi-1234"
    assert tickets.channel_name("日本語 名前", 12).startswith("ticket-0012-")
    assert len(tickets.channel_name("a" * 200, 1)) <= 100


async def test_claim_ticket_once(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=300, user_id=7)
    result, ticket = await tickets.claim(db, 300, 5)
    assert result == "claimed"
    assert ticket is not None
    assert ticket.claimed_by == 5
    assert ticket.claimed_at is not None

    assert (await tickets.claim(db, 300, 6))[0] == "already"
    assert (await tickets.claim(db, 300, 5))[0] == "mine"
    assert (await tickets.claim(db, 999, 5))[0] == "missing"
    assert await tickets.claimed_count(db, 1) == 1

    await tickets.close_ticket(db, 300, 5)
    assert (await tickets.claim(db, 300, 5))[0] == "closed"


async def test_unclaim_own_ticket_once(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=400, user_id=7)
    assert (await tickets.unclaim(db, 400, 5))[0] == "not_claimed"

    await tickets.claim(db, 400, 5)
    # 別のスタッフは force なしでは外せない。
    assert (await tickets.unclaim(db, 400, 6))[0] == "other"
    result, ticket = await tickets.unclaim(db, 400, 5)
    assert result == "unclaimed"
    assert ticket is not None
    assert ticket.claimed_by is None
    assert ticket.claimed_at is None
    assert await tickets.claimed_count(db, 1) == 0

    # 担当者なしの状態で再度外そうとしてもエラーにしない。
    assert (await tickets.unclaim(db, 400, 5))[0] == "not_claimed"
    assert (await tickets.unclaim(db, 999, 5))[0] == "missing"


async def test_admin_can_unclaim_someone_else_with_force(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=401, user_id=7)
    await tickets.claim(db, 401, 5)
    result, ticket = await tickets.unclaim(db, 401, 9, force=True)
    assert result == "unclaimed"
    assert ticket is not None
    assert ticket.claimed_by is None


async def test_unclaim_closed_ticket(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=402, user_id=7)
    await tickets.claim(db, 402, 5)
    await tickets.close_ticket(db, 402, 5)
    assert (await tickets.unclaim(db, 402, 5))[0] == "closed"


def test_build_transcript_is_markdown_and_clips():
    ticket = tickets.Ticket(
        id=12,
        guild_id=1,
        channel_id=300,
        user_id=7,
        created_at="2026-12-07T00:00:00+00:00",
        claimed_by=5,
    )
    text = tickets.build_transcript(
        ticket,
        [
            {
                "author": "ゆうし",
                "author_id": 7,
                "created_at": "2026-12-07T00:01",
                "content": "ログインできません",
                "attachments": ["https://example.com/a.png"],
            },
            {"author": "スタッフ", "author_id": 5, "created_at": "", "content": "確認します"},
        ],
        channel_name="ticket-0012-yuushi",
        closed_by=5,
    )
    assert "チケット #0012" in text
    assert "作成者: <@7>" in text
    assert "担当者: <@5>" in text
    assert "> ログインできません" in text
    assert "https://example.com/a.png" in text
    assert "閉じた人: <@5>" in text
    assert tickets.transcript_filename(ticket, "Ticket-0012-Yuushi!") == "ticket-0012-yuushi.md"
    assert tickets.transcript_filename(ticket, None) == "ticket-0012.md"


def test_build_transcript_empty_and_limits():
    ticket = tickets.Ticket(id=1, guild_id=1, channel_id=2, user_id=3)
    assert "メッセージはありませんでした" in tickets.build_transcript(ticket, [])
    huge = tickets.build_transcript(ticket, [{"author": "a", "content": "あ" * (tickets.MAX_TRANSCRIPT_CHARS + 50)}])
    assert len(huge) <= tickets.MAX_TRANSCRIPT_CHARS + 30
    assert "以下省略" in huge


# --------------------------------------------------------------------------- #
# 自動クローズ（無反応）
# --------------------------------------------------------------------------- #
def _at(hours: float = 0) -> datetime:
    return datetime(2026, 12, 24, 0, 0, tzinfo=UTC) + timedelta(hours=hours)


def test_parse_autoclose_hours_clamps_and_rejects_garbage():
    assert tickets.parse_autoclose_hours(None, default=48) == 48
    assert tickets.parse_autoclose_hours("", default=24) == 24
    assert tickets.parse_autoclose_hours(" 12 ", default=48) == 12
    assert tickets.parse_autoclose_hours(12, default=48) == 12
    assert tickets.parse_autoclose_hours(12.0, default=48) == 12
    # 範囲外は最小〜最大に丸める（0・負の数・大きすぎる値）。
    assert tickets.parse_autoclose_hours(0, default=48) == tickets.AUTOCLOSE_MIN_HOURS
    assert tickets.parse_autoclose_hours(-5, default=48) == tickets.AUTOCLOSE_MIN_HOURS
    assert tickets.parse_autoclose_hours(9999, default=48) == tickets.AUTOCLOSE_MAX_HOURS
    assert tickets.parse_autoclose_hours("9999", default=48) == tickets.AUTOCLOSE_MAX_HOURS
    for bad in ("abc", "12.5", True, 1.5):
        with pytest.raises(ValueError):
            tickets.parse_autoclose_hours(bad, default=48)
    # 保存値用のクランプは例外を出さず既定に戻す。
    assert tickets.clamp_autoclose_hours("broken", default=48) == 48
    assert tickets.clamp_autoclose_hours("9999", default=48) == tickets.AUTOCLOSE_MAX_HOURS


async def test_autoclose_settings_default_off_and_revision_lock(db):
    current = await tickets.get_autoclose_settings(db, 1)
    assert current.enabled is False
    assert current.inactivity_hours == tickets.DEFAULT_AUTOCLOSE_INACTIVITY_HOURS
    assert current.grace_hours == tickets.DEFAULT_AUTOCLOSE_GRACE_HOURS
    assert current.revision == 0

    updated = await tickets.update_autoclose_settings(
        db,
        1,
        enabled=True,
        inactivity_hours=0,
        grace_hours=99999,
        expect_revision=0,
        updated_by=5,
        audit={"actor": "tester", "actor_id": 5, "detail": {"changes": {"enabled": True}}},
    )
    assert updated.enabled is True
    assert updated.inactivity_hours == tickets.AUTOCLOSE_MIN_HOURS
    assert updated.grace_hours == tickets.AUTOCLOSE_MAX_HOURS
    assert updated.revision == 1
    assert updated.updated_by == 5
    assert updated.updated_at

    # 古い revision では上書きしない（同時編集の検知）。
    with pytest.raises(RevisionConflict):
        await tickets.update_autoclose_settings(db, 1, enabled=False, expect_revision=0)
    stored = await tickets.get_autoclose_settings(db, 1)
    assert stored.enabled is True
    assert stored.revision == 1

    second = await tickets.update_autoclose_settings(db, 1, inactivity_hours="12", grace_hours="6", expect_revision=1)
    assert second.inactivity_hours == 12
    assert second.grace_hours == 6
    assert second.revision == 2
    logs = await dashboard.list_logs(db, 1)
    assert any(log.action == "ticket.autoclose" and log.actor == "tester" for log in logs)
    # 数値でない指定は保存しない。
    with pytest.raises(ValueError):
        await tickets.update_autoclose_settings(db, 1, inactivity_hours="soon")


async def test_touch_activity_resets_autoclose_warning(db):
    opened = await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    assert opened is not None
    assert opened.last_activity_at == opened.created_at

    marked = await tickets.mark_autoclose_warned(db, 100, at=_at(2).isoformat(), expected_activity=opened.created_at)
    assert marked is True
    warned = await tickets.get_by_channel(db, 100)
    assert warned is not None and warned.autoclose_warned_at == _at(2).isoformat()
    # 既に通知済みなら二重に印を付けない。
    assert await tickets.mark_autoclose_warned(db, 100, at=_at(3).isoformat()) is False

    # メッセージが来たら最終活動時刻を更新し、事前通知を解除する。
    assert await tickets.touch_activity(db, 100, at=_at(4).isoformat()) is True
    touched = await tickets.get_by_channel(db, 100)
    assert touched is not None
    assert touched.last_activity_at == _at(4).isoformat()
    assert touched.autoclose_warned_at is None
    # 通知中に活動があった（活動時刻が変わった）場合は印を付けない。
    assert (
        await tickets.mark_autoclose_warned(db, 100, at=_at(5).isoformat(), expected_activity=opened.created_at)
        is False
    )

    await tickets.close_ticket(db, 100, 9)
    assert await tickets.touch_activity(db, 100, at=_at(6).isoformat()) is False


async def test_autoclose_due_is_off_by_default_and_progresses_warn_then_close(db):
    opened = await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    assert opened is not None
    # 既定（設定行なし）は OFF。いくら時間が経っても対象にならない。
    assert await tickets.autoclose_due(db, now=_at(100)) == []

    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id = 100", (_at(0).isoformat(),))
    await tickets.update_autoclose_settings(db, 1, enabled=True, inactivity_hours=2, grace_hours=1)
    assert await tickets.autoclose_due(db, now=_at(1.9)) == []
    due = await tickets.autoclose_due(db, now=_at(2))
    assert [(c.action, c.ticket.channel_id) for c in due] == [("warn", 100)]

    await tickets.mark_autoclose_warned(db, 100, at=_at(2).isoformat(), expected_activity=_at(0).isoformat())
    # 猶予時間（1 時間）が過ぎるまでは閉じない。
    assert await tickets.autoclose_due(db, now=_at(2.5)) == []
    close_due = await tickets.autoclose_due(db, now=_at(3))
    assert [(c.action, c.ticket.channel_id) for c in close_due] == [("close", 100)]

    # 活動があれば事前通知が消え、無反応の時間を最初から数え直す。
    await tickets.touch_activity(db, 100, at=_at(2.5).isoformat())
    assert await tickets.autoclose_due(db, now=_at(3)) == []
    assert await tickets.autoclose_due(db, now=_at(4.49)) == []
    assert [c.action for c in await tickets.autoclose_due(db, now=_at(4.5))] == ["warn"]


async def test_autoclose_due_skips_broken_timestamps_and_respects_limit(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    await tickets.open_ticket(db, guild_id=1, channel_id=101, user_id=8)
    await tickets.update_autoclose_settings(db, 1, enabled=True, inactivity_hours=1, grace_hours=1)
    await db.write("UPDATE tickets SET last_activity_at = 'not-a-date' WHERE channel_id = 100")
    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id = 101", (_at(0).isoformat(),))
    due = await tickets.autoclose_due(db, now=_at(5))
    assert [c.ticket.channel_id for c in due] == [101]
    assert len(await tickets.autoclose_due(db, now=_at(5), limit=0)) == 1
    # 別ギルドは設定が無いので対象外。
    await tickets.open_ticket(db, guild_id=2, channel_id=200, user_id=7)
    assert [c.ticket.guild_id for c in await tickets.autoclose_due(db, now=_at(5), limit=10)] == [1]


async def test_close_ticket_without_closer_and_audit_records(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    closed = await tickets.close_ticket(
        db,
        100,
        None,
        audit={
            "actor": "Moriq（自動クローズ）",
            "action": "ticket.autoclose.closed",
            "detail": {"ticket_id": 1, "channel_id": 100},
        },
    )
    assert closed is not None
    assert closed.status == "closed"
    assert closed.closed_by is None
    logs = await dashboard.list_logs(db, 1)
    assert any(log.action == "ticket.autoclose.closed" for log in logs)


async def test_mark_warned_and_skip_record_audit_without_duplicates_in_service(db):
    opened = await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    assert opened is not None
    marked = await tickets.mark_autoclose_warned(
        db,
        100,
        at=_at(2).isoformat(),
        expected_activity=opened.created_at,
        audit={"actor": "Moriq", "detail": {"channel_id": 100}},
    )
    assert marked is True
    await tickets.record_autoclose_skip(db, opened, stage="warn", reason="missing_permission", message="no permission")
    logs = await dashboard.list_logs(db, 1)
    actions = [log.action for log in logs]
    assert "ticket.autoclose.warned" in actions
    assert "ticket.autoclose.skipped" in actions
    skip = next(log for log in logs if log.action == "ticket.autoclose.skipped")
    assert skip.detail["reason"] == "missing_permission"
    assert skip.detail["stage"] == "warn"
    assert skip.detail["channel_id"] == 100


async def test_autoclose_due_skips_broken_warned_timestamp(db):
    """壊れた `autoclose_warned_at` は再通知もクローズもしない（毎周期の再通知を防ぐ）。"""
    await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id = 100", (_at(0).isoformat(),))
    await db.write("UPDATE tickets SET autoclose_warned_at = 'broken' WHERE channel_id = 100")
    await tickets.update_autoclose_settings(db, 1, enabled=True, inactivity_hours=1, grace_hours=1)
    assert await tickets.autoclose_due(db, now=_at(10)) == []


async def test_claim_close_guards_against_activity_disable_and_manual_close(db):
    opened = await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    assert opened is not None
    baseline = _at(0).isoformat()
    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id = 100", (baseline,))
    await tickets.update_autoclose_settings(db, 1, enabled=True, inactivity_hours=1, grace_hours=1)
    await tickets.mark_autoclose_warned(db, 100, at=_at(1).isoformat(), expected_activity=baseline)

    # 予約したら手動の close_ticket は閉じられない（会話ログの二重送信を防ぐ）。
    assert await tickets.claim_autoclose_close(
        db, 100, claim_token=_at(2).isoformat(), expected_warned_at=_at(1).isoformat(), expected_activity=baseline
    )
    assert (await tickets.get_by_channel(db, 100)).autoclose_state == "closing"  # type: ignore[union-attr]
    assert await tickets.close_ticket(db, 100, 9) is None
    # 予期しない中断なら予約を外せば再試行できる。
    assert await tickets.release_autoclose_claim(db, 100, claim_token=_at(2).isoformat()) is True
    assert (await tickets.get_by_channel(db, 100)).autoclose_state == ""  # type: ignore[union-attr]

    # 収集中にメッセージが来たら予約が解除され、確定できない（閉じない）。
    assert await tickets.claim_autoclose_close(
        db, 100, claim_token=_at(2).isoformat(), expected_warned_at=_at(1).isoformat(), expected_activity=baseline
    )
    assert await tickets.touch_activity(db, 100, at=_at(2.5).isoformat()) is True
    assert await tickets.finish_autoclose_close(db, 100, claim_token=_at(2).isoformat(), closed_by=999) is None
    stored = await tickets.get_by_channel(db, 100)
    assert stored is not None and stored.status == "open" and stored.autoclose_warned_at is None

    # 収集中に設定が無効になったら閉じず、予約だけ解除する。
    baseline = _at(3).isoformat()
    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id = 100", (baseline,))
    assert await tickets.mark_autoclose_warned(db, 100, at=_at(4).isoformat(), expected_activity=baseline)
    assert await tickets.claim_autoclose_close(
        db, 100, claim_token=_at(5).isoformat(), expected_warned_at=_at(4).isoformat(), expected_activity=baseline
    )
    await tickets.update_autoclose_settings(db, 1, enabled=False)
    assert await tickets.finish_autoclose_close(db, 100, claim_token=_at(5).isoformat(), closed_by=999) is None
    stored = await tickets.get_by_channel(db, 100)
    assert stored is not None and stored.status == "open" and stored.autoclose_state == ""


async def test_pending_delete_is_retried_without_reclosing_and_defers_stop_starvation(db):
    await tickets.open_ticket(db, guild_id=1, channel_id=100, user_id=7)
    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id = 100", (_at(0).isoformat(),))
    await tickets.update_autoclose_settings(db, 1, enabled=True, inactivity_hours=1, grace_hours=1)
    await tickets.mark_autoclose_warned(db, 100, at=_at(1).isoformat(), expected_activity=_at(0).isoformat())
    assert await tickets.claim_autoclose_close(
        db,
        100,
        claim_token=_at(2).isoformat(),
        expected_warned_at=_at(1).isoformat(),
        expected_activity=_at(0).isoformat(),
    )
    closed = await tickets.finish_autoclose_close(db, 100, claim_token=_at(2).isoformat(), closed_by=999)
    assert closed is not None and closed.autoclose_state == "pending_delete"
    due = await tickets.autoclose_due(db, now=_at(2.5))
    assert [(c.action, c.ticket.channel_id) for c in due] == [("delete", 100)]
    assert await tickets.finish_autoclose_delete(db, 100) is True
    assert await tickets.autoclose_due(db, now=_at(2.5)) == []

    # スキップしたチケットを待たせる→、後ろのチケットが上限に潰されない。
    await tickets.open_ticket(db, guild_id=1, channel_id=101, user_id=8)
    await tickets.open_ticket(db, guild_id=1, channel_id=102, user_id=9)
    await db.write("UPDATE tickets SET last_activity_at = ? WHERE channel_id IN (101, 102)", (_at(0).isoformat(),))
    await tickets.update_autoclose_settings(db, 1, enabled=True, inactivity_hours=1, grace_hours=1)
    await tickets.defer_autoclose(db, 101, until=_at(2).isoformat())
    due = await tickets.autoclose_due(db, now=_at(1.5), limit=1)
    assert [(c.action, c.ticket.channel_id) for c in due] == [("warn", 102)]
    assert sorted(await tickets.open_ticket_channels(db)) == [101, 102]
    assert await tickets.defer_autoclose(db, 101, until=_at(0.5).isoformat()) is True
