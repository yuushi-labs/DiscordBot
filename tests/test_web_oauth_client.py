"""本番の Discord OAuth2 経路（`web/auth.py`）のテスト。

`DASHBOARD_DEV_TOKEN` の無い本番は `DiscordOAuthClient` が Discord の API を叩く。
ここでは `httpx.AsyncClient` を差し替え、**送る URL・パラメータ・ヘッダー**と、
失敗時の扱い（トークン欠落・HTTP エラー・期待しない payload の型）を固定する。

`manageable_guilds` / `trimmed_guilds` は、Discord から来る形の崩れた値（非 dict・
数字でない permissions）でもログインを 500 にしないための境界を確かめる。
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from web import auth as web_auth


class _FakeResponse:
    """`httpx.Response` のうち、クライアントが使う部分だけを持つ差し替え。"""

    def __init__(self, payload: Any = None, *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", "https://discord.test/api")
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=request,
                response=httpx.Response(self.status_code, request=request),
            )

    def json(self) -> Any:
        return self._payload


class _FakeHttp:
    """テストごとに作る `httpx.AsyncClient` の代わり（送ったリクエストを記録する）。

    記録先をクラスではなくインスタンスに持つので、実行が重なっても互いに影響しない。
    """

    def __init__(self) -> None:
        # `httpx.AsyncClient(...)` に渡された引数（timeout が伝わるか）。
        self.init_kwargs: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []
        self.response: _FakeResponse = _FakeResponse({})

    def __call__(self, **kwargs: Any) -> _FakeSession:
        self.init_kwargs = kwargs
        return _FakeSession(self)


class _FakeSession:
    """`async with httpx.AsyncClient(...) as client:` の client 部分。"""

    def __init__(self, http: _FakeHttp) -> None:
        self.http = http

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def post(self, url: str, *, data: Any = None, headers: Any = None) -> _FakeResponse:
        self.http.calls.append({"method": "POST", "url": url, "data": data, "headers": headers})
        return self.http.response

    async def get(self, url: str, *, headers: Any = None) -> _FakeResponse:
        self.http.calls.append({"method": "GET", "url": url, "headers": headers})
        return self.http.response


@pytest.fixture
def fake_http(monkeypatch: pytest.MonkeyPatch) -> _FakeHttp:
    """`web/auth` が見ている `httpx.AsyncClient` を差し替える（実ネットワークを使わない）。"""
    http = _FakeHttp()
    monkeypatch.setattr(web_auth.httpx, "AsyncClient", http)
    return http


def _client(**overrides: Any) -> web_auth.DiscordOAuthClient:
    values: dict[str, Any] = {
        "client_id": "client-id",
        "client_secret": "client-secret",
        "redirect_uri": "https://bot.example/auth/callback",
    }
    values.update(overrides)
    return web_auth.DiscordOAuthClient(**values)


# --------------------------------------------------------------------------- #
# authorize_url
# --------------------------------------------------------------------------- #
def test_authorize_url_carries_the_oauth_parameters() -> None:
    url = _client().authorize_url("state-123")
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == web_auth.DISCORD_AUTHORIZE
    query = parse_qs(parsed.query)
    assert query == {
        "client_id": ["client-id"],
        "response_type": ["code"],
        "redirect_uri": ["https://bot.example/auth/callback"],
        "scope": ["identify guilds"],
        "state": ["state-123"],
        "prompt": ["consent"],
    }
    # Client Secret は認可 URL に出さない。
    assert "client-secret" not in url


# --------------------------------------------------------------------------- #
# exchange_code
# --------------------------------------------------------------------------- #
async def test_exchange_code_posts_the_form_and_returns_the_token(fake_http: _FakeHttp) -> None:
    fake_http.response = _FakeResponse({"access_token": "token-abc", "token_type": "Bearer"})
    token = await _client().exchange_code("code-xyz")
    assert token == "token-abc"
    assert fake_http.init_kwargs == {"timeout": 10.0}
    call = fake_http.calls[0]
    assert call["method"] == "POST" and call["url"] == f"{web_auth.DISCORD_API}/oauth2/token"
    assert call["data"] == {
        "client_id": "client-id",
        "client_secret": "client-secret",
        "grant_type": "authorization_code",
        "code": "code-xyz",
        "redirect_uri": "https://bot.example/auth/callback",
    }
    assert call["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize("payload", [{}, {"access_token": ""}, {"access_token": None}])
async def test_exchange_code_without_a_token_raises(fake_http: _FakeHttp, payload: dict[str, Any]) -> None:
    """`access_token` が無い／空なら、そのままログインを続けない（呼び出し側が再ログインへ返す）。"""
    fake_http.response = _FakeResponse(payload)
    with pytest.raises(RuntimeError, match="アクセストークンを取得できませんでした"):
        await _client().exchange_code("code-xyz")


async def test_exchange_code_propagates_an_http_error(fake_http: _FakeHttp) -> None:
    """`redirect_uri` の不一致などで Discord が 400 を返したら、握りつぶさず例外で伝える。"""
    fake_http.response = _FakeResponse({"error": "invalid_grant"}, status_code=400)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await _client().exchange_code("stale-code")
    assert excinfo.value.response.status_code == 400


async def test_a_custom_api_base_is_used_without_a_double_slash(fake_http: _FakeHttp) -> None:
    fake_http.response = _FakeResponse(
        {"access_token": "token-abc"},
    )
    await _client(api_base="https://discord.test/api/v10/").exchange_code("code-xyz")
    assert fake_http.calls[0]["url"] == "https://discord.test/api/v10/oauth2/token"


# --------------------------------------------------------------------------- #
# fetch_user / fetch_guilds
# --------------------------------------------------------------------------- #
async def test_fetch_user_sends_the_bearer_token(fake_http: _FakeHttp) -> None:
    fake_http.response = _FakeResponse({"id": "1", "username": "tester"})
    user = await _client().fetch_user("token-abc")
    assert user == {"id": "1", "username": "tester"}
    call = fake_http.calls[0]
    assert call["method"] == "GET" and call["url"] == f"{web_auth.DISCORD_API}/users/@me"
    assert call["headers"] == {"Authorization": "Bearer token-abc"}


async def test_fetch_guilds_returns_the_list(fake_http: _FakeHttp) -> None:
    fake_http.response = _FakeResponse([{"id": "1", "permissions": "8"}])
    guilds = await _client().fetch_guilds("token-abc")
    assert guilds == [{"id": "1", "permissions": "8"}]
    assert fake_http.calls[0]["url"] == f"{web_auth.DISCORD_API}/users/@me/guilds"


@pytest.mark.parametrize(("payload", "expected"), [("oops", {}), (None, {}), ([1, 2], {})])
async def test_fetch_user_guards_the_payload_type(fake_http: _FakeHttp, payload: Any, expected: dict[str, Any]) -> None:
    """期待しない形（文字列・null・配列）が返っても、セッションに変な値を入れない。"""
    fake_http.response = _FakeResponse(payload)
    assert await _client().fetch_user("token-abc") == expected


@pytest.mark.parametrize(("payload", "expected"), [({"error": "x"}, []), (None, []), ("oops", [])])
async def test_fetch_guilds_guards_the_payload_type(
    fake_http: _FakeHttp, payload: Any, expected: list[dict[str, Any]]
) -> None:
    fake_http.response = _FakeResponse(payload)
    assert await _client().fetch_guilds("token-abc") == expected


@pytest.mark.parametrize("path", ["users", "guilds"])
async def test_an_expired_token_raises_an_http_error(fake_http: _FakeHttp, path: str) -> None:
    """期限切れ・失効したトークン（401）は、空の一覧ではなく例外で伝える（権限なしと同じにしない）。"""
    fake_http.response = _FakeResponse({"message": "401: Unauthorized"}, status_code=401)
    client = _client()
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        if path == "users":
            await client.fetch_user("expired")
        else:
            await client.fetch_guilds("expired")
    assert excinfo.value.response.status_code == 401


# --------------------------------------------------------------------------- #
# manageable_guilds / trimmed_guilds の境界
# --------------------------------------------------------------------------- #
def test_manageable_guilds_skips_unreadable_entries() -> None:
    guilds = [
        "not-a-dict",
        None,
        {"id": "1", "permissions": None},
        {"id": "2", "permissions": "abc"},
        {"id": "3"},
        {"id": "4", "permissions": str(1 << 28)},
        {"id": "5", "permissions": str(web_auth.ADMINISTRATOR | web_auth.MANAGE_GUILD)},
        {"id": "6", "permissions": "0", "owner": True},
    ]
    # 読めない要素・数字でない permissions は捨てる。管理権限は ADMINISTRATOR / MANAGE_GUILD /
    # owner だけ（MANAGE_ROLES だけでは残さない）。
    assert [guild["id"] for guild in web_auth.manageable_guilds(guilds)] == ["5", "6"]


def test_trimmed_guilds_keeps_only_the_cookie_fields() -> None:
    trimmed = web_auth.trimmed_guilds(
        [
            {
                "id": 123,
                "name": "サーバー",
                "icon": "a_abc",
                "permissions": 8,
                "owner": 1,
                "unexpected": "x",
                "roles": [1, 2],
            },
            {"id": "456", "permissions": "abc"},
        ]
    )
    assert trimmed == [
        {"id": "123", "name": "サーバー", "icon": "a_abc", "permissions": "8", "owner": True},
        {"id": "456", "name": "名称不明のサーバー", "icon": None, "permissions": "0", "owner": False},
    ]


def test_trimmed_guilds_shortens_names_and_is_limited_in_count() -> None:
    long_name = "あ" * 300
    trimmed = web_auth.trimmed_guilds([{"id": str(index), "name": long_name} for index in range(10)], limit=3)
    assert len(trimmed) == 3
    assert all(guild["name"] == "あ" * 100 for guild in trimmed)


def test_trimmed_guilds_stops_before_the_size_limit() -> None:
    """エンコード後の JSON が上限を超えないところで打ち切る（Cookie 4KB に収める）。"""
    guilds = [{"id": str(index), "name": "名" * 100, "icon": None} for index in range(50)]
    trimmed = web_auth.trimmed_guilds(guilds, limit=50, max_bytes=1000)
    assert 0 < len(trimmed) < len(guilds)
    encoded = json.dumps(trimmed, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 1000
    # 1 件増やすと上限を超える（続きを詰め込んでいない）。
    extra = [*trimmed, {"id": "next", "name": "名" * 100, "icon": None, "permissions": "0", "owner": False}]
    assert len(json.dumps(extra, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > 1000
