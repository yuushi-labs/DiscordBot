"""TempVoice Cog 本体 — 機能ごとの mixin を組み合わせ、永続 View を登録する。"""

from __future__ import annotations

from .actions import PanelActionsMixin
from .cleanup import StartupCleanupMixin
from .commands import CommandsMixin
from .overwrites import OverwritesMixin
from .panel import PanelMixin
from .rooms import RoomsMixin
from .views import TempVoiceDeleteConfirmView, TempVoicePanelView


class TempVoice(
    CommandsMixin,
    RoomsMixin,
    PanelMixin,
    PanelActionsMixin,
    OverwritesMixin,
    StartupCleanupMixin,
):
    """ハブ VC から個人部屋を作る・片付ける・部屋主の操作を扱う。"""

    async def cog_load(self) -> None:
        self.bot.add_view(TempVoicePanelView())
        self.bot.add_view(TempVoiceDeleteConfirmView())

    async def cog_unload(self) -> None:
        if self._startup_task is not None and not self._startup_task.done():
            self._startup_task.cancel()
        self._startup_task = None
