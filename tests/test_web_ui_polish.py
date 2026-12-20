"""Web UI 総仕上げ（Moriq ダッシュボード全 19 件の UI 修正）の回帰テスト。

優先度：高〜低のうち、見た目ではなく機械的に固定できるもの（表のカード化・データラベル、
favicon 配信、統計・レーダーの日本語ラベル、`hidden` 属性の CSS、未導入サーバーの
開閉、未保存ガードの共通ダイアログなど）を確認する。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from services import defense_radar_network as radar_network
from services import detections as detection_service
from services import moderation
from services.database import Database
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "web" / "templates"
STATIC = ROOT / "web" / "static"


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _with_db(path: Path, callback):
    async def run():
        database = Database(path)
        await database.connect()
        try:
            return await callback(database)
        finally:
            await database.close()

    return asyncio.run(run())


# --------------------------------------------------------------------------- # 12. favicon


def test_favicon_files_exist() -> None:
    for name in ("favicon.ico", "favicon.png", "apple-touch-icon.png"):
        path = STATIC / name
        assert path.exists(), name
        assert path.stat().st_size > 0, name


def test_favicon_route_returns_icon_and_pages_link_icons(seeded) -> None:  # noqa: F811
    with TestClient(_app(seeded)) as client:
        response = client.get("/favicon.ico")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/x-icon"
        assert response.content[:4] == b"\x00\x00\x01\x00"
        png = client.get("/static/favicon.png")
        assert png.status_code == 200
        assert png.headers["content-type"] == "image/png"
        apple = client.get("/static/apple-touch-icon.png")
        assert apple.status_code == 200
        assert apple.headers["content-type"] == "image/png"
        login(client)
        page = client.get("/")
        assert 'href="/static/favicon.ico"' in page.text
        assert 'type="image/png" href="/static/favicon.png"' in page.text
        assert 'href="/static/apple-touch-icon.png"' in page.text
        login_required = client.get("/guilds/200/settings")
        assert login_required.status_code == 403
    with TestClient(_app(seeded)) as anonymous:
        login_page = anonymous.get("/login")
        assert login_page.status_code == 200
        assert 'href="/static/favicon.ico"' in login_page.text
        assert 'href="/static/favicon.png"' in login_page.text
        assert 'href="/static/apple-touch-icon.png"' in login_page.text


# --------------------------------------------------------------------------- # 1〜3. 表のカード化


def test_tables_use_card_layout_with_data_labels() -> None:
    suggestions = (TEMPLATES / "suggestions.html").read_text(encoding="utf-8")
    assert '<table class="table table-cards">' in suggestions
    for label in ("#", "内容", "投票", "状態・運営メモ"):
        assert f'data-label="{label}"' in suggestions, label
    assert 'class="button button-primary">設定を保存</button>' in suggestions
    assert 'class="inline-form filter-form"' in suggestions

    radar = (TEMPLATES / "radar.html").read_text(encoding="utf-8")
    assert '<table class="table table-wide">' not in radar
    for label in ("日時", "操作", "カテゴリ", "重大度", "状態", "期限", "シグナル", "申立者", "詳細"):
        assert f'data-label="{label}"' in radar, label
    assert '<table class="table table-wide table-cards">' in radar

    warn = (TEMPLATES / "warn.html").read_text(encoding="utf-8")
    assert '<table class="table table-wide table-cards">' in warn
    for label in ("日時", "対象", "しきい値", "処置", "結果", "理由"):
        assert f'data-label="{label}"' in warn, label

    antiraid = (TEMPLATES / "antiraid.html").read_text(encoding="utf-8")
    assert '<table class="table table-mid table-cards">' in antiraid
    assert '<table class="table table-wide table-cards">' in antiraid
    for label in ("許可している Bot", "日時", "種別", "対象", "チャンネル", "お試し", "内容"):
        assert f'data-label="{label}"' in antiraid, label


# --------------------------------------------------------------------------- # 4・5. ホーム


def test_hidden_attribute_css_and_uninstalled_toggle_fix() -> None:
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "[hidden] { display: none !important; }" in css
    ui = (STATIC / "ui.js").read_text(encoding="utf-8")
    # 未導入の折りたたみを開いたとき、中のカードがモード（導入済み）で隠れたままにならない。
    assert 'uninstalled.addEventListener("toggle"' in ui
    assert "inUninstalled || !!needle" in ui


def test_home_keeps_search_clear_button_hidden_and_brand_shortens(seeded) -> None:  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get("/")
        assert page.status_code == 200
        assert "data-guild-filter-clear hidden" in page.text
        assert '<span class="brand-suffix"> ダッシュボード</span>' in page.text
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        assert ".brand-suffix { display: none; }" in css


# --------------------------------------------------------------------------- # 6・9・11・15・16・18. CSS / マークアップ


def test_mobile_polish_styles_and_markup_are_present(seeded) -> None:  # noqa: F811
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    # 18. トップバーは不透明（スクロール時に本文が透けない）。
    assert "--topbar-bg: #fffdf9;" in css
    assert "--dark-topbar-bg: #17140f;" in css
    # 9. モバイルの保存バーは補足文を隠し、背景を不透明にする。
    assert ".sticky-actions .muted.small { display: none; }" in css
    assert "background: var(--bg);" in css
    # 11. アカウント開閉メニューに開閉インジケータ。
    assert '.nav-account-menu > summary::after { content: "▸"' in css
    assert 'details.nav-account-menu[open] > .nav-account-summary::after { content: "▾"; }' in css
    # 15. 44px タップ領域（? ポップオーバー・ピッカー・表の中のチェックボックス）。
    assert "details.term-tip > summary.term-tip-hit" in css
    assert ".cell-check {" in css

    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "server-switcher-hint" in base
    settings_page_html = (TEMPLATES / "settings.html").read_text(encoding="utf-8")
    assert 'summary class="term-tip-hit"' in settings_page_html
    radar_html = (TEMPLATES / "radar.html").read_text(encoding="utf-8")
    assert '<label class="cell-check"><input type="checkbox" name="signal_' in radar_html

    with TestClient(_app(seeded)) as client:
        login(client)
        settings_page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert settings_page.status_code == 200
        assert 'class="term-tip-hit"' in settings_page.text
        radar_page = client.get(f"/guilds/{GOOD_GUILD}/radar")
        assert radar_page.status_code == 200
        assert "server-switcher-hint" in radar_page.text
        assert "切替（3件）" in radar_page.text


# --------------------------------------------------------------------------- # 7・10. 警告ルール・レーダーの折りたたみ


def test_warn_rule_summary_has_single_title_and_radar_uses_details() -> None:
    warn = (TEMPLATES / "warn.html").read_text(encoding="utf-8")
    assert '<span class="rule-summary-title">' in warn
    # 展開時に本文側の見出しで同じタイトルを二重表示しない。
    assert "{{ rule.id }} {{ '🟢 ON' if rule.enabled else '⚪ OFF' }} — {{ rule.label }}</h2>" not in warn
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".rule-card > .rule-summary::before { content: none; }" in css
    assert ".rule-summary-title::before" in css

    radar = (TEMPLATES / "radar.html").read_text(encoding="utf-8")
    # 長い上級セクションは折りたたみ（展開すれば従来どおりフォーム送信できる）。
    assert '<details class="card">\n  <summary class="card-summary">安全側の原則（第 1 弾）</summary>' in radar
    assert "<summary>上級設定：シグナル別の重み・カテゴリ上限</summary>" in radar
    assert "<summary>確信度バンド（低 / 中 / 高）のしきい値と動作</summary>" in radar
    assert '<summary class="card-summary">監査ログ（設定変更・キューの判断）</summary>' in radar
    assert '<details class="card" id="radar-network"' in radar
    assert "open_section == 'advanced'" in radar
    assert "open_section == 'network'" in radar
    assert 'id="radar-form"' in radar
    assert 'name="signal_{{ signal.key }}_weight"' in radar
    assert 'name="band_{{ band.band }}_threshold"' in radar
    # 共有ネットワークの保存ボタン直下に余白を設ける。
    assert 'class="stack form-block"' in radar
    assert '<h3 class="subhead">トライアル検証集計' in radar


# --------------------------------------------------------------------------- # 8. ログの絞り込み


def test_logs_filter_groups_are_wrapped(seeded) -> None:  # noqa: F811
    logs = (TEMPLATES / "logs.html").read_text(encoding="utf-8")
    assert '<div class="log-filter-groups">' in logs
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".log-filter-groups {" in css
    assert "border-radius: 14px;" in css
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/logs")
        assert page.status_code == 200
        assert "log-filter-groups" in page.text


# --------------------------------------------------------------------------- # 13. 統計の日本語ラベル


def test_analytics_shows_japanese_labels_for_actions_and_rules(seeded) -> None:  # noqa: F811
    async def add(db: Database) -> None:
        await detection_service.record(
            db, guild_id=GOOD_GUILD, user_id=78, rule="cross_spam", heat=5.0, action="log_only", dry_run=False
        )
        await detection_service.record(
            db, guild_id=GOOD_GUILD, user_id=79, rule="mass_mention", heat=5.0, action="delete", dry_run=False
        )
        await moderation.record(db, guild_id=GOOD_GUILD, user_id=78, moderator_id=1, action="timeout", reason="連投")
        await moderation.record(db, guild_id=GOOD_GUILD, user_id=79, moderator_id=1, action="kick", reason="荒らし")

    _with_db(seeded, add)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/analytics?days=30")
    assert page.status_code == 200
    html = page.text
    for label in ("クロス投稿", "大量メンション", "連投", "タイムアウト", "キック", "警告"):
        assert label in html, label
    for raw in ("cross_spam", "mass_mention", "timeout", "kick"):
        assert f'<span class="bar-label">{raw}</span>' not in html, raw


# --------------------------------------------------------------------------- # 14. レーダー共有ネットワークの日本語ラベル


def test_radar_network_shows_japanese_labels(seeded) -> None:  # noqa: F811
    async def seed(db: Database) -> None:
        await radar_network.update_settings(db, GOOD_GUILD, actor_id=1, subscribe_enabled=True, publish_enabled=True)
        spam = await radar_network.publish_signal(
            db,
            GOOD_GUILD,
            501,
            actor_id=1,
            category=radar_network.CATEGORY_SPAM_BURST,
            severity=2,
        )
        await radar_network.publish_signal(
            db,
            GOOD_GUILD,
            502,
            actor_id=1,
            category=radar_network.CATEGORY_RAID_JOIN,
            severity=1,
        )
        await radar_network.submit_appeal(
            db, spam.id, submitted_by=501, reason="誤検知だと思います", guild_id=GOOD_GUILD
        )

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/radar")
    assert page.status_code == 200
    html = page.text
    for label in (
        "連投スパム",
        "参加急増（レイド）",
        "異議申立て中",
        "保留（審査中）",
        "共有ネットワーク設定の変更",
        "シグナル発信",
        "異議申立て",
    ):
        assert label in html, label
    for raw in ("spam_burst", "raid_join"):
        assert f"<code>{raw}</code>" not in html, raw
    # 状態・異議の状態も内部キーではなく日本語で表示する（title には内部キーを残す）。
    assert 'title="内部キー: disputed">異議申立て中</td>' in html
    assert 'title="内部キー: pending">保留（審査中）</td>' in html


# --------------------------------------------------------------------------- # 19. 未保存ガードの共通ダイアログ


def test_unsaved_leave_uses_shared_confirm_dialog() -> None:
    forms = (STATIC / "forms.js").read_text(encoding="utf-8")
    nav = (STATIC / "nav.js").read_text(encoding="utf-8")
    assert "window.__moriqConfirm = function" in forms
    assert "__moriqConfirm" in nav
    assert "window.confirm(" not in nav
