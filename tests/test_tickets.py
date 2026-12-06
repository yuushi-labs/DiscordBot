from __future__ import annotations

from services import tickets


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
