from __future__ import annotations

from services import lockdown


async def test_begin_only_once_and_finish(db):
    previous = {"10": True, "11": None}
    started = await lockdown.begin(db, 1, previous)
    assert started is not None
    assert started.previous == previous
    # 有効なロックダウンはギルドごとに 1 件だけ。
    assert await lockdown.begin(db, 1, {"12": False}) is None
    active = await lockdown.get_active(db, 1)
    assert active is not None
    assert active.previous == previous

    await lockdown.set_panel_message(db, 1, 999)
    active = await lockdown.get_active(db, 1)
    assert active is not None
    assert active.panel_message_id == 999


async def test_finish_keeps_remaining_channels(db):
    await lockdown.begin(db, 2, {"10": True, "11": False})
    await lockdown.finish(db, 2, remaining={"11": False})
    active = await lockdown.get_active(db, 2)
    assert active is not None
    assert active.previous == {"11": False}

    await lockdown.finish(db, 2)
    assert await lockdown.get_active(db, 2) is None
    # 解除後は新しいロックダウンを開始できる。
    assert await lockdown.begin(db, 2, {"12": True}) is not None
