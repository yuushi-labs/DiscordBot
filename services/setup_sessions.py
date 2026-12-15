"""`/setup` ウィザードの進行状態（`message.id` キー、JSON ドラフト）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services import tuning
from services.database import Database


@dataclass(slots=True)
class SetupSession:
    message_id: int
    guild_id: int
    step: str
    draft: dict[str, Any] = field(default_factory=dict)
    updated_at: str | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def create(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    step: str,
    draft: dict[str, Any] | None = None,
) -> SetupSession:
    draft = draft or {}
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO setup_sessions (message_id, guild_id, step, draft, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (message_id, guild_id, step, json.dumps(draft, ensure_ascii=False), _now()),
        )
    return SetupSession(message_id, guild_id, step, draft, _now())


async def get(db: Database, message_id: int) -> SetupSession | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM setup_sessions WHERE message_id = ?", (message_id,))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return None
    try:
        draft = json.loads(row["draft"])
    except (TypeError, ValueError):
        draft = {}
    if not isinstance(draft, dict):
        # dict 以外（配列・文字列・数値）が保存されていても、その後の update で落ちないようにする。
        draft = {}
    return SetupSession(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        step=str(row["step"]),
        draft=draft,
        updated_at=row["updated_at"],
    )


async def update(
    db: Database,
    message_id: int,
    *,
    step: str | None = None,
    draft: dict[str, Any] | None = None,
) -> SetupSession | None:
    async with db.transaction() as conn:
        session = await get(db, message_id)
        if session is None:
            return None
        new_step = step if step is not None else session.step
        if draft is not None and not isinstance(draft, dict):
            raise ValueError("下書きの更新はオブジェクトで指定してください。")
        new_draft = {**session.draft, **draft} if draft is not None else session.draft
        updated_at = _now()
        await conn.execute(
            "UPDATE setup_sessions SET step = ?, draft = ?, updated_at = ? WHERE message_id = ?",
            (new_step, json.dumps(new_draft, ensure_ascii=False), updated_at, message_id),
        )
    return SetupSession(message_id, session.guild_id, new_step, new_draft, updated_at)


async def replace_draft(
    db: Database,
    message_id: int,
    *,
    step: str | None = None,
    draft: dict[str, Any] | None = None,
) -> SetupSession | None:
    """下書きを **置き換える**（`update()` のマージと違い、古い項目を残さない）。

    一部だけ保存できなかったときに「失敗した項目だけ」を残す用途と、「最初からやり直す」で
    古い基準（`_settings_base` / `_ai_base`）を引き継がない用途に使う。
    """
    if draft is not None and not isinstance(draft, dict):
        raise ValueError("下書きはオブジェクトで指定してください。")
    async with db.transaction() as conn:
        session = await get(db, message_id)
        if session is None:
            return None
        new_step = step if step is not None else session.step
        new_draft = dict(draft) if draft is not None else {}
        updated_at = _now()
        await conn.execute(
            "UPDATE setup_sessions SET step = ?, draft = ?, updated_at = ? WHERE message_id = ?",
            (new_step, json.dumps(new_draft, ensure_ascii=False), updated_at, message_id),
        )
    return SetupSession(message_id, session.guild_id, new_step, new_draft, updated_at)


async def delete(db: Database, message_id: int) -> None:
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM setup_sessions WHERE message_id = ?", (message_id,))


async def cleanup_old(db: Database, *, hours: int | None = None, now: datetime | None = None) -> int:
    """最終更新が指定時間より古いセッションを削除し、削除件数を返す。

    定期削除の仕組みではなく、`cogs/setup.py` の `cog_unload()` から呼ばれる。
    """
    hours = tuning.SETUP_SESSION_TTL_HOURS if hours is None else hours
    cutoff = ((now or datetime.now(UTC)) - timedelta(hours=hours)).isoformat()
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM setup_sessions WHERE updated_at < ?", (cutoff,))
    return cursor.rowcount
