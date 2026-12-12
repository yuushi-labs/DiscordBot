"""サーバー構成（チャンネル・ロール・権限）のスナップショット保存と設定。

Discord オブジェクトから dict を組み立てるのは Cog 側の責務。ここは保存・取得・
枠（最大 3 つ）の管理・定期自動保存の設定と判定だけを行う（SPEC 9.15）。

この層は `discord` を import しない（Cog と将来の Web ダッシュボードで共有する）。

安全設計の要点:

- 1 ギルドあたり合計 `MAX_SLOTS`（3）件まで。手動（`manual`）は自動（`auto`）で
  押し出さない。自動保存は古い `auto` だけを消して枠を空け、3 枠すべてが手動なら
  保存せず理由を設定状態（`last_skip_reason`）に残す。
- 定期自動保存はギルドごとの明示 opt-in（既定 OFF）。間隔は 6 時間〜720 時間（既定 24 時間）。
- 前回の自動保存と同じ内容（`payload_hash` が一致）なら保存しない（枠を無駄に使わない）。
- ペイロードが `MAX_PAYLOAD_BYTES` を超えたら保存を拒否する（DB と Raspberry Pi を守る）。
- 古い（この拡張より前の）スナップショットも読める。ハッシュ・件数・サイズは
  payload から導出して埋める（既存行は `kind='manual'` として扱う）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services import logging as audit_service
from services.database import Database
from services.timeutil import parse_datetime

logger = logging.getLogger(__name__)

# 1 ギルドあたりの保持枠（手動＋自動の合計）。
MAX_SLOTS = 3
# 定期自動保存の間隔（時間）。下限を設けて、短い間隔での連続保存を防ぐ。
MIN_INTERVAL_HOURS = 6
MAX_INTERVAL_HOURS = 24 * 30
DEFAULT_INTERVAL_HOURS = 24
# 1 スナップショットの payload 上限（JSON の UTF-8 バイト数）。
MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
# payload の形式バージョン（DB のスキーマ版とは別。復元側が形式を判別するために使う）。
SNAPSHOT_SCHEMA_VERSION = 2

KIND_MANUAL = "manual"
KIND_AUTO = "auto"
KIND_LABELS = {KIND_MANUAL: "手動", KIND_AUTO: "自動"}

# 自動保存を見送った理由（`backup_config.last_skip_reason` に保存する）。
SKIP_UNCHANGED = "unchanged"
SKIP_MANUAL_FULL = "manual_full"
SKIP_TOO_LARGE = "too_large"

AUTO_CREATED = "created"
AUTO_UNCHANGED = "unchanged"
AUTO_BLOCKED = "blocked"
AUTO_DISABLED = "disabled"
AUTO_TOO_LARGE = "too_large"

# 「丸ごとバックアップ」の対象外。SPEC・ヘルプ・コマンド応答で同じ文言を使う。
OUT_OF_SCOPE_ITEMS = (
    "メッセージ履歴",
    "メンバーのロール付与",
    "BAN",
    "招待",
    "Webhook",
    "絵文字",
)
OUT_OF_SCOPE_TEXT = "、".join(OUT_OF_SCOPE_ITEMS)


class BackupError(Exception):
    """バックアップ操作の想定内の失敗（Cog がそのまま日本語で案内する）。"""


class BackupLimitReached(BackupError):
    """手動保存で 3 枠が埋まっている。"""


class PayloadTooLarge(BackupError):
    """スナップショットがサイズ上限を超えている。"""


@dataclass(slots=True)
class Backup:
    id: int
    guild_id: int
    created_at: str
    kind: str
    created_by: int | None
    payload_hash: str | None
    schema_version: int | None
    role_count: int | None
    channel_count: int | None
    size_bytes: int | None
    payload: dict[str, Any]

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


@dataclass(slots=True)
class BackupConfig:
    """ギルド単位の定期自動保存の設定（既定は OFF・24 時間）。"""

    guild_id: int
    auto_enabled: bool = False
    interval_hours: int = DEFAULT_INTERVAL_HOURS
    last_auto_at: str | None = None
    last_auto_hash: str | None = None
    last_skip_at: str | None = None
    last_skip_reason: str | None = None
    updated_at: str | None = None
    updated_by: int | None = None

    def last_attempt_at(self) -> datetime | None:
        """前回の自動保存（成功または見送り）のうち新しい時刻。"""
        return _last_attempt_at(self.last_auto_at, self.last_skip_at)

    def next_due_at(self) -> str | None:
        """次に自動保存を試す時刻（ISO 8601）。OFF または未実行なら `None`。"""
        if not self.auto_enabled:
            return None
        base = self.last_attempt_at()
        if base is None:
            return None
        return (base + timedelta(hours=self.interval_hours)).isoformat()


@dataclass(slots=True)
class AutoSaveResult:
    """1 回の自動保存の結果。`status` は `AUTO_*` のいずれか。"""

    status: str
    backup: Backup | None = None
    reason: str | None = None

    @property
    def saved(self) -> bool:
        return self.status == AUTO_CREATED


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _last_attempt_at(*values: Any) -> datetime | None:
    """保存・見送りの時刻のうち、解釈できる最も新しいもの（無ければ `None`）。"""
    parsed = [parse_datetime(value) for value in values]
    return max((moment for moment in parsed if moment is not None), default=None)


def validate_kind(value: Any) -> str:
    kind = str(value or KIND_MANUAL)
    if kind not in (KIND_MANUAL, KIND_AUTO):
        raise ValueError("種別は manual か auto を指定してください。")
    return kind


def validate_interval(value: Any) -> int:
    """自動保存の間隔（時間）を検証して返す。範囲外は `ValueError`。"""
    try:
        hours = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("間隔は時間数の整数で指定してください。") from exc
    if not MIN_INTERVAL_HOURS <= hours <= MAX_INTERVAL_HOURS:
        raise ValueError(f"間隔は {MIN_INTERVAL_HOURS}〜{MAX_INTERVAL_HOURS} 時間の範囲で指定してください。")
    return hours


def _list_sort_key(item: dict[str, Any]) -> tuple[str, int, Any]:
    """`id`（権限上書きは `target_id`）を持つ要素の並びを固定する。

    権限上書きの要素は `id` ではなく `target_id` を持つため、両方を見る。
    """
    kind = str(item.get("target_type") or "id")
    text = str(item.get("id", item.get("target_id")))
    return (kind, 0, int(text)) if text.isdigit() else (kind, 1, text)


def _has_stable_key(item: Any) -> bool:
    return isinstance(item, dict) and ("id" in item or "target_id" in item)


def _normalize(value: Any) -> Any:
    """ハッシュ用に、辞書のキー順と `id` を持つ配列の順を固定する。

    Discord が同じ構成を違う順序で返しても、同じハッシュになるようにする。
    位置（`position`）は各要素に入っているので、配列の並びは判定に使わない。
    """
    if isinstance(value, dict):
        return {key: _normalize(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        items = [_normalize(item) for item in value]
        if items and all(_has_stable_key(item) for item in items):
            items.sort(key=_list_sort_key)
        return items
    return value


def canonical_json(payload: dict[str, Any]) -> str:
    """ハッシュと保存の基準になる決定的な JSON 文字列（キー・ID 配列の順を固定）。"""
    return json.dumps(_normalize(payload), ensure_ascii=False, separators=(",", ":"), default=str)


def payload_hash(payload: dict[str, Any]) -> str:
    """payload の SHA-256（16 進）。同じ構成なら並び順が違っても同じ値になる。"""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def payload_size(payload: dict[str, Any]) -> int:
    """payload の UTF-8 バイト数（保存する JSON 文字列の長さ）。"""
    return len(canonical_json(payload).encode("utf-8"))


def _count_items(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    return len(value) if isinstance(value, list) else 0


def _prepare(payload: dict[str, Any]) -> tuple[str, str, int, int, int]:
    """保存する JSON 文字列・ハッシュ・サイズ・件数をまとめて作る。"""
    if not isinstance(payload, dict):
        raise ValueError("スナップショットの payload は dict で渡してください。")
    text = canonical_json(payload)
    size = len(text.encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        raise PayloadTooLarge(
            f"スナップショットがサイズ上限（{MAX_PAYLOAD_BYTES // (1024 * 1024)}MB）を超えています"
            f"（{size / 1024:.0f}KB）。チャンネル・ロールが多いサーバーでは保存できません。"
        )
    return (
        text,
        hashlib.sha256(text.encode("utf-8")).hexdigest(),
        size,
        _count_items(payload, "roles"),
        _count_items(payload, "channels"),
    )


def _get(row: Any, name: str, default: Any = None) -> Any:
    try:
        return row[name]
    except (IndexError, KeyError):
        return default


def _row_kind(row: Any) -> str:
    return str(_get(row, "kind") or KIND_MANUAL)


def _row(row: Any) -> Backup:
    raw = _get(row, "payload")
    payload: dict[str, Any] = {}
    parsed = False
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        loaded = None
    if isinstance(loaded, dict):
        payload = loaded
        parsed = True
    stored_hash = _get(row, "payload_hash")
    role_count = _get(row, "role_count")
    channel_count = _get(row, "channel_count")
    size_bytes = _get(row, "size_bytes")
    if parsed:
        # 拡張前の行でも一覧・詳細で件数を出せるよう、payload から導出して補う。
        role_count = int(role_count) if role_count is not None else _count_items(payload, "roles")
        channel_count = int(channel_count) if channel_count is not None else _count_items(payload, "channels")
        if size_bytes is None:
            size_bytes = len(str(raw).encode("utf-8"))
    return Backup(
        id=int(_get(row, "id", 0)),
        guild_id=int(_get(row, "guild_id", 0)),
        created_at=str(_get(row, "created_at", "")),
        kind=_row_kind(row),
        created_by=_get(row, "created_by"),
        payload_hash=str(stored_hash) if stored_hash else (payload_hash(payload) if parsed else None),
        schema_version=_get(row, "schema_version"),
        role_count=role_count,
        channel_count=channel_count,
        size_bytes=size_bytes,
        payload=payload,
    )


def _config_from_row(row: Any | None, guild_id: int) -> BackupConfig:
    if row is None:
        return BackupConfig(guild_id=guild_id)
    return BackupConfig(
        guild_id=int(_get(row, "guild_id", guild_id)),
        auto_enabled=bool(_get(row, "auto_enabled", 0)),
        interval_hours=int(_get(row, "interval_hours", DEFAULT_INTERVAL_HOURS) or DEFAULT_INTERVAL_HOURS),
        last_auto_at=_get(row, "last_auto_at"),
        last_auto_hash=_get(row, "last_auto_hash"),
        last_skip_at=_get(row, "last_skip_at"),
        last_skip_reason=_get(row, "last_skip_reason"),
        updated_at=_get(row, "updated_at"),
        updated_by=_get(row, "updated_by"),
    )


async def _fetch_rows(conn: Any, guild_id: int) -> list[Any]:
    cursor = await conn.execute(
        "SELECT * FROM backups WHERE guild_id = ? ORDER BY created_at DESC, id DESC",
        (guild_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return rows


def _latest_auto_hash(rows: list[Any]) -> str | None:
    for row in rows:
        if _row_kind(row) != KIND_AUTO:
            continue
        stored = _get(row, "payload_hash")
        if stored:
            return str(stored)
        parsed = _row(row)
        if parsed.payload_hash:
            return parsed.payload_hash
    return None


async def _update_config_fields(conn: Any, guild_id: int, **fields: Any) -> None:
    """`backup_config` の指定列だけを更新する（行が無ければ何もしない）。"""
    if not fields:
        return
    columns = ", ".join(f"{name} = ?" for name in fields)
    await conn.execute(
        f"UPDATE backup_config SET {columns} WHERE guild_id = ?",  # noqa: S608 - 列名は固定の呼び出し側のみ
        (*fields.values(), guild_id),
    )


async def _prune_old_autos(conn: Any, guild_id: int, rows: list[Any]) -> None:
    """自動保存のために、古い `auto` だけを消して枠を空ける（手動は絶対に消さない）。

    旧バージョンで 3 件を超える行が残っているギルドでも、合計が `MAX_SLOTS` に
    収まるまで古い `auto` から消す。`auto` を全部消しても収まらない場合（手動が
    3 件以上）は、呼び出し側が先に見送っている。
    """
    autos = [row for row in rows if _row_kind(row) == KIND_AUTO]
    remove_count = max(0, len(rows) + 1 - MAX_SLOTS)
    for row in list(reversed(autos))[:remove_count]:
        await conn.execute("DELETE FROM backups WHERE id = ? AND guild_id = ?", (int(row["id"]), guild_id))


async def create_snapshot(
    db: Database,
    *,
    guild_id: int,
    payload: dict[str, Any],
    kind: str = KIND_MANUAL,
    created_by: int | None = None,
) -> Backup:
    """スナップショットを保存する。

    手動保存で 3 枠が埋まっていれば `BackupLimitReached`、サイズ超過なら
    `PayloadTooLarge` を送出する。自動保存は `create_auto_snapshot()` を使う。
    """
    kind = validate_kind(kind)
    text, digest, size, role_count, channel_count = _prepare(payload)
    created_at = _iso(_now())
    async with db.transaction() as conn:
        rows = await _fetch_rows(conn, guild_id)
        if kind == KIND_MANUAL and len(rows) >= MAX_SLOTS:
            raise BackupLimitReached(
                f"バックアップは最大 {MAX_SLOTS} つまでです（現在 {len(rows)} 件）。"
                "`/backup list` で確認し、`/backup delete <id>` で不要なバックアップを"
                "削除してからやり直してください。"
            )
        if kind == KIND_AUTO:
            autos = [row for row in rows if _row_kind(row) == KIND_AUTO]
            if len(rows) - len(autos) >= MAX_SLOTS:
                raise BackupLimitReached("手動のバックアップで枠が埋まっているため、自動保存できません。")
            await _prune_old_autos(conn, guild_id, rows)
        cursor = await conn.execute(
            """
            INSERT INTO backups (
                guild_id, created_at, payload, kind, created_by,
                payload_hash, schema_version, role_count, channel_count, size_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                created_at,
                text,
                kind,
                created_by,
                digest,
                SNAPSHOT_SCHEMA_VERSION,
                role_count,
                channel_count,
                size,
            ),
        )
        backup_id = int(cursor.lastrowid or 0)
        await cursor.close()
    return Backup(
        id=backup_id,
        guild_id=guild_id,
        created_at=created_at,
        kind=kind,
        created_by=created_by,
        payload_hash=digest,
        schema_version=SNAPSHOT_SCHEMA_VERSION,
        role_count=role_count,
        channel_count=channel_count,
        size_bytes=size,
        payload=payload,
    )


