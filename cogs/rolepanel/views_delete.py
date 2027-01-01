"""`delete` の確認メニュー（実行者だけが使う・永続化しない）。"""

from __future__ import annotations

import logging

import discord

from cogs.ui import _clip, error_embed, info_embed, success_embed
from services import rolepanel as rolepanel_service

from .base import RolePanelBase
from .constants import EPHEMERAL_UI_TIMEOUT
from .helpers import _respond_ephemeral, send_failure_notice
from .permissions import can_manage_roles, ensure_panel_manager, panel_access_problem

logger = logging.getLogger(__name__)


class DeleteViewMixin(RolePanelBase):
    """`/rolepanel delete` の確認メニュー。"""

    def _build_delete_view(
        self,
        *,
        guild: discord.Guild,
        panel: rolepanel_service.RolePanel,
        owner_id: int,
    ) -> discord.ui.View:
        """削除の確認メニューを組み立てる（実行者だけが押せる・永続化しない）。"""
        state: dict[str, bool] = {"submitted": False, "deleted": False}
        view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)

        confirm: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="パネルを削除", style=discord.ButtonStyle.danger, emoji="🗑️", row=0
        )

        async def on_confirm(interaction: discord.Interaction) -> None:
            if not await ensure_panel_manager(interaction, owner_id):
                return
            if state["deleted"]:
                await interaction.response.send_message(
                    embed=info_embed("削除済みです", "このパネルは削除が完了しています。"), ephemeral=True
                )
                return
            if state["submitted"]:
                await interaction.response.send_message(
                    embed=info_embed("削除しています", "結果が表示されるまで待ってください。"), ephemeral=True
                )
                return
            state["submitted"] = True
            try:
                await delete_once(interaction)
            except Exception:
                logger.exception("ロールパネルの削除中に想定外の失敗をしました")
                if state["deleted"]:
                    # 削除は終わっている。再試行させず、結果だけ伝える（通知が失敗してもガードは維持）。
                    await send_failure_notice(
                        interaction,
                        info_embed(
                            "削除しました",
                            "パネルは削除済みです。結果の表示だけ失敗しました。`/rolepanel list` で確認できます。",
                        ),
                    )
                    return
                state["submitted"] = False
                await send_failure_notice(
                    interaction, error_embed("削除できません", "時間をおいて、もう一度お試しください。")
                )

        async def delete_once(interaction: discord.Interaction) -> None:
            # メニューを開いたあとに権限・パネルが変わっているかもしれないので、直前にも確認する。
            problem = panel_access_problem(guild, panel, interaction.user)
            if not can_manage_roles(interaction.user) or problem:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed("削除できません", problem or "「ロールの管理」権限がありません。"), ephemeral=True
                )
                return
            await interaction.response.defer(ephemeral=True)
            # 先に DB から消す。消せなかった（既に無い）ときは、メッセージを消さない
            # （古い確認画面から、再投稿で使われているメッセージを消してしまわないため）。
            deleted = await rolepanel_service.delete_panel(self.bot.db, panel.message_id, guild_id=guild.id)
            if not deleted:
                state["submitted"] = False
                await _respond_ephemeral(
                    interaction,
                    error_embed(
                        "削除できません", "パネルが既に削除されています。`/rolepanel list` を確認してください。"
                    ),
                )
                return
            state["deleted"] = True
            message_deleted = False
            channel = guild.get_channel(panel.channel_id)
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.get_partial_message(panel.message_id).delete()
                    message_deleted = True
                except discord.HTTPException:
                    logger.warning("ロールパネルのメッセージを削除できませんでした: %s", panel.message_id)
            description = f"パネルID `{panel.short_id}`（{_clip(panel.title, 100)}）を削除しました。"
            if not message_deleted:
                description += "\n⚠️ 元のメッセージは削除できませんでした（権限を確認してください）。"
            await _respond_ephemeral(interaction, success_embed("ロールパネルを削除しました", description))

        confirm.callback = on_confirm  # type: ignore[method-assign]
        view.add_item(confirm)

        cancel: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="キャンセル", style=discord.ButtonStyle.secondary, row=0
        )

        async def on_cancel(interaction: discord.Interaction) -> None:
            if not await ensure_panel_manager(interaction, owner_id):
                return
            if state["deleted"]:
                await _respond_ephemeral(interaction, info_embed("削除済みです", "このパネルは削除が完了しています。"))
                return
            if state["submitted"]:
                await _respond_ephemeral(
                    interaction,
                    info_embed(
                        "削除を処理中です", "削除の結果が表示されるまで待ってください（キャンセルできません）。"
                    ),
                )
                return
            await _respond_ephemeral(interaction, info_embed("キャンセルしました", "パネルは削除していません。"))

        cancel.callback = on_cancel  # type: ignore[method-assign]
        view.add_item(cancel)
        return view
