"""自動ボイスチャンネル（Temp Voice）の設定と、作成した部屋の記録を扱う。

「➕ 部屋を作る」のようなハブ VC に入室した人へ個人専用の VC を作る機能のうち、
ここでは「どのハブ VC・カテゴリ・コントロールパネルの投稿先を使うか」「部屋名の
テンプレート」「人数制限」「同時に持てる部屋の上限」「空室の自動削除」といった設定と、
いま生きている部屋（チャンネル ID・部屋主・パネルの位置・ロック／非表示）を SQLite に
保存する。Discord のチャンネル作成・移動・権限の上書き・パネルの送信は `cogs/tempvoice.py`
が行う（この層は `discord` を import しない）。

同時入室・二重生成・空室の削除を安全にするための土台として、次をここで担保する。

- `temp_voice_channels` は `(guild_id, owner_id)` に一意索引を持ち、1 人 1 部屋を DB でも守る
  （Cog 側のロックをすり抜けても、2 つ目の部屋は登録できない）。
- 部屋を消すときは、**Discord での削除が成功した（または NotFound だった）ことを確かめてから**
  `remove_room()` で行を消す（消せなかったときに記録だけ失うと、起動時の掃除でも見つけられない
  孤児になるため）。
- 部屋主の譲渡は `claim_owner()` の条件付き UPDATE で行う（同時に押しても 1 人だけが勝つ）。
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from services import dashboard, tuning
from services.database import Database

# 部屋名のテンプレートで使える差し込み（`{user}` は表示名、`{username}` はユーザー名）。
PLACEHOLDER_USER = "{user}"
PLACEHOLDER_USERNAME = "{username}"
_PLACEHOLDER_RE = re.compile(r"\{user(?:name)?\}")
DEFAULT_NAME_TEMPLATE = "{user} の部屋"
MAX_NAME_TEMPLATE = 100
# Discord のチャンネル名の上限と、VC の人数制限の上限（0 は無制限）。
ROOM_NAME_LIMIT = 100
DEFAULT_USER_LIMIT = 0
MAX_USER_LIMIT = 99
# 1 人が同時に持てる部屋（基本 1 部屋）。
ROOMS_PER_USER = 1
DEFAULT_MAX_ROOMS = 20
MIN_MAX_ROOMS = 1
MAX_MAX_ROOMS = 100
# Discord のカテゴリに置けるチャンネル数の上限と、ギルド全体のチャンネル数の上限。
CATEGORY_CHANNEL_LIMIT = 50
GUILD_CHANNEL_LIMIT = 500
# 制御文字（改行・タブ・ESC など）はチャンネル名に入れない。
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_MENTION_WORD = re.compile(r"@(?=(everyone|here)\b)", re.IGNORECASE)


@dataclass(slots=True)
class TempVoiceSettings:
    """ギルドごとの自動ボイスチャンネルの設定（1 サーバー 1 行）。"""

    guild_id: int
    enabled: bool = False
    # 入室すると部屋が作られるハブ VC。
    hub_channel_id: int | None = None
    # 部屋を作るカテゴリ（未設定ならハブ VC と同じカテゴリ）。
    category_id: int | None = None
    # 部屋主用のコントロールパネルを投稿するテキストチャンネル。
    panel_channel_id: int | None = None
    name_template: str = DEFAULT_NAME_TEMPLATE
    default_user_limit: int = DEFAULT_USER_LIMIT
    max_rooms: int = DEFAULT_MAX_ROOMS
    delete_when_empty: bool = True
    cleanup_on_startup: bool = True
    created_at: str = ""
    updated_at: str = ""
    updated_by: int | None = None
    # 削除した日時（行は残す）。削除前に開いた画面からの保存を弾くために使う。
    deleted_at: str = ""

    @property
    def configured(self) -> bool:
        """部屋を作るのに必要な設定（ハブ VC）が揃っているか（削除済みは False）。"""
        return self.hub_channel_id is not None and not self.deleted_at

    @property
    def version(self) -> str:
        """設定の世代（同時編集の検出に使う）。未保存は空文字。

        削除したあとは削除した日時を返す（削除前に開いた画面の `""` は一致しなくなる）。
        """
        return self.deleted_at or self.updated_at or ""


@dataclass(slots=True)
class TempRoom:
    """いま生きている部屋 1 つ（VC と、そのコントロールパネルの位置）。"""

    channel_id: int
    guild_id: int
    owner_id: int
    hub_channel_id: int | None = None
    control_channel_id: int | None = None
    control_message_id: int | None = None
    name: str = ""
    user_limit: int = 0
    locked: bool = False
    hidden: bool = False
    # ロック・非表示にする前の `@everyone` / 部屋主の権限の値（解除したら元に戻す）。
    saved_overwrites: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    @property
    def has_panel(self) -> bool:
        return self.control_channel_id is not None and self.control_message_id is not None


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _safe_int(value: Any) -> int | None:
    """DB の値を安全に整数にする（壊れた値・bool は `None`）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_to_settings(row: Any) -> TempVoiceSettings:
    return TempVoiceSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        hub_channel_id=_safe_int(row["hub_channel_id"]),
        category_id=_safe_int(row["category_id"]),
        panel_channel_id=_safe_int(row["panel_channel_id"]),
        name_template=str(row["name_template"] or DEFAULT_NAME_TEMPLATE),
        default_user_limit=_safe_int(row["default_user_limit"]) or DEFAULT_USER_LIMIT,
        max_rooms=_safe_int(row["max_rooms"]) or DEFAULT_MAX_ROOMS,
        delete_when_empty=bool(row["delete_when_empty"]),
        cleanup_on_startup=bool(row["cleanup_on_startup"]),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        updated_by=_safe_int(row["updated_by"]),
        deleted_at=str(row["deleted_at"] or ""),
    )


