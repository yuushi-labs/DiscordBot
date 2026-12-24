"""期限付きロール（Temp Role）の設定・付与記録・期限切れの判定を扱う。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。Bot が付与したロールに期限を付け、
期限が来たら定期的に剥離する。この層は `discord` を import しない（Cog と Web ダッシュボードで
共有する）。

**安全側の原則**:
- 危険な権限・`@everyone`・外部連携（`managed`）・Bot の最上位ロール以上・予約ロール
  （管理者/Mod・除外・隔離）・チャンネル権限の上書きが危険なロールを付与対象にしない。
  判定は Cog 側で既存の `cogs.ui.role_assign_problem` / `reserved_role_problem` を使い、
  この層は記録の管理だけを持つ。
- 期限切れの剥離に失敗した場合は、再試行（`attempts` / `next_attempt_at`）と失敗理由の
  記録（`last_error`）を残す。再試行の上限（`MAX_ATTEMPTS`）に達したら `failed` にして
  残す（黙って消さない）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from services import dashboard, duration, tuning
from services.database import Database, clamp_limit
from services.revision import RevisionConflict

# 付与できる期間の範囲（1 分〜365 日）。`max_days` はギルドごとの上限（既定 365 日）。
MIN_DURATION_SECONDS = 60
DEFAULT_MAX_DAYS = 365
MIN_MAX_DAYS = 1
MAX_MAX_DAYS = 365
MAX_DURATION_SECONDS = MAX_MAX_DAYS * 24 * 60 * 60

STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"
STATUS_FAILED = "failed"
STATUS_LABELS: dict[str, str] = {
    STATUS_ACTIVE: "有効",
    STATUS_REVOKED: "剥離済み",
    STATUS_FAILED: "剥離に失敗",
}

# 剥離に失敗したときの再試行回数と待ち時間（1 分 → 2 分 → … → 上限 1 時間）。
# 48 回 × 最大 1 時間で約 45 時間は再試行を続ける（短時間の障害で権限が残り続けないように）。
# 上限に達したものは `failed` として残し、Web の「もう一度剥離する」や `/role temp remove`・
# `/role temp add` から再試行・引き継ぎができる。
MAX_ATTEMPTS = 48
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600

# 1 人・1 ギルドあたりの有効な期限付きロールの上限（無限に積ませない）。
MAX_ACTIVE_PER_USER = 50
MAX_ACTIVE_PER_GUILD = 2000
LIST_LIMIT = 100
# 終わった記録（剥離済み・失敗）を残す日数。
HISTORY_RETENTION_DAYS = 30
MAX_ERROR_LENGTH = 500


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def parse_iso(value: str | None) -> datetime | None:
    """ISO 8601 の時刻を UTC 付きの `datetime` にする（読めなければ `None`）。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def remaining_seconds(expires_at: str, *, now: datetime | None = None) -> int:
    """期限までの残り秒数（過ぎていれば 0）。読めない時刻は 0 を返す（安全側）。"""
    parsed = parse_iso(expires_at)
    if parsed is None:
        return 0
    return max(0, int((parsed - (now or _now())).total_seconds()))


def validate_max_days(value: Any) -> int:
    """ギルドの最大期間（1〜365 日）を検証する。"""
    if isinstance(value, bool):
        raise ValueError(f"最大期間は {MIN_MAX_DAYS}〜{MAX_MAX_DAYS} の整数（日）で指定してください。")
    try:
        text = value if isinstance(value, int) else str(value).strip()
        number = int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"最大期間は {MIN_MAX_DAYS}〜{MAX_MAX_DAYS} の整数（日）で指定してください。") from exc
    if not MIN_MAX_DAYS <= number <= MAX_MAX_DAYS:
        raise ValueError(f"最大期間は {MIN_MAX_DAYS}〜{MAX_MAX_DAYS} 日で指定してください。")
    return number


