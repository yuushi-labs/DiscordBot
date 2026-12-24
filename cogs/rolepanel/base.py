"""Mixin 間で呼び合うメソッド・属性の型宣言（実行時は空の土台）。

Mixin は互いを import せず、`self` 経由で呼び合う。型チェックのときだけ `RolePanelBase` に
相手側のメソッドを宣言し、循環 import を避ける。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    import discord
    from discord.ext import commands

    from main import DiscordBot
    from services import rolepanel as rolepanel_service

    class RolePanelBase(commands.Cog):
        bot: DiscordBot
        _refresh_locks: dict[tuple[int, int], _RefreshLock]

        def panel_view(
            self, panel: rolepanel_service.RolePanel | None = None, guild: discord.Guild | None = None
        ) -> discord.ui.View: ...

        def _panel_lock(self, guild_id: int, short_id: int) -> AbstractAsyncContextManager[None]: ...

        async def _refresh_locked(self, guild: discord.Guild, panel: rolepanel_service.RolePanel) -> bool: ...

        async def _refresh_message(self, guild: discord.Guild, panel: rolepanel_service.RolePanel) -> bool: ...

        async def _publish_panel(
            self,
            guild: discord.Guild,
            channel: discord.TextChannel,
            *,
            title: str,
            description: str,
            mode: str,
            role_ids: list[int],
            style: str = "select",
        ) -> tuple[rolepanel_service.RolePanel | None, str | None]: ...

        async def _show_role_picker(
            self,
            ctx: commands.Context,
            *,
            title: str,
            description: str,
            mode: str,
            channel: discord.TextChannel,
            style: str = "select",
        ) -> None: ...

        async def _combine_roles(
            self,
            ctx: commands.Context,
            panel_id: str,
            *,
            roles: str | None,
            role: discord.Role | None,
            adding: bool,
        ) -> None: ...

        async def _change_roles(
            self, ctx: commands.Context, panel_id: str, roles: list[discord.Role], *, adding: bool
        ) -> None: ...

        def _build_create_view(
            self,
            *,
            guild: discord.Guild,
            channel: discord.TextChannel,
            title: str,
            description: str,
            mode: str,
            owner_id: int,
            style: str = "select",
        ) -> discord.ui.View: ...

        def _build_delete_view(
            self, *, guild: discord.Guild, panel: rolepanel_service.RolePanel, owner_id: int
        ) -> discord.ui.View: ...

        def _build_edit_view(
            self, *, guild: discord.Guild, panel: rolepanel_service.RolePanel, owner_id: int
        ) -> discord.ui.View: ...

        async def _recover_failed_repost(
            self,
            ctx: commands.Context,
            guild: discord.Guild,
            *,
            original: rolepanel_service.RolePanel,
            replacement: discord.Message,
        ) -> None: ...

else:

    class RolePanelBase:
        """実行時の土台（属性は各 Mixin と `cog.py` の `RolePanel` が持つ）。"""


@dataclass
class _RefreshLock:
    """パネルごとの更新ロックと、それを使っている（待っている）人の数。"""

    lock: asyncio.Lock = dc_field(default_factory=asyncio.Lock)
    users: int = 0
