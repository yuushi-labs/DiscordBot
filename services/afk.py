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
    mention_count: int = 0


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> AfkState:
    return AfkState(
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        reason=str(row["reason"]),
        since=str(row["since"]),
        mention_count=int(row["mention_count"]) if row["mention_count"] is not None else 0,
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
        mention_count=0,
    )
    await db.write(
        """
        INSERT INTO afk_states (guild_id, user_id, reason, since, mention_count)
        VALUES (?, ?, ?, ?, 0)
        ON CONFLICT(guild_id, user_id) DO UPDATE SET
            reason = excluded.reason,
            since = excluded.since,
            mention_count = 0
        """,
        (state.guild_id, state.user_id, state.reason, state.since),
    )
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
    """AFK を解除し、解除前の状態を返す（登録が無ければ `None`）。

    取得と削除を同じトランザクションで行い、並行して解除された場合は
    片方だけが状態を返す（二重解除や古いメンション件数の返却を防ぐ）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM afk_states WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        await conn.execute(
            "DELETE FROM afk_states WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
    return _row(row)


async def increment_mention(db: Database, guild_id: int, user_id: int) -> int:
    """離席中のメンション件数を 1 増やし、増加後の件数を返す（登録が無ければ 0）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE afk_states SET mention_count = mention_count + 1
            WHERE guild_id = ? AND user_id = ?
            RETURNING mention_count
            """,
            (int(guild_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["mention_count"]) if row else 0


def format_elapsed(seconds: float) -> str:
    """離席時間を `12分` / `1時間5分` のように表す（純粋関数）。"""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "1分未満"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}分"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}時間{minutes}分" if minutes else f"{hours}時間"
    days, hours = divmod(hours, 24)
    return f"{days}日{hours}時間" if hours else f"{days}日"


def summary(state: AfkState, *, now: datetime | None = None) -> str:
    """解除時の「おかえりなさい」に添える離席時間とメンション件数（純粋関数）。"""
    try:
        since = datetime.fromisoformat(state.since)
    except (TypeError, ValueError):
        elapsed = "不明"
    else:
        reference = now or datetime.now(UTC)
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        elapsed = format_elapsed((reference - since).total_seconds())
    return f"離席時間: {elapsed} ／ 離席中のメンション: {int(state.mention_count)} 件"
