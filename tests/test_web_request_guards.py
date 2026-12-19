"""Web ダッシュボードの入口で守る境界（レート制限・本文サイズ・入力検証）のテスト。

- `harden()`: 認証系パスは 20 回/分、`Content-Length` が数値でなければ無視、
  宣言された本文が上限を超えたら 413。
- `BodyLimitMiddleware.limited_receive()`: `Content-Length` の無いチャンク転送でも、
  読みながら累積して上限を超えたら 413。
- `_require_int` / `_require_float` / `_clean_overrides`: 画面（フォーム）は `?error=`、
  API は 400 で日本語の理由を返し、500 にしない（入力の綴り違いで画面が落ちない）。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from services import guild_settings
from services.database import Database
from web.app import MAX_BODY_BYTES, BodyLimitMiddleware, create_app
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


def _settings(tmp_path: Path, **overrides) -> WebSettings:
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


@pytest.fixture
def seeded(tmp_path: Path) -> Path:
    """設定 1 件だけを持つ DB（入力検証のテストで「保存されていない」ことを見る）。"""

    path = tmp_path / "web.db"

    async def seed() -> None:
        database = Database(path)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, preset="standard", dry_run=True, log_channel_id=555)
        await database.close()

    asyncio.run(seed())
    return path


@pytest.fixture
def app(tmp_path: Path, seeded: Path):
    return create_app(settings=_settings(tmp_path), oauth_client=_FakeOAuth())


def _login(client: TestClient) -> str:
    start = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
    return client.get("/api/me").json()["csrf"]


# --------------------------------------------------------------------------- #
# レート制限（harden ミドルウェア）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path", ["/auth/login", "/auth/callback"])
def test_auth_endpoints_are_limited_to_twenty_trials_per_minute(tmp_path: Path, path: str) -> None:
    """認可の試行は 1 分 20 回まで。超えたら 302 の先へ進めず 429 で止める。"""
    app = create_app(settings=_settings(tmp_path), oauth_client=_FakeOAuth())
    with TestClient(app) as client:
        for _ in range(20):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 302, response.text
        blocked = client.get(path, follow_redirects=False)
        assert blocked.status_code == 429
        assert blocked.headers["Retry-After"] == "60"
        assert blocked.json()["detail"] == "試行回数が多すぎます。1 分ほど待ってください。"
        # 制限はパスごと（別の認証エンドポイントの試行を巻き込まない）。
        other = "/auth/callback" if path == "/auth/login" else "/auth/login"
        assert client.get(other, follow_redirects=False).status_code == 302
        # ログイン画面（`/login`）は認証の試行制限に含めない（ただの表示）。
        assert client.get("/login").status_code == 200


def test_a_flood_of_requests_is_stopped_by_the_global_limit(tmp_path: Path) -> None:
    """パスを問わず 1 分 600 回を超えたら 429（1 本の接続で全体を埋めさせない）。"""
    app = create_app(settings=_settings(tmp_path), oauth_client=_FakeOAuth())
    with TestClient(app) as client:
        for _ in range(600):
            assert client.get("/api/status").status_code == 401
        flood = client.get("/api/status")
        assert flood.status_code == 429
        assert flood.headers["Retry-After"] == "60"
        assert flood.json()["detail"] == "リクエストが多すぎます。時間をおいてください。"


# --------------------------------------------------------------------------- #
# 本文サイズ（harden ＋ BodyLimitMiddleware）
# --------------------------------------------------------------------------- #
def test_a_non_numeric_content_length_is_treated_as_no_body(tmp_path: Path) -> None:
    """`Content-Length` の綴りが壊れていても 500 にせず、本文なしとして扱う。"""
    app = create_app(settings=_settings(tmp_path), oauth_client=_FakeOAuth())
    with TestClient(app) as client:
        response = client.get("/login", headers={"content-length": "not-a-number"})
        assert response.status_code == 200
        assert "Content-Security-Policy" in response.headers


def test_a_declared_body_over_the_limit_is_rejected_early(tmp_path: Path) -> None:
    """`Content-Length` が上限を超えていたら、本文を読む前に 413 を返す。"""
    app = create_app(settings=_settings(tmp_path), oauth_client=_FakeOAuth())
    with TestClient(app) as client:
        response = client.get("/login", headers={"content-length": str(MAX_BODY_BYTES + 1)})
        assert response.status_code == 413
        assert response.json()["detail"] == "リクエストが大きすぎます。"


def test_a_streamed_body_over_the_limit_is_rejected(tmp_path: Path) -> None:
    """`Content-Length` の無い（チャンク転送の）本文でも、上限を超えたら 413 になる。

    `/auth/dev` は本文（フォーム）を読む入口なので、上限を超えた時点で `_BodyTooLarge`
    → 413 になる。上限内のフォーム本文は今まで通り処理される（すべて拒否しているわけではない）。
    累積の数え方（1 通ごとではなく合計）は下の ASGI 単位のテストで確かめる。
    """
    app = create_app(
        settings=_settings(tmp_path, redirect_uri="http://127.0.0.1/auth/callback", dev_token="dev-token-0123456789"),
        oauth_client=_FakeOAuth(),
    )

    def chunks():
        for _ in range(3):
            yield b"x" * 400_000

    with TestClient(app) as client:
        response = client.post(
            "/auth/dev",
            content=chunks(),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert response.status_code == 413
        assert response.json()["detail"] == "リクエストが大きすぎます。"
        # 上限内のフォーム本文は読まれて処理される（正しいトークンなら開発ログインが完了する）。
        # `content=` だけだと Content-Type が無く、フォームの解釈が本文を読まない経路になる。
        small = client.post("/auth/dev", data={"token": "dev-token-0123456789"}, follow_redirects=False)
        assert small.status_code == 302
        assert small.headers["location"] == "/"


async def test_body_limit_counts_the_whole_stream_not_one_message() -> None:
    """ASGI のメッセージを直接渡し、**合計**で数えていることを確かめる。

    `TestClient` は generator の本文を 1 通の `http.request` にまとめてしまうため、
    それでは `total += …` を `total = …` に壊しても 413 になる。ここでは各 400,000 バイト
    （単体では上限 1,000,000 未満）の 3 通を送り、3 通目で 413 になることを固定する。
    """
    seen: list[int] = []
    sent: list[dict[str, object]] = []

    async def downstream(scope, receive, send) -> None:
        while True:
            message = await receive()
            seen.append(len(message.get("body", b"")))
            if not message.get("more_body"):
                return

    messages = [
        {"type": "http.request", "body": b"x" * 400_000, "more_body": True},
        {"type": "http.request", "body": b"x" * 400_000, "more_body": True},
        {"type": "http.request", "body": b"x" * 400_000, "more_body": False},
    ]

    async def receive() -> dict[str, object]:
        return messages.pop(0)

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    middleware = BodyLimitMiddleware(downstream, max_bytes=1_000_000)
    await middleware({"type": "http", "method": "POST", "path": "/", "headers": []}, receive, send)

    # 3 通目は上流へ渡さず（累積で 1,200,000）、413 を返す。
    assert seen == [400_000, 400_000]
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    body = b"".join(message["body"] for message in sent if message["type"] == "http.response.body")
    assert json.loads(body) == {"detail": "リクエストが大きすぎます。"}


async def test_body_limit_passes_a_stream_under_the_limit() -> None:
    """上限内の複数通の本文はそのまま流す（制限が厳しすぎない）。"""
    seen: list[int] = []

    async def downstream(scope, receive, send) -> None:
        while True:
            message = await receive()
            seen.append(len(message.get("body", b"")))
            if not message.get("more_body"):
                return

    messages = [
        {"type": "http.request", "body": b"x" * 300_000, "more_body": True},
        {"type": "http.request", "body": b"x" * 300_000, "more_body": False},
    ]

    async def receive() -> dict[str, object]:
        return messages.pop(0)

    async def send(message: dict[str, object]) -> None:  # pragma: no cover - 413 を返さないことの確認
        raise AssertionError("上限内の本文で応答を送ってはいけない")

    middleware = BodyLimitMiddleware(downstream, max_bytes=1_000_000)
    await middleware({"type": "http", "method": "POST", "path": "/", "headers": []}, receive, send)
    assert seen == [300_000, 300_000]


# --------------------------------------------------------------------------- #
# 設定の入力検証（フォーム）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("decay_per_minute", "abc", "減衰量は数値で指定してください。"),
        ("weight_rapid", "abc", "配点 `rapid` は数値で指定してください。"),
        ("threshold_warn", "abc", "しきい値 `warn` は数値で指定してください。"),
        ("log_channel_id", "abc", "ログチャンネル は数値の ID で指定してください。"),
        ("log_channel_id", "123456789012345678901", "ログチャンネル の ID が範囲外です。"),
        ("ai_out_action", "ban", "AI 違反レベルの処置は delete / warn / timeout のいずれかを指定してください。"),
        ("preset", "extreme", "厳しさ設定は relaxed / standard / strict のいずれかを指定してください。"),
    ],
)
def test_settings_form_returns_a_page_error_for_invalid_values(app, field: str, value: str, message: str) -> None:
    """画面からの不正値は 500 にせず、設定画面へ理由付きで戻す。"""
    with TestClient(app) as client:
        csrf = _login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings", data={"csrf": csrf, field: value}, follow_redirects=False
        )
        assert response.status_code == 302
        location = response.headers["location"]
        assert location.startswith(f"/guilds/{GOOD_GUILD}/settings?error="), location
        query = parse_qs(location.split("?", 1)[1])
        assert unquote(query["error"][0]) == message
        # 不正な送信では何も保存しない（ログチャンネルもプリセットも元のまま）。
        stored = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert stored["preset"] == "standard" and stored["log_channel_id"] == 555


# --------------------------------------------------------------------------- #
# 設定の入力検証（API）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"decay_per_minute": "abc"}, "減衰量は数値で指定してください。"),
        ({"decay_per_minute": True}, "減衰量は数値で指定してください。"),
        ({"decay_per_minute": "1e400"}, "減衰量は 0〜1000 の有限の数値にしてください。"),
        ({"weights": [1]}, "配点はオブジェクトで指定してください。"),
        ({"thresholds": {"warn": "abc"}}, "しきい値 `warn` は数値で指定してください。"),
        (
            {"ai_out_action": "ban"},
            "AI 違反レベルの処置は delete / warn / timeout のいずれかを指定してください。",
        ),
        (
            {"ai_out_action": ""},
            "AI 違反レベルの処置は delete / warn / timeout のいずれかを指定してください。",
        ),
        ({"ai_gray_heat": "Infinity"}, "AI の数値 は有限の数値を指定してください。"),
        ({"ai_gray_heat": ""}, "AI 注意レベルの加点 は数値を指定してください。"),
        ({"log_channel_id": "abc"}, "ログチャンネル は数値の ID で指定してください。"),
        ({"log_channel_id": "123456789012345678901"}, "ログチャンネル の ID が範囲外です。"),
        ({"preset": "extreme"}, "厳しさ設定は relaxed / standard / strict のいずれかを指定してください。"),
    ],
)
def test_settings_api_rejects_invalid_values_without_saving(app, payload: dict, message: str) -> None:
    """API は 400 を返し、部分的にも保存しない（画面は理由を出せる）。"""
    with TestClient(app) as client:
        csrf = _login(client)
        response = client.put(f"/api/guilds/{GOOD_GUILD}/settings", json={**payload, "csrf": csrf})
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == message
        stored = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert stored["preset"] == "standard"
        assert stored["log_channel_id"] == 555
        assert stored["overrides"] == {}


def test_an_empty_overrides_payload_does_not_clear_saved_ones(app) -> None:
    """画面・API から空で届いた `weights` / `thresholds` は「上書きなし」で、保存値を消さない。"""
    with TestClient(app) as client:
        csrf = _login(client)
        saved = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"decay_per_minute": 1.5, "weights": {"rapid": 3}, "csrf": csrf},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["overrides"] == {"weights": {"rapid": 3.0}, "decay_per_minute": 1.5}
        for payload in ({"weights": []}, {"thresholds": {}}, {"decay_per_minute": ""}):
            response = client.put(f"/api/guilds/{GOOD_GUILD}/settings", json={**payload, "csrf": csrf})
            assert response.status_code == 200, response.text
            assert response.json()["overrides"] == {"weights": {"rapid": 3.0}, "decay_per_minute": 1.5}
