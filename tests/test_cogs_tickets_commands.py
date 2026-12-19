"""チケットの管理コマンド（`/ticket add`・`remove`・`unclaim`・`close`・`status`・`panel`）の重要分岐。

カバレッジ ratchet 第 3 弾。次の「失敗したときの振る舞い」が変わる分岐だけを固定する。

- チケットチャンネル外・終了済みチケットでの拒否
- 権限ゲート（作成者・スタッフ・実行者自身・Bot）と、設定を読めないときの fail-closed
- 個別権限の付与・解除と、Discord 側の拒否（`Forbidden` / `HTTPException`）時の応答
- 担当解除の競合（実行直前に終了された）と、案内 Embed の更新
- `/ticket panel` の設置前検証（権限・入力・ロール）と、登録失敗時の投稿の取り消し

Discord のオブジェクトは API を呼ばない偽物（`MagicMock(spec=...)`）で置き換え、DB は実物を使う。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import tickets as tickets_module
from services import guild_settings
from services import tickets as ticket_service

GUILD = 700
CHANNEL = 1400
OTHER_CHANNEL = 1401
CREATOR = 5
STAFF = 7
OUTSIDER = 9
BOT_ID = 999
SUPPORT_ROLE = 500000000000000021
ADMIN_ROLE = 500000000000000024


# --------------------------------------------------------------------------- #
# 偽の Discord オブジェクト
# --------------------------------------------------------------------------- #
def _response(status: int, reason: str) -> SimpleNamespace:
    """`discord.HTTPException` が読む `status` / `reason` を持つ応答。"""
    return SimpleNamespace(status=status, reason=reason)


def _permissions(**granted: bool) -> discord.Permissions:
    """`permissions_for()` が返す実物の `discord.Permissions`。"""
    base = {
        "view_channel": True,
        "send_messages": True,
        "embed_links": True,
        "read_message_history": True,
        "manage_channels": True,
    }
    base.update(granted)
    return discord.Permissions(**base)


def _role(
    role_id: int = SUPPORT_ROLE,
    *,
    position: int = 10,
    managed: bool = False,
    default: bool = False,
    administrator: bool = False,
) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = f"ロール{role_id}"
    role.mention = f"<@&{role_id}>"
    role.position = position
    role.managed = managed
    role.is_default.return_value = default
    role.permissions = discord.Permissions(administrator=administrator)
    return role


def _member(
    member_id: int,
    *,
    manage_channels: bool = False,
    administrator: bool = False,
    roles: list | None = None,
    top_position: int = 30,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.display_name = f"member{member_id}"
    member.nick = None
    member.bot = False
    member.roles = roles or []
    member.top_role = SimpleNamespace(position=top_position, name=f"上位{top_position}")
    member.guild_permissions = discord.Permissions(administrator=administrator, manage_channels=manage_channels)
    return member


class _History:
    """`channel.history()` の非同期イテレータ（渡されたメッセージを古い順に返す）。"""

    def __init__(self, messages: list) -> None:
        self._messages = list(messages)

    def __aiter__(self) -> _History:
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)


def _channel(
    channel_id: int = CHANNEL,
    *,
    name: str = "ticket-0001-tester",
    permissions: dict[str, bool] | None = None,
    messages: list | None = None,
) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = name
    channel.mention = f"<#{channel_id}>"
    channel.category = None
    channel.overwrites = {}
    granted = permissions or {}
    channel.permissions_for = lambda member: _permissions(**granted)
    channel.set_permissions = AsyncMock()
    channel.send = AsyncMock(return_value=SimpleNamespace(id=1234, edit=AsyncMock(), delete=AsyncMock()))
    channel.delete = AsyncMock()
    channel.edit = AsyncMock()
    channel.history = MagicMock(side_effect=lambda **_kwargs: _History(messages or []))
    return channel


def _voice_channel(channel_id: int = CHANNEL) -> MagicMock:
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = channel_id
    channel.name = "通話"
    channel.mention = f"<#{channel_id}>"
    return channel


def _guild(*, me: MagicMock | None = None, roles: list | None = None, channels: list | None = None) -> MagicMock:
    guild = MagicMock()
    guild.id = GUILD
    guild.name = "テストサーバー"
    guild.owner_id = 1
    guild.me = me if me is not None else _member(BOT_ID, manage_channels=True, top_position=50)
    guild.roles = roles or [_role(SUPPORT_ROLE), _role(ADMIN_ROLE, position=30)]
    guild.members = []
    guild.default_role = _role(GUILD, position=0, default=True)
    guild.get_role = lambda role_id: next((role for role in guild.roles if role.id == role_id), None)
    guild.get_channel = lambda channel_id: next(
        (channel for channel in (channels or []) if channel.id == channel_id), None
    )
    guild.get_member = lambda member_id: next((member for member in guild.members if member.id == member_id), None)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(_response(404, "Not Found"), "unknown member"))
    guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(_response(404, "Not Found"), "unknown channel"))
    return guild


def _client(db, *, user_id: int = BOT_ID) -> SimpleNamespace:
    """`ctx.bot`（DB と Bot のユーザーだけを持つ）。"""
    return SimpleNamespace(db=db, user=SimpleNamespace(id=user_id))


def _ctx(*, bot, guild, channel, author, interaction=None) -> SimpleNamespace:
    guild.members = [member for member in guild.members if member.id != author.id] + [author]
    return SimpleNamespace(
        bot=bot,
        guild=guild,
        channel=channel,
        author=author,
        reply=AsyncMock(),
        send=AsyncMock(),
        interaction=interaction,
    )


def _embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _button_ids(view: discord.ui.View) -> set[str]:
    """確認 View のボタン（`custom_id`）を集合で返す。"""
    return {item.custom_id for item in view.children if isinstance(item, discord.ui.Button)}


def _reply_embed(ctx: SimpleNamespace) -> discord.Embed:
    assert ctx.reply.await_args is not None, "返信していない"
    return ctx.reply.await_args.kwargs["embed"]


async def _open_ticket(db, *, channel_id: int = CHANNEL, user_id: int = CREATOR) -> ticket_service.Ticket:
    ticket = await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=channel_id, user_id=user_id)
    assert ticket is not None
    return ticket


def _status_message(ticket: ticket_service.Ticket) -> MagicMock:
    """チケット冒頭の案内 Embed（フッターに「チケット ID」）を持つ Bot の投稿。"""
    embed = tickets_module.ticket_status_embed(ticket, number=1, channel_name="ticket-0001-tester")
    message = MagicMock(spec=discord.Message)
    message.author = SimpleNamespace(id=BOT_ID)
    message.embeds = [embed]
    message.edit = AsyncMock()
    return message


# --------------------------------------------------------------------------- #
# `/ticket`（サブコマンドの案内）
# --------------------------------------------------------------------------- #
async def test_ticket_group_explains_the_subcommands(bot):
    cog = bot.get_cog("Tickets")
    guild = _guild()
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=_channel(), author=_member(STAFF))

    await cog.ticket.callback(cog, ctx)

    text = _embed_text(_reply_embed(ctx))
    assert "チケットの使い方" in text
    assert "/ticket panel" in text and "/ticket close" in text
    assert ctx.reply.await_args.kwargs["mention_author"] is False


# --------------------------------------------------------------------------- #
# `/ticket add`
# --------------------------------------------------------------------------- #
async def test_add_outside_a_ticket_channel_is_refused(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    author = _member(STAFF, manage_channels=True)
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=author)

    await cog.add.callback(cog, ctx, _member(OUTSIDER))

    assert "チケットではありません" in _embed_text(_reply_embed(ctx))
    channel.set_permissions.assert_not_awaited()


async def test_add_is_refused_for_a_closed_ticket(bot, db):
    """終了済みチケットのチャンネルに権限を足さない（閉じた会話を開け直さない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    await ticket_service.close_ticket(db, CHANNEL, CREATOR)
    author = _member(STAFF, manage_channels=True)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=author)

    await cog.add.callback(cog, ctx, _member(OUTSIDER))

    assert "チケットではありません" in _embed_text(_reply_embed(ctx))
    channel.set_permissions.assert_not_awaited()


