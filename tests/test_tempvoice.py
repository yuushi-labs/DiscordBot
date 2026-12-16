"""自動ボイスチャンネル（Temp Voice）のテスト。

- `services/tempvoice`: 設定の保存・同時編集の検出・部屋名のサニタイズ・上限判定・
  部屋の記録（1 人 1 部屋）・部屋主の譲渡
- `cogs/tempvoice`: ハブ VC への入室での作成と移動、同時入室の二重生成防止、既存部屋の再利用、
  作成上限・カテゴリ 50 チャンネル上限・権限不足の拒否、空室の削除（直前に人数を再確認・
  二重削除しない・ハブは消さない）、部屋主の自動譲渡、再起動後の孤児掃除、
  コントロールパネル（部屋主以外の拒否・ロック・人数制限・部屋名・譲渡・キック・引き継ぎ）、
  設定の削除、監査ログ
- Web: 画面・保存・CSRF・権限・チャンネル種別の検証・同時編集の検出・部屋の一覧
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import unquote

import discord
import pytest
from fastapi.testclient import TestClient

from cogs.ui import guild_validation_snapshot, snapshot_payload, tempvoice_room_ids
from services import bot_bridge, view_state
from services import logging as audit_service
from services import tempvoice as tempvoice_service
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
HUB_ID = 900
CATEGORY_ID = 910
PANEL_ID = 555
VOICE_ID = 911
OWNER_ID = 700
MEMBER_ID = 701


# --------------------------------------------------------------------------- #
# サービス層
# --------------------------------------------------------------------------- #
async def test_settings_default_to_off_without_a_row(db):
    settings = await tempvoice_service.get_settings(db, 1)
    assert settings.enabled is False
    assert settings.configured is False
    assert settings.name_template == tempvoice_service.DEFAULT_NAME_TEMPLATE
    assert settings.max_rooms == tempvoice_service.DEFAULT_MAX_ROOMS
    assert await tempvoice_service.has_settings(db, 1) is False


async def test_save_settings_stores_validated_values(db):
    settings = await tempvoice_service.save_settings(
        db,
        1,
        hub_channel_id=10,
        category_id=20,
        panel_channel_id=30,
        name_template="{user}の部屋",
        default_user_limit=5,
        max_rooms=7,
        delete_when_empty=False,
        cleanup_on_startup=False,
        enabled=True,
        updated_by=42,
    )
    assert settings.enabled is True
    assert settings.hub_channel_id == 10
    assert settings.category_id == 20
    assert settings.panel_channel_id == 30
    assert settings.default_user_limit == 5
    assert settings.max_rooms == 7
    assert settings.delete_when_empty is False
    assert settings.cleanup_on_startup is False
    loaded = await tempvoice_service.get_settings(db, 1)
    assert loaded.updated_by == 42
    assert loaded.version


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("hub_channel_id", None, "ハブ VC"),
        ("name_template", "あ" * 120, "テンプレート"),
        ("name_template", "改行\nあり", "制御文字"),
        ("default_user_limit", 100, "人数制限"),
        ("default_user_limit", "5.5", "人数制限"),
        ("max_rooms", 0, "同時に作れる"),
        ("max_rooms", 101, "同時に作れる"),
    ],
)
async def test_save_settings_rejects_invalid_values(db, field, value, message):
    values = {
        "hub_channel_id": 10,
        "category_id": None,
        "panel_channel_id": None,
        "name_template": None,
        "default_user_limit": 0,
        "max_rooms": 20,
        "enabled": True,
    }
    values[field] = value
    with pytest.raises(ValueError) as error:
        await tempvoice_service.save_settings(db, 1, **values)
    assert message in str(error.value)


async def test_save_settings_detects_concurrent_edits(db):
    first = await tempvoice_service.save_settings(db, 1, hub_channel_id=10, enabled=True)
    with pytest.raises(ValueError) as error:
        await tempvoice_service.save_settings(
            db, 1, hub_channel_id=11, enabled=True, expect_updated_at="2000-01-01T00:00:00+00:00"
        )
    assert "他の操作" in str(error.value)
    updated = await tempvoice_service.save_settings(
        db, 1, hub_channel_id=11, enabled=False, expect_updated_at=first.updated_at
    )
    assert updated.hub_channel_id == 11
    assert updated.enabled is False


async def test_set_enabled_requires_a_row_and_delete_settings(db):
    assert await tempvoice_service.set_enabled(db, 1, True) is None
    await tempvoice_service.save_settings(db, 1, hub_channel_id=10, enabled=False)
    assert (await tempvoice_service.set_enabled(db, 1, True)).enabled is True
    assert await tempvoice_service.delete_settings(db, 1) is True
    assert await tempvoice_service.has_settings(db, 1) is False
    # 削除済みの設定は、ON に戻せない（未設定として扱う）。
    assert await tempvoice_service.set_enabled(db, 1, True) is None
    assert (await tempvoice_service.get_settings(db, 1)).configured is False


async def test_channel_ids_outside_the_sqlite_range_are_rejected(db):
    """SQLite の整数を超える ID は、保存のバインドで落ちる前に拒否する。"""
    with pytest.raises(ValueError) as error:
        await tempvoice_service.save_settings(db, 1, hub_channel_id=2**63)
    assert "ハブ VC" in str(error.value)
    assert await tempvoice_service.save_settings(db, 1, hub_channel_id=2**63 - 1) is not None


def test_render_room_name_replaces_placeholders_and_drops_mentions():
    assert tempvoice_service.render_room_name("{user} の部屋", user_name="ゆうし") == "ゆうし の部屋"
    assert (
        tempvoice_service.render_room_name("{username}/{user}", user_name="表示名", username="yuushi")
        == "yuushi/表示名"
    )
    name = tempvoice_service.render_room_name("{user}", user_name="@everyone 入室\nどうぞ`code`")
    assert "@" not in name
    assert "\n" not in name
    assert "everyone" in name  # 文字は残すが、メンションとしては飛ばない
    assert len(tempvoice_service.render_room_name("{user}", user_name="あ" * 300)) == 100
    assert tempvoice_service.render_room_name("{user}", user_name="   ") == "部屋"


def test_clean_name_template_defaults_when_empty():
    assert tempvoice_service.clean_name_template("") == tempvoice_service.DEFAULT_NAME_TEMPLATE
    assert tempvoice_service.clean_name_template("  {user}  ") == "{user}"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"owned_rooms": 1}, "同時に持てる部屋"),
        ({"guild_rooms": 20}, "上限（20 室）"),
        ({"category_channels": 50, "has_category": True}, "カテゴリ"),
        ({"guild_channels": 500}, "チャンネル数が上限"),
        ({}, None),
    ],
)
def test_creation_problem_reports_each_limit(kwargs, message):
    values = {
        "owned_rooms": 0,
        "guild_rooms": 0,
        "max_rooms": 20,
        "category_channels": 3,
        "has_category": True,
        "guild_channels": 10,
    }
    values.update(kwargs)
    problem = tempvoice_service.creation_problem(**values)
    if message is None:
        assert problem is None
    else:
        assert problem is not None and message in problem


def test_owner_after_leave_prefers_the_earliest_member():
    members = [(MEMBER_ID, 200), (OWNER_ID, 100), (702, 300)]
    assert tempvoice_service.owner_after_leave(OWNER_ID, members, owner_still_present=False) == MEMBER_ID
    # 参加時刻が分からない人は後回し（分かる人が優先）。
    assert tempvoice_service.owner_after_leave(OWNER_ID, [(703, None), (702, 5)], owner_still_present=False) == 702
    assert tempvoice_service.owner_after_leave(OWNER_ID, members, owner_still_present=True) is None
    assert tempvoice_service.owner_after_leave(OWNER_ID, [(OWNER_ID, 1)], owner_still_present=False) is None


async def test_rooms_are_one_per_owner_and_removal_is_idempotent(db):
    room = await tempvoice_service.add_room(db, 1, VOICE_ID, OWNER_ID, name="部屋", user_limit=3)
    assert room.channel_id == VOICE_ID
    assert (await tempvoice_service.get_room(db, VOICE_ID)).owner_id == OWNER_ID
    assert (await tempvoice_service.get_room_by_owner(db, 1, OWNER_ID)).channel_id == VOICE_ID
    assert await tempvoice_service.count_rooms(db, 1) == 1
    assert await tempvoice_service.count_owned(db, 1, OWNER_ID) == 1
    with pytest.raises(ValueError):
        await tempvoice_service.add_room(db, 1, 999, OWNER_ID)
    assert await tempvoice_service.remove_room(db, VOICE_ID) is True
    assert await tempvoice_service.remove_room(db, VOICE_ID) is False


async def test_panel_lookup_and_updates(db):
    await tempvoice_service.add_room(db, 1, VOICE_ID, OWNER_ID)
    updated = await tempvoice_service.update_room(
        db, VOICE_ID, name="新しい名前", user_limit=4, locked=True, hidden=True, control_message_id=7777
    )
    assert updated is not None
    assert (updated.name, updated.user_limit, updated.locked, updated.hidden) == ("新しい名前", 4, True, True)
    assert (await tempvoice_service.get_room_by_panel(db, 7777)).channel_id == VOICE_ID
    assert await tempvoice_service.update_room(db, 12345, locked=True) is None


async def test_claim_owner_only_once(db):
    await tempvoice_service.add_room(db, 1, VOICE_ID, OWNER_ID)
    assert await tempvoice_service.claim_owner(db, VOICE_ID, MEMBER_ID, expected_owner_id=OWNER_ID) is True
    # 同時に別の人が譲り受けようとしても、期待した部屋主が違えば失敗する。
    assert await tempvoice_service.claim_owner(db, VOICE_ID, 703, expected_owner_id=OWNER_ID) is False
    assert await tempvoice_service.claim_owner(db, VOICE_ID, 703, expected_owner_id=MEMBER_ID) is True
    # 自分自身へは譲らない。
    assert await tempvoice_service.claim_owner(db, VOICE_ID, 703, expected_owner_id=703) is False


async def test_clear_guild_rooms_returns_the_removed_rooms(db):
    await tempvoice_service.add_room(db, 1, VOICE_ID, OWNER_ID)
    await tempvoice_service.add_room(db, 1, 912, MEMBER_ID)
    await tempvoice_service.add_room(db, 2, 913, MEMBER_ID)
    removed = await tempvoice_service.clear_guild_rooms(db, 1)
    assert {room.channel_id for room in removed} == {VOICE_ID, 912}
    assert await tempvoice_service.list_rooms(db, 1) == []
    assert len(await tempvoice_service.list_all_rooms(db)) == 1


# --------------------------------------------------------------------------- #
# Cog（Discord オブジェクトは最小限の偽物）
# --------------------------------------------------------------------------- #
class FakeRole:
    def __init__(self, role_id: int, name: str, *, default: bool = False) -> None:
        self.id = role_id
        self.name = name
        self.mention = f"<@&{role_id}>"
        self._default = default
        self.position = 0
        self.permissions = discord.Permissions.none()
        self.managed = False
        self.hoist = False
        self.mentionable = False
        self.color = SimpleNamespace(value=0)

    def is_default(self) -> bool:
        return self._default


class FakeMember(discord.Member):
    """`isinstance(x, discord.Member)` を通しつつ、API を呼ばずに動きを記録する偽メンバー。"""

    __slots__ = ("_perms", "_voice_channel", "moved", "dms", "move_error")

    def __init__(
        self,
        guild: FakeGuild,
        *,
        member_id: int,
        name: str = "ゆうし",
        bot: bool = False,
        admin: bool = False,
        joined_at: datetime | None = None,
    ) -> None:
        self._user = SimpleNamespace(id=member_id, name=name, global_name=name, bot=bot, discriminator="0001")
        self._roles = []
        self.guild = guild
        self.nick = None
        self._state = None
        self.joined_at = joined_at
        self._perms = discord.Permissions(manage_channels=admin, move_members=admin, administrator=admin)
        self._voice_channel = None
        self.moved = []
        self.dms = []
        self.move_error: Exception | None = None

    @property
    def display_name(self) -> str:  # type: ignore[override]
        return str(self._user.global_name or self._user.name)

    @property
    def name(self) -> str:  # type: ignore[override]
        return str(self._user.name)

    @property
    def guild_permissions(self) -> discord.Permissions:  # type: ignore[override]
        return self._perms

    @property
    def voice(self) -> SimpleNamespace:  # type: ignore[override]
        return SimpleNamespace(channel=self._voice_channel)

    def __str__(self) -> str:
        return f"{self.display_name}#{self.id}"

    async def move_to(self, channel, *, reason: str | None = None) -> None:
        if self.move_error is not None:
            raise self.move_error
        self.moved.append(channel)
        self._voice_channel = channel

    async def send(self, **kwargs) -> None:
        self.dms.append(kwargs)


class FakeCategory(discord.CategoryChannel):
    __slots__ = ("_test_channels",)

    def __init__(self, category_id: int, name: str, guild: FakeGuild) -> None:
        self.id = category_id
        self.name = name
        self.guild = guild
        self.position = 0
        self._overwrites = []
        self._test_channels = []

    @property
    def channels(self) -> list:
        return list(self._test_channels)

    @property
    def text_channels(self) -> list:
        return [channel for channel in self._test_channels if isinstance(channel, discord.TextChannel)]

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.category

    def permissions_for(self, _obj) -> discord.Permissions:
        return discord.Permissions(view_channel=True)


class FakeTextChannel(discord.TextChannel):
    __slots__ = ("sent_messages", "messages")

    def __init__(self, channel_id: int, name: str, guild: FakeGuild) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.category_id = None
        self.position = 0
        self.nsfw = False
        self.slowmode_delay = None
        self.topic = None
        self._overwrites = []
        self.sent_messages = []
        self.messages = {}

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.text

    def permissions_for(self, _obj) -> discord.Permissions:
        return discord.Permissions(view_channel=True, send_messages=True, embed_links=True)

    async def send(self, **kwargs):
        message = FakeMessage(1000 + len(self.sent_messages))
        self.sent_messages.append(kwargs)
        self.messages[message.id] = message
        return message

    async def fetch_message(self, message_id: int) -> FakeMessage:
        message = self.messages.get(int(message_id))
        if message is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown message")
        return message


class FakeMessage:
    def __init__(self, message_id: int) -> None:
        self.id = message_id
        self.edits = []
        self.deleted = False

    async def edit(self, **kwargs) -> None:
        self.edits.append(kwargs)

    async def delete(self) -> None:
        self.deleted = True


class FakeVoiceChannel(discord.VoiceChannel):
    __slots__ = ("_test_members", "_category", "edits", "permission_calls", "delete_calls", "_test_overwrites")

    def __init__(self, channel_id: int, name: str, guild: FakeGuild, category: FakeCategory | None = None) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self._category = category
        self.category_id = category.id if category is not None else None
        self.position = 0
        self._overwrites = []
        self.user_limit = 0
        self._test_members = []
        self._test_overwrites: dict[int, discord.PermissionOverwrite] = {}
        self.edits = []
        self.permission_calls = []
        self.delete_calls = 0

    @property
    def members(self) -> list:
        return list(self._test_members)

    @property
    def category(self) -> FakeCategory | None:  # type: ignore[override]
        return self._category

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.voice

    def permissions_for(self, _obj) -> discord.Permissions:
        return discord.Permissions(view_channel=True, connect=True, manage_channels=True, move_members=True)

    async def edit(self, **kwargs) -> None:
        self.edits.append(kwargs)
        for key in ("name", "user_limit"):
            if key in kwargs:
                setattr(self, key, kwargs[key])

    def overwrites_for(self, target) -> discord.PermissionOverwrite:  # type: ignore[override]
        return self._test_overwrites.get(getattr(target, "id", target), discord.PermissionOverwrite())

    async def set_permissions(self, target, *, overwrite=None, reason: str | None = None) -> None:
        self.permission_calls.append({"target": target, "overwrite": overwrite, "reason": reason})
        key = getattr(target, "id", target)
        if overwrite is None:
            self._test_overwrites.pop(key, None)
        else:
            self._test_overwrites[key] = overwrite

    async def delete(self, reason: str | None = None) -> None:
        self.delete_calls += 1
        self.guild.remove_channel(self)


class UndeletableVoiceChannel(FakeVoiceChannel):
    """削除権限が無い（Discord が拒否する）部屋。"""

    async def delete(self, reason: str | None = None) -> None:
        self.delete_calls += 1
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")


class UnsendableTextChannel(FakeTextChannel):
    """送信権限が無い（Discord が拒否する）投稿先。"""

    async def send(self, **kwargs):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")


class DenySetPermissionsVoiceChannel(FakeVoiceChannel):
    """特定の相手への権限設定だけを拒否する部屋（復元の失敗を再現する）。"""

    __slots__ = ("denied_target_id",)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.denied_target_id: int | None = None

    async def set_permissions(self, target, *, overwrite=None, reason: str | None = None) -> None:
        if getattr(target, "id", None) == self.denied_target_id:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")
        await super().set_permissions(target, overwrite=overwrite, reason=reason)


class OwnerHiddenTextChannel(FakeTextChannel):
    """部屋主からは見えない（スタッフ専用の）投稿先。"""

    def permissions_for(self, obj) -> discord.Permissions:  # type: ignore[override]
        if getattr(obj, "id", None) == OWNER_ID:
            return discord.Permissions(view_channel=False)
        return super().permissions_for(obj)


class UndeletableMessage(FakeMessage):
    """送ったあとに消せない（Discord が拒否する）パネルメッセージ。"""

    async def delete(self) -> None:
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")


class UndeletableMessageTextChannel(FakeTextChannel):
    """パネルは送れるが、送ったメッセージを消せない投稿先。"""

    async def send(self, **kwargs):
        message = UndeletableMessage(3000 + len(self.sent_messages))
        self.sent_messages.append(kwargs)
        self.messages[message.id] = message
        return message


class SlowDeleteVoiceChannel(FakeVoiceChannel):
    """削除 API を待っている間に、別のイベントが走る状況を作れる部屋。"""

    __slots__ = ("deleting", "release")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.deleting = asyncio.Event()
        self.release = asyncio.Event()

    async def delete(self, reason: str | None = None) -> None:
        self.delete_calls += 1
        self.deleting.set()
        await self.release.wait()
        self.guild.remove_channel(self)


class FakeGuild:
    #: 作成するボイスチャンネルの型（テストで削除できない部屋などに差し替える）。
    voice_channel_factory = FakeVoiceChannel

    def __init__(self, *, bot_permissions: discord.Permissions | None = None) -> None:
        self.id = GUILD
        self.name = "テストサーバー"
        self.member_count = 3
        self.default_role = FakeRole(GUILD, "@everyone", default=True)
        self.roles = [self.default_role]
        self.channels: list = []
        self._channels: dict[int, object] = {}
        self._members: dict[int, FakeMember] = {}
        self.created: list[dict] = []
        self._next_id = 5000
        # fetch_channel が投げる例外（403・一時的な HTTP 障害を再現する）。
        self.fetch_error: Exception | None = None
        self.me = SimpleNamespace(
            id=999,
            top_role=SimpleNamespace(position=50, name="Moriq"),
            guild_permissions=bot_permissions
            or discord.Permissions(manage_channels=True, manage_roles=True, move_members=True, send_messages=True),
        )

    def add_channel(self, channel) -> None:
        self.channels.append(channel)
        self._channels[int(channel.id)] = channel
        category = channel._category if isinstance(channel, FakeVoiceChannel) else None
        if isinstance(category, FakeCategory) and channel not in category._test_channels:
            category._test_channels.append(channel)

    def remove_channel(self, channel) -> None:
        self.channels = [item for item in self.channels if int(item.id) != int(channel.id)]
        self._channels.pop(int(channel.id), None)
        category = channel._category if isinstance(channel, FakeVoiceChannel) else None
        if isinstance(category, FakeCategory) and channel in category._test_channels:
            category._test_channels.remove(channel)

    def add_member(self, member: FakeMember) -> FakeMember:
        self._members[int(member.id)] = member
        return member

    def forget_channel(self, channel) -> None:
        """Bot のキャッシュから消す（API から取り直す・消えた状況を作る）。"""
        self.channels = [item for item in self.channels if int(item.id) != int(channel.id)]
        self._channels.pop(int(channel.id), None)

    def get_channel(self, channel_id: int):
        if channel_id is None:
            return None
        return self._channels.get(int(channel_id))

    async def fetch_channel(self, channel_id: int):
        channel = self._channels.get(int(channel_id))
        if channel is not None:
            return channel
        if self.fetch_error is not None:
            raise self.fetch_error
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown channel")

    def get_member(self, member_id: int):
        return self._members.get(int(member_id))

    async def create_voice_channel(self, name, *, category=None, user_limit=0, reason=None):
        self._next_id += 1
        channel = self.voice_channel_factory(self._next_id, name, self, category)
        channel.user_limit = user_limit
        self.add_channel(channel)
        self.created.append(
            {"channel": channel, "name": name, "category": category, "user_limit": user_limit, "reason": reason}
        )
        return channel


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.modals: list = []
        self.done = False
        self.deferred = False

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        self.done = True

    async def send_modal(self, modal) -> None:
        self.modals.append(modal)
        self.done = True

    async def defer(self, **kwargs) -> None:
        self.deferred = True
        self.done = True


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, **kwargs) -> None:
        self.sent.append(kwargs)


def make_interaction(
    bot,
    guild: FakeGuild,
    member: FakeMember,
    *,
    message: FakeMessage | None = None,
    data: dict | None = None,
    kind: discord.InteractionType = discord.InteractionType.component,
):
    return SimpleNamespace(
        client=bot,
        guild=guild,
        user=member,
        message=message,
        data=data or {},
        type=kind,
        response=FakeResponse(),
        followup=FakeFollowup(),
    )


def build_guild(*, bot_permissions: discord.Permissions | None = None, with_panel: bool = True) -> FakeGuild:
    guild = FakeGuild(bot_permissions=bot_permissions)
    category = FakeCategory(CATEGORY_ID, "ボイス", guild)
    guild.add_channel(category)
    hub = FakeVoiceChannel(HUB_ID, "➕ 部屋を作る", guild, category)
    guild.add_channel(hub)
    if with_panel:
        guild.add_channel(FakeTextChannel(PANEL_ID, "部屋パネル", guild))
    return guild


async def enable(bot, *, guild: FakeGuild | None = None, **overrides):
    values = {
        "hub_channel_id": HUB_ID,
        "category_id": CATEGORY_ID,
        "panel_channel_id": PANEL_ID,
        "name_template": "{user} の部屋",
        "default_user_limit": 0,
        "max_rooms": 20,
        "delete_when_empty": True,
        "cleanup_on_startup": True,
        "enabled": True,
    }
    values.update(overrides)
    return await tempvoice_service.save_settings(bot.db, GUILD, **values)


def place_in_hub(guild: FakeGuild, member: FakeMember) -> FakeMember:
    """ハブ VC にいる状態にする（入室イベントと同じ前提）。"""
    member._voice_channel = guild.get_channel(HUB_ID)
    return member


def temp_voice_cog(bot):
    cog = bot.get_cog("TempVoice")
    assert cog is not None
    assert type(cog).__name__ == "TempVoice"
    return cog


def boot_before_rooms(cog) -> None:
    """「いま起動した」状態にする（この直前に作った部屋を、再起動前から残っていた部屋として点検する）。"""
    cog._startup_started_at = datetime.now(UTC)


async def make_room(bot, guild: FakeGuild, member: FakeMember, *, channel_id: int = VOICE_ID, **kwargs):
    """部屋とパネルを実物と同じ順で用意する（作成の細部は作成のテストで見る）。"""
    category = guild.get_channel(CATEGORY_ID)
    channel = FakeVoiceChannel(channel_id, f"{member.display_name} の部屋", guild, category)
    guild.add_channel(channel)
    channel._test_members.append(member)
    await tempvoice_service.add_room(
        bot.db,
        GUILD,
        channel.id,
        member.id,
        hub_channel_id=HUB_ID,
        name=channel.name,
        user_limit=kwargs.get("user_limit", 0),
    )
    panel = guild.get_channel(PANEL_ID)
    message = await panel.send(embed=SimpleNamespace(), view=None)
    return await tempvoice_service.update_room(
        bot.db, channel.id, control_channel_id=PANEL_ID, control_message_id=message.id
    )


def replies(interaction) -> list[dict]:
    """`response` と `followup` の返信をまとめて返す（保留したかどうかで置き場所が変わる）。"""
    return [*interaction.response.sent, *interaction.followup.sent]


def panel_interaction(bot, guild: FakeGuild, member: FakeMember, room, *, data: dict | None = None):
    panel = guild.get_channel(room.control_channel_id)
    return make_interaction(bot, guild, member, message=panel.messages[room.control_message_id], data=data)


def _overwrite_for(channel: FakeVoiceChannel, target):
    """その対象（`@everyone` ロール・メンバー）に最後に設定した上書き。"""
    for call in reversed(channel.permission_calls):
        if getattr(call["target"], "id", None) == getattr(target, "id", None):
            return call["overwrite"]
    return None


# --------------------------------------------------------------------------- #
# 作成
# --------------------------------------------------------------------------- #
async def test_hub_join_creates_a_room_posts_a_panel_and_moves_the_owner(bot):
    guild = build_guild()
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    await temp_voice_cog(bot).handle_hub_join(member)

    assert len(guild.created) == 1
    channel = guild.created[0]["channel"]
    assert channel.name == "ゆうし の部屋"
    assert guild.created[0]["category"].id == CATEGORY_ID
    assert member.moved == [channel]
    room = await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID)
    assert room.channel_id == channel.id
    assert room.has_panel
    panel = guild.get_channel(PANEL_ID)
    assert len(panel.sent_messages) == 1
    assert panel.sent_messages[0]["view"] is not None


async def test_two_simultaneous_joins_create_only_one_room(bot):
    guild = build_guild()
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    cog = temp_voice_cog(bot)
    await asyncio.gather(cog.handle_hub_join(member), cog.handle_hub_join(member))
    assert len(guild.created) == 1
    assert await tempvoice_service.count_owned(bot.db, GUILD, OWNER_ID) == 1


async def test_two_users_racing_for_the_last_slot_create_only_one_room(bot):
    """残り 1 室のとき、2 人が同時に入っても上限を超えて作らない（ギルド単位のロック）。"""
    guild = build_guild()
    await enable(bot, max_rooms=1)
    first = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    second = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=MEMBER_ID)))
    cog = temp_voice_cog(bot)
    await asyncio.gather(cog.handle_hub_join(first), cog.handle_hub_join(second))
    assert len(guild.created) == 1
    assert await tempvoice_service.count_rooms(bot.db, GUILD) == 1


async def test_hub_join_reuses_an_existing_room(bot):
    guild = build_guild()
    await enable(bot)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, member)
    existing = guild.get_channel(room.channel_id)
    place_in_hub(guild, member)
    await temp_voice_cog(bot).handle_hub_join(member)
    assert guild.created == []
    assert member.moved == [existing]


async def test_hub_join_keeps_the_record_when_the_existing_room_cannot_be_checked(bot):
    """既存の部屋の記録は、取得できなかっただけで消さず、二重にも作らない。"""
    guild = build_guild()
    await enable(bot)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, member)
    guild.forget_channel(guild.get_channel(room.channel_id))
    guild.fetch_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")
    place_in_hub(guild, member)

    await temp_voice_cog(bot).handle_hub_join(member)

    assert guild.created == []
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None
    assert member.dms and "確認できません" in member.dms[0]["embed"].title


async def test_a_channel_of_another_type_is_not_treated_as_missing(bot):
    """同じ ID で別の種類のチャンネルが返っても「もう無い」と決めない（型違い）。"""
    guild = build_guild()
    guild.add_channel(FakeTextChannel(4444, "同じ ID の別の種類", guild))

    state, channel = await temp_voice_cog(bot).lookup_voice_channel(guild, 4444)

    # `load_extension` がモジュールを作り直すので、列挙型の実体ではなく値で見る。
    assert state.value == "unknown"  # 「もう無い」(missing) と区別する
    assert channel is None


async def test_a_room_that_resolves_to_another_channel_type_keeps_its_record(bot):
    """記録した部屋の ID が別の種類のチャンネルを指しても、記録を消して作り直さない。"""
    guild = build_guild()
    await enable(bot)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, member)
    guild.forget_channel(guild.get_channel(room.channel_id))
    guild.add_channel(FakeTextChannel(room.channel_id, "同じ ID の別の種類", guild))
    place_in_hub(guild, member)

    await temp_voice_cog(bot).handle_hub_join(member)

    assert guild.created == []
    assert member.moved == []
    kept = await tempvoice_service.get_room(bot.db, room.channel_id)
    assert kept is not None and kept.owner_id == OWNER_ID
    assert member.dms and "確認できません" in member.dms[0]["embed"].title


async def test_a_leave_keeps_the_record_when_the_channel_type_differs(bot):
    guild = build_guild()
    await enable(bot)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, member)
    channel = guild.get_channel(room.channel_id)
    guild.forget_channel(channel)
    guild.add_channel(FakeTextChannel(room.channel_id, "同じ ID の別の種類", guild))

    await temp_voice_cog(bot).handle_room_leave(member, channel)

    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


async def test_hub_join_replaces_a_stale_record(bot):
    guild = build_guild()
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    await tempvoice_service.add_room(bot.db, GUILD, 4444, OWNER_ID)  # チャンネルが無い記録
    await temp_voice_cog(bot).handle_hub_join(member)

    assert len(guild.created) == 1
    channel = guild.created[0]["channel"]
    assert member.moved == [channel]  # 新しい部屋へ移動する
    assert await tempvoice_service.get_room(bot.db, 4444) is None
    room = await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID)
    assert room is not None and room.channel_id == channel.id


async def test_hub_join_refuses_when_the_guild_limit_is_reached(bot):
    guild = build_guild()
    await enable(bot, max_rooms=1)
    other = guild.add_member(FakeMember(guild, member_id=702))
    await make_room(bot, guild, other, channel_id=4444)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    await temp_voice_cog(bot).handle_hub_join(member)
    assert guild.created == []
    assert member.dms and "上限" in member.dms[0]["embed"].description
    assert await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID) is None


async def test_hub_join_refuses_at_the_category_channel_limit(bot):
    guild = build_guild()
    await enable(bot)
    category = guild.get_channel(CATEGORY_ID)
    category._test_channels.extend(SimpleNamespace(id=10_000 + index) for index in range(50))
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    await temp_voice_cog(bot).handle_hub_join(member)
    assert guild.created == []
    assert member.dms and "カテゴリ" in member.dms[0]["embed"].description


async def test_hub_join_does_not_create_an_uncategorized_room_when_the_category_is_gone(bot):
    """設定されたカテゴリが消えていたら、未分類のまま作らずに中断する。"""
    guild = build_guild()
    await enable(bot)
    guild.forget_channel(guild.get_channel(CATEGORY_ID))  # カテゴリが削除された
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    assert guild.created == []
    assert member.dms and "カテゴリ" in member.dms[0]["embed"].description
    assert await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID) is None


async def test_hub_join_uses_the_hub_category_when_no_category_is_configured(bot):
    """カテゴリの設定が無いときは、ハブ VC のいまのカテゴリに作る（設定の説明どおり）。"""
    guild = build_guild()
    await enable(bot, category_id=None)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    assert guild.created and guild.created[0]["category"].id == CATEGORY_ID


async def test_hub_join_refuses_at_the_hub_category_limit_when_no_category_is_configured(bot):
    guild = build_guild()
    await enable(bot, category_id=None)
    category = guild.get_channel(CATEGORY_ID)
    category._test_channels.extend(SimpleNamespace(id=10_000 + index) for index in range(50))
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    assert guild.created == []
    assert member.dms and "カテゴリ" in member.dms[0]["embed"].description


async def test_the_category_is_resolved_again_after_reloading_the_settings(bot, monkeypatch):
    """ロックの中で設定を読み直したら、カテゴリもその設定で取り直す。"""
    guild = build_guild()
    guild.add_channel(FakeCategory(920, "別のカテゴリ", guild))
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    real_get_settings = tempvoice_service.get_settings
    calls = {"n": 0}

    async def changing_get_settings(db, guild_id):
        calls["n"] += 1
        if calls["n"] == 2:  # ロックの中の読み直しで、カテゴリが変わっていた
            await enable(bot, category_id=920)
        return await real_get_settings(db, guild_id)

    monkeypatch.setattr(tempvoice_service, "get_settings", changing_get_settings)
    await temp_voice_cog(bot).handle_hub_join(member)

    assert guild.created and guild.created[0]["category"].id == 920


async def test_hub_join_refuses_without_the_move_members_permission(bot):
    guild = build_guild(bot_permissions=discord.Permissions(manage_channels=True))
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    await temp_voice_cog(bot).handle_hub_join(member)
    assert guild.created == []
    assert member.dms and "メンバーを移動" in member.dms[0]["embed"].description


async def test_hub_join_ignores_disabled_guilds_and_bots(bot):
    guild = build_guild()
    await enable(bot, enabled=False)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    await temp_voice_cog(bot).on_voice_state_update(
        member,
        SimpleNamespace(channel=None),
        SimpleNamespace(channel=guild.get_channel(HUB_ID)),
    )
    assert guild.created == []


# --------------------------------------------------------------------------- #
# 空室の削除・部屋主の譲渡
# --------------------------------------------------------------------------- #
async def test_an_empty_room_is_deleted_only_once(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members.clear()
    cog = temp_voice_cog(bot)
    await asyncio.gather(cog.handle_room_leave(owner, channel), cog.handle_room_leave(owner, channel))
    assert channel.delete_calls == 1
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is None
    panel = guild.get_channel(PANEL_ID)
    assert panel.messages[room.control_message_id].deleted is True


async def test_a_failed_deletion_keeps_the_room_for_a_retry(bot):
    """権限不足などで消せなかったら、記録を残して次の掃除で再試行できるようにする。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = UndeletableVoiceChannel(VOICE_ID, "消せない部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)

    await temp_voice_cog(bot).handle_room_leave(owner, channel)

    assert channel.delete_calls == 1
    assert await tempvoice_service.get_room(bot.db, channel.id) is not None


async def test_startup_cleanup_keeps_a_room_it_cannot_delete(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = UndeletableVoiceChannel(VOICE_ID, "消せない部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)

    result = await temp_voice_cog(bot).sync_orphans([guild])

    assert result == {"removed": 0, "kept": 1}
    assert await tempvoice_service.get_room(bot.db, channel.id) is not None


async def test_transfer_is_refused_when_the_target_owns_another_room(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members[:] = [owner, member]
    # 選んだ人は別の部屋の部屋主（1 人 1 部屋）。
    await tempvoice_service.add_room(bot.db, GUILD, 4444, MEMBER_ID)

    interaction = panel_interaction(bot, guild, owner, room, data={"values": [str(MEMBER_ID)]})
    await temp_voice_cog(bot).handle_panel_action(interaction, "transfer")

    assert "別の部屋の部屋主" in replies(interaction)[0]["embed"].description
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).owner_id == OWNER_ID


async def test_automatic_reassignment_skips_members_who_own_another_room(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    busy = guild.add_member(FakeMember(guild, member_id=MEMBER_ID, joined_at=datetime.now(UTC) - timedelta(hours=2)))
    free = guild.add_member(FakeMember(guild, member_id=702, joined_at=datetime.now(UTC) - timedelta(hours=1)))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members[:] = [busy, free]
    await tempvoice_service.add_room(bot.db, GUILD, 4444, MEMBER_ID)

    await temp_voice_cog(bot).handle_room_leave(owner, channel)

    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).owner_id == 702


async def test_a_room_that_someone_joined_is_not_deleted(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    early = guild.add_member(FakeMember(guild, member_id=MEMBER_ID, joined_at=datetime.now(UTC) - timedelta(hours=1)))
    late = guild.add_member(FakeMember(guild, member_id=702, joined_at=datetime.now(UTC)))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members[:] = [early, late]
    await temp_voice_cog(bot).handle_room_leave(owner, channel)
    assert channel.delete_calls == 0
    updated = await tempvoice_service.get_room(bot.db, room.channel_id)
    assert updated is not None
    assert updated.owner_id == MEMBER_ID  # いちばん早く入った人へ譲る


async def test_an_arrival_that_wins_the_lock_keeps_the_room(bot):
    """入室が先に部屋のロックを取れば、その人は部屋にいるので削除されない。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    other = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members.clear()
    cog = temp_voice_cog(bot)

    joining = asyncio.create_task(cog.handle_room_join(other, channel))
    assert await asyncio.wait_for(joining, 5) is True
    channel._test_members.append(other)
    await cog.handle_room_leave(owner, channel)

    assert channel.delete_calls == 0
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)) is not None
    assert cog._arrivals[channel.id][other.id] is not None


async def test_a_room_deleted_while_someone_joins_leaves_no_record_behind(bot):
    """削除 API を待っている間に別の人の入室が来ても、部屋と入室の記録が食い違わない。

    削除と入室は同じ部屋のロックを取るので、削除が先なら入室は削除の完了を待ち、
    消えた部屋に対して「入室した」という記録だけを残さない。
    """
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    other = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    channel = SlowDeleteVoiceChannel(VOICE_ID, "部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)
    cog = temp_voice_cog(bot)

    leaving = asyncio.create_task(cog.handle_room_leave(owner, channel))
    await asyncio.wait_for(channel.deleting.wait(), 5)  # 削除 API を待っている（ロックは退出側が持つ）
    channel._test_members.append(other)  # この瞬間に別の人が入ってきた
    joining = asyncio.create_task(cog.handle_room_join(other, channel))
    await asyncio.sleep(0)
    assert joining.done() is False  # 入室は削除が終わるまで待つ

    channel.release.set()
    await asyncio.wait_for(leaving, 5)
    assert await asyncio.wait_for(joining, 5) is False
    assert await tempvoice_service.get_room(bot.db, channel.id) is None
    assert cog._arrivals == {}


async def test_the_hub_channel_is_never_deleted(bot):
    guild = build_guild()
    await enable(bot)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    hub = guild.get_channel(HUB_ID)
    await temp_voice_cog(bot).handle_room_leave(member, hub)
    assert hub.delete_calls == 0
    assert await tempvoice_service.list_rooms(bot.db, GUILD) == []


async def test_a_room_is_kept_when_auto_delete_is_off(bot):
    guild = build_guild()
    await enable(bot, delete_when_empty=False)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members.clear()
    await temp_voice_cog(bot).handle_room_leave(owner, channel)
    assert channel.delete_calls == 0
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


# --------------------------------------------------------------------------- #
# 再起動後の孤児掃除
# --------------------------------------------------------------------------- #
async def test_startup_cleanup_removes_missing_and_empty_rooms_and_keeps_used_ones(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    used = await make_room(bot, guild, owner, channel_id=4444)
    await tempvoice_service.add_room(bot.db, GUILD, 5555, 703)  # 存在しないチャンネル
    idle_owner = guild.add_member(FakeMember(guild, member_id=704))
    idle = await make_room(bot, guild, idle_owner, channel_id=6666)
    guild.get_channel(idle.channel_id)._test_members.clear()
    cog = temp_voice_cog(bot)
    boot_before_rooms(cog)  # 再起動前から残っていた部屋として点検する

    result = await cog.sync_orphans([guild])

    assert result["removed"] == 2
    assert await tempvoice_service.get_room(bot.db, 5555) is None
    assert await tempvoice_service.get_room(bot.db, idle.channel_id) is None
    assert (await tempvoice_service.get_room(bot.db, used.channel_id)).owner_id == owner.id


async def test_startup_cleanup_can_be_turned_off(bot):
    guild = build_guild()
    await enable(bot, cleanup_on_startup=False)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    guild.get_channel(room.channel_id)._test_members.clear()
    await tempvoice_service.add_room(bot.db, GUILD, 5555, 703)
    cog = temp_voice_cog(bot)
    boot_before_rooms(cog)  # 起動前から残っていた空室として点検する（掃除 OFF だけで残ること）

    result = await cog.sync_orphans([guild])

    assert result == {"removed": 1, "kept": 1}  # 消えたチャンネルの記録だけ消す
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


async def test_a_guild_whose_settings_cannot_be_read_is_left_for_the_next_reconnect(bot, monkeypatch):
    """設定を読めないギルドは点検を続けず、ほかのギルドを続けて次回に回す。"""
    guild = build_guild()
    other = build_guild()
    other.id = 301
    await enable(bot)
    cog = temp_voice_cog(bot)
    real_settings = tempvoice_service.get_settings

    async def failing_settings(db, guild_id):
        if int(guild_id) == GUILD:
            raise RuntimeError("database is locked")
        return await real_settings(db, guild_id)

    monkeypatch.setattr(tempvoice_service, "get_settings", failing_settings)
    result = await cog.sync_orphans([guild, other])

    assert result == {"removed": 0, "kept": 0}
    assert cog._cleanup_retry_guilds == {GUILD}


async def test_a_failed_startup_cleanup_is_retried_for_the_failed_guild_only(bot, monkeypatch):
    """失敗した掃除は「終わった」ことにせず、次の再接続では失敗したギルドだけをやり直す。"""
    guild = build_guild()
    other = build_guild()
    other.id = 301
    await enable(bot)
    cog = temp_voice_cog(bot)
    monkeypatch.setattr(type(bot), "guilds", property(lambda _bot: [guild, other]))
    real_settings = tempvoice_service.get_settings
    visited: list[int] = []
    failing = {"on": True}

    async def failing_settings(db, guild_id):
        visited.append(int(guild_id))
        if int(guild_id) == GUILD and failing["on"]:
            raise RuntimeError("database is locked")
        return await real_settings(db, guild_id)

    monkeypatch.setattr(tempvoice_service, "get_settings", failing_settings)

    await cog.run_startup_cleanup()
    assert cog._startup_done is False  # 次の on_ready でもう一度試せる
    assert sorted(visited) == sorted([GUILD, 301])  # 読めないギルドがあっても残りは点検する
    assert cog._cleanup_retry_guilds == {GUILD}

    visited.clear()
    failing["on"] = False
    await cog.run_startup_cleanup()

    assert visited == [GUILD]  # 失敗したギルドだけをやり直す
    assert cog._cleanup_retry_guilds == set()
    assert cog._startup_done is True


async def test_a_retry_guild_that_left_the_server_does_not_block_the_cleanup(bot, monkeypatch):
    """再試行を待つギルドが Bot から外れたら、掃除を終わったことにする。"""
    cog = temp_voice_cog(bot)
    cog._cleanup_retry_guilds = {999}
    monkeypatch.setattr(type(bot), "guilds", property(lambda _bot: []))

    await cog.run_startup_cleanup()

    assert cog._cleanup_retry_guilds == set()
    assert cog._startup_done is True


async def test_an_emptied_retry_set_does_not_rescan_every_guild(bot, monkeypatch):
    """再試行の対象がすべて Bot から外れたら、全ギルドを走査し直さない（終わった掃除をやり直さない）。"""
    guild = build_guild()
    await enable(bot, delete_when_empty=False)
    cog = temp_voice_cog(bot)
    guild.add_member(FakeMember(guild, member_id=702))
    guild.add_channel(FakeVoiceChannel(4444, "残す部屋", guild, guild.get_channel(CATEGORY_ID)))
    await tempvoice_service.add_room(bot.db, GUILD, 4444, 702, now=datetime.now(UTC) - timedelta(hours=1))
    seen: list = []
    real_sync = cog.sync_orphans

    async def spy(guilds=None):
        seen.append(guilds)
        return await real_sync(guilds)

    cog.sync_orphans = spy  # type: ignore[method-assign]
    cog._cleanup_retry_guilds = {999}  # Bot から外れたギルドだけが残っている
    monkeypatch.setattr(type(bot), "guilds", property(lambda _bot: [guild]))

    await cog.run_startup_cleanup()

    assert seen == [[]]  # 走査しない
    assert await tempvoice_service.get_room(bot.db, 4444) is not None
    assert cog._startup_done is True


async def test_a_room_created_after_startup_is_not_deleted_by_a_retry(bot):
    """起動後に作られた空室は、再試行の掃除で消さない（退出時に残す設定を尊重する）。"""
    guild = build_guild()
    await enable(bot, delete_when_empty=False)
    cog = temp_voice_cog(bot)
    guild.add_member(FakeMember(guild, member_id=702))
    guild.add_member(FakeMember(guild, member_id=703))
    guild.add_channel(FakeVoiceChannel(4444, "前からある部屋", guild, guild.get_channel(CATEGORY_ID)))
    guild.add_channel(FakeVoiceChannel(5555, "起動後に作った部屋", guild, guild.get_channel(CATEGORY_ID)))
    await tempvoice_service.add_room(bot.db, GUILD, 4444, 702, now=datetime.now(UTC) - timedelta(hours=1))
    await tempvoice_service.add_room(bot.db, GUILD, 5555, 703, now=datetime.now(UTC) + timedelta(hours=1))
    cog._startup_started_at = datetime.now(UTC)

    result = await cog.sync_orphans([guild])

    assert result == {"removed": 1, "kept": 1}
    assert await tempvoice_service.get_room(bot.db, 4444) is None
    assert await tempvoice_service.get_room(bot.db, 5555) is not None


async def test_startup_cleanup_keeps_the_record_when_the_channel_cannot_be_fetched(bot):
    """403（権限不足）を「存在しない」と決めつけず、記録を残す。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    guild.forget_channel(guild.get_channel(room.channel_id))
    guild.fetch_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")

    result = await temp_voice_cog(bot).sync_orphans([guild])

    assert result == {"removed": 0, "kept": 1}
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


async def test_startup_cleanup_keeps_the_record_on_a_transient_http_error(bot):
    """一時的な HTTP 障害でも、実在するかもしれない部屋の記録を消さない。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    guild.forget_channel(guild.get_channel(room.channel_id))
    guild.fetch_error = discord.HTTPException(SimpleNamespace(status=503, reason="Service Unavailable"), "boom")

    result = await temp_voice_cog(bot).sync_orphans([guild])

    assert result == {"removed": 0, "kept": 1}
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


async def test_startup_cleanup_removes_a_room_that_is_not_found(bot):
    """404（NotFound）のときだけ、記録を消す。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    guild.forget_channel(guild.get_channel(room.channel_id))  # 404 を返す（fetch_error なし）

    result = await temp_voice_cog(bot).sync_orphans([guild])

    assert result == {"removed": 1, "kept": 0}
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is None


async def test_a_leave_keeps_the_record_when_the_channel_cannot_be_fetched(bot):
    """退出の片付けでも、取得できなかっただけで記録を消さない。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members.clear()
    guild.forget_channel(channel)
    guild.fetch_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")

    await temp_voice_cog(bot).handle_room_leave(owner, channel)

    assert channel.delete_calls == 0
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


# --------------------------------------------------------------------------- #
# コントロールパネル
# --------------------------------------------------------------------------- #
async def test_status_hides_room_names_from_members_without_manage_channels(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    await make_room(bot, guild, owner)
    cog = temp_voice_cog(bot)
    settings = await tempvoice_service.get_settings(bot.db, GUILD)
    rooms = await tempvoice_service.list_rooms(bot.db, GUILD)
    member_embed = await cog.status_embed(guild, settings, rooms, show_rooms=False)
    manager_embed = await cog.status_embed(guild, settings, rooms, show_rooms=True)
    member_text = "\n".join(field.value for field in member_embed.fields)
    manager_text = "\n".join(field.value for field in manager_embed.fields)
    assert "ゆうし の部屋" not in member_text
    assert "ゆうし の部屋" in manager_text


async def test_a_mute_change_in_the_same_channel_does_nothing(bot):
    guild = build_guild()
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    hub = guild.get_channel(HUB_ID)
    await temp_voice_cog(bot).on_voice_state_update(member, SimpleNamespace(channel=hub), SimpleNamespace(channel=hub))
    assert guild.created == []
    assert member.dms == []


async def test_a_failed_move_removes_the_new_room(bot):
    guild = build_guild()
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    member.move_error = discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "bad")
    await temp_voice_cog(bot).handle_hub_join(member)

    assert len(guild.created) == 1
    assert guild.created[0]["channel"].delete_calls == 1
    assert await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID) is None
    assert member.dms and "入り直して" in member.dms[0]["embed"].description
    # 投稿済みのパネルも残さない（残すと、消えた部屋の操作ボタンが浮く）。
    panel = guild.get_channel(PANEL_ID)
    assert panel.messages and all(message.deleted for message in panel.messages.values())


async def test_the_startup_cleanup_runs_only_once_across_reconnects(bot):
    """再接続の `on_ready` で、起動後に空になった部屋（delete_when_empty=False）を消さない。"""
    guild = build_guild()
    await enable(bot, delete_when_empty=False)
    cog = temp_voice_cog(bot)
    calls = {"n": 0}
    real_sync = cog.sync_orphans

    async def counting_sync(guilds=None):
        calls["n"] += 1
        return await real_sync([guild])

    cog.sync_orphans = counting_sync  # type: ignore[method-assign]

    await cog.on_ready()
    await asyncio.wait_for(cog._startup_task, 5)
    # 起動後に作られて空になった部屋（`delete_when_empty=False` なので残す）。
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    guild.get_channel(room.channel_id)._test_members.clear()

    await cog.on_ready()  # 再接続
    await asyncio.sleep(0)

    assert calls["n"] == 1
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


async def test_a_failed_move_keeps_the_record_when_the_room_cannot_be_deleted(bot):
    """移動に失敗し、Discord 側でも消せないときは記録を残す（先に記録を消さない）。

    記録を先に消すと、削除が 403 になったときに、起動時の掃除でも見つけられない孤児になる。
    """
    guild = build_guild()
    guild.voice_channel_factory = UndeletableVoiceChannel
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    member.move_error = discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "bad")
    await temp_voice_cog(bot).handle_hub_join(member)

    channel = guild.created[0]["channel"]
    assert channel.delete_calls == 1
    room = await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID)
    assert room is not None and room.channel_id == channel.id  # 次の掃除で再試行できる


async def test_a_database_failure_with_an_undeletable_room_keeps_a_cleanup_record(bot, monkeypatch):
    """DB 登録に失敗し、Discord 側も消せないときは、起動時の掃除で拾える記録を残す。"""
    guild = build_guild()
    guild.voice_channel_factory = UndeletableVoiceChannel
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    real_add_room = tempvoice_service.add_room
    calls = {"n": 0}

    async def failing_add_room(db, guild_id, channel_id, owner_id, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        return await real_add_room(db, guild_id, channel_id, owner_id, **kwargs)

    monkeypatch.setattr(tempvoice_service, "add_room", failing_add_room)
    await temp_voice_cog(bot).handle_hub_join(member)

    channel = guild.created[0]["channel"]
    assert channel.delete_calls == 1
    room = await tempvoice_service.get_room(bot.db, channel.id)
    assert room is not None and room.owner_id == channel.id  # 掃除用の仮の記録
    assert [item.channel_id for item in await tempvoice_service.list_rooms(bot.db, GUILD)] == [channel.id]
    assert member.dms == []  # 作成の失敗は DM ではなくログで扱う（作成の再試行は次の入室）


async def test_a_database_error_after_the_row_is_written_does_not_delete_the_room(bot, monkeypatch):
    """DB 登録のあとに例外が出ても、記録できていれば部屋を消さない（記録と実体を食い違わせない）。"""
    guild = build_guild()
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    real_add_room = tempvoice_service.add_room
    calls = {"n": 0}

    async def half_failing_add_room(db, guild_id, channel_id, owner_id, **kwargs):
        calls["n"] += 1
        room = await real_add_room(db, guild_id, channel_id, owner_id, **kwargs)
        if calls["n"] == 1:
            raise RuntimeError("could not confirm the row")
        return room

    monkeypatch.setattr(tempvoice_service, "add_room", half_failing_add_room)
    await temp_voice_cog(bot).handle_hub_join(member)

    channel = guild.created[0]["channel"]
    assert channel.delete_calls == 0  # 記録があるので部屋は消さない
    room = await tempvoice_service.get_room(bot.db, channel.id)
    assert room is not None and room.owner_id == OWNER_ID


async def test_a_room_is_not_left_behind_when_the_panel_cannot_be_registered(bot, monkeypatch):
    """パネルの位置を記録できないなら、部屋主を移さず部屋を片付けて DM で案内する。"""
    guild = build_guild()
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))
    real_update = tempvoice_service.update_room
    seen: dict = {}

    async def failing_panel_update(db, channel_id, **kwargs):
        if kwargs.get("control_message_id") is not None:
            seen["message_id"] = kwargs["control_message_id"]
            raise RuntimeError("database is locked")
        return await real_update(db, channel_id, **kwargs)

    monkeypatch.setattr(tempvoice_service, "update_room", failing_panel_update)
    await temp_voice_cog(bot).handle_hub_join(member)

    channel = guild.created[0]["channel"]
    assert member.moved == []  # 操作できない部屋へは移さない
    assert guild.get_channel(channel.id) is None  # 部屋は片付ける
    assert await tempvoice_service.get_room(bot.db, channel.id) is None
    assert member.dms and "部屋を作れませんでした" in member.dms[0]["embed"].title
    # 記録に失敗したのは、実際に送ったパネル（そのメッセージは消してロールバックする）。
    panel = guild.get_channel(PANEL_ID)
    assert seen["message_id"] in panel.messages
    assert panel.messages[seen["message_id"]].deleted is True


async def test_a_room_without_a_panel_is_not_entered_when_the_panel_cannot_be_posted(bot, monkeypatch):
    """入り直しでパネルを置き直せないときは、移動せず部屋を残して DM で案内する。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = FakeVoiceChannel(VOICE_ID, "ゆうし の部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)
    place_in_hub(guild, owner)
    real_update = tempvoice_service.update_room

    async def failing_panel_update(db, channel_id, **kwargs):
        if kwargs.get("control_message_id") is not None:
            raise RuntimeError("database is locked")
        return await real_update(db, channel_id, **kwargs)

    monkeypatch.setattr(tempvoice_service, "update_room", failing_panel_update)
    await temp_voice_cog(bot).handle_hub_join(owner)

    assert owner.moved == []
    assert await tempvoice_service.get_room(bot.db, channel.id) is not None  # 次の入り直しに残す
    assert owner.dms and "部屋を開けませんでした" in owner.dms[-1]["embed"].title


async def test_a_room_without_a_panel_is_not_entered_when_posting_fails(bot):
    """入り直しでパネルを送れないときも、移動せず部屋を残す（記録失敗の形態だけに頼らない）。"""
    guild = build_guild()
    guild.channels = [item for item in guild.channels if int(item.id) != PANEL_ID]
    guild._channels.pop(PANEL_ID, None)
    guild.add_channel(UnsendableTextChannel(PANEL_ID, "sendできない", guild))
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = FakeVoiceChannel(VOICE_ID, "ゆうし の部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)
    place_in_hub(guild, owner)

    await temp_voice_cog(bot).handle_hub_join(owner)

    assert owner.moved == []
    assert await tempvoice_service.get_room(bot.db, channel.id) is not None
    assert owner.dms and "部屋を開けませんでした" in owner.dms[-1]["embed"].title


async def test_the_owner_is_told_when_no_panel_destination_is_available(bot):
    """投稿先がどこにも無いときも、部屋主に DM で知らせる（黙ってパネルの無い部屋にしない）。"""
    guild = build_guild()
    await enable(bot, panel_channel_id=None)
    guild.channels = [item for item in guild.channels if int(item.id) != PANEL_ID]
    guild._channels.pop(PANEL_ID, None)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    assert member.dms and "コントロールパネルを置けませんでした" in member.dms[0]["embed"].title


async def test_a_new_room_is_not_left_behind_when_no_panel_destination_is_available(bot):
    """ハブ入室からの新規作成で投稿先が無いときも、移動せず部屋を片付けて DM で案内する。

    `post_panel` は投稿先が無いときも部屋を返す（記録に失敗したときの `None` とは別の形態）。
    呼び出し側が `None` だけを見ると、操作できない部屋と記録が残る。
    """
    guild = build_guild(with_panel=False)
    await enable(bot, panel_channel_id=None)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    channel = guild.created[0]["channel"]
    assert member.moved == []  # 操作できない部屋へは移さない
    assert guild.get_channel(channel.id) is None  # 部屋は片付ける
    assert await tempvoice_service.get_room(bot.db, channel.id) is None
    assert await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID) is None
    assert member.dms and "部屋を作れませんでした" in member.dms[-1]["embed"].title


async def test_a_new_room_is_not_left_behind_when_posting_the_panel_fails(bot):
    """新規作成でパネルを送れないときも、移動せず部屋を片付ける（投稿先なしだけに頼らない）。"""
    guild = build_guild()
    guild._channels.pop(PANEL_ID, None)
    guild.channels = [item for item in guild.channels if int(item.id) != PANEL_ID]
    guild.add_channel(UnsendableTextChannel(PANEL_ID, "sendできない", guild))
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    channel = guild.created[0]["channel"]
    assert member.moved == []
    assert guild.get_channel(channel.id) is None
    assert await tempvoice_service.get_room(bot.db, channel.id) is None
    assert await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID) is None
    assert member.dms and "部屋を作れませんでした" in member.dms[-1]["embed"].title


async def test_entering_a_room_without_a_panel_posts_it_again(bot):
    """パネルを置けなかった部屋でも、入り直したときに置き直す（操作できない部屋のままにしない）。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = FakeVoiceChannel(VOICE_ID, "ゆうし の部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)
    place_in_hub(guild, owner)

    await temp_voice_cog(bot).handle_hub_join(owner)

    room = await tempvoice_service.get_room(bot.db, channel.id)
    assert room is not None and room.has_panel  # パネルを置き直した
    assert owner.moved == [channel]


async def test_the_panel_moves_to_a_channel_the_owner_can_see(bot):
    """投稿先がスタッフ専用でも、部屋主が見られるチャンネルにパネルを置く。"""
    guild = build_guild()
    guild.channels = [channel for channel in guild.channels if int(channel.id) != PANEL_ID]
    guild.add_channel(OwnerHiddenTextChannel(PANEL_ID, "スタッフ専用", guild))
    fallback = FakeTextChannel(556, "みんなの部屋", guild)
    guild.add_channel(fallback)
    guild.get_channel(CATEGORY_ID)._test_channels.append(fallback)
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    room = await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID)
    assert room is not None and room.control_channel_id == 556
    assert fallback.sent_messages  # 部屋主が見られるチャンネルに投稿した
    assert guild.get_channel(PANEL_ID).sent_messages == []


async def test_the_panel_falls_back_to_the_category_text_channel_when_posting_fails(bot):
    guild = build_guild()
    guild.add_channel(UnsendableTextChannel(PANEL_ID, "sendできない", guild))
    fallback = FakeTextChannel(556, "fallback", guild)
    guild.add_channel(fallback)
    guild.get_channel(CATEGORY_ID)._test_channels.append(fallback)
    await enable(bot)
    member = place_in_hub(guild, guild.add_member(FakeMember(guild, member_id=OWNER_ID)))

    await temp_voice_cog(bot).handle_hub_join(member)

    room = await tempvoice_service.get_room_by_owner(bot.db, GUILD, OWNER_ID)
    assert room is not None and room.control_channel_id == 556


async def make_unpaneled_room(bot, guild: FakeGuild):
    """パネルをまだ置いていない部屋（`post_panel` の失敗を注入するため）。"""
    guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    guild.add_channel(FakeVoiceChannel(VOICE_ID, "ゆうし の部屋", guild, guild.get_channel(CATEGORY_ID)))
    settings = await enable(bot)
    room = await tempvoice_service.add_room(bot.db, GUILD, VOICE_ID, OWNER_ID)
    return settings, room, guild.get_channel(PANEL_ID)


async def test_a_panel_whose_position_cannot_be_saved_is_deleted(bot, monkeypatch):
    """DB 更新に失敗したら、送ったパネルを消して孤児を残さない。"""
    guild = build_guild()
    settings, room, panel = await make_unpaneled_room(bot, guild)

    async def broken_update(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(tempvoice_service, "update_room", broken_update)
    result = await temp_voice_cog(bot).post_panel(guild, room, settings)

    assert len(panel.sent_messages) == 1
    assert panel.messages and all(message.deleted for message in panel.messages.values())
    assert result is None  # 位置を記録できていない（呼び出し側は部屋を作らない）


async def test_a_panel_is_deleted_when_the_room_record_is_gone(bot):
    """部屋の行が消えていて位置を記録できないときも、送ったパネルを残さない。"""
    guild = build_guild()
    settings, room, panel = await make_unpaneled_room(bot, guild)
    await tempvoice_service.remove_room(bot.db, VOICE_ID)

    result = await temp_voice_cog(bot).post_panel(guild, room, settings)

    assert len(panel.sent_messages) == 1
    assert all(message.deleted for message in panel.messages.values())
    assert result is None


async def test_a_panel_is_kept_when_the_save_landed_before_the_error(bot, monkeypatch):
    """書き込みが実は通っていたなら、記録済みのパネルを消さない（読み直して確かめる）。"""
    guild = build_guild()
    settings, room, panel = await make_unpaneled_room(bot, guild)
    real_update = tempvoice_service.update_room

    async def update_then_fail(*args, **kwargs):
        await real_update(*args, **kwargs)
        raise RuntimeError("connection lost after commit")

    monkeypatch.setattr(tempvoice_service, "update_room", update_then_fail)
    result = await temp_voice_cog(bot).post_panel(guild, room, settings)

    assert len(panel.sent_messages) == 1
    message = next(iter(panel.messages.values()))
    assert message.deleted is False
    assert result.has_panel is True
    assert result.control_message_id == message.id


async def test_a_panel_that_cannot_be_deleted_is_logged(bot, monkeypatch, caplog):
    """ロールバックの削除も失敗したときは、手で片付けられるように ID をログに残す。"""
    guild = build_guild()
    guild.channels = [channel for channel in guild.channels if int(channel.id) != PANEL_ID]
    guild.add_channel(UndeletableMessageTextChannel(PANEL_ID, "消せないパネル", guild))
    settings, room, panel = await make_unpaneled_room(bot, guild)

    async def broken_update(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(tempvoice_service, "update_room", broken_update)
    with caplog.at_level(logging.WARNING, logger="cogs.tempvoice"):
        result = await temp_voice_cog(bot).post_panel(guild, room, settings)

    assert len(panel.sent_messages) == 1
    assert all(message.deleted is False for message in panel.messages.values())
    assert result is None  # 消せなくても、位置を記録できていないことを伝える
    assert "手で削除してください" in caplog.text


async def test_a_tracked_room_cannot_be_saved_as_the_hub(bot):
    await tempvoice_service.add_room(bot.db, GUILD, VOICE_ID, OWNER_ID)
    with pytest.raises(ValueError):
        await tempvoice_service.save_settings(bot.db, GUILD, hub_channel_id=VOICE_ID)


async def test_a_form_from_before_the_deletion_cannot_restore_the_settings(bot):
    settings = await tempvoice_service.save_settings(bot.db, GUILD, hub_channel_id=HUB_ID, enabled=True)
    await tempvoice_service.delete_settings(bot.db, GUILD)
    after = await tempvoice_service.get_settings(bot.db, GUILD)
    assert after.configured is False
    assert after.version != settings.version  # 世代は削除した日時に進む

    # 削除前に開いた画面（空の版）からの保存は弾く。
    with pytest.raises(ValueError):
        await tempvoice_service.save_settings(bot.db, GUILD, hub_channel_id=HUB_ID, enabled=True, expect_updated_at="")
    # 削除後に開いた画面（削除の世代）からは保存できる。
    saved = await tempvoice_service.save_settings(
        bot.db, GUILD, hub_channel_id=HUB_ID, enabled=True, expect_updated_at=after.version
    )
    assert saved.configured is True


async def test_a_later_arrival_is_not_chosen_before_an_earlier_one(bot):
    """ギルド参加が古いだけの人より、部屋に先に入った人を部屋主にする。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    early = guild.add_member(FakeMember(guild, member_id=MEMBER_ID, joined_at=datetime.now(UTC)))
    late = guild.add_member(FakeMember(guild, member_id=702, joined_at=datetime.now(UTC) - timedelta(days=30)))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    cog = temp_voice_cog(bot)
    channel._test_members[:] = [early, late]
    # 先に入ったのは MEMBER_ID（ギルド参加は新しい）。
    cog.note_arrival(channel.id, early)
    cog.note_arrival(channel.id, late)

    await cog.handle_room_leave(owner, channel)

    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).owner_id == MEMBER_ID


async def test_registering_a_channel_for_another_owner_is_refused(bot):
    await tempvoice_service.add_room(bot.db, GUILD, VOICE_ID, OWNER_ID)
    with pytest.raises(ValueError):
        await tempvoice_service.add_room(bot.db, GUILD, VOICE_ID, MEMBER_ID)


async def test_slow_panel_actions_defer_before_touching_discord(bot):
    """権限の上書きなど時間のかかる操作は、先に応答を保留する（3 秒ルール対策）。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    interaction = panel_interaction(bot, guild, owner, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "lock")
    assert interaction.response.deferred is True


async def test_modal_buttons_do_not_defer_the_modal(bot):
    """Modal を開く操作は `send_modal` が最初の応答なので、保留しない。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    interaction = panel_interaction(bot, guild, owner, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "limit")
    assert interaction.response.deferred is False
    assert interaction.response.modals


async def test_leaving_a_room_forgets_the_arrival_order(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    cog = temp_voice_cog(bot)
    cog.note_arrival(channel.id, member)
    await cog.on_voice_state_update(member, SimpleNamespace(channel=channel), SimpleNamespace(channel=None))
    assert channel.id not in cog._arrivals or member.id not in cog._arrivals[channel.id]


def test_the_event_handlers_are_registered_as_cog_listeners(bot):
    """`@commands.Cog.listener()` が無いと discord.py がイベントを届けない（実機で全部動かない）。"""
    from cogs.tempvoice import TempVoice

    names = {name for name, _ in TempVoice.__cog_listeners__}
    assert {"on_voice_state_update", "on_ready", "on_interaction"} <= names


async def test_dispatching_a_voice_update_creates_a_room(bot):
    guild = build_guild()
    await enable(bot)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member._voice_channel = guild.get_channel(HUB_ID)
    bot.loop = asyncio.get_running_loop()  # 起動していない Bot でもイベントを配れるようにする
    bot.dispatch(
        "voice_state_update",
        member,
        SimpleNamespace(channel=None),
        SimpleNamespace(channel=guild.get_channel(HUB_ID)),
    )
    for _ in range(100):
        await asyncio.sleep(0.02)
        if guild.created:
            break
    assert len(guild.created) == 1


async def test_panel_actions_are_refused_for_other_members(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    stranger = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    interaction = panel_interaction(bot, guild, stranger, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "lock")
    embed = replies(interaction)[0]["embed"]
    assert "部屋主" in embed.description
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).locked is False


async def test_the_owner_can_lock_and_hide_the_room(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    cog = temp_voice_cog(bot)

    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "lock")
    updated = await tempvoice_service.get_room(bot.db, room.channel_id)
    assert updated.locked is True
    everyone_overwrite = _overwrite_for(channel, guild.default_role)
    assert everyone_overwrite.connect is False

    await cog.handle_panel_action(panel_interaction(bot, guild, owner, updated), "hide")
    updated = await tempvoice_service.get_room(bot.db, room.channel_id)
    assert updated.hidden is True
    assert _overwrite_for(channel, guild.default_role).view_channel is False
    # 部屋主は非表示でも入れるよう、個別の許可が付く（危険な権限は渡さない）。
    owner_overwrite = _overwrite_for(channel, SimpleNamespace(id=owner.id))
    assert owner_overwrite.view_channel is True and owner_overwrite.manage_channels is None

    await cog.handle_panel_action(panel_interaction(bot, guild, owner, updated), "lock")
    await cog.handle_panel_action(panel_interaction(bot, guild, owner, updated), "hide")
    updated = await tempvoice_service.get_room(bot.db, room.channel_id)
    assert (updated.locked, updated.hidden) == (False, False)
    assert _overwrite_for(channel, guild.default_role) is None


async def test_lock_is_refused_when_the_bot_cannot_manage_roles(bot):
    guild = build_guild(bot_permissions=discord.Permissions(manage_channels=True, move_members=True))
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    interaction = panel_interaction(bot, guild, owner, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "lock")
    assert "ロールの管理" in replies(interaction)[0]["embed"].description
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).locked is False


async def test_unlocking_a_hidden_room_does_not_keep_it_locked(bot):
    """非表示のままロックを解除したら接続は拒否しない（非表示だけが残る）。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    cog = temp_voice_cog(bot)

    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "hide")
    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "lock")
    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "lock")  # ロック解除

    updated = await tempvoice_service.get_room(bot.db, room.channel_id)
    assert (updated.locked, updated.hidden) == (False, True)
    everyone = channel.overwrites_for(guild.default_role)
    assert everyone.view_channel is False  # 非表示の間は見えない（＝参加もできない）
    assert everyone.connect is False

    # 表示に戻すと、元の権限（未設定）に戻って誰でも参加できる。
    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "hide")
    everyone = channel.overwrites_for(guild.default_role)
    assert everyone.view_channel is None and everyone.connect is None


async def test_lock_keeps_the_permissions_it_does_not_manage(bot):
    """ロック・非表示は「見る」「接続」だけを変え、ほかの権限は元のまま戻す。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    # 管理者が個別に「発言」を拒否していたとする。
    channel._test_overwrites[guild.default_role.id] = discord.PermissionOverwrite(speak=False)
    cog = temp_voice_cog(bot)

    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "lock")
    everyone = channel.overwrites_for(guild.default_role)
    assert everyone.connect is False and everyone.speak is False

    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "lock")
    everyone = channel.overwrites_for(guild.default_role)
    assert everyone.connect is None and everyone.speak is False  # 元の「発言」拒否は残す


async def test_a_room_can_be_transferred_while_locked(bot):
    """ロック中の譲渡でも、新しい部屋主に入れる許可が付き、前の部屋主の許可は戻る。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members[:] = [owner, member]
    owner._voice_channel = channel
    member._voice_channel = channel
    cog = temp_voice_cog(bot)

    await cog.handle_panel_action(panel_interaction(bot, guild, owner, room), "lock")
    interaction = panel_interaction(bot, guild, owner, room, data={"values": [str(MEMBER_ID)]})
    await cog.handle_panel_action(interaction, "transfer")

    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).owner_id == MEMBER_ID
    assert channel.overwrites_for(member).connect is True
    assert channel.overwrites_for(owner) == discord.PermissionOverwrite()  # 前の部屋主の許可は外れる


async def test_a_failed_restore_of_the_previous_owner_is_not_treated_as_success(bot):
    """前の部屋主の許可を戻せなかったら、成功扱いにせず警告する（ロック中でも入れる状態を残さない）。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    channel = DenySetPermissionsVoiceChannel(VOICE_ID, "部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    channel._test_members[:] = [member]
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)
    panel = guild.get_channel(PANEL_ID)
    message = await panel.send(embed=SimpleNamespace(), view=None)
    room = await tempvoice_service.update_room(
        bot.db,
        channel.id,
        locked=True,
        control_channel_id=PANEL_ID,
        control_message_id=message.id,
        saved_overwrites={
            "everyone": {"connect": True},
            "owner": {"view_channel": True},
            "owner_id": owner.id,
        },
    )
    channel.denied_target_id = owner.id  # 前の部屋主の許可だけ戻せない

    interaction = panel_interaction(bot, guild, member, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "claim")

    assert "付け替えられませんでした" in replies(interaction)[0]["embed"].title
    # 新しい部屋主の許可は付け、前の部屋主の許可が残ったことを黙って成功にしない。
    assert channel.overwrites_for(member).connect is True
    assert (await tempvoice_service.get_room(bot.db, channel.id)).owner_id == MEMBER_ID


async def test_a_setup_that_cannot_save_removes_the_hub_it_created(bot):
    """設定を保存できなかったら、この呼び出しで作ったハブ VC だけを片付ける。"""
    guild = build_guild()
    cog = temp_voice_cog(bot)
    created = await guild.create_voice_channel("➕ 部屋を作る", category=guild.get_channel(CATEGORY_ID))

    await cog.remove_unsaved_hub(guild, created)
    assert created.delete_calls == 1

    # 保存済みのハブ、もともとあった VC（None）は消さない。
    saved = await guild.create_voice_channel("➕ 保存済み", category=guild.get_channel(CATEGORY_ID))
    await tempvoice_service.save_settings(bot.db, GUILD, hub_channel_id=saved.id, enabled=True)
    await cog.remove_unsaved_hub(guild, saved)
    assert saved.delete_calls == 0
    existing = guild.get_channel(HUB_ID)
    await cog.remove_unsaved_hub(guild, None)
    assert existing.delete_calls == 0


async def test_a_hub_is_kept_when_saving_cannot_be_checked(bot, monkeypatch):
    """設定が保存できたか確かめられないときは、ハブ VC を消さない（保存済みかもしれない）。"""
    guild = build_guild()
    cog = temp_voice_cog(bot)
    created = await guild.create_voice_channel("➕ 部屋を作る", category=guild.get_channel(CATEGORY_ID))

    async def failing_settings(db, guild_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(tempvoice_service, "get_settings", failing_settings)
    await cog.remove_unsaved_hub(guild, created)  # 例外を投げない

    assert created.delete_calls == 0


async def test_setup_saves_no_category_when_it_is_omitted(bot):
    """`/tempvoice setup` でカテゴリを省略したら、ハブの現在のカテゴリに追従させる（明示保存しない）。"""
    guild = build_guild()
    cog = temp_voice_cog(bot)
    answered: list[dict] = []

    class Ctx:
        def __init__(self) -> None:
            self.guild = guild
            self.author = guild.add_member(FakeMember(guild, member_id=OWNER_ID, admin=True))
            self.channel = guild.get_channel(PANEL_ID)

        async def reply(self, **kwargs) -> None:
            answered.append(kwargs)

    await cog.setup(
        Ctx(),
        hub_channel=guild.get_channel(HUB_ID),
        category=None,
        panel_channel=guild.get_channel(PANEL_ID),
        name_template=None,
        user_limit=0,
        max_rooms=20,
    )

    settings = await tempvoice_service.get_settings(bot.db, GUILD)
    assert answered and "設置しました" in answered[0]["embed"].title
    assert settings.hub_channel_id == HUB_ID
    assert settings.category_id is None  # 省略時は保存しない（ハブの移動にも追従する）
    assert cog.resolve_category(guild, settings).id == CATEGORY_ID


async def test_a_pending_restore_is_retried_when_the_room_is_toggled(bot):
    """前の部屋主の許可を戻せなかったら控えに残し、次の権限操作で戻す。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    channel = DenySetPermissionsVoiceChannel(VOICE_ID, "部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    channel._test_members[:] = [member]
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)
    panel = guild.get_channel(PANEL_ID)
    message = await panel.send(embed=SimpleNamespace(), view=None)
    room = await tempvoice_service.update_room(
        bot.db,
        channel.id,
        locked=True,
        control_channel_id=PANEL_ID,
        control_message_id=message.id,
        saved_overwrites={"everyone": {"connect": True}, "owner": {"view_channel": True}, "owner_id": owner.id},
    )
    channel.denied_target_id = owner.id  # 前の部屋主の許可だけ戻せない
    cog = temp_voice_cog(bot)

    await cog.handle_panel_action(panel_interaction(bot, guild, member, room), "claim")

    updated = await tempvoice_service.get_room(bot.db, channel.id)
    assert updated.owner_id == MEMBER_ID
    assert updated.saved_overwrites.get("pending_restore")  # 未処理の控えを残す

    channel.denied_target_id = None  # 今度は戻せる（ロック解除の権限操作で再試行する）
    await cog.handle_panel_action(panel_interaction(bot, guild, member, updated), "lock")

    cleared = await tempvoice_service.get_room(bot.db, channel.id)
    assert "pending_restore" not in (cleared.saved_overwrites or {})
    assert channel.overwrites_for(owner) != discord.PermissionOverwrite()  # 元の値へ戻した


async def test_returning_to_a_former_owner_does_not_keep_the_temporary_grant(bot):
    """過去の部屋主を譲り先にしても、ロック中の一時許可を「元の値」として控えない。

    A → B の譲渡で A の許可を戻せなかった（`pending_restore` に残っている）あと、
    B → A と譲り直すと、A に残っている一時許可（ロック中に付けた view/connect/speak）を
    そのまま控えてしまい、解除しても許可が残る。控えの元の値を使うことを確かめる。
    """
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    channel = DenySetPermissionsVoiceChannel(VOICE_ID, "部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id)
    original = {"view_channel": None, "connect": None, "speak": None}
    await tempvoice_service.update_room(
        bot.db,
        channel.id,
        locked=True,
        saved_overwrites={
            "everyone": {"view_channel": None, "connect": None},
            "owner": dict(original),
            "owner_id": owner.id,
        },
    )
    # ロック中なので、部屋主 A には一時許可が付いている。
    channel._test_overwrites[owner.id] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
    cog = temp_voice_cog(bot)

    # A → B（A の許可だけ戻せないので、控えに残る）
    channel.denied_target_id = owner.id
    await tempvoice_service.claim_owner(bot.db, channel.id, member.id, expected_owner_id=owner.id)
    room = await tempvoice_service.get_room(bot.db, channel.id)
    assert await cog.sync_owner_overwrites(guild, room, previous_owner_id=owner.id, channel=channel) is None
    assert channel.overwrites_for(owner) == discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)

    # B → A（A の一時許可はまだ残っている）
    channel.denied_target_id = None
    await tempvoice_service.claim_owner(bot.db, channel.id, owner.id, expected_owner_id=member.id)
    room = await tempvoice_service.get_room(bot.db, channel.id)
    synced = await cog.sync_owner_overwrites(guild, room, previous_owner_id=member.id, channel=channel)

    assert synced is not None
    assert synced.saved_overwrites["owner"] == original  # 一時許可を元の値と取り違えない
    assert "pending_restore" not in synced.saved_overwrites  # A の控えは room.owner に移した

    # 解除すると、A の一時許可はカテゴリの設定に戻る（付け直さない）。
    await cog.apply_overwrites(
        guild, channel, owner_id=owner.id, locked=False, hidden=False, saved=synced.saved_overwrites
    )
    assert channel.overwrites_for(owner) == discord.PermissionOverwrite()


async def test_a_modal_submit_after_the_room_was_deleted_is_reported(bot, monkeypatch):
    """編集の直後に一括削除されたら、成功を返さず「部屋は終了」と伝える。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    cog = temp_voice_cog(bot)

    async def missing_room(*args, **kwargs):
        return None

    monkeypatch.setattr(tempvoice_service, "update_room", missing_room)

    renamed = panel_interaction(bot, guild, owner, room)
    await cog.handle_rename_submit(renamed, "新しい名前")
    assert "この部屋は終了しました" in replies(renamed)[-1]["embed"].title

    limited = panel_interaction(bot, guild, owner, room)
    await cog.handle_limit_submit(limited, "5")
    assert "この部屋は終了しました" in replies(limited)[-1]["embed"].title


async def test_a_manager_can_operate_the_panel(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=MEMBER_ID, admin=True))
    await temp_voice_cog(bot).handle_panel_action(panel_interaction(bot, guild, manager, room), "lock")
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).locked is True


