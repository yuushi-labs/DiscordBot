"""イベント募集（RSVP）の設定・イベント・参加者を扱う（Step 3-⑪ 第 1 弾）。

- ギルドごとの**明示的な opt-in（既定 OFF）**。OFF のギルドではイベントの作成と新規の
  参加（`going` / `maybe`）を受け付けない（既存のイベントの取消だけはできる）。
- 参加状態は `going`（参加）/ `maybe`（仮参加）/ `waitlist`（定員超過のキャンセル待ち）。
  定員（`capacity`、0 は無制限）に達しているときの「参加」は `waitlist` に回し、`going` の
  人が取り消す・仮参加に変えたら `created_at` の古い順に 1 人ずつ `going` へ繰り上げる
  （繰り上げた人を `promoted` で返す。DM は Cog 側が送る）。
- イベントの状態は `open`（受付中）/ `closed`（締切）/ `cancelled`（中止）。開始時刻を
  過ぎた `open` のイベントは Cog のループが `close_due()` で `closed` にする。
- 開始前リマインドは `starts_at - reminder_minutes`。Cog のループが `due_reminders()` で拾い、
  `claim_reminder()` の条件付き UPDATE で 1 回だけ送信権を取る（再起動しても二重送信しない）。
- 日時は UTC の ISO 8601 で保存し、比較は aware な `datetime` で行う。入力の
  `starts_at` はギルドのタイムゾーン（既定 `Asia/Tokyo`）で解釈する。
- この層は `discord` を import しない（Web ダッシュボードと共有する）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services import announce as announce_service
from services import timeutil
from services.database import Database, clamp_limit

STATUS_OPEN = "open"
STATUS_CLOSED = "closed"
STATUS_CANCELLED = "cancelled"
STATUSES = (STATUS_OPEN, STATUS_CLOSED, STATUS_CANCELLED)
STATUS_LABELS = {STATUS_OPEN: "🟢 受付中", STATUS_CLOSED: "🔒 締切", STATUS_CANCELLED: "❌ 中止"}

RSVP_GOING = "going"
RSVP_MAYBE = "maybe"
RSVP_WAITLIST = "waitlist"
RSVP_STATES = (RSVP_GOING, RSVP_MAYBE, RSVP_WAITLIST)
RSVP_LABELS = {RSVP_GOING: "参加", RSVP_MAYBE: "仮参加", RSVP_WAITLIST: "キャンセル待ち"}

ACTION_GOING = "going"
ACTION_MAYBE = "maybe"
ACTION_CANCEL = "cancel"
ACTIONS = (ACTION_GOING, ACTION_MAYBE, ACTION_CANCEL)

RESULT_OK = "ok"
RESULT_ALREADY = "already"
RESULT_LEFT = "left"
RESULT_NOT_JOINED = "not_joined"
RESULT_CLOSED = "closed"
RESULT_MISSING = "missing"
RESULT_DISABLED = "disabled"

DEFAULT_TIMEZONE = "Asia/Tokyo"
DEFAULT_REMINDER_MINUTES = 15
MAX_TITLE = 100
MAX_DESCRIPTION = 1000
MAX_CAPACITY = 100
MAX_REMINDER_MINUTES = 1440
MIN_LEAD_SECONDS = 60
MAX_LEAD_SECONDS = 365 * 24 * 3600
MAX_ACTIVE_PER_GUILD = 25
MAX_ACTIVE_PER_HOST = 5
MAX_EVENT_LIST = 50
REMINDER_LIMIT = 20
CLOSE_DUE_LIMIT = 50

# 全角の数字・記号を半角に寄せてから解釈する（日本語入力のまま貼った値でも通す）。
_FULLWIDTH = str.maketrans("０１２３４５６７８９：／－　", "0123456789:/- ")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_UNSET: Any = object()


class EventError(ValueError):
    """イベント募集の入力・設定が不正（呼び出し側で Embed や画面のエラーにする）。"""


@dataclass(slots=True)
class EventSettings:
    guild_id: int
    enabled: bool = False
    reminder_minutes: int = DEFAULT_REMINDER_MINUTES
    timezone: str = DEFAULT_TIMEZONE
    revision: int = 0
    updated_at: str = ""
    updated_by: int | None = None


@dataclass(slots=True)
class Event:
    id: int
    guild_id: int
    channel_id: int
    message_id: int | None
    host_id: int
    title: str
    description: str
    starts_at: str
    capacity: int
    reminder_minutes: int
    reminder_sent_count: int = 0
    display_pending: bool = False
    status: str = STATUS_OPEN
    reminded_at: str | None = None
    closed_at: str | None = None
    cancelled_at: str | None = None
    cancelled_by: int | None = None
    created_at: str = ""
    updated_at: str = ""
    revision: int = 0

    @property
    def starts_moment(self) -> datetime | None:
        return timeutil.parse_datetime(self.starts_at)

    @property
    def is_open(self) -> bool:
        return self.status == STATUS_OPEN

    @property
    def is_cancelled(self) -> bool:
        return self.status == STATUS_CANCELLED


@dataclass(slots=True)
class RsvpCounts:
    going: int = 0
    maybe: int = 0
    waitlist: int = 0


@dataclass(slots=True)
class RsvpResult:
    code: str
    state: str | None = None
    promoted: list[int] = field(default_factory=list)
    counts: RsvpCounts = field(default_factory=RsvpCounts)
    position: int | None = None


@dataclass(slots=True)
class EventSummary:
    total: int = 0
    open: int = 0
    upcoming: int = 0


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _moment(now: Any) -> datetime:
    """`now`（datetime / ISO 文字列 / None）を aware な UTC の datetime にする。"""
    parsed = timeutil.parse_datetime(now)
    return parsed if parsed is not None else datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _clean_text(value: Any, *, limit: int, label: str, allow_newlines: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        raise EventError(f"{label}を入力してください。")
    if len(text) > limit:
        raise EventError(f"{label}は {limit} 文字以内にしてください。")
    if _CONTROL_RE.search(text):
        raise EventError(f"{label}に使えない文字（制御文字）が含まれています。")
    if not allow_newlines and ("\n" in text or "\r" in text):
        raise EventError(f"{label}は 1 行で入力してください。")
    return text


def clean_title(title: Any) -> str:
    """イベント名を検証する（1〜100 文字・1 行）。"""
    return _clean_text(title, limit=MAX_TITLE, label="イベント名")


def clean_description(description: Any) -> str:
    """説明文を検証する（0〜1000 文字・改行可）。空なら空文字を返す。"""
    text = str(description or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    if len(text) > MAX_DESCRIPTION:
        raise EventError(f"説明は {MAX_DESCRIPTION} 文字以内にしてください。")
    if _CONTROL_RE.search(text):
        raise EventError("説明に使えない文字（制御文字）が含まれています。")
    return text


def clean_capacity(value: Any) -> int:
    """定員を検証する（0 = 無制限、1〜100 人）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if isinstance(value, bool):
        raise EventError("定員は数字で指定してください。")
    try:
        number = int(str(value).strip().translate(_FULLWIDTH)) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as exc:
        raise EventError("定員は数字で指定してください。") from exc
    if number < 0 or number > MAX_CAPACITY:
        raise EventError(f"定員は 0（無制限）または 1〜{MAX_CAPACITY} 人で指定してください。")
    return number


