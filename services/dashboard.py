"""Web ダッシュボードからの設定変更を監査ログとして残す。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from services.database import Database
from services.search import like_pattern


@dataclass(slots=True)
class AuditLog:
    id: int
    guild_id: int | None
    actor: str
    action: str
    detail: dict[str, Any]
    created_at: str
    actor_id: str | None = None
    dev: bool = False


def _json_safe(value: Any) -> Any:
    """`json.dumps` できる形にする（できない値は文字列にする）。

    監査ログは設定の保存に同伴するだけなので、直せない値を理由に保存そのものを
    ロールバックさせない（`record_with_conn` の中の `json.dumps` で `TypeError` にしない）。
    """
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_json_safe(item) for item in value]
    return str(value)


def audit_detail(audit: Mapping[str, object] | None) -> dict[str, Any]:
    """呼び出し側が渡す監査ペイロードから `detail` を取り出す（辞書以外は空にする）。

    Web / Cog からは `dict[str, object]` で渡ってくるため、`record_with_conn` の
    `detail: dict[str, Any]` にそのまま渡すと型が合わない。変換をここに 1 か所だけ置く。
    """
    detail = (audit or {}).get("detail")
    if isinstance(detail, Mapping):
        return {str(key): _json_safe(value) for key, value in detail.items()}
    return {}


def audit_actor_id(audit: Mapping[str, object] | None) -> str | None:
    """監査ペイロードから `actor_id` を取り出す（数値なども文字列にする）。

    `bool` は ID ではないので `"True"` のような文字列を作らず `None` にする
    （`audit_guild_id` が `bool` を ID として扱わないのと揃える）。
    """
    value = (audit or {}).get("actor_id")
    if value is None or isinstance(value, bool):
        return None
    return str(value)


def audit_guild_id(audit: Mapping[str, object] | None, default: int | None = None) -> int | None:
    """監査ペイロードから `guild_id` を取り出す（無い・数値でないときは `default`）。"""
    value = (audit or {}).get("guild_id")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        # `int()` は `"1_0"` を 10 と読むため、十進数字だけを受け付ける
        # （`services/verify.clean_role_id` / `guild_settings._coerce_id` と同じ扱い）。
        text = value.strip()
        if not text.isdecimal():
            return default
        try:
            return int(text)
        except ValueError:  # 4300 桁を超える数字など
            return default
    return default


def _row(row) -> AuditLog:
    data = dict(row)
    try:
        detail = json.loads(row["detail"] or "{}")
    except (TypeError, ValueError):
        detail = {}
    return AuditLog(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]) if row["guild_id"] is not None else None,
        actor=str(row["actor"]),
        action=str(row["action"]),
        detail=detail if isinstance(detail, dict) else {},
        created_at=str(row["created_at"]),
        actor_id=data.get("actor_id"),
        dev=bool(data.get("dev", 0)),
    )


async def record_with_conn(
    conn: aiosqlite.Connection,
    *,
    guild_id: int | None,
    actor: str,
    action: str,
    detail: dict[str, Any] | None = None,
    actor_id: str | None = None,
    dev: bool = False,
) -> None:
    """既存のトランザクション内で監査ログを 1 件追加する（設定変更と同じ確定にする）。"""
    await conn.execute(
        "INSERT INTO dashboard_audit_logs (guild_id, actor, action, detail, created_at, actor_id, dev)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            int(guild_id) if guild_id is not None else None,
            (actor or "unknown")[:200],
            (action or "unknown")[:100],
            json.dumps(detail or {}, ensure_ascii=False),
            datetime.now(UTC).isoformat(),
            (str(actor_id)[:64] if actor_id is not None else None),
            int(bool(dev)),
        ),
    )


async def record(
    db: Database,
    *,
    guild_id: int | None,
    actor: str,
    action: str,
    detail: dict[str, Any] | None = None,
    actor_id: str | None = None,
    dev: bool = False,
) -> int:
    """監査ログを 1 件追加する。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "INSERT INTO dashboard_audit_logs (guild_id, actor, action, detail, created_at, actor_id, dev)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(guild_id) if guild_id is not None else None,
                (actor or "unknown")[:200],
                (action or "unknown")[:100],
                json.dumps(detail or {}, ensure_ascii=False),
                datetime.now(UTC).isoformat(),
                (str(actor_id)[:64] if actor_id is not None else None),
                int(bool(dev)),
            ),
        )
    return int(cursor.lastrowid or 0)


async def list_logs(
    db: Database,
    guild_id: int | None = None,
    *,
    limit: int = 50,
    query: str | None = None,
) -> list[AuditLog]:
    """新しい順に監査ログを返す（`guild_id` 省略で全ギルド）。

    `query` を渡すと操作した人・操作・内容で絞り込む。
    """
    sql = "SELECT * FROM dashboard_audit_logs"
    params: list = []
    if guild_id is None:
        sql += " WHERE 1 = 1"
    else:
        sql += " WHERE guild_id = ?"
        params.append(int(guild_id))
    text = (query or "").strip()
    if text:
        like = like_pattern(text)
        sql += " AND (actor LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\')"
        params.extend([like, like, like])
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    cursor = await db.conn.execute(sql, tuple(params))
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]
