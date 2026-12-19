from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from cogs.setup import DashboardView, _get_or_create_session, _load_session, dashboard_embed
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


def test_dashboard_has_web_link_button():
    """`/setup` から Web ダッシュボードを開ける（リンクボタンは custom_id を持たない）。"""
    view = DashboardView(bot=None)  # type: ignore[arg-type]
    links = [child for child in view.children if getattr(child, "url", None)]
    assert any(getattr(child, "label", "") == "🌐 Web で開く" for child in links)


def test_dashboard_embed_shows_web_url_when_available():
    embed = dashboard_embed(GuildSettings(guild_id=1), dashboard_url="https://example.com/dashboard")
    assert "https://example.com/dashboard" in _labels(embed)


async def test_load_session_without_message_returns_none_instead_of_raising(bot):
    """`interaction.message` が無い Modal 送信経路でも例外にせず案内を返す。"""
    interaction = SimpleNamespace(
        message=None,
        guild=SimpleNamespace(id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    assert await _load_session(interaction, bot) is None
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "セッションが見つかりません" in embed.title
    assert await _get_or_create_session(interaction, bot) is None
