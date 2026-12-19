"""匿名意見箱 / 目安箱の永続ロジック。

投稿者の `author_id` は連投防止のクールダウンと必要時の管理監査のため DB にだけ保持し、
匿名設定（既定オン）が有効な限り公開 Embed や一覧には一切表示しない。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from services.database import Database, clamp_limit

STATUS_OPEN = "open"
STATUS_CONSIDERING = "considering"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
STATUS_IMPLEMENTED = "implemented"

VALID_STATUSES: tuple[str, ...] = (
    STATUS_OPEN,
    STATUS_CONSIDERING,
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_IMPLEMENTED,
)

STATUS_LABELS: dict[str, str] = {
    STATUS_OPEN: "🟡 受付中",
    STATUS_CONSIDERING: "🔵 検討中",
    STATUS_APPROVED: "🟢 承認",
    STATUS_DENIED: "🔴 見送り",
    STATUS_IMPLEMENTED: "🎉 実装済み",
}

STATUS_COLORS: dict[str, int] = {
    STATUS_OPEN: 0xF5B942,
    STATUS_CONSIDERING: 0x3B82F6,
    STATUS_APPROVED: 0x22C55E,
    STATUS_DENIED: 0xEF4444,
    STATUS_IMPLEMENTED: 0xA855F7,
}

MAX_CONTENT_LENGTH = 1000
MAX_NOTE_LENGTH = 400
MAX_COOLDOWN_SECONDS = 86400


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _now_iso() -> str:
    return _utcnow().isoformat()


@dataclass(frozen=True)
class SuggestionSettings:
    guild_id: int
    channel_id: int | None
    log_channel_id: int | None
    auto_thread: bool
    anonymous: bool
    cooldown_seconds: int
    updated_at: str


@dataclass(frozen=True)
class Suggestion:
    id: int
    guild_id: int
    channel_id: int | None
    message_id: int | None
    thread_id: int | None
    author_id: int
    content: str
    status: str
    staff_note: str | None
    staff_id: int | None
    created_at: str
    updated_at: str


def _row_to_settings(row: object) -> SuggestionSettings:
    return SuggestionSettings(
        guild_id=int(row["guild_id"]),  # type: ignore[index]
        channel_id=int(row["channel_id"]) if row["channel_id"] is not None else None,  # type: ignore[index]
        log_channel_id=int(row["log_channel_id"]) if row["log_channel_id"] is not None else None,  # type: ignore[index]
        auto_thread=bool(row["auto_thread"]),  # type: ignore[index]
        anonymous=bool(row["anonymous"]),  # type: ignore[index]
        cooldown_seconds=int(row["cooldown_seconds"]),  # type: ignore[index]
        updated_at=str(row["updated_at"]),  # type: ignore[index]
    )


def _row_to_suggestion(row: object) -> Suggestion:
    return Suggestion(
        id=int(row["id"]),  # type: ignore[index]
        guild_id=int(row["guild_id"]),  # type: ignore[index]
        channel_id=int(row["channel_id"]) if row["channel_id"] is not None else None,  # type: ignore[index]
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,  # type: ignore[index]
        thread_id=int(row["thread_id"]) if row["thread_id"] is not None else None,  # type: ignore[index]
        author_id=int(row["author_id"]),  # type: ignore[index]
        content=str(row["content"]),  # type: ignore[index]
        status=str(row["status"]),  # type: ignore[index]
        staff_note=str(row["staff_note"]) if row["staff_note"] is not None else None,  # type: ignore[index]
        staff_id=int(row["staff_id"]) if row["staff_id"] is not None else None,  # type: ignore[index]
        created_at=str(row["created_at"]),  # type: ignore[index]
        updated_at=str(row["updated_at"]),  # type: ignore[index]
    )


async def get_settings(db: Database, guild_id: int) -> SuggestionSettings | None:
    cursor = await db.conn.execute(
        "SELECT * FROM suggestion_settings WHERE guild_id = ?",
        (guild_id,),
    )
    row = await cursor.fetchone()
    return _row_to_settings(row) if row is not None else None


async def save_settings(
    db: Database,
    guild_id: int,
    *,
    channel_id: int | None,
    log_channel_id: int | None = None,
    auto_thread: bool = True,
    anonymous: bool = True,
    cooldown_seconds: int = 60,
) -> SuggestionSettings:
    clamped_cd = max(0, min(MAX_COOLDOWN_SECONDS, int(cooldown_seconds)))
    now = _now_iso()
    await db.conn.execute(
        """
        INSERT INTO suggestion_settings
            (guild_id, channel_id, log_channel_id, auto_thread, anonymous, cooldown_seconds, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
            channel_id = excluded.channel_id,
            log_channel_id = excluded.log_channel_id,
            auto_thread = excluded.auto_thread,
            anonymous = excluded.anonymous,
            cooldown_seconds = excluded.cooldown_seconds,
            updated_at = excluded.updated_at
        """,
        (guild_id, channel_id, log_channel_id, int(auto_thread), int(anonymous), clamped_cd, now),
    )
    await db.conn.commit()
    return SuggestionSettings(
        guild_id=guild_id,
        channel_id=channel_id,
        log_channel_id=log_channel_id,
        auto_thread=auto_thread,
        anonymous=anonymous,
        cooldown_seconds=clamped_cd,
        updated_at=now,
    )


async def remaining_cooldown(
    db: Database,
    guild_id: int,
    author_id: int,
    cooldown_seconds: int,
    *,
    now: datetime | None = None,
) -> int:
    """次の投稿まで待つ必要がある秒数を返す（0 なら投稿可）。"""
    if cooldown_seconds <= 0:
        return 0
    cursor = await db.conn.execute(
        """
        SELECT created_at FROM suggestions
        WHERE guild_id = ? AND author_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (guild_id, author_id),
    )
    row = await cursor.fetchone()
    if row is None:
        return 0
    try:
        last_at = datetime.fromisoformat(str(row["created_at"]))
    except ValueError:
        return 0
    current = now or _utcnow()
    elapsed = (current - last_at).total_seconds()
    if elapsed >= cooldown_seconds:
        return 0
    return max(1, int(cooldown_seconds - elapsed + 0.999))


