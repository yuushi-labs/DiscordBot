from __future__ import annotations

from cogs.setup import DashboardView, dashboard_embed
from services.guild_settings import GuildSettings


def _labels(embed) -> str:
    return "\n".join(f"{field.name or ''}: {field.value or ''}" for field in embed.fields)


def test_dashboard_embed_shows_ephemeral_state_off():
    embed = dashboard_embed(GuildSettings(guild_id=1))
    assert "OFF" in _labels(embed)
    assert "一般コマンド" in _labels(embed)


def test_dashboard_embed_shows_ephemeral_state_on():
    embed = dashboard_embed(GuildSettings(guild_id=1, ephemeral_public_commands=True))
    assert "実行した人だけに表示" in _labels(embed)


def test_dashboard_has_ephemeral_toggle_button():
    view = DashboardView(bot=None)  # type: ignore[arg-type]
    ids = {child.custom_id for child in view.children if getattr(child, "custom_id", None)}
    assert "setup:dashboard:ephemeral" in ids
