"""Mixin が共有する型だけを置く（実行時には何も持たない）。

`cogs.backup` は Mixin を `cog.py` の Cog に合成する。Mixin からは `self.bot` や
`self._auto_locks` を参照するが、`main` や `cog` を実行時に import すると循環するため、
型検査のときだけ参照する（`TYPE_CHECKING`）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio

    from main import DiscordBot


class BackupMixinBase:
    """Mixin を合成する前提の型（実行時の中身は空）。"""

    if TYPE_CHECKING:
        bot: DiscordBot
        _auto_locks: dict[int, asyncio.Lock]