async def test_add_reports_a_channel_that_is_not_text(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _voice_channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    author = _member(STAFF, manage_channels=True)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=author)

    await cog.add.callback(cog, ctx, _member(OUTSIDER))

    assert "テキストチャンネルではありません" in _embed_text(_reply_embed(ctx))


async def test_add_reports_when_the_bot_cannot_manage_the_channel(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    channel.set_permissions = AsyncMock(
        side_effect=discord.Forbidden(_response(403, "Forbidden"), "missing permissions")
    )
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    author = _member(STAFF, manage_channels=True)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=author)

    await cog.add.callback(cog, ctx, _member(OUTSIDER))

    assert "「チャンネルの管理」権限がありません" in _embed_text(_reply_embed(ctx))


async def test_add_grants_view_and_send_permissions(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    author = _member(STAFF, manage_channels=True)
    added = _member(OUTSIDER)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=author)

    await cog.add.callback(cog, ctx, added)

    args, kwargs = channel.set_permissions.await_args
    assert args == (added,)
    assert kwargs["view_channel"] is True
    assert kwargs["send_messages"] is True
    assert kwargs["read_message_history"] is True
    assert str(author) in kwargs["reason"]
    assert "メンバーを追加しました" in _embed_text(_reply_embed(ctx))


# --------------------------------------------------------------------------- #
# `/ticket remove`
# --------------------------------------------------------------------------- #
async def test_remove_outside_a_text_channel_does_nothing(bot):
    """テキスト以外（通話チャンネル等）では権限を触らず、何も返さない。"""
    cog = bot.get_cog("Tickets")
    channel = _voice_channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.remove.callback(cog, ctx, _member(OUTSIDER))

    ctx.reply.assert_not_awaited()


