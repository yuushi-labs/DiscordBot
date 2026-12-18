"""サーバー構成バックアップ第 3 段階（安全モード復元 `/backup restore`）のテスト。

- サーバーオーナー限定（`administrator`・`manage_guild` では実行できない）
- 確認 Button → Modal（ID 手入力）→ 実行直前の再検証（オーナー移譲・同一ギルド）
- 確認の期限切れ・同じギルドでの二重実行ロック
- 不足分の作成＋ID 一致分の更新（既存のロール・チャンネルは削除しない）
- 危険権限の剥離（ロールとチャンネル上書きの allow 側）
- managed・階層・@everyone の強化・メンバー個別上書きのスキップ
- 部分失敗の報告と、再実行で二重に作らない（冪等な続きの復元）
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest

from cogs import backup as backup_cog
from cogs.ui import snapshot_payload
from services import backup as backup_service
from services import logging as audit_service
from services import view_state

ROOT = Path(__file__).resolve().parents[1]
GUILD = 100
OTHER_GUILD = 200
OWNER = 1
ADMIN = 2
BACKUP_ID = 7


# --------------------------------------------------------------------------- #
# テスト用の payload
# --------------------------------------------------------------------------- #
def _role(role_id: int, name: str, **overrides: object) -> dict[str, object]:
    role: dict[str, object] = {
        "id": role_id,
        "name": name,
        "position": 0,
        "permissions": 0,
        "color": 0,
        "hoist": False,
        "mentionable": False,
        "managed": False,
    }
    role.update(overrides)
    return role


def _channel(channel_id: int, name: str, **overrides: object) -> dict[str, object]:
    channel: dict[str, object] = {
        "id": channel_id,
        "name": name,
        "type": "text",
        "position": 0,
        "category_id": None,
        "overwrites": [],
        "topic": None,
        "slowmode_delay": 0,
        "nsfw": False,
        "bitrate": None,
        "user_limit": None,
    }
    channel.update(overrides)
    return channel


def _payload(guild_id: int, roles: list[dict[str, object]], channels: list[dict[str, object]]) -> dict[str, object]:
    return {"guild": {"id": guild_id, "name": "テスト"}, "roles": roles, "channels": channels}


# --------------------------------------------------------------------------- #
# テスト用の Discord もどき（discord.py の実オブジェクトと同じ属性だけを持つ）
# --------------------------------------------------------------------------- #
@dataclass(eq=False)
class FakeRole:
    guild_name: str
    id: int
    name: str
    position: int = 1
    permissions: discord.Permissions = field(default_factory=discord.Permissions)
    color: discord.Colour = field(default_factory=lambda: discord.Colour(0))
    hoist: bool = False
    mentionable: bool = False
    managed: bool = False
    deleted: bool = False
    edits: list[dict[str, object]] = field(default_factory=list)

    async def delete(self, reason: str | None = None) -> None:
        self.deleted = True

    async def edit(self, **kwargs: object) -> FakeRole:
        self.edits.append(kwargs)
        if "name" in kwargs:
            self.name = str(kwargs["name"])
        if "permissions" in kwargs:
            self.permissions = kwargs["permissions"]  # type: ignore[assignment]
        if "colour" in kwargs:
            self.color = kwargs["colour"]  # type: ignore[assignment]
        if "hoist" in kwargs:
            self.hoist = bool(kwargs["hoist"])
        if "mentionable" in kwargs:
            self.mentionable = bool(kwargs["mentionable"])
        if "position" in kwargs:
            self.position = int(kwargs["position"])  # type: ignore[arg-type]
        return self


@dataclass(eq=False)
class FakeChannel:
    guild_name: str
    id: int
    name: str
    type: discord.ChannelType
    position: int = 0
    category_id: int | None = None
    overwrites: dict[object, discord.PermissionOverwrite] = field(default_factory=dict)
    topic: str | None = None
    slowmode_delay: int = 0
    nsfw: bool = False
    bitrate: int | None = None
    user_limit: int | None = None
    edits: list[dict[str, object]] = field(default_factory=list)
    permission_edits: list[dict[str, object]] = field(default_factory=list)

    async def edit(self, **kwargs: object) -> FakeChannel:
        self.edits.append(kwargs)
        if "name" in kwargs:
            self.name = str(kwargs["name"])
        if "topic" in kwargs:
            self.topic = kwargs["topic"]  # type: ignore[assignment]
        if "position" in kwargs:
            self.position = int(kwargs["position"])  # type: ignore[arg-type]
        if "category" in kwargs:
            self.category_id = getattr(kwargs["category"], "id", None)
        if "slowmode_delay" in kwargs:
            self.slowmode_delay = int(kwargs["slowmode_delay"])  # type: ignore[arg-type]
        if "nsfw" in kwargs:
            self.nsfw = bool(kwargs["nsfw"])
        if "bitrate" in kwargs:
            self.bitrate = int(kwargs["bitrate"])  # type: ignore[arg-type]
        if "user_limit" in kwargs:
            self.user_limit = int(kwargs["user_limit"])  # type: ignore[arg-type]
        return self

    async def set_permissions(
        self,
        target: object,
        *,
        overwrite: discord.PermissionOverwrite | None = None,
        reason: str | None = None,
    ) -> FakeChannel:
        self.permission_edits.append({"target": target, "overwrite": overwrite, "reason": reason})
        self.overwrites[target] = overwrite  # type: ignore[assignment]
        return self

    def permissions_for(self, member: object) -> SimpleNamespace:
        return SimpleNamespace(view_channel=True, manage_channels=True)

    def delete(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("既存のチャンネル・ロールを削除してはいけません")


class FakeGuild:
    """`snapshot_payload()` と復元の実行に必要な最小限のギルド。"""

    def __init__(self, guild_id: int = GUILD, owner_id: int = OWNER) -> None:
        self.id = guild_id
        self.name = "テストサーバー"
        self.owner_id = owner_id
        self._next_id = 9000
        self.fail: dict[str, Exception] = {}
        # 位置調整は「ロール数 - 1」までしか指定できない。実際のサーバーと同じように
        # ダミーのロールと Bot の最上位ロールを置いておく（Bot は位置 9）。
        self.default_role = FakeRole(self.name, guild_id, "@everyone", position=0)
        self.roles: list[FakeRole] = [self.default_role]
        for index in range(1, 9):
            self.roles.append(FakeRole(self.name, 8000 + index, f"ダミー{index}", position=index))
        self.bot_role = FakeRole(self.name, 950, "Bot", position=9)
        self.roles.append(self.bot_role)
        self.channels: list[FakeChannel] = []
        self.me = SimpleNamespace(top_role=self.bot_role, guild_permissions=discord.Permissions.all())

    # -- 組み立て -------------------------------------------------------------
    def add_role(self, role_id: int, name: str, position: int = 1, permissions: int = 0, **kwargs: object) -> FakeRole:
        role = FakeRole(
            self.name,
            role_id,
            name,
            position=position,
            permissions=discord.Permissions(permissions),
            **kwargs,  # type: ignore[arg-type]
        )
        self.roles.append(role)
        return role

    def add_channel(
        self,
        channel_id: int,
        name: str,
        *,
        type: discord.ChannelType = discord.ChannelType.text,
        position: int = 0,
        category_id: int | None = None,
        topic: str | None = None,
        overwrites: dict[object, discord.PermissionOverwrite] | None = None,
    ) -> FakeChannel:
        channel = FakeChannel(
            self.name,
            channel_id,
            name,
            type,
            position=position,
            category_id=category_id,
            topic=topic,
            overwrites=dict(overwrites or {}),
        )
        self.channels.append(channel)
        return channel

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return next((channel for channel in self.channels if channel.id == channel_id), None)

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _check(self, key: str) -> None:
        exc = self.fail.get(key)
        if exc is not None:
            raise exc

    def _add(self, name: str, type: discord.ChannelType, **kwargs: object) -> FakeChannel:
        channel = FakeChannel(self.name, self._new_id(), name, type, **kwargs)  # type: ignore[arg-type]
        self.channels.append(channel)
        return channel

    # -- Discord API もどき ---------------------------------------------------
    async def create_role(
        self,
        *,
        name: str,
        permissions: discord.Permissions | None = None,
        colour: discord.Colour | None = None,
        hoist: bool = False,
        mentionable: bool = False,
        reason: str | None = None,
    ) -> FakeRole:
        self._check("create_role")
        role = FakeRole(
            self.name,
            self._new_id(),
            name,
            position=1,
            permissions=permissions or discord.Permissions(),
            color=colour or discord.Colour(0),
            hoist=hoist,
            mentionable=mentionable,
        )
        self.roles.append(role)
        return role

    async def create_category(
        self,
        name: str,
        *,
        overwrites: dict[object, discord.PermissionOverwrite] | None = None,
        reason: str | None = None,
        position: int | None = None,
    ) -> FakeChannel:
        self._check(f"create_category:{name}")
        return self._add(name, discord.ChannelType.category, overwrites=dict(overwrites or {}))

    async def create_text_channel(
        self,
        name: str,
        *,
        category: FakeChannel | None = None,
        topic: str | None = None,
        slowmode_delay: int | None = None,
        nsfw: bool | None = None,
        overwrites: dict[object, discord.PermissionOverwrite] | None = None,
        news: bool = False,
        reason: str | None = None,
        position: int | None = None,
    ) -> FakeChannel:
        self._check(f"create_text_channel:{name}")
        return self._add(
            name,
            discord.ChannelType.news if news else discord.ChannelType.text,
            category_id=getattr(category, "id", None),
            topic=topic,
            slowmode_delay=int(slowmode_delay or 0),
            nsfw=bool(nsfw),
            overwrites=dict(overwrites or {}),
        )

    async def create_voice_channel(
        self,
        name: str,
        *,
        category: FakeChannel | None = None,
        bitrate: int | None = None,
        user_limit: int | None = None,
        nsfw: bool | None = None,
        overwrites: dict[object, discord.PermissionOverwrite] | None = None,
        reason: str | None = None,
        position: int | None = None,
    ) -> FakeChannel:
        self._check(f"create_voice_channel:{name}")
        return self._add(
            name,
            discord.ChannelType.voice,
            category_id=getattr(category, "id", None),
            bitrate=bitrate,
            user_limit=user_limit,
            nsfw=bool(nsfw),
            overwrites=dict(overwrites or {}),
        )

    async def create_stage_channel(self, name: str, **kwargs: object) -> FakeChannel:
        self._check(f"create_stage_channel:{name}")
        return self._add(name, discord.ChannelType.stage_voice)

    async def create_forum(self, name: str, **kwargs: object) -> FakeChannel:
        self._check(f"create_forum:{name}")
        media = bool(kwargs.get("media"))
        return self._add(name, discord.ChannelType.media if media else discord.ChannelType.forum)


async def _new_backup_id(db, payload: dict[str, object] | None = None) -> int:
    """実行テスト用に、リンクを保存できる実在のバックアップを作る。"""
    snapshot = await backup_service.create_snapshot(
        db,
        guild_id=GUILD,
        payload=payload or _payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[]),
    )
    return snapshot.id


@pytest.fixture
async def backup_id(db) -> int:
    """実行テスト用に、リンクを保存できる実在のバックアップ ID を用意する。"""
    return await _new_backup_id(db)


def _restore_state_payload(guild: FakeGuild, snapshot: object, **overrides: object) -> dict[str, object]:
    """`/backup restore` が保存する確認状態（プランの指紋つき）。"""
    current = snapshot_payload(guild)
    preview = backup_cog.build_restore_preview(
        guild,
        snapshot,
        SimpleNamespace(id=OWNER, top_role=SimpleNamespace(position=0)),
        current_payload=current,
    )
    payload: dict[str, object] = {
        "backup_id": snapshot.id,
        "guild_id": GUILD,
        "owner_id": OWNER,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "plan_digest": backup_service.plan_digest(preview.plan, current),
        "ephemeral": True,
    }
    payload.update(overrides)
    return payload


def _preview(
    guild: FakeGuild,
    backup_payload: dict[str, object],
    *,
    links: dict[tuple[str, int], int] | None = None,
    author: object | None = None,
) -> backup_service.BackupPreview:
    return backup_cog.build_restore_preview(
        guild,
        SimpleNamespace(payload=backup_payload, schema_version=2),
        author or SimpleNamespace(id=OWNER, top_role=SimpleNamespace(position=0)),
        links=links,
    )


# --------------------------------------------------------------------------- #
# プレビューと実行計画が一致すること
# --------------------------------------------------------------------------- #
def test_plan_matches_preview_and_only_targets_creates_and_updates():
    guild = FakeGuild()
    guild.add_role(9, "Member", position=1, permissions=1024)
    guild.add_channel(21, "general", topic="ルール")
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(9, "メンバー", position=1, permissions=1024),
            _role(11, "新ロール", position=2, permissions=2048),
        ],
        channels=[
            _channel(21, "総合", topic="ルール"),
            _channel(23, "お知らせ"),
        ],
    )
    preview = _preview(guild, payload)
    plan = preview.plan
    assert plan is not None

    assert [item.id for item in preview.creates] == [11, 23]
    assert [item.item.id for item in preview.updates] == [9, 21]
    # 計画はプレビューの作成・更新と同じ対象だけを持つ（表示と実行がずれない）。
    assert [item.backup_id for item in plan.roles] == [9, 11]
    assert [item.current_id for item in plan.roles] == [9, None]
    assert [item.backup_id for item in plan.channel_items()] == [21, 23]
    assert [item.current_id for item in plan.channel_items()] == [21, None]
    assert plan.role_creates[0].name == "新ロール"
    assert plan.channel_updates[0].name == "総合"


def test_plan_never_contains_deletes_and_skips_protected_roles():
    guild = FakeGuild()
    guild.add_role(50, "Bot 管理", position=8, managed=True)
    guild.add_role(60, "上のロール", position=55)
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(50, "Bot 管理", position=8, managed=True),
            _role(60, "改名", position=55),
        ],
        channels=[],
    )
    preview = _preview(guild, payload)
    assert preview.plan is not None
    assert preview.plan.roles == []
    reasons = {skip.reason for skip in preview.skips}
    assert backup_service.SKIP_MANAGED in reasons
    assert backup_service.SKIP_BOT_HIERARCHY in reasons


def test_everyone_escalation_is_skipped_and_member_overwrites_are_not_restored():
    guild = FakeGuild()
    guild.add_channel(21, "general")
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0, permissions=1 << 3)],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[
                    {"target_id": ADMIN, "target_type": "member", "allow": 1024, "deny": 0},
                    {"target_id": GUILD, "target_type": "role", "allow": 1 << 11, "deny": 0},
                ],
            )
        ],
    )
    preview = _preview(guild, payload)
    reasons = {skip.reason for skip in preview.skips}
    assert backup_service.SKIP_EVERYONE_ESCALATION in reasons
    assert backup_service.SKIP_MEMBER_OVERWRITE in reasons
    assert preview.plan is not None
    # メンバー個別の上書きは計画に入れない（ロール向けの @everyone 上書きだけ）。
    for spec in preview.plan.channel_items():
        assert all(item.role_id == GUILD for item in spec.overwrites)


def test_dangerous_permissions_are_stripped_from_role_and_channel_allow():
    guild = FakeGuild()
    guild.add_channel(21, "general")
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(11, "危険ロール", position=2, permissions=(1 << 3) | 1024),
        ],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 11, "target_type": "role", "allow": (1 << 28) | 1024, "deny": 0}],
            )
        ],
    )
    preview = _preview(guild, payload)
    assert preview.plan is not None
    created = preview.plan.role_creates[0]
    assert created.permissions is not None
    assert not created.permissions & (1 << 3)  # administrator は剥離される
    assert created.permissions & 1024  # 危険でない権限は残す
    stripped_names = {name for strip in preview.stripped for name in strip.permissions}
    assert "administrator" in stripped_names and "manage_roles" in stripped_names
    overwrite = preview.plan.channels[0].overwrites[0]
    assert not overwrite.allow & (1 << 28)
    assert overwrite.allow & 1024


def test_links_make_created_items_existing_and_hide_them_from_the_plan():
    guild = FakeGuild()
    # 前回の復元で、バックアップ ID 11 のロールは 6001、チャンネル 23 は 6002 として作られた。
    guild.add_role(6001, "新ロール", position=2, permissions=2048)
    guild.add_channel(6002, "お知らせ", position=1)
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0), _role(11, "新ロール", position=2, permissions=2048)],
        channels=[_channel(23, "お知らせ", position=1)],
    )
    preview = _preview(guild, payload, links={("role", 11): 6001, ("channel", 23): 6002})
    assert preview.creates == []
    assert preview.plan is not None and preview.plan.is_empty
    # バックアップ上の ID 11・23 は、実際の ID 6001・6002 として「変更なし」に出る。
    assert {item.id for item in preview.unchanged} == {GUILD, 6001, 6002}


# --------------------------------------------------------------------------- #
# リンク（復元で作った項目の対応）
# --------------------------------------------------------------------------- #
async def test_restore_links_roundtrip_and_are_removed_with_the_backup(db):
    snapshot = await backup_service.create_snapshot(db, guild_id=GUILD, payload=_payload(GUILD, roles=[], channels=[]))
    await backup_service.add_restore_link(db, GUILD, snapshot.id, kind="role", backup_target_id=11, live_id=6001)
    await backup_service.add_restore_link(db, GUILD, snapshot.id, kind="channel", backup_target_id=23, live_id=6002)
    # 同じキーは上書き（作り直したときに対応が古いままにならない）。
    await backup_service.add_restore_link(db, GUILD, snapshot.id, kind="role", backup_target_id=11, live_id=6003)
    links = await backup_service.get_restore_links(db, GUILD, snapshot.id)
    assert links == {("role", 11): 6003, ("channel", 23): 6002}
    # 他ギルドからは見えない。
    assert await backup_service.get_restore_links(db, OTHER_GUILD, snapshot.id) == {}
    with pytest.raises(ValueError):
        await backup_service.add_restore_link(db, GUILD, snapshot.id, kind="member", backup_target_id=1, live_id=2)

    await backup_service.delete_snapshot(db, GUILD, snapshot.id)
    assert await backup_service.get_restore_links(db, GUILD, snapshot.id) == {}


# --------------------------------------------------------------------------- #
# 実行（作成・更新・上書き・位置）
# --------------------------------------------------------------------------- #
async def test_execute_creates_missing_updates_existing_and_keeps_everything(db, backup_id):
    guild = FakeGuild()
    role = guild.add_role(9, "Member", position=1, permissions=1024)
    channel = guild.add_channel(21, "general", topic="ルール")
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(9, "メンバー", position=1, permissions=1024),
            _role(11, "新ロール", position=2, permissions=2048),
        ],
        channels=[
            _channel(21, "総合", topic="新しいルール"),
            _channel(23, "お知らせ"),
        ],
    )
    preview = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)

    assert outcome.failed == 0, outcome.failures
    assert outcome.created == 2  # ロール 11・チャンネル 23
    assert outcome.updated == 2  # ロール 9・チャンネル 21
    assert role.name == "メンバー"
    assert channel.name == "総合" and channel.topic == "新しいルール"
    # 既存のオブジェクトは削除されず、そのまま残る。
    assert role in guild.roles and channel in guild.channels
    # 作成した項目はリンクとして記録され、次のプレビューでは「既存」になる。
    links = await backup_service.get_restore_links(db, GUILD, backup_id)
    assert {kind for kind, _ in links} == {"role", "channel"}
    assert ("role", 11) in links and ("channel", 23) in links
    again = _preview(guild, payload, links=links)
    assert again.creates == []


async def test_execute_skips_everyone_escalation_and_strips_dangerous_permissions(db, backup_id):
    guild = FakeGuild()
    guild.add_channel(21, "general")
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0, permissions=1 << 3),
            _role(11, "危険ロール", position=2, permissions=1 << 3),
        ],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 11, "target_type": "role", "allow": (1 << 28) | 1024, "deny": 0}],
            )
        ],
    )
    preview = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)

    assert outcome.failed == 0
    # @everyone は権限を強めない（administrator を付与しない）。
    everyone = guild.roles[0]
    assert not everyone.permissions.administrator
    # 新規ロールの危険権限は剥離される。
    created = next(item for item in guild.roles if item.name == "危険ロール")
    assert not created.permissions.administrator
    # チャンネル上書きの allow 側も剥離される。
    overwrite = guild.channels[0].overwrites.get(created)
    assert overwrite is not None
    allow, _deny = overwrite.pair()
    assert not allow.manage_roles


async def test_execute_reports_partial_failure_and_rerun_finishes_without_duplicates(db, backup_id):
    guild = FakeGuild()
    guild.add_role(9, "Member", position=1)
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    guild.fail["create_text_channel:お知らせ"] = forbidden
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0), _role(11, "新ロール", position=2)],
        channels=[_channel(23, "お知らせ")],
    )

    first = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, first.plan, backup_id=backup_id)
    assert outcome.failed == 1
    assert "お知らせ" in outcome.failures[0]
    assert "権限が足りません" in outcome.failures[0]
    # 失敗しても他の項目は続行し、成功した分はリンクに残る。
    assert outcome.created == 1
    links = await backup_service.get_restore_links(db, GUILD, backup_id)
    assert ("role", 11) in links

    # 再実行では作成済みのロールを作り直さず、失敗したチャンネルだけを作る。
    guild.fail.clear()
    second = _preview(guild, payload, links=links)
    retry = await backup_cog.apply_restore_plan(db, guild, second.plan, backup_id=backup_id)
    assert retry.failed == 0
    assert retry.created == 1
    assert [item.name for item in guild.roles].count("新ロール") == 1
    assert [item.name for item in guild.channels].count("お知らせ") == 1

    # 3 回目のプレビューは差分なし（同じバックアップを何度実行しても増えない）。
    links = await backup_service.get_restore_links(db, GUILD, backup_id)
    third = _preview(guild, payload, links=links)
    assert third.plan is not None and third.plan.is_empty


async def test_execute_applies_positions_after_creating_roles_and_channels(db, backup_id):
    guild = FakeGuild()
    for index in range(4):  # 位置 3 まで置けるだけのチャンネルを用意する
        guild.add_channel(700 + index, f"既存{index}", position=index)
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0), _role(11, "上に置く", position=5)],
        channels=[_channel(23, "上のお知らせ", position=3)],
    )
    preview = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 0
    created_role = next(item for item in guild.roles if item.name == "上に置く")
    created_channel = next(item for item in guild.channels if item.name == "上のお知らせ")
    assert created_role.position == 5
    assert created_channel.position == 3


async def test_new_category_and_its_children_are_linked_in_one_run(db, backup_id):
    """今回の実行で作ったカテゴリの中に、同じ実行で作るチャンネルを入れる（Qodo 指摘）。"""
    guild = FakeGuild()
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0)],
        channels=[
            _channel(20, "カテゴリA", type="category", position=0),
            _channel(21, "general", category_id=20, position=0),
        ],
    )
    preview = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 0, outcome.failures
    category = next(item for item in guild.channels if item.type == discord.ChannelType.category)
    child = next(item for item in guild.channels if item.name == "general")
    assert child.category_id == category.id


async def test_channel_with_unrestorable_member_view_deny_is_not_created(db, backup_id):
    """復元できないメンバー個別の閲覧拒否があるチャンネルは、作らずにスキップ報告する。"""
    guild = FakeGuild()
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0)],
        channels=[
            _channel(
                21,
                "スタッフ",
                overwrites=[{"target_id": 55, "target_type": "member", "allow": 0, "deny": 1 << 10}],
            )
        ],
    )
    preview = _preview(guild, payload)
    assert preview.plan.channels == []
    assert preview.plan.is_empty
    assert [item.id for item in preview.creates] == []
    assert backup_service.SKIP_MEMBER_VIEW_DENY in {skip.reason for skip in preview.skips}
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 0
    assert all(item.name != "スタッフ" for item in guild.channels)


async def test_unreachable_positions_are_reported_instead_of_moved_wrongly(db, backup_id):
    guild = FakeGuild()
    guild.add_channel(700, "既存", position=0)
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0)],
        channels=[_channel(23, "遠い位置", position=30)],
    )
    preview = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 0
    created = next(item for item in guild.channels if item.name == "遠い位置")
    assert created.position == 0  # 置けない位置へは動かさない
    assert any("置けません" in note for note in outcome.notes)


def test_plan_digest_changes_only_when_the_plan_changes():
    guild = FakeGuild()
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0), _role(11, "新ロール", position=1)],
        channels=[_channel(23, "お知らせ")],
    )
    first = _preview(guild, payload)
    second = _preview(guild, payload)
    assert backup_service.plan_digest(first.plan) == backup_service.plan_digest(second.plan)
    other = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0)],
        channels=[_channel(23, "お知らせ")],
    )
    assert backup_service.plan_digest(first.plan) != backup_service.plan_digest(_preview(guild, other).plan)


async def test_auto_rotation_removes_restore_links_of_pruned_backups(db):
    def _payload_with(name: str) -> dict[str, object]:
        return _payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[_channel(21, name)])

    await backup_service.save_config(db, GUILD, auto_enabled=True, updated_by=OWNER)
    old = await backup_service.create_auto_snapshot(db, guild_id=GUILD, payload=_payload_with("a"))
    await backup_service.add_restore_link(db, GUILD, old.backup.id, kind="role", backup_target_id=11, live_id=6001)
    # 内容を変えて枠を埋め、次の自動保存で一番古い自動（対応を残したもの）が消えるようにする。
    for name in ("b", "c"):
        await backup_service.create_auto_snapshot(db, guild_id=GUILD, payload=_payload_with(name))
    assert await backup_service.get_restore_links(db, GUILD, old.backup.id) != {}
    await backup_service.create_auto_snapshot(db, guild_id=GUILD, payload=_payload_with("d"))
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS count FROM backup_restore_links WHERE guild_id = ? AND backup_id = ?",
        (GUILD, old.backup.id),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row["count"] == 0


async def test_existing_dangerous_permissions_are_not_stripped(db, backup_id):
    """既存がすでに持っている危険権限は外さない（新しく付く分だけ剥離する）。"""
    current = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(9, "既存管理者", position=1, permissions=(1 << 3) | 1024),
        ],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 30, "target_type": "role", "allow": (1 << 28) | 1024, "deny": 0}],
            )
        ],
    )
    backup_payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(9, "既存管理者", position=1, permissions=(1 << 3) | 1024),
        ],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 30, "target_type": "role", "allow": (1 << 28) | 1024, "deny": 0}],
            )
        ],
    )
    preview = backup_service.build_preview(
        backup_payload, current, guild_id=GUILD, bot_top_position=50, actor_top_position=None
    )
    # すでに持っている危険権限は剥離として数えない（新しく付く分だけ）。
    assert preview.stripped == []
    assert preview.plan is not None
    # 既存の上書きは変わらないので適用対象にもならない（今の許可をそのまま残す）。
    assert preview.plan.channel_items() == []
    assert [item.id for item in preview.unchanged if item.id == 21] == [21]

    # 実行しても、既存ロールの危険権限は勝手に外さない。
    guild = FakeGuild()
    role = guild.add_role(9, "既存管理者", position=1, permissions=(1 << 3) | 1024)
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(9, "既存管理者", position=1, permissions=(1 << 3) | 1024),
        ],
        channels=[],
    )
    outcome = await backup_cog.apply_restore_plan(db, guild, _preview(guild, payload).plan, backup_id=backup_id)
    assert outcome.failed == 0
    assert role.permissions.administrator


async def test_existing_overwrites_not_in_the_backup_are_kept(db, backup_id):
    """バックアップに無い既存の権限上書きは削除しない（非破壊）。"""
    guild = FakeGuild()
    extra_role = guild.add_role(30, "追加ロール", position=2)
    channel = guild.add_channel(
        21,
        "general",
        overwrites={
            extra_role: discord.PermissionOverwrite.from_pair(discord.Permissions(1024), discord.Permissions.none())
        },
    )
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0)],
        channels=[_channel(21, "総合")],
    )
    preview = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 0
    assert channel.name == "総合"
    assert extra_role in channel.overwrites  # 残っている
    # 上書きを丸ごと置き換える編集（overwrites=...）は使わない。
    assert all("overwrites" not in edit for edit in channel.edits)


async def test_execution_time_hierarchy_and_permissions_are_checked(db, backup_id):
    guild = FakeGuild()
    role = guild.add_role(9, "Member", position=1, permissions=1024)
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0), _role(9, "メンバー", position=1, permissions=2048)],
        channels=[],
    )
    preview = _preview(guild, payload)
    # プレビューのあとで、対象ロールが Bot より上へ動いた（実行時点では触れない）。
    role.position = 9
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 0
    assert role.name == "Member"  # 変更していない
    assert any("Bot の最上位" in note for note in outcome.notes)

    # Bot にロール管理権限が無ければ作らない（実行時点の権限で判定）。
    guild.me.guild_permissions = discord.Permissions.none()
    payload2 = _payload(
        GUILD, roles=[_role(GUILD, "@everyone", position=0), _role(11, "新ロール", position=1)], channels=[]
    )
    preview2 = _preview(guild, payload2)
    outcome2 = await backup_cog.apply_restore_plan(db, guild, preview2.plan, backup_id=backup_id)
    assert outcome2.failed == 1
    assert "管理権限" in outcome2.failures[0]
    assert not any(item.name == "新ロール" for item in guild.roles)


def test_media_and_forum_are_treated_as_the_same_channel_type():
    """discord.py 2.4/2.5 ではメディアをフォーラムとして作るため、種別違いでスキップしない。"""
    guild = FakeGuild()
    guild.add_channel(21, "メディア", type=discord.ChannelType.forum, topic="古い")
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0)],
        channels=[_channel(21, "メディア", type="media", topic="新しい")],
    )
    preview = _preview(guild, payload)
    assert backup_service.SKIP_TYPE_MISMATCH not in {skip.reason for skip in preview.skips}
    assert [change.item.id for change in preview.updates] == [21]


async def test_restore_link_is_not_saved_when_the_backup_is_gone(db):
    """回転・削除でバックアップが消えていたら、リンクの行を残さず、呼び出し側に失敗として伝える。"""
    with pytest.raises(backup_service.BackupError):
        await backup_service.add_restore_link(db, GUILD, 123456, kind="role", backup_target_id=11, live_id=6001)
    assert await backup_service.get_restore_links(db, GUILD, 123456) == {}


def test_plan_digest_handles_overwrites_and_ignores_list_order():
    """権限上書き（タプルキー）があっても指紋を作れ、ロール・チャンネルの並び順に依存しない。"""
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(9, "Member", position=1, permissions=1024),
        ],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 9, "target_type": "role", "allow": 1024, "deny": 0}],
            ),
            _channel(
                22,
                "private",
                overwrites=[{"target_id": 55, "target_type": "member", "allow": 0, "deny": 1 << 10}],
            ),
        ],
    )
    preview = backup_service.build_preview(
        payload, _payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[])
    )
    first = backup_service.plan_digest(preview.plan, payload)
    # 並び順だけを変えても同じ指紋になる（Discord の返す順序で揺れない）。
    reordered = {
        "guild": payload["guild"],
        "roles": list(reversed(payload["roles"])),
        "channels": list(reversed(payload["channels"])),
    }
    preview2 = backup_service.build_preview(
        reordered, _payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[])
    )
    assert backup_service.plan_digest(preview2.plan, reordered) == first
    # ギルド名が変わっても指紋は変わらない（計画に使わない値で確認を捨てない）。
    renamed = dict(reordered)
    renamed["guild"] = {"id": GUILD, "name": "改名したサーバー"}
    preview3 = backup_service.build_preview(
        renamed, _payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[])
    )
    assert backup_service.plan_digest(preview3.plan, renamed) == first


async def test_link_failure_rolls_back_the_created_item(db, monkeypatch):
    """対応を記録できなければ、作ったばかりの項目を取り消して冪等性を守る。"""

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(backup_service, "add_restore_link", boom)
    created = SimpleNamespace(deleted=False)

    async def delete(reason: str | None = None) -> None:
        created.deleted = True

    created.delete = delete
    outcome = backup_cog.RestoreOutcome()
    ok = await backup_cog._save_restore_link(db, GUILD, 1, "role", 11, 6001, outcome, "ロール 新", created)
    assert ok is False
    assert created.deleted is True
    assert outcome.link_failures == 1
    assert "取り消しました" in outcome.failures[0]


async def test_broken_links_are_ignored_and_items_are_recreated(db, backup_id):
    """対応先が Discord 上から消えていても、壊れたリンクを無視して作り直す。"""
    guild = FakeGuild()
    # 前回の復元で作ったロール 6001・カテゴリ 6002・チャンネル 6003 は、もう存在しない。
    for kind, target, live in (("role", 11, 6001), ("channel", 20, 6002), ("channel", 21, 6003)):
        await backup_service.add_restore_link(db, GUILD, backup_id, kind=kind, backup_target_id=target, live_id=live)
    # 21 は生きているが、親カテゴリ（20）の対応先は消えている。
    guild.add_channel(21, "general", category_id=None)
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0), _role(11, "新ロール", position=1)],
        channels=[
            _channel(20, "カテゴリA", type="category", position=0),
            _channel(21, "general", category_id=20, position=0),
        ],
    )
    links = await backup_service.get_restore_links(db, GUILD, backup_id)
    preview = _preview(guild, payload, links=links)
    assert [item.backup_id for item in preview.plan.role_creates] == [11]
    assert [item.backup_id for item in preview.plan.channel_creates] == [20]

    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 0, outcome.failures
    # 作り直され、対応（リンク）も新しい ID に更新される。
    new_links = await backup_service.get_restore_links(db, GUILD, backup_id)
    assert new_links[("role", 11)] != 6001
    assert new_links[("channel", 20)] != 6002
    category = next(item for item in guild.channels if item.name == "カテゴリA")
    general = next(item for item in guild.channels if item.name == "general")
    assert general.category_id == category.id  # 新しいカテゴリの中へ移る


async def test_link_write_failure_removes_the_created_item(db, backup_id, monkeypatch):
    """対応を記録できなかった作成は取り消し、再実行で二重に作らない（部分失敗でリンクを失わない）。"""

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(backup_service, "add_restore_link", boom)
    guild = FakeGuild()
    payload = _payload(
        GUILD,
        roles=[_role(GUILD, "@everyone", position=0), _role(11, "新ロール", position=1)],
        channels=[],
    )
    preview = _preview(guild, payload)
    outcome = await backup_cog.apply_restore_plan(db, guild, preview.plan, backup_id=backup_id)
    assert outcome.failed == 1
    assert outcome.link_failures == 1
    assert any(item.deleted for item in guild.roles if item.name == "新ロール")
    assert outcome.created == 0


# --------------------------------------------------------------------------- #
# 権限（コマンド・Button・Modal）
# --------------------------------------------------------------------------- #
def _command_source_text() -> str:
    """`cogs/backup/` パッケージの全モジュールを連結したソース。"""
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / "cogs" / "backup").glob("*.py")))


def _command_functions() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for path in sorted((ROOT / "cogs" / "backup").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(node.name, node)
    return functions


def _decorator_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for decorator in getattr(node, "decorator_list", []):
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute):
            names.add(target.attr)
        elif isinstance(target, ast.Name):
            names.add(target.id)
    return names


def test_restore_command_is_guild_owner_only_and_hybrid(bot):
    functions = _command_functions()
    names = _decorator_names(functions["restore_command"])
    assert "guild_owner_only" in names
    assert "has_guild_permissions" not in names  # manage_guild では実行できない
    assert "is_owner" not in names  # Bot オーナーではない（サーバーオーナー）
    cog = bot.get_cog("Backup")
    assert "backup restore" in {command.qualified_name for command in cog.walk_commands()}


def test_restore_view_is_persistent_and_checks_the_owner_on_every_press():
    source = _command_source_text()
    assert "backup:restore:confirm" in source and "backup:restore:cancel" in source
    assert "backup:restore:id" in source
    # 押されたときに、その場の guild.owner_id で再確認する。
    assert "interaction.user.id != interaction.guild.owner_id" in source
    # View は再起動後も押せる永続 View（期限は view_states の expires_at で判定する）。
    assert "RESTORE_TTL_SECONDS" in source


async def test_modal_rejects_wrong_id_expired_confirmation_and_owner_transfer(db):
    guild = FakeGuild()
    client = SimpleNamespace(db=db, get_guild=lambda guild_id: guild, _backup_restore_locks={})
    snapshot = await backup_service.create_snapshot(
        db,
        guild_id=GUILD,
        payload=_payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[]),
    )
    message = SimpleNamespace(id=777, edits=[], flags=SimpleNamespace(ephemeral=False))

    async def edit(**kwargs: object) -> None:
        message.edits.append(kwargs)

    message.edit = edit  # type: ignore[attr-defined]

    async def save_state(*, expires_at: str) -> None:
        await view_state.save(
            db,
            message_id=message.id,
            guild_id=GUILD,
            kind=backup_cog.RESTORE_KIND,
            payload={
                "backup_id": snapshot.id,
                "guild_id": GUILD,
                "owner_id": OWNER,
                "expires_at": expires_at,
            },
        )

    # 1. ID が一致しない → 実行しない（状態も pending のまま）。
    await save_state(expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())
    modal = backup_cog.BackupRestoreModal(guild_id=GUILD, backup_id=snapshot.id, message_id=message.id)
    modal.confirm_id._value = "999"
    interaction = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
    await modal.on_submit(interaction)
    assert interaction.response.sent and "一致しません" in str(interaction.response.sent[0].title)
    state = await view_state.get(db, message.id)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_PENDING

    # 2. 期限切れ → 実行しない（状態は片付ける）。
    await save_state(expires_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())
    modal = backup_cog.BackupRestoreModal(guild_id=GUILD, backup_id=snapshot.id, message_id=message.id)
    modal.confirm_id._value = str(snapshot.id)
    interaction = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
    await modal.on_submit(interaction)
    assert interaction.response.sent and "期限" in str(interaction.response.sent[0].title)
    assert await view_state.get(db, message.id) is None

    # 3. 送信の直前にオーナーが移譲された → 実行しない。
    await save_state(expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())
    guild.owner_id = 4242
    modal = backup_cog.BackupRestoreModal(guild_id=GUILD, backup_id=snapshot.id, message_id=message.id)
    modal.confirm_id._value = str(snapshot.id)
    interaction = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
    await modal.on_submit(interaction)
    assert interaction.response.sent and "オーナーが変わった" in str(interaction.response.sent[0].description)
    state = await view_state.get(db, message.id)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_PENDING


async def test_modal_runs_the_restore_records_audit_and_cleans_up(db):
    guild = FakeGuild()
    guild.add_role(9, "Member", position=1)
    client = SimpleNamespace(db=db, get_guild=lambda guild_id: guild, _backup_restore_locks={})
    snapshot = await backup_service.create_snapshot(
        db,
        guild_id=GUILD,
        payload=_payload(
            GUILD,
            roles=[_role(GUILD, "@everyone", position=0), _role(11, "新ロール", position=2)],
            channels=[_channel(23, "お知らせ")],
        ),
    )
    await audit_service.save_config(db, GUILD, updated_by=OWNER, enabled=True, log_channel_id=555, record_content=False)
    message = SimpleNamespace(id=888, edits=[], flags=SimpleNamespace(ephemeral=False))

    async def edit(**kwargs: object) -> None:
        message.edits.append(kwargs)

    message.edit = edit  # type: ignore[attr-defined]
    await view_state.save(
        db,
        message_id=message.id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload=_restore_state_payload(guild, snapshot),
    )
    modal = backup_cog.BackupRestoreModal(guild_id=GUILD, backup_id=snapshot.id, message_id=message.id)
    modal.confirm_id._value = str(snapshot.id)
    interaction = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
    await modal.on_submit(interaction)

    assert [item.name for item in guild.roles].count("新ロール") == 1
    assert [item.name for item in guild.channels].count("お知らせ") == 1
    # 結果は実行者に返し（元メッセージのボタンは外す）、確認状態は残さない。
    assert interaction.followup.sent
    assert message.edits and message.edits[0]["view"] is None
    assert await view_state.get(db, message.id) is None
    # 誰が・いつ・どのバックアップを復元したか（件数つき）を監査記録に残す。
    cursor = await db.conn.execute(
        "SELECT event_type, actor_id, detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC LIMIT 1",
        (GUILD,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert row["event_type"] == "backup_restore"
    assert int(row["actor_id"]) == OWNER
    detail = json.loads(row["detail"])
    assert detail["backup_id"] == snapshot.id
    assert detail["created"] == 2 and detail["failed"] == 0


async def test_second_restore_in_the_same_guild_is_rejected_while_one_is_running(db):
    guild = FakeGuild()
    client = SimpleNamespace(db=db, get_guild=lambda guild_id: guild, _backup_restore_locks={})
    snapshot = await backup_service.create_snapshot(
        db,
        guild_id=GUILD,
        payload=_payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[]),
    )
    message = SimpleNamespace(id=999, edits=[], flags=SimpleNamespace(ephemeral=False))

    async def edit(**kwargs: object) -> None:
        message.edits.append(kwargs)

    message.edit = edit  # type: ignore[attr-defined]
    await view_state.save(
        db,
        message_id=message.id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={
            "backup_id": snapshot.id,
            "guild_id": GUILD,
            "owner_id": OWNER,
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        },
    )
    lock = backup_cog._restore_lock(client, GUILD)
    await lock.acquire()  # ほかの復元が実行中
    try:
        modal = backup_cog.BackupRestoreModal(guild_id=GUILD, backup_id=snapshot.id, message_id=message.id)
        modal.confirm_id._value = str(snapshot.id)
        interaction = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
        await modal.on_submit(interaction)
    finally:
        lock.release()
    assert interaction.followup.sent
    assert "実行中" in str(interaction.followup.sent[0].title)
    # 実行していないので、確認は pending に戻して再試行できる。
    state = await view_state.get(db, message.id)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_PENDING


async def test_modal_aborts_when_the_server_changed_after_the_preview(db):
    """見せた差分と実行する内容が違うときは実行しない（確認したプランの指紋を比べる）。"""
    guild = FakeGuild()
    client = SimpleNamespace(db=db, get_guild=lambda guild_id: guild, _backup_restore_locks={})
    snapshot = await backup_service.create_snapshot(
        db,
        guild_id=GUILD,
        payload=_payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[_channel(23, "お知らせ")]),
    )
    message = SimpleNamespace(id=321, edits=[], flags=SimpleNamespace(ephemeral=False))

    async def edit(**kwargs: object) -> None:
        message.edits.append(kwargs)

    message.edit = edit  # type: ignore[attr-defined]
    await view_state.save(
        db,
        message_id=message.id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={
            "backup_id": snapshot.id,
            "guild_id": GUILD,
            "owner_id": OWNER,
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "plan_digest": "deadbeef",  # 確認したときのプランと違う
            "ephemeral": True,
        },
    )
    modal = backup_cog.BackupRestoreModal(guild_id=GUILD, backup_id=snapshot.id, message_id=message.id)
    modal.confirm_id._value = str(snapshot.id)
    interaction = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
    await modal.on_submit(interaction)

    assert [item.name for item in guild.channels].count("お知らせ") == 0  # 何も作らない
    assert interaction.followup.sent and "構成が変わりました" in str(interaction.followup.sent[0].title)
    assert await view_state.get(db, message.id) is None


async def test_missing_plan_digest_is_rejected(db):
    """指紋が無い・読めない確認では実行しない（見ていない変更を適用しない）。"""
    guild = FakeGuild()
    client = SimpleNamespace(db=db, get_guild=lambda guild_id: guild, _backup_restore_locks={})
    snapshot = await backup_service.create_snapshot(
        db,
        guild_id=GUILD,
        payload=_payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[_channel(23, "お知らせ")]),
    )
    message = SimpleNamespace(id=654, edits=[], flags=SimpleNamespace(ephemeral=False))

    async def edit(**kwargs: object) -> None:
        message.edits.append(kwargs)

    message.edit = edit  # type: ignore[attr-defined]
    payload = _restore_state_payload(guild, snapshot)
    payload.pop("plan_digest")
    await view_state.save(db, message_id=message.id, guild_id=GUILD, kind=backup_cog.RESTORE_KIND, payload=payload)
    modal = backup_cog.BackupRestoreModal(guild_id=GUILD, backup_id=snapshot.id, message_id=message.id)
    modal.confirm_id._value = str(snapshot.id)
    interaction = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
    await modal.on_submit(interaction)

    assert all(item.name != "お知らせ" for item in guild.channels)
    assert interaction.followup.sent and "構成が変わりました" in str(interaction.followup.sent[0].title)


async def test_confirm_button_requires_the_owner_and_opens_the_modal(db):
    guild = FakeGuild()
    client = SimpleNamespace(db=db, get_guild=lambda guild_id: guild, _backup_restore_locks={})
    snapshot = await backup_service.create_snapshot(
        db,
        guild_id=GUILD,
        payload=_payload(GUILD, roles=[_role(GUILD, "@everyone", position=0)], channels=[]),
    )
    message = SimpleNamespace(id=555, edits=[], flags=SimpleNamespace(ephemeral=False))
    await view_state.save(
        db,
        message_id=message.id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={
            "backup_id": snapshot.id,
            "guild_id": GUILD,
            "owner_id": OWNER,
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        },
    )
    view = backup_cog.BackupRestoreView()
    confirm = next(child for child in view.children if child.custom_id == "backup:restore:confirm")

    # オーナー以外（administrator でも）は Modal を開けない。
    outsider = _interaction(client=client, guild=guild, user_id=ADMIN, message=message)
    await confirm.callback(outsider)
    assert outsider.response.modal is None
    assert outsider.response.sent and "オーナー" in str(outsider.response.sent[0].description)

    # オーナーは ID 入力の Modal へ進む。
    owner = _interaction(client=client, guild=guild, user_id=OWNER, message=message)
    await confirm.callback(owner)
    assert isinstance(owner.response.modal, backup_cog.BackupRestoreModal)
    assert owner.response.modal.backup_id == snapshot.id


# --------------------------------------------------------------------------- #
# テスト用の Interaction / Context
# --------------------------------------------------------------------------- #
class FakeResponse:
    def __init__(self) -> None:
        self.done = False
        self.sent: list[object] = []
        self.modal: object | None = None
        self.edited: list[dict[str, object]] = []
        self.deferred = False

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, embed: object = None, ephemeral: bool = False, **kwargs: object) -> None:
        self.sent.append(embed)
        self.done = True

    async def send_modal(self, modal: object) -> None:
        self.modal = modal
        self.done = True

    async def edit_message(self, **kwargs: object) -> None:
        self.edited.append(kwargs)
        self.done = True

    async def defer(self, **kwargs: object) -> None:
        self.deferred = True
        self.done = True


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[object] = []

    async def send(self, embed: object = None, ephemeral: bool = False, **kwargs: object) -> None:
        self.sent.append(embed)


def _interaction(*, client: object, guild: FakeGuild, user_id: int, message: object) -> SimpleNamespace:
    return SimpleNamespace(
        client=client,
        guild=guild,
        guild_id=guild.id,
        user=SimpleNamespace(id=user_id, __str__=lambda self: f"user-{user_id}"),
        message=message,
        response=FakeResponse(),
        followup=FakeFollowup(),
    )