async def create_suggestion(
    db: Database,
    guild_id: int,
    author_id: int,
    content: str,
) -> Suggestion:
    cleaned = content.strip()
    if not cleaned:
        raise ValueError("意見の本文を入力してください。")
    if len(cleaned) > MAX_CONTENT_LENGTH:
        raise ValueError(f"意見は {MAX_CONTENT_LENGTH} 文字以内で入力してください。")
    now = _now_iso()
    cursor = await db.conn.execute(
        """
        INSERT INTO suggestions (guild_id, author_id, content, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (guild_id, author_id, cleaned, STATUS_OPEN, now, now),
    )
    await db.conn.commit()
    new_id = int(cursor.lastrowid or 0)
    created = await get_suggestion(db, guild_id, new_id)
    assert created is not None
    return created


async def attach_message(
    db: Database,
    suggestion_id: int,
    *,
    channel_id: int,
    message_id: int,
    thread_id: int | None = None,
) -> None:
    await db.conn.execute(
        """
        UPDATE suggestions
        SET channel_id = ?, message_id = ?, thread_id = ?, updated_at = ?
        WHERE id = ?
        """,
        (channel_id, message_id, thread_id, _now_iso(), suggestion_id),
    )
    await db.conn.commit()


async def get_suggestion(db: Database, guild_id: int, suggestion_id: int) -> Suggestion | None:
    cursor = await db.conn.execute(
        "SELECT * FROM suggestions WHERE guild_id = ? AND id = ?",
        (guild_id, suggestion_id),
    )
    row = await cursor.fetchone()
    return _row_to_suggestion(row) if row is not None else None


async def get_by_message(db: Database, message_id: int) -> Suggestion | None:
    cursor = await db.conn.execute(
        "SELECT * FROM suggestions WHERE message_id = ?",
        (message_id,),
    )
    row = await cursor.fetchone()
    return _row_to_suggestion(row) if row is not None else None


async def vote_counts(db: Database, suggestion_id: int) -> tuple[int, int]:
    """`(賛成数, 反対数)` を返す。"""
    cursor = await db.conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN vote = 1 THEN 1 ELSE 0 END), 0) AS up_count,
            COALESCE(SUM(CASE WHEN vote = -1 THEN 1 ELSE 0 END), 0) AS down_count
        FROM suggestion_votes
        WHERE suggestion_id = ?
        """,
        (suggestion_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        return (0, 0)
    return (int(row["up_count"]), int(row["down_count"]))


async def toggle_vote(db: Database, suggestion_id: int, user_id: int, vote: int) -> tuple[int, int, int]:
    """賛成(`1`) / 反対(`-1`) を切り替え、`(賛成数, 反対数, 変更後の自票)` を返す。"""
    if vote not in (1, -1):
        raise ValueError("vote は 1 または -1 を指定してください。")
    cursor = await db.conn.execute(
        "SELECT vote FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?",
        (suggestion_id, user_id),
    )
    row = await cursor.fetchone()
    current = int(row["vote"]) if row is not None else 0
    if current == vote:
        await db.conn.execute(
            "DELETE FROM suggestion_votes WHERE suggestion_id = ? AND user_id = ?",
            (suggestion_id, user_id),
        )
        new_vote = 0
    else:
        await db.conn.execute(
            """
            INSERT INTO suggestion_votes (suggestion_id, user_id, vote)
            VALUES (?, ?, ?)
            ON CONFLICT(suggestion_id, user_id) DO UPDATE SET vote = excluded.vote
            """,
            (suggestion_id, user_id, vote),
        )
        new_vote = vote
    await db.conn.commit()
    up_count, down_count = await vote_counts(db, suggestion_id)
    return (up_count, down_count, new_vote)


async def update_status(
    db: Database,
    guild_id: int,
    suggestion_id: int,
    *,
    status: str,
    staff_id: int,
    note: str | None = None,
) -> Suggestion | None:
    if status not in VALID_STATUSES:
        raise ValueError(f"不正なステータスです: {status}")
    cleaned_note = note.strip() if note else None
    if cleaned_note and len(cleaned_note) > MAX_NOTE_LENGTH:
        raise ValueError(f"メモは {MAX_NOTE_LENGTH} 文字以内で入力してください。")
    now = _now_iso()
    cursor = await db.conn.execute(
        """
        UPDATE suggestions
        SET status = ?, staff_note = ?, staff_id = ?, updated_at = ?
        WHERE guild_id = ? AND id = ?
        """,
        (status, cleaned_note, staff_id, now, guild_id, suggestion_id),
    )
    await db.conn.commit()
    if cursor.rowcount == 0:
        return None
    return await get_suggestion(db, guild_id, suggestion_id)


async def list_suggestions(
    db: Database,
    guild_id: int,
    *,
    status: str | None = None,
    limit: int = 10,
) -> list[tuple[Suggestion, int, int]]:
    """`(Suggestion, 賛成数, 反対数)` の一覧をスコア順→新着順で返す。"""
    cap = clamp_limit(limit, default=10, maximum=50)
    params: list[object] = [guild_id]
    where = "s.guild_id = ?"
    if status is not None:
        if status not in VALID_STATUSES:
            raise ValueError(f"不正なステータスです: {status}")
        where += " AND s.status = ?"
        params.append(status)
    params.append(cap)
    cursor = await db.conn.execute(
        f"""
        SELECT
            s.*,
            COALESCE(SUM(CASE WHEN v.vote = 1 THEN 1 ELSE 0 END), 0) AS up_count,
            COALESCE(SUM(CASE WHEN v.vote = -1 THEN 1 ELSE 0 END), 0) AS down_count
        FROM suggestions s
        LEFT JOIN suggestion_votes v ON v.suggestion_id = s.id
        WHERE {where}
        GROUP BY s.id
        ORDER BY (up_count - down_count) DESC, s.id DESC
        LIMIT ?
        """,
        tuple(params),
    )
    rows = await cursor.fetchall()
    return [(_row_to_suggestion(r), int(r["up_count"]), int(r["down_count"])) for r in rows]
