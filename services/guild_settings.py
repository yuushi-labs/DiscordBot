"""ギルド単位の設定（プリセット・ドライラン・ログ CH・ロール・数値上書き）を扱う。"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from services import bot_bridge, dashboard, heat, role_conflicts, role_validation, tuning
from services.database import Database
from services.role_validation import overlap_problem

logger = logging.getLogger(__name__)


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
    # --- Jev AI モデレーション（SPEC 9.11） ---------------------------------
    # ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。
    ai_moderation_enabled: bool = False
    # AI 専用ドライラン（既定 ON）。判定ログだけ残し、削除・Heat 加算も行わない。
    ai_dry_run: bool = True
    ai_excluded_channel_ids: list[int] = field(default_factory=list)
    ai_gray_threshold: int = 40
    ai_out_threshold: int = 70
    ai_gray_heat: float = 3.0
    ai_out_heat: float = 8.0
    # アウト帯で行う処置（AI 単独の Kick / Ban は不可）。
    ai_out_action: str = "timeout"
    ai_min_confidence: float = 0.6
    # --- 不正 Bot 追加・外部 Bot/Webhook 監視（SPEC 9.15） -------------------
    # ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。
    anti_bot_add_enabled: bool = False
    allowed_bot_ids: list[int] = field(default_factory=list)
    bot_webhook_guard_enabled: bool = False
    webhook_auto_delete_enabled: bool = False
    allowed_webhook_ids: list[int] = field(default_factory=list)
    bot_guard_exempt_channel_ids: list[int] = field(default_factory=list)
    updated_at: str | None = None

    @property
    def admin_role_set(self) -> set[int]:
        """モデレーター判定に使う管理者/Mod ロール。

        `@everyone` のロール ID はギルド ID と同じ。これを管理者ロールに入れると
        全員がモデレーターになるため、判定では必ず除外する（保存時にも拒否する）。
        """
        return {role_id for role_id in self.admin_role_ids if role_id != self.guild_id}

    @property
    def exempt_role_set(self) -> set[int]:
        """荒らし対策の免除に使うロール（`@everyone` は除外）。"""
        return {role_id for role_id in self.exempt_role_ids if role_id != self.guild_id}

    @property
    def ai_excluded_channel_set(self) -> set[int]:
        return {int(channel_id) for channel_id in self.ai_excluded_channel_ids}

    @property
    def allowed_bot_id_set(self) -> set[int]:
        """正規の Bot として許可する Bot ID（既定は空）。"""
        return {int(bot_id) for bot_id in self.allowed_bot_ids}

    @property
    def allowed_webhook_id_set(self) -> set[int]:
        """正規の Webhook として許可する Webhook ID（既定は空）。"""
        return {int(webhook_id) for webhook_id in self.allowed_webhook_ids}

    @property
    def bot_guard_exempt_channel_set(self) -> set[int]:
        """外部 Bot・Webhook 監視の対象外にするチャンネル。"""
        return {int(channel_id) for channel_id in self.bot_guard_exempt_channel_ids}


_SETTABLE = {
    "preset",
    "dry_run",
    "log_channel_id",
    "admin_role_ids",
    "exempt_role_ids",
    "quarantine_role_id",
    "overrides",
    "ephemeral_public_commands",
    "ai_moderation_enabled",
    "ai_dry_run",
    "ai_excluded_channel_ids",
    "ai_gray_threshold",
    "ai_out_threshold",
    "ai_gray_heat",
    "ai_out_heat",
    "ai_out_action",
    "ai_min_confidence",
    "anti_bot_add_enabled",
    "allowed_bot_ids",
    "bot_webhook_guard_enabled",
    "webhook_auto_delete_enabled",
    "allowed_webhook_ids",
    "bot_guard_exempt_channel_ids",
}

# AI 設定のキー（書き込み時点の権限再確認・対象の絞り込みに使う）。
AI_SETTABLE: frozenset[str] = frozenset(
    {
        "ai_moderation_enabled",
        "ai_dry_run",
        "ai_excluded_channel_ids",
        "ai_gray_threshold",
        "ai_out_threshold",
        "ai_gray_heat",
        "ai_out_heat",
        "ai_out_action",
        "ai_min_confidence",
    }
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any) -> int | None:
    """保存済みの値を int に倒す（壊れた行で設定取得全体を落とさない）。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.warning("guild_settings に数値でない値が保存されています: %r", value)
        return None


