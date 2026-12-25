"""詳細監査ログ（logging）の設定・記録・保持期間のクリーンアップ。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。ON でも、ログ送信先
チャンネルが未設定なら何も記録しない。削除・編集されたメッセージ本文は
「本文の記録」を明示的に ON にしたときだけ保存し、OFF では送信者・チャンネル・
時刻・メッセージ ID などのメタ情報だけを扱う（SPEC 9.12）。

この層は `discord` を import しない（Cog と将来の Web ダッシュボードで共有する）。
Discord の監査ログ（`guild.audit_logs()`）から実行者を特定する処理は Cog 側で行い、
「厳密に一致した 1 件だけを採用する」判定だけを `select_audit_actor()` として
ここに置く（推測で誰かを実行者にしないため）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from services import settings_validation
from services.database import Database
from services.timeutil import parse_datetime

logger = logging.getLogger(__name__)

# 保持日数の上限（SPEC 9.12: 1〜30 日、既定 14 日）。
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 30
DEFAULT_RETENTION_DAYS = 14
# 監視から除外できるチャンネルの上限（設定 JSON の肥大化を防ぐ）。
MAX_EXCLUDED_CHANNELS = 50
# 監査ログの実行者とみなす時刻の許容差（秒）。Discord 側の反映遅れを吸収する最小限。
AUDIT_ACTOR_TOLERANCE_SECONDS = 3.0
# 公開チャンネルを検知したときのオーナー通知の最短間隔（秒）。
WARNING_COOLDOWN_SECONDS = 6 * 60 * 60
# 追加で記録できるイベントの種別（既定はすべて OFF。ギルドが明示的に ON にした種別だけ記録する）。
EVENT_CATEGORIES: tuple[str, ...] = ("voice", "thread", "emoji", "invite", "nickname", "scheduled_event")
EVENT_CATEGORY_LABELS: dict[str, str] = {
    "voice": "ボイス（入退室・移動・ミュート・画面共有）",
    "thread": "スレッド・フォーラム",
    "emoji": "絵文字・スタンプ",
    "invite": "招待",
    "nickname": "ニックネーム変更",
    "scheduled_event": "予定イベント",
}
# 追加イベント種別の event_type → 種別。保存トランザクション内と送信直前の再確認に使う。
EVENT_TYPE_CATEGORIES: dict[str, str] = {
    "voice_join": "voice",
    "voice_leave": "voice",
    "voice_move": "voice",
    "voice_state": "voice",
    "thread_create": "thread",
    "thread_delete": "thread",
    "thread_update": "thread",
    "emoji_create": "emoji",
    "emoji_delete": "emoji",
    "emoji_update": "emoji",
    "sticker_create": "emoji",
    "sticker_delete": "emoji",
    "sticker_update": "emoji",
    "invite_create": "invite",
    "invite_delete": "invite",
    "member_nickname": "nickname",
    "scheduled_event_create": "scheduled_event",
    "scheduled_event_update": "scheduled_event",
    "scheduled_event_delete": "scheduled_event",
}


def event_category(event_type: str) -> str | None:
    """イベント種別が属する追加種別を返す（既存の主要イベントは `None`）。"""
    return EVENT_TYPE_CATEGORIES.get(event_type)


@dataclass(slots=True)
class LoggingConfig:
    """ギルド単位の詳細監査ログ設定（既定はすべて OFF）。"""

    guild_id: int
    enabled: bool = False
    log_channel_id: int | None = None
    excluded_channel_ids: list[int] = field(default_factory=list)
    # 削除・編集されたメッセージ本文を DB に保存し、ログにも載せるか（既定 OFF）。
    record_content: bool = False
    # 追加で記録するイベント種別（`EVENT_CATEGORIES` のうち ON のもの）。既定は空＝既存のイベントだけ。
    event_categories: list[str] = field(default_factory=list)
    retention_days: int = DEFAULT_RETENTION_DAYS
    updated_at: str | None = None
    updated_by: int | None = None
    last_warning_at: str | None = None
    last_warning: str | None = None
    # オーナーへの DM を最後に送った時刻（同じ警告の連続通知を避ける）。
    last_warning_notified_at: str | None = None

    @property
    def excluded_channel_set(self) -> set[int]:
        return set(self.excluded_channel_ids)

    @property
    def event_category_set(self) -> set[str]:
        return set(self.event_categories)

    def category_enabled(self, category: str) -> bool:
        """追加イベントの種別が ON か（本体が ON であることは呼び出し側で確認する）。"""
        return category in self.event_category_set

    def monitors_channel(self, channel_id: int | None) -> bool:
        """そのチャンネルの出来事を監視するか（ログ送信先自身は常に対象外）。"""
        if channel_id is None or not self.enabled:
            return False
        if self.log_channel_id is not None and channel_id == self.log_channel_id:
            return False
        return channel_id not in self.excluded_channel_set


@dataclass(slots=True)
class LogEvent:
    """1 件の監査イベント（メタ情報のみ。本文は `content` にだけ入れる）。"""

    event_type: str
    actor_id: int | None = None
    actor_name: str | None = None
    target_id: int | None = None
    target_name: str | None = None
    channel_id: int | None = None
    message_id: int | None = None
    content: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def retention_cutoff(days: int, *, now: datetime | None = None) -> str:
    """保持期限の境界（これより古い行を消す）を UTC の ISO 8601 で返す。"""
    base = now or _now()
    return _iso(base - timedelta(days=days))


def validate_retention(value: Any) -> int:
    """保持日数を 1〜30 の整数として検証する。"""
    if isinstance(value, bool):
        raise ValueError("保持日数は 1〜30 の整数で指定してください。")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("保持日数は 1〜30 の整数で指定してください。") from exc
    if not MIN_RETENTION_DAYS <= number <= MAX_RETENTION_DAYS:
        raise ValueError(f"保持日数は {MIN_RETENTION_DAYS}〜{MAX_RETENTION_DAYS} 日で指定してください。")
    return number


def _coerce_id_list(value: Any, *, field_name: str) -> list[int]:
    """チャンネル ID の配列を検証する（`settings_validation` の共通検証に委ねる）。"""
    return settings_validation.coerce_channel_id_list(value, field_name=field_name, max_items=MAX_EXCLUDED_CHANNELS)


def _safe_id(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_int_list(value: Any) -> list[int]:
    if not value:
        return []
    try:
        raw = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        logger.warning("audit_log_config のチャンネル一覧が読めません: %r", value)
        return []
    if not isinstance(raw, list):
        return []
    result: list[int] = []
    for item in raw:
        number = _safe_id(item)
        if number is not None and number not in result:
            result.append(number)
    return result


def _safe_days(value: Any) -> int:
    try:
        return validate_retention(value)
    except ValueError:
        return DEFAULT_RETENTION_DAYS


def normalize_event_categories(value: Any) -> list[str]:
    """追加イベントの種別一覧を検証し、既知の種別だけを決まった順に並べて返す。

    文字列ひとつ・辞書・真偽値などは受け付けない（チェックボックスの配列を想定）。
    未知の種別は黙って捨てず `ValueError` にする（タイプミスで記録が黙って止まらないように）。
    """
    if value is None:
        return []
    if isinstance(value, (str, bytes, dict)) or not isinstance(value, (list, tuple, set)):
        raise ValueError("追加で記録する種別は配列で指定してください。")
    selected: set[str] = set()
    for item in value:
        name = str(item).strip().lower()
        if name not in EVENT_CATEGORY_LABELS:
            raise ValueError(f"記録する種別が不正です: {item}")
        selected.add(name)
    return [category for category in EVENT_CATEGORIES if category in selected]


def _safe_event_categories(value: Any) -> list[str]:
    """保存済み JSON から既知の種別だけを読む（壊れた値でも既定＝記録なしに倒す）。"""
    if not value:
        return []
    try:
        raw = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        logger.warning("audit_log_config のイベント種別が読めません: %r", value)
        return []
    if not isinstance(raw, list):
        return []
    selected = {str(item).strip().lower() for item in raw}
    return [category for category in EVENT_CATEGORIES if category in selected]


def describe_event_categories(categories: list[str] | tuple[str, ...]) -> str:
    """種別 ID の一覧を日本語の短い表示にする（監査記録・画面用）。"""
    labels = [EVENT_CATEGORY_LABELS.get(category, category) for category in categories]
    return "、".join(labels) if labels else "なし"


def _row_to_config(row: Any) -> LoggingConfig:
    return LoggingConfig(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        log_channel_id=_safe_id(row["log_channel_id"]),
        excluded_channel_ids=_safe_int_list(row["excluded_channel_ids"]),
        record_content=bool(row["record_content"]),
        event_categories=_safe_event_categories(row["event_categories"]),
        retention_days=_safe_days(row["retention_days"]),
        updated_at=row["updated_at"],
        updated_by=_safe_id(row["updated_by"]),
        last_warning_at=row["last_warning_at"],
        last_warning=row["last_warning"],
        last_warning_notified_at=row["last_warning_notified_at"],
    )


async def get_config(db: Database, guild_id: int) -> LoggingConfig:
    """設定を返す。未保存なら既定値（すべて OFF）を返し、DB には書き込まない。

    送信可否の判断に使うため、`db.read()` で書き込みと排他して読む（未 commit の値を見ない）。
    """
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM audit_log_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return LoggingConfig(guild_id=guild_id)
    return _row_to_config(row)


async def has_config(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM audit_log_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


def _display_value(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    return value


async def save_config(
    db: Database,
    guild_id: int,
    *,
    updated_by: int | None = None,
    exclude_add: int | None = None,
    exclude_remove: int | None = None,
    expect_event_categories: list[str] | None = None,
    **fields: Any,
) -> tuple[LoggingConfig, dict[str, dict[str, Any]]]:
    """設定を部分更新する（upsert）。戻り値は（新しい設定, 変わった項目）。

    変わった項目は `{キー: {"old": 旧値, "new": 新値}}`。変化が無ければ書き込まない
    （`updated_at` / `updated_by` も動かさない）。

    - ON にするときはログ送信先チャンネルが必要（未設定なら拒否）。
    - 保持日数は 1〜30 日（既定 14 日）。
    - ログ送信先チャンネルは監視除外の一覧から自動で外す（二重に持たない）。
    - 除外の追加・解除は `exclude_add` / `exclude_remove` で 1 件ずつ渡す（同じ
      トランザクション内で最新の一覧に反映するため、同時に別のチャンネルを
      除外した管理者の変更を上書きしない）。
    """
    allowed = {
        "enabled",
        "log_channel_id",
        "excluded_channel_ids",
        "record_content",
        "event_categories",
        "retention_days",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"更新できない設定です: {', '.join(sorted(unknown))}")
    if "excluded_channel_ids" in fields and (exclude_add is not None or exclude_remove is not None):
        raise ValueError("除外チャンネルの一覧と、追加・解除は同時に指定できません。")
    if exclude_add is not None and exclude_remove is not None:
        raise ValueError("除外の追加と解除は同時に指定できません。")
    for key, label in (("enabled", "監査ログの ON/OFF"), ("record_content", "本文の記録")):
        if key in fields and not isinstance(fields[key], bool):
            raise ValueError(f"{label} は True / False で指定してください。")

    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM audit_log_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        current = _row_to_config(row) if row is not None else LoggingConfig(guild_id=guild_id)
        if expect_event_categories is not None:
            # 画面を開いたときの種別一覧と、トランザクション内の最新値が違えば上書きしない（古いフォーム対策）。
            expected = normalize_event_categories(expect_event_categories)
            if current.event_categories != expected:
                raise ValueError(
                    "追加で記録する種別がほかの操作で変更されました。画面を読み込み直してから、もう一度保存してください。"
                )

        new_channel = _safe_id(fields["log_channel_id"]) if "log_channel_id" in fields else current.log_channel_id
        if "log_channel_id" in fields and fields["log_channel_id"] is not None:
            if isinstance(fields["log_channel_id"], bool):
                raise ValueError("ログ送信先チャンネル ID は数値で指定してください。")
            if new_channel is None or not 1 <= new_channel <= 2**63 - 1:
                raise ValueError("ログ送信先チャンネル ID が不正です。")
        new_enabled = bool(fields.get("enabled", current.enabled))
        if new_enabled and new_channel is None:
            raise ValueError(
                "ログ送信先チャンネルが未設定です。先に `/logging channel` で非公開のテキストチャンネルを指定してください。"
            )
        new_excluded = (
            _coerce_id_list(fields["excluded_channel_ids"], field_name="監視から除外するチャンネル")
            if "excluded_channel_ids" in fields
            else list(current.excluded_channel_ids)
        )
        if exclude_add is not None:
            added = _safe_id(exclude_add)
            if added is None or added <= 0:
                raise ValueError("除外するチャンネル ID が不正です。")
            if added == new_channel:
                raise ValueError("ログ送信先のチャンネルは監視対象から自動で外れています。")
            if added not in new_excluded:
                new_excluded.append(added)
        if exclude_remove is not None:
            removed = _safe_id(exclude_remove)
            if removed is None or removed <= 0:
                raise ValueError("解除するチャンネル ID が不正です。")
            new_excluded = [channel_id for channel_id in new_excluded if channel_id != removed]
        new_excluded = _coerce_id_list(new_excluded, field_name="監視から除外するチャンネル")
        if new_channel is not None:
            new_excluded = [channel_id for channel_id in new_excluded if channel_id != new_channel]
        new_content = bool(fields.get("record_content", current.record_content))
        new_categories = (
            normalize_event_categories(fields["event_categories"])
            if "event_categories" in fields
            else list(current.event_categories)
        )
        new_retention = (
            validate_retention(fields["retention_days"]) if "retention_days" in fields else current.retention_days
        )

        new_config = LoggingConfig(
            guild_id=guild_id,
            enabled=new_enabled,
            log_channel_id=new_channel,
            excluded_channel_ids=new_excluded,
            record_content=new_content,
            event_categories=new_categories,
            retention_days=new_retention,
            updated_at=current.updated_at,
            updated_by=current.updated_by,
            last_warning_at=current.last_warning_at,
            last_warning=current.last_warning,
            last_warning_notified_at=current.last_warning_notified_at,
        )
        changes: dict[str, dict[str, Any]] = {}
        for key in sorted(allowed):
            old_value = getattr(current, key)
            new_value = getattr(new_config, key)
            if old_value != new_value:
                changes[key] = {"old": _display_value(old_value), "new": _display_value(new_value)}
        if not changes:
            return current, {}

        stamp = _iso(_now())
        new_config.updated_at = stamp
        new_config.updated_by = _safe_id(updated_by)
        await conn.execute(
            """
            INSERT INTO audit_log_config (
                guild_id, enabled, log_channel_id, excluded_channel_ids, record_content,
                event_categories, retention_days, updated_at, updated_by, last_warning_at,
                last_warning, last_warning_notified_at
            ) VALUES (
                :guild_id, :enabled, :log_channel_id, :excluded_channel_ids, :record_content,
                :event_categories, :retention_days, :updated_at, :updated_by, :last_warning_at,
                :last_warning, :last_warning_notified_at
            )
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                log_channel_id = excluded.log_channel_id,
                excluded_channel_ids = excluded.excluded_channel_ids,
                record_content = excluded.record_content,
                event_categories = excluded.event_categories,
                retention_days = excluded.retention_days,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by,
                last_warning_at = excluded.last_warning_at,
                last_warning = excluded.last_warning,
                last_warning_notified_at = excluded.last_warning_notified_at
            """,
            {
                "guild_id": guild_id,
                "enabled": int(new_config.enabled),
                "log_channel_id": new_config.log_channel_id,
                "excluded_channel_ids": json.dumps(new_config.excluded_channel_ids),
                "record_content": int(new_config.record_content),
                "event_categories": json.dumps(new_config.event_categories),
                "retention_days": new_config.retention_days,
                "updated_at": new_config.updated_at,
                "updated_by": new_config.updated_by,
                "last_warning_at": new_config.last_warning_at,
                "last_warning": new_config.last_warning,
                "last_warning_notified_at": new_config.last_warning_notified_at,
            },
        )
    return new_config, changes


async def set_warning(
    db: Database,
    guild_id: int,
    message: str,
    *,
    cooldown_seconds: int = WARNING_COOLDOWN_SECONDS,
) -> bool:
    """公開チャンネル検知の警告を保存する。戻り値は「オーナーへ DM を送るべきか」。

    警告文は常に最新へ更新し、DM だけを `cooldown_seconds` の間隔で抑える
    （別の送信先で起きた問題を古い警告文で上書きしない）。
    """
    now = _now()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT last_warning_notified_at FROM audit_log_config WHERE guild_id = ?", (guild_id,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return False
        previous = parse_datetime(row["last_warning_notified_at"])
        notify = previous is None or (now - previous).total_seconds() >= cooldown_seconds
        if notify:
            await conn.execute(
                """
                UPDATE audit_log_config
                SET last_warning_at = ?, last_warning = ?, last_warning_notified_at = ?
                WHERE guild_id = ?
                """,
                (_iso(now), message[:500], _iso(now), guild_id),
            )
        else:
            await conn.execute(
                "UPDATE audit_log_config SET last_warning_at = ?, last_warning = ? WHERE guild_id = ?",
                (_iso(now), message[:500], guild_id),
            )
        return notify


def _clip_text(value: str | None, limit: int) -> str | None:
    if not value:
        return None
    return value[:limit]


def _scrub_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """本文の記録が OFF のとき、本文を含み得る項目を落とす（保険）。"""
    blocked = {"content", "before_content", "after_content", "body", "text"}
    return {key: value for key, value in detail.items() if key not in blocked}


@dataclass(slots=True)
class MemberLeave:
    """退出イベントの分類結果（BAN 済み・キック・退出）。"""

    kind: str  # "ban"（on_member_ban が記録するので重複させない）/ "kick" / "leave"
    actor_id: int | None = None
    actor_name: str | None = None
    # 監査ログを読み切れたか。False のときはキックかどうか分からない。
    verified: bool = True


def classify_member_leave(
    candidates: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    target_id: int,
    happened_at: datetime,
    complete: bool = True,
    tolerance_seconds: float = AUDIT_ACTOR_TOLERANCE_SECONDS,
) -> MemberLeave:
    """退出を「BAN 済み」「キック」「退出」に分類する（BAN → キック → 退出の順）。

    退出そのものは本人の操作とは限らないため、`leave` の実行者は返さない。
    監査ログを読み切れていない（`complete=False`）ときは `leave`（`verified=False`）とし、
    キックかどうかを推測しない。
    """
    if complete:
        ban = select_audit_actor(
            candidates,
            action="ban",
            target_id=target_id,
            happened_at=happened_at,
            tolerance_seconds=tolerance_seconds,
        )
        if ban is not None:
            return MemberLeave(kind="ban", actor_id=ban.get("user_id"), actor_name=ban.get("user_name"))
        kick = select_audit_actor(
            candidates,
            action="kick",
            target_id=target_id,
            happened_at=happened_at,
            tolerance_seconds=tolerance_seconds,
        )
        if kick is not None:
            return MemberLeave(kind="kick", actor_id=kick.get("user_id"), actor_name=kick.get("user_name"))
    return MemberLeave(kind="leave", verified=complete)


def redact_event(event: LogEvent, *, record_content: bool) -> LogEvent:
    """本文の記録が OFF のとき、本文を含む項目を落としたイベントを返す。

    保存にも送信にもこの関数を通し、OFF のギルドで本文が DB・ログのどちらにも
    出ないようにする。
    """
    if record_content:
        return event
    return replace(event, content=None, detail=_scrub_detail(event.detail))


async def record_event(
    db: Database,
    config: LoggingConfig,
    event: LogEvent,
    *,
    allow_disabled: bool = False,
) -> int | None:
    """監査イベントを 1 件保存する（設定が OFF なら何も書かない）。

    保存可否・本文の扱い・保持日数は、書き込みトランザクション内で**最新の設定**から
    判断する（設定を読んでから保存するまでの間に OFF にされても記録しない）。
    本文は `record_content` が ON のときだけ保存し、同じトランザクションで期限切れを消す。

    `allow_disabled=True` は「監査ログを OFF にした操作自体を、OFF 確定後に記録する」
    経路だけが使う（呼び出し側が渡した設定で記録し、送信はしない）。
    """
    category = event_category(event.event_type)
    if not allow_disabled and (
        not config.enabled
        or config.log_channel_id is None
        or (category is not None and not config.category_enabled(category))
    ):
        return None
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM audit_log_config WHERE guild_id = ?", (config.guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        if allow_disabled:
            live_channel = row["log_channel_id"] if row is not None else config.log_channel_id
            if live_channel is None:
                return None
            retention_days = row["retention_days"] if row is not None else config.retention_days
            record_content = config.record_content
        else:
            if row is None:
                return None
            live = _row_to_config(row)
            if not live.enabled or live.log_channel_id is None:
                return None
            # 記録待ちの間に種別が OFF にされていたら保存しない（受付時の設定で判断しない）。
            if category is not None and not live.category_enabled(category):
                return None
            retention_days = live.retention_days
            record_content = live.record_content
        safe = redact_event(event, record_content=record_content)
        cursor = await conn.execute(
            """
            INSERT INTO audit_log_events (
                guild_id, event_type, actor_id, actor_name, target_id, target_name,
                channel_id, message_id, content, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                config.guild_id,
                event.event_type[:64],
                safe.actor_id,
                _clip_text(safe.actor_name, 100),
                safe.target_id,
                _clip_text(safe.target_name, 100),
                safe.channel_id,
                safe.message_id,
                safe.content,
                json.dumps(safe.detail, ensure_ascii=False, default=str),
                _iso(_now()),
            ),
        )
        event_id = cursor.lastrowid
        await cursor.close()
        await conn.execute(
            "DELETE FROM audit_log_events WHERE guild_id = ? AND created_at < ?",
            (config.guild_id, retention_cutoff(_safe_days(retention_days))),
        )
    return event_id


