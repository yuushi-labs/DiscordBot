from __future__ import annotations

import pytest

from services import rolepanel


async def test_create_and_get_panel(db):
    panel = await rolepanel.create_panel(
        db,
        message_id=100,
        guild_id=1,
        channel_id=2,
        title="色ロール",
        description="好きな色を選んでください",
        mode="single",
        role_ids=[10, 11, 10],
    )
    assert panel.role_ids == [10, 11]
    assert panel.multiple is False

    stored = await rolepanel.get_panel(db, 100)
    assert stored is not None
    assert stored.title == "色ロール"
    assert stored.mode == "single"
    assert stored.role_ids == [10, 11]


async def test_add_and_remove_roles(db):
    await rolepanel.create_panel(
        db, message_id=101, guild_id=1, channel_id=2, title="通知", mode="multi", role_ids=[10]
    )
    updated = await rolepanel.add_roles(db, 101, [11, 12, 11])
    assert updated is not None
    assert updated.role_ids == [10, 11, 12]

    removed = await rolepanel.remove_roles(db, 101, [11])
    assert removed is not None
    assert removed.role_ids == [10, 12]

    with pytest.raises(ValueError):
        await rolepanel.remove_roles(db, 101, [10, 12])


async def test_missing_panel_returns_none(db):
    assert await rolepanel.get_panel(db, 999) is None
    assert await rolepanel.add_roles(db, 999, [1]) is None
    assert await rolepanel.remove_roles(db, 999, [1]) is None


async def test_validation_errors(db):
    with pytest.raises(ValueError):
        rolepanel.validate_mode("both")
    with pytest.raises(ValueError):
        rolepanel.clean_title("   ")
    with pytest.raises(ValueError):
        rolepanel.normalize_role_ids([])
    with pytest.raises(ValueError):
        rolepanel.normalize_role_ids(list(range(1, 30)))


async def test_list_panels_order(db):
    await rolepanel.create_panel(db, message_id=1, guild_id=5, channel_id=2, title="A", role_ids=[1])
    await rolepanel.create_panel(db, message_id=2, guild_id=5, channel_id=2, title="B", role_ids=[1])
    await rolepanel.create_panel(db, message_id=3, guild_id=6, channel_id=2, title="C", role_ids=[1])
    panels = await rolepanel.list_panels(db, 5)
    assert {panel.message_id for panel in panels} == {1, 2}


def test_toggle():
    assert rolepanel.toggle([1, 2], 3) == ("added", [1, 2, 3])
    assert rolepanel.toggle([1, 2], 1) == ("removed", [2])
