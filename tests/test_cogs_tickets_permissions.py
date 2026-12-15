"""チケットの担当・クローズの権限検証（スタッフだけが操作できる）と表示の境界。

チケットのボタンは永続（`timeout=None`）で、チケットチャンネルを見られる人なら誰でも押せる。
そのため「作成者は担当者になれない」「スタッフ以外は担当・クローズできない」を毎回検証する
必要がある。ここでは偽の Interaction でハンドラを直接呼び、拒否時の日本語応答と、
DB が書き換わらないことを固定する。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import tickets as tickets_module
from services import tickets as ticket_service

GUILD = 700
CHANNEL_ID = 800
CREATOR = 5
STAFF = 7
OUTSIDER = 9


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _member(
    member_id: int, *, manage_channels: bool = False, administrator: bool = False, roles: list | None = None
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.roles = roles or []
    member.display_name = f"member{member_id}"
    member.guild_permissions = SimpleNamespace(administrator=administrator, manage_channels=manage_channels)
    return member


def _channel(channel_id: int = CHANNEL_ID, *, name: str = "ticket-0001-report") -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = name
    channel.mention = f"<#{channel_id}>"
    channel.delete = AsyncMock()
    channel.edit = AsyncMock()
    channel.send = AsyncMock()
    channel.permissions_for = lambda _member: SimpleNamespace(
        view_channel=True, send_messages=True, manage_messages=True, manage_channels=True, embed_links=True
    )
    return channel


def _interaction(user: MagicMock, *, db, channel=None, guild=None) -> SimpleNamespace:
    return SimpleNamespace(
        user=user,
        guild=guild or SimpleNamespace(id=GUILD),
        guild_id=GUILD,
        channel=channel or _channel(),
        client=SimpleNamespace(db=db),
        data={},
        message=None,
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=lambda: False,
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


def _sent_embed(interaction: SimpleNamespace) -> discord.Embed:
    if interaction.response.send_message.await_args is not None:
        return interaction.response.send_message.await_args.kwargs["embed"]
    return interaction.followup.send.await_args.kwargs["embed"]


async def _open_ticket(db) -> ticket_service.Ticket:
    ticket = await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=CHANNEL_ID, user_id=CREATOR)
    assert ticket is not None
    return ticket


async def test_creator_cannot_claim_their_own_ticket(bot, db):
    await _open_ticket(db)
    view = tickets_module.TicketControlView()
    interaction = _interaction(_member(CREATOR, manage_channels=True), db=db)

    await view.claim_ticket(interaction)

    embed = _sent_embed(interaction)
    assert "作成者は担当者になれません" in _text(embed)
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None


async def test_outsider_cannot_claim(bot, db):
    await _open_ticket(db)
    view = tickets_module.TicketControlView()
    interaction = _interaction(_member(OUTSIDER), db=db)

    await view.claim_ticket(interaction)

    embed = _sent_embed(interaction)
    assert "スタッフ専用" in _text(embed)
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by is None


async def test_staff_can_claim(bot, db):
    await _open_ticket(db)
    view = tickets_module.TicketControlView()
    interaction = _interaction(_member(STAFF, manage_channels=True), db=db)

    await view.claim_ticket(interaction)

    embed = _sent_embed(interaction)
    assert "担当者になりました" in _text(embed)
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by == STAFF


async def test_admin_role_from_settings_can_claim(bot, db):
    """「チャンネルの管理」が無くても、`/setup` の管理者/Mod ロール持ちはスタッフ。"""
    from services.guild_settings import update_settings

    await update_settings(db, GUILD, admin_role_ids=[123])
    await _open_ticket(db)
    view = tickets_module.TicketControlView()
    role = SimpleNamespace(id=123)
    interaction = _interaction(_member(STAFF, roles=[role]), db=db)

    await view.claim_ticket(interaction)

    embed = _sent_embed(interaction)
    assert "担当者になりました" in _text(embed)


async def test_outsider_cannot_open_the_close_confirmation(bot, db):
    await _open_ticket(db)
    view = tickets_module.TicketControlView()
    interaction = _interaction(_member(OUTSIDER), db=db)

    await view.request_close(interaction)

    embed = _sent_embed(interaction)
    assert embed.color == discord.Color.red()
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"


async def test_creator_can_open_the_close_confirmation(bot, db):
    await _open_ticket(db)
    view = tickets_module.TicketControlView()
    interaction = _interaction(_member(CREATOR), db=db)

    await view.request_close(interaction)

    embed = _sent_embed(interaction)
    assert "チケットを閉じますか？" in _text(embed)
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True


async def test_outsider_cannot_confirm_the_close(bot, db):
    await _open_ticket(db)
    view = tickets_module.TicketCloseView()
    interaction = _interaction(_member(OUTSIDER), db=db)

    await view.confirm_close(interaction)

    embed = _sent_embed(interaction)
    assert embed.color == discord.Color.red()
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"
    interaction.channel.delete.assert_not_awaited()


async def test_cancel_close_keeps_the_ticket(bot, db):
    await _open_ticket(db)
    view = tickets_module.TicketCloseView()
    interaction = _interaction(_member(CREATOR), db=db)

    await view.cancel_close(interaction)

    embed = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "キャンセルしました" in _text(embed)
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.status == "open"


async def test_non_staff_cannot_unclaim_someone_else(bot, db):
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL_ID, STAFF)
    view = tickets_module.TicketUnclaimView()
    interaction = _interaction(_member(OUTSIDER), db=db)

    await view.confirm_unclaim(interaction)

    embed = _sent_embed(interaction)
    assert "権限がありません" in _text(embed)
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    stored = await ticket_service.get_by_channel(db, CHANNEL_ID)
    assert stored is not None and stored.claimed_by == STAFF


async def test_number_from_name_handles_unexpected_names():
    assert tickets_module._number_from_name("ticket-0012-user") == 12
    assert tickets_module._number_from_name("ticket-9-x") == 9
    assert tickets_module._number_from_name("general") is None
    assert tickets_module._number_from_name(None) is None
    assert tickets_module._number_from_name("ticket-1234567-too-long") is None
