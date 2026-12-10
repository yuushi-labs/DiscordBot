"""Web ダッシュボードの設定（環境変数と `config.settings.Settings` の橋渡し）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from config.settings import Settings, derive_dashboard_url

# 開発用トークンの最低長（短い値は総当たりで破られ得る）。
MIN_DEV_TOKEN_LENGTH = 16
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


@dataclass(frozen=True, slots=True)
class WebSettings:
    """ダッシュボード単体の設定。テストからは直接組み立てられる。"""

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8080
    db_path: Path = Path("data/discordbot.db")
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    session_secret: str = ""
    dev_token: str = ""
    # リバースプロキシ配下の公開 URL（例: https://bot.tkit.fyi）。
    public_url: str = ""
    # `X-Forwarded-*` を信頼する接続元（uvicorn に渡す）。
    forwarded_allow_ips: str = "127.0.0.1,::1"
    # 非ループバック（公開 URL 配下）でも開発用ログインを許可する明示フラグ。
    dev_token_allow_remote: bool = False

    @property
    def oauth_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)

    @property
    def dev_token_too_short(self) -> bool:
        return bool(self.dev_token) and len(self.dev_token) < MIN_DEV_TOKEN_LENGTH

    @property
    def listening_on_loopback(self) -> bool:
        return self.host.strip() in _LOOPBACK_HOSTS

    @property
    def public_origin_configured(self) -> bool:
        """公開 URL として扱う値（`WEB_PUBLIC_URL` / `DISCORD_REDIRECT_URI`）があるか。"""
        if self.public_url.strip():
            return True
        host = urlparse(self.redirect_uri.strip()).hostname or ""
        return bool(host) and host not in _LOOPBACK_HOSTS

    @property
    def dev_enabled(self) -> bool:
        """開発用トークンログインが有効か（既定は無効）。

        - トークン未設定 → 無効
        - 16 文字未満の弱いトークン → 無効
        - 非ループバックで待ち受け・公開 URL 配下 → 明示フラグ
          （`DASHBOARD_DEV_TOKEN_ALLOW_REMOTE=1`）が無ければ無効
        """
        if not self.dev_token or self.dev_token_too_short:
            return False
        remote = not self.listening_on_loopback or self.public_origin_configured
        return not remote or self.dev_token_allow_remote

    def public_base_url(self) -> str:
        """ブラウザから見た公開 URL（オリジンのみ）。

        `WEB_PUBLIC_URL` → `DISCORD_REDIRECT_URI` のオリジン → `http://{host}:{port}` の順で決める。
        Cookie の `Secure` 属性はリクエストのスキームではなくこの値から決める（プロキシ配下でも
        ブラウザ側の実際のスキームと一致させるため）。
        """
        return derive_dashboard_url(
            public_url=self.public_url,
            redirect_uri=self.redirect_uri,
            host=self.host,
            port=self.port,
        )

    def public_is_https(self) -> bool:
        """公開 URL が https か（`Secure` Cookie を付けてよいか）。"""
        return urlparse(self.public_base_url()).scheme == "https"

    @classmethod
    def from_settings(cls, settings: Settings) -> WebSettings:
        return cls(
            enabled=settings.web_enabled,
            host=settings.web_host,
            port=settings.web_port,
            db_path=settings.db_path,
            client_id=settings.discord_client_id,
            client_secret=settings.discord_client_secret,
            redirect_uri=settings.discord_redirect_uri,
            session_secret=settings.session_secret,
            dev_token=settings.dashboard_dev_token,
            public_url=settings.web_public_url,
            forwarded_allow_ips=settings.web_forwarded_allow_ips,
            dev_token_allow_remote=os.environ.get("DASHBOARD_DEV_TOKEN_ALLOW_REMOTE", "").strip().lower()
            in {"1", "true", "yes", "on"},
        )


def load_web_settings() -> WebSettings:
    """環境変数から Web 設定だけを読む（単体起動は `uvicorn web.app:create_app --factory`）。"""
    import os

    port = os.environ.get("WEB_PORT", "8080").strip()
    return WebSettings(
        enabled=os.environ.get("WEB_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"},
        host=os.environ.get("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=int(port) if port.isdigit() else 8080,
        db_path=Path(os.environ.get("DB_PATH", "data/discordbot.db")),
        client_id=os.environ.get("DISCORD_CLIENT_ID", "").strip(),
        client_secret=os.environ.get("DISCORD_CLIENT_SECRET", "").strip(),
        redirect_uri=os.environ.get("DISCORD_REDIRECT_URI", "").strip(),
        session_secret=os.environ.get("SESSION_SECRET", "").strip(),
        dev_token=os.environ.get("DASHBOARD_DEV_TOKEN", "").strip(),
        public_url=os.environ.get("WEB_PUBLIC_URL", "").strip(),
        forwarded_allow_ips=os.environ.get("WEB_FORWARDED_ALLOW_IPS", "127.0.0.1,::1").strip() or "127.0.0.1,::1",
        dev_token_allow_remote=os.environ.get("DASHBOARD_DEV_TOKEN_ALLOW_REMOTE", "").strip().lower()
        in {"1", "true", "yes", "on"},
    )
