"""Web ダッシュボード 防衛レーダー第 2 弾（共有ネットワーク）＆ Phase C トライアル集計のテスト。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from cogs.radar import RadarAppealDMView, RadarAppealModal
from services import bot_bridge
from services import defense_radar_network as radar_network
from services.database import Database
from web.app import create_app

from .test_web import GOOD_GUILD, FakeOAuth, login, web_settings

GUILD = GOOD_GUILD
OTHER_GUILD = GOOD_GUILD + 999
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
        {
            "id": OTHER_GUILD,
            "name": "別サーバー",
            "bot_top_role_position": 50,
            "channels": [{"id": 222, "name": "mod-log", "type": "text", "bot_can_send": True}],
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


async def _with_db(db_path: Path, fn):
    database = Database(db_path)
    await database.connect()
    try:
        return await fn(database)
    finally:
        await database.close()


def _run_db(db_path: Path, fn):
    return asyncio.run(_with_db(db_path, fn))


@pytest.fixture
def env(tmp_path: Path):
    bot_bridge.set_snapshot(SNAPSHOT)
    settings = web_settings(tmp_path)
    _run_db(settings.db_path, lambda db: asyncio.sleep(0))
    app = create_app(settings=settings, oauth_client=FakeOAuth())
    with TestClient(app) as client:
        yield client, settings.db_path
    bot_bridge.set_snapshot({"ready": False, "guilds": []})


def test_radar_network_optin_retract_appeal_and_trial_summary(env):
    client, db_path = env
    login(client)

    page = client.get(f"/guilds/{GUILD}/radar")
    assert page.status_code == 200
    assert "共有ネットワーク（第 2 弾 opt-in）" in page.text
    assert "トライアル検証集計（直近 14 日）" in page.text
    csrf = _extract_csrf(page.text)

    # 範囲外はエラーで拒否（黙って clamp しない）
    res_oob = client.post(
        f"/guilds/{GUILD}/radar/network",
        data={
            "csrf": csrf,
            "subscribe_enabled": "1",
            "publish_enabled": "1",
            "max_external_points": "99",
            "min_corroboration_guilds": "2",
        },
        follow_redirects=False,
    )
    assert res_oob.status_code == 302
    assert "error=" in res_oob.headers["location"]

    # 不正なフラグ値もエラー
    res_bad_flag = client.post(
        f"/guilds/{GUILD}/radar/network",
        data={
            "csrf": csrf,
            "subscribe_enabled": "yes_typo",
            "publish_enabled": "0",
            "max_external_points": "20",
            "min_corroboration_guilds": "2",
        },
        follow_redirects=False,
    )
    assert res_bad_flag.status_code == 302
    assert "error=" in res_bad_flag.headers["location"]

    # 境界値 OK（max=25, min=1）
    res_max = client.post(
        f"/guilds/{GUILD}/radar/network",
        data={
            "csrf": csrf,
            "subscribe_enabled": "1",
            "publish_enabled": "1",
            "max_external_points": "25",
            "min_corroboration_guilds": "1",
        },
        follow_redirects=False,
    )
    assert res_max.status_code == 302
    assert "saved=1" in res_max.headers["location"]
    saved = _run_db(db_path, lambda db: radar_network.get_settings(db, GUILD))
    assert saved.subscribe_enabled is True
    assert saved.publish_enabled is True
    assert saved.max_external_points == 25
    assert saved.min_corroboration_guilds == 1

    # 境界値 OK（max=0, min=10）→ その後通常設定へ戻す
    res_min = client.post(
        f"/guilds/{GUILD}/radar/network",
        data={
            "csrf": csrf,
            "subscribe_enabled": "1",
            "publish_enabled": "1",
            "max_external_points": "0",
            "min_corroboration_guilds": "10",
        },
        follow_redirects=False,
    )
    assert res_min.status_code == 302
    saved_min = _run_db(db_path, lambda db: radar_network.get_settings(db, GUILD))
    assert saved_min.max_external_points == 0
    assert saved_min.min_corroboration_guilds == 10

    # シグナル投稿（自ギルド & 別ギルド）
    async def seed(db: Database):
        await radar_network.update_settings(db, OTHER_GUILD, actor_id=200, subscribe_enabled=True, publish_enabled=True)
        sig_own = await radar_network.publish_signal(
            db, GUILD, 777001, actor_id=100, category=radar_network.CATEGORY_SPAM_BURST, severity=2
        )
        sig_own2 = await radar_network.publish_signal(
            db, GUILD, 777002, actor_id=100, category=radar_network.CATEGORY_RAID_JOIN, severity=1
        )
        sig_other = await radar_network.publish_signal(
            db, OTHER_GUILD, 888001, actor_id=200, category=radar_network.CATEGORY_PHISHING_LINK, severity=3
        )
        app_own = await radar_network.submit_appeal(
            db, sig_own.id, submitted_by=777001, reason="自ギルド誤認", guild_id=GUILD
        )
        app_other = await radar_network.submit_appeal(
            db, sig_other.id, submitted_by=888001, reason="他ギルド秘密理由", guild_id=OTHER_GUILD
        )
        return sig_own, sig_own2, sig_other, app_own, app_other

    sig_own, sig_own2, sig_other, app_own, app_other = _run_db(db_path, seed)

    # 自ギルド画面に他ギルドのシグナル・異議理由が出ない
    scoped_page = client.get(f"/guilds/{GUILD}/radar")
    assert "自ギルド誤認" in scoped_page.text
    assert "他ギルド秘密理由" not in scoped_page.text
    assert "888001" not in scoped_page.text
    assert 'data-confirm="' in scoped_page.text

    # 他ギルドのシグナル撤回・異議裁定は拒否される
    res_other_retract = client.post(
        f"/guilds/{GUILD}/radar/network/signals/{sig_other.id}/retract",
        data={"csrf": csrf, "reason": "不正撤回"},
        follow_redirects=False,
    )
    assert res_other_retract.status_code == 302
    assert "error=" in res_other_retract.headers["location"]

    res_other_appeal = client.post(
        f"/guilds/{GUILD}/radar/network/appeals/{app_other.id}",
        data={"csrf": csrf, "decision": "accept"},
        follow_redirects=False,
    )
    assert res_other_appeal.status_code == 302
    assert "error=" in res_other_appeal.headers["location"]

    # 不正な decision は拒否
    res_bad_dec = client.post(
        f"/guilds/{GUILD}/radar/network/appeals/{app_own.id}",
        data={"csrf": csrf, "decision": "maybe"},
        follow_redirects=False,
    )
    assert res_bad_dec.status_code == 302
    assert "error=" in res_bad_dec.headers["location"]

    # 未知のシグナル・異議はエラーリダイレクト
    res_missing_sig = client.post(
        f"/guilds/{GUILD}/radar/network/signals/999999/retract",
        data={"csrf": csrf},
        follow_redirects=False,
    )
    assert res_missing_sig.status_code == 302
    assert "error=" in res_missing_sig.headers["location"]

    # 自ギルドの異議を容認 & 別シグナルを撤回
    res_appeal = client.post(
        f"/guilds/{GUILD}/radar/network/appeals/{app_own.id}",
        data={"csrf": csrf, "decision": "accept", "note": "確認済み解除"},
        follow_redirects=False,
    )
    assert res_appeal.status_code == 302
    assert "saved=1" in res_appeal.headers["location"]

    res_retract = client.post(
        f"/guilds/{GUILD}/radar/network/signals/{sig_own2.id}/retract",
        data={"csrf": csrf, "reason": "テスト撤回"},
        follow_redirects=False,
    )
    assert res_retract.status_code == 302
    assert "saved=1" in res_retract.headers["location"]

    # Phase C トライアル集計が正しく計算される
    summary = _run_db(db_path, lambda db: radar_network.trial_summary(db, GUILD, days=14))
    assert summary.total_signals == 2
    assert summary.retracted_signals == 2
    assert summary.accepted_appeals == 1
    assert summary.rejected_appeals == 0
    assert summary.false_positive_rate == 1.0
    assert summary.retraction_rate == 1.0


def test_dm_appeal_view_targets_exact_signal_and_guild(tmp_path: Path):
    db_path = tmp_path / "dm_appeal.db"

    async def scenario():
        database = Database(db_path)
        await database.connect()
        try:
            await radar_network.update_settings(
                database, GUILD, actor_id=1, subscribe_enabled=True, publish_enabled=True
            )
            await radar_network.update_settings(
                database, OTHER_GUILD, actor_id=2, subscribe_enabled=True, publish_enabled=True
            )
            sig1 = await radar_network.publish_signal(
                database, GUILD, 555001, actor_id=1, category=radar_network.CATEGORY_RAID_JOIN, severity=2
            )
            sig2 = await radar_network.publish_signal(
                database, OTHER_GUILD, 555001, actor_id=2, category=radar_network.CATEGORY_SPAM_BURST, severity=2
            )

            # 古い DM（sig1 / GUILD）のボタンを押すと、最新 sig2 ではなく sig1 を狙う
            view = RadarAppealDMView()
            fake_embed = SimpleNamespace(footer=SimpleNamespace(text=f"guild:{GUILD} signal:{sig1.id}"))
            fake_interaction = SimpleNamespace(
                user=SimpleNamespace(id=555001),
                guild_id=None,
                client=SimpleNamespace(db=database),
                message=SimpleNamespace(embeds=[fake_embed]),
                response=SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock()),
            )
            await view.open_appeal.callback(fake_interaction)
            fake_interaction.response.send_modal.assert_awaited_once()
            modal = fake_interaction.response.send_modal.call_args.args[0]
            assert isinstance(modal, RadarAppealModal)
            assert modal.signal_id == sig1.id
            assert modal.guild_id == GUILD

            # モーダル送信で sig1 のみ disputed 化 & GUILD の監査ログに記録
            modal.reason._value = "誤認でした"
            submit_interaction = SimpleNamespace(
                user=SimpleNamespace(id=555001),
                response=SimpleNamespace(send_message=AsyncMock()),
            )
            await modal.on_submit(submit_interaction)

            updated1 = await radar_network.get_signal(database, sig1.id)
            updated2 = await radar_network.get_signal(database, sig2.id)
            assert updated1 is not None and updated1.status == radar_network.STATUS_DISPUTED
            assert updated2 is not None and updated2.status == radar_network.STATUS_ACTIVE
            audits = await radar_network.list_audit_logs(database, GUILD, limit=10)
            assert any(a.action == "appeal_submitted" for a in audits)
        finally:
            await database.close()

    asyncio.run(scenario())
