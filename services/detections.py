"""荒らし検知ログの記録と、誤検知解除（一度きり）の管理。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from services import dashboard, heat
from services.database import Database
from services.search import like_pattern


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
    """検知 1 件を返す（誤検知解除の判断に使うため `db.read()` で読む）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM detections WHERE id = ?", (detection_id,))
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
    db: Database,
    detection_id: int,
    *,
    guild_id: int,
    user_id: int,
    released_by: int,
    audit: dict | None = None,
) -> bool:
    """検知の解除と Heat のリセットを同じトランザクションで行う。

    片方だけ成功して「解除済みなのに Heat が残る」状態を防ぐ（Web と Bot の解除で共用）。
    `audit` を渡すと、解除と同じトランザクションで監査ログ（誰が解除したか）も残す。
    ";"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE detections SET released_at = ?, released_by = ?
            WHERE id = ? AND guild_id = ? AND user_id = ? AND released_at IS NULL
            """,
            (_now(), int(released_by), int(detection_id), int(guild_id), int(user_id)),
        )
        released = cursor.rowcount
        await cursor.close()
        if not released:
            return False
        await heat.clear_heat_with_conn(conn, guild_id, user_id)
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "detection.release"),
                detail=dict(audit.get("detail") or {}),
                actor_id=audit.get("actor_id"),
                dev=bool(audit.get("dev")),
            )
    return True


async def has_newer(db: Database, guild_id: int, user_id: int, detection_id: int) -> bool:
    """その人にもっと新しい検知があるか（解除済みの古いアラートで処置を消さないための確認）。

    解除済みの検知のボタンは Discord に残り続けるため、その人がその後にもう一度検知されている
    場合、いまかかっている処置は新しい検知によるものかもしれない。誤って解除しないよう、
    呼び出し側はこれが True のときは自動解除しない。
    """
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM detections WHERE guild_id = ? AND user_id = ? AND id > ? LIMIT 1",
            (int(guild_id), int(user_id), int(detection_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def recent(db: Database, guild_id: int, *, limit: int = 20, query: str | None = None) -> list[Detection]:
    """新しい順に検知を返す。`query` を渡すとルール・処置・ユーザー ID で絞り込む。"""
    sql = "SELECT * FROM detections WHERE guild_id = ?"
    params: list = [guild_id]
    text = (query or "").strip()
    if text:
        like = like_pattern(text)
        sql += (
            " AND (rule LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\'"
            " OR CAST(user_id AS TEXT) LIKE ? ESCAPE '\\' OR CAST(channel_id AS TEXT) LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like, like])
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    cursor = await db.conn.execute(sql, tuple(params))
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]
