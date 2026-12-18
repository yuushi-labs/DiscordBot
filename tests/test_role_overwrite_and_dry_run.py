"""PR #5 の回帰テスト（Muse 再レビュー v2 の残り 2 点）。

- 中4残り: チャンネル権限の上書き（非公開チャンネルの閲覧・チャンネル内の危険権限）を
  持つロールを、Web（スナップショット）と Bot（付与直前）の両方で検出して拒否する。
- 中10残り: 既存の隔離ロールを残したまま `dry_run` を解除する経路を、管理者限定にし、
  隔離ロールの再検証（危険権限・チャンネル上書き・階層・admin/exempt との重なり）を
  必ず通す。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest
from fastapi.testclient import TestClient

from services import guild_settings
from services.database import Database
from services.guild_settings import GuildSettings
from services.role_validation import (
    PERMISSION_BITS,
    VIEW_CHANNEL,
    RoleValidationError,
    channel_access_problem,
    dry_run_disable_needs_admin,
    merge_channel_allow,
    validate_role_and_channel_fields,
    validate_welcome_fields,
)
from web.app import create_app
from web.config import WebSettings

GOOD_GUILD = 100  # permissions=8（管理者）
MANAGE_GUILD_ROLES_GUILD = 301  # permissions=32|1<<28（サーバー管理＋ロールの管理。管理者ではない）
MANAGE_GUILD_ROLES_PERMISSIONS = (1 << 5) | (1 << 28)

MANAGE_MESSAGES = PERMISSION_BITS["manage_messages"]
MANAGE_ROLES = PERMISSION_BITS["manage_roles"]


# --------------------------------------------------------------------------- #
# スナップショット（Web が受け取る形）のヘルパー
# --------------------------------------------------------------------------- #
def _role(
    role_id: int,
    *,
    name: str = "ロール",
    position: int = 10,
    permissions: int = 0,
    managed: bool = False,
    is_default: bool = False,
    overwrites: dict[int, dict[str, object]] | None = None,
    with_overwrites: bool = True,
) -> dict:
    role: dict = {
        "id": role_id,
        "name": name,
        "position": position,
        "permissions": permissions,
        "managed": managed,
        "is_default": is_default,
    }
    if with_overwrites:
        role["channel_overwrites"] = overwrites or {}
    return role


def _snapshot(*roles: dict, channels: list[dict] | None = None) -> dict:
    return {
        "bot_top_role_position": 50,
        "channels": channels or [{"id": 555, "name": "mod-log", "type": "text"}],
        "roles": list(roles),
    }


# --------------------------------------------------------------------------- #
# 中4残り: チャンネル権限の上書き（Web スナップショット）
# --------------------------------------------------------------------------- #
def test_channel_overwrite_dangerous_permission_is_rejected():
    snapshot = _snapshot(_role(5, overwrites={555: {"allow": MANAGE_MESSAGES, "private": False}}))
    with pytest.raises(RoleValidationError, match="チャンネル権限の上書き"):
        validate_role_and_channel_fields(snapshot, {"auto_role_ids": [5]})
    with pytest.raises(RoleValidationError, match="チャンネル権限の上書き"):
        validate_role_and_channel_fields(snapshot, {"quarantine_role_id": 5})
    with pytest.raises(RoleValidationError, match="チャンネル権限の上書き"):
        validate_welcome_fields(snapshot, {"auto_role_ids": [5]})


def test_channel_overwrite_private_channel_view_is_rejected():
    snapshot = _snapshot(_role(5, overwrites={777: {"allow": VIEW_CHANNEL, "private": True}}))
    with pytest.raises(RoleValidationError, match="非公開チャンネル"):
        validate_role_and_channel_fields(snapshot, {"quarantine_role_id": 5})


def test_channel_overwrite_public_channel_view_is_allowed():
    snapshot = _snapshot(_role(5, overwrites={777: {"allow": VIEW_CHANNEL, "private": False}}))
    validate_role_and_channel_fields(snapshot, {"auto_role_ids": [5]})
    validate_role_and_channel_fields(snapshot, {"quarantine_role_id": 5})


def test_reference_roles_may_have_channel_overwrites():
    """管理者/除外ロールは参照用で Bot が配らないため、上書きを許す。"""
    role = _role(
        9,
        permissions=PERMISSION_BITS["administrator"],
        overwrites={777: {"allow": MANAGE_MESSAGES, "private": True}},
    )
    validate_role_and_channel_fields(_snapshot(role), {"admin_role_ids": [9]})


@pytest.mark.parametrize(
    "overwrites",
    [
        None,  # channel_overwrites 欠落（旧スナップショット・壊れたデータ）
        "777",  # dict ではない
        {777: "8"},  # 値が dict ではない
        {777: {"allow": "8", "private": False}},  # allow が文字列
        {777: {"allow": 8, "private": "no"}},  # private が bool ではない
        {777: {"private": False}},  # allow 欠落
        {"abc": {"allow": 8, "private": False}},  # チャンネル ID が数値でない
    ],
)
def test_broken_channel_overwrites_are_fail_closed(overwrites):
    role = _role(5)
    if overwrites is None:
        role.pop("channel_overwrites")
    else:
        role["channel_overwrites"] = overwrites
    with pytest.raises(RoleValidationError, match="チャンネル権限を確認できない"):
        validate_role_and_channel_fields(_snapshot(role), {"quarantine_role_id": 5})


def test_merge_channel_allow_prefers_channel_over_category():
    assert merge_channel_allow((MANAGE_MESSAGES, 0), (0, 0)) == MANAGE_MESSAGES
    assert merge_channel_allow((MANAGE_MESSAGES, 0), (MANAGE_MESSAGES, 0)) == MANAGE_MESSAGES
    # チャンネル個別の拒否がカテゴリの許可を打ち消す（Discord と同じ優先順位）。
    assert merge_channel_allow((MANAGE_MESSAGES, 0), (0, MANAGE_MESSAGES)) == 0
    # カテゴリの拒否よりチャンネル個別の許可が優先される。
    assert merge_channel_allow((0, MANAGE_MESSAGES), (MANAGE_MESSAGES, 0)) == MANAGE_MESSAGES
    assert merge_channel_allow(None, (0, 0)) == 0


def test_channel_access_problem_lists_names_and_limits_output():
    problem = channel_access_problem(
        "ロール",
        {1: (VIEW_CHANNEL, True), 2: (VIEW_CHANNEL, True), 3: (VIEW_CHANNEL, True), 4: (VIEW_CHANNEL, True)},
        channel_names={1: "秘密1", 2: "秘密2", 3: "秘密3", 4: "秘密4"},
        limit=2,
    )
    assert problem is not None
    assert "#秘密1" in problem and "#秘密2" in problem and "他2件" in problem
    assert channel_access_problem("ロール", {1: (VIEW_CHANNEL, False)}) is None


# --------------------------------------------------------------------------- #
# 中4残り: Bot 側（付与直前）のチャンネル上書き検出
# --------------------------------------------------------------------------- #
class _Target:
    """`default_role` 等の代替（辞書のキーにできるようハッシュ可能にする）。"""

    def __init__(self, target_id: int = 1, *, view_channel: bool = True) -> None:
        self.id = target_id
        self.permissions = SimpleNamespace(view_channel=view_channel)


EVERYONE = _Target(1)


class _Overwrite:
    def __init__(self, allow: int = 0, deny: int = 0, view_channel: bool | None = None) -> None:
        self._allow = allow
        self._deny = deny
        self.view_channel = view_channel

    def pair(self) -> tuple[discord.Permissions, discord.Permissions]:
        # discord.py と同じく `Permissions` を返す（実装側が `.value` へ直すことを確認する）。
        return discord.Permissions(self._allow), discord.Permissions(self._deny)


class _Channel:
    def __init__(self, channel_id: int, name: str, *, overwrites: dict | None = None, category=None) -> None:
        self.id = channel_id
        self.name = name
        self.category = category
        self.type = "text"
        self.overwrites = dict(overwrites or {})

    def overwrites_for(self, target) -> _Overwrite:
        # 実物同様、対象の ID で引く（`default_role` は別インスタンスでも一致させる）。
        target_id = getattr(target, "id", None)
        for key, value in self.overwrites.items():
            if getattr(key, "id", None) == target_id:
                return value
        return _Overwrite()


def _discord_role(role_id: int = 5, *, name: str = "ロール", position: int = 10) -> discord.Role:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.position = position
    role.mention = f"<@&{role_id}>"
    role.managed = False
    role.is_default.return_value = False
    role.permissions = SimpleNamespace(value=0)  # 危険権限なし
    role.color = SimpleNamespace(value=0)
    return role


def _member(*, administrator: bool = True) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = 7
    member.guild = SimpleNamespace(owner_id=999)
    member.top_role = SimpleNamespace(position=45, name="実行者")
    member.roles = []
    member.guild_permissions = SimpleNamespace(administrator=administrator)
    return member


def _live_guild(*channels: _Channel, base_view: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        owner_id=999,
        me=SimpleNamespace(
            top_role=SimpleNamespace(position=50, name="Bot"),
            guild_permissions=SimpleNamespace(manage_roles=True, value=8),
        ),
        default_role=_Target(1, view_channel=base_view),
        channels=list(channels),
        roles=[],
        get_role=lambda role_id: None,
    )


def test_live_channel_overwrite_flags_private_channel_view():
    from cogs.ui import role_channel_overwrite_problem

    role = _discord_role()
    private = _Channel(
        30, "秘密", overwrites={EVERYONE: _Overwrite(view_channel=False), role: _Overwrite(VIEW_CHANNEL)}
    )
    problem = role_channel_overwrite_problem(_live_guild(private), role)  # type: ignore[arg-type]
    assert problem is not None and "非公開チャンネル" in problem


def test_live_channel_overwrite_flags_dangerous_permission():
    from cogs.ui import role_channel_overwrite_problem

    role = _discord_role()
    channel = _Channel(31, "一般", overwrites={role: _Overwrite(MANAGE_MESSAGES)})
    problem = role_channel_overwrite_problem(_live_guild(channel), role)  # type: ignore[arg-type]
    assert problem is not None and "危険な権限" in problem


def test_live_channel_overwrite_merges_category():
    from cogs.ui import channel_overwrite_entries, role_channel_overwrite_problem

    role = _discord_role()
    category = _Channel(
        40, "カテゴリ", overwrites={EVERYONE: _Overwrite(view_channel=False), role: _Overwrite(VIEW_CHANNEL)}
    )
    child = _Channel(41, "子", category=category)
    guild = _live_guild(child)
    entries = channel_overwrite_entries(guild)  # type: ignore[arg-type]
    # カテゴリの上書きが子チャンネルへ合成され、非公開として検出される。
    assert entries[role.id][41] == (VIEW_CHANNEL, True)
    problem = role_channel_overwrite_problem(guild, role)  # type: ignore[arg-type]
    assert problem is not None and "非公開チャンネル" in problem


def test_live_channel_overwrite_denied_by_channel_is_not_flagged():
    from cogs.ui import role_channel_overwrite_problem

    role = _discord_role()
    category = _Channel(40, "カテゴリ", overwrites={role: _Overwrite(MANAGE_MESSAGES)})
    child = _Channel(42, "子", overwrites={role: _Overwrite(0, MANAGE_MESSAGES)}, category=category)
    assert role_channel_overwrite_problem(_live_guild(child), role) is None  # type: ignore[arg-type]


def test_live_private_channel_uses_channel_own_overwrite():
    """ギルド既定が非公開なら、カテゴリの許可だけで「見える」と判定しない。"""
    from cogs.ui import role_channel_overwrite_problem

    role = _discord_role()
    category = _Channel(40, "カテゴリ", overwrites={EVERYONE: _Overwrite(view_channel=True)})
    child = _Channel(41, "子", overwrites={role: _Overwrite(VIEW_CHANNEL)}, category=category)
    problem = role_channel_overwrite_problem(_live_guild(child, base_view=False), role)  # type: ignore[arg-type]
    assert problem is not None and "非公開チャンネル" in problem


# --------------------------------------------------------------------------- #
def test_dry_run_disable_needs_admin_detection():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    assert dry_run_disable_needs_admin(current, {"dry_run": False}) is True
    assert dry_run_disable_needs_admin(current, {"dry_run": "0"}) is True
    # 隔離ロールが無ければ管理者に限定しない（隔離が動き出さないため）。
    assert dry_run_disable_needs_admin(GuildSettings(guild_id=1, dry_run=True), {"dry_run": False}) is False
    # OFF→OFF、ON のままは対象外。
    assert (
        dry_run_disable_needs_admin(GuildSettings(guild_id=1, dry_run=False, quarantine_role_id=5), {"dry_run": False})
        is False
    )
    assert dry_run_disable_needs_admin(current, {"dry_run": True}) is False
    assert dry_run_disable_needs_admin(current, {"dry_run": "1"}) is False
    assert dry_run_disable_needs_admin(current, {"preset": "strict"}) is False
    # 同じリクエストで隔離ロールを外すなら、解除後は隔離が動かないので対象外。
    assert dry_run_disable_needs_admin(current, {"dry_run": False, "quarantine_role_id": None}) is False


def test_dry_run_disable_revalidates_unchanged_safe_quarantine_role():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    snapshot = _snapshot(_role(5, position=10))
    validate_role_and_channel_fields(snapshot, {"dry_run": False, "quarantine_role_id": 5}, current=current)


def test_dry_run_disable_rejects_dangerous_quarantine_role():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    snapshot = _snapshot(_role(5, permissions=MANAGE_ROLES))
    with pytest.raises(RoleValidationError, match="本番（お試し監視 OFF）"):
        validate_role_and_channel_fields(snapshot, {"dry_run": False, "quarantine_role_id": 5}, current=current)


def test_dry_run_disable_rejects_channel_overwrite_quarantine_role():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    snapshot = _snapshot(_role(5, overwrites={777: {"allow": VIEW_CHANNEL, "private": True}}))
    with pytest.raises(RoleValidationError, match="非公開チャンネル"):
        validate_role_and_channel_fields(snapshot, {"dry_run": False}, current=current)


def test_dry_run_disable_rejects_quarantine_overlap_with_admin():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5, admin_role_ids=[5])
    with pytest.raises(RoleValidationError, match="両方に指定"):
        validate_role_and_channel_fields(_snapshot(_role(5)), {"dry_run": False}, current=current)


def test_dry_run_disable_without_snapshot_is_rejected():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    with pytest.raises(RoleValidationError):
        validate_role_and_channel_fields(None, {"dry_run": False}, current=current)


async def test_update_settings_rejects_unauthorized_dry_run_disable(db: Database):
    """保存トランザクション内の最新状態で認可する（読込と保存の間の変化でも抜けない）。"""
    await guild_settings.update_settings(db, 1, quarantine_role_id=5)
    with pytest.raises(ValueError, match="Administrator"):
        await guild_settings.update_settings(db, 1, dry_run=False)
    assert (await guild_settings.get_settings(db, 1)).dry_run is True


async def test_update_settings_requires_admin_when_quarantine_is_set_in_the_same_save(db: Database):
    """保存前の隔離ロールの有無を見ない。

    他の管理者が隔離ロールを外した直後でも、「保存後は隔離ロールが設定され、
    ドライランが OFF」なら非管理者を通さない（並行保存で隔離を有効にできない）。
    """
    with pytest.raises(ValueError, match="Administrator"):
        await guild_settings.update_settings(db, 1, dry_run=False, quarantine_role_id=5)
    current = await guild_settings.get_settings(db, 1)
    assert current.dry_run is True
    assert current.quarantine_role_id is None


async def test_update_settings_dry_run_disable_revalidates_quarantine_role(db: Database):
    from services import bot_bridge

    await guild_settings.update_settings(db, 1, quarantine_role_id=5)
    bot_bridge.set_snapshot(
        {
            "guilds": [
                {
                    "id": 1,
                    "bot_top_role_position": 50,
                    "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
                    "roles": [_role(5), _role(6, overwrites={777: {"allow": VIEW_CHANNEL, "private": True}})],
                }
            ]
        }
    )
    updated = await guild_settings.update_settings(db, 1, dry_run=False, dry_run_disable_authorized=True)
    assert updated.dry_run is False

    await guild_settings.update_settings(db, 1, dry_run=True, quarantine_role_id=6)
    with pytest.raises(RoleValidationError, match="非公開チャンネル"):
        await guild_settings.update_settings(db, 1, dry_run=False, dry_run_disable_authorized=True)
    assert (await guild_settings.get_settings(db, 1)).dry_run is True


async def test_update_settings_dry_run_disable_without_quarantine_needs_no_admin(db: Database):
    updated = await guild_settings.update_settings(db, 1, dry_run=False)
    assert updated.dry_run is False


# --------------------------------------------------------------------------- #
# Bot 側: /setup のドライラン解除
# --------------------------------------------------------------------------- #
def _setup_guild(*roles: discord.Role) -> SimpleNamespace:
    guild = _live_guild()
    guild.roles = list(roles)
    guild.get_role = lambda role_id: next((role for role in roles if role.id == role_id), None)
    return guild


def _draft(**overrides) -> dict:
    draft = {"dry_run": False, "quarantine_role_id": 5, "admin_role_ids": [9], "exempt_role_ids": []}
    draft.update(overrides)
    return draft


def _problems(guild, draft, actor, current, *, keys) -> str:
    """部分適用の項目別判定（`/setup` の保存経路）の理由を 1 本の文にする。"""
    from cogs.setup import _item_problems

    return "\n".join(_item_problems(guild, draft, actor, current, keys=keys).values())


def test_setup_dry_run_disable_requires_administrator():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    roles = (_discord_role(5, position=10), _discord_role(9, name="管理者", position=20))
    problem = _problems(
        _setup_guild(*roles),
        _draft(),
        _member(administrator=False),
        current,
        keys=["dry_run", "admin_role_ids"],
    )
    assert "Administrator" in problem


def test_setup_dry_run_disable_accepts_administrator_with_safe_role():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    roles = (_discord_role(5, position=10), _discord_role(9, name="管理者", position=20))
    problem = _problems(_setup_guild(*roles), _draft(), _member(), current, keys=["dry_run", "admin_role_ids"])
    assert problem == ""


def test_setup_dry_run_disable_rejects_dangerous_quarantine_role(monkeypatch):
    from cogs.setup import validation as setup_validation

    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    roles = (_discord_role(5, position=10), _discord_role(9, name="管理者", position=20))
    monkeypatch.setattr(setup_validation, "role_assign_problem", lambda *a, **k: "危険な権限を持つため付与できません。")
    problem = _problems(_setup_guild(*roles), _draft(), _member(), current, keys=["dry_run"])
    assert "危険な権限" in problem


def test_setup_dry_run_disable_rejects_quarantine_overlap():
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5)
    roles = (_discord_role(5, position=10), _discord_role(9, name="管理者", position=20))
    problem = _problems(_setup_guild(*roles), _draft(admin_role_ids=[5]), _member(), current, keys=["admin_role_ids"])
    assert "両方に指定" in problem


# --------------------------------------------------------------------------- #
# スナップショット: Web へチャンネル上書きを渡す
# --------------------------------------------------------------------------- #
def test_bridge_snapshot_includes_channel_overwrites():
    from main import bridge_snapshot

    role = _discord_role(role_id=5)
    private = _Channel(
        30, "秘密", overwrites={EVERYONE: _Overwrite(view_channel=False), role: _Overwrite(VIEW_CHANNEL)}
    )
    guild = _live_guild(private)
    guild.name = "サーバー"
    guild.member_count = 3
    guild.roles = [role]
    bot = SimpleNamespace(latency=0.01, guilds=[guild], is_ready=lambda: True, user=None)

    snapshot = bridge_snapshot(bot)
    payload = next(item for item in snapshot["guilds"] if item["id"] == 1)
    entry = next(item for item in payload["roles"] if item["id"] == 5)
    assert entry["channel_overwrites"] == {"30": {"allow": VIEW_CHANNEL, "private": True}}


# --------------------------------------------------------------------------- #
# Web: dry_run 解除は管理者限定・隔離ロールの再検証
# --------------------------------------------------------------------------- #
class FakeOAuth:
    async def exchange_code(self, code: str) -> str:
        return "access-token"

    async def fetch_user(self, token: str) -> dict:
        return {"id": "1", "username": "tester", "global_name": "テストユーザー", "avatar": None}

    async def fetch_guilds(self, token: str) -> list[dict]:
        return [
            {"id": str(GOOD_GUILD), "name": "管理サーバー", "permissions": "8", "icon": None, "owner": False},
            {
                "id": str(MANAGE_GUILD_ROLES_GUILD),
                "name": "管理権限",
                "permissions": str(MANAGE_GUILD_ROLES_PERMISSIONS),
                "icon": None,
                "owner": False,
            },
        ]

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}"


def _web_settings(tmp_path: Path) -> WebSettings:
    return WebSettings(
        db_path=tmp_path / "web.db",
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://testserver/auth/callback",
        session_secret="test-session-secret",
        dev_token="",
    )


def _seed(path: Path, guild_id: int, **fields) -> None:
    async def seed() -> None:
        database = Database(path)
        await database.connect()
        await guild_settings.update_settings(database, guild_id, **fields)
        await database.close()

    asyncio.run(seed())


def _web_snapshot() -> None:
    from services import bot_bridge

    bot_bridge.set_snapshot(
        {
            "ready": True,
            "guilds": [
                {
                    "id": guild_id,
                    "name": "管理サーバー",
                    "bot_top_role_position": 50,
                    "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
                    "roles": [
                        _role(5, name="隔離", position=10),
                        _role(
                            6,
                            name="危険な隔離",
                            position=11,
                            overwrites={777: {"allow": VIEW_CHANNEL, "private": True}},
                        ),
                    ],
                }
                for guild_id in (GOOD_GUILD, MANAGE_GUILD_ROLES_GUILD)
            ],
        }
    )


def _login(client: TestClient) -> dict:
    from urllib.parse import parse_qs, urlparse

    response = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
    assert client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False).status_code == 302
    return client.get("/api/me").json()


def test_api_dry_run_disable_requires_administrator(tmp_path):
    db_path = tmp_path / "web.db"
    _seed(db_path, MANAGE_GUILD_ROLES_GUILD, quarantine_role_id=5)
    _web_snapshot()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        response = client.put(
            f"/api/guilds/{MANAGE_GUILD_ROLES_GUILD}/settings",
            json={"dry_run": False, "csrf": me["csrf"]},
        )
        assert response.status_code == 403, response.text
        # ドライラン ON のままなら管理者でなくても保存できる（拒否が解除だけに効く）。
        kept = client.put(
            f"/api/guilds/{MANAGE_GUILD_ROLES_GUILD}/settings",
            json={"preset": "relaxed", "csrf": me["csrf"]},
        )
        assert kept.status_code == 200, kept.text


def test_api_dry_run_disable_revalidates_quarantine_role(tmp_path):
    db_path = tmp_path / "web.db"
    _seed(db_path, GOOD_GUILD, quarantine_role_id=6)
    _web_snapshot()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"dry_run": False, "csrf": me["csrf"]},
        )
        assert response.status_code == 400, response.text
        assert "非公開チャンネル" in response.text


def test_api_dry_run_disable_succeeds_for_admin_with_safe_role(tmp_path):
    db_path = tmp_path / "web.db"
    _seed(db_path, GOOD_GUILD, quarantine_role_id=5)
    _web_snapshot()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"dry_run": False, "csrf": me["csrf"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["dry_run"] is False


def test_html_dry_run_disable_requires_administrator(tmp_path):
    db_path = tmp_path / "web.db"
    _seed(db_path, MANAGE_GUILD_ROLES_GUILD, quarantine_role_id=5)
    _seed(db_path, GOOD_GUILD, quarantine_role_id=5)
    _web_snapshot()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        denied = client.post(
            f"/guilds/{MANAGE_GUILD_ROLES_GUILD}/settings",
            data={"csrf": me["csrf"]},  # dry_run チェックボックスを外す
            follow_redirects=False,
        )
        assert denied.status_code == 302 and "error=" in denied.headers["location"]
        allowed = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert "saved=1" in allowed.headers["location"]


def test_html_dry_run_disable_rejects_dangerous_quarantine_role(tmp_path):
    db_path = tmp_path / "web.db"
    _seed(db_path, GOOD_GUILD, quarantine_role_id=6)
    _web_snapshot()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=FakeOAuth())
    with TestClient(app) as client:
        me = _login(client)
        denied = client.post(
            f"/guilds/{GOOD_GUILD}/settings",
            data={"csrf": me["csrf"], "quarantine_role_id": "6"},
            follow_redirects=False,
        )
        assert denied.status_code == 302 and "error=" in denied.headers["location"]


# --------------------------------------------------------------------------- #
# レビュー指摘（CodeRabbit 28 件）の回帰
# --------------------------------------------------------------------------- #
def test_setup_dry_run_disable_rejects_an_existing_overlap_even_when_roles_are_untouched():
    """ドライラン解除だけでも、保存済みの重なりを拒否する（ロール変更が無くても）。"""
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5, admin_role_ids=[5])
    roles = (_discord_role(5, position=10),)

    problem = _problems(
        _setup_guild(*roles), {"dry_run": False}, _member(administrator=True), current, keys=["dry_run"]
    )

    assert "両方に指定" in problem


def test_setup_dry_run_disable_ignores_the_role_comparison_in_the_draft():
    """検証するのは保存後に有効になる設定（現在値）で、画面の下書きではない。"""
    current = GuildSettings(guild_id=1, dry_run=True, quarantine_role_id=5, admin_role_ids=[])
    roles = (_discord_role(5, position=10),)

    # 下書きの管理者ロール（隔離ロール 5 と重なる）で検証してしまうと、解除が通らなくなる。
    problem = _problems(
        _setup_guild(*roles),
        {"dry_run": False, "admin_role_ids": [5]},
        _member(administrator=True),
        current,
        keys=["dry_run"],
    )

    assert problem == ""


async def test_update_settings_revalidates_when_the_validated_composition_changed(db: Database):
    """検証した隔離 ID と管理者/除外ロールの構成が保存対象と違えば、トランザクション内で再検証する。"""
    from services import bot_bridge

    await guild_settings.update_settings(db, 1, quarantine_role_id=5)
    bot_bridge.set_snapshot(
        {
            "guilds": [
                {
                    "id": 1,
                    "bot_top_role_position": 50,
                    "channels": [{"id": 555, "name": "mod-log", "type": "text"}],
                    "roles": [
                        _role(5),
                        _role(6, overwrites={777: {"allow": VIEW_CHANNEL, "private": True}}),
                    ],
                }
            ]
        }
    )
    try:
        # 検証した構成は「隔離 5」。保存対象は隔離 6 に変わるので、そのままは信じない。
        with pytest.raises(RoleValidationError, match="非公開チャンネル"):
            await guild_settings.update_settings(
                db,
                1,
                dry_run=False,
                quarantine_role_id=6,
                dry_run_disable_authorized=True,
                dry_run_disable_validated_roles=(5, [], []),
            )
        assert (await guild_settings.get_settings(db, 1)).dry_run is True

        # 構成が一致していれば、検証済みとして再検証を省く（Bot 未接続でも通る）。
        bot_bridge.set_snapshot({"guilds": []})
        updated = await guild_settings.update_settings(
            db,
            1,
            dry_run=False,
            dry_run_disable_authorized=True,
            dry_run_disable_validated_roles=(5, [], []),
        )
        assert updated.dry_run is False
    finally:
        bot_bridge.set_snapshot({"guilds": []})
