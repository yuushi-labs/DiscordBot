"""環境変数から設定を読み込む。import 時には読まず、エントリポイントから明示的に呼ぶ。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    db_path: Path
    log_level: str = "INFO"
    dev_guild_id: int | None = None


def load_settings() -> Settings:
    """`.env` と環境変数から設定を組み立てる（テストを壊さないよう import 時には呼ばない）。"""
    load_dotenv()
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN が未設定です。.env か環境変数で渡してください。")

    guild_id = os.environ.get("DEV_GUILD_ID", "").strip()
    return Settings(
        token=token,
        db_path=Path(os.environ.get("DB_PATH", "data/discordbot.db")),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        dev_guild_id=int(guild_id) if guild_id.isdigit() else None,
    )
