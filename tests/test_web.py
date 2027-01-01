from __future__ import annotations

import asyncio
import re
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from config.settings import Settings
from main import build_web_server
from services import bot_bridge, command_stats, guild_settings, moderation
from services import detections as detection_service
from services.database import Database
from web.app import create_app
from web.auth import (
    LEGACY_NEXT_COOKIE_NAME,
    NEXT_COOKIE_NAME,
    load_next_token,
    load_session_id,
    manageable_guilds,
    new_session_id,
    sign_next_token,
    sign_session_id,
)
from web.config import WebSettings

GOOD_GUILD = 100
NO_PERMISSION_GUILD = 200
MANAGE_GUILD_ONLY = 300


def _decoded_client_cookie(client: TestClient, name: str) -> str | None:
    value = client.cookies.get(name)
    if value is None:
        return None
    cookie = SimpleCookie()
    cookie.load(f"{name}={value}")
    return cookie[name].value if name in cookie else value.strip('"')


class FakeOAuth:
    """Discord OAuth2 の差し替え（ネットワークを使わない）。"""

    def __init__(self) -> None:
        self.exchanged: list[str] = []

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}&scope=identify%20guilds"

    async def exchange_code(self, code: str) -> str:
        self.exchanged.append(code)
        return "access-token"

    async def fetch_user(self, token: str) -> dict:
        assert token == "access-token"
        return {"id": "1", "username": "tester", "global_name": "テストユーザー", "avatar": None}

    async def fetch_guilds(self, token: str) -> list[dict]:
        return [
            {"id": str(GOOD_GUILD), "name": "管理サーバー", "permissions": "8", "icon": "abc123", "owner": False},
            {"id": str(NO_PERMISSION_GUILD), "name": "権限なし", "permissions": "0", "icon": None, "owner": False},
            {"id": str(MANAGE_GUILD_ONLY), "name": "管理権限", "permissions": "32", "icon": None, "owner": False},
            {"id": "400", "name": "オーナー", "permissions": "0", "icon": None, "owner": True},
        ]


def web_settings(tmp_path: Path, **overrides) -> WebSettings:
    values = {
        "db_path": tmp_path / "web.db",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "redirect_uri": "http://testserver/auth/callback",
        "session_secret": "test-session-secret",
        "dev_token": "",
    }
    values.update(overrides)
    return WebSettings(**values)


async def seed_database(path: Path) -> None:
    db = Database(path)
    await db.connect()
    await guild_settings.update_settings(db, GOOD_GUILD, preset="standard", dry_run=True, log_channel_id=555)
    await detection_service.record(
        db,
        guild_id=GOOD_GUILD,
        user_id=77,
        rule="rapid",
        heat=9.5,
        action="timeout",
        dry_run=True,
        channel_id=123,
    )
    await moderation.record(
        db,
        guild_id=GOOD_GUILD,
        user_id=77,
        moderator_id=1,
        action="warn",
        reason="テスト",
    )
    await command_stats.record(db, guild_id=GOOD_GUILD, command="help", success=True)
    await command_stats.record(db, guild_id=GOOD_GUILD, command="help", success=True)
    await command_stats.record(db, guild_id=GOOD_GUILD, command="poll", success=False)
    await db.close()


@pytest.fixture
def seeded(tmp_path) -> Path:
    path = tmp_path / "web.db"
    asyncio.run(seed_database(path))
    return path


def login(client: TestClient) -> dict:
    response = client.get("/auth/login", follow_redirects=False)
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    state = parse_qs(urlparse(location).query)["state"][0]
    callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
    assert callback.status_code == 302, callback.text
    return client.get("/api/me").json()


def _session_count(path: Path) -> int:
    """`web_sessions` の行数（セッションが作られた／残っているかを見る）。"""

    async def count() -> int:
        database = Database(path)
        await database.connect()
        try:
            cursor = await database.conn.execute("SELECT COUNT(*) FROM web_sessions")
            row = await cursor.fetchone()
            await cursor.close()
            return int(row[0])
        finally:
            await database.close()

    return asyncio.run(count())


def test_session_cookie_carries_only_a_signed_short_id():
    """Cookie にはセッション本体ではなく、署名付きの短い session_id だけを入れる。"""
    session_id = new_session_id()
    cookie = sign_session_id(session_id, "secret")
    assert len(cookie) < 200
    assert session_id not in cookie.split(".")[2]  # 署名部分は HMAC
    assert load_session_id(cookie, "secret") == session_id
    assert load_session_id(cookie, "other-secret") is None
    assert load_session_id(cookie[:-2] + "xx", "secret") is None
    # 旧形式（JSON を詰めた Cookie）は受け付けない。
    assert load_session_id("eyJzdWIiOiIxIn0.signature", "secret") is None
    assert load_session_id("s2..abc", "secret") is None
    assert load_session_id(None, "secret") is None
    assert load_session_id(cookie, "") is None


def test_manageable_guilds_filter():
    guilds = [
        {"id": "1", "permissions": "8"},
        {"id": "2", "permissions": "32"},
        {"id": "3", "permissions": "0"},
        {"id": "4", "permissions": "0", "owner": True},
    ]
    assert [guild["id"] for guild in manageable_guilds(guilds)] == ["1", "2", "4"]


