"""Muse 再レビュー（v2, 2026-12-10）の中1〜中8・回帰2件に対する回帰テスト。

対象:
- 中1 トークン復号失敗／欠落セッションの fail-open
- 中2 purge 確認ボタンの引数順（回帰）
- 中3 transaction 内での pragma / schema_version / backup_to デッドロック（回帰）
- 中4 危険権限リストの漏れ（設定時・付与直前）
- 中5 Web HTML 経路の welcome / quarantine 管理者限定
- 中6 admin/exempt と auto/quarantine/panel の重なり
- 中7 warn の階層チェック
- 中8 setup の参照用ロールで managed を拒否
- 低〜中9/10 壊れたスナップショットの fail-closed・`@everyone` の admin/exempt
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from fastapi.testclient import TestClient

# `cogs.*` は discord.py の `load_extension` が毎回作り直す（sys.modules を差し替える）ため、
# モジュール／関数は各テストの中で import する。トップレベルで束縛すると bot フィクスチャを
# 使う別テストの後で古いモジュールを指したままになる。
from services import guild_settings, moderation, rolepanel, welcome
from services.database import Database
from services.guild_settings import GuildSettings
from services.role_validation import (
    PERMISSION_BITS,
    RoleValidationError,
    overlap_problem,
    validate_role_and_channel_fields,
    validate_welcome_fields,
)
from services.sessions import create as create_session
from services.tuning import DANGEROUS_ROLE_PERMISSIONS
from web.app import create_app
from web.auth import COOKIE_NAME, new_session_id, sign_session_id
from web.config import WebSettings

GOOD_GUILD = 100  # permissions=8（管理者）
MANAGE_GUILD_ONLY = 300  # permissions=32（サーバー管理のみ）


# --------------------------------------------------------------------------- #
# ヘルパー
# --------------------------------------------------------------------------- #
class _Role:
    """`>=` 比較（階層判定）ができるロール。"""

    def __init__(self, position: int = 10, name: str = "ロール") -> None:
        self.position = position
        self.name = name

    def __ge__(self, other: object) -> bool:
        return self.position >= other.position  # type: ignore[attr-defined]

    def __gt__(self, other: object) -> bool:
        return self.position > other.position  # type: ignore[attr-defined]

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Role) and other.position == self.position

    def __hash__(self) -> int:  # pragma: no cover - 比較用のダミー
        return hash(self.position)


def _discord_role(*, id: int = 50, position: int = 10, name: str = "ロール", permissions=None, managed: bool = False):
    role = MagicMock(spec=discord.Role)
    role.id = id
    role.name = name
    role.position = position
    role.mention = f"<@&{id}>"
    role.managed = managed
    role.is_default.return_value = False
    role.permissions = permissions or SimpleNamespace()
    return role


def _member(position: int = 10, *, member_id: int = 99, owner: bool = False):
    member = MagicMock(spec=discord.Member)
    member.id = 1 if owner else member_id
    member.top_role = _Role(position, "実行者")
    member.mention = f"<@{member.id}>"
    member.guild = SimpleNamespace(owner_id=1)
    member.roles = []
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    return member


def _guild(*, role: discord.Role | None = None, bot_position: int = 50):
    guild = MagicMock()
    guild.id = 1
    guild.owner_id = 1
    guild.me = SimpleNamespace(
        top_role=_Role(bot_position, "Bot"),
        guild_permissions=SimpleNamespace(manage_roles=True),
    )
    guild.get_role = lambda role_id: role if role is not None and role.id == role_id else None
    return guild


def web_settings(tmp_path: Path) -> WebSettings:
    return WebSettings(
        db_path=tmp_path / "web.db",
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://testserver/auth/callback",
        session_secret="test-session-secret",
        dev_token="",
    )


class FakeOAuth:
    async def exchange_code(self, code: str) -> str:
        return "access-token"

    async def fetch_user(self, token: str) -> dict:
        return {"id": "1", "username": "tester", "global_name": "テストユーザー", "avatar": None}

    async def fetch_guilds(self, token: str) -> list[dict]:
        return [
            {"id": str(GOOD_GUILD), "name": "管理サーバー", "permissions": "8", "icon": None, "owner": False},
            {"id": str(MANAGE_GUILD_ONLY), "name": "管理権限", "permissions": "32", "icon": None, "owner": False},
        ]

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}"


def _snapshot() -> dict:
    return {
        "ready": True,
        "guilds": [
            {
                "id": GOOD_GUILD,
                "name": "管理サーバー",
                "bot_top_role_position": 50,
                "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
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
                ],
            },
            {
                "id": MANAGE_GUILD_ONLY,
                "name": "管理権限",
                "bot_top_role_position": 50,
                "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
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
                ],
            },
        ],
        "latency_ms": 5,
    }


def _login(client: TestClient) -> dict:
    from urllib.parse import parse_qs, urlparse

    response = client.get("/auth/login", follow_redirects=False)
    location = response.headers["location"]
    state = parse_qs(urlparse(location).query)["state"][0]
    callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
    assert callback.status_code == 302
    return client.get("/api/me").json()


# --------------------------------------------------------------------------- #
# 中2（回帰）: purge 確認は (channel, member) の順で検証する
# --------------------------------------------------------------------------- #
def test_purge_confirm_passes_channel_then_member(monkeypatch):
    from cogs.admin import validation as admin

    calls: list[tuple[object, object, dict]] = []

    def fake_channel_usable_problem(channel, member, **kwargs):
        calls.append((channel, member, kwargs))
        return None

    monkeypatch.setattr(admin, "channel_usable_problem", fake_channel_usable_problem)
    channel = object()
    member = object()
    assert admin._purge_channel_problem(channel, member) is None
    assert calls == [(channel, member, {"permission": "manage_messages"})]


def test_purge_confirm_rejects_non_text_channel(monkeypatch):
    """引数が逆だと実チャンネルでも常にエラーになる（旧回帰の再現）。"""
    from cogs.admin import validation as admin

    seen: list[tuple[str, str]] = []

    def fake(channel, member, **kwargs):
        seen.append((type(channel).__name__, type(member).__name__))
        return None

    monkeypatch.setattr(admin, "channel_usable_problem", fake)
    admin._purge_channel_problem(SimpleNamespace(), SimpleNamespace())
    assert seen == [("SimpleNamespace", "SimpleNamespace")]


# --------------------------------------------------------------------------- #
# 中3（回帰）: transaction 内のデッドロックを即エラーにする
# --------------------------------------------------------------------------- #
async def test_transaction_rejects_pragma_schema_version_backup_to(db: Database, tmp_path):
    async with db.transaction():
        with pytest.raises(RuntimeError, match="pragma"):
            await db.pragma("journal_mode")
        with pytest.raises(RuntimeError, match="schema_version"):
            await db.schema_version()
        with pytest.raises(RuntimeError, match="backup_to"):
            await db.backup_to(tmp_path / "copy.db")
        with pytest.raises(RuntimeError):
            await db.write("INSERT INTO app_meta (key, value, updated_at) VALUES ('x', '1', 'now')")
    # トランザクションが終われば通常どおり使える（ロックが残っていない）。
    assert await db.schema_version() >= 1


async def test_child_task_inside_transaction_fails_fast(db: Database):
    async with db.transaction():
        child = asyncio.create_task(db.pragma("journal_mode"))
        with pytest.raises(RuntimeError, match="pragma"):
            await asyncio.wait_for(child, timeout=2)
        nested = asyncio.create_task(db.transaction().__aenter__())
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(nested, timeout=2)


# --------------------------------------------------------------------------- #
# 中4: 危険権限リストの網羅（設定時・付与直前）
# --------------------------------------------------------------------------- #
def test_every_dangerous_permission_has_a_bit():
    assert set(DANGEROUS_ROLE_PERMISSIONS) <= set(PERMISSION_BITS)


def test_every_dangerous_permission_is_detected_by_the_bot():
    from cogs.ui import role_is_dangerous

    for name in PERMISSION_BITS:
        permissions = SimpleNamespace(**{name: True})
        role = _discord_role(permissions=permissions)
        assert role_is_dangerous(role), name


@pytest.mark.parametrize(
    "name",
    [
        "manage_messages",
        "manage_nicknames",
        "move_members",
        "mute_members",
        "view_audit_log",
        "create_instant_invite",
        "manage_expressions",
        "manage_events",
    ],
)
def test_web_rejects_newly_covered_dangerous_permissions(name):
    permissions = PERMISSION_BITS[name]
    snapshot = {
        "bot_top_role_position": 50,
        "roles": [
            {
                "id": 7,
                "name": "危険",
                "position": 10,
                "permissions": permissions,
                "managed": False,
                "is_default": False,
                "channel_overwrites": {},
            }
        ],
    }
    with pytest.raises(RoleValidationError, match=name):
        validate_role_and_channel_fields(snapshot, {"auto_role_ids": [7]})
    with pytest.raises(RoleValidationError, match=name):
        validate_role_and_channel_fields(snapshot, {"quarantine_role_id": 7})


# --------------------------------------------------------------------------- #
# 中4/低9: 壊れたスナップショットは fail-closed
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "role",
    [
        {"id": 1, "name": "x", "position": 10, "managed": False, "is_default": False},  # permissions 欠落
        {"id": 1, "name": "x", "position": 10, "permissions": 0, "is_default": False},  # managed 欠落
        {"id": 1, "name": "x", "position": 10, "managed": False, "permissions": 0},  # is_default 欠落
        {
            "id": 1,
            "name": "x",
            "position": "10",
            "permissions": 0,
            "managed": False,
            "is_default": False,
            "channel_overwrites": {},
        },  # position が文字列
        {"id": 1, "name": "x", "position": 10, "permissions": "0", "managed": False, "is_default": False},
    ],
)
def test_broken_snapshot_role_is_rejected(role):
    snapshot = {"bot_top_role_position": 50, "roles": [role]}
    with pytest.raises(RoleValidationError):
        validate_role_and_channel_fields(snapshot, {"auto_role_ids": [1]})


def test_missing_bot_top_role_position_is_rejected():
    snapshot = {
        "bot_top_role_position": None,
        "roles": [{"id": 1, "name": "x", "position": 10, "permissions": 0, "managed": False, "is_default": False}],
    }
    with pytest.raises(RoleValidationError, match="最上位ロール"):
        validate_role_and_channel_fields(snapshot, {"auto_role_ids": [1]})
    with pytest.raises(RoleValidationError):
        validate_welcome_fields(snapshot, {"auto_role_ids": [1]})


# --------------------------------------------------------------------------- #
# 中5/中8: 参照用ロールは managed を拒否し、危険権限は許す（setup と Web を統一）
# --------------------------------------------------------------------------- #
def test_reference_role_rejects_managed_and_everyone():
    from cogs.setup import _reference_role_problem

    managed = _discord_role(managed=True)
    actor = _member(50)
    assert "外部連携" in (_reference_role_problem(_guild(), managed, actor) or "")
    default = _discord_role()
    default.is_default.return_value = True
    assert "everyone" in (_reference_role_problem(_guild(), default, actor) or "")


def test_reference_role_allows_dangerous_permissions():
    """administrator 付きの正当な管理者ロールを免除対象にできる（過剰ブロックの解消）。"""
    from cogs.setup import _reference_role_problem

    admin = _discord_role(permissions=SimpleNamespace(administrator=True))
    assert _reference_role_problem(_guild(), admin, _member(50)) is None
    snapshot = {
        "bot_top_role_position": 50,
        "roles": [
            {
                "id": 9,
                "name": "管理者",
                "position": 10,
                "permissions": 1 << 3,
                "managed": False,
                "is_default": False,
                "channel_overwrites": {},
            }
        ],
    }
    validate_role_and_channel_fields(snapshot, {"admin_role_ids": [9]})


def test_web_rejects_managed_reference_role():
    snapshot = {
        "bot_top_role_position": 50,
        "roles": [
            {
                "id": 9,
                "name": "ブースター",
                "position": 10,
                "permissions": 0,
                "managed": True,
                "is_default": False,
                "channel_overwrites": {},
            }
        ],
    }
    with pytest.raises(RoleValidationError, match="外部連携"):
        validate_role_and_channel_fields(snapshot, {"admin_role_ids": [9]})


# --------------------------------------------------------------------------- #
# 中6: admin/exempt と auto/quarantine/panel の重なり
# --------------------------------------------------------------------------- #
def test_overlap_problem_names_both_roles():
    problem = overlap_problem({"admin_role_ids": [5], "auto_role_ids": [5]})
    assert problem is not None and "管理者/Mod ロール" in problem and "自動付与ロール" in problem


async def test_admin_role_cannot_be_quarantine_or_auto_or_panel_role(db: Database):
    await guild_settings.update_settings(db, 1, admin_role_ids=[10])
    with pytest.raises(ValueError, match="両方に指定"):
        await guild_settings.update_settings(db, 1, quarantine_role_id=10)
    with pytest.raises(ValueError, match="両方に指定"):
        await welcome.update_settings(db, 1, auto_role_ids=[10])
    with pytest.raises(ValueError, match="両方に指定"):
        await rolepanel.create_panel(db, message_id=111, guild_id=1, channel_id=2, title="パネル", role_ids=[10])


async def test_auto_role_cannot_become_admin_role(db: Database):
    await welcome.update_settings(db, 1, auto_role_ids=[20])
    with pytest.raises(ValueError, match="両方に指定"):
        await guild_settings.update_settings(db, 1, admin_role_ids=[20])


async def test_panel_role_cannot_become_exempt_role(db: Database):
    await rolepanel.create_panel(db, message_id=222, guild_id=1, channel_id=2, title="パネル", role_ids=[30])
    with pytest.raises(ValueError, match="両方に指定"):
        await guild_settings.update_settings(db, 1, exempt_role_ids=[30])


async def test_quarantine_cannot_equal_exempt(db: Database):
    with pytest.raises(ValueError, match="両方に指定"):
        await guild_settings.update_settings(db, 1, exempt_role_ids=[40], quarantine_role_id=40)


async def test_unrelated_setting_save_is_not_blocked_by_legacy_overlap(db: Database):
    await db.write(
        "INSERT INTO guild_settings (guild_id, admin_role_ids, exempt_role_ids, updated_at)"
        " VALUES (1, '[50]', '[50]', 'now')"
    )
    updated = await guild_settings.update_settings(db, 1, preset="strict")
    assert updated.preset == "strict"


def test_setup_draft_rejects_overlapping_roles():
    """隔離ロールを管理者/Mod ロールと重ねられない（変えた項目が関わる重なり）。"""
    from cogs.setup import _item_problems

    draft = {"admin_role_ids": [50], "exempt_role_ids": [], "quarantine_role_id": 50}
    current = GuildSettings(guild_id=1, admin_role_ids=[50])
    problems = _item_problems(
        _guild(role=_discord_role(id=50)), draft, _member(50), current, keys=["quarantine_role_id"]
    )
    assert "両方に指定" in problems["quarantine_role_id"]


def test_setup_draft_allows_unchanged_legacy_overlap():
    """保存済みの重なりを直さずにプリセットだけ変える操作は止めない。"""
    from cogs.setup import _item_problems

    draft = {"admin_role_ids": [50], "exempt_role_ids": [], "quarantine_role_id": 50}
    current = GuildSettings(guild_id=1, admin_role_ids=[50], quarantine_role_id=50)
    assert _item_problems(_guild(role=_discord_role(id=50)), draft, _member(50), current, keys=["preset"]) == {}


# --------------------------------------------------------------------------- #
# 中6/低10: 付与直前の再検証と `@everyone` の扱い
# --------------------------------------------------------------------------- #
def test_reserved_role_problem_blocks_admin_exempt_and_quarantine():
    from cogs.ui import reserved_role_problem

    settings = GuildSettings(guild_id=1, admin_role_ids=[50], exempt_role_ids=[60], quarantine_role_id=70)
    assert "管理者" in (reserved_role_problem(_discord_role(id=50), settings) or "")
    assert "除外" in (reserved_role_problem(_discord_role(id=60), settings) or "")
    assert "隔離" in (reserved_role_problem(_discord_role(id=70), settings) or "")
    assert reserved_role_problem(_discord_role(id=80), settings) is None


def test_everyone_in_admin_role_list_does_not_make_everyone_moderator():
    from cogs.ui import member_is_moderator

    settings = GuildSettings(guild_id=1, admin_role_ids=[1])
    member = _member(10)
    member.guild_permissions = SimpleNamespace(manage_guild=False, administrator=False)
    member.roles = [SimpleNamespace(id=1)]
    assert member_is_moderator(member, settings) is False
    assert settings.admin_role_set == set()
    assert GuildSettings(guild_id=1, exempt_role_ids=[1]).exempt_role_set == set()


async def test_web_legacy_auto_role_skipped_when_it_became_admin_role(bot, db):
    """welcome に保存済みの旧データが管理者ロールと重なっても、参加時に配らない。"""
    await guild_settings.update_settings(db, 1, admin_role_ids=[50])
    await db.write(
        "INSERT INTO welcome_settings (guild_id, join_message, leave_message, auto_role_ids, enabled,"
        " embed_title, embed_color, updated_at) VALUES (1, 'j', 'l', '[50]', 1, 't', 0, 'now')"
    )
    cog = bot.get_cog("Welcome")
    role = _discord_role(id=50)
    guild = _guild(role=role)
    member = _member(10, member_id=7)
    member.guild = guild
    await cog._announce(member, joined=True)
    member.add_roles.assert_not_awaited()


async def test_panel_does_not_grant_admin_role(bot, db):
    """パネル作成後に管理者ロールへ指定されたロールは、押されても配らない。"""
    await guild_settings.update_settings(db, 1, admin_role_ids=[50])
    await db.write(
        "INSERT INTO rolepanel_panels (message_id, guild_id, channel_id, short_id, title, description, mode,"
        " role_ids, created_at) VALUES (9001, 1, 2, 1, 'パネル', '', 'single', '[50]', 'now')"
    )
    role = _discord_role(id=50, position=10)
    guild = _guild(role=role)
    guild.roles = [role]
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(10, member_id=7),
        message=SimpleNamespace(id=9001),
        data={"values": ["50"]},
        client=SimpleNamespace(db=db),
        response=AsyncMock(),
        followup=AsyncMock(),
    )
    from cogs.rolepanel import RolePanelView

    view = RolePanelView(
        rolepanel.RolePanel(message_id=9001, guild_id=1, channel_id=2, title="パネル", mode="single", role_ids=[50])
    )
    await view.toggle_role(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "管理者/Mod ロール" in embed.description
    interaction.user.add_roles.assert_not_awaited()


async def test_quarantine_falls_back_to_timeout_when_role_overlaps_admin(bot, db):
    cog = bot.get_cog("AntiRaid")
    member = _member(10, member_id=7)
    guild = _guild(role=_discord_role(id=50))
    member.guild = guild
    member.timeout = AsyncMock()
    settings = GuildSettings(guild_id=1, admin_role_ids=[50], quarantine_role_id=50)
    assert await cog._quarantine(member, settings) == "timeout"
    member.add_roles.assert_not_awaited()


# --------------------------------------------------------------------------- #
# 中5: Web HTML 経路の welcome / quarantine は管理者だけ
# --------------------------------------------------------------------------- #
def _seeded_db(path: Path) -> None:
    async def seed() -> None:
        database = Database(path)
        await database.connect()
        await guild_settings.update_settings(database, GOOD_GUILD, log_channel_id=555)
        await database.close()

    asyncio.run(seed())


def test_html_welcome_auto_roles_require_administrator(tmp_path):
    from services import bot_bridge

    _seeded_db(tmp_path / "web.db")
    bot_bridge.set_snapshot(_snapshot())
    app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        # サーバー管理のみ（MANAGE_GUILD）では自動付与ロールを変えられない。
        denied = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/welcome",
            data={"csrf": me["csrf"], "auto_role_ids": "1", "enabled": "1"},
            follow_redirects=False,
        )
        assert denied.status_code == 302
        assert "error=" in denied.headers["location"]
        # 管理者は変更できる。
        allowed = client.post(
            f"/guilds/{GOOD_GUILD}/welcome",
            data={"csrf": me["csrf"], "auto_role_ids": "1", "enabled": "1"},
            follow_redirects=False,
        )
        assert allowed.status_code == 302
        assert "saved=1" in allowed.headers["location"]
        assert client.get(f"/api/guilds/{GOOD_GUILD}/welcome").json()["auto_role_ids"] == [1]


def test_api_enabling_welcome_with_existing_auto_roles_requires_administrator(tmp_path):
    from services import bot_bridge

    _seeded_db(tmp_path / "web.db")

    async def seed_welcome() -> None:
        database = Database(tmp_path / "web.db")
        await database.connect()
        await welcome.update_settings(database, MANAGE_GUILD_ONLY, auto_role_ids=[1])
        await database.close()

    asyncio.run(seed_welcome())
    bot_bridge.set_snapshot(_snapshot())
    app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        denied = client.put(
            f"/api/guilds/{MANAGE_GUILD_ONLY}/welcome",
            json={"enabled": True, "csrf": me["csrf"]},
        )
        assert denied.status_code == 403
        allowed = client.post(
            f"/guilds/{GOOD_GUILD}/welcome",
            data={"csrf": me["csrf"], "auto_role_ids": "1", "enabled": "1"},
            follow_redirects=False,
        )
        assert "saved=1" in allowed.headers["location"]


def test_html_quarantine_requires_administrator(tmp_path):
    from services import bot_bridge

    _seeded_db(tmp_path / "web.db")
    bot_bridge.set_snapshot(_snapshot())
    app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        denied = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/settings",
            data={"csrf": me["csrf"], "quarantine_role_id": "1"},
            follow_redirects=False,
        )
        assert denied.status_code == 302
        assert "error=" in denied.headers["location"]
        allowed = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": me["csrf"], "quarantine_role_id": "1"},
            follow_redirects=False,
        )
        assert "saved=1" in allowed.headers["location"]


# --------------------------------------------------------------------------- #
# 中1: トークンが無い／復号できないセッションは保存済みギルドで操作できない
# --------------------------------------------------------------------------- #
def _store_session(path: Path, *, dev: bool) -> str:
    session_id = new_session_id()

    async def store() -> None:
        database = Database(path)
        await database.connect()
        await create_session(
            database,
            session_id,
            user_id="1",
            name="テスト",
            csrf="csrf-token",
            guilds=[{"id": str(GOOD_GUILD), "name": "管理サーバー", "permissions": "8"}],
            access_token=None,  # 復号失敗・欠落を再現
            dev=dev,
            token_key="test-session-secret",
        )
        await database.close()

    asyncio.run(store())
    return session_id


def test_session_without_access_token_is_rejected(tmp_path):
    from services import bot_bridge

    _seeded_db(tmp_path / "web.db")
    session_id = _store_session(tmp_path / "web.db", dev=False)
    bot_bridge.set_snapshot(_snapshot())
    app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        client.cookies.set(COOKIE_NAME, sign_session_id(session_id, "test-session-secret"))
        page = client.get("/", follow_redirects=False)
        assert page.status_code == 302 and page.headers["location"] == "/login?resume=1"
        assert client.get("/api/me").status_code == 401
        assert client.get(f"/guilds/{GOOD_GUILD}/settings", follow_redirects=False).status_code == 302
        # 保存済みギルドで設定変更もできない。
        blocked = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": "csrf-token", "preset": "strict"},
            follow_redirects=False,
        )
        assert blocked.status_code == 302 and blocked.headers["location"] == "/login?resume=1"


def _store_legacy_v1_session(path: Path, *, dev: bool) -> str:
    """旧 `enc:v1:` 形式のトークンを持つ行を作る（クリーン切替で無効になることを見る）。"""
    import base64

    from services.sessions import session_key

    session_id = new_session_id()

    async def store() -> None:
        database = Database(path)
        await database.connect()
        await create_session(
            database,
            session_id,
            user_id="1",
            name="テスト",
            csrf="csrf-token",
            guilds=[{"id": str(GOOD_GUILD), "name": "管理サーバー", "permissions": "8"}],
            access_token="old-token",
            dev=dev,
            token_key="test-session-secret",
        )
        legacy = "enc:v1:" + base64.urlsafe_b64encode(b"\x00" * 48).decode("ascii")
        await database.write(
            "UPDATE web_sessions SET access_token = ? WHERE session_id = ?", (legacy, session_key(session_id))
        )
        await database.close()

    asyncio.run(store())
    return session_id


def _session_row_count(path: Path) -> int:
    async def count() -> int:
        database = Database(path)
        await database.connect()
        try:
            cursor = await database.conn.execute("SELECT COUNT(*) AS total FROM web_sessions")
            row = await cursor.fetchone()
            await cursor.close()
            return int(row["total"])
        finally:
            await database.close()

    return asyncio.run(count())


def test_legacy_v1_session_is_deleted_and_requires_relogin(tmp_path):
    """`enc:v1:` のセッションは読めない→非 dev は行ごと削除して再ログインになる。"""
    from services import bot_bridge

    _seeded_db(tmp_path / "web.db")
    session_id = _store_legacy_v1_session(tmp_path / "web.db", dev=False)
    bot_bridge.set_snapshot(_snapshot())
    app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        client.cookies.set(COOKIE_NAME, sign_session_id(session_id, "test-session-secret"))
        assert client.get("/api/me").status_code == 401
        page = client.get("/", follow_redirects=False)
        assert page.status_code == 302 and page.headers["location"] == "/login?resume=1"
    # 平文・v1 形式の行を上書きして残さない（無効なセッションは削除する）。
    assert _session_row_count(tmp_path / "web.db") == 0


def test_dev_session_with_a_legacy_v1_token_is_kept(tmp_path):
    """dev セッションはトークンを持たなくてよいので、復号できなくても維持される。"""
    from services import bot_bridge

    _seeded_db(tmp_path / "web.db")
    session_id = _store_legacy_v1_session(tmp_path / "web.db", dev=True)
    bot_bridge.set_snapshot(_snapshot())
    app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        client.cookies.set(COOKIE_NAME, sign_session_id(session_id, "test-session-secret"))
        assert client.get("/api/me").status_code == 200
    assert _session_row_count(tmp_path / "web.db") == 1


def test_dev_session_without_token_still_works(tmp_path):
    from services import bot_bridge

    _seeded_db(tmp_path / "web.db")
    session_id = _store_session(tmp_path / "web.db", dev=True)
    bot_bridge.set_snapshot(_snapshot())
    app = create_app(settings=web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        client.cookies.set(COOKIE_NAME, sign_session_id(session_id, "test-session-secret"))
        assert client.get("/api/me").status_code == 200


# --------------------------------------------------------------------------- #
# 中7: warn の階層チェック
# --------------------------------------------------------------------------- #
async def test_warn_cannot_target_higher_member(bot, db: Database):
    cog = bot.get_cog("Admin")
    guild = _guild()
    guild.id = 1
    ctx = SimpleNamespace(
        defer=AsyncMock(),
        send=AsyncMock(),
        reply=AsyncMock(),
        guild=guild,
        author=_member(10),
    )
    target = _member(30, member_id=5)
    target.guild = guild
    await cog.warn.callback(cog, ctx, target, "理由")
    ctx.send.assert_awaited()
    assert "警告できません" in ctx.send.await_args.kwargs["embed"].title
    assert await moderation.history_for_user(db, 1, 5) == []


async def test_warn_cannot_target_self(bot, db: Database):
    cog = bot.get_cog("Admin")
    guild = _guild()
    ctx = SimpleNamespace(
        defer=AsyncMock(),
        send=AsyncMock(),
        reply=AsyncMock(),
        guild=guild,
        author=_member(10, member_id=5),
    )
    target = _member(10, member_id=5)
    target.guild = guild
    await cog.warn.callback(cog, ctx, target, "理由")
    ctx.send.assert_awaited()
    assert "警告できません" in ctx.send.await_args.kwargs["embed"].title
    assert await moderation.history_for_user(db, 1, 5) == []


# --------------------------------------------------------------------------- #
# 追加の指摘（CodeRabbit 再レビュー）
# --------------------------------------------------------------------------- #
def test_purge_checks_bot_read_message_history(monkeypatch):
    """Bot に履歴閲覧権限が無いと「0 件削除」で成功表示してしまうため、事前に止める。"""
    from cogs.admin import validation as admin

    monkeypatch.setattr(admin, "channel_usable_problem", lambda *args, **kwargs: None)
    channel = MagicMock(spec=discord.TextChannel)
    channel.mention = "#general"
    channel.permissions_for.return_value = SimpleNamespace(read_message_history=False, manage_messages=True)
    problem = admin._purge_channel_problem(channel, _member(10), _member(50))
    assert problem is not None and "メッセージ履歴を読む" in problem

    channel.permissions_for.return_value = SimpleNamespace(read_message_history=True, manage_messages=True)
    assert admin._purge_channel_problem(channel, _member(10), _member(50)) is None


async def test_apply_action_reports_timeout_when_quarantine_is_unusable(bot, db):
    """隔離ロールが管理者ロールと重なる旧設定では、実際の処置（timeout）を返す。"""
    from services import heat

    cog = bot.get_cog("AntiRaid")
    message = MagicMock()
    message.delete = AsyncMock()
    message.id = 55
    message.guild.id = 1
    message.channel.send = AsyncMock()
    member = MagicMock(spec=discord.Member)
    member.id = 77
    member.mention = "<@77>"
    member.guild = SimpleNamespace(id=1, name="テストサーバー")
    member.send = AsyncMock()
    member.timeout = AsyncMock()
    settings = GuildSettings(guild_id=1, admin_role_ids=[50], quarantine_role_id=50)
    assert await cog._apply_action(message, member, settings, heat.Stage.QUARANTINE) == "timeout"
    member.timeout.assert_awaited()
    member.add_roles.assert_not_awaited()
    history = await moderation.history_for_user(db, 1, 77)
    assert history and history[0].action == moderation.ACTION_TIMEOUT


async def test_child_task_can_write_after_parent_transaction_ends(db):
    """親のトランザクション中に作った子タスクでも、コミット後は書き込める。"""
    ready = asyncio.Event()

    async def child() -> int:
        await ready.wait()
        return await db.write("INSERT INTO app_meta (key, value, updated_at) VALUES ('child', '1', 'now')")

    async with db.transaction():
        task = asyncio.create_task(child())
        await asyncio.sleep(0)
        assert not task.done()
    ready.set()
    assert await asyncio.wait_for(task, timeout=2) == 1


async def test_panel_creation_conflict_check_is_transactional(db):
    """重なり検査とパネル保存が同じトランザクションで行われる（保存後に齟齬が残らない）。"""
    await guild_settings.update_settings(db, 1, admin_role_ids=[50])
    with pytest.raises(ValueError, match="両方に指定"):
        await rolepanel.create_panel(db, message_id=333, guild_id=1, channel_id=2, title="パネル", role_ids=[50])
    # 失敗した保存は残らない。
    assert await rolepanel.get_panel(db, 333) is None


async def test_auto_and_panel_may_share_a_normal_role(db):
    """入室時に付けて、パネルで外せる普通のロールは許可する（予約ロールだけが対象）。"""
    await welcome.update_settings(db, 1, auto_role_ids=[50])
    panel = await rolepanel.create_panel(db, message_id=444, guild_id=1, channel_id=2, title="パネル", role_ids=[50])
    assert panel.role_ids == [50]


async def test_unchanged_admin_role_does_not_block_preset_save(db):
    """管理者/隔離が同じ旧データでも、ロールを変えずにプリセットだけ保存できる。"""
    await db.write(
        "INSERT INTO guild_settings (guild_id, preset, admin_role_ids, quarantine_role_id, updated_at)"
        " VALUES (1, 'standard', '[50]', 50, 'now')"
    )
    updated = await guild_settings.update_settings(db, 1, preset="strict", admin_role_ids=[50])
    assert updated.preset == "strict"
