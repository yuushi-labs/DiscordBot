"""Web ダッシュボードの概要カード導線・サーバー一覧メニュー・ナビ読込表示の改善テスト。

- 未導入サーバーのカードは招待ボタンだけを出し、設定・統計・ログへのリンクを出さない。
- 概要の KPI リンクはラベルに対応した画面・クエリ（`?days=7` など）へ飛ぶ。
- ハンバーガーメニューに「サーバー一覧」（概要への戻り導線）がある。
- nav.js は部分差し替え時にサーバー切替のリンクを今のセクションへ付け替え、
  読み込み中の表示（aria-busy・インジケータ）とタイムアウト時の通常遷移フォールバックを持つ。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    MANAGE_GUILD_ONLY,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "web" / "templates"
STATIC = ROOT / "web" / "static"


@pytest.fixture
def installed_bridge():
    bot_bridge.set_snapshot({"ready": True, "guilds": [{"id": GOOD_GUILD, "name": "管理サーバー"}], "latency_ms": 5})
    try:
        yield
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _cards(html: str) -> list[str]:
    return re.findall(r'<article class="card guild-card".*?</article>', html, re.S)


def test_uninvited_guild_card_shows_only_invite_button(seeded, installed_bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get("/")
    assert page.status_code == 200
    cards = _cards(page.text)
    installed = [card for card in cards if 'data-present="1"' in card]
    uninvited = [card for card in cards if 'data-present="0"' in card]
    assert len(installed) == 1 and uninvited
    for card in installed:
        assert f'href="/guilds/{GOOD_GUILD}/settings"' in card
        assert f'href="/guilds/{GOOD_GUILD}/analytics"' in card
        assert f'href="/guilds/{GOOD_GUILD}/logs"' in card
    for card in uninvited:
        # 招待ボタンだけを出し、押しても行き止まりになる設定・統計・ログ等へのリンクは出さない。
        assert "Bot をサーバーに招待する" in card
        assert "guild_id=" in card
        assert 'class="stat"' not in card
        assert 'class="actions"' not in card
        for section in ("settings", "analytics", "logs", "tickets", "setup"):
            assert f"/{section}" not in card, (section, card)


def test_overview_kpi_links_target_matching_views(seeded, installed_bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get("/")
        assert page.status_code == 200
        card = next(card for card in _cards(page.text) if 'data-present="1"' in card)
        pairs = re.findall(
            r'<a class="stat" href="([^"]+)">\s*<span class="stat-value">[^<]*</span>\s*'
            r'<span class="stat-label">([^<]+)</span>',
            card,
        )
        mapping = {label: href for href, label in pairs}
        assert mapping["7日間の検知"] == f"/guilds/{GOOD_GUILD}/analytics?days=7"
        assert mapping["7日間の処罰"] == f"/guilds/{GOOD_GUILD}/logs?mode=punishments&amp;days=7"
        assert mapping["対応中チケット"] == f"/guilds/{GOOD_GUILD}/tickets"

        # 飛び先の画面がクエリを受け付け、その条件を選択状態で表示する。
        analytics = client.get(mapping["7日間の検知"])
        assert analytics.status_code == 200
        assert (
            f'<a class="segment active" href="/guilds/{GOOD_GUILD}/analytics?days=7" aria-current="page">直近 7 日</a>'
            in analytics.text
        )

        logs = client.get(mapping["7日間の処罰"].replace("&amp;", "&"))
        assert logs.status_code == 200
        assert re.search(r'aria-current="page"\s*>処罰</a>', logs.text)
        assert re.search(r'aria-current="page"\s*>直近 7 日</a>', logs.text)

        tickets = client.get(mapping["対応中チケット"])
        assert tickets.status_code == 200
        assert "チケット" in tickets.text


def test_nav_menu_has_server_list_link_back_to_overview(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        overview = client.get("/")
        assert overview.status_code == 200
        assert re.search(r'<a class="active" href="/" aria-current="page">.*?サーバー一覧</a>', overview.text, re.S)

        guild_page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert guild_page.status_code == 200
        nav = re.search(
            r'<nav class="nav-drawer-links" aria-label="サーバー内のページ">(.*?)</nav>', guild_page.text, re.S
        )
        assert nav is not None
        link = re.search(
            r'<a class="[^"]*" href="/" aria-current="(page|false)">.*?サーバー一覧.*?</a>', nav.group(1), re.S
        )
        assert link is not None
        # サーバー内のページでは概要へのリンクは強調しない（強調は今のページだけ）。
        assert link.group(1) == "false"
        assert f'href="/guilds/{GOOD_GUILD}/settings"' in nav.group(1)


def test_nav_js_updates_server_switcher_and_shows_loading_feedback() -> None:
    nav_js = (STATIC / "nav.js").read_text(encoding="utf-8")
    # 部分差し替え後もサーバー切替が今のセクション（settings / analytics など）を保つ。
    assert ".server-list a[href]" in nav_js
    assert "updateServerSwitcher(pathname)" in nav_js
    # 読み込み中のフィードバック（aria-busy と画面のインジケータ）。
    assert 'setAttribute("aria-busy", "true")' in nav_js
    assert 'removeAttribute("aria-busy")' in nav_js
    assert "[data-nav-progress]" in nav_js
    # タイムアウトと通信エラーは通常の画面遷移へ戻す。
    assert "FETCH_TIMEOUT_MS" in nav_js
    assert "AbortController" in nav_js
    assert "window.location.href = url.href" in nav_js

    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "data-nav-progress" in base
    assert 'role="status"' in base
    assert 'aria-live="polite"' in base

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".nav-progress {" in css
    assert "main.nav-busy" in css