def test_unauthenticated_is_rejected(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        page = client.get("/", follow_redirects=False)
        assert page.status_code == 302
        assert page.headers["location"] == "/login?resume=1"
        assert client.get("/api/guilds").status_code == 401
        assert client.get("/api/guilds/100/settings").status_code == 401


def test_oauth_login_and_guild_permission_filter(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        assert me["name"] == "テストユーザー"
        guild_ids = {guild["id"] for guild in me["guilds"]}
        assert guild_ids == {str(GOOD_GUILD), str(MANAGE_GUILD_ONLY), "400"}
        assert client.get("/api/guilds").status_code == 200


def test_oauth_callback_rejects_bad_state(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        client.get("/auth/login", follow_redirects=False)
        response = client.get("/auth/callback?code=abc&state=wrong", follow_redirects=False)
        assert response.status_code == 302
        assert "state_mismatch" in response.headers["location"]
        assert client.get("/api/me").status_code == 401


def test_guild_without_permission_is_403(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.get(f"/api/guilds/{NO_PERMISSION_GUILD}/settings")
        assert response.status_code == 403
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/settings", follow_redirects=False).status_code == 403
        # CSRF トークンはセッションに紐づく。
        assert me["csrf"]


def test_settings_update_requires_csrf_and_is_audited(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        payload = {"preset": "strict", "dry_run": False}
        assert client.put(f"/api/guilds/{GOOD_GUILD}/settings", json=payload).status_code == 403
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={**payload, "csrf": me["csrf"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["preset"] == "strict"
        assert response.json()["dry_run"] is False
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert fetched["preset"] == "strict"
        logs = client.get(f"/api/guilds/{GOOD_GUILD}/audit-logs").json()
        assert logs and logs[0]["action"] == "settings.update"


def test_settings_page_csrf_failure_preserves_submitted_values(seeded):
    """CSRF が切れても、入力し直さずに再送できるよう送信値を保持する（U2-02）。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": "expired", "revision": "old", "preset": "strict", "dry_run": "1"},
            follow_redirects=False,
        )
    assert response.status_code == 403
    assert "入力内容は消えていません" in response.text
    assert 'name="preset" value="strict"' in response.text
    assert 'name="dry_run" value="1"' in response.text
    assert 'name="revision" value="old"' in response.text


def test_settings_rejects_a_stale_revision_on_page_and_api(seeded):
    """2 人で同時に編集したとき、古い画面からの保存で相手の変更を消さない。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        page = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": me["csrf"], "revision": "old", "preset": "relaxed"},
            follow_redirects=False,
        )
        assert page.status_code == 409
        assert "他の人が先に設定を保存しました" in page.text
        # 入力内容を hidden で保持し、最新の revision で明示的に再送できる。
        assert 'name="preset" value="relaxed"' in page.text
        assert 'name="revision"' in page.text
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"csrf": me["csrf"], "revision": "old", "preset": "relaxed"},
        )
        assert response.status_code == 409
        assert "他の人が先に設定を保存しました" in response.text


def test_settings_api_accepts_the_updated_at_alias_and_returns_revision(seeded):
    """GET が返す `updated_at` をそのまま PUT に戻しても競合扱いにならない。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        current = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert current["revision"] == current["updated_at"]
        created = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"csrf": me["csrf"], "revision": current["revision"], "preset": "standard"},
        )
        assert created.status_code == 200, created.text
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert fetched["revision"] == fetched["updated_at"]
        updated = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"csrf": me["csrf"], "updated_at": fetched["updated_at"], "preset": "relaxed"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["revision"] == updated.json()["updated_at"]


def test_settings_update_validates_threshold_order(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"thresholds": {"delete": 20, "warn": 5}, "csrf": me["csrf"]},
        )
        assert response.status_code == 400


def test_welcome_preview_renders_placeholders(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.post(
            f"/api/guilds/{GOOD_GUILD}/welcome/preview",
            json={
                "join_message": "{user} さん、{server} へようこそ！{count} 人目です。",
                "embed_title": "{server} へようこそ",
                "embed_color": "#2F6B4F",
                "csrf": me["csrf"],
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert "サンプルユーザー" in data["description"]
        assert data["color"] == "#2F6B4F"
        assert "サンプルユーザー" not in data["title"]


def test_analytics_api_reports_detections_tickets_and_commands(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        data = client.get(f"/api/guilds/{GOOD_GUILD}/analytics?days=30").json()
        assert data["detections_total"] == 1
        assert len(data["detections"]) == 30
        assert data["tickets"] == {"open": 0, "closed": 0, "total": 0, "unclaimed": 0, "by_staff": []}
        assert data["usage"]["polls"] == 0
        assert data["commands"]["top"][0]["command"] == "help"
        assert data["commands"]["totals"] == {"success": 2, "failure": 1}
        assert "latency_ms" in data["status"]
        page = client.get(f"/guilds/{GOOD_GUILD}/analytics")
        assert page.status_code == 200
        assert "日別の検知件数" in page.text


def test_overview_counts_match_the_statistics_summary(seeded):
    """概要用の軽い集計が、統計画面の集計と同じ数字になる（表示を減らしても数は変わらない）。"""
    from services import analytics as analytics_service

    async def compare():
        database = Database(seeded)
        await database.connect()
        try:
            counts = await analytics_service.overview_counts(database, GOOD_GUILD, days=7)
            summary = await analytics_service.summary(database, GOOD_GUILD, days=7)
            return counts, summary
        finally:
            await database.close()

    async def add_future_rows() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            async with database.transaction() as conn:
                await conn.execute(
                    "INSERT INTO detections (guild_id, user_id, rule, heat, action, created_at)"
                    " VALUES (?, 9, 'future_spam', 3.0, 'delete', date('now', '+1 day'))",
                    (GOOD_GUILD,),
                )
                await conn.execute(
                    "INSERT INTO punishments (guild_id, user_id, action, reason, created_at)"
                    " VALUES (?, 9, 'warn', 'future', date('now', '+1 day'))",
                    (GOOD_GUILD,),
                )
        finally:
            await database.close()

    before = asyncio.run(compare())
    # 時計のずれなどで「今日より後」の日付が入っても、統計画面と同じく数えない。
    asyncio.run(add_future_rows())
    counts, summary = asyncio.run(compare())
    assert counts["detections"] == summary["detections_total"]
    assert counts["punishments"] == sum(item["total"] for item in summary["punishments"])
    assert counts["tickets_open"] == summary["tickets"]["open"]
    # 未来の行は、どちらの集計でも数も内訳も変わらない。
    assert counts == before[0]
    assert summary["rules"] == before[1]["rules"]
    assert "future_spam" not in {item["rule"] for item in summary["rules"]}


def test_ticket_summary_can_skip_the_staff_breakdown(seeded):
    """担当者別を使わない画面（ログ）は、担当者ごとの集計を走らせずに同じ件数を取れる。"""
    from services import analytics as analytics_service

    async def compare():
        database = Database(seeded)
        await database.connect()
        try:
            with_staff = await analytics_service.ticket_summary(database, GOOD_GUILD)
            without = await analytics_service.ticket_summary(database, GOOD_GUILD, include_staff=False)
            return with_staff, without
        finally:
            await database.close()

    async def add_ticket() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            async with database.transaction() as conn:
                await conn.execute(
                    "INSERT INTO tickets (guild_id, channel_id, user_id, status, created_at, claimed_by)"
                    " VALUES (?, 9001, 42, 'open', datetime('now'), 7)",
                    (GOOD_GUILD,),
                )
        finally:
            await database.close()

    asyncio.run(add_ticket())
    with_staff, without = asyncio.run(compare())
    # 担当者がいるので、既定（統計画面）は担当者別を返し、省いたときは空になる。
    assert with_staff["by_staff"] == [{"user_id": 7, "total": 1}]
    assert without["by_staff"] == []
    keys = ("open", "closed", "total", "unclaimed")
    assert {key: with_staff[key] for key in keys} == {key: without[key] for key in keys}


def test_release_detection_from_web(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        logs = client.get(f"/api/guilds/{GOOD_GUILD}/audit-logs").json()
        assert logs == []
        response = client.post(
            "/api/guilds/100/detections/1/release",
            json={"csrf": me["csrf"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["released"] is True
        again = client.post("/api/guilds/100/detections/1/release", json={"csrf": me["csrf"]})
        assert again.status_code == 409
        data = client.get(f"/api/guilds/{GOOD_GUILD}/analytics?days=30").json()
        assert data["detections_released"] == 1
        audit = client.get(f"/api/guilds/{GOOD_GUILD}/audit-logs").json()
        assert audit[0]["action"] == "detection.release"


def test_dev_login_is_disabled_by_default(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        response = client.post("/auth/dev", data={"token": "anything"}, follow_redirects=False)
        assert response.status_code == 403


def test_dev_login_works_when_explicitly_enabled(seeded):
    bot_bridge.set_snapshot({"ready": True, "guilds": [{"id": GOOD_GUILD, "name": "管理サーバー"}], "latency_ms": 12})
    app = create_app(
        settings=web_settings(seeded.parent, dev_token="local-dev-token-0123456789", dev_token_allow_remote=True),
        oauth_client=FakeOAuth(),
    )
    with TestClient(app) as client:
        denied = client.post("/auth/dev", data={"token": "wrong"}, follow_redirects=False)
        assert denied.status_code == 302
        assert "dev_token" in denied.headers["location"]
        ok = client.post("/auth/dev", data={"token": "local-dev-token-0123456789"}, follow_redirects=False)
        assert ok.status_code == 302
        me = client.get("/api/me").json()
        assert me["dev"] is True
        assert me["guilds"][0]["id"] == str(GOOD_GUILD)


def test_status_api_uses_bot_bridge(seeded):
    bot_bridge.set_snapshot({"ready": True, "guilds": [{"id": GOOD_GUILD, "name": "管理サーバー"}], "latency_ms": 31})
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        status = client.get("/api/status").json()
        assert status["ready"] is True
        assert status["latency_ms"] == 31
        assert status["guild_count"] == 1
        assert status["uptime_seconds"] >= 0


def test_web_defaults_and_main_concurrent_startup(seeded):
    defaults = WebSettings()
    assert defaults.enabled is True
    assert defaults.host == "127.0.0.1"
    assert defaults.port == 8080
    settings = Settings(token="dummy", db_path=seeded)
    assert settings.web_enabled is True
    assert settings.web_host == "127.0.0.1"
    assert settings.web_port == 8080
    assert build_web_server(WebSettings(enabled=False)) is None
    server = build_web_server(web_settings(seeded.parent))
    assert server is not None
    assert server.config.host == "127.0.0.1"
    assert server.config.port == 8080
    assert server.config.loaded is False
    source = Path(__file__).resolve().parents[1].joinpath("main.py").read_text(encoding="utf-8")
    assert "web-dashboard" in source
    assert "uvicorn.Server" in source or "uvicorn.Config" in source


def test_guild_switcher_keeps_current_tab(seeded):
    """ギルド切り替えチップは、今開いているタブ（analytics / logs など）を保つ。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        analytics = client.get(f"/guilds/{GOOD_GUILD}/analytics")
        assert analytics.status_code == 200
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/analytics"' in analytics.text
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/settings"' not in analytics.text

        logs = client.get(f"/guilds/{GOOD_GUILD}/logs")
        assert logs.status_code == 200
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/logs"' in logs.text

        welcome = client.get(f"/guilds/{GOOD_GUILD}/welcome")
        assert welcome.status_code == 200
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/welcome"' in welcome.text


def test_overview_offers_invite_link_for_guilds_without_bot(seeded):
    bot_bridge.set_snapshot({"ready": True, "guilds": [{"id": GOOD_GUILD, "name": "管理サーバー"}], "latency_ms": 5})
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.get("/")
        assert page.status_code == 200
        assert "Bot をサーバーに招待する" in page.text
        assert "discord.com/oauth2/authorize" in page.text
        # Bot 未導入のギルドにだけ、そのギルドを選択済みの招待リンクを出す。
        assert f"guild_id={MANAGE_GUILD_ONLY}" in page.text
        assert f"guild_id={GOOD_GUILD}" not in page.text


def test_build_invite_url_uses_client_id_and_reasonable_permissions():
    from web.app import INVITE_PERMISSIONS, build_invite_url

    assert build_invite_url("") is None
    assert build_invite_url("   ") is None
    url = build_invite_url("123456789", 987)
    assert url is not None
    assert url.startswith("https://discord.com/oauth2/authorize?")
    assert "client_id=123456789" in url
    assert "scope=bot+applications.commands" in url
    assert f"permissions={INVITE_PERMISSIONS}" in url
    assert "guild_id=987" in url
    assert "disable_guild_select=true" in url
    # 管理者（Administrator）は要求しない。
    assert INVITE_PERMISSIONS & (1 << 3) == 0
    # 公式サイト（moriq.tkit.fyi）の招待リンクと同じ値に揃える（20 権限）。
    assert INVITE_PERMISSIONS == 1409571876086


def test_all_pages_render_after_login(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        pages = {
            "/": "おかえりなさい",
            "/guilds/100/settings": "管理・荒らし対策の設定",
            "/guilds/100/features": "機能設定",
            "/guilds/100/antiraid": "荒らし対策の状況",
            "/guilds/100/welcome": "プレビュー",
            "/guilds/100/analytics": "日別の検知件数",
            "/guilds/100/logs": "検知ログ",
        }
        for path, heading in pages.items():
            response = client.get(path)
            assert response.status_code == 200, path
            assert heading in response.text, path


def test_settings_html_form_saves_and_unchecks_dry_run(seeded):
    # ロール・チャンネルの設定は Bot のスナップショットと照合される（実在・危険権限の検証）。
    bot_bridge.set_snapshot(
        {
            "ready": True,
            "guilds": [
                {
                    "id": GOOD_GUILD,
                    "name": "管理サーバー",
                    "bot_top_role_position": 50,
                    "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
                    "roles": [
                        {
                            "id": 1,
                            "name": "モデレーター",
                            "position": 10,
                            "permissions": 0,
                            "managed": False,
                            "is_default": False,
                            "channel_overwrites": {},
                        },
                        {
                            "id": 2,
                            "name": "準モデレーター",
                            "position": 5,
                            "permissions": 0,
                            "managed": False,
                            "is_default": False,
                            "channel_overwrites": {},
                        },
                    ],
                }
            ],
        }
    )
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.post(
            "/guilds/100/settings",
            data={
                "csrf": me["csrf"],
                "preset": "relaxed",
                "log_channel_id": "555",
                "admin_role_ids": "1, 2",
                "exempt_role_ids": "",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        fetched = client.get("/api/guilds/100/settings").json()
        assert fetched["preset"] == "relaxed"
        assert fetched["dry_run"] is False
        assert fetched["admin_role_ids"] == [1, 2]


_ROLE_SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GOOD_GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
            "roles": [
                {
                    "id": 1,
                    "name": "モデレーター",
                    "position": 10,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": 2,
                    "name": "準モデレーター",
                    "position": 5,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": 77,
                    "name": "@everyone",
                    "position": 0,
                    "permissions": 0,
                    "managed": False,
                    "is_default": True,
                    "channel_overwrites": {},
                },
            ],
        }
    ],
    "latency_ms": 5,
}


def test_settings_role_fields_use_multi_select_and_accept_lists(seeded):
    """ロール一覧が取れるときは複数選択（@everyone は除く）。選択なしの送信で消え、既存の文字列送信も動く。"""
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            page = client.get(f"/guilds/{GOOD_GUILD}/settings")
            assert page.status_code == 200
            assert "data-multi-select" in page.text
            assert 'name="admin_role_ids"' in page.text
            assert "管理者・モデレーターロール" in page.text
            # @everyone は複数選択の候補に出さない（選択させない）。
            start = page.text.index('name="admin_role_ids"')
            assert 'value="77"' not in page.text[start : page.text.index("</details>", start)]
            assert 'value="77" checked' not in page.text

            response = client.post(
                f"/guilds/{GOOD_GUILD}/settings",
                data={
                    "csrf": me["csrf"],
                    "preset": "standard",
                    "admin_role_ids": ["", "1", "2"],
                    "exempt_role_ids": [""],
                },
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "saved=1" in response.headers["location"]
            fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
            assert fetched["admin_role_ids"] == [1, 2]
            assert fetched["exempt_role_ids"] == []
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_settings_role_order_only_change_is_not_blocked(seeded):
    """複数選択は一覧順で送られる。保存値と並び順が違うだけなら「変更」とみなさず、権限で止めない。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, MANAGE_GUILD_ONLY, admin_role_ids=[2, 1])
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/settings")
            assert page.status_code == 200
            # ブラウザと同じく、表示時点の AI 設定（ai_base_*）と ON のチェックボックスも一緒に送る。
            ai_base = dict(re.findall(r'name="(ai_base_[^"]+)" value="([^"]*)"', page.text))
            assert ai_base
            checked = dict.fromkeys(
                re.findall(
                    r'name="(dry_run|ephemeral_public_commands|ai_moderation_enabled|ai_dry_run)" value="1"\s+checked',
                    page.text,
                ),
                "1",
            )
            # サーバー管理のみ（MANAGE_GUILD）でも、並び順だけの送信は保存できる。
            response = client.post(
                f"/guilds/{MANAGE_GUILD_ONLY}/settings",
                data={
                    "csrf": me["csrf"],
                    "preset": "standard",
                    "admin_role_ids": ["", "1", "2"],
                    **ai_base,
                    **checked,
                },
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "saved=1" in response.headers["location"]
            # 並び順だけの送信は書き込まない（同時に入った変更を上書きしない）。
            assert client.get(f"/api/guilds/{MANAGE_GUILD_ONLY}/settings").json()["admin_role_ids"] == [2, 1]
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_settings_keeps_saved_roles_missing_from_the_role_list(seeded):
    """Bot のロール一覧に無い保存済み ID（削除済み・未取得）も選択状態で表示し、保存で消さない。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, admin_role_ids=[42])
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            login(client)
            page = client.get(f"/guilds/{GOOD_GUILD}/settings")
            assert page.status_code == 200
            assert 'value="42" checked' in page.text
            assert "一覧にないロール" in page.text
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_settings_invalid_role_id_redirects_instead_of_crashing(seeded):
    """ID 入力の綴りが違っても 500 にせず、設定画面にエラーを返す。"""
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            response = client.post(
                f"/guilds/{GOOD_GUILD}/settings",
                data={"csrf": me["csrf"], "preset": "standard", "admin_role_ids": ["", "1"], "exempt_role_ids": "abc"},
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "error=" in response.headers["location"]
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_welcome_update_rejects_a_concurrent_auto_role_change(tmp_path):
    """認可に使った自動付与ロールが書き込みまでに変わっていたら、保存しない（権限昇格を防ぐ）。"""
    from services import welcome as welcome_service

    async def run() -> None:
        database = Database(tmp_path / "cas.db")
        await database.connect()
        try:
            await welcome_service.update_settings(database, GOOD_GUILD, auto_role_ids=[1])
            with pytest.raises(ValueError):
                await welcome_service.update_settings(database, GOOD_GUILD, enabled=True, expect_auto_role_ids=[])
            assert (await welcome_service.get_settings(database, GOOD_GUILD)).enabled is False
            # ロールが同じでも、有効状態が変わっていたら保存しない（止めた自動付与を再開させない）。
            await welcome_service.update_settings(database, GOOD_GUILD, enabled=True)
            with pytest.raises(ValueError):
                await welcome_service.update_settings(
                    database,
                    GOOD_GUILD,
                    enabled=False,
                    expect_auto_role_ids=[1],
                    expect_enabled=False,
                )
            assert (await welcome_service.get_settings(database, GOOD_GUILD)).enabled is True
            # 逆方向: 管理者が止めたあとに、止める前の状態で保存しようとしても再開させない。
            await welcome_service.update_settings(database, GOOD_GUILD, enabled=False)
            with pytest.raises(ValueError):
                await welcome_service.update_settings(
                    database,
                    GOOD_GUILD,
                    enabled=True,
                    expect_auto_role_ids=[1],
                    expect_enabled=True,
                )
            assert (await welcome_service.get_settings(database, GOOD_GUILD)).enabled is False
            # 変わっていなければ保存できる（ID の順序だけが違う場合も同じ扱い）。
            await welcome_service.update_settings(
                database,
                GOOD_GUILD,
                enabled=False,
                expect_auto_role_ids=[1],
                expect_enabled=False,
            )
        finally:
            await database.close()

    asyncio.run(run())


def test_welcome_html_passes_the_authorized_state_to_the_writer(seeded):
    """画面の保存も、認可に使った有効状態を書き込みへ渡す（古い状態で自動付与を止め直させない）。"""
    import dataclasses

    from services import welcome as welcome_service

    async def enable() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            await welcome_service.update_settings(database, GOOD_GUILD, enabled=True)
        finally:
            await database.close()

    asyncio.run(enable())
    real_get = welcome_service.get_settings
    calls = {"count": 0}

    async def stale_first(database, guild_id):
        current = await real_get(database, guild_id)
        calls["count"] += 1
        if calls["count"] == 1:
            # ハンドラが見る「認可の基準」だけを古い（無効だった）状態にする。
            return dataclasses.replace(current, enabled=False)
        return current

    welcome_service.get_settings = stale_first
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            response = client.post(
                f"/guilds/{GOOD_GUILD}/welcome",
                data={
                    "csrf": me["csrf"],
                    "enabled": "1",
                    "embed_color": "#123456",
                    "embed_title": "ようこそ",
                    "join_message": "{user} さん、ようこそ！",
                    "leave_message": "またね",
                },
                follow_redirects=False,
            )
        assert response.status_code == 302
        assert "error=" in response.headers["location"]
        stored = asyncio.run(real_state(seeded))
        assert stored.enabled is True  # 古い状態の保存で上書きされない
    finally:
        welcome_service.get_settings = real_get


async def real_state(seeded):
    from services import welcome as welcome_service

    database = Database(seeded)
    await database.connect()
    try:
        return await welcome_service.get_settings(database, GOOD_GUILD)
    finally:
        await database.close()


def test_welcome_rejects_a_stale_revision(seeded):
    """画面を開いた後に他の人が保存していたら、古い内容で上書きしない（U2-05）。"""
    before = asyncio.run(real_state(seeded))
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/welcome",
            data={
                "csrf": me["csrf"],
                "revision": "2000-01-01T00:00:00+00:00",
                "enabled": "0",
                "embed_color": "#123456",
                "embed_title": "古い画面",
                "join_message": "{user} さん、ようこそ！",
                "leave_message": "またね",
            },
            follow_redirects=False,
        )
    assert response.status_code == 409
    assert "他の人が先に" in response.text
    assert "保存しました" in response.text
    assert 'name="join_message" value="{user} さん、ようこそ！"' in response.text
    assert 'name="revision"' in response.text
    assert asyncio.run(real_state(seeded)).join_message == before.join_message


def test_welcome_update_accepts_a_reordered_expectation(tmp_path):
    """期待値のロール ID は順序を無視して比べる（並び順の違いで保存を止めない）。"""
    from services import welcome as welcome_service

    async def run() -> None:
        database = Database(tmp_path / "order.db")
        await database.connect()
        try:
            await welcome_service.update_settings(database, GOOD_GUILD, auto_role_ids=[1, 2])
            await welcome_service.update_settings(
                database,
                GOOD_GUILD,
                enabled=True,
                expect_auto_role_ids=[2, 1],
            )
            assert (await welcome_service.get_settings(database, GOOD_GUILD)).enabled is True
        finally:
            await database.close()

    asyncio.run(run())


def test_api_settings_accepts_a_reorder_only_role_change(seeded):
    """JSON API も、ID の集合が同じ（順序だけ違う）ならロール変更として扱わない。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, MANAGE_GUILD_ONLY, admin_role_ids=[2, 1])
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            response = client.put(
                f"/api/guilds/{MANAGE_GUILD_ONLY}/settings",
                json={"csrf": me["csrf"], "admin_role_ids": [1, 2]},
            )
            assert response.status_code == 200
            # 並び順だけの指定は書き込まない。
            assert client.get(f"/api/guilds/{MANAGE_GUILD_ONLY}/settings").json()["admin_role_ids"] == [2, 1]
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_api_settings_normalizes_role_ids_before_comparing(seeded):
    """API のロール ID は数値に直してから比べる（表記の違いで権限確認をすり抜けさせない）。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, MANAGE_GUILD_ONLY, admin_role_ids=[2, 1])
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            # 表記が揺れていても（"01"・数値）同じ ID 集合なら「変更なし」（書き込まない）。
            response = client.put(
                f"/api/guilds/{MANAGE_GUILD_ONLY}/settings",
                json={"csrf": me["csrf"], "admin_role_ids": ["01", 2]},
            )
            assert response.status_code == 200
            assert client.get(f"/api/guilds/{MANAGE_GUILD_ONLY}/settings").json()["admin_role_ids"] == [2, 1]
            # ID を足すのは変更なので、ロール変更の権限が無ければ 403。
            denied = client.put(
                f"/api/guilds/{MANAGE_GUILD_ONLY}/settings",
                json={"csrf": me["csrf"], "admin_role_ids": ["2", "1", "5"]},
            )
            assert denied.status_code == 403
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_api_settings_null_role_list_is_treated_as_empty(seeded):
    """null は「空のリスト」として扱い、保存済みのロールを権限なしで消させない。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, MANAGE_GUILD_ONLY, admin_role_ids=[1])
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            # 保存済みと違う（＝消す）指定なので、ロール変更の権限が無ければ 403。
            denied = client.put(
                f"/api/guilds/{MANAGE_GUILD_ONLY}/settings",
                json={"csrf": me["csrf"], "admin_role_ids": None},
            )
            assert denied.status_code == 403
            assert client.get(f"/api/guilds/{MANAGE_GUILD_ONLY}/settings").json()["admin_role_ids"] == [1]
            # 保存済みが空なら、null は「変更なし」で成功する（落とす側の分岐も確認する）。
            noop = client.put(f"/api/guilds/{GOOD_GUILD}/settings", json={"csrf": me["csrf"], "admin_role_ids": None})
            assert noop.status_code == 200
            assert noop.json()["admin_role_ids"] == []
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_api_settings_rejects_a_payload_without_changes(seeded):
    """何も指定していない API 呼び出しは、成功にせず従来どおり 400 にする。"""
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            response = client.put(f"/api/guilds/{GOOD_GUILD}/settings", json={"csrf": me["csrf"]})
            assert response.status_code == 400
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_settings_keeps_a_saved_default_role_as_a_legacy_option(seeded):
    """既定ロール（@everyone）は新しくは選べないが、保存済みなら消さずに選択状態で出す。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, exempt_role_ids=[77])
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            login(client)
            page = client.get(f"/guilds/{GOOD_GUILD}/settings")
            assert page.status_code == 200
            # 選択肢としては出さないが、保存済みの値は「保存済み」として残す。
            assert 'value="77" checked' in page.text
            assert "（ID 77・保存済み）" in page.text
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_settings_role_options_show_ids_to_tell_same_named_roles_apart(seeded):
    """同名のロールがあっても、ID 付きで表示して選び間違えないようにする。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, admin_role_ids=[5])
        await database.close()

    asyncio.run(seed())
    snapshot = {
        "ready": True,
        "guilds": [
            {
                "id": GOOD_GUILD,
                "name": "管理サーバー",
                "bot_top_role_position": 50,
                "channels": [],
                "roles": [
                    {
                        "id": 5,
                        "name": "モデレーター",
                        "position": 10,
                        "permissions": 0,
                        "managed": False,
                        "is_default": False,
                        "channel_overwrites": {},
                    },
                    {
                        "id": 6,
                        "name": "モデレーター",
                        "position": 9,
                        "permissions": 0,
                        "managed": False,
                        "is_default": False,
                        "channel_overwrites": {},
                    },
                ],
            }
        ],
        "latency_ms": 5,
    }
    bot_bridge.set_snapshot(snapshot)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            login(client)
            page = client.get(f"/guilds/{GOOD_GUILD}/settings")
            assert page.status_code == 200
            assert "モデレーター（ID 5）" in page.text
            assert "モデレーター（ID 6）" in page.text
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_welcome_auto_role_order_only_change_is_not_blocked(tmp_path):
    """自動付与ロールも並び順だけの違いは「変更」とみなさない（サーバー管理のみでも保存できる）。"""
    from services import welcome as welcome_service

    async def seed() -> None:
        database = Database(tmp_path / "web.db")
        await database.connect()
        await guild_settings.update_settings(database, MANAGE_GUILD_ONLY, log_channel_id=555)
        await welcome_service.update_settings(database, MANAGE_GUILD_ONLY, auto_role_ids=[2, 1], enabled=True)
        await database.close()

    asyncio.run(seed())
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            response = client.post(
                f"/guilds/{MANAGE_GUILD_ONLY}/welcome",
                data={
                    "csrf": me["csrf"],
                    "auto_role_ids": ["", "1", "2"],
                    "enabled": "1",
                    "embed_color": "#123456",
                    "embed_title": "ようこそ",
                    "join_message": "{user} さん、ようこそ！",
                    "leave_message": "またね",
                },
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "saved=1" in response.headers["location"]
            # 並び順だけの送信は書き込まない。
            assert client.get(f"/api/guilds/{MANAGE_GUILD_ONLY}/welcome").json()["auto_role_ids"] == [2, 1]
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_welcome_auto_roles_use_multi_select_and_accept_lists(seeded):
    """ウェルカムの自動付与ロールも、ロール一覧があるときは複数選択で送れる。"""
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            me = login(client)
            page = client.get(f"/guilds/{GOOD_GUILD}/welcome")
            assert page.status_code == 200
            assert "data-multi-select" in page.text
            assert 'name="auto_role_ids"' in page.text
            assert "カードの色" in page.text
            assert "カードのタイトル" in page.text
            assert "プレビュー" in page.text
            response = client.post(
                f"/guilds/{GOOD_GUILD}/welcome",
                data={
                    "csrf": me["csrf"],
                    "auto_role_ids": ["", "1"],
                    "enabled": "1",
                    "embed_color": "#123456",
                    "embed_title": "ようこそ",
                    "join_message": "{user} さん、ようこそ！",
                    "leave_message": "またね",
                },
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "saved=1" in response.headers["location"]
            assert client.get(f"/api/guilds/{GOOD_GUILD}/welcome").json()["auto_role_ids"] == [1]
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


async def test_run_bot_and_web_starts_both(monkeypatch):
    import main as main_module

    started: list[str] = []

    class FakeBot:
        def __init__(self) -> None:
            self.db_ready = asyncio.Event()

        async def start(self, token: str) -> None:
            assert token == "dummy"
            self.db_ready.set()
            started.append("bot")

    class FakeServer:
        async def serve(self) -> None:
            started.append("web")

    monkeypatch.setattr(main_module, "build_web_server", lambda settings, **kwargs: FakeServer())
    settings = Settings(token="dummy", db_path=Path("unused.db"))
    await main_module.run_bot_and_web(FakeBot(), settings)
    assert started == ["bot", "web"] or sorted(started) == ["bot", "web"]

    started.clear()
    monkeypatch.setattr(main_module, "build_web_server", lambda settings, **kwargs: None)
    await main_module.run_bot_and_web(FakeBot(), settings)
    assert started == ["bot"]


async def test_create_app_waits_for_ready_event(monkeypatch):
    """Web は Bot の DB 準備（ready_event）がセットされるまで DB 接続を開始しない。"""
    from web import app as web_app

    connected: list[str] = []

    class FakeDatabase:
        def __init__(self, path) -> None:
            self.path = path

        async def connect(self) -> None:
            connected.append("connected")

        async def close(self) -> None:
            connected.append("closed")

        def transaction(self):
            import contextlib

            class FakeCursor:
                rowcount = 0

            class FakeConn:
                async def execute(self, *args, **kwargs):
                    return FakeCursor()

            @contextlib.asynccontextmanager
            async def empty():
                yield FakeConn()

            return empty()

    monkeypatch.setattr(web_app, "Database", FakeDatabase)
    ready = asyncio.Event()
    settings = type(
        "S",
        (),
        {
            "client_id": "1",
            "client_secret": "secret",
            "session_secret": "x" * 32,
            "redirect_uri": "https://example.com/auth/callback",
            "dev_token": None,
            "dev_guild_id": None,
            "db_path": "unused.db",
            "web_enabled": True,
            "web_host": "127.0.0.1",
            "web_port": 0,
        },
    )()
    app_obj = web_app.create_app(settings=settings, ready_event=ready)
    context = app_obj.router.lifespan_context(app_obj)
    enter = asyncio.create_task(context.__aenter__())
    await asyncio.sleep(0.05)
    assert connected == []  # 準備完了までは接続しない
    ready.set()
    await enter
    await context.__aexit__(None, None, None)
    assert "connected" in connected
    assert connected[-1] == "closed"


# --------------------------------------------------------------------------- #
# リバースプロキシ（Cloudflare Tunnel）配下のログイン
# --------------------------------------------------------------------------- #
class FailingOAuth(FakeOAuth):
    """Discord API のどこかで失敗する OAuth クライアント（原因別のエラーコードを確認する）。"""

    def __init__(self, *, fail: str) -> None:
        super().__init__()
        self.fail = fail

    async def exchange_code(self, code: str) -> str:
        if self.fail == "exchange":
            raise RuntimeError("invalid_grant")
        return await super().exchange_code(code)

    async def fetch_guilds(self, token: str) -> list[dict]:
        if self.fail == "guilds":
            raise RuntimeError("guilds fetch failed")
        return await super().fetch_guilds(token)


def _state_of(response) -> str:
    location = response.headers["location"]
    return parse_qs(urlparse(location).query)["state"][0]


def test_login_cookies_are_secure_behind_https_proxy(seeded):
    """公開 URL が https なら、プロキシ配下でも Secure / 適切な SameSite で Cookie を出す。"""
    settings = web_settings(seeded.parent, redirect_uri="https://bot.tkit.fyi/auth/callback")
    app = create_app(settings=settings, oauth_client=FakeOAuth())
    with TestClient(app, base_url="https://bot.tkit.fyi") as client:
        start = client.get("/auth/login", follow_redirects=False)
        state_cookie = start.headers["set-cookie"].lower()
        assert "moriq_oauth_state=" in state_cookie
        # 外部サイト（Discord）から戻る遷移でも確実に送られるよう、https では SameSite=None; Secure。
        assert "samesite=none" in state_cookie
        assert "secure" in state_cookie

        callback = client.get(f"/auth/callback?code=abc&state={_state_of(start)}", follow_redirects=False)
        session_cookie = callback.headers["set-cookie"].lower()
        assert "moriq_dashboard=" in session_cookie
        assert "secure" in session_cookie
        assert "samesite=lax" in session_cookie

        # セッション Cookie がそのまま送られ、"/" がログイン画面へ戻されない。
        page = client.get("/")
        assert page.status_code == 200
        assert "おかえりなさい" in page.text


def test_login_works_over_plain_http_locally(seeded):
    """ローカル確認（http）では Secure を付けず、従来どおりログインできる。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app, base_url="http://testserver") as client:
        start = client.get("/auth/login", follow_redirects=False)
        assert "secure" not in start.headers["set-cookie"].lower()
        assert "samesite=lax" in start.headers["set-cookie"].lower()
        callback = client.get(f"/auth/callback?code=abc&state={_state_of(start)}", follow_redirects=False)
        assert "moriq_dashboard=" in callback.headers["set-cookie"]
        assert client.get("/").status_code == 200


def test_callback_without_state_cookie_reports_state_missing(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        response = client.get("/auth/callback?code=abc&state=whatever", follow_redirects=False)
        assert response.status_code == 302
        assert "error=state_missing" in response.headers["location"]


def test_callback_falls_back_to_the_legacy_state_cookie(seeded):
    """新しい state Cookie が壊れていても、旧 Cookie が一致すればログインを続行する。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        start = client.get("/auth/login", follow_redirects=False)
        state = _state_of(start)
        client.cookies.set("moriq_oauth_state", "stale")
        client.cookies.set("pickle_oauth_state", state)
        response = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
        assert response.status_code == 302
        assert "error=" not in response.headers["location"]
        assert client.get("/api/me").status_code == 200


def test_callback_reports_token_exchange_failure(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FailingOAuth(fail="exchange"))
    with TestClient(app) as client:
        start = client.get("/auth/login", follow_redirects=False)
        response = client.get(f"/auth/callback?code=abc&state={_state_of(start)}", follow_redirects=False)
        assert "error=token_exchange" in response.headers["location"]
        assert client.get("/api/me").status_code == 401


def test_callback_reports_guild_fetch_failure(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FailingOAuth(fail="guilds"))
    with TestClient(app) as client:
        start = client.get("/auth/login", follow_redirects=False)
        response = client.get(f"/auth/callback?code=abc&state={_state_of(start)}", follow_redirects=False)
        assert "error=discord_profile" in response.headers["location"]


def test_session_cookie_stays_small_and_login_completes_with_many_guilds(seeded):
    """ギルドが多くても Cookie は 300 バイト未満で、ログインが `/login` に戻らない。"""
    many = [
        {"id": str(1000 + index), "name": f"サーバー{index:03d}", "permissions": "8", "icon": None, "owner": False}
        for index in range(200)
    ]

    class ManyGuildsOAuth(FakeOAuth):
        async def fetch_guilds(self, token: str) -> list[dict]:
            return many

    app = create_app(settings=web_settings(seeded.parent), oauth_client=ManyGuildsOAuth())
    with TestClient(app) as client:
        start = client.get("/auth/login", follow_redirects=False)
        callback = client.get(f"/auth/callback?code=abc&state={_state_of(start)}", follow_redirects=False)
        value = callback.headers["set-cookie"].split(";")[0].split("=", 1)[1]
        assert len(value) < 300
        # アクセストークンはブラウザの Cookie に出さない（DB のセッションだけが持つ）。
        assert "access-token" not in value
        # Cookie がブラウザに保存され、トップがログイン画面へ戻されない。
        page = client.get("/")
        assert page.status_code == 200
        assert "おかえりなさい" in page.text
        me = client.get("/api/me").json()
        assert len(me["guilds"]) == 200
        # 管理サーバーが多くても、概要ページは検索と導入状態フィルタで探せる。
        assert "data-guild-filter-search" in page.text
        assert page.text.count('<article class="card guild-card"') == 200


# --------------------------------------------------------------------------- #
# 一般コマンドの ephemeral 設定（Web から切り替え）
# --------------------------------------------------------------------------- #
def test_settings_form_toggles_ephemeral_public_commands(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        assert client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()["ephemeral_public_commands"] is False
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": me["csrf"], "preset": "standard", "ephemeral_public_commands": "1"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()["ephemeral_public_commands"] is True
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert "一般コマンドの返信を実行した人だけに表示" in page.text

        # チェックを外して保存すると OFF に戻る。
        client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": me["csrf"], "preset": "standard"},
            follow_redirects=False,
        )
        assert client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()["ephemeral_public_commands"] is False


def test_settings_api_updates_ephemeral_public_commands(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"ephemeral_public_commands": True, "csrf": me["csrf"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["ephemeral_public_commands"] is True


# --------------------------------------------------------------------------- #
# ダークモード
# --------------------------------------------------------------------------- #
def test_pages_include_theme_bootstrap_and_three_way_theme_picker(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login_page = client.get("/login")
        overview = client.get("/")
        settings_page = client.get(f"/guilds/{GOOD_GUILD}/settings")
    for page in (login_page, overview, settings_page):
        assert page.status_code == 200
        assert "/static/theme-init.js?v=" in page.text  # 描画前にテーマを適用するスクリプト（外部ファイル）
        assert "data-theme-select" in page.text  # 3 択の切り替え
        assert "端末に合わせる" in page.text
        assert "data-theme-color" in page.text  # theme-color を動的に更新
        assert "<script>" not in page.text  # インラインスクリプトは CSP で禁止
    assert "prefers-color-scheme: dark" in client.get("/static/style.css").text
    theme_init = client.get("/static/theme-init.js")
    assert theme_init.status_code == 200
    assert "pickle-theme" in theme_init.text
    assert "prefers-color-scheme: dark" in theme_init.text
    # 古い CSS がキャッシュに残らないよう、内容ハッシュ付きで読み込む。
    assert "/static/style.css?v=" in overview.text
    assert "/static/ui.js?v=" in overview.text


def test_static_asset_version_changes_with_content(tmp_path):
    from web.app import asset_version

    static = tmp_path / "static"
    static.mkdir()
    (static / "style.css").write_text("body{}", encoding="utf-8")
    (static / "ui.js").write_text("//v1", encoding="utf-8")
    (static / "theme-init.js").write_text("//t1", encoding="utf-8")
    first = asset_version(static)
    assert len(first) == 12
    (static / "style.css").write_text("body{color:red}", encoding="utf-8")
    assert asset_version(static) != first
    second = asset_version(static)
    # テーマ初期化スクリプトもハッシュ対象（変更すると版が変わる）。
    (static / "theme-init.js").write_text("//t2", encoding="utf-8")
    assert asset_version(static) != second


def test_web_server_trusts_proxy_headers(tmp_path):
    """Cloudflare Tunnel 配下で https 判定が狂わないよう、プロキシヘッダを信頼する設定で起動する。"""
    settings = WebSettings(
        db_path=tmp_path / "x.db",
        client_id="c",
        client_secret="s",
        redirect_uri="https://bot.tkit.fyi/auth/callback",
        session_secret="secret",
        forwarded_allow_ips="127.0.0.1,::1",
    )
    server = build_web_server(settings)
    assert server is not None
    assert server.config.proxy_headers is True
    assert server.config.forwarded_allow_ips == "127.0.0.1,::1"


def test_web_settings_derives_public_url(tmp_path):
    settings = WebSettings(redirect_uri="https://bot.tkit.fyi/auth/callback", db_path=tmp_path / "x.db")
    assert settings.public_base_url() == "https://bot.tkit.fyi"
    assert settings.public_is_https() is True

    explicit = WebSettings(public_url="https://dash.example.com", db_path=tmp_path / "x.db")
    assert explicit.public_base_url() == "https://dash.example.com"

    local = WebSettings(db_path=tmp_path / "x.db")
    assert local.public_base_url() == "http://127.0.0.1:8080"
    assert local.public_is_https() is False


# --------------------------------------------------------------------------- #
# サーバーサイドセッション（Cookie 4KB 超過の根本修正）
# --------------------------------------------------------------------------- #
def test_logout_deletes_server_side_session(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        assert me["user_id"] == "1"
        cookie = client.cookies.get("moriq_dashboard")
        assert cookie and len(cookie) < 300
        # GET ではログアウトしない（CSRF 対策）。POST + CSRF で削除する。
        assert client.get("/auth/logout", follow_redirects=False).status_code == 200
        assert client.get("/api/me").status_code == 200
        client.post("/auth/logout", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert client.get("/api/me").status_code == 401

    async def rows() -> int:
        db = Database(seeded)
        await db.connect()
        try:
            cursor = await db.conn.execute("SELECT COUNT(*) FROM web_sessions")
            row = await cursor.fetchone()
            await cursor.close()
            return int(row[0])
        finally:
            await db.close()

    assert asyncio.run(rows()) == 0


def test_csrf_failure_page_guides_reload_instead_of_logout(seeded):
    """CSRF 切れの 403 は権限不足ではないので、ログアウトではなく再読み込みを案内する。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.post("/auth/logout", data={}, follow_redirects=False)
        assert page.status_code == 403
        assert "もう一度お試しください" in page.text
        assert "再読み込み" in page.text
        assert "ログアウトして入り直す" not in page.text


def test_invalid_new_cookie_falls_back_to_a_valid_legacy_cookie(seeded):
    """新旧 Cookie が共存するとき、壊れた新 Cookie で旧 Cookie の有効なセッションを捨てない。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        valid = client.cookies.get("moriq_dashboard")
        assert valid
        client.cookies.set("moriq_dashboard", "not-a-signed-session")
        client.cookies.set("pickle_dashboard", valid)
        me = client.get("/api/me")
        assert me.status_code == 200, me.text
        assert me.json()["user_id"] == "1"


def test_logout_deletes_the_session_from_a_legacy_cookie(seeded):
    """旧 Cookie だけでログインしている利用者も、ログアウトで DB のセッションを消す。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        valid = client.cookies.get("moriq_dashboard")
        me = client.get("/api/me").json()
        client.cookies.set("moriq_dashboard", "expired")
        client.cookies.set("pickle_dashboard", valid)
        response = client.post("/auth/logout", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert response.status_code == 302
        client.cookies.set("pickle_dashboard", valid)
        assert client.get("/api/me").status_code == 401


def test_session_survives_restart_when_secret_is_not_configured(seeded):
    """SESSION_SECRET 未設定でも、DB に保存した鍵で再起動後もセッションが使える。"""
    first = create_app(settings=web_settings(seeded.parent, session_secret=""), oauth_client=FakeOAuth())
    with TestClient(first) as client:
        login(client)
        cookie = client.cookies.get("moriq_dashboard")
    assert cookie

    second = create_app(settings=web_settings(seeded.parent, session_secret=""), oauth_client=FakeOAuth())
    with TestClient(second) as client:
        client.cookies.set("moriq_dashboard", cookie)
        response = client.get("/api/me")
        assert response.status_code == 200, response.text
        assert response.json()["user_id"] == "1"


def test_login_is_refused_before_touching_sessions_when_the_session_secret_is_unresolved(seeded):
    """セッション秘密が空のままなら、code を使い捨てず・既存セッションも消さずに戻す。"""
    from services import sessions as session_store

    oauth = FakeOAuth()
    app = create_app(settings=web_settings(seeded.parent), oauth_client=oauth)

    async def seed_session() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            await session_store.create(
                database,
                "existing-session",
                user_id="1",
                name="テスト",
                csrf="csrf",
                access_token="token",
                token_key="test-session-secret",
            )
        finally:
            await database.close()

    def session_rows() -> int:
        return _session_count(seeded)

    asyncio.run(seed_session())
    with TestClient(app) as client:
        # 解決前（`resolve_secret` 実行前）の状態を再現する。
        app.state.session_secret = ""
        response = client.get("/auth/login", follow_redirects=False)
        state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
        callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
        assert callback.status_code == 302
        assert callback.headers["location"] == "/login?error=session_secret"
        # code を使い捨てず、既存セッションも削除せず、新しいセッションも作らない。
        assert oauth.exchanged == []
        assert session_rows() == 1
        assert "セッション鍵の解決" in client.get("/login?error=session_secret").text


def test_dev_login_is_refused_before_touching_sessions_when_the_session_secret_is_unresolved(seeded):
    """開発用ログインも、秘密が未解決なら既存セッションを消さずに戻す。"""
    from services import sessions as session_store

    app = create_app(
        settings=web_settings(seeded.parent, dev_token="d" * 20, dev_token_allow_remote=True),
        oauth_client=FakeOAuth(),
    )

    async def seed_session() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            # `/auth/dev` はログイン時に同じ利用者のセッションを消すため、消されたかを見る。
            await session_store.create(
                database,
                "existing-dev-session",
                user_id="dev",
                name="開発モード",
                csrf="csrf",
                dev=True,
            )
        finally:
            await database.close()

    asyncio.run(seed_session())
    with TestClient(app) as client:
        app.state.session_secret = ""
        response = client.post("/auth/dev", data={"token": "d" * 20}, follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login?error=session_secret"
        # 既存セッションを消さず、新しいセッションも作らない。
        assert _session_count(seeded) == 1


async def test_expired_sessions_are_ignored_and_cleaned(tmp_path):
    from services import sessions as session_store

    database = Database(tmp_path / "sessions.db")
    await database.connect()
    try:
        await session_store.create(
            database,
            "expired-id",
            user_id="1",
            name="期限切れ",
            csrf="x",
            ttl_seconds=10,
            now=1,
        )
        assert await session_store.get(database, "expired-id") is None
        assert await session_store.cleanup(database) == 1
        assert await session_store.get(database, "expired-id") is None
        assert await session_store.delete(database, "expired-id") is False
    finally:
        await database.close()


async def test_session_store_keeps_guilds_and_token_out_of_cookie(tmp_path):
    from services import sessions as session_store

    database = Database(tmp_path / "sessions.db")
    await database.connect()
    try:
        created = await session_store.create(
            database,
            "sid-1",
            user_id="9",
            name="テスト",
            avatar="abc",
            guilds=[{"id": "1", "name": "サーバー", "icon": "i"}],
            access_token="secret-token",
            csrf="csrf-value",
            token_key="session-secret",
        )
        stored = await session_store.get(database, "sid-1", token_key="session-secret")
        assert stored is not None
        assert stored.guilds == [{"id": "1", "name": "サーバー", "icon": "i"}]
        assert stored.access_token == "secret-token"
        assert created.expires_at > created.created_at
        # 同じ ID で作り直すと置き換わる（重複しない）。
        await session_store.create(
            database,
            "sid-1",
            user_id="9",
            name="更新後",
            csrf="csrf-value",
        )
        again = await session_store.get(database, "sid-1", token_key="session-secret")
        assert again is not None and again.name == "更新後"
    finally:
        await database.close()


def test_cdn_urls_for_guild_icons_and_avatars():
    from web.app import avatar_url, guild_icon_url

    assert guild_icon_url(100, "abc123") == "https://cdn.discordapp.com/icons/100/abc123.png?size=64"
    # アニメーションアイコンは gif を要求する（png は 404 になる）。
    assert guild_icon_url("100", "a_xyz") == "https://cdn.discordapp.com/icons/100/a_xyz.gif?size=64"
    assert guild_icon_url(100, None) is None
    assert guild_icon_url("not-a-number", "abc") is None
    assert avatar_url("1", "av") == "https://cdn.discordapp.com/avatars/1/av.png?size=64"
    assert avatar_url("", "av") is None


def test_overview_shows_icons_and_filter_controls(seeded):
    bot_bridge.set_snapshot({"ready": True, "guilds": [{"id": GOOD_GUILD, "name": "管理サーバー"}], "latency_ms": 5})
    try:
        app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
        with TestClient(app) as client:
            login(client)
            page = client.get("/")
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
    assert page.status_code == 200
    assert "https://cdn.discordapp.com/icons/100/abc123.png?size=64" in page.text
    assert 'data-guild-filter="present"' in page.text
    assert 'data-guild-filter="absent"' in page.text
    assert "data-guild-filter-search" in page.text
    assert "data-guild-card" in page.text
    assert 'href="/guilds/100/logs"' in page.text  # ログへのクイック導線


def test_logs_keyword_search_and_kind_filter(seeded):
    async def add_other() -> None:
        db = Database(seeded)
        await db.connect()
        try:
            await detection_service.record(
                db,
                guild_id=GOOD_GUILD,
                user_id=88,
                rule="mention_spam",
                heat=3.0,
                action="warn",
                dry_run=False,
            )
        finally:
            await db.close()

    asyncio.run(add_other())
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        found = client.get(f"/guilds/{GOOD_GUILD}/logs?q=mention_spam")
        assert found.status_code == 200
        assert "mention_spam" in found.text
        assert "大量メンション" in found.text
        assert "警告" in found.text
        assert "<code>77</code>" not in found.text  # 別の検知は出ない
        empty = client.get(f"/guilds/{GOOD_GUILD}/logs?q=no-such-word")
        assert "このキーワードに合う検知ログはありません" in empty.text
        audit_only = client.get(f"/guilds/{GOOD_GUILD}/logs?kind=audit")
        assert "ダッシュボードからの設定変更履歴" in audit_only.text
        assert "検知ログ</h2>" not in audit_only.text


def test_logs_period_filter_paging_and_total_count(seeded):
    """検知ログは期間で絞り込め、総件数とページ送りを表示する（スマホはカード表示）。"""

    async def add_many() -> None:
        db = Database(seeded)
        await db.connect()
        try:
            for index in range(55):
                await detection_service.record(
                    db,
                    guild_id=GOOD_GUILD,
                    user_id=1000 + index,
                    rule="rapid",
                    heat=1.0,
                    action="warn",
                    dry_run=True,
                )
        finally:
            await db.close()

    asyncio.run(add_many())
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        first = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=detections&days=7")
        assert first.status_code == 200
        assert "全 56 件中 1〜50 件" in first.text
        assert "次へ →" in first.text
        assert "table-cards" in first.text
        assert 'data-label="操作"' in first.text
        assert "連投" in first.text
        second = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=detections&days=7&page=2")
        assert "全 56 件中 51〜56 件" in second.text
        assert "← 前へ" in second.text
        empty = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=detections&days=abc")
        assert "全 56 件中 1〜50 件" in empty.text  # 不明な期間は全期間に倒す
        huge = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=detections&page=9223372036854775808")
        assert huge.status_code == 200
        assert "全 56 件中 51〜56 件" in huge.text  # 範囲外は最後のページへ寄せる
        assert "← 前へ" in huge.text


def test_settings_page_explains_terms_and_marks_unsaved_changes(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
    assert "term-tip" in page.text
    assert "Jev AI" in page.text
    assert "API キー" not in page.text
    assert "data-dirty-indicator" in page.text
    assert "data-dirty-form" in page.text


async def test_session_guild_list_can_be_refreshed(tmp_path):
    """ログイン後に参加サーバーが増えたとき、DB のセッション一覧を更新できる。"""
    from services import sessions as session_store

    database = Database(tmp_path / "sessions.db")
    await database.connect()
    try:
        await session_store.create(
            database,
            "sid-guilds",
            user_id="1",
            name="テスト",
            csrf="x",
            guilds=[{"id": "1", "name": "もとのサーバー"}],
        )
        assert await session_store.update_guilds(
            database, "sid-guilds", [{"id": "1", "name": "もとのサーバー"}, {"id": "2", "name": "新しいサーバー"}]
        )
        stored = await session_store.get(database, "sid-guilds")
        assert stored is not None
        assert [guild["id"] for guild in stored.guilds] == ["1", "2"]
        assert await session_store.update_guilds(database, "missing", []) is False
    finally:
        await database.close()


def test_stale_guild_in_session_is_rejected_by_live_permissions(seeded):
    """セッションに残っていても、現在の Discord 権限が無いサーバーは 403。"""
    from services import sessions as session_store

    settings = web_settings(seeded.parent)
    app = create_app(settings=settings, oauth_client=FakeOAuth())
    session_id = "stale-guild-session"
    cookie_value = sign_session_id(session_id, settings.session_secret)

    async def write_session() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            await session_store.create(
                database,
                session_id,
                user_id="1",
                name="テスト",
                csrf="csrf",
                guilds=[{"id": "999", "name": "権限を失ったサーバー"}],
                access_token="access-token",
                token_key=settings.session_secret,
            )
        finally:
            await database.close()

    asyncio.run(write_session())
    with TestClient(app) as client:
        client.cookies.set("moriq_dashboard", cookie_value)
        response = client.get("/api/guilds/999/settings")
        assert response.status_code == 403
        assert client.get("/api/me").status_code == 200


# --------------------------------------------------------------------------- #
# Muse 監査（2026-12-10）: Web 側の権限昇格・型検証・セキュリティヘッダー
# --------------------------------------------------------------------------- #
def _snapshot_for(guild_id: int, *, role_ids: list[int] | None = None, dangerous_ids: list[int] | None = None) -> None:
    roles = [
        {
            "id": 100,
            "name": "@everyone",
            "position": 0,
            "permissions": 0,
            "managed": False,
            "is_default": True,
            "channel_overwrites": {},
        },
        {
            "id": 1,
            "name": "モデレーター",
            "position": 10,
            "permissions": 0,
            "managed": False,
            "is_default": False,
            "channel_overwrites": {},
        },
        {
            "id": 3,
            "name": "管理者",
            "position": 40,
            "permissions": 1 << 3,
            "managed": False,
            "is_default": False,
            "channel_overwrites": {},
        },
    ]
    bot_bridge.set_snapshot(
        {
            "ready": True,
            "guilds": [
                {
                    "id": guild_id,
                    "name": "管理サーバー",
                    "bot_top_role_position": 50,
                    "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
                    "roles": roles,
                }
            ],
        }
    )


def test_role_settings_require_manage_roles_permission(seeded):
    """MANAGE_GUILD だけの人はロール設定を変えられない（管理者は通る）。"""
    _snapshot_for(MANAGE_GUILD_ONLY)
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{MANAGE_GUILD_ONLY}/settings",
            json={"admin_role_ids": [1], "csrf": me["csrf"]},
        )
        assert response.status_code == 403, response.text


def test_role_settings_reject_everyone_and_dangerous_roles(seeded):
    _snapshot_for(GOOD_GUILD)
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        everyone = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"quarantine_role_id": 100, "csrf": me["csrf"]},
        )
        assert everyone.status_code == 400
        dangerous = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"quarantine_role_id": 3, "csrf": me["csrf"]},
        )
        assert dangerous.status_code == 400
        # 安全なロールなら保存できる（拒否が危険権限の判定によることを確かめる）。
        safe = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"quarantine_role_id": 1, "csrf": me["csrf"]},
        )
        assert safe.status_code == 200, safe.text
        missing = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"log_channel_id": 999, "csrf": me["csrf"]},
        )
        assert missing.status_code == 400


