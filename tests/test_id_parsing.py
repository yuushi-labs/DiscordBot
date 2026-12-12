"""ID の数値変換の回帰テスト（第 3 弾の総点検）。

`str.isdigit()` は `²` `①` のような「数字に見えるが `int()` で読めない文字」も True に
なるため、そのまま `int()` に渡すと Python の内部メッセージ（`invalid literal for int()
with base 10: ...`）が利用者向けの案内として画面・Embed に出てしまっていた。
十進数字（`isdecimal()`）だけを通し、読めない値は日本語の案内にすることを固定する。
"""

from __future__ import annotations

import pytest

from cogs.ui import parse_message_id
from services import backup as backup_service
from services import guild_settings, rolepanel


@pytest.mark.parametrize(
    "value",
    ["²", "①", "1e5", "abc", "12a", "-1", "1.5", "²" * 18, "①" * 18],
)
def test_parse_message_id_rejects_unreadable_values_with_friendly_error(value):
    with pytest.raises(ValueError) as error:
        parse_message_id(value)
    assert str(error.value) == "メッセージ ID は 17〜20 桁程度の数字で指定してください。"
    assert "invalid literal" not in str(error.value)


def test_parse_message_id_accepts_normal_digits():
    assert parse_message_id("123456789012345678") == 123456789012345678


@pytest.mark.parametrize("value", ["²", "①", "abc"])
def test_guild_settings_rejects_unreadable_ids_with_friendly_error(value):
    with pytest.raises(ValueError) as error:
        guild_settings._coerce_id(value, field_name="隔離ロール")
    assert str(error.value) == "隔離ロール は数値の ID で指定してください。"
    assert "invalid literal" not in str(error.value)


@pytest.mark.parametrize("value", ["²", "①", "-3", "x", ""])
def test_rolepanel_ref_still_rejects_unreadable_values(value):
    with pytest.raises(ValueError) as error:
        rolepanel.parse_panel_ref(value)
    assert "パネルID" in str(error.value)
    assert "invalid literal" not in str(error.value)


def test_backup_sort_key_survives_unreadable_ids():
    # 壊れた値でも並べ替えで例外にしない（数字は数値として、それ以外は文字列として扱う）。
    key = backup_service._list_sort_key({"id": "²"})
    assert key == ("id", 1, "²")
    assert backup_service._list_sort_key({"id": "12"}) == ("id", 0, 12)


@pytest.mark.parametrize("builder", ["coerce", "sort"])
def test_huge_digit_strings_do_not_leak_internal_errors(builder):
    """4300 桁を超える数字でも、Python の変換上限メッセージを出さない。"""
    huge = "1" * 5000
    if builder == "coerce":
        with pytest.raises(ValueError) as error:
            guild_settings._coerce_id(huge, field_name="隔離ロール")
        assert str(error.value) == "隔離ロール は数値の ID で指定してください。"
        assert "Exceeds the limit" not in str(error.value)
    else:
        # 並べ替えは例外にせず、文字列として扱う（バックアップの一覧・差分を止めない）。
        assert backup_service._list_sort_key({"id": huge}) == ("id", 1, huge)
