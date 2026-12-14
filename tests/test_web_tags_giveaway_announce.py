"""Web ダッシュボードの機能設定（タグ・抽選・定期アナウンス）のテスト。

- 各画面が開けること・権限のないギルドは 403
- Discord のコマンドと同じ権限・検証（タグの作者/「メッセージの管理」、抽選の `manage_guild`）
- CSRF なしの拒否
- Bot 未起動時の扱い（抽選・テスト送信は実行しない理由を返す）
- 定期アナウンスの作成（既定 OFF）・ON/OFF・更新・削除・タイムゾーン検証
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import announce as announce_service
from services import bot_bridge
from services import dashboard as dashboard_service
from services import giveaway as giveaway_service
from services import tags as tag_service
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
CHANNEL = 561
LOG_CHANNEL = 555


def _channel(channel_id: int, name: str, *, private: bool = False, bot_can_send: bool = True) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": "text",
        "private": private,
        "nsfw": False,
        "restricted": False,
        "bot_can_send": bot_can_send,
    }


SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "channels": [
                _channel(CHANNEL, "chat"),
                _channel(562, "no-post", bot_can_send=False),
                {"id": 560, "name": "voice", "type": "voice", "private": False, "nsfw": False, "restricted": False},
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
                    "id": 77,
                    "name": "@everyone",
                    "position": 0,
                    "permissions": 0,
                    "managed": False,
                    "is_default": True,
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
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


@pytest.fixture
def runner(snapshot):
    """Bot の操作ランナー（呼ばれた操作と payload を記録する）。"""
    calls: list[tuple[str, dict]] = []

    async def fake(action: str, payload: dict) -> dict:
        calls.append((action, payload))
        if action == "giveaway.create":
            return {
                "ok": True,
                "message_id": 900,
                "channel_id": payload.get("channel_id"),
                "ends_at": "2026-12-16T00:00:00+00:00",
            }
        if action == "giveaway.edit":
            return {"ok": True, "prize": payload.get("prize") or "景品", "winners": payload.get("winners") or 1}
        if action == "giveaway.end":
            return {"ok": True, "winners": [7], "won": 1}
        if action == "giveaway.reroll":
            return {"ok": True, "winners": [8], "won": 1}
        if action == "announce.test":
            return {"ok": True, "channel_id": CHANNEL}
        return {"ok": False, "reason": "未対応"}

    bot_bridge.set_action_runner(fake)
    return calls


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


def _run(coro):
    return asyncio.run(coro)


async def _edit_announcement(path: Path, announcement_id: int, **changes):
    """テストの準備として、Bot 側（サービス）からアナウンスを変更する。"""
    database = Database(path)
    await database.connect()
    try:
        return await announce_service.update(database, GUILD, announcement_id, **changes)
    finally:
        await database.close()


async def _tags(path: Path, *, guild_id: int = GUILD):
    database = Database(path)
    await database.connect()
    try:
        return await tag_service.list_tags(database, guild_id)
    finally:
        await database.close()


async def _announcements(path: Path):
    database = Database(path)
    await database.connect()
    try:
        return await announce_service.list_all(database, GUILD)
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


async def _seed_tag(path: Path, name: str, content: str, author_id: int, *, guild_id: int = GUILD) -> None:
    database = Database(path)
    await database.connect()
    try:
        await tag_service.set_tag(database, guild_id=guild_id, name=name, content=content, author_id=author_id)
    finally:
        await database.close()


async def _seed_giveaway(path: Path, message_id: int, prize: str) -> None:
    database = Database(path)
    await database.connect()
    try:
        await giveaway_service.create(
            database,
            message_id=message_id,
            guild_id=GUILD,
            channel_id=CHANNEL,
            host_id=1,
            prize=prize,
            seconds=3600,
            winners=2,
        )
        await giveaway_service.join(database, message_id, 7)
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_new_feature_pages_render(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        for page, marker in (("tags", "カスタムタグ"), ("giveaway", "抽選"), ("announce", "定期アナウンス")):
            response = client.get(f"/guilds/{GUILD}/{page}")
            assert response.status_code == 200, (page, response.text)
            assert marker in response.text
            assert "feature-tabs" in response.text
            assert "🧩 機能設定" in response.text


def test_new_feature_pages_reject_a_guild_without_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        for page in ("tags", "giveaway", "announce"):
            assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/{page}").status_code == 403


# --------------------------------------------------------------------------- #
# タグ
# --------------------------------------------------------------------------- #
def test_tag_create_saves_and_records_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tags",
            data={"csrf": me["csrf"], "name": "rules", "content": "ルールはこちら"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    tags = _run(_tags(seeded))
    assert [(tag.name, tag.content, tag.author_id) for tag in tags] == [("rules", "ルールはこちら", 1)]
    assert "tag.update" in _run(_audit_actions(seeded))


def test_tag_create_requires_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(
            f"/guilds/{GUILD}/tags", data={"name": "rules", "content": "本文"}, follow_redirects=False
        )
        assert response.status_code == 403
    assert _run(_tags(seeded)) == []


def test_tag_update_rejects_a_tag_written_by_someone_else_without_manage_messages(seeded, snapshot):  # noqa: F811
    _run(_seed_tag(seeded, "other", "元の本文", author_id=999, guild_id=MANAGE_GUILD_ONLY))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # 管理権限（MANAGE_GUILD のみ・「メッセージの管理」なし）では上書きできない。
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/tags",
            data={"csrf": me["csrf"], "name": "other", "content": "書き換え"},
            follow_redirects=False,
        )
        assert "別の人が登録したタグ" in _error(response)
    assert [tag.content for tag in _run(_tags(seeded, guild_id=MANAGE_GUILD_ONLY))] == ["元の本文"]


def test_tag_update_allows_administrators_to_overwrite(seeded, snapshot):  # noqa: F811
    _run(_seed_tag(seeded, "other", "元の本文", author_id=999))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tags",
            data={"csrf": me["csrf"], "name": "other", "content": "管理者が更新"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert [tag.content for tag in _run(_tags(seeded))] == ["管理者が更新"]


def test_tag_delete_requires_author_or_manage_messages(seeded, snapshot):  # noqa: F811
    _run(_seed_tag(seeded, "other", "本文", author_id=999, guild_id=MANAGE_GUILD_ONLY))
    _run(_seed_tag(seeded, "other", "本文", author_id=999))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/tags/other/delete",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert "削除できるのは登録した本人" in _error(response)
        assert [tag.name for tag in _run(_tags(seeded, guild_id=MANAGE_GUILD_ONLY))] == ["other"]
        # 管理者なら削除できる。
        response = client.post(f"/guilds/{GUILD}/tags/other/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "saved=1" in response.headers["location"]
    assert _run(_tags(seeded)) == []


def test_tag_rejects_an_invalid_name(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tags",
            data={"csrf": me["csrf"], "name": "Bad Name", "content": "本文"},
            follow_redirects=False,
        )
        assert "タグ名" in _error(response)
    assert _run(_tags(seeded)) == []


# --------------------------------------------------------------------------- #
# 抽選
# --------------------------------------------------------------------------- #
def test_giveaway_page_lists_giveaways(seeded, snapshot):  # noqa: F811
    _run(_seed_giveaway(seeded, 900, "Amazon ギフト"))
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/giveaway")
        assert page.status_code == 200
        assert "Amazon ギフト" in page.text
        assert "参加 1 人" in page.text
        assert "すぐに締め切る" in page.text


def test_giveaway_create_calls_the_bot_and_records_audit(seeded, snapshot, runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/giveaway",
            data={
                "csrf": me["csrf"],
                "prize": "景品",
                "when": "30m",
                "winners": "1",
                "channel_id": str(CHANNEL),
                "required_role_id": "1",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert [name for name, _ in runner] == ["giveaway.create"]
    payload = runner[0][1]
    assert payload["seconds"] == 1800
    assert payload["required_role_id"] == 1
    assert "giveaway.create" in _run(_audit_actions(seeded))


def test_giveaway_without_the_bot_reports_why(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/giveaway",
            data={"csrf": me["csrf"], "prize": "景品", "when": "1h", "winners": "1", "channel_id": str(CHANNEL)},
            follow_redirects=False,
        )
        assert "Bot が起動していない" in _error(response)


def test_giveaway_actions_require_manage_guild(seeded, snapshot, runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/giveaway",
            data={"csrf": me["csrf"], "prize": "景品", "when": "1h", "winners": "1", "channel_id": str(CHANNEL)},
            follow_redirects=False,
        )
        assert response.status_code == 403
    assert runner == []


def test_giveaway_edit_end_and_reroll_use_the_bot(seeded, snapshot, runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        edit = client.post(
            f"/guilds/{GUILD}/giveaway/900/edit",
            data={"csrf": me["csrf"], "prize": "新しい景品", "winners": "", "extend": "15"},
            follow_redirects=False,
        )
        assert "saved=1" in edit.headers["location"]
        end = client.post(f"/guilds/{GUILD}/giveaway/900/end", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "saved=1" in end.headers["location"]
        reroll = client.post(f"/guilds/{GUILD}/giveaway/900/reroll", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "saved=1" in reroll.headers["location"]
    assert [name for name, _ in runner] == ["giveaway.edit", "giveaway.end", "giveaway.reroll"]
    assert runner[0][1]["extend_seconds"] == 900
    assert {"giveaway.edit", "giveaway.end", "giveaway.reroll"} <= set(_run(_audit_actions(seeded)))


def test_giveaway_edit_reports_when_discord_could_not_be_updated(seeded, snapshot):  # noqa: F811
    """DB の保存と Discord への反映を分けて伝える（反映できていないのに成功と言わない）。"""

    async def partial(action: str, payload: dict) -> dict:
        return {"ok": True, "prize": "景品", "winners": 1, "applied": False}

    bot_bridge.set_action_runner(partial)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/giveaway/900/edit",
            data={"csrf": me["csrf"], "prize": "景品"},
            follow_redirects=False,
        )
        location = response.headers["location"]
        assert "warning=" in location and "Discord" in unquote(location)
    assert "giveaway.edit" in _run(_audit_actions(seeded))


def test_giveaway_edit_without_changes_is_rejected(seeded, snapshot, runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/giveaway/900/edit",
            data={"csrf": me["csrf"], "prize": "", "winners": "", "extend": ""},
            follow_redirects=False,
        )
        assert "どれかを指定" in _error(response)
    assert runner == []


# --------------------------------------------------------------------------- #
# 定期アナウンス
# --------------------------------------------------------------------------- #
def test_announce_create_is_off_and_records_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "朝のあいさつ",
                "channel_id": str(CHANNEL),
                "timezone": "Asia/Tokyo",
                "schedule_kind": "daily",
                "time": "09:00",
                "title": "",
                "content": "おはようございます！",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
    items = _run(_announcements(seeded))
    assert len(items) == 1
    assert items[0].enabled is False
    assert items[0].next_run_at is None
    assert items[0].schedule == "daily 09:00"
    assert "announce.create" in _run(_audit_actions(seeded))


def test_announce_create_rejects_an_unknown_timezone(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "zone",
                "channel_id": str(CHANNEL),
                "timezone": "Nowhere/Land",
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        assert "タイムゾーン" in _error(response)
    assert _run(_announcements(seeded)) == []


def test_announce_create_rejects_a_channel_outside_the_server(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "missing",
                "channel_id": "999999",
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        assert "テキストチャンネル" in _error(response)


def test_announce_create_requires_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "name": "x",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        assert response.status_code == 403


def test_announce_toggle_sets_the_next_run_and_can_stop(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "weekly",
                "channel_id": str(CHANNEL),
                "schedule_kind": "weekly",
                "weekday": "mon",
                "time": "18:30",
                "content": "週次のお知らせ",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        on = client.post(
            f"/guilds/{GUILD}/announce/{item.id}/toggle",
            data={"csrf": me["csrf"], "state": "on"},
            follow_redirects=False,
        )
        assert "saved=1" in on.headers["location"], on.headers["location"]
        stored = _run(_announcements(seeded))[0]
        assert stored.enabled is True
        assert stored.next_run_at is not None
        assert stored.schedule == "weekly mon 18:30"
        off = client.post(
            f"/guilds/{GUILD}/announce/{item.id}/toggle",
            data={"csrf": me["csrf"], "state": "off"},
            follow_redirects=False,
        )
        assert "saved=1" in off.headers["location"]
        stored = _run(_announcements(seeded))[0]
        assert stored.enabled is False
        assert stored.next_run_at is None


def test_announce_toggle_applies_the_state_shown_on_the_form(seeded, snapshot):  # noqa: F811
    """古い画面の「OFF」で、ほかのだれかが ON にした設定を再び ON にしたりしない。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        client.post(
            f"/guilds/{GUILD}/announce/{item.id}/toggle",
            data={"csrf": me["csrf"], "state": "on"},
            follow_redirects=False,
        )
        # 状態を表示したあと、別の管理者が OFF にした（画面は ON のまま）。
        client.post(
            f"/guilds/{GUILD}/announce/{item.id}/toggle",
            data={"csrf": me["csrf"], "state": "off"},
            follow_redirects=False,
        )
        stale = client.post(
            f"/guilds/{GUILD}/announce/{item.id}/toggle",
            data={"csrf": me["csrf"], "state": "off"},
            follow_redirects=False,
        )
        assert "すでに OFF" in _error(stale)
        stored = _run(_announcements(seeded))[0]
        assert stored.enabled is False, "古い画面の操作で有効に戻さない"


