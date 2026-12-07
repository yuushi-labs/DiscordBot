"""Discord OAuth2 ログインと署名付きセッション Cookie。

- 本番の既定は Discord OAuth2（`/auth/login` → 認可 → `/auth/callback`）。
- `DASHBOARD_DEV_TOKEN` を明示的に設定したときだけ、ローカル確認用の
  トークンログイン（`/auth/dev`）を有効にする（既定は無効）。
- 秘密情報（`DISCORD_CLIENT_SECRET` / `DISCORD_TOKEN`）は画面・API に出さない。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx

DISCORD_API = "https://discord.com/api/v10"
DISCORD_AUTHORIZE = "https://discord.com/oauth2/authorize"
ADMINISTRATOR = 0x8
MANAGE_GUILD = 0x20
SESSION_TTL_SECONDS = 60 * 60 * 12
STATE_TTL_SECONDS = 60 * 10
COOKIE_NAME = "pickle_dashboard"
STATE_COOKIE_NAME = "pickle_oauth_state"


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

    def guild(self, guild_id: int) -> dict[str, Any] | None:
        for guild in self.guilds:
            try:
                if int(guild["id"]) == int(guild_id):
                    return guild
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def can_manage(self, guild_id: int) -> bool:
        return self.guild(guild_id) is not None

    def to_payload(self) -> dict[str, Any]:
        return {
            "sub": self.user_id,
            "name": self.name,
            "avatar": self.avatar,
            "guilds": self.guilds,
            "dev": self.dev,
            "at": self.access_token,
            "csrf": self.csrf,
            "iat": self.issued_at or int(time.time()),
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
        }


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def sign_session(session: Session, secret: str) -> str:
    """セッションを JSON → HMAC-SHA256 署名付きの 1 つの Cookie 値にする。"""
    body = json.dumps(session.to_payload(), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    encoded = _b64encode(body)
    signature = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded}.{_b64encode(signature)}"


def load_session(value: str | None, secret: str) -> Session | None:
    """Cookie 値を検証して `Session` に戻す（改ざん・期限切れは `None`）。"""
    if not value or "." not in value:
        return None
    encoded, signature = value.rsplit(".", 1)
    expected = _b64encode(hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        payload = json.loads(_b64decode(encoded))
    except (ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        expires = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return None
    if expires < int(time.time()):
        return None
    guilds = payload.get("guilds")
    return Session(
        user_id=str(payload.get("sub", "")),
        name=str(payload.get("name", "")),
        avatar=payload.get("avatar"),
        guilds=[guild for guild in guilds if isinstance(guild, dict)] if isinstance(guilds, list) else [],
        dev=bool(payload.get("dev")),
        access_token=str(payload["at"]) if payload.get("at") else None,
        issued_at=int(payload.get("iat", 0) or 0),
        csrf=str(payload.get("csrf", "")),
    )


def new_state() -> str:
    return secrets.token_urlsafe(24)


def state_is_valid(cookie_value: str | None, query_value: str | None) -> bool:
    if not cookie_value or not query_value:
        return False
    # 非 ASCII の値でも例外にしない（compare_digest は str 同士で非 ASCII を受け付けない）。
    return hmac.compare_digest(str(cookie_value).encode("utf-8"), str(query_value).encode("utf-8"))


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
        candidate = {
            "id": str(guild.get("id", "")),
            "name": str(guild.get("name", ""))[:100] or "名称不明のサーバー",
            "icon": guild.get("icon"),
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