def _safe_int_list(value: Any) -> list[int]:
    raw = _loads(value, []) if isinstance(value, str) else value
    if not isinstance(raw, list):
        logger.warning("guild_settings のロール一覧が配列ではありません: %r", raw)
        return []
    result: list[int] = []
    for item in raw:
        number = _safe_int(item)
        if number is not None and number not in result:
            result.append(number)
    return result


def safe_threshold(value: Any, *, default: int) -> int:
    """保存済みの AI しきい値を 1〜99 の整数に倒す。"""
    number = _safe_int(value)
    if number is None or not 1 <= number <= 99:
        return default
    return number


def safe_heat(value: Any, *, default: float) -> float:
    """保存済みの Heat 加算値を 0 以上の有限値に倒す。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or number < 0:
        return default
    return number


def safe_confidence(value: Any, *, default: float) -> float:
    """保存済みの確信度しきい値を 0〜1 に倒す。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        return default
    return number


def _row_to_settings(row: aiosqlite.Row) -> GuildSettings:
    return GuildSettings(
        guild_id=int(row["guild_id"]),
        preset=str(row["preset"]),
        dry_run=bool(row["dry_run"]),
        log_channel_id=_safe_int(row["log_channel_id"]),
        admin_role_ids=_safe_int_list(row["admin_role_ids"]),
        exempt_role_ids=_safe_int_list(row["exempt_role_ids"]),
        quarantine_role_id=_safe_int(row["quarantine_role_id"]),
        overrides=heat.sanitize_overrides(_loads(row["overrides"], {})),
        ephemeral_public_commands=bool(row["ephemeral_public_commands"]),
        ai_moderation_enabled=bool(row["ai_moderation_enabled"]),
        ai_dry_run=bool(row["ai_dry_run"]),
        ai_excluded_channel_ids=_safe_int_list(row["ai_excluded_channel_ids"]),
        ai_gray_threshold=safe_threshold(row["ai_gray_threshold"], default=40),
        ai_out_threshold=safe_threshold(row["ai_out_threshold"], default=70),
        ai_gray_heat=safe_heat(row["ai_gray_heat"], default=3.0),
        ai_out_heat=safe_heat(row["ai_out_heat"], default=8.0),
        ai_out_action=str(row["ai_out_action"]) if row["ai_out_action"] in {"delete", "warn", "timeout"} else "timeout",
        ai_min_confidence=safe_confidence(row["ai_min_confidence"], default=0.6),
        anti_bot_add_enabled=bool(row["anti_bot_add_enabled"]),
        allowed_bot_ids=_safe_int_list(row["allowed_bot_ids"]),
        bot_webhook_guard_enabled=bool(row["bot_webhook_guard_enabled"]),
        webhook_auto_delete_enabled=bool(row["webhook_auto_delete_enabled"]),
        allowed_webhook_ids=_safe_int_list(row["allowed_webhook_ids"]),
        bot_guard_exempt_channel_ids=_safe_int_list(row["bot_guard_exempt_channel_ids"]),
        updated_at=row["updated_at"],
    )


def _coerce_threshold(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} は 1〜99 の整数で指定してください。")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} は 1〜99 の整数で指定してください。") from exc
    if not 1 <= number <= 99:
        raise ValueError(f"{field_name} は 1〜99 で指定してください。")
    return number