def parse_duration(text: str, *, max_days: int = DEFAULT_MAX_DAYS) -> int:
    """期間文字列（`30m` / `2h` / `3d` / `1d12h`）を秒数にする。

    下限は 1 分、上限はギルドの `max_days`（1〜365 日）に収める（超えた入力は日本語エラー）。
    """
    days = validate_max_days(max_days)
    return duration.parse_duration(
        text,
        minimum=MIN_DURATION_SECONDS,
        maximum=days * 24 * 60 * 60,
    )


def _strict_bool(value: Any, *, field_name: str = "有効/無効") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name} は true / false で指定してください。")


def _safe_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(number, minimum), maximum)


class TempRoleSettings:
    """ギルド単位の期限付きロール設定（既定は OFF）。"""

    __slots__ = ("enabled", "guild_id", "max_days", "revision", "updated_at", "updated_by")

    def __init__(
        self,
        guild_id: int,
        *,
        enabled: bool = False,
        max_days: int = DEFAULT_MAX_DAYS,
        revision: int = 0,
        updated_at: str | None = None,
        updated_by: int | None = None,
    ) -> None:
        self.guild_id = int(guild_id)
        self.enabled = bool(enabled)
        self.max_days = int(max_days)
        self.revision = int(revision)
        self.updated_at = updated_at
        self.updated_by = updated_by


class TempRole:
    """期限付きロールの付与記録 1 件。"""

    __slots__ = (
        "attempts",
        "expires_at",
        "granted_at",
        "granted_by",
        "guild_id",
        "id",
        "last_attempt_at",
        "last_error",
        "next_attempt_at",
        "revoked_at",
        "role_id",
        "status",
        "user_id",
    )

    def __init__(
        self,
        *,
        id: int,
        guild_id: int,
        user_id: int,
        role_id: int,
        granted_by: int,
        granted_at: str,
        expires_at: str,
        status: str = STATUS_ACTIVE,
        attempts: int = 0,
        last_attempt_at: str | None = None,
        next_attempt_at: str | None = None,
        last_error: str = "",
        revoked_at: str | None = None,
    ) -> None:
        self.id = int(id)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.role_id = int(role_id)
        self.granted_by = int(granted_by)
        self.granted_at = str(granted_at)
        self.expires_at = str(expires_at)
        self.status = str(status)
        self.attempts = int(attempts)
        self.last_attempt_at = last_attempt_at
        self.next_attempt_at = next_attempt_at
        self.last_error = str(last_error or "")
        self.revoked_at = revoked_at


