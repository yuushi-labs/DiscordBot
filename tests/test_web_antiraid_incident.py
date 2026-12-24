"""荒らし対策画面の Incident Actions（招待の一時停止・DM 制限）の設定・状態・手動解除。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, guild_settings
from services import lockdown as lockdown_service
from services.database import Database
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    NO_PERMISSION_GUILD,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def bridge():
    bot_bridge.set_action_runner(None)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
        bot_bridge.set_gateway_connected(None)


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _with_db(path: Path, callback):
    async def run():
        database = Database(path)
        await database.connect()
        try:
            return await callback(database)
        finally:
            await database.close()

    return asyncio.run(run())


def _audit_actions(path: Path, guild_id: int) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC",
            (guild_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def test_antiraid_page_shows_incident_actions_card_defaults(seeded, bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert page.status_code == 200
        assert "パニック時の Discord 純正アクション（招待停止・DM 制限）" in page.text
        assert f'action="/guilds/{GOOD_GUILD}/antiraid/incident-settings"' in page.text
        assert 'name="hours" min="1" max="24"' in page.text
        assert 'value="24"' in page.text
        # 未解除の項目がないので手動解除ボタンは出さない。
        assert f'action="/guilds/{GOOD_GUILD}/antiraid/incident-clear"' not in page.text
        assert "いまは設定していません。" in page.text


def test_antiraid_incident_settings_saves_clamps_and_audits(seeded, bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert (
            client.post(f"/guilds/{GOOD_GUILD}/antiraid/incident-settings", follow_redirects=False).status_code == 403
        )
        # 権限のないギルドは 403。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/antiraid/incident-settings",
            data={"csrf": me["csrf"], "enabled": "1", "hours": "8"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403

        # 24 時間を超える指定は 24 時間に丸めて保存する。
        saved = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-settings",
            data={"csrf": me["csrf"], "enabled": "1", "hours": "60"},
            follow_redirects=False,
        )
        assert saved.status_code == 302
        assert "incident_saved=1" in saved.headers["location"]
        settings = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert settings.panic_incident_actions_enabled is True
        assert settings.panic_incident_actions_hours == 24

        # 桁数でない値はエラーを返して保存しない。
        bad = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-settings",
            data={"csrf": me["csrf"], "enabled": "1", "hours": "abc"},
            follow_redirects=False,
        )
        assert bad.status_code == 302
        assert "error=" in bad.headers["location"]
        assert (
            _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD)).panic_incident_actions_hours == 24
        )

        # チェックを外すと OFF になり、期限は 8 時間にできる。
        off = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-settings",
            data={"csrf": me["csrf"], "hours": "8"},
            follow_redirects=False,
        )
        assert "incident_saved=1" in off.headers["location"]
        settings = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert settings.panic_incident_actions_enabled is False
        assert settings.panic_incident_actions_hours == 8

        assert _audit_actions(seeded, GOOD_GUILD).count("antiraid.incident_settings") == 2


async def _seed_pending(db: Database) -> str:
    until = (datetime.now(UTC) + timedelta(hours=12)).replace(microsecond=0)
    started = await lockdown_service.begin(db, GOOD_GUILD, {})
    assert started is not None
    await lockdown_service.set_incident_actions(
        db,
        GOOD_GUILD,
        started_at=started.started_at,
        incident_actions=lockdown_service.IncidentActions(
            applied=["invites", "dms"],
            pending=["invites", "dms"],
            until=until.isoformat(),
            applied_at=(until - timedelta(hours=12)).isoformat(),
            actor_id=1,
        ),
    )
    return until.isoformat()


def test_antiraid_incident_clear_uses_bot_action_and_audits(seeded, bridge):  # noqa: F811
    until = _with_db(seeded, _seed_pending)
    expected_label = (
        datetime.fromisoformat(until).astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST")
    )
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        if name == "antiraid.incident_clear":
            return {"ok": True, "nothing": False, "cleared": ["invites", "dms"], "channels_locked": False}
        return {"ok": False, "reason": "unknown"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert f'action="/guilds/{GOOD_GUILD}/antiraid/incident-clear"' in page.text
        assert "未解除: 招待の一時停止・DM 制限" in page.text
        assert expected_label in page.text

        response = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-clear",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "incident_cleared=1" in response.headers["location"]
    assert calls and calls[-1][0] == "antiraid.incident_clear"
    assert calls[-1][1]["guild_id"] == GOOD_GUILD
    assert "antiraid.incident_clear" in _audit_actions(seeded, GOOD_GUILD)
    # Bot が実際に解除したときは、次の読み込みで未解除が消える（ここではランナーが DB を触らないため確認しない）。


def test_antiraid_incident_clear_requires_csrf_permission_and_bot(seeded, bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        assert client.post(f"/guilds/{GOOD_GUILD}/antiraid/incident-clear", follow_redirects=False).status_code == 403
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/antiraid/incident-clear",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
        # Bot が起動していないときは解除せずエラーで返す。
        no_bot = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-clear",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert no_bot.status_code == 302
        assert "error=" in no_bot.headers["location"]
        page = client.get(no_bot.headers["location"])
        assert "Bot が起動していないため" in page.text


def test_antiraid_incident_clear_reports_nothing_and_failure(seeded, bridge):  # noqa: F811
    _with_db(seeded, _seed_pending)
    results = iter(
        [
            {"ok": True, "nothing": True, "cleared": [], "pending": []},
            {"ok": False, "reason": "招待の一時停止・DM 制限を解除できませんでした: Bot に権限がありません"},
        ]
    )

    async def runner(name: str, payload: dict) -> dict:
        if name == "antiraid.incident_clear":
            return next(results)
        return {"ok": False, "reason": "unknown"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        nothing = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-clear",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert nothing.status_code == 302
        assert "incident_nothing=1" in nothing.headers["location"]
        page = client.get(nothing.headers["location"])
        assert "解除する招待の一時停止・DM 制限は残っていません" in page.text

        failed = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-clear",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert failed.status_code == 302
        assert "error=" in failed.headers["location"]
        page = client.get(failed.headers["location"])
        assert "実行できませんでした" in page.text
        assert "Bot に権限がありません" in page.text


def test_antiraid_page_shows_live_incident_status_from_bot(seeded, bridge):  # noqa: F811
    bot_bridge.set_snapshot({"ready": True, "gateway_connected": True, "guilds": [], "latency_ms": 5})
    bot_bridge.set_gateway_connected(True)
    seen: list[str] = []

    async def runner(name: str, payload: dict) -> dict:
        seen.append(name)
        if name == "antiraid.incident_status":
            return {
                "ok": True,
                "invites_paused_until": "2026-12-25T12:00:00+00:00",
                "dms_paused_until": None,
            }
        return {"ok": False, "reason": "unknown"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert page.status_code == 200
        assert "antiraid.incident_status" in seen
        assert "招待の一時停止: 2026-12-25 21:00 JST" in page.text
        assert "DM の制限: なし" in page.text


def test_antiraid_page_shows_live_status_error_without_failing(seeded, bridge):  # noqa: F811
    bot_bridge.set_snapshot({"ready": True, "gateway_connected": True, "guilds": [], "latency_ms": 5})
    bot_bridge.set_gateway_connected(True)

    async def runner(name: str, payload: dict) -> dict:
        if name == "antiraid.incident_status":
            return {"ok": False, "reason": "Bot の接続がまだ完了していません。"}
        return {"ok": False, "reason": "unknown"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert page.status_code == 200
        assert "Discord での状態を取得できませんでした" in page.text


def test_antiraid_status_lookup_times_out_without_blocking_page(seeded, bridge, monkeypatch):  # noqa: F811
    import asyncio

    from web.routes import antiraid as antiraid_routes

    bot_bridge.set_snapshot({"ready": True, "gateway_connected": True, "guilds": [], "latency_ms": 5})
    bot_bridge.set_gateway_connected(True)

    async def slow_runner(name: str, payload: dict) -> dict:
        if name == "antiraid.incident_status":
            await asyncio.sleep(0.2)
            return {"ok": True, "invites_paused_until": None, "dms_paused_until": None}
        return {"ok": False, "reason": "unknown"}

    monkeypatch.setattr(antiraid_routes, "INCIDENT_STATUS_TIMEOUT_SECONDS", 0.01)
    bot_bridge.set_action_runner(slow_runner)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert page.status_code == 200
        assert "Discord の状態取得がタイムアウトしました" in page.text


def test_antiraid_unpanic_partial_records_failure_reason_in_audit(seeded, bridge):  # noqa: F811
    _with_db(seeded, _seed_pending)

    async def runner(name: str, payload: dict) -> dict:
        if name == "antiraid.unpanic":
            return {
                "ok": False,
                "partial": True,
                "restored": 0,
                "remaining": 0,
                "incident_pending": ["invites", "dms"],
                "reason": "招待の一時停止・DM 制限を解除できませんでした: Bot に権限がありません。",
            }
        return {"ok": False, "reason": "unknown"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/unpanic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "error=" in response.headers["location"]

    async def read_detail(db: Database) -> str:
        cursor = await db.conn.execute(
            "SELECT detail FROM dashboard_audit_logs WHERE guild_id = ? AND action = 'antiraid.unpanic' ORDER BY id DESC",
            (GOOD_GUILD,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return str(row["detail"]) if row is not None else ""

    detail = _with_db(seeded, read_detail)
    assert "招待停止・DM 制限: 未解除 招待の一時停止・DM 制限" in detail
    assert "Bot に権限がありません" in detail


def test_antiraid_unpanic_records_skipped_incident_actions_in_audit_and_page(seeded, bridge):  # noqa: F811
    _with_db(seeded, _seed_pending)

    async def runner(name: str, payload: dict) -> dict:
        if name == "antiraid.unpanic":
            return {
                "ok": True,
                "restored": 1,
                "incident_cleared": True,
                "incident_cleared_keys": ["dms"],
                "incident_skipped": ["invites"],
            }
        return {"ok": False, "reason": "unknown"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/unpanic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = response.headers["location"]
        assert "released=1" in location and "incident_skipped=1" in location
        page = client.get(location)
        assert "外部で変更/解除されていた招待の一時停止・DM 制限は未解除（スキップ）しました" in page.text

    async def read_detail(db: Database) -> str:
        cursor = await db.conn.execute(
            "SELECT detail FROM dashboard_audit_logs WHERE guild_id = ? AND action = 'antiraid.unpanic' ORDER BY id DESC",
            (GOOD_GUILD,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return str(row["detail"]) if row is not None else ""

    detail = _with_db(seeded, read_detail)
    assert "招待の一時停止・DM 制限を解除: DM 制限" in detail
    assert "外部で変更/解除されていたため未解除（スキップ）: 招待の一時停止" in detail


def test_antiraid_incident_clear_only_skipped_reports_on_page_and_audit(seeded, bridge):  # noqa: F811
    _with_db(seeded, _seed_pending)

    async def runner(name: str, payload: dict) -> dict:
        if name == "antiraid.incident_clear":
            return {
                "ok": True,
                "nothing": False,
                "cleared": [],
                "skipped": ["invites", "dms"],
                "pending": [],
                "channels_locked": True,
            }
        return {"ok": False, "reason": "unknown"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/incident-clear",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = response.headers["location"]
        assert "incident_skipped=1" in location
        assert "incident_cleared=1" not in location
        page = client.get(location)
        assert "外部で変更/解除されていたため、Moriq からは解除していません（未解除・スキップ）" in page.text

    async def read_detail(db: Database) -> str:
        cursor = await db.conn.execute(
            "SELECT detail FROM dashboard_audit_logs WHERE guild_id = ? AND action = 'antiraid.incident_clear' ORDER BY id DESC",
            (GOOD_GUILD,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return str(row["detail"]) if row is not None else ""

    detail = _with_db(seeded, read_detail)
    assert "外部で変更/解除されていたため未解除（スキップ）: 招待の一時停止・DM 制限" in detail
    assert "チャンネルのロックダウンは継続中" in detail