def _json_object(value: Any) -> dict[str, Any]:
    """DB の JSON 列を辞書にする（壊れた値・配列は空）。"""
    if isinstance(value, dict):
        return value
    try:
        loaded = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _row_to_room(row: Any) -> TempRoom:
    return TempRoom(
        channel_id=int(row["channel_id"]),
        guild_id=int(row["guild_id"]),
        owner_id=int(row["owner_id"]),
        hub_channel_id=_safe_int(row["hub_channel_id"]),
        control_channel_id=_safe_int(row["control_channel_id"]),
        control_message_id=_safe_int(row["control_message_id"]),
        name=str(row["name"] or ""),
        user_limit=_safe_int(row["user_limit"]) or 0,
        locked=bool(row["locked"]),
        hidden=bool(row["hidden"]),
        saved_overwrites=_json_object(row["saved_overwrites"]),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


# --------------------------------------------------------------------------- #
# 入力の検証（純粋関数）
# --------------------------------------------------------------------------- #
def _decimal_int(value: Any, *, field_name: str, minimum: int, maximum: int) -> int:
    """整数（または十進数字の文字列）を範囲内に丸めずに検証する。

    `int()` は `10.5` を 10、`"1_0"` を 10 と読むため、受け取った値と違う数を
    保存しないよう、型と十進数字（`isdecimal()`）を先に確かめる。
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name}は {minimum}〜{maximum} の整数で指定してください。")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().lstrip("+-").isdecimal():
        try:
            number = int(value.strip())
        except ValueError:  # 全角数字など（十進数字だが int() で読めない）
            raise ValueError(f"{field_name}は半角の整数で指定してください。") from None
    else:
        raise ValueError(f"{field_name}は {minimum}〜{maximum} の整数で指定してください。")
    if not minimum <= number <= maximum:
        raise ValueError(f"{field_name}は {minimum}〜{maximum} の整数で指定してください。")
    return number


def validate_user_limit(value: Any) -> int:
    """人数制限を検証する（0 は無制限・上限 99）。"""
    return _decimal_int(value, field_name="人数制限", minimum=0, maximum=MAX_USER_LIMIT)


def validate_max_rooms(value: Any) -> int:
    """ギルド全体の同時部屋数（Temp Voice の上限）を検証する。"""
    return _decimal_int(value, field_name="同時に作れる部屋の上限", minimum=MIN_MAX_ROOMS, maximum=MAX_MAX_ROOMS)


def clean_name_template(value: str | None) -> str:
    """部屋名のテンプレートを検証する（空なら既定の `{user} の部屋`）。"""
    text = (value or "").strip()
    if not text:
        return DEFAULT_NAME_TEMPLATE
    if len(text) > MAX_NAME_TEMPLATE:
        raise ValueError(f"部屋名のテンプレートは {MAX_NAME_TEMPLATE} 文字以内にしてください。")
    if _CONTROL_CHARS.search(text):
        raise ValueError("部屋名のテンプレートに改行や制御文字は使えません。")
    return text


def clean_channel_id(value: Any, *, field_name: str) -> int | None:
    """チャンネル ID を検証する（未設定は `None`。`10.5` や `1_0` は別の数にしない）。"""
    if value is None or value == "" or (isinstance(value, int) and not isinstance(value, bool) and value == 0):
        return None
    try:
        return _decimal_int(value, field_name=f"{field_name}のチャンネル ID", minimum=1, maximum=tuning.MAX_SNOWFLAKE)
    except ValueError:
        raise ValueError(f"{field_name}のチャンネルを選んでください。") from None


def sanitize_room_name(name: str, *, limit: int = ROOM_NAME_LIMIT) -> str:
    """チャンネル名として安全な文字列にする（メンション・改行・制御文字を落とす）。

    部屋名は本人が入力できるため、`@everyone` / `@here` の通知やマークダウン、
    改行で UI を崩されないようにする（`AllowedMentions` と併用する）。
    """
    text = unicodedata.normalize("NFC", str(name or ""))
    text = _CONTROL_CHARS.sub(" ", text)
    text = _MENTION_WORD.sub("", text)
    text = text.replace("@", "").replace("`", "")
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit].rstrip()
    return text or "部屋"


def render_room_name(
    template: str,
    *,
    user_name: str,
    username: str | None = None,
    limit: int = ROOM_NAME_LIMIT,
) -> str:
    """テンプレートから部屋名を作る（`{user}` は表示名、`{username}` はユーザー名）。

    置換は 1 回の走査で行う（表示名に `{username}` が含まれていても、差し込んだ
    文字列をもう一度置換しない）。
    """
    base = template or DEFAULT_NAME_TEMPLATE
    values = {
        PLACEHOLDER_USER: str(user_name or ""),
        PLACEHOLDER_USERNAME: str(username or user_name or ""),
    }
    name = _PLACEHOLDER_RE.sub(lambda match: values[match.group(0)], base)
    return sanitize_room_name(name, limit=limit)


def creation_problem(
    *,
    owned_rooms: int,
    guild_rooms: int,
    max_rooms: int,
    category_channels: int | None,
    has_category: bool,
    guild_channels: int | None = None,
    per_user_limit: int = ROOMS_PER_USER,
) -> str | None:
    """部屋を作れるかを判定する（作れない理由・作れるなら `None`）。純粋関数。

    Discord のカテゴリには 50 個までしかチャンネルを置けないため、上限に達している
    ときは作成せずに案内する（エラーで落ちる前に、わかりやすい理由を返す）。
    """
    if owned_rooms >= per_user_limit:
        return (
            f"同時に持てる部屋は {per_user_limit} つまでです。"
            "いまの部屋から退出する（または部屋を片付ける）と、また作れます。"
        )
    if guild_rooms >= max_rooms:
        return (
            f"このサーバーで同時に作れる部屋の上限（{max_rooms} 室）に達しています。"
            "しばらく待つか、サーバーの管理者に上限の変更を依頼してください。"
        )
    if has_category and category_channels is not None and category_channels >= CATEGORY_CHANNEL_LIMIT:
        return (
            f"部屋を作るカテゴリのチャンネル数が上限（{CATEGORY_CHANNEL_LIMIT}）に達しています。"
            "別のカテゴリを指定するか、使っていないチャンネルを片付けてください。"
        )
    if guild_channels is not None and guild_channels >= GUILD_CHANNEL_LIMIT:
        return (
            f"このサーバーのチャンネル数が上限（{GUILD_CHANNEL_LIMIT}）に達しています。"
            "使っていないチャンネルを片付けてから、もう一度入室してください。"
        )
    return None


def owner_after_leave(
    owner_id: int,
    members: list[tuple[int, int | None]],
    *,
    owner_still_present: bool,
) -> int | None:
    """部屋主が退出したときに次の部屋主にする人を選ぶ（純粋関数）。

    `members` は `(ユーザー ID, 参加時刻の並び替えキー)`（Bot は呼び出し側で除外する）。
    残留メンバーがいれば、いちばん早く入った人（キーが小さい人・不明なら ID の小さい人）へ
    部屋主を譲る。`owner_still_present=True` のときは譲らない。
    """
    if owner_still_present:
        return None
    candidates = [(user_id, key) for user_id, key in members if user_id != owner_id]
    if not candidates:
        return None

    def _sort_key(item: tuple[int, int | None]) -> tuple[int, float, int]:
        user_id, key = item
        return (0, float(key), user_id) if key is not None else (1, 0.0, user_id)

    return sorted(candidates, key=_sort_key)[0][0]


def owner_candidates(
    owner_id: int,
    members: list[tuple[int, int | None]],
    *,
    owner_still_present: bool,
) -> list[int]:
    """部屋主が退出したときに、次の部屋主になれる人を順番に返す（純粋関数）。

    `members` は `(ユーザー ID, 部屋に入った時刻の並び替えキー)`（Bot は呼び出し側で除外する）。
    早く入った人を先にし、時刻が分からない人は後ろ（ID の小さい順）にする。
    呼び出し側は、すでに別の部屋の部屋主である人を飛ばして次の人へ進める。
    """
    if owner_still_present:
        return []
    candidates = [(user_id, key) for user_id, key in members if user_id != owner_id]

    def _sort_key(item: tuple[int, int | None]) -> tuple[int, float, int]:
        user_id, key = item
        return (0, float(key), user_id) if key is not None else (1, 0.0, user_id)

    return [user_id for user_id, _ in sorted(candidates, key=_sort_key)]


# --------------------------------------------------------------------------- #
# 設定の読み書き
# --------------------------------------------------------------------------- #
async def get_settings(db: Database, guild_id: int) -> TempVoiceSettings:
    """ギルドの設定を返す（未保存なら既定値。書き込みはしない）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM tempvoice_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return TempVoiceSettings(guild_id=int(guild_id))
    settings = _row_to_settings(row)
    if settings.deleted_at:
        # 削除済み: 画面には既定値を見せ、世代だけは削除した日時のまま返す。
        return TempVoiceSettings(
            guild_id=settings.guild_id,
            created_at=settings.created_at,
            updated_at=settings.updated_at,
            deleted_at=settings.deleted_at,
        )
    return settings


async def has_settings(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM tempvoice_settings WHERE guild_id = ? AND deleted_at IS NULL AND hub_channel_id IS NOT NULL",
            (int(guild_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def save_settings(
    db: Database,
    guild_id: int,
    *,
    hub_channel_id: Any,
    category_id: Any = None,
    panel_channel_id: Any = None,
    name_template: str | None = None,
    default_user_limit: Any = DEFAULT_USER_LIMIT,
    max_rooms: Any = DEFAULT_MAX_ROOMS,
    delete_when_empty: bool = True,
    cleanup_on_startup: bool = True,
    enabled: bool = False,
    updated_by: int | None = None,
    expect_updated_at: str | None = None,
    audit: dict[str, object] | None = None,
) -> TempVoiceSettings:
    """設定を保存する（`channel_id` 系は未設定なら `None`）。

    `expect_updated_at` を渡すと、画面を開いたときの世代と保存時の世代を比べ、違えば
    上書きせず `ValueError` にする（空文字は「まだ保存されていない」の意味）。
    """
    guild_id = int(guild_id)
    hub = clean_channel_id(hub_channel_id, field_name="ハブ VC")
    if hub is None:
        raise ValueError("ハブ VC（入室すると部屋が作られるボイスチャンネル）を選んでください。")
    category = clean_channel_id(category_id, field_name="作成先のカテゴリ")
    panel = clean_channel_id(panel_channel_id, field_name="コントロールパネルの投稿先")
    template = clean_name_template(name_template)
    user_limit = validate_user_limit(default_user_limit)
    room_limit = validate_max_rooms(max_rooms)
    now = _iso(_now())
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM tempvoice_settings WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        current = _row_to_settings(row) if row is not None else None
        current_version = current.version if current is not None else ""
        # 自動で作った部屋はハブにできない（片付けたときにハブごと消える）。
        cursor = await conn.execute(
            "SELECT 1 FROM temp_voice_channels WHERE guild_id = ? AND channel_id = ?", (guild_id, hub)
        )
        tracked = await cursor.fetchone()
        await cursor.close()
        if tracked is not None:
            raise ValueError("自動で作られた部屋はハブ VC に指定できません。別のボイスチャンネルを選んでください。")
        if expect_updated_at is not None and expect_updated_at != current_version:
            raise ValueError(
                "他の操作で自動ボイスチャンネルの設定が変更されました。画面を再読み込みしてから、もう一度保存してください。"
            )
        created_at = current.created_at if current is not None and current.created_at else now
        await conn.execute(
            """
            INSERT INTO tempvoice_settings (
                guild_id, enabled, hub_channel_id, category_id, panel_channel_id, name_template,
                default_user_limit, max_rooms, delete_when_empty, cleanup_on_startup,
                created_at, updated_at, updated_by, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                hub_channel_id = excluded.hub_channel_id,
                category_id = excluded.category_id,
                panel_channel_id = excluded.panel_channel_id,
                name_template = excluded.name_template,
                default_user_limit = excluded.default_user_limit,
                max_rooms = excluded.max_rooms,
                delete_when_empty = excluded.delete_when_empty,
                cleanup_on_startup = excluded.cleanup_on_startup,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by,
                deleted_at = NULL
            """,
            (
                guild_id,
                1 if enabled else 0,
                hub,
                category,
                panel,
                template,
                user_limit,
                room_limit,
                1 if delete_when_empty else 0,
                1 if cleanup_on_startup else 0,
                created_at,
                now,
                _safe_int(updated_by),
            ),
        )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "tempvoice.update"),
                detail=dict(audit.get("detail") or {}),  # type: ignore[arg-type]
                actor_id=audit.get("actor_id"),  # type: ignore[arg-type]
                dev=bool(audit.get("dev")),
            )
        settings = await _read_settings_with_conn(conn, guild_id)
    if settings is None:
        raise ValueError("自動ボイスチャンネルの設定を保存できませんでした。もう一度お試しください。")
    return settings


async def _read_settings_with_conn(conn: Any, guild_id: int) -> TempVoiceSettings | None:
    cursor = await conn.execute("SELECT * FROM tempvoice_settings WHERE guild_id = ?", (int(guild_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return _row_to_settings(row) if row is not None else None


async def set_enabled(
    db: Database,
    guild_id: int,
    enabled: bool,
    *,
    updated_by: int | None = None,
    audit: dict[str, object] | None = None,
    expected_version: str | None = None,
) -> TempVoiceSettings | None:
    """ON/OFF だけを切り替える（設定が無い・削除済み・世代が違うなら `None`）。

    `expected_version` を渡すと、その世代（`updated_at`）のままのときだけ切り替える
    （確かめたあとに別の人が保存した新しい設定の ON/OFF を変えない）。
    """
    guild_id = int(guild_id)
    statement = (
        "UPDATE tempvoice_settings SET enabled = ?, updated_at = ?, updated_by = ? "
        "WHERE guild_id = ? AND deleted_at IS NULL AND hub_channel_id IS NOT NULL"
    )
    values: list[Any] = [1 if enabled else 0, _iso(_now()), _safe_int(updated_by), guild_id]
    if expected_version is not None:
        statement += " AND updated_at = ?"
        values.append(expected_version)
    async with db.transaction() as conn:
        cursor = await conn.execute(statement, tuple(values))
        changed = bool(cursor.rowcount)
        if changed and audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "tempvoice.toggle"),
                detail=dict(audit.get("detail") or {}),  # type: ignore[arg-type]
                actor_id=audit.get("actor_id"),  # type: ignore[arg-type]
                dev=bool(audit.get("dev")),
            )
        settings = await _read_settings_with_conn(conn, guild_id) if changed else None
    return settings


async def delete_settings(
    db: Database,
    guild_id: int,
    *,
    audit: dict[str, object] | None = None,
    expected_version: str | None = None,
) -> bool:
    """設定を削除する（部屋の記録は呼び出し側が先に片付ける）。

    行は消さずに `deleted_at` を残す。削除前に開いた画面から古い設定を書き戻せないよう、
    世代（`version`）を削除した日時に進めるため。
    `expected_version` を渡すと、その世代（`updated_at`）のままのときだけ消す
    （世代を確かめてから削除するあいだに保存された新しい設定も消さない）。
    """
    guild_id = int(guild_id)
    now = _iso(_now())
    statement = (
        "UPDATE tempvoice_settings SET deleted_at = ?, enabled = 0, updated_at = ?"
        " WHERE guild_id = ? AND deleted_at IS NULL"
    )
    values: list[Any] = [now, now, guild_id]
    if expected_version is not None:
        statement += " AND updated_at = ?"
        values.append(expected_version)
    async with db.transaction() as conn:
        cursor = await conn.execute(statement, tuple(values))
        deleted = bool(cursor.rowcount)
        if deleted and audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "tempvoice.delete"),
                detail=dict(audit.get("detail") or {}),  # type: ignore[arg-type]
                actor_id=audit.get("actor_id"),  # type: ignore[arg-type]
                dev=bool(audit.get("dev")),
            )
    return deleted


# --------------------------------------------------------------------------- #
# 部屋の記録
# --------------------------------------------------------------------------- #
async def add_room(
    db: Database,
    guild_id: int,
    channel_id: int,
    owner_id: int,
    *,
    hub_channel_id: int | None = None,
    control_channel_id: int | None = None,
    control_message_id: int | None = None,
    name: str = "",
    user_limit: int = 0,
    saved_overwrites: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> TempRoom:
    """作った部屋を記録する（1 人 1 部屋。すでに持っていれば `ValueError`）。"""
    guild_id, channel_id, owner_id = int(guild_id), int(channel_id), int(owner_id)
    moment = _iso(now or _now())
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM temp_voice_channels WHERE guild_id = ? AND owner_id = ?",
            (guild_id, owner_id),
        )
        existing = await cursor.fetchone()
        await cursor.close()
        if existing is not None:
            raise ValueError("この人はすでに部屋を持っています。")
        cursor = await conn.execute("SELECT owner_id FROM temp_voice_channels WHERE channel_id = ?", (channel_id,))
        same_channel = await cursor.fetchone()
        await cursor.close()
        if same_channel is not None and int(same_channel["owner_id"]) != owner_id:
            raise ValueError("このチャンネルはすでに別の人の部屋として登録されています。")
        try:
            await conn.execute(
                """
                INSERT INTO temp_voice_channels (
                    channel_id, guild_id, owner_id, hub_channel_id, control_channel_id,
                    control_message_id, name, user_limit, locked, hidden, saved_overwrites,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id = excluded.guild_id,
                    owner_id = excluded.owner_id,
                    hub_channel_id = excluded.hub_channel_id,
                    control_channel_id = excluded.control_channel_id,
                    control_message_id = excluded.control_message_id,
                    name = excluded.name,
                    user_limit = excluded.user_limit,
                    locked = 0,
                    hidden = 0,
                    saved_overwrites = excluded.saved_overwrites,
                    updated_at = excluded.updated_at
                """,
                (
                    channel_id,
                    guild_id,
                    owner_id,
                    _safe_int(hub_channel_id),
                    _safe_int(control_channel_id),
                    _safe_int(control_message_id),
                    str(name or "")[:ROOM_NAME_LIMIT],
                    int(user_limit),
                    json.dumps(saved_overwrites or {}, ensure_ascii=False),
                    moment,
                    moment,
                ),
            )
        except Exception as error:  # sqlite3.IntegrityError: (guild_id, owner_id) の一意索引
            if "UNIQUE" in str(error).upper():
                raise ValueError("この人はすでに部屋を持っています。") from None
            raise
        room = await _read_room_with_conn(conn, channel_id)
    if room is None:
        raise ValueError("部屋を記録できませんでした。")
    return room


async def get_room(db: Database, channel_id: int) -> TempRoom | None:
    async with db.read() as conn:
        return await _read_room_with_conn(conn, int(channel_id))


async def get_room_by_owner(db: Database, guild_id: int, owner_id: int) -> TempRoom | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_voice_channels WHERE guild_id = ? AND owner_id = ?",
            (int(guild_id), int(owner_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_room(row) if row is not None else None


async def get_room_by_panel(db: Database, message_id: int) -> TempRoom | None:
    """コントロールパネルのメッセージ ID から部屋を引く（ボタン押下の入口）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_voice_channels WHERE control_message_id = ?",
            (int(message_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_room(row) if row is not None else None


async def list_rooms(db: Database, guild_id: int) -> list[TempRoom]:
    """ギルドの部屋を古い順に返す。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_voice_channels WHERE guild_id = ? ORDER BY created_at ASC, channel_id ASC",
            (int(guild_id),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_room(row) for row in rows]


async def list_all_rooms(db: Database) -> list[TempRoom]:
    """すべてのギルドの部屋を返す（起動時の孤児掃除に使う）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM temp_voice_channels ORDER BY guild_id ASC, channel_id ASC")
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_room(row) for row in rows]


async def count_rooms(db: Database, guild_id: int) -> int:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total FROM temp_voice_channels WHERE guild_id = ?", (int(guild_id),)
        )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["total"]) if row is not None else 0


async def count_owned(db: Database, guild_id: int, owner_id: int) -> int:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total FROM temp_voice_channels WHERE guild_id = ? AND owner_id = ?",
            (int(guild_id), int(owner_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["total"]) if row is not None else 0


async def remove_room(db: Database, channel_id: int) -> bool:
    """部屋の記録を消す（Discord の削除が成功または NotFound を確かめてから呼ぶ。消せた 1 回だけ `True`）。"""
    return bool(await db.write("DELETE FROM temp_voice_channels WHERE channel_id = ?", (int(channel_id),)))


async def clear_guild_rooms(db: Database, guild_id: int) -> list[TempRoom]:
    """ギルドの部屋の記録をすべて消し、消した部屋を返す（設定の削除に使う）。"""
    guild_id = int(guild_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_voice_channels WHERE guild_id = ? ORDER BY created_at ASC, channel_id ASC",
            (guild_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        await conn.execute("DELETE FROM temp_voice_channels WHERE guild_id = ?", (guild_id,))
    return [_row_to_room(row) for row in rows]


async def update_room(
    db: Database,
    channel_id: int,
    *,
    name: str | None = None,
    user_limit: int | None = None,
    locked: bool | None = None,
    hidden: bool | None = None,
    saved_overwrites: dict[str, Any] | None = None,
    control_channel_id: int | None = None,
    control_message_id: int | None = None,
) -> TempRoom | None:
    """部屋の状態を更新する（`None` の項目は変えない）。"""
    channel_id = int(channel_id)
    assignments: list[str] = []
    values: list[Any] = []
    if name is not None:
        assignments.append("name = ?")
        values.append(sanitize_room_name(name))
    if user_limit is not None:
        assignments.append("user_limit = ?")
        values.append(validate_user_limit(user_limit))
    if locked is not None:
        assignments.append("locked = ?")
        values.append(1 if locked else 0)
    if hidden is not None:
        assignments.append("hidden = ?")
        values.append(1 if hidden else 0)
    if saved_overwrites is not None:
        assignments.append("saved_overwrites = ?")
        values.append(json.dumps(saved_overwrites, ensure_ascii=False))
    if control_channel_id is not None:
        assignments.append("control_channel_id = ?")
        values.append(int(control_channel_id))
    if control_message_id is not None:
        assignments.append("control_message_id = ?")
        values.append(int(control_message_id))
    if not assignments:
        return await get_room(db, channel_id)
    assignments.append("updated_at = ?")
    values.append(_iso(_now()))
    async with db.transaction() as conn:
        cursor = await conn.execute(
            f"UPDATE temp_voice_channels SET {', '.join(assignments)} WHERE channel_id = ?",  # noqa: S608 - 列名は固定
            (*values, channel_id),
        )
        if not cursor.rowcount:
            return None
        return await _read_room_with_conn(conn, channel_id)


async def claim_owner(db: Database, channel_id: int, new_owner_id: int, *, expected_owner_id: int) -> bool:
    """部屋主を譲る（`expected_owner_id` が一致したときだけ・同時押しで 1 人だけ勝つ）。

    呼び出し側は、部屋を読み直したときの部屋主を `expected_owner_id` に渡す
    （同時に押しても 1 人だけが勝ち、先に譲ったあとの押下は `False` になる）。
    相手がすでに別の部屋の部屋主なら `ValueError`（レースに負けた `False` と区別する）。
    """
    channel_id, new_owner_id, expected_owner_id = int(channel_id), int(new_owner_id), int(expected_owner_id)
    if expected_owner_id == new_owner_id:
        return False
    async with db.read() as conn:
        cursor = await conn.execute("SELECT guild_id FROM temp_voice_channels WHERE channel_id = ?", (channel_id,))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None:
            cursor = await conn.execute(
                "SELECT 1 FROM temp_voice_channels WHERE guild_id = ? AND owner_id = ? AND channel_id <> ?",
                (int(row["guild_id"]), new_owner_id, channel_id),
            )
            other = await cursor.fetchone()
            await cursor.close()
            if other is not None:
                raise ValueError("この人はすでに別の部屋の部屋主です。")
    now = _iso(_now())
    try:
        rows = await db.write(
            "UPDATE temp_voice_channels SET owner_id = ?, updated_at = ? WHERE channel_id = ? AND owner_id = ?",
            (new_owner_id, now, channel_id, expected_owner_id),
        )
        return bool(rows)
    except sqlite3.IntegrityError:
        # その人がすでに別の部屋の部屋主（1 人 1 部屋の一意索引）。レースに負けたのとは区別する。
        raise ValueError("この人はすでに別の部屋の部屋主です。") from None


async def _read_room_with_conn(conn: Any, channel_id: int) -> TempRoom | None:
    cursor = await conn.execute("SELECT * FROM temp_voice_channels WHERE channel_id = ?", (int(channel_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return _row_to_room(row) if row is not None else None