def test_welcome_api_rejects_wrong_types(seeded):
    _snapshot_for(GOOD_GUILD)
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        assert (
            client.put(
                f"/api/guilds/{GOOD_GUILD}/welcome",
                json={"enabled": "false", "csrf": me["csrf"]},
            ).status_code
            == 400
        )
        assert (
            client.put(
                f"/api/guilds/{GOOD_GUILD}/welcome",
                json={"join_message": None, "csrf": me["csrf"]},
            ).status_code
            == 400
        )
        assert (
            client.put(
                f"/api/guilds/{GOOD_GUILD}/welcome",
                json={"auto_role_ids": "1", "csrf": me["csrf"]},
            ).status_code
            == 400
        )


def test_security_headers_are_present(tmp_path):
    app = create_app(settings=WebSettings(db_path=tmp_path / "unused.db"), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        response = client.get("/login")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    csp = response.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in csp
    assert "style-src 'self';" in csp
    assert "script-src 'self';" in csp
    assert "'unsafe-inline'" not in csp
    assert response.headers["Cache-Control"] == "no-store"


TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "web" / "templates"
INLINE_STYLE_RE = re.compile(r"\sstyle\s*=", re.IGNORECASE)
INLINE_HANDLER_RE = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)
INLINE_SCRIPT_RE = re.compile(r"<script\b(?![^>]*\bsrc\s*=)[^>]*>", re.IGNORECASE)


