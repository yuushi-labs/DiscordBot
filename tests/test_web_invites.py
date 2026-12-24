"""招待トラッカーの Web ダッシュボード（`/guilds/{id}/invites`）のテスト。

- 画面が開けること・既定 OFF・集計・ランキング・最近の参加記録・ログ通知チャンネルの候補
- 設定の保存（ON/OFF・ログ通知・Fake 判定日数・新規アカウント日数）と revision による同時編集の検出
- ログ通知チャンネルは非公開のみ（公開・一覧にない ID は拒否）・Bot 起動中のライブ確認
- 履歴のリセット（revision の照合・監査ログ）
- CSRF なし 403・権限のないギルド 403・`MANAGE_GUILD` での操作・詳細監査ログ
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import invites as invites_service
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
LOG_CHANNEL = 555
PUBLIC_CHANNEL = 556
VOICE_CHANNEL = 557


def _channel(channel_id: int, name: str, channel_type: str = "text", *, private: bool = True) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": channel_type,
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
            _channel(LOG_CHANNEL, "管理ログ", private=True),
            _channel(PUBLIC_CHANNEL, "general", private=False),
            _channel(VOICE_CHANNEL, "雑談", "voice", private=False),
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
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _app(path: Path, oauth=None):
    return create_app(settings=web_settings(path.parent), oauth_client=oauth or FakeOAuth())


def _redirect_error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


def _revision(client: TestClient, guild_id: int = GUILD) -> int:
    page = client.get(f"/guilds/{guild_id}/invites")
    assert page.status_code == 200
    match = re.search(r'name="revision" value="(\d+)"', page.text)
    assert match is not None
    return int(match.group(1))


def _with_db(path: Path, callback):
    async def run():
        database = Database(path)
        await database.connect()
        try:
            return await callback(database)
        finally:
            await database.close()

    return asyncio.run(run())


def _audit_actions(path: Path, guild_id: int = GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def _invite_events(path: Path, guild_id: int = GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT event_type FROM audit_log_events WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["event_type"]) for row in rows]

    return _with_db(path, read)


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_invites_page_renders_defaults_and_private_channel_options(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/invites")
        assert page.status_code == 200
        assert "招待トラッカー" in page.text
        assert "既定 OFF" in page.text
        assert "推測しません" in page.text
        assert f'action="/guilds/{GUILD}/invites"' in page.text
        assert f'action="/guilds/{GUILD}/invites/reset"' in page.text
        assert 'name="revision" value="0"' in page.text
        assert "まだ参加記録はありません" in page.text
        assert "まだ招待コードを特定できた参加者がいません" in page.text
        # ログ通知の候補は非公開テキストチャンネルだけ（公開・ボイスは出さない）。
        assert "#管理ログ" in page.text
        assert "#general（" not in page.text
        assert "雑談" not in page.text
        # 機能設定のサブタブと索引にも載っている。
        assert "feature-tabs" in page.text
        features = client.get(f"/guilds/{GUILD}/features")
        assert f'href="/guilds/{GUILD}/invites"' in features.text
        assert "招待トラッカー" in features.text


def test_invites_page_requires_guild_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/invites").status_code == 403


def test_invites_page_shows_summary_ranking_and_recent(seeded, snapshot):  # noqa: F811
    async def seed(db: Database) -> None:
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        await invites_service.save_config(db, GUILD, enabled=True, log_channel_id=LOG_CHANNEL, updated_by=1)
        await invites_service.replace_cache(
            db, GUILD, [{"code": "abc123", "uses": 0, "inviter_id": 55, "inviter_name": "招待者A"}]
        )
        await invites_service.record_join(
            db,
            GUILD,
            user_id=601,
            user_name="新入り",
            fresh_invites=[{"code": "abc123", "uses": 1, "inviter_id": 55, "inviter_name": "招待者A"}],
            now=t0,
        )
        await invites_service.record_leave(db, GUILD, 601, now=t0 + timedelta(hours=2))

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/invites")
        assert page.status_code == 200
        assert "招待者A" in page.text
        assert "abc123" in page.text
        assert "新入り" in page.text
        assert "Fake（短期離脱）" in page.text
        assert ">ON<" not in page.text  # テキストの装飾に頼らない
        assert "ON ・ 記録 1 件" in page.text
        # ログ通知チャンネルが選択状態で表示される。
        assert f'value="{LOG_CHANNEL}" selected' in page.text


# --------------------------------------------------------------------------- #
# 設定の保存
# --------------------------------------------------------------------------- #
def test_invites_settings_save_revision_and_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert client.post(f"/guilds/{GUILD}/invites", follow_redirects=False).status_code == 403
        # 権限のないギルドは 403（write_guild_access）。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/invites",
            data={"csrf": me["csrf"], "revision": "0", "fake_days": "1", "new_account_days": "7"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403

        saved = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "log_channel_id": str(LOG_CHANNEL),
                "fake_days": "2",
                "new_account_days": "14",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 302
        assert "saved=1" in saved.headers["location"]
        config = _with_db(seeded, lambda db: invites_service.get_config(db, GUILD))
        assert config.enabled is True
        assert config.log_channel_id == LOG_CHANNEL
        assert config.fake_days == 2
        assert config.new_account_days == 14
        assert config.revision == 1
        assert _audit_actions(seeded) == ["invites.update"]

        # 同じ内容では監査ログを増やさない。
        same = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "enabled": "1",
                "log_channel_id": str(LOG_CHANNEL),
                "fake_days": "2",
                "new_account_days": "14",
            },
            follow_redirects=False,
        )
        assert "saved=1" in same.headers["location"]
        assert _audit_actions(seeded) == ["invites.update"]

        # 古い revision は拒否する。
        stale = client.post(
            f"/guilds/{GUILD}/invites",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "0", "fake_days": "2", "new_account_days": "14"},
            follow_redirects=False,
        )
        assert "別の画面" in _redirect_error(stale)
        assert _with_db(seeded, lambda db: invites_service.get_config(db, GUILD)).enabled is True

        # 範囲外の日数・revision 不正はエラー。
        bad_fake = client.post(
            f"/guilds/{GUILD}/invites",
            data={"csrf": me["csrf"], "revision": "1", "fake_days": "31", "new_account_days": "7"},
            follow_redirects=False,
        )
        assert "Fake 判定日数" in _redirect_error(bad_fake)
        bad_new = client.post(
            f"/guilds/{GUILD}/invites",
            data={"csrf": me["csrf"], "revision": "1", "fake_days": "1", "new_account_days": "91"},
            follow_redirects=False,
        )
        assert "新規アカウント" in _redirect_error(bad_new)
        bad_revision = client.post(
            f"/guilds/{GUILD}/invites",
            data={"csrf": me["csrf"], "revision": "abc", "fake_days": "1", "new_account_days": "7"},
            follow_redirects=False,
        )
        assert "再読み込み" in _redirect_error(bad_revision)

        # 公開チャンネル・一覧に無いチャンネルはログ通知に指定できない。
        public = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "enabled": "1",
                "log_channel_id": str(PUBLIC_CHANNEL),
                "fake_days": "2",
                "new_account_days": "14",
            },
            follow_redirects=False,
        )
        assert "公開チャンネル" in _redirect_error(public)
        unknown = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "enabled": "1",
                "log_channel_id": "999999",
                "fake_days": "2",
                "new_account_days": "14",
            },
            follow_redirects=False,
        )
        assert "見つかりません" in _redirect_error(unknown)
        assert _with_db(seeded, lambda db: invites_service.get_config(db, GUILD)).log_channel_id == LOG_CHANNEL

        # 通知先なし（空）でも保存できる（ログ通知は任意）。
        cleared = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "enabled": "1",
                "log_channel_id": "",
                "fake_days": "2",
                "new_account_days": "14",
            },
            follow_redirects=False,
        )
        assert "saved=1" in cleared.headers["location"]
        assert _with_db(seeded, lambda db: invites_service.get_config(db, GUILD)).log_channel_id is None


def test_invites_settings_allowed_for_manage_guild_only(seeded, snapshot):  # noqa: F811
    """招待トラッカーは `/invites` と同じ「サーバー管理」権限で操作できる。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/invites",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "fake_days": "1", "new_account_days": "7"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"], response.headers.get("location")
        assert _with_db(seeded, lambda db: invites_service.get_config(db, MANAGE_GUILD_ONLY)).enabled is True


