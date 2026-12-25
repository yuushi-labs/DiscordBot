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

from services import bot_bridge, guild_settings
from services import logging as audit_service
from services import ngword as ngword_service
from services import ngword_automod as ngword_automod_service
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


def _audit_events(path: Path, event_type: str = "ngword_admin_action", guild_id: int = GOOD_GUILD) -> list[dict]:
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


# --------------------------------------------------------------------------- #
# Discord 純正 AutoMod 同期（Step 2-⑥）
# --------------------------------------------------------------------------- #
def _automod(path: Path, guild_id: int = GOOD_GUILD) -> ngword_automod_service.AutomodSyncSettings:
    return _with_db(path, lambda db: ngword_automod_service.get_settings(db, guild_id))


_AUTOMOD_RESULT: dict = {}


@pytest.fixture
def automod_runner():
    """Bot 起動中の操作ランナーを差し替え、呼び出しと `_AUTOMOD_RESULT` の結果を記録する。"""
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return dict(_AUTOMOD_RESULT)

    bot_bridge.set_action_runner(runner)
    _AUTOMOD_RESULT.clear()
    try:
        yield calls
    finally:
        bot_bridge.set_action_runner(None)
        _AUTOMOD_RESULT.clear()


def _set_automod_result(**values) -> None:
    _AUTOMOD_RESULT.clear()
    _AUTOMOD_RESULT.update(values)


def _automod_ok(synced: int = 2, skipped: int = 1) -> None:
    _set_automod_result(
        ok=True,
        action="created",
        rule_id=4242,
        synced_count=synced,
        skipped_count=skipped,
        skipped_detail=[{"reason": "regex", "count": skipped, "examples": ["discord\\.gg/\\w+"]}],
        reason=None,
        notes=[],
    )


