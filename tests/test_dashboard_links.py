from __future__ import annotations

from pathlib import Path

import discord

from cogs.info import dashboard_embed, dashboard_public_url, dashboard_view
from config.settings import Settings, derive_dashboard_url


def test_derive_prefers_public_url():
    assert derive_dashboard_url(public_url="https://bot.tkit.fyi", redirect_uri="", host="127.0.0.1", port=8080) == (
        "https://bot.tkit.fyi"
    )


def test_derive_strips_path_and_query():
    assert (
        derive_dashboard_url(public_url="https://bot.tkit.fyi/dashboard?x=1", host="127.0.0.1", port=8080)
        == "https://bot.tkit.fyi"
    )


def test_derive_uses_redirect_uri_origin():
    assert (
        derive_dashboard_url(redirect_uri="http://raspi.local:8080/auth/callback", host="127.0.0.1", port=8080)
        == "http://raspi.local:8080"
    )


def test_derive_falls_back_to_host_and_port():
    assert derive_dashboard_url(host="127.0.0.1", port=8080) == "http://127.0.0.1:8080"


def test_derive_wraps_ipv6_literal():
    assert derive_dashboard_url(host="::1", port=8080) == "http://[::1]:8080"


def test_derive_ignores_ports_for_default_scheme():
    assert derive_dashboard_url(host="bot.example.com", port=443) == "https://bot.example.com"
    assert derive_dashboard_url(host="bot.example.com", port=80) == "http://bot.example.com"


def test_derive_ignores_unusable_values():
    # スキーム無しのホスト名は https として解釈する。
    assert derive_dashboard_url(public_url="bot.tkit.fyi") == "https://bot.tkit.fyi"
    # 壊れた値は次の候補へフォールバックする。
    assert (
        derive_dashboard_url(public_url="::::", redirect_uri="https://bot.tkit.fyi/auth/callback")
        == "https://bot.tkit.fyi"
    )


def test_settings_dashboard_url_and_public_flag(tmp_path: Path):
    settings = Settings(token="t", db_path=tmp_path / "x.db", discord_redirect_uri="https://bot.tkit.fyi/auth/callback")
    assert settings.dashboard_url == "https://bot.tkit.fyi"
    assert settings.dashboard_url_is_public is True

    local = Settings(token="t", db_path=tmp_path / "x.db")
    assert local.dashboard_url == "http://127.0.0.1:8080"
    assert local.dashboard_url_is_public is False


def test_dashboard_public_url_without_settings():
    url, public = dashboard_public_url(None)
    assert url.startswith("http://")
    assert public is False


def test_dashboard_public_url_uses_settings_values(tmp_path: Path):
    settings = Settings(token="t", db_path=tmp_path / "x.db", web_public_url="https://bot.tkit.fyi")
    url, public = dashboard_public_url(settings)
    assert url == "https://bot.tkit.fyi"
    assert public is True


def test_dashboard_embed_explains_admin_and_member_use():
    embed = dashboard_embed("https://bot.tkit.fyi", public=True)
    text = "\n".join(f"{(field.name or '')} {(field.value or '')}" for field in embed.fields)
    assert embed.description == "ブラウザから開く管理画面です: https://bot.tkit.fyi"
    assert "サーバー管理者" in text
    assert "一般メンバー" in text
    assert "/setup" in text


def test_dashboard_embed_marks_local_only_url():
    embed = dashboard_embed("http://127.0.0.1:8080", public=False)
    assert "公開 URL が未設定" in (embed.description or "")


def test_dashboard_view_has_link_button():
    view = dashboard_view("https://bot.tkit.fyi")
    buttons = [child for child in view.children if isinstance(child, discord.ui.Button)]
    assert len(buttons) == 1
    assert buttons[0].style is discord.ButtonStyle.link
    assert buttons[0].url == "https://bot.tkit.fyi"


def test_dashboard_command_is_hybrid(bot):
    from discord.ext import commands

    command = bot.get_command("dashboard")
    assert isinstance(command, commands.HybridCommand)
    assert command.description
