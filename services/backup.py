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
- 第 2 段階の「ドライラン差分表示」（`build_preview()`）は完全な純粋関数で、
  DB・Discord・ファイルへは読み書きとも一切触れない（SPEC 9.15 の 7）。
- 第 3 段階の「安全モード復元」も同じ `build_preview()` が計算した **復元プラン**
  （`BackupPreview.plan`）に従って実行する。プレビューと実行が同じ計算を共有するので、
  「表示した差分」と「実際に変わる内容」がずれない（危険権限の剥離・階層スキップを含む）。
  実行（Discord API の呼び出し）は Cog 側にあり、この層は「何をどう変えるか」だけを持つ。
- 復元で新しく作ったロール・チャンネルは Discord 側の ID が変わるため、
  `backup_restore_links`（ギルド・バックアップ・種別・バックアップ上の ID → 実際の ID）に
  対応を残す。再実行ではこの対応で同じ項目を「既存」として扱い、二重作成しない（冪等）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services import logging as audit_service
from services import role_validation, tuning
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
    # `isdigit()` は `²` のような `int()` で変換できない文字も通すため、十進数字だけを受け付ける。
    # 4300 桁を超える数字は `int()` が ValueError になるので、文字列の側に回す（並べ替えを止めない）。
    if text.isdecimal():
        try:
            return (kind, 0, int(text))
        except ValueError:
            pass
    return (kind, 1, text)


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
        backup_id = int(row["id"])
        # 消したバックアップの対応（リンク）は残さない（行が増え続けないように）。
        await conn.execute(
            "DELETE FROM backup_restore_links WHERE guild_id = ? AND backup_id = ?", (guild_id, backup_id)
        )
        await conn.execute("DELETE FROM backups WHERE id = ? AND guild_id = ?", (backup_id, guild_id))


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
    """指定 ID のスナップショット（他ギルド・範囲外の ID は `None`）。"""
    wanted = _snowflake_id(backup_id)
    if wanted is None:
        return None
    cursor = await db.conn.execute(
        "SELECT * FROM backups WHERE guild_id = ? AND id = ?",
        (guild_id, wanted),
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
    """指定 ID のスナップショットを削除して、削除した内容を返す（他ギルドは消さない）。

    復元で作った項目の対応（`backup_restore_links`）も一緒に消す（バックアップがなくなれば
    もう参照しないため、行を残さない）。
    """
    wanted = _snowflake_id(backup_id)
    if wanted is None:
        return None
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM backups WHERE guild_id = ? AND id = ?",
            (guild_id, wanted),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        await conn.execute("DELETE FROM backup_restore_links WHERE guild_id = ? AND backup_id = ?", (guild_id, wanted))
        await conn.execute("DELETE FROM backups WHERE guild_id = ? AND id = ?", (guild_id, wanted))
    return _row(row)


# --------------------------------------------------------------------------- #
# 復元で作った項目の対応（冪等な再実行のためのリンク）
# --------------------------------------------------------------------------- #
# 復元で新しく作ったロール・チャンネルは Discord 側の ID がバックアップと変わる。
# 「どのバックアップのどの ID を、実際のどの ID として作ったか」を残しておき、
# 再実行では同じ項目を「既存」として更新する（同じ名前で二重に作らない）。
RESTORE_LINK_ROLE = "role"
RESTORE_LINK_CHANNEL = "channel"
RESTORE_LINK_KINDS = (RESTORE_LINK_ROLE, RESTORE_LINK_CHANNEL)


def validate_link_kind(value: Any) -> str:
    kind = str(value or "")
    if kind not in RESTORE_LINK_KINDS:
        raise ValueError("リンクの種別は role か channel を指定してください。")
    return kind


async def get_restore_links(db: Database, guild_id: int, backup_id: int) -> dict[tuple[str, int], int]:
    """このバックアップの復元で作った項目の対応を返す（未作成のバックアップは空）。

    ID が読めない行は無視する（壊れた行で復元を止めない。リンクがなければ「未作成」と
    みなして作り直す側に倒れる）。
    """
    wanted = _snowflake_id(backup_id)
    if wanted is None:
        return {}
    cursor = await db.conn.execute(
        "SELECT kind, backup_target_id, live_id FROM backup_restore_links WHERE guild_id = ? AND backup_id = ?",
        (guild_id, wanted),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    links: dict[tuple[str, int], int] = {}
    for row in rows:
        kind = str(_get(row, "kind", ""))
        target = _snowflake_id(_get(row, "backup_target_id"))
        live = _snowflake_id(_get(row, "live_id"))
        if kind in RESTORE_LINK_KINDS and target is not None and live is not None:
            links[(kind, target)] = live
    return links


async def add_restore_link(
    db: Database,
    guild_id: int,
    backup_id: int,
    *,
    kind: str,
    backup_target_id: int,
    live_id: int,
) -> None:
    """復元で作った 1 件の対応を保存する（同じキーは上書き）。

    作成に成功した直後に 1 件ずつ呼ぶ。途中で止まっても、作った分の対応が残って
    再実行で二重に作らないようにするため。
    """
    wanted_backup = _snowflake_id(backup_id)
    wanted_target = _snowflake_id(backup_target_id)
    wanted_live = _snowflake_id(live_id)
    if wanted_backup is None or wanted_target is None or wanted_live is None:
        raise ValueError("リンクの ID が不正です。")
    kind = validate_link_kind(kind)
    async with db.transaction() as conn:
        # 回転・削除でバックアップが消えていたら保存しない（誰も読めない行を残さない）。
        cursor = await conn.execute(
            """
            INSERT INTO backup_restore_links (guild_id, backup_id, kind, backup_target_id, live_id, created_at)
            SELECT ?, ?, ?, ?, ?, ?
            WHERE EXISTS (SELECT 1 FROM backups WHERE guild_id = ? AND id = ?)
            ON CONFLICT(guild_id, backup_id, kind, backup_target_id) DO UPDATE SET
                live_id = excluded.live_id,
                created_at = excluded.created_at
            """,
            (
                guild_id,
                wanted_backup,
                kind,
                wanted_target,
                wanted_live,
                _iso(_now()),
                guild_id,
                wanted_backup,
            ),
        )
        saved = int(cursor.rowcount or 0)
        await cursor.close()
        if saved == 0:
            # 保存されなかった（バックアップが消えた）ことを呼び出し側に伝え、作成を取り消させる。
            raise BackupError("バックアップが削除されたため、復元した項目の対応を記録できませんでした。")


async def clear_restore_links(db: Database, guild_id: int, backup_id: int) -> int:
    """このバックアップの対応をすべて消す（消した件数を返す）。"""
    wanted = _snowflake_id(backup_id)
    if wanted is None:
        return 0
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "DELETE FROM backup_restore_links WHERE guild_id = ? AND backup_id = ?", (guild_id, wanted)
        )
        removed = int(cursor.rowcount or 0)
        await cursor.close()
    return removed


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
    """設定を返す（未保存なら既定値。書き込みはしない）。

    自動保存の判定に使うため `db.read()` で読む（未 commit の値を見ない）。
    """
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM backup_config WHERE guild_id = ?", (guild_id,))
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
    # どのギルドを保存するかの判断に使うため、書き込みと排他して読む。
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM backup_config WHERE auto_enabled = 1")
        rows = await cursor.fetchall()
        await cursor.close()
    due: list[int] = []
    for row in rows:
        config = _config_from_row(row, int(row["guild_id"]))
        last = config.last_attempt_at()
        if last is None or last + timedelta(hours=config.interval_hours) <= moment:
            due.append(config.guild_id)
    return due


# --------------------------------------------------------------------------- #
# 復元プレビュー（第 2 段階・ドライラン差分表示）
# --------------------------------------------------------------------------- #
# 「安全モード復元」で何が起きるかを、Discord サーバーにも DB にも触らずに計算する。
# ここに置くのは純粋関数だけで、`Database`・`discord`・ファイル・ネットワークを
# 使わない（`build_preview()` は同期関数で、I/O を一切しない）。
#
# 差分表示には秘密値を出さない。チャンネルのトピック本文・Webhook URL・トークンなどは
# 比較にだけ使い、「変更あり」とだけ表示する（`_channel_changes()`）。

PREVIEW_KIND_ROLE = "role"
PREVIEW_KIND_CATEGORY = "category"
PREVIEW_KIND_CHANNEL = "channel"

PREVIEW_KIND_LABELS = {
    PREVIEW_KIND_ROLE: "ロール",
    PREVIEW_KIND_CATEGORY: "カテゴリ",
    PREVIEW_KIND_CHANNEL: "チャンネル",
}

# スキップ理由（Embed・テスト・SPEC で同じ文言を使う）。
SKIP_MANAGED = "managed"
SKIP_BOT_HIERARCHY = "bot_hierarchy"
SKIP_ACTOR_HIERARCHY = "actor_hierarchy"
SKIP_EVERYONE_ESCALATION = "everyone_escalation"
SKIP_MEMBER_OVERWRITE = "member_overwrite"
SKIP_MEMBER_VIEW_DENY = "member_view_deny"
SKIP_TYPE_MISMATCH = "type_mismatch"
SKIP_ROLE_UNAVAILABLE = "role_unavailable"
SKIP_POSITION = "position_unreachable"

SKIP_REASON_LABELS = {
    SKIP_MANAGED: "Bot 管理・連携ロールのため復元しません",
    SKIP_BOT_HIERARCHY: "Bot の最上位ロール以上にあるため変更しません",
    SKIP_ACTOR_HIERARCHY: "実行者より上のロールのため変更しません",
    SKIP_EVERYONE_ESCALATION: "@everyone の権限を強める変更のため見送ります",
    SKIP_MEMBER_OVERWRITE: "メンバー個別の権限上書きは復元対象外です",
    SKIP_MEMBER_VIEW_DENY: "メンバー個別の閲覧拒否を復元できないため作成しません（必要なら手動で作成してください）",
    SKIP_TYPE_MISMATCH: "チャンネルの種別が違うため復元しません",
    SKIP_ROLE_UNAVAILABLE: "復元されないロールの権限上書きは見送ります",
    SKIP_POSITION: "位置が Bot の最上位ロール以上になるため移動しません",
}

EVERYONE_NAME = "@everyone"
CHANNEL_TYPE_CATEGORY = "category"
CHANNEL_TYPE_TEXT = "text"


def channel_types_match(left: Any, right: Any) -> bool:
    """チャンネル種別が実質同じか（メディアは discord.py 2.6 未満でフォーラムとして作る）。"""
    if left == right:
        return True
    return {str(left), str(right)} == {"media", "forum"}


# 実行者が閲覧できない（または判定できない）チャンネルは名前を伏せる。
MASKED_CHANNEL_NAME = "非公開チャンネル"

# 安全モード復元の前提（プレビューの注記にそのまま出す）。
PREVIEW_NOTES = (
    "安全モード復元は、不足しているロール・カテゴリ・チャンネルを作り、ID が一致する既存のものを更新します。"
    "既存のロール・チャンネルは削除しません。",
    "権限上書きはバックアップにある分だけを作成・更新し、現在あってバックアップに無い上書きは削除しません。",
    "危険権限（管理者・ロール/チャンネル管理・BAN など）は付与せず剥離します。必要ならオーナーが手動で付与してください。",
    "このプレビューはサーバーにも DB にも何も書き込みません。",
)

PREVIEW_STRIP_NOTICE = "安全モード復元時は自動で剥離されます（必要ならオーナーが手動で付与）"
# 旧形式（payload 形式 v1）で比較できない項目の案内。
PREVIEW_LEGACY_NOTICE = (
    "旧形式（v1）のバックアップは managed・チャンネルの詳細項目などが保存されていないため、"
    "それらの比較と剥離は行いません（比較できる項目だけを表示します）。"
)
# カテゴリの権限を変えると、そのカテゴリと同期している子チャンネルの見え方も変わる。
CATEGORY_SYNC_NOTICE = (
    "カテゴリの権限上書きを変更するため、そのカテゴリと同期しているチャンネル"
    "（バックアップに無い、あとから作られたものを含む）の閲覧権限も変わる可能性があります。"
)
# 閲覧権限の無いチャンネルの名前を伏せたときの案内。
PREVIEW_HIDDEN_NOTICE = (
    "実行した人が閲覧できないチャンネルは、名前を「非公開チャンネル」と表示します（件数と種類はそのまま出します）。"
)


class PreviewGuildMismatch(BackupError):
    """別のギルドのバックアップを指定した（プレビューは同一ギルド限定）。"""


@dataclass(frozen=True, slots=True)
class PreviewItem:
    """差分の対象 1 件（ロール・カテゴリ・チャンネル）。"""

    kind: str
    id: int
    name: str

    @property
    def kind_label(self) -> str:
        return PREVIEW_KIND_LABELS.get(self.kind, self.kind)


@dataclass(frozen=True, slots=True)
class PreviewChange:
    """ID が一致する既存の項目と差分がある 1 件（何がどう変わるかの要約つき）。"""

    item: PreviewItem
    changes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PreviewSkip:
    """安全側で見送る 1 件（理由つき）。"""

    item: PreviewItem
    reason: str
    detail: str = ""

    @property
    def reason_label(self) -> str:
        return SKIP_REASON_LABELS.get(self.reason, self.reason)


@dataclass(frozen=True, slots=True)
class StrippedPermission:
    """安全モード復元で付与されない危険権限（ロール／チャンネル上書きの allow 側）。"""

    target_kind: str  # "role" / "channel"
    role_id: int | None
    role_name: str
    permissions: tuple[str, ...]
    channel_id: int | None = None
    channel_name: str | None = None


@dataclass(slots=True)
class BackupPreview:
    """1 つのバックアップを安全モードで復元したときの差分（件数と名前の一覧）。"""

    guild_id: int
    schema_version: int | None = None
    creates: list[PreviewItem] = field(default_factory=list)
    updates: list[PreviewChange] = field(default_factory=list)
    unchanged: list[PreviewItem] = field(default_factory=list)
    skips: list[PreviewSkip] = field(default_factory=list)
    stripped: list[StrippedPermission] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # 安全モード復元の実行計画（`build_preview()` が同じ計算から組み立てる）。
    plan: RestorePlan | None = None

    def creates_of(self, kind: str) -> list[PreviewItem]:
        return [item for item in self.creates if item.kind == kind]

    def unchanged_of(self, kind: str) -> list[PreviewItem]:
        return [item for item in self.unchanged if item.kind == kind]

    @property
    def has_changes(self) -> bool:
        return bool(self.creates or self.updates or self.stripped)

    @property
    def stripped_count(self) -> int:
        return sum(len(strip.permissions) for strip in self.stripped)

    def skip_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for skip in self.skips:
            counts[skip.reason] = counts.get(skip.reason, 0) + 1
        return counts


@dataclass(frozen=True, slots=True)
class RestoreRole:
    """復元で作成・更新するロール 1 件（`current_id` が `None` なら作成）。

    値は `build_preview()` が計算した**適用後の値**（危険権限を剥離済み）。
    `None` の項目は「バックアップに保存されていない＝変更しない」を表す。
    """

    backup_id: int
    current_id: int | None
    name: str | None = None
    permissions: int | None = None
    color: int | None = None
    hoist: bool | None = None
    mentionable: bool | None = None
    position: int | None = None

    @property
    def creates(self) -> bool:
        return self.current_id is None


@dataclass(frozen=True, slots=True)
class RestoreOverwrite:
    """復元で適用するチャンネル権限上書き 1 件（ロール向けだけ・適用後の値）。"""

    role_id: int
    allow: int
    deny: int
    # バックアップ上のロール ID（読み替え先が削除されていても作り直したロールを引くため）。
    role_backup_id: int | None = None


@dataclass(frozen=True, slots=True)
class RestoreChannel:
    """復元で作成・更新するカテゴリ・チャンネル 1 件（`current_id` が `None` なら作成）。

    `topic_known` / `category_known` は「バックアップにその項目が保存されていたか」。
    `topic` を空にする・カテゴリから外す、といった「値を消す変更」を実行できるように、
    値が `None` でも保存されていれば適用する（旧形式で未保存の項目には触れない）。
    """

    backup_id: int
    current_id: int | None
    kind: str
    name: str = ""
    category_id: int | None = None
    # 親カテゴリのバックアップ上の ID（復元で新しく作ったカテゴリを引くため）。
    category_backup_id: int | None = None
    category_known: bool = False
    position: int | None = None
    topic: str | None = None
    topic_known: bool = False
    slowmode_delay: int | None = None
    nsfw: bool | None = None
    bitrate: int | None = None
    user_limit: int | None = None
    overwrites: tuple[RestoreOverwrite, ...] = ()

    @property
    def creates(self) -> bool:
        return self.current_id is None


@dataclass(slots=True)
class RestorePlan:
    """安全モード復元の実行計画（`build_preview()` と同じ計算から作る）。

    実行順は ロール → カテゴリ → チャンネル → 権限上書き → 位置調整（SPEC 9.15）。
    1 件でも失敗したら他を続け、再実行では `backup_restore_links` で作成済みの項目を
    既存として扱う（同じものを作り直さない）。
    """

    guild_id: int
    roles: list[RestoreRole] = field(default_factory=list)
    categories: list[RestoreChannel] = field(default_factory=list)
    channels: list[RestoreChannel] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.roles or self.categories or self.channels)

    @property
    def role_creates(self) -> list[RestoreRole]:
        return [item for item in self.roles if item.creates]

    @property
    def role_updates(self) -> list[RestoreRole]:
        return [item for item in self.roles if not item.creates]

    def channel_items(self) -> list[RestoreChannel]:
        return [*self.categories, *self.channels]

    @property
    def channel_creates(self) -> list[RestoreChannel]:
        return [item for item in self.channel_items() if item.creates]

    @property
    def channel_updates(self) -> list[RestoreChannel]:
        return [item for item in self.channel_items() if not item.creates]

    @property
    def overwrite_count(self) -> int:
        return sum(len(item.overwrites) for item in self.channel_items())

    @property
    def category_overwrite_updates(self) -> int:
        """既存カテゴリの権限上書きを変える件数（同期している子チャンネルに影響しうる）。"""
        return sum(1 for item in self.categories if item.overwrites and not item.creates)


