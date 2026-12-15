"""Web ダッシュボードの警告ルール（警告の累積オート処置）画面のテスト。

- 画面が開けること・権限のないギルドは 403
- Discord の `/warnrule` と同じ権限（`manage_guild`）・入力の検証
- 作成は既定 OFF・CSRF なしの拒否・同時編集（`revision`）の検出
- ON/OFF・削除と監査ログ
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, warn_escalation
from services import dashboard as dashboard_service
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
SNAPSHOT = {
    "ready": True,
    "guilds": [
        {"id": GUILD, "name": "管理サーバー", "bot_top_role_position": 50, "channels": [], "roles": []},
    ],
    "latency_ms": 5,
}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _run(coro):
    return asyncio.run(coro)


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


async def _rules(path: Path, *, guild_id: int = GUILD):
    database = Database(path)
    await database.connect()
    try:
        return await warn_escalation.list_rules(database, guild_id)
    finally:
        await database.close()


async def _audit_actions(path: Path) -> list[str]:
    database = Database(path)
    await database.connect()
    try:
        rows = await dashboard_service.list_logs(database, GUILD, limit=20)
        return [row.action for row in rows]
    finally:
        await database.close()


async def _create_rule_for(path: Path, guild_id: int, *, threshold: int = 3, **kwargs):
    database = Database(path)
    await database.connect()
    try:
        return await warn_escalation.create_rule(database, guild_id=guild_id, threshold=threshold, **kwargs)
    finally:
        await database.close()


async def _seed_rule(path: Path, *, threshold: int = 3, **kwargs) -> int:
    database = Database(path)
    await database.connect()
    try:
        rule = await warn_escalation.create_rule(
            database, guild_id=GUILD, threshold=threshold, action="timeout", duration_seconds=600, **kwargs
        )
        return rule.id
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_warn_page_renders_with_the_feature_tabs(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.get(f"/guilds/{GUILD}/warn")
    assert response.status_code == 200, response.text
    assert "警告ルール" in response.text
    assert "feature-tabs" in response.text
    assert "🧩 機能設定" in response.text
    assert "まだルールがありません" in response.text


def test_warn_page_is_403_without_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/warn").status_code == 403


def test_warn_page_shows_the_per_action_permissions(seeded, snapshot):  # noqa: F811
    """ルールの変更に必要な権限を、「サーバー管理」だけでなく処置ごとの権限も分かる形で出す。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/warn").text
    assert "MANAGE_GUILD" in page and "サーバー管理" in page
    # タイムアウト・キック・BAN のそれぞれの Discord 権限も示す（ルールの変更に必要）。
    for label in ("メンバーをタイムアウト", "メンバーをキック", "メンバーをBAN"):
        assert label in page, label
    for permission in ("MODERATE_MEMBERS", "KICK_MEMBERS", "BAN_MEMBERS"):
        assert permission in page, permission
    assert "ON/OFF" in page, "ON/OFF の切り替えにも同じ権限が要ることを伝える"
    # 結果不明は画面から状態を書き換えず、Discord と `/history` で確かめる運用を案内する。
    assert "別の状態に書き換える機能はありません" in page
    assert "/history" in page


