"""`/setup` ウィザードの進行状態（`message.id` キー、JSON ドラフト）。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services import tuning
from services.database import Database

# 同じ `message.id` への並行操作で、片方の変更が消えないよう直列化する。
_UPDATE_LOCK = asyncio.Lock()


@dataclass(slots=True)
class SetupSession:
    message_id: int
    guild_id: int
    step: str
    draft: dict[str, Any] = field(default_factory=dict)
    updated_at: str | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def create(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    step: str,
    draft: dict[str, Any] | None = None,
) -> SetupSession:
    draft = draft or {}
    await db.conn.execute(
        "INSERT OR REPLACE INTO setup_sessions (message_id, guild_id, step, draft, updated_at) VALUES (?, ?, ?, ?, ?)",
        (message_id, guild_id, step, json.dumps(draft, ensure_ascii=False), _now()),
    )
    await db.conn.commit()
    return SetupSession(message_id, guild_id, step, draft, _now())


async def get(db: Database, message_id: int) -> SetupSession | None:
    cursor = await db.conn.execute("SELECT * FROM setup_sessions WHERE message_id = ?", (message_id,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return None
    try:
        draft = json.loads(row["draft"])
    except (TypeError, ValueError):
        draft = {}
    return SetupSession(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        step=str(row["step"]),
        draft=draft,
        updated_at=row["updated_at"],
    )


async def update(
    db: Database,
    message_id: int,
    *,
    step: str | None = None,
    draft: dict[str, Any] | None = None,
) -> SetupSession | None:
    async with _UPDATE_LOCK:
        await db.conn.execute("BEGIN IMMEDIATE")
        try:
            session = await get(db, message_id)
            if session is None:
                await db.conn.rollback()
                return None
            new_step = step if step is not None else session.step
            new_draft = {**session.draft, **draft} if draft is not None else session.draft
            updated_at = _now()
            await db.conn.execute(
                "UPDATE setup_sessions SET step = ?, draft = ?, updated_at = ? WHERE message_id = ?",
                (new_step, json.dumps(new_draft, ensure_ascii=False), updated_at, message_id),
            )
            await db.conn.commit()
        except BaseException:
            await db.conn.rollback()
            raise
    return SetupSession(message_id, session.guild_id, new_step, new_draft, updated_at)


async def delete(db: Database, message_id: int) -> None:
    await db.conn.execute("DELETE FROM setup_sessions WHERE message_id = ?", (message_id,))
    await db.conn.commit()


async def cleanup_old(db: Database, *, hours: int | None = None, now: datetime | None = None) -> int:
    """最終更新が指定時間より古いセッションを削除し、削除件数を返す。

    定期削除の仕組みではなく、`cogs/setup.py` の `cog_unload()` から呼ばれる。
    """
    hours = tuning.SETUP_SESSION_TTL_HOURS if hours is None else hours
    cutoff = ((now or datetime.now(UTC)) - timedelta(hours=hours)).isoformat()
    cursor = await db.conn.execute("DELETE FROM setup_sessions WHERE updated_at < ?", (cutoff,))
    await db.conn.commit()
    return cursor.rowcount
