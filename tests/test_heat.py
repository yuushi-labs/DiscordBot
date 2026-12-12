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


def test_thresholds_must_be_monotonic():
    heat.validate_thresholds({"delete": 1.0, "warn": 2.0, "timeout": 3.0})
    # 隣接する同値は許可する。
    heat.validate_thresholds({"delete": 1.0, "warn": 1.0})
    with pytest.raises(ValueError):
        heat.validate_thresholds({"delete": 10.0, "warn": 5.0})
    with pytest.raises(ValueError):
        heat.validate_thresholds({"delete": -1.0})
    with pytest.raises(ValueError):
        heat.validate_thresholds({"delete": float("inf")})
    # 上限（全経路で共有）を超えるしきい値は保存できない。
    heat.validate_thresholds({"delete": heat.MAX_THRESHOLD})
    with pytest.raises(ValueError):
        heat.validate_thresholds({"delete": heat.MAX_THRESHOLD + 1})


def test_sanitize_overrides_drops_broken_thresholds():
    broken = {"thresholds": {"delete": 10.0, "warn": 5.0}, "weights": {"invite": 9.0}}
    cleaned = heat.sanitize_overrides(broken)
    assert "thresholds" not in cleaned
    assert cleaned["weights"] == {"invite": 9.0}
    valid = {"thresholds": {"delete": 1.0, "warn": 2.0}}
    assert heat.sanitize_overrides(valid) == valid


def test_sanitize_overrides_drops_values_over_the_shared_caps():
    # 保存済みの手作業・別経路の値が上限を超えていても判定に使わない。
    cleaned = heat.sanitize_overrides(
        {
            "decay_per_minute": heat.MAX_DECAY_PER_MINUTE + 1,
            "weights": {"invite": heat.MAX_WEIGHT + 1, "link": 2.0},
            "thresholds": {"delete": heat.MAX_THRESHOLD + 1},
        }
    )
    assert "decay_per_minute" not in cleaned
    assert cleaned["weights"] == {"link": 2.0}
    assert "thresholds" not in cleaned


def test_first_ban_requires_prior_stage():
    # 初回の違反では BAN しない（前提が無ければ手前の段階を 1 つ進める）。
    assert heat.effective_stage(Stage.BAN, set()) is Stage.WARN
    assert heat.effective_stage(Stage.BAN, {"warn"}) is Stage.BAN
    assert heat.effective_stage(Stage.KICK, set()) is Stage.KICK


def test_cap_stage_without_quarantine_role():
    # 隔離ロール未設定のサーバーではタイムアウトまでに制限する（SPEC 9.5 Step 4）。
    assert heat.cap_stage(Stage.QUARANTINE, quarantine_available=False) is Stage.TIMEOUT
    assert heat.cap_stage(Stage.KICK, quarantine_available=False) is Stage.TIMEOUT
    assert heat.cap_stage(Stage.BAN, quarantine_available=False) is Stage.TIMEOUT
    assert heat.cap_stage(Stage.TIMEOUT, quarantine_available=False) is Stage.TIMEOUT
    assert heat.cap_stage(Stage.DELETE, quarantine_available=False) is Stage.DELETE
    # 隔離ロールがあればそのまま。
    assert heat.cap_stage(Stage.BAN, quarantine_available=True) is Stage.BAN


def test_ban_level_repeats_keep_escalating():
    # BAN 水準の Heat が続く設定でも、DELETE のまま止まらず次の段階へ進む。
    assert heat.effective_stage(Stage.BAN, {"delete"}) is Stage.WARN
    # 手前の段階を一度実行していれば（前提を満たせば）、以降は BAN まで進める。
    assert heat.effective_stage(Stage.BAN, {"delete", "warn"}) is Stage.BAN
    assert heat.effective_stage(Stage.BAN, {"timeout"}) is Stage.BAN
    assert heat.effective_stage(Stage.BAN, {"warn", "timeout", "quarantine", "kick"}) is Stage.BAN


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


async def test_parallel_violations_are_not_lost(db):
    import asyncio

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    results = await asyncio.gather(
        *(heat.register_violation(db, 1, 3, 1.0, preset="standard", now=t0) for _ in range(20))
    )
    total = await heat.get_heat(db, 1, 3, now=t0)
    assert total == pytest.approx(20.0)
    assert results[-1][0] == pytest.approx(20.0)


async def test_get_heat_decays_and_reset(db):
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    await heat.register_violation(db, 1, 2, 10.0, preset="standard", now=t0)
    value = await heat.get_heat(db, 1, 2, now=t0 + timedelta(seconds=120))
    assert value == pytest.approx(8.0)
    await heat.reset_heat(db, 1, 2)
    assert await heat.get_heat(db, 1, 2, now=t0) == 0.0