def clean_reminder_minutes(value: Any) -> int:
    """リマインドの何分前かを検証する（0 = なし、1〜1440 分）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if isinstance(value, bool):
        raise EventError("リマインドは数字（分）で指定してください。")
    try:
        number = int(str(value).strip().translate(_FULLWIDTH)) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as exc:
        raise EventError("リマインドは数字（分）で指定してください。") from exc
    if number < 0 or number > MAX_REMINDER_MINUTES:
        raise EventError(f"リマインドは 0（なし）または 1〜{MAX_REMINDER_MINUTES} 分で指定してください。")
    return number


def validate_timezone(name: Any) -> str:
    """IANA のタイムゾーン名を検証する（空・未知はエラー）。"""
    value = str(name or "").strip()
    if not value:
        raise EventError("タイムゾーンを入力してください（例: Asia/Tokyo）。")
    try:
        announce_service.validate_timezone(value)
    except ValueError as exc:
        raise EventError(str(exc)) from exc
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise EventError(f"タイムゾーン `{value}` は使えません（例: Asia/Tokyo）。") from exc
    return value


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def parse_starts_at(value: Any, *, timezone: str = DEFAULT_TIMEZONE, now: Any = None) -> str:
    """開始日時の入力を UTC の ISO 8601 に変換して検証する。

    `2026-12-26 21:00`（ギルドのタイムゾーンで解釈）・`2026/12/26 21:00`・
    オフセット付きの ISO 8601（`2026-12-26T21:00:00+09:00`）を受け付ける。
    現在より前・1 年を超える将来は拒否する。
    """
    raw = str(value or "").translate(_FULLWIDTH).strip()
    if not raw:
        raise EventError("開始日時を入力してください（例: 2026-12-26 21:00）。")
    text = raw.replace("／", "/").replace("T", " ").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "/" in text:
        text = text.replace("/", "-", 2)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise EventError("開始日時は `2026-12-26 21:00` のように入力してください（例: 2026-12-26 21:00）。") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_zone(timezone))
    try:
        moment = parsed.astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise EventError("開始日時が範囲外です。") from exc
    current = _moment(now)
    if moment <= current + timedelta(seconds=MIN_LEAD_SECONDS - 1):
        raise EventError("開始日時は現在より後（1 分以上の先）にしてください。")
    if moment > current + timedelta(seconds=MAX_LEAD_SECONDS):
        raise EventError("開始日時は 1 年以内にしてください。")
    return _iso(moment)


def _row_to_settings(row: Any) -> EventSettings:
    return EventSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        reminder_minutes=int(row["reminder_minutes"]),
        timezone=str(row["timezone"]),
        revision=int(row["revision"]),
        updated_at=str(row["updated_at"] or ""),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def _row_to_event(row: Any) -> Event:
    return Event(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,
        host_id=int(row["host_id"]),
        title=str(row["title"]),
        description=str(row["description"] or ""),
        starts_at=str(row["starts_at"]),
        capacity=int(row["capacity"]),
        reminder_minutes=int(row["reminder_minutes"]),
        reminder_sent_count=int(row["reminder_sent_count"] or 0),
        display_pending=bool(row["display_pending"]),
        status=str(row["status"]),
        reminded_at=str(row["reminded_at"]) if row["reminded_at"] else None,
        closed_at=str(row["closed_at"]) if row["closed_at"] else None,
        cancelled_at=str(row["cancelled_at"]) if row["cancelled_at"] else None,
        cancelled_by=int(row["cancelled_by"]) if row["cancelled_by"] is not None else None,
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        revision=int(row["revision"]),
    )


def _check_revision(current_revision: int, expected_revision: Any) -> None:
    if expected_revision is None:
        return
    try:
        expected = int(expected_revision)
    except (TypeError, ValueError) as exc:
        raise EventError("画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。") from exc
    if expected != current_revision:
        raise EventError("ほかの操作と重なりました。画面を再読み込みしてから、もう一度お試しください。")


async def _read_settings_row(conn: Any, guild_id: int) -> Any:
    cursor = await conn.execute("SELECT * FROM event_settings WHERE guild_id = ?", (int(guild_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def get_settings(db: Database, guild_id: int) -> EventSettings:
    """ギルドのイベント募集設定を返す（未設定なら既定 OFF の既定値）。"""
    async with db.read() as conn:
        row = await _read_settings_row(conn, guild_id)
    return _row_to_settings(row) if row is not None else EventSettings(guild_id=int(guild_id))


async def save_settings(
    db: Database,
    guild_id: int,
    *,
    enabled: bool | None = None,
    flip_enabled: bool = False,
    reminder_minutes: Any = None,
    timezone: Any = None,
    updated_by: int | None = None,
    expected_revision: Any = None,
) -> tuple[EventSettings, dict[str, dict[str, Any]]]:
    """設定を部分更新する（upsert）。戻り値は（新しい設定, 変わった項目）。

    `flip_enabled=True`（`enabled` は None）は、トランザクション内で読んだ最新の値の反転を書く
    （同時に 2 人が切り替えても片方の反転が消えない）。`enabled` と同時には指定できない。
    """
    if flip_enabled and enabled is not None:
        raise EventError("ON/OFF の指定と反転は同時にできません。")
    if enabled is not None and not isinstance(enabled, bool):
        raise EventError("イベント募集の ON/OFF は True / False で指定してください。")
    new_reminder = clean_reminder_minutes(reminder_minutes) if reminder_minutes is not None else None
    new_timezone = validate_timezone(timezone) if timezone is not None else None
    actor = int(updated_by) if updated_by is not None else None
    now = _now_iso()
    async with db.transaction() as conn:
        row = await _read_settings_row(conn, guild_id)
        current = _row_to_settings(row) if row is not None else EventSettings(guild_id=int(guild_id))
        _check_revision(current.revision, expected_revision)
        target_enabled = not current.enabled if flip_enabled else (current.enabled if enabled is None else enabled)
        target_reminder = current.reminder_minutes if new_reminder is None else new_reminder
        target_timezone = current.timezone if new_timezone is None else new_timezone
        changes: dict[str, dict[str, Any]] = {}
        if target_enabled != current.enabled:
            changes["enabled"] = {"old": current.enabled, "new": target_enabled}
        if target_reminder != current.reminder_minutes:
            changes["reminder_minutes"] = {"old": current.reminder_minutes, "new": target_reminder}
        if target_timezone != current.timezone:
            changes["timezone"] = {"old": current.timezone, "new": target_timezone}
        if not changes:
            return current, {}
        new_revision = current.revision + 1
        await conn.execute(
            """
            INSERT INTO event_settings (
                guild_id, enabled, reminder_minutes, timezone, revision, updated_at, updated_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                reminder_minutes = excluded.reminder_minutes,
                timezone = excluded.timezone,
                revision = excluded.revision,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                int(guild_id),
                int(target_enabled),
                int(target_reminder),
                target_timezone,
                new_revision,
                now,
                actor,
            ),
        )
    saved = EventSettings(
        guild_id=int(guild_id),
        enabled=target_enabled,
        reminder_minutes=int(target_reminder),
        timezone=target_timezone,
        revision=new_revision,
        updated_at=now,
        updated_by=actor,
    )
    return saved, changes


