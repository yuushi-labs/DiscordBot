"""Web ダッシュボードのスティッキーロール設定画面（`/guilds/{id}/stickyroles`）のテスト。

- 画面が開けること・既定値の表示・保存中件数・復元できないロールの警告
- CSRF なし 403・権限のないギルド 403・`MANAGE_GUILD` だけでは拒否（管理者限定）
- 保存と監査（`dashboard_audit_logs` と詳細監査ログ `sticky_role_admin_action`）
- 対象ロールの検証（危険な権限・`managed`・`@everyone`・Bot より上・予約ロール・非公開チャンネル閲覧）
- `revision` の競合（409）・保持日数の検証
"""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, guild_settings
from services import logging as audit_service
from services import sticky_roles as sticky_service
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

SAFE = 101
SAFE2 = 102
EXCLUDED = 103
DANGEROUS = 104
MANAGED = 105
ABOVE = 106
DEFAULT_ROLE = 107
RESERVED = 108
PRIVATE_VIEWER = 109
PRIVATE_CHANNEL = 555


def _role(
    role_id: int,
    name: str,
    *,
    position: int = 10,
    permissions: int = 0,
    managed: bool = False,
    is_default: bool = False,
    channel_overwrites: dict | None = None,
) -> dict:
    return {
        "id": role_id,
        "name": name,
        "position": position,
        "permissions": permissions,
        "managed": managed,
        "is_default": is_default,
        "channel_overwrites": channel_overwrites or {},
    }


SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GOOD_GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "bot_permissions": 1 << 28,  # MANAGE_ROLES
            "channels": [
                {"id": PRIVATE_CHANNEL, "name": "staff-only", "type": "text", "private": True, "nsfw": False},
                {"id": 556, "name": "general", "type": "text", "private": False, "nsfw": False},
            ],
            "roles": [
                _role(SAFE, "一般", position=10),
                _role(SAFE2, "常連", position=11),
                _role(EXCLUDED, "ミュート", position=12),
                _role(DANGEROUS, "管理者", position=40, permissions=8),  # ADMINISTRATOR
                _role(MANAGED, "連携ロール", position=20, managed=True),
                _role(ABOVE, "Botより上", position=60),
                _role(DEFAULT_ROLE, "@everyone", position=0, is_default=True),
                _role(RESERVED, "管理者/Mod", position=30),
                _role(
                    PRIVATE_VIEWER,
                    "非公開チャンネル閲覧",
                    position=15,
                    channel_overwrites={str(PRIVATE_CHANNEL): {"allow": 1024, "private": True}},
                ),
            ],
        },
        {
            "id": MANAGE_GUILD_ONLY,
            "name": "管理権限だけ",
            "bot_top_role_position": 50,
            "channels": [],
            "roles": [],
        },
    ],
    "latency_ms": 5,
}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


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


def _get_settings(path: Path) -> sticky_service.StickyRoleSettings:
    return _with_db(path, lambda db: sticky_service.get_settings(db, GOOD_GUILD))


def _audit_actions(path: Path, guild_id: int) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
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


def _prepare(path: Path) -> None:
    """予約ロール（管理者/Mod）と監査ログの設定を入れる。"""

    async def seed(db: Database) -> None:
        await guild_settings.update_settings(db, GOOD_GUILD, admin_role_ids=[RESERVED])
        await audit_service.save_config(db, GOOD_GUILD, updated_by=1, log_channel_id=556, enabled=True)
        await sticky_service.save_snapshot(db, GOOD_GUILD, 777, [SAFE])

    _with_db(path, seed)


def test_stickyroles_page_renders_defaults_and_saved_state(seeded, snapshot):  # noqa: F811
    _prepare(seeded)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/stickyroles")
        assert page.status_code == 200
        assert "スティッキーロール" in page.text
        assert f'action="/guilds/{GOOD_GUILD}/stickyroles"' in page.text
        assert "無効（既定）" in page.text
        assert "1 人分" in page.text
        assert "対象モード" in page.text
        assert 'name="csrf"' in page.text
        # 機能タブから辿れる。
        assert f'href="/guilds/{GOOD_GUILD}/stickyroles"' in page.text


