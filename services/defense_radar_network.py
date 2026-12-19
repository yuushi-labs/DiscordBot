"""サーバー防衛レーダー 第 2 弾 Phase A（サーバー間 opt-in 共有ネットワークの土台）。

`docs/DEFENSE_RADAR_V2_DESIGN.md` の安全原則に従い、同一 SQLite 内で複数ギルド間の
送信・減衰採点・撤回・異議申立て・監査ログを一貫して検証できる純粋サービスを提供する。

安全側の原則:

- 受信（`subscribe_enabled`）と送信（`publish_enabled`）は別フラグでどちらも既定 OFF。
- 報告元ギルドは生 ID ではなく一方向ハッシュ（`source_hash`）のみをシグナル表に保存する。
- すべてのシグナルに重大度別の有効期限 TTL（低 7 日 / 中 14 日 / 高 30 日）と時間減衰を適用する。
- 1 サーバー単独の報告は `SINGLE_GUILD_CAP`（10 点）までに制限し、複数サーバー確認時でも
  `max_external_points`（既定 25 点）を上限とする。
- 異議申立て（`appeal`）が出された `active` シグナルは即座に `disputed`（採点 0 点）へ凍結する。
- Discord のオブジェクトは扱わない（`services/` は Web からも使うため `discord` を import しない）。
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database, clamp_limit

# ---------------------------------------------------------------------------
# 定数
# ---------------------------------------------------------------------------
CONSENT_VERSION = "v1"

CATEGORY_RAID_JOIN = "raid_join"
CATEGORY_SPAM_BURST = "spam_burst"
CATEGORY_PHISHING_LINK = "phishing_link"
CATEGORY_BAN_EVASION = "ban_evasion_suspected"
CATEGORIES: tuple[str, ...] = (
    CATEGORY_RAID_JOIN,
    CATEGORY_SPAM_BURST,
    CATEGORY_PHISHING_LINK,
    CATEGORY_BAN_EVASION,
)

STATUS_ACTIVE = "active"
STATUS_RETRACTED = "retracted"
STATUS_DISPUTED = "disputed"
STATUS_EXPIRED = "expired"
SIGNAL_STATUSES: tuple[str, ...] = (
    STATUS_ACTIVE,
    STATUS_RETRACTED,
    STATUS_DISPUTED,
    STATUS_EXPIRED,
)

APPEAL_PENDING = "pending"
APPEAL_ACCEPTED = "accepted"
APPEAL_REJECTED = "rejected"
APPEAL_STATUSES: tuple[str, ...] = (
    APPEAL_PENDING,
    APPEAL_ACCEPTED,
    APPEAL_REJECTED,
)

# 重大度（1〜3）ごとの基本点数と既定 TTL（日）
SEVERITY_BASE_POINTS: dict[int, float] = {1: 4.0, 2: 8.0, 3: 12.0}
SEVERITY_TTL_DAYS: dict[int, int] = {1: 7, 2: 14, 3: 30}

# 誤検知・毒入れ対策の上限
SINGLE_GUILD_CAP = 10
DEFAULT_MAX_EXTERNAL_POINTS = 25
MAX_ALLOWED_EXTERNAL_POINTS = 25
DEFAULT_MIN_CORROBORATION_GUILDS = 2

# 時間減衰: 24 時間以内は 1.0、以降 7 日（168 時間）にかけて 0.25 まで線形減衰
DECAY_FULL_HOURS = 24.0
DECAY_FLOOR_HOURS = 24.0 * 7.0
DECAY_FLOOR_FACTOR = 0.25

DEFAULT_BUCKET_HOURS = 24
MAX_REASON_LENGTH = 500
MAX_NOTE_LENGTH = 500


# ---------------------------------------------------------------------------
# データクラス
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class NetworkSettings:
    guild_id: int
    subscribe_enabled: bool = False
    publish_enabled: bool = False
    consent_version: str = ""
    consented_by: int | None = None
    consented_at: str | None = None
    max_external_points: int = DEFAULT_MAX_EXTERNAL_POINTS
    min_corroboration_guilds: int = DEFAULT_MIN_CORROBORATION_GUILDS
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class NetworkSignal:
    id: int
    user_id: int
    source_hash: str
    category: str
    severity: int
    confidence: float
    bucket_key: str
    status: str
    created_at: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class NetworkAppeal:
    id: int
    signal_id: int
    submitted_by: int
    reason: str
    status: str
    resolved_by: int | None
    resolved_note: str
    created_at: str
    resolved_at: str | None


@dataclass(frozen=True, slots=True)
class NetworkAuditLog:
    id: int
    guild_id: int
    actor_id: int
    action: str
    target_id: int | None
    detail: str
    created_at: str


@dataclass(frozen=True, slots=True)
class ExternalScoreResult:
    user_id: int
    guild_id: int
    subscribed: bool
    points: int
    raw_points: float
    distinct_sources: int
    corroborated: bool
    capped_by_single_source: bool
    capped_by_max: bool
    active_signals: tuple[NetworkSignal, ...] = field(default_factory=tuple)
    disputed_count: int = 0
    reasons: tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# 内部ヘルパー
# ---------------------------------------------------------------------------
def _utc_now(now: datetime | None = None) -> datetime:
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        return current.replace(tzinfo=UTC)
    return current.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


_DEFAULT_PROCESS_SECRET = secrets.token_hex(32)


def _network_secret() -> bytes:
    """共有ネットワーク用のサーバー保持シークレットを返す（環境変数優先・呼び出し側指定不可）。"""
    env_secret = os.environ.get("RADAR_NETWORK_HASH_SECRET", "").strip()
    return (env_secret or _DEFAULT_PROCESS_SECRET).encode("utf-8")


def hash_source_guild(guild_id: int) -> str:
    """報告元ギルド ID を HMAC-SHA256 で一方向ハッシュ化する（生 ID を共有テーブルに保存しない）。"""
    msg = f"moriq-radar-net:{int(guild_id)}".encode()
    return hmac.new(_network_secret(), msg, hashlib.sha256).hexdigest()[:24]


def _require_bool(value: Any, *, field_name: str) -> bool:
    """opt-in フラグに真偽値以外（文字列 `"false"` 等）が渡された場合に明示エラーとする。"""
    if isinstance(value, bool):
        return value
    raise ValueError(f"{field_name} は bool（True / False）で指定してください")


def _bucket_key(now: datetime, *, bucket_hours: int = DEFAULT_BUCKET_HOURS) -> str:
    hours = max(1, min(168, int(bucket_hours)))
    epoch_hours = int(now.timestamp()) // 3600
    bucket_index = epoch_hours // hours
    return f"h{hours}:{bucket_index}"


def time_decay_factor(created_at: datetime, now: datetime) -> float:
    """24 時間以内は 1.0、以降 7 日にかけて 0.25 まで線形減衰する係数を返す。"""
    age_hours = max(0.0, (now - created_at).total_seconds() / 3600.0)
    if age_hours <= DECAY_FULL_HOURS:
        return 1.0
    if age_hours >= DECAY_FLOOR_HOURS:
        return DECAY_FLOOR_FACTOR
    ratio = (age_hours - DECAY_FULL_HOURS) / (DECAY_FLOOR_HOURS - DECAY_FULL_HOURS)
    return 1.0 - ratio * (1.0 - DECAY_FLOOR_FACTOR)


def _row_to_settings(row: Any) -> NetworkSettings:
    return NetworkSettings(
        guild_id=int(row["guild_id"]),
        subscribe_enabled=bool(row["subscribe_enabled"]),
        publish_enabled=bool(row["publish_enabled"]),
        consent_version=str(row["consent_version"] or ""),
        consented_by=int(row["consented_by"]) if row["consented_by"] is not None else None,
        consented_at=str(row["consented_at"]) if row["consented_at"] is not None else None,
        max_external_points=int(row["max_external_points"]),
        min_corroboration_guilds=int(row["min_corroboration_guilds"]),
        updated_at=str(row["updated_at"] or ""),
    )


def _row_to_signal(row: Any) -> NetworkSignal:
    return NetworkSignal(
        id=int(row["id"]),
        user_id=int(row["user_id"]),
        source_hash=str(row["source_hash"]),
        category=str(row["category"]),
        severity=int(row["severity"]),
        confidence=float(row["confidence"]),
        bucket_key=str(row["bucket_key"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
    )


def _row_to_appeal(row: Any) -> NetworkAppeal:
    return NetworkAppeal(
        id=int(row["id"]),
        signal_id=int(row["signal_id"]),
        submitted_by=int(row["submitted_by"]),
        reason=str(row["reason"]),
        status=str(row["status"]),
        resolved_by=int(row["resolved_by"]) if row["resolved_by"] is not None else None,
        resolved_note=str(row["resolved_note"] or ""),
        created_at=str(row["created_at"]),
        resolved_at=str(row["resolved_at"]) if row["resolved_at"] is not None else None,
    )


def _row_to_audit(row: Any) -> NetworkAuditLog:
    return NetworkAuditLog(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        actor_id=int(row["actor_id"]),
        action=str(row["action"]),
        target_id=int(row["target_id"]) if row["target_id"] is not None else None,
        detail=str(row["detail"] or ""),
        created_at=str(row["created_at"]),
    )


def _clamp_max_points(value: int) -> int:
    return max(0, min(MAX_ALLOWED_EXTERNAL_POINTS, int(value)))


def _clamp_min_guilds(value: int) -> int:
    return max(1, min(10, int(value)))


async def _write_audit(
    conn: Any,
    *,
    guild_id: int,
    actor_id: int,
    action: str,
    target_id: int | None = None,
    detail: str = "",
    created_at: str,
) -> None:
    await conn.execute(
        """
        INSERT INTO radar_network_audit_logs
            (guild_id, actor_id, action, target_id, detail, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (int(guild_id), int(actor_id), action, target_id, detail[:MAX_NOTE_LENGTH], created_at),
    )


