"""Mixin が共有する型だけを置く（実行時には何も持たない）。

`cogs.tickets` は Mixin を `cog.py` の Cog に合成する。Mixin からは `self.bot` や
`self._panel_locks` を参照するが、`main` や `cog` を実行時に import すると循環するため、
型検査のときだけ参照する（`TYPE_CHECKING`）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio
    from contextlib import AbstractAsyncContextManager

    from main import DiscordBot

    from .forms import PendingTicketForm


class TicketsMixinBase:
    """Mixin を合成する前提の型（実行時の中身は空）。"""

    if TYPE_CHECKING:
        bot: DiscordBot
        _panel_locks: dict[int, asyncio.Lock]
        _panel_lock_users: dict[int, int]
        # Web 返信の連続送信を抑える送信時刻（キーは送信者の ID など）。
        _web_reply_history: dict[str, list[float]]
        # 事前フォームの Modal を開いた人の保留状態（(guild_id, user_id) → パネルと質問のスナップショット）。
        _pending_ticket_forms: dict[tuple[int, int], PendingTicketForm]

        # 実装は `@asynccontextmanager` を付けた async generator（`AsyncIterator[None]`）だが、
        # Mixin から見える型は `async with` できる `AbstractAsyncContextManager[None]` にする。
        def _panel_lock(self, message_id: int) -> AbstractAsyncContextManager[None]: ...
