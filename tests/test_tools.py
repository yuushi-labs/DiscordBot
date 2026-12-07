from __future__ import annotations

import random

import pytest

from services import tools


def test_roll_dice_fixed_rng():
    result = tools.roll_dice("2d6+3", rng=random.Random(7))
    assert result.count == 2
    assert result.sides == 6
    assert result.modifier == 3
    assert len(result.rolls) == 2
    assert all(1 <= value <= 6 for value in result.rolls)
    assert result.total == sum(result.rolls) + 3
    assert result.notation == "2d6+3"


def test_roll_dice_defaults_and_negative_modifier():
    result = tools.roll_dice("d20-2", rng=random.Random(1))
    assert result.count == 1
    assert result.modifier == -2
    assert "- 2" in result.detail


@pytest.mark.parametrize("notation", ["", "abc", "0d6", "2d", "101d6", "d1", "2d6+", "2d6+10000"])
def test_roll_dice_rejects(notation):
    with pytest.raises(ValueError):
        tools.roll_dice(notation)


def test_parse_choices_and_choose():
    assert tools.parse_choices("A|B|C") == ["A", "B", "C"]
    assert tools.parse_choices("A\nB") == ["A", "B"]
    assert tools.choose("A|B", rng=random.Random(0)) in {"A", "B"}
    with pytest.raises(ValueError):
        tools.parse_choices("A")
    with pytest.raises(ValueError):
        tools.parse_choices("|".join(str(index) for index in range(11)))


def test_flip_coin():
    assert tools.flip_coin(rng=random.Random(0)) in {"表", "裏"}


def test_parse_color():
    assert tools.parse_color("#5865F2") == 0x5865F2
    assert tools.parse_color("5865f2") == 0x5865F2
    assert tools.parse_color("0x5865F2") == 0x5865F2
    assert tools.parse_color("") is None
    assert tools.parse_color(None) is None
    for invalid in ["#12345", "#GGGGGG", "blue"]:
        with pytest.raises(ValueError):
            tools.parse_color(invalid)


def test_normalize_embed():
    content = tools.normalize_embed(title=" お知らせ ", description="本文", color="#ff0000", footer="フッター")
    assert content.title == "お知らせ"
    assert content.color == 0xFF0000
    assert content.footer == "フッター"

    with pytest.raises(ValueError):
        tools.normalize_embed(title="", description="")
    with pytest.raises(ValueError):
        tools.normalize_embed(title="あ" * 300, description="x")
    with pytest.raises(ValueError):
        tools.normalize_embed(title="t", description="あ" * 5000)