def test_announce_update_saves_and_audits(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "元の本文",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        response = client.post(
            f"/guilds/{GUILD}/announce/{item.id}",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "10:00",
                "title": "見出し",
                "timezone": "Asia/Tokyo",
                "content": "新しい本文",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
    stored = _run(_announcements(seeded))[0]
    assert stored.content == "新しい本文"
    assert stored.title == "見出し"
    assert stored.schedule == "daily 10:00"
    assert "announce.update" in _run(_audit_actions(seeded))


def test_announce_delete_removes_the_config(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        response = client.post(
            f"/guilds/{GUILD}/announce/{item.id}/delete", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]
    assert _run(_announcements(seeded)) == []
    assert "announce.delete" in _run(_audit_actions(seeded))


def test_announce_test_uses_the_bot_and_records_audit(seeded, snapshot, runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        response = client.post(
            f"/guilds/{GUILD}/announce/{item.id}/test", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
    assert [name for name, _ in runner] == ["announce.test"]
    assert runner[0][1]["announcement_id"] == item.id
    assert "announce.test" in _run(_audit_actions(seeded))


def test_announce_test_without_the_bot_reports_why(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        response = client.post(
            f"/guilds/{GUILD}/announce/{item.id}/test", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "Bot が起動していない" in _error(response)


def test_announce_actions_require_manage_guild(seeded, snapshot, runner):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        assert response.status_code == 403
    assert _run(_announcements(seeded)) == []


def test_announce_save_refuses_a_stale_form(seeded, snapshot):  # noqa: F811
    """画面を開いたあとに別の管理者が変えていたら、古い内容で上書きしない。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "元の本文",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        stale_revision = item.revision
        # 画面を開いたあと、Discord 側で時刻が変わった（世代が進む）。
        _run(_edit_announcement(seeded, item.id, when="毎日 18:00", name="name", content="元の本文"))
        response = client.post(
            f"/guilds/{GUILD}/announce/{item.id}",
            data={
                "csrf": me["csrf"],
                "revision": str(stale_revision),
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "timezone": "Asia/Tokyo",
                "content": "古い画面の本文",
            },
            follow_redirects=False,
        )
        assert "error=" in response.headers["location"]
        assert "変更されました" in unquote(response.headers["location"])
    stored = _run(_announcements(seeded))[0]
    assert stored.schedule == "daily 18:00", "先に保存された変更を残す"
    assert stored.content == "元の本文"


def test_announce_toggle_uses_the_revision_from_the_form(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/announce",
            data={
                "csrf": me["csrf"],
                "name": "name",
                "channel_id": str(CHANNEL),
                "schedule_kind": "daily",
                "time": "09:00",
                "content": "本文",
            },
            follow_redirects=False,
        )
        item = _run(_announcements(seeded))[0]
        stale_revision = item.revision
        _run(_edit_announcement(seeded, item.id, title="別の管理者の見出し"))
        response = client.post(
            f"/guilds/{GUILD}/announce/{item.id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": str(stale_revision)},
            follow_redirects=False,
        )
        assert "error=" in response.headers["location"]
    stored = _run(_announcements(seeded))[0]
    assert stored.enabled is False, "古い画面から ON にしない"
    assert stored.title == "別の管理者の見出し"
