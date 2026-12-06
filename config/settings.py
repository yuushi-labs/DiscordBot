"""環境変数から設定を読み込む。import 時には読まず、エントリポイントから明示的に呼ぶ。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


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
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_redirect_uri: str = ""
    session_secret: str = ""
    dashboard_dev_token: str = ""


def load_settings() -> Settings:
    """`.env` と環境変数から設定を組み立てる（テストを壊さないよう import 時には呼ばない）。"""
    load_dotenv()
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN が未設定です。.env か環境変数で渡してください。")

    guild_id = os.environ.get("DEV_GUILD_ID", "").strip()
    port = os.environ.get("WEB_PORT", "8080").strip()
    return Settings(
        token=token,
        db_path=Path(os.environ.get("DB_PATH", "data/discordbot.db")),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        dev_guild_id=int(guild_id) if guild_id.isdigit() else None,
        web_enabled=_env_bool("WEB_ENABLED", True),
        web_host=os.environ.get("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        web_port=int(port) if port.isdigit() else 8080,
        discord_client_id=os.environ.get("DISCORD_CLIENT_ID", "").strip(),
        discord_client_secret=os.environ.get("DISCORD_CLIENT_SECRET", "").strip(),
        discord_redirect_uri=os.environ.get("DISCORD_REDIRECT_URI", "").strip(),
        session_secret=os.environ.get("SESSION_SECRET", "").strip(),
        dashboard_dev_token=os.environ.get("DASHBOARD_DEV_TOKEN", "").strip(),
    )
