"""`AntiRaid` Cog の Mixin が共有するインスタンス属性と、Mixin 間で呼び合うメソッドの型宣言。

`__init__` は `cog.py` の `AntiRaid` に置き、ここでは型チェックのための宣言だけを持つ
（属性はアノテーションのみで、実行時にはクラス属性を作らない）。
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import TYPE_CHECKING, Any

import discord

from services import ai_moderation, antispam, heat
from services.guild_settings import GuildSettings

if TYPE_CHECKING:
    from main import DiscordBot


class AntiRaidBase:
    """Mixin 間で共有する状態（実際の値は `cog.py` の `__init__` で設定する）。"""

    bot: DiscordBot
    ai: ai_moderation.AiModerator
    _recent: dict[tuple[int, int], deque[tuple[float, str]]]
    _channel_recent: dict[tuple[int, int], deque[antispam.ChannelPost]]
    _cross_alert: dict[tuple[int, int, frozenset[int]], float]
    _cross_heat: dict[tuple[int, int], float]
    _pending_local: dict[tuple[int, int], int]
    _deferred_cross: dict[tuple[int, int], tuple[float, int]]
    _last_stage: dict[tuple[int, int], str]
    _joins: dict[int, deque[float]]
    _audit_counts: dict[tuple[int, int, str], deque[float]]
    _audit_cooldown: dict[tuple[int, int, str], float]
    _invite_cache: dict[int, tuple[float, set[str], bool]]
    _ngword_alert: dict[tuple[int, int], float]
    _automod_locks: dict[int, asyncio.Lock]
    _views: list[discord.ui.View]

    if TYPE_CHECKING:
        # Mixin をまたいで呼び合うメソッド（実体は各機能モジュール側の Mixin）。
        def forget_stage(self, guild_id: int, user_id: int) -> None: ...

        async def _notify_punishment(
            self,
            member: discord.Member,
            *,
            action: str,
            rule: str,
            detail: str | None = None,
            duration_text: str | None = None,
            upcoming: bool = False,
        ) -> bool: ...

        async def _send_alert(
            self,
            guild: discord.Guild,
            settings: GuildSettings,
            embed: discord.Embed,
            payload: dict[str, Any],
        ) -> None: ...

        async def _send_notice(self, guild: discord.Guild, settings: GuildSettings, embed: discord.Embed) -> bool: ...

        async def _own_invite_codes(self, guild: discord.Guild) -> tuple[set[str], bool]: ...

        async def _send_guard_log(
            self,
            guild: discord.Guild,
            settings: GuildSettings,
            embed: discord.Embed,
        ) -> bool: ...

        def _channel_permission(self, channel: Any, member: Any, permission: str) -> bool: ...

        async def _resolve_channel(self, guild: discord.Guild, channel_id: int) -> Any: ...

        def _can_delete_message(self, message: discord.Message) -> bool: ...

        def _guard_channel_exempt(self, message: discord.Message, settings: GuildSettings) -> bool: ...

        async def _delete_webhook(self, message: discord.Message, *, hits: int) -> bool: ...

        async def _handle_bot_join(self, member: discord.Member) -> None: ...

        async def _guard_external_message(self, message: discord.Message) -> None: ...

        async def _quarantine(self, member: discord.Member, settings: GuildSettings) -> str: ...

        async def _apply_action(
            self,
            message: discord.Message,
            member: discord.Member,
            settings: GuildSettings,
            stage: heat.Stage,
            *,
            rule: str = "",
            detail: str = "",
            notice: str | None = None,
        ) -> str | None: ...

        async def _ai_review(self, message: discord.Message, settings: GuildSettings) -> None: ...

        async def _guard_channel(self, channel: discord.abc.GuildChannel, settings: GuildSettings) -> str: ...

        async def _flush_deferred_cross(
            self,
            message: discord.Message,
            settings: GuildSettings,
            key: tuple[int, int],
        ) -> None: ...

        async def _ngword_review(self, message: discord.Message, settings: GuildSettings) -> str: ...

        async def _record_ngword_event(
            self,
            guild_id: int,
            *,
            event_type: str,
            actor_id: int | None,
            actor_name: str | None,
            target_id: int | None = None,
            target_name: str | None = None,
            channel_id: int | None = None,
            message_id: int | None = None,
            detail: dict[str, Any] | None = None,
        ) -> None: ...

        async def _record_filter_admin(
            self,
            guild: discord.Guild,
            actor: discord.abc.User | discord.Member,
            *,
            summary: str,
            changes: list[str] | None = None,
        ) -> None: ...

        async def automod_sync(
            self,
            guild: discord.Guild,
            *,
            actor_id: int | None = None,
            actor_name: str | None = None,
        ) -> Any: ...

        async def automod_remove(
            self,
            guild: discord.Guild,
            *,
            actor_id: int | None = None,
            actor_name: str | None = None,
        ) -> Any: ...

        async def automod_autosync_after_change(self, guild: discord.Guild) -> str | None: ...
