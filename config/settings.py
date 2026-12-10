"""環境変数から設定を読み込む。import 時には読まず、エントリポイントから明示的に呼ぶ。"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _origin(value: str) -> str | None:
    """URL（またはホスト名）から `scheme://host[:port]` だけを取り出す。

    `https://user:pass@host/` のように資格情報が含まれていても、
    画面・ログに出さないよう userinfo は落とす。
    """
    text = (value or "").strip()
    if not text:
        return None
    parsed = urlparse(text if "://" in text else f"https://{text}")
    if not parsed.scheme or parsed.scheme not in {"http", "https"}:
        return None
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname:
        return None
    host_text = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
    if port is not None:
        host_text = f"{host_text}:{port}"
    return f"{parsed.scheme}://{host_text}"


def derive_dashboard_url(
    *,
    public_url: str = "",
    redirect_uri: str = "",
    host: str = "127.0.0.1",
    port: int = 8080,
) -> str:
    """公開ダッシュボードの URL を、設定されている値から安全に導出する。

    優先順位:
    1. `WEB_PUBLIC_URL`（リバースプロキシ配下の公開 URL。例: `https://bot.tkit.fyi`）
    2. `DISCORD_REDIRECT_URI` のオリジン部分（例: `https://bot.tkit.fyi/auth/callback` → `https://bot.tkit.fyi`）
    3. `http://{WEB_HOST}:{WEB_PORT}`（ローカル確認用）

    パスやクエリは落としてオリジンだけを返す（`/auth/callback` をそのまま案内しない）。
    """
    for candidate in (public_url, redirect_uri):
        origin = _origin(candidate)
        if origin is not None:
            return origin
    host_text = (host or "").strip() or "127.0.0.1"
    # IPv6 のリテラルは角かっこで囲む（`::1` → `[::1]`）。
    if ":" in host_text and not host_text.startswith("["):
        host_text = f"[{host_text}]"
    if port in (80, 443):
        return f"{'https' if port == 443 else 'http'}://{host_text}"
    return f"http://{host_text}:{port}"


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    db_path: Path
    log_level: str = "INFO"
    dev_guild_id: int | None = None
    # --- Web ダッシュボード（`python main.py` で Bot と同時に起動する） ---
    web_enabled: bool = True
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    # リバースプロキシ配下の公開 URL（例: https://bot.tkit.fyi）。`/dashboard` の案内と Cookie 属性に使う。
    web_public_url: str = ""
    # X-Forwarded-* を信頼する接続元（Cloudflare Tunnel は ::1 から来ることがある）。
    web_forwarded_allow_ips: str = "127.0.0.1,::1"
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_redirect_uri: str = ""
    session_secret: str = ""
    dashboard_dev_token: str = ""

    @property
    def dashboard_url(self) -> str:
        """公開ダッシュボードの URL（`/dashboard` コマンド・ログの案内に使う）。"""
        return derive_dashboard_url(
            public_url=self.web_public_url,
            redirect_uri=self.discord_redirect_uri,
            host=self.web_host,
            port=self.web_port,
        )

    @property
    def dashboard_url_is_public(self) -> bool:
        """`/dashboard` で案内してよい公開 URL か（ローカル待ち受けのままなら False）。"""
        return bool(_origin(self.web_public_url) or _origin(self.discord_redirect_uri))


def load_settings() -> Settings:
    """`.env` と環境変数から設定を組み立てる（テストを壊さないよう import 時には呼ばない）。"""
    load_dotenv()
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN が未設定です。.env か環境変数で渡してください。")

    guild_id = os.environ.get("DEV_GUILD_ID", "").strip()
    port = os.environ.get("WEB_PORT", "8080").strip()
    forwarded = os.environ.get("WEB_FORWARDED_ALLOW_IPS", "127.0.0.1,::1").strip() or "127.0.0.1,::1"
    public_url = os.environ.get("WEB_PUBLIC_URL", "").strip()
    if "@" in public_url:
        # 資格情報入りの URL を案内に使わない。
        logger.warning("WEB_PUBLIC_URL にユーザー情報が含まれています。オリジンだけを使います。")
    if forwarded == "*":
        logger.warning("WEB_FORWARDED_ALLOW_IPS=* は X-Forwarded-* を誰でも詐称できます。接続元を限定してください。")
    host = os.environ.get("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"
    if host not in {"127.0.0.1", "::1", "localhost"} and _env_bool("WEB_ENABLED", True):
        logger.warning("Web ダッシュボードを %s で待ち受けます。認証・TLS の設定を確認してください。", host)
    return Settings(
        token=token,
        db_path=Path(os.environ.get("DB_PATH", "data/discordbot.db")),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        dev_guild_id=int(guild_id) if guild_id.isdigit() else None,
        web_enabled=_env_bool("WEB_ENABLED", True),
        web_host=host,
        web_port=int(port) if port.isdigit() else 8080,
        web_public_url=public_url,
        web_forwarded_allow_ips=forwarded,
        discord_client_id=os.environ.get("DISCORD_CLIENT_ID", "").strip(),
        discord_client_secret=os.environ.get("DISCORD_CLIENT_SECRET", "").strip(),
        discord_redirect_uri=os.environ.get("DISCORD_REDIRECT_URI", "").strip(),
        session_secret=os.environ.get("SESSION_SECRET", "").strip(),
        dashboard_dev_token=os.environ.get("DASHBOARD_DEV_TOKEN", "").strip(),
    )