def test_invites_settings_also_record_detailed_audit_event(seeded, snapshot):  # noqa: F811
    async def enable(db: Database) -> None:
        await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=555, enabled=True)

    _with_db(seeded, enable)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/invites",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "fake_days": "3", "new_account_days": "7"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert _invite_events(seeded) == ["invite_admin_action"]


def test_invites_enable_requests_cache_refresh_when_bot_is_running(seeded, snapshot):  # noqa: F811
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        if name == "channel.check_private":
            return {"checked": True, "problem": None}
        if name == "invites.refresh_cache":
            return {"ok": True, "reason": None}
        return {"checked": False, "problem": None}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "log_channel_id": str(LOG_CHANNEL),
                "fake_days": "1",
                "new_account_days": "7",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    names = [name for name, _ in calls]
    assert names == ["channel.check_private", "invites.refresh_cache"]
    assert calls[0][1] == {"guild_id": GUILD, "channel_id": LOG_CHANNEL}
    assert calls[1][1] == {"guild_id": GUILD}


def test_invites_settings_rejects_when_live_check_reports_problem(seeded, snapshot):  # noqa: F811
    async def runner(_name: str, _payload: dict) -> dict:
        return {"checked": True, "problem": "そのチャンネルは公開チャンネルです。"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "log_channel_id": str(LOG_CHANNEL),
                "fake_days": "1",
                "new_account_days": "7",
            },
            follow_redirects=False,
        )
        assert "公開チャンネル" in _redirect_error(response)
    config = _with_db(seeded, lambda db: invites_service.get_config(db, GUILD))
    assert config.enabled is False and config.log_channel_id is None


