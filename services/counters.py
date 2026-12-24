"""サーバー統計カウンター（`counter`）の設定・カウンター管理・値の整形。

チャンネル名（ボイスチャンネル推奨）に、サーバーのメンバー数・オンライン数・Bot 数などを
埋め込んで自動更新する機能。Discord のレート制限（1 チャンネル名の編集は概ね 10 分に 2 回まで）を
守るため、次の前提をこの層と Cog の両方で守る。

- **ギルド単位の明示 opt-in（既定 OFF）**: 設定行が無い・OFF のギルドでは何もしない。
- **1 ギルドあたり最大 5 個**（`MAX_COUNTERS_PER_GUILD`）のカウンター。
- **更新間隔は最短 10 分**（`MIN_INTERVAL_SECONDS = 600`・既定 15 分）。
  値が変わったときだけ `channel.edit(name=...)` を呼び、同じチャンネルへの編集は
  前回の編集から 10 分経つまで行わない（`edit_cooldown_remaining()`）。
- **テンプレートに `{count}` を埋め込む**。Discord のチャンネル名は 100 文字まで。
- 連続失敗・権限エラーが続いたら自動停止する（Cog が失敗回数を数え、
  `MAX_CONSECUTIVE_FAILURES` 回で `enabled=0`・`auto_disabled=1` にする）。

この層は `discord` を import しない（Cog と Web ダッシュボードで共有する）。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from services.database import Database
from services.revision import RevisionConflict, normalize_revision
from services.timeutil import parse_datetime

logger = logging.getLogger(__name__)

# チャンネル名のテンプレートに埋め込むプレースホルダー。
PLACEHOLDER = "{count}"
# 1 ギルドあたり登録できるカウンターの数。
MAX_COUNTERS_PER_GUILD = 5
# Discord のレート制限（チャンネル名の編集は概ね 10 分に 2 回まで）を超えない下限。
MIN_INTERVAL_SECONDS = 600
DEFAULT_INTERVAL_SECONDS = 900
MAX_INTERVAL_SECONDS = 24 * 60 * 60
MIN_INTERVAL_MINUTES = MIN_INTERVAL_SECONDS // 60
MAX_INTERVAL_MINUTES = MAX_INTERVAL_SECONDS // 60
# Discord のチャンネル名・テンプレートの長さの上限。
MAX_TEMPLATE_LENGTH = 100
MAX_NAME_LENGTH = 100
# この回数だけ続けて失敗したら、そのカウンターを自動停止する（次回のループで再試行しない）。
MAX_CONSECUTIVE_FAILURES = 3
# エラー文言の保存・表示の上限（DB と Embed を膨らませない）。
MAX_ERROR_LENGTH = 300

# カウンターに使えるチャンネルの種類（Discord の ChannelType を文字列にしたもの）。
SUPPORTED_CHANNEL_TYPES: frozenset[str] = frozenset({"voice", "stage_voice", "text", "news", "forum"})
CHANNEL_TYPE_LABELS: dict[str, str] = {
    "voice": "ボイス",
    "stage_voice": "ステージ",
    "text": "テキスト",
    "news": "お知らせ",
    "forum": "フォーラム",
}

# 数える種類と画面・一覧での表示名。
KINDS: dict[str, str] = {
    "members": "メンバー数",
    "humans": "人間のメンバー数",
    "bots": "Bot 数",
    "online": "オンライン数",
    "boosts": "ブースト数",
    "channels": "チャンネル数",
    "roles": "ロール数",
}
# 種類を指定してテンプレートを省略したときの既定のテンプレート。
DEFAULT_TEMPLATES: dict[str, str] = {
    "members": "👥 メンバー: {count}",
    "humans": "👤 メンバー: {count}",
    "bots": "🤖 Bot: {count}",
    "online": "🟢 オンライン: {count}",
    "boosts": "🚀 ブースト: {count}",
    "channels": "🗂️ チャンネル: {count}",
    "roles": "🎭 ロール: {count}",
}
# 取得できなかった種類の案内。
KIND_UNAVAILABLE_MESSAGES: dict[str, str] = {
    "online": "オンライン数を取得できませんでした（Bot がサーバーに参加しているか確認してください）。",
}
DEFAULT_UNAVAILABLE_MESSAGE = "カウンターの値を取得できませんでした。"


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _safe_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 1 <= number <= 2**63 - 1:
        return None
    return number


@dataclass(slots=True)
class CounterConfig:
    """ギルド単位の統計カウンター設定（既定は OFF・更新間隔 15 分）。"""

    guild_id: int
    enabled: bool = False
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    revision: int = 0
    updated_at: str | None = None
    updated_by: int | None = None


@dataclass(slots=True)
class Counter:
    """登録済みの 1 カウンター（設定・直近の結果・失敗回数）。"""

    id: int
    guild_id: int
    channel_id: int
    kind: str
    template: str
    enabled: bool = True
    last_value: int | None = None
    last_name: str | None = None
    last_checked_at: str | None = None
    last_edit_at: str | None = None
    last_error: str | None = None
    failure_count: int = 0
    auto_disabled: bool = False
    created_by: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


# --------------------------------------------------------------------------- #
# 値の検証・純粋関数
# --------------------------------------------------------------------------- #
def validate_channel_id(value: Any) -> int:
    """チャンネル ID を検証する。"""
    channel_id = _safe_id(value)
    if channel_id is None:
        raise ValueError("チャンネル ID が不正です。")
    return channel_id


def validate_kind(value: Any) -> str:
    """数える種類（`KINDS` のキー）を検証する。"""
    text = str(value or "").strip().lower()
    if text not in KINDS:
        allowed = " / ".join(KINDS)
        raise ValueError(f"カウンターの種類が正しくありません（{allowed} のいずれか）。")
    return text


def kind_label(kind: str) -> str:
    return KINDS.get(str(kind), str(kind))


def validate_template(value: Any) -> str:
    """チャンネル名のテンプレートを検証する（100 文字以内・`{count}` を 1 つ以上含む）。"""
    if value is None:
        raise ValueError("テンプレートを入力してください（例: `👥 メンバー: {count}`）。")
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ValueError("テンプレートを入力してください（例: `👥 メンバー: {count}`）。")
    if "\n" in text or any(ord(character) < 32 or ord(character) == 127 for character in text):
        raise ValueError("テンプレートに改行や制御文字は使えません。")
    if len(text) > MAX_TEMPLATE_LENGTH:
        raise ValueError(f"テンプレートは {MAX_TEMPLATE_LENGTH} 文字以内で入力してください。")
    if PLACEHOLDER not in text:
        raise ValueError("テンプレートには `{count}` を含めてください（例: `👥 メンバー: {count}`）。")
    remainder = text.replace(PLACEHOLDER, "")
    if "{" in remainder or "}" in remainder:
        raise ValueError("使える埋め込みは `{count}` だけです。")
    # 連続した空白・タブは 1 つの半角スペースにまとめる。
    return " ".join(text.split())


def sanitize_channel_name(value: Any) -> str:
    """Discord のチャンネル名として安全な形に整える（改行・制御文字を除き 100 文字以内）。"""
    text = str(value if value is not None else "")
    cleaned = "".join(
        " " if (character in "\r\n\t" or ord(character) < 32 or ord(character) == 127) else character
        for character in text
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > MAX_NAME_LENGTH:
        cleaned = cleaned[:MAX_NAME_LENGTH].rstrip()
    if not cleaned:
        raise ValueError("チャンネル名が空になります。テンプレートに文字を追加してください。")
    return cleaned


def _clean_literal(text: str) -> str:
    """テンプレートの `{count}` 以外の部分から制御文字を除き、連続する空白を 1 つにまとめる。

    `{count}` の直前・直後の空白は送信の見た目を保つため残す。
    """
    converted = "".join(
        " " if (character in "\r\n\t" or ord(character) < 32 or ord(character) == 127) else character
        for character in text
    )
    core = " ".join(converted.split())
    if not core:
        return " " if converted else ""
    if converted[:1].isspace():
        core = " " + core
    if converted[-1:].isspace():
        core = core + " "
    return core


def render_name(template: str, value: Any) -> str:
    """テンプレートの `{count}` を値（桁区切りあり）に置き換え、チャンネル名として整える。

    100 文字を超えるときは、**置き換えた数値を途中で切らず**、`{count}` 以外の文字を
    後ろから詰めて 100 文字以内に収める（桁が欠けた値をチャンネル名にしない）。
    """
    if isinstance(value, bool) or value is None:
        raise ValueError("カウンターの値が正しくありません。")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("カウンターの値が正しくありません。") from exc
    if number < 0:
        raise ValueError("カウンターの値が正しくありません。")
    formatted = f"{number:,}"
    if len(formatted) > MAX_NAME_LENGTH:
        raise ValueError("カウンターの値が大きすぎます。")
    raw_parts = str(template).split(PLACEHOLDER)
    if len(raw_parts) < 2:
        raise ValueError("テンプレートには `{count}` を含めてください（例: `👥 メンバー: {count}`）。")
    literals = [_clean_literal(part) for part in raw_parts]
    occurrences = len(literals) - 1
    count_total = occurrences * len(formatted)
    if count_total > MAX_NAME_LENGTH:
        raise ValueError("チャンネル名が 100 文字を超えるため、この値では更新できません。")
    budget = MAX_NAME_LENGTH - count_total
    pieces: list[str] = []
    for index, literal in enumerate(literals):
        if literal:
            take = min(len(literal), budget)
            piece = literal[:take]
            if take < len(literal):
                piece = piece.rstrip()
            pieces.append(piece)
            budget -= take
        if index < occurrences:
            pieces.append(formatted)
    cleaned = " ".join("".join(pieces).split())
    if not cleaned:
        raise ValueError("チャンネル名が空になります。テンプレートに文字を追加してください。")
    if len(cleaned) > MAX_NAME_LENGTH:  # pragma: no cover - 上で予算を確保済み
        cleaned = cleaned[:MAX_NAME_LENGTH].rstrip()
    return cleaned


def preview_name(template: str, value: Any) -> str:
    """現在値プレビュー用（`render_name` と同じ整形）。"""
    return render_name(template, value)


def format_count(value: int | None) -> str:
    return "—" if value is None else f"{int(value):,}"


def validate_interval_seconds(value: Any) -> int:
    """更新間隔（秒）を検証する（10 分〜24 時間）。"""
    error_message = f"更新間隔は {MIN_INTERVAL_MINUTES}〜{MAX_INTERVAL_MINUTES} 分で指定してください。"
    if isinstance(value, bool) or value is None:
        raise ValueError(error_message)
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(error_message)
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(error_message) from exc
    if not MIN_INTERVAL_SECONDS <= number <= MAX_INTERVAL_SECONDS:
        raise ValueError(error_message)
    return number


def validate_interval_minutes(value: Any) -> int:
    """画面・コマンドの「分」指定（10〜1440）を検証し、秒を返す。"""
    error_message = f"更新間隔は {MIN_INTERVAL_MINUTES}〜{MAX_INTERVAL_MINUTES} 分で指定してください。"
    if isinstance(value, bool) or value is None:
        raise ValueError(error_message)
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(error_message)
    try:
        minutes = int(str(value).strip())
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(error_message) from exc
    if not MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES:
        raise ValueError(error_message)
    return minutes * 60


def interval_minutes(seconds: int) -> int:
    """保存している秒数を画面表示用の分にする。"""
    return max(1, int(seconds) // 60)


def format_interval(seconds: int) -> str:
    """更新間隔を「15 分」「1 時間 30 分」のように表示する。"""
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    if hours and minutes:
        return f"{hours} 時間 {minutes} 分"
    if hours:
        return f"{hours} 時間"
    return f"{minutes} 分"


def channel_type_problem(channel_type: str) -> str | None:
    """カウンターに使えるチャンネルの種類かを判定する（使えなければ理由を返す）。"""
    if str(channel_type) in SUPPORTED_CHANNEL_TYPES:
        return None
    return "カウンターに使えるのはボイス・ステージ・テキスト・お知らせ・フォーラムのチャンネルです。"


def edit_cooldown_remaining(counter: Counter, *, now: datetime | None = None) -> int:
    """同じチャンネルを次に編集してよいまでの残り秒数（0 なら編集してよい）。"""
    base = now or _now()
    if base.tzinfo is None:
        base = base.replace(tzinfo=UTC)
    last_edit = parse_datetime(counter.last_edit_at)
    if last_edit is None:
        return 0
    elapsed = (base - last_edit).total_seconds()
    remaining = MIN_INTERVAL_SECONDS - elapsed
    if remaining <= 0:
        return 0
    return int(math.ceil(remaining))


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def stats_from_snapshot(snapshot: Mapping[str, Any] | None) -> dict[str, int | None]:
    """Web の現在値プレビュー用に、Bot のスナップショットから各カウンターの現在値を取り出す。

    `counter_stats`（`cogs.ui.counter_stats_snapshot` が作る辞書）があればそれを使う。
    古い・簡易なスナップショットでは、確実に分かるもの（メンバー数・チャンネル数・ロール数）だけを埋める。
    分からない値は `None`（画面は最後に記録した値にフォールバックする）。
    """
    result: dict[str, int | None] = {kind: None for kind in KINDS}
    if not isinstance(snapshot, Mapping):
        return result
    stats = snapshot.get("counter_stats")
    if isinstance(stats, Mapping):
        for kind in KINDS:
            number = _int_or_none(stats.get(kind))
            if number is not None:
                result[kind] = max(0, number)
        return result
    members = _int_or_none(snapshot.get("member_count"))
    if members is not None:
        result["members"] = max(0, members)
    channels = snapshot.get("channels")
    if isinstance(channels, list):
        result["channels"] = len(channels)
    roles = snapshot.get("roles")
    if isinstance(roles, list):
        result["roles"] = len(roles)
    return result


def _clip(text: str, limit: int = MAX_ERROR_LENGTH) -> str:
    value = "" if text is None else str(text)
    return value if len(value) <= limit else value[: limit - 1] + "…"


# --------------------------------------------------------------------------- #
# 行の変換
# --------------------------------------------------------------------------- #
def _row_to_config(row: Any) -> CounterConfig:
    return CounterConfig(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        interval_seconds=int(row["interval_seconds"]),
        revision=int(row["revision"]),
        updated_at=row["updated_at"],
        updated_by=_safe_id(row["updated_by"]),
    )


def _row_to_counter(row: Any) -> Counter:
    return Counter(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        kind=str(row["kind"]),
        template=str(row["template"]),
        enabled=bool(row["enabled"]),
        last_value=_int_or_none(row["last_value"]),
        last_name=row["last_name"],
        last_checked_at=row["last_checked_at"],
        last_edit_at=row["last_edit_at"],
        last_error=row["last_error"],
        failure_count=int(row["failure_count"] or 0),
        auto_disabled=bool(row["auto_disabled"]),
        created_by=_safe_id(row["created_by"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _check_revision(current_revision: int, expected_revision: Any) -> None:
    """画面を開いた時点の世代と、書き込みトランザクション内の最新世代を照合する。"""
    if expected_revision is None:
        return
    normalized = normalize_revision(expected_revision)
    if normalized == "absent":
        if current_revision == 0:
            return
    elif normalized is not None:
        try:
            if int(str(normalized)) == current_revision:
                return
        except (TypeError, ValueError):
            pass
    raise RevisionConflict("別の画面で設定が変更されました。画面を読み込み直してから、もう一度お試しください。")


async def _read_config_row(conn: Any, guild_id: int) -> Any:
    cursor = await conn.execute("SELECT * FROM counter_config WHERE guild_id = ?", (int(guild_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _read_counter_row(conn: Any, counter_id: int) -> Any:
    cursor = await conn.execute("SELECT * FROM stat_counters WHERE id = ?", (int(counter_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _read_counter_row_by_channel(conn: Any, guild_id: int, channel_id: int) -> Any:
    cursor = await conn.execute(
        "SELECT * FROM stat_counters WHERE guild_id = ? AND channel_id = ?",
        (int(guild_id), int(channel_id)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _bump_config(conn: Any, guild_id: int, *, actor_id: int | None, now: str) -> int:
    """設定の世代（`revision`）を 1 つ進める（行が無ければ OFF で作る）。戻り値は新しい世代。"""
    await conn.execute(
        """
        INSERT INTO counter_config (guild_id, enabled, interval_seconds, revision, updated_at, updated_by)
        VALUES (?, 0, ?, 0, ?, ?)
        ON CONFLICT(guild_id) DO NOTHING
        """,
        (int(guild_id), DEFAULT_INTERVAL_SECONDS, now, actor_id),
    )
    await conn.execute(
        """
        UPDATE counter_config
        SET revision = revision + 1, updated_at = ?, updated_by = ?
        WHERE guild_id = ?
        """,
        (now, actor_id, int(guild_id)),
    )
    row = await _read_config_row(conn, guild_id)
    return int(row["revision"]) if row is not None else 1


# --------------------------------------------------------------------------- #
# 設定（ギルド単位の ON/OFF・更新間隔）
# --------------------------------------------------------------------------- #
async def get_config(db: Database, guild_id: int) -> CounterConfig:
    """設定を返す。未保存なら OFF（更新間隔 15 分・revision 0）の既定値を返し、DB には書き込まない。"""
    async with db.read() as conn:
        row = await _read_config_row(conn, guild_id)
    if row is None:
        return CounterConfig(guild_id=int(guild_id))
    return _row_to_config(row)


async def enabled_configs(db: Database) -> list[CounterConfig]:
    """ON になっているギルドの設定を返す（ループ用）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM counter_config WHERE enabled = 1 ORDER BY guild_id")
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_config(row) for row in rows]


