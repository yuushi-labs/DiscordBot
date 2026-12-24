"""緊急ロックダウン（`/panic`）の復旧情報をギルド単位で永続化する。

有効なロックダウンはギルドごとに 1 件だけ。チャンネル権限を変える前に
「変更前の `@everyone` の送信権限」をここへ保存しておき、解除時は保存済みの値だけを復元する。
パネルメッセージの送信に失敗しても復旧できるよう、パネルとは独立して保存する。
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database
from services.timeutil import parse_datetime

# --- Discord 純正 Incident Actions（招待の一時停止・DM 制限） -----------------
# Discord 側の上限は 24 時間。設定値・実行時のどちらでも 1〜24 時間に丸める。
INCIDENT_ACTIONS_MIN_HOURS = 1
INCIDENT_ACTIONS_MAX_HOURS = 24
INCIDENT_ACTIONS_DEFAULT_HOURS = 24
INCIDENT_ACTION_INVITES = "invites"
INCIDENT_ACTION_DMS = "dms"
INCIDENT_ACTION_KEYS: tuple[str, ...] = (INCIDENT_ACTION_INVITES, INCIDENT_ACTION_DMS)
INCIDENT_ACTION_LABELS: dict[str, str] = {
    INCIDENT_ACTION_INVITES: "招待の一時停止",
    INCIDENT_ACTION_DMS: "DM 制限",
}

# 解除（権限の復元 → finish）と開始（begin）をギルド単位で直列化する。
# DB のトランザクションだけでは、Discord API を待つ間の割り込みを防げない。
_GUILD_LOCKS: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def guild_lock(guild_id: int) -> asyncio.Lock:
    """そのギルドのロックダウン開始・解除を排他するロック（呼び出し側で `async with`）。"""
    return _GUILD_LOCKS[guild_id]


def coerce_incident_hours(value: Any, *, default: int = INCIDENT_ACTIONS_DEFAULT_HOURS) -> int:
    """パニック時の招待停止・DM 制限の有効時間（時間）を 1〜24 に丸める。

    整数に変換できない値は `ValueError`（日本語メッセージ）。`None`・真偽値は既定値へ戻す。
    Discord の Incident Actions は最長 24 時間なので、それを超える指定は 24 時間にする。
    """
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, str):
            hours = int(value.strip())
        elif isinstance(value, int):
            hours = value
        elif isinstance(value, float):
            if not value.is_integer():
                raise ValueError
            hours = int(value)
        else:
            hours = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"期限は {INCIDENT_ACTIONS_MIN_HOURS}〜{INCIDENT_ACTIONS_MAX_HOURS} の整数（時間）で指定してください。"
        ) from exc
    return max(INCIDENT_ACTIONS_MIN_HOURS, min(hours, INCIDENT_ACTIONS_MAX_HOURS))


def incident_until(hours: Any = INCIDENT_ACTIONS_DEFAULT_HOURS, *, now: datetime | None = None) -> datetime:
    """招待停止・DM 制限を解除する時刻（aware な UTC）。最大 24 時間にクランプする。"""
    base = now if now is not None else datetime.now(UTC)
    if base.tzinfo is None:
        base = base.replace(tzinfo=UTC)
    base = base.astimezone(UTC)
    return base + timedelta(hours=coerce_incident_hours(hours))


def incident_action_labels(keys: list[str] | tuple[str, ...]) -> list[str]:
    """Incident Actions の内部キーを日本語ラベルにする（未知のキーは捨てる）。"""
    return [INCIDENT_ACTION_LABELS[key] for key in keys if key in INCIDENT_ACTION_LABELS]


def incident_actions_expired(record: IncidentActions, *, now: datetime | None = None) -> bool:
    """記録した期限（`until`）を過ぎているか。

    Discord の Incident Actions は期限で自動的に解除されるため、期限切れの項目は
    もう Moriq が解除しなくてもよい（権限が戻らないまま解除が詰まるのを防ぐ）。
    期限が読めない記録は「まだ有効」として扱う。
    """
    moment = parse_datetime(record.until) if record.until else None
    if moment is None:
        return False
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return moment <= current.astimezone(UTC)


@dataclass(slots=True)
class IncidentActions:
    """そのロックダウンで Moriq が設定した Incident Actions の記録。

    `applied` は適用した項目（解除の対象）、`pending` はまだ解除できていない項目。
    `skipped` は解除時に Discord 側の期限が記録と一致せず（外部で変更・解除されていたため）
    Moriq の管理から外した項目。`until` は Discord 側の自動解除時刻。`last_error` は直近の失敗理由。
    """

    applied: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    until: str | None = None
    applied_at: str | None = None
    cleared_at: str | None = None
    last_error: str = ""
    actor_id: int | None = None

    @property
    def active(self) -> bool:
        return bool(self.pending)

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied": list(self.applied),
            "pending": list(self.pending),
            "skipped": list(self.skipped),
            "until": self.until,
            "applied_at": self.applied_at,
            "cleared_at": self.cleared_at,
            "last_error": self.last_error,
            "actor_id": self.actor_id,
        }


def _clean_incident_keys(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    keys: list[str] = []
    for item in value:
        if isinstance(item, str) and item in INCIDENT_ACTION_KEYS and item not in keys:
            keys.append(item)
    return keys


def _parse_incident_actions(value: Any) -> IncidentActions:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = {}
    if not isinstance(value, dict):
        return IncidentActions()
    actor = value.get("actor_id")
    actor_id = int(actor) if isinstance(actor, int) and not isinstance(actor, bool) else None
    return IncidentActions(
        applied=_clean_incident_keys(value.get("applied")),
        pending=_clean_incident_keys(value.get("pending")),
        skipped=_clean_incident_keys(value.get("skipped")),
        until=str(value["until"]) if isinstance(value.get("until"), str) else None,
        applied_at=str(value["applied_at"]) if isinstance(value.get("applied_at"), str) else None,
        cleared_at=str(value["cleared_at"]) if isinstance(value.get("cleared_at"), str) else None,
        last_error=str(value.get("last_error") or ""),
        actor_id=actor_id,
    )


@dataclass(slots=True)
class Lockdown:
    guild_id: int
    panel_message_id: int | None
    previous: dict[str, Any]
    active: bool
    started_at: str
    released_at: str | None
    updated_at: str
    incident_actions: IncidentActions = field(default_factory=IncidentActions)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Lockdown:
    try:
        previous = json.loads(row["previous"])
    except (TypeError, ValueError):
        previous = {}
    try:
        raw_incident = row["incident_actions"]
    except (IndexError, KeyError):
        raw_incident = "{}"
    return Lockdown(
        guild_id=int(row["guild_id"]),
        panel_message_id=int(row["panel_message_id"]) if row["panel_message_id"] is not None else None,
        previous=previous if isinstance(previous, dict) else {},
        active=bool(row["active"]),
        started_at=str(row["started_at"]),
        released_at=row["released_at"],
        updated_at=str(row["updated_at"]),
        incident_actions=_parse_incident_actions(raw_incident),
    )


async def get_active(db: Database, guild_id: int) -> Lockdown | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM lockdowns WHERE guild_id = ? AND active = 1",
            (guild_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def get_latest(db: Database, guild_id: int) -> Lockdown | None:
    """有効・解除済みを問わず、そのギルドの最新（唯一の）ロックダウン行を返す。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM lockdowns WHERE guild_id = ?",
            (guild_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def begin(db: Database, guild_id: int, previous: dict[str, Any]) -> Lockdown | None:
    """新しいロックダウンを開始する。すでに有効なものがあれば None を返す。

    開始（権限の取得 → 変更）と解除を排他するため、呼び出し側で `guild_lock()` を
    取ったうえで呼ぶこと。ここで同じロックを取ると、解除中の呼び出しと二重に
    ロックして止まってしまう。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT active FROM lockdowns WHERE guild_id = ?",
            (guild_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and bool(row["active"]):
            return None
        now = _now()
        await conn.execute(
            """
            INSERT INTO lockdowns (guild_id, panel_message_id, previous, active, started_at, released_at, updated_at)
            VALUES (?, NULL, ?, 1, ?, NULL, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                panel_message_id = NULL,
                previous = excluded.previous,
                active = 1,
                started_at = excluded.started_at,
                released_at = NULL,
                updated_at = excluded.updated_at,
                incident_actions = '{}'
            """,
            (guild_id, json.dumps(previous, ensure_ascii=False), now, now),
        )
    return await get_active(db, guild_id)


async def set_panel_message(db: Database, guild_id: int, message_id: int) -> None:
    await db.write(
        "UPDATE lockdowns SET panel_message_id = ?, updated_at = ? WHERE guild_id = ? AND active = 1",
        (message_id, _now(), guild_id),
    )


async def set_incident_actions(
    db: Database,
    guild_id: int,
    *,
    started_at: str,
    incident_actions: IncidentActions | dict[str, Any],
) -> bool:
    """有効なロックダウンの Incident Actions の記録を保存する。

    解除の途中で新しいロックダウンが始まった場合に、古い解除が新しい記録を
    上書きしないよう、開始時刻（世代）が一致する行だけを更新する。
    更新できた（世代がまだ有効だった）場合だけ True を返す。
    """
    if isinstance(incident_actions, IncidentActions):
        record = incident_actions
    else:
        record = _parse_incident_actions(incident_actions)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE lockdowns SET incident_actions = ?, updated_at = ? "
            "WHERE guild_id = ? AND active = 1 AND started_at = ?",
            (json.dumps(record.to_dict(), ensure_ascii=False), _now(), guild_id, started_at),
        )
        return cursor.rowcount > 0


async def finish(
    db: Database,
    guild_id: int,
    *,
    remaining: dict[str, Any] | None = None,
    started_at: str | None = None,
    keep_active: bool = False,
) -> bool:
    """復元結果を保存する。復元できなかったチャンネルが残っていれば有効なまま保持する。

    `started_at` を渡すと、その世代（開始時刻）が一致する行だけを更新する。解除の途中で
    新しいロックダウンが始まった場合に、古い解除が新しい復旧情報を消さないようにするため。
    更新できた（対象の世代がまだ有効だった）場合だけ True を返す。

    解除全体（復元 → `finish()`）は呼び出し側で `guild_lock()` を取って排他すること。
    ここで同じロックを取ると、解除中の呼び出しと二重にロックして止まってしまう。
    `keep_active=True` は、チャンネルは復元できても Incident Actions が未解除のまま
    残っているときに、再試行できるよう有効なまま保持する。
    """
    remaining = remaining or {}
    now = _now()
    async with db.transaction() as conn:
        if remaining or keep_active:
            # `keep_active` は、チャンネルは戻せたが Moriq が設定した Incident Actions を
            # まだ解除できていない場合。再試行できるよう有効なまま残す。
            sql = "UPDATE lockdowns SET previous = ?, updated_at = ? WHERE guild_id = ? AND active = 1"
            params: tuple[Any, ...] = (json.dumps(remaining, ensure_ascii=False), now, guild_id)
        else:
            sql = (
                "UPDATE lockdowns SET previous = '{}', active = 0, released_at = ?, updated_at = ? "
                "WHERE guild_id = ? AND active = 1"
            )
            params = (now, now, guild_id)
        if started_at is not None:
            sql += " AND started_at = ?"
            params = (*params, started_at)
        cursor = await conn.execute(sql, params)
        return cursor.rowcount > 0
