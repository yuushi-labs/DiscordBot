"""抽選（Giveaway）の作成・参加・締切・当選者決定を扱う。

参加ボタンの `custom_id` は固定（`giveaway:join`）で、対象はメッセージ ID から SQLite で引く。
締切は `cogs/giveaway.py` の `tasks.loop` が監視する。
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from services.database import Database

MAX_WINNERS = 20
MAX_PRIZE = 200
_LOCK = asyncio.Lock()


@dataclass(slots=True)
class Giveaway:
    message_id: int
    guild_id: int
    channel_id: int
    host_id: int
    prize: str
    winners: int
    ends_at: str
    ended: bool = False
    created_at: str = ""

    @property
    def ends_datetime(self) -> datetime:
        return datetime.fromisoformat(self.ends_at)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Giveaway:
    return Giveaway(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        host_id=int(row["host_id"]),
        prize=str(row["prize"]),
        winners=int(row["winners"]),
        ends_at=str(row["ends_at"]),
        ended=bool(row["ended"]),
        created_at=str(row["created_at"]),
    )


def clean_prize(prize: str) -> str:
    value = (prize or "").strip()
    if not value:
        raise ValueError("景品を入力してください。")
    if len(value) > MAX_PRIZE:
        raise ValueError(f"景品名は {MAX_PRIZE} 文字以内にしてください。")
    return value


def clean_winners(count: int) -> int:
    value = int(count)
    if value < 1:
        raise ValueError("当選人数は 1 人以上にしてください。")
    if value > MAX_WINNERS:
        raise ValueError(f"当選人数は {MAX_WINNERS} 人までです。")
    return value


async def create(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    channel_id: int,
    host_id: int,
    prize: str,
    seconds: int,
    winners: int = 1,
    now: datetime | None = None,
) -> Giveaway:
    if seconds <= 0:
        raise ValueError("締切は 1 秒以上後にしてください。")
    ends_at = ((now or datetime.now(UTC)) + timedelta(seconds=seconds)).isoformat()
    giveaway = Giveaway(
        message_id=int(message_id),
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        host_id=int(host_id),
        prize=clean_prize(prize),
        winners=clean_winners(winners),
        ends_at=ends_at,
        created_at=_now(),
    )
    await db.conn.execute(
        """
        INSERT INTO giveaways
            (message_id, guild_id, channel_id, host_id, prize, winners, ends_at, ended, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        ON CONFLICT(message_id) DO UPDATE SET
            prize = excluded.prize,
            winners = excluded.winners,
            ends_at = excluded.ends_at
        """,
        (
            giveaway.message_id,
            giveaway.guild_id,
            giveaway.channel_id,
            giveaway.host_id,
            giveaway.prize,
            giveaway.winners,
            giveaway.ends_at,
            giveaway.created_at,
        ),
    )
    await db.conn.commit()
    return giveaway


async def get(db: Database, message_id: int) -> Giveaway | None:
    cursor = await db.conn.execute("SELECT * FROM giveaways WHERE message_id = ?", (int(message_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def join(db: Database, message_id: int, user_id: int) -> str:
    """抽選へ参加する。`joined` / `already` / `ended` / `missing` を返す。"""
    async with _LOCK:
        giveaway = await get(db, message_id)
        if giveaway is None:
            return "missing"
        if giveaway.ended:
            return "ended"
        cursor = await db.conn.execute(
            "INSERT OR IGNORE INTO giveaway_entries (message_id, user_id, created_at) VALUES (?, ?, ?)",
            (int(message_id), int(user_id), _now()),
        )
        inserted = cursor.rowcount
        await cursor.close()
        await db.conn.commit()
    return "joined" if inserted else "already"


async def entries(db: Database, message_id: int) -> list[int]:
    cursor = await db.conn.execute(
        "SELECT user_id FROM giveaway_entries WHERE message_id = ? ORDER BY created_at",
        (int(message_id),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [int(row["user_id"]) for row in rows]


async def entry_count(db: Database, message_id: int) -> int:
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS total FROM giveaway_entries WHERE message_id = ?",
        (int(message_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row else 0


async def list_recent(db: Database, guild_id: int, *, limit: int = 10) -> list[Giveaway]:
    """ギルドの抽選を新しい順に返す。"""
    cursor = await db.conn.execute(
        "SELECT * FROM giveaways WHERE guild_id = ? ORDER BY created_at DESC LIMIT ?",
        (int(guild_id), int(limit)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def due(db: Database, *, now: datetime | None = None, limit: int = 10) -> list[Giveaway]:
    moment = (now or datetime.now(UTC)).isoformat()
    cursor = await db.conn.execute(
        "SELECT * FROM giveaways WHERE ended = 0 AND ends_at <= ? ORDER BY ends_at ASC LIMIT ?",
        (moment, int(limit)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def finish(db: Database, message_id: int) -> bool:
    """締切済みにする（既に締切済みなら `False`）。当選者の決定は呼び出し側。"""
    cursor = await db.conn.execute(
        "UPDATE giveaways SET ended = 1 WHERE message_id = ? AND ended = 0",
        (int(message_id),),
    )
    updated = cursor.rowcount
    await cursor.close()
    await db.conn.commit()
    return bool(updated)


def pick_winners(candidates: list[int], count: int, *, rng: random.Random | None = None) -> list[int]:
    """重複なしで当選者を選ぶ（参加者より当選人数が多い場合は全員）。"""
    unique = list(dict.fromkeys(int(user_id) for user_id in candidates))
    winners = min(max(0, int(count)), len(unique))
    if winners == 0:
        return []
    return (rng or random.Random()).sample(unique, winners)
