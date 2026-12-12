"""一時スローモード（分散スパム検知時の元の秒数の保存と自動復元）のテスト。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from services import slowmode

GUILD = 99
CHANNEL = 11


def _at(seconds: int = 0) -> datetime:
    return datetime(2026, 12, 12, 3, 0, tzinfo=UTC) + timedelta(seconds=seconds)


def test_should_trigger_respects_cooldown():
    now = _at(1000)
    assert slowmode.should_trigger(None, now, 600) is True
    assert slowmode.should_trigger(_at(500).isoformat(), now, 600) is False
    assert slowmode.should_trigger(_at(400).isoformat(), now, 600) is True
    # 壊れた値（解釈できない）は初回扱いにする（止まったままにしない）。
    assert slowmode.should_trigger("こわれた", now, 600) is True


async def test_begin_saves_original_delay_and_restores_later(db):
    guard = await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=3, now=_at())
    assert guard is not None
    assert guard.active is True
    assert guard.original_delay == 3
    assert slowmode.restore_delay(guard) == 3

    # 発動中は二重に開始しない（同時に来た複数メッセージ対策）。
    assert await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=3, now=_at(1)) is None
    # 復元予定前は対象外、過ぎたら対象になる。
    assert await slowmode.due(db, now=_at(10)) == []
    due = await slowmode.due(db, now=_at(400))
    assert [item.channel_id for item in due] == [CHANNEL]

    assert await slowmode.finish(db, CHANNEL) is True
    assert await slowmode.due(db, now=_at(500)) == []
    assert await slowmode.get(db, CHANNEL) is not None  # クールダウンのため行は残す


async def test_begin_respects_cooldown_after_restore(db):
    await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=0, now=_at())
    await slowmode.finish(db, CHANNEL)
    # 復元直後（クールダウン中）は再発動しない。
    assert await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=0, now=_at(120)) is None
    # クールダウンを過ぎたら再発動できる。
    later = _at(120 + 601)
    assert await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=0, now=later) is not None


async def test_active_guards_lists_only_active(db):
    await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=5, now=_at())
    await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL + 1, original_delay=0, now=_at())
    await slowmode.finish(db, CHANNEL + 1)
    guards = await slowmode.active_guards(db, GUILD)
    assert [guard.channel_id for guard in guards] == [CHANNEL]
    assert guards[0].original_delay == 5


def test_still_ours_detects_moderator_changes():
    guard = slowmode.ChannelGuard(
        channel_id=CHANNEL,
        guild_id=GUILD,
        original_delay=0,
        applied_delay=10,
        active=True,
        applied_at=_at().isoformat(),
        restore_at=_at(300).isoformat(),
        last_trigger_at=_at().isoformat(),
    )
    assert slowmode.still_ours(guard, 10) is True
    # モデレーターが 30 秒へ変えた／解除した場合は、自動復元で上書きしない。
    assert slowmode.still_ours(guard, 30) is False
    assert slowmode.still_ours(guard, 0) is False


async def test_begin_clamps_negative_delay(db):
    guard = await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=-10, now=_at())
    assert guard is not None
    assert guard.original_delay == 0
    assert slowmode.restore_delay(guard) == 0


async def test_begin_returns_written_guard_without_rereading(db, monkeypatch):
    # 書き込み後の再 SELECT が失敗しても、コミット済みのガードを呼び出し側へ返す
    # （スローモードの変更と通知に進めなくなるため）。
    original_get = slowmode.get

    async def boom(*args, **kwargs):
        raise RuntimeError("select failed")

    monkeypatch.setattr(slowmode, "get", boom)
    guard = await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL, original_delay=5, now=_at())
    assert guard is not None
    assert guard.original_delay == 5
    assert guard.applied_delay == 10
    assert guard.active is True

    monkeypatch.setattr(slowmode, "get", original_get)
    stored = await slowmode.get(db, CHANNEL)
    assert stored is not None
    assert (stored.original_delay, stored.applied_delay, stored.active) == (5, 10, True)


async def test_active_guards_ignores_uncommitted_rows(db):
    # まだコミットしていない（あとでロールバックされる）行をステータスに使わない。
    inserted = asyncio.Event()
    release = asyncio.Event()

    async def writer() -> None:
        try:
            async with db.transaction() as conn:
                await conn.execute(
                    """
                    INSERT INTO channel_guards
                        (channel_id, guild_id, original_delay, applied_delay, active,
                         applied_at, restore_at, last_trigger_at)
                    VALUES (?, ?, 0, 10, 1, ?, ?, ?)
                    """,
                    (CHANNEL, GUILD, _at().isoformat(), _at(300).isoformat(), _at().isoformat()),
                )
                inserted.set()
                await release.wait()
                raise RuntimeError("rollback")
        except RuntimeError:
            pass

    task = asyncio.create_task(writer())
    await inserted.wait()
    reader = asyncio.create_task(slowmode.active_guards(db, GUILD))
    release.set()
    assert await reader == []
    await task
