from __future__ import annotations

import asyncio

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
        # 隔離ロール付きでドライランを OFF にする保存は管理者確認が必要（保存層で検査）。
        dry_run_disable_authorized=True,
        dry_run_disable_role_validated=True,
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


async def test_parallel_partial_updates_keep_both_fields(db):
    await update_settings(db, 100, preset="standard")
    await asyncio.gather(
        update_settings(db, 100, log_channel_id=777),
        update_settings(db, 100, quarantine_role_id=888),
    )
    settings = await get_settings(db, 100)
    assert settings.log_channel_id == 777
    assert settings.quarantine_role_id == 888


async def test_overrides_round_trip(db):
    overrides = {"weights": {"invite": 9.0}, "thresholds": {"delete": 2.0}, "decay_per_minute": 0.5}
    await update_settings(db, 100, overrides=overrides)
    loaded = await get_settings(db, 100)
    assert loaded.overrides == overrides


async def test_invalid_overrides_rejected(db):
    with pytest.raises(ValueError):
        await update_settings(db, 100, overrides={"thresholds": {"delete": 10.0, "warn": 5.0}})
    with pytest.raises(ValueError):
        await update_settings(db, 100, overrides={"weights": {"invite": -1}})
    with pytest.raises(ValueError):
        await update_settings(db, 100, overrides={"decay_per_minute": float("nan")})
    assert await has_settings(db, 100) is False


async def test_saved_invalid_thresholds_are_ignored_on_load(db):
    # 古い DB に不正値が残っていても、読み込み時にしきい値上書きだけを無視する。
    await update_settings(db, 100, preset="standard")
    await db.conn.execute(
        "UPDATE guild_settings SET overrides = ? WHERE guild_id = ?",
        ('{"thresholds": {"delete": 10.0, "warn": 5.0}}', 100),
    )
    await db.conn.commit()
    settings = await get_settings(db, 100)
    assert "thresholds" not in settings.overrides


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


async def test_ephemeral_public_commands_defaults_off(db):
    settings = await get_settings(db, 100)
    assert settings.ephemeral_public_commands is False


async def test_ephemeral_public_commands_round_trip(db):
    updated = await update_settings(db, 100, ephemeral_public_commands=True)
    assert updated.ephemeral_public_commands is True
    # 他の項目を更新しても保持される。
    again = await update_settings(db, 100, dry_run=False)
    assert again.ephemeral_public_commands is True
    assert (await get_settings(db, 100)).ephemeral_public_commands is True

    off = await update_settings(db, 100, ephemeral_public_commands=False)
    assert off.ephemeral_public_commands is False


async def test_a_quarantine_role_validated_under_dry_run_is_not_saved_after_it_turned_off(db):
    """ドライラン ON を前提に検証した隔離ロールを、OFF に変わったあとの保存で有効にしない。

    別の保存がドライランを OFF にした（実処置が動く）あとでは、解除の認可・隔離ロールの
    再検証を経ていない値を保存しない。他の項目は保存し、「保存した」と偽らない
    （呼び出し側は保存結果の照合で「できなかった項目」として残す）。
    """
    # 1 回目の保存（別の管理者）がドライランを OFF にする。
    await update_settings(db, 100, dry_run=False)

    # 2 回目の保存は「ドライラン ON のまま隔離ロールだけ設定する」前提で検証済み。
    saved = await update_settings(db, 100, preset="strict", quarantine_role_id=9, quarantine_requires_dry_run=True)

    settings = await get_settings(db, 100)
    assert saved.quarantine_role_id is None
    assert settings.quarantine_role_id is None  # 隔離ロールは書かない
    assert settings.preset == "strict"  # 他の項目は保存する
    assert settings.dry_run is False  # 別の保存が決めた OFF を書き戻さない


async def test_a_quarantine_role_still_saves_while_dry_run_is_on(db):
    """ドライラン ON のままなら、前提どおり隔離ロールを保存する。"""
    saved = await update_settings(db, 100, quarantine_role_id=9, quarantine_requires_dry_run=True)

    assert saved.quarantine_role_id == 9
    assert (await get_settings(db, 100)).quarantine_role_id == 9


async def test_the_dry_run_guard_does_not_block_an_authorized_same_call_release(db):
    """同じ保存でドライランを OFF にする（認可済み）経路では、隔離ロールの保存を止めない。"""
    saved = await update_settings(
        db,
        100,
        dry_run=False,
        quarantine_role_id=9,
        # 呼び出し側は解除の認可と隔離ロールの検証を済ませている。
        dry_run_disable_authorized=True,
        dry_run_disable_role_validated=True,
        quarantine_requires_dry_run=True,
    )

    assert saved.dry_run is False
    assert saved.quarantine_role_id == 9


async def test_expected_revision_is_checked_inside_the_write_transaction(db):
    """同じ revision から同時に保存したら、後から書く方は競合として拒否する。"""
    first = await update_settings(db, 100, preset="standard", expected_revision="absent")
    results = await asyncio.gather(
        update_settings(db, 100, preset="relaxed", expected_revision=first.updated_at),
        update_settings(db, 100, preset="strict", expected_revision=first.updated_at),
        return_exceptions=True,
    )
    assert sum(isinstance(result, guild_settings.RevisionConflict) for result in results) == 1
    assert (await get_settings(db, 100)).preset in {"relaxed", "strict"}


async def test_panic_incident_actions_settings_default_off_and_clamp_hours(db):
    defaults = await get_settings(db, 100)
    assert defaults.panic_incident_actions_enabled is False
    assert defaults.panic_incident_actions_hours == 24

    saved = await update_settings(db, 100, panic_incident_actions_enabled=True, panic_incident_actions_hours=99)
    assert saved.panic_incident_actions_enabled is True
    assert saved.panic_incident_actions_hours == 24  # 最大 24 時間に丸める

    saved = await update_settings(db, 100, panic_incident_actions_hours=0)
    assert saved.panic_incident_actions_hours == 1
    assert saved.panic_incident_actions_enabled is True  # 触っていない項目は保つ

    saved = await update_settings(db, 100, panic_incident_actions_hours="12")
    assert saved.panic_incident_actions_hours == 12

    with pytest.raises(ValueError):
        await update_settings(db, 100, panic_incident_actions_hours="abc")
