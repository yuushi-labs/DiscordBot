"""サーバー構成（チャンネル・ロール・権限）のスナップショット保存。

Discord オブジェクトから dict を組み立てるのは Cog 側の責務。ここは保存と取得だけを行う。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from services.database import Database


@dataclass(slots=True)
class Backup:
    id: int
    guild_id: int
    created_at: str
    payload: dict[str, Any]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Backup:
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    return Backup(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        created_at=str(row["created_at"]),
        payload=payload,
    )


async def create_snapshot(db: Database, *, guild_id: int, payload: dict[str, Any]) -> int:
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "INSERT INTO backups (guild_id, created_at, payload) VALUES (?, ?, ?)",
            (guild_id, _now(), json.dumps(payload, ensure_ascii=False)),
        )
    return int(cursor.lastrowid or 0)


async def latest(db: Database, guild_id: int) -> Backup | None:
    cursor = await db.conn.execute(
        "SELECT * FROM backups WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
        (guild_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def list_snapshots(db: Database, guild_id: int, *, limit: int = 10) -> list[Backup]:
    cursor = await db.conn.execute(
        "SELECT * FROM backups WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (guild_id, limit),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]
