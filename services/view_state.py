"""永続 View の状態（`message.id` キー、種別＋JSON）を保存する。"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_EXECUTING = "executing"
STATUS_CANCELED = "canceled"
STATUS_INTERRUPTED = "interrupted"

# 保存できる状態（壊れた値で「操作済み」判定をすり抜けさせない）。
ALLOWED_STATUSES: frozenset[str] = frozenset({STATUS_PENDING, STATUS_EXECUTING, STATUS_CANCELED, STATUS_INTERRUPTED})
# `claim()` で遷移させられる状態。`pending` へは戻せない（二重取得になるため）。
CLAIMABLE_STATUSES: frozenset[str] = frozenset({STATUS_EXECUTING, STATUS_CANCELED})


def _validate_status(status: str) -> str:
    if status not in ALLOWED_STATUSES:
        raise ValueError(f"不明な状態です: {status}")
    return status


# 実行中のまま残った確認を「中断」とみなすまでの時間。
# プロセス停止や例外で `executing` が残ると実行もキャンセルもできなくなるため、
# 一定時間を超えたものは再起動後・次の操作時に `interrupted`（結果不明）へ移す。
STALE_EXECUTING_SECONDS = 900


@dataclass(slots=True)
class ViewState:
    message_id: int
    guild_id: int
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    updated_at: str | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> ViewState:
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    return ViewState(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        kind=str(row["kind"]),
        payload=payload if isinstance(payload, dict) else {},
        updated_at=row["updated_at"],
    )


def status_of(state: ViewState | None) -> str:
    """確認の状態（`pending` / `executing` / `canceled` / `interrupted`）。"""
    if state is None:
        return ""
    value = str(state.payload.get("status") or STATUS_PENDING)
    return value if value in ALLOWED_STATUSES else STATUS_INTERRUPTED


def _is_stale(updated_at: str | None, *, now: datetime | None = None, seconds: int = STALE_EXECUTING_SECONDS) -> bool:
    if not updated_at:
        return False
    try:
        parsed = datetime.fromisoformat(updated_at)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - parsed >= timedelta(seconds=seconds)


def mark_active(db: Database, message_id: int, *, token: str | None = None) -> None:
    """このプロセスで処置を実行中であることを記録する（プロセス内のみ）。

    実行中の確認を「中断」と誤認して二重に処置しないため、claim 直後に呼び、
    完了・失敗時に `unmark_active()` で外す。`token` を渡すと、その取得
    （`claim()` が返す `claim_token`）の所有者として記録し、別の取得の保護を
    誤って外さないようにする。
    """
    db.active_claims.add(message_id)
    if token is not None:
        db.active_owners[message_id] = str(token)


def unmark_active(db: Database, message_id: int, *, token: str | None = None) -> None:
    """実行中の記録を外す。`token` を渡した場合、別の取得が保護していれば外さない。"""
    if token is not None:
        owner = db.active_owners.get(message_id)
        if owner is not None and owner != str(token):
            return
        db.active_owners.pop(message_id, None)
    db.active_claims.discard(message_id)


async def save(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    kind: str,
    payload: dict[str, Any] | None = None,
) -> ViewState:
    payload = payload or {}
    if "status" in payload:
        _validate_status(str(payload["status"]))
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
        row = await cursor.fetchone()
        await cursor.close()
        existing = _row(row) if row else None
        if existing is not None:
            # 実行中・取消済み・結果不明の状態を、無条件の上書きで `pending` に戻さない。
            current = status_of(existing)
            if current in (STATUS_EXECUTING, STATUS_CANCELED, STATUS_INTERRUPTED) and "status" not in payload:
                payload = {**payload, "status": current}
            if "claim_token" in existing.payload and "claim_token" not in payload:
                payload["claim_token"] = existing.payload["claim_token"]
        await conn.execute(
            """
            INSERT INTO view_states (message_id, guild_id, kind, payload, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                kind = excluded.kind,
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (message_id, guild_id, kind, json.dumps(payload, ensure_ascii=False), _now()),
        )
    return ViewState(message_id, guild_id, kind, payload, _now())


async def get(db: Database, message_id: int) -> ViewState | None:
    """確認メッセージの状態を返す（二重実行の防止に使う。トランザクション内は同じ接続）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def delete(db: Database, message_id: int) -> None:
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM view_states WHERE message_id = ?", (message_id,))


async def update_payload(
    db: Database,
    message_id: int,
    *,
    kind: str,
    fields: dict[str, Any],
    require_status: str | None = STATUS_PENDING,
) -> ViewState | None:
    """種別と状態を確認したうえで、payload の指定キーだけを原子的に更新する。

    `save()` は payload 全体を上書きするため、読み取り→編集→保存の間に別の操作が
    状態を進めると巻き戻ってしまう（例: 理由の更新が `executing` を `pending` に戻す）。
    状態を変える操作と payload の部分更新は、必ずこの関数か `claim()` を使う。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
        row = await cursor.fetchone()
        await cursor.close()
        state = _row(row) if row else None
        if state is None or state.kind != kind:
            return None
        if require_status is not None and status_of(state) != require_status:
            return None
        if "status" in fields:
            _validate_status(str(fields["status"]))
        payload = {**state.payload, **fields}
        updated_at = _now()
        await conn.execute(
            "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
            (json.dumps(payload, ensure_ascii=False), updated_at, message_id),
        )
    return ViewState(message_id, state.guild_id, state.kind, payload, updated_at)


