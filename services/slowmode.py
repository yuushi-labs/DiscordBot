"""分散スパム検知時の一時スローモード（元の秒数の保存と自動復元）。

チャンネル単位で検知したときにだけ使い、`active` の間は同じチャンネルで再発動しない。
再起動しても復元できるよう、発動時刻と復元予定時刻を SQLite に残す（`channel_guards`）。
Discord API（`channel.edit`）は呼ばない。ここは「いつ・何秒に戻すか」だけを扱う。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services import timeutil, tuning
from services.database import Database


@dataclass(slots=True)
class ChannelGuard:
    channel_id: int
    guild_id: int
    original_delay: int
    applied_delay: int
    active: bool
    applied_at: str | None
    restore_at: str | None
    last_trigger_at: str


def _now() -> datetime:
    return datetime.now(UTC)


def _row(row: Any) -> ChannelGuard:
    return ChannelGuard(
        channel_id=int(row["channel_id"]),
        guild_id=int(row["guild_id"]),
        original_delay=int(row["original_delay"]),
        applied_delay=int(row["applied_delay"]),
        active=bool(row["active"]),
        applied_at=row["applied_at"],
        restore_at=row["restore_at"],
        last_trigger_at=str(row["last_trigger_at"]),
    )


def should_trigger(last_trigger_at: Any, now: datetime, cooldown_seconds: int) -> bool:
    """クールダウンを過ぎているか（一度も発動していなければ True）。"""
    last = timeutil.parse_datetime(last_trigger_at)
    if last is None:
        return True
    return (now - last).total_seconds() >= max(0, int(cooldown_seconds))


def restore_delay(guard: ChannelGuard) -> int:
    """復元するスローモードの秒数（元の値）。"""
    return max(0, int(guard.original_delay))


def still_ours(guard: ChannelGuard, current_delay: int) -> bool:
    """いまのスローモードが「ガードが設定した値」のままか。

    モデレーターが手で変更していたら、自動復元でその判断を上書きしない。
    """
    return max(0, int(current_delay)) == max(0, int(guard.applied_delay))


async def get(db: Database, channel_id: int) -> ChannelGuard | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM channel_guards WHERE channel_id = ?", (int(channel_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def begin(
    db: Database,
    *,
    guild_id: int,
    channel_id: int,
    original_delay: int,
    applied_delay: int | None = None,
    hold_seconds: int | None = None,
    cooldown_seconds: int | None = None,
    now: datetime | None = None,
) -> ChannelGuard | None:
    """一時スローモードを開始する。実行中・クールダウン中なら None を返す。

    判定と保存を 1 トランザクションで行う（同時に来た複数メッセージで二重に発動しない）。
    """
    now = timeutil.parse_datetime(now) or _now()
    hold = tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS if hold_seconds is None else int(hold_seconds)
    cooldown = tuning.CROSS_SPAM_SLOWMODE_COOLDOWN_SECONDS if cooldown_seconds is None else int(cooldown_seconds)
    applied = tuning.CROSS_SPAM_SLOWMODE_SECONDS if applied_delay is None else int(applied_delay)
    restore_at = (now + timedelta(seconds=max(1, hold))).isoformat()
    original = max(0, int(original_delay))
    applied = max(0, applied)
    # 書き込む値からそのまま組み立てる（書き込み後の再 SELECT が失敗すると、コミット済みなのに
    # 例外で終わり、呼び出し側がスローモードの変更・通知に進めなくなるため）。
    guard = ChannelGuard(
        channel_id=int(channel_id),
        guild_id=int(guild_id),
        original_delay=original,
        applied_delay=applied,
        active=True,
        applied_at=now.isoformat(),
        restore_at=restore_at,
        last_trigger_at=now.isoformat(),
    )
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM channel_guards WHERE channel_id = ?", (int(channel_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None:
            if bool(row["active"]):
                return None  # すでに発動中（復元待ち）
            if not should_trigger(row["last_trigger_at"], now, cooldown):
                return None  # クールダウン中
        await conn.execute(
            """
            INSERT INTO channel_guards
                (channel_id, guild_id, original_delay, applied_delay, active, applied_at, restore_at, last_trigger_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                original_delay = excluded.original_delay,
                applied_delay = excluded.applied_delay,
                active = 1,
                applied_at = excluded.applied_at,
                restore_at = excluded.restore_at,
                last_trigger_at = excluded.last_trigger_at
            """,
            (
                int(channel_id),
                int(guild_id),
                original,
                applied,
                now.isoformat(),
                restore_at,
                now.isoformat(),
            ),
        )
    return guard


async def due(db: Database, *, now: datetime | None = None) -> list[ChannelGuard]:
    """復元予定時刻を過ぎた発動中のガードを返す。"""
    now = timeutil.parse_datetime(now) or _now()
    # 復元するかの判断に使うため、書き込みと排他して読む。
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM channel_guards WHERE active = 1")
        rows = await cursor.fetchall()
        await cursor.close()
    guards: list[ChannelGuard] = []
    for row in rows:
        guard = _row(row)
        restore_at = timeutil.parse_datetime(guard.restore_at)
        if restore_at is None or restore_at <= now:
            guards.append(guard)
    return guards


async def finish(db: Database, channel_id: int) -> bool:
    """復元済み（または復元できないと判明した）ガードを閉じる。クールダウンは維持する。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE channel_guards SET active = 0, restore_at = NULL WHERE channel_id = ? AND active = 1",
            (int(channel_id),),
        )
    return cursor.rowcount > 0


async def active_guards(db: Database, guild_id: int) -> list[ChannelGuard]:
    """そのギルドで発動中の（復元待ちの）ガード一覧。

    他のコルーチンがまだコミットしていない書き込みを見ないよう、`db.read()` で読む
    （ロールバックされる値をステータスに使わない）。
    """
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM channel_guards WHERE guild_id = ? AND active = 1 ORDER BY channel_id",
            (int(guild_id),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row(row) for row in rows]