# --------------------------------------------------------------------------- #
# 追加
# --------------------------------------------------------------------------- #
def test_create_is_off_and_records_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn",
            data={
                "csrf": me["csrf"],
                "threshold": "3",
                "window_days": "30",
                "action": "timeout",
                "duration_value": "10",
                "duration_unit": "minutes",
                "reason": "荒らし行為",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    rules = _run(_rules(seeded))
    assert len(rules) == 1
    rule = rules[0]
    assert (rule.threshold, rule.window_days, rule.action, rule.duration_seconds) == (3, 30, "timeout", 600)
    assert rule.enabled is False, "作成しただけでは OFF"
    assert rule.reason == "荒らし行為"
    assert "warn_rule.create" in _run(_audit_actions(seeded))


def test_create_validates_the_duration_and_threshold(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        short = client.post(
            f"/guilds/{GUILD}/warn",
            data={
                "csrf": me["csrf"],
                "threshold": "3",
                "window_days": "0",
                "action": "timeout",
                "duration_value": "19",
                "duration_unit": "seconds",
            },
            follow_redirects=False,
        )
        assert "タイムアウト" in _error(short)
        zero = client.post(
            f"/guilds/{GUILD}/warn",
            data={"csrf": me["csrf"], "threshold": "0", "window_days": "0", "action": "kick"},
            follow_redirects=False,
        )
        assert "しきい値" in _error(zero)
        unknown = client.post(
            f"/guilds/{GUILD}/warn",
            data={"csrf": me["csrf"], "threshold": "4", "window_days": "0", "action": "mute"},
            follow_redirects=False,
        )
        assert "処置" in _error(unknown)
    assert _run(_rules(seeded)) == []


def test_create_requires_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn",
            data={"threshold": "3", "window_days": "0", "action": "kick"},
            follow_redirects=False,
        )
        assert response.status_code == 403
    assert _run(_rules(seeded)) == []


def test_manage_guild_without_the_action_permission_is_refused(seeded, snapshot):  # noqa: F811
    """ "サーバー管理" だけでは BAN / キック / タイムアウトのルールを作れない（Bot の権限で実行するため）。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/warn",
            data={"csrf": me["csrf"], "threshold": "5", "window_days": "0", "action": "kick"},
            follow_redirects=False,
        )
        assert "「メンバーをキック」の権限がない" in _error(response)
    assert _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY)) == []


# --------------------------------------------------------------------------- #
# 変更・ON/OFF・削除
# --------------------------------------------------------------------------- #
def test_save_updates_the_rule_and_rejects_a_stale_form(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "threshold": "5",
                "window_days": "7",
                "action": "ban",
                "duration_value": "10",
                "duration_unit": "minutes",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        # 送信済みの revision（1）で、もう一度送ると拒否される。
        stale = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "threshold": "2",
                "window_days": "0",
                "action": "kick",
            },
            follow_redirects=False,
        )
        assert "変更されました" in _error(stale)
    rules = _run(_rules(seeded))
    assert [(rule.threshold, rule.window_days, rule.action, rule.duration_seconds) for rule in rules] == [
        (5, 7, "ban", 0)
    ]


def test_toggle_uses_the_state_on_the_form(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        on = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": "1"},
            follow_redirects=False,
        )
        assert "saved=1" in on.headers["location"]
        assert _run(_rules(seeded))[0].enabled is True
        # 画面が古い（すでに ON）ときは、押し間違いで OFF にしない。
        stale = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": "1"},
            follow_redirects=False,
        )
        assert "すでに ON" in _error(stale)
        assert _run(_rules(seeded))[0].enabled is True
        off = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "off", "revision": "2"},
            follow_redirects=False,
        )
        assert "saved=1" in off.headers["location"]
    assert _run(_rules(seeded))[0].enabled is False
    assert "warn_rule.toggle" in _run(_audit_actions(seeded))


def test_delete_removes_the_rule_and_records_audit(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/delete",
            data={"csrf": me["csrf"], "revision": "1"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert _run(_rules(seeded)) == []
    assert "warn_rule.delete" in _run(_audit_actions(seeded))


def test_actions_require_manage_guild(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        for path, payload in (
            (f"/guilds/{NO_PERMISSION_GUILD}/warn", {"threshold": "3", "action": "kick"}),
            (f"/guilds/{NO_PERMISSION_GUILD}/warn/{rule_id}", {"threshold": "4", "action": "kick"}),
            (f"/guilds/{NO_PERMISSION_GUILD}/warn/{rule_id}/toggle", {"state": "on"}),
            (f"/guilds/{NO_PERMISSION_GUILD}/warn/{rule_id}/delete", {}),
        ):
            response = client.post(path, data={"csrf": me["csrf"], **payload}, follow_redirects=False)
            assert response.status_code == 403, path


def test_missing_or_stale_revision_is_rejected(seeded, snapshot):  # noqa: F811
    """世代が無い・古いリクエストでは、保存・ON/OFF・削除をしない（同時編集をすり抜けさせない）。"""
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        base = {
            "csrf": me["csrf"],
            "threshold": "3",
            "window_days": "0",
            "action": "timeout",
            "duration_value": "10",
            "duration_unit": "minutes",
        }
        missing = client.post(f"/guilds/{GUILD}/warn/{rule_id}", data=base, follow_redirects=False)
        assert "読み込み直して" in _error(missing)
        stale = client.post(f"/guilds/{GUILD}/warn/{rule_id}", data={**base, "revision": "9"}, follow_redirects=False)
        assert "変更されました" in _error(stale)

        no_revision_toggle = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle", data={"csrf": me["csrf"], "state": "on"}, follow_redirects=False
        )
        assert "読み込み直して" in _error(no_revision_toggle)
        stale_toggle = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": "9"},
            follow_redirects=False,
        )
        assert "変更されました" in _error(stale_toggle)

        no_revision_delete = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/delete", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "読み込み直して" in _error(no_revision_delete)
        stale_delete = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/delete",
            data={"csrf": me["csrf"], "revision": "9"},
            follow_redirects=False,
        )
        assert "変更されました" in _error(stale_delete)

    rules = _run(_rules(seeded))
    assert len(rules) == 1 and rules[0].enabled is False and rules[0].revision == 1


def test_toggle_requires_the_permission_of_the_rule_action(seeded, snapshot):  # noqa: F811
    """BAN の権限が無い `MANAGE_GUILD` 保持者は、BAN のルールを ON にできない。"""
    _run(_create_rule_for(seeded, MANAGE_GUILD_ONLY, action="ban"))
    rules = _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))
    rule_id = rules[0].id
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": rules[0].revision},
            follow_redirects=False,
        )
        assert "「メンバーをBAN」の権限がない" in _error(response)
    stored = _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))[0]
    assert stored.enabled is False


async def _seed_firing(path: Path, *, status: str, reason: str, user_id: int = 777) -> None:
    database = Database(path)
    await database.connect()
    try:
        now = "2026-12-15T00:00:00+00:00"
        await database.write(
            "INSERT INTO warn_rule_firings (guild_id, rule_id, user_id, threshold, warn_count, action,"
            " duration_seconds, status, reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (GUILD, 1, user_id, 3, 3, "kick", 0, status, reason, now, now),
        )
    finally:
        await database.close()


def test_delete_requires_the_permission_of_the_rule_action(seeded, snapshot):  # noqa: F811
    """BAN の権限が無い `MANAGE_GUILD` 保持者は、BAN のルールを削除できない。"""
    _run(_create_rule_for(seeded, MANAGE_GUILD_ONLY, action="ban"))
    rules = _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))
    rule_id = rules[0].id
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/warn/{rule_id}/delete",
            data={"csrf": me["csrf"], "revision": rules[0].revision},
            follow_redirects=False,
        )
        assert "「メンバーをBAN」の権限がない" in _error(response)
    assert len(_run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))) == 1, "権限が無いと削除できない"


def test_recent_firings_show_the_uncertain_result_and_how_to_check(seeded, snapshot):  # noqa: F811
    """結果不明（要確認）の発動は、状態・対象・処置・理由・確認方法が画面で読める。"""
    _run(
        _seed_firing(
            seeded,
            status="uncertain",
            reason="Discord への処置の応答を確認できませんでした（実行された可能性があります）。",
        )
    )
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/warn")
    assert page.status_code == 200, page.text
    assert "結果不明（要確認）" in page.text
    assert "777" in page.text and "キック" in page.text
    assert "応答を確認できませんでした" in page.text
    assert "タイムアウト・退出・BAN の有無をサーバーで確認してください" in page.text
