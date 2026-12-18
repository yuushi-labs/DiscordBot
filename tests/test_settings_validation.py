"""設定検証のサービス層整理（評価 MD 改善計画 修正案 8 第 1 弾）の単体・回帰テスト。

`services/settings_validation.py` に集めた ID・数値・上書き・プリセット正規化・AI 設定・
設定ペイロード・`/setup` 数値 Modal の検証を、既存のメッセージ互換も含めて固定する。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import pytest

from services import ai_moderation, guild_settings, heat, settings_validation, tuning
from web.app import _require_int, _require_int_list


@dataclass
class _Settings:
    preset: str = "standard"
    overrides: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# ID・数値
# --------------------------------------------------------------------------- #
def test_require_id_and_coerce_id_keep_each_message():
    assert settings_validation.require_id(None, field_name="ID") is None
    assert settings_validation.require_id("  ", field_name="ID") is None
    assert settings_validation.require_id("１２３", field_name="ID") == 123
    assert settings_validation.coerce_id("42", field_name="ID") == 42
    for value in (True, "abc", "²", "1.5", 1.5, [1], {"a": 1}):
        with pytest.raises(ValueError, match="ID は数値の ID で指定してください。") as error:
            settings_validation.require_id(value, field_name="ID")
        assert "invalid literal" not in str(error.value)
    with pytest.raises(ValueError) as web_error:
        settings_validation.require_id("9" * 30, field_name="ログ")
    assert str(web_error.value) == "ログ の ID が範囲外です。"
    with pytest.raises(ValueError) as service_error:
        settings_validation.coerce_id("9" * 30, field_name="ログ")
    assert str(service_error.value) == f"ログ の ID が範囲外です（1〜{tuning.MAX_SNOWFLAKE}）。"
    with pytest.raises(ValueError):
        settings_validation.require_id("9" * 4400, field_name="ログ")


def test_require_id_list_accepts_csv_and_dedupes_and_limits():
    assert settings_validation.require_id_list(None, field_name="ロール") == []
    assert settings_validation.require_id_list("  ", field_name="ロール") == []
    assert settings_validation.require_id_list("1, 2、1, 3", field_name="ロール") == [1, 2, 3]
    assert settings_validation.require_id_list(["4", 4, None, " 5 "], field_name="ロール") == [4, 5]
    with pytest.raises(ValueError, match="ロール は ID の配列で指定してください。") as error:
        settings_validation.require_id_list({"1": 2}, field_name="ロール")
    assert "ロール" in str(error.value)
    with pytest.raises(ValueError, match="ロール は 50 個までです。"):
        settings_validation.require_id_list(list(range(1, 52)), field_name="ロール")


def test_coerce_id_list_rejects_strings_and_accepts_tuples():
    assert settings_validation.coerce_id_list(None, field_name="ID") == []
    assert settings_validation.coerce_id_list((1, "2", 1), field_name="ID") == [1, 2]
    for value in ("123", b"123", 123, {"a": 1}):
        with pytest.raises(ValueError, match="ID は ID の配列で指定してください。"):
            settings_validation.coerce_id_list(value, field_name="ID")
    with pytest.raises(ValueError, match="ID は 50 個までです。"):
        settings_validation.coerce_id_list(list(range(1, 52)), field_name="ID")


def test_coerce_channel_id_list_keeps_legacy_rules():
    assert settings_validation.coerce_channel_id_list(None, field_name="除外") == []
    assert settings_validation.coerce_channel_id_list([3, 1, 3], field_name="除外") == [3, 1]
    assert sorted(settings_validation.coerce_channel_id_list({3, 1}, field_name="除外")) == [1, 3]
    with pytest.raises(ValueError, match="除外 は ID の配列で指定してください。"):
        settings_validation.coerce_channel_id_list("12", field_name="除外")
    for value in (True, "abc", object()):
        with pytest.raises(ValueError):
            settings_validation.coerce_channel_id_list([value], field_name="除外")
    with pytest.raises(ValueError, match="除外 の ID が不正です。"):
        settings_validation.coerce_channel_id_list([0], field_name="除外")
    with pytest.raises(ValueError, match="除外 は 2 個までです。"):
        settings_validation.coerce_channel_id_list([1, 2, 3], field_name="除外", max_items=2)


def test_require_float_validates_finite_numbers():
    assert settings_validation.require_float("1.5", field_name="値") == 1.5
    assert settings_validation.require_float(3, field_name="値") == 3.0
    for value in (None, "", "  ", True, [1], {"a": 1}, "abc"):
        with pytest.raises(ValueError, match="値 は数値を指定してください。"):
            settings_validation.require_float(value, field_name="値")
    for value in ("inf", "Infinity", math.nan):
        with pytest.raises(ValueError, match="値 は有限の数値を指定してください。"):
            settings_validation.require_float(value, field_name="値")


# --------------------------------------------------------------------------- #
# 上書き・プリセット正規化
# --------------------------------------------------------------------------- #
def test_clean_overrides_converts_values_and_keeps_explicit_none():
    cleaned = settings_validation.clean_overrides(
        {
            "decay_per_minute": "1.5",
            "weights": {"rapid": "2", "invite": None, "unknown": 9},
            "thresholds": {"warn": "8.5", "delete": None, "unknown": 1},
        }
    )
    assert cleaned == {
        "decay_per_minute": 1.5,
        "weights": {"rapid": 2.0},
        "thresholds": {"warn": 8.5, "delete": None},
    }
    assert settings_validation.clean_overrides({"weights": {}, "thresholds": {}}) == {}


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"decay_per_minute": True}, "減衰量は数値で指定してください。"),
        ({"decay_per_minute": "abc"}, "減衰量は数値で指定してください。"),
        ({"weights": [1]}, "配点はオブジェクトで指定してください。"),
        ({"weights": {"rapid": "abc"}}, "配点 `rapid` は数値で指定してください。"),
        ({"thresholds": [1]}, "しきい値はオブジェクトで指定してください。"),
        ({"thresholds": {"warn": "abc"}}, "しきい値 `warn` は数値で指定してください。"),
    ],
)
def test_clean_overrides_errors(payload: dict[str, Any], message: str):
    with pytest.raises(ValueError) as error:
        settings_validation.clean_overrides(payload)
    assert str(error.value) == message


@pytest.mark.parametrize(
    "overrides",
    [
        "not-a-dict",
        ["decay_per_minute"],
        {"unknown_key": 1},
        {"decay_per_minute": [1]},
        {"decay_per_minute": "abc"},
        {"decay_per_minute": -1},
        {"decay_per_minute": float("inf")},
        {"weights": ["spam"]},
        {"weights": {"unknown_rule": 1}},
        {"weights": {"rapid": True}},
        {"weights": {"rapid": "abc"}},
        {"weights": {"rapid": -1}},
        {"thresholds": ["a"]},
        {"thresholds": {"warn": 1, "delete": 2}},
        {"x": "y" * 5000},
    ],
)
def test_validate_overrides_rejects_bad_values(overrides: Any):
    with pytest.raises(ValueError):
        settings_validation.validate_overrides(overrides)


def test_validate_overrides_accepts_valid_values():
    payload = {"decay_per_minute": 1, "weights": {"rapid": 2}, "thresholds": {"delete": 4}}
    assert settings_validation.validate_overrides(payload) == payload
    assert settings_validation.validate_overrides({}) == {}


def test_as_rendered_matches_screen_precision():
    assert settings_validation.as_rendered(40.123456789) == "40.1235"
    assert settings_validation.as_rendered(4.0) == "4"


def test_normalize_preset_thresholds_matches_old_and_new_preset_values():
    current = _Settings(preset="standard")
    old = {str(stage): value for stage, value in heat.thresholds_for("standard", None).items()}
    new = {str(stage): value for stage, value in heat.thresholds_for("strict", None).items()}
    payload = {"preset": "strict", "thresholds": {**old, "warn": 1.0}}
    dropped = settings_validation.normalize_preset_thresholds(current, payload)
    assert set(dropped) == set(old) - {"warn"}
    assert payload["thresholds"]["warn"] == 1.0
    assert payload["thresholds"]["delete"] is None
    # 新しいプリセットの既定値（JS が書き換えた後）も未編集として外す。
    payload2 = {"preset": "strict", "thresholds": dict(new)}
    assert set(settings_validation.normalize_preset_thresholds(current, payload2)) == set(new)


def test_normalize_preset_thresholds_ignores_invalid_or_unchanged_input():
    current = _Settings(preset="standard")
    assert settings_validation.normalize_preset_thresholds(current, {}) == []
    assert (
        settings_validation.normalize_preset_thresholds(current, {"preset": "standard", "thresholds": {"warn": 7}})
        == []
    )
    assert (
        settings_validation.normalize_preset_thresholds(current, {"preset": "unknown", "thresholds": {"warn": 7}}) == []
    )
    payload = {"preset": "strict", "thresholds": {"none": 1, "warn": "abc", "delete": float("inf")}}
    assert settings_validation.normalize_preset_thresholds(current, payload) == []
    assert payload["thresholds"]["warn"] == "abc"
    assert payload["thresholds"]["delete"] == float("inf")


# --------------------------------------------------------------------------- #
# 設定ペイロード・AI 検証・Cog の数値入力
# --------------------------------------------------------------------------- #
def test_parse_guild_settings_payload_maps_all_supported_fields():
    payload = {
        "preset": "strict",
        "dry_run": "1",
        "log_channel_id": "123",
        "ephemeral_public_commands": "false",
        "quarantine_role_id": "",
        "ai_moderation_enabled": True,
        "ai_dry_run": "0",
        "ai_excluded_channel_ids": [1, "2", 1],
        "ai_gray_threshold": "40",
        "ai_out_threshold": 70,
        "ai_gray_heat": "3.5",
        "ai_out_heat": 8,
        "ai_out_action": " warn ",
        "ai_min_confidence": "0.6",
        "admin_role_ids": "1,2",
        "exempt_role_ids": [3],
        "decay_per_minute": "1.5",
        "weights": {"rapid": "2"},
        "thresholds": {"warn": "8"},
    }
    fields = settings_validation.parse_guild_settings_payload(payload)
    assert fields["preset"] == "strict"
    assert fields["dry_run"] is True
    assert fields["log_channel_id"] == 123
    assert fields["ephemeral_public_commands"] is False
    assert fields["quarantine_role_id"] is None
    assert fields["ai_moderation_enabled"] is True
    assert fields["ai_dry_run"] is False
    assert fields["ai_excluded_channel_ids"] == [1, 2]
    assert fields["ai_gray_threshold"] == 40
    assert fields["ai_out_threshold"] == 70
    assert fields["ai_gray_heat"] == 3.5
    assert fields["ai_out_heat"] == 8.0
    assert fields["ai_out_action"] == "warn"
    assert fields["ai_min_confidence"] == 0.6
    assert fields["admin_role_ids"] == [1, 2]
    assert fields["exempt_role_ids"] == [3]
    assert fields["overrides"] == {
        "decay_per_minute": 1.5,
        "weights": {"rapid": 2.0},
        "thresholds": {"warn": 8.0},
    }


def test_parse_guild_settings_payload_errors_and_default_preset():
    assert settings_validation.parse_guild_settings_payload({"preset": None})["preset"] == "standard"
    with pytest.raises(ValueError, match="厳しさ設定は relaxed / standard / strict"):
        settings_validation.parse_guild_settings_payload({"preset": "extreme"})
    with pytest.raises(ValueError, match="AI 違反レベルの処置は"):
        settings_validation.parse_guild_settings_payload({"ai_out_action": ""})
    with pytest.raises(ValueError, match="変更する項目を指定してください。"):
        settings_validation.parse_guild_settings_payload({"csrf": "token"})
    # 空の AI しきい値は従来どおり保存層で「1〜99 の整数」として拒否される。
    assert settings_validation.parse_guild_settings_payload({"ai_gray_threshold": None}) == {"ai_gray_threshold": None}


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"ai_gray_threshold": 1000}, "AI グレー帯しきい値 は 1〜99 で指定してください。"),
        ({"ai_out_threshold": 1000}, "AI アウト帯しきい値 は 1〜99 で指定してください。"),
        ({"ai_gray_heat": -1}, "AI グレー帯の Heat は 0〜1000 の数値で指定してください。"),
        ({"ai_out_heat": 2000}, "AI アウト帯の Heat は 0〜1000 の数値で指定してください。"),
        ({"ai_min_confidence": 1.5}, "AI の確信度しきい値 は 0〜1 の数値で指定してください。"),
    ],
)
def test_parse_guild_settings_payload_enforces_ai_ranges_with_storage_messages(payload: dict[str, Any], message: str):
    """AI の範囲（1〜99 / 0〜1000 / 0〜1）を保存層と同じ基準・同じ文面で先に拒否する。"""
    with pytest.raises(ValueError) as error:
        settings_validation.parse_guild_settings_payload(payload)
    assert str(error.value) == message


def test_ai_validators_are_shared_and_consistent():
    assert settings_validation.AI_OUT_ACTIONS == ai_moderation.OUT_ACTIONS
    assert settings_validation.check_ai_threshold("99") == 99
    assert settings_validation.check_ai_heat("0") == 0.0
    assert settings_validation.check_ai_confidence("1") == 1.0
    with pytest.raises(ValueError):
        settings_validation.check_ai_threshold(True)
    with pytest.raises(ValueError):
        settings_validation.check_ai_threshold(100)
    with pytest.raises(ValueError):
        settings_validation.check_ai_heat(-1)
    with pytest.raises(ValueError):
        settings_validation.check_ai_heat(settings_validation.AI_HEAT_MAX + 1)
    with pytest.raises(ValueError):
        settings_validation.check_ai_confidence(1.1)
    settings_validation.validate_ai_thresholds(10, 90)
    with pytest.raises(ValueError, match="グレー帯しきい値はアウト帯しきい値より小さく"):
        settings_validation.validate_ai_thresholds(10, 10)
    # 既存の入口名は同じ実装を指す（互換）。
    assert guild_settings.check_ai_threshold is settings_validation.check_ai_threshold
    assert _require_int is settings_validation.require_id
    assert _require_int_list is settings_validation.require_id_list


def test_parse_heat_inputs_shares_bounds_with_web():
    overrides = settings_validation.parse_heat_inputs(
        " 1.5 ",
        "1,2,3,4,5",
        "4,7,12,18,26,34",
        weight_keys=("invite", "everyone", "mass_mention", "emoji", "link"),
        threshold_keys=("delete", "warn", "timeout", "quarantine", "kick", "ban"),
    )
    assert overrides == {
        "decay_per_minute": 1.5,
        "weights": {"invite": 1.0, "everyone": 2.0, "mass_mention": 3.0, "emoji": 4.0, "link": 5.0},
        "thresholds": {
            "delete": 4.0,
            "warn": 7.0,
            "timeout": 12.0,
            "quarantine": 18.0,
            "kick": 26.0,
            "ban": 34.0,
        },
    }


@pytest.mark.parametrize(
    ("decay", "weights", "thresholds", "message"),
    [
        ("abc", "1,2,3,4,5", "4,7,12,18,26,34", "数値の形式が正しくありません。"),
        ("1", "1,2", "4,7,12,18,26,34", "個数が一致しません。"),
        ("1", "1,2,3,4,5", "1,2,3,4,5,6,7", "個数が一致しません。"),
        ("-1", "1,2,3,4,5", "4,7,12,18,26,34", "0 以上の有限の数値にしてください。"),
        ("inf", "1,2,3,4,5", "4,7,12,18,26,34", "0 以上の有限の数値にしてください。"),
        (str(heat.MAX_DECAY_PER_MINUTE + 1), "1,2,3,4,5", "4,7,12,18,26,34", "上限を超えています。"),
        ("1", f"1,2,3,4,{heat.MAX_WEIGHT + 1}", "4,7,12,18,26,34", "上限を超えています。"),
        ("1", "1,2,3,4,5", f"4,7,12,18,26,{heat.MAX_THRESHOLD + 1}", "上限を超えています。"),
    ],
)
def test_parse_heat_inputs_rejects_invalid_input(decay: str, weights: str, thresholds: str, message: str):
    with pytest.raises(ValueError) as error:
        settings_validation.parse_heat_inputs(
            decay,
            weights,
            thresholds,
            weight_keys=("invite", "everyone", "mass_mention", "emoji", "link"),
            threshold_keys=("delete", "warn", "timeout", "quarantine", "kick", "ban"),
        )
    assert str(error.value) == message
