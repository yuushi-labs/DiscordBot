"""Web ダッシュボードのロールパネル・チケット画面（第 2 弾）の回帰テスト。

- 一覧・編集・削除が動くこと（DB と監査ログ）
- 権限拒否（書き込みは毎回 Discord に問い合わせる・ロール種別ごとの制限）
- 配布ロール・サポートロールの検証（危険権限・@everyone・managed・階層・存在しないロール）
- ログ先チャンネルの非公開必須（公開・確認不能は拒否）
- 別ギルドのパネルに触れない
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, dashboard, guild_settings, role_validation, tickets
from services import rolepanel as rolepanel_service
from services.database import Database
from web.app import create_app
from web.config import WebSettings

GUILD = 111
OTHER_GUILD = 222
MOD_LOG = 500
GENERAL = 501
VOICE = 502
UNKNOWN_PRIVACY = 503

ADMINISTRATOR = 8
MANAGE_CHANNELS = 16
MANAGE_GUILD = 32
MANAGE_ROLES = 1 << 28


def _role(
    role_id: int,
    name: str,
    *,
    position: int = 5,
    permissions: int = 0,
    managed: bool = False,
    is_default: bool = False,
) -> dict:
    return {
        "id": role_id,
        "name": name,
        "position": position,
        "permissions": permissions,
        "managed": managed,
        "is_default": is_default,
        "channel_overwrites": {},
    }


def _snapshot() -> dict:
    return {
        "ready": True,
        "guilds": [
            {
                "id": str(GUILD),
                "name": "テストサーバー",
                "member_count": 3,
                "bot_top_role_position": 50,
                "bot_permissions": MANAGE_ROLES,
                "channels": [
                    {"id": MOD_LOG, "name": "mod-log", "type": "text", "private": True},
                    {"id": GENERAL, "name": "general", "type": "text", "private": False},
                    {"id": VOICE, "name": "通話", "type": "voice", "private": None},
                    {"id": UNKNOWN_PRIVACY, "name": "秘密", "type": "text", "private": None},
                ],
                "roles": [
                    _role(400, "@everyone", position=0, is_default=True),
                    _role(10, "色ロール"),
                    _role(11, "管理者", position=40, permissions=ADMINISTRATOR),
                    _role(12, "BOTロール", position=30, managed=True),
                    _role(13, "上級", position=60),
                    _role(15, "モデレーター", position=20, permissions=1 << 13),
                ],
            }
        ],
        "latency_ms": 5,
    }


def _seed(path: Path) -> None:
    async def seed() -> None:
        database = Database(path)
        await database.connect()
        try:
            await guild_settings.update_settings(database, GUILD, preset="standard")
            await rolepanel_service.create_panel(
                database,
                message_id=9001,
                guild_id=GUILD,
                channel_id=GENERAL,
                title="色ロール",
                description="好きな色を選んでください。",
                mode="multi",
                role_ids=[10],
            )
            await rolepanel_service.create_panel(
                database,
                message_id=9002,
                guild_id=OTHER_GUILD,
                channel_id=GENERAL,
                title="別のサーバーのパネル",
                role_ids=[10],
            )
            await tickets.create_panel(
                database,
                message_id=8001,
                guild_id=GUILD,
                channel_id=GENERAL,
                support_role_ids=[10],
            )
            await tickets.create_panel(
                database,
                message_id=8002,
                guild_id=OTHER_GUILD,
                channel_id=GENERAL,
                support_role_ids=[10],
            )
        finally:
            await database.close()

    asyncio.run(seed())


async def _read(path: Path, reader):
    database = Database(path)
    await database.connect()
    try:
        return await reader(database)
    finally:
        await database.close()


def _settings(path: Path):
    return asyncio.run(_read(path, lambda database: guild_settings.get_settings(database, GUILD)))


def _panel(path: Path, guild_id: int = GUILD, short_id: int = 1):
    return asyncio.run(
        _read(path, lambda database: rolepanel_service.get_panel_by_short_id(database, guild_id, short_id))
    )


def _ticket_panel(path: Path, message_id: int = 8001):
    return asyncio.run(_read(path, lambda database: tickets.get_panel(database, message_id)))


def _autoclose(path: Path, guild_id: int = GUILD):
    return asyncio.run(_read(path, lambda database: tickets.get_autoclose_settings(database, guild_id)))


def _audit(path: Path, guild_id: int = GUILD) -> list[dashboard.AuditLog]:
    return asyncio.run(_read(path, lambda database: dashboard.list_logs(database, guild_id, limit=50)))


class _OAuth:
    """Discord OAuth2 の差し替え（ギルドの権限と剥奪を再現する）。"""

    def __init__(self, permissions: int = ADMINISTRATOR) -> None:
        self.permissions = permissions
        self.revoked = False

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}"

    async def exchange_code(self, code: str) -> str:
        return "access-token"

    async def fetch_user(self, token: str) -> dict:
        return {"id": "1", "username": "tester", "global_name": "テスター", "avatar": None}

    async def fetch_guilds(self, token: str) -> list[dict]:
        if self.revoked:
            return []
        return [
            {
                "id": str(GUILD),
                "name": "テストサーバー",
                "permissions": str(self.permissions),
                "icon": None,
                "owner": False,
            }
        ]


def _web_settings(tmp_path: Path) -> WebSettings:
    return WebSettings(
        db_path=tmp_path / "web.db",
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://testserver/auth/callback",
        session_secret="test-session-secret",
        dev_token="",
    )


def _loc(response) -> str:
    """リダイレクト先の URL（日本語のエラー文を比較できるようデコードする）。"""
    return unquote(response.headers.get("location", ""))


def _login(client: TestClient) -> dict:
    response = client.get("/auth/login", follow_redirects=False)
    assert response.status_code == 302, response.text
    state = parse_qs(urlparse(_loc(response)).query)["state"][0]
    callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
    assert callback.status_code == 302, callback.text
    return client.get("/api/me").json()


@pytest.fixture
def web(tmp_path):
    _seed(tmp_path / "web.db")
    bot_bridge.set_snapshot(_snapshot())

    def make(permissions: int = ADMINISTRATOR) -> tuple[TestClient, _OAuth]:
        oauth = _OAuth(permissions)
        app = create_app(settings=_web_settings(tmp_path), oauth_client=oauth)
        client = TestClient(app)
        return client, oauth

    try:
        yield make
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


# --------------------------------------------------------------------------- #
# ロールパネル: 表示
# --------------------------------------------------------------------------- #
def test_rolepanel_page_lists_panels_with_channel_and_roles(web):
    client, _oauth = web()
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/rolepanel")
        assert page.status_code == 200
        assert "パネルID 1" in page.text
        assert "色ロール" in page.text
        assert "#general" in page.text
        assert "複数選べる" in page.text
        # 別ギルドのパネルは出さない。
        assert "別のサーバーのパネル" not in page.text


def test_rolepanel_page_is_forbidden_without_guild_permission(web):
    client, _oauth = web(permissions=0)
    with client:
        _login(client)
        assert client.get(f"/guilds/{GUILD}/rolepanel").status_code == 403


def test_rolepanel_page_warns_when_bot_is_offline(web):
    bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
    client, _oauth = web()
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/rolepanel")
        assert page.status_code == 200
        assert "Bot がこのサーバーに参加していない" in page.text


# --------------------------------------------------------------------------- #
# ロールパネル: 編集
# --------------------------------------------------------------------------- #
def test_rolepanel_title_and_description_are_saved_with_audit(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "新しいタイトル",
                "description": "新しい説明です。",
                "mode": "single",
                "roles_present": "1",
                "role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in _loc(response)
    panel = _panel(path)
    assert panel.title == "新しいタイトル"
    assert panel.description == "新しい説明です。"
    assert panel.mode == "single"
    assert "rolepanel.update" in [log.action for log in _audit(path)]


def test_rolepanel_conflict_preserves_the_submitted_form(web):
    """他の人が先に保存したとき、入力値を消さず最新の revision で再送できる。"""
    client, _oauth = web()
    db_path = client.app.state.web_settings.db_path

    async def bump() -> str:
        database = Database(db_path)
        await database.connect()
        try:
            panel = await rolepanel_service.get_panel_by_short_id(database, GUILD, 1)
            assert panel is not None
            stale = panel.updated_at
            await rolepanel_service.update_panel(database, panel.message_id, guild_id=GUILD, title="他の人の変更")
            return stale
        finally:
            await database.close()

    stale = asyncio.run(bump())
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "revision": stale,
                "title": "自分の入力",
                "description": "消えないでほしい説明",
                "mode": "single",
            },
            follow_redirects=False,
        )
    assert response.status_code == 409
    assert "他の人が先にパネルを保存しました" in response.text
    assert 'name="title" value="自分の入力"' in response.text
    assert 'name="description" value="消えないでほしい説明"' in response.text
    assert 'name="revision"' in response.text


def test_rolepanel_unchanged_submit_does_not_write(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "色ロール",
                "description": "好きな色を選んでください。",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert "saved=unchanged" in _loc(response)
    assert [log.action for log in _audit(path)] == []


def test_rolepanel_role_change_requires_administrator(web):
    """MANAGE_GUILD + MANAGE_ROLES でも、配布ロールの変更は Administrator だけ。"""
    client, _oauth = web(permissions=MANAGE_GUILD | MANAGE_ROLES)
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        ok = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "色ロール（改）",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert "saved=1" in _loc(ok)
        assert _panel(path).title == "色ロール（改）"
        denied = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "色ロール（改）",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10", "15"],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(denied)
        assert "管理者" in _loc(denied)
    assert _panel(path).role_ids == [10]


@pytest.mark.parametrize(
    ("role_id", "expected"),
    [
        (11, "危険な権限"),
        (400, "@everyone"),
        (12, "外部連携"),
        (13, "Bot の最上位ロール以上"),
        (999, "存在しません"),
    ],
)
def test_rolepanel_rejects_unsafe_roles(web, role_id, expected):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "色ロール",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10", str(role_id)],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response), _loc(response)
        assert expected in _loc(response)
    assert _panel(path).role_ids == [10]


def test_rolepanel_rejects_role_change_without_bot_snapshot(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        assert client.get(f"/guilds/{GUILD}/rolepanel").status_code == 200
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "色ロール",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10", "15"],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response)
    assert _panel(path).role_ids == [10]


def test_rolepanel_rejects_empty_role_list(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "色ロール",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": [""],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response)
    assert _panel(path).role_ids == [10]


def test_rolepanel_requires_csrf(web):
    client, _oauth = web()
    with client:
        _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={"title": "乗っ取り", "description": "", "mode": "multi"},
        )
        assert response.status_code == 403


def test_rolepanel_write_rechecks_permissions(web):
    client, oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        assert client.get(f"/guilds/{GUILD}/rolepanel").status_code == 200
        oauth.revoked = True
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "乗っ取り",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10"],
            },
        )
        assert response.status_code == 403
    assert _panel(path).title == "色ロール"


def test_rolepanel_title_too_long_is_rejected(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "あ" * 257,
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response)
    assert _panel(path).title == "色ロール"


# --------------------------------------------------------------------------- #
# ロールパネル: 削除
# --------------------------------------------------------------------------- #
def test_rolepanel_delete_removes_registration_and_keeps_other_guilds(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1/delete",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert "deleted=1" in _loc(response)
    assert _panel(path) is None
    assert _panel(path, guild_id=OTHER_GUILD, short_id=1) is not None
    assert "rolepanel.delete" in [log.action for log in _audit(path)]


def test_rolepanel_delete_requires_manage_roles(web):
    client, _oauth = web(permissions=MANAGE_GUILD)
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1/delete",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert "error=" in _loc(response)
    assert _panel(path) is not None


def test_rolepanel_of_another_guild_is_not_touchable(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/7",
            data={
                "csrf": me["csrf"],
                "title": "X",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response)
        assert "見つかりません" in _loc(response)
    assert _panel(path, guild_id=OTHER_GUILD, short_id=1).title == "別のサーバーのパネル"


def test_rolepanel_text_input_fallback_accepts_comma_separated_ids(web):
    """ロール一覧を取得できない（スナップショットに roles が無い）ときの ID 入力でも保存できる。"""
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    snapshot = _snapshot()
    snapshot["guilds"][0].pop("roles")
    bot_bridge.set_snapshot(snapshot)
    with client:
        me = _login(client)
        page = client.get(f"/guilds/{GUILD}/rolepanel")
        assert page.status_code == 200
        assert 'name="role_ids"' in page.text and "カンマ区切り" in page.text
        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "title": "色ロール（テキスト入力）",
                "description": "",
                "mode": "multi",
                "roles_present": "1",
                "role_ids": "10",
            },
            follow_redirects=False,
        )
        assert "saved=1" in _loc(response), _loc(response)
    assert _panel(path).title == "色ロール（テキスト入力）"


def test_rolepanel_update_detects_concurrent_role_changes_even_when_roles_change(web):
    """ロールを変える保存でも、読み取った後に別の人が変えていたら上書きしない。"""
    client, _oauth = web()
    db_path = client.app.state.web_settings.db_path

    async def run() -> None:
        database = Database(db_path)
        await database.connect()
        try:
            panel = await rolepanel_service.get_panel_by_short_id(database, GUILD, 1)
            assert panel is not None
            # 読み取った後に、別の人がロールを 15 へ変えた
            await rolepanel_service.update_panel(database, panel.message_id, guild_id=GUILD, role_ids=[15])
            with pytest.raises(ValueError, match="ロールが変更されました"):
                await rolepanel_service.update_panel(
                    database,
                    panel.message_id,
                    guild_id=GUILD,
                    title="上書き",
                    role_ids=[10],
                    expect_role_ids=[10],
                )
        finally:
            await database.close()

    asyncio.run(run())
    assert _panel(db_path).role_ids == [15]


# --------------------------------------------------------------------------- #
# チケット: 表示
# --------------------------------------------------------------------------- #
def test_tickets_page_lists_panels_and_log_channel(web):
    client, _oauth = web()
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert page.status_code == 200
        assert "#general" in page.text
        assert "色ロール" in page.text
        assert "未設定" in page.text
        assert "別のサーバーのパネル" not in page.text


# --------------------------------------------------------------------------- #
# チケット: ログの保存先（非公開必須）
# --------------------------------------------------------------------------- #


def test_ticket_panels_have_unique_multi_select_ids(web):
    """2 つ以上のパネルを並べても、複数選択の id / aria-labelledby が重複しない。"""
    client, _oauth = web()
    path = client.app.state.web_settings.db_path

    async def add_panel() -> None:
        database = Database(path)
        await database.connect()
        try:
            await tickets.create_panel(
                database,
                message_id=8011,
                guild_id=GUILD,
                channel_id=GENERAL,
                support_role_ids=[10],
            )
        finally:
            await database.close()

    asyncio.run(add_panel())
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert page.status_code == 200
        assert page.text.count('id="support_role_ids-8001-label"') == 1
        assert page.text.count('id="support_role_ids-8011-label"') == 1


def test_tickets_page_warns_when_saved_log_channel_is_not_private(web):
    """保存済みのログ先が公開チャンネルに変わっていたら、選び直しを促す。"""
    client, _oauth = web()
    path = client.app.state.web_settings.db_path

    async def point_to_public() -> None:
        database = Database(path)
        await database.connect()
        try:
            await guild_settings.update_settings(database, GUILD, log_channel_id=GENERAL)
        finally:
            await database.close()

    asyncio.run(point_to_public())
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert page.status_code == 200
        assert "非公開と確認できるチャンネルの一覧にありません" in page.text


def test_ticket_log_channel_accepts_private_channel_with_audit(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/log-channel",
            data={"csrf": me["csrf"], "log_channel_id": str(MOD_LOG)},
            follow_redirects=False,
        )
        assert "saved=log_channel" in _loc(response)
    assert _settings(path).log_channel_id == MOD_LOG
    assert "ticket.log_channel" in [log.action for log in _audit(path)]


@pytest.mark.parametrize(
    ("channel_id", "expected"),
    [
        (GENERAL, "@everyone"),
        (VOICE, "テキストチャンネル"),
        (UNKNOWN_PRIVACY, "確認できません"),
        (123456, "見つかりません"),
    ],
)
def test_ticket_log_channel_rejects_public_or_unverifiable(web, channel_id, expected):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/log-channel",
            data={"csrf": me["csrf"], "log_channel_id": str(channel_id)},
            follow_redirects=False,
        )
        assert "error=" in _loc(response), _loc(response)
        assert expected in _loc(response)
    assert _settings(path).log_channel_id is None


def test_ticket_log_channel_requires_csrf(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        _login(client)
        response = client.post(f"/guilds/{GUILD}/tickets/log-channel", data={"log_channel_id": str(MOD_LOG)})
        assert response.status_code == 403
    assert _settings(path).log_channel_id is None


# --------------------------------------------------------------------------- #
# チケット: パネルの編集
# --------------------------------------------------------------------------- #
def test_ticket_panel_text_is_saved_with_audit(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001",
            data={
                "csrf": me["csrf"],
                "title": "お問い合わせ",
                "description": "こちらからどうぞ。",
                "roles_present": "1",
                "support_role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert "saved=panel" in _loc(response)
    panel = _ticket_panel(path)
    assert panel.title == "お問い合わせ"
    assert panel.description == "こちらからどうぞ。"
    logs = [log for log in _audit(path) if log.action == "ticket.update"]
    assert logs, "監査ログに記録する"
    assert logs[0].detail["changes"] == {"title": "お問い合わせ", "description": "こちらからどうぞ。"}
    assert None not in logs[0].detail["changes"].values()
    # 別ギルドのパネルは変わらない。
    assert _ticket_panel(path, 8002).title == tickets.DEFAULT_PANEL_TITLE


def test_ticket_panel_support_role_change_is_saved(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001",
            data={
                "csrf": me["csrf"],
                "title": "",
                "description": "",
                "roles_present": "1",
                "support_role_ids": ["10", "15"],
            },
            follow_redirects=False,
        )
        assert "saved=panel" in _loc(response)
    assert _ticket_panel(path).support_role_ids == [10, 15]


@pytest.mark.parametrize(
    ("role_id", "expected"),
    [
        (11, "administrator"),
        (400, "@everyone"),
        (12, "managed"),
        (999, "見つかりません"),
    ],
)
def test_ticket_panel_rejects_unsafe_support_roles(web, role_id, expected):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001",
            data={
                "csrf": me["csrf"],
                "title": "",
                "description": "",
                "roles_present": "1",
                "support_role_ids": ["10", str(role_id)],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response), _loc(response)
        assert expected in _loc(response)
    assert _ticket_panel(path).support_role_ids == [10]


def test_ticket_panel_rejects_more_than_ten_support_roles(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001",
            data={
                "csrf": me["csrf"],
                "title": "",
                "description": "",
                "roles_present": "1",
                "support_role_ids": [str(role_id) for role_id in range(100, 111)],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response)
        assert "10" in _loc(response)
    assert _ticket_panel(path).support_role_ids == [10]


def test_ticket_panel_edit_requires_manage_channels(web):
    """MANAGE_GUILD + MANAGE_ROLES だけでは、チケットパネルは編集できない（Bot と同じ基準）。"""
    client, _oauth = web(permissions=MANAGE_GUILD | MANAGE_ROLES)
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001",
            data={
                "csrf": me["csrf"],
                "title": "乗っ取り",
                "description": "",
                "roles_present": "1",
                "support_role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response)
        assert "チャンネルを管理" in _loc(response)
    assert _ticket_panel(path).title == tickets.DEFAULT_PANEL_TITLE


def test_ticket_panel_write_rechecks_permissions(web):
    client, oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        assert client.get(f"/guilds/{GUILD}/tickets").status_code == 200
        oauth.revoked = True
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001",
            data={
                "csrf": me["csrf"],
                "title": "乗っ取り",
                "description": "",
                "roles_present": "1",
                "support_role_ids": ["10"],
            },
        )
        assert response.status_code == 403
    assert _ticket_panel(path).title == tickets.DEFAULT_PANEL_TITLE


def test_ticket_panel_save_conflict_returns_409_with_input_retry(web):
    """パネル編集の revision 競合は 409 を返し、入力値を保持した再送フォームに最新 revision を入れる。"""
    client, _oauth = web()
    path = client.app.state.web_settings.db_path

    async def bump() -> None:
        database = Database(path)
        await database.connect()
        try:
            await tickets.update_panel(database, 8001, guild_id=GUILD, title="他の人の変更")
        finally:
            await database.close()

    asyncio.run(bump())
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "title": "自分の変更",
                "description": "自分の説明文",
                "roles_present": "1",
                "support_role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 409
        assert "他の操作でチケットパネルが変更されました" in response.text
        assert 'name="title" value="自分の変更"' in response.text
        assert 'name="description"' in response.text
        assert 'name="revision" value="1"' in response.text
        assert "入力内容で上書き保存" in response.text
    stored = _ticket_panel(path)
    assert stored.title == "他の人の変更"
    assert stored.revision == 1


# --------------------------------------------------------------------------- #
# 共通ヘルパー（サービス層）
# --------------------------------------------------------------------------- #
def test_private_log_channel_problem_rules():
    snapshot = _snapshot()["guilds"][0]
    assert role_validation.private_log_channel_problem(snapshot, MOD_LOG) is None
    assert "非公開" in (role_validation.private_log_channel_problem(snapshot, GENERAL) or "")
    assert "テキストチャンネル" in (role_validation.private_log_channel_problem(snapshot, VOICE) or "")
    assert "確認できません" in (role_validation.private_log_channel_problem(snapshot, UNKNOWN_PRIVACY) or "")
    assert "見つかりません" in (role_validation.private_log_channel_problem(snapshot, 123456) or "")
    assert role_validation.private_log_channel_problem(None, MOD_LOG) is not None
    # `private` を持たない古いスナップショットは拒否する（fail-closed）。
    legacy = {"channels": [{"id": MOD_LOG, "name": "mod-log", "type": "text"}]}
    assert "確認できません" in (role_validation.private_log_channel_problem(legacy, MOD_LOG) or "")


def test_support_role_problems_are_fail_closed_without_snapshot():
    problems, warnings = tickets.support_role_problems_from_snapshot(None, [10])
    assert problems and "参加していない" in problems[0]
    assert warnings == []


def test_support_role_warns_for_strong_permissions_but_saves():
    """強い権限（manage_messages など）は拒否せず警告だけ（参照ロールのため）。"""
    problems, warnings = tickets.support_role_problems_from_snapshot(_snapshot()["guilds"][0], [15])
    assert problems == []
    assert warnings and "強い権限" in warnings[0]


# --------------------------------------------------------------------------- #
# チケット: 自動クローズ（無反応）
# --------------------------------------------------------------------------- #
def test_tickets_page_shows_autoclose_default_off(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert page.status_code == 200
        assert "チケットの自動クローズ" in page.text
        assert "無効（既定 OFF）" in page.text
        assert 'name="inactivity_hours"' in page.text
        assert 'name="grace_hours"' in page.text
        assert 'name="revision" value="0"' in page.text
    assert _autoclose(path).enabled is False


def test_ticket_autoclose_is_saved_clamped_and_audited(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/autoclose",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "inactivity_hours": "0",
                "grace_hours": "9999",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=autoclose" in _loc(response)
        page = client.get(f"/guilds/{GUILD}/tickets?saved=autoclose")
        assert "自動クローズ設定を保存しました" in page.text
    stored = _autoclose(path)
    assert stored.enabled is True
    assert stored.inactivity_hours == tickets.AUTOCLOSE_MIN_HOURS
    assert stored.grace_hours == tickets.AUTOCLOSE_MAX_HOURS
    assert stored.revision == 1
    logs = [log for log in _audit(path) if log.action == "ticket.autoclose"]
    assert logs, "監査ログに記録する"
    assert logs[0].detail["changes"] == {"enabled": True, "inactivity_hours": 1, "grace_hours": 720}
    # 別ギルドの設定は変わらない（既定のまま）。
    assert _autoclose(path, OTHER_GUILD).enabled is False


def test_ticket_autoclose_unchanged_submit_does_not_write(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/autoclose",
            data={"csrf": me["csrf"], "revision": "0", "inactivity_hours": "48", "grace_hours": "24"},
            follow_redirects=False,
        )
        assert "saved=unchanged" in _loc(response)
    assert _autoclose(path).revision == 0
    assert [log.action for log in _audit(path)] == []


def test_ticket_autoclose_conflict_returns_409_and_preserves_input(web):
    client, _oauth = web()
    db_path = client.app.state.web_settings.db_path

    async def bump() -> None:
        database = Database(db_path)
        await database.connect()
        try:
            await tickets.update_autoclose_settings(database, GUILD, enabled=True, inactivity_hours=1)
        finally:
            await database.close()

    asyncio.run(bump())
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/autoclose",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "inactivity_hours": "12",
                "grace_hours": "6",
            },
            follow_redirects=False,
        )
    assert response.status_code == 409
    assert "他の操作で自動クローズの設定が変更されました" in response.text
    assert 'name="inactivity_hours" value="12"' in response.text
    assert 'name="grace_hours" value="6"' in response.text
    assert 'name="revision"' in response.text
    assert _autoclose(db_path).inactivity_hours != 12


@pytest.mark.parametrize(
    ("inactivity", "grace", "expected"),
    [("abc", "24", "無反応とみなす時間"), ("48", "soon", "猶予時間")],
)
def test_ticket_autoclose_rejects_non_numeric_hours(web, inactivity, grace, expected):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/autoclose",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "inactivity_hours": inactivity,
                "grace_hours": grace,
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(response), _loc(response)
        assert expected in _loc(response)
    assert _autoclose(path).enabled is False


def test_ticket_autoclose_requires_csrf_and_manage_channels(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        missing_csrf = client.post(
            f"/guilds/{GUILD}/tickets/autoclose",
            data={"revision": "0", "enabled": "1", "inactivity_hours": "12", "grace_hours": "6"},
        )
        assert missing_csrf.status_code == 403
        assert _autoclose(path).enabled is False

    denied_client, _oauth = web(permissions=MANAGE_GUILD | MANAGE_ROLES)
    with denied_client:
        me = _login(denied_client)
        denied = denied_client.post(
            f"/guilds/{GUILD}/tickets/autoclose",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "inactivity_hours": "12",
                "grace_hours": "6",
            },
            follow_redirects=False,
        )
        assert "error=" in _loc(denied)
        assert "チャンネルを管理" in _loc(denied)
    assert _autoclose(path).enabled is False


def test_ticket_autoclose_write_rechecks_permissions(web):
    client, oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        assert client.get(f"/guilds/{GUILD}/tickets").status_code == 200
        oauth.revoked = True
        response = client.post(
            f"/guilds/{GUILD}/tickets/autoclose",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "enabled": "1",
                "inactivity_hours": "12",
                "grace_hours": "6",
            },
        )
        assert response.status_code == 403
    assert _autoclose(path).enabled is False


@pytest.mark.parametrize("revision", [None, "", "abc", "-1"])
def test_ticket_autoclose_requires_valid_revision(web, revision):
    """revision を省略・改ざんして楽観ロックを迂回できない。"""
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        data = {"csrf": me["csrf"], "enabled": "1", "inactivity_hours": "12", "grace_hours": "6"}
        if revision is not None:
            data["revision"] = revision
        response = client.post(f"/guilds/{GUILD}/tickets/autoclose", data=data, follow_redirects=False)
        assert "error=" in _loc(response), _loc(response)
    stored = _autoclose(path)
    assert stored.enabled is False
    assert stored.revision == 0


# --------------------------------------------------------------------------- #
# ロールパネル: ボタン式への切り替え（スキーマ v40）
# --------------------------------------------------------------------------- #
def test_rolepanel_style_switch_to_button_and_revision(web):
    client, _oauth = web()
    path = client.app.state.web_settings.db_path
    with client:
        me = _login(client)
        page = client.get(f"/guilds/{GUILD}/rolepanel")
        assert 'name="style"' in page.text
        assert 'name="revision" value="0"' in page.text

        response = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "title": "色ロール",
                "description": "好きな色を選んでください。",
                "mode": "multi",
                "style": "button",
                "roles_present": "1",
                "role_ids": ["10"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in _loc(response)
        panel = _panel(path)
        assert panel is not None
        assert panel.style == "button"
        assert panel.revision == 1

        page = client.get(f"/guilds/{GUILD}/rolepanel")
        assert "ボタン式" in page.text
        assert 'name="revision" value="1"' in page.text

        # 古い revision のまま保存すると 409（入力値を保持して再送できる）。
        conflict = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "title": "色ロール",
                "description": "好きな色を選んでください。",
                "mode": "multi",
                "style": "select",
            },
        )
        assert conflict.status_code == 409
        assert _panel(path).style == "button"

        # 不正な style は拒否して保存しない。
        bad = client.post(
            f"/guilds/{GUILD}/rolepanel/1",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "title": "色ロール",
                "description": "好きな色を選んでください。",
                "mode": "multi",
                "style": "dropdown",
            },
            follow_redirects=False,
        )
        assert bad.status_code == 302
        assert "error=" in _loc(bad)
        assert _panel(path).style == "button"
