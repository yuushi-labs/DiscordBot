"""機能設定（logging / levels / starboard / sticky / backup）の Web ダッシュボードのテスト。

- 各画面が開けること・保存できること
- `private` 検証（監査ログの送信先）・公開/非 NSFW/閲覧制限の検証（スターボード）
- 報酬ロールの検証（危険権限・`managed`・`@everyone`・Bot 階層・予約ロール）
- 権限のないギルド・CSRF なしの拒否
- バックアップ作成は Bot が動いているときだけ（操作ランナー経由）
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import (
    backup as backup_service,
)
from services import (
    bot_bridge,
    guild_settings,
)
from services import (
    levels as levels_service,
)
from services import logging as audit_service
from services import (
    starboard as starboard_service,
)
from services import (
    sticky as sticky_service,
)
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
ROOT = Path(__file__).resolve().parents[1]


def _channel(channel_id: int, name: str, *, private: bool = False, nsfw: bool = False, restricted: bool = False):
    return {
        "id": channel_id,
        "name": name,
        "type": "text",
        "private": private,
        "nsfw": nsfw,
        "restricted": restricted,
        # Bot が投稿できるか（投稿先の検証は、このキーが True のときだけ通す）。
        "bot_can_send": True,
    }


SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "channels": [
                _channel(555, "mod-log", private=True),
                _channel(556, "general"),
                _channel(557, "nsfw-chat", nsfw=True),
                _channel(558, "staff-only", private=True),
                _channel(559, "quiet", restricted=True),
                _channel(561, "chat"),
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
                    "id": 2,
                    "name": "準モデレーター",
                    "position": 5,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": 3,
                    "name": "管理者",
                    "position": 40,
                    "permissions": 8,  # ADMINISTRATOR
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": 4,
                    "name": "外部Bot",
                    "position": 20,
                    "permissions": 0,
                    "managed": True,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": 5,
                    "name": "Botより上",
                    "position": 60,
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
    """Bot のスナップショットと操作ランナーをテストごとに用意・後始末する。"""
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _app(path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _redirect_error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


async def _with_config(path, module: str):
    database = Database(path)
    await database.connect()
    try:
        if module == "logging":
            return await audit_service.get_config(database, GUILD)
        if module == "levels":
            return await levels_service.get_config(database, GUILD)
        if module == "starboard":
            return await starboard_service.get_config(database, GUILD)
        if module == "sticky":
            return await sticky_service.get_config(database, GUILD)
        return await backup_service.get_config(database, GUILD)
    finally:
        await database.close()


async def _rewards(path):
    database = Database(path)
    await database.connect()
    try:
        return await levels_service.rewards(database, GUILD)
    finally:
        await database.close()


async def _stickies(path):
    database = Database(path)
    await database.connect()
    try:
        return await sticky_service.list_stickies(database, GUILD)
    finally:
        await database.close()


async def _allowed(path):
    database = Database(path)
    await database.connect()
    try:
        return await starboard_service.list_allowed(database, GUILD)
    finally:
        await database.close()


async def _audit_events(path) -> int:
    database = Database(path)
    await database.connect()
    try:
        return await audit_service.count_events(database, GUILD)
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_feature_pages_are_linked_and_render(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        for page, marker in (
            ("logging", "詳細監査ログ"),
            ("levels", "レベル・XP"),
            ("starboard", "スターボード"),
            ("sticky", "固定メッセージ"),
            ("backup", "サーバー構成バックアップ"),
            ("verify", "認証パネル"),
            ("tempvoice", "自動ボイスチャンネル"),
            ("tags", "カスタムタグ"),
            ("giveaway", "抽選"),
            ("announce", "定期アナウンス"),
            ("warn", "警告ルール"),
            ("radar", "サーバー防衛レーダー"),
            ("counters", "統計カウンター"),
            ("invites", "招待トラッカー"),
        ):
            response = client.get(f"/guilds/{GUILD}/{page}")
            assert response.status_code == 200, (page, response.text)
            assert marker in response.text
            # 機能設定のサブタブと、親タブ（機能設定）が選ばれている。
            assert "feature-tabs" in response.text
            assert "機能設定" in response.text


def test_feature_index_groups_all_screens(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/features")
        assert page.status_code == 200
        for label in (
            "詳細監査ログ",
            "レベル・XP",
            "スターボード",
            "固定メッセージ",
            "バックアップ",
            "認証（Verify）",
            "自動ボイス",
            "タグ",
            "抽選",
            "定期アナウンス",
            "警告ルール",
            "防衛レーダー",
            "統計カウンター",
            "招待トラッカー",
            "匿名目安箱",
        ):
            assert label in page.text, label
            assert f'href="/guilds/{GUILD}/' in page.text
        # 荒らし対策の状況へも移動できる。
        assert f'href="/guilds/{GUILD}/antiraid"' in page.text


def test_feature_index_lists_every_screen_in_the_feature_tabs() -> None:
    """機能設定のサブタブ（`_feature_tabs.html`）の全画面が索引（FEATURE_GROUPS）にある。"""
    from web.routes.features import FEATURE_GROUPS

    tabs = (ROOT / "web" / "templates" / "_feature_tabs.html").read_text(encoding="utf-8")
    tab_keys = re.findall(r'href="/guilds/\{\{ guild\.id \}\}/([a-z]+)"', tabs)
    index_keys = [item["key"] for _, items in FEATURE_GROUPS for item in items]
    assert tab_keys
    assert len(tab_keys) == len(set(tab_keys))
    assert set(tab_keys) == set(index_keys)
    assert "suggestions" in tab_keys
    assert "suggestions" in index_keys


def test_antiraid_status_page_shows_lockdown_and_allowlists(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/antiraid")
        assert page.status_code == 200
        assert "緊急ロックダウン" in page.text
        assert "不正な Bot の追加" in page.text
        assert "外部 Bot・Webhook の投稿監視" in page.text
        # 処置は Discord のコマンドから行う（画面は読み取り専用）。
        assert "/panic" in page.text


def test_feature_pages_reject_a_guild_without_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        for page in (
            "features",
            "antiraid",
            "logging",
            "levels",
            "starboard",
            "sticky",
            "backup",
            "counters",
            "invites",
        ):
            assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/{page}").status_code == 403


# --------------------------------------------------------------------------- #
# 監査ログ（logging）
# --------------------------------------------------------------------------- #
def test_logging_saves_private_channel_and_records_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={
                "csrf": me["csrf"],
                "enabled": "1",
                "log_channel_id": "555",
                "record_content": "1",
                "retention_days": "7",
                "excluded_channel_ids": ["", "556"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        config = asyncio.run(_with_config(seeded, "logging"))
        assert config.enabled is True
        assert config.log_channel_id == 555
        assert config.record_content is True
        assert config.retention_days == 7
        assert config.excluded_channel_ids == [556]
        logs = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert logs and logs[0]["action"] == "logging.update"
        # 詳細監査ログを ON にしたので、同じ変更がコマンドと同じ event_type でも残る。
        assert any("保持日数" in line for line in logs[0]["detail"]["changes"])
        assert asyncio.run(_audit_events(seeded)) == 1


def test_logging_saves_event_categories_and_rejects_unknown(seeded, snapshot):  # noqa: F811
    """追加で記録する種別（既定 OFF）を画面から保存でき、未知の種別は拒否する。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/guilds/{GUILD}/logging")
        assert page.status_code == 200
        assert "追加で記録するイベント種別" in page.text
        assert 'name="expect_event_categories" value=""' in page.text
        assert "ボイス（入退室・移動・ミュート・画面共有）" in page.text
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={
                "csrf": me["csrf"],
                "enabled": "1",
                "log_channel_id": "555",
                "event_categories": ["voice", "invite"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302 and "saved=1" in response.headers["location"]
        config = asyncio.run(_with_config(seeded, "logging"))
        assert config.event_categories == ["voice", "invite"]
        logs = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert any("追加で記録する種別" in line for line in logs[0]["detail"]["changes"])

        # 表示中のチェック状態と保存済みの値が一致する。
        page = client.get(f"/guilds/{GUILD}/logging")
        assert 'value="voice" checked' in page.text
        assert 'value="thread" checked' not in page.text

        # 未知の種別は拒否し、保存済みの設定を変えない。
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={"csrf": me["csrf"], "enabled": "1", "log_channel_id": "555", "event_categories": ["unknown"]},
            follow_redirects=False,
        )
        assert "種別が不正" in _redirect_error(response)
        assert asyncio.run(_with_config(seeded, "logging")).event_categories == ["voice", "invite"]


def test_logging_stale_event_categories_form_is_rejected(seeded, snapshot):  # noqa: F811
    """画面を開いた後に別の管理者が種別を変えていたら、古いフォームで上書きせず読み直しを促す。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        first = client.post(
            f"/guilds/{GUILD}/logging",
            data={
                "csrf": me["csrf"],
                "enabled": "1",
                "log_channel_id": "555",
                "event_categories": ["voice", "invite"],
                "expect_event_categories": "",
            },
            follow_redirects=False,
        )
        assert first.status_code == 302 and "saved=1" in first.headers["location"]
        page = client.get(f"/guilds/{GUILD}/logging")
        assert 'name="expect_event_categories" value="voice,invite"' in page.text

        # 別の管理者が Discord 側で種別を変えた想定。
        async def _change_categories() -> None:
            database = Database(seeded)
            await database.connect()
            try:
                await audit_service.save_config(
                    database,
                    GUILD,
                    updated_by=9,
                    event_categories=["thread"],
                    expect_event_categories=["voice", "invite"],
                )
            finally:
                await database.close()

        asyncio.run(_change_categories())
        stale = client.post(
            f"/guilds/{GUILD}/logging",
            data={
                "csrf": me["csrf"],
                "enabled": "1",
                "log_channel_id": "555",
                "event_categories": ["emoji"],
                "expect_event_categories": "voice,invite",
            },
            follow_redirects=False,
        )
        assert "読み込み直して" in _redirect_error(stale)
        assert asyncio.run(_with_config(seeded, "logging")).event_categories == ["thread"]


def test_logging_excludes_voice_channel(seeded, snapshot):  # noqa: F811
    """ボイスチャンネルも監視から除外でき、カテゴリは拒否する。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/guilds/{GUILD}/logging")
        assert "🔊 #voice" in page.text
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={
                "csrf": me["csrf"],
                "enabled": "1",
                "log_channel_id": "555",
                "excluded_channel_ids": ["", "560"],
                "expect_event_categories": "",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302 and "saved=1" in response.headers["location"]
        assert asyncio.run(_with_config(seeded, "logging")).excluded_channel_ids == [560]
        page = client.get(f"/guilds/{GUILD}/logging")
        assert 'value="560"' in page.text


def test_logging_rejects_a_public_channel(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={"csrf": me["csrf"], "enabled": "1", "log_channel_id": "556"},
            follow_redirects=False,
        )
        assert "公開チャンネル" in _redirect_error(response)
        config = asyncio.run(_with_config(seeded, "logging"))
        assert config.enabled is False
        assert config.log_channel_id is None


def test_logging_rejects_a_channel_outside_the_server(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={"csrf": me["csrf"], "enabled": "1", "log_channel_id": "999999"},
            follow_redirects=False,
        )
        assert "テキストチャンネル" in _redirect_error(response)


def test_logging_cannot_clear_the_channel_while_enabled(seeded, snapshot):  # noqa: F811
    """ON のまま送信先を外すと記録の送信先が無くなるため、先に OFF にするよう案内する。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/logging",
            data={"csrf": me["csrf"], "enabled": "1", "log_channel_id": "555"},
            follow_redirects=False,
        )
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={"csrf": me["csrf"], "enabled": "1", "log_channel_id": ""},
            follow_redirects=False,
        )
        assert "先に監査ログを OFF" in _redirect_error(response)
        assert asyncio.run(_with_config(seeded, "logging")).log_channel_id == 555


def test_logging_requires_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(
            f"/guilds/{GUILD}/logging", data={"enabled": "1", "log_channel_id": "555"}, follow_redirects=False
        )
        assert response.status_code == 403


# --------------------------------------------------------------------------- #
# レベル（levels）
# --------------------------------------------------------------------------- #
def test_levels_saves_settings(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels",
            data={
                "csrf": me["csrf"],
                "enabled": "1",
                "notify_enabled": "1",
                "notify_channel_id": "556",
                "cooldown_seconds": "30",
                "xp_min": "10",
                "xp_max": "20",
                "excluded_channel_ids": ["", "557"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        config = asyncio.run(_with_config(seeded, "levels"))
        assert (config.enabled, config.notify_enabled) == (True, True)
        assert config.notify_channel_id == 556
        assert (config.cooldown_seconds, config.xp_min, config.xp_max) == (30, 10, 20)
        assert config.excluded_channel_ids == [557]


def test_levels_empty_numeric_fields_keep_current_values(seeded, snapshot):  # noqa: F811
    """空の入力は「変更しない」（空文字を検証関数に渡さず、既定値を保つ）。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels",
            data={"csrf": me["csrf"], "cooldown_seconds": "", "xp_min": "", "xp_max": ""},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
        config = asyncio.run(_with_config(seeded, "levels"))
        assert (config.cooldown_seconds, config.xp_min, config.xp_max) == (60, 15, 25)


def test_levels_rejects_inverted_xp_range(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels",
            data={"csrf": me["csrf"], "xp_min": "30", "xp_max": "10"},
            follow_redirects=False,
        )
        assert "下限は上限以下" in _redirect_error(response)


def test_levels_reward_add_and_remove(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels/rewards",
            data={"csrf": me["csrf"], "level": "5", "role_id": "2"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
        rewards = asyncio.run(_rewards(seeded))
        assert [(reward.level, reward.role_id) for reward in rewards] == [(5, 2)]
        logs = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert logs[0]["action"] == "levels.reward_add"

        response = client.post(
            f"/guilds/{GUILD}/levels/rewards/5/delete", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_rewards(seeded)) == []


@pytest.mark.parametrize(
    ("role_id", "expected"),
    [
        ("3", "危険な権限"),  # administrator
        ("4", "外部連携"),  # managed
        ("5", "最上位ロール"),  # Bot より上
        ("77", "@everyone"),  # 既定ロール
    ],
)
def test_levels_reward_add_rejects_unusable_roles(seeded, snapshot, role_id, expected):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels/rewards",
            data={"csrf": me["csrf"], "level": "3", "role_id": role_id},
            follow_redirects=False,
        )
        assert expected in _redirect_error(response)
        assert asyncio.run(_rewards(seeded)) == []


def test_levels_reward_add_rejects_reserved_roles(seeded, snapshot):  # noqa: F811, F841
    async def reserve() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            await guild_settings.update_settings(database, GUILD, exempt_role_ids=[2])
        finally:
            await database.close()

    asyncio.run(reserve())
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels/rewards",
            data={"csrf": me["csrf"], "level": "3", "role_id": "2"},
            follow_redirects=False,
        )
        assert "除外ロール" in _redirect_error(response)


# --------------------------------------------------------------------------- #
# スターボード（starboard）
# --------------------------------------------------------------------------- #
def test_starboard_saves_settings(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/starboard",
            data={"csrf": me["csrf"], "enabled": "1", "board_channel_id": "556", "emoji": "🔥", "threshold": "5"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
        config = asyncio.run(_with_config(seeded, "starboard"))
        assert (config.enabled, config.board_channel_id, config.emoji, config.threshold) == (True, 556, "🔥", 5)


def test_starboard_requires_a_board_channel_before_enabling(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/starboard", data={"csrf": me["csrf"], "enabled": "1"}, follow_redirects=False
        )
        assert "転載先" in _redirect_error(response)


def test_starboard_cannot_clear_the_board_while_enabled(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/starboard",
            data={"csrf": me["csrf"], "enabled": "1", "board_channel_id": "556"},
            follow_redirects=False,
        )
        response = client.post(
            f"/guilds/{GUILD}/starboard",
            data={"csrf": me["csrf"], "enabled": "1", "board_channel_id": ""},
            follow_redirects=False,
        )
        assert "先にスターボードを OFF" in _redirect_error(response)
        assert asyncio.run(_with_config(seeded, "starboard")).board_channel_id == 556


def test_starboard_threshold_out_of_range(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/starboard",
            data={"csrf": me["csrf"], "board_channel_id": "556", "threshold": "99"},
            follow_redirects=False,
        )
        assert "しきい値" in _redirect_error(response)


def test_starboard_allow_list_uses_command_rules(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/starboard",
            data={"csrf": me["csrf"], "board_channel_id": "556"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
        assert asyncio.run(_with_config(seeded, "starboard")).board_channel_id == 556
        for channel_id, expected in (("555", "非公開"), ("557", "NSFW"), ("559", "拒否"), ("560", "テキスト")):
            response = client.post(
                f"/guilds/{GUILD}/starboard/channels",
                data={"csrf": me["csrf"], "channel_id": channel_id},
                follow_redirects=False,
            )
            assert expected in _redirect_error(response), (channel_id, response.headers["location"])
        # 転載先そのものは許可できない。
        response = client.post(
            f"/guilds/{GUILD}/starboard/channels",
            data={"csrf": me["csrf"], "channel_id": "556"},
            follow_redirects=False,
        )
        assert "転載先" in _redirect_error(response)

        response = client.post(
            f"/guilds/{GUILD}/starboard/channels",
            data={"csrf": me["csrf"], "channel_id": "561"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_allowed(seeded)) == [561]
        logs = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert logs[0]["action"] == "starboard.allow"

        response = client.post(
            f"/guilds/{GUILD}/starboard/channels/561/delete", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_allowed(seeded)) == []


# --------------------------------------------------------------------------- #
# 固定メッセージ（sticky）
# --------------------------------------------------------------------------- #
def test_sticky_register_edit_pause_and_delete(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/sticky", data={"csrf": me["csrf"], "enabled": "1"}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]

        # 新規登録は `/sticky/0` + フォームのチャンネル指定。
        response = client.post(
            f"/guilds/{GUILD}/sticky/0",
            data={"csrf": me["csrf"], "action": "save", "channel_id": "561", "content": "ルールを読んでね"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
        stickies = asyncio.run(_stickies(seeded))
        assert [(item.channel_id, item.content) for item in stickies] == [(561, "ルールを読んでね")]

        response = client.post(
            f"/guilds/{GUILD}/sticky/561",
            data={"csrf": me["csrf"], "action": "save", "content": "更新した本文"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_stickies(seeded))[0].content == "更新した本文"

        response = client.post(
            f"/guilds/{GUILD}/sticky/561", data={"csrf": me["csrf"], "action": "pause"}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_stickies(seeded))[0].paused is True

        response = client.post(
            f"/guilds/{GUILD}/sticky/561", data={"csrf": me["csrf"], "action": "resume"}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_stickies(seeded))[0].paused is False

        response = client.post(f"/guilds/{GUILD}/sticky/561/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_stickies(seeded)) == []


def test_sticky_rejects_empty_content_and_voice_channels(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/sticky/0",
            data={"csrf": me["csrf"], "action": "save", "channel_id": "561", "content": "   "},
            follow_redirects=False,
        )
        assert "本文" in _redirect_error(response)
        response = client.post(
            f"/guilds/{GUILD}/sticky/0",
            data={"csrf": me["csrf"], "action": "save", "channel_id": "560", "content": "こんにちは"},
            follow_redirects=False,
        )
        assert "テキストチャンネル" in _redirect_error(response)


# --------------------------------------------------------------------------- #
# バックアップ（backup）
# --------------------------------------------------------------------------- #
def test_backup_config_saves(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/backup/config",
            data={"csrf": me["csrf"], "auto_enabled": "1", "interval_hours": "12"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        config = asyncio.run(_with_config(seeded, "backup"))
        assert (config.auto_enabled, config.interval_hours) == (True, 12)
        logs = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert logs[0]["action"] == "backup.config"


def test_backup_config_rejects_out_of_range_interval(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/backup/config",
            data={"csrf": me["csrf"], "auto_enabled": "1", "interval_hours": "999"},
            follow_redirects=False,
        )
        assert "時間" in _redirect_error(response)


def test_backup_create_requires_the_bot(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(f"/guilds/{GUILD}/backup", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "Bot が起動していない" in _redirect_error(response)
        page = client.get(f"/guilds/{GUILD}/backup")
        assert "いまは作成できません" in page.text


def test_backup_create_uses_the_bot_action_runner(seeded, snapshot):  # noqa: F811
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {
            "id": 12,
            "kind": "manual",
            "role_count": 3,
            "channel_count": 4,
            "size_bytes": 1024,
            "created_at": "2026-12-12T00:00:00+00:00",
        }

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(f"/guilds/{GUILD}/backup", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "saved=1" in response.headers["location"], response.headers["location"]
        assert calls and calls[0][0] == "backup.create"
        assert calls[0][1]["guild_id"] == GUILD
        logs = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert logs[0]["action"] == "backup.create"


def test_config_change_notifications_reach_the_bot(seeded, snapshot):  # noqa: F811
    """Web からの保存で、Bot 側の設定キャッシュを捨てる操作を呼ぶ（未起動なら黙って続ける）。"""
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        if name == "sticky.sync":
            return {"ok": True, "reason": None}
        return {"changed": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/levels",
            data={"csrf": me["csrf"], "cooldown_seconds": "45"},
            follow_redirects=False,
        )
        client.post(f"/guilds/{GUILD}/sticky", data={"csrf": me["csrf"], "enabled": "1"}, follow_redirects=False)
    modules = [payload["module"] for name, payload in calls if name == "config.changed"]
    assert modules == ["levels", "sticky"]
    # 固定メッセージの ON は、貼り直しの予約（`sticky.sync`）も Bot に依頼する。
    assert any(name == "sticky.sync" for name, _ in calls)


def test_logging_uses_the_bot_for_the_live_private_check(seeded, snapshot):  # noqa: F811
    """スナップショットで非公開でも、Bot の取り直しで公開と分かったら保存しない。"""
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        if name == "channel.check_private":
            return {"checked": True, "problem": "#mod-log は @everyone が閲覧できる公開チャンネルです。"}
        return {"changed": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/logging",
            data={"csrf": me["csrf"], "enabled": "1", "log_channel_id": "555"},
            follow_redirects=False,
        )
        assert "公開チャンネル" in _redirect_error(response)
        assert calls and calls[0][0] == "channel.check_private"
        assert asyncio.run(_with_config(seeded, "logging")).enabled is False


def test_levels_enabled_toggle_uses_the_bot(seeded, snapshot):  # noqa: F811
    """ON/OFF は Bot の Cog に依頼する（未確定 XP の破棄とロックをコマンドと同じにする）。"""
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        if name == "levels.set_enabled":
            return {"before": False, "after": True}
        return {"changed": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels", data={"csrf": me["csrf"], "enabled": "1"}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]
    toggles = [payload for name, payload in calls if name == "levels.set_enabled"]
    assert toggles and toggles[0]["enabled"] is True


def test_sticky_delete_uses_the_bot_to_remove_the_post_and_reports_failures(seeded, snapshot):  # noqa: F811
    """解除は Bot に依頼して Discord の投稿も消す。失敗したら理由を出して登録を残す。"""
    calls: list[tuple[str, dict]] = []

    async def failing_runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"ok": False, "reason": "Discord の固定メッセージを削除できませんでした。"}

    bot_bridge.set_action_runner(failing_runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # 解除対象の登録を用意しておき、失敗しても登録が残ることを確かめる。
        client.post(
            f"/guilds/{GUILD}/sticky/0",
            data={"csrf": me["csrf"], "action": "save", "channel_id": "561", "content": "案内"},
            follow_redirects=False,
        )
        response = client.post(f"/guilds/{GUILD}/sticky/561/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "削除できませんでした" in _redirect_error(response)
        assert [item.channel_id for item in asyncio.run(_stickies(seeded))] == [561]
    assert [name for name, _ in calls if name == "sticky.delete"] == ["sticky.delete"]

    async def ok_runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"ok": True, "reason": None}

    bot_bridge.set_action_runner(ok_runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(f"/guilds/{GUILD}/sticky/561/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "saved=1" in response.headers["location"]


def test_levels_save_works_when_the_bot_is_not_running(seeded, snapshot):  # noqa: F811
    """Bot 未起動でも設定は保存できる（キャッシュ破棄だけができない）。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels",
            data={"csrf": me["csrf"], "enabled": "1"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_with_config(seeded, "levels")).enabled is True


def test_manage_guild_only_can_open_pages_but_sees_the_admin_notice(seeded, snapshot):  # noqa: F811
    """`MANAGE_GUILD` だけでも画面は開けるが、変更は管理者だけ（コマンドと同じ権限）。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/levels")
        assert page.status_code == 200
        assert "管理者（Administrator）だけが行えます" in page.text
        assert "disabled" in page.text


WRITE_ROUTES = (
    ("logging", "/guilds/{guild}/logging", {"enabled": "0"}),
    ("levels", "/guilds/{guild}/levels", {"enabled": "0"}),
    ("levels.rewards", "/guilds/{guild}/levels/rewards", {"level": "2", "role_id": "2"}),
    ("levels.reward_delete", "/guilds/{guild}/levels/rewards/2/delete", {}),
    ("starboard", "/guilds/{guild}/starboard", {"enabled": "0"}),
    ("starboard.allow", "/guilds/{guild}/starboard/channels", {"channel_id": "561"}),
    ("starboard.disallow", "/guilds/{guild}/starboard/channels/561/delete", {}),
    ("sticky", "/guilds/{guild}/sticky", {"enabled": "0"}),
    ("sticky.one", "/guilds/{guild}/sticky/0", {"action": "save", "channel_id": "561", "content": "テスト"}),
    ("sticky.delete", "/guilds/{guild}/sticky/561/delete", {}),
)


@pytest.mark.parametrize(("name", "path", "data"), WRITE_ROUTES, ids=[item[0] for item in WRITE_ROUTES])
def test_feature_write_routes_require_administrator(seeded, snapshot, name, path, data):  # noqa: F811
    """Discord 側の `/logging` `/levels` `/starboard` `/sticky` は管理者限定。Web もそろえる。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            path.format(guild=MANAGE_GUILD_ONLY),
            data={"csrf": me["csrf"], **data},
            follow_redirects=False,
        )
        assert "管理者（Administrator）" in _redirect_error(response), (name, response.headers["location"])


@pytest.mark.parametrize(("name", "path", "data"), WRITE_ROUTES, ids=[item[0] for item in WRITE_ROUTES])
def test_feature_write_routes_require_csrf(seeded, snapshot, name, path, data):  # noqa: F811
    """どの書き込みルートも CSRF なしでは 403（画面のトークンを外した経路を作らない）。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(path.format(guild=GUILD), data=data, follow_redirects=False)
        assert response.status_code == 403, name


def test_manage_guild_can_still_change_backup_settings(seeded, snapshot):  # noqa: F811
    """バックアップの自動保存は Discord 側も `manage_guild`（管理者でなくても変更できる）。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/backup/config",
            data={"csrf": me["csrf"], "auto_enabled": "1", "interval_hours": "24"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]


def test_sticky_rejects_unknown_actions_and_noop_pause(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/sticky/561",
            data={"csrf": me["csrf"], "action": "delete", "content": "x"},
            follow_redirects=False,
        )
        assert "操作が正しくありません" in _redirect_error(response)
        response = client.post(
            f"/guilds/{GUILD}/sticky/561", data={"csrf": me["csrf"], "action": "pause"}, follow_redirects=False
        )
        assert "見つからないか" in _redirect_error(response)


def test_levels_keeps_saved_excluded_channels_that_are_not_in_the_snapshot(seeded, snapshot):  # noqa: F811
    """削除済み・未取得の除外チャンネルが残っていても、他の項目を保存できる（UI とサーバーの不一致を作らない）。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            await levels_service.save_config(database, GUILD, excluded_channel_ids=[999999])
        finally:
            await database.close()

    asyncio.run(seed())
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels",
            data={"csrf": me["csrf"], "cooldown_seconds": "45", "excluded_channel_ids": ["", "999999"]},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers["location"]
        config = asyncio.run(_with_config(seeded, "levels"))
        assert config.cooldown_seconds == 45
        assert config.excluded_channel_ids == [999999]


# --------------------------------------------------------------------------- #
# Bot 側のフック（cogs/sticky.py の Web 連携）
# --------------------------------------------------------------------------- #
async def test_sticky_web_sync_requires_the_guild(bot):
    from cogs.sticky import Sticky

    cog = bot.get_cog("Sticky")
    assert isinstance(cog, Sticky)
    result = await cog.web_sync(999999)
    assert result["ok"] is False
    assert "参加していません" in result["reason"]
    assert cog.web_channel_problem(999999, 1) is not None


async def test_sticky_web_delete_maps_the_result(bot, monkeypatch):
    from services import sticky as sticky_service

    cog = bot.get_cog("Sticky")

    async def missing(guild_id, channel_id, *, actor_id, actor_name=None, **_kwargs):
        return None

    monkeypatch.setattr(cog, "delete_sticky", missing)
    result = await cog.web_delete(1, 2, actor_id=3, actor_name="tester")
    assert result["ok"] is False
    assert "登録されていません" in result["reason"]

    async def unresolved(guild_id, channel_id, *, actor_id, actor_name=None, **_kwargs):
        raise sticky_service.SendingUnresolved("送信中")

    monkeypatch.setattr(cog, "delete_sticky", unresolved)
    result = await cog.web_delete(1, 2, actor_id=3, actor_name="tester")
    assert result["ok"] is False
    assert "確認できない" in result["reason"]

    async def removed(guild_id, channel_id, *, actor_id, actor_name=None, **_kwargs):
        return True

    monkeypatch.setattr(cog, "delete_sticky", removed)
    result = await cog.web_delete(1, 2, actor_id=3, actor_name="tester")
    assert result["ok"] is True


def test_starboard_allow_reports_an_existing_permission(seeded, snapshot):  # noqa: F811
    """すでに許可済みのチャンネルは「保存しました」ではなく理由を返す。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        for _ in range(2):
            response = client.post(
                f"/guilds/{GUILD}/starboard/channels",
                data={"csrf": me["csrf"], "channel_id": "561"},
                follow_redirects=False,
            )
        assert "すでに転載対象に許可" in _redirect_error(response)
        assert asyncio.run(_allowed(seeded)) == [561]


def test_levels_toggle_falls_back_when_the_bot_action_fails(seeded, snapshot):  # noqa: F811
    """Bot 側の ON/OFF が失敗しても、直接保存に切り替えて 500 にしない。"""

    async def runner(name: str, payload: dict) -> dict:
        if name == "levels.set_enabled":
            raise RuntimeError("Cog がありません")
        return {"changed": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/levels",
            data={"csrf": me["csrf"], "enabled": "1", "cooldown_seconds": "45"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        config = asyncio.run(_with_config(seeded, "levels"))
        assert config.enabled is True
        assert config.cooldown_seconds == 45


def test_sticky_pause_works_even_when_the_bot_cannot_post(seeded, snapshot):  # noqa: F811
    """権限を失ったチャンネルでも一時停止はできる（投稿権限の確認は再開・ON 中の保存だけ）。"""

    async def runner(name: str, payload: dict) -> dict:
        if name == "sticky.check_channel":
            return {"checked": True, "problem": "メッセージを送る権限がありません。"}
        return {"ok": True, "changed": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/sticky/0",
            data={"csrf": me["csrf"], "action": "save", "channel_id": "561", "content": "案内"},
            follow_redirects=False,
        )
        response = client.post(
            f"/guilds/{GUILD}/sticky/561", data={"csrf": me["csrf"], "action": "pause"}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"], response.headers.get("location")
        assert asyncio.run(_stickies(seeded))[0].paused is True


def test_sticky_registration_while_off_does_not_need_posting_permission(seeded, snapshot):  # noqa: F811
    """OFF の間の登録は投稿しないので、投稿できないチャンネルでも登録できる（種類だけ確かめる）。"""
    bot_bridge.set_snapshot(
        {
            **SNAPSHOT,
            "guilds": [
                {
                    **SNAPSHOT["guilds"][0],
                    "channels": [
                        {**channel, "bot_can_send": False} if channel["id"] == 561 else channel
                        for channel in SNAPSHOT["guilds"][0]["channels"]
                    ],
                }
            ],
        }
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/sticky/0",
            data={"csrf": me["csrf"], "action": "save", "channel_id": "561", "content": "案内"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers.get("location")
    saved = asyncio.run(_stickies(seeded))
    assert [(item.channel_id, item.content) for item in saved] == [(561, "案内")]


def test_sticky_config_change_without_enabled_does_not_repost(seeded, snapshot):  # noqa: F811
    """間隔だけの変更で全チャンネルを貼り直さない（`sticky.update` のみ）。"""
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"ok": True, "changed": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/sticky",
            data={"csrf": me["csrf"], "enabled": "1", "debounce_seconds": "3"},
            follow_redirects=False,
        )
        calls.clear()
        response = client.post(
            f"/guilds/{GUILD}/sticky",
            data={"csrf": me["csrf"], "enabled": "1", "debounce_seconds": "7"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert [name for name, _ in calls] == ["config.changed"]


def test_sticky_content_is_hidden_from_manage_guild_only(seeded, snapshot):  # noqa: F811
    """非公開チャンネルの本文は、管理者（変更できる人）にだけ渡す。"""

    async def seed() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            await sticky_service.upsert_sticky(database, MANAGE_GUILD_ONLY, 561, "非公開の案内文")
        finally:
            await database.close()

    asyncio.run(seed())
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/sticky")
        assert page.status_code == 200
        assert "非公開の案内文" not in page.text
        assert "管理者（Administrator）だけに表示されます" in page.text


def test_sticky_warning_is_shown_after_a_failed_sync(seeded, snapshot):  # noqa: F811
    """設定は保存できたが貼り直しだけ失敗したときは、成功と警告を両方出す。"""

    async def runner(name: str, payload: dict) -> dict:
        if name == "sticky.sync":
            return {"ok": False, "reason": "貼り直しを予約できませんでした。"}
        return {"ok": True, "changed": True}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/sticky", data={"csrf": me["csrf"], "enabled": "1"}, follow_redirects=False
        )
        assert "saved=1" in response.headers["location"]
        assert "warning=" in response.headers["location"]
        page = client.get(response.headers["location"])
        assert "設定は保存しましたが" in page.text


def test_antiraid_page_uses_gateway_status_not_cached_snapshot(seeded, snapshot):  # noqa: F811
    """切断中はキャッシュされたスナップショットがあっても「オフライン」と表示する。"""
    app = _app(seeded)
    bot_bridge.set_gateway_connected(False)
    try:
        with TestClient(app) as client:
            login(client)
            page = client.get(f"/guilds/{GUILD}/antiraid")
            assert page.status_code == 200
            assert "Bot がこのサーバーに参加していない" in page.text
    finally:
        bot_bridge.set_gateway_connected(None)
