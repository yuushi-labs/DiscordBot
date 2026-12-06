from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services import heat
from services.heat import Stage


def test_decay_heat_never_negative():
    assert heat.decay_heat(10.0, 60.0, 1.0) == pytest.approx(9.0)
    assert heat.decay_heat(1.0, 600.0, 1.0) == 0.0
    assert heat.decay_heat(5.0, 0.0, 1.0) == 5.0


def test_preset_multipliers_ordering():
    relaxed = heat.thresholds_for("relaxed")
    standard = heat.thresholds_for("standard")
    strict = heat.thresholds_for("strict")
    for stage in (Stage.DELETE, Stage.WARN, Stage.TIMEOUT, Stage.QUARANTINE, Stage.KICK, Stage.BAN):
        assert relaxed[stage] > standard[stage] > strict[stage]
    assert standard[Stage.DELETE] == pytest.approx(4.0)
    assert relaxed[Stage.DELETE] == pytest.approx(6.0)
    assert strict[Stage.DELETE] == pytest.approx(2.6)


def test_stage_boundaries():
    assert heat.stage_for_heat(3.99, "standard") is Stage.NONE
    assert heat.stage_for_heat(4.0, "standard") is Stage.DELETE
    assert heat.stage_for_heat(7.0, "standard") is Stage.WARN
    assert heat.stage_for_heat(11.99, "standard") is Stage.WARN
    assert heat.stage_for_heat(12.0, "standard") is Stage.TIMEOUT
    assert heat.stage_for_heat(18.0, "standard") is Stage.QUARANTINE
    assert heat.stage_for_heat(26.0, "standard") is Stage.KICK
    assert heat.stage_for_heat(34.0, "standard") is Stage.BAN
    assert heat.stage_for_heat(9999.0, "standard") is Stage.BAN


def test_overrides_apply_to_thresholds_and_weights():
    overrides = {"thresholds": {"delete": 1.0}, "weights": {"invite": 9.0}, "decay_per_minute": 2.0}
    assert heat.thresholds_for("standard", overrides)[Stage.DELETE] == 1.0
    assert heat.stage_for_heat(1.0, "standard", overrides) is Stage.DELETE
    assert heat.weights_for(overrides)["invite"] == 9.0
    assert heat.decay_per_minute(overrides) == 2.0


async def test_register_violation_accumulates_and_decays(db):
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    total, stage = await heat.register_violation(db, 1, 2, 5.0, preset="standard", now=t0)
    assert total == pytest.approx(5.0)
    assert stage is Stage.DELETE

    total, stage = await heat.register_violation(db, 1, 2, 5.0, preset="standard", now=t0 + timedelta(seconds=60))
    assert total == pytest.approx(9.0)  # 5 - 1（60 秒減衰）+ 5
    assert stage is Stage.WARN

    total, stage = await heat.register_violation(db, 1, 2, 30.0, preset="standard", now=t0 + timedelta(seconds=120))
    assert total == pytest.approx(38.0)  # 9 - 1 + 30
    assert stage is Stage.BAN


async def test_get_heat_decays_and_reset(db):
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    await heat.register_violation(db, 1, 2, 10.0, preset="standard", now=t0)
    value = await heat.get_heat(db, 1, 2, now=t0 + timedelta(seconds=120))
    assert value == pytest.approx(8.0)
    await heat.reset_heat(db, 1, 2)
    assert await heat.get_heat(db, 1, 2, now=t0) == 0.0
