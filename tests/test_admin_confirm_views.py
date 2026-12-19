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


def test_confirm_embed_marks_the_reason_as_optional():
    from cogs.admin.confirm import confirm_embed

    embed = confirm_embed("ban_confirm", {"user_id": 7, "reason": "荒らし"})
    assert embed.description is not None
    assert "対象: <@7>" in embed.description
    assert "処置: BAN" in embed.description
    assert "理由: 荒らし" in embed.description
    assert "理由は任意" in embed.description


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
    # 初回応答は保存・取得より前に defer される（3 秒期限対策）。
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    # Embed だけ更新し、ボタンは付け直さない（終了済み確認への死んだボタンの復活防止）。
    assert "view" not in confirm_message.edit.await_args.kwargs


async def test_reason_modal_prefers_attached_message(bot, db):
    """interaction.message がある場合は履歴取得なしで直接編集する。"""
    await view_state.save(
        db,
        message_id=9004,
        guild_id=GUILD,
        kind="ban_confirm",
        payload={"user_id": 7, "reason": "旧い理由"},
    )
    confirm_message = MagicMock()
    confirm_message.id = 9004
    confirm_message.edit = AsyncMock()
    channel = MagicMock()
    channel.fetch_message = AsyncMock(side_effect=AssertionError("fetchしてはいけない"))
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(ban_members=True)),
        guild=SimpleNamespace(id=GUILD),
        message=confirm_message,
        channel=channel,
    )
    modal = ReasonModal(bot, message_id=9004, label="BAN", kind="ban_confirm")
    modal.reason_input._value = "新しい理由"
    await modal.on_submit(interaction)

    confirm_message.edit.assert_awaited_once()
    channel.fetch_message.assert_not_awaited()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "理由を更新しました" in embed.title


async def test_reason_modal_warns_when_refresh_fails(bot, db):
    """表示更新に失敗しても、理由が保存済みであることと表示が古いままであることを伝える。"""
    await view_state.save(
        db,
        message_id=9005,
        guild_id=GUILD,
        kind="ban_confirm",
        payload={"user_id": 7, "reason": "旧い理由"},
    )
    channel = MagicMock()
    channel.fetch_message = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Internal Server Error"), "oops")
    )
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(ban_members=True)),
        guild=SimpleNamespace(id=GUILD),
        message=None,
        channel=channel,
    )
    modal = ReasonModal(bot, message_id=9005, label="BAN", kind="ban_confirm")
    modal.reason_input._value = "新しい理由"
    await modal.on_submit(interaction)

    state = await view_state.get(db, 9005)
    assert state is not None and state.payload.get("reason") == "新しい理由"
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "確認画面を更新できませんでした" in embed.title


async def test_reason_modal_does_not_overwrite_cancel_during_fetch(bot, db):
    """取得の間にキャンセルされた確認を、実行できる表示で上書きしない。"""
    await view_state.save(
        db,
        message_id=9006,
        guild_id=GUILD,
        kind="ban_confirm",
        payload={"user_id": 7, "reason": "旧い理由"},
    )
    confirm_message = MagicMock()
    confirm_message.edit = AsyncMock()

    async def _fetch_then_cancel(message_id):
        await view_state.delete(db, 9006)
        return confirm_message

    channel = MagicMock()
    channel.fetch_message = AsyncMock(side_effect=_fetch_then_cancel)
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(ban_members=True)),
        guild=SimpleNamespace(id=GUILD),
        message=None,
        channel=channel,
    )
    modal = ReasonModal(bot, message_id=9006, label="BAN", kind="ban_confirm")
    modal.reason_input._value = "新しい理由"
    await modal.on_submit(interaction)

    confirm_message.edit.assert_not_awaited()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "すでに終了しています" in embed.title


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
