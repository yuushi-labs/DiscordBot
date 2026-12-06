from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services import duration


def test_parse_single_units():
    assert duration.parse_duration("30s") == 30
    assert duration.parse_duration("10m") == 600
    assert duration.parse_duration("2h") == 7200
    assert duration.parse_duration("1d") == 86400


def test_parse_combined_and_case_insensitive():
    assert duration.parse_duration("1h30m") == 5400
    assert duration.parse_duration("1D2H") == 93600


@pytest.mark.parametrize(
    "text",
    ["", "abc", "10", "10x", "m10", "10m20", "-5m", "0m", "999999d", "5 s s"],
)
def test_parse_rejects_invalid(text):
    with pytest.raises(ValueError):
        duration.parse_duration(text)


def test_parse_respects_minimum_and_maximum():
    with pytest.raises(ValueError):
        duration.parse_duration("5s", minimum=10)
    with pytest.raises(ValueError):
        duration.parse_duration("400d", maximum=duration.MAX_SECONDS)


def test_format_duration():
    assert duration.format_duration(5) == "5秒"
    assert duration.format_duration(90) == "1分"
    assert duration.format_duration(3661) == "1時間1分"
    assert duration.format_duration(2 * 86400 + 3 * 3600) == "2日3時間"
    assert duration.format_duration(-5) == "0秒"


def test_duration_dataclass_text():
    assert duration.Duration(3600).text == "1時間"
    assert datetime.now(UTC) is not None
