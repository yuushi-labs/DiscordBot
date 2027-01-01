"""Web UI 改善第 3 弾（統計グラフの a11y・統計とログの空状態・ログの上限注記・フォームの二重送信防止）。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from fastapi.testclient import TestClient

from services import analytics, dashboard, moderation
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


# --------------------------------------------------------------------------- # 1. 統計グラフの a11y


def test_analytics_chart_has_no_per_bar_tab_stops_and_a_summary_label(seeded) -> None:  # noqa: F811
    """棒 1 本ずつの Tab 停止をやめ、グラフ全体の要約と数値表で読めるようにする。"""
    today = analytics.day_range(30)[-1]
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/analytics?days=30")
    assert page.status_code == 200
    html = page.text
    # 各柱の tabindex="0"（30〜90 個並ぶとキーボード操作を塞ぐ）と listitem をやめた。
    assert 'tabindex="0"' not in html
    assert 'role="listitem"' not in html
    # グラフ全体は 1 つの画像として、期間・合計・最多日の要約を読み上げる。
    chart = re.search(r'<div class="chart" role="img" aria-label="([^"]+)" aria-describedby="chart-summary">', html)
    assert chart is not None
    label = chart.group(1)
    assert "直近 30 日" in label
    assert "合計 1 件" in label
    assert f"最も多い日は {today} の 1 件" in label
    # 既存の要約段落（chart-summary）と数値表（details）を紐付けたままにする。
    assert 'id="chart-summary"' in html
    assert 'id="chart-data-table"' in html
    assert "<summary>数値を表で見る" in html
    # 読み上げの切り替えで使っていた role="list" は、比率・内訳の棒リスト（list-style: none）に付ける。
    assert 'class="bar-list" role="list"' in html


def test_analytics_empty_state_when_all_series_are_zero(seeded) -> None:  # noqa: F811
    """検知・コマンド・チケットが 0 件なら、0% のグラフではなく空状態の案内を出す。"""

    async def clear(db: Database) -> None:
        for table in ("detections", "command_stats", "tickets", "punishments"):
            await db.write(f"DELETE FROM {table} WHERE guild_id = ?", (GOOD_GUILD,))

    _with_db(seeded, clear)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/analytics?days=7")
    assert page.status_code == 200
    html = page.text
    assert "この期間（直近 7 日）の統計データはまだありません。" in html
    # 0 件の棒グラフと 0% の比率バーは描かない。
    assert 'class="chart"' not in html
    assert "data-bar-height" not in html
    assert "data-bar-width" not in html
    assert "最も多い日は" not in html


def test_analytics_keeps_the_chart_when_detections_exist(seeded) -> None:  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/analytics?days=90")
    assert page.status_code == 200
    html = page.text
    assert 'class="chart" role="img"' in html
    assert "data-bar-height" in html
    assert "この期間（直近 90 日）の統計データはまだありません" not in html


# --------------------------------------------------------------------------- # 2. ログの空状態と上限注記


def test_logs_empty_state_offers_period_clear_search_and_kind_links(seeded) -> None:  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=detections&days=7&q=no-such-word")
    assert page.status_code == 200
    html = page.text
    assert "このキーワードに合う検知ログはありません" in html
    # 期間を全期間に（検索語はそのまま）。
    assert (
        f'<a class="button button-small" href="/guilds/{GOOD_GUILD}/logs?mode=detections&amp;days=0&amp;q=no-such-word">'
        "全期間で見る</a>"
    ) in html
    # 検索だけを消す（期間・種別はそのまま）。
    assert (
        f'<a class="button button-small" href="/guilds/{GOOD_GUILD}/logs?mode=detections&amp;days=7">検索を消す</a>'
    ) in html
    # 種別をすべてに（期間・検索語はそのまま）。
    assert (
        f'<a class="button button-small" href="/guilds/{GOOD_GUILD}/logs?mode=all&amp;days=7&amp;q=no-such-word">'
        "すべての種別を見る</a>"
    ) in html


def test_logs_empty_state_has_no_filter_links_when_nothing_to_widen(seeded) -> None:  # noqa: F811
    async def clear(db: Database) -> None:
        for table in ("detections", "punishments", "dashboard_audit_logs"):
            await db.write(f"DELETE FROM {table} WHERE guild_id = ?", (GOOD_GUILD,))

    _with_db(seeded, clear)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/logs")
    assert page.status_code == 200
    html = page.text
    assert "まだ検知ログがありません。" in html
    assert "まだ処罰履歴がありません。" in html
    # 絞り込みが何も無いときは、外すリンクを出さない。
    assert "全期間で見る" not in html
    assert "すべての種別を見る" not in html


def test_logs_period_empty_state_explains_how_to_widen(seeded) -> None:  # noqa: F811
    async def clear(db: Database) -> None:
        await db.write("DELETE FROM punishments WHERE guild_id = ?", (GOOD_GUILD,))

    _with_db(seeded, clear)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=punishments&days=7")
    assert page.status_code == 200
    html = page.text
    assert "この期間（直近 7 日）の処罰履歴はありません。" in html
    assert "全期間で見る" in html
    assert "すべての種別を見る" in html


def test_logs_limit_notes_match_the_recent_list_limit(seeded) -> None:  # noqa: F811
    """処罰履歴・設定変更履歴の「直近 N 件まで」は実際のコードの上限（30 件）と一致する。"""

    async def add_many(db: Database) -> None:
        await db.write("DELETE FROM dashboard_audit_logs WHERE guild_id = ?", (GOOD_GUILD,))
        for index in range(35):
            await moderation.record(
                db, guild_id=GOOD_GUILD, user_id=500 + index, moderator_id=1, action="warn", reason=f"量産 {index}"
            )
        await moderation.record(
            db, guild_id=GOOD_GUILD, user_id=999, moderator_id=1, action="kick", reason="特別な理由XYZ"
        )
        for index in range(31):
            await dashboard.record(
                db, guild_id=GOOD_GUILD, actor="tester", action="settings_update", detail={"n": index}
            )

    _with_db(seeded, add_many)
    source = (ROOT / "web" / "routes" / "logs.py").read_text(encoding="utf-8")
    assert "RECENT_LIST_LIMIT = 30" in source
    template = (TEMPLATES / "logs.html").read_text(encoding="utf-8")
    assert "新しい {{ recent_limit }} 件までを表示しています。" in template

    with TestClient(_app(seeded)) as client:
        login(client)
        # seeded の 1 件 + 追加 35 件 + 1 件 = 37 件 → 新しい 30 件まで。
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=punishments&days=0")
        assert page.status_code == 200
        assert "全 37 件のうち、新しい 30 件までを表示しています。" in page.text
        assert "特別な理由XYZ" in page.text  # 新しい方が残る
        # 上限に収まるときは件数だけを出す（「30 件まで」とは書かない）。
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=punishments&days=0&q=特別な理由XYZ")
        assert "新しい順に全 1 件を表示しています。" in page.text
        # 設定変更履歴も同じ上限。
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=audit&days=0")
        assert "全 31 件のうち、新しい 30 件までを表示しています。" in page.text


def test_logs_empty_audit_and_punishments_with_search(seeded) -> None:  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=punishments&days=7&q=no-such-word")
        assert page.status_code == 200
        assert "このキーワードに合う処罰履歴はありません" in page.text
        assert "全期間で見る" in page.text
        page = client.get(f"/guilds/{GOOD_GUILD}/logs?mode=audit&days=7&q=no-such-word")
        assert page.status_code == 200
        assert "このキーワードに合う変更履歴はありません" in page.text
        assert "全期間で見る" in page.text


# --------------------------------------------------------------------------- # 3. フォームの二重送信防止


def test_forms_js_blocks_double_submit_for_every_form_and_restores_on_pageshow() -> None:
    forms = (STATIC / "forms.js").read_text(encoding="utf-8")
    # 未保存追跡の有無にかかわらず、すべてのフォームの送信ボタンを無効にする。
    assert "function lockSubmit(form, submitter)" in forms
    assert 'document.querySelectorAll("form:not([data-dirty-form])")' in forms
    assert "event.submitter" in forms
    assert 'if (form.dataset.submitting === "1") {' in forms
    # 2 回目の送信は止める。
    assert "event.preventDefault();" in forms
    # ブラウザの戻る（bfcache）で必ず元に戻す。
    assert "function unlockSubmit(root)" in forms
    assert 'window.addEventListener("pageshow"' in forms
    assert "window.__moriqSubmitRestoreBound" in forms
    assert "node.disabled = false;" in forms
    # もともと無効なボタン（権限不足など）は触らず、自分が無効にしたものだけを戻す。
    assert 'if (button.disabled || button.dataset.submitting === "1") {' in forms
    # 保存フォームの文言は今までどおり。
    assert forms.count("保存しています…") == 2
    # 送信ハンドラを重複して付けない。
    assert forms.count("form.dataset.submitBound") == 2