async def save_config(
    db: Database,
    guild_id: int,
    *,
    enabled: bool | None = None,
    interval_seconds: Any = None,
    updated_by: int | None = None,
    expected_revision: Any = None,
) -> tuple[CounterConfig, dict[str, dict[str, Any]]]:
    """設定を部分更新する（upsert）。戻り値は（新しい設定, 変わった項目）。

    変わった項目は `{キー: {"old": 旧値, "new": 新値}}`。変化が無ければ書き込まない。
    """
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("統計カウンターの ON/OFF は True / False で指定してください。")
    new_interval = validate_interval_seconds(interval_seconds) if interval_seconds is not None else None
    actor = _safe_id(updated_by)
    now = _iso(_now())
    async with db.transaction() as conn:
        row = await _read_config_row(conn, guild_id)
        current = _row_to_config(row) if row is not None else CounterConfig(guild_id=int(guild_id))
        _check_revision(current.revision, expected_revision)
        target_enabled = current.enabled if enabled is None else enabled
        target_interval = current.interval_seconds if new_interval is None else new_interval
        changes: dict[str, dict[str, Any]] = {}
        if target_enabled != current.enabled:
            changes["enabled"] = {"old": current.enabled, "new": target_enabled}
        if target_interval != current.interval_seconds:
            changes["interval_seconds"] = {"old": current.interval_seconds, "new": target_interval}
        if not changes:
            return current, {}
        new_revision = current.revision + 1
        await conn.execute(
            """
            INSERT INTO counter_config (
                guild_id, enabled, interval_seconds, revision, updated_at, updated_by
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                interval_seconds = excluded.interval_seconds,
                revision = excluded.revision,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (int(guild_id), int(target_enabled), target_interval, new_revision, now, actor),
        )
    saved = CounterConfig(
        guild_id=int(guild_id),
        enabled=target_enabled,
        interval_seconds=target_interval,
        revision=new_revision,
        updated_at=now,
        updated_by=actor,
    )
    return saved, changes


# --------------------------------------------------------------------------- #
# カウンターの CRUD
# --------------------------------------------------------------------------- #
async def list_counters(db: Database, guild_id: int) -> list[Counter]:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM stat_counters WHERE guild_id = ? ORDER BY id ASC", (int(guild_id),))
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_counter(row) for row in rows]


async def get_counter(db: Database, guild_id: int, channel_id: int) -> Counter | None:
    async with db.read() as conn:
        row = await _read_counter_row_by_channel(conn, guild_id, channel_id)
    return _row_to_counter(row) if row is not None else None


async def count_counters(db: Database, guild_id: int) -> int:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT COUNT(*) AS n FROM stat_counters WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["n"]) if row is not None else 0


async def add_counter(
    db: Database,
    guild_id: int,
    channel_id: Any,
    kind: Any,
    template: Any = None,
    *,
    actor_id: int | None = None,
    expected_revision: Any = None,
) -> Counter:
    """カウンターを追加する（1 ギルド最大 5 個・同じチャンネルは 2 回登録できない）。"""
    safe_channel = validate_channel_id(channel_id)
    safe_kind = validate_kind(kind)
    raw_template = template if template is not None and str(template).strip() else DEFAULT_TEMPLATES[safe_kind]
    safe_template = validate_template(raw_template)
    actor = _safe_id(actor_id)
    now = _iso(_now())
    async with db.transaction() as conn:
        row = await _read_config_row(conn, guild_id)
        current_revision = int(row["revision"]) if row is not None else 0
        _check_revision(current_revision, expected_revision)
        cursor = await conn.execute("SELECT COUNT(*) AS n FROM stat_counters WHERE guild_id = ?", (int(guild_id),))
        count_row = await cursor.fetchone()
        await cursor.close()
        if count_row is not None and int(count_row["n"]) >= MAX_COUNTERS_PER_GUILD:
            raise ValueError(f"カウンターは 1 ギルドあたり最大 {MAX_COUNTERS_PER_GUILD} 個までです。")
        existing = await _read_counter_row_by_channel(conn, guild_id, safe_channel)
        if existing is not None:
            raise ValueError("そのチャンネルはすでにカウンターに登録されています。")
        cursor = await conn.execute(
            """
            INSERT INTO stat_counters (
                guild_id, channel_id, kind, template, enabled, created_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (int(guild_id), safe_channel, safe_kind, safe_template, actor, now, now),
        )
        counter_id = cursor.lastrowid
        await cursor.close()
        if counter_id is None:  # pragma: no cover - AUTOINCREMENT の INSERT 直後
            raise ValueError("カウンターを登録できませんでした。")
        await _bump_config(conn, guild_id, actor_id=actor, now=now)
        created = await _read_counter_row(conn, int(counter_id))
    if created is None:  # pragma: no cover - INSERT 直後なので通常は起きない
        raise ValueError("カウンターを登録できませんでした。")
    return _row_to_counter(created)


async def update_counter(
    db: Database,
    guild_id: int,
    channel_id: Any,
    *,
    kind: Any = None,
    template: Any = None,
    actor_id: int | None = None,
    expected_revision: Any = None,
) -> tuple[Counter, dict[str, dict[str, Any]]]:
    """カウンターの種類・テンプレートを変更する。戻り値は（新しいカウンター, 変わった項目）。"""
    safe_channel = validate_channel_id(channel_id)
    new_kind = validate_kind(kind) if kind is not None else None
    new_template = validate_template(template) if template is not None else None
    actor = _safe_id(actor_id)
    now = _iso(_now())
    async with db.transaction() as conn:
        row = await _read_config_row(conn, guild_id)
        current_revision = int(row["revision"]) if row is not None else 0
        _check_revision(current_revision, expected_revision)
        counter_row = await _read_counter_row_by_channel(conn, guild_id, safe_channel)
        if counter_row is None:
            raise ValueError("そのチャンネルのカウンターは登録されていません。")
        current = _row_to_counter(counter_row)
        target_kind = current.kind if new_kind is None else new_kind
        target_template = current.template if new_template is None else new_template
        changes: dict[str, dict[str, Any]] = {}
        if target_kind != current.kind:
            changes["kind"] = {"old": current.kind, "new": target_kind}
        if target_template != current.template:
            changes["template"] = {"old": current.template, "new": target_template}
        if not changes:
            return current, {}
        await conn.execute(
            "UPDATE stat_counters SET kind = ?, template = ?, updated_at = ? WHERE id = ?",
            (target_kind, target_template, now, current.id),
        )
        await _bump_config(conn, guild_id, actor_id=actor, now=now)
        updated = await _read_counter_row(conn, current.id)
    if updated is None:  # pragma: no cover - 直前まで存在した行
        raise ValueError("そのチャンネルのカウンターは登録されていません。")
    return _row_to_counter(updated), changes


async def set_counter_enabled(
    db: Database,
    guild_id: int,
    channel_id: Any,
    enabled: bool,
    *,
    actor_id: int | None = None,
    expected_revision: Any = None,
) -> tuple[Counter, dict[str, dict[str, Any]]]:
    """カウンター 1 個の ON/OFF を切り替える。ON に戻すときは失敗回数・自動停止をリセットする。"""
    if not isinstance(enabled, bool):
        raise ValueError("カウンターの ON/OFF は True / False で指定してください。")
    safe_channel = validate_channel_id(channel_id)
    actor = _safe_id(actor_id)
    now = _iso(_now())
    async with db.transaction() as conn:
        row = await _read_config_row(conn, guild_id)
        current_revision = int(row["revision"]) if row is not None else 0
        _check_revision(current_revision, expected_revision)
        counter_row = await _read_counter_row_by_channel(conn, guild_id, safe_channel)
        if counter_row is None:
            raise ValueError("そのチャンネルのカウンターは登録されていません。")
        current = _row_to_counter(counter_row)
        if not enabled:
            # OFF への変更では失敗回数・自動停止の理由を消さない（診断の手がかりを残す）。
            # すでに OFF（自動停止を含む）なら何もしない。
            if not current.enabled:
                return current, {}
            changes: dict[str, dict[str, Any]] = {"enabled": {"old": True, "new": False}}
            await conn.execute(
                "UPDATE stat_counters SET enabled = 0, updated_at = ? WHERE id = ?",
                (now, current.id),
            )
        else:
            # ON に戻すときは失敗回数・自動停止・直近のエラーをリセットする。
            if (
                current.enabled
                and not current.auto_disabled
                and current.failure_count == 0
                and current.last_error is None
            ):
                return current, {}
            changes = {"enabled": {"old": current.enabled, "new": True}}
            await conn.execute(
                """
                UPDATE stat_counters
                SET enabled = 1, failure_count = 0, auto_disabled = 0, last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now, current.id),
            )
        await _bump_config(conn, guild_id, actor_id=actor, now=now)
        updated = await _read_counter_row(conn, current.id)
    if updated is None:  # pragma: no cover - 直前まで存在した行
        raise ValueError("そのチャンネルのカウンターは登録されていません。")
    return _row_to_counter(updated), changes


async def remove_counter(
    db: Database,
    guild_id: int,
    channel_id: Any,
    *,
    actor_id: int | None = None,
    expected_revision: Any = None,
) -> bool:
    """カウンターを削除する（登録されていなければ `False`）。"""
    safe_channel = validate_channel_id(channel_id)
    actor = _safe_id(actor_id)
    now = _iso(_now())
    async with db.transaction() as conn:
        row = await _read_config_row(conn, guild_id)
        current_revision = int(row["revision"]) if row is not None else 0
        _check_revision(current_revision, expected_revision)
        cursor = await conn.execute(
            "DELETE FROM stat_counters WHERE guild_id = ? AND channel_id = ?",
            (int(guild_id), safe_channel),
        )
        removed = cursor.rowcount == 1
        await cursor.close()
        if removed:
            await _bump_config(conn, guild_id, actor_id=actor, now=now)
    return removed


# --------------------------------------------------------------------------- #
# 更新結果の記録（Cog のループから呼ぶ）
# --------------------------------------------------------------------------- #
async def mark_checked(db: Database, counter_id: int, *, value: int, name: str, at: str) -> None:
    """値が変わらず編集しなかったことを記録する（失敗回数はリセット）。"""
    await db.write(
        """
        UPDATE stat_counters
        SET last_value = ?, last_name = ?, last_checked_at = ?, last_error = NULL, failure_count = 0
        WHERE id = ?
        """,
        (int(value), name, at, int(counter_id)),
    )


async def mark_observed(db: Database, counter_id: int, *, at: str) -> None:
    """レート制限などで編集を見送ったときの確認時刻だけを記録する。

    チャンネル名は変えていないので、`last_value` / `last_name`（実際に反映された名前の基準）は
    進めない。次の回に値が変わったままなら、改めて編集を試みる。
    """
    await db.write(
        "UPDATE stat_counters SET last_checked_at = ? WHERE id = ?",
        (at, int(counter_id)),
    )


async def mark_edited(db: Database, counter_id: int, *, value: int, name: str, at: str) -> None:
    """チャンネル名を編集できたことを記録する（次回の編集制限の基準時刻にもなる）。"""
    await db.write(
        """
        UPDATE stat_counters
        SET last_value = ?, last_name = ?, last_checked_at = ?, last_edit_at = ?,
            last_error = NULL, failure_count = 0
        WHERE id = ?
        """,
        (int(value), name, at, at, int(counter_id)),
    )


async def mark_failure(
    db: Database,
    counter_id: int,
    *,
    error: str,
    at: str,
    edit_attempted: bool = False,
    max_failures: int = MAX_CONSECUTIVE_FAILURES,
) -> tuple[Counter | None, bool]:
    """失敗を記録し、連続失敗が `max_failures` 回に達したらそのカウンターを自動停止する。

    戻り値は `(更新後のカウンター, この呼び出しで自動停止したか)`。
    `edit_attempted=True` のときは `last_edit_at` も更新する（失敗した編集の直後に連続で呼ばない）。
    """
    clipped = _clip(error)
    async with db.transaction() as conn:
        row = await _read_counter_row(conn, counter_id)
        if row is None:
            return None, False
        current = _row_to_counter(row)
        failures = current.failure_count + 1
        newly_disabled = failures >= max_failures and not current.auto_disabled
        auto_disabled = current.auto_disabled or newly_disabled
        enabled = False if auto_disabled else current.enabled
        if edit_attempted:
            await conn.execute(
                """
                UPDATE stat_counters
                SET last_checked_at = ?, last_edit_at = ?, last_error = ?, failure_count = ?,
                    enabled = ?, auto_disabled = ?
                WHERE id = ?
                """,
                (at, at, clipped, failures, int(enabled), int(auto_disabled), int(counter_id)),
            )
        else:
            await conn.execute(
                """
                UPDATE stat_counters
                SET last_checked_at = ?, last_error = ?, failure_count = ?, enabled = ?, auto_disabled = ?
                WHERE id = ?
                """,
                (at, clipped, failures, int(enabled), int(auto_disabled), int(counter_id)),
            )
        updated = await _read_counter_row(conn, counter_id)
    return (_row_to_counter(updated) if updated is not None else None), newly_disabled
