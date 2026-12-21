"""Web ダッシュボードのリダイレクト先検証（オープンリダイレクト対策）のテスト。

- `_safe_redirect_url`: 同一サイト内の相対パスだけを通し、外部 URL・プロトコル相対 URL・
  バックスラッシュ・制御文字を拒否して既定パス `/` へフォールバックする。
- `_redirect`: 検証済みの URL を 302 の `Location` に載せる。
- ルート経由: `guild_id` を含む通常の内部リダイレクト先とクエリがそのまま保たれ、
  未ログインの 302 も内部の `/login` に落ちる。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, guild_settings
from services.database import Database
from web.app import _redirect, _safe_redirect_url, create_app
from web.auth import LEGACY_NEXT_COOKIE_NAME, NEXT_COOKIE_NAME
from web.config import WebSettings

GOOD_GUILD = 100


class _FakeOAuth:
    """Discord OAuth2 の差し替え（ネットワークを使わない）。"""

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}&scope=identify%20guilds"

    async def exchange_code(self, code: str) -> str:
        return "access-token"

    async def fetch_user(self, token: str) -> dict:
        return {"id": "1", "username": "tester", "global_name": "テストユーザー", "avatar": None}

    async def fetch_guilds(self, token: str) -> list[dict]:
        return [{"id": str(GOOD_GUILD), "name": "管理サーバー", "permissions": "8", "icon": None, "owner": False}]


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
                }
            ],
        }
    ],
    "latency_ms": 12,
}


def _web_settings(directory: Path) -> WebSettings:
    return WebSettings(
        db_path=directory / "web.db",
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://testserver/auth/callback",
        session_secret="test-session-secret",
        dev_token="",
    )


async def _seed(path: Path) -> None:
    database = Database(path)
    await database.connect()
    try:
        await guild_settings.update_settings(database, GOOD_GUILD, preset="standard", dry_run=True, log_channel_id=555)
    finally:
        await database.close()


@pytest.fixture
def seeded(tmp_path: Path) -> Path:
    path = tmp_path / "web.db"
    asyncio.run(_seed(path))
    return path


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/path",
        "http://evil.example",
        "//evil.example",
        "///evil.example",
        "/\\evil.example",
        "\\evil.example",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "evil.example/path",
        " /settings",
        "",
        "/guilds/1/settings\r\nLocation: https://evil.example",
        "/guilds/1/settings\nnext",
        "/guilds/1/settings\t",
        "/guilds/1/settings\x00",
        "/guilds/1/settings\x7f",
    ],
)
def test_safe_redirect_url_rejects_external_and_unsafe_targets(target: str):
    assert _safe_redirect_url(target) == "/"


def test_safe_redirect_url_uses_given_default():
    assert _safe_redirect_url("https://evil.example", default="/login") == "/login"
    assert _safe_redirect_url("", default="/login") == "/login"
    assert _safe_redirect_url("/\\evil.example", default="/login") == "/login"


def test_safe_redirect_url_rejects_unsafe_default_too(caplog):
    """`default` に外部 URL を渡しても、フォールバックは必ず内部の `/` になる。"""
    with caplog.at_level("WARNING", logger="web.app"):
        assert _safe_redirect_url("https://evil.example", default="https://evil.example/away") == "/"
        assert _safe_redirect_url("https://evil.example", default="//evil.example") == "/"
    messages = [record.getMessage() for record in caplog.records]
    assert any("安全でないリダイレクト先を拒否しました" in message for message in messages)
    assert any("既定先も安全でない" in message for message in messages)


def test_safe_redirect_url_logs_rejection_with_truncated_target(caplog):
    long_target = "https://evil.example/" + "a" * 500
    with caplog.at_level("WARNING", logger="web.app"):
        assert _safe_redirect_url(long_target) == "/"
    message = caplog.records[-1].getMessage()
    assert "安全でないリダイレクト先を拒否しました" in message
    assert len(message) < 400


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/", "/"),
        ("/guilds/123/settings", "/guilds/123/settings"),
        ("/guilds/123/settings?error=invalid&saved=1", "/guilds/123/settings?error=invalid&saved=1"),
        (
            "/guilds/123/verify?saved=1&warning=%E3%81%82%E3%81%84",
            "/guilds/123/verify?saved=1&warning=%E3%81%82%E3%81%84",
        ),
        ("/guilds/123/rolepanel?saved=unchanged", "/guilds/123/rolepanel?saved=unchanged"),
        ("/login?error=state_mismatch", "/login?error=state_mismatch"),
        # フラグメントは送らない（path と query だけを組み直す）
        ("/guilds/123/settings?error=x#frag", "/guilds/123/settings?error=x"),
        ("/guilds/123/settings?", "/guilds/123/settings"),
    ],
)
def test_safe_redirect_url_keeps_internal_paths_and_queries(target: str, expected: str):
    assert _safe_redirect_url(target) == expected


def test_redirect_returns_302_with_checked_location():
    response = _redirect("/guilds/100/settings?saved=1")
    assert response.status_code == 302
    assert response.headers["location"] == "/guilds/100/settings?saved=1"

    blocked = _redirect("https://evil.example/phish")
    assert blocked.status_code == 302
    assert blocked.headers["location"] == "/"

    blocked_with_default = _redirect("//evil.example", default="/login")
    assert blocked_with_default.status_code == 302
    assert blocked_with_default.headers["location"] == "/login"


def test_unauthenticated_page_redirects_to_internal_login(seeded):
    app = create_app(settings=_web_settings(seeded.parent), oauth_client=_FakeOAuth())
    with TestClient(app) as client:
        response = client.get(f"/guilds/{GOOD_GUILD}/settings", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login?resume=1"


def test_guild_redirect_keeps_guild_id_path_and_error_query(seeded):
    """`guild_id` を含む内部リダイレクトが、同じサーバー内のパスとクエリを保つ。"""
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=_web_settings(seeded.parent), oauth_client=_FakeOAuth())
        with TestClient(app) as client:
            state = parse_qs(urlsplit(client.get("/auth/login", follow_redirects=False).headers["location"]).query)[
                "state"
            ][0]
            client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
            csrf = client.get("/api/me").json()["csrf"]
            response = client.post(
                f"/guilds/{GOOD_GUILD}/settings",
                data={"csrf": csrf, "preset": "standard", "admin_role_ids": ["", "1"], "exempt_role_ids": "abc"},
                follow_redirects=False,
            )
            assert response.status_code == 302
            location = response.headers["location"]
            parts = urlsplit(location)
            assert (parts.scheme, parts.netloc) == ("", "")
            assert parts.path == f"/guilds/{GOOD_GUILD}/settings"
            assert "error" in parse_qs(parts.query)
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_root_login_clears_a_previous_return_cookie(tmp_path):
    asyncio.run(_seed(tmp_path / "web.db"))
    bot_bridge.set_snapshot(_ROLE_SNAPSHOT)
    try:
        app = create_app(settings=_web_settings(tmp_path), oauth_client=_FakeOAuth())
        with TestClient(app) as client:
            first = client.get("/auth/login?next=/guilds/100/settings", follow_redirects=False)
            assert first.status_code == 302
            assert NEXT_COOKIE_NAME in first.headers.get("set-cookie", "")
            second = client.get("/auth/login?next=/", follow_redirects=False)
            assert second.status_code == 302
            cookie = "\n".join(second.headers.get_list("set-cookie"))
            assert f"{NEXT_COOKIE_NAME}=" in cookie
            assert f"{LEGACY_NEXT_COOKIE_NAME}=" in cookie
            assert "Max-Age=0" in cookie or "expires=" in cookie.lower()
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
