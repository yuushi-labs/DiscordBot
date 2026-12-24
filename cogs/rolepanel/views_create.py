"""`create` のロール選択メニュー（実行者だけが使う・永続化しない）。"""

from __future__ import annotations

import logging

import discord

from cogs.ui import _clip, channel_usable_problem, error_embed, info_embed, success_embed
from services import rolepanel as rolepanel_service
from services.guild_settings import get_settings

from .base import RolePanelBase
from .constants import EPHEMERAL_UI_TIMEOUT
from .helpers import _respond_ephemeral, _selected_values, send_failure_notice
from .permissions import ensure_panel_manager
from .validation import role_picker_problems

logger = logging.getLogger(__name__)


class CreateViewMixin(RolePanelBase):
    """`/rolepanel create` のロール選択メニュー。"""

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
    ) -> discord.ui.View:
        """`create` のロール選択メニューを組み立てる（永続化しない・実行者だけが操作できる）。"""
        state: dict[str, object] = {"role_ids": [], "submitted": False, "published": False}
        view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)

        max_roles = rolepanel_service.MAX_BUTTON_ROLES if style == "button" else rolepanel_service.MAX_ROLES
        select: discord.ui.RoleSelect[discord.ui.View] = discord.ui.RoleSelect(
            placeholder=f"パネルに出すロールを選択（最大 {max_roles} 個）",
            min_values=1,
            max_values=max_roles,
            row=0,
        )

        async def on_select(interaction: discord.Interaction) -> None:
            if not await ensure_panel_manager(interaction, owner_id):
                return
            state["role_ids"] = [int(value) for value in _selected_values(interaction) if value.isdecimal()]
            # 選んだだけでは何も作らない（「このロールで作成」で確定する）。
            await interaction.response.defer()

        select.callback = on_select  # type: ignore[method-assign]
        view.add_item(select)

        confirm: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="このロールで作成", style=discord.ButtonStyle.primary, emoji="✅", row=1
        )

        async def on_confirm(interaction: discord.Interaction) -> None:
            # 連打で 2 つ投稿しないよう、await の前に確保する（失敗時に戻す）。
            if state["published"]:
                await interaction.response.send_message(
                    embed=info_embed("作成済みです", "パネルは作成済みです。`/rolepanel list` で確認できます。"),
                    ephemeral=True,
                )
                return
            if state["submitted"]:
                await interaction.response.send_message(
                    embed=info_embed("作成中です", "少し待ってから、もう一度確認してください。"), ephemeral=True
                )
                return
            if not await ensure_panel_manager(interaction, owner_id):
                return
            state["submitted"] = True
            try:
                await confirm_once(interaction)
            except Exception:
                logger.exception("ロールパネルの作成中に想定外の失敗をしました")
                if state["published"]:
                    # 投稿は終わっている。再試行させず、結果だけ伝える（通知が失敗してもガードは維持）。
                    await send_failure_notice(
                        interaction,
                        info_embed(
                            "作成しました",
                            "パネルは作成済みです。結果の表示だけ失敗しました。`/rolepanel list` で確認できます。",
                        ),
                    )
                    return
                state["submitted"] = False
                await send_failure_notice(
                    interaction, error_embed("作成できません", "時間をおいて、もう一度お試しください。")
                )

        async def confirm_once(interaction: discord.Interaction) -> None:
            # メニューを開いたときのギルドは、再接続（READY）で作り直されると古い写しになる。
            # 確定は Interaction 側の最新ギルドで行い、同じギルドでなければ拒否する。
            current_guild = interaction.guild
            if current_guild is None or current_guild.id != guild.id:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed(
                        "作成できません", "サーバーの情報を取得できませんでした。もう一度お試しください。"
                    ),
                    ephemeral=True,
                )
                return
            raw_role_ids = state["role_ids"]
            role_ids = [int(role_id) for role_id in raw_role_ids] if isinstance(raw_role_ids, list) else []
            if not role_ids:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed(
                        "ロールを選んでください",
                        "選択メニューから 1 つ以上選んでから「このロールで作成」を押してください。",
                    ),
                    ephemeral=True,
                )
                return
            # セレクトを表示したあとにロールの権限・設定が変わり得るため、確定時に最新状態で再検証する。
            settings = await get_settings(self.bot.db, current_guild.id)
            problems = role_picker_problems(current_guild, role_ids, actor=interaction.user, settings=settings)
            if problems:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed(
                        "作成できません",
                        "選んだロールのいずれかが、選択したあとに条件を外れました。\n"
                        + _clip("\n".join(problems), 1000),
                    ),
                    ephemeral=True,
                )
                return
            # 表示したあとに投稿先の権限も変わり得るため、投稿の直前にもう一度確認する。
            # ギルドの再同期などでチャンネルは作り直されることがあるので、ID から取り直す。
            current_channel = current_guild.get_channel(channel.id)
            if not isinstance(current_channel, discord.TextChannel):
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed("作成できません", "投稿先のチャンネルが見つかりません。"),
                    ephemeral=True,
                )
                return
            for target_member, label in ((interaction.user, "あなた"), (current_guild.me, "Bot")):
                if target_member is None:
                    continue
                if problem := channel_usable_problem(current_channel, target_member):
                    state["submitted"] = False
                    await interaction.response.send_message(
                        embed=error_embed(
                            "作成できません",
                            f"{label}が {current_channel.mention} に投稿できません。\n{problem}",
                        ),
                        ephemeral=True,
                    )
                    return
            await interaction.response.defer(ephemeral=True)
            panel, problem = await self._publish_panel(
                current_guild,
                current_channel,
                title=title,
                description=description,
                mode=mode,
                role_ids=role_ids,
                style=style,
            )
            if panel is None:
                # 投稿できなかったときはやり直せるよう、連打防止の確保を戻す。
                state["submitted"] = False
                await _respond_ephemeral(
                    interaction, error_embed("作成できません", problem or "パネルを作成できませんでした。")
                )
                return
            state["published"] = True
            await _respond_ephemeral(
                interaction,
                success_embed(
                    "ロールパネルを作成しました",
                    f"{channel.mention} に投稿しました（パネルID: `{panel.short_id}` / メッセージ ID: `{panel.message_id}`）。",
                ),
            )

        confirm.callback = on_confirm  # type: ignore[method-assign]
        view.add_item(confirm)
        return view
