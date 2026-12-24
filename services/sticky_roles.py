"""スティッキーロール（退出→再参加時のロール自動復元）の設定・保存・復元の判定。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。退出したメンバーが持っていた
ロールのうち、ギルドが許可したロール（`mode = selected` は `role_ids` だけ、
`mode = all_safe` は除外ロールを除く安全なロールすべて）を保存し、再参加時に
Bot が付与できるものだけを復元する。

**安全側の原則**:
- 危険な権限（`administrator` / `manage_guild` / `manage_roles` / `ban_members` 等）・
  外部連携（`managed`）・`@everyone`・Bot の最上位ロール以上・予約ロール
  （管理者/Mod・除外・隔離）は設定でも保存でも復元でも対象にしない。判定は Cog 側で
  既存の `cogs.ui.role_assign_problem` / `reserved_role_problem` を使って行い、ここでは
  「保存された値から、いまの設定で復元してよい ID を選ぶ」純粋関数だけを持つ。
- 保存データは保持日数（`retention_days`）で期限切れにし、ギルドあたりの件数にも上限を
  設ける（古い行から消す）。期限切れは保存時と定期タスク（`purge_expired`）で掃除する。

この層は `discord` を import しない（Cog と Web ダッシュボードで共有する）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services import dashboard, role_validation, tuning
from services.database import Database
from services.revision import RevisionConflict, current_revision, normalize_revision

logger = logging.getLogger(__name__)

MODE_SELECTED = "selected"
MODE_ALL_SAFE = "all_safe"
MODES: tuple[str, ...] = (MODE_SELECTED, MODE_ALL_SAFE)
MODE_LABELS: dict[str, str] = {
    MODE_SELECTED: "指定したロールだけ",
    MODE_ALL_SAFE: "安全なロールすべて（除外を除く）",
}

# チャンネル権限の上書きに問題があるときの、画面・応答向けの文言。
# `channel_access_problem()` の詳細には非公開チャンネルの名前が含まれるため、
# 画面やチャットには詳細を出さずにこの文言へ置き換える。
CHANNEL_PROBLEM_SUMMARY = (
    "チャンネル権限の上書き（危険な権限または非公開チャンネルの閲覧）が付いているため対象にできません。"
    "Discord のチャンネル設定で、このロールの上書きを外してください。"
)


def public_problem(problem: str | None) -> str:
    """画面・応答に出す理由から非公開チャンネルの名前を伏せる。"""
    if not problem:
        return ""
    lines = [line.strip() for line in str(problem).splitlines() if line.strip()]
    if any("チャンネル" in line for line in lines):
        return CHANNEL_PROBLEM_SUMMARY
    return " ".join(lines)


DEFAULT_RETENTION_DAYS = 30
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 90

# 設定できるロールの数（対象・除外とも。DB と復元処理の肥大化を防ぐ）。
MAX_ROLES = 50
# ギルドあたりに保存する退出記録の上限（超えたら古い記録から消す）。
MAX_SNAPSHOTS_PER_GUILD = 2000


@dataclass(slots=True)
class StickyRoleSettings:
    """ギルド単位のスティッキーロール設定（既定は OFF）。"""

    guild_id: int
    enabled: bool = False
    mode: str = MODE_SELECTED
    role_ids: list[int] = field(default_factory=list)
    excluded_role_ids: list[int] = field(default_factory=list)
    retention_days: int = DEFAULT_RETENTION_DAYS
    updated_at: str | None = None
    updated_by: int | None = None


@dataclass(slots=True)
class StickyRoleSnapshot:
    """退出時に保存した 1 人分のロール（保持期限つき）。"""

    guild_id: int
    user_id: int
    role_ids: list[int]
    saved_at: str
    expires_at: str


_SETTABLE = {"enabled", "mode", "role_ids", "excluded_role_ids", "retention_days"}


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _parse_ids(raw: object, *, limit: int | None = None) -> list[int]:
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    result: list[int] = []
    for value in values if isinstance(values, list) else []:
        if isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= tuning.MAX_SNOWFLAKE and number not in result:
            result.append(number)
        if limit is not None and len(result) >= limit:
            break
    return result


def _safe_retention(value: Any) -> int:
    """保存済みの保持日数を 1〜90 の整数に倒す（壊れた行で設定取得全体を落とさない）。"""
    if isinstance(value, bool):
        return DEFAULT_RETENTION_DAYS
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    if not MIN_RETENTION_DAYS <= number <= MAX_RETENTION_DAYS:
        return DEFAULT_RETENTION_DAYS
    return number


def _safe_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in MODES else MODE_SELECTED


def _row(row: Any) -> StickyRoleSettings:
    return StickyRoleSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        mode=_safe_mode(row["mode"]),
        role_ids=_parse_ids(row["role_ids"], limit=MAX_ROLES),
        excluded_role_ids=_parse_ids(row["excluded_role_ids"], limit=MAX_ROLES),
        retention_days=_safe_retention(row["retention_days"]),
        updated_at=row["updated_at"],
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def validate_retention_days(value: Any) -> int:
    """保持日数を 1〜90 の整数として検証する。"""
    if isinstance(value, bool):
        raise ValueError(f"保持日数は {MIN_RETENTION_DAYS}〜{MAX_RETENTION_DAYS} の整数で指定してください。")
    try:
        text = str(value).strip() if not isinstance(value, int) else value
        number = int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"保持日数は {MIN_RETENTION_DAYS}〜{MAX_RETENTION_DAYS} の整数で指定してください。") from exc
    if not MIN_RETENTION_DAYS <= number <= MAX_RETENTION_DAYS:
        raise ValueError(f"保持日数は {MIN_RETENTION_DAYS}〜{MAX_RETENTION_DAYS} 日で指定してください。")
    return number


def validate_mode(value: Any) -> str:
    """復元するロールの選び方（`selected` / `all_safe`）を検証する。"""
    text = str(value or "").strip().lower()
    if text not in MODES:
        raise ValueError(
            "mode には `selected`（指定したロールだけ）か `all_safe`（安全なロールすべて）を指定してください。"
        )
    return text


def _strict_bool(value: Any, *, field_name: str = "有効/無効") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name} は true / false で指定してください。")


def normalize_role_ids(value: Any, *, field_name: str) -> list[int]:
    """ロール ID の配列を検証して重複を除く（`MAX_ROLES` 個まで）。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field_name}は ID の配列で指定してください。")
    result: list[int] = []
    for item in value:
        if isinstance(item, bool):
            raise ValueError(f"{field_name}は数値の ID で指定してください。")
        try:
            number = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name}は数値の ID で指定してください。") from exc
        if not 1 <= number <= tuning.MAX_SNOWFLAKE:
            raise ValueError(f"{field_name} の ID が範囲外です。")
        if number not in result:
            result.append(number)
    if len(result) > MAX_ROLES:
        raise ValueError(f"{field_name}は {MAX_ROLES} 個までです。")
    return result


