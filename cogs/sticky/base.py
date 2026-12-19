"""`Sticky` Cog の Mixin が共有する状態と、Mixin 間で呼び合うメソッドの型宣言。

`__init__` は `cog.py` の `Sticky` に置き、ここでは型チェックのための宣言だけを持つ
（属性はアノテーションのみで、実行時にはクラス属性を作らない）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import asyncio

    import discord
    from discord.ext import commands

    from main import DiscordBot
    from services import sticky as sticky_service


class StickyBase:
    """Mixin 間で共有する状態（実際の値は `cog.py` の `Sticky.__init__` で設定する）。"""

    bot: DiscordBot
    _tasks: dict[int, asyncio.Task[None]]
    _task_guilds: dict[int, int]
    _locks: dict[int, asyncio.Lock]
    _inflight: dict[asyncio.Task[discord.Message | None], int]
    _force_channels: set[int]
    _cache: dict[int, tuple[sticky_service.GuildStickies, float]]
    _cache_epoch: dict[int, int]
    _reconcile_notes: dict[int, str]
    _config_locks: dict[int, asyncio.Lock]

    if TYPE_CHECKING:
        # Mixin をまたいで呼び合うメソッド（実体は各機能モジュール側の Mixin）。
        def forget_guild(self, guild_id: int) -> None: ...

        async def _guild_state(self, guild_id: int, *, fresh: bool = False) -> sticky_service.GuildStickies: ...

        async def _prune_missing_channels(self) -> None: ...

        async def _prune_guild_missing_channels(self, guild: discord.Guild) -> None: ...

        async def _reconcile_sending(self) -> None: ...

        async def _reconcile_channel_locked(
            self, guild_id: int, channel_id: int, *, sticky: sticky_service.StickyMessage | None = None
        ) -> bool: ...

        def _schedule(
            self,
            guild: discord.Guild,
            channel: Any,
            *,
            debounce: bool = True,
            force: bool = False,
        ) -> None: ...

        async def _wait_guild_posts(self, guild_id: int) -> None: ...

        def _cancel_guild(self, guild_id: int) -> int: ...

        def _lock_for(self, channel_id: int) -> asyncio.Lock: ...

        def _config_lock(self, guild_id: int) -> asyncio.Lock: ...

        async def _drop_missing_channel(self, guild: discord.Guild, channel_id: int) -> None: ...

        def _post_channel_problem(self, guild: discord.Guild, channel: discord.TextChannel) -> str | None: ...

        async def _schedule_guild_stickies(self, guild: discord.Guild, *, force: bool = False) -> int: ...

        async def record_admin_action(
            self,
            guild_id: int,
            *,
            actor_id: int | None,
            actor_name: str | None,
            summary: str,
            target_id: int | None = None,
            detail: dict[str, Any] | None = None,
        ) -> None: ...

        async def delete_sticky(
            self,
            guild_id: int,
            channel_id: int,
            *,
            actor_id: int | None,
            actor_name: str | None = None,
            expected_created_at: str | None = None,
            allow_unresolved: bool = False,
        ) -> bool | None: ...

        async def _defer(self, ctx: commands.Context) -> None: ...

        async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None: ...

        async def _send_admin_prompt(self, ctx: commands.Context, embed: discord.Embed) -> discord.Message | None: ...

        @staticmethod
        def _slash(ctx: commands.Context) -> bool: ...

        def _target_channel(
            self, ctx: commands.Context, channel: discord.TextChannel | None
        ) -> discord.TextChannel | None: ...

        def _status_embed(
            self,
            config: sticky_service.StickyConfig,
            stickies: list[sticky_service.StickyMessage],
        ) -> discord.Embed: ...

        async def _show_status(self, ctx: commands.Context) -> None: ...

        async def _save(
            self, ctx: commands.Context, **fields: Any
        ) -> tuple[sticky_service.StickyConfig, dict] | None: ...

        def _describe_changes(self, changes: dict[str, dict[str, Any]]) -> list[str]: ...
