from __future__ import annotations

import pytest

from services import guild_settings
from services.guild_settings import get_settings, has_settings, update_settings


async def test_defaults_without_row(db):
    settings = await get_settings(db, 100)
    assert settings.guild_id == 100
    assert settings.preset == "standard"
    assert settings.dry_run is True
    assert settings.admin_role_ids == []
    assert settings.exempt_role_ids == []
    assert settings.quarantine_role_id is None
    assert settings.overrides == {}
    assert await has_settings(db, 100) is False


async def test_partial_update_persists(db):
    settings = await update_settings(
        db,
        100,
        preset="strict",
        dry_run=False,
        log_channel_id=555,
        admin_role_ids=[1, 2],
        exempt_role_ids=[3],
        quarantine_role_id=9,
    )
    assert settings.preset == "strict"
    assert settings.dry_run is False
    assert settings.log_channel_id == 555
    assert settings.admin_role_ids == [1, 2]
    assert settings.exempt_role_ids == [3]
    assert settings.quarantine_role_id == 9
    assert await has_settings(db, 100) is True

    updated = await update_settings(db, 100, dry_run=True)
    assert updated.dry_run is True
    assert updated.preset == "strict"  # 触っていない項目は維持
    assert updated.admin_role_ids == [1, 2]


async def test_overrides_round_trip(db):
    overrides = {"weights": {"invite": 9.0}, "thresholds": {"delete": 2.0}, "decay_per_minute": 0.5}
    await update_settings(db, 100, overrides=overrides)
    loaded = await get_settings(db, 100)
    assert loaded.overrides == overrides


async def test_unknown_preset_rejected(db):
    with pytest.raises(ValueError):
        await update_settings(db, 100, preset="turbo")


async def test_unknown_field_rejected(db):
    with pytest.raises(ValueError):
        await update_settings(db, 100, nope=1)


async def test_delete_settings(db):
    await update_settings(db, 100, preset="relaxed")
    assert await has_settings(db, 100) is True
    await guild_settings.delete_settings(db, 100)
    assert await has_settings(db, 100) is False
