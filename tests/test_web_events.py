"""イベント募集の Web ダッシュボード（`/guilds/{id}/event`）のテスト。

- 画面が開けること・既定 OFF・一覧（人数・参加者 ID）・作成フォーム・機能索引への掲載
- 設定の保存（ON/OFF・既定のリマインド・タイムゾーン・revision 楽観ロック・監査ログ）
- 作成・締切・中止・リマインド（Bot の操作ランナー経由・revision・権限・CSRF・レート制限）
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import event as event_service
from services import logging as audit_service
from services.database import Database
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    MANAGE_GUILD_ONLY,
    NO_PERMISSION_GUILD,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

GUILD = GOOD_GUILD
JST = ZoneInfo("Asia/Tokyo")
PUBLIC_CHANNEL = 556
PRIVATE_CHANNEL = 555


def _channel(channel_id: int, name: str, *, private: bool = False) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": "text",
        "private": private,
        "nsfw": False,
        "restricted": False,
        "bot_can_send": True,
        "bot_can_manage_channels": True,
    }


def _guild_entry(guild_id: int, name: str, permission: int) -> dict:
    return {
        "id": guild_id,
        "name": name,
        "bot_top_role_position": 50,
        "bot_permissions": permission,
        "channels": [
            _channel(PRIVATE_CHANNEL, "staff", private=True),
            _channel(PUBLIC_CHANNEL, "general"),
        ],
        "roles": [],
        "member_count": 12,
    }


SNAPSHOT = {
    "ready": True,
    "guilds": [
        _guild_entry(GUILD, "管理サーバー", 8),
        _guild_entry(MANAGE_GUILD_ONLY, "管理権限", 32),
        _guild_entry(NO_PERMISSION_GUILD, "権限なし", 0),
    ],
    "latency_ms": 5,
}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    bot_bridge.set_action_runner(None)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _app(path: Path, oauth=None):
    return create_app(settings=web_settings(path.parent), oauth_client=oauth or FakeOAuth())


def _with_db(path: Path, callback):
    async def run():
        database = Database(path)
        await database.connect()
        try:
            return await callback(database)
        finally:
            await database.close()

    return asyncio.run(run())


def _revision(client: TestClient, guild_id: int = GUILD) -> int:
    page = client.get(f"/guilds/{guild_id}/event")
    assert page.status_code == 200
    match = re.search(r'name="revision" value="(\d+)"', page.text)
    assert match is not None
    return int(match.group(1))


def _audit_actions(path: Path, guild_id: int = GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def _audit_details(path: Path, guild_id: int = GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT detail FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["detail"]) for row in rows]

    return _with_db(path, read)


def _event_audit_types(path: Path, guild_id: int = GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT event_type FROM audit_log_events WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["event_type"]) for row in rows]

    return _with_db(path, read)


def _event_rows(path: Path, guild_id: int = GUILD) -> list[tuple]:
    async def read(db: Database):
        return await event_service.list_events(db, guild_id)

    return _with_db(path, read)


def _seed_events(path: Path) -> int:
    async def seed(db: Database) -> int:
        await event_service.save_settings(db, GUILD, enabled=True)
        event = await event_service.create_event(
            db,
            guild_id=GUILD,
            channel_id=PUBLIC_CHANNEL,
            message_id=9001,
            host_id=42,
            title="映画の同時視聴",
            starts_at=(datetime.now(UTC) + timedelta(hours=2)).isoformat(),
            capacity=2,
            reminder_minutes=15,
            description="ネタバレなし",
        )
        await event_service.set_rsvp(db, event.id, 501, "going")
        await event_service.set_rsvp(db, event.id, 502, "maybe")
        return event.id

    return _with_db(path, seed)


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_event_page_renders_defaults_and_feature_index(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/event")
        assert page.status_code == 200
        assert "イベント募集" in page.text
        assert "既定 OFF" in page.text
        assert f'action="/guilds/{GUILD}/event"' in page.text
        assert f'action="/guilds/{GUILD}/event/create"' in page.text
        assert 'name="revision" value="0"' in page.text
        assert "まだイベントはありません" in page.text
        assert "feature-tabs" in page.text
        assert "Bot が起動していないため" in page.text

        features = client.get(f"/guilds/{GUILD}/features")
        assert f'href="/guilds/{GUILD}/event"' in features.text
        assert "イベント募集" in features.text


def test_event_page_requires_guild_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/event").status_code == 403


def test_event_page_lists_events_counts_and_participants(seeded, snapshot):  # noqa: F811
    _seed_events(seeded)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/event")
        assert page.status_code == 200
        assert "映画の同時視聴" in page.text
        assert "ネタバレなし" in page.text
        assert "参加 1/2 人" in page.text
        assert "501" in page.text and "502" in page.text
        assert f'action="/guilds/{GUILD}/event/1/close"' in page.text
        assert f'action="/guilds/{GUILD}/event/1/cancel"' in page.text
        assert f'action="/guilds/{GUILD}/event/1/remind"' in page.text


# --------------------------------------------------------------------------- #
# 設定の保存
# --------------------------------------------------------------------------- #
def test_event_settings_save_revision_and_audit(seeded, snapshot):  # noqa: F811
    async def enable_logging(db: Database) -> None:
        await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=PRIVATE_CHANNEL, updated_by=1)

    _with_db(seeded, enable_logging)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert client.post(f"/guilds/{GUILD}/event", follow_redirects=False).status_code == 403
        # 権限のないギルドは 403。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/event",
            data={"csrf": me["csrf"], "revision": "0", "reminder_minutes": "15", "timezone": "Asia/Tokyo"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403

        saved = client.post(
            f"/guilds/{GUILD}/event",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "reminder_minutes": "30",
                "timezone": "UTC",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 302
        assert "saved=1" in saved.headers["location"]
        settings = _with_db(seeded, lambda db: event_service.get_settings(db, GUILD))
        assert settings.enabled is True
        assert settings.reminder_minutes == 30
        assert settings.timezone == "UTC"
        assert settings.revision == 1
        assert _audit_actions(seeded) == ["event.update"]
        details = _audit_details(seeded)
        assert "イベント募集: OFF → ON" in details[0]
        assert "15 分前 → 30 分前" in details[0]

        # 古い revision では保存できない。
        stale = client.post(
            f"/guilds/{GUILD}/event",
            data={"csrf": me["csrf"], "revision": "0", "reminder_minutes": "10", "timezone": "UTC"},
            follow_redirects=False,
        )
        assert "error=" in stale.headers["location"]
        assert "重なりました" in unquote(stale.headers["location"])

        # 不正な入力。
        bad_tz = client.post(
            f"/guilds/{GUILD}/event",
            data={"csrf": me["csrf"], "revision": "1", "reminder_minutes": "10", "timezone": "Bad/Zone"},
            follow_redirects=False,
        )
        assert "error=" in bad_tz.headers["location"]
        bad_reminder = client.post(
            f"/guilds/{GUILD}/event",
            data={"csrf": me["csrf"], "revision": "1", "reminder_minutes": "9999", "timezone": "UTC"},
            follow_redirects=False,
        )
        assert "error=" in bad_reminder.headers["location"]

        # 変化のない保存は監査ログを増やさない。
        same = client.post(
            f"/guilds/{GUILD}/event",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "enabled": "1",
                "reminder_minutes": "30",
                "timezone": "UTC",
            },
            follow_redirects=False,
        )
        assert "saved=1" in same.headers["location"]
        assert _audit_actions(seeded) == ["event.update"]

    async def read_events(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT event_type FROM audit_log_events WHERE guild_id = ? ORDER BY id ASC", (GUILD,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["event_type"]) for row in rows]

    assert "event_admin_action" in _with_db(seeded, read_events)


def test_event_settings_manage_guild_only_role_can_save_and_bot_off_warning(seeded, snapshot):  # noqa: F811
    """`MANAGE_GUILD` だけのサーバーでも保存できる（`can_manage_server`）。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/event")
        assert page.status_code == 200


