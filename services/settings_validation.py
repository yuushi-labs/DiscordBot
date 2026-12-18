"""ギルド設定の入力検証・正規化を 1 か所に集約する（Discord 非依存）。

Web ダッシュボード（`web/app.py`）・設定の保存層（`services/guild_settings.py`）・
Cog（`/setup` の Modal 等）で、ID・数値・しきい値の上書き・プリセット切替時の正規化の
**同じ基準**を使うための純粋関数だけを置く。既存の入口ごとのエラーメッセージは変えない。
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any, Protocol

from services import heat, role_validation, tuning

logger = logging.getLogger(__name__)

# しきい値を持つ段階（`tuning.STANDARD_THRESHOLDS` と同じ順序: 削除 → BAN）。
THRESHOLD_STAGES: tuple[str, ...] = tuple(tuning.STANDARD_THRESHOLDS)

# AI の Heat 加算の上限（Cog の Modal と保存層で共有する）。
AI_HEAT_MAX: float = 1000.0

# AI のアウト帯で選べる処置（`services.ai_moderation.OUT_ACTIONS` と同じ。循環 import を
# 避けるためここに定義し、テストで両者が一致することを確かめる）。
AI_OUT_ACTIONS: tuple[str, ...] = ("delete", "warn", "timeout")


class PresetSettings(Protocol):
    """プリセット正規化に必要な設定値（`guild_settings.GuildSettings` が満たす）。"""

    preset: str
    overrides: dict[str, Any]


# --------------------------------------------------------------------------- #
# ID・数値
# --------------------------------------------------------------------------- #
def _parse_id(value: Any, *, field_name: str, range_hint: str) -> int | None:
    """ID 入力を厳密に検証する（空は None、非数値・範囲外は `ValueError`）。

    `isdecimal()` だけを通す（`²`・`①` のような「数字に見えるが `int()` で読めない文字」で
    Python の内部メッセージを画面に出さない）。4300 桁を超える数字も `ValueError` にする。
    """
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
            number = int(text)
        except ValueError as exc:
            raise ValueError(f"{field_name} は数値の ID で指定してください。") from exc
    elif isinstance(value, int):
        number = value
    else:
        raise ValueError(f"{field_name} は数値の ID で指定してください。")
    if not 1 <= number <= tuning.MAX_SNOWFLAKE:
        raise ValueError(f"{field_name} の ID が範囲外です{range_hint}。")
    return number


def require_id(value: Any, *, field_name: str) -> int | None:
    """Web（フォーム・API）向けの ID 検証（範囲外は「〜 の ID が範囲外です。」）。"""
    return _parse_id(value, field_name=field_name, range_hint="")


def coerce_id(value: Any, *, field_name: str) -> int | None:
    """保存層（`guild_settings`）向けの ID 検証（範囲を含めた案内文を付ける）。"""
    return _parse_id(value, field_name=field_name, range_hint=f"（1〜{tuning.MAX_SNOWFLAKE}）")


def require_id_list(value: Any, *, field_name: str, max_items: int = 50) -> list[int]:
    """Web 向けの ID 配列の検証（カンマ・読点区切りの文字列も受ける）。重複は除く。"""
    if value is None:
        return []
    if isinstance(value, str):
        if not value.strip():
            return []
        items: list[Any] = [part for part in value.replace("、", ",").split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError(f"{field_name} は ID の配列で指定してください。")
    result: list[int] = []
    for item in items:
        number = require_id(item, field_name=field_name)
        if number is not None and number not in result:
            result.append(number)
    if len(result) > max_items:
        raise ValueError(f"{field_name} は {max_items} 個までです。")
    return result


def coerce_id_list(value: Any, *, field_name: str, max_items: int = 50) -> list[int]:
    """保存層向けの ID 配列の検証（文字列を 1 文字ずつ分解しないよう配列だけを受ける）。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field_name} は ID の配列で指定してください。")
    result: list[int] = []
    for item in value:
        number = coerce_id(item, field_name=field_name)
        if number is not None and number not in result:
            result.append(number)
    if len(result) > max_items:
        raise ValueError(f"{field_name} は {max_items} 個までです。")
    return result


def coerce_channel_id_list(value: Any, *, field_name: str, max_items: int = 50) -> list[int]:
    """除外チャンネル一覧などの ID 配列（1 以上・集合も可・重複は除く）。

    `services/logging.py` と `services/levels.py` で同じ実装を持っていたものを共通化した。
    既存のメッセージ（「〜 の ID が不正です。」）を維持する。
    """
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set)):
        raise ValueError(f"{field_name} は ID の配列で指定してください。")
    result: list[int] = []
    for item in value:
        if isinstance(item, bool):
            raise ValueError(f"{field_name} は数値の ID で指定してください。")
        try:
            number = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name} は数値の ID で指定してください。") from exc
        if number <= 0:
            raise ValueError(f"{field_name} の ID が不正です。")
        if number not in result:
            result.append(number)
    if len(result) > max_items:
        raise ValueError(f"{field_name} は {max_items} 個までです。")
    return result