async def test_the_limit_modal_changes_the_channel_user_limit(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    interaction = panel_interaction(bot, guild, owner, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "limit")
    assert interaction.response.modals and interaction.response.modals[0].custom_id == "tempvoice:modal:limit"

    await temp_voice_cog(bot).handle_limit_submit(interaction, "5")
    assert channel.edits[-1]["user_limit"] == 5
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).user_limit == 5

    second = panel_interaction(bot, guild, owner, room)
    await temp_voice_cog(bot).handle_limit_submit(second, "100")
    assert "人数制限" in replies(second)[-1]["embed"].description


async def test_the_rename_modal_sanitizes_the_name(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    interaction = panel_interaction(bot, guild, owner, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "rename")
    assert interaction.response.modals[0].custom_id == "tempvoice:modal:rename"

    await temp_voice_cog(bot).handle_rename_submit(interaction, "@everyone ようこそ\n部屋")
    assert channel.edits[-1]["name"] == "everyone ようこそ 部屋"
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).name == "everyone ようこそ 部屋"


async def test_the_modal_submit_from_the_old_owner_after_a_transfer_is_refused(bot):
    """提出を待つ間に譲渡が終わっていたら、前の部屋主の変更は通さない（部屋ロックの中で確かめる）。"""
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members[:] = [owner, member]
    cog = temp_voice_cog(bot)
    await cog.handle_panel_action(
        panel_interaction(bot, guild, owner, room, data={"values": [str(MEMBER_ID)]}), "transfer"
    )

    submit = panel_interaction(bot, guild, owner, room)
    await cog.handle_rename_submit(submit, "前の部屋主がつけた名前")

    assert channel.edits == []
    assert "操作できません" in replies(submit)[0]["embed"].title
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).name != "前の部屋主がつけた名前"