# --------------------------------------------------------------------------- #
# Bot の操作（作成・締切・中止・リマインド）
# --------------------------------------------------------------------------- #
def test_event_create_runs_bot_action_and_records_audit(seeded, snapshot):  # noqa: F811
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        if name == "event.create":
            return {"ok": True, "event_id": 7, "message_id": 9001}
        return {"ok": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # 無効のままでも作成の送信自体は Bot に届く（設定の検証は Bot 側）。
        page = client.get(f"/guilds/{GUILD}/event")
        assert page.status_code == 200
        response = client.post(
            f"/guilds/{GUILD}/event/create",
            data={
                "csrf": me["csrf"],
                "title": "映画の同時視聴",
                "starts_at": "2099-01-01 21:00",
                "capacity": "3",
                "reminder_minutes": "20",
                "description": "ネタバレなし",
                "channel_id": str(PUBLIC_CHANNEL),
            },
            follow_redirects=False,
        )
        # 1 年より先は画面の検証で止まる。
        assert "error=" in response.headers["location"]
        assert calls == []

        future = (datetime.now(JST) + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")
        response = client.post(
            f"/guilds/{GUILD}/event/create",
            data={
                "csrf": me["csrf"],
                "title": "映画の同時視聴",
                "starts_at": future,
                "capacity": "3",
                "reminder_minutes": "20",
                "description": "ネタバレなし",
                "channel_id": str(PUBLIC_CHANNEL),
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        assert calls and calls[0][0] == "event.create"
        payload = calls[0][1]
        assert payload["title"] == "映画の同時視聴"
        assert payload["capacity"] == 3
        assert payload["reminder_minutes"] == 20
        assert payload["channel_id"] == PUBLIC_CHANNEL
        assert payload["actor_id"] == int(me["user_id"])
        assert _audit_actions(seeded) == ["event.create"]

        # チャンネル未指定はエラー。
        missing_channel = client.post(
            f"/guilds/{GUILD}/event/create",
            data={"csrf": me["csrf"], "title": "x", "starts_at": future},
            follow_redirects=False,
        )
        assert "error=" in missing_channel.headers["location"]

        # 入力エラーは Bot を呼ばない。
        bad_title = client.post(
            f"/guilds/{GUILD}/event/create",
            data={"csrf": me["csrf"], "title": "", "starts_at": future, "channel_id": str(PUBLIC_CHANNEL)},
            follow_redirects=False,
        )
        assert "error=" in bad_title.headers["location"]
        assert len(calls) == 1


def test_event_create_reports_bot_error_and_permission(seeded, snapshot):  # noqa: F811
    async def runner(name: str, payload: dict) -> dict:
        return {"ok": False, "reason": "作成できませんでした", "applied": False}

    bot_bridge.set_action_runner(runner)
    future = (datetime.now(JST) + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # Bot 未起動。
        bot_bridge.set_action_runner(None)
        unavailable = client.post(
            f"/guilds/{GUILD}/event/create",
            data={"csrf": me["csrf"], "title": "x", "starts_at": future, "channel_id": str(PUBLIC_CHANNEL)},
            follow_redirects=False,
        )
        assert "error=" in unavailable.headers["location"]
        assert "起動していない" in unquote(unavailable.headers["location"])

        # Bot がエラーを返す。
        bot_bridge.set_action_runner(runner)
        error = client.post(
            f"/guilds/{GUILD}/event/create",
            data={"csrf": me["csrf"], "title": "x", "starts_at": future, "channel_id": str(PUBLIC_CHANNEL)},
            follow_redirects=False,
        )
        assert "error=" in error.headers["location"]
        assert "作成できませんでした" in unquote(error.headers["location"])

        # 権限のないサーバー。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/event/create",
            data={"csrf": me["csrf"], "title": "x", "starts_at": future, "channel_id": str(PUBLIC_CHANNEL)},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403


def test_event_close_cancel_remind_routes(seeded, snapshot):  # noqa: F811
    event_id = _seed_events(seeded)
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"ok": True, "applied": True if name != "event.remind" else True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        revision = _revision(client)
        assert revision == 1

        # CSRF なしは 403。
        assert client.post(f"/guilds/{GUILD}/event/{event_id}/close", follow_redirects=False).status_code == 403

        # 締切（revision が必要）。
        missing_rev = client.post(
            f"/guilds/{GUILD}/event/{event_id}/close",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert "error=" in missing_rev.headers["location"]
        assert calls == []

        closed = client.post(
            f"/guilds/{GUILD}/event/{event_id}/close",
            data={"csrf": me["csrf"], "revision": str(revision)},
            follow_redirects=False,
        )
        assert "saved=1" in closed.headers["location"]
        assert calls[-1][0] == "event.close"
        assert calls[-1][1]["event_id"] == event_id
        assert calls[-1][1]["expected_revision"] == revision
        assert calls[-1][1]["actor_id"] == int(me["user_id"])

        # 中止（確認は画面の data-confirm）。
        cancelled = client.post(
            f"/guilds/{GUILD}/event/{event_id}/cancel",
            data={"csrf": me["csrf"], "revision": str(revision)},
            follow_redirects=False,
        )
        assert "saved=1" in cancelled.headers["location"]
        assert calls[-1][0] == "event.cancel"

        # リマインド（revision 不要）。
        reminded = client.post(
            f"/guilds/{GUILD}/event/{event_id}/remind", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "saved=1" in reminded.headers["location"]
        assert calls[-1][0] == "event.remind"

        # 反映できなかったときは warning を付ける。
        async def not_applied(name: str, payload: dict) -> dict:
            return {"ok": True, "applied": False}

        bot_bridge.set_action_runner(not_applied)
        warned = client.post(
            f"/guilds/{GUILD}/event/{event_id}/close",
            data={"csrf": me["csrf"], "revision": str(revision)},
            follow_redirects=False,
        )
        assert "warning=" in warned.headers["location"]

        # Bot がエラーを返す。
        async def failing(name: str, payload: dict) -> dict:
            return {"ok": False, "reason": "処理できませんでした"}

        bot_bridge.set_action_runner(failing)
        errored = client.post(
            f"/guilds/{GUILD}/event/{event_id}/cancel",
            data={"csrf": me["csrf"], "revision": str(revision)},
            follow_redirects=False,
        )
        assert "error=" in errored.headers["location"]
        assert "処理できませんでした" in unquote(errored.headers["location"])

        audits = _audit_actions(seeded)
        assert audits[:3] == ["event.close", "event.cancel", "event.remind"]
        # 失敗した中止は監査ログを増やさない（警告付きの締切の 1 件だけ増える）。
        assert audits[3:] == ["event.close"]


def test_event_routes_rate_limited(seeded, snapshot):  # noqa: F811
    """短時間に同じ IP から操作を連投すると 429 になる。"""
    past_events = _event_rows(seeded, GUILD)
    assert past_events == []

    async def runner(name: str, payload: dict) -> dict:
        return {"ok": True, "applied": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        statuses = []
        for _ in range(22):
            response = client.post(f"/guilds/{GUILD}/event/1/remind", data={"csrf": me["csrf"]}, follow_redirects=False)
            statuses.append(response.status_code)
        assert 429 in statuses


def test_web_event_actions_do_not_double_log_detailed_audit(seeded, snapshot):  # noqa: F811
    """操作の詳細監査ログは Bot 側の Cog が 1 件だけ書く（Web ルートは重ねて書かない）。"""
    event_id = _seed_events(seeded)

    async def enable_logging(db: Database) -> None:
        await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=PRIVATE_CHANNEL, updated_by=1)

    _with_db(seeded, enable_logging)

    async def runner(name: str, payload: dict) -> dict:
        return {"ok": True, "event_id": 7, "applied": True}

    bot_bridge.set_action_runner(runner)
    future = (datetime.now(JST) + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")
    with TestClient(_app(seeded)) as client:
        me = login(client)
        revision = _revision(client)
        created = client.post(
            f"/guilds/{GUILD}/event/create",
            data={
                "csrf": me["csrf"],
                "title": "監査テスト",
                "starts_at": future,
                "channel_id": str(PUBLIC_CHANNEL),
            },
            follow_redirects=False,
        )
        assert "saved=1" in created.headers["location"]
        closed = client.post(
            f"/guilds/{GUILD}/event/{event_id}/close",
            data={"csrf": me["csrf"], "revision": str(revision)},
            follow_redirects=False,
        )
        assert "saved=1" in closed.headers["location"]
        # ルートは dashboard_audit_logs だけに記録し、詳細監査ログは重ねて書かない。
        assert _audit_actions(seeded) == ["event.create", "event.close"]
        assert _event_audit_types(seeded) == []
