"""緊急ロックダウン（`/panic`）の復旧情報をギルド単位で永続化する。

有効なロックダウンはギルドごとに 1 件だけ。チャンネル権限を変える前に
「変更前の `@everyone` の送信権限」をここへ保存しておき、解除時は保存済みの値だけを復元する。
パネルメッセージの送信に失敗しても復旧できるよう、パネルとは独立して保存する。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from services.database import Database

# read-modify-write を同一プロセス内で直列化する（DB 側でも BEGIN IMMEDIATE を使う）。
_LOCK = asyncio.Lock()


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
    cursor = await db.conn.execute(
        "SELECT * FROM lockdowns WHERE guild_id = ? AND active = 1",
        (guild_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def begin(db: Database, guild_id: int, previous: dict[str, Any]) -> Lockdown | None:
    """新しいロックダウンを開始する。すでに有効なものがあれば None を返す。"""
    async with _LOCK:
        await db.conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.conn.execute(
                "SELECT active FROM lockdowns WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is not None and bool(row["active"]):
                await db.conn.rollback()
                return None
            now = _now()
            await db.conn.execute(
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
            await db.conn.commit()
        except BaseException:
            await db.conn.rollback()
            raise
    return await get_active(db, guild_id)


async def set_panel_message(db: Database, guild_id: int, message_id: int) -> None:
    await db.conn.execute(
        "UPDATE lockdowns SET panel_message_id = ?, updated_at = ? WHERE guild_id = ? AND active = 1",
        (message_id, _now(), guild_id),
    )
    await db.conn.commit()


async def finish(db: Database, guild_id: int, *, remaining: dict[str, Any] | None = None) -> None:
    """復元結果を保存する。復元できなかったチャンネルが残っていれば有効なまま保持する。"""
    remaining = remaining or {}
    now = _now()
    if remaining:
        await db.conn.execute(
            "UPDATE lockdowns SET previous = ?, updated_at = ? WHERE guild_id = ? AND active = 1",
            (json.dumps(remaining, ensure_ascii=False), now, guild_id),
        )
    else:
        await db.conn.execute(
            "UPDATE lockdowns SET previous = '{}', active = 0, released_at = ?, updated_at = ? WHERE guild_id = ?",
            (now, now, guild_id),
        )
    await db.conn.commit()
