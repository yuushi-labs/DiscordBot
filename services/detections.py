"""荒らし検知ログの記録と、誤検知解除（一度きり）の管理。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from services.database import Database


@dataclass(slots=True)
class Detection:
    id: int
    guild_id: int
    user_id: int
    channel_id: int | None
    message_id: int | None
    rule: str
    heat: float
    action: str
    dry_run: bool
    created_at: str
    released_at: str | None
    released_by: int | None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Detection:
    return Detection(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        channel_id=int(row["channel_id"]) if row["channel_id"] is not None else None,
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,
        rule=str(row["rule"]),
        heat=float(row["heat"]),
        action=str(row["action"]),
        dry_run=bool(row["dry_run"]),
        created_at=str(row["created_at"]),
        released_at=row["released_at"],
        released_by=int(row["released_by"]) if row["released_by"] is not None else None,
    )


async def record(
    db: Database,
    *,
    guild_id: int,
    user_id: int,
    rule: str,
    heat: float,
    action: str,
    dry_run: bool,
    channel_id: int | None = None,
    message_id: int | None = None,
) -> int:
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO detections
                (guild_id, user_id, channel_id, message_id, rule, heat, action, dry_run, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, channel_id, message_id, rule, heat, action, int(dry_run), _now()),
        )
    return int(cursor.lastrowid or 0)


async def get(db: Database, detection_id: int) -> Detection | None:
    cursor = await db.conn.execute("SELECT * FROM detections WHERE id = ?", (detection_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def mark_released(db: Database, detection_id: int, released_by: int) -> bool:
    """未解除のものだけを解除する。2 回目以降は False（`released_at` は一度きり）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE detections SET released_at = ?, released_by = ? WHERE id = ? AND released_at IS NULL",
            (_now(), released_by, detection_id),
        )
    return cursor.rowcount > 0


async def release_and_reset_heat(
    db: Database, detection_id: int, *, guild_id: int, user_id: int, released_by: int
) -> bool:
    """検知の解除と Heat のリセットを同じトランザクションで行う。

    片方だけ成功して「解除済みなのに Heat が残る」状態を防ぐ（Web と Bot の解除で共用）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE detections SET released_at = ?, released_by = ? WHERE id = ? AND released_at IS NULL",
            (_now(), int(released_by), int(detection_id)),
        )
        released = cursor.rowcount
        await cursor.close()
        if not released:
            return False
        await conn.execute("DELETE FROM heat_state WHERE guild_id = ? AND user_id = ?", (int(guild_id), int(user_id)))
    return True


async def recent(db: Database, guild_id: int, *, limit: int = 20) -> list[Detection]:
    cursor = await db.conn.execute(
        "SELECT * FROM detections WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (guild_id, limit),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]