# ---------------------------------------------------------------------------
# 設定・同意
# ---------------------------------------------------------------------------
async def get_settings(db: Database, guild_id: int) -> NetworkSettings:
    """ギルドの共有ネットワーク設定を返す（未設定時は受信・送信ともに OFF）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM radar_network_settings WHERE guild_id = ?",
            (int(guild_id),),
        )
        row = await cursor.fetchone()
    if row is None:
        return NetworkSettings(guild_id=int(guild_id))
    return _row_to_settings(row)


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    actor_id: int,
    subscribe_enabled: bool | None = None,
    publish_enabled: bool | None = None,
    consent_version: str = CONSENT_VERSION,
    max_external_points: int | None = None,
    min_corroboration_guilds: int | None = None,
    note: str = "",
    now: datetime | None = None,
) -> NetworkSettings:
    """受信・送信の opt-in 設定を更新し、監査ログを残す。"""
    current_dt = _utc_now(now)
    now_iso = _iso(current_dt)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM radar_network_settings WHERE guild_id = ?",
            (int(guild_id),),
        )
        existing = await cursor.fetchone()
        base = _row_to_settings(existing) if existing is not None else NetworkSettings(guild_id=int(guild_id))

        new_sub = (
            base.subscribe_enabled
            if subscribe_enabled is None
            else _require_bool(subscribe_enabled, field_name="subscribe_enabled")
        )
        new_pub = (
            base.publish_enabled
            if publish_enabled is None
            else _require_bool(publish_enabled, field_name="publish_enabled")
        )
        new_max = base.max_external_points if max_external_points is None else _clamp_max_points(max_external_points)
        new_min_g = (
            base.min_corroboration_guilds
            if min_corroboration_guilds is None
            else _clamp_min_guilds(min_corroboration_guilds)
        )

        # いずれかの opt-in が有効化されたら同意記録を更新する。
        enabling = (new_sub and not base.subscribe_enabled) or (new_pub and not base.publish_enabled)
        if enabling:
            new_consent_ver = consent_version or CONSENT_VERSION
            new_consented_by: int | None = int(actor_id)
            new_consented_at: str | None = now_iso
        else:
            new_consent_ver = base.consent_version
            new_consented_by = base.consented_by
            new_consented_at = base.consented_at

        await conn.execute(
            """
            INSERT INTO radar_network_settings (
                guild_id, subscribe_enabled, publish_enabled,
                consent_version, consented_by, consented_at,
                max_external_points, min_corroboration_guilds, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                subscribe_enabled = excluded.subscribe_enabled,
                publish_enabled = excluded.publish_enabled,
                consent_version = excluded.consent_version,
                consented_by = excluded.consented_by,
                consented_at = excluded.consented_at,
                max_external_points = excluded.max_external_points,
                min_corroboration_guilds = excluded.min_corroboration_guilds,
                updated_at = excluded.updated_at
            """,
            (
                int(guild_id),
                int(new_sub),
                int(new_pub),
                new_consent_ver,
                new_consented_by,
                new_consented_at,
                new_max,
                new_min_g,
                now_iso,
            ),
        )
        # 送信（publish_enabled）が OFF にされたら、自ギルドが過去に出した有効シグナルを即時撤回する。
        revoked_count = 0
        if base.publish_enabled and not new_pub:
            own_hash = hash_source_guild(guild_id)
            rev_cur = await conn.execute(
                """
                UPDATE radar_network_signals
                SET status = ?
                WHERE source_hash = ? AND status IN (?, ?)
                """,
                (STATUS_RETRACTED, own_hash, STATUS_ACTIVE, STATUS_DISPUTED),
            )
            revoked_count = int(rev_cur.rowcount or 0)

        detail = f"sub={int(new_sub)} pub={int(new_pub)} max={new_max} min_guilds={new_min_g}"
        if revoked_count:
            detail = f"{detail} revoked={revoked_count}"
        if note.strip():
            detail = f"{detail} {note.strip()}"
        await _write_audit(
            conn,
            guild_id=guild_id,
            actor_id=actor_id,
            action="settings_updated",
            detail=detail,
            created_at=now_iso,
        )

        cursor = await conn.execute(
            "SELECT * FROM radar_network_settings WHERE guild_id = ?",
            (int(guild_id),),
        )
        row = await cursor.fetchone()
        assert row is not None
        return _row_to_settings(row)


# ---------------------------------------------------------------------------
# シグナル送信・撤回・失効
# ---------------------------------------------------------------------------
async def publish_signal(
    db: Database,
    source_guild_id: int,
    user_id: int,
    *,
    actor_id: int,
    category: str,
    severity: int,
    confidence: float = 1.0,
    now: datetime | None = None,
    bucket_hours: int = DEFAULT_BUCKET_HOURS,
) -> NetworkSignal:
    """送信 opt-in 済みギルドから匿名化シグナルを登録する（同一時間窓は冪等集約）。"""
    if category not in CATEGORIES:
        raise ValueError(f"不正なカテゴリです: {category}")
    sev = int(severity)
    if sev not in SEVERITY_TTL_DAYS:
        raise ValueError(f"重大度は 1〜3 で指定してください: {severity}")
    conf = float(confidence)
    if not (0.0 <= conf <= 1.0):
        raise ValueError(f"確信度は 0.0〜1.0 で指定してください: {confidence}")

    current_dt = _utc_now(now)
    now_iso = _iso(current_dt)
    expires_iso = _iso(current_dt + timedelta(days=SEVERITY_TTL_DAYS[sev]))
    source_hash = hash_source_guild(source_guild_id)
    bkey = _bucket_key(current_dt, bucket_hours=bucket_hours)

    async with db.transaction() as conn:
        settings_cur = await conn.execute(
            "SELECT publish_enabled, consent_version FROM radar_network_settings WHERE guild_id = ?",
            (int(source_guild_id),),
        )
        settings_row = await settings_cur.fetchone()
        if settings_row is None or not bool(settings_row["publish_enabled"]):
            raise PermissionError("送信（publish_enabled）に同意していないギルドからは共有できません")
        if str(settings_row["consent_version"] or "") != CONSENT_VERSION:
            raise PermissionError("最新の同意バージョンへの再同意が必要です")

        await conn.execute(
            """
            INSERT INTO radar_network_signals (
                user_id, source_hash, category, severity, confidence,
                bucket_key, status, created_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, source_hash, category, bucket_key) DO UPDATE SET
                severity = MAX(radar_network_signals.severity, excluded.severity),
                confidence = MAX(radar_network_signals.confidence, excluded.confidence),
                expires_at = MAX(radar_network_signals.expires_at, excluded.expires_at)
            """,
            (
                int(user_id),
                source_hash,
                category,
                sev,
                conf,
                bkey,
                STATUS_ACTIVE,
                now_iso,
                expires_iso,
            ),
        )
        cur = await conn.execute(
            """
            SELECT * FROM radar_network_signals
            WHERE user_id = ? AND source_hash = ? AND category = ? AND bucket_key = ?
            """,
            (int(user_id), source_hash, category, bkey),
        )
        row = await cur.fetchone()
        assert row is not None
        signal = _row_to_signal(row)
        await _write_audit(
            conn,
            guild_id=source_guild_id,
            actor_id=actor_id,
            action="signal_published",
            target_id=signal.id,
            detail=f"user={int(user_id)} cat={category} sev={sev} conf={conf:.2f}",
            created_at=now_iso,
        )
        return signal


async def retract_signal(
    db: Database,
    source_guild_id: int,
    signal_id: int,
    *,
    actor_id: int,
    reason: str = "",
    now: datetime | None = None,
) -> NetworkSignal:
    """自サーバーが発信したシグナルのみを撤回（`retracted`）する。"""
    current_dt = _utc_now(now)
    now_iso = _iso(current_dt)
    expected_hash = hash_source_guild(source_guild_id)

    async with db.transaction() as conn:
        cur = await conn.execute(
            "SELECT * FROM radar_network_signals WHERE id = ?",
            (int(signal_id),),
        )
        row = await cur.fetchone()
        if row is None:
            raise LookupError(f"シグナルが見つかりません: {signal_id}")
        if str(row["source_hash"]) != expected_hash:
            raise PermissionError("自サーバーが発信していないシグナルは撤回できません")

        await conn.execute(
            "UPDATE radar_network_signals SET status = ? WHERE id = ?",
            (STATUS_RETRACTED, int(signal_id)),
        )
        await _write_audit(
            conn,
            guild_id=source_guild_id,
            actor_id=actor_id,
            action="signal_retracted",
            target_id=int(signal_id),
            detail=reason.strip(),
            created_at=now_iso,
        )
        updated_cur = await conn.execute(
            "SELECT * FROM radar_network_signals WHERE id = ?",
            (int(signal_id),),
        )
        updated = await updated_cur.fetchone()
        assert updated is not None
        return _row_to_signal(updated)


async def expire_stale_signals(db: Database, *, now: datetime | None = None) -> int:
    """有効期限を過ぎた `active` シグナルを `expired` に遷移し、更新件数を返す。"""
    now_iso = _iso(_utc_now(now))
    return await db.write(
        """
        UPDATE radar_network_signals
        SET status = ?
        WHERE status = ? AND expires_at <= ?
        """,
        (STATUS_EXPIRED, STATUS_ACTIVE, now_iso),
    )


# ---------------------------------------------------------------------------
# 異議申立て（appeal）
# ---------------------------------------------------------------------------
async def submit_appeal(
    db: Database,
    signal_id: int,
    *,
    submitted_by: int,
    reason: str,
    guild_id: int,
    now: datetime | None = None,
) -> NetworkAppeal:
    """異議申立てを登録し、`active` シグナルを即時 `disputed`（採点 0 点）へ凍結する。"""
    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise ValueError("異議申立ての理由を入力してください")

    now_iso = _iso(_utc_now(now))
    async with db.transaction() as conn:
        sig_cur = await conn.execute(
            "SELECT * FROM radar_network_signals WHERE id = ?",
            (int(signal_id),),
        )
        sig_row = await sig_cur.fetchone()
        if sig_row is None:
            raise LookupError(f"シグナルが見つかりません: {signal_id}")

        dup_cur = await conn.execute(
            """
            SELECT id FROM radar_network_appeals
            WHERE signal_id = ? AND submitted_by = ? AND status = ?
            LIMIT 1
            """,
            (int(signal_id), int(submitted_by), APPEAL_PENDING),
        )
        if await dup_cur.fetchone() is not None:
            raise ValueError("このシグナルにはすでに未処理の異議申立てがあります")

        if str(sig_row["status"]) == STATUS_ACTIVE:
            await conn.execute(
                "UPDATE radar_network_signals SET status = ? WHERE id = ?",
                (STATUS_DISPUTED, int(signal_id)),
            )

        ins_cur = await conn.execute(
            """
            INSERT INTO radar_network_appeals
                (signal_id, submitted_by, reason, status, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                int(signal_id),
                int(submitted_by),
                cleaned_reason[:MAX_REASON_LENGTH],
                APPEAL_PENDING,
                now_iso,
            ),
        )
        appeal_id = ins_cur.lastrowid
        assert appeal_id is not None
        await _write_audit(
            conn,
            guild_id=guild_id,
            actor_id=submitted_by,
            action="appeal_submitted",
            target_id=int(appeal_id),
            detail=f"signal={int(signal_id)} {cleaned_reason}",
            created_at=now_iso,
        )
        app_cur = await conn.execute(
            "SELECT * FROM radar_network_appeals WHERE id = ?",
            (int(appeal_id),),
        )
        app_row = await app_cur.fetchone()
        assert app_row is not None
        return _row_to_appeal(app_row)


