"""永続 View の状態（`message.id` キー、種別＋JSON）を保存する。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database

STATUS_PENDING = "pending"
STATUS_EXECUTING = "executing"
STATUS_CANCELED = "canceled"
STATUS_INTERRUPTED = "interrupted"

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
    return str(state.payload.get("status") or STATUS_PENDING)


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


def mark_active(db: Database, message_id: int) -> None:
    """このプロセスで処置を実行中であることを記録する（プロセス内のみ）。

    実行中の確認を「中断」と誤認して二重に処置しないため、claim 直後に呼び、
    完了・失敗時に `unmark_active()` で外す。
    """
    db.active_claims.add(message_id)


def unmark_active(db: Database, message_id: int) -> None:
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
    async with db.transaction() as conn:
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
    cursor = await db.conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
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
    """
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
        payload = {**state.payload, "status": status}
        updated_at = _now()
        await conn.execute(
            "UPDATE view_states SET payload = ?, updated_at = ? WHERE message_id = ?",
            (json.dumps(payload, ensure_ascii=False), updated_at, message_id),
        )
    return ViewState(message_id, state.guild_id, state.kind, payload, updated_at)


async def release_claim(db: Database, message_id: int) -> bool:
    """実行に失敗した確認を `pending` に戻し、再試行できるようにする。

    戻すのは `executing` の確認だけ。`interrupted`（結果不明）は戻さない。
    結果が分からないまま再実行すると、二重に処置する可能性があるため。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM view_states WHERE message_id = ?", (message_id,))
        row = await cursor.fetchone()
        await cursor.close()
        state = _row(row) if row else None
        if state is None or status_of(state) != STATUS_EXECUTING:
            return False
        payload = {**state.payload, "status": STATUS_PENDING}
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
        if cutoff is None:
            cursor = await conn.execute("SELECT * FROM view_states")
        else:
            cursor = await conn.execute("SELECT * FROM view_states WHERE updated_at < ?", (cutoff,))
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
