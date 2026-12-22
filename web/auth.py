"""Discord OAuth2 ログインと、短い `session_id` だけを持つセッション Cookie。

- 本番の既定は Discord OAuth2（`/auth/login` → 認可 → `/auth/callback`）。
- `DASHBOARD_DEV_TOKEN` を明示的に設定したときだけ、ローカル確認用の
  トークンログイン（`/auth/dev`）を有効にする（既定は無効）。
- 秘密情報（`DISCORD_CLIENT_SECRET` / `DISCORD_TOKEN`）は画面・API に出さない。

セッション本体（ギルド一覧・アクセストークン・CSRF）は `services/sessions.py` が
SQLite に保存し、Cookie には `session_id` とその HMAC 署名だけを入れる。
以前のように JSON を Cookie に詰めると、管理サーバーが多いユーザーで 4KB を超えて
ブラウザに黙って捨てられ、ログイン後も `/login` へ戻されていた。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import unquote, urlencode

import httpx

from services.sessions import SESSION_TTL_SECONDS

DISCORD_API = "https://discord.com/api/v10"
DISCORD_AUTHORIZE = "https://discord.com/oauth2/authorize"
ADMINISTRATOR = 0x8
MANAGE_GUILD = 0x20
STATE_TTL_SECONDS = 60 * 10
COOKIE_NAME = "moriq_dashboard"
STATE_COOKIE_NAME = "moriq_oauth_state"
# ログイン後に戻るページ（`next`）。外部サイトへのオープンリダイレクトを防ぐため相対パスだけを受け付ける。
NEXT_COOKIE_NAME = "moriq_login_next_v2"
LEGACY_NEXT_COOKIE_NAME = "moriq_login_next"
NEXT_TTL_SECONDS = 60 * 10
# 戻り先 Cookie の値の形式。`n2.<token>.<署名>`。ユーザー入力のパスは Cookie に載せず、
# サーバー側に一時保存した戻り先を引くための推測できないトークンだけを預ける。
NEXT_COOKIE_PREFIX = "n2"
# 旧ブランド名の Cookie。読み取りだけ受け付け、次のログインで新しい名前に移行する。
LEGACY_COOKIE_NAME = "pickle_dashboard"
LEGACY_STATE_COOKIE_NAME = "pickle_oauth_state"
# Cookie 値の形式。`s2.<session_id>.<署名>` で、全体で約 90 バイト。
SESSION_COOKIE_PREFIX = "s2"

__all__ = [
    "COOKIE_NAME",
    "LEGACY_COOKIE_NAME",
    "LEGACY_NEXT_COOKIE_NAME",
    "LEGACY_STATE_COOKIE_NAME",
    "NEXT_COOKIE_NAME",
    "NEXT_TTL_SECONDS",
    "SESSION_TTL_SECONDS",
    "STATE_COOKIE_NAME",
    "STATE_TTL_SECONDS",
    "DiscordOAuthClient",
    "OAuthClient",
    "Session",
    "load_next_token",
    "load_session_id",
    "manageable_guilds",
    "new_next_token",
    "new_session_id",
    "new_state",
    "sign_next_token",
    "sign_session_id",
    "state_is_valid",
    "trimmed_guilds",
]


@dataclass(slots=True)
class Session:
    user_id: str
    name: str
    avatar: str | None = None
    guilds: list[dict[str, Any]] = field(default_factory=list)
    dev: bool = False
    access_token: str | None = None
    issued_at: int = 0
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    # DB の `web_sessions.session_id`（ギルド一覧の更新に使う。Cookie には出さない）。
    session_id: str = ""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_session_id() -> str:
    """推測できないセッション ID（Cookie に入る短い文字列）。"""
    return secrets.token_urlsafe(32)


def sign_session_id(session_id: str, secret: str) -> str:
    """`session_id` を HMAC-SHA256 で署名した Cookie 値にする（約 90 バイト）。"""
    signature = hmac.new(secret.encode("utf-8"), session_id.encode("ascii"), hashlib.sha256).digest()
    return f"{SESSION_COOKIE_PREFIX}.{session_id}.{_b64encode(signature)}"


def load_session_id(value: str | None, secret: str) -> str | None:
    """Cookie 値を検証して `session_id` を返す（改ざん・旧形式・空は `None`）。"""
    if not value or not secret:
        return None
    parts = value.split(".")
    if len(parts) != 3 or parts[0] != SESSION_COOKIE_PREFIX:
        return None
    _, session_id, signature = parts
    if not session_id or not signature:
        return None
    # 正規の session_id は ASCII なので utf-8 でも同じバイト列になる。
    # 壊れた Cookie の非 ASCII を ascii 変換で例外にしないためにも utf-8 で計算する。
    expected = _b64encode(hmac.new(secret.encode("utf-8"), session_id.encode("utf-8"), hashlib.sha256).digest())
    # 署名側は Cookie の文字列そのままなので、非 ASCII を含むと str 同士の
    # compare_digest が TypeError になる。state_is_valid と同じく bytes で比較する。
    if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
        return None
    return session_id


def new_state() -> str:
    return secrets.token_urlsafe(24)


def state_is_valid(cookie_value: str | None, query_value: str | None) -> bool:
    if not cookie_value or not query_value:
        return False
    # 非 ASCII の値でも例外にしない（compare_digest は str 同士で非 ASCII を受け付けない）。
    return hmac.compare_digest(str(cookie_value).encode("utf-8"), str(query_value).encode("utf-8"))


def safe_next(value: str | None) -> str:
    """ログイン後の戻り先を安全な相対パスに正規化する（外部 URL・プロトコル相対を拒否）。"""
    if not value:
        return "/"
    text = str(value).strip()
    # Cookie は `/` を含む値を自動で引用符で囲むため、保存された引用符を外す。
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    decoded = unquote(text)
    if not decoded.startswith("/") or decoded.startswith("//") or "\\" in decoded:
        return "/"
    if any(ord(char) < 0x20 for char in decoded):
        return "/"
    # 検証だけデコード済みの値で行い、返すのは元の文字列にする。
    # ここでデコードした値を返すと、Cookie・login の next・callback で二重デコードされ、
    # クエリの `%26` が `&` になって壊れる。
    return text


def new_next_token() -> str:
    """ログイン前の戻り先をサーバー側で引くための、推測できないトークン。"""
    return secrets.token_urlsafe(24)


def sign_next_token(token: str, secret: str) -> str:
    """サーバーが発行した戻り先トークンを署名し、Cookie の改ざんを検知できる値にする。"""
    signature = hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).digest()
    return f"{NEXT_COOKIE_PREFIX}.{token}.{_b64encode(signature)}"


def load_next_token(value: str | None, secret: str) -> str | None:
    """署名を検証した戻り先トークンを返す。未署名・改ざん・旧形式の値は拒否する。"""
    if not value or not secret:
        return None
    text = str(value).strip()
    # Cookie は引用符で囲まれることがあるため、付いていれば外す。
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != NEXT_COOKIE_PREFIX:
        return None
    _, token, signature = parts
    if not token or not signature:
        return None
    # 署名側は Cookie の文字列そのままなので、非 ASCII を含むと str 同士の
    # compare_digest が TypeError になる。state_is_valid と同じく bytes で比較する。
    expected = _b64encode(hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).digest())
    if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
        return None
    return token


def manageable_guilds(guilds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`ADMINISTRATOR` または `MANAGE_GUILD`（またはオーナー）のギルドだけを残す。"""
    result: list[dict[str, Any]] = []
    for guild in guilds:
        if not isinstance(guild, dict):
            continue
        if guild.get("owner"):
            result.append(guild)
            continue
        try:
            permissions = int(guild.get("permissions", 0))
        except (TypeError, ValueError):
            continue
        if permissions & (ADMINISTRATOR | MANAGE_GUILD):
            result.append(guild)
    return result


