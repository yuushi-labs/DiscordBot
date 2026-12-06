"""永続 View の状態（`message.id` キー、種別＋JSON）を保存する。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from services.database import Database

# pending → executing / canceled の遷移を排他にする（実行とキャンセルの同時進行を防ぐ）。
_CLAIM_LOCK = asyncio.Lock()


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


async def claim(db: Database, message_id: int, kind: str, *, status: str = "executing") -> ViewState | None:
    """状態が `pending` のときだけ `status` へ原子的に遷移させる。

    すでに実行中・実行済み・キャンセル済みなら None を返す。
    取得した側だけがその確認メッセージを進められる。
    """
    async with _CLAIM_LOCK:
        await db.conn.execute("BEGIN IMMEDIATE")
        try:
            state = await get(db, message_id)
            if state is None or state.kind != kind:
                await db.conn.rollback()
                return None
            current = str(state.payload.get("status") or "pending")
            if current != "pending":
                await db.conn.rollback()
                return None
            payload = {**state.payload, "status": status}
            await db.conn.execute(
                "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
                (json.dumps(payload, ensure_ascii=False), _now(), message_id),
            )
            await db.conn.commit()
        except BaseException:
            await db.conn.rollback()
            raise
    return ViewState(message_id, state.guild_id, state.kind, payload, _now())


async def release_claim(db: Database, message_id: int) -> bool:
    """実行に失敗した確認を `pending` に戻し、再試行できるようにする。"""
    async with _CLAIM_LOCK:
        await db.conn.execute("BEGIN IMMEDIATE")
        try:
            state = await get(db, message_id)
            if state is None:
                await db.conn.rollback()
                return False
            payload = {**state.payload, "status": "pending"}
            await db.conn.execute(
                "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
                (json.dumps(payload, ensure_ascii=False), _now(), message_id),
            )
            await db.conn.commit()
        except BaseException:
            await db.conn.rollback()
            raise
    return True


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
