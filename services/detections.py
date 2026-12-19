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


# タイムアウト・隔離を実際にかけ得る検知の `action` の目印。
# 記録される `action` は自由文（`処置: \`timeout\`` / `delete+timeout` / `failed` など）なので、
# 完全一致では拾えない。実処置の段階名を含むものだけを「処置を伴う検知」とみなす。
_PUNISHING_ACTIONS = ("timeout", "quarantine", "隔離")


async def has_newer(db: Database, guild_id: int, user_id: int, detection_id: int) -> bool:
    """その人にもっと新しい「処置を伴う」検知があるか（解除済みのアラートで処置を消さないため）。

    解除済みの検知のボタンは Discord に残り続けるため、その人がその後にもう一度検知されて
    タイムアウト・隔離をかけられている場合、いまかかっている処置は新しい検知によるものかも
    しれない。誤って解除しないよう、呼び出し側はこれが True のときは自動解除しない。

    お試し監視（`dry_run`）・解除済み・タイムアウト／隔離をかけていない検知（警告だけ・
    削除だけ・AI の加点だけなど）は数えない（数えると、正当な解除まで止まってしまう）。
    """
    clause = " OR ".join("action LIKE ?" for _ in _PUNISHING_ACTIONS)
    params: list[object] = [int(guild_id), int(user_id), int(detection_id)]
    params.extend(f"%{word}%" for word in _PUNISHING_ACTIONS)
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM detections WHERE guild_id = ? AND user_id = ? AND id > ?"
            " AND dry_run = 0 AND released_at IS NULL"
            f" AND ({clause}) LIMIT 1",
            tuple(params),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


def _where(guild_id: int, query: str | None, since: str | None) -> tuple[str, list]:
    """検知ログの絞り込み条件（期間・キーワード）を組み立てる。"""
    sql = " WHERE guild_id = ?"
    params: list = [guild_id]
    if since:
        sql += " AND created_at >= ?"
        params.append(since)
    text = (query or "").strip()
    if text:
        like = like_pattern(text)
        sql += (
            " AND (rule LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\'"
            " OR CAST(user_id AS TEXT) LIKE ? ESCAPE '\\' OR CAST(channel_id AS TEXT) LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like, like])
    return sql, params


async def recent(
    db: Database,
    guild_id: int,
    *,
    limit: int = 20,
    query: str | None = None,
    since: str | None = None,
    offset: int = 0,
) -> list[Detection]:
    """新しい順に検知を返す。`query`・`since`（ISO 8601）・`offset` で絞り込む。"""
    where, params = _where(guild_id, query, since)
    sql = "SELECT * FROM detections" + where + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
    cursor = await db.conn.execute(sql, tuple(params))
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def count(db: Database, guild_id: int, *, query: str | None = None, since: str | None = None) -> int:
    """絞り込み条件に合う検知ログの総件数を返す（ページングの表示用）。"""
    where, params = _where(guild_id, query, since)
    cursor = await db.conn.execute("SELECT COUNT(*) FROM detections" + where, tuple(params))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row[0]) if row else 0
