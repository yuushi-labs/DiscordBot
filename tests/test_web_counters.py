"""統計カウンターの Web ダッシュボード（`/guilds/{id}/counters`）のテスト。

- 画面が開けること・既定 OFF・上書きの警告・現在値プレビュー
- 設定の保存（ON/OFF・更新間隔）と revision による同時編集の検出
- 追加（最大 5 個・重複・チャンネル種別の検証）・編集・個別 ON/OFF・削除
- CSRF なし 403・権限のないギルド 403・`manage_guild` での操作・監査ログ
- Bot 起動中のライブ確認アクション（`counters.check_channel`）
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import counters as counters_service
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

GUILD = GOOD_GUILD
MANAGE_BOTH = 301
VC = 561
VC2 = 562
TEXT = 563
CATEGORY = 564


def _channel(channel_id: int, name: str, channel_type: str = "voice", *, bot_can_manage_channels: bool = True) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": channel_type,
        "private": False,
        "nsfw": False,
        "restricted": False,
        "bot_can_send": True,
        "bot_can_manage_channels": bot_can_manage_channels,
    }


def _guild_entry(guild_id: int, name: str, permission: int) -> dict:
    return {
        "id": guild_id,
        "name": name,
        "bot_top_role_position": 50,
        "bot_permissions": permission,
        "channels": [
            _channel(VC, "メンバー数"),
            _channel(VC2, "オンライン"),
            _channel(TEXT, "general", "text"),
            _channel(CATEGORY, "カテゴリ", "category"),
        ],
        "roles": [],
        "member_count": 12,
        "counter_stats": {
            "members": 12,
            "humans": 10,
            "bots": 2,
            "online": 4,
            "boosts": 3,
            "channels": 4,
            "roles": 6,
        },
    }


SNAPSHOT = {
    "ready": True,
    "guilds": [
        _guild_entry(GUILD, "管理サーバー", 8),
        _guild_entry(MANAGE_GUILD_ONLY, "管理権限", 32),
        _guild_entry(MANAGE_BOTH, "管理＋チャンネル", 48),
    ],
    "latency_ms": 5,
}


class BothPermissionsOAuth(FakeOAuth):
    """「サーバー管理」と「チャンネルの管理」を持つギルド（301）を足す。"""

    async def fetch_guilds(self, token: str) -> list[dict]:
        guilds = await super().fetch_guilds(token)
        guilds.append(
            {"id": str(MANAGE_BOTH), "name": "管理＋チャンネル", "permissions": "48", "icon": None, "owner": False}
        )
        return guilds


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _app(path: Path, oauth=None):
    return create_app(settings=web_settings(path.parent), oauth_client=oauth or FakeOAuth())


def _redirect_error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


def _revision(client: TestClient, guild_id: int = GUILD) -> int:
    page = client.get(f"/guilds/{guild_id}/counters")
    assert page.status_code == 200
    match = re.search(r'name="revision" value="(\d+)"', page.text)
    assert match is not None
    return int(match.group(1))


def _with_db(path: Path, callback):
    async def run():
        database = Database(path)
        await database.connect()
        try:
            return await callback(database)
        finally:
            await database.close()

    return asyncio.run(run())


def _audit_actions(path: Path, guild_id: int = GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT action FROM dashboard_audit_logs WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["action"]) for row in rows]

    return _with_db(path, read)


def _counter_events(path: Path, guild_id: int = GUILD) -> list[str]:
    async def read(db: Database) -> list[str]:
        cursor = await db.conn.execute(
            "SELECT event_type FROM audit_log_events WHERE guild_id = ? ORDER BY id ASC", (guild_id,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row["event_type"]) for row in rows]

    return _with_db(path, read)


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_counters_page_renders_defaults_and_warnings(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/counters")
        assert page.status_code == 200
        assert "統計カウンター" in page.text
        assert "既定 OFF" in page.text
        assert "上書きされます" in page.text
        assert f'action="/guilds/{GUILD}/counters"' in page.text
        assert f'action="/guilds/{GUILD}/counters/add"' in page.text
        assert 'name="revision" value="0"' in page.text
        assert "まだカウンターは登録されていません" in page.text
        assert "メンバー数（ボイス）" in page.text
        assert "general（テキスト）" in page.text
        # カテゴリは選択肢に含めない。
        assert "カテゴリ（" not in page.text
        # 機能設定のサブタブと索引にも載っている。
        assert "feature-tabs" in page.text
        features = client.get(f"/guilds/{GUILD}/features")
        assert f'href="/guilds/{GUILD}/counters"' in features.text
        assert "統計カウンター" in features.text


def test_counters_page_requires_guild_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/counters").status_code == 403
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/counters").status_code == 403


def test_counters_page_shows_preview_and_warning_state(seeded, snapshot):  # noqa: F811
    async def seed(db: Database) -> None:
        await counters_service.save_config(db, GUILD, enabled=True, updated_by=1)
        await counters_service.add_counter(db, GUILD, VC, "members", actor_id=1)

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/counters")
        assert page.status_code == 200
        # 現在値プレビュー（スナップショットの members=12 をテンプレートに当てる）。
        assert "👥 メンバー: 12" in page.text
        assert f'action="/guilds/{GUILD}/counters/{VC}"' in page.text
        assert f'action="/guilds/{GUILD}/counters/{VC}/toggle"' in page.text
        assert f'action="/guilds/{GUILD}/counters/{VC}/delete"' in page.text


# --------------------------------------------------------------------------- #
# 全体設定の保存
# --------------------------------------------------------------------------- #
def test_counters_settings_save_revision_and_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # CSRF なしは 403。
        assert client.post(f"/guilds/{GUILD}/counters", follow_redirects=False).status_code == 403
        # 権限のないギルドは 403（write_guild_access）。
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/counters",
            data={"csrf": me["csrf"], "revision": "0", "interval_minutes": "15"},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403

        saved = client.post(
            f"/guilds/{GUILD}/counters",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "interval_minutes": "10"},
            follow_redirects=False,
        )
        assert saved.status_code == 302
        assert "saved=1" in saved.headers["location"]
        config = _with_db(seeded, lambda db: counters_service.get_config(db, GUILD))
        assert config.enabled is True
        assert config.interval_seconds == 600
        assert config.revision == 1
        assert _audit_actions(seeded) == ["counters.update"]

        # 同じ内容では監査ログを増やさない。
        same = client.post(
            f"/guilds/{GUILD}/counters",
            data={"csrf": me["csrf"], "revision": "1", "enabled": "1", "interval_minutes": "10"},
            follow_redirects=False,
        )
        assert "saved=1" in same.headers["location"]
        assert _audit_actions(seeded) == ["counters.update"]

        # 古い revision は拒否する。
        stale = client.post(
            f"/guilds/{GUILD}/counters",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "0", "interval_minutes": "30"},
            follow_redirects=False,
        )
        assert "別の画面" in _redirect_error(stale)
        assert _with_db(seeded, lambda db: counters_service.get_config(db, GUILD)).enabled is True

        # 範囲外の更新間隔・revision 不正はエラー。
        bad_interval = client.post(
            f"/guilds/{GUILD}/counters",
            data={"csrf": me["csrf"], "revision": "1", "interval_minutes": "5"},
            follow_redirects=False,
        )
        assert "更新間隔" in _redirect_error(bad_interval)
        bad_revision = client.post(
            f"/guilds/{GUILD}/counters",
            data={"csrf": me["csrf"], "revision": "abc", "interval_minutes": "15"},
            follow_redirects=False,
        )
        assert "再読み込み" in _redirect_error(bad_revision)

        # MANAGE_GUILD だけ（MANAGE_CHANNELS なし）では操作できない。
        manage_only = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/counters",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "interval_minutes": "15"},
            follow_redirects=False,
        )
        assert "チャンネルの管理" in _redirect_error(manage_only)
        assert _with_db(seeded, lambda db: counters_service.get_config(db, MANAGE_GUILD_ONLY)).enabled is False

    # MANAGE_GUILD + MANAGE_CHANNELS なら操作できる（コマンドと同じ基準）。
    with TestClient(_app(seeded, oauth=BothPermissionsOAuth())) as client:
        me = login(client)
        manage_ok = client.post(
            f"/guilds/{MANAGE_BOTH}/counters",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "interval_minutes": "15"},
            follow_redirects=False,
        )
        assert "saved=1" in manage_ok.headers["location"], manage_ok.headers.get("location")
        added = client.post(
            f"/guilds/{MANAGE_BOTH}/counters/add",
            data={"csrf": me["csrf"], "revision": "1", "channel_id": str(VC), "kind": "members"},
            follow_redirects=False,
        )
        assert "saved=1" in added.headers["location"], added.headers.get("location")


def test_counters_settings_also_record_detailed_audit_event(seeded, snapshot):  # noqa: F811
    async def enable(db: Database) -> None:
        await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=555, enabled=True)

    _with_db(seeded, enable)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/counters",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1", "interval_minutes": "30"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert _counter_events(seeded) == ["counter_admin_action"]


# --------------------------------------------------------------------------- #
# 追加・編集・削除
# --------------------------------------------------------------------------- #
def test_counters_add_validates_and_saves(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        base = {"csrf": me["csrf"], "revision": "0"}

        # CSRF なしは 403。
        assert client.post(f"/guilds/{GUILD}/counters/add", follow_redirects=False).status_code == 403

        # チャンネル未指定。
        missing = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={**base, "channel_id": "", "kind": "members"},
            follow_redirects=False,
        )
        assert "チャンネル" in _redirect_error(missing)

        # テンプレートに {count} が無い。
        bad_template = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={**base, "channel_id": str(VC), "kind": "members", "template": "メンバー"},
            follow_redirects=False,
        )
        assert "{count}" in _redirect_error(bad_template)

        # 種類が不正。
        bad_kind = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={**base, "channel_id": str(VC), "kind": "weird"},
            follow_redirects=False,
        )
        assert "種類" in _redirect_error(bad_kind)

        # カテゴリは使えない。
        bad_type = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={**base, "channel_id": str(CATEGORY), "kind": "members"},
            follow_redirects=False,
        )
        assert "ボイス" in _redirect_error(bad_type)

        # 一覧に無いチャンネル ID。
        unknown = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={**base, "channel_id": "999999", "kind": "members"},
            follow_redirects=False,
        )
        assert "見つかりません" in _redirect_error(unknown)
        assert _with_db(seeded, lambda db: counters_service.list_counters(db, GUILD)) == []

        # 正常に追加（空のテンプレートは種類ごとの既定を使う）。
        ok = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={**base, "channel_id": str(VC), "kind": "members", "template": ""},
            follow_redirects=False,
        )
        assert ok.status_code == 302
        assert "saved=1" in ok.headers["location"]
        counter = _with_db(seeded, lambda db: counters_service.get_counter(db, GUILD, VC))
        assert counter is not None
        assert counter.kind == "members"
        assert counter.template == counters_service.DEFAULT_TEMPLATES["members"]
        assert _audit_actions(seeded) == ["counters.add"]

        # 同じチャンネルは重複できない。
        revision = _revision(client)
        duplicate = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={"csrf": me["csrf"], "revision": str(revision), "channel_id": str(VC), "kind": "bots"},
            follow_redirects=False,
        )
        assert "すでにカウンター" in _redirect_error(duplicate)

        # 一覧に無い ID はスナップショット検証で拒否される（上限は次のテストで確認する）。
        revision = _revision(client)
        not_in_snapshot = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={"csrf": me["csrf"], "revision": str(revision), "channel_id": "8888", "kind": "members"},
            follow_redirects=False,
        )
        assert "見つかりません" in _redirect_error(not_in_snapshot)


def test_counters_add_limit_is_enforced_by_service_in_web(seeded, snapshot):  # noqa: F811
    """スナップショットに 6 チャンネルあるとき、Web から 6 個目を追加できない。"""
    channels = [_channel(VC + index, f"counter-{index}") for index in range(6)]
    extra = _guild_entry(GUILD, "管理サーバー", 8)
    extra["channels"] = channels
    bot_bridge.set_snapshot({"ready": True, "guilds": [extra], "latency_ms": 5})

    with TestClient(_app(seeded)) as client:
        me = login(client)
        revision = _revision(client)
        assert revision == 0
        for index in range(5):
            response = client.post(
                f"/guilds/{GUILD}/counters/add",
                data={
                    "csrf": me["csrf"],
                    "revision": str(revision),
                    "channel_id": str(VC + index),
                    "kind": "members",
                },
                follow_redirects=False,
            )
            assert "saved=1" in response.headers["location"], response.headers.get("location")
            revision += 1
        sixth = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={"csrf": me["csrf"], "revision": str(revision), "channel_id": str(VC + 5), "kind": "members"},
            follow_redirects=False,
        )
        assert "最大" in _redirect_error(sixth)
        assert _with_db(seeded, lambda db: counters_service.count_counters(db, GUILD)) == 5


def test_counters_edit_toggle_delete_and_revision(seeded, snapshot):  # noqa: F811
    async def seed(db: Database) -> None:
        await counters_service.add_counter(db, GUILD, VC, "members", actor_id=1)

    _with_db(seeded, seed)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        revision = _revision(client)

        # 編集（古い revision は拒否）。
        stale = client.post(
            f"/guilds/{GUILD}/counters/{VC}",
            data={"csrf": me["csrf"], "revision": "0", "kind": "online", "template": "🟢 オンライン: {count}"},
            follow_redirects=False,
        )
        assert "別の画面" in _redirect_error(stale)
        edited = client.post(
            f"/guilds/{GUILD}/counters/{VC}",
            data={
                "csrf": me["csrf"],
                "revision": str(revision),
                "kind": "online",
                "template": "🟢 オンライン: {count}",
            },
            follow_redirects=False,
        )
        assert "saved=1" in edited.headers["location"]
        counter = _with_db(seeded, lambda db: counters_service.get_counter(db, GUILD, VC))
        assert counter is not None
        assert counter.kind == "online"
        assert counter.template == "🟢 オンライン: {count}"
        assert _audit_actions(seeded) == ["counters.edit"]

        # 登録されていないチャンネル。
        revision = _revision(client)
        missing = client.post(
            f"/guilds/{GUILD}/counters/9999",
            data={"csrf": me["csrf"], "revision": str(revision), "kind": "online", "template": "x {count}"},
            follow_redirects=False,
        )
        assert "登録されていません" in _redirect_error(missing)

        # 個別 ON/OFF。
        revision = _revision(client)
        toggled = client.post(
            f"/guilds/{GUILD}/counters/{VC}/toggle",
            data={"csrf": me["csrf"], "revision": str(revision), "state": "off"},
            follow_redirects=False,
        )
        assert "saved=1" in toggled.headers["location"]
        counter = _with_db(seeded, lambda db: counters_service.get_counter(db, GUILD, VC))
        assert counter is not None and counter.enabled is False
        assert _audit_actions(seeded)[-1] == "counters.toggle"

        revision = _revision(client)
        bad_state = client.post(
            f"/guilds/{GUILD}/counters/{VC}/toggle",
            data={"csrf": me["csrf"], "revision": str(revision), "state": "maybe"},
            follow_redirects=False,
        )
        assert "状態" in _redirect_error(bad_state)

        # 削除。
        revision = _revision(client)
        deleted = client.post(
            f"/guilds/{GUILD}/counters/{VC}/delete",
            data={"csrf": me["csrf"], "revision": str(revision)},
            follow_redirects=False,
        )
        assert "saved=1" in deleted.headers["location"]
        assert _with_db(seeded, lambda db: counters_service.get_counter(db, GUILD, VC)) is None
        assert _audit_actions(seeded)[-1] == "counters.remove"

        # 2 回目の削除は「登録されていません」。
        revision = _revision(client)
        again = client.post(
            f"/guilds/{GUILD}/counters/{VC}/delete",
            data={"csrf": me["csrf"], "revision": str(revision)},
            follow_redirects=False,
        )
        assert "登録されていません" in _redirect_error(again)


def test_counters_edit_toggle_delete_require_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.post(f"/guilds/{GUILD}/counters/{VC}", follow_redirects=False).status_code == 403
        assert client.post(f"/guilds/{GUILD}/counters/{VC}/toggle", follow_redirects=False).status_code == 403
        assert client.post(f"/guilds/{GUILD}/counters/{VC}/delete", follow_redirects=False).status_code == 403


# --------------------------------------------------------------------------- #
# Bot 起動中のライブ確認（Bot アクション）
# --------------------------------------------------------------------------- #
def test_counters_add_uses_live_channel_check_when_bot_running(seeded, snapshot):  # noqa: F811
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"checked": True, "problem": None}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={"csrf": me["csrf"], "revision": "0", "channel_id": str(VC), "kind": "members"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert calls and calls[0][0] == "counters.check_channel"
    assert calls[0][1] == {"guild_id": GUILD, "channel_id": VC}


def test_counters_add_rejects_when_live_check_reports_problem(seeded, snapshot):  # noqa: F811
    async def runner(_name: str, _payload: dict) -> dict:
        return {"checked": True, "problem": "Bot にそのチャンネルの「チャンネルの管理」権限がありません。"}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={"csrf": me["csrf"], "revision": "0", "channel_id": str(VC), "kind": "members"},
            follow_redirects=False,
        )
        assert "チャンネルの管理" in _redirect_error(response)
    assert _with_db(seeded, lambda db: counters_service.list_counters(db, GUILD)) == []


def test_counters_add_falls_back_to_snapshot_when_live_check_unavailable(seeded, snapshot):  # noqa: F811
    async def runner(_name: str, _payload: dict) -> dict:
        return {"checked": False, "problem": None}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={"csrf": me["csrf"], "revision": "0", "channel_id": str(VC), "kind": "members"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert _with_db(seeded, lambda db: counters_service.count_counters(db, GUILD)) == 1


def test_counters_add_rejects_snapshot_without_bot_permission(seeded, snapshot):  # noqa: F811
    """Bot 未起動時のスナップショット検証で、Bot が管理できないチャンネルを拒否する。"""
    entry = _guild_entry(GUILD, "管理サーバー", 8)
    entry["channels"] = [_channel(VC, "制限チャンネル", bot_can_manage_channels=False)]
    bot_bridge.set_snapshot({"ready": False, "guilds": [entry], "latency_ms": None})
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/counters/add",
            data={"csrf": me["csrf"], "revision": "0", "channel_id": str(VC), "kind": "members"},
            follow_redirects=False,
        )
        assert "チャンネルの管理" in _redirect_error(response)
    assert _with_db(seeded, lambda db: counters_service.list_counters(db, GUILD)) == []


def test_counters_page_marks_preview_as_last_value_when_no_current_stats(seeded, snapshot):  # noqa: F811
    """スナップショットに現在値が無いときは、最後に記録した値であることを画面に出す。"""

    async def seed(db: Database) -> None:
        await counters_service.add_counter(db, GUILD, VC, "online", actor_id=1)
        counter = await counters_service.get_counter(db, GUILD, VC)
        assert counter is not None
        await counters_service.mark_edited(
            db, counter.id, value=7, name="🟢 オンライン: 7", at="2026-12-24T00:00:00+00:00"
        )

    _with_db(seeded, seed)
    entry = _guild_entry(GUILD, "管理サーバー", 8)
    entry.pop("counter_stats")
    bot_bridge.set_snapshot({"ready": True, "guilds": [entry], "latency_ms": 5})
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/counters")
        assert page.status_code == 200
        assert "🟢 オンライン: 7" in page.text
        assert "前回の値" in page.text


def test_bridge_snapshot_uses_counters_cache_instead_of_scanning_all_guilds(monkeypatch):
    """bridge_snapshot は全ギルドのメンバーを数えず、カウンターのキャッシュだけを載せる。"""
    from types import SimpleNamespace

    import main as main_module

    class FakeCounterCog:
        def web_stats(self, guild_id: int):
            return {"members": 5, "online": 2} if guild_id == 100 else None

    class FakeBot:
        latency = 10.0
        user = None
        guilds = [SimpleNamespace(id=100, name="A"), SimpleNamespace(id=200, name="B")]

        def is_ready(self) -> bool:
            return True

        def get_cog(self, name: str):
            return FakeCounterCog() if name == "Counters" else None

    monkeypatch.setattr(main_module, "guild_validation_snapshot", lambda guild: {"id": guild.id, "name": guild.name})
    snapshot = main_module.bridge_snapshot(FakeBot())  # type: ignore[arg-type]
    first, second = snapshot["guilds"]
    assert first["counter_stats"] == {"members": 5, "online": 2}
    assert "counter_stats" not in second


# --------------------------------------------------------------------------- #
# ドキュメント同期
# --------------------------------------------------------------------------- #
def test_feature_docs_list_counters():
    root = Path(__file__).resolve().parents[1]
    readme = (root / "web" / "README.md").read_text(encoding="utf-8")
    spec = (root / "SPEC.md").read_text(encoding="utf-8")
    assert "/counters" in readme
    assert "統計カウンター" in readme
    assert "統計カウンター" in spec