def _coerce_heat(value: Any, *, field_name: str) -> float:
    if isinstance(value, (list, dict, bool)):
        raise ValueError(f"{field_name} は 0 以上の数値で指定してください。")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} は 0 以上の数値で指定してください。") from exc
    if not math.isfinite(number) or not 0 <= number <= AI_HEAT_MAX:
        raise ValueError(f"{field_name} は 0〜{AI_HEAT_MAX:g} の数値で指定してください。")
    return number


def _coerce_confidence(value: Any, *, field_name: str) -> float:
    if isinstance(value, (list, dict, bool)):
        raise ValueError(f"{field_name} は 0〜1 の数値で指定してください。")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} は 0〜1 の数値で指定してください。") from exc
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError(f"{field_name} は 0〜1 の数値で指定してください。")
    return number


def check_ai_threshold(value: Any, *, field_name: str = "AI しきい値") -> int:
    """AI しきい値（1〜99）を検証する（Cog 側と保存層で同じ規則を使う）。"""
    return _coerce_threshold(value, field_name=field_name)


def check_ai_heat(value: Any, *, field_name: str = "AI の Heat") -> float:
    return _coerce_heat(value, field_name=field_name)


def check_ai_confidence(value: Any, *, field_name: str = "AI の確信度しきい値") -> float:
    return _coerce_confidence(value, field_name=field_name)


# AI の Heat 加算の上限（Cog の Modal と保存層で共有する）。
AI_HEAT_MAX: float = 1000.0


def validate_ai_thresholds(gray: int, out: int) -> None:
    """グレー帯の下限 < アウト帯の下限であること（逆転・同値では帯が成立しない）。"""
    if gray >= out:
        raise ValueError("AI のグレー帯しきい値はアウト帯しきい値より小さくしてください。")


def _coerce_id(value: Any, *, field_name: str) -> int | None:
    """保存する ID を厳密に検証する（文字列の数字は許可、リスト・真偽値は拒否）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} は数値の ID で指定してください。")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if not text.isdecimal():
            raise ValueError(f"{field_name} は数値の ID で指定してください。")
        try:
            # 4300 桁を超える数字は `int()` が ValueError になる（英語の内部メッセージを出さない）。
            value = int(text)
        except ValueError as exc:
            raise ValueError(f"{field_name} は数値の ID で指定してください。") from exc
    if not isinstance(value, int):
        raise ValueError(f"{field_name} は数値の ID で指定してください。")
    if not 1 <= value <= tuning.MAX_SNOWFLAKE:
        raise ValueError(f"{field_name} の ID が範囲外です（1〜{tuning.MAX_SNOWFLAKE}）。")
    return value


def _coerce_id_list(value: Any, *, field_name: str) -> list[int]:
    """ロール ID の一覧を検証する。文字列を 1 文字ずつ分解して保存しないよう配列だけを受ける。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field_name} は ID の配列で指定してください。")
    result: list[int] = []
    for item in value:
        number = _coerce_id(item, field_name=field_name)
        if number is not None and number not in result:
            result.append(number)
    if len(result) > 50:
        raise ValueError(f"{field_name} は 50 個までです。")
    return result


