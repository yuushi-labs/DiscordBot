"""Heat（アンチスパムのスコア）の加算・減衰・段階決定。"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from services import tuning
from services.database import Database


class Stage(StrEnum):
    NONE = "none"
    DELETE = "delete"
    WARN = "warn"
    TIMEOUT = "timeout"
    QUARANTINE = "quarantine"
    KICK = "kick"
    BAN = "ban"


_STAGES: tuple[Stage, ...] = (
    Stage.DELETE,
    Stage.WARN,
    Stage.TIMEOUT,
    Stage.QUARANTINE,
    Stage.KICK,
    Stage.BAN,
)


def _now() -> datetime:
    return datetime.now(UTC)


def weights_for(overrides: dict[str, Any] | None = None) -> dict[str, float]:
    weights = dict(tuning.HEAT_WEIGHTS)
    if overrides:
        weights.update({str(k): float(v) for k, v in (overrides.get("weights") or {}).items()})
    return weights


def decay_per_minute(overrides: dict[str, Any] | None = None) -> float:
    if overrides and overrides.get("decay_per_minute") is not None:
        return float(overrides["decay_per_minute"])
    return tuning.HEAT_DECAY_PER_MINUTE


def thresholds_for(preset: str, overrides: dict[str, Any] | None = None) -> dict[Stage, float]:
    multiplier = tuning.PRESET_MULTIPLIERS.get(preset, 1.0)
    thresholds = {stage: value * multiplier for stage, value in tuning.STANDARD_THRESHOLDS.items()}
    if overrides:
        for stage, value in (overrides.get("thresholds") or {}).items():
            if stage in thresholds:
                thresholds[stage] = float(value)
    return {Stage(stage): value for stage, value in thresholds.items()}


def decay_heat(heat: float, elapsed_seconds: float, per_minute: float) -> float:
    if elapsed_seconds <= 0:
        return max(0.0, heat)
    return max(0.0, heat - per_minute * (elapsed_seconds / 60.0))


def stage_for_heat(
    heat: float,
    preset: str = tuning.DEFAULT_PRESET,
    overrides: dict[str, Any] | None = None,
) -> Stage:
    thresholds = thresholds_for(preset, overrides)
    reached = Stage.NONE
    for stage in _STAGES:
        if heat >= thresholds[stage]:
            reached = stage
        else:
            break
    return reached


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def get_heat(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    preset: str = tuning.DEFAULT_PRESET,
    overrides: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> float:
    cursor = await db.conn.execute(
        "SELECT heat, updated_at FROM heat_state WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return 0.0
    now = now or _now()
    updated = _parse(row["updated_at"])
    elapsed = (now - updated).total_seconds() if updated else 0.0
    return decay_heat(float(row["heat"]), elapsed, decay_per_minute(overrides))


async def register_violation(
    db: Database,
    guild_id: int,
    user_id: int,
    weight: float,
    *,
    preset: str = tuning.DEFAULT_PRESET,
    overrides: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[float, Stage]:
    """Heat を加算し、(加算後の合計, 到達した段階) を返す。"""
    now = now or _now()
    per_minute = decay_per_minute(overrides)
    cursor = await db.conn.execute(
        "SELECT heat, updated_at FROM heat_state WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    )
    row = await cursor.fetchone()
    await cursor.close()

    heat = 0.0
    if row is not None:
        updated = _parse(row["updated_at"])
        elapsed = (now - updated).total_seconds() if updated else 0.0
        heat = decay_heat(float(row["heat"]), elapsed, per_minute)

    heat += max(0.0, weight)
    await db.conn.execute(
        """
        INSERT INTO heat_state (guild_id, user_id, heat, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(guild_id, user_id) DO UPDATE SET
            heat = excluded.heat,
            updated_at = excluded.updated_at
        """,
        (guild_id, user_id, heat, now.isoformat()),
    )
    await db.conn.commit()
    return heat, stage_for_heat(heat, preset, overrides)


async def reset_heat(db: Database, guild_id: int, user_id: int) -> None:
    await db.conn.execute("DELETE FROM heat_state WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
    await db.conn.commit()
