"""ロールパネル（`/rolepanel`）— ボタン／セレクトでロールを付け外しするパネル。"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    channel_usable_problem,
    error_embed,
    field,
    info_embed,
    parse_message_id,
    parse_role_ids,
    personal_reply,
    reserved_role_problem,
    role_assign_problem,
    role_channel_overwrite_problem,
    role_hierarchy_problem,
    role_is_dangerous,
    success_embed,
)
from services import rolepanel as rolepanel_service
from services.guild_settings import get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def can_assign(guild: discord.Guild, role: discord.Role) -> str | None:
    """Bot がそのロールを付け外しできるか。できない理由を返す（問題なければ `None`）。"""
    return role_hierarchy_problem(guild, role)


def panel_embed(panel: rolepanel_service.RolePanel, guild: discord.Guild) -> discord.Embed:
    embed = info_embed(panel.title, panel.description or "下のメニューからロールを選んでください。")
    lines = []
    for role_id in panel.role_ids:
        role = guild.get_role(role_id)
        lines.append(f"• {role.mention if role else f'`{role_id}`（削除済み）'}")
    embed.add_field(
        name="選べるロール",
        value="\n".join(lines) or "設定されたロールがありません。",
        inline=False,
    )
    embed.add_field(
        name="選択モード",
        value="1 つだけ選べます（別のロールを選ぶと切り替わります）"
        if not panel.multiple
        else "複数選べます（もう一度選ぶと外れます）",
        inline=False,
    )
    problems = [
        f"• {reason}"
        for role_id in panel.role_ids
        if (role := guild.get_role(role_id)) and (reason := can_assign(guild, role))
    ]
    if problems:
        field(embed, "⚠️ 設定に問題があります", "\n".join(problems), inline=False)
    embed.set_footer(text="このパネルは再起動後もそのまま使えます。下のボタンで自分のロールを確認できます。")
    return embed


class RolePanelView(discord.ui.View):
    """ロールパネルの永続 View（`cog_load()` で登録する）。"""

    def __init__(
        self,
        panel: rolepanel_service.RolePanel | None = None,
        guild: discord.Guild | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.panel = panel

        options: list[discord.SelectOption] = []
        if panel is not None:
            for role_id in panel.role_ids:
                role = guild.get_role(role_id) if guild is not None else None
                label = role.name if role is not None else f"ロール {role_id}"
                options.append(discord.SelectOption(label=label[:100], value=str(role_id)))
        if not options:
            options = [discord.SelectOption(label="パネル未設定", value="none")]

        select = discord.ui.Select(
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
        refresh.callback = self.refresh_panel  # type: ignore[method-assign]
        self.add_item(refresh)

        check = discord.ui.Button(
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
        values = interaction.data.get("values") if interaction.data else None
        selected: list[int] = []
        for raw in values or []:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value not in selected:
                selected.append(value)
        if not selected:
            await interaction.response.send_message(embed=error_embed("ロールを特定できません"), ephemeral=True)
            return
        panel = await rolepanel_service.get_panel(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined]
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
        panel = await rolepanel_service.get_panel(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined]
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
        panel = await rolepanel_service.get_panel(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined]
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(
            embed=panel_embed(panel, interaction.guild), view=RolePanelView(panel, interaction.guild)
        )


class RolePanel(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(RolePanelView())

    async def cog_unload(self) -> None:
        # 登録済みの永続 View は discord.py 側で再利用される。追加の後始末は不要。
        return None

    @commands.hybrid_group(
        name="rolepanel",
        description="ボタン／セレクトでロールを付け外しできるパネルを管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def rolepanel(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "ロールパネルの使い方",
                "`/rolepanel create` でパネルを作成します。\n"
                "`/rolepanel add`・`/rolepanel remove` で対象ロールを変更、`/rolepanel list` で一覧を確認できます。",
            ),
            mention_author=False,
        )

    @rolepanel.command(name="create", description="ロールパネルを投稿します。")
    @app_commands.describe(
        title="パネルのタイトル",
        roles="付与するロール（メンション・ID・ロール名をカンマかスペース区切り）",
        description="パネルの説明文（任意）",
        mode="single は 1 つだけ、multi は複数選択できます",
        channel="投稿先のチャンネル（省略すると実行したチャンネル）",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="single（1 つだけ）", value="single"),
            app_commands.Choice(name="multi（複数可）", value="multi"),
        ]
    )
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def create(
        self,
        ctx: commands.Context,
        title: str,
        roles: str,
        description: str | None = None,
        mode: str = "multi",
        channel: discord.TextChannel | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        resolved, missing = parse_role_ids(roles, guild)
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        try:
            rolepanel_service.validate_mode(mode)
            rolepanel_service.clean_title(title)
            rolepanel_service.clean_description(description)
            rolepanel_service.normalize_role_ids([role.id for role in resolved])
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        # 実行者が扱えるロールか（階層・危険権限）を登録前に検証する。
        blocked = [
            f"{role.name}: {reason}"
            for role in resolved
            if (reason := role_assign_problem(guild, role, actor=ctx.author, allow_dangerous=False))
        ]
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("投稿できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author):
            await ctx.reply(embed=error_embed("投稿できません", problem), mention_author=False)
            return
        if problem := channel_usable_problem(target, guild.me):
            await ctx.reply(
                embed=error_embed("投稿できません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                mention_author=False,
            )
            return
        bot_problem = [f"{role.name}: {reason}" for role in resolved if (reason := can_assign(guild, role))]
        if bot_problem:
            await ctx.reply(
                embed=error_embed(
                    "作成できません",
                    "次のロールは Bot の権限や階層の関係で操作できません。\n" + "\n".join(bot_problem),
                ),
                mention_author=False,
            )
            return
        if blocked:
            await ctx.reply(
                embed=error_embed(
                    "作成できません",
                    "あなたが付与できないロールが含まれています（自分より上のロール・管理者などの危険な権限を持つロール）。\n"
                    + _clip("\n".join(blocked), 1000),
                ),
                mention_author=False,
            )
            return

        embed = info_embed(title, description or "下のメニューからロールを選んでください。")
        field(embed, "選べるロール", "\n".join(f"• {role.mention}" for role in resolved), inline=False)
        field(
            embed,
            "選択モード",
            "1 つだけ選べます" if mode == "single" else "複数選べます",
            inline=False,
        )
        message = await target.send(embed=embed)

        try:
            panel = await rolepanel_service.create_panel(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                channel_id=target.id,
                title=title,
                description=description or "",
                mode=mode,
                role_ids=[role.id for role in resolved],
            )
        except Exception:
            # 登録できなかったパネルを残さない（ボタンを押しても «パネルが見つかりません» になるため）。
            logger.exception("ロールパネルの登録に失敗しました: %s", message.id)
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            await ctx.reply(
                embed=error_embed("作成できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                mention_author=False,
            )
            return
        try:
            await message.edit(embed=panel_embed(panel, guild), view=RolePanelView(panel, guild))
        except discord.HTTPException:
            # ボタン無しのパネルを残さない（押しても何も起きないメッセージを見せない）。
            logger.warning("ロールパネルの表示更新に失敗しました: %s", message.id)
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            await rolepanel_service.delete_panel(self.bot.db, message.id)
            await ctx.reply(
                embed=error_embed("作成できません", "パネルの表示に失敗しました。もう一度お試しください。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed(
                "ロールパネルを作成しました",
                f"{target.mention} に投稿しました（メッセージ ID: `{message.id}`）。",
            ),
            mention_author=False,
        )

    @rolepanel.command(name="add", description="既存のロールパネルに対象ロールを追加します。")
    @app_commands.describe(message_id="パネルのメッセージ ID", roles="追加するロール（メンション・ID・名前）")
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def add(self, ctx: commands.Context, message_id: str, roles: str) -> None:
        await self._change_roles(ctx, message_id, roles, adding=True)

    @rolepanel.command(name="remove", description="ロールパネルから対象ロールを外します。")
    @app_commands.describe(message_id="パネルのメッセージ ID", roles="外すロール（メンション・ID・名前）")
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def remove(self, ctx: commands.Context, message_id: str, roles: str) -> None:
        await self._change_roles(ctx, message_id, roles, adding=False)

    async def _change_roles(self, ctx: commands.Context, message_id: str, roles: str, *, adding: bool) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            panel_id = parse_message_id(message_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません", str(error)), mention_author=False)
            return
        resolved, missing = parse_role_ids(roles, guild)
        if missing or not resolved:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing) or roles}"),
                mention_author=False,
            )
            return
        if adding:
            blocked = [
                f"{role.name}: {reason}"
                for role in resolved
                if (reason := role_assign_problem(guild, role, actor=ctx.author, allow_dangerous=False))
            ]
            if blocked:
                await ctx.reply(
                    embed=error_embed("追加できません", _clip("\n".join(blocked), 1000)), mention_author=False
                )
                return
        try:
            panel = (
                await rolepanel_service.add_roles(
                    self.bot.db, panel_id, [role.id for role in resolved], guild_id=guild.id
                )
                if adding
                else await rolepanel_service.remove_roles(
                    self.bot.db, panel_id, [role.id for role in resolved], guild_id=guild.id
                )
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        if panel is None:
            await ctx.reply(
                embed=error_embed("パネルが見つかりません", f"`{panel_id}` のパネルは登録されていません。"),
                mention_author=False,
            )
            return
        await self._refresh_message(guild, panel)
        await ctx.reply(
            embed=success_embed("ロールパネルを更新しました", f"対象ロール: {len(panel.role_ids)} 個"),
            mention_author=False,
        )

    @rolepanel.command(name="list", description="このサーバーのロールパネル一覧を表示します。")
    @commands.has_guild_permissions(manage_roles=True)
    async def list_panels(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        panels = await rolepanel_service.list_panels(self.bot.db, guild.id)
        embed = info_embed("ロールパネル一覧", f"登録数: {len(panels)} 件")
        if not panels:
            embed.add_field(name="パネルなし", value="`/rolepanel create` で作成できます。", inline=False)
        for panel in panels[:10]:
            channel = guild.get_channel(panel.channel_id)
            embed.add_field(
                name=_clip(panel.title, 100),
                value=(
                    f"メッセージ ID: `{panel.message_id}`\n"
                    f"チャンネル: {channel.mention if channel else '`不明`'}\n"
                    f"ロール数: {len(panel.role_ids)} / モード: `{panel.mode}`"
                ),
                inline=False,
            )
        await personal_reply(ctx, embed=embed)

    async def _refresh_message(self, guild: discord.Guild, panel: rolepanel_service.RolePanel) -> None:
        channel = guild.get_channel(panel.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            message = channel.get_partial_message(panel.message_id)
            await message.edit(embed=panel_embed(panel, guild), view=RolePanelView(panel, guild))
        except discord.HTTPException:
            logger.warning("ロールパネルのメッセージ更新に失敗しました: %s", panel.message_id)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(RolePanel(bot))
