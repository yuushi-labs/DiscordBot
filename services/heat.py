"""Heat（アンチスパムのスコア）の加算・減衰・段階決定。"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import aiosqlite

from services import tuning
from services.database import Database

logger = logging.getLogger(__name__)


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

# 数値上書き（減衰量・配点・しきい値）の上限。保存層（`guild_settings.validate_overrides`）・
# `/setup` の数値詳細 Modal・Web ダッシュボードのすべてで共有し、経路で検証が食い違わないようにする。
# しきい値の巨大化でアンチスパムを無効化したり、配点の巨大化で即処置にしたりしないため。
MAX_DECAY_PER_MINUTE: float = 1000.0
MAX_WEIGHT: float = 1000.0
MAX_THRESHOLD: float = 10000.0

# 同一ユーザーの Heat 読み取り→加算→保存を直列化する（並行違反の加算を取りこぼさない）。
# 排他は `Database.transaction()`（接続単位）が行う。

# BAN を初回違反で実行しないための、BAN より手前の段階。
_BAN_PREREQUISITE_STAGES: frozenset[str] = frozenset(
    {str(Stage.WARN), str(Stage.TIMEOUT), str(Stage.QUARANTINE), str(Stage.KICK)}
)

# BAN の前提を満たさないときに、代わりに進める段階（SPEC 9.3「初回 BAN の禁止」）。
_ESCALATION_ORDER: tuple[Stage, ...] = (Stage.WARN, Stage.TIMEOUT, Stage.QUARANTINE, Stage.KICK)


def _now() -> datetime:
    return datetime.now(UTC)


def weights_for(overrides: dict[str, Any] | None = None) -> dict[str, float]:
    weights = dict(tuning.HEAT_WEIGHTS)
    if overrides:
        for key, value in (overrides.get("weights") or {}).items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number) and number >= 0:
                weights[str(key)] = number
    return weights


def decay_per_minute(overrides: dict[str, Any] | None = None) -> float:
    if overrides and overrides.get("decay_per_minute") is not None:
        try:
            value = float(overrides["decay_per_minute"])
        except (TypeError, ValueError):
            return tuning.HEAT_DECAY_PER_MINUTE
        # 負の減衰は「時間が経つと Heat が増える」＝放置で BAN 水準に達するため使わない。
        if math.isfinite(value) and value >= 0:
            return value
    return tuning.HEAT_DECAY_PER_MINUTE


def validate_thresholds(values: dict[str, Any]) -> None:
    """段階しきい値として保存できる値かを検証する。

    各値は有限・非負で、段階順（delete → ban）に単調増加（同値は許可）であること。
    減少する設定は段階判定を途中で打ち切ってしまい、処置が効かなくなるため拒否する。
    """
    previous: float | None = None
    for stage in _STAGES:
        if stage not in values:
            continue
        try:
            value = float(values[stage])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"しきい値 `{stage}` が数値ではありません。") from exc
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"しきい値 `{stage}` は 0 以上の有限の数値にしてください。")
        if value > MAX_THRESHOLD:
            raise ValueError(f"しきい値 `{stage}` は {MAX_THRESHOLD:g} 以下で指定してください。")
        if previous is not None and value < previous:
            raise ValueError("しきい値は 削除 → 警告 → タイムアウト → 隔離 → Kick → BAN の順に小さくできません。")
        previous = value


def sanitize_overrides(overrides: dict[str, Any] | None) -> dict[str, Any]:
    """保存済みの数値上書きから、不正な値を取り除いたものを返す。

    古い DB・手作業・別経路の値が残っていても判定が壊れないようにする（安全側へ倒す）。
    しきい値は順序・有限性・上限、配点と減衰量は有限・非負・上限だけを通す。
    """
    if not overrides or not isinstance(overrides, dict):
        return {}
    cleaned: dict[str, Any] = {}
    raw_thresholds = overrides.get("thresholds")
    if isinstance(raw_thresholds, dict):
        try:
            validate_thresholds(raw_thresholds)
        except ValueError:
            logger.warning("保存済みのしきい値が不正なため、しきい値の上書きを無視します")
        else:
            cleaned["thresholds"] = dict(raw_thresholds)
    raw_weights = overrides.get("weights")
    if isinstance(raw_weights, dict):
        weights: dict[str, float] = {}
        for key, value in raw_weights.items():
            if str(key) not in tuning.HEAT_WEIGHTS:
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number) and 0 <= number <= MAX_WEIGHT:
                weights[str(key)] = number
        if weights:
            cleaned["weights"] = weights
    raw_decay = overrides.get("decay_per_minute")
    if raw_decay is not None:
        try:
            decay = float(raw_decay)
        except (TypeError, ValueError):
            decay = -1.0
        if math.isfinite(decay) and 0 <= decay <= MAX_DECAY_PER_MINUTE:
            cleaned["decay_per_minute"] = decay
    return cleaned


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


def needs_ban_prerequisite(stage: Stage) -> bool:
    """この段階に進む前に、より手前の段階を一度でも実行済みである必要があるか。"""
    return stage in (Stage.BAN,)


def can_escalate_to_ban(prior_stages: set[str]) -> bool:
    """過去に手前の段階（警告〜Kick）を実行した履歴があるか。"""
    return bool(prior_stages & _BAN_PREREQUISITE_STAGES)


def cap_stage(stage: Stage, *, quarantine_available: bool) -> Stage:
    """隔離ロールが無いサーバーでは、実行段階をタイムアウトまでに制限する。

    SPEC 9.5 Step 4「隔離ロールをスキップした場合はタイムアウトまでを使う」に従う。
    隔離ロール未設定のまま BAN まで進むと、スキップした設定で BAN されてしまう。
    """
    if quarantine_available:
        return stage
    if stage in (Stage.QUARANTINE, Stage.KICK, Stage.BAN):
        return Stage.TIMEOUT
    return stage


def effective_stage(stage: Stage, prior_stages: set[str]) -> Stage:
    """初回違反で BAN まで飛ばないよう、実行する段階を安全側に丸める。

    BAN の前提（警告〜Kick のいずれかを実行済み）が無い場合は DELETE のまま止めず、
    まだ実行していない手前の段階を 1 つずつ進める（警告 → タイムアウト → 隔離 → Kick）。
    これを DELETE に丸めると、BAN 水準の Heat が続く設定で違反を繰り返しても
    「削除」だけが続き、段階が進まなくなるため（SPEC 9.3 の段階順）。
    """
    if not needs_ban_prerequisite(stage) or can_escalate_to_ban(prior_stages):
        return stage
    for candidate in _ESCALATION_ORDER:
        if str(candidate) not in prior_stages:
            return candidate
    return Stage.KICK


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
    async with db.transaction() as conn:
        cursor = await conn.execute(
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
        await conn.execute(
            """
            INSERT INTO heat_state (guild_id, user_id, heat, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                heat = excluded.heat,
                updated_at = excluded.updated_at
            """,
            (guild_id, user_id, heat, now.isoformat()),
        )
    return heat, stage_for_heat(heat, preset, overrides)


async def clear_heat_with_conn(conn: aiosqlite.Connection, guild_id: int, user_id: int) -> None:
    """既存のトランザクション内で Heat を消す（他サービスが同じ接続で使う）。"""
    await conn.execute("DELETE FROM heat_state WHERE guild_id = ? AND user_id = ?", (int(guild_id), int(user_id)))


async def reset_heat(db: Database, guild_id: int, user_id: int) -> None:
    """Heat を 0 に戻す。

    違反の加算（`register_violation`）と同じ排他の中で実行しないと、解除の直後に
    旧 Heat を含む行が書き戻され、解除したはずのユーザーが再処置されることがある。
    """
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM heat_state WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