def _to_int(value: Any) -> int | None:
    """整数として読める値だけを int にする（bool・小数・文字列の数値は許す）。"""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    return None


def _to_text(value: Any) -> str | None:
    return None if value is None else str(value)


@dataclass(slots=True)
class _State:
    """payload を正規化したギルド構成（`id` を持つ要素だけを残す）。"""

    guild_id: int | None
    roles: list[dict[str, Any]]
    channels: list[dict[str, Any]]
    legacy: bool


_ROLE_INT_FIELDS = ("position", "permissions", "color")
_ROLE_BOOL_FIELDS = ("hoist", "mentionable", "managed")
_CHANNEL_INT_FIELDS = ("position", "slowmode_delay", "bitrate", "user_limit")
# 旧形式で欠けていると「比較できない」項目（欠けていれば比較しない）。
_CHANNEL_DETAIL_FIELDS = ("topic", "slowmode_delay", "nsfw", "bitrate", "user_limit", "overwrites")


def _normalize_role(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    role_id = _to_int(raw.get("id"))
    if role_id is None:
        return None
    # `origin_id` はバックアップ上の ID。復元で作った項目は実際の ID が変わるため、
    # リンク（`backup_restore_links`）で `id` を読み替えても元の ID を失わないようにする。
    item: dict[str, Any] = {"id": role_id, "origin_id": role_id}
    name = _to_text(raw.get("name"))
    if name is not None:
        item["name"] = name
    for key in _ROLE_INT_FIELDS:
        if key in raw:
            value = _to_int(raw.get(key))
            if value is not None:
                item[key] = value
    for key in _ROLE_BOOL_FIELDS:
        if key in raw:
            value = _to_bool(raw.get(key))
            if value is not None:
                item[key] = value
    return item


def _normalize_overwrites(raw: Any) -> dict[tuple[str, int], dict[str, int]] | None:
    """権限上書きを `{(種別, 対象 ID): {"allow": .., "deny": ..}}` にする（壊れていれば None）。"""
    if raw is None:
        return {}
    if not isinstance(raw, list):
        return None
    result: dict[tuple[str, int], dict[str, int]] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        target_id = _to_int(entry.get("target_id"))
        if target_id is None:
            continue
        target_type = str(entry.get("target_type") or "").strip().lower()
        result[(target_type, target_id)] = {
            "allow": _to_int(entry.get("allow")) or 0,
            "deny": _to_int(entry.get("deny")) or 0,
        }
    return result


def _normalize_channel(raw: Any) -> tuple[dict[str, Any] | None, bool]:
    """`(正規化したチャンネル, 権限上書きが読めなかったか)` を返す。"""
    if not isinstance(raw, dict):
        return None, False
    channel_id = _to_int(raw.get("id"))
    if channel_id is None:
        return None, False
    item: dict[str, Any] = {"id": channel_id, "origin_id": channel_id}
    name = _to_text(raw.get("name"))
    if name is not None:
        item["name"] = name
    channel_type = _to_text(raw.get("type"))
    if channel_type is not None:
        item["type"] = channel_type
    if "topic" in raw:
        # 本文は表示に使わない（比較だけ）。秘密値が入りうるため保持はするが、外へ出さない。
        item["topic"] = _to_text(raw.get("topic"))
    if "category_id" in raw:
        item["category_id"] = _to_int(raw.get("category_id"))
        # 読み替えても失わないよう、バックアップ上の親カテゴリ ID を残す。
        item["category_origin_id"] = item["category_id"]
    for key in _CHANNEL_INT_FIELDS:
        if key in raw:
            item[key] = _to_int(raw.get(key))
    if "nsfw" in raw:
        item["nsfw"] = _to_bool(raw.get("nsfw"))
    broken = False
    if "overwrites" in raw:
        normalized = _normalize_overwrites(raw.get("overwrites"))
        if normalized is None:
            broken = True
        else:
            item["overwrites"] = normalized
    return item, broken


def _normalize_state(payload: Any) -> _State:
    if not isinstance(payload, dict):
        return _State(None, [], [], legacy=True)
    guild = payload.get("guild")
    guild_id = _to_int(guild.get("id")) if isinstance(guild, dict) else None

    roles: list[dict[str, Any]] = []
    legacy = False
    roles_raw = payload.get("roles")
    if isinstance(roles_raw, list):
        for raw in roles_raw:
            role = _normalize_role(raw)
            if role is None:
                legacy = True
                continue
            if "managed" not in role:
                legacy = True
            roles.append(role)
    elif roles_raw is not None:
        legacy = True

    channels: list[dict[str, Any]] = []
    channels_raw = payload.get("channels")
    if isinstance(channels_raw, list):
        for raw in channels_raw:
            channel, broken = _normalize_channel(raw)
            if channel is None:
                legacy = True
                continue
            if broken or any(key not in channel for key in _CHANNEL_DETAIL_FIELDS):
                legacy = True
            channels.append(channel)
    elif channels_raw is not None:
        legacy = True

    return _State(guild_id, roles, channels, legacy)


def _remap_ids(state: _State, links: dict[tuple[str, int], int]) -> _State:
    """バックアップ上の ID を、復元で作った実際の ID に読み替える（冪等のための対応表）。

    `links` は `{("role" | "channel", バックアップ上の ID): 実際の ID}`。
    読み替えても `origin_id` には元の ID を残す（作成した項目をリンクとして記録するため）。
    """
    if not links:
        return state

    def _channel_target(value: Any) -> Any:
        number = _to_int(value)
        return links.get(("channel", number), number) if number is not None else value

    roles: list[dict[str, Any]] = []
    for role in state.roles:
        item = dict(role)
        origin = _to_int(item.get("origin_id")) or int(item["id"])
        item["id"] = links.get(("role", origin), origin)
        roles.append(item)

    channels: list[dict[str, Any]] = []
    for channel in state.channels:
        item = dict(channel)
        origin = _to_int(item.get("origin_id")) or int(item["id"])
        item["id"] = links.get(("channel", origin), origin)
        if item.get("category_id") is not None:
            item["category_id"] = _channel_target(item["category_id"])
        overwrites = item.get("overwrites")
        if isinstance(overwrites, dict):
            remapped: dict[tuple[str, int], dict[str, int]] = {}
            origins: dict[int, int] = {}
            for (kind, target_id), values in overwrites.items():
                new_id = links.get((kind, target_id), target_id) if kind == "role" else target_id
                remapped[(kind, new_id)] = values
                if kind == "role" and new_id != target_id:
                    # 対応先が後から削除されても、元の ID から作り直したロールを引けるようにする。
                    origins[new_id] = target_id
            item["overwrites"] = remapped
            if origins:
                item["overwrite_origins"] = origins
        channels.append(item)
    return _State(state.guild_id, roles, channels, state.legacy)


def _dangerous_mask() -> int:
    """危険権限（`tuning.DANGEROUS_ROLE_PERMISSIONS`）のビット和。"""
    mask = 0
    for name in tuning.DANGEROUS_ROLE_PERMISSIONS:
        mask |= role_validation.PERMISSION_BITS.get(name, 0)
    return mask


DANGEROUS_PERMISSION_MASK = _dangerous_mask()


# 差分の説明に出す権限名。危険権限は `role_validation.PERMISSION_BITS` を唯一の出どころにし、
# ここには「危険ではないが名前を出したい」権限だけを足す（判定には使わない）。
DISPLAY_PERMISSION_BITS: dict[str, int] = {
    **role_validation.PERMISSION_BITS,
    "add_reactions": 1 << 6,
    "priority_speaker": 1 << 8,
    "stream": 1 << 9,
    "view_channel": 1 << 10,
    "send_messages": 1 << 11,
    "embed_links": 1 << 14,
    "attach_files": 1 << 15,
    "read_message_history": 1 << 16,
    "external_emojis": 1 << 18,
    "connect": 1 << 20,
    "speak": 1 << 21,
    "use_voice_activation": 1 << 25,
    "change_nickname": 1 << 26,
    "use_application_commands": 1 << 31,
    "request_to_speak": 1 << 32,
    "create_public_threads": 1 << 35,
    "create_private_threads": 1 << 36,
    "external_stickers": 1 << 37,
    "send_messages_in_threads": 1 << 38,
    "use_embedded_activities": 1 << 39,
    "use_soundboard": 1 << 42,
    "create_events": 1 << 44,
    "send_voice_messages": 1 << 46,
    "send_polls": 1 << 49,
    "use_external_apps": 1 << 50,
}


def permission_names_for_bits(bits: int) -> tuple[list[str], int]:
    """ビット列を既知の権限名と「名前を知らないビットの個数」に分ける。"""
    known = 0
    names: list[str] = []
    for name, bit in sorted(DISPLAY_PERMISSION_BITS.items(), key=lambda pair: pair[1]):
        if bits & bit:
            names.append(name)
            known |= bit
    unknown = int(bits) & ~known
    return names, unknown.bit_count()


def _permission_label(bits: int) -> str:
    names, unknown = permission_names_for_bits(bits)
    parts = list(names)
    if unknown:
        parts.append(f"その他 {unknown} 個")
    return "、".join(parts) if parts else "なし"


def _on_off(value: Any) -> str:
    return "ON" if value else "OFF"


def _format_color(value: Any) -> str:
    number = _to_int(value)
    return f"#{number:06x}" if number is not None and number >= 0 else "未設定"


def _permission_change(target: int, current: int) -> str | None:
    added = target & ~current
    removed = current & ~target
    if not added and not removed:
        return None
    parts: list[str] = []
    if added:
        parts.append(f"追加 {_permission_label(added)}")
    if removed:
        parts.append(f"削除 {_permission_label(removed)}")
    return "権限: " + " / ".join(parts)


def _role_changes(
    snapshot: dict[str, Any],
    current: dict[str, Any],
    target_permissions: int,
    *,
    bot_top_position: int | None = None,
) -> tuple[list[str], str | None]:
    """既存ロールの差分を「名前: 旧 → 新」の形で返す（保存されていない項目は比較しない）。

    戻り値は `(変更の一覧, 位置を戻せない理由)`。バックアップの位置が Bot の最上位ロール以上に
    なる場合は移動できないので位置の変更として数えず、理由を返す（スキップとして名前つきで出す）。
    """
    changes: list[str] = []
    position_blocked: str | None = None
    if "name" in snapshot and "name" in current and snapshot["name"] != current["name"]:
        changes.append(f"名前: {current['name']} → {snapshot['name']}")
    if "color" in snapshot and "color" in current and snapshot["color"] != current["color"]:
        changes.append(f"色: {_format_color(current['color'])} → {_format_color(snapshot['color'])}")
    if "position" in snapshot and "position" in current and snapshot["position"] != current["position"]:
        target = _to_int(snapshot["position"])
        if bot_top_position is not None and target is not None and target >= bot_top_position:
            position_blocked = (
                f"位置 {current['position']} → {snapshot['position']}（Bot の最上位 {bot_top_position} 以上）"
            )
        else:
            changes.append(f"位置: {current['position']} → {snapshot['position']}")
    if "permissions" in snapshot and "permissions" in current:
        text = _permission_change(target_permissions, int(current["permissions"]))
        if text:
            changes.append(text)
    if "hoist" in snapshot and "hoist" in current and snapshot["hoist"] != current["hoist"]:
        changes.append(f"表示を分ける: {_on_off(current['hoist'])} → {_on_off(snapshot['hoist'])}")
    if "mentionable" in snapshot and "mentionable" in current and snapshot["mentionable"] != current["mentionable"]:
        changes.append(f"メンション可: {_on_off(current['mentionable'])} → {_on_off(snapshot['mentionable'])}")
    return changes, position_blocked


def _channel_changes(
    snapshot: dict[str, Any],
    current: dict[str, Any],
    *,
    names: dict[int, str],
    overwrite_changes: list[str],
    hidden: bool = False,
) -> list[str]:
    """既存チャンネルの差分。トピックは本文を出さず「変更」とだけ表示する（秘密値対策）。

    `hidden` は実行者が閲覧できないチャンネル。名前は伏せ字にして、非公開チャンネルの名前を
    `manage_guild` を持つだけの人に見せない。
    """
    changes: list[str] = []
    before_name = MASKED_CHANNEL_NAME if hidden else current.get("name")
    after_name = MASKED_CHANNEL_NAME if hidden else snapshot.get("name")
    if "name" in snapshot and "name" in current and snapshot["name"] != current["name"]:
        changes.append(f"名前: {before_name} → {after_name}")
    if "position" in snapshot and "position" in current and snapshot["position"] != current["position"]:
        changes.append(f"位置: {current['position']} → {snapshot['position']}")
    if "category_id" in snapshot and "category_id" in current and snapshot["category_id"] != current["category_id"]:
        before = _category_label(current.get("category_id"), names)
        after = _category_label(snapshot.get("category_id"), names)
        changes.append(f"カテゴリ: {before} → {after}")
    if "topic" in snapshot and "topic" in current and (snapshot["topic"] or "") != (current["topic"] or ""):
        if not current["topic"] and snapshot["topic"]:
            changes.append("トピック: 未設定 → 設定")
        elif current["topic"] and not snapshot["topic"]:
            changes.append("トピック: 設定 → 未設定")
        else:
            changes.append("トピック: 変更")
    if "slowmode_delay" in snapshot and "slowmode_delay" in current:
        before_slowmode = _to_int(current.get("slowmode_delay")) or 0
        after_slowmode = _to_int(snapshot.get("slowmode_delay")) or 0
        if before_slowmode != after_slowmode:
            changes.append(f"低速モード: {before_slowmode} 秒 → {after_slowmode} 秒")
    if "nsfw" in snapshot and "nsfw" in current and snapshot["nsfw"] != current["nsfw"]:
        changes.append(f"NSFW: {_on_off(current['nsfw'])} → {_on_off(snapshot['nsfw'])}")
    if "bitrate" in snapshot and "bitrate" in current:
        before_bitrate = _to_int(current.get("bitrate")) or 0
        after_bitrate = _to_int(snapshot.get("bitrate")) or 0
        if before_bitrate != after_bitrate:
            changes.append(f"ビットレート: {before_bitrate} → {after_bitrate} bps")
    if "user_limit" in snapshot and "user_limit" in current:
        before_limit = _to_int(current.get("user_limit")) or 0
        after_limit = _to_int(snapshot.get("user_limit")) or 0
        if before_limit != after_limit:
            changes.append(f"人数上限: {before_limit} → {after_limit}")
    changes.extend(overwrite_changes)
    return changes


def _category_label(channel_id: Any, names: dict[int, str]) -> str:
    number = _to_int(channel_id)
    if number is None:
        return "なし"
    name = names.get(number)
    return f"#{name}" if name else f"ID {number}"


@dataclass(slots=True)
class _OverwritePlan:
    """チャンネル 1 つ分の権限上書きの差分と剥離。"""

    changes: list[str] = field(default_factory=list)
    stripped: list[tuple[int, str, tuple[str, ...]]] = field(default_factory=list)
    out_of_scope: int = 0
    # @everyone の上書きで「今より権限が強くなる」ため付与しないもの（権限名）。
    restricted: list[str] = field(default_factory=list)
    # 復元されないロール（管理ロール・別ギルドなど）向けの上書きの件数。
    unavailable: int = 0
    # 復元できずに落とす上書きのうち、メンバー個別の「閲覧拒否」の件数。
    # これを落として新規作成すると、その人が見えてしまうため、作成自体を見送る（安全側）。
    member_view_denies: int = 0
    # 実際に適用する内容（`("role", ID) -> {"allow": .., "deny": ..}`）。テストで検証できるように残す。
    effective: dict[tuple[str, int], dict[str, int]] = field(default_factory=dict)
    # このうち、実際に追加・変更するもの（`(ロール ID, allow, deny)`）。復元の実行に使う。
    apply: list[tuple[int, int, int, int]] = field(default_factory=list)  # (ロール ID, allow, deny, 元の ID)


def _plan_overwrites(
    snapshot: dict[str, Any],
    current: dict[str, Any] | None,
    *,
    role_names: dict[int, str],
    default_role_id: int | None = None,
    available_role_ids: set[int] | None = None,
    origins: dict[int, int] | None = None,
) -> _OverwritePlan:
    """ロール向け上書きだけを対象に、追加・変更の件数と剥離する危険権限を求める。

    - メンバー個別の上書き（と種別が判別できないもの）は復元対象外として数えるだけ。
    - 既存チャンネルの `@everyone` 上書きは、今より権限が強くなる方向（`allow` の追加・`deny` の
      解除）を付与しない（安全側。ロール本体の `@everyone` と同じ規則）。新規作成のチャンネルは
      比べる相手が無いので保存どおりに適用し、危険権限だけを剥離する。
    - 復元されないロール（存在しない `managed` ロールなど）向けの上書きは適用できないので数えるだけ。
    - 危険権限は「現在その上書きで許可されていないもの」だけを剥離する（既存の許可は戻さない）。
    """
    plan = _OverwritePlan()
    origins = origins or {}
    target = snapshot.get("overwrites")
    if not isinstance(target, dict):
        return plan
    current_overwrites = current.get("overwrites") if current is not None else {}
    current_overwrites = current_overwrites if isinstance(current_overwrites, dict) else {}

    added = 0
    changed = 0
    for (target_type, target_id), values in target.items():
        deny_bits = int(values.get("deny", 0))
        if target_type != "role":
            plan.out_of_scope += 1
            if deny_bits & role_validation.VIEW_CHANNEL:
                plan.member_view_denies += 1
            continue
        if available_role_ids is not None and target_id != default_role_id and target_id not in available_role_ids:
            plan.unavailable += 1
            continue
        role_name = role_names.get(target_id) or f"ID {target_id}"
        allow = int(values.get("allow", 0))
        deny = int(values.get("deny", 0))
        existing = current_overwrites.get(("role", target_id))
        current_allow = int(existing.get("allow", 0)) if existing else 0
        current_deny = int(existing.get("deny", 0)) if existing else 0
        if target_id == default_role_id and current is not None:
            widened_allow = allow & ~current_allow
            lifted_deny = current_deny & ~deny
            if widened_allow or lifted_deny:
                plan.restricted.append(_permission_label(widened_allow | lifted_deny))
                # 追加されようとしている許可は落とし、解除しようとしている拒否は維持する。
                allow &= ~widened_allow
                deny |= lifted_deny
        # 新しく許可される危険権限だけを剥離する（既存の許可はそのまま残す）。
        dangerous = allow & ~current_allow & DANGEROUS_PERMISSION_MASK
        if dangerous:
            names, _unknown = permission_names_for_bits(dangerous)
            plan.stripped.append((target_id, role_name, tuple(names)))
            allow &= ~dangerous
        plan.effective[("role", target_id)] = {"allow": allow, "deny": deny}
        origin = origins.get(target_id, target_id)
        if existing is None:
            if allow or deny:
                added += 1
                plan.apply.append((target_id, allow, deny, origin))
        elif (allow, deny) != (current_allow, current_deny):
            changed += 1
            plan.apply.append((target_id, allow, deny, origin))
    parts: list[str] = []
    if added:
        parts.append(f"追加 {added}")
    if changed:
        parts.append(f"変更 {changed}")
    if parts:
        plan.changes.append("権限上書き: " + " / ".join(parts))
    return plan


class _PreviewBuilder:
    """1 つのバックアップと現在の構成から `BackupPreview` を組み立てる（I/O なし）。"""

    def __init__(
        self,
        snapshot: _State,
        current: _State,
        *,
        guild_id: int,
        schema_version: int | None,
        bot_top_position: int | None,
        actor_top_position: int | None,
        default_role_id: int | None,
        hidden_channel_ids: frozenset[int] = frozenset(),
    ) -> None:
        self.snapshot = snapshot
        self.current = current
        self.bot_top_position = bot_top_position
        self.actor_top_position = actor_top_position
        self.default_role_id = default_role_id
        self.hidden_channel_ids = set(hidden_channel_ids)
        self.preview = BackupPreview(guild_id=guild_id, schema_version=schema_version)
        # プレビューと同じ計算で作る実行計画（表示と実際の変更をずらさない）。
        self.plan = RestorePlan(guild_id=guild_id)
        self.preview.plan = self.plan
        self.current_roles = {int(role["id"]): role for role in current.roles}
        self.current_channels = {int(channel["id"]): channel for channel in current.channels}
        # 権限上書きの表示に使う名前。今の名前を優先し、無ければバックアップの名前を使う。
        self.role_names = {int(role["id"]): (role.get("name") or f"ID {role['id']}") for role in snapshot.roles}
        self.role_names.update({int(role["id"]): (role.get("name") or f"ID {role['id']}") for role in current.roles})
        # 実行者が閲覧できないチャンネルは名前を伏せる（非公開チャンネルの名前を漏らさない）。
        self.channel_names = {int(channel["id"]): self._channel_name(channel) for channel in snapshot.channels}
        self.channel_names.update({int(channel["id"]): self._channel_name(channel) for channel in current.channels})

    def _channel_name(self, channel: dict[str, Any]) -> str:
        if int(channel["id"]) in self.hidden_channel_ids:
            return MASKED_CHANNEL_NAME
        return channel.get("name") or f"ID {channel['id']}"

    def build(self) -> BackupPreview:
        preview = self.preview
        preview.notes.extend(PREVIEW_NOTES)
        if self.snapshot.legacy:
            preview.notes.append(PREVIEW_LEGACY_NOTICE)
        # ロールを先に処理して、復元されるロールの ID（チャンネル上書きの対象）を確定させる。
        self._add_roles()
        restorable_roles = set(self.current_roles) | {
            item.id for item in preview.creates if item.kind == PREVIEW_KIND_ROLE
        }
        self._add_channels(restorable_roles)
        if self.hidden_channel_ids:
            preview.notes.append(PREVIEW_HIDDEN_NOTICE)
        return preview

    # -- ロール ---------------------------------------------------------------
    def _add_roles(self) -> None:
        for role in self.snapshot.roles:
            role_id = int(role["id"])
            name = role.get("name") or f"ID {role_id}"
            item = PreviewItem(PREVIEW_KIND_ROLE, role_id, name)
            current = self.current_roles.get(role_id)

            # Bot 管理・連携ロールは作成も更新もできない（`managed` は変更不可）。
            # 旧形式でバックアップ側に印が無くても、今のロールが managed なら触れない。
            live_managed = bool(current.get("managed")) if current is not None else False
            if role.get("managed") or live_managed:
                self.preview.skips.append(PreviewSkip(item, SKIP_MANAGED))
                continue
            if current is not None and self._skip_by_hierarchy(item, current, role):
                continue

            current_permissions = int(current.get("permissions", 0)) if current is not None else 0
            target_permissions = int(role.get("permissions", current_permissions))
            if role_id == self.default_role_id:
                # @everyone は「現在より権限を強める方向」の変更だけを見送る（安全側）。
                added = target_permissions & ~current_permissions
                if added:
                    self.preview.skips.append(
                        PreviewSkip(
                            item, SKIP_EVERYONE_ESCALATION, f"追加されようとしている権限: {_permission_label(added)}"
                        )
                    )
                    continue

            # 危険権限は「新しく付与される分」だけを剥離する。既存ロールが今もっている
            # 危険権限は勝手に外さない（安全モードは非破壊。新規作成は current=0 なので全部剥離）。
            dangerous = 0
            if "permissions" in role:
                dangerous = target_permissions & ~current_permissions & DANGEROUS_PERMISSION_MASK
            if dangerous:
                names, _unknown = permission_names_for_bits(dangerous)
                self.preview.stripped.append(StrippedPermission(PREVIEW_KIND_ROLE, role_id, name, tuple(names)))
            effective = target_permissions & ~dangerous

            if current is None:
                self.preview.creates.append(item)
                self.plan.roles.append(
                    RestoreRole(
                        backup_id=int(role.get("origin_id", role_id)),
                        current_id=None,
                        name=role.get("name"),
                        permissions=effective,
                        color=_to_int(role.get("color")),
                        hoist=_to_bool(role.get("hoist")),
                        mentionable=_to_bool(role.get("mentionable")),
                        position=_to_int(role.get("position")),
                    )
                )
                continue
            changes, position_blocked = _role_changes(role, current, effective, bot_top_position=self.bot_top_position)
            if position_blocked:
                # 位置だけが差分のときは「変更なし」と一緒に出さない（移動できないことを明示する）。
                self.preview.skips.append(PreviewSkip(item, SKIP_POSITION, position_blocked))
            if changes:
                self.preview.updates.append(PreviewChange(item, tuple(changes)))
                self.plan.roles.append(
                    RestoreRole(
                        backup_id=int(role.get("origin_id", role_id)),
                        current_id=role_id,
                        name=role.get("name") if "name" in role else None,
                        permissions=effective if "permissions" in role else None,
                        color=_to_int(role.get("color")) if "color" in role else None,
                        hoist=_to_bool(role.get("hoist")) if "hoist" in role else None,
                        mentionable=_to_bool(role.get("mentionable")) if "mentionable" in role else None,
                        position=None if position_blocked else self._role_position_change(role, current),
                    )
                )
            elif position_blocked is None:
                self.preview.unchanged.append(item)

    @staticmethod
    def _role_position_change(role: dict[str, Any], current: dict[str, Any]) -> int | None:
        """位置を実際に変える必要があるときだけ目標位置を返す（同じなら None）。"""
        target = _to_int(role.get("position"))
        if target is None:
            return None
        return None if target == _to_int(current.get("position")) else target

    def _skip_by_hierarchy(self, item: PreviewItem, current: dict[str, Any], snapshot: dict[str, Any]) -> bool:
        """既存ロールが Bot・実行者の上部にあれば見送る（新規作成は Bot の下に作るので止めない）。"""
        position = _to_int(current.get("position"))
        if position is None:
            position = _to_int(snapshot.get("position"))
        if position is None:
            return False
        if self.bot_top_position is not None and position >= self.bot_top_position:
            self.preview.skips.append(
                PreviewSkip(item, SKIP_BOT_HIERARCHY, f"現在の位置 {position} / Bot の最上位 {self.bot_top_position}")
            )
            return True
        if self.actor_top_position is not None and position >= self.actor_top_position:
            self.preview.skips.append(
                PreviewSkip(
                    item, SKIP_ACTOR_HIERARCHY, f"現在の位置 {position} / 実行者の最上位 {self.actor_top_position}"
                )
            )
            return True
        return False

    # -- チャンネル・カテゴリ -------------------------------------------------
    def _add_channels(self, restorable_roles: set[int]) -> None:
        for channel in self.snapshot.channels:
            channel_id = int(channel["id"])
            origin_id = int(channel.get("origin_id", channel_id))
            hidden = channel_id in self.hidden_channel_ids
            name = self._channel_name(channel)
            kind = PREVIEW_KIND_CATEGORY if channel.get("type") == CHANNEL_TYPE_CATEGORY else PREVIEW_KIND_CHANNEL
            item = PreviewItem(kind, channel_id, name)
            current = self.current_channels.get(channel_id)

            if (
                current is not None
                and "type" in channel
                and "type" in current
                and not channel_types_match(channel["type"], current["type"])
            ):
                self.preview.skips.append(
                    PreviewSkip(item, SKIP_TYPE_MISMATCH, f"{current['type']} → {channel['type']}")
                )
                continue

            ow_plan = _plan_overwrites(
                channel,
                current,
                role_names=self.role_names,
                default_role_id=self.default_role_id,
                available_role_ids=restorable_roles,
            )
            if current is None and ow_plan.member_view_denies:
                # メンバー個別の「閲覧拒否」は復元できない。作るとその人が見えてしまうので、
                # 新規作成そのものを見送る（オーナーが手動で作る）。
                self.preview.skips.append(
                    PreviewSkip(
                        item,
                        SKIP_MEMBER_VIEW_DENY,
                        f"メンバー個別の閲覧拒否 {ow_plan.member_view_denies} 件は復元できないため作成しません",
                    )
                )
                continue
            if ow_plan.out_of_scope:
                self.preview.skips.append(
                    PreviewSkip(item, SKIP_MEMBER_OVERWRITE, f"メンバー個別の上書き {ow_plan.out_of_scope} 件")
                )
            if ow_plan.unavailable:
                self.preview.skips.append(
                    PreviewSkip(item, SKIP_ROLE_UNAVAILABLE, f"復元されないロールの上書き {ow_plan.unavailable} 件")
                )
            for role_id, role_name, permissions in ow_plan.stripped:
                self.preview.stripped.append(
                    StrippedPermission(
                        "channel",
                        role_id,
                        role_name,
                        permissions,
                        channel_id=channel_id,
                        channel_name=name,
                    )
                )

            # @everyone の権限を強めなかったことは、実際の変更が残るときだけ更新の要約に添える。
            # それだけが差分なら「変更なし」に数えず、スキップとして名前つきで出す。
            if ow_plan.restricted:
                self.preview.skips.append(
                    PreviewSkip(
                        item,
                        SKIP_EVERYONE_ESCALATION,
                        "強めない権限: " + " / ".join(ow_plan.restricted),
                    )
                )

            spec = self._channel_spec(channel, origin_id, channel_id, current, ow_plan)
            if current is None:
                self.preview.creates.append(item)
                self._add_channel_spec(spec)
                continue
            changes = _channel_changes(
                channel,
                current,
                names=self.channel_names,
                overwrite_changes=ow_plan.changes,
                hidden=hidden,
            )
            if changes:
                if ow_plan.restricted:
                    changes.append("@everyone の権限は強めません: " + " / ".join(ow_plan.restricted))
                self.preview.updates.append(PreviewChange(item, tuple(changes)))
                self._add_channel_spec(spec)
            elif not ow_plan.restricted:
                self.preview.unchanged.append(item)

    def _channel_spec(
        self,
        channel: dict[str, Any],
        origin_id: int,
        channel_id: int,
        current: dict[str, Any] | None,
        ow_plan: _OverwritePlan,
    ) -> RestoreChannel:
        """復元 1 件分の適用内容（作成は `current_id=None`）。位置は実際に変わる分だけ入れる。"""
        position = _to_int(channel.get("position"))
        if current is not None and position is not None and position == _to_int(current.get("position")):
            position = None
        return RestoreChannel(
            backup_id=origin_id,
            current_id=None if current is None else channel_id,
            kind=str(channel.get("type") or CHANNEL_TYPE_TEXT),
            name=str(channel.get("name") or f"channel-{origin_id}"),
            category_id=_to_int(channel.get("category_id")),
            category_backup_id=_to_int(channel.get("category_origin_id")),
            category_known="category_id" in channel,
            position=position,
            topic=_to_text(channel.get("topic")),
            topic_known="topic" in channel,
            slowmode_delay=_to_int(channel.get("slowmode_delay")),
            nsfw=_to_bool(channel.get("nsfw")),
            bitrate=_to_int(channel.get("bitrate")),
            user_limit=_to_int(channel.get("user_limit")),
            overwrites=tuple(
                RestoreOverwrite(role_id, allow, deny, role_backup_id=origin)
                for role_id, allow, deny, origin in ow_plan.apply
            ),
        )

    def _add_channel_spec(self, spec: RestoreChannel) -> None:
        """カテゴリは先に、それ以外はチャンネルとして実行計画に入れる（実行順は Cog 側）。"""
        if spec.kind == CHANNEL_TYPE_CATEGORY:
            self.plan.categories.append(spec)
            if not spec.creates and spec.overwrites and CATEGORY_SYNC_NOTICE not in self.preview.notes:
                self.preview.notes.append(CATEGORY_SYNC_NOTICE)
        else:
            self.plan.channels.append(spec)


def _snowflake_id(value: Any) -> int | None:
    """Discord の snowflake（正の 64bit 整数）として読める値だけを返す。

    範囲外・小数・真偽値・数字でない文字列は `None`（SQLite に束縛すると `OverflowError` に
    なる値をそのまま渡さない）。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        # `isdigit()` は上付き数字など int() に通らない文字も真になるので `isdecimal()` を使い、
        # 極端に長い数字（int() の桁数上限）でも例外を出さない。
        if not text.isdecimal() or len(text) > 20:
            return None
        try:
            number = int(text)
        except (TypeError, ValueError):
            return None
    else:
        return None
    return number if 0 < number <= tuning.MAX_SNOWFLAKE else None


def ensure_same_guild(payload: dict[str, Any], guild_id: int) -> None:
    """バックアップが別ギルドのものなら `PreviewGuildMismatch`（同一ギルド限定）。

    `guild` が無い旧形式の payload は、DB の行（`guild_id`）で絞り込まれている前提で通す。
    逆に `guild` はあるが `id` が読めない・範囲外なら fail-closed（確認できないものは通さない）。
    """
    guild = payload.get("guild") if isinstance(payload, dict) else None
    if not isinstance(guild, dict):
        return
    if "id" not in guild:
        return
    backup_guild = _snowflake_id(guild.get("id"))
    if backup_guild is None:
        raise PreviewGuildMismatch("このバックアップのサーバー情報を確認できないため、復元プレビューは表示できません。")
    if backup_guild != int(guild_id):
        raise PreviewGuildMismatch(
            "このバックアップは別のサーバーのものです。復元プレビューは同じサーバーのバックアップだけ表示できます。"
        )


def build_preview(
    backup_payload: dict[str, Any],
    current_payload: dict[str, Any],
    *,
    guild_id: int | None = None,
    bot_top_position: int | None = None,
    actor_top_position: int | None = None,
    default_role_id: int | None = None,
    schema_version: int | None = None,
    hidden_channel_ids: frozenset[int] | set[int] = frozenset(),
    links: dict[tuple[str, int], int] | None = None,
) -> BackupPreview:
    """安全モード復元の差分と実行計画を計算する（純粋関数・同期・I/O なし）。

    - `backup_payload` は `/backup create` が保存した payload（旧形式 v1 も可）。
    - `current_payload` は `cogs.ui.snapshot_payload(guild)` と同じ形の今の構成。
    - `hidden_channel_ids` は実行者が閲覧できないチャンネル（名前を伏せる）。
    - `links` は復元で作った項目の対応（`backup_restore_links`）。渡すとバックアップ上の ID を
      実際の ID に読み替え、前回作成済みの項目を「既存」として扱う（再実行で二重に作らない）。
    - サーバーにも DB にも何も書き込まない（迷ったら何もしない側に倒す）。
    """
    snapshot_state = _normalize_state(backup_payload)
    current_state = _normalize_state(current_payload)
    target_guild = guild_id or current_state.guild_id or snapshot_state.guild_id or 0
    if target_guild:
        ensure_same_guild(backup_payload, target_guild)
    # 読み替えはバックアップ側だけ。今の構成は実際の ID のまま持っている。
    snapshot_state = _remap_ids(snapshot_state, links or {})
    default_id = default_role_id
    if default_id is None:
        default_id = target_guild or None
    if default_id is None:
        default_id = next(
            (int(role["id"]) for role in current_state.roles if role.get("name") == EVERYONE_NAME),
            None,
        )
    builder = _PreviewBuilder(
        snapshot_state,
        current_state,
        guild_id=target_guild,
        schema_version=schema_version,
        bot_top_position=bot_top_position,
        actor_top_position=actor_top_position,
        default_role_id=default_id,
        hidden_channel_ids=frozenset(hidden_channel_ids),
    )
    return builder.build()


def plan_digest(plan: RestorePlan, current_payload: dict[str, Any] | None = None) -> str:
    """復元プランの内容を表す SHA-256（確認した差分と実行する内容が同じか確かめる）。

    `/backup restore` はプレビューを見せたあとに Modal で ID を入力させるまでに時間が空く。
    その間にサーバーの構成が変わると、見せた差分と実行内容がずれるため、確認したときの
    プランの指紋を `view_states` に保存し、実行直前に作り直したプランと比べる。

    `current_payload`（プレビューに使った今の構成）も混ぜる。実行は「今の値を目標値で置き換える」
    ため、プランが同じでも、今の値が変われば「消える権限」など実際の結果が変わるため。
    """
    # 今の構成のうち、計画が使う部分（ロール・チャンネル）だけを正規化して混ぜる。
    # ギルド名など計画に使わない値や、配列の並び順では変わらせない（無関係な変更で確認を捨てない）。
    current_digest: str | None = None
    if isinstance(current_payload, dict):
        current_digest = payload_hash(
            {"roles": current_payload.get("roles"), "channels": current_payload.get("channels")}
        )
    data: dict[str, Any] = {"plan": asdict(plan), "current": current_digest}
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