def test_templates_have_no_inline_scripts_styles_or_handlers():
    """CSP で 'unsafe-inline' を外したので、テンプレートにインラインのコードや style を残さない。"""
    templates = sorted(TEMPLATES_DIR.glob("**/*.html"))
    assert templates, "テンプレートが見つかりません"
    for path in templates:
        text = path.read_text(encoding="utf-8")
        assert not INLINE_SCRIPT_RE.search(text), f"src のない <script> があります: {path.name}"
        assert "<style" not in text.lower(), f"<style> タグがあります: {path.name}"
        assert not INLINE_STYLE_RE.search(text), f"style= 属性があります: {path.name}"
        assert not INLINE_HANDLER_RE.search(text), f"インラインのイベントハンドラがあります: {path.name}"
        assert "javascript:" not in text.lower(), f"javascript: URL があります: {path.name}"


def test_pages_csp_has_no_unsafe_inline_and_pages_render_without_inline_code(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login_page = client.get("/login")
        login(client)
        pages = {
            "/": "おかえりなさい",
            f"/guilds/{GOOD_GUILD}/settings": "管理・荒らし対策の設定",
            f"/guilds/{GOOD_GUILD}/warn": "警告",
            f"/guilds/{GOOD_GUILD}/analytics": "日別の検知件数",
            f"/guilds/{GOOD_GUILD}/welcome": "プレビュー",
            f"/guilds/{GOOD_GUILD}/logs": "検知ログ",
        }
        responses = [login_page] + [client.get(path) for path in pages]
        for path, response in zip(["/login", *pages], responses, strict=True):
            assert response.status_code == 200, path
            csp = response.headers["Content-Security-Policy"]
            assert "'unsafe-inline'" not in csp, path
            assert "style-src 'self';" in csp, path
            assert "script-src 'self';" in csp, path
            assert " style=" not in response.text, path
            assert "<script>" not in response.text, path
        analytics_html = client.get(f"/guilds/{GOOD_GUILD}/analytics").text
        assert "data-bar-width=" in analytics_html
        assert "data-bar-height=" in analytics_html
        assert "data-bar-left=" in analytics_html
        assert "data-chart-min-width=" in analytics_html


def test_short_dev_token_is_disabled(seeded):
    app = create_app(settings=web_settings(seeded.parent, dev_token="short"), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        assert client.post("/auth/dev", data={"token": "short"}, follow_redirects=False).status_code == 403


def test_session_id_is_hashed_in_database(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        cookie = client.cookies.get("moriq_dashboard")
    session_id = load_session_id(cookie, "test-session-secret")
    assert session_id

    async def rows() -> list[tuple[str, str | None]]:
        db = Database(seeded)
        await db.connect()
        try:
            cursor = await db.conn.execute("SELECT session_id, access_token FROM web_sessions")
            result = [(str(row[0]), row[1]) for row in await cursor.fetchall()]
            await cursor.close()
            return result
        finally:
            await db.close()

    stored = asyncio.run(rows())
    assert stored
    assert all(raw != session_id for raw, _ in stored)
    assert all("access-token" not in (token or "") for _, token in stored)


def test_settings_api_rejects_non_numeric_and_list_values(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        bad_decay = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"decay_per_minute": [1, 2], "csrf": me["csrf"]},
        )
        assert bad_decay.status_code == 400
        bad_roles = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"admin_role_ids": "1,2", "csrf": me["csrf"]},
        )
        assert bad_roles.status_code == 400


