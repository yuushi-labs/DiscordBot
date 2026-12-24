"""Web ダッシュボードの NGワードフィルタ画面（`/guilds/{id}/filter`）のテスト。

- 画面が開けること・既定値（OFF・削除のみ・件数 0）の表示・機能タブから辿れること
- CSRF なし 403・権限のないギルド 403・`MANAGE_GUILD` でも保存できること
- 設定の保存と監査（`dashboard_audit_logs` と詳細監査ログ `ngword_admin_action`）
- `revision` の楽観ロック（409）・不正な処置・`@everyone` 除外の拒否
- 単語の一括追加（重複・拒否の案内）・正規表現の検証・削除
- 判定テスト（一致/不一致・正規化の表示・入力した文章を保存しないこと）
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import unquote_plus

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import logging as audit_service
from services import ngword as ngword_service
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


def _get_settings(path: Path, guild_id: int = GOOD_GUILD) -> ngword_service.NgwordSettings:
    return _with_db(path, lambda db: ngword_service.get_settings(db, guild_id))


def _entries(path: Path, guild_id: int = GOOD_GUILD) -> list[ngword_service.NgwordEntry]:
    return _with_db(path, lambda db: ngword_service.list_entries(db, guild_id))


def _audit_actions(path: Path, guild_id: int = GOOD_GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def _audit_events(path: Path, event_type: str = "ngword_admin_action") -> list[dict]:
    async def read(db: Database) -> list[dict]:
        cursor = await db.conn.execute(
            "SELECT event_type, content, detail FROM audit_log_events WHERE guild_id = ? AND event_type = ? ORDER BY id",
            (GOOD_GUILD, event_type),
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


def test_filter_page_renders_defaults(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/filter")
        assert page.status_code == 200
        assert "NGワードフィルタ" in page.text
        assert "無効（既定）" in page.text
        assert "削除のみ" in page.text
        assert f'action="/guilds/{GOOD_GUILD}/filter/settings"' in page.text
        assert f'action="/guilds/{GOOD_GUILD}/filter/words"' in page.text
        assert f'action="/guilds/{GOOD_GUILD}/filter/regex"' in page.text
        assert f'action="/guilds/{GOOD_GUILD}/filter/test"' in page.text
        assert 'name="csrf"' in page.text
        assert "単語 0 / 200 語" in page.text
        # 機能タブ・索引から辿れる。
        assert f'href="/guilds/{GOOD_GUILD}/filter"' in page.text
        features = client.get(f"/guilds/{GOOD_GUILD}/features")
        assert features.status_code == 200
        assert "NGワード" in features.text
        # スナップショットのロール・テキストチャンネルが選択肢に出る（ボイスは出ない）。
        assert "一般（ID 101）" in page.text
        assert "#general" in page.text
        assert "#voice" not in page.text


def test_filter_page_without_snapshot_falls_back_to_id_inputs(seeded):  # noqa: F811
    bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/filter")
        assert page.status_code == 200
        assert "チャンネル ID をカンマ区切りで指定します" in page.text
        assert "ロール一覧を取得できないため" in page.text


def test_filter_settings_requires_csrf_and_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert (
            client.post(
                f"/guilds/{GOOD_GUILD}/filter/settings", data={"enabled": "1"}, follow_redirects=False
            ).status_code
            == 403
        )
        # 権限のないギルドは 403。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/filter/settings",
            data={"csrf": me["csrf"], "enabled": "1"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
        # MANAGE_GUILD だけでも保存できる。
        allowed = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/filter/settings",
            data={"csrf": me["csrf"], "revision": "absent", "enabled": "1", "action": "heat"},
            follow_redirects=False,
        )
        assert allowed.status_code == 302
        assert "saved=1" in allowed.headers["location"]
        settings = _get_settings(seeded, MANAGE_GUILD_ONLY)
        assert settings.enabled is True
        assert settings.action == "heat"


def test_filter_settings_save_persists_and_audits(seeded, snapshot):  # noqa: F811
    _prepare_audit(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/settings",
            data={
                "csrf": me["csrf"],
                "revision": "absent",
                "enabled": "1",
                "action": "warn",
                "excluded_role_ids": [str(MUTED_ROLE)],
                "excluded_channel_ids": [str(GENERAL_CHANNEL)],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        settings = _get_settings(seeded)
        assert settings.enabled is True
        assert settings.action == "warn"
        assert settings.excluded_role_ids == [MUTED_ROLE]
        assert settings.excluded_channel_ids == [GENERAL_CHANNEL]
        assert _audit_actions(seeded).count("filter.update") == 1
        events = _audit_events(seeded)
        assert len(events) == 1
        assert events[0]["detail"]["summary"] == "NGワードフィルタの設定を変更"
        changes = "\n".join(events[0]["detail"]["changes"])
        assert "有効/無効: OFF → ON" in changes
        assert "一致したときの処置: delete → warn" in changes
        # 画面に保存後の状態が出る。
        page = client.get(f"/guilds/{GOOD_GUILD}/filter")
        assert "✅ 有効" in page.text
        assert "削除＋警告" in page.text


def test_filter_settings_omitted_enabled_turns_off_and_keeps_others(seeded, snapshot):  # noqa: F811
    _with_db(
        seeded,
        lambda db: ngword_service.update_settings(
            db,
            GOOD_GUILD,
            enabled=True,
            action="heat",
            excluded_role_ids=[MUTED_ROLE],
            excluded_channel_ids=[GENERAL_CHANNEL],
        ),
    )
    saved = _get_settings(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/settings",
            data={
                "csrf": me["csrf"],
                "revision": saved.updated_at or "absent",
                "excluded_role_ids": [str(MUTED_ROLE)],
                "excluded_channel_ids": [str(GENERAL_CHANNEL)],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302 and "saved=1" in response.headers["location"]
        updated = _get_settings(seeded)
        assert updated.enabled is False
        # action を送らなかったので既存の heat を保つ。
        assert updated.action == "heat"
        assert updated.excluded_role_ids == [MUTED_ROLE]
        assert updated.excluded_channel_ids == [GENERAL_CHANNEL]


def test_filter_settings_rejects_invalid_action_everyone_and_limit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        bad_action = client.post(
            f"/guilds/{GOOD_GUILD}/filter/settings",
            data={"csrf": me["csrf"], "revision": "absent", "action": "ban"},
            follow_redirects=False,
        )
        assert bad_action.status_code == 302
        assert "error=" in bad_action.headers["location"]
        assert "delete" in unquote_plus(bad_action.headers["location"])
        assert _get_settings(seeded).action == "delete"

        everyone = client.post(
            f"/guilds/{GOOD_GUILD}/filter/settings",
            data={"csrf": me["csrf"], "revision": "absent", "excluded_role_ids": [str(GOOD_GUILD)]},
            follow_redirects=False,
        )
        assert everyone.status_code == 302
        assert "@everyone" in unquote_plus(everyone.headers["location"])
        assert _get_settings(seeded).excluded_role_ids == []

        too_many = client.post(
            f"/guilds/{GOOD_GUILD}/filter/settings",
            data={"csrf": me["csrf"], "revision": "absent", "excluded_channel_ids": list(range(1, 60))},
            follow_redirects=False,
        )
        assert too_many.status_code == 302
        assert "error=" in too_many.headers["location"]
        assert _get_settings(seeded).excluded_channel_ids == []


def test_filter_settings_revision_conflict_returns_409(seeded, snapshot):  # noqa: F811
    saved = _with_db(
        seeded,
        lambda db: ngword_service.update_settings(db, GOOD_GUILD, enabled=True, action="heat"),
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/settings",
            data={"csrf": me["csrf"], "revision": "stale-revision", "enabled": "1", "action": "delete"},
            follow_redirects=False,
        )
        assert response.status_code == 409
        current = _get_settings(seeded)
        assert current.updated_at == saved.updated_at
        assert current.action == "heat"


def test_filter_words_add_bulk_with_duplicates_rejected_and_audit(seeded, snapshot):  # noqa: F811
    _prepare_audit(seeded)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/words",
            data={"csrf": me["csrf"], "words": "ばか\nバカ\nあ\ndiscord.gg\n" + "x" * 101},
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = unquote_plus(response.headers["location"])
        assert "saved=1" in location
        assert "2 語を追加しました" in location
        assert "重複 1 語" in location
        assert "追加できなかったもの 2 語" in location
        entries = _entries(seeded)
        assert [entry.pattern for entry in entries] == ["ばか", "discord.gg"]
        assert _audit_actions(seeded).count("filter.words_add") == 1
        events = _audit_events(seeded)
        assert events and "NGワードを 2 語追加" in events[0]["detail"]["summary"]
        # 画面に登録済みの単語が出る。
        page = client.get(f"/guilds/{GOOD_GUILD}/filter")
        assert "ばか" in page.text and "discord.gg" in page.text
        assert "登録済みの単語・フレーズ（2）" in page.text


def test_filter_words_add_rejects_empty_and_bad_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        assert (
            client.post(
                f"/guilds/{GOOD_GUILD}/filter/words", data={"words": "ばか"}, follow_redirects=False
            ).status_code
            == 403
        )
        empty = client.post(
            f"/guilds/{GOOD_GUILD}/filter/words",
            data={"csrf": me["csrf"], "words": "  \n "},
            follow_redirects=False,
        )
        assert empty.status_code == 302
        assert "error=" in empty.headers["location"]
        assert _entries(seeded) == []

        # 追加できたものが無い（拒否だけ）のときは保存扱いにしない。
        rejected = client.post(
            f"/guilds/{GOOD_GUILD}/filter/words",
            data={"csrf": me["csrf"], "words": "あ"},
            follow_redirects=False,
        )
        assert rejected.status_code == 302
        location = unquote_plus(rejected.headers["location"])
        assert "saved=1" not in location
        assert "追加できなかったもの 1 語" in location
        assert _entries(seeded) == []
        assert _audit_actions(seeded) == []


def test_filter_regex_add_validation_and_success(seeded, snapshot):  # noqa: F811
    _with_db(
        seeded,
        lambda db: audit_service.save_config(
            db, GOOD_GUILD, updated_by=1, log_channel_id=GENERAL_CHANNEL, enabled=True
        ),
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        bad = client.post(
            f"/guilds/{GOOD_GUILD}/filter/regex",
            data={"csrf": me["csrf"], "pattern": "(a+)+"},
            follow_redirects=False,
        )
        assert bad.status_code == 302
        assert "error=" in bad.headers["location"]
        assert "入れ子の繰り返し" in unquote_plus(bad.headers["location"])
        assert _entries(seeded) == []

        ok = client.post(
            f"/guilds/{GOOD_GUILD}/filter/regex",
            data={"csrf": me["csrf"], "pattern": r"discord\.gg/\w+"},
            follow_redirects=False,
        )
        assert ok.status_code == 302
        assert "saved=1" in ok.headers["location"]
        entries = _entries(seeded)
        assert len(entries) == 1
        assert entries[0].kind == ngword_service.KIND_REGEX
        assert entries[0].pattern == r"discord\.gg/\w+"
        assert _audit_actions(seeded).count("filter.regex_add") == 1
        events = _audit_events(seeded)
        assert events and events[0]["detail"]["summary"] == "NGワードの正規表現を追加"
        page = client.get(f"/guilds/{GOOD_GUILD}/filter")
        assert "1 / 20 本" in page.text


def test_filter_delete_entry_requires_csrf_and_deletes(seeded, snapshot):  # noqa: F811
    _with_db(seeded, lambda db: ngword_service.add_words(db, GOOD_GUILD, "ばか"))
    _with_db(
        seeded,
        lambda db: audit_service.save_config(
            db, GOOD_GUILD, updated_by=1, log_channel_id=GENERAL_CHANNEL, enabled=True
        ),
    )
    entry = _entries(seeded)[0]
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert (
            client.post(
                f"/guilds/{GOOD_GUILD}/filter/delete", data={"entry_id": str(entry.id)}, follow_redirects=False
            ).status_code
            == 403
        )
        # 存在しない ID・他ギルドの ID は削除できない。
        missing = client.post(
            f"/guilds/{GOOD_GUILD}/filter/delete",
            data={"csrf": me["csrf"], "entry_id": "99999"},
            follow_redirects=False,
        )
        assert missing.status_code == 302 and "error=" in missing.headers["location"]
        assert len(_entries(seeded)) == 1
        # 正しい ID で削除。
        deleted = client.post(
            f"/guilds/{GOOD_GUILD}/filter/delete",
            data={"csrf": me["csrf"], "entry_id": str(entry.id)},
            follow_redirects=False,
        )
        assert deleted.status_code == 302 and "saved=1" in deleted.headers["location"]
        assert _entries(seeded) == []
        assert _audit_actions(seeded).count("filter.entry_remove") == 1
        events = _audit_events(seeded)
        assert events and "NGワードを削除" in events[0]["detail"]["summary"]


def test_filter_test_preview_matches_normalized_and_stores_nothing(seeded, snapshot):  # noqa: F811
    _with_db(seeded, lambda db: ngword_service.add_words(db, GOOD_GUILD, "discord.gg"))
    _with_db(seeded, lambda db: ngword_service.update_settings(db, GOOD_GUILD, enabled=False, action="heat"))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        matched = client.post(
            f"/guilds/{GOOD_GUILD}/filter/test",
            data={"csrf": me["csrf"], "text": "d i s c o r d . g g の招待です"},
        )
        assert matched.status_code == 200
        assert "一致しました" in matched.text
        assert "discordgg" in matched.text
        assert "無効（OFF）のため" in matched.text
        assert "ドライラン ON" not in matched.text

        # 有効・ドライラン ON なら記録のみと案内する。
        _with_db(seeded, lambda db: ngword_service.update_settings(db, GOOD_GUILD, enabled=True))
        dry = client.post(
            f"/guilds/{GOOD_GUILD}/filter/test",
            data={"csrf": me["csrf"], "text": "ＤＩＳＣＯＲＤ．ＧＧ"},
        )
        assert dry.status_code == 200
        assert "ドライラン ON のため記録のみ" in dry.text

        # 一致しない文章。
        unmatched = client.post(
            f"/guilds/{GOOD_GUILD}/filter/test",
            data={"csrf": me["csrf"], "text": "こんにちは"},
        )
        assert unmatched.status_code == 200
        assert "一致しませんでした" in unmatched.text

        # テストの入力や結果は保存されない（検知・監査イベントは 0 件）。
        async def counts(db: Database) -> tuple[int, int]:
            cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM detections WHERE guild_id = ?", (GOOD_GUILD,))
            detections_count = int((await cursor.fetchone())["n"])
            cursor = await db.conn.execute(
                "SELECT COUNT(*) AS n FROM audit_log_events WHERE guild_id = ?", (GOOD_GUILD,)
            )
            audit_count = int((await cursor.fetchone())["n"])
            await cursor.close()
            # 入力した文章が DB のどこにも残っていないことも確かめる。
            cursor = await db.conn.execute("SELECT detail FROM dashboard_audit_logs WHERE guild_id = ?", (GOOD_GUILD,))
            details = " ".join(str(row["detail"]) for row in await cursor.fetchall())
            await cursor.close()
            assert "d i s c o r d" not in details
            return detections_count, audit_count

        assert _with_db(seeded, counts) == (1, 0)  # 既存の seed の検知 1 件のみ


def test_filter_test_requires_csrf_and_rejects_too_long(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        assert (
            client.post(f"/guilds/{GOOD_GUILD}/filter/test", data={"text": "ばか"}, follow_redirects=False).status_code
            == 403
        )
        too_long = client.post(
            f"/guilds/{GOOD_GUILD}/filter/test",
            data={"csrf": me["csrf"], "text": "あ" * (ngword_service.MAX_TEST_CHARS + 1)},
            follow_redirects=False,
        )
        assert too_long.status_code == 302
        assert "1000 文字以内" in unquote_plus(too_long.headers["location"])
