"""Web ダッシュボードの期限付きロール設定画面（`/guilds/{id}/roles`）のテスト。

- 画面が開けること・既定値（OFF・最大 365 日）の表示・有効な一覧・失敗一覧
- CSRF なし 403・権限のないギルド 403・`MANAGE_GUILD` だけでは拒否（管理者限定）
- 有効化に Bot のスナップショットと `manage_roles` が必要なこと
- 保存と監査（`dashboard_audit_logs` と詳細監査ログ `temp_role_admin_action`）
- `revision` の競合（409）・最大期間の検証
- 「今すぐ終了」で期限が「今」になり、監査ログに残ること
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import logging as audit_service
from services import temp_roles as temp_service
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

ROLE_SAFE = 101
ROLE_SAFE2 = 102


SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GOOD_GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "bot_permissions": 1 << 28,  # MANAGE_ROLES
            "channels": [],
            "roles": [
                {
                    "id": ROLE_SAFE,
                    "name": "一般",
                    "position": 10,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                },
                {
                    "id": ROLE_SAFE2,
                    "name": "常連",
                    "position": 11,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                },
            ],
        },
        {
            "id": MANAGE_GUILD_ONLY,
            "name": "管理権限だけ",
            "bot_top_position": 50,
            "channels": [],
            "roles": [],
        },
    ],
    "latency_ms": 5,
}

NO_BOT_SNAPSHOT = {"ready": False, "guilds": [], "latency_ms": None}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_snapshot(NO_BOT_SNAPSHOT)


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


def _settings(path: Path):
    return _with_db(path, lambda db: temp_service.get_settings(db, GOOD_GUILD))


def _audit_actions(path: Path) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (GOOD_GUILD,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def _audit_events(path: Path, event_type: str) -> list[dict]:
    async def read(db: Database) -> list[dict]:
        cursor = await db.conn.execute(
            "SELECT event_type, detail FROM audit_log_events WHERE guild_id = ? AND event_type = ? ORDER BY id ASC",
            (GOOD_GUILD, event_type),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [{"event_type": row["event_type"], "detail": json.loads(row["detail"] or "{}")} for row in rows]

    return _with_db(path, read)


def _seed_role(path: Path, *, expires_in: int = 3600):
    async def seed(db: Database) -> int:
        row = await temp_service.grant(
            db,
            guild_id=GOOD_GUILD,
            user_id=777,
            role_id=ROLE_SAFE,
            granted_by=555,
            duration_seconds=expires_in,
        )
        return row.id

    return _with_db(path, seed)


def _prepare(path: Path) -> None:
    async def seed(db: Database) -> None:
        await audit_service.save_config(db, GOOD_GUILD, updated_by=1, log_channel_id=556, enabled=True)

    _with_db(path, seed)


def test_roles_page_renders_defaults_and_list(seeded, snapshot):  # noqa: F811
    row_id = _seed_role(seeded)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/roles")
        assert page.status_code == 200
        assert "期限付きロール" in page.text
        assert f'action="/guilds/{GOOD_GUILD}/roles/settings"' in page.text
        assert "無効（既定）" in page.text
        assert "365 日" in page.text
        assert 'name="csrf"' in page.text
        assert 'name="revision" value="0"' in page.text
        # 有効な一覧にロール名・ユーザー ID が出る。
        assert "一般" in page.text
        assert "777" in page.text
        assert f"/guilds/{GOOD_GUILD}/roles/{row_id}/expire" in page.text
        # 機能タブから辿れる。
        assert f'href="/guilds/{GOOD_GUILD}/roles"' in page.text


def test_roles_save_requires_csrf_and_admin(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        assert client.post(f"/guilds/{GOOD_GUILD}/roles/settings", follow_redirects=False).status_code == 403
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/roles/settings",
            data={"csrf": me["csrf"], "enabled": "1", "max_days": "30", "revision": "0"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
        denied = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/roles/settings",
            data={"csrf": me["csrf"], "enabled": "1", "max_days": "30", "revision": "0"},
            follow_redirects=False,
        )
        assert denied.status_code == 302
        assert "error=" in denied.headers["location"]
        assert _with_db(seeded, lambda db: temp_service.get_settings(db, MANAGE_GUILD_ONLY)).enabled is False


def test_roles_save_persists_and_audits(seeded, snapshot):  # noqa: F811
    _prepare(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/roles/settings",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "max_days": "30"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        settings = _settings(seeded)
        assert settings.enabled is True
        assert settings.max_days == 30
        assert settings.revision == 1
        assert _audit_actions(seeded).count("roles.settings") == 1
        events = _audit_events(seeded, "temp_role_admin_action")
        assert len(events) == 1
        assert events[0]["detail"]["summary"] == "期限付きロールの設定を変更"
        assert "有効/無効: OFF → ON" in events[0]["detail"]["changes"]
        assert "最大期間（日）: 365 → 30" in events[0]["detail"]["changes"]

        page = client.get(f"/guilds/{GOOD_GUILD}/roles")
        assert "✅ 有効" in page.text
        assert 'name="revision" value="1"' in page.text


def test_roles_save_unchanged_and_validation(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        unchanged = client.post(
            f"/guilds/{GOOD_GUILD}/roles/settings",
            data={"csrf": me["csrf"], "revision": "0", "max_days": "365"},
            follow_redirects=False,
        )
        assert "saved=unchanged" in unchanged.headers["location"]

        for bad in ("0", "366", "abc"):
            bad_resp = client.post(
                f"/guilds/{GOOD_GUILD}/roles/settings",
                data={"csrf": me["csrf"], "revision": "0", "max_days": bad},
                follow_redirects=False,
            )
            assert bad_resp.status_code == 302
            assert "error=" in bad_resp.headers["location"]
        assert _settings(seeded).max_days == 365


def test_roles_enable_requires_bot_online_and_manage_roles(seeded):  # noqa: F811
    bot_bridge.set_snapshot(NO_BOT_SNAPSHOT)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/roles/settings",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "max_days": "30"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "error=" in response.headers["location"]
        assert _settings(seeded).enabled is False

    # Bot はいるが「ロールの管理」権限が無いスナップショットも拒否する。
    no_perm = json.loads(json.dumps(SNAPSHOT))
    no_perm["guilds"][0]["bot_permissions"] = 0
    bot_bridge.set_snapshot(no_perm)
    try:
        with TestClient(_app(seeded)) as client:
            me = login(client)
            response = client.post(
                f"/guilds/{GOOD_GUILD}/roles/settings",
                data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "max_days": "30"},
                follow_redirects=False,
            )
            assert "error=" in response.headers["location"]
            assert _settings(seeded).enabled is False
    finally:
        bot_bridge.set_snapshot(NO_BOT_SNAPSHOT)


def test_roles_revision_conflict_returns_409_and_preserves_input(seeded, snapshot):  # noqa: F811
    def bump() -> None:
        _with_db(seeded, lambda db: temp_service.update_settings(db, GOOD_GUILD, max_days=10, expected_revision=0))

    bump()
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/roles/settings",
            data={"csrf": me["csrf"], "revision": "0", "max_days": "20"},
        )
        assert response.status_code == 409
        assert "他の人が先に" in response.text
        assert 'name="max_days" value="20"' in response.text or 'value="20"' in response.text
        assert 'name="revision"' in response.text
    assert _settings(seeded).max_days == 10


def test_roles_expire_now_sets_expiry_and_audits(seeded, snapshot):  # noqa: F811
    row_id = _seed_role(seeded, expires_in=3600)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/roles/{row_id}/expire",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=expired" in response.headers["location"]
        row = _with_db(seeded, lambda db: temp_service.get_role(db, row_id))
        assert row is not None
        assert temp_service.remaining_seconds(row.expires_at, now=datetime.now(UTC)) == 0
        assert _audit_actions(seeded).count("roles.expire") == 1

        missing = client.post(
            f"/guilds/{GOOD_GUILD}/roles/999999/expire",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert "error=" in missing.headers["location"]


def test_roles_expire_requires_csrf_and_admin(seeded, snapshot):  # noqa: F811
    row_id = _seed_role(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        assert client.post(f"/guilds/{GOOD_GUILD}/roles/{row_id}/expire", follow_redirects=False).status_code == 403
        denied = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/roles/{row_id}/expire",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert denied.status_code == 302
        assert "error=" in denied.headers["location"]
    # 期限は変わっていない。
    row = _with_db(seeded, lambda db: temp_service.get_role(db, row_id))
    assert row is not None and temp_service.remaining_seconds(row.expires_at) > 0


def test_roles_page_rejects_guild_without_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/roles").status_code == 403


def test_roles_page_shows_failed_rows(seeded, snapshot):  # noqa: F811
    async def seed(db: Database) -> None:
        row = await temp_service.grant(
            db, guild_id=GOOD_GUILD, user_id=777, role_id=ROLE_SAFE, granted_by=555, duration_seconds=60
        )
        moment = datetime.now(UTC) + timedelta(seconds=61)
        for _ in range(temp_service.MAX_ATTEMPTS):
            await temp_service.record_failure(db, row.id, "Bot に「ロールの管理」権限がありません。", now=moment)
            moment += timedelta(seconds=120)

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/roles")
        assert "剥離に失敗したまま残っている" in page.text
        assert "ロールの管理" in page.text


def test_roles_settings_form_stays_available_without_bot_manage_roles(seeded, snapshot):  # noqa: F811
    """Bot に manage_roles が無くても、管理者は画面から無効にできる（フォームを隠さない）。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        enabled = client.post(
            f"/guilds/{GOOD_GUILD}/roles/settings",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "max_days": "30"},
            follow_redirects=False,
        )
        assert "saved=1" in enabled.headers["location"]

        # Bot の権限が失われた（manage_roles なし）状態。
        no_perm = json.loads(json.dumps(SNAPSHOT))
        no_perm["guilds"][0]["bot_permissions"] = 0
        bot_bridge.set_snapshot(no_perm)
        try:
            page = client.get(f"/guilds/{GOOD_GUILD}/roles")
            assert f'action="/guilds/{GOOD_GUILD}/roles/settings"' in page.text
            assert "新しく有効にできません" in page.text
            # 無効化はできる。
            disabled = client.post(
                f"/guilds/{GOOD_GUILD}/roles/settings",
                data={"csrf": me["csrf"], "revision": "1", "max_days": "30"},
                follow_redirects=False,
            )
            assert "saved=1" in disabled.headers["location"]
            assert _settings(seeded).enabled is False
            # OFF→ON は Bot の権限が無いので拒否される。
            denied = client.post(
                f"/guilds/{GOOD_GUILD}/roles/settings",
                data={"csrf": me["csrf"], "revision": "2", "enabled": "1", "max_days": "30"},
                follow_redirects=False,
            )
            assert "error=" in denied.headers["location"]
            assert _settings(seeded).enabled is False
        finally:
            bot_bridge.set_snapshot(NO_BOT_SNAPSHOT)


