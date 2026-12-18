"""Mixin 間で呼び合うメソッド・属性の型宣言（実行時は空の土台）。

Mixin は互いを import せず、`self` 経由で呼び合う。型チェックのときだけ `AdminBase` に
相手側のメソッドを宣言し、循環 import を避ける。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio

    import discord
    from discord.ext import commands

    from main import DiscordBot

    class AdminBase(commands.Cog):
        bot: DiscordBot
        _views: list[discord.ui.View]
        _finalize_tasks: set[asyncio.Task[str]]

        async def _apply_warn_escalation(self, guild: discord.Guild, member: discord.Member) -> str | None: ...

        async def _log_punishment(
            self, guild: discord.Guild, action: str, user_id: int, moderator_id: int, reason: str
        ) -> None: ...

else:

    class AdminBase:
        """実行時の土台（属性は各 Mixin と `cog.py` の `Admin` が持つ）。"""