def _settings_row(row: Any) -> TempRoleSettings:
    return TempRoleSettings(
        int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        max_days=_safe_int(row["max_days"], default=DEFAULT_MAX_DAYS, minimum=MIN_MAX_DAYS, maximum=MAX_MAX_DAYS),
        revision=_safe_int(row["revision"], default=0, minimum=0, maximum=2**31 - 1),
        updated_at=row["updated_at"],
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def _role_row(row: Any) -> TempRole:
    return TempRole(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        role_id=int(row["role_id"]),
        granted_by=int(row["granted_by"]),
        granted_at=str(row["granted_at"]),
        expires_at=str(row["expires_at"]),
        status=str(row["status"]),
        attempts=int(row["attempts"] or 0),
        last_attempt_at=row["last_attempt_at"],
        next_attempt_at=row["next_attempt_at"],
        last_error=str(row["last_error"] or ""),
        revoked_at=row["revoked_at"],
    )


def _parse_revision(value: Any) -> int:
    """送信された revision を整数にする（不正値は `ValueError`）。"""
    if isinstance(value, bool):
        raise ValueError("revision を確認できません。画面を読み直してください。")
    text = str(value).strip() if value is not None else ""
    if not text.isdecimal():
        raise ValueError("revision を確認できません。画面を読み直してください。")
    return int(text)


async def get_settings(db: Database, guild_id: int) -> TempRoleSettings:
    """設定を返す（未保存なら既定値＝OFF）。読み取りの判断に使うため `db.read()` で読む。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM temp_role_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return TempRoleSettings(int(guild_id))
    return _settings_row(row)


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    enabled: bool | None = None,
    max_days: int | None = None,
    expected_revision: Any = None,
    audit: dict[str, object] | None = None,
) -> TempRoleSettings:
    """期限付きロール設定を更新する（渡した項目だけ変える）。

    `expected_revision` を渡すと、書き込みトランザクションの中で今の `revision` と照合し、
    違っていれば `RevisionConflict` にする（画面を開いたあとの同時編集を上書きしない）。
    `audit` を渡すと、同じトランザクションで `dashboard_audit_logs` に 1 件残す。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM temp_role_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
        current = _settings_row(row) if row is not None else TempRoleSettings(int(guild_id))
        if expected_revision is not None and _parse_revision(expected_revision) != current.revision:
            raise RevisionConflict(
                "他の人が先に期限付きロールの設定を保存しました。最新の内容を確認して、もう一度保存してください。"
            )
        new_enabled = current.enabled if enabled is None else _strict_bool(enabled)
        new_max_days = current.max_days if max_days is None else validate_max_days(max_days)
        now = _iso(_now())
        actor_id: int | None = None
        if audit is not None:
            raw_actor = audit.get("actor_id")
            if isinstance(raw_actor, int) and not isinstance(raw_actor, bool):
                actor_id = raw_actor
            elif isinstance(raw_actor, str) and raw_actor.strip().isdecimal():
                actor_id = int(raw_actor.strip())
        if row is None:
            await conn.execute(
                "INSERT INTO temp_role_settings (guild_id, enabled, max_days, revision, updated_at, updated_by)"
                " VALUES (?, ?, ?, 1, ?, ?)",
                (int(guild_id), 1 if new_enabled else 0, int(new_max_days), now, actor_id),
            )
        else:
            await conn.execute(
                "UPDATE temp_role_settings SET enabled = ?, max_days = ?, revision = revision + 1,"
                " updated_at = ?, updated_by = ? WHERE guild_id = ?",
                (1 if new_enabled else 0, int(new_max_days), now, actor_id, int(guild_id)),
            )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=int(guild_id),
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "roles.settings"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return TempRoleSettings(
        int(guild_id),
        enabled=new_enabled,
        max_days=new_max_days,
        revision=current.revision + 1,
        updated_at=now,
        updated_by=actor_id if actor_id is not None else current.updated_by,
    )


async def get_role(db: Database, row_id: int) -> TempRole | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM temp_roles WHERE id = ?", (int(row_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _role_row(row) if row is not None else None


async def get_active(db: Database, guild_id: int, user_id: int, role_id: int) -> TempRole | None:
    """その人・そのロールの有効な期限付きロールを返す。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_roles WHERE guild_id = ? AND user_id = ? AND role_id = ? AND status = ?",
            (int(guild_id), int(user_id), int(role_id), STATUS_ACTIVE),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _role_row(row) if row is not None else None


async def get_latest_failed(db: Database, guild_id: int, user_id: int, role_id: int) -> TempRole | None:
    """その人・そのロールで剥離に失敗したまま残っている最新の記録を返す。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_roles WHERE guild_id = ? AND user_id = ? AND role_id = ? AND status = ?"
            " ORDER BY id DESC LIMIT 1",
            (int(guild_id), int(user_id), int(role_id), STATUS_FAILED),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _role_row(row) if row is not None else None


async def role_ids_for_user(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    include_failed: bool = True,
) -> set[int]:
    """その人が持つ有効（と失敗中）の期限付きロールの ID 集合。

    スティッキーロールが退出時にロールを保存するとき、期限付きロールを保存すると
    退出→再参加で期限を無視して復元されてしまうため、除外に使う。
    """
    statuses = (STATUS_ACTIVE, STATUS_FAILED) if include_failed else (STATUS_ACTIVE,)
    placeholders = ", ".join("?" for _ in statuses)
    async with db.read() as conn:
        cursor = await conn.execute(
            f"SELECT role_id FROM temp_roles WHERE guild_id = ? AND user_id = ? AND status IN ({placeholders})",
            (int(guild_id), int(user_id), *statuses),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return {int(row["role_id"]) for row in rows}


async def list_active(
    db: Database,
    guild_id: int,
    *,
    user_id: int | None = None,
    limit: int = LIST_LIMIT,
) -> list[TempRole]:
    """有効な期限付きロールを期限が近い順に返す（`user_id` で絞り込み可）。"""
    safe_limit = clamp_limit(limit, default=LIST_LIMIT, maximum=200)
    if user_id is None:
        sql = "SELECT * FROM temp_roles WHERE guild_id = ? AND status = ? ORDER BY expires_at ASC, id ASC LIMIT ?"
        params: tuple[Any, ...] = (int(guild_id), STATUS_ACTIVE, safe_limit)
    else:
        sql = (
            "SELECT * FROM temp_roles WHERE guild_id = ? AND user_id = ? AND status = ?"
            " ORDER BY expires_at ASC, id ASC LIMIT ?"
        )
        params = (int(guild_id), int(user_id), STATUS_ACTIVE, safe_limit)
    async with db.read() as conn:
        cursor = await conn.execute(sql, params)
        rows = await cursor.fetchall()
        await cursor.close()
    return [_role_row(row) for row in rows]


async def list_failed(db: Database, guild_id: int, *, limit: int = 20) -> list[TempRole]:
    """剥離に失敗したまま残っている記録（画面に出す）。"""
    safe_limit = clamp_limit(limit, default=20, maximum=100)
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_roles WHERE guild_id = ? AND status = ? ORDER BY expires_at ASC, id ASC LIMIT ?",
            (int(guild_id), STATUS_FAILED, safe_limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_role_row(row) for row in rows]


async def count_active(db: Database, guild_id: int, *, user_id: int | None = None) -> int:
    async with db.read() as conn:
        if user_id is None:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM temp_roles WHERE guild_id = ? AND status = ?",
                (int(guild_id), STATUS_ACTIVE),
            )
        else:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM temp_roles WHERE guild_id = ? AND user_id = ? AND status = ?",
                (int(guild_id), int(user_id), STATUS_ACTIVE),
            )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["n"]) if row is not None else 0