def test_stickyroles_save_requires_csrf_and_admin(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert client.post(f"/guilds/{GOOD_GUILD}/stickyroles", follow_redirects=False).status_code == 403
        # 権限のないギルドは 403。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/stickyroles",
            data={"csrf": me["csrf"], "enabled": "1"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
        # MANAGE_GUILD だけ（管理者でない）は管理系の権限がないため拒否される。
        denied = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/stickyroles",
            data={"csrf": me["csrf"], "enabled": "1"},
            follow_redirects=False,
        )
        assert denied.status_code == 302
        assert "error=" in denied.headers["location"]
        assert _with_db(seeded, lambda db: sticky_service.get_settings(db, MANAGE_GUILD_ONLY)).enabled is False


def test_stickyroles_save_persists_and_audits(seeded, snapshot):  # noqa: F811
    _with_db(
        seeded,
        lambda db: audit_service.save_config(db, GOOD_GUILD, updated_by=1, log_channel_id=556, enabled=True),
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/stickyroles",
            data={
                "csrf": me["csrf"],
                "revision": "absent",
                "enabled": "1",
                "mode": "selected",
                "retention_days": "14",
                "role_ids": [str(SAFE), str(SAFE2)],
                "excluded_role_ids": [str(EXCLUDED)],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        settings = _get_settings(seeded)
        assert settings.enabled is True
        assert settings.mode == "selected"
        assert settings.role_ids == [SAFE, SAFE2]
        assert settings.excluded_role_ids == [EXCLUDED]
        assert settings.retention_days == 14
        assert _audit_actions(seeded, GOOD_GUILD).count("stickyroles.update") == 1
        events = _audit_events(seeded, "sticky_role_admin_action")
        assert len(events) == 1
        assert events[0]["detail"]["summary"] == "スティッキーロールの設定を変更"
        assert "有効/無効: OFF → ON" in events[0]["detail"]["changes"]

        # 画面に保存後の状態と保存件数が出る。
        page = client.get(f"/guilds/{GOOD_GUILD}/stickyroles")
        assert "✅ 有効" in page.text
        assert "一般" in page.text
        assert "ミュート" in page.text


def test_stickyroles_omitted_values_keep_existing(seeded, snapshot):  # noqa: F811
    """`enabled` を送らないフォーム（チェックを外した）で OFF になり、他の項目は省略でも保持される。"""

    async def seed(db: Database) -> None:
        await sticky_service.update_settings(
            db,
            GOOD_GUILD,
            enabled=True,
            mode="all_safe",
            role_ids=[SAFE],
            excluded_role_ids=[EXCLUDED],
            retention_days=20,
        )

    _with_db(seeded, seed)
    saved = _get_settings(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/stickyroles",
            data={
                "csrf": me["csrf"],
                "revision": saved.updated_at or "absent",
                "mode": "all_safe",
                "role_ids": [str(SAFE)],
                "excluded_role_ids": [str(EXCLUDED)],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302 and "saved=1" in response.headers["location"]
        updated = _get_settings(seeded)
        assert updated.enabled is False
        assert updated.mode == "all_safe"
        assert updated.role_ids == [SAFE]
        assert updated.excluded_role_ids == [EXCLUDED]
        assert updated.retention_days == 20


@pytest.mark.parametrize(
    ("role_id", "needle"),
    [
        (DANGEROUS, "危険な権限"),
        (MANAGED, "外部連携"),
        (ABOVE, "最上位ロール以上"),
        (DEFAULT_ROLE, "@everyone"),
        (RESERVED, "管理者/Mod"),
        (PRIVATE_VIEWER, "非公開チャンネル"),
    ],
)
def test_stickyroles_rejects_unsafe_roles(seeded, snapshot, role_id, needle):  # noqa: F811
    _prepare(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/stickyroles",
            data={
                "csrf": me["csrf"],
                "revision": "absent",
                "mode": "selected",
                "retention_days": "30",
                "role_ids": [str(role_id)],
                "excluded_role_ids": [],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = response.headers["location"]
        assert "error=" in location, location
        assert needle in unquote(location), unquote(location)
        assert _get_settings(seeded).role_ids == []


def test_stickyroles_rejects_when_bot_snapshot_missing(seeded):  # noqa: F811
    bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/stickyroles",
            data={
                "csrf": me["csrf"],
                "revision": "absent",
                "mode": "selected",
                "role_ids": [str(SAFE)],
                "excluded_role_ids": [],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "error=" in response.headers["location"]
        assert "Bot" in unquote(response.headers["location"])
        assert _get_settings(seeded).role_ids == []


def test_stickyroles_retention_validation(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        for bad in ("0", "91", "abc"):
            response = client.post(
                f"/guilds/{GOOD_GUILD}/stickyroles",
                data={"csrf": me["csrf"], "revision": "absent", "retention_days": bad},
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "error=" in response.headers["location"], bad
            assert _get_settings(seeded).retention_days == 30


def test_stickyroles_revision_conflict_returns_409(seeded, snapshot):  # noqa: F811
    saved = _with_db(
        seeded,
        lambda db: sticky_service.update_settings(db, GOOD_GUILD, enabled=True, retention_days=10),
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/stickyroles",
            data={
                "csrf": me["csrf"],
                "revision": "stale-revision",
                "enabled": "1",
                "mode": "selected",
                "retention_days": "10",
                "role_ids": [],
                "excluded_role_ids": [],
            },
            follow_redirects=False,
        )
        assert response.status_code == 409
        assert _get_settings(seeded).updated_at == saved.updated_at


def test_stickyroles_page_warns_about_unrestorable_roles(seeded, snapshot):  # noqa: F811
    _prepare(seeded)
    _with_db(
        seeded,
        lambda db: sticky_service.update_settings(db, GOOD_GUILD, role_ids=[DANGEROUS, RESERVED, PRIVATE_VIEWER]),
    )
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/stickyroles")
        assert page.status_code == 200
        assert "いま復元できない対象ロールがあります" in page.text
        assert "危険な権限" in page.text
        assert "管理者/Mod" in page.text
        # 非公開チャンネルの名前は画面に出さない。
        assert sticky_service.CHANNEL_PROBLEM_SUMMARY in page.text
        assert "staff-only" not in page.text


def test_stickyroles_enable_requires_bot_manage_roles(seeded):  # noqa: F811
    snap = copy.deepcopy(SNAPSHOT)
    snap["guilds"][0]["bot_permissions"] = 0
    bot_bridge.set_snapshot(snap)
    try:
        with TestClient(_app(seeded)) as client:
            me = login(client)
            response = client.post(
                f"/guilds/{GOOD_GUILD}/stickyroles",
                data={
                    "csrf": me["csrf"],
                    "revision": "absent",
                    "enabled": "1",
                    "mode": "all_safe",
                    "retention_days": "30",
                },
                follow_redirects=False,
            )
            assert response.status_code == 302
            location = unquote(response.headers["location"])
            assert "error=" in location and "ロールの管理" in location
            assert _get_settings(seeded).enabled is False
    finally:
        bot_bridge.set_snapshot(SNAPSHOT)


def test_stickyroles_rejects_stale_snapshot(seeded):  # noqa: F811
    old = datetime.now(UTC) - timedelta(seconds=bot_bridge.SNAPSHOT_TTL_SECONDS + 30)
    bot_bridge.set_snapshot(SNAPSHOT, now=old)
    try:
        with TestClient(_app(seeded)) as client:
            me = login(client)
            response = client.post(
                f"/guilds/{GOOD_GUILD}/stickyroles",
                data={
                    "csrf": me["csrf"],
                    "revision": "absent",
                    "enabled": "1",
                    "mode": "all_safe",
                    "retention_days": "30",
                },
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "error=" in response.headers["location"]
            assert _get_settings(seeded).enabled is False
            page = client.get(f"/guilds/{GOOD_GUILD}/stickyroles")
            assert "状態を取得できない" in page.text
    finally:
        bot_bridge.set_snapshot(SNAPSHOT)


def test_stickyroles_save_error_does_not_leak_channel_name(seeded, snapshot):  # noqa: F811
    _prepare(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/stickyroles",
            data={
                "csrf": me["csrf"],
                "revision": "absent",
                "mode": "selected",
                "role_ids": [str(PRIVATE_VIEWER)],
                "excluded_role_ids": [],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = unquote(response.headers["location"])
        assert "error=" in location
        assert "staff-only" not in location
        assert _get_settings(seeded).role_ids == []
