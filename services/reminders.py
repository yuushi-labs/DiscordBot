"""リマインダーの保存と期限判定を扱う。

送信は `cogs/reminders.py` の `tasks.loop` が行う。期限は UTC の ISO 8601 で保存し、
Bot を再起動しても消えない。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from services.database import Database

MAX_ACTIVE_PER_USER = 25
MAX_CONTENT = 500


@dataclass(slots=True)
class Reminder:
    id: int
    guild_id: int | None
    channel_id: int
    user_id: int
    content: str
    due_at: str
    created_at: str
    sent_at: str | None = None
    canceled: bool = False
    message_id: int | None = None
    dm: bool = False
    completed_at: str | None = None

    @property
    def due_datetime(self) -> datetime:
        return datetime.fromisoformat(self.due_at)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Reminder:
    return Reminder(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]) if row["guild_id"] is not None else None,
        channel_id=int(row["channel_id"]),
        user_id=int(row["user_id"]),
        content=str(row["content"]),
        due_at=str(row["due_at"]),
        created_at=str(row["created_at"]),
        sent_at=row["sent_at"],
        canceled=bool(row["canceled"]),
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,
        dm=bool(row["dm"]),
        completed_at=row["completed_at"],
    )


def clean_content(content: str) -> str:
    value = (content or "").strip()
    if not value:
        raise ValueError("リマインダーの内容を入力してください。")
    if len(value) > MAX_CONTENT:
        raise ValueError(f"内容は {MAX_CONTENT} 文字以内にしてください。")
    return value


def due_iso(seconds: int, *, now: datetime | None = None) -> str:
    if seconds <= 0:
        raise ValueError("期限は 1 秒以上後にしてください。")
    base = now or datetime.now(UTC)
    return (base + timedelta(seconds=seconds)).isoformat()


async def create(
    db: Database,
    *,
    guild_id: int | None,
    channel_id: int,
    user_id: int,
    content: str,
    seconds: int,
    now: datetime | None = None,
    dm: bool = False,
) -> Reminder:
    active = await list_active(db, user_id)
    if len(active) >= MAX_ACTIVE_PER_USER:
        raise ValueError(f"同時に登録できるリマインダーは {MAX_ACTIVE_PER_USER} 件までです。")
    created = _now()
    due_at = due_iso(seconds, now=now)
    cursor = await db.conn.execute(
        """
        INSERT INTO reminders (guild_id, channel_id, user_id, content, due_at, created_at, canceled, dm)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (guild_id, int(channel_id), int(user_id), clean_content(content), due_at, created, int(bool(dm))),
    )
    reminder_id = int(cursor.lastrowid or 0)
    await cursor.close()
    await db.conn.commit()
    return Reminder(
        id=reminder_id,
        guild_id=guild_id,
        channel_id=int(channel_id),
        user_id=int(user_id),
        content=clean_content(content),
        due_at=due_at,
        created_at=created,
        dm=bool(dm),
    )


async def list_active(db: Database, user_id: int, *, limit: int = MAX_ACTIVE_PER_USER) -> list[Reminder]:
    cursor = await db.conn.execute(
        """
        SELECT * FROM reminders
        WHERE user_id = ? AND sent_at IS NULL AND canceled = 0
        ORDER BY due_at ASC LIMIT ?
        """,
        (int(user_id), int(limit)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def cancel(db: Database, reminder_id: int, user_id: int) -> bool:
    """本人のリマインダーだけを取り消す（送信済み・取消済みは `False`）。"""
    cursor = await db.conn.execute(
        """
        UPDATE reminders SET canceled = 1
        WHERE id = ? AND user_id = ? AND sent_at IS NULL AND canceled = 0
        """,
        (int(reminder_id), int(user_id)),
    )
    updated = cursor.rowcount
    await cursor.close()
    await db.conn.commit()
    return bool(updated)


async def due(db: Database, *, now: datetime | None = None, limit: int = 20) -> list[Reminder]:
    """期限が来た未送信のリマインダー（古い順）。"""
    moment = (now or datetime.now(UTC)).isoformat()
    cursor = await db.conn.execute(
        """
        SELECT * FROM reminders
        WHERE sent_at IS NULL AND canceled = 0 AND due_at <= ?
        ORDER BY due_at ASC LIMIT ?
        """,
        (moment, int(limit)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def mark_sent(db: Database, reminder_id: int, message_id: int | None = None) -> bool:
    cursor = await db.conn.execute(
        "UPDATE reminders SET sent_at = ?, message_id = COALESCE(?, message_id) WHERE id = ? AND sent_at IS NULL",
        (_now(), int(message_id) if message_id is not None else None, int(reminder_id)),
    )
    updated = cursor.rowcount
    await cursor.close()
    await db.conn.commit()
    return bool(updated)


async def get_by_message(db: Database, message_id: int) -> Reminder | None:
    """通知メッセージ ID からリマインダーを引く（スヌーズ・完了ボタン用）。"""
    cursor = await db.conn.execute(
        "SELECT * FROM reminders WHERE message_id = ? ORDER BY id DESC LIMIT 1",
        (int(message_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def complete(db: Database, message_id: int, user_id: int) -> bool:
    """通知を「完了」にする（本人のみ・一度きり）。"""
    cursor = await db.conn.execute(
        """
        UPDATE reminders SET completed_at = ?
        WHERE message_id = ? AND user_id = ? AND completed_at IS NULL
        """,
        (_now(), int(message_id), int(user_id)),
    )
    updated = cursor.rowcount
    await cursor.close()
    await db.conn.commit()
    return bool(updated)


async def snooze(db: Database, message_id: int, user_id: int, seconds: int) -> Reminder | None:
    """通知をスヌーズして、同じ内容のリマインダーを再登録する。"""
    if seconds <= 0:
        raise ValueError("スヌーズは 1 秒以上後にしてください。")
    cursor = await db.conn.execute(
        """
        UPDATE reminders SET completed_at = ?
        WHERE message_id = ? AND user_id = ? AND completed_at IS NULL
        """,
        (_now(), int(message_id), int(user_id)),
    )
    updated = cursor.rowcount
    await cursor.close()
    await db.conn.commit()
    if not updated:
        return None
    original = await get_by_message(db, message_id)
    if original is None:
        return None
    return await create(
        db,
        guild_id=original.guild_id,
        channel_id=original.channel_id,
        user_id=int(user_id),
        content=original.content,
        seconds=int(seconds),
        dm=original.dm,
    )
