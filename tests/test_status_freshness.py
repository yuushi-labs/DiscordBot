"""`/api/status` と Bot 状態スナップショットの鮮度（評価 MD 改善計画 修正案 8 第 1 弾）のテスト。

- `bot_bridge.snapshot_status()` は最終更新からの経過が `SNAPSHOT_TTL_SECONDS` を超えたら
  `stale: True`・実効 `ready: False` を返す（境界: TTL ちょうどは新鮮、TTL を超えたら古い）。
- ゲートウェイ切断（`gateway_connected: False`）は鮮度が新しくても実効 `ready: False`。
- `/api/status` は生の `snapshot_ready` と実効 `ready`・`stale`・`age_seconds` を返す。
- ダッシュボードの概要（HTML）と統計 API も同じ実効 `ready` を使う。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from web.app import create_app

from .test_web import GOOD_GUILD, FakeOAuth, login, seeded, web_settings  # noqa: F401


@pytest.fixture(autouse=True)
def _restore_snapshot(monkeypatch):
    """スナップショットとライブ状態はモジュール共有なので、各テストのあとに元へ戻す。"""
    monkeypatch.setattr(bot_bridge, "_snapshot", dict(bot_bridge._snapshot))
    monkeypatch.setattr(bot_bridge, "_gateway_connected", bot_bridge._gateway_connected)
    monkeypatch.setattr(bot_bridge, "_updated_monotonic", bot_bridge._updated_monotonic)


NOW = datetime(2026, 12, 18, 3, 0, 0, tzinfo=UTC)


def _set_ready_snapshot(
    *, age_seconds: float = 0.0, gateway_connected: bool | None = True, now: datetime = NOW
) -> None:
    snapshot: dict[str, object] = {
        "ready": True,
        "guilds": [{"id": GOOD_GUILD, "name": "管理サーバー"}],
        "latency_ms": 21,
    }
    if gateway_connected is not None:
        snapshot["gateway_connected"] = gateway_connected
    bot_bridge.set_snapshot(snapshot, now=now - timedelta(seconds=age_seconds))


def test_fresh_snapshot_reports_ready():
    _set_ready_snapshot(age_seconds=0)
    status = bot_bridge.snapshot_status(now=NOW)
    assert status["ready"] is True
    assert status["snapshot_ready"] is True
    assert status["stale"] is False
    assert status["age_seconds"] == 0
    assert status["gateway_connected"] is True
    assert status["latency_ms"] == 21
    assert status["updated_at"] == NOW.isoformat()


def test_ttl_boundary_is_still_fresh_and_one_second_later_is_stale():
    _set_ready_snapshot(age_seconds=bot_bridge.SNAPSHOT_TTL_SECONDS)
    at_ttl = bot_bridge.snapshot_status(now=NOW)
    assert at_ttl["stale"] is False
    assert at_ttl["ready"] is True
    assert at_ttl["age_seconds"] == int(bot_bridge.SNAPSHOT_TTL_SECONDS)

    _set_ready_snapshot(age_seconds=bot_bridge.SNAPSHOT_TTL_SECONDS + 0.5)
    past_ttl = bot_bridge.snapshot_status(now=NOW)
    assert past_ttl["stale"] is True
    assert past_ttl["ready"] is False
    assert past_ttl["snapshot_ready"] is True
    assert past_ttl["age_seconds"] == int(bot_bridge.SNAPSHOT_TTL_SECONDS)


def test_unreadable_or_missing_updated_at_is_stale_and_not_ready():
    bot_bridge.set_snapshot({"ready": True, "guilds": []}, now=NOW)
    for raw in (None, "", "broken"):
        # 更新時刻が読めない状態を作る（鮮度を確認できないので fail-closed で stale）。
        bot_bridge._snapshot["updated_at"] = raw  # noqa: SLF001
        status = bot_bridge.snapshot_status(now=NOW)
        assert status["stale"] is True
        assert status["ready"] is False
        assert status["age_seconds"] is None


def test_naive_updated_at_is_treated_as_utc():
    bot_bridge.set_snapshot({"ready": True, "guilds": []}, now=NOW)
    bot_bridge._snapshot["updated_at"] = "2026-12-18T03:00:00"  # noqa: SLF001
    assert bot_bridge.snapshot_age_seconds(now=NOW) == 0.0
    assert bot_bridge.snapshot_is_stale(now=NOW) is False
    # naive な now も UTC として扱う。
    assert bot_bridge.snapshot_age_seconds(now=datetime(2026, 12, 18, 3, 0, 0)) == 0.0


def test_gateway_disconnected_is_not_ready_even_when_fresh():
    _set_ready_snapshot(age_seconds=0, gateway_connected=False)
    status = bot_bridge.snapshot_status(now=NOW)
    assert status["stale"] is False
    assert status["gateway_connected"] is False
    assert status["snapshot_ready"] is True
    assert status["ready"] is False


def test_missing_gateway_flag_keeps_backward_compatibility():
    _set_ready_snapshot(age_seconds=0, gateway_connected=None)
    status = bot_bridge.snapshot_status(now=NOW)
    assert status["gateway_connected"] is None
    assert status["ready"] is True


def test_snapshot_ready_false_stays_not_ready():
    bot_bridge.set_snapshot({"ready": False, "guilds": []}, now=NOW)
    status = bot_bridge.snapshot_status(now=NOW)
    assert status["ready"] is False
    assert status["snapshot_ready"] is False
    assert status["stale"] is False


def test_bridge_snapshot_reports_gateway_state_from_lifecycle():
    """ゲートウェイ接続は on_ready / on_resumed / on_disconnect が更新するライブ状態を載せる。"""
    from main import bridge_snapshot

    bot = SimpleNamespace(latency=0.02, guilds=[], is_ready=lambda: True, user=None)
    bot_bridge.set_gateway_connected(True)
    assert bridge_snapshot(bot)["gateway_connected"] is True
    bot_bridge.set_gateway_connected(False)
    assert bridge_snapshot(bot)["gateway_connected"] is False
    bot_bridge.set_gateway_connected(None)
    assert bridge_snapshot(bot)["gateway_connected"] is None


async def test_disconnect_and_resume_events_update_gateway_state_immediately():
    """切断は次の 20 秒スナップショットを待たずに false、RESUME 完了（on_resumed）で true に戻す。"""
    from main import DiscordBot

    _set_ready_snapshot(age_seconds=0, now=datetime.now(UTC))
    bot_bridge.set_gateway_connected(True)
    assert bot_bridge.snapshot_status()["ready"] is True

    await DiscordBot.on_disconnect(SimpleNamespace())
    disconnected = bot_bridge.snapshot_status()
    assert disconnected["gateway_connected"] is False
    assert disconnected["ready"] is False
    assert disconnected["stale"] is False

    # 再接続中に WebSocket が開いても、RESUME 完了（on_resumed）までは ready にしない。
    assert bot_bridge.snapshot_status()["ready"] is False
    await DiscordBot.on_resumed(SimpleNamespace())
    resumed = bot_bridge.snapshot_status()
    assert resumed["gateway_connected"] is True
    assert resumed["ready"] is True


async def test_delayed_on_ready_after_disconnect_does_not_restore_ready():
    """READY 準備中の切断後に遅れて届いた on_ready では、接続済みに戻さない。"""
    from main import DiscordBot

    class _WS:
        def __init__(self, is_open: bool) -> None:
            self.open = is_open

    class _Loop:
        def __init__(self) -> None:
            self.started = False

        def is_running(self) -> bool:
            return False

        def start(self) -> None:
            self.started = True

    bot_bridge.set_snapshot({"ready": True, "guilds": []}, now=datetime.now(UTC))
    bot_bridge.set_gateway_connected(False)
    closed = SimpleNamespace(user=None, ws=_WS(False), is_closed=lambda: False, bridge_loop=_Loop())
    await DiscordBot.on_ready(closed)
    assert closed.bridge_loop.started is True
    assert bot_bridge.gateway_connected() is False
    assert bot_bridge.snapshot_status()["ready"] is False

    opened = SimpleNamespace(user=None, ws=_WS(True), is_closed=lambda: False, bridge_loop=_Loop())
    await DiscordBot.on_ready(opened)
    assert bot_bridge.gateway_connected() is True
    assert bot_bridge.snapshot_status()["ready"] is True


def test_backward_wall_clock_step_does_not_hide_a_stale_snapshot(monkeypatch):
    """経過時間は単調時計で判定する（ウォールクロックが巻き戻っても stale を遅らせない）。"""
    # 壁時計が 1 時間巻き戻った後に記録されたように updated_at を未来にする。
    future = datetime.now(UTC) + timedelta(hours=1)
    bot_bridge.set_snapshot({"ready": True, "guilds": []}, now=future)
    base = bot_bridge._updated_monotonic  # noqa: SLF001
    assert base is not None
    monkeypatch.setattr(bot_bridge.time, "monotonic", lambda: base + 120)
    status = bot_bridge.snapshot_status()
    assert status["stale"] is True
    assert status["ready"] is False
    assert status["snapshot_ready"] is True
    assert status["age_seconds"] >= 119


def test_api_status_returns_stale_fields_and_effective_ready(seeded):  # noqa: F811
    _set_ready_snapshot(age_seconds=120, now=datetime.now(UTC))
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        status = client.get("/api/status").json()
    assert status["ready"] is False
    assert status["snapshot_ready"] is True
    assert status["stale"] is True
    assert status["age_seconds"] >= 119
    assert status["guild_count"] == 1
    assert status["latency_ms"] == 21
    assert status["updated_at"] is not None
    assert status["uptime_seconds"] >= 0


def test_api_status_returns_ready_when_fresh(seeded):  # noqa: F811
    _set_ready_snapshot(age_seconds=0, now=datetime.now(UTC))
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        status = client.get("/api/status").json()
    assert status["ready"] is True
    assert status["stale"] is False
    assert status["age_seconds"] == 0


def test_overview_and_analytics_use_effective_ready(seeded):  # noqa: F811
    _set_ready_snapshot(age_seconds=120, now=datetime.now(UTC))
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        overview = client.get("/")
        analytics = client.get(f"/api/guilds/{GOOD_GUILD}/analytics")
    assert overview.status_code == 200
    # 生の ready は true でも、古いので「Bot 稼働中」にしない。
    assert "Bot 未接続" in overview.text
    assert "状態が古い" in overview.text
    assert analytics.status_code == 200
    status = analytics.json()["status"]
    assert status["ready"] is False
    assert status["stale"] is True