async def claim(db: Database, message_id: int, kind: str, *, status: str = STATUS_EXECUTING) -> ViewState | None:
    """状態が `pending` のときだけ `status` へ原子的に遷移させる。

    すでに実行中・実行済み・キャンセル済みなら None を返す。
    取得した側だけがその確認メッセージを進められる。

    `executing` のまま長時間（`STALE_EXECUTING_SECONDS`）残っている確認は、実行が
    中断されたものとして `interrupted` に移し、以後は取得できない（結果不明のまま
    二重に処置しないため）。このプロセスで実行中の確認（`db.active_claims`）は
    対象外とする。中断の扱いは `recover_interrupted()` も参照。

    戻り値の `payload["claim_token"]` は今回の取得を表す世代トークン。失敗して
    `pending` に戻すときは `release_claim(..., token=...)` に渡す（古いハンドラが
    他人の実行を戻さないため）。
    """
    if status not in CLAIMABLE_STATUSES:
        raise ValueError(f"claim では {sorted(CLAIMABLE_STATUSES)} だけを指定できます。")
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
        row = await cursor.fetchone()
        await cursor.close()
        state = _row(row) if row else None
        if state is None or state.kind != kind:
            return None
        current = status_of(state)
        if current == STATUS_EXECUTING and message_id not in db.active_claims and _is_stale(state.updated_at):
            payload = {**state.payload, "status": STATUS_INTERRUPTED}
            await conn.execute(
                "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
                (json.dumps(payload, ensure_ascii=False), _now(), message_id),
            )
            return None
        if current != STATUS_PENDING:
            return None
        payload = {**state.payload, "status": status, "claim_token": uuid.uuid4().hex}
        updated_at = _now()
        await conn.execute(
            "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
            (json.dumps(payload, ensure_ascii=False), updated_at, message_id),
        )
    return ViewState(message_id, state.guild_id, state.kind, payload, updated_at)


async def release_claim(db: Database, message_id: int, *, token: str | None = None) -> bool:
    """実行に失敗した確認を `pending` に戻し、再試行できるようにする。

    戻すのは `executing` の確認だけ。`interrupted`（結果不明）は戻さない。
    結果が分からないまま再実行すると、二重に処置する可能性があるため。
    `token` を渡した場合は、その確認を取得したときの世代と一致する場合だけ戻す
    （古いハンドラが別の実行を巻き戻さないため）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
        row = await cursor.fetchone()
        await cursor.close()
        state = _row(row) if row else None
        if state is None or status_of(state) != STATUS_EXECUTING:
            return False
        if token is not None and state.payload.get("claim_token") != token:
            return False
        payload = {**state.payload, "status": STATUS_PENDING}
        payload.pop("claim_token", None)
        await conn.execute(
            "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
            (json.dumps(payload, ensure_ascii=False), _now(), message_id),
        )
    return True


async def recover_interrupted(db: Database, *, max_age_seconds: int | None = None) -> int:
    """起動時に、実行中のまま残った確認を `interrupted`（結果不明）へ移す。

    既定では経過時間に関係なく全ての `executing` を対象にする（前のプロセスの処置は
    すでに動いていないため）。このプロセスで実行中の確認（`db.active_claims`）と、
    `max_age_seconds` を渡したときの新しい確認は対象外にする
    （Cog の再読み込みで、稼働中の処置を中断扱いにしない）。

    操作が成功した後の停止もあるため `pending` には戻さない（二重処置を防ぐ）。
    呼び出し側は、中断した確認をユーザーへ「結果を確認してください」と案内する。
    """
    cutoff = (
        (datetime.now(UTC) - timedelta(seconds=max_age_seconds)).isoformat() if max_age_seconds is not None else None
    )
    async with db.transaction() as conn:
        # 全行をメモリへ読み込まない（行数が増えても起動時の書き込み停止を短くする）。
        query = "SELECT * FROM view_states WHERE json_valid(payload) AND json_extract(payload, '$.status') = ?"
        params: tuple[Any, ...] = (STATUS_EXECUTING,)
        if cutoff is not None:
            query += " AND updated_at < ?"
            params = (*params, cutoff)
        try:
            cursor = await conn.execute(query, params)
            rows = await cursor.fetchall()
            await cursor.close()
        except sqlite3.OperationalError:
            # JSON1 が使えない・壊れた JSON 行がある場合は従来どおり全行を読む
            # （`_row()` が不正 JSON を `{}` として扱う）。
            logger.warning("view_state の JSON 抽出に失敗したため、全行を読み直します")
            cursor = await conn.execute("SELECT * FROM view_states")
            rows = await cursor.fetchall()
            await cursor.close()
        moved = 0
        for row in rows:
            state = _row(row)
            if status_of(state) != STATUS_EXECUTING or state.message_id in db.active_claims:
                continue
            payload = {**state.payload, "status": STATUS_INTERRUPTED}
            await conn.execute(
                "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
                (json.dumps(payload, ensure_ascii=False), _now(), state.message_id),
            )
            moved += 1
    return moved


async def latest_by_kind(db: Database, guild_id: int, kind: str) -> ViewState | None:
    cursor = await db.conn.execute(
        "SELECT * FROM view_states WHERE guild_id = ? AND kind = ? ORDER BY updated_at DESC LIMIT 1",
        (guild_id, kind),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None
