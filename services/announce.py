"""定期アナウンス（毎日・毎週の決まった時刻に自動投稿する）を扱う。

- 時刻は**アナウンスごとのタイムゾーン**（既定 `Asia/Tokyo`）で解釈し、保存は UTC の
  ISO 8601 で行う。夏時間のある地域では、その地域の夏時間に従って投稿時刻が動く
  （`zoneinfo` で毎回計算し直すため、夏時間の切り替えを手で直す必要はない）。
- 送信は Cog 側（`cogs/announce.py`）が行う。この層は `discord` を import しない。
- **同じ回を二度送らない**: 送信の前に「その回の時刻（ローカル表記の ISO）」を
  冪等キーとして `claim_slot()` で確保する。確保できた 1 回だけが送信し、同時に
  `next_run_at` を次の回へ進める。プロセスが落ちて再起動しても、確保済みの回は
  もう一度送らない（未送信の回だけが対象になる）。
- 文面は Embed で送り、メンションは一切飛ばさない（`AllowedMentions.none()` は Cog 側）。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services.database import Database, clamp_limit

MAX_ANNOUNCEMENTS_PER_GUILD = 25
MAX_NAME = 40
MAX_TITLE = 100
MAX_CONTENT = 1800
DEFAULT_TIMEZONE = "Asia/Tokyo"

KIND_DAILY = "daily"
KIND_WEEKLY = "weekly"
KINDS = (KIND_DAILY, KIND_WEEKLY)

WEEKDAYS: dict[str, int] = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
WEEKDAY_LABELS = {
    "mon": "月曜",
    "tue": "火曜",
    "wed": "水曜",
    "thu": "木曜",
    "fri": "金曜",
    "sat": "土曜",
    "sun": "日曜",
}
_WEEKDAY_ALIASES = {
    "月": 0,
    "月曜": 0,
    "月曜日": 0,
    "火": 1,
    "火曜": 1,
    "火曜日": 1,
    "水": 2,
    "水曜": 2,
    "水曜日": 2,
    "木": 3,
    "木曜": 3,
    "木曜日": 3,
    "金": 4,
    "金曜": 4,
    "金曜日": 4,
    "土": 5,
    "土曜": 5,
    "土曜日": 5,
    "日": 6,
    "日曜": 6,
    "日曜日": 6,
}
# Web の選択肢に出す代表的なタイムゾーン（これ以外も IANA 名なら指定できる）。
COMMON_TIMEZONES = (
    "Asia/Tokyo",
    "UTC",
    "Asia/Seoul",
    "Asia/Shanghai",
    "Asia/Singapore",
    "Europe/London",
    "Europe/Berlin",
    "America/New_York",
    "America/Los_Angeles",
    "Australia/Sydney",
)

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
# `毎日09:00` / `毎週月曜09:00` / `weekly mon 09:00` を区切りの有無に関係なく受ける。
_COMPACT_RE = re.compile(r"^(毎日|daily|毎週|weekly)\s*([^\d\s]*)\s*(\d{1,2}:\d{2})$")
# 制御文字（C0・DEL・C1）。改行は本文だけ許可する。
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


class AnnounceError(ValueError):
    """定期アナウンスの入力・設定が不正（呼び出し側で画面／Embed のエラーにする）。"""


@dataclass(slots=True)
class Schedule:
    """毎日／毎週の投稿時刻（ローカル時刻）。"""

    kind: str
    hour: int
    minute: int
    weekday: int | None = None

    @property
    def text(self) -> str:
        """保存・表示に使う正規形（`daily 09:00` / `weekly mon 09:00`）。"""
        if self.kind == KIND_WEEKLY:
            key = _weekday_key(self.weekday if self.weekday is not None else 0)
            return f"{KIND_WEEKLY} {key} {self.hour:02d}:{self.minute:02d}"
        return f"{KIND_DAILY} {self.hour:02d}:{self.minute:02d}"

    @property
    def label(self) -> str:
        """画面向けの日本語表記。"""
        if self.kind == KIND_WEEKLY:
            key = _weekday_key(self.weekday if self.weekday is not None else 0)
            return f"毎週 {WEEKDAY_LABELS.get(key, key)} {self.hour:02d}:{self.minute:02d}"
        return f"毎日 {self.hour:02d}:{self.minute:02d}"


@dataclass(slots=True)
class Announcement:
    id: int
    guild_id: int
    name: str
    channel_id: int
    schedule: str
    timezone: str
    title: str
    content: str
    enabled: bool = False
    next_run_at: str | None = None
    last_slot: str | None = None
    last_sent_slot: str | None = None
    last_sent_at: str | None = None
    sent_count: int = 0
    last_error: str = ""
    revision: int = 1
    created_by: int | None = None
    created_at: str = ""
    updated_at: str = ""
    updated_by: int | None = None

    @property
    def parsed_schedule(self) -> Schedule:
        return parse_schedule(self.schedule)


def now_utc() -> datetime:
    """現在時刻（UTC）。予定の計算をテストで固定できるよう、1 か所にまとめる。"""
    return datetime.now(UTC)


def _now() -> str:
    return now_utc().isoformat()


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _row(row) -> Announcement:
    return Announcement(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        name=str(row["name"]),
        channel_id=int(row["channel_id"]),
        schedule=str(row["schedule"]),
        timezone=str(row["timezone"]),
        title=str(row["title"] or ""),
        content=str(row["content"]),
        enabled=bool(row["enabled"]),
        next_run_at=str(row["next_run_at"]) if row["next_run_at"] else None,
        last_slot=str(row["last_slot"]) if row["last_slot"] else None,
        last_sent_slot=str(row["last_sent_slot"]) if row["last_sent_slot"] else None,
        last_sent_at=str(row["last_sent_at"]) if row["last_sent_at"] else None,
        sent_count=int(row["sent_count"]),
        last_error=str(row["last_error"] or ""),
        revision=int(row["revision"]),
        created_by=int(row["created_by"]) if row["created_by"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def _weekday_key(value: int) -> str:
    for key, number in WEEKDAYS.items():
        if number == int(value):
            return key
    return "mon"


def _weekday_number(day: str) -> int:
    """曜日の指定（`mon`〜`sun`・`月`〜`日`・`月曜日`）を 0〜6 にする。"""
    value = (day or "").strip()
    weekday = WEEKDAYS.get(value.lower())
    if weekday is None:
        weekday = _WEEKDAY_ALIASES.get(value)
    if weekday is None:
        raise AnnounceError("曜日は `月`・`火`…`日`（または `mon`〜`sun`）で指定してください。")
    return weekday


def _parse_time(text: str) -> tuple[int, int]:
    match = _TIME_RE.fullmatch(text.strip())
    if not match:
        raise AnnounceError("時刻は `09:00` の形式（24 時間表記）で指定してください。")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise AnnounceError("時刻は 00:00〜23:59 の範囲で指定してください。")
    return hour, minute


def parse_schedule(value: str) -> Schedule:
    """`when` 文字列を解釈する。

    受け付ける形（日本語・英語のどちらでもよい）:

    - `09:00`（時刻だけなら毎日）
    - `daily 09:00` / `毎日 09:00`
    - `weekly mon 09:00` / `weekly 月 09:00` / `毎週月 09:00` / `毎週月曜日 09:00`
    """
    text = (value or "").strip()
    if not text:
        raise AnnounceError("投稿する時刻を指定してください（例: `毎日 09:00`）。")
    # `毎日09:00` / `weeklymon09:00` / `毎週 月曜09:00` のように、区切りの有無が混ざっていても
    # 先に正規形（`daily 09:00` / `weekly mon 09:00`）へそろえる。
    compact = _COMPACT_RE.fullmatch(text)
    if compact is not None:
        head, day, clock = compact.group(1).lower(), compact.group(2) or "", compact.group(3)
        text = f"{head} {day} {clock}" if day else f"{head} {clock}"
    parts = text.split()
    if len(parts) == 1:
        hour, minute = _parse_time(parts[0])
        return Schedule(kind=KIND_DAILY, hour=hour, minute=minute)
    head = parts[0]
    lowered = head.lower()
    if lowered in {"daily", "毎日"}:
        if len(parts) != 2:
            raise AnnounceError("毎日なら `毎日 09:00` のように曜日を入れずに指定してください。")
        hour, minute = _parse_time(parts[1])
        return Schedule(kind=KIND_DAILY, hour=hour, minute=minute)
    if lowered == "weekly":
        if len(parts) != 3:
            raise AnnounceError("毎週なら `毎週 mon 09:00` のように曜日と時刻を指定してください。")
        weekday = _weekday_number(parts[1])
        hour, minute = _parse_time(parts[2])
        return Schedule(kind=KIND_WEEKLY, hour=hour, minute=minute, weekday=weekday)
    if head.startswith("毎週"):
        # `毎週月曜 09:00`（曜日が先頭に続く）と `毎週 月曜 09:00` の両方を受ける。
        rest = head[2:]
        if rest:
            if len(parts) != 2:
                raise AnnounceError("`毎週月曜 09:00` の形式で指定してください。")
            weekday = _weekday_number(rest)
            hour, minute = _parse_time(parts[1])
            return Schedule(kind=KIND_WEEKLY, hour=hour, minute=minute, weekday=weekday)
        if len(parts) != 3:
            raise AnnounceError("`毎週 月曜 09:00` の形式で指定してください。")
        weekday = _weekday_number(parts[1])
        hour, minute = _parse_time(parts[2])
        return Schedule(kind=KIND_WEEKLY, hour=hour, minute=minute, weekday=weekday)
    raise AnnounceError("`毎日 09:00` または `毎週月曜 09:00` の形式で指定してください。")


def validate_timezone(name: str) -> str:
    """IANA のタイムゾーン名かを確かめる（夏時間の判定に使うため必須）。"""
    value = (name or "").strip() or DEFAULT_TIMEZONE
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise AnnounceError(
            f"タイムゾーン `{value}` は使えません。`Asia/Tokyo` のような IANA の名前で指定してください。"
        ) from exc
    return value


def clean_name(name: str) -> str:
    value = _CONTROL_RE.sub("", (name or "").replace("\n", " ")).strip()
    if not value:
        raise AnnounceError("アナウンスの名前を入力してください。")
    if len(value) > MAX_NAME:
        raise AnnounceError(f"名前は {MAX_NAME} 文字以内にしてください。")
    return value


def clean_title(title: str | None) -> str:
    value = _CONTROL_RE.sub("", (title or "").replace("\n", " ")).strip()
    if len(value) > MAX_TITLE:
        raise AnnounceError(f"見出しは {MAX_TITLE} 文字以内にしてください。")
    return value


def clean_content(content: str) -> str:
    """本文を整える（制御文字を落とし、長さを確かめる）。"""
    value = _CONTROL_RE.sub("", (content or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
    if not value:
        raise AnnounceError("アナウンスの本文を入力してください。")
    if len(value) > MAX_CONTENT:
        raise AnnounceError(f"本文は {MAX_CONTENT} 文字以内にしてください。")
    return value


def _local_candidates(schedule: Schedule, zone: ZoneInfo, *, start: date, days: int) -> list[datetime]:
    """指定日以降のローカル時刻の候補（夏時間で時刻が飛ぶ日も `zoneinfo` に任せる）。"""
    candidates: list[datetime] = []
    for offset in range(days + 1):
        current = start + timedelta(days=offset)
        if schedule.kind == KIND_WEEKLY and current.weekday() != (schedule.weekday or 0):
            continue
        candidates.append(
            datetime(current.year, current.month, current.day, schedule.hour, schedule.minute, tzinfo=zone)
        )
    return candidates


def next_run_at(schedule: Schedule, timezone: str, *, now: datetime | None = None) -> str:
    """次に投稿する時刻（UTC の ISO 8601）を返す。

    `now` は UTC（無ければ `now_utc()`）。ローカル時刻に直してから、**今より後**で
    いちばん近い候補を選ぶ。夏時間で存在しない時刻は、その地域の解決結果
    （切り替え直後の実時刻）に従う。
    """
    moment = (now or now_utc()).astimezone(UTC)
    zone = ZoneInfo(validate_timezone(timezone))
    local_now = moment.astimezone(zone)
    days = 8 if schedule.kind == KIND_WEEKLY else 2
    # 夏時間の切り替え（23 時間・25 時間の日）でも取りこぼさないよう、1 日多めに探す。
    for candidate in _local_candidates(schedule, zone, start=local_now.date(), days=days + 1):
        instant = candidate.astimezone(UTC)
        if instant > moment:
            return _iso(instant)
    # ここへは来ない（毎日なら 2 日以内、毎週なら 8 日以内に必ず候補がある）が、
    # 万一のときも「投稿されないまま」にせず 1 週間後へ進める。
    return _iso(moment + timedelta(days=7))


def slot_key(schedule: Schedule, timezone: str, *, now: datetime | None = None) -> tuple[str, str]:
    """送信する回の冪等キーと、その回の次回時刻を返す。

    キーは「その回の実際の時刻」の UTC ISO 8601（例: `2026-12-15T00:00:00+00:00`）。
    ローカル時刻だけをキーにすると、タイムゾーンを変えたときに別の回が同じキーに
    なって同じ回を送れなくなるため、時刻そのもので識別する。同じ回を二度確保できない
    ようにすることで、ループの重複・再起動・Web からの同時操作でも二重投稿しない。
    戻り値は `(slot, next_run_at_after_slot)`。

    毎週のアナウンスは、Bot の停止などで数日遅れて処理されることがあるため、
    **8 日前までさかのぼって直近の回**を選ぶ（水曜日に月曜分を処理しても、
    次の月曜の回を先に消費しない）。
    """
    moment = (now or now_utc()).astimezone(UTC)
    zone = ZoneInfo(validate_timezone(timezone))
    local_now = moment.astimezone(zone)
    lookback = 8 if schedule.kind == KIND_WEEKLY else 1
    candidates = _local_candidates(schedule, zone, start=local_now.date() - timedelta(days=lookback), days=lookback + 8)
    past = [candidate for candidate in candidates if candidate.astimezone(UTC) <= moment]
    future = [candidate for candidate in candidates if candidate.astimezone(UTC) > moment]
    if past:
        chosen = past[-1]
        following = future[0] if future else chosen + timedelta(days=7 if schedule.kind == KIND_WEEKLY else 1)
    elif future:
        # まだ一度も予定時刻を過ぎていない（ON にした直後など）。
        chosen = future[0]
        following = future[1] if len(future) > 1 else chosen + timedelta(days=7 if schedule.kind == KIND_WEEKLY else 1)
    else:  # pragma: no cover - 候補は必ず見つかる
        chosen = local_now
        following = local_now + timedelta(days=7 if schedule.kind == KIND_WEEKLY else 1)
    return _iso(chosen), _iso(following.astimezone(UTC))


async def get(db: Database, guild_id: int, announcement_id: int) -> Announcement | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM announcements WHERE guild_id = ? AND id = ?",
            (int(guild_id), int(announcement_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def list_all(db: Database, guild_id: int) -> list[Announcement]:
    """ギルドのアナウンスを新しい順に返す（表示用。判断には使わない）。"""
    cursor = await db.conn.execute(
        "SELECT * FROM announcements WHERE guild_id = ? ORDER BY id DESC LIMIT ?",
        (int(guild_id), MAX_ANNOUNCEMENTS_PER_GUILD),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def due(db: Database, *, now: datetime | None = None, limit: int = 20) -> list[Announcement]:
    """投稿時刻が来た有効なアナウンス（壊れた時刻の行は読める範囲だけ返す）。"""
    moment = (now or now_utc()).astimezone(UTC).isoformat()
    # 判断（何を送るか）に使う読み取りなので、未コミットの変更を読まないよう db.read() を通す。
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT * FROM announcements
            WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?
            ORDER BY next_run_at ASC LIMIT ?
            """,
            (moment, clamp_limit(limit, default=20, maximum=200)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    items: list[Announcement] = []
    for row in rows:
        try:
            items.append(_row(row))
        except (TypeError, ValueError, KeyError):
            # 壊れた行でループ全体を止めない（管理画面から直せる）。
            continue
    return items


async def create(
    db: Database,
    *,
    guild_id: int,
    name: str,
    channel_id: int,
    when: str,
    content: str,
    title: str = "",
    timezone: str = DEFAULT_TIMEZONE,
    enabled: bool = False,
    created_by: int | None = None,
) -> Announcement:
    """アナウンスを作る（既定は停止・`enabled=False`。明示的に ON にしたときだけ投稿する）。"""
    schedule = parse_schedule(when)
    zone = validate_timezone(timezone)
    clean = Announcement(
        id=0,
        guild_id=int(guild_id),
        name=clean_name(name),
        channel_id=int(channel_id),
        schedule=schedule.text,
        timezone=zone,
        title=clean_title(title),
        content=clean_content(content),
        enabled=bool(enabled),
        next_run_at=next_run_at(schedule, zone) if enabled else None,
    )
    now = _now()
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT COUNT(*) AS total FROM announcements WHERE guild_id = ?", (clean.guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and int(row["total"]) >= MAX_ANNOUNCEMENTS_PER_GUILD:
            raise AnnounceError(f"定期アナウンスはサーバーごとに {MAX_ANNOUNCEMENTS_PER_GUILD} 件までです。")
        cursor = await conn.execute(
            "SELECT 1 FROM announcements WHERE guild_id = ? AND name = ?", (clean.guild_id, clean.name)
        )
        duplicate = await cursor.fetchone()
        await cursor.close()
        if duplicate is not None:
            raise AnnounceError(f"`{clean.name}` という名前のアナウンスはすでにあります。別の名前にしてください。")
        try:
            cursor = await conn.execute(
                """
                INSERT INTO announcements
                    (guild_id, name, channel_id, schedule, timezone, title, content, enabled,
                     next_run_at, sent_count, created_by, created_at, updated_at, updated_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    clean.guild_id,
                    clean.name,
                    clean.channel_id,
                    clean.schedule,
                    clean.timezone,
                    clean.title,
                    clean.content,
                    1 if clean.enabled else 0,
                    clean.next_run_at,
                    created_by,
                    now,
                    now,
                    created_by,
                ),
            )
            new_id = cursor.lastrowid
            await cursor.close()
        except sqlite3.IntegrityError as exc:
            # 同じ名前を同時に作ろうとした（一意索引）。事前の確認をすり抜けた分もここで断る。
            raise AnnounceError(
                f"`{clean.name}` という名前のアナウンスはすでにあります。別の名前にしてください。"
            ) from exc
    stored = await get(db, clean.guild_id, int(new_id or 0))
    if stored is None:
        raise AnnounceError("アナウンスを保存できませんでした。もう一度お試しください。")
    return stored


async def update(
    db: Database,
    guild_id: int,
    announcement_id: int,
    *,
    name: str | None = None,
    channel_id: int | None = None,
    when: str | None = None,
    content: str | None = None,
    title: str | None = None,
    timezone: str | None = None,
    enabled: bool | None = None,
    updated_by: int | None = None,
    expected_revision: int | None = None,
) -> tuple[Announcement, dict[str, dict[str, object]]]:
    """アナウンスを更新する（変更点を `{項目: {"old", "new"}}` で返す）。

    `expected_revision` を渡すと、**読んだときの設定の世代のままのときだけ**保存する
    （別の管理者が先に保存していたら、古い画面の内容で上書きしない）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM announcements WHERE guild_id = ? AND id = ?",
            (int(guild_id), int(announcement_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            raise AnnounceError("アナウンスが見つかりません（削除された可能性があります）。")
        current = _row(row)
        if expected_revision is not None and current.revision != int(expected_revision):
            raise AnnounceError(
                "ほかの操作でこのアナウンスが変更されました。画面を読み込み直してから、もう一度お試しください。"
            )
        new_name = clean_name(name) if name is not None else current.name
        new_channel = int(channel_id) if channel_id is not None else current.channel_id
        schedule = parse_schedule(when) if when is not None else current.parsed_schedule
        new_zone = validate_timezone(timezone) if timezone is not None else current.timezone
        new_title = clean_title(title) if title is not None else current.title
        new_content = clean_content(content) if content is not None else current.content
        new_enabled = current.enabled if enabled is None else bool(enabled)
        if new_name != current.name:
            cursor = await conn.execute(
                "SELECT 1 FROM announcements WHERE guild_id = ? AND name = ? AND id != ?",
                (int(guild_id), new_name, int(announcement_id)),
            )
            duplicate = await cursor.fetchone()
            await cursor.close()
            if duplicate is not None:
                raise AnnounceError(f"`{new_name}` という名前のアナウンスはすでにあります。")
        schedule_text = schedule.text
        # 時刻・タイムゾーン・ON/OFF が変わったときだけ次回を計算し直す（変更なしの保存で
        # 次の回を今からずらさない）。
        recompute = new_enabled and (
            not current.enabled
            or schedule_text != current.schedule
            or new_zone != current.timezone
            or current.next_run_at is None
        )
        if not new_enabled:
            new_next: str | None = None
        elif recompute:
            new_next = next_run_at(schedule, new_zone)
        else:
            new_next = current.next_run_at
        changes: dict[str, dict[str, object]] = {}
        for key, before, after in (
            ("name", current.name, new_name),
            ("channel_id", current.channel_id, new_channel),
            ("schedule", current.schedule, schedule_text),
            ("timezone", current.timezone, new_zone),
            ("title", current.title, new_title),
            ("content", current.content, new_content),
            ("enabled", current.enabled, new_enabled),
        ):
            if before != after:
                changes[key] = {"old": before, "new": after}
        now = _now()
        sql = """
            UPDATE announcements
            SET name = ?, channel_id = ?, schedule = ?, timezone = ?, title = ?, content = ?,
                enabled = ?, next_run_at = ?, updated_at = ?, updated_by = ?, last_error = ''
        """
        params: list[object] = [
            new_name,
            new_channel,
            schedule_text,
            new_zone,
            new_title,
            new_content,
            1 if new_enabled else 0,
            new_next,
            now,
            updated_by,
        ]
        if changes:
            # 設定の世代を進める。送信待ちの間に見出し・名前・本文だけを変えても、
            # 古い送信の結果（`mark_sent` / `mark_error`）が新しい内容を上書きしない。
            sql += ", revision = revision + 1"
        sql += " WHERE guild_id = ? AND id = ?"
        params.extend((int(guild_id), int(announcement_id)))
        await conn.execute(sql, tuple(params))
        # この呼び出しが保存した行を、同じトランザクションの中で読む（コミット直後に
        # 別の操作が保存しても、違う行を返さない）。
        cursor = await conn.execute(
            "SELECT * FROM announcements WHERE guild_id = ? AND id = ?",
            (int(guild_id), int(announcement_id)),
        )
        saved = await cursor.fetchone()
        await cursor.close()
    if saved is None:
        raise AnnounceError("アナウンスを保存できませんでした。もう一度お試しください。")
    return _row(saved), changes


async def delete(db: Database, guild_id: int, announcement_id: int) -> bool:
    removed = await db.write(
        "DELETE FROM announcements WHERE guild_id = ? AND id = ?",
        (int(guild_id), int(announcement_id)),
    )
    return bool(removed)


async def claim_slot(
    db: Database,
    announcement_id: int,
    *,
    slot: str,
    next_at: str,
    expected_next_at: str | None = None,
    expected_revision: int | None = None,
) -> bool:
    """その回の送信権を確保する（確保できた 1 回だけが `True`）。

    `last_slot` が同じ回のままなら `rowcount` が 0 になり、二重送信しない。
    確保と同時に次の回へ `next_run_at` を進める（送信に失敗しても、同じ回を
    何度も試して連投しない）。送信できたかは `mark_sent()` で別に記録する
    （確保しただけで送れなかった回を「最終送信」に出さない）。
    """
    moment = _now()
    sql = """
        UPDATE announcements
        SET last_slot = ?, next_run_at = ?, updated_at = ?, last_error = ''
        WHERE id = ? AND enabled = 1 AND (last_slot IS NULL OR last_slot != ?)
    """
    params: list[object] = [slot, next_at, moment, int(announcement_id), slot]
    if expected_next_at is not None:
        # 呼び出し側が読んだ「今回の予定」から変わっていたら確保しない（停止・時刻変更・
        # 別の処理が先に送った場合に、古い内容・古い投稿先で送らない）。
        sql += " AND next_run_at = ?"
        params.append(expected_next_at)
    if expected_revision is not None:
        # 本文・見出し・名前だけの編集も含め、読んだあとに設定が変わっていたら確保しない
        # （送る内容を読んだときの設定と一致させる）。
        sql += " AND revision = ?"
        params.append(int(expected_revision))
    updated = await db.write(sql, tuple(params))
    return bool(updated)


async def mark_sent(
    db: Database,
    announcement_id: int,
    *,
    slot: str,
    sent_at: str | None = None,
    revision: int | None = None,
) -> bool:
    """送信できた回を記録する（最終送信時刻と送信回数）。

    `slot` を条件にするため、確保した回と違えば何もしない。さらに `last_sent_slot` を
    条件にするので、**同じ回をもう一度記録しても `sent_count` は増えない**（冪等）。
    `revision` を渡すと、確保したあとに設定を変えられた場合は記録しない（古い送信の
    結果を新しい設定の行に残さない）。
    """
    moment = sent_at or _now()
    sql = """
        UPDATE announcements
        SET last_sent_at = ?, last_sent_slot = ?, sent_count = sent_count + 1,
            last_error = '', updated_at = ?
        WHERE id = ? AND last_slot = ? AND (last_sent_slot IS NULL OR last_sent_slot != ?)
    """
    params: list[object] = [moment, slot, moment, int(announcement_id), slot, slot]
    if revision is not None:
        sql += " AND revision = ?"
        params.append(int(revision))
    updated = await db.write(sql, tuple(params))
    return bool(updated)


async def mark_error(
    db: Database,
    announcement_id: int,
    reason: str,
    *,
    next_at: str,
    slot: str | None = None,
    revision: int | None = None,
) -> bool:
    """送信できなかった理由を残す（Conditional UPDATE）。

    `next_at`（確保したときに進めた次回）と `slot` を条件にするため、送信を待っている
    間に管理者が時刻・タイムゾーンを変えていたら、新しい `next_run_at` を古い値へ書き戻さない。
    `revision` を渡すと、`next_run_at` や `last_slot` を変えない本文・見出し・名前だけの
    編集の後でも、古い送信の失敗が新しい設定の `last_error` を上書きしない。
    戻り値は記録できたか（設定が変わっていた場合は `False`）。
    """
    text = _CONTROL_RE.sub("", str(reason or "")).replace("\n", " ")[:300]
    sql = "UPDATE announcements SET last_error = ?, updated_at = ? WHERE id = ? AND next_run_at = ?"
    params: list[object] = [text, _now(), int(announcement_id), next_at]
    if slot is not None:
        sql += " AND last_slot = ?"
        params.append(slot)
    if revision is not None:
        sql += " AND revision = ?"
        params.append(int(revision))
    updated = await db.write(sql, tuple(params))
    return bool(updated)
