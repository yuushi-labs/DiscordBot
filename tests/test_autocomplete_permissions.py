"""autocomplete でもコマンド本体と同じ権限を確認する。"""

from __future__ import annotations

from types import SimpleNamespace

import discord

from cogs.announce import Announce
from cogs.backup.commands_snapshot import backup_id_autocomplete
from cogs.giveaway import Giveaway
from cogs.ui import autocomplete_allowed


def _interaction(
    *,
    manage_guild: bool,
    administrator: bool = False,
    user_id: int = 2,
    owner_id: int = 1,
    command: str = "backup show",
) -> SimpleNamespace:
    permissions = discord.Permissions(manage_guild=manage_guild, administrator=administrator)
    return SimpleNamespace(
        guild=SimpleNamespace(id=1, owner_id=owner_id),
        user=SimpleNamespace(id=user_id),
        permissions=permissions,
        client=SimpleNamespace(db=object()),
        command=SimpleNamespace(qualified_name=command),
    )


def test_autocomplete_allowed_requires_manage_guild_and_guild_owner_for_owner_only():
    assert autocomplete_allowed(_interaction(manage_guild=True)) is True
    assert autocomplete_allowed(_interaction(manage_guild=False, administrator=True)) is True
    assert autocomplete_allowed(_interaction(manage_guild=False)) is False
    assert autocomplete_allowed(_interaction(manage_guild=True, command="backup restore"), owner_only=True) is False
    assert (
        autocomplete_allowed(_interaction(manage_guild=True, user_id=1, command="backup delete"), owner_only=True)
        is True
    )


async def test_autocomplete_callbacks_return_nothing_without_permission():
    denied = _interaction(manage_guild=False)
    assert await backup_id_autocomplete(denied, "") == []

    fake_self = SimpleNamespace(bot=SimpleNamespace(db=object()))
    assert await Announce.announcement_id_autocomplete(fake_self, denied, "") == []
    assert await Giveaway.message_id_autocomplete(fake_self, denied, "") == []