def require_float(value: Any, *, field_name: str) -> float:
    """数値入力を検証する（空・非数値・無限は `ValueError`）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"{field_name} は数値を指定してください。")
    if isinstance(value, (list, dict, tuple, bool)):
        raise ValueError(f"{field_name} は数値を指定してください。")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} は数値を指定してください。") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field_name} は有限の数値を指定してください。")
    return number


# --------------------------------------------------------------------------- #
# 数値の上書き（減衰量・配点・しきい値）
# --------------------------------------------------------------------------- #
def clean_overrides(payload: dict[str, Any]) -> dict[str, Any]:
    """設定画面・API の入力を `guild_settings.merge_overrides()` に渡す部分上書きへ整える。

    数値への変換だけを行い、範囲・上限・段階順は保存層の `validate_overrides()` が検証する
    （従来の経路と同じメッセージになるよう、ここでは変換できない値だけを拒否する）。
    """
    overrides: dict[str, Any] = {}
    decay = payload.get("decay_per_minute")
    if decay not in (None, ""):
        if isinstance(decay, (list, dict, bool)):
            raise ValueError("減衰量は数値で指定してください。")
        try:
            overrides["decay_per_minute"] = float(decay)
        except (TypeError, ValueError) as exc:
            raise ValueError("減衰量は数値で指定してください。") from exc
    weights = payload.get("weights") or {}
    if not isinstance(weights, dict):
        raise ValueError("配点はオブジェクトで指定してください。")
    cleaned_weights: dict[str, float] = {}
    for key in tuning.HEAT_WEIGHTS:
        value = weights.get(key)
        if value in (None, ""):
            continue
        try:
            cleaned_weights[key] = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"配点 `{key}` は数値で指定してください。") from exc
    if cleaned_weights:
        overrides["weights"] = cleaned_weights
    thresholds = payload.get("thresholds") or {}
    if not isinstance(thresholds, dict):
        raise ValueError("しきい値はオブジェクトで指定してください。")
    cleaned_thresholds: dict[str, float | None] = {}
    for key in THRESHOLD_STAGES:
        value = thresholds.get(key)
        if value is None and key in thresholds:
            # 明示的な `None` は「この段階のしきい値の上書きを外す」（プリセットの値に戻す）。
            # `guild_settings.merge_overrides()` の `None`（解除）と同じ意味にそろえる。
            cleaned_thresholds[key] = None
            continue
        if value in (None, ""):
            continue
        try:
            cleaned_thresholds[key] = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"しきい値 `{key}` は数値で指定してください。") from exc
    if cleaned_thresholds:
        overrides["thresholds"] = cleaned_thresholds
    return overrides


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


def as_rendered(number: float) -> str:
    """画面（`web/templates/settings.html`）が `'%g' | format(...)` で出すのと同じ文字列にする。

    しきい値の入力欄は `%g`（有効数字 6 桁）で丸めた値を出すため、保存済みの上書きが
    小数以下を持つと画面の値も丸められる（例: `40.123456789` → `40.1235`）。
    画面をそのまま送り返しただけの値を「未編集」と判定するには、保存値ではなく
    画面に出ていた値で比べる必要がある。
    """
    return f"{number:g}"


def normalize_preset_thresholds(current: PresetSettings, payload: dict[str, Any]) -> list[str]:
    """厳しさ設定を変える送信で、未編集のしきい値をサーバー側でも新しい設定にそろえる。

    設定画面の JS（`web/static/app.js`）は厳しさ設定を変えたとき、利用者が手を入れて
    いないしきい値を新しいプリセットの値に書き換える。しかし JS が配信されない・無効・
    実行前の送信や、画面を通さないリクエストでは、画面に出ていた旧プリセットの値が
    そのまま `threshold_*` として届く。それを上書きとして保存すると、**全段階が旧設定の
    値で固定されて選んだ厳しさ設定が効かなくなる**。

    そこでプリセットが変わる送信では、しきい値が次のどちらかに一致する段階を「未編集」と
    みなし、`None`（上書きの解除）に置き換えて新しいプリセットの値を効かせる。比較は
    画面と同じ `%g` で丸めた値で行う（画面に出ていた値をそのまま送り返しただけの値を
    未編集と判定するため。`as_rendered()`）。

    - 旧プリセットで実際に使われていた値（`thresholds_for(current.preset, current.overrides)`
      ＝画面に出ていた値。既存の上書きを含む）
    - 新しいプリセットの既定値（JS が書き換えたはずの値）

    どちらの場合も「利用者がその段階を編集していない」と読める値なので、上書きを外して
    新しいプリセットの値を適用する（＝その段階の判定値は新しいプリセットの値に変わる。
    画面の「手を入れていないしきい値はその設定の値に切り替わります」と同じ振る舞い）。
    別の値に入力し直した段階だけは上書きとして残す（段階順の検証は呼び出し側の保存で行う）。

    `payload["thresholds"]` は**その場で書き換える**（該当段階を `None` にする。呼び出し側は
    そのまま `apply_guild_settings()` に渡し、`clean_overrides()` → `merge_overrides()` が
    上書きの解除として扱う）。戻り値は未編集として外した段階の一覧（画面の保存・API の
    保存の両方から呼ぶ）。
    """
    preset = payload.get("preset")
    thresholds = payload.get("thresholds")
    if preset is None or not isinstance(thresholds, dict) or not thresholds:
        return []
    preset = str(preset)
    if preset == current.preset:
        return []
    if preset not in tuning.PRESET_MULTIPLIERS:
        # 知らないプリセットは保存時に拒否する（ここで基準値を作らない）。
        return []
    old_effective = heat.thresholds_for(current.preset, current.overrides)
    new_default = heat.thresholds_for(preset, None)
    dropped: list[str] = []
    for stage in list(thresholds):
        try:
            stage_key = heat.Stage(str(stage))
        except ValueError:
            continue
        if stage_key not in old_effective:
            # `Stage` には `none`（段階なし）もあるが、しきい値を持つ段階ではない。
            # 実効しきい値に無い段階は触らず（保存側の `clean_overrides()` が無視する）。
            continue
        raw = thresholds[stage]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            # 数値でない値は保存時の検証で拒否する（ここでは触らない）。
            continue
        if not math.isfinite(value):
            continue
        rendered = as_rendered(value)
        unchanged = rendered == as_rendered(old_effective[stage_key]) or rendered == as_rendered(new_default[stage_key])
        if not unchanged:
            continue
        thresholds[stage] = None
        dropped.append(str(stage_key))
    if dropped:
        logger.info(
            "厳しさ設定を %s → %s に変えたため、未編集のしきい値をプリセットの値に切り替えます: %s",
            current.preset,
            preset,
            ", ".join(dropped),
        )
    return dropped


# --------------------------------------------------------------------------- #
# AI モデレーション設定
# --------------------------------------------------------------------------- #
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


def validate_ai_thresholds(gray: int, out: int) -> None:
    """グレー帯の下限 < アウト帯の下限であること（逆転・同値では帯が成立しない）。"""
    if gray >= out:
        raise ValueError("AI のグレー帯しきい値はアウト帯しきい値より小さくしてください。")


# --------------------------------------------------------------------------- #
# 設定ペイロード（Web の `apply_guild_settings` が使う純粋な検証）
# --------------------------------------------------------------------------- #
def parse_guild_settings_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """設定画面・API のペイロードから、保存できる項目だけを検証して取り出す。

    DB・Discord のライブ状態には触れない純粋な検証だけを行う（ロール・チャンネルの実在や
    権限の検証は呼び出し側が `role_validation` で行う）。エラーメッセージは従来の
    `web/app.py::apply_guild_settings()` と同じ。
    """
    fields: dict[str, Any] = {}
    if "preset" in payload:
        preset = str(payload.get("preset") or "standard")
        if preset not in tuning.PRESET_MULTIPLIERS:
            raise ValueError("厳しさ設定は relaxed / standard / strict のいずれかを指定してください。")
        fields["preset"] = preset
    if "dry_run" in payload:
        # 認可判定と同じ正規化を使う（`"TRUE"` を認可側だけ ON と読ませない）。
        fields["dry_run"] = role_validation.flag_enabled(payload.get("dry_run"))
    if "log_channel_id" in payload:
        fields["log_channel_id"] = require_id(payload.get("log_channel_id"), field_name="ログチャンネル")
    if "ephemeral_public_commands" in payload:
        fields["ephemeral_public_commands"] = role_validation.flag_enabled(payload.get("ephemeral_public_commands"))
    if "quarantine_role_id" in payload:
        fields["quarantine_role_id"] = require_id(payload.get("quarantine_role_id"), field_name="隔離ロール")
    # --- Jev AI モデレーション -------------------------------------------------
    if "ai_moderation_enabled" in payload:
        fields["ai_moderation_enabled"] = role_validation.flag_enabled(payload.get("ai_moderation_enabled"))
    if "ai_dry_run" in payload:
        fields["ai_dry_run"] = role_validation.flag_enabled(payload.get("ai_dry_run"))
    if "ai_excluded_channel_ids" in payload:
        fields["ai_excluded_channel_ids"] = require_id_list(
            payload.get("ai_excluded_channel_ids"), field_name="AI 除外チャンネル"
        )
    if "ai_gray_threshold" in payload:
        gray_threshold = require_id(payload.get("ai_gray_threshold"), field_name="AI 注意レベルのしきい値")
        # 範囲は保存層と同じ基準で先に確認する（エラーメッセージは保存層の項目名を使う）。
        fields["ai_gray_threshold"] = (
            check_ai_threshold(gray_threshold, field_name="AI グレー帯しきい値") if gray_threshold is not None else None
        )
    if "ai_out_threshold" in payload:
        out_threshold = require_id(payload.get("ai_out_threshold"), field_name="AI 違反レベルのしきい値")
        fields["ai_out_threshold"] = (
            check_ai_threshold(out_threshold, field_name="AI アウト帯しきい値") if out_threshold is not None else None
        )
    if "ai_gray_heat" in payload:
        gray_heat = require_float(payload.get("ai_gray_heat"), field_name="AI 注意レベルの加点")
        fields["ai_gray_heat"] = check_ai_heat(gray_heat, field_name="AI グレー帯の Heat")
    if "ai_out_heat" in payload:
        out_heat = require_float(payload.get("ai_out_heat"), field_name="AI 違反レベルの加点")
        fields["ai_out_heat"] = check_ai_heat(out_heat, field_name="AI アウト帯の Heat")
    if "ai_out_action" in payload:
        action = str(payload.get("ai_out_action") or "").strip()
        if action not in AI_OUT_ACTIONS:
            raise ValueError("AI 違反レベルの処置は delete / warn / timeout のいずれかを指定してください。")
        fields["ai_out_action"] = action
    if "ai_min_confidence" in payload:
        min_confidence = require_float(payload.get("ai_min_confidence"), field_name="AI の自信度しきい値")
        fields["ai_min_confidence"] = check_ai_confidence(min_confidence, field_name="AI の確信度しきい値")
    if "admin_role_ids" in payload:
        fields["admin_role_ids"] = require_id_list(
            payload.get("admin_role_ids"), field_name="管理者・モデレーターロール"
        )
    if "exempt_role_ids" in payload:
        fields["exempt_role_ids"] = require_id_list(payload.get("exempt_role_ids"), field_name="除外ロール")
    if any(key in payload for key in ("decay_per_minute", "weights", "thresholds")):
        fields["overrides"] = clean_overrides(payload)
    if not fields:
        raise ValueError("変更する項目を指定してください。")
    return fields


# --------------------------------------------------------------------------- #
# `/setup` の数値詳細 Modal（Cog）の入力
# --------------------------------------------------------------------------- #
def parse_heat_inputs(
    decay_text: Any,
    weights_text: Any,
    thresholds_text: Any,
    *,
    weight_keys: tuple[str, ...],
    threshold_keys: tuple[str, ...],
) -> dict[str, Any]:
    """`/setup` の数値詳細 Modal（カンマ区切りの数値）を上書き辞書へ変換する。

    形式・個数・0 以上の有限値・上限（`heat.MAX_*`）を Web と同じ基準で検証する
    （段階順の検証は保存層 `validate_overrides()` が行う）。
    """
    try:
        decay = float(str(decay_text).strip())
        weights = [float(part) for part in str(weights_text).split(",")]
        thresholds = [float(part) for part in str(thresholds_text).split(",")]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("数値の形式が正しくありません。") from exc
    if len(weights) != len(weight_keys) or len(thresholds) != len(threshold_keys):
        raise ValueError("個数が一致しません。")
    for value in (decay, *weights, *thresholds):
        if not math.isfinite(value) or value < 0:
            raise ValueError("0 以上の有限の数値にしてください。")
    # 上限を設ける（しきい値の巨大化でアンチスパムを無効化・配点で即 BAN 化させない）。
    if decay > heat.MAX_DECAY_PER_MINUTE or any(value > heat.MAX_WEIGHT for value in weights):
        raise ValueError("上限を超えています。")
    if any(value > heat.MAX_THRESHOLD for value in thresholds):
        raise ValueError("上限を超えています。")
    return {
        "decay_per_minute": decay,
        "weights": dict(zip(weight_keys, weights, strict=True)),
        "thresholds": dict(zip(threshold_keys, thresholds, strict=True)),
    }