async def count_active(db: Database, guild_id: int, *, host_id: int | None = None) -> int:
    """受付中（`open`）のイベント数。"""
    sql = "SELECT COUNT(*) AS total FROM events WHERE guild_id = ? AND status = ?"
    params: list[Any] = [int(guild_id), STATUS_OPEN]
    if host_id is not None:
        sql += " AND host_id = ?"
        params.append(int(host_id))
    async with db.read() as conn:
        cursor = await conn.execute(sql, params)
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["total"]) if row else 0


async def create_event(
    db: Database,
    *,
    guild_id: int,
    channel_id: int,
    message_id: int | None,
    host_id: int,
    title: Any,
    starts_at: Any,
    description: Any = "",
    capacity: Any = 0,
    reminder_minutes: Any = None,
    now: Any = None,
) -> Event:
    """イベントを登録する（検証・opt-in・件数上限をすべてこの中で確認する）。"""
    clean_title_value = clean_title(title)
    clean_description_value = clean_description(description)
    clean_capacity_value = clean_capacity(capacity)
    clean_reminder_value = clean_reminder_minutes(reminder_minutes) if reminder_minutes is not None else None
    current = _moment(now)
    now_iso = _iso(current)
    async with db.transaction() as conn:
        row = await _read_settings_row(conn, guild_id)
        settings = _row_to_settings(row) if row is not None else EventSettings(guild_id=int(guild_id))
        if not settings.enabled:
            raise EventError("このサーバーではイベント募集が無効です。管理者が `/event toggle on` で有効にできます。")
        starts_iso = parse_starts_at(starts_at, timezone=settings.timezone, now=current)
        reminder = settings.reminder_minutes if clean_reminder_value is None else clean_reminder_value
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total FROM events WHERE guild_id = ? AND status = ?",
            (int(guild_id), STATUS_OPEN),
        )
        guild_row = await cursor.fetchone()
        await cursor.close()
        guild_total = int(guild_row["total"]) if guild_row is not None else 0
        if guild_total >= MAX_ACTIVE_PER_GUILD:
            raise EventError(
                f"このサーバーで同時に開催できるイベントは {MAX_ACTIVE_PER_GUILD} 件までです。"
                "終わったイベントを締め切ってから作成してください。"
            )
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total FROM events WHERE guild_id = ? AND host_id = ? AND status = ?",
            (int(guild_id), int(host_id), STATUS_OPEN),
        )
        host_row = await cursor.fetchone()
        await cursor.close()
        host_total = int(host_row["total"]) if host_row is not None else 0
        if host_total >= MAX_ACTIVE_PER_HOST:
            raise EventError(f"1 人が同時に開催できるイベントは {MAX_ACTIVE_PER_HOST} 件までです。")
        cursor = await conn.execute(
            """
            INSERT INTO events (
                guild_id, channel_id, message_id, host_id, title, description, starts_at,
                capacity, reminder_minutes, status, created_at, updated_at, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                int(guild_id),
                int(channel_id),
                int(message_id) if message_id is not None else None,
                int(host_id),
                clean_title_value,
                clean_description_value,
                starts_iso,
                int(clean_capacity_value),
                int(reminder),
                STATUS_OPEN,
                now_iso,
                now_iso,
            ),
        )
        event_id = int(cursor.lastrowid or 0)
        await cursor.close()
    event = await get_event(db, event_id)
    assert event is not None
    return event


async def get_event(db: Database, event_id: int) -> Event | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM events WHERE id = ?", (int(event_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_event(row) if row is not None else None


async def get_event_by_message(db: Database, message_id: int) -> Event | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM events WHERE message_id = ?", (int(message_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_event(row) if row is not None else None


async def list_events(
    db: Database,
    guild_id: int,
    *,
    limit: int = MAX_EVENT_LIST,
    include_cancelled: bool = True,
    now: Any = None,
) -> list[Event]:
    """ギルドのイベントを返す（これから始まるものが先・開始が近い順、残り枠に最近の終了分）。

    表示件数の上限は**これから始まるもの**に先に当てる（過去のイベントが上限を埋めても
    新しいイベントが一覧から消えない）。過去分は開始が新しい順に残りの枠へ入れる。
    """
    wanted = clamp_limit(limit, default=MAX_EVENT_LIST, maximum=200)
    current = _moment(now)
    threshold = _iso(current)
    status_filter = "" if include_cancelled else " AND status != 'cancelled'"
    async with db.read() as conn:
        cursor = await conn.execute(
            f"SELECT * FROM events WHERE guild_id = ? AND starts_at > ?{status_filter} ORDER BY starts_at ASC LIMIT ?",  # noqa: S608 - 固定の条件だけ
            (int(guild_id), threshold, wanted),
        )
        upcoming = [_row_to_event(row) for row in await cursor.fetchall()]
        await cursor.close()
        remaining = wanted - len(upcoming)
        past: list[Event] = []
        if remaining > 0:
            cursor = await conn.execute(
                f"SELECT * FROM events WHERE guild_id = ? AND starts_at <= ?{status_filter} ORDER BY starts_at DESC LIMIT ?",  # noqa: S608 - 固定の条件だけ
                (int(guild_id), threshold, remaining),
            )
            past = [_row_to_event(row) for row in await cursor.fetchall()]
            await cursor.close()
    return upcoming + past


async def summary(db: Database, guild_id: int, *, now: Any = None) -> EventSummary:
    """Web 画面向けの件数（全件・受付中・これから始まるもの）。上限に左右されない集計で数える。"""
    threshold = _iso(_moment(now))
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) AS open_total,"
            " SUM(CASE WHEN status != ? AND starts_at > ? THEN 1 ELSE 0 END) AS upcoming"
            " FROM events WHERE guild_id = ?",
            (STATUS_OPEN, STATUS_CANCELLED, threshold, int(guild_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return EventSummary(
        total=int(row["total"] or 0) if row is not None else 0,
        open=int(row["open_total"] or 0) if row is not None else 0,
        upcoming=int(row["upcoming"] or 0) if row is not None else 0,
    )


async def update_event(
    db: Database,
    event_id: int,
    *,
    title: Any = _UNSET,
    description: Any = _UNSET,
    starts_at: Any = _UNSET,
    capacity: Any = _UNSET,
    reminder_minutes: Any = _UNSET,
    now: Any = None,
    expected_revision: Any = None,
) -> tuple[Event, list[int]]:
    """受付中のイベントを変更する。戻り値は（更新後のイベント, 繰り上がった人数の ID）。

    定員を増やした・無制限にしたときは、空いた枠へキャンセル待ちの古い順に繰り上げる
    （呼び出し側が DM を送る）。開始時刻を変えたらリマインドは未送信・進捗 0 に戻す。
    """
    current = _moment(now)
    now_iso = _iso(current)
    promoted: list[int] = []
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM events WHERE id = ?", (int(event_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            raise EventError("イベントが見つかりません。")
        event = _row_to_event(row)
        _check_revision(event.revision, expected_revision)
        if event.status != STATUS_OPEN:
            raise EventError("締め切った・中止したイベントは変更できません。")
        settings_row = await _read_settings_row(conn, event.guild_id)
        timezone = str(settings_row["timezone"]) if settings_row is not None else DEFAULT_TIMEZONE
        new_title = event.title if title is _UNSET else clean_title(title)
        new_description = event.description if description is _UNSET else clean_description(description)
        new_starts = (
            parse_starts_at(starts_at, timezone=timezone, now=current) if starts_at is not _UNSET else event.starts_at
        )
        new_capacity = clean_capacity(capacity) if capacity is not _UNSET else event.capacity
        new_reminder = (
            clean_reminder_minutes(reminder_minutes) if reminder_minutes is not _UNSET else event.reminder_minutes
        )
        changes: dict[str, dict[str, Any]] = {}
        if new_title != event.title:
            changes["title"] = {"old": event.title, "new": new_title}
        if new_description != event.description:
            changes["description"] = {"old": event.description, "new": new_description}
        if new_starts != event.starts_at:
            changes["starts_at"] = {"old": event.starts_at, "new": new_starts}
        if new_capacity != event.capacity:
            changes["capacity"] = {"old": event.capacity, "new": new_capacity}
        if new_reminder != event.reminder_minutes:
            changes["reminder_minutes"] = {"old": event.reminder_minutes, "new": new_reminder}
        if not changes:
            return event, promoted
        counts = await _count_states(conn, event.id)
        if new_capacity > 0 and new_capacity < counts[RSVP_GOING]:
            raise EventError(f"定員は現在の参加者（{counts[RSVP_GOING]} 人）以上にしてください。")
        # 開始時刻を変えたら、新しい開始時刻に合わせてリマインドを送り直す（進捗も戻す）。
        resets_reminder = "starts_at" in changes
        reminded_at = None if resets_reminder else event.reminded_at
        sent_count = 0 if resets_reminder else event.reminder_sent_count
        await conn.execute(
            """
            UPDATE events
            SET title = ?, description = ?, starts_at = ?, capacity = ?, reminder_minutes = ?,
                reminded_at = ?, reminder_sent_count = ?, display_pending = 1, updated_at = ?, revision = revision + 1
            WHERE id = ?
            """,
            (
                new_title,
                new_description,
                new_starts,
                int(new_capacity),
                int(new_reminder),
                reminded_at,
                int(sent_count),
                now_iso,
                int(event_id),
            ),
        )
        if "capacity" in changes:
            # 定員を増やした・無制限にしたときは、空いた枠へキャンセル待ちを繰り上げる。
            promoted = await _promote_waitlist(conn, event.id, int(new_capacity), now_iso)
    updated = await get_event(db, event_id)
    assert updated is not None
    return updated, promoted


async def close_event(
    db: Database,
    event_id: int,
    *,
    now: Any = None,
    expected_revision: Any = None,
) -> Event | None:
    """受付中のイベントを締め切る（既に締切・中止なら変化なしで現在の状態を返す）。"""
    now_iso = _iso(_moment(now))
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM events WHERE id = ?", (int(event_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        event = _row_to_event(row)
        _check_revision(event.revision, expected_revision)
        if event.status != STATUS_OPEN:
            return event
        await conn.execute(
            "UPDATE events SET status = ?, closed_at = ?, display_pending = 1, updated_at = ?, revision = revision + 1"
            " WHERE id = ?",
            (STATUS_CLOSED, now_iso, now_iso, int(event_id)),
        )
    return await get_event(db, event_id)


async def cancel_event(
    db: Database,
    event_id: int,
    *,
    by_id: int | None = None,
    now: Any = None,
    expected_revision: Any = None,
) -> Event | None:
    """イベントを中止する（締切済みも中止できる。中止済みなら変化なしで返す）。"""
    now_iso = _iso(_moment(now))
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM events WHERE id = ?", (int(event_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        event = _row_to_event(row)
        _check_revision(event.revision, expected_revision)
        if event.status == STATUS_CANCELLED:
            return event
        await conn.execute(
            """
            UPDATE events
            SET status = ?, cancelled_at = ?, cancelled_by = ?, display_pending = 1, updated_at = ?,
                revision = revision + 1
            WHERE id = ?
            """,
            (STATUS_CANCELLED, now_iso, int(by_id) if by_id is not None else None, now_iso, int(event_id)),
        )
    return await get_event(db, event_id)


async def delete_event(db: Database, event_id: int) -> bool:
    """イベントと参加者を消す（投稿に失敗したときの後始末）。"""
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM event_rsvps WHERE event_id = ?", (int(event_id),))
        cursor = await conn.execute("DELETE FROM events WHERE id = ?", (int(event_id),))
        removed = cursor.rowcount
        await cursor.close()
    return bool(removed)


async def _count_states(conn: Any, event_id: int) -> dict[str, int]:
    cursor = await conn.execute(
        "SELECT state, COUNT(*) AS total FROM event_rsvps WHERE event_id = ? GROUP BY state",
        (int(event_id),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    counts = {RSVP_GOING: 0, RSVP_MAYBE: 0, RSVP_WAITLIST: 0}
    for row in rows:
        state = str(row["state"])
        if state in counts:
            counts[state] = int(row["total"])
    return counts


def _to_counts(raw: dict[str, int]) -> RsvpCounts:
    return RsvpCounts(
        going=raw.get(RSVP_GOING, 0),
        maybe=raw.get(RSVP_MAYBE, 0),
        waitlist=raw.get(RSVP_WAITLIST, 0),
    )


async def _promote_waitlist(conn: Any, event_id: int, capacity: int, now_iso: str) -> list[int]:
    """定員に空きがある限り、キャンセル待ちの古い順に `going` へ繰り上げる（`capacity=0` は全員）。"""
    promoted: list[int] = []
    while True:
        counts = await _count_states(conn, event_id)
        if capacity > 0 and counts[RSVP_GOING] >= capacity:
            break
        cursor = await conn.execute(
            """
            SELECT user_id FROM event_rsvps
            WHERE event_id = ? AND state = ?
            ORDER BY created_at ASC, user_id ASC
            LIMIT 1
            """,
            (int(event_id), RSVP_WAITLIST),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            break
        user_id = int(row["user_id"])
        await conn.execute(
            "UPDATE event_rsvps SET state = ?, updated_at = ? WHERE event_id = ? AND user_id = ?",
            (RSVP_GOING, now_iso, int(event_id), user_id),
        )
        promoted.append(user_id)
    return promoted


async def _waitlist_position(conn: Any, event_id: int, user_id: int) -> int | None:
    cursor = await conn.execute(
        """
        SELECT user_id FROM event_rsvps
        WHERE event_id = ? AND state = ?
        ORDER BY created_at ASC, user_id ASC
        """,
        (int(event_id), RSVP_WAITLIST),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    for index, row in enumerate(rows, start=1):
        if int(row["user_id"]) == int(user_id):
            return index
    return None


async def _has_waitlist(conn: Any, event_id: int) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM event_rsvps WHERE event_id = ? AND state = ? LIMIT 1", (int(event_id), RSVP_WAITLIST)
    )
    found = await cursor.fetchone() is not None
    await cursor.close()
    return found


async def set_rsvp(
    db: Database,
    event_id: int,
    user_id: int,
    action: str,
    *,
    now: Any = None,
) -> RsvpResult:
    """参加状態を変える（`action` は `going` / `maybe` / `cancel`）。

    定員に空きができたらキャンセル待ちを古い順に繰り上げ、`promoted` で返す。
    キャンセル待ちは**並んだ時刻**（`created_at`）の古い順で、途中から待ち行列に加わった人が
    以前の参加時刻で先頭に割り込むことはない。空きがあっても待ち行列が残っている間は、
    後から来た「参加」を先に通さず待ち行列の先頭へ繰り上げる。
    """
    if action not in ACTIONS:
        raise EventError(f"参加の操作が不正です: {action}")
    current = _moment(now)
    now_iso = _iso(current)
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM events WHERE id = ?", (int(event_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return RsvpResult(code=RESULT_MISSING)
        event = _row_to_event(row)
        # 中止・締切・開始時刻を過ぎたイベントには書き込めない。
        start = timeutil.parse_datetime(event.starts_at)
        if event.status != STATUS_OPEN or (start is not None and start <= current):
            return RsvpResult(code=RESULT_CLOSED, counts=_to_counts(await _count_states(conn, event.id)))
        settings_row = await _read_settings_row(conn, event.guild_id)
        enabled = bool(settings_row["enabled"]) if settings_row is not None else False
        if not enabled and action != ACTION_CANCEL:
            return RsvpResult(code=RESULT_DISABLED, counts=_to_counts(await _count_states(conn, event.id)))
        cursor = await conn.execute(
            "SELECT state, created_at FROM event_rsvps WHERE event_id = ? AND user_id = ?",
            (int(event.id), int(user_id)),
        )
        existing = await cursor.fetchone()
        await cursor.close()
        existing_state = str(existing["state"]) if existing is not None else None
        if action == ACTION_CANCEL:
            if existing is None:
                return RsvpResult(code=RESULT_NOT_JOINED, counts=_to_counts(await _count_states(conn, event.id)))
            await conn.execute(
                "DELETE FROM event_rsvps WHERE event_id = ? AND user_id = ?", (int(event.id), int(user_id))
            )
            promoted = (
                await _promote_waitlist(conn, event.id, event.capacity, now_iso) if existing_state == RSVP_GOING else []
            )
            counts = _to_counts(await _count_states(conn, event.id))
            return RsvpResult(code=RESULT_LEFT, promoted=promoted, counts=counts)

        promoted_all: list[int] = []
        if action == ACTION_GOING:
            if existing_state == RSVP_GOING:
                return RsvpResult(
                    code=RESULT_ALREADY, state=RSVP_GOING, counts=_to_counts(await _count_states(conn, event.id))
                )
            raw_counts = await _count_states(conn, event.id)
            room = event.capacity == 0 or raw_counts[RSVP_GOING] < event.capacity
            if room:
                # 先に待ち行列の先頭を空きへ繰り上げる（既存の待ちがあればそちらが優先）。
                promoted_all = await _promote_waitlist(conn, event.id, event.capacity, now_iso)
            if existing_state == RSVP_WAITLIST and int(user_id) in promoted_all:
                # 押し直した本人が先頭で繰り上がった。追加の書き込みは要らない。
                counts = _to_counts(await _count_states(conn, event.id))
                return RsvpResult(code=RESULT_OK, state=RSVP_GOING, promoted=promoted_all, counts=counts)
            raw_counts = await _count_states(conn, event.id)
            room = event.capacity == 0 or raw_counts[RSVP_GOING] < event.capacity
            target_state = RSVP_GOING if room and not await _has_waitlist(conn, event.id) else RSVP_WAITLIST
        else:
            target_state = RSVP_MAYBE

        # キャンセル待ちに新しく並ぶときは、並んだ時刻を基準にする（以前の参加時刻で先頭に
        # 割り込ませない）。すでにキャンセル待ちの人が押し直すときは元の順番を保つ。
        rejoin_waitlist = target_state == RSVP_WAITLIST and existing_state != RSVP_WAITLIST
        created_at = now_iso if rejoin_waitlist or existing is None else str(existing["created_at"])
        await conn.execute(
            """
            INSERT INTO event_rsvps (event_id, user_id, state, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(event_id, user_id) DO UPDATE SET
                state = excluded.state,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (int(event.id), int(user_id), target_state, created_at, now_iso),
        )
        if existing_state == RSVP_GOING and target_state != RSVP_GOING:
            # 参加から仮参加に変えて空いた枠は、キャンセル待ちの人へ譲る。
            promoted_all = [*promoted_all, *await _promote_waitlist(conn, event.id, event.capacity, now_iso)]
        result_counts = _to_counts(await _count_states(conn, event.id))
        position = await _waitlist_position(conn, event.id, user_id) if target_state == RSVP_WAITLIST else None
        return RsvpResult(
            code=RESULT_OK, state=target_state, promoted=promoted_all, counts=result_counts, position=position
        )


async def counts(db: Database, event_id: int) -> RsvpCounts:
    """参加状態ごとの人数。"""
    async with db.read() as conn:
        raw = await _count_states(conn, event_id)
    return _to_counts(raw)


async def attendees(db: Database, event_id: int, state: str | None = None) -> list[int]:
    """参加者のユーザー ID を返す（`state` を省くと全員・並びは参加順）。"""
    sql = "SELECT user_id FROM event_rsvps WHERE event_id = ?"
    params: list[Any] = [int(event_id)]
    if state is not None:
        sql += " AND state = ?"
        params.append(state)
    sql += " ORDER BY created_at ASC, user_id ASC"
    async with db.read() as conn:
        cursor = await conn.execute(sql, params)
        rows = await cursor.fetchall()
        await cursor.close()
    return [int(row["user_id"]) for row in rows]


async def participants(db: Database, event_id: int) -> dict[str, list[int]]:
    """状態ごとの参加者一覧（Embed・Web の表示用）。"""
    result: dict[str, list[int]] = {RSVP_GOING: [], RSVP_MAYBE: [], RSVP_WAITLIST: []}
    sql = "SELECT user_id, state FROM event_rsvps WHERE event_id = ? ORDER BY created_at ASC, user_id ASC"
    async with db.read() as conn:
        cursor = await conn.execute(sql, (int(event_id),))
        rows = await cursor.fetchall()
        await cursor.close()
    for row in rows:
        state = str(row["state"])
        if state in result:
            result[state].append(int(row["user_id"]))
    return result


def reminder_due_at(event: Event) -> datetime | None:
    """開始前リマインドを送る時刻（無効・壊れた日時なら None）。"""
    if event.reminder_minutes <= 0:
        return None
    start = timeutil.parse_datetime(event.starts_at)
    if start is None:
        return None
    return start - timedelta(minutes=event.reminder_minutes)


async def due_reminders(db: Database, *, now: Any = None, limit: int = REMINDER_LIMIT) -> list[Event]:
    """開始前リマインドを送る時刻を過ぎた未送信のイベント（中止・キャンセル済みは除く）。"""
    current = _moment(now)
    wanted = max(1, min(int(limit), 200))
    found: list[Event] = []
    last_id = 0
    while len(found) < wanted:
        cursor = await db.conn.execute(
            """
            SELECT * FROM events
            WHERE id > ? AND status IN (?, ?) AND reminded_at IS NULL AND reminder_minutes > 0
            ORDER BY id ASC LIMIT 200
            """,
            (last_id, STATUS_OPEN, STATUS_CLOSED),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        if not rows:
            break
        last_id = int(rows[-1]["id"])
        for row in rows:
            event = _row_to_event(row)
            start = timeutil.parse_datetime(event.starts_at)
            remind_at = reminder_due_at(event)
            if start is None or remind_at is None:
                continue
            if remind_at <= current < start:
                found.append(event)
                if len(found) >= wanted:
                    break
        if len(rows) < 200:
            break
    return found


async def claim_reminder(db: Database, event_id: int, *, now: Any = None) -> bool:
    """リマインドの送信権を 1 回だけ取る（送信の直前に呼ぶ。再起動しても二重送信しない）。"""
    current = _moment(now)
    updated = await db.write(
        """
        UPDATE events SET reminded_at = ?
        WHERE id = ? AND reminded_at IS NULL AND status IN (?, ?) AND reminder_minutes > 0 AND starts_at > ?
        """,
        (_iso(current), int(event_id), STATUS_OPEN, STATUS_CLOSED, _iso(current)),
    )
    return bool(updated)


async def release_reminder(db: Database, event_id: int) -> None:
    """送信に失敗したリマインドの送信権を戻す（次の周期で再試行できるようにする）。"""
    await db.write(
        "UPDATE events SET reminded_at = NULL WHERE id = ? AND status IN (?, ?)",
        (int(event_id), STATUS_OPEN, STATUS_CLOSED),
    )


async def mark_reminded(db: Database, event_id: int, *, now: Any = None) -> None:
    """手動のリマインド送信後に時刻を記録する。"""
    await db.write(
        "UPDATE events SET reminded_at = ?, updated_at = ? WHERE id = ?",
        (_iso(_moment(now)), _iso(_moment(now)), int(event_id)),
    )


async def advance_reminder_progress(db: Database, event_id: int, count: int) -> int:
    """分割送信したリマインドの進捗（先頭から送り終えた人数）を `count` 人ぶん進める。"""
    step = max(1, int(count))
    await db.write(
        "UPDATE events SET reminder_sent_count = reminder_sent_count + ? WHERE id = ?",
        (step, int(event_id)),
    )
    event = await get_event(db, event_id)
    return event.reminder_sent_count if event is not None else 0


async def reset_reminder_progress(db: Database, event_id: int) -> None:
    """手動送信の前にリマインドの進捗を 0 に戻す（全員へ送り直す）。"""
    await db.write("UPDATE events SET reminder_sent_count = 0 WHERE id = ?", (int(event_id),))


async def clear_display_pending(db: Database, event_id: int) -> None:
    """募集メッセージの表示更新が成功したら未反映の印を下ろす。"""
    await db.write("UPDATE events SET display_pending = 0 WHERE id = ?", (int(event_id),))


async def pending_display_events(db: Database, *, limit: int = 20) -> list[Event]:
    """表示更新が失敗して未反映のままのイベント（次の周期で再試行する）。"""
    wanted = max(1, min(int(limit), 200))
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM events WHERE display_pending = 1 ORDER BY updated_at ASC LIMIT ?", (wanted,)
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
    return [_row_to_event(row) for row in rows]


async def close_due(db: Database, *, now: Any = None, limit: int = CLOSE_DUE_LIMIT) -> list[Event]:
    """開始時刻を過ぎた受付中のイベントを締め切る（変更したイベントを返す）。"""
    current = _moment(now)
    now_iso = _iso(current)
    closed: list[Event] = []
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM events WHERE status = ? ORDER BY starts_at ASC LIMIT ?",
            (STATUS_OPEN, max(1, min(int(limit), 200))),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        for row in rows:
            event = _row_to_event(row)
            start = timeutil.parse_datetime(event.starts_at)
            if start is not None and start > current:
                continue
            result = await conn.execute(
                """
                UPDATE events SET status = ?, closed_at = ?, display_pending = 1, updated_at = ?,
                    revision = revision + 1
                WHERE id = ? AND status = ?
                """,
                (STATUS_CLOSED, now_iso, now_iso, event.id, STATUS_OPEN),
            )
            if result.rowcount:
                closed.append(
                    Event(
                        **{
                            **{slot: getattr(event, slot) for slot in event.__dataclass_fields__},
                            "status": STATUS_CLOSED,
                            "closed_at": now_iso,
                            "updated_at": now_iso,
                            "revision": event.revision + 1,
                        }
                    )
                )
            await result.close()
    return closed
