"""パネルの設定メニュー（プレビュー・保存・再描画）。"""

from __future__ import annotations

import logging
from typing import Any

import discord

from cogs.ui import _clip, channel_usable_problem, error_embed, field, info_embed, success_embed
from services import tickets as ticket_service

from .base import TicketsMixinBase
from .constants import EPHEMERAL_UI_TIMEOUT
from .embeds import _panel_embed, panel_embed
from .helpers import (
    ChannelLookupError,
    _can_manage_tickets,
    _fetch_category,
    _fresh_member,
    _panel_view_problem,
    _respond_panel,
    _text_channel,
    support_role_problems,
)
from .views import TicketPanelTextModal, TicketPanelView

logger = logging.getLogger(__name__)


class TicketPanelMixin(TicketsMixinBase):
    async def _discard_panel_message(self, message: discord.Message) -> None:
        """登録できなかったパネルの投稿を消す（残すと押しても作成できない案内になる）。"""
        try:
            await message.delete()
        except discord.HTTPException:
            logger.warning("登録失敗後のパネル削除に失敗しました: %s", message.id)

    def _preview_embed(
        self,
        *,
        guild: discord.Guild,
        channel: discord.TextChannel | None,
        category_id: int | None,
        title_text: str,
        description_text: str,
        role_ids: list[int],
        panel: ticket_service.TicketPanel | None,
    ) -> discord.Embed:
        """パネルの見た目と、いま選んでいる設定を 1 つの Embed にまとめる。"""
        embed = _panel_embed(title_text, description_text)
        category = guild.get_channel(category_id) if category_id else None
        embed.add_field(
            name="チャンネル" if panel is not None else "設置先",
            value=channel.mention if channel is not None else "—",
            inline=True,
        )
        embed.add_field(name="カテゴリ", value=category.name if category is not None else "未指定", inline=True)
        shown: list[str] = []
        for role_id in role_ids:
            role = guild.get_role(role_id)
            shown.append(role.mention if role is not None else f"`{role_id}`")
        embed.add_field(
            name="サポートロール",
            value=_clip("，".join(shown), 1000) if shown else "未設定（作成者と Bot だけが閲覧できます）",
            inline=False,
        )
        questions = panel.form_questions if panel is not None else []
        embed.add_field(
            name="事前フォーム",
            value=(
                ticket_service.form_question_lines(questions) if questions else "未設定（質問なし＝ボタンですぐ作成）"
            ),
            inline=False,
        )
        if panel is not None:
            embed.set_footer(text=f"パネル ID: {panel.message_id} ・ 変更は「保存」でパネルにすぐ反映されます")
        else:
            embed.set_footer(text="「設置する」を押すと、この内容でパネルを投稿します")
        return embed

    def _build_panel_view(
        self,
        *,
        guild: discord.Guild,
        owner_id: int,
        channel: discord.TextChannel | None,
        category_id: int | None,
        title_text: str = "",
        description_text: str = "",
        panel: ticket_service.TicketPanel | None = None,
    ) -> discord.ui.View:
        """パネルの設定メニュー（実行した人だけ・永続化しない）。作成前と編集で共用する。"""
        editing = panel is not None
        state: dict[str, Any] = {
            "panel": panel,
            "title": title_text,
            "description": description_text,
            "role_ids": list(panel.support_role_ids) if panel is not None else [],
            # メニューを開いた時点のロール一覧。保存時の同時編集の検知に使う。
            "original_role_ids": list(panel.support_role_ids) if panel is not None else [],
            # メニューを開いた時点のパネルの世代。保存時の同時編集の検知に使う。
            "revision": panel.revision if panel is not None else 0,
            # 設置中の二重実行を防ぐ（連打でパネルが 2 枚できるのを阻止する）。
            "publishing": False,
            # 設置が完了したか。成功応答の編集に失敗しても、残ったボタンから二重設置させない。
            "published": False,
        }

        def current_embed() -> discord.Embed:
            return self._preview_embed(
                guild=guild,
                channel=channel,
                category_id=category_id,
                title_text=str(state["title"]),
                description_text=str(state["description"]),
                role_ids=list(state["role_ids"]),
                panel=state["panel"],
            )

        async def channel_problem() -> str | None:
            """設置先のチャンネルが今も使えるか（権限の取り消しを設置前に知らせる）。"""
            if channel is None:
                return "設置先のチャンネルが見つかりません。"
            try:
                fresh = await _text_channel(guild, channel.id)
            except ChannelLookupError:
                return "設置先のチャンネルを確認できませんでした。時間をおいてやり直してください。"
            if fresh is None:
                return "設置先のチャンネルが見つかりません。"
            return channel_usable_problem(fresh, guild.me)

        async def ensure(interaction: discord.Interaction, *, allow_publishing: bool = False) -> bool:
            """押した人が開始した本人で、今も「チャンネルの管理」を持つか。"""
            if interaction.user.id != owner_id:
                await interaction.response.send_message(
                    embed=error_embed("操作できません", "このメニューは実行した人だけが使えます。"),
                    ephemeral=True,
                )
                return False
            if state["published"]:
                await interaction.response.send_message(
                    embed=info_embed("設置済みです", "このメニューからの設置は完了しています。"),
                    ephemeral=True,
                )
                return False
            if state["publishing"] and not allow_publishing:
                await interaction.response.send_message(
                    embed=info_embed("設置しています", "完了するまでお待ちください。"),
                    ephemeral=True,
                )
                return False
            member = await _fresh_member(guild, interaction.user)
            if not _can_manage_tickets(member):
                await interaction.response.send_message(
                    embed=error_embed(
                        "操作できません",
                        "「チャンネルの管理」権限がなくなったため、この操作は実行できません。",
                    ),
                    ephemeral=True,
                )
                return False
            return True

        async def save(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
            role_ids: list[int] | None = None,
        ) -> None:
            """編集モード: DB に保存して、パネル本体のメッセージを即時更新する。"""
            if not await ensure(interaction):
                return
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            current = state["panel"]
            assert isinstance(current, ticket_service.TicketPanel)
            # 対象ギルドとパネルの存在を DB で確認し直す（古いメニューからの操作を防ぐ）。
            latest = await ticket_service.get_panel(self.bot.db, current.message_id)
            if latest is None or latest.guild_id != guild.id:
                await _respond_panel(
                    interaction,
                    error_embed(
                        "パネルが見つかりません",
                        "削除された可能性があります。`/ticket panel` で作り直してください。",
                    ),
                    view=view,
                )
                return
            # メニューを開いたあとにパネルのチャンネルの閲覧権限を外されていたら、内容を扱わない。
            if problem := await _panel_view_problem(guild, latest, await _fresh_member(guild, interaction.user)):
                await _respond_panel(interaction, error_embed("保存できません", problem), view=view)
                return
            target_ids = list(latest.support_role_ids) if role_ids is None else list(role_ids)
            problems, warnings = support_role_problems(guild, target_ids, actor=interaction.user)
            if problems:
                await _respond_panel(
                    interaction,
                    error_embed("保存できません", _clip("\n".join(problems), 1000)),
                    view=view,
                )
                return
            # 保存と再描画をパネル単位で直列化する（後から保存した内容が先に描画されるのを防ぐ）。
            async with self._panel_lock(latest.message_id):
                # ロック待ちの間に権限を外されていることがある。取得後にもう一度、最新の
                # メンバー・パネル・チャンネル閲覧権限で確認する。
                actor = await _fresh_member(guild, interaction.user)
                if not _can_manage_tickets(actor):
                    await _respond_panel(
                        interaction,
                        error_embed("保存できません", "「チャンネルの管理」権限がなくなったため実行できません。"),
                        view=view,
                    )
                    return
                locked = await ticket_service.get_panel(self.bot.db, latest.message_id)
                if locked is None or locked.guild_id != guild.id:
                    await _respond_panel(
                        interaction,
                        error_embed("パネルが見つかりません", "削除された可能性があります。"),
                        view=view,
                    )
                    return
                if problem := await _panel_view_problem(guild, locked, actor):
                    await _respond_panel(interaction, error_embed("保存できません", problem), view=view)
                    return
                latest = locked
                try:
                    updated = await ticket_service.update_panel(
                        self.bot.db,
                        latest.message_id,
                        guild_id=guild.id,
                        title=title,
                        description=description,
                        support_role_ids=None if role_ids is None else target_ids,
                        # メニューを開いた時点の一覧を期待値にする（開いた後に他の人が変えていたら
                        # 古い画面のまま上書きせず、開き直しを促す）。
                        expect_support_role_ids=list(state["original_role_ids"]),
                        expect_revision=int(state["revision"]),
                    )
                except ValueError as error:
                    await _respond_panel(interaction, error_embed("保存できません", str(error)), view=view)
                    return
                if updated is None:
                    await _respond_panel(
                        interaction,
                        error_embed("パネルが見つかりません", "削除された可能性があります。"),
                        view=view,
                    )
                    return
                state["panel"] = updated
                state["title"] = updated.title
                state["description"] = updated.description
                state["role_ids"] = list(updated.support_role_ids)
                state["original_role_ids"] = list(updated.support_role_ids)
                state["revision"] = updated.revision
                embed = current_embed()
                if warnings:
                    field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
                if not await self._refresh_panel_message(guild, updated):
                    field(
                        embed,
                        "⚠️ パネルを更新できませんでした",
                        "元のメッセージが削除されたか、権限がありません。`/ticket panel` で設置し直してください。",
                        inline=False,
                    )
            await _respond_panel(interaction, embed, view=view)

        async def save_draft(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
        ) -> None:
            """作成モード: 入力したタイトル・説明文をプレビューに反映する（まだ保存しない）。"""
            if not await ensure(interaction):
                return
            if not editing and (problem := await channel_problem()):
                await _respond_panel(interaction, error_embed("設置できません", problem), view=view)
                return
            if title is not None:
                state["title"] = title
            if description is not None:
                state["description"] = description
            # Modal の送信では `edit_message` を直接返せないため、いったん保留してから更新する。
            if not interaction.response.is_done() and getattr(interaction, "type", None) is (
                discord.InteractionType.modal_submit
            ):
                await interaction.response.defer(ephemeral=True)
            await _respond_panel(interaction, current_embed(), view=view)

        async def publish_locked(interaction: discord.Interaction) -> None:
            """作成モード: 最新の状態で再検証してからパネルを投稿する。"""
            if not await ensure(interaction, allow_publishing=True):
                return
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            if channel is None:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "設置先のチャンネルが見つかりません。"),
                    view=view,
                )
                return
            member = await _fresh_member(guild, interaction.user)
            if member is None:
                await _respond_panel(
                    interaction, error_embed("設置できません", "メンバー情報を取得できませんでした。"), view=view
                )
                return
            # メニューを開いている間にチャンネルやカテゴリが変わっている可能性がある。
            try:
                fresh_channel = await _text_channel(guild, channel.id)
            except ChannelLookupError:
                fresh_channel = None
            if fresh_channel is None:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "設置先のチャンネルが見つかりません。"),
                    view=view,
                )
                return
            problem = channel_usable_problem(fresh_channel, member) or channel_usable_problem(fresh_channel, guild.me)
            if problem:
                await _respond_panel(interaction, error_embed("設置できません", problem), view=view)
                return
            if category_id is not None and await _fetch_category(guild, category_id) is None:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "カテゴリが見つかりません。"),
                    view=view,
                )
                return
            role_ids = list(state["role_ids"])
            problems, warnings = support_role_problems(guild, role_ids, actor=member)
            if problems:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", _clip("\n".join(problems), 1000)),
                    view=view,
                )
                return
            try:
                panel_title = ticket_service.clean_title(str(state["title"]))
                panel_description = ticket_service.clean_description(str(state["description"]))
            except ValueError as error:
                await _respond_panel(interaction, error_embed("設置できません", str(error)), view=view)
                return
            try:
                message = await fresh_channel.send(
                    embed=_panel_embed(panel_title, panel_description), view=TicketPanelView()
                )
            except discord.Forbidden:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "Bot にこのチャンネルへ投稿する権限がありません。"),
                    view=view,
                )
                return
            except discord.HTTPException:
                logger.exception("チケットパネルの投稿に失敗しました")
                await _respond_panel(
                    interaction, error_embed("設置できません", "時間をおいて再試行してください。"), view=view
                )
                return
            try:
                created = await ticket_service.create_panel(
                    self.bot.db,
                    message_id=message.id,
                    guild_id=guild.id,
                    channel_id=fresh_channel.id,
                    category_id=category_id,
                    support_role_ids=role_ids,
                    title=panel_title,
                    description=panel_description,
                )
            except ValueError as error:
                await self._discard_panel_message(message)
                await _respond_panel(interaction, error_embed("設置できません", str(error)), view=view)
                return
            except Exception:
                logger.exception("チケットパネルの登録に失敗しました")
                await self._discard_panel_message(message)
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                    view=view,
                )
                return
            state["published"] = True
            embed = success_embed("チケットパネルを設置しました", f"{fresh_channel.mention} に投稿しました。")
            field(embed, "メッセージ ID", f"`{message.id}`", inline=True)
            field(embed, "サポートロール", f"{len(created.support_role_ids)} 個", inline=True)
            field(
                embed,
                "あとから変える",
                "`/ticket edit` でタイトル・説明文・サポートロールを変えられます。",
                inline=False,
            )
            if warnings:
                field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
            # 設置できたらメニューは閉じる（ボタンを残すと二重設置の元になる）。
            await _respond_panel(interaction, embed)

        async def publish(interaction: discord.Interaction) -> None:
            """設置ボタン: 連打・二重実行を防いでから投稿する。"""
            if state["published"]:
                await interaction.response.send_message(
                    embed=info_embed("設置済みです", "このメニューからの設置は完了しています。"),
                    ephemeral=True,
                )
                return
            if state["publishing"]:
                await interaction.response.send_message(
                    embed=info_embed("設置しています", "完了するまでお待ちください。"),
                    ephemeral=True,
                )
                return
            state["publishing"] = True
            try:
                await publish_locked(interaction)
            finally:
                state["publishing"] = False

        async def on_roles_selected(interaction: discord.Interaction) -> None:
            if not await ensure(interaction):
                return
            raw_data = interaction.data
            data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
            values = data.get("values")
            role_ids = [int(value) for value in values if value.isdecimal()] if isinstance(values, list) else []
            if not role_ids:
                await interaction.response.send_message(
                    embed=error_embed("ロールを選んでください", "サポートロールを 1 つ以上選んでください。"),
                    ephemeral=True,
                )
                return
            problems, warnings = support_role_problems(guild, role_ids, actor=interaction.user)
            if problems:
                await interaction.response.send_message(
                    embed=error_embed("このロールは選べません", _clip("\n".join(problems), 1000)),
                    ephemeral=True,
                )
                return
            if editing:
                await save(interaction, role_ids=role_ids)
                return
            if problem := await channel_problem():
                await interaction.response.send_message(embed=error_embed("設置できません", problem), ephemeral=True)
                return
            state["role_ids"] = role_ids
            embed = current_embed()
            if warnings:
                field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
            await interaction.response.edit_message(embed=embed, view=view)

        select: discord.ui.RoleSelect[discord.ui.View] = discord.ui.RoleSelect(
            placeholder="サポートロールを選ぶ（複数可・選んだロールに置き換えます）",
            min_values=1,
            max_values=ticket_service.MAX_SUPPORT_ROLES,
            row=0,
        )
        select.callback = on_roles_selected  # type: ignore[method-assign]
        view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)
        view.add_item(select)

        text_button: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="タイトル・説明を編集", style=discord.ButtonStyle.primary, emoji="📝", row=1
        )

        async def on_text(interaction: discord.Interaction) -> None:
            if not await ensure(interaction):
                return
            await interaction.response.send_modal(
                TicketPanelTextModal(
                    title_text=str(state["title"]),
                    description_text=str(state["description"]),
                    save=save if editing else save_draft,
                )
            )

        text_button.callback = on_text  # type: ignore[method-assign]
        view.add_item(text_button)

        if editing:
            clear: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="サポートロールを外す", style=discord.ButtonStyle.secondary, emoji="🧹", row=1
            )

            async def on_clear(interaction: discord.Interaction) -> None:
                if not await ensure(interaction):
                    return
                await save(interaction, role_ids=[])

            clear.callback = on_clear  # type: ignore[method-assign]
            view.add_item(clear)
        else:
            install: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="設置する", style=discord.ButtonStyle.success, emoji="🎫", row=1
            )
            install.callback = publish  # type: ignore[method-assign]
            view.add_item(install)

        close: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="閉じる", style=discord.ButtonStyle.secondary, row=2
        )

        async def on_close(interaction: discord.Interaction) -> None:
            if not await ensure(interaction):
                return
            await _respond_panel(interaction, info_embed("設定メニューを閉じました", "パネルはそのまま使えます。"))

        close.callback = on_close  # type: ignore[method-assign]
        view.add_item(close)
        return view

    async def _refresh_panel_message(self, guild: discord.Guild, panel: ticket_service.TicketPanel) -> bool:
        """保存済みパネルのメッセージ（Embed）を最新の内容に更新する。"""
        try:
            channel = await _text_channel(guild, panel.channel_id)
        except ChannelLookupError:
            logger.warning("パネルのチャンネルを取得できませんでした: %s", panel.channel_id)
            return False
        if channel is None:
            logger.warning("パネルのチャンネルが見つかりませんでした: %s", panel.channel_id)
            return False
        try:
            message = channel.get_partial_message(panel.message_id)
            await message.edit(embed=panel_embed(panel), view=TicketPanelView())
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("パネルのメッセージを更新できませんでした: %s", panel.message_id)
            return False
        return True
