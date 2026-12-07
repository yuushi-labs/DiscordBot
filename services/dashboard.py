"""Web ダッシュボードからの設定変更を監査ログとして残す。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from services.database import Database


@dataclass(slots=True)
class AuditLog:
    id: int
    guild_id: int | None
    actor: str
    action: str
    detail: dict[str, Any]
    created_at: str


def _row(row) -> AuditLog:
    try:
        detail = json.loads(row["detail"] or "{}")
    except (TypeError, ValueError):
        detail = {}
    return AuditLog(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]) if row["guild_id"] is not None else None,
        actor=str(row["actor"]),
        action=str(row["action"]),
        detail=detail if isinstance(detail, dict) else {},
        created_at=str(row["created_at"]),
    )


async def record_with_conn(
    conn: aiosqlite.Connection,
    *,
    guild_id: int | None,
    actor: str,
    action: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """既存のトランザクション内で監査ログを 1 件追加する（設定変更と同じ確定にする）。"""
    await conn.execute(
        "INSERT INTO dashboard_audit_logs (guild_id, actor, action, detail, created_at) VALUES (?, ?, ?, ?, ?)",
        (
            int(guild_id) if guild_id is not None else None,
            (actor or "unknown")[:200],
            (action or "unknown")[:100],
            json.dumps(detail or {}, ensure_ascii=False),
            datetime.now(UTC).isoformat(),
        ),
    )


async def record(
    db: Database,
    *,
    guild_id: int | None,
    actor: str,
    action: str,
    detail: dict[str, Any] | None = None,
) -> int:
    """監査ログを 1 件追加する。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "INSERT INTO dashboard_audit_logs (guild_id, actor, action, detail, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                int(guild_id) if guild_id is not None else None,
                (actor or "unknown")[:200],
                (action or "unknown")[:100],
                json.dumps(detail or {}, ensure_ascii=False),
                datetime.now(UTC).isoformat(),
            ),
        )
    return int(cursor.lastrowid or 0)


async def list_logs(
    db: Database,
    guild_id: int | None = None,
    *,
    limit: int = 50,
) -> list[AuditLog]:
    """新しい順に監査ログを返す（`guild_id` 省略で全ギルド）。"""
    if guild_id is None:
        cursor = await db.conn.execute(
            "SELECT * FROM dashboard_audit_logs ORDER BY created_at DESC, id DESC LIMIT ?",
            (int(limit),),
        )
    else:
        cursor = await db.conn.execute(
            """
            SELECT * FROM dashboard_audit_logs
            WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (int(guild_id), int(limit)),
        )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]