def validate_overrides(overrides: Any) -> dict[str, Any]:
    """数値上書きの構造と値を検証する（不正な値は保存させない）。"""
    if not isinstance(overrides, dict):
        raise ValueError("数値の上書きはオブジェクトで指定してください。")
    unknown = set(overrides) - {"decay_per_minute", "weights", "thresholds"}
    if unknown:
        raise ValueError(f"数値の上書きに使えない項目です: {', '.join(sorted(map(str, unknown)))}")
    if len(json.dumps(overrides, ensure_ascii=False, default=str)) > 4096:
        raise ValueError("数値の上書きが大きすぎます。")

    raw_decay = overrides.get("decay_per_minute")
    if raw_decay is not None:
        if isinstance(raw_decay, (list, dict, bool)):
            raise ValueError("減衰量は数値で指定してください。")
        try:
            decay = float(raw_decay)
        except (TypeError, ValueError) as exc:
            raise ValueError("減衰量は数値で指定してください。") from exc
        if not math.isfinite(decay) or not 0 <= decay <= heat.MAX_DECAY_PER_MINUTE:
            raise ValueError(f"減衰量は 0〜{heat.MAX_DECAY_PER_MINUTE:g} の有限の数値にしてください。")

    weights = overrides.get("weights") or {}
    if not isinstance(weights, dict):
        raise ValueError("配点はオブジェクトで指定してください。")
    if set(weights) - set(tuning.HEAT_WEIGHTS):
        raise ValueError("配点に使えない項目が含まれています。")
    for key, value in weights.items():
        if isinstance(value, (list, dict, bool)):
            raise ValueError(f"配点 `{key}` は数値で指定してください。")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"配点 `{key}` は数値で指定してください。") from exc
        if not math.isfinite(number) or not 0 <= number <= heat.MAX_WEIGHT:
            raise ValueError(f"配点 `{key}` は 0〜{heat.MAX_WEIGHT:g} の有限の数値にしてください。")

    thresholds = overrides.get("thresholds") or {}
    if not isinstance(thresholds, dict):
        raise ValueError("しきい値はオブジェクトで指定してください。")
    if thresholds:
        heat.validate_thresholds(thresholds)
    return overrides


async def get_settings(db: Database, guild_id: int) -> GuildSettings:
    """設定を返す。未保存なら既定値（DB には書き込まない）。

    処罰・ログ送信先などの判断に使うため、`db.read()` で書き込みと排他して読む。
    別コルーチンがまだ commit していない（あとで rollback され得る）値を見ない。
    """
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return GuildSettings(guild_id=guild_id)
    return _row_to_settings(row)


