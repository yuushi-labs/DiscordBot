"""Web ダッシュボードの匿名目安箱（`/guilds/{id}/suggestions`）画面のテスト。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import suggestions as suggest_service
from services.database import Database
from web.app import create_app

from .test_web import (
    GOOD_GUILD,
    NO_PERMISSION_GUILD,
    FakeOAuth,
    login,
    web_settings,
)

GUILD = GOOD_GUILD
AUTHOR_ID = 987654321
SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "channels": [
                {"id": 111, "name": "suggestions", "type": "text", "bot_can_send": True},
                {"id": 222, "name": "mod-log", "type": "text", "bot_can_send": True},
            ],
            "roles": [],
        },
    ],
    "latency_ms": 5,
}


def _extract_csrf(html: str) -> str:
    marker = 'name="csrf" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


@pytest.fixture
def env(tmp_path: Path):
    bot_bridge.set_snapshot(SNAPSHOT)
    settings = web_settings(tmp_path)
    database = Database(settings.db_path)
    asyncio.run(database.connect())
    app = create_app(settings=settings, oauth_client=FakeOAuth())
    with TestClient(app) as client:
        yield client, database
    asyncio.run(database.close())
    bot_bridge.set_snapshot({"ready": False, "guilds": []})


def test_suggestions_page_renders_and_hides_anonymous_author(env):
    client, database = env
    login(client)
    asyncio.run(suggest_service.save_settings(database, GUILD, channel_id=111, log_channel_id=222, anonymous=True))
    asyncio.run(suggest_service.create_suggestion(database, GUILD, AUTHOR_ID, "ダークモードを強化してほしい"))

    resp = client.get(f"/guilds/{GUILD}/suggestions")
    assert resp.status_code == 200
    assert "ダークモードを強化してほしい" in resp.text
    assert str(AUTHOR_ID) not in resp.text
    assert "匿名" in resp.text

    denied = client.get(f"/guilds/{NO_PERMISSION_GUILD}/suggestions")
    assert denied.status_code == 403


def test_suggestions_settings_and_status_update(env):
    client, database = env
    login(client)
    page = client.get(f"/guilds/{GUILD}/suggestions")
    assert page.status_code == 200
    csrf = _extract_csrf(page.text)

    save_resp = client.post(
        f"/guilds/{GUILD}/suggestions/settings",
        data={
            "csrf": csrf,
            "channel_id": "111",
            "log_channel_id": "222",
            "cooldown_seconds": "90",
            "auto_thread": "1",
            "anonymous": "1",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 302
    assert "saved=1" in save_resp.headers["location"]
    saved = asyncio.run(suggest_service.get_settings(database, GUILD))
    assert saved is not None
    assert saved.channel_id == 111
    assert saved.log_channel_id == 222
    assert saved.cooldown_seconds == 90

    item = asyncio.run(suggest_service.create_suggestion(database, GUILD, AUTHOR_ID, "チャンネル整理案"))
    upd_resp = client.post(
        f"/guilds/{GUILD}/suggestions/{item.id}/status",
        data={"csrf": csrf, "status": "approved", "note": "採用します！"},
        follow_redirects=False,
    )
    assert upd_resp.status_code == 302
    assert "saved=2" in upd_resp.headers["location"]
    updated = asyncio.run(suggest_service.get_suggestion(database, GUILD, item.id))
    assert updated is not None
    assert updated.status == "approved"
    assert updated.staff_note == "採用します！"
