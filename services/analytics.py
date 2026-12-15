"""Web ダッシュボードの統計（検知・処罰・チケット・利用状況）を集計する。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from services import command_stats
from services.database import Database


def _window(days: int) -> str:
    """今日を含む `days` 日分の開始日（`date('now', ?)` に渡す相対表現）。"""
    return f"-{max(0, int(days) - 1)} days"


def day_range(days: int, *, now: datetime | None = None) -> list[str]:
    """直近 `days` 日（今日を含む）の日付文字列を古い順で返す。"""
    today = (now or datetime.now(UTC)).date()
    return [(today - timedelta(days=offset)).isoformat() for offset in range(max(1, days) - 1, -1, -1)]


async def detection_daily(
    db: Database, guild_id: int, *, days: int = 30, now: datetime | None = None
) -> list[dict[str, Any]]:
    """日別の検知件数と、そのうち誤検知解除された件数。

    `now` を渡すと、日付の範囲（SQL の下限と `day_range`）をその日付で揃える。
    省略したときは今日（UTC）。日付をまたぐ瞬間に SQL と Python で別の日を見ないよう、
    どちらの境界も同じ基準日から作る。
    """
    dates = day_range(days, now=now)
    cursor = await db.conn.execute(
        """
        SELECT substr(created_at, 1, 10) AS day,
               COUNT(*) AS total,
               SUM(CASE WHEN released_at IS NOT NULL THEN 1 ELSE 0 END) AS released
        FROM detections
        WHERE guild_id = ? AND substr(created_at, 1, 10) >= ? AND substr(created_at, 1, 10) <= ?
        GROUP BY day
        ORDER BY day ASC
        """,
        (int(guild_id), dates[0], dates[-1]),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    found = {str(row["day"]): (int(row["total"]), int(row["released"] or 0)) for row in rows}
    series: list[dict[str, Any]] = []
    for day in dates:
        total, released = found.get(day, (0, 0))
        series.append({"day": day, "total": total, "released": released})
    return series


async def punishment_breakdown(db: Database, guild_id: int, *, days: int = 30) -> list[dict[str, Any]]:
    """処罰種別の内訳（警告・タイムアウト・Kick・BAN など）。"""
    cursor = await db.conn.execute(
        """
        SELECT action, COUNT(*) AS total
        FROM punishments
        WHERE guild_id = ? AND substr(created_at, 1, 10) >= date('now', ?) AND substr(created_at, 1, 10) <= date('now')
        GROUP BY action
        ORDER BY total DESC, action ASC
        """,
        (int(guild_id), _window(days)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [{"action": str(row["action"]), "total": int(row["total"])} for row in rows]


async def detection_rules(db: Database, guild_id: int, *, days: int = 30) -> list[dict[str, Any]]:
    """検知ルール別の件数（何で引っかかっているか）。"""
    cursor = await db.conn.execute(
        """
        SELECT rule, COUNT(*) AS total
        FROM detections
        WHERE guild_id = ? AND substr(created_at, 1, 10) >= date('now', ?) AND substr(created_at, 1, 10) <= date('now')
        GROUP BY rule
        ORDER BY total DESC, rule ASC
        """,
        (int(guild_id), _window(days)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [{"rule": str(row["rule"]), "total": int(row["total"])} for row in rows]


async def ticket_summary(db: Database, guild_id: int, *, include_staff: bool = True) -> dict[str, Any]:
    """チケットの状態と担当者別の件数。

    `include_staff=False` は担当者別の集計を行わない（担当者別は統計画面だけが使うため、
    ログ画面で余計な GROUP BY を走らせない）。`by_staff` は空のまま返す。
    """
    cursor = await db.conn.execute(
        """
        SELECT status, COUNT(*) AS total
        FROM tickets WHERE guild_id = ? GROUP BY status
        """,
        (int(guild_id),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    counts = {str(row["status"]): int(row["total"]) for row in rows}
    staff_rows: list[Any] = []
    if include_staff:
        cursor = await db.conn.execute(
            """
            SELECT claimed_by, COUNT(*) AS total
            FROM tickets
            WHERE guild_id = ? AND claimed_by IS NOT NULL
            GROUP BY claimed_by
            ORDER BY total DESC
            """,
            (int(guild_id),),
        )
        staff_rows = list(await cursor.fetchall())
        await cursor.close()
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS total FROM tickets WHERE guild_id = ? AND status = 'open' AND claimed_by IS NULL",
        (int(guild_id),),
    )
    unclaimed_row = await cursor.fetchone()
    await cursor.close()
    return {
        "open": counts.get("open", 0),
        "closed": counts.get("closed", 0),
        "total": sum(counts.values()),
        "unclaimed": int(unclaimed_row["total"]) if unclaimed_row else 0,
        "by_staff": [{"user_id": int(row["claimed_by"]), "total": int(row["total"])} for row in staff_rows],
    }


async def usage_summary(db: Database, guild_id: int) -> dict[str, Any]:
    """投票・抽選・タグ・リマインダーなどの利用状況。"""

    async def scalar(query: str, params: tuple[Any, ...]) -> int:
        cursor = await db.conn.execute(query, params)
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row and row[0] is not None else 0

    return {
        "polls": await scalar("SELECT COUNT(*) FROM polls WHERE guild_id = ?", (int(guild_id),)),
        "poll_votes": await scalar(
            """
            SELECT COUNT(*) FROM poll_votes
            WHERE message_id IN (SELECT message_id FROM polls WHERE guild_id = ?)
            """,
            (int(guild_id),),
        ),
        "giveaways": await scalar("SELECT COUNT(*) FROM giveaways WHERE guild_id = ?", (int(guild_id),)),
        "giveaways_active": await scalar(
            "SELECT COUNT(*) FROM giveaways WHERE guild_id = ? AND ended = 0", (int(guild_id),)
        ),
        "giveaway_entries": await scalar(
            """
            SELECT COUNT(*) FROM giveaway_entries
            WHERE message_id IN (SELECT message_id FROM giveaways WHERE guild_id = ?)
            """,
            (int(guild_id),),
        ),
        "tags": await scalar("SELECT COUNT(*) FROM tags WHERE guild_id = ?", (int(guild_id),)),
        "reminders_active": await scalar(
            """
            SELECT COUNT(*) FROM reminders
            WHERE guild_id = ? AND sent_at IS NULL AND canceled = 0
            """,
            (int(guild_id),),
        ),
        "rolepanel_panels": await scalar("SELECT COUNT(*) FROM rolepanel_panels WHERE guild_id = ?", (int(guild_id),)),
        "backups": await scalar("SELECT COUNT(*) FROM backups WHERE guild_id = ?", (int(guild_id),)),
    }


async def summary(db: Database, guild_id: int, *, days: int = 30) -> dict[str, Any]:
    """統計画面・API 用のまとめ。"""
    detections = await detection_daily(db, guild_id, days=days)
    return {
        "guild_id": int(guild_id),
        "days": int(days),
        "detections": detections,
        "detections_total": sum(item["total"] for item in detections),
        "detections_released": sum(item["released"] for item in detections),
        "punishments": await punishment_breakdown(db, guild_id, days=days),
        "rules": await detection_rules(db, guild_id, days=days),
        "tickets": await ticket_summary(db, guild_id),
        "usage": await usage_summary(db, guild_id),
        "commands": {
            "top": await command_stats.top_commands(db, guild_id, days=days),
            "totals": await command_stats.totals(db, guild_id, days=days),
        },
    }


async def overview_counts(db: Database, guild_id: int, *, days: int = 7) -> dict[str, int]:
    """概要カード用の最小限の集計（検知・処罰・対応中チケットだけ）。

    統計画面は `summary()` で全部を集計するが、概要は各サーバー分を並べるため、
    表示しない項目（日別の推移・ルール別・利用状況・コマンド）は数えない。
    """

    async def scalar(query: str, params: tuple[Any, ...]) -> int:
        cursor = await db.conn.execute(query, params)
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row and row[0] is not None else 0

    window = _window(days)
    # 統計画面（日別のバケツ）と同じく、今日より後の日付は数えない。
    in_window = "substr(created_at, 1, 10) BETWEEN date('now', ?) AND date('now')"
    return {
        "detections": await scalar(
            f"SELECT COUNT(*) FROM detections WHERE guild_id = ? AND {in_window}",
            (int(guild_id), window),
        ),
        "punishments": await scalar(
            f"SELECT COUNT(*) FROM punishments WHERE guild_id = ? AND {in_window}",
            (int(guild_id), window),
        ),
        "tickets_open": await scalar(
            "SELECT COUNT(*) FROM tickets WHERE guild_id = ? AND status = 'open'",
            (int(guild_id),),
        ),
    }