async def test_remove_outside_a_ticket_is_refused(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.remove.callback(cog, ctx, _member(OUTSIDER))

    assert "チケットではありません" in _embed_text(_reply_embed(ctx))
    channel.set_permissions.assert_not_awaited()


async def test_remove_refuses_the_ticket_creator(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.remove.callback(cog, ctx, _member(CREATOR))

    text = _embed_text(_reply_embed(ctx))
    assert "作成者は外せません" in text
    channel.set_permissions.assert_not_awaited()


async def test_remove_refuses_the_bot_itself(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.remove.callback(cog, ctx, guild.me)

    assert "Bot 自身は外せません" in _embed_text(_reply_embed(ctx))
    channel.set_permissions.assert_not_awaited()


async def test_remove_refuses_the_runner_to_lock_themselves_out(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    author = _member(STAFF, manage_channels=True)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=author)

    await cog.remove.callback(cog, ctx, author)

    assert "自分自身は外せません" in _embed_text(_reply_embed(ctx))
    channel.set_permissions.assert_not_awaited()


async def test_remove_clears_only_the_individual_overwrite(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    author = _member(STAFF, manage_channels=True)
    removed = _member(OUTSIDER)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=author)

    await cog.remove.callback(cog, ctx, removed)

    args, kwargs = channel.set_permissions.await_args
    assert args == (removed,)
    # ロール由来の権限は消せないので、個別上書きの解除だけを行う。
    assert kwargs["overwrite"] is None
    text = _embed_text(_reply_embed(ctx))
    assert "メンバーを外しました" in text
    assert "ロールを外さない限り閲覧できます" in text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (discord.Forbidden(_response(403, "Forbidden"), "no"), "「チャンネルの管理」権限がありません"),
        (discord.HTTPException(_response(500, "Server Error"), "boom"), "時間をおいて再試行してください"),
    ],
)
async def test_remove_reports_a_failed_overwrite_removal(bot, db, error, expected):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    channel.set_permissions = AsyncMock(side_effect=error)
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.remove.callback(cog, ctx, _member(OUTSIDER))

    assert expected in _embed_text(_reply_embed(ctx))


# --------------------------------------------------------------------------- #
# `/ticket unclaim`
# --------------------------------------------------------------------------- #
async def test_unclaim_outside_a_text_channel_does_nothing(bot):
    cog = bot.get_cog("Tickets")
    channel = _voice_channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.unclaim.callback(cog, ctx)

    ctx.reply.assert_not_awaited()


async def test_unclaim_outside_a_ticket_is_refused(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.unclaim.callback(cog, ctx)

    assert "チケットではありません" in _embed_text(_reply_embed(ctx))


async def test_unclaim_reports_a_ticket_without_a_claimant(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.unclaim.callback(cog, ctx)

    assert "担当者は未設定です" in _embed_text(_reply_embed(ctx))


async def test_unclaim_refuses_another_members_claim_without_staff(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL, STAFF)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(OUTSIDER))

    await cog.unclaim.callback(cog, ctx)

    text = _embed_text(_reply_embed(ctx))
    assert "権限がありません" in text
    assert f"<@{STAFF}>" in text
    stored = await ticket_service.get_by_channel(db, CHANNEL)
    assert stored is not None and stored.claimed_by == STAFF


async def test_staff_can_unclaim_and_the_status_embed_is_reset(bot, db):
    cog = bot.get_cog("Tickets")
    guild = _guild()
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL, STAFF)
    await guild_settings.update_settings(db, GUILD, admin_role_ids=[ADMIN_ROLE])
    stored = await ticket_service.get_by_channel(db, CHANNEL)
    assert stored is not None
    status = _status_message(stored)
    channel = _channel(messages=[status])
    guild.get_channel = lambda channel_id: channel if channel_id == CHANNEL else None
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(OUTSIDER, roles=[_role(ADMIN_ROLE)]))

    await cog.unclaim.callback(cog, ctx)

    # 管理者ロール持ち（設定済み）はスタッフとして解除できる。
    refreshed = status.edit.await_args.kwargs["embed"]
    assert "🙋 未担当" in _embed_text(refreshed)
    assert "担当を外しました" in _embed_text(_reply_embed(ctx))
    stored = await ticket_service.get_by_channel(db, CHANNEL)
    assert stored is not None and stored.claimed_by is None


