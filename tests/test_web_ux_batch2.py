"""Web UI 改善第 2 弾（フッター削除・Web ロックダウン・メニュー内アカウント・導入済み優先・Web 初期セットアップ）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, guild_settings, setup_state
from services import lockdown as lockdown_service
from services.database import Database
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    MANAGE_GUILD_ONLY,
    NO_PERMISSION_GUILD,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

ROOT = Path(__file__).resolve().parents[1]


def _channel(channel_id: int, name: str, *, private: bool = False) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": "text",
        "private": private,
        "nsfw": False,
        "restricted": False,
        "bot_can_send": True,
    }


def _guild_snapshot(guild_id: int, name: str) -> dict:
    return {
        "id": guild_id,
        "name": name,
        "bot_top_role_position": 50,
        "member_count": 12,
        "channels": [
            _channel(555, "mod-log", private=True),
            _channel(556, "general"),
        ],
        "roles": [
            {
                "id": 1,
                "name": "モデレーター",
                "position": 10,
                "permissions": 0,
                "managed": False,
                "is_default": False,
                "channel_overwrites": {},
            },
            {
                "id": 2,
                "name": "準モデレーター",
                "position": 5,
                "permissions": 0,
                "managed": False,
                "is_default": False,
                "channel_overwrites": {},
            },
        ],
    }


@pytest.fixture
def restore_bridge():
    bot_bridge.set_action_runner(None)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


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


# --------------------------------------------------------------------------- # 1. フッター削除


def test_footer_disclaimer_is_removed(seeded):  # noqa: F811
    base = (ROOT / "web" / "templates" / "base.html").read_text(encoding="utf-8")
    assert "セルフホスト型・全機能無制限" not in base
    assert "秘密情報（Bot トークン等）は画面にも API にも出しません。" not in base
    with TestClient(_app(seeded)) as client:
        login(client)
        for path in ("/", f"/guilds/{GOOD_GUILD}/settings", f"/guilds/{GOOD_GUILD}/antiraid"):
            page = client.get(path)
            assert page.status_code == 200, path
            assert "セルフホスト型・全機能無制限" not in page.text, path
            assert "秘密情報（Bot トークン等）は画面にも API にも出しません。" not in page.text, path


def test_nav_drawer_renders_once_on_guild_pages(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        for path in ("/", f"/guilds/{GOOD_GUILD}/settings", f"/guilds/{GOOD_GUILD}/features"):
            page = client.get(path)
            assert page.status_code == 200, path
            assert page.text.count('class="nav-drawer"') == 1, path
            assert "nav-account-menu" in page.text, path


# --------------------------------------------------------------------------- # 2. Web ロックダウン


def test_antiraid_panic_and_unpanic_require_csrf_and_permission(seeded, restore_bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert client.post(f"/guilds/{GOOD_GUILD}/antiraid/panic", follow_redirects=False).status_code == 403
        assert _with_db(seeded, lambda db: lockdown_service.get_active(db, GOOD_GUILD)) is None
        # 権限のないギルドは 403。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/antiraid/panic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403


def test_antiraid_panic_and_unpanic_update_state_and_audit(seeded, restore_bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert page.status_code == 200
        # ボタンに確認ダイアログの指定がある。
        assert f'action="/guilds/{GOOD_GUILD}/antiraid/panic"' in page.text
        assert 'data-confirm="緊急ロックダウンを開始しますか？' in page.text

        # Bot が起動していないときは空のロックダウンを作らずエラーで返す。
        no_runner = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/panic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert no_runner.status_code == 302
        assert "error=" in no_runner.headers["location"]
        assert _with_db(seeded, lambda db: lockdown_service.get_active(db, GOOD_GUILD)) is None

        # 復元データがあるロックダウンは Bot 未起動時に消さない。
        _with_db(seeded, lambda db: lockdown_service.begin(db, GOOD_GUILD, {"123": True}))
        keep_recovery = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/unpanic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert keep_recovery.status_code == 302
        assert "error=" in keep_recovery.headers["location"]
        assert _with_db(seeded, lambda db: lockdown_service.get_active(db, GOOD_GUILD)) is not None
        _with_db(seeded, lambda db: lockdown_service.finish(db, GOOD_GUILD))

        # Bot action runner があるときは開始・解除でき、監査ログに残る。
        async def fake_runner(name: str, payload: dict[str, object]) -> dict[str, object]:
            gid = int(str(payload["guild_id"]))
            database = Database(seeded)
            await database.connect()
            try:
                if name == "antiraid.panic":
                    created = await lockdown_service.begin(database, gid, {"123": True})
                    if created is None:
                        return {"ok": False, "reason": "すでに緊急ロックダウンが実行中です。"}
                    return {"ok": True, "locked": 1, "total": 1}
                if name == "antiraid.unpanic":
                    finished = await lockdown_service.finish(database, gid)
                    if not finished:
                        return {"ok": False, "reason": "緊急ロックダウンは実行されていません。"}
                    return {"ok": True, "restored": 1}
                return {"ok": False, "reason": "unknown"}
            finally:
                await database.close()

        bot_bridge.set_action_runner(fake_runner)

        response = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/panic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "panicked=1" in response.headers["location"]
        active = _with_db(seeded, lambda db: lockdown_service.get_active(db, GOOD_GUILD))
        assert active is not None and active.active is True

        # 実行中は状態バッジと解除ボタン（確認ダイアログ付き）を出す。
        running = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert "実行中" in running.text
        assert f'action="/guilds/{GOOD_GUILD}/antiraid/unpanic"' in running.text
        assert 'data-confirm="緊急ロックダウンを解除しますか？"' in running.text

        # 二重開始はエラー案内に戻し、状態は実行中のまま。
        again = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/panic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert again.status_code == 302
        assert "error=" in again.headers["location"]
        assert _with_db(seeded, lambda db: lockdown_service.get_active(db, GOOD_GUILD)) is not None

        released = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/unpanic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert released.status_code == 302
        assert "released=1" in released.headers["location"]
        assert _with_db(seeded, lambda db: lockdown_service.get_active(db, GOOD_GUILD)) is None

        # 監査ログに開始・解除が残る。
        async def audit_actions(db: Database) -> list[str]:
            cursor = await db.conn.execute(
                "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC",
                (GOOD_GUILD,),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [str(row["action"]) for row in rows]

        actions = _with_db(seeded, audit_actions)
        assert "antiraid.panic" in actions
        assert "antiraid.unpanic" in actions


def test_antiraid_unpanic_without_lockdown_reports_error(seeded, restore_bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/unpanic",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "error=" in response.headers["location"]


# --------------------------------------------------------------------------- # 3. アカウントをメニュー内へ＋先読みナビ


def test_account_and_logout_are_inside_the_hamburger_drawer(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        for path in ("/", f"/guilds/{GOOD_GUILD}/settings"):
            page = client.get(path)
            assert page.status_code == 200, path
            html = page.text
            account_start = html.index('<div class="account">')
            panel_start = html.index('<div class="nav-drawer-panel">')
            # トップバーのアカウント欄（メニューパネルより前）にはユーザー名・ログアウトを置かない。
            assert 'class="user"' not in html[account_start:panel_start], path
            assert "/auth/logout" not in html[account_start:panel_start], path
            panel = html[panel_start:]
            assert 'class="nav-account-menu"' in panel, path
            menu_start = panel.index('class="nav-account-menu"')
            logout_at = panel.index('action="/auth/logout"')
            assert menu_start < logout_at, path
            assert "ログアウト" in panel[logout_at:], path
            # アカウント詳細は折りたたみ（タップでログアウトが出る）。
            assert '<details class="nav-account-menu">' in panel, path
        base = (ROOT / "web" / "templates" / "base.html").read_text(encoding="utf-8")
        assert "/static/nav.js" in base
        script = client.get("/static/nav.js")
        assert script.status_code == 200
        js = script.text
        for marker in ("new Map(", "prefetch", "pushState", "popstate", "DOMParser"):
            assert marker in js, marker
        # インラインスクリプトなし（外部ファイルだけ）。
        assert "<script>" not in html
        assert "onclick=" not in html


# --------------------------------------------------------------------------- # 4. 概要は導入済みだけを既定表示


def test_overview_shows_only_installed_guilds_by_default(seeded, restore_bridge):  # noqa: F811
    bot_bridge.set_snapshot({"ready": True, "guilds": [_guild_snapshot(GOOD_GUILD, "管理サーバー")], "latency_ms": 5})
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get("/")
        assert page.status_code == 200
        html = page.text
        main_start = html.index("<main")
        main_end = html.index("</main>")
        main = html[main_start:main_end]
        uninstalled_at = main.index('<details class="uninstalled-servers"')
        installed_part = main[:uninstalled_at]
        uninstalled_part = main[uninstalled_at:]
        # 導入済み（100）は折りたたみの外、未導入（300・400）は折りたたみの中。
        assert f'href="/guilds/{GOOD_GUILD}/settings"' in installed_part
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/settings"' not in installed_part
        assert "未導入のサーバー（2 件）" in uninstalled_part
        # 未導入のサーバーは招待ボタンだけを出し、設定・統計・ログへのリンクは出さない。
        assert "Bot をサーバーに招待する" in uninstalled_part
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/settings"' not in uninstalled_part
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/analytics"' not in uninstalled_part
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/logs"' not in uninstalled_part
        # 折りたたみは既定で閉じている。
        assert '<details class="uninstalled-servers" data-uninstalled-details>' in main
        # 導入済みの既定フィルタが選ばれている。
        assert 'class="segment active" data-guild-filter="present" aria-pressed="true"' in main


# --------------------------------------------------------------------------- # 5. Web 初期セットアップ


def test_unconfigured_guild_shows_setup_banner_and_setup_page(seeded, restore_bridge):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        # 設定済みのサーバーには案内を出さない。
        configured = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert configured.status_code == 200
        assert "初期セットアップがまだ完了していません" not in configured.text
        # 未設定のサーバーでも管理設定は 200 のまま、上部に案内バナーとリンクを出す。
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/settings")
        assert page.status_code == 200
        assert "初期セットアップがまだ完了していません" in page.text
        assert f'href="/guilds/{MANAGE_GUILD_ONLY}/setup"' in page.text
        setup_page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/setup")
        assert setup_page.status_code == 200
        assert "初期セットアップ" in setup_page.text
        assert "初期セットアップ未完了" in setup_page.text


def test_setup_save_marks_setup_complete_and_clears_blocked(seeded, restore_bridge):  # noqa: F811
    bot_bridge.set_snapshot(
        {
            "ready": True,
            "guilds": [
                _guild_snapshot(GOOD_GUILD, "管理サーバー"),
                _guild_snapshot(MANAGE_GUILD_ONLY, "管理権限"),
            ],
            "latency_ms": 5,
        }
    )

    async def preload(db: Database) -> None:
        await setup_state.set_blocked(
            db, MANAGE_GUILD_ONLY, {"preset": "前回保存できませんでした", "log_channel_id": "前回保存できませんでした"}
        )

    _with_db(seeded, preload)

    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert (
            client.post(
                f"/guilds/{MANAGE_GUILD_ONLY}/setup",
                data={"preset": "strict"},
                follow_redirects=False,
            ).status_code
            == 403
        )
        # 権限のないギルドは 403。
        assert (
            client.post(
                f"/guilds/{NO_PERMISSION_GUILD}/setup",
                data={"csrf": me["csrf"], "preset": "strict"},
                follow_redirects=False,
            ).status_code
            == 403
        )
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/setup",
            data={"csrf": me["csrf"], "preset": "strict"},
            follow_redirects=False,
        )
        assert response.status_code == 302, response.text
        assert "saved=1" in response.headers["location"]

        saved = _with_db(seeded, lambda db: guild_settings.get_settings(db, MANAGE_GUILD_ONLY))
        assert saved.preset == "strict"
        # チェックを外したのでお試し監視は OFF。
        assert saved.dry_run is False
        assert _with_db(seeded, lambda db: guild_settings.has_settings(db, MANAGE_GUILD_ONLY)) is True
        # 今回扱った項目（preset）の保留理由だけが消え、触っていない項目は残る。
        blocked = _with_db(seeded, lambda db: setup_state.list_blocked(db, MANAGE_GUILD_ONLY))
        assert "preset" not in blocked
        assert "log_channel_id" in blocked

        async def audit_actions(db: Database) -> list[str]:
            cursor = await db.conn.execute(
                "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC",
                (MANAGE_GUILD_ONLY,),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [str(row["action"]) for row in rows]

        assert "setup.complete" in _with_db(seeded, audit_actions)
        done = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/setup")
        assert "セットアップ完了" in done.text


def test_setup_save_persists_core_fields_validated_against_snapshot(seeded, restore_bridge):  # noqa: F811
    bot_bridge.set_snapshot({"ready": True, "guilds": [_guild_snapshot(GOOD_GUILD, "管理サーバー")], "latency_ms": 5})
    with TestClient(_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/setup")
        assert page.status_code == 200
        assert "mod-log" in page.text
        response = client.post(
            f"/guilds/{GOOD_GUILD}/setup",
            data={
                "csrf": me["csrf"],
                "preset": "relaxed",
                "dry_run": "1",
                "log_channel_id": "555",
                "quarantine_role_id": "",
                "admin_role_ids": ["", "1"],
                "exempt_role_ids": ["", "2"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302, response.text
        assert "saved=1" in response.headers["location"]
        saved = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert saved.preset == "relaxed"
        assert saved.log_channel_id == 555
        assert saved.admin_role_ids == [1]
        assert saved.exempt_role_ids == [2]
        assert saved.quarantine_role_id is None
