"""ギルド単位の設定（プリセット・ドライラン・ログ CH・ロール・数値上書き）を扱う。"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from services import dashboard, heat, tuning
from services.database import Database


@dataclass(slots=True)
class GuildSettings:
    guild_id: int
    preset: str = tuning.DEFAULT_PRESET
    dry_run: bool = tuning.DEFAULT_DRY_RUN
    log_channel_id: int | None = None
    admin_role_ids: list[int] = field(default_factory=list)
    exempt_role_ids: list[int] = field(default_factory=list)
    quarantine_role_id: int | None = None
    overrides: dict[str, Any] = field(default_factory=dict)
    # `True` のギルドでは、一般向け（個人の確認・ツール系）コマンドの応答を
    # スラッシュコマンドで実行した本人だけに見せる（ephemeral）。
    ephemeral_public_commands: bool = False
    updated_at: str | None = None


_SETTABLE = {
    "preset",
    "dry_run",
    "log_channel_id",
    "admin_role_ids",
    "exempt_role_ids",
    "quarantine_role_id",
    "overrides",
    "ephemeral_public_commands",
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _row_to_settings(row: aiosqlite.Row) -> GuildSettings:
    return GuildSettings(
        guild_id=int(row["guild_id"]),
        preset=str(row["preset"]),
        dry_run=bool(row["dry_run"]),
        log_channel_id=int(row["log_channel_id"]) if row["log_channel_id"] is not None else None,
        admin_role_ids=[int(x) for x in _loads(row["admin_role_ids"], [])],
        exempt_role_ids=[int(x) for x in _loads(row["exempt_role_ids"], [])],
        quarantine_role_id=(int(row["quarantine_role_id"]) if row["quarantine_role_id"] is not None else None),
        overrides=heat.sanitize_overrides(_loads(row["overrides"], {})),
        ephemeral_public_commands=bool(row["ephemeral_public_commands"]),
        updated_at=row["updated_at"],
    )


def validate_overrides(overrides: Any) -> dict[str, Any]:
    """数値上書きの構造と値を検証する（不正な値は保存させない）。"""
    if not isinstance(overrides, dict):
        raise ValueError("数値の上書きはオブジェクトで指定してください。")

    raw_decay = overrides.get("decay_per_minute")
    if raw_decay is not None:
        try:
            decay = float(raw_decay)
        except (TypeError, ValueError) as exc:
            raise ValueError("減衰量は数値で指定してください。") from exc
        if not math.isfinite(decay) or decay < 0:
            raise ValueError("減衰量は 0 以上の有限の数値にしてください。")

    weights = overrides.get("weights") or {}
    if not isinstance(weights, dict):
        raise ValueError("配点はオブジェクトで指定してください。")
    for key, value in weights.items():
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"配点 `{key}` は数値で指定してください。") from exc
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"配点 `{key}` は 0 以上の有限の数値にしてください。")

    thresholds = overrides.get("thresholds") or {}
    if not isinstance(thresholds, dict):
        raise ValueError("しきい値はオブジェクトで指定してください。")
    if thresholds:
        heat.validate_thresholds(thresholds)
    return overrides


async def get_settings(db: Database, guild_id: int) -> GuildSettings:
    """設定を返す。未保存なら既定値（DB には書き込まない）。"""
    cursor = await db.conn.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return GuildSettings(guild_id=guild_id)
    return _row_to_settings(row)


async def has_settings(db: Database, guild_id: int) -> bool:
    cursor = await db.conn.execute("SELECT 1 FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None


def merge_overrides(current: dict[str, Any], partial: dict[str, Any]) -> dict[str, Any]:
    """数値上書きの部分更新を既存値へ重ねる（`None` はその項目の解除）。"""
    merged: dict[str, Any] = dict(current or {})
    for key, value in (partial or {}).items():
        if key in {"weights", "thresholds"} and isinstance(value, dict):
            base = dict(merged.get(key) or {})
            for name, number in value.items():
                if number is None:
                    base.pop(str(name), None)
                else:
                    base[str(name)] = number
            merged[key] = base
        elif value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    merge_overrides_flag: bool = False,
    audit: dict[str, Any] | None = None,
    **fields: Any,
) -> GuildSettings:
    """部分更新（upsert）。指定しなかった項目は現在値を保つ（並行更新でも失わない）。

    未知のキーは例外にして取りこぼしを防ぐ。読み取りから保存までを
    直列化されたトランザクションで行い、他項目への並行変更を上書きしない。
    """
    unknown = set(fields) - _SETTABLE
    if unknown:
        raise ValueError(f"更新できない設定です: {', '.join(sorted(unknown))}")

    if "preset" in fields and fields["preset"] not in tuning.PRESET_MULTIPLIERS:
        raise ValueError(f"不明なプリセットです: {fields['preset']}")
    if "overrides" in fields and not merge_overrides_flag:
        validate_overrides(fields["overrides"])

    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        if merge_overrides_flag and "overrides" in fields:
            fields["overrides"] = merge_overrides(current.overrides, fields["overrides"])
        if "overrides" in fields:
            validate_overrides(fields["overrides"])
            # プリセットの既定値と合成した全段階で順序を検証する
            # （部分更新で前後の段階と矛盾するしきい値を保存させない）。
            preset = fields.get("preset", current.preset)
            combined = heat.thresholds_for(preset, fields["overrides"])
            heat.validate_thresholds({str(stage): value for stage, value in combined.items()})
        values = {
            "guild_id": guild_id,
            "preset": fields.get("preset", current.preset),
            "dry_run": int(bool(fields.get("dry_run", current.dry_run))),
            "log_channel_id": fields.get("log_channel_id", current.log_channel_id),
            "admin_role_ids": json.dumps([int(x) for x in fields.get("admin_role_ids", current.admin_role_ids)]),
            "exempt_role_ids": json.dumps([int(x) for x in fields.get("exempt_role_ids", current.exempt_role_ids)]),
            "quarantine_role_id": fields.get("quarantine_role_id", current.quarantine_role_id),
            "overrides": json.dumps(fields.get("overrides", current.overrides), ensure_ascii=False),
            "ephemeral_public_commands": int(
                bool(fields.get("ephemeral_public_commands", current.ephemeral_public_commands))
            ),
            "updated_at": _now(),
        }
        await conn.execute(
            """
                INSERT INTO guild_settings (
                    guild_id, preset, dry_run, log_channel_id, admin_role_ids,
                    exempt_role_ids, quarantine_role_id, overrides, ephemeral_public_commands, updated_at
                ) VALUES (
                    :guild_id, :preset, :dry_run, :log_channel_id, :admin_role_ids,
                    :exempt_role_ids, :quarantine_role_id, :overrides, :ephemeral_public_commands, :updated_at
                )
                ON CONFLICT(guild_id) DO UPDATE SET
                    preset = excluded.preset,
                    dry_run = excluded.dry_run,
                    log_channel_id = excluded.log_channel_id,
                    admin_role_ids = excluded.admin_role_ids,
                    exempt_role_ids = excluded.exempt_role_ids,
                    quarantine_role_id = excluded.quarantine_role_id,
                    overrides = excluded.overrides,
                    ephemeral_public_commands = excluded.ephemeral_public_commands,
                    updated_at = excluded.updated_at
                """,
            values,
        )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or ""),
                action=str(audit.get("action") or "settings.update"),
                detail=dict(audit.get("detail") or {}),
            )
    return await get_settings(db, guild_id)


async def delete_settings(db: Database, guild_id: int) -> None:
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM guild_settings WHERE guild_id = ?", (guild_id,))
