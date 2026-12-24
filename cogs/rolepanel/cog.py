"""RolePanel Cog 本体（Mixin の合成・永続 View の登録）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from discord.ext import commands

from .base import _RefreshLock
from .commands_create import CreateCommandsMixin
from .commands_lifecycle import LifecycleCommandsMixin
from .commands_roles import RolesCommandsMixin
from .locks import RefreshMixin
from .views import RolePanelView
from .views_buttons import RolePanelButtonView
from .views_create import CreateViewMixin
from .views_delete import DeleteViewMixin
from .views_edit import EditViewMixin

if TYPE_CHECKING:
    from main import DiscordBot


class RolePanel(
    CreateCommandsMixin,
    RolesCommandsMixin,
    LifecycleCommandsMixin,
    CreateViewMixin,
    DeleteViewMixin,
    EditViewMixin,
    RefreshMixin,
    commands.Cog,
):
    """ロールパネル: セレクトでロールを付け外しするパネルと設定管理。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # パネルごとのメッセージ更新を直列化し、古い表示があとから上書きしないようにする。
        self._refresh_locks: dict[tuple[int, int], _RefreshLock] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(RolePanelView(refresh=self._refresh_message))
        self.bot.add_view(RolePanelButtonView(refresh=self._refresh_message))

    async def cog_unload(self) -> None:
        # 登録済みの永続 View は discord.py 側で再利用される。追加の後始末は不要。
        return None