async def test_unclaim_reports_a_ticket_closed_between_the_read_and_the_update(bot, db, monkeypatch):
    """確認した直後に閉じられたチケットは、成功と偽らず「すでに終了」と返す。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    await ticket_service.claim(db, CHANNEL, STAFF)
    original = ticket_service.get_by_channel
    calls = 0

    async def racing_get_by_channel(database, channel_id):
        nonlocal calls
        ticket = await original(database, channel_id)
        calls += 1
        if calls == 1:
            # コマンドの確認と解除の間に、別のスタッフがチケットを閉じた。
            await ticket_service.close_ticket(database, channel_id, STAFF)
        return ticket

    monkeypatch.setattr(tickets_module.ticket_service, "get_by_channel", racing_get_by_channel)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.unclaim.callback(cog, ctx)

    assert "担当を外せません" in _embed_text(_reply_embed(ctx))
    assert calls >= 2, "解除の直前に DB から読み直している"


# --------------------------------------------------------------------------- #
# `/ticket close`
# --------------------------------------------------------------------------- #
async def test_close_outside_a_ticket_is_refused(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(CREATOR))

    await cog.close.callback(cog, ctx)

    assert "チケットではありません" in _embed_text(_reply_embed(ctx))
    assert "view" not in ctx.reply.await_args.kwargs


async def test_close_is_refused_for_someone_who_is_not_the_creator_or_staff(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(OUTSIDER))

    await cog.close.callback(cog, ctx)

    assert "権限がありません" in _embed_text(_reply_embed(ctx))
    assert "view" not in ctx.reply.await_args.kwargs


async def test_close_by_the_creator_asks_for_confirmation(bot, db):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(CREATOR))

    await cog.close.callback(cog, ctx)

    text = _embed_text(_reply_embed(ctx))
    assert "チケットを閉じますか？" in text
    assert "ticket-0001-tester" in text
    assert _button_ids(ctx.reply.await_args.kwargs["view"]) == {"tickets:close:confirm", "tickets:close:cancel"}


async def test_close_is_allowed_for_a_configured_moderator_role(bot, db):
    """「チャンネルの管理」が無くても、`/setup` の管理者/Mod ロール持ちは閉じられる。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    await guild_settings.update_settings(db, GUILD, admin_role_ids=[ADMIN_ROLE])
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, roles=[_role(ADMIN_ROLE)]))

    await cog.close.callback(cog, ctx)

    assert _button_ids(ctx.reply.await_args.kwargs["view"]) == {"tickets:close:confirm", "tickets:close:cancel"}