def test_analytics_page_tolerates_unreadable_days_parameter(seeded):
    """`?days=abc` や空の `?days=` でもページを出す（JSON の 422 で画面を壊さない）。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        for query in ("?days=abc", "?days=", "?days=-5", "?days=1000"):
            page = client.get(f"/guilds/{GOOD_GUILD}/analytics{query}", follow_redirects=False)
            assert page.status_code == 200, (query, page.text[:200])
            assert "text/html" in page.headers["content-type"]
        # 読めない値は既定の 30 日として表示する。
        default = client.get(f"/guilds/{GOOD_GUILD}/analytics?days=abc").text
        assert "検知（30日）" in default
        # 範囲外の値は 1〜90 日に丸める。
        clamped = client.get(f"/guilds/{GOOD_GUILD}/analytics?days=1000").text
        assert "検知（90日）" in clamped


def test_logs_page_renders_audit_detail_as_readable_json(seeded):
    """監査ログの「内容」は Python の dict 表記ではなく、読める JSON（1 行・上限付き）で出す。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"preset": "strict", "csrf": me["csrf"]},
        )
        assert response.status_code == 200, response.text
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?kind=audit")
        assert page.status_code == 200
        assert "管理設定の保存" in page.text  # 画面には日本語ラベルを出す
        assert "settings.update" in page.text  # 内部キーは title に残す（問い合わせ用）
        # JSON 表記（ダブルクォート＝HTML では `&#34;`）で出し、Python の repr（{'…'}）は出さない。
        assert "&#34;preset&#34;" in page.text
        assert "{&#39;" not in page.text and "{'" not in page.text