def test_filter_page_renders_automod_card_defaults(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/filter")
        assert page.status_code == 200
        assert "Discord AutoMod 同期" in page.text
        assert "OFF（既定）" in page.text
        assert "未作成" in page.text
        assert f'action="/guilds/{GOOD_GUILD}/filter/automod"' in page.text
        assert f'action="/guilds/{GOOD_GUILD}/filter/automod/sync"' in page.text
        assert "今すぐ同期する" in page.text
        assert "Bot が起動していないため" in page.text  # テストでは実行ランナーが無い
        # 管理ルールが無いうちは削除ボタンを出さない。
        assert f'action="/guilds/{GOOD_GUILD}/filter/automod/remove"' not in page.text


def test_filter_page_shows_automod_sync_state_skips_and_error(seeded, snapshot):  # noqa: F811
    async def seed(db: Database) -> None:
        await ngword_automod_service.update_settings(db, GOOD_GUILD, enabled=True)
        await ngword_automod_service.record_sync_success(
            db,
            GOOD_GUILD,
            rule_id=4242,
            synced_count=3,
            skipped_detail=[
                {"reason": ngword_automod_service.SKIP_REGEX, "count": 1, "examples": ["discord\\.gg/\\w+"]},
                {"reason": ngword_automod_service.SKIP_TOO_LONG, "count": 2, "examples": ["あ" * 20]},
            ],
        )
        await ngword_automod_service.record_sync_failure(db, GOOD_GUILD, error="Discord に接続できませんでした")

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/filter")
        text = page.text
        assert "ID 4242" in text
        assert "3 語" in text
        assert "正規表現は同期の対象外" in text
        assert "60 文字を超える" in text
        assert "Discord に接続できませんでした" in text
        assert f'action="/guilds/{GOOD_GUILD}/filter/automod/remove"' in text
        assert "✅ ON" in text


def test_filter_automod_toggle_requires_csrf_permission_and_saves(seeded, snapshot):  # noqa: F811
    _prepare_audit(seeded)
    _with_db(
        seeded,
        lambda db: audit_service.save_config(
            db, MANAGE_GUILD_ONLY, updated_by=1, log_channel_id=GENERAL_CHANNEL, enabled=True
        ),
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert (
            client.post(
                f"/guilds/{GOOD_GUILD}/filter/automod", data={"enabled": "1"}, follow_redirects=False
            ).status_code
            == 403
        )
        # 権限のないギルドは 403。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/filter/automod",
            data={"csrf": me["csrf"], "revision": "absent", "enabled": "1"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
        assert _automod(seeded, NO_PERMISSION_GUILD).enabled is False
        # MANAGE_GUILD だけでも保存できる（Bot 未起動なので初回同期は警告として案内）。
        allowed = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/filter/automod",
            data={"csrf": me["csrf"], "revision": "absent", "enabled": "1"},
            follow_redirects=False,
        )
        assert allowed.status_code == 302
        location = unquote_plus(allowed.headers["location"])
        assert "saved=1" in location
        assert "Bot が起動していません" in location
        assert _automod(seeded, MANAGE_GUILD_ONLY).enabled is True

        # チェックを外して送ると OFF に戻る。監査ログにも残る。
        current = _automod(seeded, MANAGE_GUILD_ONLY)
        off = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/filter/automod",
            data={"csrf": me["csrf"], "revision": current.updated_at or "absent"},
            follow_redirects=False,
        )
        assert off.status_code == 302 and "saved=1" in off.headers["location"]
        assert _automod(seeded, MANAGE_GUILD_ONLY).enabled is False
        assert _audit_actions(seeded, MANAGE_GUILD_ONLY).count("filter.automod_toggle") == 2
        events = _audit_events(seeded, "ngword_admin_action", MANAGE_GUILD_ONLY)
        assert any(e["detail"].get("summary") == "Discord AutoMod 自動同期の設定を変更" for e in events)


def test_filter_automod_toggle_on_runs_initial_sync_and_revision_conflict(seeded, snapshot, automod_runner):  # noqa: F811
    _automod_ok(synced=2, skipped=1)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod",
            data={"csrf": me["csrf"], "revision": "absent", "enabled": "1"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = unquote_plus(response.headers["location"])
        assert "初回同期: 2 語を Discord AutoMod に同期しました" in location
        assert automod_runner and automod_runner[0][0] == "ngword.automod_sync"
        assert automod_runner[0][1]["guild_id"] == GOOD_GUILD
        assert _automod(seeded).enabled is True

        # 古い revision での保存は 409（設定は変わらない）。
        stale = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod",
            data={"csrf": me["csrf"], "revision": "stale", "enabled": "0"},
            follow_redirects=False,
        )
        assert stale.status_code == 409
        assert _automod(seeded).enabled is True

        # 今すぐ同期の失敗は警告として画面に出る。
        _set_automod_result(ok=False, reason="Bot に「サーバー管理（Manage Server）」権限がありません。")
        fail = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod/sync",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert fail.status_code == 302
        assert "サーバー管理" in unquote_plus(fail.headers["location"])

        # OFF にするときは同期しない（管理ルールは残す）。
        current = _automod(seeded)
        off = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod",
            data={"csrf": me["csrf"], "revision": current.updated_at or "absent"},
            follow_redirects=False,
        )
        assert off.status_code == 302 and "saved=1" in off.headers["location"]
        assert "sync_error" not in off.headers["location"]
        assert _automod(seeded).enabled is False

        # 再度 ON にしたとき、初回同期が失敗しても設定は保存され、画面に警告が出る。
        current = _automod(seeded)
        _set_automod_result(ok=False, reason="Discord API で失敗しました（HTTP 500）。")
        fail_toggle = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod",
            data={"csrf": me["csrf"], "revision": current.updated_at or "absent", "enabled": "1"},
            follow_redirects=False,
        )
        assert fail_toggle.status_code == 302
        assert "saved=1" in fail_toggle.headers["location"]
        assert "初回同期に失敗しました" in unquote_plus(fail_toggle.headers["location"])
        assert _automod(seeded).enabled is True


