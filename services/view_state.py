"""永続 View の状態（`message.id` キー、種別＋JSON）を保存する。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from services.database import Database


@dataclass(slots=True)
class ViewState:
    message_id: int
    guild_id: int
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    updated_at: str | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def save(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    kind: str,
    payload: dict[str, Any] | None = None,
) -> ViewState:
    payload = payload or {}
    await db.conn.execute(
        """
        INSERT INTO view_states (message_id, guild_id, kind, payload, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(message_id) DO UPDATE SET
            guild_id = excluded.guild_id,
            kind = excluded.kind,
            payload = excluded.payload,
            updated_at = excluded.updated_at
        """,
        (message_id, guild_id, kind, json.dumps(payload, ensure_ascii=False), _now()),
    )
    await db.conn.commit()
    return ViewState(message_id, guild_id, kind, payload, _now())


async def get(db: Database, message_id: int) -> ViewState | None:
    cursor = await db.conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    return ViewState(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        kind=str(row["kind"]),
        payload=payload,
        updated_at=row["updated_at"],
    )


async def delete(db: Database, message_id: int) -> None:
    await db.conn.execute("DELETE FROM view_states WHERE message_id = ?", (message_id,))
    await db.conn.commit()


async def latest_by_kind(db: Database, guild_id: int, kind: str) -> ViewState | None:
    cursor = await db.conn.execute(
        "SELECT * FROM view_states WHERE guild_id = ? AND kind = ? ORDER BY updated_at DESC LIMIT 1",
        (guild_id, kind),
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    return ViewState(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        kind=str(row["kind"]),
        payload=payload,
        updated_at=row["updated_at"],
    )
