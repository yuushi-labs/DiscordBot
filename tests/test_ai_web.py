"""AI モデレーション設定の Web（管理者限定・CSRF・使用状況表示）のテスト。"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, guild_settings
from services.database import Database
from web.app import create_app

from .test_web import GOOD_GUILD, MANAGE_GUILD_ONLY, FakeOAuth, login, seeded, web_settings  # noqa: F401


async def _disable(path) -> None:
    database = Database(path)
    await database.connect()
    await guild_settings.update_settings(database, GOOD_GUILD, ai_moderation_enabled=False, ai_dry_run=False)
    await database.close()


def _app(path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def test_settings_api_exposes_ai_defaults_and_usage(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        data = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert data["ai_moderation_enabled"] is False  # 既定 OFF
        assert data["ai_dry_run"] is True  # AI 専用ドライランは既定 ON
        assert data["ai_gray_threshold"] == 40
        assert data["ai_out_threshold"] == 70
        assert data["ai_out_action"] == "timeout"
        assert data["ai_excluded_channel_ids"] == []
        assert data["ai_usage"]["budget_usd"] == pytest.approx(4.70)
        assert data["ai_usage"]["cycle"]
        assert data["ai_usage"]["ai_available"] is False  # テスト環境では API キー未設定


def test_settings_api_updates_ai_settings_with_csrf(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={
                "csrf": me["csrf"],
                "ai_moderation_enabled": True,
                "ai_dry_run": False,
                "ai_excluded_channel_ids": [11, 12],
                "ai_gray_threshold": 35,
                "ai_out_threshold": 75,
                "ai_gray_heat": 2.5,
                "ai_out_heat": 9.0,
                "ai_out_action": "warn",
                "ai_min_confidence": 0.7,
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ai_moderation_enabled"] is True
        assert body["ai_dry_run"] is False
        assert body["ai_excluded_channel_ids"] == [11, 12]
        assert body["ai_gray_threshold"] == 35
        assert body["ai_out_threshold"] == 75
        assert body["ai_out_action"] == "warn"
        logs = client.get(f"/api/guilds/{GOOD_GUILD}/audit-logs").json()
        assert logs and logs[0]["action"] == "settings.update"
        assert logs[0]["detail"]["changes"]["ai_moderation_enabled"] is True
        assert logs[0]["detail"]["before"]["ai_moderation_enabled"] is False


def test_settings_api_requires_csrf_for_ai(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"ai_moderation_enabled": True},
        )
        assert response.status_code == 403


def test_settings_api_ai_change_requires_administrator(seeded):  # noqa: F811
    """「サーバー管理」だけのユーザーは AI 設定（外部送信・自動処置）を変えられない。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{MANAGE_GUILD_ONLY}/settings",
            json={"csrf": me["csrf"], "ai_moderation_enabled": True},
        )
        assert response.status_code == 403
        assert "管理者" in response.json()["detail"]


def test_settings_api_validates_ai_threshold_order(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"csrf": me["csrf"], "ai_gray_threshold": 80, "ai_out_threshold": 60},
        )
        assert response.status_code == 400
        assert "グレー" in response.json()["detail"]


def test_settings_api_rejects_unknown_ai_action(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"csrf": me["csrf"], "ai_out_action": "ban"},
        )
        assert response.status_code == 400


