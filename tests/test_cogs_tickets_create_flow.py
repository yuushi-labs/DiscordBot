"""チケット作成・担当・終了の重要分岐（カバレッジ ratchet 第 2 弾）。

`cogs/tickets.py` のうち、失敗したときに「チャンネルを残すか消すか」「非公開の会話ログを
どこへ送るか」が変わる分岐を固定する。

- `TicketPanelView.create_ticket`: パネル未登録・既存チケット（open / 終了処理中）・採番失敗・
  `guild.me` 不在・権限上書き（実物の `discord.PermissionOverwrite`）・チャンネル作成失敗・
  登録失敗時のロールバック・重複時の削除・案内メッセージ送信失敗・ログ送信先の検査
- `TicketControlView` / `TicketUnclaimView`: 担当・担当解除の状態分岐と権限
- `TicketCloseView`: 会話ログの保存（非公開チェック・DM フォールバック・切り捨て）と削除

Discord のオブジェクトは API を呼ばない偽物（`FakeGuild` など）で置き換え、DB は実物を使う。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import tickets as tickets_module
from cogs.tickets import TicketCloseView, TicketControlView, TicketPanelView, TicketUnclaimView
from services import guild_settings
from services import tickets as ticket_service

GUILD = 700
CREATOR = 5
OTHER_USER = 6
STAFF = 7
OUTSIDER = 9
BOT_ID = 999
PANEL_MESSAGE = 4242
PANEL_CHANNEL = 1000
CHANNEL_ID = 1400
LOG_CHANNEL = 1300
SUPPORT_ROLE = 21
DELETED_ROLE = 22
MANAGED_ROLE = 23
ADMIN_ROLE = 24


# --------------------------------------------------------------------------- #
# 偽の Discord オブジェクト
# --------------------------------------------------------------------------- #
class FakeRole:
    """`_role_state()` などが必要とする属性だけを持つロール。"""

    def __init__(
        self,
        role_id: int,
        name: str,
        *,
        position: int = 1,
        managed: bool = False,
        default: bool = False,
    ) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self._default = default
        self.mention = f"<@&{role_id}>"

    def is_default(self) -> bool:
        return self._default

    def __lt__(self, other: FakeRole) -> bool:
        return self.position < other.position

    def __repr__(self) -> str:
        return f"FakeRole({self.id}, {self.name})"


class FakeMember(discord.Member):
    """`isinstance(user, discord.Member)` を通しつつ、API を呼ばない偽メンバー。"""

    def __init__(
        self,
        guild: FakeGuild,
        *,
        member_id: int = CREATOR,
        roles: list[FakeRole] | None = None,
        administrator: bool = False,
        manage_channels: bool = False,
        bot: bool = False,
    ) -> None:
        self._user = SimpleNamespace(
            id=member_id,
            name="tester",
            discriminator="0001",
            global_name=None,
            bot=bot,
            avatar=None,
            banner=None,
            accent_color=None,
        )
        self._roles = [role.id for role in (roles or [])]
        self._state = None
        self.guild = guild
        self.nick = None
        self._administrator = administrator
        self._manage_channels = manage_channels
        self.dms: list[dict[str, object]] = []

    @property
    def guild_permissions(self) -> discord.Permissions:  # type: ignore[override]
        return discord.Permissions(administrator=self._administrator, manage_channels=self._manage_channels)

    def __str__(self) -> str:
        return f"テスター#{self._user.id}"

    def __hash__(self) -> int:
        return hash(self.id)

    async def send(self, *args, **kwargs) -> SimpleNamespace:
        """DM（`_notify_admins` など）を記録する（API は呼ばない）。"""
        self.dms.append({"args": args, "kwargs": kwargs})
        return SimpleNamespace(id=0)


class FakeHistory:
    """`channel.history()` の非同期イテレータ。途中で失敗する版も作れる。"""

    def __init__(self, messages: list[SimpleNamespace], *, error: Exception | None = None) -> None:
        self._messages = list(messages)
        self._error = error
        self._index = 0

    def __aiter__(self) -> FakeHistory:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self._index >= len(self._messages):
            if self._error is not None:
                error, self._error = self._error, None
                raise error
            raise StopAsyncIteration
        message = self._messages[self._index]
        self._index += 1
        return message


class FakeChannel(discord.TextChannel):
    """`discord.TextChannel` を継承した偽チャンネル（送信・削除・履歴を記録する）。"""

    def __init__(
        self,
        channel_id: int,
        name: str = "ticket-0001-tester",
        guild: FakeGuild | None = None,
        *,
        public: bool = False,
        history_readable: bool = True,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.category_id = None
        self.position = 0
        self.nsfw = False
        self.slowmode_delay = None
        self.topic = None
        self._overwrites = []
        self.public = public
        self.history_readable = history_readable
        self.sent: list[dict[str, object]] = []
        self.deleted: list[str | None] = []
        self.messages: list[SimpleNamespace] = []
        self.history_error: Exception | None = None
        self.send_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.edited: list[discord.Embed] = []

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.text

    @property
    def overwrites(self):  # type: ignore[override]
        return {}

    def permissions_for(self, target) -> discord.Permissions:  # type: ignore[override]
        if target is getattr(self.guild, "default_role", None):
            return discord.Permissions(
                view_channel=self.public,
                send_messages=True,
                embed_links=True,
                read_message_history=True,
            )
        return discord.Permissions(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=self.history_readable,
            manage_channels=True,
            manage_messages=True,
        )

    def history(self, limit: int = 50, oldest_first: bool = True) -> FakeHistory:
        return FakeHistory(self.messages[:limit], error=self.history_error)

    async def send(self, **kwargs) -> SimpleNamespace:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(kwargs)
        return SimpleNamespace(id=len(self.sent), embeds=[], author=None)

    async def delete(self, reason: str | None = None) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(reason)


class FakeGuild:
    """チケットのフローが必要とするサーバーの偽物。"""

    def __init__(self, roles: list[FakeRole] | None = None, *, with_me: bool = True) -> None:
        self.id = GUILD
        self.name = "テストサーバー"
        self.owner_id = 1
        self.owner = None
        self.members: list[FakeMember] = []
        self.roles = roles or [
            FakeRole(GUILD, "@everyone", position=0, default=True),
            FakeRole(SUPPORT_ROLE, "サポート", position=10),
            FakeRole(MANAGED_ROLE, "外部連携", position=11, managed=True),
            FakeRole(ADMIN_ROLE, "管理者", position=30),
        ]
        self._roles = {role.id: role for role in self.roles}
        self.default_role = next(role for role in self.roles if role.is_default())
        self.channels: dict[int, object] = {}
        self.me = FakeMember(self, member_id=BOT_ID, roles=[FakeRole(50, "Moriq", position=50)]) if with_me else None
        self.created: list[dict[str, object]] = []
        self.create_error: Exception | None = None
        self.fetched: dict[int, object] = {}

    def get_role(self, role_id: int) -> FakeRole | None:
        return self._roles.get(int(role_id))

    def get_channel(self, channel_id: int | None):
        if channel_id is None:
            return None
        return self.channels.get(int(channel_id))

    def get_member(self, member_id: int) -> FakeMember | None:
        for member in self.members:
            if member.id == int(member_id):
                return member
        return None

    async def fetch_member(self, member_id: int) -> FakeMember:
        member = self.get_member(member_id)
        if member is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown member")
        return member

    async def fetch_channel(self, channel_id: int):
        channel_id = int(channel_id)
        if channel_id in self.fetched:
            value = self.fetched[channel_id]
            if isinstance(value, Exception):
                raise value
            return value
        return self.get_channel(channel_id)

    async def create_text_channel(self, name: str, **kwargs):
        if self.create_error is not None:
            raise self.create_error
        channel = FakeChannel(9000 + len(self.created), name, self)
        self.created.append({"name": name, "channel": channel, **kwargs})
        self.channels[channel.id] = channel
        return channel


class FakeClient:
    """`interaction.client`（DB と REST 取得の差し替え）。"""

    def __init__(self, db, *, guild: FakeGuild | None = None, user_id: int = BOT_ID) -> None:
        self.db = db
        self.guild = guild
        self.user = SimpleNamespace(id=user_id)
        self.fetch_user = AsyncMock(return_value=None)

    async def fetch_channel(self, channel_id: int):
        """キャッシュを通さずに取り直す（テストでは `guild.channels` を正とする）。"""
        channel = self.guild.get_channel(channel_id) if self.guild is not None else None
        if channel is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown channel")
        return channel


def _interaction(
    client,
    guild: FakeGuild | None,
    user,
    *,
    channel: FakeChannel | None = None,
    message_id: int | None = PANEL_MESSAGE,
) -> SimpleNamespace:
    response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
        edit_message=AsyncMock(),
        send_modal=AsyncMock(),
        is_done=lambda: False,
    )
    return SimpleNamespace(
        client=client,
        guild=guild,
        user=user,
        channel=channel,
        message=SimpleNamespace(id=message_id, edit=AsyncMock()) if message_id is not None else None,
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        data={},
    )


def _embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _sent_embed(interaction: SimpleNamespace) -> discord.Embed:
    """先に返した方（response → followup）の Embed。"""
    if interaction.response.send_message.await_count:
        return interaction.response.send_message.await_args.kwargs["embed"]
    return interaction.followup.send.await_args.kwargs["embed"]


async def _make_panel(db, **kwargs) -> ticket_service.TicketPanel:
    return await ticket_service.create_panel(
        db,
        message_id=PANEL_MESSAGE,
        guild_id=GUILD,
        channel_id=PANEL_CHANNEL,
        **kwargs,
    )


async def _open_ticket(db, *, channel_id: int = CHANNEL_ID, user_id: int = CREATOR):
    ticket = await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=channel_id, user_id=user_id)
    assert ticket is not None
    return ticket


def _history_message(
    content: str,
    *,
    author_id: int = CREATOR,
    display_name: str = "作成者",
    when: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        author=SimpleNamespace(id=author_id, display_name=display_name),
        created_at=when or datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
        content=content,
        attachments=[],
    )


@pytest.fixture(autouse=True)
def _clear_admin_warning_cache():
    """モジュール全体の「警告 DM を送った」印をテストごとに戻す。"""
    tickets_module._ADMIN_WARNED.clear()
    yield
    tickets_module._ADMIN_WARNED.clear()


async def _press_create(interaction: SimpleNamespace) -> None:
    """パネルの「チケットを作成」を押したときと同じ経路で呼ぶ。"""
    await TicketPanelView().create_ticket(interaction)


# --------------------------------------------------------------------------- #
# create_ticket: 入口と既存チケットの扱い
# --------------------------------------------------------------------------- #
async def test_create_ticket_outside_a_guild_is_refused(db):
    view = TicketPanelView()
    client = FakeClient(db)
    interaction = _interaction(client, None, SimpleNamespace(id=CREATOR))

    await view.create_ticket(interaction)

    embed = _sent_embed(interaction)
    assert "サーバー内でのみ" in _embed_text(embed)
    assert interaction.response.defer.await_count == 0


async def test_create_ticket_without_a_member_object_is_refused(db):
    """Webhook などメンバーとして解決できない実行者は作らせない（権限上書きを作れない）。"""
    view = TicketPanelView()
    guild = FakeGuild()
    interaction = _interaction(FakeClient(db), guild, SimpleNamespace(id=CREATOR))

    await view.create_ticket(interaction)

    assert "サーバー内でのみ" in _embed_text(_sent_embed(interaction))
    assert guild.created == []


async def test_create_ticket_reports_a_panel_that_is_not_registered(db):
    view = TicketPanelView()
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await view.create_ticket(interaction)

    embed = _sent_embed(interaction)
    assert "パネルが見つかりません" in _embed_text(embed)
    assert "/ticket panel" in _embed_text(embed)
    assert guild.created == []


async def test_create_ticket_refuses_while_a_ticket_is_open(db):
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    opened = await _open_ticket(db)
    channel = FakeChannel(opened.channel_id, "ticket-0001-tester", guild)
    guild.channels[channel.id] = channel
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    embed = _sent_embed(interaction)
    assert "すでにチケットがあります" in _embed_text(embed)
    assert "開いているチケット" in _embed_text(embed)
    assert channel.mention in _embed_text(embed)
    assert guild.created == []
    assert interaction.response.defer.await_count == 0


async def test_create_ticket_refuses_while_the_previous_ticket_is_still_closing(db):
    """会話ログの保存に失敗して残っている「終了処理中」のチャンネルは、二重作成を許さない。"""
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    opened = await _open_ticket(db)
    await ticket_service.close_ticket(db, opened.channel_id, CREATOR)
    channel = FakeChannel(opened.channel_id, "ticket-0001-tester", guild)
    guild.channels[channel.id] = channel
    guild.fetched[channel.id] = channel
    interaction = _interaction(FakeClient(db, guild=guild), guild, creator)

    await _press_create(interaction)

    text = _embed_text(_sent_embed(interaction))
    assert "終了処理中のチケット" in text
    assert guild.created == []


async def test_create_ticket_releases_the_slot_when_the_closed_channel_is_gone(db):
    """終了済みチケットのチャンネルが Discord から消えていたら、枠を解放して作り直せる。"""
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    opened = await _open_ticket(db)
    await ticket_service.close_ticket(db, opened.channel_id, CREATOR)
    client = FakeClient(db)
    interaction = _interaction(client, guild, creator)

    await _press_create(interaction)

    assert guild.created, "枠が解放されれば新しいチケットを作れる"
    stored_old = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored_old is not None and stored_old.status == "closed"
    new_ticket = await ticket_service.get_open_by_user(db, GUILD, CREATOR)
    assert new_ticket is not None and new_ticket.channel_id == guild.created[0]["channel"].id


async def test_create_ticket_keeps_the_slot_when_the_closed_channel_cannot_be_checked(db):
    """確認できない（権限・一時的なエラー）まま枠を解放すると二重作成になるため、止める。"""
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    opened = await _open_ticket(db)
    await ticket_service.close_ticket(db, opened.channel_id, CREATOR)
    client = FakeClient(db, guild=guild)
    client.fetch_channel = AsyncMock(
        side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    )
    interaction = _interaction(client, guild, creator)

    await _press_create(interaction)

    text = _embed_text(_sent_embed(interaction))
    assert "チケットの状態を確認できません" in text
    assert guild.created == []
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is None


async def test_create_ticket_reports_a_failed_numbering(db, monkeypatch):
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    async def no_number(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(ticket_service, "next_number", no_number)
    await _press_create(interaction)

    embed = _sent_embed(interaction)
    assert "パネルの設定が見つかりません" in _embed_text(embed)
    assert guild.created == []
    assert interaction.followup.send.await_count == 1


async def test_create_ticket_reports_a_missing_bot_member(db):
    await _make_panel(db)
    guild = FakeGuild(with_me=False)
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert "Bot のメンバー情報を取得できませんでした" in _embed_text(_sent_embed(interaction))
    assert guild.created == []
    # 採番は進んでいる（作れなかった番号は飛ぶが、重複はしない）。
    panel = await ticket_service.get_panel(db, PANEL_MESSAGE)
    assert panel is not None and panel.counter == 1


# --------------------------------------------------------------------------- #
# create_ticket: 権限上書きとチャンネル作成
# --------------------------------------------------------------------------- #
async def test_create_ticket_builds_private_overwrites_for_every_participant(db):
    """`@everyone` 不可視・作成者可視・Bot 可視・有効なサポートロールだけ可視。"""
    await _make_panel(
        db,
        category_id=None,
        support_role_ids=[SUPPORT_ROLE, DELETED_ROLE, GUILD, MANAGED_ROLE],
        title="お問い合わせ",
    )
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert guild.created, _embed_text(_sent_embed(interaction))
    call = guild.created[0]
    overwrites = call["overwrites"]
    assert isinstance(overwrites, dict)
    assert overwrites[guild.default_role].view_channel is False
    creator_overwrite = overwrites[creator]
    assert creator_overwrite.view_channel is True
    assert creator_overwrite.send_messages is True
    assert creator_overwrite.read_message_history is True
    assert creator_overwrite.attach_files is True
    assert creator_overwrite.embed_links is True
    bot_overwrite = overwrites[guild.me]
    assert bot_overwrite.view_channel is True
    assert bot_overwrite.manage_channels is True
    assert bot_overwrite.manage_messages is True
    support_overwrite = overwrites[guild.get_role(SUPPORT_ROLE)]
    assert support_overwrite.view_channel is True
    assert support_overwrite.send_messages is True
    # 削除済み・@everyone・外部連携（managed）のロールは上書きに含めない。
    assert set(overwrites) == {guild.default_role, creator, guild.me, guild.get_role(SUPPORT_ROLE)}
    # チャンネル名・トピック・理由は作成者と連番が分かる形にする。
    channel = call["channel"]
    assert call["name"] == "ticket-0001-tester"
    assert "#1" in str(call["topic"]) and str(creator) in str(call["topic"])
    assert "チケット作成" in str(call["reason"])
    assert call["category"] is None
    # 案内メッセージは作成者へのメンション付きで、操作ボタン（担当・閉じる）を付ける。
    assert channel.sent
    assert channel.sent[0]["content"] == creator.mention
    assert channel.sent[0]["allowed_mentions"].users is True
    assert type(channel.sent[0]["view"]).__name__ == "TicketControlView"
    assert "チケット #0001" in _embed_text(channel.sent[0]["embed"])


async def test_create_ticket_uses_the_panel_category_and_reports_the_ticket(db):
    category = AsyncMock(spec=discord.CategoryChannel)
    await _make_panel(db, category_id=1200)
    guild = FakeGuild()
    guild.channels[1200] = category
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert guild.created[0]["category"] is category
    stored = await ticket_service.get_open_by_user(db, GUILD, CREATOR)
    assert stored is not None and stored.status == "open"
    embed = _sent_embed(interaction)
    assert "チケットを作成しました" in (embed.title or "")
    assert guild.created[0]["channel"].mention in _embed_text(embed)


async def test_create_ticket_ignores_a_category_that_is_not_a_category_channel(db):
    await _make_panel(db, category_id=PANEL_CHANNEL)
    guild = FakeGuild()
    guild.channels[PANEL_CHANNEL] = FakeChannel(PANEL_CHANNEL, "panel", guild)
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert guild.created[0]["category"] is None


async def test_create_ticket_reports_a_missing_channel_permission(db):
    await _make_panel(db)
    guild = FakeGuild()
    guild.create_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert "「チャンネルの管理」権限がありません" in _embed_text(_sent_embed(interaction))
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is None


async def test_create_ticket_reports_a_discord_error_when_creating_the_channel(db):
    await _make_panel(db)
    guild = FakeGuild()
    guild.create_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert "時間をおいて再試行してください" in _embed_text(_sent_embed(interaction))
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is None


# --------------------------------------------------------------------------- #
# create_ticket: 登録の失敗とロールバック
# --------------------------------------------------------------------------- #
async def test_create_ticket_deletes_the_channel_when_registration_fails(db, monkeypatch):
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    async def explode(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(ticket_service, "open_ticket", explode)
    await _press_create(interaction)

    channel = guild.created[0]["channel"]
    assert channel.deleted and "取り消し" in channel.deleted[0]
    assert "登録に失敗しました" in _embed_text(_sent_embed(interaction))


async def test_create_ticket_reports_when_the_rollback_also_fails(db, monkeypatch):
    """登録もロールバックも失敗しても、作成者には結果を返す（チャンネル ID をログに残す）。"""
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    async def explode(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(ticket_service, "open_ticket", explode)
    original_create = guild.create_text_channel

    async def create_then_break(name, **kwargs):
        channel = await original_create(name, **kwargs)
        channel.delete_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "no")
        return channel

    monkeypatch.setattr(guild, "create_text_channel", create_then_break)
    await _press_create(interaction)

    assert "登録に失敗しました" in _embed_text(_sent_embed(interaction))


async def test_create_ticket_deletes_a_duplicate_registration(db, monkeypatch):
    """DB 側で重複と判定されたら、作ったチャンネルを残さない。"""
    await _make_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    async def duplicate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(ticket_service, "open_ticket", duplicate)
    await _press_create(interaction)

    channel = guild.created[0]["channel"]
    assert channel.deleted and "重複作成" in channel.deleted[0]
    assert "すでに開いているチケットがあります" in _embed_text(_sent_embed(interaction))


async def test_create_ticket_rolls_back_when_the_status_message_fails(db, monkeypatch):
    """案内メッセージを送れない（担当・閉じるボタンの無い）チケットは残さず、エラーを返す。"""
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    original_create = guild.create_text_channel

    async def create_then_break(name, **kwargs):
        channel = await original_create(name, **kwargs)
        channel.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "no")
        return channel

    monkeypatch.setattr(guild, "create_text_channel", create_then_break)
    await _press_create(interaction)

    channel = guild.created[0]["channel"]
    assert channel.deleted and "取り消し" in channel.deleted[0]
    stored = await ticket_service.get_by_channel(db, channel.id)
    assert stored is not None and stored.status == "closed"
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is None
    text = _embed_text(_sent_embed(interaction))
    assert "チケットを作成しました" not in text
    assert "取り消しました" in text


async def test_create_ticket_reports_when_the_welcome_rollback_cannot_delete(db, monkeypatch):
    """案内送信に失敗し、後始末のチャンネル削除も失敗しても、エラーを返して登録は閉じる。"""
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    original_create = guild.create_text_channel

    async def create_then_break(name, **kwargs):
        channel = await original_create(name, **kwargs)
        channel.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "no")
        channel.delete_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "no")
        return channel

    monkeypatch.setattr(guild, "create_text_channel", create_then_break)
    await _press_create(interaction)

    text = _embed_text(_sent_embed(interaction))
    assert "作成できません" in text
    assert "削除できませんでした" in text
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is None


async def test_create_ticket_retries_the_welcome_message_after_rate_limit(db, monkeypatch):
    """案内メッセージがレート制限（429）されたら 1 回だけ送り直す。"""
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    original_create = guild.create_text_channel

    async def create_with_flaky_send(name, **kwargs):
        channel = await original_create(name, **kwargs)
        original_send = channel.send
        attempts = {"count": 0}

        async def flaky_send(**send_kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise discord.HTTPException(SimpleNamespace(status=429, reason="Too Many Requests"), "rate")
            return await original_send(**send_kwargs)

        channel.send = flaky_send
        return channel

    monkeypatch.setattr(guild, "create_text_channel", create_with_flaky_send)
    await _press_create(interaction)

    channel = guild.created[0]["channel"]
    assert channel.sent, "再試行で案内メッセージが送られる"
    assert channel.deleted == []
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is not None
    assert "チケットを作成しました" in _embed_text(_sent_embed(interaction))


# --------------------------------------------------------------------------- #
# create_ticket: ログ送信先の検査（非公開チャンネルだけに送る）
# --------------------------------------------------------------------------- #
async def _with_log_channel(db, guild: FakeGuild, *, public: bool) -> FakeChannel:
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    channel = FakeChannel(LOG_CHANNEL, "ticket-logs", guild, public=public)
    guild.channels[LOG_CHANNEL] = channel
    guild.fetched[LOG_CHANNEL] = channel
    return channel


def _stale_log_channel(guild: FakeGuild, *, cached_public: bool, fresh_public: bool) -> tuple[FakeChannel, FakeChannel]:
    """キャッシュ（`get_channel`）と REST（`fetch_channel`）で権限が違うログチャンネルを作る。

    公開に変えた直後は、キャッシュがまだ「非公開」のまま残る。送信の直前に取り直した
    側だけを見ることを確かめるため、同じ ID の別オブジェクトを 2 つ置く。
    """
    cached = FakeChannel(LOG_CHANNEL, "ticket-logs", guild, public=cached_public)
    fresh = FakeChannel(LOG_CHANNEL, "ticket-logs", guild, public=fresh_public)
    guild.channels[LOG_CHANNEL] = cached
    guild.fetched[LOG_CHANNEL] = fresh
    return cached, fresh


async def test_create_ticket_logs_to_a_private_channel(db):
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert log.sent, "非公開のログチャンネルには作成ログを送る"
    embed = log.sent[0]["embed"]
    assert "チケット作成" in (embed.title or "")
    assert str(creator.id) in _embed_text(embed)


async def test_create_ticket_does_not_log_to_a_public_channel(db):
    """`@everyone` が閲覧できるチャンネルには、チケットの存在すら書かない。"""
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=True)
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert log.sent == []
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is not None


async def test_create_ticket_skips_the_log_when_the_log_channel_is_unknown(db):
    """設定はあるがチャンネルが見つからない（削除済み）ときは、何も送らずに作成を続ける。"""
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)
    guild.fetched[LOG_CHANNEL] = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")

    await _press_create(interaction)

    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is not None


async def test_create_ticket_does_not_trust_a_cached_private_log_channel(db):
    """キャッシュが「非公開」のままでも、取り直した先が公開なら送らない（漏えい防止）。"""
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    cached, fresh = _stale_log_channel(guild, cached_public=False, fresh_public=True)
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert cached.sent == []
    assert fresh.sent == []
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is not None


# --------------------------------------------------------------------------- #
# 担当・担当解除
# --------------------------------------------------------------------------- #
async def test_claim_is_refused_for_a_closed_ticket(db):
    opened = await _open_ticket(db)
    await ticket_service.close_ticket(db, opened.channel_id, CREATOR)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketControlView().claim_ticket(interaction)

    assert "対応中のチケットではありません" in _embed_text(_sent_embed(interaction))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None


async def test_claim_reports_the_current_claimant(db):
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL_ID, STAFF)
    guild = FakeGuild()
    other = FakeMember(guild, member_id=8, manage_channels=True)
    guild.members.append(other)
    interaction = _interaction(FakeClient(db), guild, other, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketControlView().claim_ticket(interaction)

    text = _embed_text(_sent_embed(interaction))
    assert "別のスタッフが担当しています" in text
    assert f"<@{STAFF}>" in text


async def test_claim_offers_the_unclaim_button_to_the_claimant(db):
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL_ID, STAFF)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketControlView().claim_ticket(interaction)

    call = interaction.response.send_message.await_args
    assert "すでに担当しています" in _embed_text(call.kwargs["embed"])
    assert type(call.kwargs["view"]).__name__ == "TicketUnclaimView"


async def test_claim_updates_the_status_message_even_if_the_edit_fails(db):
    """案内メッセージの更新に失敗しても、担当の記録と案内は返す。"""
    await _open_ticket(db)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    interaction = _interaction(FakeClient(db), guild, staff, channel=channel)
    interaction.message.edit = AsyncMock(
        side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "no")
    )

    await TicketControlView().claim_ticket(interaction)

    assert interaction.message.edit.await_count == 1
    assert "担当者になりました" in _embed_text(_sent_embed(interaction))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by == STAFF


async def test_claim_without_a_message_records_the_claim(db):
    await _open_ticket(db)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))
    interaction.message = None

    await TicketControlView().claim_ticket(interaction)

    assert "担当者として記録しました" in _embed_text(_sent_embed(interaction))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by == STAFF


async def test_claim_logs_to_a_private_channel_and_skips_a_public_one(db):
    await _open_ticket(db)
    guild = FakeGuild()
    public = await _with_log_channel(db, guild, public=True)
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketControlView().claim_ticket(interaction)
    assert public.sent == []

    private = FakeChannel(LOG_CHANNEL, "ticket-logs", guild, public=False)
    guild.channels[LOG_CHANNEL] = private
    guild.fetched[LOG_CHANNEL] = private
    second = await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=CHANNEL_ID + 1, user_id=OTHER_USER)
    assert second is not None
    other_staff = FakeMember(guild, member_id=8, manage_channels=True)
    guild.members.append(other_staff)
    second_interaction = _interaction(
        FakeClient(db), guild, other_staff, channel=FakeChannel(CHANNEL_ID + 1, guild=guild)
    )

    await TicketControlView().claim_ticket(second_interaction)
    assert private.sent, "非公開のログチャンネルには担当ログを送る"
    assert "担当者決定" in (private.sent[0]["embed"].title or "")


async def test_staff_can_unclaim_another_staff_member(db):
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL_ID, STAFF)
    guild = FakeGuild()
    admin = FakeMember(guild, member_id=8, administrator=True)
    guild.members.append(admin)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    status = SimpleNamespace(
        author=SimpleNamespace(id=BOT_ID),
        embeds=[discord.Embed().set_footer(text="チケット ID: 1")],
        edit=AsyncMock(),
    )
    channel.messages.append(status)
    interaction = _interaction(FakeClient(db), guild, admin, channel=channel)

    await TicketUnclaimView().confirm_unclaim(interaction)

    text = _embed_text(_sent_embed(interaction))
    assert "担当を外しました" in text
    assert f"<@{8}> さんが" in text
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None
    assert status.edit.await_count == 1


async def test_unclaim_reports_an_unassigned_ticket(db):
    await _open_ticket(db)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketUnclaimView().confirm_unclaim(interaction)

    assert "担当者は未設定です" in _embed_text(_sent_embed(interaction))


async def test_unclaim_is_refused_for_a_closed_ticket(db):
    opened = await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL_ID, STAFF)
    await ticket_service.close_ticket(db, opened.channel_id, CREATOR)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketUnclaimView().confirm_unclaim(interaction)

    assert "対応中のチケットではありません" in _embed_text(_sent_embed(interaction))


async def test_unclaim_succeeds_when_the_status_message_cannot_be_found(db):
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL_ID, STAFF)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    channel = FakeChannel(CHANNEL_ID, guild=guild)  # 履歴が空＝案内メッセージが無い
    interaction = _interaction(FakeClient(db), guild, staff, channel=channel)

    await TicketUnclaimView().confirm_unclaim(interaction)

    assert "担当を外しました" in _embed_text(_sent_embed(interaction))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None


# --------------------------------------------------------------------------- #
# 終了（会話ログと削除）
# --------------------------------------------------------------------------- #
async def test_close_confirm_is_refused_for_an_unregistered_channel(db):
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketCloseView().confirm_close(interaction)

    assert "チケットではありません" in _embed_text(_sent_embed(interaction))


async def test_close_confirm_retries_a_ticket_left_closed(db, monkeypatch):
    """会話ログの保存に失敗して「終了済み」のまま残ったチャンネルは、押し直しで再試行する。"""
    opened = await _open_ticket(db)
    await ticket_service.close_ticket(db, opened.channel_id, CREATOR)
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert log.sent, "終了ログ（Transcript）をログチャンネルへ送る"
    assert channel.deleted, "保存できたらチャンネルを削除する"
    assert "チケットを閉じました" in (_sent_embed(interaction).title or "")


async def test_close_confirm_reports_when_the_retry_cannot_find_the_ticket(db, monkeypatch):
    opened = await _open_ticket(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator, channel=FakeChannel(CHANNEL_ID, guild=guild))

    async def vanished(*_args, **_kwargs):
        return None

    monkeypatch.setattr(ticket_service, "close_ticket", vanished)
    await TicketCloseView().confirm_close(interaction)

    assert "閉じられませんでした" in _embed_text(_sent_embed(interaction))
    assert interaction.channel.deleted == []
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.status == "open"


async def test_close_confirm_keeps_the_channel_when_nothing_could_be_saved(db):
    """ログチャンネルも DM も使えないときは、会話を失わないようチャンネルを残す。"""
    await _open_ticket(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    client = FakeClient(db)
    client.fetch_user.return_value = None
    interaction = _interaction(client, guild, creator, channel=channel)
    interaction.user.send = AsyncMock(
        side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "dm closed")
    )

    await TicketCloseView().confirm_close(interaction)

    text = _embed_text(_sent_embed(interaction))
    assert "チャンネルは残しました" in (interaction.followup.send.await_args.kwargs["embed"].title or "")
    assert "保存できませんでした" in text
    assert channel.deleted == []
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "closed"


async def test_close_confirm_explains_a_public_log_channel_and_uses_dm(db):
    """ログチャンネルが公開なら送らず、作成者の DM へ送って管理者に知らせる。"""
    await _open_ticket(db)
    guild = FakeGuild()
    public = await _with_log_channel(db, guild, public=True)
    owner = FakeMember(guild, member_id=1, administrator=True)
    guild.owner = owner
    guild.members.append(owner)
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert public.sent == [], "公開チャンネルには非公開の会話ログを送らない"
    assert len(creator.dms) == 1, "代わりに作成者へ DM で送る"
    assert len(owner.dms) == 1, "管理者にも送信先の設定ミスを知らせる"
    assert channel.deleted
    embed = _sent_embed(interaction)
    assert "ログ送信先を確認してください" in (embed.title or "")
    assert "非公開チャンネル" in _embed_text(embed)


async def test_close_confirm_reports_a_channel_that_cannot_be_deleted(db):
    await _open_ticket(db)
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.delete_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "no")
    channel.messages.append(_history_message("相談内容"))
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert log.sent
    embed = _sent_embed(interaction)
    assert "チャンネルを削除できませんでした" in (embed.title or "")
    assert "会話ログは保存済み" in _embed_text(embed)


async def test_close_confirm_keeps_the_channel_when_the_history_cannot_be_read(db):
    """履歴を読めないまま空の Transcript を保存して削除しない。"""
    await _open_ticket(db)
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild, history_readable=False)
    channel.messages.append(_history_message("相談内容"))
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert log.sent == []
    assert channel.deleted == []
    assert "チャンネルは残しました" in (interaction.followup.send.await_args.kwargs["embed"].title or "")


async def test_close_confirm_keeps_the_channel_when_the_history_fails_midway(db):
    await _open_ticket(db)
    guild = FakeGuild()
    await _with_log_channel(db, guild, public=False)
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    channel.history_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "no")
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert channel.deleted == []
    assert "保存できませんでした" in _embed_text(interaction.followup.send.await_args.kwargs["embed"])


async def test_close_confirm_marks_a_truncated_conversation(db):
    """上限（500 件）を超えた会話は、切り捨てたことをログと案内に残す。"""
    await _open_ticket(db)
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.extend(
        _history_message(f"発言 {index}") for index in range(ticket_service.MAX_TRANSCRIPT_MESSAGES + 1)
    )
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert log.sent
    fields = " ".join(f"{field.name}: {field.value}" for field in log.sent[0]["embed"].fields)
    assert "会話ログの上限" in fields
    assert str(ticket_service.MAX_TRANSCRIPT_MESSAGES) in fields
    transcript_file = log.sent[0]["file"]
    assert transcript_file.filename.endswith(".md")
    # 警告だけでなく、本文が実際に保存されていること（本文の受け渡しが欠けないように）。
    body = transcript_file.fp.getvalue().decode("utf-8")
    lines = body.splitlines()
    assert "> 発言 0" in lines
    assert "> 発言 499" in lines
    assert "> 発言 500" not in lines
    assert body.count("**作成者**") == ticket_service.MAX_TRANSCRIPT_MESSAGES


async def test_close_confirm_does_not_trust_a_cached_private_log_channel(db):
    """閉じる直前に公開へ変わっていたら、キャッシュの「非公開」を信じず DM に切り替える。"""
    await _open_ticket(db)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    guild = FakeGuild()
    cached, fresh = _stale_log_channel(guild, cached_public=False, fresh_public=True)
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert cached.sent == []
    assert fresh.sent == []
    assert len(creator.dms) == 1, "公開に変わっていても作成者へは DM で送る"
    assert channel.deleted
    assert "ログ送信先を確認してください" in (_sent_embed(interaction).title or "")


# --------------------------------------------------------------------------- #
# ログ警告の重複抑止
# --------------------------------------------------------------------------- #
async def test_log_warnings_are_sent_once_per_problem(db):
    await _open_ticket(db)
    guild = FakeGuild()
    settings = await guild_settings.get_settings(db, GUILD)
    admins = FakeMember(guild, member_id=8, administrator=True)
    guild.members.extend([admins, FakeMember(guild, member_id=OTHER_USER)])
    problem = "ログチャンネルは公開です"

    await tickets_module._notify_admins(guild, settings, LOG_CHANNEL, problem, creator_sent=True)
    assert len(admins.dms) == 1

    # 同じ理由の再試行では DM を繰り返さない（「閉じる」の押し直しで毎回送らない）。
    await tickets_module._notify_admins(guild, settings, LOG_CHANNEL, problem, creator_sent=True)
    assert len(admins.dms) == 1

    # 理由が変われば、もう一度知らせる。
    await tickets_module._notify_admins(guild, settings, LOG_CHANNEL, "別の理由", creator_sent=False)
    assert len(admins.dms) == 2
    text = _embed_text(admins.dms[-1]["kwargs"]["embed"])
    assert "DM でも送れませんでした" in text


# --------------------------------------------------------------------------- #
# チケットチャンネルがキャッシュに無いときの扱い（枠の解放と保持）
# --------------------------------------------------------------------------- #
async def test_create_ticket_releases_a_slot_when_the_closed_channel_is_not_cached(db):
    """キャッシュに無いだけの終了済みチャンネルは、取り直して無いと分かったら枠を空ける。"""
    await _make_panel(db, support_role_ids=[])
    closed = await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=CREATOR)
    assert closed is not None
    await ticket_service.close_ticket(db, CHANNEL_ID, CREATOR)
    guild = FakeGuild()  # チャンネルはキャッシュにも REST にも無い
    guild.channels.pop(CHANNEL_ID, None)
    guild.fetched.pop(CHANNEL_ID, None)
    creator = FakeMember(guild, member_id=CREATOR)
    guild.members.append(creator)
    client = FakeClient(db, guild=guild)
    client.fetch_channel = AsyncMock(side_effect=client.fetch_channel)
    interaction = _interaction(client, guild, creator)

    await _press_create(interaction)

    assert client.fetch_channel.await_args.args == (CHANNEL_ID,), "終了済みチャンネルは取り直して確認する"
    assert guild.created, "終了済みチケットの枠が空いたので、新しいチケットを作れる"
    reopened = await ticket_service.get_open_by_user(db, GUILD, CREATOR)
    assert reopened is not None and reopened.channel_id != closed.channel_id
    stored = await ticket_service.get_by_channel(db, closed.channel_id)
    assert stored is not None and stored.status == "closed"


async def test_create_ticket_refuses_while_the_closed_channel_still_exists(db):
    """終了済みチケットのチャンネルが残っている間は、同じ人が二重に作れない。"""
    await _make_panel(db, support_role_ids=[])
    await _open_ticket(db)
    await ticket_service.close_ticket(db, CHANNEL_ID, CREATOR)
    guild = FakeGuild()
    still_there = FakeChannel(CHANNEL_ID, guild=guild)
    guild.channels[CHANNEL_ID] = still_there
    creator = FakeMember(guild, member_id=CREATOR)
    guild.members.append(creator)
    client = FakeClient(db, guild=guild)
    client.fetch_channel = AsyncMock(side_effect=client.fetch_channel)
    interaction = _interaction(client, guild, creator)

    await _press_create(interaction)

    assert guild.created == []
    assert "すでにチケットがあります" in _embed_text(_sent_embed(interaction))
    # 終了処理が済んでいないチャンネルが残っているので、枠は解放しない。
    assert client.fetch_channel.await_args.args == (CHANNEL_ID,)


async def test_create_ticket_keeps_the_slot_when_the_channel_cannot_be_checked(db):
    """権限不足などでチャンネルの有無を確認できないときは、閉じたことにせず枠を残す。"""
    await _make_panel(db, support_role_ids=[])
    opened = await _open_ticket(db)
    guild = FakeGuild()
    guild.channels.pop(CHANNEL_ID, None)
    guild.fetched.pop(CHANNEL_ID, None)
    creator = FakeMember(guild)
    guild.members.append(creator)
    client = FakeClient(db, guild=guild)
    client.fetch_channel = AsyncMock(
        side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    )
    interaction = _interaction(client, guild, creator)

    await _press_create(interaction)

    assert guild.created == []
    assert "すでにチケットがあります" in _embed_text(_sent_embed(interaction))
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.status == "open"


# --------------------------------------------------------------------------- #
# 担当: 入口の拒否と、読み直しでの競合
# --------------------------------------------------------------------------- #
async def test_claim_outside_a_guild_or_without_a_member_is_refused(db):
    """DM や、メンバーとして取得できないユーザーの押下では、DB も見ずに断る。"""
    await _open_ticket(db)
    guild = FakeGuild()
    viewer = SimpleNamespace(id=STAFF, mention="<@7>", guild_permissions=discord.Permissions.none())
    interaction = _interaction(FakeClient(db), guild, viewer, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketControlView().claim_ticket(interaction)
    assert "操作できません" in _embed_text(_sent_embed(interaction))

    interaction.guild = None
    await TicketControlView().claim_ticket(interaction)
    assert interaction.response.send_message.await_count == 2
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None


async def test_claim_reports_a_ticket_closed_meanwhile(db, monkeypatch):
    """確認した直後に閉じられたチケットは、成功と偽らず「すでに終了」と返す。"""
    await _open_ticket(db)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))
    original = ticket_service.get_by_channel
    calls = 0

    async def racing_get_by_channel(database, channel_id):
        nonlocal calls
        ticket = await original(database, channel_id)
        calls += 1
        if calls == 1:
            await ticket_service.close_ticket(database, channel_id, STAFF)
        return ticket

    monkeypatch.setattr(tickets_module.ticket_service, "get_by_channel", racing_get_by_channel)

    await TicketControlView().claim_ticket(interaction)

    assert "担当できません" in _embed_text(_sent_embed(interaction))
    assert calls >= 2, "担当の直前に DB から読み直している"
    stored = await original(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None


# --------------------------------------------------------------------------- #
# 終了確認・担当解除の入口
# --------------------------------------------------------------------------- #
async def test_request_close_outside_a_guild_or_channel_is_refused(db):
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator, channel=FakeChannel(CHANNEL_ID, guild=guild))
    interaction.channel = None

    await TicketControlView().request_close(interaction)

    assert "操作できません" in _embed_text(_sent_embed(interaction))


async def test_request_close_outside_a_ticket_is_refused(db):
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketControlView().request_close(interaction)

    assert "チケットが見つかりません" in _embed_text(_sent_embed(interaction))


async def test_unclaim_confirm_outside_a_text_channel_or_member_is_refused(db):
    await _open_ticket(db)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=SimpleNamespace(id=CHANNEL_ID))

    await TicketUnclaimView().confirm_unclaim(interaction)
    assert "操作できません" in _embed_text(_sent_embed(interaction))

    interaction.channel = FakeChannel(CHANNEL_ID, guild=guild)
    interaction.user = SimpleNamespace(id=STAFF, mention="<@7>", guild_permissions=discord.Permissions.none())
    await TicketUnclaimView().confirm_unclaim(interaction)
    assert interaction.response.send_message.await_count == 2
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None


async def test_unclaim_reports_a_ticket_closed_meanwhile(db, monkeypatch):
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL_ID, STAFF)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))
    original = ticket_service.get_by_channel
    calls = 0

    async def racing_get_by_channel(database, channel_id):
        nonlocal calls
        ticket = await original(database, channel_id)
        calls += 1
        if calls == 1:
            await ticket_service.close_ticket(database, channel_id, STAFF)
        return ticket

    monkeypatch.setattr(tickets_module.ticket_service, "get_by_channel", racing_get_by_channel)

    await TicketUnclaimView().confirm_unclaim(interaction)

    assert "担当を外せません" in _embed_text(_sent_embed(interaction))
    assert calls >= 2


async def test_close_confirm_outside_a_guild_is_refused(db):
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator, channel=FakeChannel(CHANNEL_ID, guild=guild))
    interaction.guild = None

    await TicketCloseView().confirm_close(interaction)

    assert "操作できません" in _embed_text(_sent_embed(interaction))


# --------------------------------------------------------------------------- #
# 会話ログ: 設定・送信の失敗時も、非公開の内容は残す
# --------------------------------------------------------------------------- #
async def test_close_uses_the_creator_dm_when_the_log_send_fails(db):
    """ログチャンネルへの送信が Discord 側で失敗したら、作成者への DM に切り替える。"""
    opened = await _open_ticket(db)
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    log.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert len(creator.dms) == 1, "作成者へ DM で会話ログを送る"
    assert channel.deleted, "保存できたのでチャンネルは削除する"
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.status == "closed"


async def test_close_saves_the_transcript_when_the_settings_cannot_be_read(db, monkeypatch):
    """設定を読めなくても、会話ログは作成者へ DM で送る（空のまま削除しない）。"""
    opened = await _open_ticket(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(tickets_module.guild_settings, "get_settings", broken)

    await TicketCloseView().confirm_close(interaction)

    assert len(creator.dms) == 1
    assert channel.deleted
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.status == "closed"


async def test_claim_still_works_when_the_settings_cannot_be_read(db, monkeypatch):
    opened = await _open_ticket(db)
    guild = FakeGuild()
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db is gone")

    # スタッフ判定（権限で決まる）と担当の記録は設定に依存しないので、そのまま進める。
    monkeypatch.setattr(tickets_module.guild_settings, "get_settings", broken)

    await TicketControlView().claim_ticket(interaction)

    assert "担当者になりました" in _embed_text(_sent_embed(interaction))
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.claimed_by == STAFF


async def test_claim_log_failure_does_not_block_the_claim(db):
    """担当ログの送信が失敗しても、担当の記録と案内は返す。"""
    await _open_ticket(db)
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    log.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    interaction = _interaction(FakeClient(db), guild, staff, channel=FakeChannel(CHANNEL_ID, guild=guild))

    await TicketControlView().claim_ticket(interaction)

    assert "担当者になりました" in _embed_text(_sent_embed(interaction))
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by == STAFF


async def test_admin_warning_dm_failure_does_not_block_the_close(db):
    """管理者への警告 DM が失敗しても、終了処理は止めない（チャンネルは削除できる）。"""
    opened = await _open_ticket(db)
    guild = FakeGuild()
    await _with_log_channel(db, guild, public=True)
    admin = FakeMember(guild, member_id=8, administrator=True)
    admin.send = AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no"))
    creator = FakeMember(guild)
    guild.members.extend([admin, creator])
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert len(creator.dms) == 1, "公開ログの代わりに作成者へ DM で送る"
    assert channel.deleted
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.status == "closed"


# --------------------------------------------------------------------------- #
# 案内メッセージの検索・更新
# --------------------------------------------------------------------------- #
async def test_find_status_message_ignores_history_without_a_bot_user(db):
    """Bot のユーザーが分からない（未接続）ときは、他人の投稿を案内と誤認しない。"""
    guild = FakeGuild()
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("関係ない投稿"))
    client = FakeClient(db, guild=guild)
    client.user = None

    assert await tickets_module.find_status_message(client, channel) is None


async def test_find_status_message_reports_a_history_it_cannot_read(db):
    """履歴を読めないときは、案内メッセージ無しとして扱う（例外にしない）。"""
    guild = FakeGuild()
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.history_error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
    client = FakeClient(db, guild=guild)

    assert await tickets_module.find_status_message(client, channel) is None


async def test_refresh_status_message_reports_a_failed_edit(db):
    guild = FakeGuild()
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    status = SimpleNamespace(
        author=SimpleNamespace(id=BOT_ID),
        embeds=[discord.Embed().set_footer(text="チケット ID: 1")],
        edit=AsyncMock(side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")),
    )
    channel.messages.append(status)
    opened = await _open_ticket(db)

    assert await tickets_module.refresh_status_message(FakeClient(db, guild=guild), channel, opened) is False


async def test_can_close_refuses_outside_a_guild(db):
    """サーバー外（DM など）からの終了は、DB を見ずに断る。"""
    opened = await _open_ticket(db)
    guild = FakeGuild()
    viewer = FakeMember(guild, member_id=CREATOR)
    guild.members.append(viewer)
    interaction = _interaction(FakeClient(db), guild, viewer, channel=FakeChannel(CHANNEL_ID, guild=guild))
    interaction.guild = None

    assert await tickets_module._can_close(interaction, opened) is False
    assert "操作できません" in _embed_text(_sent_embed(interaction))


# --------------------------------------------------------------------------- #
# 開いているチケットのチャンネルがキャッシュに無いとき
# --------------------------------------------------------------------------- #
async def test_create_ticket_releases_an_open_ticket_whose_channel_is_gone(db):
    """開いているチケットのチャンネルが本当に無い（NotFound）なら、枠を解放して作り直せる。"""
    await _make_panel(db, support_role_ids=[])
    opened = await _open_ticket(db)
    guild = FakeGuild()
    guild.channels.pop(opened.channel_id, None)
    guild.fetched.pop(opened.channel_id, None)
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db, guild=guild), guild, creator)

    await _press_create(interaction)

    assert guild.created, "消えたチャンネルのチケットは閉じて、新しいチケットを作る"
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.status == "closed"
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is not None


async def test_create_ticket_keeps_an_open_ticket_whose_channel_is_found_again(db):
    """キャッシュに無いだけなら、取り直して「生きている」と分かったら二重作成させない。"""
    await _make_panel(db, support_role_ids=[])
    opened = await _open_ticket(db)
    guild = FakeGuild()
    guild.channels.pop(opened.channel_id, None)
    creator = FakeMember(guild)
    guild.members.append(creator)
    client = FakeClient(db, guild=guild)
    client.fetch_channel = AsyncMock(return_value=FakeChannel(opened.channel_id, guild=guild))
    interaction = _interaction(client, guild, creator)

    await _press_create(interaction)

    assert guild.created == []
    assert "すでにチケットがあります" in _embed_text(_sent_embed(interaction))


# --------------------------------------------------------------------------- #
# 作成ログの失敗（チケット自体は作る）
# --------------------------------------------------------------------------- #
async def test_create_ticket_skips_the_log_when_the_settings_cannot_be_read(db, monkeypatch):
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(tickets_module.guild_settings, "get_settings", broken)

    await _press_create(interaction)

    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is not None


async def test_create_ticket_survives_a_failed_log_send(db):
    await _make_panel(db, support_role_ids=[])
    guild = FakeGuild()
    log = await _with_log_channel(db, guild, public=False)
    log.send_error = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    creator = FakeMember(guild)
    guild.members.append(creator)
    interaction = _interaction(FakeClient(db), guild, creator)

    await _press_create(interaction)

    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is not None
    assert "チケットを作成しました" in _embed_text(_sent_embed(interaction))


# --------------------------------------------------------------------------- #
# 会話ログの保存先が無いとき（作成者にも届かない）
# --------------------------------------------------------------------------- #
async def test_close_keeps_the_channel_when_the_creator_cannot_be_reached(db):
    """ログ先も作成者の DM も使えないときは、空のまま削除せずチャンネルを残す。"""
    opened = await _open_ticket(db)
    guild = FakeGuild()  # 作成者はサーバーに居ない
    staff = FakeMember(guild, member_id=STAFF, manage_channels=True)
    guild.members.append(staff)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    client = FakeClient(db, guild=guild)
    client.fetch_user = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "no"))
    interaction = _interaction(client, guild, staff, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert channel.deleted == []
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "チャンネルは残しました"
    assert "会話ログ（Transcript）を保存できませんでした" in embed.description
    stored = await ticket_service.get_by_channel(db, opened.channel_id)
    assert stored is not None and stored.status == "closed"


async def test_close_with_a_public_log_and_no_dm_asks_to_recheck_the_settings(db):
    """公開ログしか無く、作成者にも送れないときは、設定の見直しまで案内する。"""
    await _open_ticket(db)
    guild = FakeGuild()
    await _with_log_channel(db, guild, public=True)
    creator = FakeMember(guild)
    creator.send = AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no"))
    guild.members.append(creator)
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    channel.messages.append(_history_message("相談内容"))
    interaction = _interaction(FakeClient(db), guild, creator, channel=channel)

    await TicketCloseView().confirm_close(interaction)

    assert channel.deleted == []
    details = interaction.followup.send.await_args.kwargs["embed"].description or ""
    assert "ログCHと作成者の DM 設定を確認" in details


async def test_find_status_message_skips_messages_it_cannot_use(db):
    """Bot 以外の投稿や Embed の無い投稿は飛ばして、案内 Embed だけを返す。"""
    guild = FakeGuild()
    channel = FakeChannel(CHANNEL_ID, guild=guild)
    other = SimpleNamespace(author=SimpleNamespace(id=CREATOR, display_name="作成者"), embeds=[discord.Embed()])
    plain = SimpleNamespace(author=SimpleNamespace(id=BOT_ID, display_name="Bot"), embeds=[])
    status = SimpleNamespace(
        author=SimpleNamespace(id=BOT_ID, display_name="Bot"),
        embeds=[discord.Embed().set_footer(text="チケット ID: 1")],
        edit=AsyncMock(),
    )
    channel.messages.extend([other, plain, status])

    assert await tickets_module.find_status_message(FakeClient(db, guild=guild), channel) is status
