"""`edit` の操作メニュー（実行者だけが使う・永続化しない）。"""

from __future__ import annotations

import logging

import discord

from cogs.ui import _clip, error_embed, field, info_embed
from services import rolepanel as rolepanel_service
from services.guild_settings import get_settings

from .base import RolePanelBase
from .constants import EPHEMERAL_UI_TIMEOUT
from .embeds import edit_embed
from .helpers import _respond_ephemeral, _selected_values
from .permissions import can_manage_roles, ensure_panel_manager, panel_access_problem, resolve_actor
from .validation import role_picker_problems
from .views import PanelTextModal

logger = logging.getLogger(__name__)


class EditViewMixin(RolePanelBase):
    """`/rolepanel edit` の操作メニュー。"""

    def _build_edit_view(
        self,
        *,
        guild: discord.Guild,
        panel: rolepanel_service.RolePanel,
        owner_id: int,
    ) -> discord.ui.View:
        """/rolepanel edit の操作メニューを組み立てる（実行者だけ・永続化しない）。"""
        state: dict[str, rolepanel_service.RolePanel] = {"panel": panel}

        async def save(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
            mode: str | None = None,
            role_ids: list[int] | None = None,
            style: str | None = None,
        ) -> None:
            # Modal 送信でも呼ばれるので、ここでも本人・権限を確認する。
            if not await ensure_panel_manager(interaction, owner_id):
                return
            # DB 読み書きとパネルメッセージの更新で 3 秒を超えても失敗しないよう、先に応答を保留する。
            if not interaction.response.is_done():
                await interaction.response.defer()
            # 同じパネルの再投稿・設定変更と直列化する（途中の状態を読んで書き戻さない）。
            current = state["panel"]
            async with self._panel_lock(guild.id, current.short_id):
                await save_locked(
                    interaction, title=title, description=description, mode=mode, role_ids=role_ids, style=style
                )

        async def save_locked(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
            mode: str | None = None,
            role_ids: list[int] | None = None,
            style: str | None = None,
        ) -> None:
            # ロックを待っている間に権限を外されているかもしれないので、ここでも確認する
            # （Interaction の user は受信時の写しなので、ギルドの最新メンバーで判定する）。
            actor = await resolve_actor(guild, interaction.user)
            if actor is None or not can_manage_roles(actor):
                await _respond_ephemeral(
                    interaction, error_embed("保存できません", "「ロールの管理」権限がなくなったため実行できません。")
                )
                return
            current = state["panel"]
            fresh = await rolepanel_service.get_panel(self.bot.db, current.message_id)
            if fresh is None:
                await _respond_ephemeral(
                    interaction,
                    error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                )
                return
            # メニューを開いたあとに元チャンネルの閲覧権限を外されたら、内容も返さず変更もしない。
            if problem := panel_access_problem(guild, fresh, actor):
                await _respond_ephemeral(interaction, error_embed("保存できません", problem))
                return
            unchanged_only = title is None and description is None and role_ids is None
            if mode is not None and unchanged_only and fresh.mode == mode:
                # 別のメニューが先に同じモードへ変えている（ボタンの表示は古い）。何もせず今の状態を出す。
                await _respond_ephemeral(
                    interaction,
                    info_embed(f"すでに {mode} です", "他の操作で先に変更されています。下のメニューが今の設定です。"),
                    view=build_view(fresh),
                )
                return
            if style is not None and unchanged_only and mode is None and fresh.style == style:
                label = rolepanel_service.STYLE_LABELS.get(style, style)
                await _respond_ephemeral(
                    interaction,
                    info_embed(f"すでに{label}です", "他の操作で先に変更されています。下のメニューが今の設定です。"),
                    view=build_view(fresh),
                )
                return
            target_ids = list(fresh.role_ids) if role_ids is None else list(role_ids)
            # 確定時（モード変更・ロール入れ替え・タイトル変更のすべて）に全ロールを最新状態で検証する。
            settings = await get_settings(self.bot.db, guild.id)
            problems = role_picker_problems(guild, target_ids, actor=actor, settings=settings)
            if problems:
                await _respond_ephemeral(
                    interaction,
                    error_embed(
                        "保存できません",
                        "対象ロールのいずれかが条件を外れています（先にロールを入れ替えてください）。\n"
                        + _clip("\n".join(problems), 1000),
                    ),
                    view=build_view(fresh),
                )
                return
            try:
                updated = await rolepanel_service.update_panel(
                    self.bot.db,
                    fresh.message_id,
                    guild_id=guild.id,
                    title=title,
                    description=description,
                    mode=mode,
                    role_ids=role_ids,
                    style=style,
                    # ロールを変えない編集は、検証に使った一覧を期待値として渡し、
                    # 他のモデレーターの同時変更を古い一覧で上書きしない。
                    expect_role_ids=target_ids if role_ids is None else None,
                )
            except ValueError as error:
                await _respond_ephemeral(interaction, error_embed("保存できません", str(error)), view=build_view(fresh))
                return
            if updated is None:
                await _respond_ephemeral(
                    interaction, error_embed("パネルが見つかりません", "削除された可能性があります。")
                )
                return
            state["panel"] = updated
            embed = edit_embed(updated, guild)
            if not await self._refresh_locked(guild, updated):
                field(
                    embed,
                    "⚠️ 元のメッセージを更新できませんでした",
                    "`/rolepanel repost` で投稿し直してください。",
                    inline=False,
                )
            await _respond_ephemeral(interaction, embed, view=build_view(updated))

        def build_view(current: rolepanel_service.RolePanel) -> discord.ui.View:
            view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)

            select: discord.ui.RoleSelect[discord.ui.View] = discord.ui.RoleSelect(
                placeholder="対象ロールを入れ替え（選んだロールに置き換えます）",
                min_values=1,
                max_values=rolepanel_service.MAX_ROLES,
                row=0,
            )

            async def on_select(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                role_ids = [int(value) for value in _selected_values(interaction) if value.isdecimal()]
                if not role_ids:
                    await interaction.response.send_message(
                        embed=error_embed("ロールを選んでください", "入れ替えるロールを 1 つ以上選んでください。"),
                        ephemeral=True,
                    )
                    return
                await save(interaction, role_ids=role_ids)

            select.callback = on_select  # type: ignore[method-assign]
            view.add_item(select)

            text: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="タイトル・説明を編集", style=discord.ButtonStyle.primary, emoji="📝", row=1
            )

            async def on_text(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                latest = await rolepanel_service.get_panel(self.bot.db, state["panel"].message_id)
                if latest is None:
                    await interaction.response.send_message(
                        embed=error_embed("パネルが見つかりません", "削除された可能性があります。"), ephemeral=True
                    )
                    return
                if problem := panel_access_problem(guild, latest, interaction.user):
                    await interaction.response.send_message(
                        embed=error_embed("編集できません", problem), ephemeral=True
                    )
                    return
                state["panel"] = latest
                await interaction.response.send_modal(PanelTextModal(guild, latest, save=save))

            text.callback = on_text  # type: ignore[method-assign]
            view.add_item(text)

            single: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="1 つだけ選べる",
                style=discord.ButtonStyle.success if current.mode == "single" else discord.ButtonStyle.secondary,
                row=1,
            )

            async def on_single(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                # 「すでに同じモードか」は古い表示ではなく、保存時に最新の行で判定する（save）。
                await save(interaction, mode="single")

            single.callback = on_single  # type: ignore[method-assign]
            view.add_item(single)

            multi: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="複数選べる",
                style=discord.ButtonStyle.success if current.mode == "multi" else discord.ButtonStyle.secondary,
                row=1,
            )

            async def on_multi(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                await save(interaction, mode="multi")

            multi.callback = on_multi  # type: ignore[method-assign]
            view.add_item(multi)

            select_style: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="セレクト式",
                style=discord.ButtonStyle.success if current.style == "select" else discord.ButtonStyle.secondary,
                row=1,
            )

            async def on_select_style(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                await save(interaction, style="select")

            select_style.callback = on_select_style  # type: ignore[method-assign]
            view.add_item(select_style)

            button_style: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="ボタン式",
                style=discord.ButtonStyle.success if current.style == "button" else discord.ButtonStyle.secondary,
                row=1,
            )

            async def on_button_style(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                await save(interaction, style="button")

            button_style.callback = on_button_style  # type: ignore[method-assign]
            view.add_item(button_style)

            close: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="閉じる", style=discord.ButtonStyle.secondary, row=2
            )

            async def on_close(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                await _respond_ephemeral(
                    interaction, info_embed("編集メニューを閉じました", "パネルはそのまま使えます。")
                )

            close.callback = on_close  # type: ignore[method-assign]
            view.add_item(close)
            return view

        return build_view(panel)
