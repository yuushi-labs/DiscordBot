"""管理 Cog 本体（Mixin の合成・確認 View の登録と解除）。"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from services import view_state

from .ai import AiModerationMixin
from .audit_log import AuditLogMixin
from .channels import ChannelsMixin
from .constants import FINALIZE_DRAIN_TIMEOUT
from .escalation import WarnEscalationMixin
from .moderation_commands import ModerationMixin
from .views import BanConfirmView, KickConfirmView, LockConfirmView, PurgeConfirmView
from .warn_rules import WarnRulesMixin

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class Admin(
    ModerationMixin,
    ChannelsMixin,
    AiModerationMixin,
    WarnRulesMixin,
    WarnEscalationMixin,
    AuditLogMixin,
    commands.Cog,
):
    """管理: モデレーション・履歴・監査ログ。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []
        # 処置後の必須の記録（発動の確定 → 処罰ログ）を書いているタスク。終了処理で
        # 完了を待つために保持する（`/restart` などでプロセスが終わると、`asyncio.run()` が
        # 残りのタスクをキャンセルし、送信中の処罰ログが欠けるため）。
        self._finalize_tasks: set[asyncio.Task[str]] = set()

    async def cog_load(self) -> None:
        # 再起動前に実行中のまま残った確認を `interrupted` へ移し、二重処置を防ぐ。
        moved = await view_state.recover_interrupted(self.bot.db)
        if moved:
            logger.info("中断した確認を %s 件復旧しました", moved)
        self._views = [
            BanConfirmView(self.bot),
            KickConfirmView(self.bot),
            PurgeConfirmView(self.bot),
            LockConfirmView(self.bot),
        ]
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        # アンロード後に既存のボタンから処置が実行されないよう、確認 View を止める。
        for view in self._views:
            view.stop()
        self._views.clear()
        # 処罰ログ（と発動の確定）を書いている最中なら、DB が閉じる前に片付ける。待ち続けると
        # 終了が遅れるので上限を設け、超えたら記録を諦めたことをログに残す（`applied` は
        # 確定済みなので、次の警告で再処置・再送はしない）。
        pending = {task for task in self._finalize_tasks if not task.done()}
        if pending:
            _done, still_pending = await asyncio.wait(pending, timeout=FINALIZE_DRAIN_TIMEOUT)
            if still_pending:
                logger.warning(
                    "処罰ログの送信を待てませんでした（未完了 %s 件）。サーバーを確認してください。",
                    len(still_pending),
                )