async def test_the_modal_submit_is_handled_through_on_interaction(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    panel = guild.get_channel(PANEL_ID)
    interaction = make_interaction(
        bot,
        guild,
        owner,
        message=panel.messages[room.control_message_id],
        data={
            "custom_id": "tempvoice:modal:limit",
            "components": [
                {"type": 18, "component": {"type": 4, "custom_id": "tempvoice:modal:limit_value", "value": "3"}}
            ],
        },
        kind=discord.InteractionType.modal_submit,
    )
    await temp_voice_cog(bot).on_interaction(interaction)
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).user_limit == 3


async def test_a_member_can_claim_a_room_whose_owner_left(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members[:] = [member]
    interaction = panel_interaction(bot, guild, member, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "claim")
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).owner_id == MEMBER_ID
    assert "部屋主になりました" in replies(interaction)[0]["embed"].title


async def test_claim_is_refused_while_the_owner_is_present(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    guild.get_channel(room.channel_id)._test_members[:] = [owner, member]
    interaction = panel_interaction(bot, guild, member, room)
    await temp_voice_cog(bot).handle_panel_action(interaction, "claim")
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).owner_id == OWNER_ID


async def test_transfer_and_kick_use_the_select_values(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    channel = guild.get_channel(room.channel_id)
    channel._test_members[:] = [owner, member]
    owner._voice_channel = channel
    member._voice_channel = channel

    # 部屋にいない人へは譲れない。
    interaction = panel_interaction(bot, guild, owner, room, data={"values": ["999"]})
    await temp_voice_cog(bot).handle_panel_action(interaction, "transfer")
    assert "この部屋にいる人" in replies(interaction)[0]["embed"].description

    interaction = panel_interaction(bot, guild, owner, room, data={"values": [str(MEMBER_ID)]})
    await temp_voice_cog(bot).handle_panel_action(interaction, "transfer")
    assert (await tempvoice_service.get_room(bot.db, room.channel_id)).owner_id == MEMBER_ID

    # 部屋主はキックできない。
    interaction = panel_interaction(bot, guild, member, room, data={"values": [str(MEMBER_ID)]})
    await temp_voice_cog(bot).handle_panel_action(interaction, "kick")
    assert "部屋主は部屋から出せません" in replies(interaction)[0]["embed"].description

    interaction = panel_interaction(bot, guild, member, room, data={"values": [str(OWNER_ID)]})
    await temp_voice_cog(bot).handle_panel_action(interaction, "kick")
    assert owner.moved == [None]
    assert "部屋から出しました" in replies(interaction)[0]["embed"].title


async def test_kicking_someone_outside_the_room_is_refused(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    outsider = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    room = await make_room(bot, guild, owner)
    interaction = panel_interaction(bot, guild, owner, room, data={"values": [str(MEMBER_ID)]})
    await temp_voice_cog(bot).handle_panel_action(interaction, "kick")
    assert outsider.moved == []
    assert "この部屋にいません" in replies(interaction)[0]["embed"].description


async def test_a_stale_panel_is_reported(bot):
    guild = build_guild()
    await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    interaction = panel_interaction(bot, guild, owner, room)
    await tempvoice_service.remove_room(bot.db, room.channel_id)
    await temp_voice_cog(bot).handle_panel_action(interaction, "lock")
    assert "この部屋は終了しました" in replies(interaction)[0]["embed"].title


# --------------------------------------------------------------------------- #
# 設定の削除・監査ログ
# --------------------------------------------------------------------------- #
async def save_confirmation(bot, actor_id: int, *, version: str, message_id: int = 7000) -> FakeMessage:
    """`/tempvoice delete` の確認メッセージ（`view_states`）を用意する。"""
    message = FakeMessage(message_id)
    await view_state.save(
        bot.db,
        message_id=message.id,
        guild_id=GUILD,
        kind="tempvoice:delete",
        payload={"actor_id": actor_id, "version": version},
    )
    return message


async def test_delete_removes_the_rooms_and_the_settings(bot):
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    first = await make_room(bot, guild, owner, channel_id=4444)
    member = guild.add_member(FakeMember(guild, member_id=MEMBER_ID))
    second = await make_room(bot, guild, member, channel_id=5555)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    await temp_voice_cog(bot).handle_delete_confirmation(interaction, confirm=True)

    assert guild.get_channel(first.channel_id) is None
    assert guild.get_channel(second.channel_id) is None
    assert await tempvoice_service.list_rooms(bot.db, GUILD) == []
    assert await tempvoice_service.has_settings(bot.db, GUILD) is False
    assert "削除しました" in replies(interaction)[0]["embed"].title
    assert await view_state.get(bot.db, message.id) is None  # 1 回だけ


async def test_delete_keeps_the_record_when_a_room_cannot_be_deleted(bot):
    """消せなかった部屋の記録は残す（再試行できるように。キャッシュに無いだけで消さない）。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = UndeletableVoiceChannel(VOICE_ID, "消せない部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, channel.id, owner.id, control_channel_id=PANEL_ID)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)

    await temp_voice_cog(bot).handle_delete_confirmation(interaction, confirm=True)

    assert channel.delete_calls == 1
    assert "一部の部屋を削除できませんでした" in replies(interaction)[0]["embed"].title
    assert await tempvoice_service.get_room(bot.db, channel.id) is not None


async def test_delete_keeps_the_record_when_the_channel_cannot_be_fetched(bot):
    """キャッシュに無くても、取得できないだけなら実在するかもしれないので記録を残す。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    guild.forget_channel(guild.get_channel(room.channel_id))
    guild.fetch_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)

    await temp_voice_cog(bot).handle_delete_confirmation(interaction, confirm=True)

    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


async def test_delete_twice_at_once_deletes_only_once(bot):
    """同じ確認を続けて押されても、削除は 1 回だけ進む（状態の取得で 1 人だけ勝つ）。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    cog = temp_voice_cog(bot)
    first = make_interaction(bot, guild, manager, message=message)
    second = make_interaction(bot, guild, manager, message=message)

    await asyncio.gather(
        cog.handle_delete_confirmation(first, confirm=True),
        cog.handle_delete_confirmation(second, confirm=True),
    )

    titles = [replies(item)[0]["embed"].title for item in (first, second) if replies(item)]
    assert any("削除しました" in title for title in titles)
    assert any("使えません" in title for title in titles)
    assert await tempvoice_service.has_settings(bot.db, GUILD) is False


async def test_settings_saved_during_the_deletion_are_kept(bot):
    """削除の途中で保存された設定は消さない（部屋だけ片付ける）。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    cog = temp_voice_cog(bot)
    real_lookup = cog.lookup_voice_channel
    calls = {"n": 0}

    async def changing_lookup(guild_arg, channel_id):
        calls["n"] += 1
        if calls["n"] == 1:  # 削除の途中で、別の管理者が設定を保存した
            await enable(bot, max_rooms=5)
        return await real_lookup(guild_arg, channel_id)

    cog.lookup_voice_channel = changing_lookup  # type: ignore[method-assign]

    await cog.handle_delete_confirmation(interaction, confirm=True)

    assert guild.get_channel(room.channel_id) is None  # 部屋は片付ける
    assert await tempvoice_service.has_settings(bot.db, GUILD) is True  # 設定は残す
    assert "設定は残しました" in replies(interaction)[0]["embed"].title


async def test_a_fresh_settings_saved_during_a_delete_retry_are_kept(bot):
    """前回の削除で設定だけ消えた再試行でも、片付け中に保存された設定は消さない。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    # 前回の削除で設定だけ消えた（部屋は残っている）状態。
    await tempvoice_service.delete_settings(bot.db, GUILD)
    deleted = await tempvoice_service.get_settings(bot.db, GUILD)
    message = await save_confirmation(bot, manager.id, version=deleted.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    cog = temp_voice_cog(bot)
    real_lookup = cog.lookup_voice_channel
    calls = {"n": 0}

    async def changing_lookup(guild_arg, channel_id):
        calls["n"] += 1
        if calls["n"] == 1:  # 再試行の片付け中に、別の管理者が設定を保存した
            await enable(bot, max_rooms=5)
        return await real_lookup(guild_arg, channel_id)

    cog.lookup_voice_channel = changing_lookup  # type: ignore[method-assign]
    assert settings.version != ""

    await cog.handle_delete_confirmation(interaction, confirm=True)

    assert guild.get_channel(room.channel_id) is None  # 部屋は片付ける
    assert await tempvoice_service.has_settings(bot.db, GUILD) is True  # 新しい設定は残す
    assert "設定は残しました" in replies(interaction)[0]["embed"].title


async def test_the_settings_warning_still_lists_the_rooms_that_cannot_be_deleted(bot):
    """設定を残した警告でも、削除できなかった部屋の一覧を隠さない。"""
    guild = build_guild()
    settings = await enable(bot)
    guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = UndeletableVoiceChannel(VOICE_ID, "残る部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, VOICE_ID, OWNER_ID, name="残る部屋")
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    cog = temp_voice_cog(bot)
    real_lookup = cog.lookup_voice_channel
    calls = {"n": 0}

    async def changing_lookup(guild_arg, channel_id):
        calls["n"] += 1
        if calls["n"] == 1:
            await enable(bot, max_rooms=5)
        return await real_lookup(guild_arg, channel_id)

    cog.lookup_voice_channel = changing_lookup  # type: ignore[method-assign]

    await cog.handle_delete_confirmation(interaction, confirm=True)

    embed = replies(interaction)[0]["embed"]
    assert "設定は残しました" in embed.title
    assert "残る部屋" in embed.description  # 削除できなかった部屋も同じ応答に出す


async def test_the_warning_says_so_when_no_room_could_be_cleaned(bot):
    """1 室も削除できなかったときは、見出しで「片付けた」と言わない。"""
    guild = build_guild()
    settings = await enable(bot)
    guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    channel = UndeletableVoiceChannel(VOICE_ID, "残る部屋", guild, guild.get_channel(CATEGORY_ID))
    guild.add_channel(channel)
    await tempvoice_service.add_room(bot.db, GUILD, VOICE_ID, OWNER_ID, name="残る部屋")
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    cog = temp_voice_cog(bot)
    real_lookup = cog.lookup_voice_channel
    calls = {"n": 0}

    async def changing_lookup(guild_arg, channel_id):
        calls["n"] += 1
        if calls["n"] == 1:
            await enable(bot, max_rooms=5)
        return await real_lookup(guild_arg, channel_id)

    cog.lookup_voice_channel = changing_lookup  # type: ignore[method-assign]

    await cog.handle_delete_confirmation(interaction, confirm=True)

    embed = replies(interaction)[0]["embed"]
    assert "片付けられませんでした" in embed.title
    assert "残る部屋" in embed.description


async def test_deletion_stops_when_the_settings_change_before_the_stop(bot, monkeypatch):
    """確認のあと停止する前に別の人が保存したら、新しい設定を止めず部屋も片付けない。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    real_set_enabled = tempvoice_service.set_enabled
    saved = {"done": False}

    async def save_then_stop(*args, **kwargs):
        if not saved["done"]:
            saved["done"] = True
            await enable(bot, max_rooms=8)  # 確認のあと、停止する前に別の管理者が保存した
        return await real_set_enabled(*args, **kwargs)

    monkeypatch.setattr(tempvoice_service, "set_enabled", save_then_stop)

    await temp_voice_cog(bot).handle_delete_confirmation(interaction, confirm=True)

    latest = await tempvoice_service.get_settings(bot.db, GUILD)
    assert latest.enabled is True  # 新しい設定は止めない
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None  # 部屋も片付けない
    assert "設定が変わった" in replies(interaction)[0]["embed"].title


async def test_settings_saved_right_after_the_stop_are_kept(bot, monkeypatch):
    """停止した直後（世代を確かめる前）に保存された設定も消さない。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    real_set_enabled = tempvoice_service.set_enabled

    async def stop_then_save(*args, **kwargs):
        stopped = await real_set_enabled(*args, **kwargs)
        await enable(bot, max_rooms=7)  # 停止した直後に、別の管理者が保存した
        return stopped

    monkeypatch.setattr(tempvoice_service, "set_enabled", stop_then_save)

    await temp_voice_cog(bot).handle_delete_confirmation(interaction, confirm=True)

    assert await tempvoice_service.has_settings(bot.db, GUILD) is True
    assert "設定は残しました" in replies(interaction)[0]["embed"].title


async def test_settings_saved_after_the_final_check_are_kept(bot, monkeypatch):
    """世代を確かめたあと、削除する直前に保存された設定も消さない（世代を条件に消す）。"""
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, manager, message=message)
    real_delete = tempvoice_service.delete_settings

    async def save_then_delete(db, guild_id, **kwargs):
        await enable(bot, max_rooms=9)  # 世代を確かめた直後に、別の管理者が保存した
        return await real_delete(db, guild_id, **kwargs)

    monkeypatch.setattr(tempvoice_service, "delete_settings", save_then_delete)

    await temp_voice_cog(bot).handle_delete_confirmation(interaction, confirm=True)

    assert await tempvoice_service.has_settings(bot.db, GUILD) is True
    assert "設定は残しました" in replies(interaction)[0]["embed"].title


async def test_delete_is_refused_for_members_without_manage_channels(bot):
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    message = await save_confirmation(bot, owner.id, version=settings.version)
    interaction = make_interaction(bot, guild, owner, message=message)
    await temp_voice_cog(bot).handle_delete_confirmation(interaction, confirm=True)
    assert "権限" in replies(interaction)[0]["embed"].description
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is not None


async def test_a_stale_or_foreign_confirmation_cannot_delete_rooms(bot):
    guild = build_guild()
    settings = await enable(bot)
    owner = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    room = await make_room(bot, guild, owner)
    manager = guild.add_member(FakeMember(guild, member_id=703, admin=True))
    stranger = guild.add_member(FakeMember(guild, member_id=704, admin=True))
    cog = temp_voice_cog(bot)

    # 別の人が押しても消せない。
    message = await save_confirmation(bot, manager.id, version=settings.version)
    interaction = make_interaction(bot, guild, stranger, message=message)
    await cog.handle_delete_confirmation(interaction, confirm=True)
    assert "この確認は使えません" in replies(interaction)[0]["embed"].title

    # 設定が変わったあとの古い確認でも消せない。
    message = await save_confirmation(bot, manager.id, version="2000-01-01T00:00:00+00:00", message_id=7001)
    interaction = make_interaction(bot, guild, manager, message=message)
    await cog.handle_delete_confirmation(interaction, confirm=True)
    assert "この確認は使えません" in replies(interaction)[0]["embed"].title

    # 1 回使った確認は、もう一度押しても何も起きない。
    message = await save_confirmation(bot, manager.id, version=settings.version, message_id=7002)
    await cog.handle_delete_confirmation(make_interaction(bot, guild, manager, message=message), confirm=True)
    interaction = make_interaction(bot, guild, manager, message=message)
    await cog.handle_delete_confirmation(interaction, confirm=True)
    assert "この確認は使えません" in replies(interaction)[0]["embed"].title
    assert await tempvoice_service.get_room(bot.db, room.channel_id) is None


async def test_events_are_written_to_the_audit_log_when_it_is_on(bot):
    guild = build_guild()
    await audit_service.save_config(bot.db, GUILD, enabled=True, log_channel_id=556)
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    await temp_voice_cog(bot).record(guild, "tempvoice_create", actor=member, detail={"channel_id": 123})
    async with bot.db.read() as conn:
        cursor = await conn.execute("SELECT event_type, target_id FROM audit_log_events WHERE guild_id = ?", (GUILD,))
        rows = await cursor.fetchall()
        await cursor.close()
    assert [(row["event_type"], row["target_id"]) for row in rows] == [("tempvoice_create", 123)]


async def test_events_are_not_written_when_the_audit_log_is_off(bot):
    guild = build_guild()
    member = guild.add_member(FakeMember(guild, member_id=OWNER_ID))
    await temp_voice_cog(bot).record(guild, "tempvoice_create", actor=member, detail={"channel_id": 123})
    async with bot.db.read() as conn:
        cursor = await conn.execute("SELECT COUNT(*) AS total FROM audit_log_events")
        row = await cursor.fetchone()
        await cursor.close()
    assert int(row["total"]) == 0


class ExplosiveTextView(FakeTextChannel):
    """`.members` を読むと失敗するテキストチャンネル（重い列挙をしていないことの確認用）。"""

    __slots__ = ()

    @property
    def members(self):
        raise AssertionError("テキストチャンネルの members（見られる人全員）を読んではいけません")


def test_snapshot_does_not_enumerate_text_channel_members():
    guild = build_guild(with_panel=False)
    guild.add_channel(ExplosiveTextView(PANEL_ID, "general", guild))
    snapshot = guild_validation_snapshot(guild)
    assert all(item["voice_members"] == [] for item in snapshot["channels"] if item["type"] == "text")


def test_snapshot_payload_can_exclude_temporary_rooms():
    guild = build_guild()
    payload = snapshot_payload(guild, exclude_channel_ids={HUB_ID})
    ids = {item["id"] for item in payload["channels"]}
    assert HUB_ID not in ids
    assert PANEL_ID in ids and CATEGORY_ID in ids


def test_the_snapshot_reports_a_channel_the_bot_cannot_view():
    """`view_channel` を拒否されていれば、送信ビットが立っていても投稿できない（`bot_can_send` は False）。"""
    guild = build_guild()
    channel = guild.get_channel(PANEL_ID)

    class HiddenChannel(FakeTextChannel):
        def permissions_for(self, _obj) -> discord.Permissions:  # type: ignore[override]
            return discord.Permissions(view_channel=False, send_messages=True, embed_links=True)

    guild.channels = [item for item in guild.channels if int(item.id) != PANEL_ID]
    guild._channels.pop(PANEL_ID, None)
    guild.add_channel(HiddenChannel(PANEL_ID, "見えない", guild))
    entry = next(item for item in guild_validation_snapshot(guild)["channels"] if item["id"] == PANEL_ID)

    assert channel is not None
    assert entry["bot_can_send"] is False


def test_the_snapshot_reports_a_channel_where_webhooks_cannot_be_managed():
    """チャンネルの上書きで `manage_webhooks` を拒否されていれば、そのチャンネルを報せる。

    Webhook の自動削除はチャンネルごとの実効権限で決まる（ギルドの権限だけでは足りない）。
    """
    guild = build_guild()

    class NoWebhookChannel(FakeTextChannel):
        def permissions_for(self, _obj) -> discord.Permissions:  # type: ignore[override]
            return discord.Permissions(view_channel=True, send_messages=True, embed_links=True, manage_webhooks=False)

    guild.channels = [item for item in guild.channels if int(item.id) != PANEL_ID]
    guild._channels.pop(PANEL_ID, None)
    guild.add_channel(NoWebhookChannel(PANEL_ID, "webhook 不可", guild))
    entry = next(item for item in guild_validation_snapshot(guild)["channels"] if item["id"] == PANEL_ID)

    assert entry["bot_can_send"] is True
    assert entry["bot_can_manage_webhooks"] is False


def test_the_snapshot_carries_a_threads_parent_channel():
    """スレッドの親チャンネルを渡す（監視除外を親で照合できるように）。"""

    class ParentThread(FakeTextChannel):
        parent_id = 4242

    guild = build_guild()
    guild.channels = [item for item in guild.channels if int(item.id) != PANEL_ID]
    guild._channels.pop(PANEL_ID, None)
    guild.add_channel(ParentThread(PANEL_ID, "thread", guild))
    entry = next(item for item in guild_validation_snapshot(guild)["channels"] if item["id"] == PANEL_ID)

    assert entry["parent_id"] == 4242


async def test_tempvoice_room_ids_returns_the_tracked_rooms(bot):
    await tempvoice_service.add_room(bot.db, GUILD, VOICE_ID, OWNER_ID)
    assert await tempvoice_room_ids(bot.db, GUILD) == {VOICE_ID}


async def test_the_panel_view_is_persistent_and_named_as_documented(bot):
    cog = temp_voice_cog(bot)
    views = [view for view in bot.persistent_views if type(view).__name__ == "TempVoicePanelView"]
    assert views and views[0].timeout is None
    ids = {child.custom_id for child in views[0].children if getattr(child, "custom_id", None)}
    assert ids == {
        "tempvoice:panel:lock",
        "tempvoice:panel:hide",
        "tempvoice:panel:limit",
        "tempvoice:panel:rename",
        "tempvoice:panel:claim",
        "tempvoice:panel:transfer",
        "tempvoice:panel:kick",
    }
    assert cog is not None


def test_slash_tempvoice_guide_is_registered_as_the_fallback(bot):
    group = bot.get_command("tempvoice")
    assert group is not None
    assert group.invoke_without_command is True
    assert group.fallback == "guide"


# --------------------------------------------------------------------------- #
# Web
# --------------------------------------------------------------------------- #
def _channel(channel_id: int, name: str, kind: str = "text", **extra):
    values = {
        "id": channel_id,
        "name": name,
        "type": kind,
        "private": False,
        "nsfw": False,
        "restricted": False,
        # Bot が投稿できるか（投稿先の検証は、このキーが True のときだけ通す）。
        "bot_can_send": True,
    }
    values.update(extra)
    return values


SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "bot_permissions": (1 << 4) | (1 << 24) | (1 << 11),
            "channels": [
                _channel(PANEL_ID, "general"),
                _channel(556, "mod-log", private=True),
                _channel(HUB_ID, "➕ 部屋を作る", "voice"),
                _channel(CATEGORY_ID, "ボイス", "category"),
                _channel(
                    VOICE_ID,
                    "ゆうし の部屋",
                    "voice",
                    voice_members=[{"id": OWNER_ID, "name": "ゆうし"}],
                ),
            ],
            "roles": [
                {
                    "id": 77,
                    "name": "@everyone",
                    "position": 0,
                    "permissions": 0,
                    "managed": False,
                    "is_default": True,
                    "channel_overwrites": {},
                }
            ],
        },
        {
            "id": MANAGE_GUILD_ONLY,
            "name": "管理権限",
            "bot_top_role_position": 50,
            "bot_permissions": (1 << 4) | (1 << 24),
            "channels": [_channel(PANEL_ID, "general"), _channel(HUB_ID, "hub", "voice")],
            "roles": [],
        },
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


def _app(path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _redirect_error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


def _form(csrf: str, **overrides) -> dict:
    values = {
        "csrf": csrf,
        "enabled": "1",
        "hub_channel_id": str(HUB_ID),
        "category_id": str(CATEGORY_ID),
        "panel_channel_id": str(PANEL_ID),
        "name_template": "{user} の部屋",
        "default_user_limit": "0",
        "max_rooms": "20",
        "delete_when_empty": "1",
        "cleanup_on_startup": "1",
        "version": "",
    }
    values.update(overrides)
    return values


async def _seed_settings(path, **overrides) -> tempvoice_service.TempVoiceSettings:
    database = Database(str(path))
    await database.connect()
    try:
        return await tempvoice_service.save_settings(database, GUILD, **overrides)
    finally:
        await database.close()


async def _delete_and_version(path) -> str:
    database = Database(str(path))
    await database.connect()
    try:
        await tempvoice_service.delete_settings(database, GUILD)
        return (await tempvoice_service.get_settings(database, GUILD)).version
    finally:
        await database.close()


async def _settings(path) -> tempvoice_service.TempVoiceSettings:
    database = Database(path)
    await database.connect()
    try:
        return await tempvoice_service.get_settings(database, GUILD)
    finally:
        await database.close()


async def _seed_room(path) -> None:
    database = Database(path)
    await database.connect()
    try:
        await tempvoice_service.add_room(database, GUILD, VOICE_ID, OWNER_ID, name="ゆうし の部屋")
    finally:
        await database.close()


async def _seed_room_for(path, guild_id: int, name: str) -> None:
    database = Database(path)
    await database.connect()
    try:
        await tempvoice_service.add_room(database, guild_id, VOICE_ID, OWNER_ID, name=name)
    finally:
        await database.close()


def test_tempvoice_page_renders_settings_and_active_rooms(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/tempvoice")
        assert page.status_code == 200
        assert "自動ボイスチャンネル" in page.text
        assert "➕ 部屋を作る" in page.text
        assert "🧩 機能設定" in page.text


def test_tempvoice_page_lists_the_active_room_with_the_owner(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_room(seeded))
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/tempvoice").text
        assert "ゆうし の部屋" in page
        assert "ゆうし" in page
        assert "🟢 公開" in page


def test_tempvoice_page_renders_without_the_bot(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/tempvoice")
        assert page.status_code == 200
        assert "Bot がこのサーバーに参加していない" in page.text


def test_tempvoice_page_keeps_a_saved_channel_that_is_not_in_the_list(seeded, snapshot):  # noqa: F811
    """一覧にない保存済みのカテゴリが、別の候補に勝手に切り替わらない（送信で消えない）。"""
    version = asyncio.run(_seed_settings(seeded, hub_channel_id=HUB_ID, category_id=9999, enabled=True)).version
    assert version is not None
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/tempvoice").text
        assert 'value="9999" selected' in page


def test_tempvoice_page_requires_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/tempvoice").status_code == 403


def test_tempvoice_save_stores_the_settings_and_records_an_audit_log(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], name_template="{user}の部屋", default_user_limit="4", max_rooms="8"),
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert response.headers["location"].endswith("?saved=1")
    settings = asyncio.run(_settings(seeded))
    assert settings.enabled is True
    assert settings.hub_channel_id == HUB_ID
    assert settings.default_user_limit == 4
    assert settings.max_rooms == 8
    assert settings.name_template == "{user}の部屋"
    # Web の監査ログも設定と同じ保存で残る（誰が何を変えたかを追える）。
    rows = asyncio.run(_audit_rows(seeded))
    assert any(row["action"] == "tempvoice.update" for row in rows)


async def _audit_rows(path) -> list[dict]:
    database = Database(str(path))
    await database.connect()
    try:
        async with database.read() as conn:
            cursor = await conn.execute("SELECT guild_id, actor, action, detail FROM dashboard_audit_logs ORDER BY id")
            rows = await cursor.fetchall()
            await cursor.close()
    finally:
        await database.close()
    return [dict(row) for row in rows]


def test_tempvoice_save_requires_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(f"/guilds/{GUILD}/tempvoice", data=_form("wrong"), follow_redirects=False)
        assert response.status_code == 403


def test_tempvoice_save_rejects_a_hub_that_is_not_a_voice_channel(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], hub_channel_id=str(PANEL_ID)),
            follow_redirects=False,
        )
        assert "ボイスチャンネル" in _redirect_error(response)


def test_tempvoice_save_rejects_a_category_that_is_not_a_category(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], category_id=str(HUB_ID)),
            follow_redirects=False,
        )
        assert "カテゴリ" in _redirect_error(response)


def test_tempvoice_save_rejects_a_stale_version(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/tempvoice", data=_form(me["csrf"]), follow_redirects=False)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], max_rooms="30", version="2000-01-01T00:00:00+00:00"),
            follow_redirects=False,
        )
        assert "他の操作" in _redirect_error(response)


def test_tempvoice_save_requires_manage_channels(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/tempvoice",
            data=_form(me["csrf"], hub_channel_id=str(HUB_ID)),
            follow_redirects=False,
        )
        assert "チャンネルを管理" in _redirect_error(response)


def test_tempvoice_save_rejects_a_temporary_room_as_the_hub(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_room(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], hub_channel_id=str(VOICE_ID)),
            follow_redirects=False,
        )
        assert "自動で作られた部屋" in _redirect_error(response)


def test_tempvoice_save_can_turn_the_feature_off_after_the_hub_was_deleted(seeded, snapshot):  # noqa: F811
    """保存済みのハブが消えていても、OFF にする保存はできる（停止だけのために選び直させない）。"""
    version = asyncio.run(_seed_settings(seeded, hub_channel_id=HUB_ID, enabled=True)).version
    bot_bridge.set_snapshot(
        {
            **SNAPSHOT,
            "guilds": [
                {
                    **SNAPSHOT["guilds"][0],
                    "channels": [c for c in SNAPSHOT["guilds"][0]["channels"] if c["id"] != HUB_ID],
                },
                SNAPSHOT["guilds"][1],
            ],
        }
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(
                me["csrf"],
                enabled="",
                hub_channel_id=str(HUB_ID),
                panel_channel_id=str(PANEL_ID),
                version=version,
            ),
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert response.headers["location"].endswith("?saved=1")
    assert asyncio.run(_settings(seeded)).enabled is False


def test_tempvoice_save_rejects_a_form_from_before_the_deletion(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_settings(seeded, hub_channel_id=HUB_ID, enabled=True))
    deleted_version = asyncio.run(_delete_and_version(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        stale = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], version=""),
            follow_redirects=False,
        )
        assert "再読み込み" in _redirect_error(stale)
        fresh = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], version=deleted_version),
            follow_redirects=False,
        )
        assert fresh.headers["location"].endswith("?saved=1")


def test_tempvoice_page_does_not_offer_a_temporary_room_as_the_hub(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_room(seeded))
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/tempvoice").text
        assert f'<option value="{VOICE_ID}"' not in page


def test_tempvoice_page_hides_the_room_list_from_managers_without_channel_permission(seeded, snapshot):  # noqa: F811
    """「サーバーを管理」だけの人は、部屋の一覧（部屋名・部屋主）を見られない。"""
    asyncio.run(_seed_room_for(seeded, MANAGE_GUILD_ONLY, "秘密の部屋"))
    bot_bridge.set_snapshot(
        {
            **SNAPSHOT,
            "guilds": [
                item
                if item["id"] != MANAGE_GUILD_ONLY
                else {
                    **item,
                    "channels": [
                        _channel(PANEL_ID, "general"),
                        _channel(HUB_ID, "hub", "voice"),
                        _channel(VOICE_ID, "秘密の部屋", "voice"),
                    ],
                }
                for item in SNAPSHOT["guilds"]
            ],
        }
    )
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/tempvoice")
        assert page.status_code == 200
        assert "自動ボイスチャンネル" in page.text
        # 部屋の一覧にもハブの候補にも、一時部屋の名前を出さない。
        assert "秘密の部屋" not in page.text
        assert f'<option value="{HUB_ID}"' in page.text  # ハブの候補は出る


def test_require_text_channel_checks_posting_only_for_posting_destinations(seeded, snapshot):  # noqa: F811
    """投稿しない宛先（監視・XP の除外など）は読取専用でも通し、投稿先だけ厳しく確かめる。"""
    from web.app import require_text_channel

    cannot_post = {**_channel(560, "読取専用"), "bot_can_send": False}
    unknown = {key: value for key, value in _channel(561, "権限不明").items() if key != "bot_can_send"}
    bot_bridge.set_snapshot(
        {
            **SNAPSHOT,
            "guilds": [
                {
                    **SNAPSHOT["guilds"][0],
                    "channels": [*SNAPSHOT["guilds"][0]["channels"], cannot_post, unknown],
                }
            ],
        }
    )

    # 投稿しない宛先: 種類だけで通す。
    assert require_text_channel(GUILD, 560, label="転載元", require_bot_post=False)["id"] == 560
    assert require_text_channel(GUILD, 561, label="転載元", require_bot_post=False)["id"] == 561

    # 投稿する宛先: 投稿できない・確かめられない（キーが無い）ときは拒否する。
    with pytest.raises(ValueError, match="Bot が投稿できません"):
        require_text_channel(GUILD, 560, label="投稿先")
    with pytest.raises(ValueError, match="Bot が投稿できません"):
        require_text_channel(GUILD, 561, label="投稿先")
    assert require_text_channel(GUILD, PANEL_ID, label="投稿先")["id"] == PANEL_ID


def test_tempvoice_save_rechecks_an_unchanged_panel_destination_when_enabling(seeded, snapshot):  # noqa: F811
    """ON で保存するときは、未変更の投稿先も実在を確かめる（画面を開いたあとに消えた場合）。"""
    version = asyncio.run(
        _seed_settings(seeded, hub_channel_id=HUB_ID, category_id=CATEGORY_ID, panel_channel_id=PANEL_ID)
    ).version
    bot_bridge.set_snapshot(
        {
            **SNAPSHOT,
            "guilds": [
                {
                    **SNAPSHOT["guilds"][0],
                    "channels": [c for c in SNAPSHOT["guilds"][0]["channels"] if c["id"] != PANEL_ID],
                },
                SNAPSHOT["guilds"][1],
            ],
        }
    )
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], hub_channel_id=str(HUB_ID), panel_channel_id=str(PANEL_ID), version=version),
            follow_redirects=False,
        )
        assert "投稿先" in _redirect_error(response)
    assert asyncio.run(_settings(seeded)).enabled is False  # 保存しない


def _panel_fallback_snapshot(*, can_post: bool):
    """ハブと同じカテゴリに、投稿できる・できないテキストチャンネル（PANEL_ID）を置いたスナップショット。"""
    channels = [
        {**channel, "category_id": CATEGORY_ID} if channel["id"] in (HUB_ID, PANEL_ID) else channel
        for channel in SNAPSHOT["guilds"][0]["channels"]
    ]
    channels = [{**channel, "bot_can_send": can_post} if channel["id"] == PANEL_ID else channel for channel in channels]
    return {**SNAPSHOT, "guilds": [{**SNAPSHOT["guilds"][0], "channels": channels}]}


def test_tempvoice_save_allows_a_fallback_panel_destination_the_bot_can_post_to(seeded, snapshot):  # noqa: F811
    """投稿先が空でも、ハブのカテゴリに Bot が投稿できるテキストチャンネルがあれば保存できる。"""
    bot_bridge.set_snapshot(_panel_fallback_snapshot(can_post=True))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], panel_channel_id=""),
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], _redirect_error(response)
    saved = asyncio.run(_settings(seeded))
    assert saved.enabled is True and saved.hub_channel_id == HUB_ID
    assert saved.panel_channel_id is None  # 代替（ハブのカテゴリ）を使う設定として保存する


def test_tempvoice_save_requires_a_panel_destination_the_bot_can_post_to(seeded, snapshot):  # noqa: F811
    """投稿先が空で、ハブのカテゴリのテキストチャンネルに Bot が投稿できなければ保存しない。"""
    bot_bridge.set_snapshot(_panel_fallback_snapshot(can_post=False))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], panel_channel_id=""),
            follow_redirects=False,
        )
        assert "投稿先を選んでください" in _redirect_error(response)


def test_tempvoice_save_requires_a_usable_panel_destination(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice",
            data=_form(me["csrf"], panel_channel_id=""),
            follow_redirects=False,
        )
        assert "投稿先を選んでください" in _redirect_error(response)


def test_tempvoice_save_rejects_invalid_numbers(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/tempvoice", data=_form(me["csrf"], max_rooms="0"), follow_redirects=False
        )
        assert "同時に作れる" in _redirect_error(response)