def test_invites_settings_falls_back_to_snapshot_when_live_check_unavailable(seeded, snapshot):  # noqa: F811
    async def runner(_name: str, _payload: dict) -> dict:
        return {"checked": False, "problem": None}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "log_channel_id": str(LOG_CHANNEL),
                "fake_days": "1",
                "new_account_days": "7",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]


# --------------------------------------------------------------------------- #
# 履歴のリセット
# --------------------------------------------------------------------------- #
def test_invites_reset_deletes_history_and_audits(seeded, snapshot):  # noqa: F811
    async def seed(db: Database) -> None:
        await invites_service.save_config(db, GUILD, enabled=True, updated_by=1)
        await invites_service.replace_cache(
            db, GUILD, [{"code": "abc123", "uses": 0, "inviter_id": 55, "inviter_name": "A"}]
        )
        await invites_service.record_join(
            db, GUILD, user_id=601, fresh_invites=[{"code": "abc123", "uses": 1, "inviter_id": 55}]
        )

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert client.post(f"/guilds/{GUILD}/invites/reset", follow_redirects=False).status_code == 403
        # 古い revision は拒否。
        stale = client.post(
            f"/guilds/{GUILD}/invites/reset",
            data={"csrf": me["csrf"], "revision": "5"},
            follow_redirects=False,
        )
        assert "別の画面" in _redirect_error(stale)
        assert len(_with_db(seeded, lambda db: invites_service.recent_uses(db, GUILD))) == 1

        done = client.post(
            f"/guilds/{GUILD}/invites/reset",
            data={"csrf": me["csrf"], "revision": "1"},
            follow_redirects=False,
        )
        assert done.status_code == 302
        assert "reset=1" in done.headers["location"]
    assert _with_db(seeded, lambda db: invites_service.recent_uses(db, GUILD)) == []
    # キャッシュと設定は残る。
    assert len(_with_db(seeded, lambda db: invites_service.list_cache(db, GUILD))) == 1
    assert _with_db(seeded, lambda db: invites_service.get_config(db, GUILD)).enabled is True
    assert _audit_actions(seeded) == ["invites.reset"]


def test_invites_enable_warns_when_cache_refresh_fails(seeded, snapshot):  # noqa: F811
    """有効化したが招待キャッシュを用意できなかったとき、画面に警告を出す（次の参加は unknown）。"""

    async def runner(name: str, _payload: dict) -> dict:
        if name == "channel.check_private":
            return {"checked": True, "problem": None}
        if name == "invites.refresh_cache":
            return {"ok": False, "reason": "Bot に「サーバー管理」権限がありません。"}
        return {"checked": False, "problem": None}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/invites",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "log_channel_id": str(LOG_CHANNEL),
                "fake_days": "1",
                "new_account_days": "7",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        assert "cache_warning=1" in response.headers["location"]
        page = client.get(f"/guilds/{GUILD}/invites?{response.headers['location'].split('?', 1)[1]}")
        assert page.status_code == 200
        assert "招待キャッシュを用意できませんでした" in page.text
        assert "unknown として記録されます" in page.text
    assert _with_db(seeded, lambda db: invites_service.get_config(db, GUILD)).enabled is True