async def create_auto_snapshot(
    db: Database,
    *,
    guild_id: int,
    payload: dict[str, Any],
    now: datetime | None = None,
) -> AutoSaveResult:
    """定期自動保存の 1 回分。設定が OFF なら何もせず `AUTO_DISABLED` を返す。

    - 前回の自動保存と同じハッシュなら保存しない（`AUTO_UNCHANGED`）。
    - 3 枠すべて手動なら保存せず、理由を `last_skip_reason` に残す（`AUTO_BLOCKED`）。
    - それ以外は古い `auto` だけを消して 1 枠空け、保存する（`AUTO_CREATED`）。
    """
    moment = parse_datetime(now) or _now()
    created_at = _iso(moment)

    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM backup_config WHERE guild_id = ?", (guild_id,))
        config_row = await cursor.fetchone()
        await cursor.close()
        config = _config_from_row(config_row, guild_id)
        # サイズ判定より先に設定を確認する（OFF にされたギルドの状態を書き換えない）。
        if not config.auto_enabled:
            return AutoSaveResult(AUTO_DISABLED, reason="定期自動保存は OFF です。")
        try:
            text, digest, size, role_count, channel_count = _prepare(payload)
        except PayloadTooLarge as exc:
            await _update_config_fields(conn, guild_id, last_skip_at=created_at, last_skip_reason=SKIP_TOO_LARGE)
            return AutoSaveResult(AUTO_TOO_LARGE, reason=str(exc))

        rows = await _fetch_rows(conn, guild_id)
        # 残っている自動バックアップのハッシュだけを比べる。全自動分が削除されたあとに
        # 設定の古いハッシュを使うと、同じ内容のまま二度と保存されなくなる。
        previous_hash = _latest_auto_hash(rows)
        if previous_hash and previous_hash == digest:
            # 保存はしないが「確認した時刻」は残す（毎時の再確認と再通知を防ぐ）。
            await _update_config_fields(
                conn,
                guild_id,
                last_auto_at=created_at,
                last_auto_hash=digest,
                last_skip_at=created_at,
                last_skip_reason=SKIP_UNCHANGED,
            )
            return AutoSaveResult(AUTO_UNCHANGED, reason="前回の自動保存から変更がないため、保存を見送りました。")

        autos = [row for row in rows if _row_kind(row) == KIND_AUTO]
        if len(rows) - len(autos) >= MAX_SLOTS:
            await _update_config_fields(conn, guild_id, last_skip_at=created_at, last_skip_reason=SKIP_MANUAL_FULL)
            return AutoSaveResult(
                AUTO_BLOCKED,
                reason=(
                    f"手動のバックアップで {MAX_SLOTS} 枠が埋まっているため、自動保存を見送りました。"
                    "`/backup delete <id>` で枠を空けると再開します。"
                ),
            )

        await _prune_old_autos(conn, guild_id, rows)

        cursor = await conn.execute(
            """
            INSERT INTO backups (
                guild_id, created_at, payload, kind, created_by,
                payload_hash, schema_version, role_count, channel_count, size_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                created_at,
                text,
                KIND_AUTO,
                None,
                digest,
                SNAPSHOT_SCHEMA_VERSION,
                role_count,
                channel_count,
                size,
            ),
        )
        backup_id = int(cursor.lastrowid or 0)
        await cursor.close()
        await _update_config_fields(
            conn,
            guild_id,
            last_auto_at=created_at,
            last_auto_hash=digest,
            last_skip_at=None,
            last_skip_reason=None,
        )

    return AutoSaveResult(
        AUTO_CREATED,
        backup=Backup(
            id=backup_id,
            guild_id=guild_id,
            created_at=created_at,
            kind=KIND_AUTO,
            created_by=None,
            payload_hash=digest,
            schema_version=SNAPSHOT_SCHEMA_VERSION,
            role_count=role_count,
            channel_count=channel_count,
            size_bytes=size,
            payload=payload,
        ),
    )


async def latest(db: Database, guild_id: int, *, kind: str | None = None) -> Backup | None:
    kind = validate_kind(kind) if kind is not None else None
    if kind is None:
        sql = "SELECT * FROM backups WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT 1"
        params: tuple[Any, ...] = (guild_id,)
    else:
        sql = "SELECT * FROM backups WHERE guild_id = ? AND kind = ? ORDER BY created_at DESC, id DESC LIMIT 1"
        params = (guild_id, kind)
    cursor = await db.conn.execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def get_snapshot(db: Database, guild_id: int, backup_id: int) -> Backup | None:
    cursor = await db.conn.execute(
        "SELECT * FROM backups WHERE guild_id = ? AND id = ?",
        (guild_id, int(backup_id)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def list_snapshots(db: Database, guild_id: int, *, limit: int = MAX_SLOTS, offset: int = 0) -> list[Backup]:
    cursor = await db.conn.execute(
        "SELECT * FROM backups WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (guild_id, max(1, int(limit)), max(0, int(offset))),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def delete_snapshot(db: Database, guild_id: int, backup_id: int) -> Backup | None:
    """指定 ID のスナップショットを削除して、削除した内容を返す（他ギルドは消さない）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM backups WHERE guild_id = ? AND id = ?",
            (guild_id, int(backup_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        await conn.execute("DELETE FROM backups WHERE guild_id = ? AND id = ?", (guild_id, int(backup_id)))
    return _row(row)


async def count_snapshots(db: Database, guild_id: int) -> int:
    cursor = await db.conn.execute("SELECT COUNT(*) AS count FROM backups WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["count"]) if row else 0


async def slot_counts(db: Database, guild_id: int) -> tuple[int, int]:
    """`(手動の件数, 自動の件数)` を返す。"""
    cursor = await db.conn.execute(
        "SELECT kind, COUNT(*) AS count FROM backups WHERE guild_id = ? GROUP BY kind",
        (guild_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    counts = {str(row["kind"]): int(row["count"]) for row in rows}
    manual = counts.get(KIND_MANUAL, 0)
    auto = counts.get(KIND_AUTO, 0)
    return manual, auto


# --------------------------------------------------------------------------- #
# 監査記録（詳細監査ログが ON のギルドだけ）
# --------------------------------------------------------------------------- #
async def record_audit(
    db: Database,
    guild_id: int,
    event_type: str,
    *,
    actor_id: int | None = None,
    actor_name: str | None = None,
    detail: dict[str, Any] | None = None,
) -> audit_service.LoggingConfig | None:
    """監査イベントを 1 件記録する。記録したときは設定を返す（OFF なら `None`）。

    Cog の再読み込みで参照が古くならないよう、作成の記録はこの層に置き、
    `/backup create` と `/setup` ダッシュボードの両方から同じ関数を呼ぶ。
    """
    try:
        config = await audit_service.get_config(db, guild_id)
        if not config.enabled:
            return None
        event_id = await audit_service.record_event(
            db,
            config,
            audit_service.LogEvent(
                event_type=event_type,
                actor_id=actor_id,
                actor_name=actor_name,
                detail=detail or {},
            ),
        )
        # 書き込みの直前に OFF・送信先未設定へ変わっていたら記録されていない。設定を返さない。
        return config if event_id is not None else None
    except Exception:
        logger.exception("バックアップ操作を監査記録に残せませんでした guild=%s type=%s", guild_id, event_type)
        return None


async def record_created(
    db: Database,
    guild_id: int,
    backup: Backup,
    *,
    actor_id: int | None,
    actor_name: str | None,
) -> audit_service.LoggingConfig | None:
    """手動バックアップの作成を監査記録に残す（`/backup create` と `/setup` の共通経路）。"""
    return await record_audit(
        db,
        guild_id,
        "backup_create",
        actor_id=actor_id,
        actor_name=actor_name,
        detail={
            "backup_id": backup.id,
            "kind": backup.kind,
            "roles": backup.role_count,
            "channels": backup.channel_count,
            "size": backup.size_bytes,
        },
    )


# --------------------------------------------------------------------------- #
# 定期自動保存の設定
# --------------------------------------------------------------------------- #
async def get_config(db: Database, guild_id: int) -> BackupConfig:
    """設定を返す（未保存なら既定値。書き込みはしない）。"""
    cursor = await db.conn.execute("SELECT * FROM backup_config WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return _config_from_row(row, guild_id)


def describe_change(key: str, values: dict[str, Any]) -> str:
    """設定変更の 1 項目を日本語にする（監査記録用）。"""
    before, after = values.get("before"), values.get("after")
    if key == "auto_enabled":
        return f"定期自動保存: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}"
    if key == "interval_hours":
        return f"自動保存の間隔: {before} 時間 → {after} 時間"
    return f"{key}: {before} → {after}"


async def save_config(
    db: Database,
    guild_id: int,
    *,
    auto_enabled: bool | None = None,
    interval_hours: int | None = None,
    updated_by: int | None = None,
) -> tuple[BackupConfig, dict[str, dict[str, Any]]]:
    """定期自動保存の設定を保存する。戻り値は `(最新の設定, 変更点)`。

    変更が無ければ書き込まず、`変更点` は空 dict。
    """
    hours: int | None = None
    if interval_hours is not None:
        hours = validate_interval(interval_hours)
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM backup_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        current = _config_from_row(row, guild_id)
        changes: dict[str, dict[str, Any]] = {}
        if auto_enabled is not None and bool(auto_enabled) != current.auto_enabled:
            changes["auto_enabled"] = {"before": current.auto_enabled, "after": bool(auto_enabled)}
        if hours is not None and hours != current.interval_hours:
            changes["interval_hours"] = {"before": current.interval_hours, "after": hours}
        if not changes:
            return current, {}
        updated_at = _iso(_now())
        enabled = changes.get("auto_enabled", {}).get("after", current.auto_enabled)
        interval = changes.get("interval_hours", {}).get("after", current.interval_hours)
        await conn.execute(
            """
            INSERT INTO backup_config (guild_id, auto_enabled, interval_hours, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                auto_enabled = excluded.auto_enabled,
                interval_hours = excluded.interval_hours,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (guild_id, 1 if enabled else 0, interval, updated_at, updated_by),
        )
    current.auto_enabled = bool(enabled)
    current.interval_hours = int(interval)
    current.updated_at = updated_at
    current.updated_by = updated_by
    return current, changes


async def due_guilds(db: Database, *, now: datetime | None = None) -> list[int]:
    """自動保存の期限が来たギルド ID を返す（OFF のギルドは含めない）。

    前回の保存（`last_auto_at`）と前回の見送り（`last_skip_at`）のどちらか新しい方から
    `interval_hours` を過ぎたギルドを対象にする。見送り直後に毎時再試行・再通知しない。
    """
    moment = parse_datetime(now) or _now()
    cursor = await db.conn.execute("SELECT * FROM backup_config WHERE auto_enabled = 1")
    rows = await cursor.fetchall()
    await cursor.close()
    due: list[int] = []
    for row in rows:
        config = _config_from_row(row, int(row["guild_id"]))
        last = config.last_attempt_at()
        if last is None or last + timedelta(hours=config.interval_hours) <= moment:
            due.append(config.guild_id)
    return due
