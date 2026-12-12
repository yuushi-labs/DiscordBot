"""ウェルカム設定の表示・プレビューが権限なしのメンバーに開いていないこと。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands as discord_commands

from cogs.welcome import WelcomeView

GUILD = 99


def _member(*, manage_guild: bool, member_id: int = 42) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = False
    member.guild_permissions = discord.Permissions(manage_guild=manage_guild, send_messages=True)
    member.display_name = "一般メンバー"
    member.mention = f"<@{member_id}>"
    member.display_avatar = SimpleNamespace(url="https://example.com/avatar.png")
    return member


def _interaction(bot, *, user):
    guild = MagicMock()
    guild.id = GUILD
    guild.name = "テストサーバー"
    guild.member_count = 10
    guild.members = []
    guild.icon = None
    return SimpleNamespace(
        client=bot,
        user=user,
        guild=guild,
        response=SimpleNamespace(
            send_message=AsyncMock(), edit_message=AsyncMock(), defer=AsyncMock(), is_done=lambda: False
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def test_show_preview_requires_manage_guild(bot):
    view = WelcomeView()
    interaction = _interaction(bot, user=_member(manage_guild=False))
    await view.show_preview(interaction)
    # 権限エラーだけが返り、プレビュー（設定内容）は描画されない。
    interaction.response.send_message.assert_awaited_once()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "権限がありません" in embed.title


async def test_show_preview_allowed_for_manage_guild(bot):
    view = WelcomeView()
    interaction = _interaction(bot, user=_member(manage_guild=True))
    await view.show_preview(interaction)
    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.await_args.kwargs.get("ephemeral") is True


def _welcome_status_command(bot):
    cog = bot.get_cog("Welcome")
    assert cog is not None
    group = cog.welcome
    for command in group.commands:
        if command.name == "status":
            return command
    raise AssertionError("welcome status が見つかりません")


async def test_welcome_status_requires_manage_guild(bot):
    status = _welcome_status_command(bot)
    guild = MagicMock()
    guild.id = GUILD

    def _ctx(manage_guild: bool):
        return SimpleNamespace(
            author=_member(manage_guild=manage_guild),
            guild=guild,
            command=status,
            bot=bot,
            message=MagicMock(),
            channel=MagicMock(),
            interaction=None,
            prefix=".!",
            invoked_with="status",
        )

    with pytest.raises(discord_commands.MissingPermissions):
        await status.can_run(_ctx(False))
    assert await status.can_run(_ctx(True)) is True


async def test_welcome_group_requires_manage_guild(bot):
    cog = bot.get_cog("Welcome")
    assert cog is not None
    group = cog.welcome
    guild = MagicMock()
    guild.id = GUILD
    ctx = SimpleNamespace(
        author=_member(manage_guild=False),
        guild=guild,
        command=group,
        bot=bot,
        message=MagicMock(),
        channel=MagicMock(),
        interaction=None,
        prefix=".!",
        invoked_with="welcome",
    )
    with pytest.raises(discord_commands.MissingPermissions):
        await group.can_run(ctx)
