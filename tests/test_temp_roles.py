"""期限付きロール（`services/temp_roles.py`）のサービス層テスト。

設定の既定 OFF・revision の楽観ロック、期間の検証、付与記録の登録・延長・上限、
期限切れの取り出し、剥離の完了・失敗の再試行（上限で failed）・古い記録の掃除を確かめる。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services import temp_roles

NOW = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)


def _later(seconds: int) -> datetime:
    return NOW + timedelta(seconds=seconds)


def test_parse_duration_accepts_minutes_to_max_days():
    assert temp_roles.parse_duration("1m") == 60
    assert temp_roles.parse_duration("2h") == 7200
    assert temp_roles.parse_duration("1d12h") == 36 * 3600
    assert temp_roles.parse_duration("7d", max_days=7) == 7 * 86400
    with pytest.raises(ValueError):
        temp_roles.parse_duration("30s")  # 下限は 1 分
    with pytest.raises(ValueError):
        temp_roles.parse_duration("8d", max_days=7)  # ギルドの上限を超える
    with pytest.raises(ValueError):
        temp_roles.parse_duration("400d")  # 絶対上限 365 日


def test_validate_max_days_rejects_non_integers_and_out_of_range():
    assert temp_roles.validate_max_days("30") == 30
    for bad in (0, 366, "abc", None, True):
        with pytest.raises(ValueError):
            temp_roles.validate_max_days(bad)


async def test_settings_default_is_off_and_update_bumps_revision(db):
    current = await temp_roles.get_settings(db, 1)
    assert current.enabled is False
    assert current.max_days == 365
    assert current.revision == 0

    updated = await temp_roles.update_settings(db, 1, enabled=True, max_days=30, expected_revision=0)
    assert updated.enabled is True
    assert updated.max_days == 30
    assert updated.revision == 1

    stored = await temp_roles.get_settings(db, 1)
    assert stored.enabled is True
    assert stored.max_days == 30
    assert stored.revision == 1

    with pytest.raises(temp_roles.RevisionConflict):
        await temp_roles.update_settings(db, 1, enabled=False, expected_revision=0)
    with pytest.raises(ValueError):
        await temp_roles.update_settings(db, 1, expected_revision="abc")  # 不正な revision
    assert (await temp_roles.get_settings(db, 1)).enabled is True

    updated2 = await temp_roles.update_settings(db, 1, enabled=False, expected_revision=1)
    assert updated2.enabled is False
    assert updated2.revision == 2


async def test_grant_records_active_row_and_regrant_extends_expiry(db):
    row = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=3600, now=NOW)
    assert row.status == temp_roles.STATUS_ACTIVE
    assert temp_roles.remaining_seconds(row.expires_at, now=NOW) == 3600

    active = await temp_roles.get_active(db, 1, 10, 100)
    assert active is not None and active.id == row.id
    assert await temp_roles.count_active(db, 1) == 1

    extended = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=100, granted_by=8, duration_seconds=7200, now=_later(60)
    )
    assert extended.id == row.id  # 同じ記録を延長する（重複を作らない）
    assert temp_roles.remaining_seconds(extended.expires_at, now=_later(60)) == 7200
    assert extended.granted_by == 8
    assert await temp_roles.count_active(db, 1) == 1

    with pytest.raises(ValueError):
        await temp_roles.grant(db, guild_id=1, user_id=11, role_id=101, granted_by=7, duration_seconds=30)
    with pytest.raises(ValueError):
        await temp_roles.grant(db, guild_id=1, user_id=11, role_id=101, granted_by=7, duration_seconds=400 * 86400)


async def test_per_user_active_limit(db, monkeypatch):
    monkeypatch.setattr(temp_roles, "MAX_ACTIVE_PER_USER", 2)
    await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=60, now=NOW)
    await temp_roles.grant(db, guild_id=1, user_id=10, role_id=101, granted_by=7, duration_seconds=60, now=NOW)
    with pytest.raises(ValueError, match="1 人"):
        await temp_roles.grant(db, guild_id=1, user_id=10, role_id=102, granted_by=7, duration_seconds=60)
    # 延長は上限に数えない。
    extended = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=120, now=NOW
    )
    assert extended.role_id == 100


async def test_due_roles_orders_by_expiry_and_respects_retry_window(db):
    first = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=60, now=NOW)
    second = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=101, granted_by=7, duration_seconds=120, now=NOW
    )
    assert await temp_roles.due_roles(db, now=_later(30)) == []

    due = await temp_roles.due_roles(db, now=_later(60))
    assert [row.id for row in due] == [first.id]

    due_later = await temp_roles.due_roles(db, now=_later(120))
    assert [row.id for row in due_later] == [first.id, second.id]

    # 失敗を記録すると再試行まで待つ（`next_attempt_at`）。
    failed_once = await temp_roles.record_failure(db, first.id, "HTTP 500", now=_later(60))
    assert failed_once is not None
    assert failed_once.status == temp_roles.STATUS_ACTIVE
    assert failed_once.attempts == 1
    assert failed_once.last_error == "HTTP 500"
    assert await temp_roles.due_roles(db, now=_later(60)) == []
    assert await temp_roles.due_roles(db, now=_later(119)) == []
    assert [row.id for row in await temp_roles.due_roles(db, now=_later(120))] == [first.id, second.id]


async def test_record_failure_marks_failed_after_max_attempts(db, monkeypatch):
    monkeypatch.setattr(temp_roles, "MAX_ATTEMPTS", 3)
    row = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=60, now=NOW)
    moment = _later(60)
    updated = await temp_roles.record_failure(db, row.id, "x", now=moment)
    assert updated is not None and updated.status == temp_roles.STATUS_ACTIVE
    moment = _later(200)
    updated = await temp_roles.record_failure(db, row.id, "y", now=moment)
    assert updated is not None and updated.status == temp_roles.STATUS_ACTIVE
    moment = _later(500)
    updated = await temp_roles.record_failure(db, row.id, "z" * 1000, now=moment)
    assert updated is not None and updated.status == temp_roles.STATUS_FAILED
    assert updated.attempts == 3
    assert len(updated.last_error) == temp_roles.MAX_ERROR_LENGTH
    assert updated.revoked_at is not None
    failed = await temp_roles.list_failed(db, 1)
    assert [item.id for item in failed] == [row.id]
    assert await temp_roles.due_roles(db, now=_later(99999)) == []
    assert await temp_roles.count_active(db, 1) == 0
    # 失敗済みの記録は再試行の対象にならない。
    assert await temp_roles.mark_revoked(db, row.id) is False


async def test_mark_revoked_and_expire_now(db):
    row = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=3600, now=NOW)
    expired = await temp_roles.expire_now(db, 1, row.id, now=NOW)
    assert expired is not None
    assert temp_roles.remaining_seconds(expired.expires_at, now=NOW) == 0
    assert [item.id for item in await temp_roles.due_roles(db, now=NOW)] == [row.id]

    assert await temp_roles.expire_now(db, 1, 999) is None
    assert await temp_roles.expire_now(db, 2, row.id) is None  # 別ギルドからは触れない

    assert await temp_roles.mark_revoked(db, row.id, now=NOW) is True
    assert await temp_roles.get_active(db, 1, 10, 100) is None
    assert await temp_roles.due_roles(db, now=NOW) == []


async def test_list_active_filters_by_user_and_orders(db):
    await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=600, now=NOW)
    await temp_roles.grant(db, guild_id=1, user_id=11, role_id=101, granted_by=7, duration_seconds=60, now=NOW)
    await temp_roles.grant(db, guild_id=1, user_id=10, role_id=102, granted_by=7, duration_seconds=120, now=NOW)
    all_rows = await temp_roles.list_active(db, 1)
    assert [row.role_id for row in all_rows] == [101, 102, 100]
    mine = await temp_roles.list_active(db, 1, user_id=10)
    assert [row.role_id for row in mine] == [102, 100]
    assert await temp_roles.get_active(db, 2, 10, 100) is None


async def test_purge_finished_removes_only_old_finished_rows(db):
    revoked = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=60, now=NOW
    )
    await temp_roles.mark_revoked(db, revoked.id, now=NOW)
    active = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=101, granted_by=7, duration_seconds=100 * 86400, now=NOW
    )
    deleted = await temp_roles.purge_finished(db, now=_later(31 * 86400), retention_days=30)
    assert deleted == 1
    assert await temp_roles.get_role(db, revoked.id) is None
    assert await temp_roles.get_role(db, active.id) is not None


async def test_grant_reactivates_failed_row_and_expire_now_retries_it(db, monkeypatch):
    monkeypatch.setattr(temp_roles, "MAX_ATTEMPTS", 1)
    row = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=60, now=NOW)
    failed = await temp_roles.record_failure(db, row.id, "HTTP 500", now=_later(60))
    assert failed is not None and failed.status == temp_roles.STATUS_FAILED
    assert await temp_roles.get_latest_failed(db, 1, 10, 100) is not None

    # 付与し直すと同じ行を有効へ戻す（新しい行を作らず失敗の記録を整理する）。
    revived = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=100, granted_by=8, duration_seconds=600, now=_later(120)
    )
    assert revived.id == row.id
    assert revived.status == temp_roles.STATUS_ACTIVE
    assert revived.attempts == 0
    assert revived.last_error == ""
    assert revived.revoked_at is None
    assert await temp_roles.get_latest_failed(db, 1, 10, 100) is None
    assert [r.id for r in await temp_roles.list_active(db, 1)] == [row.id]

    # 失敗したままの行も expire_now で有効へ戻してすぐ期限切れにできる（再試行）。
    await temp_roles.record_failure(db, row.id, "HTTP 500", now=_later(700))
    assert (await temp_roles.get_role(db, row.id)).status == temp_roles.STATUS_FAILED  # type: ignore[union-attr]
    retried = await temp_roles.expire_now(db, 1, row.id, now=_later(800))
    assert retried is not None
    assert retried.status == temp_roles.STATUS_ACTIVE
    assert [r.id for r in await temp_roles.due_roles(db, now=_later(800))] == [row.id]


async def test_mark_revoked_respects_expected_expiry_and_allow_failed(db, monkeypatch):
    monkeypatch.setattr(temp_roles, "MAX_ATTEMPTS", 1)
    row = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=60, now=NOW)
    old_expiry = row.expires_at
    extended = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=600, now=_later(1)
    )
    assert extended.expires_at != old_expiry
    # 古い期限で閉じようとしても、延長後の記録は閉じない。
    assert await temp_roles.mark_revoked(db, row.id, now=_later(60), expected_expires_at=old_expiry) is False
    assert (await temp_roles.get_role(db, row.id)).status == temp_roles.STATUS_ACTIVE  # type: ignore[union-attr]

    failed = await temp_roles.record_failure(db, row.id, "x", now=_later(700))
    assert failed is not None and failed.status == temp_roles.STATUS_FAILED
    assert await temp_roles.mark_revoked(db, row.id, allow_failed=False) is False
    assert await temp_roles.mark_revoked(db, row.id, allow_failed=True) is True
    assert (await temp_roles.get_role(db, row.id)).status == temp_roles.STATUS_REVOKED  # type: ignore[union-attr]


async def test_role_ids_for_user_includes_active_and_failed(db, monkeypatch):
    monkeypatch.setattr(temp_roles, "MAX_ATTEMPTS", 1)
    active = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=100, granted_by=7, duration_seconds=60, now=NOW)
    failed = await temp_roles.grant(db, guild_id=1, user_id=10, role_id=101, granted_by=7, duration_seconds=60, now=NOW)
    await temp_roles.record_failure(db, failed.id, "x", now=_later(61))
    revoked = await temp_roles.grant(
        db, guild_id=1, user_id=10, role_id=102, granted_by=7, duration_seconds=60, now=NOW
    )
    await temp_roles.mark_revoked(db, revoked.id, now=_later(1))
    await temp_roles.grant(db, guild_id=1, user_id=11, role_id=103, granted_by=7, duration_seconds=60, now=NOW)

    assert await temp_roles.role_ids_for_user(db, 1, 10) == {100, 101}
    assert await temp_roles.role_ids_for_user(db, 1, 10, include_failed=False) == {100}
    assert await temp_roles.role_ids_for_user(db, 2, 10) == set()
    assert active.id  # 使って明示
