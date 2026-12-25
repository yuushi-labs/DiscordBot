"""Web ダッシュボードの自動応答画面（`/guilds/{id}/autorespond`）のテスト。

- 画面が開けること・既定値（OFF・クールダウン 10 秒・ルール 0 件）の表示・機能タブから辿れること
- CSRF なし 403・権限のないギルド 403・`MANAGE_GUILD` でも保存できること
- 設定の保存と監査（`dashboard_audit_logs` と詳細監査ログ `autoresponder_admin_action`）
- `revision` の楽観ロック（409）・`@everyone` 除外の拒否
- ルールの追加（重複・危険な正規表現の拒否）・編集・削除
- 判定テスト（入力した文章を保存しない・長さ制限）
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import unquote_plus

import pytest
from fastapi.testclient import TestClient

from services import autoresponder as autoresponder_service
from services import bot_bridge, guild_settings
from services import logging as audit_service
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

SAFE_ROLE = 101
MUTED_ROLE = 102
GENERAL_CHANNEL = 556
PRIVATE_CHANNEL = 555
VOICE_CHANNEL = 560

SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GOOD_GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "channels": [
                {"id": GENERAL_CHANNEL, "name": "general", "type": "text", "private": False, "nsfw": False},
                {"id": PRIVATE_CHANNEL, "name": "mod-log", "type": "text", "private": True, "nsfw": False},
                {"id": VOICE_CHANNEL, "name": "voice", "type": "voice", "private": False, "nsfw": False},
            ],
            "roles": [
                {
                    "id": SAFE_ROLE,
                    "name": "一般",
                    "position": 10,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": MUTED_ROLE,
                    "name": "ミュート",
                    "position": 12,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
            ],
        }
    ],
    "latency_ms": 5,
}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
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


def _get_settings(path: Path, guild_id: int = GOOD_GUILD) -> autoresponder_service.AutoresponderSettings:
    return _with_db(path, lambda db: autoresponder_service.get_settings(db, guild_id))


def _rules(path: Path, guild_id: int = GOOD_GUILD) -> list[autoresponder_service.AutoresponderRule]:
    return _with_db(path, lambda db: autoresponder_service.list_rules(db, guild_id))


def _audit_actions(path: Path, guild_id: int = GOOD_GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def _dashboard_audits(path: Path, guild_id: int = GOOD_GUILD) -> list[dict]:
    async def read(db: Database) -> list[dict]:
        cursor = await db.conn.execute(
            "SELECT action, detail FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [{"action": str(row["action"]), "detail": json.loads(row["detail"] or "{}")} for row in rows]

    return _with_db(path, read)


def _audit_events(path: Path, event_type: str = "autoresponder_admin_action", guild_id: int = GOOD_GUILD) -> list[dict]:
    async def read(db: Database) -> list[dict]:
        cursor = await db.conn.execute(
            "SELECT event_type, content, detail FROM audit_log_events WHERE guild_id = ? AND event_type = ? ORDER BY id",
            (guild_id, event_type),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [
            {
                "event_type": row["event_type"],
                "content": row["content"],
                "detail": json.loads(row["detail"] or "{}"),
            }
            for row in rows
        ]

    return _with_db(path, read)


def _prepare_audit(path: Path) -> None:
    _with_db(
        path,
        lambda db: audit_service.save_config(
            db, GOOD_GUILD, updated_by=1, log_channel_id=GENERAL_CHANNEL, enabled=True
        ),
    )


def test_autorespond_page_renders_defaults_and_feature_tab(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/autorespond")
        assert page.status_code == 200
        assert "無効（既定）" in page.text
        assert "ルール 0 / 50 件" in page.text
        assert "10 秒" in page.text
        assert f'action="/guilds/{GOOD_GUILD}/autorespond/settings"' in page.text
        assert f'href="/guilds/{GOOD_GUILD}/autorespond"' in page.text
        features = client.get(f"/guilds/{GOOD_GUILD}/features")
        assert features.status_code == 200
        assert f"/guilds/{GOOD_GUILD}/autorespond" in features.text
        assert "自動応答" in features.text


def test_autorespond_csrf_permission_and_manage_guild(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        no_csrf = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={"revision": "absent", "enabled": "1"},
            follow_redirects=False,
        )
        assert no_csrf.status_code == 403

        # 権限のないギルドは 403。
        forbidden = client.get(f"/guilds/{NO_PERMISSION_GUILD}/autorespond")
        assert forbidden.status_code == 403
        forbidden_post = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "absent", "enabled": "1"},
            follow_redirects=False,
        )
        assert forbidden_post.status_code == 403

        # MANAGE_GUILD だけでも保存できる。
        allowed = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "absent", "enabled": "1", "cooldown_seconds": "15"},
            follow_redirects=False,
        )
        assert allowed.status_code == 302
        assert "saved=1" in allowed.headers["location"]
        settings = _get_settings(seeded, MANAGE_GUILD_ONLY)
        assert settings.enabled is True
        assert settings.cooldown_seconds == 15

        # ルールの追加も MANAGE_GUILD でできる。
        added = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/autorespond/rules",
            data={
                "csrf": me["csrf"],
                "revision": str(settings.revision),
                "trigger_type": "contains",
                "trigger": "申請方法",
                "reply": "こちらから",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        assert added.status_code == 302
        assert "saved=1" in added.headers["location"]
        assert len(_rules(seeded, MANAGE_GUILD_ONLY)) == 1


def test_autorespond_settings_save_persists_and_audits(seeded, snapshot):  # noqa: F811
    _prepare_audit(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={
                "csrf": me["csrf"],
                "revision": "absent",
                "enabled": "1",
                "cooldown_seconds": "30",
                "excluded_role_ids": [str(MUTED_ROLE)],
                "excluded_channel_ids": [str(GENERAL_CHANNEL)],
                "required_role_ids": [str(SAFE_ROLE)],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        settings = _get_settings(seeded)
        assert settings.enabled is True
        assert settings.cooldown_seconds == 30
        assert settings.excluded_role_ids == [MUTED_ROLE]
        assert settings.excluded_channel_ids == [GENERAL_CHANNEL]
        assert settings.required_role_ids == [SAFE_ROLE]
        assert settings.revision == 1
        assert _audit_actions(seeded).count("autoresponder.update") == 1
        events = _audit_events(seeded)
        assert len(events) == 1
        assert events[0]["detail"]["summary"] == "自動応答の設定を変更"
        changes = "\n".join(events[0]["detail"]["changes"])
        assert "有効/無効: OFF → ON" in changes
        assert "クールダウン（秒）: 10 → 30" in changes
        # ダッシュボード監査ログの changes には実際に変化した項目だけが入る。
        audits = _dashboard_audits(seeded)
        assert audits[-1]["detail"]["changes"] == {
            "enabled": True,
            "cooldown_seconds": 30,
            "excluded_role_ids": [MUTED_ROLE],
            "excluded_channel_ids": [GENERAL_CHANNEL],
            "required_role_ids": [SAFE_ROLE],
        }

        # 画面に保存後の状態が出る。
        page = client.get(f"/guilds/{GOOD_GUILD}/autorespond")
        assert "✅ 有効" in page.text
        assert "30 秒" in page.text

        # 最新の revision で保存し直せる（enabled を送らないと OFF になる）。
        resaved = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={
                "csrf": me["csrf"],
                "revision": str(settings.revision),
                "cooldown_seconds": "5",
                "excluded_role_ids": [str(MUTED_ROLE)],
                "excluded_channel_ids": [str(PRIVATE_CHANNEL)],
                "required_role_ids": [str(SAFE_ROLE)],
            },
            follow_redirects=False,
        )
        assert resaved.status_code == 302 and "saved=1" in resaved.headers["location"]
        updated = _get_settings(seeded)
        assert updated.enabled is False
        assert updated.cooldown_seconds == 5
        assert updated.excluded_channel_ids == [PRIVATE_CHANNEL]
        assert updated.excluded_role_ids == [MUTED_ROLE]
        assert updated.required_role_ids == [SAFE_ROLE]
        events = _audit_events(seeded)
        assert len(events) == 2
        second_lines = "\n".join(events[1]["detail"]["changes"])
        assert "有効/無効: ON → OFF" in second_lines
        assert "クールダウン（秒）: 30 → 5" in second_lines
        assert "除外チャンネル" in second_lines
        # 未変更の項目は詳細監査ログにもダッシュボード監査ログにも入らない。
        assert "除外ロール" not in second_lines
        assert "許可ロール" not in second_lines
        audits = _dashboard_audits(seeded)
        assert set(audits[-1]["detail"]["changes"]) == {"enabled", "cooldown_seconds", "excluded_channel_ids"}

        # 内容が同じ保存では revision も監査ログも進まない。
        before_revision = updated.revision
        before_actions = _audit_actions(seeded)
        noop = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={
                "csrf": me["csrf"],
                "revision": str(before_revision),
                "cooldown_seconds": "5",
                "excluded_role_ids": [str(MUTED_ROLE)],
                "excluded_channel_ids": [str(PRIVATE_CHANNEL)],
                "required_role_ids": [str(SAFE_ROLE)],
            },
            follow_redirects=False,
        )
        assert noop.status_code == 302 and "saved=1" in noop.headers["location"]
        assert _get_settings(seeded).revision == before_revision
        assert _audit_actions(seeded) == before_actions
        assert len(_audit_events(seeded)) == len(events)
        assert len(_dashboard_audits(seeded)) == len(audits)


def test_autorespond_settings_rejects_everyone_invalid_and_stale_revision(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        everyone = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "absent", "excluded_role_ids": [str(GOOD_GUILD)]},
            follow_redirects=False,
        )
        assert everyone.status_code == 302
        assert "@everyone" in unquote_plus(everyone.headers["location"])
        assert _get_settings(seeded).excluded_role_ids == []

        everyone_allow = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "absent", "required_role_ids": [str(GOOD_GUILD)]},
            follow_redirects=False,
        )
        assert everyone_allow.status_code == 302
        assert "@everyone" in unquote_plus(everyone_allow.headers["location"])

        bad_cooldown = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "absent", "cooldown_seconds": "abc"},
            follow_redirects=False,
        )
        assert bad_cooldown.status_code == 302
        assert "error=" in bad_cooldown.headers["location"]

        # 1 回保存したあとに古い revision で保存すると 409。
        saved = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "absent", "enabled": "1"},
            follow_redirects=False,
        )
        assert saved.status_code == 302
        stale = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "stale", "enabled": "0"},
            follow_redirects=False,
        )
        # 数字でない revision は再読み込みを促すエラーになる（設定は変えない）。
        assert stale.status_code == 302
        assert "error=" in stale.headers["location"]
        assert "再読み込み" in unquote_plus(stale.headers["location"])
        assert _get_settings(seeded).enabled is True

        expired = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/settings",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "0"},
            follow_redirects=False,
        )
        assert expired.status_code == 409


def test_autorespond_rule_add_edit_delete_and_audit(seeded, snapshot):  # noqa: F811
    _prepare_audit(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        added = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "trigger_type": "contains",
                "trigger": "申請方法",
                "reply": "こちら {channel} から",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        assert added.status_code == 302
        assert "saved=1" in added.headers["location"]
        rules = _rules(seeded)
        assert len(rules) == 1
        rule = rules[0]
        assert rule.trigger == "申請方法"
        assert rule.reply == "こちら {channel} から"
        assert rule.enabled is True
        current = _get_settings(seeded)
        assert current.revision == 1
        assert _audit_actions(seeded) == ["autoresponder.rule_add"]
        events = _audit_events(seeded)
        assert len(events) == 1
        assert events[0]["detail"]["summary"] == f"自動応答ルールを追加: #{rule.id}"

        # 重複はエラー。
        duplicate = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules",
            data={
                "csrf": me["csrf"],
                "revision": str(current.revision),
                "trigger_type": "contains",
                "trigger": "申請方法",
                "reply": "別の本文",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        assert duplicate.status_code == 302
        assert "error=" in duplicate.headers["location"]
        assert len(_rules(seeded)) == 1

        # 危険な正規表現は拒否。
        unsafe = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules",
            data={
                "csrf": me["csrf"],
                "revision": str(current.revision),
                "trigger_type": "regex",
                "trigger": "(a+)+",
                "reply": "x",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        assert unsafe.status_code == 302
        assert "error=" in unsafe.headers["location"]
        assert len(_rules(seeded)) == 1

        # 古い revision での追加は 409。
        stale_add = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules",
            data={
                "csrf": me["csrf"],
                "revision": "999",
                "trigger_type": "exact",
                "trigger": "hello",
                "reply": "y",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        assert stale_add.status_code == 409
        assert len(_rules(seeded)) == 1

        # 編集（enabled を送らないので無効になる）。
        edited = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules/{rule.id}/edit",
            data={
                "csrf": me["csrf"],
                "revision": str(current.revision),
                "trigger_type": "startswith",
                "trigger": "申請",
                "reply": "変更後",
            },
            follow_redirects=False,
        )
        assert edited.status_code == 302
        assert "saved=1" in edited.headers["location"]
        changed = _rules(seeded)[0]
        assert changed.trigger_type == "startswith"
        assert changed.trigger == "申請"
        assert changed.reply == "変更後"
        assert changed.enabled is False
        current = _get_settings(seeded)
        assert current.revision == 2

        # 存在しないルールの編集はエラー。
        missing_edit = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules/9999/edit",
            data={
                "csrf": me["csrf"],
                "revision": str(current.revision),
                "trigger_type": "contains",
                "trigger": "存在しない",
                "reply": "x",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        assert missing_edit.status_code == 302
        assert "error=" in missing_edit.headers["location"]

        # 削除（古い revision は 409、最新なら削除）。
        stale_delete = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules/{rule.id}/delete",
            data={"csrf": me["csrf"], "revision": "0"},
            follow_redirects=False,
        )
        assert stale_delete.status_code == 409
        assert len(_rules(seeded)) == 1

        deleted = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules/{rule.id}/delete",
            data={"csrf": me["csrf"], "revision": str(current.revision)},
            follow_redirects=False,
        )
        assert deleted.status_code == 302
        assert "saved=1" in deleted.headers["location"]
        assert _rules(seeded) == []
        missing_delete = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/rules/{rule.id}/delete",
            data={"csrf": me["csrf"], "revision": str(current.revision + 1)},
            follow_redirects=False,
        )
        assert missing_delete.status_code == 302
        assert "error=" in missing_delete.headers["location"]
        assert _audit_actions(seeded) == [
            "autoresponder.rule_add",
            "autoresponder.rule_update",
            "autoresponder.rule_remove",
        ]


def test_autorespond_test_endpoint_renders_without_saving_input(seeded, snapshot):  # noqa: F811
    _with_db(
        seeded,
        lambda db: autoresponder_service.add_rule(
            db, GOOD_GUILD, trigger_type="contains", trigger="申請方法", reply="こちら", enabled=True
        ),
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        no_csrf = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/test", data={"text": "申請方法"}, follow_redirects=False
        )
        assert no_csrf.status_code == 403

        matched = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/test",
            data={"csrf": me["csrf"], "text": "申請方法を教えて"},
        )
        assert matched.status_code == 200
        assert "一致しました" in matched.text
        assert "申請方法" in matched.text
        assert "自動応答は無効（OFF）のため" in matched.text
        assert "実行時の条件によって返信しないことがあります" not in matched.text  # OFF のときは出さない

        # 有効・ドライラン OFF のときは「一致するが実行時の条件で返信しないことがある」と案内する。
        _with_db(seeded, lambda db: autoresponder_service.update_settings(db, GOOD_GUILD, enabled=True))
        _with_db(seeded, lambda db: guild_settings.update_settings(db, GOOD_GUILD, dry_run=False))
        live = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/test",
            data={"csrf": me["csrf"], "text": "申請方法を教えて"},
        )
        assert live.status_code == 200
        assert "実行時の条件によって返信しないことがあります" in live.text

        # 無効（OFF）のルールにだけ一致する場合は、そのことを案内する。
        rules = _rules(seeded)
        current = _get_settings(seeded)
        _with_db(
            seeded,
            lambda db: autoresponder_service.update_rule(
                db, GOOD_GUILD, rules[0].id, enabled=False, expected_revision=current.revision
            ),
        )
        disabled = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/test",
            data={"csrf": me["csrf"], "text": "申請方法を教えて"},
        )
        assert disabled.status_code == 200
        assert "無効（OFF）のルールに一致しました" in disabled.text
        assert "有効にすると返信します" in disabled.text

        no_match = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/test",
            data={"csrf": me["csrf"], "text": "関係のない文章"},
        )
        assert no_match.status_code == 200
        assert "一致しませんでした" in no_match.text

        too_long = client.post(
            f"/guilds/{GOOD_GUILD}/autorespond/test",
            data={"csrf": me["csrf"], "text": "あ" * (autoresponder_service.MAX_TEST_CHARS + 1)},
            follow_redirects=False,
        )
        assert too_long.status_code == 302
        assert "error=" in too_long.headers["location"]

        # 判定テストの入力は保存しない（監査ログにも残さない）。
        assert _audit_actions(seeded) == []
        assert _audit_events(seeded) == []

        async def fetch_events(db: Database) -> int:
            cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM audit_log_events")
            row = await cursor.fetchone()
            await cursor.close()
            return int(row["n"]) if row else 0

        assert _with_db(seeded, fetch_events) == 0