async def has_settings(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM guild_settings WHERE guild_id = ?", (guild_id,))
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
    dry_run_disable_authorized: bool = False,
    dry_run_disable_role_validated: bool = False,
    dry_run_disable_validated_roles: tuple[int | None, list[int] | tuple[int, ...], list[int] | tuple[int, ...]]
    | None = None,
    quarantine_requires_dry_run: bool = False,
    ai_fields_authorized: set[str] | None = None,
    log_channel_checked_against: int | None = None,
    **fields: Any,
) -> GuildSettings:
    """部分更新（upsert）。指定しなかった項目は現在値を保つ（並行更新でも失わない）。

    未知のキーは例外にして取りこぼしを防ぐ。読み取りから保存までを
    直列化されたトランザクションで行い、他項目への並行変更を上書きしない。

    ドライランを OFF にし、保存後も隔離ロールが設定される場合は、保存前の状態に
    かかわらず `dry_run_disable_authorized`（実行者の管理者確認）を要求する。
    認可判定と保存の間に他の更新が挟まっても抜けないよう、**保存トランザクション内の
    最新状態**で判定する。`dry_run_disable_role_validated` は、呼び出し側が隔離ロールを
    Bot のライブ状態で検証済みであることを表す（スナップショットの再検証を省く）。
    `dry_run_disable_validated_roles` を渡した場合は、**検証した隔離ロールと管理者/除外
    ロールの構成**（`(quarantine_role_id, admin_role_ids, exempt_role_ids)`）を保存対象と
    比較し、同じときだけ再検証を省く（検証後に構成が変わっていたら解除しない）。
    `quarantine_requires_dry_run` は、呼び出し側が「ドライラン ON（お試し監視）のまま
    隔離ロールを設定する」前提で検証したことを表す。保存トランザクション内でドライランが
    OFF に変わっていたら隔離ロールだけを書かない（認可・隔離の再検証を経ていない値を
    実際の処置が動く状態にしない。他の項目は保存する）。同じ保存で `dry_run` を OFF にする
    経路は、この引数ではなく解除の認可（`dry_run_disable_authorized`）と再検証で扱う
    （このガードは**同時の別の保存**がドライランを OFF にした場合のためのもの）。
    """
    if ai_fields_authorized is not None:
        # 呼び出し側が「書き込み時点で管理者の承認を得た」AI 項目だけを保存する。
        # 非管理者の保存や、認可判定の後に別の管理者が変えた項目を古い値で上書きしない。
        for key in list(fields):
            if key in AI_SETTABLE and key not in ai_fields_authorized:
                fields.pop(key)
    unknown = set(fields) - _SETTABLE
    if unknown:
        raise ValueError(f"更新できない設定です: {', '.join(sorted(unknown))}")

    if "preset" in fields and fields["preset"] not in tuning.PRESET_MULTIPLIERS:
        raise ValueError(f"不明なプリセットです: {fields['preset']}")
    if "overrides" in fields and not merge_overrides_flag:
        validate_overrides(fields["overrides"])

    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        if "log_channel_id" in fields:
            # 変わっていないログチャンネルは書き込まない（トランザクション内の最新値と比べる）。
            # 呼び出し側が検証した基準（`log_channel_checked_against`）と最新値が違うときも
            # 書かない（検証の後に別の保存が公開チャンネルから直した場合に、古い値を
            # 書き戻して公開に戻さないため。2026-12-12・Qodo/Kilo 指摘）。
            checked = log_channel_checked_against
            if fields["log_channel_id"] == current.log_channel_id or (
                checked is not None and int(checked) != current.log_channel_id
            ):
                fields.pop("log_channel_id")
        if merge_overrides_flag and "overrides" in fields:
            fields["overrides"] = merge_overrides(current.overrides, fields["overrides"])
        if "overrides" in fields:
            validate_overrides(fields["overrides"])
            # プリセットの既定値と合成した全段階で順序を検証する
            # （部分更新で前後の段階と矛盾するしきい値を保存させない）。
            preset = fields.get("preset", current.preset)
            combined = heat.thresholds_for(preset, fields["overrides"])
            heat.validate_thresholds({str(stage): value for stage, value in combined.items()})
        admin_ids = (
            _coerce_id_list(fields["admin_role_ids"], field_name="管理者ロール ID")
            if "admin_role_ids" in fields
            else list(current.admin_role_ids)
        )
        exempt_ids = (
            _coerce_id_list(fields["exempt_role_ids"], field_name="除外ロール ID")
            if "exempt_role_ids" in fields
            else list(current.exempt_role_ids)
        )
        quarantine_id = (
            _coerce_id(fields["quarantine_role_id"], field_name="隔離ロール ID")
            if "quarantine_role_id" in fields
            else current.quarantine_role_id
        )
        new_dry_run = bool(fields.get("dry_run", current.dry_run))
        if (
            quarantine_requires_dry_run
            and "quarantine_role_id" in fields
            and "dry_run" not in fields
            and quarantine_id
            and not new_dry_run
        ):
            # 呼び出し側は「ドライラン ON のまま隔離ロールを設定する」前提で検証している
            # （この保存では `dry_run` を変えない）。保存トランザクション内で別の保存が
            # ドライランを OFF にしていたら、その前提は崩れているので隔離ロールは書かず、
            # 他の項目だけを保存する（同じ保存で `dry_run` を OFF にする認可済みの経路は、
            # 下の解除の検証に任せる）。
            fields.pop("quarantine_role_id")
            quarantine_id = current.quarantine_role_id
        if current.dry_run and not new_dry_run and quarantine_id:
            # 保存後も隔離ロールが設定され、ドライランが OFF になる経路。
            # 保存前の隔離ロールの有無は見ない（他の保存で外された直後でも、隔離を
            # 有効にする結果になるため）。保存トランザクション内の最新状態で確認する。
            if not dry_run_disable_authorized:
                raise ValueError(
                    "隔離ロールを設定したままお試し監視（ドライラン）を OFF にするには"
                    "管理者（Administrator）権限が必要です。"
                )
            # 検証済みの構成（隔離ロール・管理者/除外ロール）が保存対象と一致するときだけ、
            # 呼び出し側の検証を信じる。構成が変わっていたら保存トランザクション内で再検証し、
            # 適さなければ解除を見送る（例外は呼び出し側が「できなかった項目」として残す）。
            validated = dry_run_disable_role_validated
            if dry_run_disable_validated_roles is not None:
                checked_quarantine, checked_admin, checked_exempt = dry_run_disable_validated_roles
                validated = (
                    checked_quarantine == quarantine_id
                    and set(checked_admin) == set(admin_ids)
                    and set(checked_exempt) == set(exempt_ids)
                )
            if not validated:
                role_validation.validate_dry_run_release(
                    bot_bridge.find_guild(guild_id),
                    quarantine_id,
                    admin_role_ids=admin_ids,
                    exempt_role_ids=exempt_ids,
                )
        # 管理者/Mod・除外・隔離が、自動付与やロールパネル（誰でも取れる）と重ならないこと。
        # 実際に値が変わった項目だけを検査し、保存済みの旧データで無関係な保存を止めない。
        changed_roles: set[str] = set()
        for key, role_ids, current_values in (
            ("admin_role_ids", admin_ids, current.admin_role_ids),
            ("exempt_role_ids", exempt_ids, current.exempt_role_ids),
            ("quarantine_role_id", [quarantine_id], [current.quarantine_role_id]),
        ):
            if key in fields and set(role_ids) != set(current_values):
                changed_roles.add(key)
        if changed_roles:
            groups = await role_conflicts.current_role_groups(db, guild_id)
            groups["admin_role_ids"] = admin_ids
            groups["exempt_role_ids"] = exempt_ids
            groups["quarantine_role_id"] = [quarantine_id] if quarantine_id else []
            if problem := overlap_problem(groups, changed=changed_roles):
                raise ValueError(problem)
        # --- AI モデレーション（opt-in・ドライラン・しきい値・除外 CH） ---------
        ai_gray = (
            _coerce_threshold(fields["ai_gray_threshold"], field_name="AI グレー帯しきい値")
            if "ai_gray_threshold" in fields
            else current.ai_gray_threshold
        )
        ai_out = (
            _coerce_threshold(fields["ai_out_threshold"], field_name="AI アウト帯しきい値")
            if "ai_out_threshold" in fields
            else current.ai_out_threshold
        )
        validate_ai_thresholds(ai_gray, ai_out)
        ai_action = str(fields["ai_out_action"]) if "ai_out_action" in fields else current.ai_out_action
        if ai_action not in {"delete", "warn", "timeout"}:
            raise ValueError("AI アウト帯の処置は delete / warn / timeout のいずれかで指定してください。")
        ai_excluded = (
            _coerce_id_list(fields["ai_excluded_channel_ids"], field_name="AI 除外チャンネル ID")
            if "ai_excluded_channel_ids" in fields
            else list(current.ai_excluded_channel_ids)
        )
        # --- 不正 Bot 追加・外部 Bot/Webhook 監視 -----------------------------
        allowed_bots = (
            _coerce_id_list(fields["allowed_bot_ids"], field_name="許可 Bot ID")
            if "allowed_bot_ids" in fields
            else list(current.allowed_bot_ids)
        )
        allowed_webhooks = (
            _coerce_id_list(fields["allowed_webhook_ids"], field_name="許可 Webhook ID")
            if "allowed_webhook_ids" in fields
            else list(current.allowed_webhook_ids)
        )
        guard_excluded = (
            _coerce_id_list(fields["bot_guard_exempt_channel_ids"], field_name="監視除外チャンネル ID")
            if "bot_guard_exempt_channel_ids" in fields
            else list(current.bot_guard_exempt_channel_ids)
        )
        values = {
            "guild_id": guild_id,
            "preset": fields.get("preset", current.preset),
            "dry_run": int(bool(fields.get("dry_run", current.dry_run))),
            # 指定された項目だけを検証する（保存済みの旧値で無関係な更新を止めない）。
            "log_channel_id": (
                _coerce_id(fields["log_channel_id"], field_name="ログチャンネル ID")
                if "log_channel_id" in fields
                else current.log_channel_id
            ),
            "admin_role_ids": json.dumps(admin_ids),
            "exempt_role_ids": json.dumps(exempt_ids),
            "quarantine_role_id": quarantine_id,
            "overrides": json.dumps(fields.get("overrides", current.overrides), ensure_ascii=False),
            "ephemeral_public_commands": int(
                bool(fields.get("ephemeral_public_commands", current.ephemeral_public_commands))
            ),
            "ai_moderation_enabled": int(bool(fields.get("ai_moderation_enabled", current.ai_moderation_enabled))),
            "ai_dry_run": int(bool(fields.get("ai_dry_run", current.ai_dry_run))),
            "ai_excluded_channel_ids": json.dumps(ai_excluded),
            "ai_gray_threshold": ai_gray,
            "ai_out_threshold": ai_out,
            "ai_gray_heat": (
                _coerce_heat(fields["ai_gray_heat"], field_name="AI グレー帯の Heat")
                if "ai_gray_heat" in fields
                else current.ai_gray_heat
            ),
            "ai_out_heat": (
                _coerce_heat(fields["ai_out_heat"], field_name="AI アウト帯の Heat")
                if "ai_out_heat" in fields
                else current.ai_out_heat
            ),
            "ai_out_action": ai_action,
            "ai_min_confidence": (
                _coerce_confidence(fields["ai_min_confidence"], field_name="AI の確信度しきい値")
                if "ai_min_confidence" in fields
                else current.ai_min_confidence
            ),
            "anti_bot_add_enabled": int(bool(fields.get("anti_bot_add_enabled", current.anti_bot_add_enabled))),
            "allowed_bot_ids": json.dumps(allowed_bots),
            "bot_webhook_guard_enabled": int(
                bool(fields.get("bot_webhook_guard_enabled", current.bot_webhook_guard_enabled))
            ),
            "webhook_auto_delete_enabled": int(
                bool(fields.get("webhook_auto_delete_enabled", current.webhook_auto_delete_enabled))
            ),
            "allowed_webhook_ids": json.dumps(allowed_webhooks),
            "bot_guard_exempt_channel_ids": json.dumps(guard_excluded),
            "updated_at": _now(),
        }
        await conn.execute(
            """
                INSERT INTO guild_settings (
                    guild_id, preset, dry_run, log_channel_id, admin_role_ids,
                    exempt_role_ids, quarantine_role_id, overrides, ephemeral_public_commands,
                    ai_moderation_enabled, ai_dry_run, ai_excluded_channel_ids,
                    ai_gray_threshold, ai_out_threshold, ai_gray_heat, ai_out_heat,
                    ai_out_action, ai_min_confidence, anti_bot_add_enabled, allowed_bot_ids,
                    bot_webhook_guard_enabled, webhook_auto_delete_enabled,
                    allowed_webhook_ids, bot_guard_exempt_channel_ids, updated_at
                ) VALUES (
                    :guild_id, :preset, :dry_run, :log_channel_id, :admin_role_ids,
                    :exempt_role_ids, :quarantine_role_id, :overrides, :ephemeral_public_commands,
                    :ai_moderation_enabled, :ai_dry_run, :ai_excluded_channel_ids,
                    :ai_gray_threshold, :ai_out_threshold, :ai_gray_heat, :ai_out_heat,
                    :ai_out_action, :ai_min_confidence, :anti_bot_add_enabled, :allowed_bot_ids,
                    :bot_webhook_guard_enabled, :webhook_auto_delete_enabled,
                    :allowed_webhook_ids, :bot_guard_exempt_channel_ids, :updated_at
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
                    ai_moderation_enabled = excluded.ai_moderation_enabled,
                    ai_dry_run = excluded.ai_dry_run,
                    ai_excluded_channel_ids = excluded.ai_excluded_channel_ids,
                    ai_gray_threshold = excluded.ai_gray_threshold,
                    ai_out_threshold = excluded.ai_out_threshold,
                    ai_gray_heat = excluded.ai_gray_heat,
                    ai_out_heat = excluded.ai_out_heat,
                    ai_out_action = excluded.ai_out_action,
                    ai_min_confidence = excluded.ai_min_confidence,
                    anti_bot_add_enabled = excluded.anti_bot_add_enabled,
                    allowed_bot_ids = excluded.allowed_bot_ids,
                    bot_webhook_guard_enabled = excluded.bot_webhook_guard_enabled,
                    webhook_auto_delete_enabled = excluded.webhook_auto_delete_enabled,
                    allowed_webhook_ids = excluded.allowed_webhook_ids,
                    bot_guard_exempt_channel_ids = excluded.bot_guard_exempt_channel_ids,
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
                actor_id=audit.get("actor_id"),
                dev=bool(audit.get("dev")),
            )
        # 確定した設定は**トランザクション内で読んで**返す（commit 後の読み直しだけが失敗しても、
        # 保存済みの値を「保存していません」と報告しない）。commit 前の失敗は未保存のまま。
        cursor = await conn.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        committed = _row_to_settings(row) if row is not None else GuildSettings(guild_id=guild_id)
    return committed


async def delete_settings(db: Database, guild_id: int) -> None:
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM guild_settings WHERE guild_id = ?", (guild_id,))


# `update_id_list()` で追加・削除できる ID の一覧（列名は SQL に埋め込むため許可制にする）。
_ID_LIST_FIELDS: frozenset[str] = frozenset(
    {
        "allowed_bot_ids",
        "allowed_webhook_ids",
        "bot_guard_exempt_channel_ids",
    }
)
ID_LIST_MAX: int = 50


async def update_id_list(
    db: Database,
    guild_id: int,
    *,
    field: str,
    target_id: int,
    add: bool,
) -> tuple[GuildSettings, bool]:
    """ID の一覧へ 1 件追加・削除し、変更があったかを返す（読みと書きを 1 トランザクションで直結）。

    呼び出し側が読んだ古い一覧を丸ごと保存しないため、同時に別の管理者が別の ID を足しても
    上書きで失われない。上限（`ID_LIST_MAX`）を超える追加は `ValueError`。
    """
    if field not in _ID_LIST_FIELDS:
        raise ValueError(f"更新できない一覧です: {field}")
    target = _coerce_id(target_id, field_name="ID")
    if target is None:
        raise ValueError("ID を指定してください。")
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT OR IGNORE INTO guild_settings (guild_id, updated_at) VALUES (?, ?)",
            (int(guild_id), _now()),
        )
        cursor = await conn.execute(f"SELECT {field} FROM guild_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
        values = _safe_int_list(row[field]) if row is not None else []
        changed = False
        if add and target not in values:
            if len(values) >= ID_LIST_MAX:
                raise ValueError(f"一覧に追加できるのは {ID_LIST_MAX} 件までです。")
            values.append(target)
            changed = True
        elif not add and target in values:
            values.remove(target)
            changed = True
        if changed:
            await conn.execute(
                f"UPDATE guild_settings SET {field} = ?, updated_at = ? WHERE guild_id = ?",
                (json.dumps(values), _now(), int(guild_id)),
            )
    return await get_settings(db, guild_id), changed
