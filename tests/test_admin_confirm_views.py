"""管理 Cog の確認 UI（理由 Modal・ロック実行時の権限再検証）のテスト。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.admin import LockConfirmView, ReasonModal
from services import view_state

GUILD = 99


def _member(*, permissions: discord.Permissions, member_id: int = 42) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = False
    member.guild_permissions = permissions
    member.mention = f"<@{member_id}>"
    return member


def _interaction(bot, *, user, guild, message=None, channel=None):
    return SimpleNamespace(
        client=bot,
        user=user,
        guild=guild,
        message=message,
        channel=channel,
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=lambda: False,
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def test_reason_modal_updates_confirm_embed_without_message(bot, db):
    """Modal 送信で interaction.message が無くても、確認 Embed の理由が更新される。"""
    await view_state.save(
        db,
        message_id=9001,
        guild_id=GUILD,
        kind="ban_confirm",
        payload={"user_id": 7, "reason": "旧い理由"},
    )
    confirm_message = MagicMock()
    confirm_message.edit = AsyncMock()
    channel = MagicMock()
    channel.fetch_message = AsyncMock(return_value=confirm_message)
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(ban_members=True)),
        guild=SimpleNamespace(id=GUILD),
        message=None,  # Modal 送信には元のメッセージが付かない経路
        channel=channel,
    )
    modal = ReasonModal(bot, message_id=9001, label="BAN", kind="ban_confirm")
    modal.reason_input._value = "新しい理由"
    await modal.on_submit(interaction)

    state = await view_state.get(db, 9001)
    assert state is not None and state.payload.get("reason") == "新しい理由"
    confirm_message.edit.assert_awaited_once()
    embed = confirm_message.edit.await_args.kwargs["embed"]
    assert "新しい理由" in embed.description


async def test_lock_execute_rechecks_channel_permission(bot, db):
    """ギルド権限はあっても対象チャンネルの権限が無い人の実行は止まる。"""
    await view_state.save(
        db,
        message_id=9002,
        guild_id=GUILD,
        kind="lock_confirm",
        payload={"channel_id": 555, "actor_id": 42},
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 555
    channel.mention = "<#555>"
    channel.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True, manage_channels=False))
    channel.set_permissions = AsyncMock()
    guild = SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel))
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(manage_channels=True)),
        guild=guild,
        message=SimpleNamespace(id=9002),
    )
    view = LockConfirmView(bot)
    await view.children[0].callback(interaction)

    channel.set_permissions.assert_not_awaited()
    # 確認は終了し、状態も残らない。
    assert await view_state.get(db, 9002) is None
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "権限がありません" in embed.description


async def test_lock_execute_rejects_non_member_channel_permission_problem(bot, db):
    """対象チャンネルが見えない実行者でも、ロックは実行されない。"""
    await view_state.save(
        db,
        message_id=9003,
        guild_id=GUILD,
        kind="lock_confirm",
        payload={"channel_id": 556, "actor_id": 42},
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 556
    channel.mention = "<#556>"
    channel.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=False, manage_channels=False))
    channel.set_permissions = AsyncMock()
    guild = SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel))
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(manage_channels=True)),
        guild=guild,
        message=SimpleNamespace(id=9003),
    )
    view = LockConfirmView(bot)
    await view.children[0].callback(interaction)

    channel.set_permissions.assert_not_awaited()
    assert await view_state.get(db, 9003) is None