async def test_close_fails_closed_when_the_settings_cannot_be_read(bot, db, monkeypatch):
    """設定を読めないときはスタッフ扱いにしない（権限の取り違えで閉じさせない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(tickets_module.guild_settings, "get_settings", broken)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, roles=[_role(ADMIN_ROLE)]))

    await cog.close.callback(cog, ctx)

    assert "権限がありません" in _embed_text(_reply_embed(ctx))


# --------------------------------------------------------------------------- #
# `/ticket status`
# --------------------------------------------------------------------------- #
async def test_status_counts_open_claimed_and_unclaimed_tickets(bot, db):
    cog = bot.get_cog("Tickets")
    guild = _guild()
    channel = _channel()
    await _open_ticket(db, channel_id=CHANNEL)
    await _open_ticket(db, channel_id=OTHER_CHANNEL, user_id=OUTSIDER)
    await ticket_service.claim(db, CHANNEL, STAFF)
    await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=CHANNEL + 2, user_id=11)
    await ticket_service.close_ticket(db, CHANNEL + 2, 11)
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.status.callback(cog, ctx)

    text = _embed_text(_reply_embed(ctx))
    assert "現在開いているチケット: **2** 件" in text
    assert "対応中（担当者あり）: 1 件" in text
    assert "未担当: 1 件" in text


async def test_status_is_zero_without_tickets(bot, db):
    cog = bot.get_cog("Tickets")
    guild = _guild()
    ctx = _ctx(bot=_client(db), guild=guild, channel=_channel(), author=_member(STAFF, manage_channels=True))

    await cog.status.callback(cog, ctx)

    text = _embed_text(_reply_embed(ctx))
    assert "現在開いているチケット: **0** 件" in text
    assert "未担当: 0 件" in text


# --------------------------------------------------------------------------- #
# `/ticket panel`（設置前の検証と登録失敗）
# --------------------------------------------------------------------------- #
async def test_panel_refuses_a_channel_that_is_not_text(bot):
    cog = bot.get_cog("Tickets")
    guild = _guild()
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=_voice_channel(), author=_member(STAFF, manage_channels=True))

    await cog.panel.callback(cog, ctx, None, None, None, None, None)

    assert "テキストチャンネルを指定してください" in _embed_text(_reply_embed(ctx))


async def test_panel_refuses_a_channel_the_runner_cannot_post_in(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel(permissions={"send_messages": False})
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.panel.callback(cog, ctx, None, None, None, None, None)

    text = _embed_text(_reply_embed(ctx))
    assert "「投稿する」権限がありません" in text
    channel.send.assert_not_awaited()


async def test_panel_refuses_a_channel_the_bot_cannot_post_in(bot):
    """Bot 側の投稿権限は、実行者の権限と別に見る（実行者だけ確認して失敗しない）。"""
    cog = bot.get_cog("Tickets")
    me = _member(BOT_ID, manage_channels=True)

    def permissions_for(member):
        if member is me:
            return _permissions(send_messages=False)
        return _permissions()

    channel = _channel()
    channel.permissions_for = permissions_for
    guild = _guild(me=me, channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.panel.callback(cog, ctx, None, None, None, None, None)

    text = _embed_text(_reply_embed(ctx))
    assert "Bot がこのチャンネルに投稿できません" in text
    channel.send.assert_not_awaited()


@pytest.mark.parametrize(
    ("title", "description", "expected"),
    [
        ("あ" * (ticket_service.MAX_TITLE + 1), None, "タイトルは"),
        (None, "あ" * (ticket_service.MAX_DESCRIPTION + 1), "説明文は"),
    ],
)
async def test_panel_rejects_text_that_is_too_long(bot, title, description, expected):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.panel.callback(cog, ctx, None, None, None, title, description)

    assert expected in _embed_text(_reply_embed(ctx))
    channel.send.assert_not_awaited()


async def test_panel_reports_support_roles_it_cannot_find(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    await cog.panel.callback(cog, ctx, None, None, "<@&123456789012345678>", None, None)

    text = _embed_text(_reply_embed(ctx))
    assert "ロールが見つかりません" in text
    assert "123456789012345678" in text
    channel.send.assert_not_awaited()


async def test_panel_reports_warnings_without_blocking_the_install(bot, db):
    """Bot より上のロールは警告だけを添えて設置する（通知が届かない設定に気づかせる）。"""
    cog = bot.get_cog("Tickets")
    high = _role(SUPPORT_ROLE, position=80)
    channel = _channel()
    guild = _guild(roles=[high], channels=[channel])
    ctx = _ctx(
        bot=_client(db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True, top_position=90)
    )

    await cog.panel.callback(cog, ctx, None, None, f"<@&{SUPPORT_ROLE}>", None, None)

    channel.send.assert_awaited_once()
    text = _embed_text(_reply_embed(ctx))
    assert "設置しました" in text
    assert "⚠️ 注意" in text


async def test_panel_deletes_the_message_when_registration_raises(bot, monkeypatch):
    """登録できなかったパネルは投稿を残さない（押しても作成できない案内になるため）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(tickets_module.ticket_service, "create_panel", broken)

    await cog.panel.callback(cog, ctx, None, None, f"<@&{SUPPORT_ROLE}>", None, None)

    channel.send.return_value.delete.assert_awaited_once()
    assert "パネルの登録に失敗しました" in _embed_text(_reply_embed(ctx))