@dataclass(frozen=True)
class TrialSummary:
    """Phase C 限定トライアル運用向けの直近集計（誤検知率・撤回率）。"""

    guild_id: int
    days: int
    total_signals: int = 0
    active_signals: int = 0
    retracted_signals: int = 0
    disputed_signals: int = 0
    expired_signals: int = 0
    total_appeals: int = 0
    pending_appeals: int = 0
    accepted_appeals: int = 0
    rejected_appeals: int = 0
    false_positive_rate: float = 0.0
    retraction_rate: float = 0.0


async def get_signal(db: Database, signal_id: int) -> NetworkSignal | None:
    """シグナル ID から 1 件取得する。"""
    async with db.read() as conn:
        cur = await conn.execute(
            "SELECT * FROM radar_network_signals WHERE id = ?",
            (int(signal_id),),
        )
        row = await cur.fetchone()
    return _row_to_signal(row) if row is not None else None


async def resolve_appeal(
    db: Database,
    appeal_id: int,
    *,
    resolved_by: int,
    accept: bool,
    guild_id: int,
    note: str = "",
    now: datetime | None = None,
) -> NetworkAppeal:
    """異議申立てを裁定する（自ギルド発信シグナルのみ。容認なら `retracted`、却下なら他の未処理申立てが無い場合のみ `active` 復元）。"""
    current_dt = _utc_now(now)
    now_iso = _iso(current_dt)
    new_appeal_status = APPEAL_ACCEPTED if accept else APPEAL_REJECTED
    expected_hash = hash_source_guild(guild_id)

    async with db.transaction() as conn:
        app_cur = await conn.execute(
            "SELECT * FROM radar_network_appeals WHERE id = ?",
            (int(appeal_id),),
        )
        app_row = await app_cur.fetchone()
        if app_row is None:
            raise LookupError(f"異議申立てが見つかりません: {appeal_id}")
        if str(app_row["status"]) != APPEAL_PENDING:
            raise ValueError(f"すでに裁定済みの異議申立てです（status={app_row['status']}）")

        signal_id = int(app_row["signal_id"])
        sig_cur = await conn.execute(
            "SELECT source_hash, status, expires_at FROM radar_network_signals WHERE id = ?",
            (signal_id,),
        )
        sig_row = await sig_cur.fetchone()
        if sig_row is None:
            raise LookupError(f"対象シグナルが見つかりません: {signal_id}")
        if str(sig_row["source_hash"]) != expected_hash:
            raise PermissionError("自サーバーが発信していないシグナルの異議申立ては裁定できません")

        upd_cur = await conn.execute(
            """
            UPDATE radar_network_appeals
            SET status = ?, resolved_by = ?, resolved_note = ?, resolved_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                new_appeal_status,
                int(resolved_by),
                note.strip()[:MAX_NOTE_LENGTH],
                now_iso,
                int(appeal_id),
                APPEAL_PENDING,
            ),
        )
        if (upd_cur.rowcount or 0) == 0:
            raise ValueError("すでに他の操作で裁定されています")

        if accept:
            await conn.execute(
                "UPDATE radar_network_signals SET status = ? WHERE id = ?",
                (STATUS_RETRACTED, signal_id),
            )
        elif str(sig_row["status"]) == STATUS_DISPUTED:
            other_cur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM radar_network_appeals
                WHERE signal_id = ? AND status = ?
                """,
                (signal_id, APPEAL_PENDING),
            )
            other_row = await other_cur.fetchone()
            other_pending = int(other_row["cnt"]) if other_row is not None else 0
            if other_pending == 0:
                restored_status = (
                    STATUS_ACTIVE if _parse_iso(str(sig_row["expires_at"])) > current_dt else STATUS_EXPIRED
                )
                await conn.execute(
                    "UPDATE radar_network_signals SET status = ? WHERE id = ?",
                    (restored_status, signal_id),
                )

        await _write_audit(
            conn,
            guild_id=guild_id,
            actor_id=resolved_by,
            action="appeal_accepted" if accept else "appeal_rejected",
            target_id=int(appeal_id),
            detail=f"signal={signal_id} {note.strip()}".strip(),
            created_at=now_iso,
        )
        updated_cur = await conn.execute(
            "SELECT * FROM radar_network_appeals WHERE id = ?",
            (int(appeal_id),),
        )
        updated = await updated_cur.fetchone()
        assert updated is not None
        return _row_to_appeal(updated)


