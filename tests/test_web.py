from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from config.settings import Settings
from main import build_web_server
from services import bot_bridge, command_stats, guild_settings, moderation
from services import detections as detection_service
from services.database import Database
from web.app import create_app
from web.auth import Session, load_session, manageable_guilds, sign_session
from web.config import WebSettings

GOOD_GUILD = 100
NO_PERMISSION_GUILD = 200
MANAGE_GUILD_ONLY = 300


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
            {"id": str(GOOD_GUILD), "name": "管理サーバー", "permissions": "8", "icon": None, "owner": False},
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


def test_session_roundtrip_and_tamper_detection():
    session = Session(user_id="1", name="テスト", guilds=[{"id": "100", "name": "サーバー"}], dev=False)
    cookie = sign_session(session, "secret")
    restored = load_session(cookie, "secret")
    assert restored is not None
    assert restored.user_id == "1"
    assert restored.guilds[0]["id"] == "100"
    assert restored.csrf
    assert load_session(cookie, "other-secret") is None
    assert load_session(cookie[:-2] + "xx", "secret") is None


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
        assert page.headers["location"] == "/login"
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
        login(client)
        response = client.post(
            f"/api/guilds/{GOOD_GUILD}/welcome/preview",
            json={
                "join_message": "{user} さん、{server} へようこそ！{count} 人目です。",
                "embed_title": "{server} へようこそ",
                "embed_color": "#2F6B4F",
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
    app = create_app(settings=web_settings(seeded.parent, dev_token="local-dev"), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        denied = client.post("/auth/dev", data={"token": "wrong"}, follow_redirects=False)
        assert denied.status_code == 302
        assert "dev_token" in denied.headers["location"]
        ok = client.post("/auth/dev", data={"token": "local-dev"}, follow_redirects=False)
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


def test_all_pages_render_after_login(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        pages = {
            "/": "おかえりなさい",
            "/guilds/100/settings": "管理・荒らし対策の設定",
            "/guilds/100/welcome": "ライブプレビュー",
            "/guilds/100/analytics": "日別の検知件数",
            "/guilds/100/logs": "検知ログ",
        }
        for path, heading in pages.items():
            response = client.get(path)
            assert response.status_code == 200, path
            assert heading in response.text, path


def test_settings_html_form_saves_and_unchecks_dry_run(seeded):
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
    settings.resolved_session_secret = lambda: settings.session_secret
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
        assert "pickle_oauth_state=" in state_cookie
        # 外部サイト（Discord）から戻る遷移でも確実に送られるよう、https では SameSite=None; Secure。
        assert "samesite=none" in state_cookie
        assert "secure" in state_cookie

        callback = client.get(f"/auth/callback?code=abc&state={_state_of(start)}", follow_redirects=False)
        session_cookie = callback.headers["set-cookie"].lower()
        assert "pickle_dashboard=" in session_cookie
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
        assert "pickle_dashboard=" in callback.headers["set-cookie"]
        assert client.get("/").status_code == 200


def test_callback_without_state_cookie_reports_state_missing(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        response = client.get("/auth/callback?code=abc&state=whatever", follow_redirects=False)
        assert response.status_code == 302
        assert "error=state_missing" in response.headers["location"]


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


def test_session_cookie_stays_under_browser_limit(seeded):
    """ギルドが多いアカウントでも、ブラウザが捨てるサイズ（約 4KB）を超えない。"""
    many = [
        {"id": str(1000 + index), "name": f"サーバー{index}", "permissions": "8", "icon": None, "owner": False}
        for index in range(200)
    ]

    class ManyGuildsOAuth(FakeOAuth):
        async def fetch_guilds(self, token: str) -> list[dict]:
            return many

    app = create_app(settings=web_settings(seeded.parent), oauth_client=ManyGuildsOAuth())
    with TestClient(app) as client:
        start = client.get("/auth/login", follow_redirects=False)
        callback = client.get(f"/auth/callback?code=abc&state={_state_of(start)}", follow_redirects=False)
    cookie = callback.headers["set-cookie"].split(";")[0]
    value = cookie.split("=", 1)[1]
    assert len(value) < 4096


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
def test_pages_include_theme_bootstrap_and_toggle(seeded):
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login_page = client.get("/login")
        overview = client.get("/")
        settings_page = client.get(f"/guilds/{GOOD_GUILD}/settings")
    for page in (login_page, overview, settings_page):
        assert page.status_code == 200
        assert "pickle-theme" in page.text  # 描画前にテーマを適用するスクリプト
        assert "data-theme-toggle" in page.text  # 画面の切り替えボタン
    assert "prefers-color-scheme: dark" in client.get("/static/style.css").text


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
