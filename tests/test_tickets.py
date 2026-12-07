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
