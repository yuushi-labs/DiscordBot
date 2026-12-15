"""リマインダーの保存と期限判定を扱う。

送信は `cogs/reminders.py` の `tasks.loop` が行う。期限は UTC の ISO 8601 で保存し、
Bot を再起動しても消えない。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from services import timeutil
from services.database import Database

MAX_ACTIVE_PER_USER = 25
MAX_SEND_RETRIES = 5
MAX_CONTENT = 500
# `due()` が送信権を確保する時間（リース）。送信中に落ちてもこの時間で再び拾える。
LEASE_SECONDS = 120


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
    next_attempt_at: str | None = None
    retry_count: int = 0

    @property
    def due_datetime(self) -> datetime | None:
        return timeutil.parse_datetime(self.due_at)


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
        next_attempt_at=row["next_attempt_at"],
        retry_count=int(row["retry_count"] or 0),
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
    return timeutil.iso_after(timeutil.clamp_seconds(seconds), now=now)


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
    created = _now()
    due_at = due_iso(seconds, now=now)
    async with db.transaction() as conn:
        active = await list_active(db, user_id)
        if len(active) >= MAX_ACTIVE_PER_USER:
            raise ValueError(f"同時に登録できるリマインダーは {MAX_ACTIVE_PER_USER} 件までです。")
        cursor = await conn.execute(
            """
            INSERT INTO reminders (guild_id, channel_id, user_id, content, due_at, created_at, canceled, dm)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (guild_id, int(channel_id), int(user_id), clean_content(content), due_at, created, int(bool(dm))),
        )
        reminder_id = int(cursor.lastrowid or 0)
        await cursor.close()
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
    async with db.read() as conn:
        cursor = await conn.execute(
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
    updated = await db.write(
        """
        UPDATE reminders SET canceled = 1
        WHERE id = ? AND user_id = ? AND sent_at IS NULL AND canceled = 0
        """,
        (int(reminder_id), int(user_id)),
    )
    return bool(updated)


async def due(db: Database, *, now: datetime | None = None, limit: int = 20) -> list[Reminder]:
    """期限が来た未送信のリマインダー（古い順）を取得し、送信権を原子的に確保する。

    `retry_count` は「これまでに予約した再試行回数」。上限回数目の再試行も実行して
    その結果（成功／上限超過）を記録できるよう、上限値ちょうどまで対象に含める。

    取得と同時に `next_attempt_at` をリース期限まで進めるため、2 つのループやプロセスが
    同じ行を取って二重送信することはない。送信に失敗したら `retry_later` で戻す。
    解析できない期限の行が候補枠を占有しないよう、`id` でページングしながら集める。
    """
    moment = timeutil.parse_datetime(now) or datetime.now(UTC)
    lease_until = moment + timedelta(seconds=LEASE_SECONDS)
    limit = max(1, min(int(limit), 100))
    claimed_ids: list[int] = []
    rows_by_id: dict[int, object] = {}
    last_id = 0
    async with db.transaction() as conn:
        while len(claimed_ids) < limit:
            cursor = await conn.execute(
                """
                SELECT * FROM reminders
                WHERE sent_at IS NULL AND canceled = 0
                  AND retry_count <= ?
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                  AND id > ?
                ORDER BY id ASC LIMIT 200
                """,
                (MAX_SEND_RETRIES, moment.isoformat(), last_id),
            )
            rows = list(await cursor.fetchall())
            await cursor.close()
            if not rows:
                break
            last_id = int(rows[-1]["id"])
            for row in rows:
                item = _row(row)
                due_at = timeutil.parse_datetime(item.due_at)
                if due_at is None or due_at > moment:
                    continue
                claimed_ids.append(item.id)
                rows_by_id[item.id] = row
                if len(claimed_ids) >= limit:
                    break
            if len(rows) < 200:
                break
        if claimed_ids:
            placeholders = ",".join("?" for _ in claimed_ids)
            await conn.execute(
                f"UPDATE reminders SET next_attempt_at = ? WHERE id IN ({placeholders})",
                (lease_until.isoformat(), *claimed_ids),
            )
    return [_row(rows_by_id[reminder_id]) for reminder_id in claimed_ids]


async def mark_sent(db: Database, reminder_id: int, message_id: int | None = None) -> bool:
    updated = await db.write(
        "UPDATE reminders SET sent_at = ?, message_id = COALESCE(?, message_id) "
        "WHERE id = ? AND sent_at IS NULL AND canceled = 0",
        (_now(), int(message_id) if message_id is not None else None, int(reminder_id)),
    )
    return bool(updated)


async def retry_later(db: Database, reminder_id: int, *, seconds: int = 300) -> bool:
    """送信に失敗したリマインダーを、しばらく期限到来の一覧から外す（後続を詰まらせない）。

    再試行が上限（`MAX_SEND_RETRIES`）に達しても送れない通知は、この関数で終了状態に
    記録してから `False` を返す（呼び出し側は送信を諦めるだけでよい）。未送信のまま
    一覧や登録上限の枠に残り続けないよう、終了の記録はここに集約する。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT retry_count FROM reminders WHERE id = ? AND sent_at IS NULL AND canceled = 0",
            (int(reminder_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return False
        count = int(row["retry_count"] or 0)
        now = _now()
        if count >= MAX_SEND_RETRIES:
            # 送信を諦めた終了状態として記録し、一覧・登録枠から外す。
            await conn.execute(
                "UPDATE reminders SET sent_at = ?, completed_at = ? WHERE id = ? AND sent_at IS NULL AND canceled = 0",
                (now, now, int(reminder_id)),
            )
            return False
        await conn.execute(
            "UPDATE reminders SET next_attempt_at = ?, retry_count = ? "
            "WHERE id = ? AND sent_at IS NULL AND canceled = 0",
            (
                (datetime.now(UTC) + timedelta(seconds=max(1, int(seconds)))).isoformat(),
                count + 1,
                int(reminder_id),
            ),
        )
    return True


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
    updated = await db.write(
        """
        UPDATE reminders SET completed_at = ?
        WHERE message_id = ? AND user_id = ? AND completed_at IS NULL
        """,
        (_now(), int(message_id), int(user_id)),
    )
    return bool(updated)


async def snooze(db: Database, message_id: int, user_id: int, seconds: int) -> Reminder | None:
    """通知をスヌーズして、同じ内容のリマインダーを再登録する。

    元の通知の完了と再登録を 1 つのトランザクションで行う。上限に達している場合は
    例外を送出し、完了の更新もロールバックする（通知を完了扱いのまま残さない）。
    """
    if seconds <= 0:
        raise ValueError("スヌーズは 1 秒以上後にしてください。")
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM reminders WHERE message_id = ? ORDER BY id DESC LIMIT 1",
            (int(message_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
        original = _row(row) if row else None
        if original is None or original.completed_at is not None:
            return None
        cursor = await conn.execute(
            "UPDATE reminders SET completed_at = ? WHERE message_id = ? AND user_id = ? AND completed_at IS NULL",
            (_now(), int(message_id), int(user_id)),
        )
        completed = cursor.rowcount
        await cursor.close()
        if not completed:
            return None
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total FROM reminders WHERE user_id = ? AND sent_at IS NULL AND canceled = 0",
            (int(original.user_id),),
        )
        count_row = await cursor.fetchone()
        await cursor.close()
        if count_row is not None and int(count_row["total"]) >= MAX_ACTIVE_PER_USER:
            raise ValueError(f"同時に登録できるリマインダーは {MAX_ACTIVE_PER_USER} 件までです。")
        created = _now()
        due_at = due_iso(seconds)
        cursor = await conn.execute(
            """
            INSERT INTO reminders (guild_id, channel_id, user_id, content, due_at, created_at, canceled, dm)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                original.guild_id,
                original.channel_id,
                original.user_id,
                original.content,
                due_at,
                created,
                int(original.dm),
            ),
        )
        reminder_id = int(cursor.lastrowid or 0)
        await cursor.close()
    return Reminder(
        id=reminder_id,
        guild_id=original.guild_id,
        channel_id=original.channel_id,
        user_id=original.user_id,
        content=original.content,
        due_at=due_at,
        created_at=created,
        dm=original.dm,
    )