# ---------------------------------------------------------------------------
# 採点（external_network カテゴリ）
# ---------------------------------------------------------------------------
async def score_user(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    now: datetime | None = None,
) -> ExternalScoreResult:
    """受信 opt-in 済みギルド向けに外部ネットワーク根拠の減衰付きスコアを計算する。"""
    current_dt = _utc_now(now)
    now_iso = _iso(current_dt)
    settings = await get_settings(db, guild_id)
    if not settings.subscribe_enabled or settings.consent_version != CONSENT_VERSION:
        return ExternalScoreResult(
            user_id=int(user_id),
            guild_id=int(guild_id),
            subscribed=False,
            points=0,
            raw_points=0.0,
            distinct_sources=0,
            corroborated=False,
            capped_by_single_source=False,
            capped_by_max=False,
        )

    own_hash = hash_source_guild(guild_id)
    async with db.read() as conn:
        active_cur = await conn.execute(
            """
            SELECT * FROM radar_network_signals
            WHERE user_id = ? AND status = ? AND expires_at > ? AND source_hash != ?
            ORDER BY created_at DESC
            """,
            (int(user_id), STATUS_ACTIVE, now_iso, own_hash),
        )
        active_rows = await active_cur.fetchall()

        disputed_cur = await conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM radar_network_signals
            WHERE user_id = ? AND status = ? AND expires_at > ? AND source_hash != ?
            """,
            (int(user_id), STATUS_DISPUTED, now_iso, own_hash),
        )
        disputed_row = await disputed_cur.fetchone()
        disputed_count = int(disputed_row["cnt"]) if disputed_row is not None else 0

    active_signals = tuple(_row_to_signal(r) for r in active_rows)
    distinct_sources = len({s.source_hash for s in active_signals})

    raw_total = 0.0
    reasons: list[str] = []
    for sig in active_signals:
        base = SEVERITY_BASE_POINTS.get(sig.severity, 0.0)
        decay = time_decay_factor(_parse_iso(sig.created_at), current_dt)
        contribution = base * sig.confidence * decay
        raw_total += contribution
        reasons.append(f"{sig.category}(sev={sig.severity},decay={decay:.2f}):+{contribution:.1f}")

    capped_single = False
    capped_max = False
    adjusted = raw_total
    corroborated = distinct_sources >= settings.min_corroboration_guilds
    if not corroborated and adjusted > SINGLE_GUILD_CAP:
        adjusted = float(SINGLE_GUILD_CAP)
        capped_single = True
    if adjusted > settings.max_external_points:
        adjusted = float(settings.max_external_points)
        capped_max = True

    if disputed_count > 0:
        reasons.append(f"disputed={disputed_count}(0点・参考注記のみ)")

    return ExternalScoreResult(
        user_id=int(user_id),
        guild_id=int(guild_id),
        subscribed=True,
        points=math.floor(adjusted + 0.5),
        raw_points=round(raw_total, 2),
        distinct_sources=distinct_sources,
        corroborated=corroborated,
        capped_by_single_source=capped_single,
        capped_by_max=capped_max,
        active_signals=active_signals,
        disputed_count=disputed_count,
        reasons=tuple(reasons),
    )


# ---------------------------------------------------------------------------
# 一覧取得
# ---------------------------------------------------------------------------
async def list_signals(
    db: Database,
    *,
    user_id: int | None = None,
    source_hash: str | None = None,
    guild_id: int | None = None,
    status: str | None = None,
    include_expired: bool = False,
    limit: int = 50,
    now: datetime | None = None,
) -> list[NetworkSignal]:
    """共有シグナル一覧を新しい順で返す（`guild_id` または `source_hash` 指定時は発信元で絞り込み）。"""
    lim = clamp_limit(limit, default=50, maximum=200)
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(int(user_id))
    effective_hash = (
        source_hash if source_hash is not None else (hash_source_guild(guild_id) if guild_id is not None else None)
    )
    if effective_hash is not None:
        clauses.append("source_hash = ?")
        params.append(effective_hash)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if not include_expired:
        clauses.append("expires_at > ?")
        params.append(_iso(_utc_now(now)))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(lim)
    async with db.read() as conn:
        cur = await conn.execute(
            f"SELECT * FROM radar_network_signals {where} ORDER BY created_at DESC, id DESC LIMIT ?",
            tuple(params),
        )
        rows = await cur.fetchall()
    return [_row_to_signal(r) for r in rows]


async def list_appeals(
    db: Database,
    *,
    status: str | None = None,
    signal_id: int | None = None,
    guild_id: int | None = None,
    limit: int = 50,
) -> list[NetworkAppeal]:
    """異議申立て一覧を新しい順で返す（`guild_id` 指定時は自ギルド発信シグナル分のみ）。"""
    lim = clamp_limit(limit, default=50, maximum=200)
    clauses: list[str] = []
    params: list[Any] = []
    join_sql = ""
    if guild_id is not None:
        join_sql = "INNER JOIN radar_network_signals s ON s.id = a.signal_id"
        clauses.append("s.source_hash = ?")
        params.append(hash_source_guild(guild_id))
    if status is not None:
        clauses.append("a.status = ?")
        params.append(status)
    if signal_id is not None:
        clauses.append("a.signal_id = ?")
        params.append(int(signal_id))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(lim)
    async with db.read() as conn:
        cur = await conn.execute(
            f"SELECT a.* FROM radar_network_appeals a {join_sql} {where} ORDER BY a.id DESC LIMIT ?",
            tuple(params),
        )
        rows = await cur.fetchall()
    return [_row_to_appeal(r) for r in rows]


async def trial_summary(
    db: Database,
    guild_id: int,
    *,
    days: int = 14,
    now: datetime | None = None,
) -> TrialSummary:
    """Phase C 限定トライアル運用向けの直近集計（誤検知率・撤回率）を返す。"""
    window_days = max(1, min(90, int(days)))
    current_dt = _utc_now(now)
    since_iso = _iso(current_dt - timedelta(days=window_days))
    own_hash = hash_source_guild(guild_id)
    async with db.read() as conn:
        sig_cur = await conn.execute(
            """
            SELECT status, COUNT(*) AS cnt
            FROM radar_network_signals
            WHERE source_hash = ? AND created_at >= ?
            GROUP BY status
            """,
            (own_hash, since_iso),
        )
        sig_counts = {str(r["status"]): int(r["cnt"]) for r in await sig_cur.fetchall()}
        app_cur = await conn.execute(
            """
            SELECT a.status, COUNT(*) AS cnt
            FROM radar_network_appeals a
            INNER JOIN radar_network_signals s ON s.id = a.signal_id
            WHERE s.source_hash = ? AND a.created_at >= ?
            GROUP BY a.status
            """,
            (own_hash, since_iso),
        )
        app_counts = {str(r["status"]): int(r["cnt"]) for r in await app_cur.fetchall()}

    total_sig = sum(sig_counts.values())
    retracted = sig_counts.get(STATUS_RETRACTED, 0)
    accepted = app_counts.get(APPEAL_ACCEPTED, 0)
    rejected = app_counts.get(APPEAL_REJECTED, 0)
    resolved_total = accepted + rejected
    return TrialSummary(
        guild_id=int(guild_id),
        days=window_days,
        total_signals=total_sig,
        active_signals=sig_counts.get(STATUS_ACTIVE, 0),
        retracted_signals=retracted,
        disputed_signals=sig_counts.get(STATUS_DISPUTED, 0),
        expired_signals=sig_counts.get(STATUS_EXPIRED, 0),
        total_appeals=sum(app_counts.values()),
        pending_appeals=app_counts.get(APPEAL_PENDING, 0),
        accepted_appeals=accepted,
        rejected_appeals=rejected,
        false_positive_rate=round(accepted / resolved_total, 4) if resolved_total > 0 else 0.0,
        retraction_rate=round(retracted / total_sig, 4) if total_sig > 0 else 0.0,
    )


async def list_audit_logs(
    db: Database,
    guild_id: int,
    *,
    limit: int = 50,
) -> list[NetworkAuditLog]:
    """ギルドの共有ネットワーク監査ログを新しい順で返す。"""
    lim = clamp_limit(limit, default=50, maximum=200)
    async with db.read() as conn:
        cur = await conn.execute(
            """
            SELECT * FROM radar_network_audit_logs
            WHERE guild_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(guild_id), lim),
        )
        rows = await cur.fetchall()
    return [_row_to_audit(r) for r in rows]