async def cleanup_expired(db: Database, *, guild_id: int | None = None) -> int:
    """保持期限を過ぎた監査イベントを削除する（起動時・定期タスクから呼ぶ）。"""
    async with db.transaction() as conn:
        if guild_id is None:
            cursor = await conn.execute("SELECT guild_id, retention_days FROM audit_log_config")
            rows = await cursor.fetchall()
            await cursor.close()
        else:
            cursor = await conn.execute(
                "SELECT guild_id, retention_days FROM audit_log_config WHERE guild_id = ?", (guild_id,)
            )
            rows = await cursor.fetchall()
            await cursor.close()
        deleted = 0
        for row in rows:
            cursor = await conn.execute(
                "DELETE FROM audit_log_events WHERE guild_id = ? AND created_at < ?",
                (int(row["guild_id"]), retention_cutoff(_safe_days(row["retention_days"]))),
            )
            deleted += max(cursor.rowcount, 0)
            await cursor.close()
        return deleted


async def count_events(db: Database, guild_id: int) -> int:
    """保存中の監査イベント件数（`/logging status` 用）。"""
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM audit_log_events WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["n"]) if row is not None else 0


@dataclass(slots=True)
class ActorResolution:
    """監査ログから実行者を特定した結果（未特定の理由も返す）。"""

    actor_id: int | None = None
    actor_name: str | None = None
    # 候補が複数・取得上限に達したなど、未特定の理由（1 件に絞れた・候補なしなら None）。
    note: str | None = None


