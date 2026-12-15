"""投票・アンケートの作成・投票・集計を扱う。

ボタンの `custom_id` は選択肢ごとに固定（`poll:vote:a` 〜 `poll:vote:e`）なので、
選択肢は最大 5 個。投票状態と結果は SQLite に保存し、再起動後も集計できる。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from services import timeutil
from services.database import Database

MAX_OPTIONS = 5
MIN_OPTIONS = 2
MAX_TITLE = 200
MAX_OPTION_LENGTH = 80
OPTION_IDS: tuple[str, ...] = ("a", "b", "c", "d", "e")
_SEPARATOR_RE = re.compile(r"[|\n]+")


@dataclass(slots=True)
class PollOption:
    id: str
    label: str


@dataclass(slots=True)
class Poll:
    message_id: int
    guild_id: int
    channel_id: int
    author_id: int
    title: str
    options: list[PollOption] = field(default_factory=list)
    multiple: bool = False
    anonymous: bool = False
    ended: bool = False
    created_at: str = ""
    ends_at: str | None = None

    @property
    def ends_datetime(self) -> datetime | None:
        return timeutil.parse_datetime(self.ends_at)


def poll_expired(poll: Poll, *, now: datetime | None = None) -> bool:
    """締切時刻を過ぎているか（自動締切の実行前でも票の変更を止める）。"""
    ends = timeutil.parse_datetime(poll.ends_at)
    if ends is None:
        return False
    return ends <= (timeutil.parse_datetime(now) or datetime.now(UTC))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Poll:
    try:
        raw = json.loads(row["options"])
    except (TypeError, ValueError):
        raw = []
    options = [
        PollOption(id=str(item.get("id", "")), label=str(item.get("label", "")))
        for item in raw
        if isinstance(item, dict) and item.get("id") in OPTION_IDS
    ]
    return Poll(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        author_id=int(row["author_id"]),
        title=str(row["title"]),
        options=options,
        multiple=bool(row["multiple"]),
        anonymous=bool(row["anonymous"]),
        ended=bool(row["ended"]),
        created_at=str(row["created_at"]),
        ends_at=row["ends_at"],
    )


def parse_options(raw: str | list[str]) -> list[PollOption]:
    """`|` または改行区切りの文字列から選択肢を作る（2〜5 個）。"""
    parts = _SEPARATOR_RE.split(raw) if isinstance(raw, str) else list(raw)
    labels = [part.strip() for part in parts if part and part.strip()]
    if len(labels) < MIN_OPTIONS:
        raise ValueError("選択肢は 2 つ以上指定してください（`|` で区切ります）。")
    if len(labels) > MAX_OPTIONS:
        raise ValueError(f"選択肢は {MAX_OPTIONS} 個までです。")
    if len(set(labels)) != len(labels):
        raise ValueError("同じ選択肢が重複しています。")
    for label in labels:
        if len(label) > MAX_OPTION_LENGTH:
            raise ValueError(f"選択肢は {MAX_OPTION_LENGTH} 文字以内にしてください。")
    return [PollOption(id=option_id, label=label) for option_id, label in zip(OPTION_IDS, labels, strict=False)]


def _validate_options(options: list[PollOption]) -> list[PollOption]:
    """`create` で受け取る選択肢も `parse_options` と同じ規則で検証する。

    Cog は `parse_options` 経由で渡すため通常は問題にならないが、サービスを
    直接呼ぶ経路でも件数・ID・ラベルの不正な選択肢が保存されないようにする。
    """
    if len(options) < MIN_OPTIONS:
        raise ValueError("選択肢は 2 つ以上指定してください（`|` で区切ります）。")
    if len(options) > MAX_OPTIONS:
        raise ValueError(f"選択肢は {MAX_OPTIONS} 個までです。")
    ids = [str(option.id) for option in options]
    if len(set(ids)) != len(ids) or any(option_id not in OPTION_IDS for option_id in ids):
        raise ValueError("選択肢の ID が不正です。")
    labels = [str(option.label or "").strip() for option in options]
    if any(not label for label in labels):
        raise ValueError("空の選択肢は指定できません。")
    if len(set(labels)) != len(labels):
        raise ValueError("同じ選択肢が重複しています。")
    for label in labels:
        if len(label) > MAX_OPTION_LENGTH:
            raise ValueError(f"選択肢は {MAX_OPTION_LENGTH} 文字以内にしてください。")
    return [PollOption(id=option_id, label=label) for option_id, label in zip(ids, labels, strict=True)]


def deadline_after(seconds: int, *, now: datetime | None = None) -> str:
    """今から `seconds` 秒後の締切時刻（UTC の ISO 8601）を返す。

    巨大な秒数（`timedelta` の Overflow）は 365 日で丸める。
    """
    if int(seconds) <= 0:
        raise ValueError("締切は 1 秒以上後にしてください。")
    return timeutil.iso_after(timeutil.clamp_seconds(seconds), now=now)


def clean_title(title: str) -> str:
    value = (title or "").strip()
    if not value:
        raise ValueError("タイトルを入力してください。")
    if len(value) > MAX_TITLE:
        raise ValueError(f"タイトルは {MAX_TITLE} 文字以内にしてください。")
    return value


async def create(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    channel_id: int,
    author_id: int,
    title: str,
    options: list[PollOption],
    multiple: bool = False,
    anonymous: bool = False,
    duration_seconds: int | None = None,
    now: datetime | None = None,
) -> Poll:
    ends_at: str | None = None
    if duration_seconds is not None:
        ends_at = deadline_after(duration_seconds, now=now)
    poll = Poll(
        message_id=int(message_id),
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        author_id=int(author_id),
        title=clean_title(title),
        options=_validate_options(options),
        multiple=bool(multiple),
        anonymous=bool(anonymous),
        created_at=_now(),
        ends_at=ends_at,
    )
    await db.write(
        """
        INSERT INTO polls
            (message_id, guild_id, channel_id, author_id, title, options, multiple, anonymous, ended, created_at, ends_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        ON CONFLICT(message_id) DO NOTHING
        """,
        (
            poll.message_id,
            poll.guild_id,
            poll.channel_id,
            poll.author_id,
            poll.title,
            json.dumps([{"id": option.id, "label": option.label} for option in poll.options], ensure_ascii=False),
            1 if poll.multiple else 0,
            1 if poll.anonymous else 0,
            poll.created_at,
            poll.ends_at,
        ),
    )
    # 再作成（同じメッセージ ID）では既存の票と締切状態を壊さない。DB の値を正とする。
    stored = await get(db, poll.message_id)
    return stored or poll


async def get(db: Database, message_id: int) -> Poll | None:
    """投票を返す（投保・締切の判断に使う。トランザクション内からは同じ接続を使う）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM polls WHERE message_id = ?", (int(message_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def toggle_vote(db: Database, message_id: int, user_id: int, option_id: str) -> str:
    """投票を切り替える。

    戻り値は `added` / `removed` / `invalid`（選択肢が無い）/ `ended`（締切済み）。
    単一選択では、別の選択肢を押すと投票先を置き換える。
    """
    option_id = str(option_id)
    if option_id not in OPTION_IDS:
        return "invalid"
    async with db.transaction() as conn:
        poll = await get(db, message_id)
        if poll is None or all(option.id != option_id for option in poll.options):
            return "invalid"
        if poll.ended or poll_expired(poll):
            return "ended"
        cursor = await conn.execute(
            "SELECT option_id FROM poll_votes WHERE message_id = ? AND user_id = ?",
            (int(message_id), int(user_id)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        current = {str(row["option_id"]) for row in rows}
        now = _now()
        if option_id in current:
            await conn.execute(
                "DELETE FROM poll_votes WHERE message_id = ? AND user_id = ? AND option_id = ?",
                (int(message_id), int(user_id), option_id),
            )
            return "removed"
        if not poll.multiple:
            await conn.execute(
                "DELETE FROM poll_votes WHERE message_id = ? AND user_id = ?",
                (int(message_id), int(user_id)),
            )
        await conn.execute(
            "INSERT OR IGNORE INTO poll_votes (message_id, user_id, option_id, created_at) VALUES (?, ?, ?, ?)",
            (int(message_id), int(user_id), option_id, now),
        )
    return "added"


async def snapshot(db: Database, message_id: int) -> tuple[dict[str, int], dict[str, list[int]], int]:
    """票数・投票者・投票者総数を同じスナップショットから取得する（表示の不一致を防ぐ）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT option_id, COUNT(*) AS total FROM poll_votes WHERE message_id = ? GROUP BY option_id",
            (int(message_id),),
        )
        count_rows = await cursor.fetchall()
        await cursor.close()
        cursor = await conn.execute(
            "SELECT option_id, user_id FROM poll_votes WHERE message_id = ? ORDER BY created_at",
            (int(message_id),),
        )
        voter_rows = await cursor.fetchall()
        await cursor.close()
        cursor = await conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS total FROM poll_votes WHERE message_id = ?",
            (int(message_id),),
        )
        total_row = await cursor.fetchone()
        await cursor.close()
    counts = {str(row["option_id"]): int(row["total"]) for row in count_rows}
    voters: dict[str, list[int]] = {}
    for row in voter_rows:
        voters.setdefault(str(row["option_id"]), []).append(int(row["user_id"]))
    total = int(total_row["total"]) if total_row else 0
    return counts, voters, total


async def counts(db: Database, message_id: int) -> dict[str, int]:
    cursor = await db.conn.execute(
        "SELECT option_id, COUNT(*) AS total FROM poll_votes WHERE message_id = ? GROUP BY option_id",
        (int(message_id),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return {str(row["option_id"]): int(row["total"]) for row in rows}


async def voters(db: Database, message_id: int) -> dict[str, list[int]]:
    cursor = await db.conn.execute(
        "SELECT option_id, user_id FROM poll_votes WHERE message_id = ? ORDER BY created_at",
        (int(message_id),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    result: dict[str, list[int]] = {}
    for row in rows:
        result.setdefault(str(row["option_id"]), []).append(int(row["user_id"]))
    return result


async def votes_of(db: Database, message_id: int, user_id: int) -> list[str]:
    """その人がそのアンケートで選んでいる選択肢 ID の並び。"""
    cursor = await db.conn.execute(
        "SELECT option_id FROM poll_votes WHERE message_id = ? AND user_id = ? ORDER BY option_id",
        (int(message_id), int(user_id)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [str(row["option_id"]) for row in rows]


async def clear_votes(db: Database, message_id: int, user_id: int) -> int:
    """その人の投票をすべて取り消す（取り消した票数を返す）。"""
    async with db.transaction() as conn:
        poll = await get(db, message_id)
        if poll is None or poll.ended or poll_expired(poll):
            return 0
        cursor = await conn.execute(
            "DELETE FROM poll_votes WHERE message_id = ? AND user_id = ?",
            (int(message_id), int(user_id)),
        )
        removed = cursor.rowcount
        await cursor.close()
    return int(removed or 0)


async def total_voters(db: Database, message_id: int) -> int:
    cursor = await db.conn.execute(
        "SELECT COUNT(DISTINCT user_id) AS total FROM poll_votes WHERE message_id = ?",
        (int(message_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row else 0


async def end(db: Database, message_id: int) -> Poll | None:
    """投票を締め切る。すでに締切済みなら `None`。"""
    async with db.transaction() as conn:
        poll = await get(db, message_id)
        if poll is None or poll.ended:
            return None
        await conn.execute("UPDATE polls SET ended = 1 WHERE message_id = ?", (int(message_id),))
        poll.ended = True
    return poll


async def due(db: Database, *, now: datetime | None = None, limit: int = 10) -> list[Poll]:
    """締切時刻が来た未終了の投票（`duration` 付きで作成されたもの）。

    期限はタイムゾーン表記が混在し得るため、SQL の文字列比較ではなく
    パースした日時で判定する。壊れた期限の行が候補枠を占有して後続を止めないよう、
    `message_id` でページングしながら到来済みを集める。
    """
    moment = timeutil.parse_datetime(now) or datetime.now(UTC)
    wanted = max(1, min(int(limit), 200))
    due_polls: list[Poll] = []
    last_id = 0
    while len(due_polls) < wanted:
        cursor = await db.conn.execute(
            """
            SELECT * FROM polls
            WHERE ended = 0 AND ends_at IS NOT NULL AND message_id > ?
            ORDER BY message_id ASC
            LIMIT 200
            """,
            (last_id,),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        if not rows:
            break
        last_id = int(rows[-1]["message_id"])
        for row in rows:
            poll = _row(row)
            ends = timeutil.parse_datetime(poll.ends_at)
            if ends is not None and ends <= moment:
                due_polls.append(poll)
                if len(due_polls) >= wanted:
                    break
        if len(rows) < 200:
            break
    return due_polls


def result_lines(poll: Poll, counts: dict[str, int], *, total: int) -> list[tuple[str, int, float]]:
    """集計結果を `(選択肢, 票数, 割合%)` の並びにする（純粋関数）。"""
    base = total or 1
    return [(option.label, counts.get(option.id, 0), counts.get(option.id, 0) / base * 100) for option in poll.options]