def test_format_audit_detail_clips_long_values():
    from web.app import AUDIT_DETAIL_PREVIEW_CHARS, format_audit_detail

    assert format_audit_detail(None) == "—"
    assert format_audit_detail({}) == "—"
    assert format_audit_detail("そのまま") == "そのまま"
    text = format_audit_detail({"settings": {"before": {"x": 1}}, "memo": "あ" * 1000})
    assert len(text) <= AUDIT_DETAIL_PREVIEW_CHARS
    assert text.endswith("…")
    # 改行は LF / CRLF / CR のどれでも 1 行にまとめる。
    for raw in ("1行目\n2行目", "1行目\r\n2行目", "1行目\r2行目"):
        rendered = format_audit_detail({"memo": raw})
        assert "\n" not in rendered and "\r" not in rendered

    # 直列化できない値は中身を出さず、表示しない扱いにする（`__str__` を画面に出さない）。
    class Secret:
        def __str__(self) -> str:
            return "token=super-secret"

    assert "super-secret" not in format_audit_detail({"memo": Secret()})


# --------------------------------------------------------------------------- #
# ダッシュボード総点検（第 3 弾）
# --------------------------------------------------------------------------- #
def test_page_error_is_shown_as_readable_html(seeded):
    """画面のページで権限がないときは、JSON ではなく読める案内を返す。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.get(f"/guilds/{NO_PERMISSION_GUILD}/settings")
        assert page.status_code == 403
        assert page.headers["content-type"].startswith("text/html")
        assert "この操作をする権限がありません" in page.text
        assert "このサーバーを操作する権限がありません。" in page.text  # 理由（日本語）をそのまま出す
        assert 'href="/"' in page.text  # 戻る導線がある
        assert '{"detail"' not in page.text  # 生の JSON を見せない

        # 403 でも JSON API は従来どおり JSON（呼び出し側が detail を読む）。
        api = client.get(f"/api/guilds/{NO_PERMISSION_GUILD}/settings")
        assert api.status_code == 403
        assert api.headers["content-type"].startswith("application/json")
        assert api.json()["detail"] == "このサーバーを操作する権限がありません。"


def test_page_error_redirects_to_login_without_session(seeded):
    """ログインしていないページ要求は、これまでどおりログインへ戻す。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        response = client.get(f"/guilds/{GOOD_GUILD}/logs", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login?resume=1"


def test_root_login_ignores_and_clears_stale_return_cookie(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        # 未ログインで保護ページを開くと、戻り先が NEXT Cookie（署名付きトークン）に預けられる。
        guarded = client.get(f"/guilds/{GOOD_GUILD}/settings", follow_redirects=False)
        assert guarded.status_code == 302
        assert _decoded_client_cookie(client, NEXT_COOKIE_NAME) is not None
        client.cookies.set(LEGACY_NEXT_COOKIE_NAME, f"/guilds/{GOOD_GUILD}/settings", path="/")

        response = client.get("/login", follow_redirects=False)

        assert response.status_code == 200
        assert 'href="/auth/login">' in response.text
        assert 'href="/auth/login?next=' not in response.text
        set_cookies = "\n".join(response.headers.get_list("set-cookie"))
        assert f"{NEXT_COOKIE_NAME}=" in set_cookies
        assert f"{LEGACY_NEXT_COOKIE_NAME}=" in set_cookies
        assert "Max-Age=0" in set_cookies


def test_login_redirect_keeps_next_page_in_cookie(seeded):
    """ログイン後に元のページへ戻れるよう、戻り先は URL ではなく Cookie に預ける。

    Cookie には戻り先のパス（ユーザー入力）を直接入れず、サーバー側に一時保存した値を
    引くための署名付きトークンだけを入れる。
    """
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        response = client.get(f"/guilds/{GOOD_GUILD}/settings", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login?resume=1"
        target = f"/guilds/{GOOD_GUILD}/settings"
        protected_cookie = _decoded_client_cookie(client, NEXT_COOKIE_NAME)
        assert protected_cookie is not None
        assert target not in protected_cookie
        assert load_next_token(protected_cookie, app.state.session_secret) is not None

        login_page = client.get(response.headers["location"], follow_redirects=False)
        login_link = re.search(r'href="([^"]*/auth/login[^"]*)"', login_page.text)
        assert login_link is not None
        login_url = login_link.group(1).replace("&amp;", "&")
        assert parse_qs(urlparse(login_url).query)["next"] == [target]
        oauth_start = client.get(login_url, follow_redirects=False)
        # 変数名に `oauth` を使うと CodeQL が認証情報とみなすため、戻り先 Cookie の変数は別名にする。
        started_cookie = _decoded_client_cookie(client, NEXT_COOKIE_NAME)
        assert started_cookie is not None
        assert started_cookie == protected_cookie  # 同じ戻り先ならトークンを使い回す（ストアを増やさない）
        assert target not in started_cookie
        assert load_next_token(started_cookie, app.state.session_secret) is not None
        state = parse_qs(urlparse(oauth_start.headers["location"]).query)["state"][0]
        callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
        assert callback.status_code == 302
        assert callback.headers["location"] == target


def test_oauth_callback_ignores_unsigned_next_cookie(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login_page = client.get(
            f"/auth/login?next=/guilds/{GOOD_GUILD}/settings",
            follow_redirects=False,
        )
        state = parse_qs(urlparse(login_page.headers["location"]).query)["state"][0]
        client.cookies.set(NEXT_COOKIE_NAME, f"/guilds/{NO_PERMISSION_GUILD}/settings", path="/")

        callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)

        assert callback.status_code == 302
        assert callback.headers["location"] == "/"


def test_auth_login_cookie_contains_only_a_signed_token(seeded):
    """CodeQL #190 回帰: 戻り先（ユーザー入力）は Cookie の値に使わず、署名付きトークンだけを入れる。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        target = f"/guilds/{GOOD_GUILD}/settings"
        response = client.get("/auth/login", params={"next": target}, follow_redirects=False)

        assert response.status_code == 302
        next_headers = [
            header for header in response.headers.get_list("set-cookie") if header.startswith(f"{NEXT_COOKIE_NAME}=")
        ]
        assert len(next_headers) == 1
        header = next_headers[0]
        value = header.split(";", 1)[0].split("=", 1)[1]
        # パスそのものは入らず、`n2.<token>.<HMAC-SHA256>` の形だけ。
        assert target not in value
        assert re.fullmatch(r"n2\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", value)
        # Cookie 属性（HttpOnly / SameSite=Lax / Path=/ / 10 分）を維持する。
        lowered = header.lower()
        assert "httponly" in lowered
        assert "samesite=lax" in lowered
        assert "path=/" in lowered
        assert "max-age=600" in lowered
        # 署名を検証するとトークンが取れる（PR #101 の署名検証方針を維持）。
        assert load_next_token(value, app.state.session_secret) is not None


def test_auth_login_and_callback_preserve_semicolons_without_putting_them_in_the_cookie(seeded):
    """区切り文字 `;` を含む戻り先でも Cookie の値を汚さず、ログイン後は同じパスへ戻る。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        target = f"/guilds/{GOOD_GUILD}/settings?tab=general;x=1"
        start = client.get("/auth/login", params={"next": target}, follow_redirects=False)

        assert start.status_code == 302
        next_headers = [
            header for header in start.headers.get_list("set-cookie") if header.startswith(f"{NEXT_COOKIE_NAME}=")
        ]
        assert len(next_headers) == 1
        value = next_headers[0].split(";", 1)[0].split("=", 1)[1]
        assert ";" not in value
        assert "tab=general" not in value
        # state Cookie + NEXT Cookie の 2 本だけが新しく発行され、ヘッダーが分断されていない。
        issued = [header for header in start.headers.get_list("set-cookie") if "max-age=0" not in header.lower()]
        assert len(issued) == 2

        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
        assert callback.status_code == 302
        assert callback.headers["location"] == target


@pytest.mark.parametrize(
    "bad_next",
    [
        f"/guilds/{GOOD_GUILD}/settings\r\nX-Injected: 1",
        f"/guilds/{GOOD_GUILD}/settings\rX-Injected: 1",
        f"/guilds/{GOOD_GUILD}/settings\nX-Injected: 1",
        "/guilds/100/settings%0d%0aX-Injected:1",
        "https://evil.example/phish",
        "//evil.example/phish",
        "/\\evil.example",
        "javascript:alert(1)",
    ],
)
def test_auth_login_rejects_unsafe_next_without_keeping_a_return_cookie(seeded, bad_next):
    """改行・区切り文字・外部 URL を含む戻り先は既定の `/` に戻し、Cookie も消す。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        start = client.get("/auth/login", params={"next": bad_next}, follow_redirects=False)

        assert start.status_code == 302
        assert "x-injected" not in {name.lower() for name in start.headers}
        next_headers = [
            header for header in start.headers.get_list("set-cookie") if header.startswith(f"{NEXT_COOKIE_NAME}=")
        ]
        assert next_headers
        assert all("max-age=0" in header.lower() for header in next_headers)

        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
        assert callback.status_code == 302
        assert callback.headers["location"] == "/"


def test_oauth_callback_ignores_a_signed_token_the_server_never_issued(seeded):
    """署名が正しくても、サーバーが発行していないトークンは戻り先に使わない。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        start = client.get("/auth/login", params={"next": f"/guilds/{GOOD_GUILD}/settings"}, follow_redirects=False)
        state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
        client.cookies.set(
            NEXT_COOKIE_NAME,
            sign_next_token("not-issued-token", app.state.session_secret),
            path="/",
        )

        callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)

        assert callback.status_code == 302
        assert callback.headers["location"] == "/"


def test_auth_login_replaces_token_when_the_next_path_changes(seeded):
    """別の戻り先を指定したときは新しいトークンに差し替え、古いトークンは使わせない。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        target = f"/guilds/{GOOD_GUILD}/settings"
        other = f"/guilds/{GOOD_GUILD}/logs"
        client.get(target, follow_redirects=False)
        first = _decoded_client_cookie(client, NEXT_COOKIE_NAME)
        assert first is not None

        response = client.get("/auth/login", params={"next": other}, follow_redirects=False)

        assert response.status_code == 302
        replaced = _decoded_client_cookie(client, NEXT_COOKIE_NAME)
        assert replaced is not None and replaced != first
        state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
        callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
        assert callback.headers["location"] == other


def test_pending_next_store_caps_entries_per_client(seeded):
    """1 クライアントが大量に発行しても、同じクライアントの古い戻り先から追い出されて上限で頭打ちになる。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        client.get(f"/guilds/{GOOD_GUILD}/settings?n=0", follow_redirects=False)
        first_cookie = _decoded_client_cookie(client, NEXT_COOKIE_NAME)
        assert first_cookie is not None
        # 1 クライアントの上限（32 件）を超えて発行する。
        for index in range(1, 33):
            client.get(f"/guilds/{GOOD_GUILD}/settings?n={index}", follow_redirects=False)

        # 最初のトークンは同じクライアントの上限超過で追い出され、ログイン再開先は `/` に戻る。
        client.cookies.set(NEXT_COOKIE_NAME, first_cookie, path="/")
        login_page = client.get("/login?resume=1", follow_redirects=False)
        assert login_page.status_code == 200
        assert 'href="/auth/login">' in login_page.text
        assert 'href="/auth/login?next=' not in login_page.text


def test_non_decimal_digits_in_id_fields_show_friendly_message(seeded):
    """`²` のような「数字に見えるが読めない文字」でも、Python の内部文を出さない。"""
    from web.app import _require_int

    for value in ("²", "①", "1e5", "abc"):
        with pytest.raises(ValueError) as error:
            _require_int(value, field_name="ログチャンネル")
        assert str(error.value) == "ログチャンネル は数値の ID で指定してください。"
    # 全角数字（日本語入力）はこれまでどおり受け付ける。
    assert _require_int("１２３", field_name="ログチャンネル") == 123

    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        csrf = client.get("/api/me").json()["csrf"]
        response = client.post(
            f"/guilds/{GOOD_GUILD}/logging",
            data={"csrf": csrf, "enabled": "1", "log_channel_id": "²", "retention_days": "14"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = unquote(response.headers["location"])
        assert "error=" in location
        assert "数値の ID で指定してください" in location
        assert "invalid literal" not in location


def test_overview_distinguishes_permission_failure_from_no_guilds(seeded):
    """Discord の権限を確認できないときは「サーバーがありません」と誤解させない。"""

    class FlakyGuildsOAuth(FakeOAuth):
        """最初の一覧取得（ログイン）だけ成功し、その後の確認で失敗する。"""

        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def fetch_guilds(self, token: str) -> list[dict]:
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("guilds fetch failed")
            return await super().fetch_guilds(token)

    app = create_app(settings=web_settings(seeded.parent), oauth_client=FlakyGuildsOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.get("/")
        assert page.status_code == 200
        assert "Discord の権限を確認できませんでした" in page.text
        assert "操作できるサーバーがありません" not in page.text


def test_settings_page_explains_admin_only_items_for_manage_guild_user(seeded):
    """MANAGE_GUILD だけの利用者には、管理者限定の項目を先に伝える（操作可否の一貫性）。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        manage_only = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/settings")
        assert manage_only.status_code == 200
        assert "ロールの設定（管理者・モデレーター、除外ロール）を変えるには" in manage_only.text
        assert "隔離ロールの変更と AI モデレーションの設定変更は管理者" in manage_only.text
        assert (
            "隔離ロールが設定されているときに「お試し監視」を OFF にすることも、管理者だけが行えます"
            in manage_only.text
        )

        admin = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert admin.status_code == 200
        assert "ロールの設定（管理者・モデレーター、除外ロール）を変えるには" not in admin.text
        assert "隔離ロールの変更と AI モデレーションの設定変更は管理者" not in admin.text


def test_feature_pages_use_the_same_error_alert_style(seeded):
    """保存に失敗したときの見た目を、機能設定の各ページでそろえる。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        for page_name in ("logging", "levels", "starboard", "sticky", "welcome", "backup"):
            page = client.get(f"/guilds/{GOOD_GUILD}/{page_name}?error=テスト")
            assert page.status_code == 200
            assert 'class="alert alert-error"' in page.text, page_name


def test_navigation_tabs_are_complete_and_mark_the_current_page(seeded):
    """全ページのナビ（大タブ＋機能設定の小タブ）に抜けがなく、現在地が 1 つだけ強調される。"""
    import re

    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    # 大タブ（絵文字は aria-hidden の span に入るため、文字だけを確認する）。
    global_links = {
        "settings": "管理設定",
        "features": "機能設定",
        "antiraid": "荒らし対策",
        "welcome": "ウェルカム",
        "rolepanel": "ロールパネル",
        "tickets": "チケット",
        "analytics": "統計",
        "logs": "ログ・運用",
    }
    # 機能設定の各画面（親タブは `features` のまま）。
    feature_pages = {
        "logging": "詳細監査ログ",
        "levels": "レベル",
        "starboard": "スターボード",
        "sticky": "固定メッセージ",
        "backup": "バックアップ",
        "verify": "認証（Verify）",
        "tempvoice": "自動ボイス",
        "tags": "タグ",
        "giveaway": "抽選",
        "announce": "定期アナウンス",
        "warn": "警告ルール",
        "radar": "防衛レーダー",
        "counters": "統計カウンター",
        "invites": "招待トラッカー",
    }
    hrefs: set[str] = set()
    with TestClient(app) as client:
        login(client)
        for page in [*global_links, *(p for p in feature_pages if p not in global_links)]:
            response = client.get(f"/guilds/{GOOD_GUILD}/{page}")
            assert response.status_code == 200, page
            html = response.text
            main_nav = re.search(
                r'<nav class="nav-drawer-links" aria-label="サーバー内のページ">(.*?)</nav>', html, re.S
            )
            assert main_nav is not None, page
            nav = main_nav.group(1)
            for label in global_links.values():
                assert label in nav, (page, label)
            # 大タブの強調はちょうど 1 つ（機能設定の配下ページでは「機能設定」が強調される）。
            assert nav.count('class="active"') == 1, page
            expected_page = page if page in global_links else "features"
            expected_label = global_links[expected_page]
            assert f'href="/guilds/{GOOD_GUILD}/{expected_page}"' in nav, (page, expected_page)
            assert expected_label in nav, (page, expected_label)
            assert re.search(rf'<a class="active" href="/guilds/{GOOD_GUILD}/{expected_page}"[^>]*>', nav), page

            sub_nav = re.search(r'<nav class="feature-picker-groups feature-tabs"[^>]*>(.*?)</nav>', html, re.S)
            if page in feature_pages:
                assert sub_nav is not None, page
                assert sub_nav.group(1).count('class="active"') == 1, page
                for label in feature_pages.values():
                    assert label in sub_nav.group(1), (page, label)
                assert sub_nav.group(1).count("active") >= 1
                assert re.search(rf'class="active" href="/guilds/{GOOD_GUILD}/{page}"', sub_nav.group(1)), page
            else:
                assert sub_nav is None, page

            hrefs.update(re.findall(r'href="(/guilds/\d+/[^"#]*)"', html))
        # ページ内のサーバー内リンクはすべて開ける（リンク切れがない）。
        assert hrefs
        for href in sorted(hrefs):
            assert client.get(href).status_code == 200, href


def test_unknown_page_returns_html_not_found_for_browsers(seeded):
    """存在しない URL を開いたときも、ブラウザには JSON ではなく案内を返す。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.get("/guilds/not-a-number")
        assert page.status_code == 404
        assert page.headers["content-type"].startswith("text/html")
        assert "ページが見つかりません" in page.text
        # API はこれまでどおり JSON。
        api = client.get("/api/missing")
        assert api.status_code == 404
        assert api.headers["content-type"].startswith("application/json")


def test_non_numeric_guild_id_in_url_shows_guidance_page(seeded):
    """`/guilds/abc/settings` のように URL の型が違うときも、画面には案内を出す。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.get("/guilds/abc/settings")
        assert page.status_code == 400
        assert page.headers["content-type"].startswith("text/html")
        assert "URL の指定" in page.text


def test_welcome_page_explains_admin_only_auto_roles_for_manage_guild_user(seeded):
    """ウェルカムの自動付与ロールが管理者限定であることも、保存前に伝える。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        manage_only = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/welcome")
        assert manage_only.status_code == 200
        assert (
            "自動付与ロールが設定されている場合、その変更とウェルカムの有効化は管理者（Administrator）だけ"
            in manage_only.text
        )
        assert "自動付与ロールが空のときの有効化" in manage_only.text

        admin = client.get(f"/guilds/{GOOD_GUILD}/welcome")
        assert admin.status_code == 200
        assert (
            "自動付与ロールが設定されている場合、その変更とウェルカムの有効化は管理者（Administrator）だけ"
            not in admin.text
        )


def test_api_validation_error_stays_json_and_does_not_500(seeded):
    """`/api/...` の型違いは 422 の JSON（`ctx` に例外が入っても 500 にしない）。"""
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        response = client.get("/api/guilds/abc/settings")
        assert response.status_code == 422
        assert response.headers["content-type"].startswith("application/json")
        assert isinstance(response.json()["detail"], list)


def test_analytics_chart_scrolls_with_its_axis_on_narrow_screens(seeded):
    """狭い画面では柱と日付軸を同じ箱に入れて一緒に横スクロールさせる。"""
    import re

    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/analytics?days=90")
        assert page.status_code == 200
        assert '<div class="chart-scroll">' in page.text
        # 柱と軸が同じ .chart-inner の中にある（軸だけ画面に残らない）。
        inner = re.search(
            r'<div class="chart-inner" data-chart-min-width="(\d+)">(.*?)<div class="chart-axis"[^>]*>', page.text, re.S
        )
        assert inner is not None
        assert int(inner.group(1)) == 90 * 6
        assert 'class="chart"' in inner.group(2)
        # ラベルは柱の中心の下に置く（7 日ごと。左端 0% や均等割りにしない）。
        labels = re.findall(r'<span data-bar-left="([0-9.]+)">', page.text)
        assert len(labels) == len([i for i in range(90) if i % 7 == 0 or i == 89])
        assert labels[0] == f"{(0.5 / 90 * 100):.3f}".rstrip("0").rstrip(".")
        assert labels[-1] == f"{(89.5 / 90 * 100):.3f}".rstrip("0").rstrip(".")