def test_settings_html_saves_ai_settings(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert page.status_code == 200
        # 外部送信の説明（TypeSafe / Jev AI・マスク・いつでも OFF）が画面にある。
        assert "TypeSafe" in page.text and "Jev AI" in page.text
        assert "いつでも OFF" in page.text
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={
                "csrf": me["csrf"],
                "preset": "standard",
                "ai_moderation_enabled": "1",
                "ai_dry_run": "1",
                "ai_excluded_channel_ids": "111, 222",
                "ai_gray_threshold": "45",
                "ai_out_threshold": "80",
                "ai_out_action": "delete",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        data = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert data["ai_moderation_enabled"] is True
        assert data["ai_dry_run"] is True
        assert data["ai_excluded_channel_ids"] == [111, 222]
        assert data["ai_gray_threshold"] == 45
        assert data["ai_out_threshold"] == 80
        assert data["ai_out_action"] == "delete"


def test_settings_html_ai_change_requires_administrator(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/settings",
            data={"csrf": me["csrf"], "preset": "standard", "ai_moderation_enabled": "1"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "error=" in response.headers["location"]
        # 変更されていない。
        data = client.get(f"/api/guilds/{MANAGE_GUILD_ONLY}/settings").json()
        assert data["ai_moderation_enabled"] is False


async def test_settings_api_rejects_empty_ai_action(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"csrf": me["csrf"], "ai_out_action": ""},
        )
        assert response.status_code == 400


async def test_non_admin_save_never_writes_ai_fields(db):
    """認可後に別の管理者が変えた AI 設定を、非管理者の保存で戻さない。"""
    await guild_settings.update_settings(db, 1, ai_moderation_enabled=True, ai_dry_run=True)
    await guild_settings.update_settings(
        db,
        1,
        ai_moderation_enabled=False,
        ai_dry_run=False,
        ai_fields_authorized=set(),
    )
    saved = await guild_settings.get_settings(db, 1)
    assert saved.ai_moderation_enabled is True
    assert saved.ai_dry_run is True


async def test_ai_numeric_overflow_is_an_input_error(db):
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, ai_out_heat=10**309)
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, ai_min_confidence=10**309)


def test_setup_ai_changes_ignore_untouched_values():
    from cogs import setup

    current = guild_settings.GuildSettings(guild_id=1, ai_moderation_enabled=False, ai_dry_run=True)
    draft = {
        "ai_moderation_enabled": True,
        "ai_dry_run": True,
        "_ai_base": {"ai_moderation_enabled": True, "ai_dry_run": True},
    }
    # 下書きの ON は編集開始時の値で、その後の `/ai off` を戻さない。
    assert setup._ai_changes(draft, current) == {}
    # 利用者が実際に OFF へ変えた場合も、最新値がすでに OFF なら書き換え不要。
    draft["ai_moderation_enabled"] = False
    assert setup._ai_changes(draft, current) == {}
    # 利用者が ON に変えた（編集開始時は OFF）場合だけ保存対象になる。
    base_off = {"ai_moderation_enabled": False, "ai_dry_run": True}
    draft = {"ai_moderation_enabled": True, "ai_dry_run": True, "_ai_base": base_off}
    assert setup._ai_changes(draft, current) == {"ai_moderation_enabled": True}


def test_settings_html_keeps_excluded_ids_missing_from_channel_list(seeded):  # noqa: F811
    """Bot のチャンネル一覧に無い保存済み ID（スレッド等）も選択状態で表示し、消さない。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, ai_excluded_channel_ids=[999])
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(
        {
            "ready": True,
            "guilds": [
                {
                    "id": str(GOOD_GUILD),
                    "name": "管理サーバー",
                    "member_count": 5,
                    "channels": [{"id": "1", "name": "general", "type": "text"}],
                    "roles": [],
                }
            ],
            "latency_ms": 10,
        }
    )
    try:
        with TestClient(_app(seeded)) as client:
            login(client)
            page = client.get(f"/guilds/{GOOD_GUILD}/settings")
            assert page.status_code == 200
            assert 'value="999" selected' in page.text
            assert "一覧にないチャンネル" in page.text
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_html_does_not_revert_ai_changes_made_while_the_form_was_open(seeded):  # noqa: F811
    """表示後に `/ai off` された場合、未編集のフォーム保存で ON に戻さない。"""

    async def enable() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, ai_moderation_enabled=True, ai_dry_run=True)
        await database.close()

    asyncio.run(enable())
    with TestClient(_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert 'name="ai_base_ai_moderation_enabled" value="1"' in page.text
        # 画面を開いた後に別操作（`/ai off`）が入る。
        asyncio.run(_disable(seeded))
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={
                "csrf": me["csrf"],
                "preset": "strict",
                # 画面は ON のまま送信する（利用者は AI を触っていない）。
                "ai_moderation_enabled": "1",
                "ai_dry_run": "1",
                "ai_base_ai_moderation_enabled": "1",
                "ai_base_ai_dry_run": "1",
                "ai_base_ai_excluded_channel_ids": "",
                "ai_base_ai_gray_threshold": "40",
                "ai_base_ai_out_threshold": "70",
                "ai_base_ai_gray_heat": "3.0",
                "ai_base_ai_out_heat": "8.0",
                "ai_base_ai_out_action": "timeout",
                "ai_base_ai_min_confidence": "0.6",
                "ai_gray_threshold": "40",
                "ai_out_threshold": "70",
                "ai_gray_heat": "3.0",
                "ai_out_heat": "8.0",
                "ai_out_action": "timeout",
                "ai_min_confidence": "0.6",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        data = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert data["preset"] == "strict"
        assert data["ai_moderation_enabled"] is False


def test_html_does_not_revert_ai_out_action_changed_while_open(seeded):  # noqa: F811
    async def enable_timeout() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(
            database, GOOD_GUILD, ai_moderation_enabled=True, ai_dry_run=True, ai_out_action="timeout"
        )
        await database.close()

    async def switch_to_warn() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, ai_out_action="warn")
        await database.close()

    asyncio.run(enable_timeout())
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.get(f"/guilds/{GOOD_GUILD}/settings")
        asyncio.run(switch_to_warn())
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={
                "csrf": me["csrf"],
                "preset": "strict",
                "ai_moderation_enabled": "1",
                "ai_dry_run": "1",
                "ai_out_action": "timeout",
                "ai_base_ai_moderation_enabled": "1",
                "ai_base_ai_dry_run": "1",
                "ai_base_ai_out_action": "timeout",
                "ai_base_ai_excluded_channel_ids": "",
                "ai_base_ai_gray_threshold": "40",
                "ai_base_ai_out_threshold": "70",
                "ai_base_ai_gray_heat": "3.0",
                "ai_base_ai_out_heat": "8.0",
                "ai_base_ai_min_confidence": "0.6",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        data = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert data["preset"] == "strict"
        assert data["ai_out_action"] == "warn"


def test_html_preserves_float_precision(seeded):  # noqa: F811
    async def seed_confidence() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, ai_min_confidence=0.6123456)
        await database.close()

    asyncio.run(seed_confidence())
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert 'name="ai_min_confidence" value="0.6123456"' in page.text


async def test_ai_settings_are_persisted_and_validated(db):
    """サービス層でも不正値・閾値の逆転・不明な処置を拒否する。"""
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, ai_gray_threshold=70, ai_out_threshold=70)
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, ai_out_action="ban")
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, ai_min_confidence=2)
    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, 1, ai_excluded_channel_ids="123")
    saved = await guild_settings.update_settings(
        db,
        1,
        ai_moderation_enabled=True,
        ai_out_threshold=85,
        ai_excluded_channel_ids=[5],
    )
    assert saved.ai_moderation_enabled is True
    assert saved.ai_out_threshold == 85
    assert saved.ai_excluded_channel_set == {5}
    # 未保存のギルドは安全な既定（OFF・ドライラン ON）。
    default = await guild_settings.get_settings(db, 2)
    assert default.ai_moderation_enabled is False
    assert default.ai_dry_run is True
