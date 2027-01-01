"""Web ダッシュボードのアクセシビリティ・UI 回帰テスト。

評価レポート（`docs/UI_UX_EVALUATION.md`）で指摘された次の点を機械的に固定する。

- 配色トークンのコントラスト（バッジ・未保存表示・入力欄の境界・フォーカスリング）
- スキップリンク・フォーカスリング・タップ領域（44px）
- 表のラップ・グラフの代替（読み上げ・表）
- 未定義 CSS クラスの再発防止（テンプレートで使うクラスは必ず定義する）
- 生のバッククォート・`aria-current` の引用符・用語の統一
- `web/README.md` / `SPEC.md` と 12 画面の同期
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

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
CSS = (STATIC / "style.css").read_text(encoding="utf-8")


def _token(name: str) -> str:
    match = re.search(r"^\s*" + re.escape(name) + r":\s*(#[0-9a-fA-F]{3,6})", CSS, re.M)
    assert match is not None, name
    return match.group(1)


def _luminance(color: str) -> float:
    color = color.lstrip("#")
    if len(color) == 3:
        color = "".join(channel * 2 for channel in color)
    channels = [int(color[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _ratio(foreground: str, background: str) -> float:
    high, low = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize(
    ("foreground", "background", "minimum"),
    [
        # 文字（4.5:1 以上）。
        ("--alert-warn-ink", "--badge-warn-bg", 4.5),
        ("--alert-warn-ink", "--bg", 4.5),
        ("--alert-ok-ink", "--alert-ok-bg", 4.5),
        ("--alert-error-ink", "--alert-error-bg", 4.5),
        ("--accent", "--bg", 4.5),
        # 非テキスト（3:1 以上）。
        ("--field-line", "--input-bg", 3.0),
        ("--line-strong", "--surface", 3.0),
        ("--dot-off", "--surface", 3.0),
    ],
)
def test_light_theme_contrast(foreground: str, background: str, minimum: float) -> None:
    assert _ratio(_token(foreground), _token(background)) >= minimum


@pytest.mark.parametrize(
    ("foreground", "background", "minimum"),
    [
        ("--dark-alert-warn-ink", "--dark-badge-warn-bg", 4.5),
        ("--dark-alert-warn-ink", "--dark-bg", 4.5),
        ("--dark-alert-ok-ink", "--dark-alert-ok-bg", 4.5),
        ("--dark-alert-error-ink", "--dark-alert-error-bg", 4.5),
        ("--dark-accent", "--dark-bg", 4.5),
        ("--dark-field-line", "--dark-input-bg", 3.0),
        # 入力欄以外の面（カード・ボタン）に対しても 3:1 以上。
        ("--dark-field-line", "--dark-surface", 3.0),
        ("--dark-line-strong", "--dark-surface", 3.0),
        ("--dark-dot-off", "--dark-surface", 3.0),
    ],
)
def test_dark_theme_contrast(foreground: str, background: str, minimum: float) -> None:
    assert _ratio(_token(foreground), _token(background)) >= minimum


def test_check_input_keeps_its_size_in_narrow_flex_rows() -> None:
    block = re.search(r"\.check input\s*\{([^}]*)\}", CSS)
    assert block is not None
    assert "flex: 0 0 auto" in block.group(1)


def test_login_help_keeps_headline_intact_and_explains_missing_servers() -> None:
    login_page = (TEMPLATES / "login.html").read_text(encoding="utf-8")
    # 320px で「ダ / ッシュボード」と語の途中で折れないようにする。
    assert '<span class="nowrap">ダッシュボード</span>' in login_page
    assert "サーバーが見つからない場合" in login_page
    for phrase in ("参加していない", "アカウント", "MANAGE_GUILD", "再読み込み", "ガイド"):
        assert phrase in login_page, phrase
    assert ".login-help {" in CSS


def test_unlabeled_inputs_have_accessible_names() -> None:
    suggestions = (TEMPLATES / "suggestions.html").read_text(encoding="utf-8")
    assert 'aria-label="意見 #{{ item.id }} の運営メモ"' in suggestions
    radar = (TEMPLATES / "radar.html").read_text(encoding="utf-8")
    assert 'aria-label="{{ signal.label }} の重み"' in radar


def test_focus_ring_is_thick_and_uses_a_contrasting_color() -> None:
    block = re.search(r":where\([^)]*\):focus-visible\s*\{(.*?)\}", CSS, re.S)
    assert block is not None
    assert "outline: 2px solid var(--accent)" in block.group(1)
    assert "outline-offset: 2px" in block.group(1)
    # アクセント色のボタンの上では --ink に切り替える。
    assert ".button-primary:focus-visible" in CSS


def test_shared_input_styles_cover_search_time_email_url_and_44px() -> None:
    for input_type in ("search", "time", "email", "url", "text", "number"):
        assert f'input[type="{input_type}"]' in CSS, input_type
    assert "min-height: var(--tap)" in CSS
    assert re.search(r"--tap:\s*44px", CSS)


def test_legacy_classes_are_defined() -> None:
    for name in (".link", ".secondary", ".danger"):
        assert re.search(rf"{re.escape(name)}\s*[,{{:]", CSS), name


def test_templates_only_use_defined_css_classes() -> None:
    defined = set(re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)", CSS))
    missing: dict[str, set[str]] = {}
    for path in TEMPLATES.glob("*.html"):
        for match in re.finditer(r'class="([^"{}]+)"', path.read_text(encoding="utf-8")):
            for name in match.group(1).split():
                if name not in defined:
                    missing.setdefault(path.name, set()).add(name)
    assert not missing, missing


def test_every_page_has_a_skip_link_and_landmark() -> None:
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert 'class="skip-link"' in base
    assert 'href="#main-content"' in base
    assert 'id="main-content"' in base
    login_page = (TEMPLATES / "login.html").read_text(encoding="utf-8")
    assert 'href="#main-content"' in login_page
    assert "<main" in login_page


def test_rendered_pages_include_the_skip_link(seeded) -> None:  # noqa: F811
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        login(client)
        for path in (
            "/",
            f"/guilds/{GOOD_GUILD}/settings",
            f"/guilds/{GOOD_GUILD}/features",
            f"/guilds/{GOOD_GUILD}/antiraid",
            f"/guilds/{GOOD_GUILD}/radar",
        ):
            page = client.get(path)
            assert page.status_code == 200, path
            assert "本文へスキップ" in page.text, path


def test_all_tables_are_wrapped_for_horizontal_scroll() -> None:
    for path in TEMPLATES.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"<table", text):
            before = text[max(0, match.start() - 240) : match.start()]
            assert "table-wrap" in before, (path.name, match.start())


def test_chart_has_an_accessible_list_and_a_table_fallback() -> None:
    analytics = (TEMPLATES / "analytics.html").read_text(encoding="utf-8")
    assert 'role="list"' in analytics
    assert 'aria-describedby="chart-summary"' in analytics
    assert "数値を表で見る" in analytics
    assert "chart-axis" in analytics


def test_templates_have_no_raw_backticks() -> None:
    for path in TEMPLATES.glob("*.html"):
        text = re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.S)
        assert "`" not in text, path.name


def test_aria_current_is_quoted() -> None:
    for path in TEMPLATES.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert "aria-current=page" not in text, path.name


def test_confirm_dialog_is_used_with_a_safe_fallback() -> None:
    forms = (STATIC / "forms.js").read_text(encoding="utf-8")
    assert ".showModal()" in forms
    # window.confirm は <dialog>.showModal が無い環境だけのフォールバックに限定する。
    assert forms.count("window.confirm(") == 1
    assert "typeof window.confirm" in forms
    assert "return window.confirm(fallback)" in forms


def test_narrow_layout_and_disclosure_styles_are_preserved() -> None:
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "minmax(min(300px, 100%), 1fr)" in css
    assert ".server-option {" in css
    assert "details > summary::before" in css
    assert "details.server-switcher > summary::before { content: none; }" in css
    assert ".segment {" in css
    segment = css[css.index(".segment {") : css.index(".segment:hover")]
    assert "background: transparent" in segment
    assert "font: inherit" in segment
    assert "cursor: pointer" in segment
    assert "list-style: none" in css[css.index(".plain-list {") : css.index(".plain-list > li")]
    assert ".login-card {" in css


def test_field_error_hints_match_server_messages() -> None:
    from web.helpers import field_from_error

    assert field_from_error("AI 除外チャンネル は 10 個までです。") == "ai_excluded_channel_ids"
    assert field_from_error("退室メッセージ は 2000 文字以内です。") == "leave_message"


def test_multi_select_search_does_not_mark_forms_dirty_and_clear_emits_change() -> None:
    forms = (STATIC / "forms.js").read_text(encoding="utf-8")
    assert 'target.matches("[data-multi-search]")' in forms
    assert 'new Event("change", { bubbles: true })' in forms


def test_editing_screens_track_unsaved_changes() -> None:
    for name in ("settings.html", "radar.html", "welcome.html", "tickets.html", "starboard.html"):
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "data-dirty-form" in text, name


def test_panel_pages_offer_link_copy_and_back_to_list() -> None:
    for name in ("rolepanel.html", "tickets.html"):
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "data-copy-link" in text, name
        assert 'href="#panel-list"' in text, name


def test_status_wording_is_unified() -> None:
    for path in TEMPLATES.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert "Bot 稼働中" not in text, path.name
        assert "Bot 未接続" not in text, path.name
        assert "Bot 未起動" not in text, path.name


def test_docs_list_all_feature_screens() -> None:
    readme = (ROOT / "web" / "README.md").read_text(encoding="utf-8")
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    for page in (
        "logging",
        "levels",
        "starboard",
        "sticky",
        "backup",
        "verify",
        "tempvoice",
        "tags",
        "giveaway",
        "announce",
        "warn",
        "radar",
        "counters",
        "invites",
    ):
        assert page in readme, page
    assert "features" in readme
    assert "antiraid" in readme
    assert "9.8" in spec
    for word in (
        "防衛レーダー",
        "Temp Voice",
        "Verify",
        "タグ",
        "抽選",
        "アナウンス",
        "統計カウンター",
        "招待トラッカー",
    ):
        assert word in spec, word
