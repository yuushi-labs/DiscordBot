"""抽選（Giveaway）の作成・参加・締切・当選者決定を扱う。

参加ボタンの `custom_id` は固定（`giveaway:join`）で、対象はメッセージ ID から SQLite で引く。
締切は `cogs/giveaway.py` の `tasks.loop` が監視する。
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime

from services import timeutil
from services.database import Database, clamp_limit

MAX_WINNERS = 20
MAX_PRIZE = 200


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
    def ends_datetime(self) -> datetime | None:
        return timeutil.parse_datetime(self.ends_at)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _is_expired(giveaway: Giveaway, *, now: datetime | None = None) -> bool:
    """締切時刻を過ぎているか（自動締切の実行前でも参加・取り消しを止める）。"""
    ends = timeutil.parse_datetime(giveaway.ends_at)
    if ends is None:
        return False
    return ends <= (timeutil.parse_datetime(now) or datetime.now(UTC))


def _parse_ids(raw: str | None) -> list[int]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    result: list[int] = []
    for value in values if isinstance(values, list) else []:
        # `bool` は ID ではない（JSON の `true` がユーザー ID 1 にならないようにする）。
        if isinstance(value, bool):
            continue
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
    ended: bool = False,
) -> Giveaway:
    """抽選を登録する。

    `ended=True` は「まだ開催中ではない」準備中の行（描画に成功するまで自動締切の
    対象にしない）。投稿を描画したら `activate()` で開催中にする。
    """
    if seconds <= 0:
        raise ValueError("締切は 1 秒以上後にしてください。")
    ends_at = timeutil.iso_after(timeutil.clamp_seconds(seconds), now=now)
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
        ended=bool(ended),
    )
    await db.write(
        """
        INSERT INTO giveaways
            (message_id, guild_id, channel_id, host_id, prize, winners, ends_at, ended, created_at, required_role_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(message_id) DO NOTHING
        """,
        (
            giveaway.message_id,
            giveaway.guild_id,
            giveaway.channel_id,
            giveaway.host_id,
            giveaway.prize,
            giveaway.winners,
            giveaway.ends_at,
            1 if giveaway.ended else 0,
            giveaway.created_at,
            giveaway.required_role_id,
        ),
    )
    # 同じメッセージ ID での再作成は、終了状態・参加者・当選者を転がさない（DB を正とする）。
    stored = await get(db, giveaway.message_id)
    return stored or giveaway


async def get(db: Database, message_id: int) -> Giveaway | None:
    """抽選を返す（参加・終了の判断に使う。トランザクション内からは同じ接続を使う）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM giveaways WHERE message_id = ?", (int(message_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def join(db: Database, message_id: int, user_id: int, *, now: datetime | None = None) -> str:
    """抽選へ参加する。`joined` / `already` / `ended` / `missing` を返す。"""
    async with db.transaction() as conn:
        giveaway = await get(db, message_id)
        if giveaway is None:
            return "missing"
        if giveaway.ended or _is_expired(giveaway, now=now):
            return "ended"
        cursor = await conn.execute(
            "INSERT OR IGNORE INTO giveaway_entries (message_id, user_id, created_at) VALUES (?, ?, ?)",
            (int(message_id), int(user_id), _now()),
        )
        inserted = cursor.rowcount
        await cursor.close()
    return "joined" if inserted else "already"


async def leave(db: Database, message_id: int, user_id: int, *, now: datetime | None = None) -> str:
    """抽選から参加を取り消す。`left` / `not_joined` / `ended` / `missing` を返す。"""
    async with db.transaction() as conn:
        giveaway = await get(db, message_id)
        if giveaway is None:
            return "missing"
        if giveaway.ended or _is_expired(giveaway, now=now):
            return "ended"
        cursor = await conn.execute(
            "DELETE FROM giveaway_entries WHERE message_id = ? AND user_id = ?",
            (int(message_id), int(user_id)),
        )
        removed = cursor.rowcount
        await cursor.close()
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
        (int(guild_id), clamp_limit(limit, default=10, maximum=100)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def due(db: Database, *, now: datetime | None = None, limit: int = 10) -> list[Giveaway]:
    """締切時刻が来た未終了の抽選（壊れた期限の行で後続を止めないようページングする）。"""
    moment = timeutil.parse_datetime(now) or datetime.now(UTC)
    wanted = max(1, min(int(limit), 200))
    items: list[Giveaway] = []
    last_id = 0
    while len(items) < wanted:
        cursor = await db.conn.execute(
            "SELECT * FROM giveaways WHERE ended = 0 AND message_id > ? ORDER BY message_id ASC LIMIT 200",
            (last_id,),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        if not rows:
            break
        last_id = int(rows[-1]["message_id"])
        for row in rows:
            item = _row(row)
            ends = timeutil.parse_datetime(item.ends_at)
            if ends is not None and ends <= moment:
                items.append(item)
                if len(items) >= wanted:
                    break
        if len(rows) < 200:
            break
    return items


async def finish_and_pick(
    db: Database,
    message_id: int,
    *,
    expected_ends_at: str | None = None,
    rng: random.Random | None = None,
) -> tuple[bool, list[int], int]:
    """締切と初回当選者の確定を 1 つのトランザクションで行う。

    戻り値は `(締め切ったか, 当選者, 参加者数)`。すでに締切済み、または
    `expected_ends_at` が現在の期限と違う（延長された）場合は `False` を返し、
    保存済みの当選者と参加者数をそのまま返す（結果を上書きしない）。
    通知はコミット後に呼び出し側が行う。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM giveaways WHERE message_id = ?", (int(message_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return False, [], 0
        item = _row(row)
        cursor = await conn.execute(
            "SELECT user_id FROM giveaway_entries WHERE message_id = ? ORDER BY created_at",
            (int(message_id),),
        )
        entries_rows = await cursor.fetchall()
        await cursor.close()
        candidates = [int(entry["user_id"]) for entry in entries_rows]
        if item.ended or (expected_ends_at is not None and item.ends_at != expected_ends_at):
            return False, list(item.winner_ids), len(candidates)
        winners = pick_winners(candidates, item.winners, rng=rng)
        if winners:
            await conn.execute(
                "UPDATE giveaways SET ended = 1, winner_ids = ? WHERE message_id = ? AND ended = 0",
                (json.dumps([int(user_id) for user_id in winners]), int(message_id)),
            )
        else:
            await conn.execute(
                "UPDATE giveaways SET ended = 1 WHERE message_id = ? AND ended = 0",
                (int(message_id),),
            )
    return True, winners, len(candidates)


async def finish(db: Database, message_id: int, *, expected_ends_at: str | None = None) -> bool:
    """締切済みにする（既に締切済みなら `False`）。当選者の決定は呼び出し側。

    `expected_ends_at` を渡すと、その期限のままの抽選だけを締め切る（自動締切が
    `due()` で取得した後に延長された場合に、延長前の期限で終了しない）。
    手動の締切では渡さない。
    """
    sql = "UPDATE giveaways SET ended = 1 WHERE message_id = ? AND ended = 0"
    params: tuple[object, ...] = (int(message_id),)
    if expected_ends_at is not None:
        sql += " AND ends_at = ?"
        params = (*params, expected_ends_at)
    updated = await db.write(sql, params)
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
    async with db.transaction() as conn:
        giveaway = await get(db, message_id)
        if giveaway is None or giveaway.ended:
            return None
        new_prize = giveaway.prize if prize is None else clean_prize(prize)
        new_winners = giveaway.winners if winners is None else clean_winners(winners)
        ends_at = giveaway.ends_at
        if extend_seconds is not None:
            if extend_seconds <= 0:
                raise ValueError("延長は 1 秒以上で指定してください。")
            base = max(
                timeutil.parse_datetime(giveaway.ends_at) or (timeutil.parse_datetime(now) or datetime.now(UTC)),
                timeutil.parse_datetime(now) or datetime.now(UTC),
            )
            ends_at = timeutil.iso_after(timeutil.clamp_seconds(extend_seconds), now=base)
        await conn.execute(
            "UPDATE giveaways SET prize = ?, winners = ?, ends_at = ? WHERE message_id = ?",
            (new_prize, new_winners, ends_at, int(message_id)),
        )
    return await get(db, message_id)


async def activate(db: Database, message_id: int) -> bool:
    """準備中（`ended = 1`）で登録した抽選を開催中にする。

    投稿の描画に成功したときだけ呼ぶ。準備中の行は `due()` の対象にならないため、
    描画に失敗したまま終了しても「当選者 0 人の結果」が流れることはない。
    """
    updated = await db.write(
        "UPDATE giveaways SET ended = 0 WHERE message_id = ? AND ended = 1",
        (int(message_id),),
    )
    return bool(updated)


async def remove(db: Database, message_id: int) -> bool:
    """抽選の登録を取り消す（Web からの開始が途中で失敗したときの後始末）。"""
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM giveaway_entries WHERE message_id = ?", (int(message_id),))
        cursor = await conn.execute("DELETE FROM giveaways WHERE message_id = ?", (int(message_id),))
        removed = cursor.rowcount
        await cursor.close()
    return bool(removed)


async def save_winners(db: Database, message_id: int, winners: list[int]) -> None:
    """今回の当選者を保存する（再抽選で既当選者を除外するため）。"""
    await db.write(
        "UPDATE giveaways SET winner_ids = ? WHERE message_id = ?",
        (json.dumps([int(user_id) for user_id in winners]), int(message_id)),
    )


async def reroll(
    db: Database,
    message_id: int,
    *,
    rng: random.Random | None = None,
) -> list[int]:
    """既当選者を除いて再抽選する（当選履歴は積み上げ、全員当選済みなら空）。"""
    async with db.transaction() as conn:
        giveaway = await get(db, message_id)
        if giveaway is None or not giveaway.ended:
            return []
        cursor = await conn.execute(
            "SELECT user_id FROM giveaway_entries WHERE message_id = ? ORDER BY created_at",
            (int(message_id),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        candidates = [int(row["user_id"]) for row in rows]
        previous = set(giveaway.winner_ids)
        remaining = [user_id for user_id in candidates if user_id not in previous]
        winners = pick_winners(remaining, giveaway.winners, rng=rng)
        if winners:
            await conn.execute(
                "UPDATE giveaways SET winner_ids = ? WHERE message_id = ?",
                (json.dumps([int(user_id) for user_id in [*giveaway.winner_ids, *winners]]), int(message_id)),
            )
    return winners


def pick_winners(candidates: list[int], count: int, *, rng: random.Random | None = None) -> list[int]:
    """重複なしで当選者を選ぶ（参加者より当選人数が多い場合は全員）。

    抽選の公平性のため、既定は暗号論的乱数（`SystemRandom`）を使う。
    """
    unique = list(dict.fromkeys(int(user_id) for user_id in candidates))
    winners = min(max(0, int(count)), len(unique))
    if winners == 0:
        return []
    return (rng or random.SystemRandom()).sample(unique, winners)
