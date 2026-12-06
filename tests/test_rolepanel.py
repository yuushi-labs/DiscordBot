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


async def test_duplicate_role_registration_is_deduplicated_and_capped(db):
    """重複登録は 1 つにまとめ、25 個を超える指定は日本語エラーで拒否する。"""
    panel = await rolepanel.create_panel(
        db,
        message_id=200,
        guild_id=1,
        channel_id=2,
        title="重複",
        mode="multi",
        role_ids=[10, 10, 11, 11, 10],
    )
    assert panel.role_ids == [10, 11]

    # 既にあるロールを add しても重複しない。
    updated = await rolepanel.add_roles(db, 200, [10, 12, 12])
    assert updated is not None
    assert updated.role_ids == [10, 11, 12]

    with pytest.raises(ValueError, match="25"):
        rolepanel.normalize_role_ids([*panel.role_ids, *range(100, 130)])


async def test_list_panels_order(db):
    await rolepanel.create_panel(db, message_id=1, guild_id=5, channel_id=2, title="A", role_ids=[1])
    await rolepanel.create_panel(db, message_id=2, guild_id=5, channel_id=2, title="B", role_ids=[1])
    await rolepanel.create_panel(db, message_id=3, guild_id=6, channel_id=2, title="C", role_ids=[1])
    panels = await rolepanel.list_panels(db, 5)
    assert {panel.message_id for panel in panels} == {1, 2}


def test_toggle():
    assert rolepanel.toggle([1, 2], 3) == ("added", [1, 2, 3])
    assert rolepanel.toggle([1, 2], 1) == ("removed", [2])


def test_plan_toggle_multiple_handles_every_selected_role():
    """複数選択では、選ばれたロールをすべて付け外しする（values[0] だけ見ない）。"""
    plan = rolepanel.plan_toggle([10], [10, 11, 12], [10, 11], multiple=True)
    assert plan.add == [11]
    assert plan.remove == [10]
    assert plan.ignored == []
    assert plan.empty is False

    only_add = rolepanel.plan_toggle([], [10, 11, 12], [10, 11, 12], multiple=True)
    assert only_add.add == [10, 11, 12]
    assert only_add.remove == []


def test_plan_toggle_ignores_unknown_and_duplicate_roles():
    plan = rolepanel.plan_toggle([], [10, 11], [10, 10, 99], multiple=True)
    assert plan.add == [10]
    assert plan.ignored == [99]


def test_plan_toggle_single_switches_other_panel_roles():
    plan = rolepanel.plan_toggle([10, 20], [10, 11, 12], [11], multiple=False)
    assert plan.add == [11]
    assert plan.remove == [10]  # パネル内の他のロールだけを外す（20 は対象外）

    removing = rolepanel.plan_toggle([10], [10, 11], [10], multiple=False)
    assert removing.remove == [10]
    assert removing.add == []

    # 単一選択でも複数値が来たら最初の 1 つだけを処理する。
    first_only = rolepanel.plan_toggle([], [10, 11], [11, 10], multiple=False)
    assert first_only.add == [11]


def test_plan_toggle_empty_selection():
    plan = rolepanel.plan_toggle([10], [10, 11], [], multiple=True)
    assert plan.empty is True
    assert plan.ignored == []
