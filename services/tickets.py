"""チケット（サポート問い合わせ）のパネルとチケット状態を扱う。

Discord のチャンネル作成・権限設定は `cogs/tickets.py`。ここでは
「パネルの設定」「誰がどのチャンネルで開いているか」「連番」を SQLite に保存する。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from services.database import Database

MAX_SUPPORT_ROLES = 10
_LOCK = asyncio.Lock()


@dataclass(slots=True)
class TicketPanel:
    message_id: int
    guild_id: int
    channel_id: int
    category_id: int | None = None
    support_role_ids: list[int] = field(default_factory=list)
    counter: int = 0
    created_at: str = ""


@dataclass(slots=True)
class Ticket:
    id: int
    guild_id: int
    channel_id: int
    user_id: int
    status: str = "open"
    created_at: str = ""
    closed_at: str | None = None
    closed_by: int | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _parse_ids(raw: str | None) -> list[int]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    result: list[int] = []
    for value in values if isinstance(values, list) else []:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            continue
    return result


def _panel_row(row) -> TicketPanel:
    return TicketPanel(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        category_id=int(row["category_id"]) if row["category_id"] is not None else None,
        support_role_ids=_parse_ids(row["support_role_ids"]),
        counter=int(row["counter"]),
        created_at=str(row["created_at"]),
    )


def _ticket_row(row) -> Ticket:
    return Ticket(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        user_id=int(row["user_id"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        closed_at=row["closed_at"],
        closed_by=int(row["closed_by"]) if row["closed_by"] is not None else None,
    )


def normalize_support_roles(role_ids: list[int]) -> list[int]:
    unique: list[int] = []
    for role_id in role_ids:
        value = int(role_id)
        if value not in unique:
            unique.append(value)
    if len(unique) > MAX_SUPPORT_ROLES:
        raise ValueError(f"サポートロールは {MAX_SUPPORT_ROLES} 個までです。")
    return unique


def channel_name(username: str, number: int) -> str:
    """チケットチャンネル名（`ticket-0001-username`）を作る。Discord の 100 文字制限に収める。"""
    safe = re.sub(r"[^a-z0-9_-]+", "-", (username or "user").lower()).strip("-")
    safe = safe[:60] or "user"
    return f"ticket-{number:04d}-{safe}"[:100]


async def create_panel(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    channel_id: int,
    category_id: int | None = None,
    support_role_ids: list[int] | None = None,
) -> TicketPanel:
    panel = TicketPanel(
        message_id=int(message_id),
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        category_id=int(category_id) if category_id is not None else None,
        support_role_ids=normalize_support_roles(support_role_ids or []),
        created_at=_now(),
    )
    await db.conn.execute(
        """
        INSERT INTO ticket_panels (message_id, guild_id, channel_id, category_id, support_role_ids, counter, created_at)
        VALUES (?, ?, ?, ?, ?, 0, ?)
        ON CONFLICT(message_id) DO UPDATE SET
            guild_id = excluded.guild_id,
            channel_id = excluded.channel_id,
            category_id = excluded.category_id,
            support_role_ids = excluded.support_role_ids
        """,
        (
            panel.message_id,
            panel.guild_id,
            panel.channel_id,
            panel.category_id,
            json.dumps(panel.support_role_ids),
            panel.created_at,
        ),
    )
    await db.conn.commit()
    return panel


async def get_panel(db: Database, message_id: int) -> TicketPanel | None:
    cursor = await db.conn.execute("SELECT * FROM ticket_panels WHERE message_id = ?", (int(message_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return _panel_row(row) if row else None


async def next_number(db: Database, message_id: int) -> int:
    """パネルごとのチケット連番を 1 つ進めて返す（同時押しでも重複しない）。"""
    async with _LOCK:
        await db.conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.conn.execute(
                "UPDATE ticket_panels SET counter = counter + 1 WHERE message_id = ? RETURNING counter",
                (int(message_id),),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                await db.conn.rollback()
                return 0
            await db.conn.commit()
        except BaseException:
            await db.conn.rollback()
            raise
    return int(row[0])


async def open_ticket(db: Database, *, guild_id: int, channel_id: int, user_id: int) -> Ticket | None:
    """チケットを開く。同じサーバーで既に開いているチケットがあれば `None`。"""
    async with _LOCK:
        existing = await get_open_by_user(db, guild_id, user_id)
        if existing is not None:
            return None
        created = _now()
        cursor = await db.conn.execute(
            """
            INSERT INTO tickets (guild_id, channel_id, user_id, status, created_at)
            VALUES (?, ?, ?, 'open', ?)
            """,
            (int(guild_id), int(channel_id), int(user_id), created),
        )
        ticket_id = int(cursor.lastrowid or 0)
        await cursor.close()
        await db.conn.commit()
    return Ticket(
        id=ticket_id,
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        user_id=int(user_id),
        created_at=created,
    )


async def get_open_by_user(db: Database, guild_id: int, user_id: int) -> Ticket | None:
    cursor = await db.conn.execute(
        "SELECT * FROM tickets WHERE guild_id = ? AND user_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
        (int(guild_id), int(user_id)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _ticket_row(row) if row else None


async def get_by_channel(db: Database, channel_id: int) -> Ticket | None:
    cursor = await db.conn.execute(
        "SELECT * FROM tickets WHERE channel_id = ? ORDER BY id DESC LIMIT 1",
        (int(channel_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _ticket_row(row) if row else None


async def close_ticket(db: Database, channel_id: int, closed_by: int) -> Ticket | None:
    """開いているチケットを閉じる。すでに閉じていれば `None`。"""
    async with _LOCK:
        ticket = await get_by_channel(db, channel_id)
        if ticket is None or ticket.status != "open":
            return None
        closed_at = _now()
        await db.conn.execute(
            "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = ? WHERE id = ?",
            (closed_at, int(closed_by), ticket.id),
        )
        await db.conn.commit()
    return Ticket(
        id=ticket.id,
        guild_id=ticket.guild_id,
        channel_id=ticket.channel_id,
        user_id=ticket.user_id,
        status="closed",
        created_at=ticket.created_at,
        closed_at=closed_at,
        closed_by=int(closed_by),
    )


async def open_count(db: Database, guild_id: int) -> int:
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS total FROM tickets WHERE guild_id = ? AND status = 'open'",
        (int(guild_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row else 0
