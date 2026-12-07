"""情報・統計コマンド用の集計ロジック（DB 応答時間・処罰件数・稼働時間）。"""

from __future__ import annotations

import time
from dataclasses import dataclass

from services.database import Database


@dataclass(slots=True)
class PunishmentSummary:
    total: int = 0
    warnings: int = 0
    last_at: str | None = None


async def db_latency_ms(db: Database, *, repeats: int = 3) -> float:
    """DB への単純な問い合わせの往復時間（ミリ秒、中央値相当の平均）。"""
    times: list[float] = []
    for _ in range(max(1, int(repeats))):
        start = time.perf_counter()
        cursor = await db.conn.execute("SELECT 1")
        await cursor.fetchone()
        await cursor.close()
        times.append((time.perf_counter() - start) * 1000)
    return sum(times) / len(times)


async def punishment_summary(db: Database, guild_id: int, user_id: int) -> PunishmentSummary:
    cursor = await db.conn.execute(
        """
        SELECT action, COUNT(*) AS total, MAX(created_at) AS last_at
        FROM punishments
        WHERE guild_id = ? AND user_id = ?
        GROUP BY action
        """,
        (int(guild_id), int(user_id)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    summary = PunishmentSummary()
    for row in rows:
        count = int(row["total"])
        summary.total += count
        if str(row["action"]) == "warn":
            summary.warnings += count
        last_at = row["last_at"]
        if last_at and (summary.last_at is None or str(last_at) > summary.last_at):
            summary.last_at = str(last_at)
    return summary


def format_uptime(seconds: float) -> str:
    """秒数を `3日 4時間 5分` 形式にする（0 の単位は省略）。"""
    total = max(0, int(seconds))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days}日")
    if hours:
        parts.append(f"{hours}時間")
    if minutes:
        parts.append(f"{minutes}分")
    if not parts:
        parts.append(f"{secs}秒")
    return " ".join(parts)
