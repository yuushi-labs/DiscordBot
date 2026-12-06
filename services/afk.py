"""AFK（離席中）状態の保存と判定を扱う。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from services.database import Database

MAX_REASON = 200
DEFAULT_REASON = "理由はありません"


@dataclass(slots=True)
class AfkState:
    guild_id: int
    user_id: int
    reason: str
    since: str


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> AfkState:
    return AfkState(
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        reason=str(row["reason"]),
        since=str(row["since"]),
    )


def clean_reason(reason: str | None) -> str:
    value = (reason or "").strip()
    if not value:
        return DEFAULT_REASON
    if len(value) > MAX_REASON:
        raise ValueError(f"理由は {MAX_REASON} 文字以内にしてください。")
    return value


async def set_afk(db: Database, guild_id: int, user_id: int, reason: str | None = None) -> AfkState:
    state = AfkState(
        guild_id=int(guild_id),
        user_id=int(user_id),
        reason=clean_reason(reason),
        since=_now(),
    )
    await db.conn.execute(
        """
        INSERT INTO afk_states (guild_id, user_id, reason, since)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(guild_id, user_id) DO UPDATE SET
            reason = excluded.reason,
            since = excluded.since
        """,
        (state.guild_id, state.user_id, state.reason, state.since),
    )
    await db.conn.commit()
    return state


async def get_afk(db: Database, guild_id: int, user_id: int) -> AfkState | None:
    cursor = await db.conn.execute(
        "SELECT * FROM afk_states WHERE guild_id = ? AND user_id = ?",
        (int(guild_id), int(user_id)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def clear_afk(db: Database, guild_id: int, user_id: int) -> AfkState | None:
    """AFK を解除し、解除前の状態を返す（登録が無ければ `None`）。"""
    state = await get_afk(db, guild_id, user_id)
    if state is None:
        return None
    await db.conn.execute(
        "DELETE FROM afk_states WHERE guild_id = ? AND user_id = ?",
        (int(guild_id), int(user_id)),
    )
    await db.conn.commit()
    return state
