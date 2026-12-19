"""ロールパネルの永続 View と、タイトル・説明文の編集 Modal。"""

from __future__ import annotations

import logging

import discord

from cogs.ui import (
    _clip,
    bot_db,
    error_embed,
    field,
    info_embed,
    reserved_role_problem,
    role_channel_overwrite_problem,
    role_is_dangerous,
    success_embed,
)
from services import rolepanel as rolepanel_service
from services.guild_settings import get_settings

from .constants import EPHEMERAL_UI_TIMEOUT
from .embeds import panel_embed
from .helpers import _selected_values
from .validation import can_assign

logger = logging.getLogger(__name__)


class RolePanelView(discord.ui.View):
    """ロールパネルの永続 View（`cog_load()` で登録する）。"""

    def __init__(
        self,
        panel: rolepanel_service.RolePanel | None = None,
        guild: discord.Guild | None = None,
        refresh=None,
    ) -> None:
        super().__init__(timeout=None)
        self.panel = panel
        # 管理側の更新と同じロック・最新行の読み直しを通すためのコールバック（Cog が渡す）。
        self.refresh = refresh

        options: list[discord.SelectOption] = []
        if panel is not None:
            for role_id in panel.role_ids:
                role = guild.get_role(role_id) if guild is not None else None
                label = role.name if role is not None else f"ロール {role_id}"
                options.append(discord.SelectOption(label=label[:100], value=str(role_id)))
        if not options:
            options = [discord.SelectOption(label="パネル未設定", value="none")]

        select: discord.ui.Select[discord.ui.View] = discord.ui.Select(
            placeholder="ロールを選択",
            custom_id="rolepanel:select",
            min_values=1,
            max_values=max(1, min(len(panel.role_ids), 25)) if panel and panel.multiple else 1,
            options=options,
        )
        select.callback = self.toggle_role  # type: ignore[method-assign]
        self.add_item(select)

        refresh = discord.ui.Button(
            label="表示を更新",
            style=discord.ButtonStyle.secondary,
            emoji="🔄",
            custom_id="rolepanel:refresh",
            row=1,
        )
        refresh.callback = self.refresh_panel
        self.add_item(refresh)

        check: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="所持ロール確認",
            style=discord.ButtonStyle.primary,
            emoji="📋",
            custom_id="rolepanel:check",
            row=1,
        )
        check.callback = self.check_roles  # type: ignore[method-assign]
        self.add_item(check)

    async def toggle_role(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このパネルはサーバー内でのみ使えます。"),
                ephemeral=True,
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        selected: list[int] = []
        for raw in _selected_values(interaction):
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value not in selected:
                selected.append(value)
        if not selected:
            await interaction.response.send_message(embed=error_embed("ロールを特定できません"), ephemeral=True)
            return
        panel = await rolepanel_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        plan = rolepanel_service.plan_toggle(
            [role.id for role in interaction.user.roles],
            panel.role_ids,
            selected,
            multiple=panel.multiple,
        )
        if plan.empty and not plan.ignored:
            await interaction.response.send_message(
                embed=error_embed("このロールは選べません", "パネルの設定が更新された可能性があります。"),
                ephemeral=True,
            )
            return

        add_roles: list[discord.Role] = []
        remove_roles: list[discord.Role] = []
        problems: list[str] = []
        # パネル作成後に admin/exempt/quarantine へ指定されたロールは配らない（付与直前の再検証）。
        settings = await get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        for role_id in plan.add:
            role = interaction.guild.get_role(role_id)
            if role is None:
                problems.append(f"`{role_id}`: ロールが削除された可能性があります。")
                continue
            reason = can_assign(interaction.guild, role)
            if reason is not None or (reason := reserved_role_problem(role, settings)):
                problems.append(f"{role.mention}: {reason}")
            elif role_is_dangerous(role):
                # パネル作成後に権限が付いた・古い設定が残っている場合の最終防衛。
                problems.append(f"{role.mention}: 危険な権限を持つため、このパネルからは付与できません。")
            elif overwrite_problem := role_channel_overwrite_problem(interaction.guild, role):
                # ロール全体の権限が安全でも、チャンネル上書きで非公開チャンネルを
                # 覗ける・チャンネル内でメッセージを消せるロールは配らない。
                problems.append(f"{role.mention}: {overwrite_problem}")
            else:
                add_roles.append(role)
        for role_id in plan.remove:
            role = interaction.guild.get_role(role_id)
            if role is None:
                continue
            # 単一選択で他のロールを外す場合は、外せないロールを黙って残す。
            if can_assign(interaction.guild, role) is not None:
                continue
            remove_roles.append(role)
        for role_id in plan.ignored:
            problems.append(f"`{role_id}`: このパネルでは選べないロールです。")

        if not panel.multiple:
            # 単一選択の切り替えは、付与と解除の両方ができる場合だけ実行する
            # （付与できないのに古いロールだけ外れる状態を防ぐ）。
            missing_targets = [
                role_id
                for role_id in plan.remove
                if (role := interaction.guild.get_role(role_id)) is not None
                and can_assign(interaction.guild, role) is not None
            ]
            if problems or missing_targets:
                embed = error_embed(
                    "ロールを切り替えられません",
                    "\n".join(problems)
                    or "選択中のロールを外せないため、切り替えを中止しました（Bot の権限やロールの位置を確認してください）。",
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

        if not add_roles and not remove_roles:
            embed = error_embed("ロールを変更できません", "\n".join(problems) or "Bot の権限を確認してください。")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        member = interaction.user
        # ロール操作は複数回の API 呼び出しになるため、先に応答を保留する。
        await interaction.response.defer(ephemeral=True)
        added_ok: list[discord.Role] = []
        try:
            # 付与は 1 つずつ行い、途中で失敗しても成功済みのロールだけを巻き戻せるようにする。
            for role in add_roles:
                await member.add_roles(role, reason="ロールパネル")
                added_ok.append(role)
            if remove_roles:
                await member.remove_roles(*remove_roles, reason="ロールパネル")
        except discord.Forbidden:
            if added_ok:
                # 付与だけ成功した場合は、単一選択の状態へ戻す（両方持ったままにしない）。
                try:
                    await member.remove_roles(*added_ok, reason="ロールパネル（切り替え失敗の巻き戻し）")
                except discord.HTTPException:
                    logger.warning("ロールパネルの巻き戻しに失敗しました user=%s", member.id)
            await interaction.followup.send(
                embed=error_embed("ロールを変更できません", "Bot の権限やロールの位置を確認してください。"),
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            logger.exception("ロールパネルでロール変更に失敗しました")
            if added_ok:
                # 付与だけ成功した可能性があるため、記録済みのロールを巻き戻す。
                try:
                    await member.remove_roles(*added_ok, reason="ロールパネル（切り替え失敗の巻き戻し）")
                except discord.HTTPException:
                    logger.warning("ロールパネルの巻き戻しに失敗しました user=%s", member.id)
            await interaction.followup.send(
                embed=error_embed("ロールを変更できません", "時間をおいて再試行してください。"),
                ephemeral=True,
            )
            return

        lines: list[str] = []
        if add_roles:
            lines.append("**付けたロール**\n" + "\n".join(f"✅ {role.mention}" for role in add_roles))
        if remove_roles:
            lines.append("**外したロール**\n" + "\n".join(f"🗑️ {role.mention}" for role in remove_roles))
        embed = success_embed("ロールを変更しました", "\n".join(lines))
        if problems:
            field(embed, "⚠️ 変更できなかったロール", _clip("\n".join(problems), 1000), inline=False)
        if not panel.multiple:
            embed.set_footer(text="1 つだけ選べるパネルです。別のロールを選ぶと切り替わります。")
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def check_roles(self, interaction: discord.Interaction) -> None:
        """押した人がこのパネルから今どれを持っているかをエフェメラル表示する。"""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このパネルはサーバー内でのみ使えます。"), ephemeral=True
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        panel = await rolepanel_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        held = {role.id for role in interaction.user.roles}
        owned = [
            role for role_id in panel.role_ids if (role := interaction.guild.get_role(role_id)) and role.id in held
        ]
        missing = [
            role for role_id in panel.role_ids if (role := interaction.guild.get_role(role_id)) and role.id not in held
        ]
        embed = info_embed(
            "📋 あなたの所持ロール",
            f"このパネルで選べるロールのうち、今持っているものです（{len(owned)} / {len(panel.role_ids)}）。",
        )
        embed.add_field(
            name="持っているロール",
            value="\n".join(f"✅ {role.mention}" for role in owned) or "なし",
            inline=False,
        )
        embed.add_field(
            name="まだ持っていないロール",
            value="\n".join(f"▫️ {role.mention}" for role in missing) or "なし（すべて所持）",
            inline=False,
        )
        embed.set_footer(
            text="1 つだけ選べるパネルでは、別のロールを選ぶと今のロールが外れます。"
            if not panel.multiple
            else "複数選択のパネルです。"
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def refresh_panel(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このパネルはサーバー内でのみ使えます。"), ephemeral=True
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "パネルのメッセージを特定できませんでした。"), ephemeral=True
            )
            return
        panel = await rolepanel_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        if self.refresh is None:
            await interaction.response.edit_message(
                embed=panel_embed(panel, interaction.guild), view=RolePanelView(panel, interaction.guild)
            )
            return
        # 管理側の更新と同じロックで、最新の行を読み直してから描画する
        # （古い表示が、あとから新しい表示を上書きしない）。
        await interaction.response.defer()
        if not await self.refresh(interaction.guild, panel):
            await interaction.followup.send(
                embed=error_embed("表示を更新できません", "時間をおいて、もう一度押してください。"),
                ephemeral=True,
            )


class PanelTextModal(discord.ui.Modal):
    """パネルのタイトル・説明文を編集する Modal（`/rolepanel edit` から開く）。"""

    def __init__(
        self,
        guild: discord.Guild,
        panel: rolepanel_service.RolePanel,
        *,
        save,
    ) -> None:
        super().__init__(title="パネルのタイトルと説明文を編集", timeout=EPHEMERAL_UI_TIMEOUT)
        self.guild = guild
        self.save = save
        # 開いた時点の値。変わっていない項目は送らない（他の人の同時編集を上書きしない）。
        self.original_title = panel.title
        self.original_description = panel.description
        self.title_input: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="タイトル",
            default=panel.title,
            max_length=rolepanel_service.MAX_TITLE,
            required=True,
        )
        self.description_input: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="説明文（空にすると既定の案内文になります）",
            default=panel.description,
            style=discord.TextStyle.paragraph,
            max_length=rolepanel_service.MAX_DESCRIPTION,
            required=False,
        )
        self.add_item(self.title_input)
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            title_text = str(self.title_input.value or "")
            description_text = str(self.description_input.value or "")
            # 変えた項目だけを保存する（変えていない説明文で、他の人の変更を巻き戻さない）。
            title = None if title_text.strip() == self.original_title else rolepanel_service.clean_title(title_text)
            description = (
                None
                if description_text.strip() == self.original_description
                else rolepanel_service.clean_description(description_text)
            )
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("保存できません", str(error)), ephemeral=True)
            return
        if title is None and description is None:
            await interaction.response.send_message(
                embed=info_embed("変更はありません", "タイトルも説明文も変わっていません。"), ephemeral=True
            )
            return
        await self.save(interaction, title=title, description=description)
