"""荒らし対策画面の Anti-Nuke 追加トリガー設定（Web /guilds/{id}/antiraid）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from services import guild_settings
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


def _audit_actions(path: Path, guild_id: int) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC",
            (guild_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def _revision(path: Path, guild_id: int) -> str:
    """画面が埋め込む revision（`guild_settings.updated_at`。行が無ければ `absent`）。"""
    return _with_db(path, lambda db: guild_settings.get_settings(db, guild_id)).updated_at or "absent"


def test_antiraid_page_shows_antinuke_extra_card_with_defaults(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/antiraid")
        assert page.status_code == 200
        assert "Anti-Nuke（追加トリガー）" in page.text
        assert f'action="/guilds/{GOOD_GUILD}/antiraid/antinuke-settings"' in page.text
        assert 'name="extra_detection"' in page.text
        assert 'name="extra_punish"' in page.text
        assert 'name="revision"' in page.text
        # 既定は検知 ON・自動処罰 OFF。
        assert "検知 ON" in page.text
        assert "Webhook の作成" in page.text
        # 管理者（GOOD_GUILD）はフォームを操作できる（disabled が付かない）。
        form = page.text.split('action="/guilds/100/antiraid/antinuke-settings"', 1)[1].split("</form>", 1)[0]
        assert "disabled" not in form


def test_antinuke_settings_form_is_disabled_for_manage_guild_only(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/antiraid")
        assert page.status_code == 200
        form = page.text.split(f'action="/guilds/{MANAGE_GUILD_ONLY}/antiraid/antinuke-settings"', 1)[1].split(
            "</form>", 1
        )[0]
        assert "disabled" in form
        assert "この設定の変更は管理者（Administrator）だけが行えます。" in form


def test_antinuke_settings_saves_and_audits(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert (
            client.post(f"/guilds/{GOOD_GUILD}/antiraid/antinuke-settings", follow_redirects=False).status_code == 403
        )
        # 権限のないギルドは 403。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/antiraid/antinuke-settings",
            data={"csrf": me["csrf"], "extra_detection": "1"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
        # サーバー管理だけ（管理者でない）は 403。
        manage_only = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/antiraid/antinuke-settings",
            data={"csrf": me["csrf"], "extra_detection": "1", "extra_punish": "1"},
            follow_redirects=False,
        )
        assert manage_only.status_code == 403

        # revision が無いリクエストは拒否して保存しない（古いフォームの巻き戻し防止）。
        missing_revision = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/antinuke-settings",
            data={"csrf": me["csrf"], "extra_punish": "1"},
            follow_redirects=False,
        )
        assert missing_revision.status_code == 302
        assert "error=" in missing_revision.headers["location"]
        settings = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert settings.antinuke_extra_punish_enabled is False

        # 検知を OFF、自動処罰を ON にして保存する。
        revision = _revision(seeded, GOOD_GUILD)
        saved = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/antinuke-settings",
            data={"csrf": me["csrf"], "revision": revision, "extra_punish": "1"},
            follow_redirects=False,
        )
        assert saved.status_code == 302
        assert "antiraid?antinuke_saved=1" in saved.headers["location"]
        settings = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert settings.antinuke_extra_detection_enabled is False
        assert settings.antinuke_extra_punish_enabled is True

        # 古い revision での保存は拒否され、別の保存で変わった値を巻き戻さない。
        stale = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/antinuke-settings",
            data={"csrf": me["csrf"], "revision": revision, "extra_detection": "1", "extra_punish": "1"},
            follow_redirects=False,
        )
        assert stale.status_code == 302
        assert "error=" in stale.headers["location"]
        settings = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert settings.antinuke_extra_detection_enabled is False
        assert settings.antinuke_extra_punish_enabled is True

        # 変更なしの送信は保存成功だが監査ログを増やさない。
        same = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/antinuke-settings",
            data={
                "csrf": me["csrf"],
                "revision": _revision(seeded, GOOD_GUILD),
                "extra_punish": "1",
            },
            follow_redirects=False,
        )
        assert "antiraid?antinuke_saved=1" in same.headers["location"]
        assert _audit_actions(seeded, GOOD_GUILD).count("antiraid.antinuke_settings") == 1

        # 既定へ戻す（チェックなしで送信 = 両方 OFF）。
        restored = client.post(
            f"/guilds/{GOOD_GUILD}/antiraid/antinuke-settings",
            data={"csrf": me["csrf"], "revision": _revision(seeded, GOOD_GUILD)},
            follow_redirects=False,
        )
        assert "antiraid?antinuke_saved=1" in restored.headers["location"]
        settings = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert settings.antinuke_extra_detection_enabled is False
        assert settings.antinuke_extra_punish_enabled is False
        assert _audit_actions(seeded, GOOD_GUILD).count("antiraid.antinuke_settings") == 2