def _matching_audit_candidates(
    candidates: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    action: str,
    target_id: int | None,
    happened_at: datetime,
    tolerance_seconds: float,
    count: int | None,
    code: str | None,
) -> list[dict[str, Any]]:
    """条件が厳密に一致する候補だけを集める（推測・部分一致はしない）。

    対象は ID（`target_id`）か、ID を持たない招待の招待コード（`code`）のどちらかで照合する。
    どちらも無ければ誰も選ばない。
    """
    if target_id is None and not code:
        return []
    moment = parse_datetime(happened_at)
    if moment is None:
        return []
    matches: list[dict[str, Any]] = []
    for candidate in candidates:
        if str(candidate.get("action") or "") != action:
            continue
        if code and str(candidate.get("code") or "") != code:
            continue
        if target_id is not None:
            candidate_target = _safe_id(candidate.get("target_id"))
            if candidate_target is None or candidate_target != int(target_id):
                continue
        if count is not None:
            candidate_count = _safe_id(candidate.get("count"))
            if candidate_count is None or candidate_count != int(count):
                continue
        created = parse_datetime(candidate.get("created_at"))
        if created is None:
            continue
        if abs((created - moment).total_seconds()) > tolerance_seconds:
            continue
        matches.append(candidate)
    return matches


def resolve_audit_actor(
    candidates: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    action: str,
    target_id: int | None = None,
    happened_at: datetime,
    tolerance_seconds: float = AUDIT_ACTOR_TOLERANCE_SECONDS,
    count: int | None = None,
    complete: bool = True,
    code: str | None = None,
) -> ActorResolution:
    """厳密に一致した 1 件だけを実行者として返し、絞れなかった理由も添える。

    - 1 件に絞れた: `actor_id` / `actor_name`
    - 複数一致: 未特定＋「複数（N 件）」の理由
    - 取得上限に達した（`complete=False`）: 未特定＋取得上限の理由
    - 0 件: 未特定（理由なし。Discord 側の記録が無いだけのこともある）
    """
    if not complete:
        return ActorResolution(note="監査ログの取得上限に達したため、実行者を特定できませんでした。")
    matches = _matching_audit_candidates(
        candidates,
        action=action,
        target_id=target_id,
        happened_at=happened_at,
        tolerance_seconds=tolerance_seconds,
        count=count,
        code=code,
    )
    if len(matches) == 1:
        match = matches[0]
        return ActorResolution(
            actor_id=_safe_id(match.get("user_id")),
            actor_name=str(match["user_name"]) if match.get("user_name") is not None else None,
        )
    if len(matches) > 1:
        logger.info(
            "監査ログの候補が複数一致したため実行者を未特定にします: action=%s target=%s code=%s count=%s",
            action,
            target_id,
            code,
            len(matches),
        )
        return ActorResolution(
            note=f"監査ログの一致候補が複数（{len(matches)} 件）あったため、実行者を特定できませんでした。"
        )
    return ActorResolution()


def select_audit_actor(
    candidates: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    action: str,
    target_id: int | None,
    happened_at: datetime,
    tolerance_seconds: float = AUDIT_ACTOR_TOLERANCE_SECONDS,
    count: int | None = None,
    complete: bool = True,
    code: str | None = None,
) -> dict[str, Any] | None:
    """Discord の監査ログ候補から、条件が厳密に一致した 1 件だけを実行者として返す。

    一致が 0 件・複数件・時刻がずれている・対象が違う場合は `None` を返す。
    `complete=False`（取得上限まで読み切れず、見えていない古い候補があり得る）も
    `None` にする。「たぶんこの人」で誰かを実行者として断定しないための判定（SPEC 9.12-8）。
    """
    if not complete:
        return None
    matches = _matching_audit_candidates(
        candidates,
        action=action,
        target_id=target_id,
        happened_at=happened_at,
        tolerance_seconds=tolerance_seconds,
        count=count,
        code=code,
    )
    return matches[0] if len(matches) == 1 else None