async def test_panel_reports_a_registration_error_and_survives_a_failed_cleanup(bot, monkeypatch):
    """登録の検証エラーは理由を返し、その後の削除が失敗しても応答は続ける。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    channel.send.return_value.delete = AsyncMock(
        side_effect=discord.HTTPException(_response(500, "Server Error"), "boom")
    )
    guild = _guild(channels=[channel])
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=channel, author=_member(STAFF, manage_channels=True))

    async def invalid(*_args, **_kwargs):
        raise ValueError("このパネルは登録できません。")

    monkeypatch.setattr(tickets_module.ticket_service, "create_panel", invalid)

    await cog.panel.callback(cog, ctx, None, None, f"<@&{SUPPORT_ROLE}>", None, None)

    assert "このパネルは登録できません。" in _embed_text(_reply_embed(ctx))


# --------------------------------------------------------------------------- #
# 入口の最終防衛（チャンネル・実行者の欠落）
# --------------------------------------------------------------------------- #
async def test_add_without_a_channel_does_nothing(bot):
    """`ctx.channel` が無い（DM など）ときは、DB も見ずに何もしない。"""
    cog = bot.get_cog("Tickets")
    guild = _guild()
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=None, author=_member(STAFF, manage_channels=True))

    await cog.add.callback(cog, ctx, _member(OUTSIDER))

    ctx.reply.assert_not_awaited()


async def test_close_without_a_channel_does_nothing(bot):
    cog = bot.get_cog("Tickets")
    guild = _guild()
    ctx = _ctx(bot=_client(bot.db), guild=guild, channel=None, author=_member(CREATOR))

    await cog.close.callback(cog, ctx)

    ctx.reply.assert_not_awaited()


async def test_close_does_nothing_for_a_user_outside_the_guild(bot, db):
    """サーバー外のユーザー（`discord.User`）では、権限の案内もせずに戻る。オーナーは誤解を招くため。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild(channels=[channel])
    await _open_ticket(db)
    outsider = MagicMock(spec=discord.User)
    outsider.id = OUTSIDER
    ctx = _ctx(bot=_client(db), guild=guild, channel=channel, author=outsider)

    await cog.close.callback(cog, ctx)

    ctx.reply.assert_not_awaited()


def test_can_manage_tickets_requires_a_guild_member():
    """`discord.User`（サーバーのメンバーでない）は、権限を持っていても設置・編集できない。"""
    assert tickets_module._can_manage_tickets(None) is False
    assert tickets_module._can_manage_tickets(SimpleNamespace(guild_permissions=discord.Permissions.all())) is False
