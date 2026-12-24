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


async def test_finish_requires_matching_generation(db):
    started = await lockdown.begin(db, 3, {"10": True})
    assert started is not None
    # 古い世代の解除は、新しいロックダウンの復旧情報を消さない。
    assert await lockdown.finish(db, 3) is True
    assert await lockdown.get_active(db, 3) is None

    new = await lockdown.begin(db, 3, {"20": False})
    assert new is not None
    assert await lockdown.finish(db, 3, started_at=started.started_at) is False
    active = await lockdown.get_active(db, 3)
    assert active is not None
    assert active.started_at == new.started_at
    assert active.previous == {"20": False}

    # 一致する世代なら解除できる。
    assert await lockdown.finish(db, 3, started_at=new.started_at) is True
    assert await lockdown.get_active(db, 3) is None


# --- Incident Actions（招待の一時停止・DM 制限） -----------------------------


def test_coerce_incident_hours_clamps_to_1_through_24():
    from datetime import UTC, datetime, timedelta

    import pytest

    assert lockdown.coerce_incident_hours(0) == 1
    assert lockdown.coerce_incident_hours(-5) == 1
    assert lockdown.coerce_incident_hours(1) == 1
    assert lockdown.coerce_incident_hours(12) == 12
    assert lockdown.coerce_incident_hours(" 8 ") == 8
    assert lockdown.coerce_incident_hours(24) == 24
    assert lockdown.coerce_incident_hours(48) == 24
    assert lockdown.coerce_incident_hours("999") == 24
    assert lockdown.coerce_incident_hours(12.0) == 12
    assert lockdown.coerce_incident_hours(None) == 24
    assert lockdown.coerce_incident_hours(True) == 24
    for bad in ("abc", "", 1.5, [], {}):
        with pytest.raises(ValueError):
            lockdown.coerce_incident_hours(bad)

    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert lockdown.incident_until(48, now=now) == now + timedelta(hours=24)
    assert lockdown.incident_until(3, now=now) == now + timedelta(hours=3)
    # naive な now でも aware な UTC にそろえる。
    naive_until = lockdown.incident_until(1, now=datetime(2026, 12, 24, 12, 0))
    assert naive_until.tzinfo is not None and naive_until.utcoffset() == timedelta(0)


def test_incident_action_labels_drop_unknown_keys():
    assert lockdown.incident_action_labels(["invites", "dms", "bogus"]) == ["招待の一時停止", "DM 制限"]
    assert lockdown.incident_action_labels([]) == []


async def test_set_incident_actions_is_generation_checked_and_kept_by_finish(db):
    started = await lockdown.begin(db, 10, {"11": True})
    assert started is not None
    record = lockdown.IncidentActions(
        applied=["invites", "dms"],
        pending=["invites", "dms"],
        until="2026-12-25T12:00:00+00:00",
        applied_at="2026-12-24T12:00:00+00:00",
        actor_id=5,
    )
    # 世代が一致しない更新は保存しない（古い解除が新しい記録を上書きしない）。
    assert await lockdown.set_incident_actions(db, 10, started_at="other", incident_actions=record) is False
    assert await lockdown.set_incident_actions(db, 10, started_at=started.started_at, incident_actions=record) is True
    active = await lockdown.get_active(db, 10)
    assert active is not None
    assert active.incident_actions.pending == ["invites", "dms"]
    assert active.incident_actions.until == "2026-12-25T12:00:00+00:00"
    assert active.incident_actions.actor_id == 5

    # 未解除の項目が残っているあいだは keep_active で有効なまま保持できる。
    assert await lockdown.finish(db, 10, remaining={}, started_at=active.started_at, keep_active=True) is True
    still_active = await lockdown.get_active(db, 10)
    assert still_active is not None and still_active.previous == {}
    assert still_active.incident_actions.pending == ["invites", "dms"]

    # 解除できたら通常どおり完了し、次の世代では前の記録を引き継がない。
    assert await lockdown.finish(db, 10, remaining={}, started_at=active.started_at) is True
    assert await lockdown.get_active(db, 10) is None
    latest = await lockdown.get_latest(db, 10)
    assert latest is not None and latest.active is False
    assert latest.incident_actions.applied == ["invites", "dms"]

    restarted = await lockdown.begin(db, 10, {"12": False})
    assert restarted is not None
    assert restarted.incident_actions.pending == []
    assert restarted.incident_actions.applied == []


async def test_incident_actions_parsing_ignores_corrupt_values(db):
    started = await lockdown.begin(db, 11, {"11": True})
    assert started is not None
    await db.write(
        "UPDATE lockdowns SET incident_actions = ? WHERE guild_id = ?",
        ("not-json", 11),
    )
    active = await lockdown.get_active(db, 11)
    assert active is not None and active.incident_actions == lockdown.IncidentActions()

    await db.write(
        "UPDATE lockdowns SET incident_actions = ? WHERE guild_id = ?",
        ('{"applied": ["invites", "invites", 3, "bogus"], "pending": "oops", "actor_id": true}', 11),
    )
    active = await lockdown.get_active(db, 11)
    assert active is not None
    assert active.incident_actions.applied == ["invites"]
    assert active.incident_actions.pending == []
    assert active.incident_actions.actor_id is None
