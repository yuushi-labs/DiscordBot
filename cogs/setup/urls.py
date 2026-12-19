"""`/setup` から開く Web ダッシュボードの URL を解決する。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from config.settings import derive_dashboard_url

if TYPE_CHECKING:
    from main import DiscordBot


def dashboard_url(bot: DiscordBot | None) -> str:
    """`/setup` から開く Web ダッシュボードの URL（設定が無ければローカル既定）。"""
    configured = getattr(getattr(bot, "settings", None), "dashboard_url", None)
    if isinstance(configured, str) and configured:
        return configured
    return derive_dashboard_url()
