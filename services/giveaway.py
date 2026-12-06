"""抽選（Giveaway）の作成・参加・締切・当選者決定を扱う。

参加ボタンの `custom_id` は固定（`giveaway:join`）で、対象はメッセージ ID から SQLite で引く。
締切は `cogs/giveaway.py` の `tasks.loop` が監視する。
"""

from __future__ import annotations

import asyncio
import json
import random
from dataclasses import dataclass, field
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
    required_role_id: int | None = None
    winner_ids: list[int] = field(default_factory=list)

    @property
    def ends_datetime(self) -> datetime:
        return datetime.fromisoformat(self.ends_at)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _parse_ids(raw: str | None) -> list[int]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    result: list[int] = []
    for value in values if isinstance(values, list) else []:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            continue
    return result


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
        required_role_id=int(row["required_role_id"]) if row["required_role_id"] is not None else None,
        winner_ids=_parse_ids(row["winner_ids"]),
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
    required_role_id: int | None = None,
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
        required_role_id=int(required_role_id) if required_role_id is not None else None,
    )
    await db.conn.execute(
        """
        INSERT INTO giveaways
            (message_id, guild_id, channel_id, host_id, prize, winners, ends_at, ended, created_at, required_role_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        ON CONFLICT(message_id) DO UPDATE SET
            prize = excluded.prize,
            winners = excluded.winners,
            ends_at = excluded.ends_at,
            required_role_id = excluded.required_role_id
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
            giveaway.required_role_id,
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


async def leave(db: Database, message_id: int, user_id: int) -> str:
    """抽選から参加を取り消す。`left` / `not_joined` / `ended` / `missing` を返す。"""
    async with _LOCK:
        giveaway = await get(db, message_id)
        if giveaway is None:
            return "missing"
        if giveaway.ended:
            return "ended"
        cursor = await db.conn.execute(
            "DELETE FROM giveaway_entries WHERE message_id = ? AND user_id = ?",
            (int(message_id), int(user_id)),
        )
        removed = cursor.rowcount
        await cursor.close()
        await db.conn.commit()
    return "left" if removed else "not_joined"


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


def has_required_role(role_ids: list[int], giveaway: Giveaway) -> bool:
    """参加に必要なロールを持っているか（条件なしなら常に `True`）。"""
    if giveaway.required_role_id is None:
        return True
    return int(giveaway.required_role_id) in {int(role_id) for role_id in role_ids}


def probability(entries: int, winners: int) -> float:
    """当選確率（%）を返す（参加者 0 なら 0.0）。"""
    if entries <= 0:
        return 0.0
    return min(100.0, max(0, winners) / entries * 100.0)


async def update(
    db: Database,
    message_id: int,
    *,
    prize: str | None = None,
    winners: int | None = None,
    extend_seconds: int | None = None,
    now: datetime | None = None,
) -> Giveaway | None:
    """開催中の抽選を変更する（景品・当選人数・終了時間の延長）。"""
    async with _LOCK:
        giveaway = await get(db, message_id)
        if giveaway is None or giveaway.ended:
            return None
        new_prize = giveaway.prize if prize is None else clean_prize(prize)
        new_winners = giveaway.winners if winners is None else clean_winners(winners)
        ends_at = giveaway.ends_at
        if extend_seconds is not None:
            if extend_seconds <= 0:
                raise ValueError("延長は 1 秒以上で指定してください。")
            base = max(giveaway.ends_datetime, now or datetime.now(UTC))
            ends_at = (base + timedelta(seconds=extend_seconds)).isoformat()
        await db.conn.execute(
            "UPDATE giveaways SET prize = ?, winners = ?, ends_at = ? WHERE message_id = ?",
            (new_prize, new_winners, ends_at, int(message_id)),
        )
        await db.conn.commit()
    return await get(db, message_id)


async def save_winners(db: Database, message_id: int, winners: list[int]) -> None:
    """今回の当選者を保存する（再抽選で既当選者を除外するため）。"""
    await db.conn.execute(
        "UPDATE giveaways SET winner_ids = ? WHERE message_id = ?",
        (json.dumps([int(user_id) for user_id in winners]), int(message_id)),
    )
    await db.conn.commit()


async def reroll(
    db: Database,
    message_id: int,
    *,
    rng: random.Random | None = None,
) -> list[int]:
    """既当選者を除いて再抽選する（当選履歴は積み上げ、全員当選済みなら空）。"""
    giveaway = await get(db, message_id)
    if giveaway is None or not giveaway.ended:
        return []
    candidates = await entries(db, message_id)
    previous = set(giveaway.winner_ids)
    remaining = [user_id for user_id in candidates if user_id not in previous]
    winners = pick_winners(remaining, giveaway.winners, rng=rng)
    if winners:
        await save_winners(db, message_id, [*giveaway.winner_ids, *winners])
    return winners


def pick_winners(candidates: list[int], count: int, *, rng: random.Random | None = None) -> list[int]:
    """重複なしで当選者を選ぶ（参加者より当選人数が多い場合は全員）。"""
    unique = list(dict.fromkeys(int(user_id) for user_id in candidates))
    winners = min(max(0, int(count)), len(unique))
    if winners == 0:
        return []
    return (rng or random.Random()).sample(unique, winners)