def test_filter_automod_sync_route_calls_bot_action_and_reports(seeded, snapshot, automod_runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert (
            client.post(f"/guilds/{GOOD_GUILD}/filter/automod/sync", data={}, follow_redirects=False).status_code == 403
        )
        # 権限のないギルドは 403。
        assert (
            client.post(
                f"/guilds/{NO_PERMISSION_GUILD}/filter/automod/sync",
                data={"csrf": me["csrf"]},
                follow_redirects=False,
            ).status_code
            == 403
        )
        # Bot 未起動（ランナーなし）は理由を出す。
        bot_bridge.set_action_runner(None)
        stopped = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod/sync",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert stopped.status_code == 302
        assert "Bot が起動していない" in unquote_plus(stopped.headers["location"])

        # 成功時は通知と監査ログ。
        bot_bridge.set_action_runner(automod_runner_runner)  # type: ignore[arg-type]
        _automod_ok(synced=4, skipped=2)
        ok = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod/sync",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert ok.status_code == 302
        location = unquote_plus(ok.headers["location"])
        assert "4 語を Discord AutoMod に同期しました" in location
        assert "スキップ 2 件" in location
        # Bot 未起動の失敗 1 件 + 成功 1 件。
        assert _audit_actions(seeded).count("filter.automod_sync") == 2


async def automod_runner_runner(name: str, payload: dict) -> dict:
    return dict(_AUTOMOD_RESULT)


def test_filter_automod_sync_route_reports_failure(seeded, snapshot, automod_runner):  # noqa: F811
    _set_automod_result(ok=False, reason="Discord API で失敗しました（HTTP 429）。")
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod/sync",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = unquote_plus(response.headers["location"])
        assert "sync_error=" in location
        assert "HTTP 429" in location
        assert _audit_actions(seeded).count("filter.automod_sync") == 1
    assert automod_runner[-1][0] == "ngword.automod_sync"


def test_filter_automod_remove_route_calls_bot_action(seeded, snapshot, automod_runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        assert (
            client.post(f"/guilds/{GOOD_GUILD}/filter/automod/remove", data={}, follow_redirects=False).status_code
            == 403
        )
        _set_automod_result(ok=True, action="deleted", reason=None)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/automod/remove",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "管理ルールを削除しました" in unquote_plus(response.headers["location"])
        assert automod_runner[-1][0] == "ngword.automod_remove"
        assert _audit_actions(seeded).count("filter.automod_remove") == 1


def test_filter_words_add_autosyncs_when_enabled(seeded, snapshot, automod_runner):  # noqa: F811
    _automod_ok(synced=1, skipped=0)
    # 自動同期 OFF のときはランナーを呼ばない。
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GOOD_GUILD}/filter/words",
            data={"csrf": me["csrf"], "words": "ばか"},
            follow_redirects=False,
        )
        assert automod_runner == []
        # 自動同期 ON にしてから追加すると自動で同期し、画面に通知が出る。
        _with_db(
            seeded,
            lambda db: ngword_automod_service.update_settings(db, GOOD_GUILD, enabled=True),
        )
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/words",
            data={"csrf": me["csrf"], "words": "discord"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        location = unquote_plus(response.headers["location"])
        assert "Discord AutoMod 自動同期: 1 語を同期しました" in location
        assert automod_runner[-1][0] == "ngword.automod_sync"
        page = client.get(location)
        assert "Discord AutoMod 自動同期: 1 語を同期しました" in page.text

        # 単語の削除でも自動同期する。正規表現の削除では同期しない。
        _with_db(seeded, lambda db: ngword_service.add_regex(db, GOOD_GUILD, r"discord\\.gg/\\w+"))
        entry = next(e for e in _entries(seeded) if e.kind == ngword_service.KIND_WORD)
        before = len(automod_runner)
        client.post(
            f"/guilds/{GOOD_GUILD}/filter/delete",
            data={"csrf": me["csrf"], "entry_id": str(entry.id)},
            follow_redirects=False,
        )
        assert len(automod_runner) == before + 1
        regex_entry = next(e for e in _entries(seeded) if e.kind == ngword_service.KIND_REGEX)
        client.post(
            f"/guilds/{GOOD_GUILD}/filter/delete",
            data={"csrf": me["csrf"], "entry_id": str(regex_entry.id)},
            follow_redirects=False,
        )
        assert len(automod_runner) == before + 1

        # 除外チャンネルの変更でも自動同期する。
        current = _get_settings(seeded)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/filter/settings",
            data={
                "csrf": me["csrf"],
                "revision": current.updated_at or "absent",
                "enabled": "1",
                "action": current.action,
                "excluded_channel_ids": [str(GENERAL_CHANNEL)],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert len(automod_runner) == before + 2


def test_guild_settings_dry_run_change_autosyncs_automod(seeded, snapshot, automod_runner):  # noqa: F811
    """全体ドライランを変えると、自動同期が ON のギルドでは Discord AutoMod も同期し直す。"""
    _automod_ok(synced=1, skipped=0)
    _with_db(seeded, lambda db: ngword_automod_service.update_settings(db, GOOD_GUILD, enabled=True))
    current = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
    assert current.dry_run is True
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": me["csrf"], "revision": current.updated_at or "absent", "preset": current.preset},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        after = _with_db(seeded, lambda db: guild_settings.get_settings(db, GOOD_GUILD))
        assert after.dry_run is False
        assert automod_runner and automod_runner[-1][0] == "ngword.automod_sync"
        assert automod_runner[-1][1]["guild_id"] == GOOD_GUILD

        # 自動同期が OFF のギルドでは同期を呼ばない。
        _with_db(seeded, lambda db: ngword_automod_service.update_settings(db, GOOD_GUILD, enabled=False))
        before_calls = len(automod_runner)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={
                "csrf": me["csrf"],
                "revision": after.updated_at or "absent",
                "preset": after.preset,
                "dry_run": "1",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert len(automod_runner) == before_calls
