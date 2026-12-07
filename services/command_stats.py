"""コマンド実行の集計（どのコマンドがどれだけ使われ、何割成功したか）。

1 実行ごとに `(日付, ギルド, コマンド)` の行を upsert するだけの軽量ログ。
Web ダッシュボードの統計画面がこれを読む。
"""

from __future__ import annotations

from datetime import UTC, datetime

from services.database import Database


def today(*, now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).date().isoformat()


async def record(
    db: Database,
    *,
    guild_id: int | None,
    command: str,
    success: bool = True,
    now: datetime | None = None,
) -> None:
    """コマンド 1 回分を加算する（ギルド外の実行は `guild_id=0`）。"""
    name = (command or "unknown")[:100]
    await db.write(
        """
        INSERT INTO command_stats (day, guild_id, command, success, failure)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(day, guild_id, command) DO UPDATE SET
            success = success + excluded.success,
            failure = failure + excluded.failure
        """,
        (today(now=now), int(guild_id or 0), name, 1 if success else 0, 0 if success else 1),
    )


def _window(days: int) -> str:
    """今日を含む `days` 日分の開始日（`date('now', ?)` に渡す相対表現）。"""
    return f"-{max(0, int(days) - 1)} days"


async def totals(db: Database, guild_id: int, *, days: int = 30) -> dict[str, int]:
    """直近 `days` 日の成功・失敗の合計。"""
    cursor = await db.conn.execute(
        """
        SELECT COALESCE(SUM(success), 0) AS success, COALESCE(SUM(failure), 0) AS failure
        FROM command_stats
        WHERE guild_id = ? AND day >= date('now', ?)
        """,
        (int(guild_id), _window(days)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return {"success": int(row["success"]) if row else 0, "failure": int(row["failure"]) if row else 0}


async def top_commands(db: Database, guild_id: int, *, days: int = 30, limit: int = 10) -> list[dict[str, object]]:
    """利用回数の多いコマンド順（成功率付き）。"""
    cursor = await db.conn.execute(
        """
        SELECT command,
               SUM(success) AS success,
               SUM(failure) AS failure,
               SUM(success) + SUM(failure) AS total
        FROM command_stats
        WHERE guild_id = ? AND day >= date('now', ?)
        GROUP BY command
        ORDER BY total DESC, command ASC
        LIMIT ?
        """,
        (int(guild_id), _window(days), int(limit)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    result: list[dict[str, object]] = []
    for row in rows:
        total = int(row["total"] or 0)
        success = int(row["success"] or 0)
        result.append(
            {
                "command": str(row["command"]),
                "success": success,
                "failure": int(row["failure"] or 0),
                "total": total,
                "success_rate": round(success / total * 100, 1) if total else 0.0,
            }
        )
    return result