async def grant(
    db: Database,
    *,
    guild_id: int,
    user_id: int,
    role_id: int,
    granted_by: int,
    duration_seconds: int,
    now: datetime | None = None,
) -> TempRole:
    """期限付きロールを記録する（同じ人・同じロールの有効な記録は期限を更新する）。

    期間は 1 分〜365 日に収める。1 人・1 ギルドの有効件数にも上限を設ける。
    """
    seconds = int(duration_seconds)
    if not MIN_DURATION_SECONDS <= seconds <= MAX_DURATION_SECONDS:
        raise ValueError(
            f"期間は {duration.format_duration(MIN_DURATION_SECONDS)}〜"
            f"{duration.format_duration(MAX_DURATION_SECONDS)} で指定してください。"
        )
    for name, value in (("guild_id", guild_id), ("user_id", user_id), ("role_id", role_id), ("granted_by", granted_by)):
        if not 1 <= int(value) <= tuning.MAX_SNOWFLAKE:
            raise ValueError(f"{name} の ID が範囲外です。")
    moment = now or _now()
    now_iso = _iso(moment)
    expires_iso = _iso(moment + timedelta(seconds=seconds))
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM temp_roles WHERE guild_id = ? AND user_id = ? AND role_id = ? AND status = ?",
            (int(guild_id), int(user_id), int(role_id), STATUS_ACTIVE),
        )
        existing_row = await cursor.fetchone()
        await cursor.close()
        if existing_row is None:
            # 剥離に失敗したままの記録があれば、新しい行を作らずに有効へ戻す（同じ人・同じロール）。
            cursor = await conn.execute(
                "SELECT * FROM temp_roles WHERE guild_id = ? AND user_id = ? AND role_id = ? AND status = ?"
                " ORDER BY id DESC LIMIT 1",
                (int(guild_id), int(user_id), int(role_id), STATUS_FAILED),
            )
            failed_row = await cursor.fetchone()
            await cursor.close()
            if failed_row is not None:
                row_id = int(failed_row["id"])
                await conn.execute(
                    "UPDATE temp_roles SET status = ?, granted_by = ?, granted_at = ?, expires_at = ?, attempts = 0,"
                    " last_attempt_at = NULL, next_attempt_at = NULL, last_error = '', revoked_at = NULL"
                    " WHERE id = ?",
                    (STATUS_ACTIVE, int(granted_by), now_iso, expires_iso, row_id),
                )
                recorded = await get_role(db, row_id)
                if recorded is None:  # pragma: no cover - 直前に書いた行が読めない異常時のみ
                    raise RuntimeError("期限付きロールの記録を保存できませんでした。")
                return recorded
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM temp_roles WHERE guild_id = ? AND status = ?",
                (int(guild_id), STATUS_ACTIVE),
            )
            guild_row = await cursor.fetchone()
            await cursor.close()
            guild_total = int(guild_row["n"]) if guild_row is not None else 0
            if guild_total >= MAX_ACTIVE_PER_GUILD:
                raise ValueError(
                    f"このサーバーの期限付きロールが上限（{MAX_ACTIVE_PER_GUILD} 件）に達しました。"
                    "期限切れ・不要なものを整理してから追加してください。"
                )
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM temp_roles WHERE guild_id = ? AND user_id = ? AND status = ?",
                (int(guild_id), int(user_id), STATUS_ACTIVE),
            )
            user_row = await cursor.fetchone()
            await cursor.close()
            user_total = int(user_row["n"]) if user_row is not None else 0
            if user_total >= MAX_ACTIVE_PER_USER:
                raise ValueError(f"1 人に付けられる期限付きロールは {MAX_ACTIVE_PER_USER} 件までです。")
            cursor = await conn.execute(
                """
                INSERT INTO temp_roles (guild_id, user_id, role_id, granted_by, granted_at, expires_at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(guild_id),
                    int(user_id),
                    int(role_id),
                    int(granted_by),
                    now_iso,
                    expires_iso,
                    STATUS_ACTIVE,
                ),
            )
            row_id = int(cursor.lastrowid or 0)
            await cursor.close()
        else:
            row_id = int(existing_row["id"])
            # 付与し直しは期限の延長として扱い、失敗の回数・理由をリセットする。
            await conn.execute(
                "UPDATE temp_roles SET granted_by = ?, granted_at = ?, expires_at = ?, attempts = 0,"
                " last_attempt_at = NULL, next_attempt_at = NULL, last_error = '' WHERE id = ? AND status = ?",
                (int(granted_by), now_iso, expires_iso, row_id, STATUS_ACTIVE),
            )
    recorded = await get_role(db, row_id)
    if recorded is None:  # pragma: no cover - 直前に書いた行が読めない異常時のみ
        raise RuntimeError("期限付きロールの記録を保存できませんでした。")
    return recorded


async def due_roles(db: Database, *, now: datetime | None = None, limit: int = 50) -> list[TempRole]:
    """期限が来て剥離すべき有効な記録を、期限が古い順に返す（再試行待ちは含めない）。"""
    moment = now or _now()
    cutoff = _iso(moment)
    safe_limit = clamp_limit(limit, default=50, maximum=200)
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT * FROM temp_roles
            WHERE status = ? AND expires_at <= ?
              AND (next_attempt_at IS NULL OR next_attempt_at = '' OR next_attempt_at <= ?)
            ORDER BY expires_at ASC, id ASC
            LIMIT ?
            """,
            (STATUS_ACTIVE, cutoff, cutoff, safe_limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_role_row(row) for row in rows]


async def mark_revoked(
    db: Database,
    row_id: int,
    *,
    now: datetime | None = None,
    expected_expires_at: str | None = None,
    allow_failed: bool = False,
) -> bool:
    """剥離できた記録を `revoked` にする（有効な行だけ。返り値は更新できたか）。

    `expected_expires_at` を渡すと、期限延長（付与し直し）で `expires_at` が変わっていない
    行だけを閉じる（古いスナップショットで延長後の記録を閉じない）。`allow_failed=True` は
    剥離に失敗して残っている記録を手動で片付けるときだけ使う。
    """
    moment = now or _now()
    status_sql = "(status = ? OR status = ?)" if allow_failed else "status = ?"
    params: list[Any] = [STATUS_REVOKED, _iso(moment), int(row_id), STATUS_ACTIVE]
    if allow_failed:
        params.append(STATUS_FAILED)
    if expected_expires_at is not None:
        status_sql += " AND expires_at = ?"
        params.append(str(expected_expires_at))
    async with db.transaction() as conn:
        cursor = await conn.execute(
            f"UPDATE temp_roles SET status = ?, revoked_at = ?, last_error = '', next_attempt_at = NULL"
            f" WHERE id = ? AND {status_sql}",  # noqa: S608 - 条件は上の固定文字列だけ
            tuple(params),
        )
        updated = cursor.rowcount > 0
        await cursor.close()
    return updated


async def record_failure(
    db: Database,
    row_id: int,
    error: str,
    *,
    now: datetime | None = None,
) -> TempRole | None:
    """剥離に失敗したことを記録し、再試行の予定を入れる（上限に達したら `failed`）。

    戻り値は更新後の記録（有効な行でなければ `None`）。
    """
    moment = now or _now()
    message = str(error or "不明なエラー")[:MAX_ERROR_LENGTH]
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM temp_roles WHERE id = ?", (int(row_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None or str(row["status"]) != STATUS_ACTIVE:
            return None
        attempts = int(row["attempts"] or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            await conn.execute(
                "UPDATE temp_roles SET attempts = ?, last_attempt_at = ?, last_error = ?, status = ?,"
                " next_attempt_at = NULL, revoked_at = ? WHERE id = ?",
                (attempts, _iso(moment), message, STATUS_FAILED, _iso(moment), int(row_id)),
            )
        else:
            delay = min(RETRY_BASE_SECONDS * (2 ** (attempts - 1)), RETRY_MAX_SECONDS)
            await conn.execute(
                "UPDATE temp_roles SET attempts = ?, last_attempt_at = ?, last_error = ?, next_attempt_at = ?"
                " WHERE id = ?",
                (attempts, _iso(moment), message, _iso(moment + timedelta(seconds=delay)), int(row_id)),
            )
    return await get_role(db, row_id)


async def expire_now(db: Database, guild_id: int, row_id: int, *, now: datetime | None = None) -> TempRole | None:
    """有効な記録の期限を「今」にして、定期処理にすぐ剥離させる（Web の「今すぐ終了」）。

    返り値は更新後の記録（対象が無い・有効でなければ `None`）。
    """
    moment = now or _now()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE temp_roles SET expires_at = ?, next_attempt_at = NULL, attempts = 0, last_error = '',"
            " status = ?, revoked_at = NULL WHERE id = ? AND guild_id = ? AND status IN (?, ?)",
            (_iso(moment), STATUS_ACTIVE, int(row_id), int(guild_id), STATUS_ACTIVE, STATUS_FAILED),
        )
        updated = cursor.rowcount > 0
        await cursor.close()
    if not updated:
        return None
    return await get_role(db, row_id)


async def purge_finished(
    db: Database,
    *,
    now: datetime | None = None,
    retention_days: int = HISTORY_RETENTION_DAYS,
) -> int:
    """終わった記録（剥離済み・失敗）を保持期間より古いものから消す。"""
    moments = now or _now()
    cutoff = _iso(moments - timedelta(days=max(1, int(retention_days))))
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            DELETE FROM temp_roles
            WHERE status IN (?, ?)
              AND COALESCE(revoked_at, last_attempt_at, expires_at) <= ?
            """,
            (STATUS_REVOKED, STATUS_FAILED, cutoff),
        )
        deleted = max(cursor.rowcount, 0)
        await cursor.close()
    return deleted