def trimmed_guilds(guilds: list[dict[str, Any]], *, limit: int = 50, max_bytes: int = 3000) -> list[dict[str, Any]]:
    """Cookie を膨らませないよう、ID・名前・アイコンだけを上限件数・上限サイズまで持つ。

    ブラウザの Cookie 上限（約 4KB）を超えると保存されずログインできないため、
    エンコード後のサイズでも打ち切る。
    """
    trimmed: list[dict[str, Any]] = []
    for guild in guilds[:limit]:
        try:
            permissions = str(int(guild.get("permissions", 0) or 0))
        except (TypeError, ValueError):
            permissions = "0"
        candidate = {
            "id": str(guild.get("id", "")),
            "name": str(guild.get("name", ""))[:100] or "名称不明のサーバー",
            "icon": guild.get("icon"),
            # ロール系設定の変更可否判定に使う（ADMINISTRATOR / MANAGE_GUILD / MANAGE_ROLES）。
            "permissions": permissions,
            "owner": bool(guild.get("owner")),
        }
        trial = [*trimmed, candidate]
        if len(json.dumps(trial, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > max_bytes:
            break
        trimmed.append(candidate)
    return trimmed


class OAuthClient(Protocol):
    """Discord OAuth2 の最小クライアント（テストでは差し替える）。"""

    def authorize_url(self, state: str) -> str: ...

    async def exchange_code(self, code: str) -> str: ...

    async def fetch_user(self, access_token: str) -> dict[str, Any]: ...

    async def fetch_guilds(self, access_token: str) -> list[dict[str, Any]]: ...


class DiscordOAuthClient:
    """`httpx` で Discord OAuth2 / users/@me/guilds を叩く既定実装。"""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        api_base: str = DISCORD_API,
        timeout: float = 10.0,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout

    def authorize_url(self, state: str) -> str:
        query = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "scope": "identify guilds",
                "state": state,
                "prompt": "consent",
            }
        )
        return f"{DISCORD_AUTHORIZE}?{query}"

    async def _token_request(self, data: dict[str, str]) -> str:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.api_base}/oauth2/token",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        response.raise_for_status()
        payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("アクセストークンを取得できませんでした。")
        return str(token)

    async def exchange_code(self, code: str) -> str:
        return await self._token_request(
            {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
            }
        )

    async def _get(self, path: str, access_token: str) -> Any:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{self.api_base}{path}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        response.raise_for_status()
        return response.json()

    async def fetch_user(self, access_token: str) -> dict[str, Any]:
        payload = await self._get("/users/@me", access_token)
        return payload if isinstance(payload, dict) else {}

    async def fetch_guilds(self, access_token: str) -> list[dict[str, Any]]:
        payload = await self._get("/users/@me/guilds", access_token)
        return payload if isinstance(payload, list) else []
