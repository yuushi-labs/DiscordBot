"""`cogs.backup` の Cog（Mixin を合成し、永続 View の登録とライフサイクルを持つ）。"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from discord.ext import commands

from .auto_save import AutoSaveMixin
from .commands_auto import AutoCommandsMixin
from .commands_restore import RestoreCommandsMixin
from .commands_snapshot import SnapshotCommandsMixin
from .views import BackupDeleteView, BackupRestoreView

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class Backup(SnapshotCommandsMixin, RestoreCommandsMixin, AutoCommandsMixin, AutoSaveMixin, commands.Cog):
    """サーバー構成のバックアップ（最大 3 枠・定期自動保存）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 定期自動保存の設定を「読んでから反転」する toggle をギルド単位で直列化する
        # （1 サーバーの遅い応答が他のサーバーの設定変更を待たせないように）。
        self._auto_locks: dict[int, asyncio.Lock] = {}

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        # 削除確認 Button は再起動後も押せるように永続 View として登録する。
        self.bot.add_view(BackupDeleteView())
        # 復元の確認 Button（押すと ID 入力の Modal へ進む）も永続 View。
        self.bot.add_view(BackupRestoreView())
        # Bot の起動前（テスト・リロード）は開始しない。`on_ready` で始める。
        if self.bot.is_ready() and not self.auto_save_loop.is_running():
            self.auto_save_loop.start()

    async def cog_unload(self) -> None:
        if self.auto_save_loop.is_running():
            self.auto_save_loop.cancel()
