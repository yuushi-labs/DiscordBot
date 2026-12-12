"""緊急ロックダウン（`/panic`）の復旧情報をギルド単位で永続化する。

有効なロックダウンはギルドごとに 1 件だけ。チャンネル権限を変える前に
「変更前の `@everyone` の送信権限」をここへ保存しておき、解除時は保存済みの値だけを復元する。
パネルメッセージの送信に失敗しても復旧できるよう、パネルとは独立して保存する。
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from services.database import Database

# 解除（権限の復元 → finish）と開始（begin）をギルド単位で直列化する。
# DB のトランザクションだけでは、Discord API を待つ間の割り込みを防げない。
_GUILD_LOCKS: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def guild_lock(guild_id: int) -> asyncio.Lock:
    """そのギルドのロックダウン開始・解除を排他するロック（呼び出し側で `async with`）。"""
    return _GUILD_LOCKS[guild_id]


@dataclass(slots=True)
class Lockdown:
    guild_id: int
    panel_message_id: int | None
    previous: dict[str, Any]
    active: bool
    started_at: str
    released_at: str | None
    updated_at: str


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Lockdown:
    try:
        previous = json.loads(row["previous"])
    except (TypeError, ValueError):
        previous = {}
    return Lockdown(
        guild_id=int(row["guild_id"]),
        panel_message_id=int(row["panel_message_id"]) if row["panel_message_id"] is not None else None,
        previous=previous if isinstance(previous, dict) else {},
        active=bool(row["active"]),
        started_at=str(row["started_at"]),
        released_at=row["released_at"],
        updated_at=str(row["updated_at"]),
    )


async def get_active(db: Database, guild_id: int) -> Lockdown | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM lockdowns WHERE guild_id = ? AND active = 1",
            (guild_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def begin(db: Database, guild_id: int, previous: dict[str, Any]) -> Lockdown | None:
    """新しいロックダウンを開始する。すでに有効なものがあれば None を返す。

    開始（権限の取得 → 変更）と解除を排他するため、呼び出し側で `guild_lock()` を
    取ったうえで呼ぶこと。ここで同じロックを取ると、解除中の呼び出しと二重に
    ロックして止まってしまう。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT active FROM lockdowns WHERE guild_id = ?",
            (guild_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and bool(row["active"]):
            return None
        now = _now()
        await conn.execute(
            """
            INSERT INTO lockdowns (guild_id, panel_message_id, previous, active, started_at, released_at, updated_at)
            VALUES (?, NULL, ?, 1, ?, NULL, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                panel_message_id = NULL,
                previous = excluded.previous,
                active = 1,
                started_at = excluded.started_at,
                released_at = NULL,
                updated_at = excluded.updated_at
            """,
            (guild_id, json.dumps(previous, ensure_ascii=False), now, now),
        )
    return await get_active(db, guild_id)


async def set_panel_message(db: Database, guild_id: int, message_id: int) -> None:
    await db.write(
        "UPDATE lockdowns SET panel_message_id = ?, updated_at = ? WHERE guild_id = ? AND active = 1",
        (message_id, _now(), guild_id),
    )


async def finish(
    db: Database,
    guild_id: int,
    *,
    remaining: dict[str, Any] | None = None,
    started_at: str | None = None,
) -> bool:
    """復元結果を保存する。復元できなかったチャンネルが残っていれば有効なまま保持する。

    `started_at` を渡すと、その世代（開始時刻）が一致する行だけを更新する。解除の途中で
    新しいロックダウンが始まった場合に、古い解除が新しい復旧情報を消さないようにするため。
    更新できた（対象の世代がまだ有効だった）場合だけ True を返す。

    解除全体（復元 → `finish()`）は呼び出し側で `guild_lock()` を取って排他すること。
    ここで同じロックを取ると、解除中の呼び出しと二重にロックして止まってしまう。
    """
    remaining = remaining or {}
    now = _now()
    async with db.transaction() as conn:
        if remaining:
            sql = "UPDATE lockdowns SET previous = ?, updated_at = ? WHERE guild_id = ? AND active = 1"
            params: tuple[Any, ...] = (json.dumps(remaining, ensure_ascii=False), now, guild_id)
        else:
            sql = (
                "UPDATE lockdowns SET previous = '{}', active = 0, released_at = ?, updated_at = ? "
                "WHERE guild_id = ? AND active = 1"
            )
            params = (now, now, guild_id)
        if started_at is not None:
            sql += " AND started_at = ?"
            params = (*params, started_at)
        cursor = await conn.execute(sql, params)
        return cursor.rowcount > 0
