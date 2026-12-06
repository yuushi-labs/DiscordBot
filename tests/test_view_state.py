from __future__ import annotations

from services import view_state


async def test_save_get_overwrite_delete(db):
    await view_state.save(db, message_id=1, guild_id=2, kind="ban_confirm", payload={"user_id": 5})
    state = await view_state.get(db, 1)
    assert state is not None
    assert state.kind == "ban_confirm"
    assert state.payload == {"user_id": 5}

    await view_state.save(db, message_id=1, guild_id=2, kind="ban_confirm", payload={"user_id": 6})
    state = await view_state.get(db, 1)
    assert state is not None
    assert state.payload == {"user_id": 6}

    await view_state.delete(db, 1)
    assert await view_state.get(db, 1) is None


async def test_latest_by_kind(db):
    await view_state.save(db, message_id=1, guild_id=1, kind="panic_panel", payload={"v": 1})
    await view_state.save(db, message_id=2, guild_id=1, kind="detection_alert", payload={"v": 2})
    latest = await view_state.latest_by_kind(db, 1, "panic_panel")
    assert latest is not None
    assert latest.message_id == 1
    assert await view_state.latest_by_kind(db, 1, "missing") is None


async def test_claim_is_exclusive(db):
    import asyncio

    await view_state.save(db, message_id=5, guild_id=1, kind="ban_confirm", payload={"user_id": 9})
    results = await asyncio.gather(
        view_state.claim(db, 5, "ban_confirm"),
        view_state.claim(db, 5, "ban_confirm"),
    )
    claimed = [state for state in results if state is not None]
    assert len(claimed) == 1
    assert claimed[0].payload["status"] == "executing"

    # 実行中はキャンセルできない。
    assert await view_state.claim(db, 5, "ban_confirm", status="canceled") is None
    # 失敗時は pending に戻して再試行できる。
    assert await view_state.release_claim(db, 5) is True
    assert (await view_state.claim(db, 5, "ban_confirm", status="canceled")) is not None


async def test_claim_rejects_wrong_kind(db):
    await view_state.save(db, message_id=6, guild_id=1, kind="kick_confirm", payload={})
    assert await view_state.claim(db, 6, "ban_confirm") is None


async def test_update_payload_does_not_revert_status(db):
    # 理由の更新は pending のときだけ payload の一部を書き換え、状態遷移を巻き戻さない。
    await view_state.save(db, message_id=7, guild_id=1, kind="ban_confirm", payload={"user_id": 9})
    assert await view_state.claim(db, 7, "ban_confirm") is not None

    # 実行中（executing）の確認は理由を更新できない。
    assert await view_state.update_payload(db, 7, kind="ban_confirm", fields={"reason": "新しい理由"}) is None
    state = await view_state.get(db, 7)
    assert state is not None
    assert view_state.status_of(state) == view_state.STATUS_EXECUTING

    # pending に戻した後なら更新できる。
    await view_state.release_claim(db, 7)
    updated = await view_state.update_payload(db, 7, kind="ban_confirm", fields={"reason": "新しい理由"})
    assert updated is not None
    assert updated.payload["reason"] == "新しい理由"
    assert updated.payload["user_id"] == 9
    assert view_state.status_of(updated) == view_state.STATUS_PENDING

    # 種類が違う・存在しない確認は更新しない。
    assert await view_state.update_payload(db, 7, kind="kick_confirm", fields={"reason": "x"}) is None
    assert await view_state.update_payload(db, 404, kind="ban_confirm", fields={"reason": "x"}) is None


async def test_stale_executing_becomes_interrupted(db):
    from datetime import UTC, datetime, timedelta

    await view_state.save(db, message_id=8, guild_id=1, kind="purge_confirm", payload={"count": 5})
    assert await view_state.claim(db, 8, "purge_confirm") is not None

    # 実行中のまま長時間残った確認は、次の操作時に interrupted へ移り取得できない。
    old = (datetime.now(UTC) - timedelta(seconds=view_state.STALE_EXECUTING_SECONDS + 60)).isoformat()
    await db.conn.execute("UPDATE view_states SET updated_at = ? WHERE message_id = ?", (old, 8))
    await db.conn.commit()
    assert await view_state.claim(db, 8, "purge_confirm") is None
    state = await view_state.get(db, 8)
    assert state is not None
    assert view_state.status_of(state) == view_state.STATUS_INTERRUPTED
    # 中断した確認はキャンセルも取得もできない（二重処置を防ぐ）。
    assert await view_state.claim(db, 8, "purge_confirm", status="canceled") is None


async def test_recover_interrupted_at_startup(db):
    from datetime import UTC, datetime, timedelta

    await view_state.save(db, message_id=9, guild_id=1, kind="ban_confirm", payload={})
    assert await view_state.claim(db, 9, "ban_confirm") is not None
    old = (datetime.now(UTC) - timedelta(seconds=view_state.STALE_EXECUTING_SECONDS + 60)).isoformat()
    await db.conn.execute("UPDATE view_states SET updated_at = ? WHERE message_id = ?", (old, 9))
    await db.conn.commit()

    assert await view_state.recover_interrupted(db) == 1
    state = await view_state.get(db, 9)
    assert state is not None
    assert view_state.status_of(state) == view_state.STATUS_INTERRUPTED
    # 2 回目は対象がない。
    assert await view_state.recover_interrupted(db) == 0


async def test_recover_interrupted_covers_fresh_claims_but_not_active_ones(db):
    # 起動直後（900 秒未満）でも、前のプロセスが残した executing は中断として復旧する。
    await view_state.save(db, message_id=10, guild_id=1, kind="ban_confirm", payload={})
    assert await view_state.claim(db, 10, "ban_confirm") is not None
    assert await view_state.recover_interrupted(db) == 1
    state = await view_state.get(db, 10)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_INTERRUPTED

    # このプロセスで実行中の確認は中断扱いにしない（Cog の再読み込みなど）。
    await view_state.save(db, message_id=11, guild_id=1, kind="ban_confirm", payload={})
    assert await view_state.claim(db, 11, "ban_confirm") is not None
    view_state.mark_active(db, 11)
    assert await view_state.recover_interrupted(db) == 0
    state = await view_state.get(db, 11)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_EXECUTING
    view_state.unmark_active(db, 11)


async def test_release_claim_does_not_restore_interrupted(db):
    await view_state.save(db, message_id=12, guild_id=1, kind="purge_confirm", payload={})
    assert await view_state.claim(db, 12, "purge_confirm") is not None
    await db.conn.execute(
        "UPDATE view_states SET payload = ? WHERE message_id = ?",
        ('{"status": "interrupted"}', 12),
    )
    await db.conn.commit()
    # 結果不明の確認は再試行可能に戻さない（二重処置を防ぐ）。
    assert await view_state.release_claim(db, 12) is False
    state = await view_state.get(db, 12)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_INTERRUPTED