async def get_settings(db: Database, guild_id: int) -> StickyRoleSettings:
    """設定を返す（未保存なら既定値）。復元の判断に使うため `db.read()` で読む。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM sticky_role_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return StickyRoleSettings(guild_id=int(guild_id))
    return _row(row)


async def has_settings(db: Database, guild_id: int) -> bool:
    """設定の行があるか（`/setup` 等の「設定済み」判定用）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM sticky_role_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    audit: dict[str, object] | None = None,
    expected_revision: str | None = None,
    expect_role_ids: list[int] | None = None,
    expect_enabled: bool | None = None,
    changes: dict[str, tuple[object, object]] | None = None,
    **fields: object,
) -> StickyRoleSettings:
    """スティッキーロール設定を更新する。

    `changes` を渡すと、書き込みトランザクション内で実際に変わった項目
    （`{キー: (変更前, 変更後)}`）を埋める。`expected_revision` / `expect_role_ids` /
    `expect_enabled` は画面・コマンドが読んだ状態のまま保存しようとしていないかを
    トランザクション内で確かめる（同時編集で検証済みのロール設定が入れ替わるのを防ぐ）。
    """
    unknown = set(fields) - _SETTABLE
    if unknown:
        raise ValueError(f"変更できない設定です: {', '.join(sorted(unknown))}")
    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        if expected_revision is not None and normalize_revision(expected_revision) != current_revision(
            current.updated_at
        ):
            raise RevisionConflict(
                "他の人が先にスティッキーロール設定を保存しました。最新の内容を確認して、もう一度保存してください。"
            )
        if expect_role_ids is not None and not role_validation.ids_equal(current.role_ids, list(expect_role_ids)):
            raise ValueError("対象ロールがほかの操作で変わりました。画面を読み直して、もう一度保存してください。")
        if expect_enabled is not None and "enabled" in fields and bool(current.enabled) != bool(expect_enabled):
            raise ValueError("有効・無効がほかの操作で変わりました。画面を読み直して、もう一度保存してください。")
        values: dict[str, Any] = {
            "enabled": current.enabled,
            "mode": current.mode,
            "role_ids": list(current.role_ids),
            "excluded_role_ids": list(current.excluded_role_ids),
            "retention_days": current.retention_days,
        }
        for key, value in fields.items():
            if key == "enabled":
                values[key] = _strict_bool(value)
            elif key == "mode":
                values[key] = validate_mode(value)
            elif key == "role_ids":
                values[key] = normalize_role_ids(value, field_name="対象ロール")
            elif key == "excluded_role_ids":
                values[key] = normalize_role_ids(value, field_name="除外ロール")
            elif key == "retention_days":
                values[key] = validate_retention_days(value)
        if changes is not None:
            for key, value in values.items():
                before = getattr(current, key)
                if before != value:
                    changes[key] = (before, value)
        now = _iso(_now())
        actor_raw = audit.get("actor_id") if audit is not None else None
        updated_by: int | None = current.updated_by
        if isinstance(actor_raw, int) and not isinstance(actor_raw, bool):
            updated_by = actor_raw
        elif isinstance(actor_raw, str) and actor_raw.strip().isdecimal():
            updated_by = int(actor_raw.strip())
        await conn.execute(
            """
            INSERT INTO sticky_role_settings
                (guild_id, enabled, mode, role_ids, excluded_role_ids, retention_days, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                mode = excluded.mode,
                role_ids = excluded.role_ids,
                excluded_role_ids = excluded.excluded_role_ids,
                retention_days = excluded.retention_days,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                int(guild_id),
                1 if values["enabled"] else 0,
                values["mode"],
                json.dumps(values["role_ids"]),
                json.dumps(values["excluded_role_ids"]),
                int(values["retention_days"]),
                now,
                updated_by,
            ),
        )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "stickyroles.update"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return StickyRoleSettings(
        guild_id=int(guild_id),
        enabled=bool(values["enabled"]),
        mode=str(values["mode"]),
        role_ids=list(values["role_ids"]),
        excluded_role_ids=list(values["excluded_role_ids"]),
        retention_days=int(values["retention_days"]),
        updated_at=now,
        updated_by=updated_by,
    )


# --------------------------------------------------------------------------- #
# 復元してよいロールの選び方（純粋関数）
# --------------------------------------------------------------------------- #
def select_role_ids(
    saved_role_ids: list[int],
    settings: StickyRoleSettings,
    *,
    eligible_role_ids: set[int],
) -> list[int]:
    """保存済みロールのうち、いまの設定と安全条件で復元してよい ID を保存順で返す。

    `eligible_role_ids` は「いまのギルドで Bot が付与してよいロール」の集合
    （危険な権限・`managed`・`@everyone`・Bot の階層より上・予約ロールを除いたもの）。
    設定が OFF なら空を返す。除外ロールは常に優先し、指定モードでは `role_ids` に
    含まれるロールだけを対象にする。
    """
    if not settings.enabled:
        return []
    excluded = set(settings.excluded_role_ids)
    allowed = set(settings.role_ids)
    result: list[int] = []
    for role_id in saved_role_ids:
        if role_id in excluded or role_id not in eligible_role_ids:
            continue
        if settings.mode != MODE_ALL_SAFE and role_id not in allowed:
            continue
        if role_id not in result:
            result.append(role_id)
    return result


# --------------------------------------------------------------------------- #
# 退出時のスナップショット（保存・取得・消費・掃除）
# --------------------------------------------------------------------------- #
async def save_snapshot(
    db: Database,
    guild_id: int,
    user_id: int,
    role_ids: list[int],
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
) -> StickyRoleSnapshot | None:
    """退出したメンバーのロールを保存する（同じ人の古い記録は上書き）。

    対象が空なら保存せず、残っていれば消す。保存のたびに、そのギルドの期限切れと
    上限超過（古い行）を掃除する。戻り値は保存した内容（空なら `None`）。
    """
    cleaned = _parse_ids(role_ids, limit=MAX_ROLES)
    moment = now or _now()
    if not cleaned:
        await delete_snapshot(db, guild_id, user_id)
        return None
    days = _safe_retention(retention_days)
    saved_at = _iso(moment)
    expires_at = _iso(moment + timedelta(days=days))
    async with db.transaction() as conn:
        await conn.execute(
            "DELETE FROM sticky_role_snapshots WHERE guild_id = ? AND expires_at <= ?",
            (int(guild_id), saved_at),
        )
        await conn.execute(
            """
            INSERT INTO sticky_role_snapshots (guild_id, user_id, role_ids, saved_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                role_ids = excluded.role_ids,
                saved_at = excluded.saved_at,
                expires_at = excluded.expires_at
            """,
            (int(guild_id), int(user_id), json.dumps(cleaned), saved_at, expires_at),
        )
        cursor = await conn.execute(
            "SELECT COUNT(*) AS n FROM sticky_role_snapshots WHERE guild_id = ?", (int(guild_id),)
        )
        row = await cursor.fetchone()
        await cursor.close()
        total = int(row["n"]) if row is not None else 0
        overflow = total - MAX_SNAPSHOTS_PER_GUILD
        if overflow > 0:
            await conn.execute(
                """
                DELETE FROM sticky_role_snapshots
                WHERE guild_id = ? AND user_id IN (
                    SELECT user_id FROM sticky_role_snapshots
                    WHERE guild_id = ?
                    ORDER BY saved_at ASC, user_id ASC
                    LIMIT ?
                )
                """,
                (int(guild_id), int(guild_id), overflow),
            )
    return StickyRoleSnapshot(
        guild_id=int(guild_id),
        user_id=int(user_id),
        role_ids=cleaned,
        saved_at=saved_at,
        expires_at=expires_at,
    )


def _snapshot_row(row: Any) -> StickyRoleSnapshot:
    return StickyRoleSnapshot(
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        role_ids=_parse_ids(row["role_ids"], limit=MAX_ROLES),
        saved_at=str(row["saved_at"]),
        expires_at=str(row["expires_at"]),
    )


def _expired(expires_at: str, now: datetime) -> bool:
    try:
        parsed = datetime.fromisoformat(expires_at)
    except (TypeError, ValueError):
        return True  # 壊れた期限は「期限切れ」として扱う（古い記録を永久に残さない）
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed <= now


async def get_snapshot(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    now: datetime | None = None,
) -> StickyRoleSnapshot | None:
    """保存済みのロールを返す（期限切れなら `None`。消さずに読むだけ）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM sticky_role_snapshots WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return None
    snapshot = _snapshot_row(row)
    if _expired(snapshot.expires_at, now or _now()):
        return None
    return snapshot


async def take_snapshot(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    now: datetime | None = None,
) -> StickyRoleSnapshot | None:
    """保存済みのロールを取り出して消す（再参加時の 1 回きりの復元に使う）。

    取得と削除を同じトランザクションで行うため、重複した参加イベントでも
    二重に復元しない。期限切れの記録は消して `None` を返す。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM sticky_role_snapshots WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        await conn.execute(
            "DELETE FROM sticky_role_snapshots WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
    snapshot = _snapshot_row(row)
    if _expired(snapshot.expires_at, now or _now()):
        return None
    return snapshot


async def delete_snapshot(db: Database, guild_id: int, user_id: int) -> bool:
    """1 人分の保存を消す（消えたら `True`）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "DELETE FROM sticky_role_snapshots WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
        deleted = cursor.rowcount > 0
        await cursor.close()
    return deleted


async def purge_expired(
    db: Database,
    *,
    guild_id: int | None = None,
    now: datetime | None = None,
) -> int:
    """保持期限を過ぎた保存を消す（定期タスク・起動時・保存時に呼ぶ）。"""
    cutoff = _iso(now or _now())
    async with db.transaction() as conn:
        if guild_id is None:
            cursor = await conn.execute("DELETE FROM sticky_role_snapshots WHERE expires_at <= ?", (cutoff,))
        else:
            cursor = await conn.execute(
                "DELETE FROM sticky_role_snapshots WHERE guild_id = ? AND expires_at <= ?",
                (int(guild_id), cutoff),
            )
        deleted = max(cursor.rowcount, 0)
        await cursor.close()
    return deleted


async def count_snapshots(db: Database, guild_id: int, *, now: datetime | None = None) -> int:
    """有効な（期限切れでない）保存件数。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS n FROM sticky_role_snapshots WHERE guild_id = ? AND expires_at > ?",
            (int(guild_id), _iso(now or _now())),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["n"]) if row is not None else 0


async def expired_guild_ids(db: Database, *, now: datetime | None = None, limit: int = 50) -> list[int]:
    """期限切れの保存が残っているギルド ID（掃除を回す対象）。"""
    cutoff = _iso(now or _now())
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT DISTINCT guild_id FROM sticky_role_snapshots WHERE expires_at <= ? ORDER BY guild_id LIMIT ?",
            (cutoff, int(limit)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [int(row["guild_id"]) for row in rows]
