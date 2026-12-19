"""警告・処罰履歴の記録と照会。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from services import tuning
from services.database import Database, clamp_limit
from services.search import like_pattern

ACTION_WARN = "warn"
ACTION_TIMEOUT = "timeout"
ACTION_KICK = "kick"
ACTION_BAN = "ban"
ACTION_UNBAN = "unban"
ACTION_PURGE = "purge"
ACTION_LOCK = "lock"
ACTION_UNLOCK = "unlock"
ACTION_SLOWMODE = "slowmode"
ACTION_QUARANTINE = "quarantine"
ACTION_ANTINUKE = "antinuke"

ACTION_LABELS: dict[str, str] = {
    ACTION_WARN: "警告",
    ACTION_TIMEOUT: "タイムアウト",
    ACTION_KICK: "キック",
    ACTION_BAN: "BAN",
    ACTION_UNBAN: "BAN 解除",
    ACTION_PURGE: "一括削除",
    ACTION_LOCK: "ロック",
    ACTION_UNLOCK: "ロック解除",
    ACTION_SLOWMODE: "低速モード",
    ACTION_QUARANTINE: "隔離",
    ACTION_ANTINUKE: "Anti-Nuke",
}

MAX_TIMEOUT_SECONDS = tuning.MAX_TIMEOUT_DAYS * 24 * 60 * 60


@dataclass(slots=True)
class Punishment:
    id: int
    guild_id: int
    user_id: int
    moderator_id: int | None
    action: str
    reason: str | None
    expires_at: str | None
    created_at: str
    message_id: int | None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def clamp_timeout_seconds(seconds: float) -> int:
    """Discord のタイムアウト上限（28 日）に丸める（inf / nan・巨大整数でも例外にしない）。"""
    if isinstance(seconds, int) and not isinstance(seconds, bool):
        return max(0, min(seconds, MAX_TIMEOUT_SECONDS))
    try:
        value = float(seconds)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(value) or value <= 0:
        return 0
    return min(int(value), MAX_TIMEOUT_SECONDS)


def clamp_timeout_minutes(minutes: float) -> int:
    if isinstance(minutes, int) and not isinstance(minutes, bool):
        return max(0, min(minutes, MAX_TIMEOUT_SECONDS // 60))
    try:
        value = float(minutes)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(value) or value <= 0:
        return 0
    return min(int(value), MAX_TIMEOUT_SECONDS // 60)


def expiry_after(seconds: float, *, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return (now + timedelta(seconds=clamp_timeout_seconds(seconds))).isoformat()


async def record(
    db: Database,
    *,
    guild_id: int,
    user_id: int,
    moderator_id: int | None,
    action: str,
    reason: str | None = None,
    expires_at: str | None = None,
    message_id: int | None = None,
) -> int:
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO punishments
                (guild_id, user_id, moderator_id, action, reason, expires_at, created_at, message_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, moderator_id, action, reason, expires_at, _now(), message_id),
        )
    return int(cursor.lastrowid or 0)


def _row(row) -> Punishment:
    return Punishment(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        moderator_id=int(row["moderator_id"]) if row["moderator_id"] is not None else None,
        action=str(row["action"]),
        reason=row["reason"],
        expires_at=row["expires_at"],
        created_at=str(row["created_at"]),
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,
    )


async def history_for_user(db: Database, guild_id: int, user_id: int, *, limit: int = 10) -> list[Punishment]:
    cursor = await db.conn.execute(
        """
        SELECT * FROM punishments
        WHERE guild_id = ? AND user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        (guild_id, user_id, clamp_limit(limit, default=10, maximum=100)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


def _where(guild_id: int, query: str | None, since: str | None) -> tuple[str, list]:
    """処罰履歴の絞り込み条件（期間・キーワード）を組み立てる。"""
    sql = " WHERE guild_id = ?"
    params: list = [guild_id]
    if since:
        sql += " AND created_at >= ?"
        params.append(since)
    text = (query or "").strip()
    if text:
        like = like_pattern(text)
        sql += (
            " AND (action LIKE ? ESCAPE '\\' OR reason LIKE ? ESCAPE '\\'"
            " OR CAST(user_id AS TEXT) LIKE ? ESCAPE '\\' OR CAST(moderator_id AS TEXT) LIKE ? ESCAPE '\\')"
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
) -> list[Punishment]:
    """新しい順に処罰履歴を返す。`query`・`since`（ISO 8601）・`offset` で絞り込む。"""
    where, params = _where(guild_id, query, since)
    sql = "SELECT * FROM punishments" + where + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
    cursor = await db.conn.execute(sql, tuple(params))
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def count(db: Database, guild_id: int, *, query: str | None = None, since: str | None = None) -> int:
    """絞り込み条件に合う処罰履歴の総件数を返す。"""
    where, params = _where(guild_id, query, since)
    cursor = await db.conn.execute("SELECT COUNT(*) FROM punishments" + where, tuple(params))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row[0]) if row else 0


async def enforced_actions(db: Database, guild_id: int, user_id: int, *, limit: int = 50) -> set[str]:
    """過去に実行した処置の種類を返す（BAN の前提確認に使う）。"""
    cursor = await db.conn.execute(
        """
        SELECT DISTINCT action FROM punishments
        WHERE guild_id = ? AND user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        (guild_id, user_id, clamp_limit(limit, default=10, maximum=100)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return {str(row["action"]) for row in rows}