def test_roles_expire_retries_failed_record(seeded, snapshot):  # noqa: F811

    async def seed(db: Database) -> int:
        row = await temp_service.grant(
            db, guild_id=GOOD_GUILD, user_id=777, role_id=ROLE_SAFE, granted_by=555, duration_seconds=60
        )
        moment = datetime.now(UTC) + timedelta(seconds=61)
        for _ in range(temp_service.MAX_ATTEMPTS):
            await temp_service.record_failure(db, row.id, "HTTP 500", now=moment)
            moment += timedelta(seconds=120)
        return row.id

    row_id = _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/roles")
        assert "剥離に失敗したまま残っている" in page.text
        assert f"/guilds/{GOOD_GUILD}/roles/{row_id}/expire" in page.text
        assert "もう一度剥離する" in page.text

        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/roles/{row_id}/expire",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert "saved=expired" in response.headers["location"]
        row = _with_db(seeded, lambda db: temp_service.get_role(db, row_id))
        assert row is not None
        assert row.status == temp_service.STATUS_ACTIVE
        assert temp_service.remaining_seconds(row.expires_at, now=datetime.now(UTC)) == 0


def test_roles_page_shows_total_active_count_beyond_list_limit(seeded, snapshot):  # noqa: F811

    async def seed(db: Database) -> None:
        for index in range(temp_service.LIST_LIMIT + 1):
            await temp_service.grant(
                db,
                guild_id=GOOD_GUILD,
                user_id=10000 + index,
                role_id=ROLE_SAFE,
                granted_by=555,
                duration_seconds=3600,
            )

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/roles")
        assert f"有効な期限付きロール（{temp_service.LIST_LIMIT + 1} 件）" in page.text
        assert f"{temp_service.LIST_LIMIT} 件だけ表示しています" in page.text
