"""Web ダッシュボードの設定（環境変数と `config.settings.Settings` の橋渡し）。"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from pathlib import Path

from config.settings import Settings

logger = logging.getLogger(__name__)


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

    @property
    def oauth_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)

    @property
    def dev_enabled(self) -> bool:
        """開発用トークンログインが有効か（既定は無効）。"""
        return bool(self.dev_token)

    def resolved_session_secret(self) -> str:
        """セッション署名鍵。未設定なら起動ごとのランダム鍵を作る（再起動でログアウトされる）。"""
        if self.session_secret:
            return self.session_secret
        logger.warning(
            "SESSION_SECRET が未設定です。起動ごとの一時的な鍵を使います（再起動するとログインし直しになります）。"
        )
        return secrets.token_urlsafe(48)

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
    )
