"""Web ダッシュボード 防衛レーダー第 2 弾（共有ネットワーク）画面のテスト。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import defense_radar_network as radar_network
from services.database import Database
from web.app import create_app

from .test_web import GOOD_GUILD, FakeOAuth, login, web_settings

GUILD = GOOD_GUILD
SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "channels": [{"id": 111, "name": "mod-log", "type": "text", "bot_can_send": True}],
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


def test_radar_network_optin_retract_and_appeal(env):
    client, database = env
    login(client)

    page = client.get(f"/guilds/{GUILD}/radar")
    assert page.status_code == 200
    assert "共有ネットワーク（第 2 弾 opt-in）" in page.text
    csrf = _extract_csrf(page.text)

    # 受信 / 送信 ON に更新
    res = client.post(
        f"/guilds/{GUILD}/radar/network",
        data={
            "csrf": csrf,
            "subscribe_enabled": "1",
            "publish_enabled": "1",
            "max_external_points": "20",
            "min_corroboration_guilds": "2",
        },
        follow_redirects=False,
    )
    assert res.status_code == 302
    assert "saved=1" in res.headers["location"]
    saved = asyncio.run(radar_network.get_settings(database, GUILD))
    assert saved.subscribe_enabled is True
    assert saved.publish_enabled is True
    assert saved.max_external_points == 20

    # シグナル投稿 → 異議申立て → Web から容認
    sig = asyncio.run(
        radar_network.publish_signal(
            database,
            GUILD,
            777001,
            actor_id=100,
            category=radar_network.CATEGORY_SPAM_BURST,
            severity=2,
        )
    )
    appeal = asyncio.run(
        radar_network.submit_appeal(database, sig.id, submitted_by=777001, reason="誤認", guild_id=GUILD)
    )
    res_appeal = client.post(
        f"/guilds/{GUILD}/radar/network/appeals/{appeal.id}",
        data={"csrf": csrf, "decision": "accept", "note": "確認済み解除"},
        follow_redirects=False,
    )
    assert res_appeal.status_code == 302
    updated_appeal = asyncio.run(radar_network.list_appeals(database, signal_id=sig.id))
    assert updated_appeal[0].status == radar_network.APPEAL_ACCEPTED

    # 別シグナルは Web から撤回
    sig2 = asyncio.run(
        radar_network.publish_signal(
            database,
            GUILD,
            777002,
            actor_id=100,
            category=radar_network.CATEGORY_RAID_JOIN,
            severity=1,
        )
    )
    res_retract = client.post(
        f"/guilds/{GUILD}/radar/network/signals/{sig2.id}/retract",
        data={"csrf": csrf, "reason": "テスト撤回"},
        follow_redirects=False,
    )
    assert res_retract.status_code == 302
    sigs = asyncio.run(radar_network.list_signals(database, user_id=777002))
    assert sigs[0].status == radar_network.STATUS_RETRACTED
