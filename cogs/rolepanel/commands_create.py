"""`/rolepanel create` と、パネルの投稿・登録。"""

from __future__ import annotations

import contextlib
import logging

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    channel_usable_problem,
    error_embed,
    field,
    group_command,
    info_embed,
    parse_role_ids,
    success_embed,
)
from services import rolepanel as rolepanel_service
from services.guild_settings import get_settings

from .commands_group import RolePanelGroupMixin
from .embeds import panel_embed
from .validation import role_setup_problems

logger = logging.getLogger(__name__)


class CreateCommandsMixin(RolePanelGroupMixin):
    """`/rolepanel create` とパネルの投稿・登録。"""

    @group_command(RolePanelGroupMixin.rolepanel, name="create", description="ロールパネルを投稿します。")
    @app_commands.describe(
        title="パネルのタイトル",
        roles="付与するロール（メンション・ID・ロール名をカンマかスペース区切り）。省略すると選択メニューを表示します",
        description="パネルの説明文（任意）",
        mode="single は 1 つだけ、multi は複数選択できます",
        style="select はセレクト式、button はロールごとに 1 ボタン（ボタン式は 20 個まで）",
        channel="投稿先のチャンネル（省略すると実行したチャンネル）",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="single（1 つだけ）", value="single"),
            app_commands.Choice(name="multi（複数可）", value="multi"),
        ],
        style=[
            app_commands.Choice(name="セレクト式 (select)", value="select"),
            app_commands.Choice(name="ボタン式 (button)", value="button"),
        ],
    )
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def create(
        self,
        ctx: commands.Context,
        title: str,
        roles: str | None = None,
        description: str | None = None,
        mode: str = "multi",
        style: str = "select",
        channel: discord.TextChannel | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            title = rolepanel_service.clean_title(title)
            description = rolepanel_service.clean_description(description)
            mode = rolepanel_service.validate_mode(mode)
            style = rolepanel_service.validate_style(style)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return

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

        if roles is None:
            await self._show_role_picker(
                ctx, title=title, description=description or "", mode=mode, channel=target, style=style
            )
            return

        resolved, missing = parse_role_ids(roles, guild)
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        if not resolved:
            await ctx.reply(
                embed=error_embed("ロールを指定してください", "対象ロールを 1 つ以上指定してください。"),
                mention_author=False,
            )
            return
        try:
            resolved_ids = rolepanel_service.normalize_role_ids([role.id for role in resolved])
            rolepanel_service.check_style_capacity(style, resolved_ids)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        settings = await get_settings(self.bot.db, guild.id)
        problems = role_setup_problems(guild, resolved, actor=ctx.author, settings=settings)
        if problems:
            await ctx.reply(
                embed=error_embed(
                    "作成できません",
                    "次のロールはこのパネルに設定できません（Bot かあなたの階層不足・危険な権限・予約ロール）。\n"
                    + _clip("\n".join(problems), 1000),
                ),
                mention_author=False,
            )
            return

        panel, problem = await self._publish_panel(
            guild,
            target,
            title=title,
            description=description,
            mode=mode,
            role_ids=[role.id for role in resolved],
            style=style,
        )
        if panel is None:
            await ctx.reply(
                embed=error_embed("作成できません", problem or "パネルを作成できませんでした。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed(
                "ロールパネルを作成しました",
                f"{target.mention} に投稿しました（パネルID: `{panel.short_id}` / メッセージ ID: `{panel.message_id}`）。\n"
                f"`/rolepanel add {panel.short_id}` のように専用IDで操作できます。",
            ),
            mention_author=False,
        )

    async def _show_role_picker(
        self,
        ctx: commands.Context,
        *,
        title: str,
        description: str,
        mode: str,
        channel: discord.TextChannel,
        style: str = "select",
    ) -> None:
        """ロールを省略した `create` で、実行した人だけに見えるロール選択メニューを出す。"""
        if ctx.interaction is None:
            await ctx.reply(
                embed=error_embed(
                    "ロールを指定してください",
                    "ロールの選択メニューはスラッシュコマンド（`/rolepanel create`）で使えます。\n"
                    "`.!rolepanel create タイトル @ロール` のように、ロールをメンションで指定することもできます。",
                ),
                mention_author=False,
            )
            return
        if ctx.guild is None:
            return
        view = self._build_create_view(
            guild=ctx.guild,
            channel=channel,
            title=title,
            description=description,
            mode=mode,
            owner_id=ctx.author.id,
            style=style,
        )
        embed = info_embed(
            f"ロールを選択 — {title}", "このパネルに出すロールを選んでから「このロールで作成」を押してください。"
        )
        embed.add_field(name="選択モード", value="1 つだけ" if mode == "single" else "複数可", inline=False)
        embed.add_field(name="操作方式", value=rolepanel_service.STYLE_LABELS.get(style, style), inline=False)
        embed.add_field(name="投稿先", value=channel.mention, inline=False)
        embed.set_footer(text="このメニューは実行した人だけに見えます。")
        await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def _publish_panel(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        *,
        title: str,
        description: str,
        mode: str,
        role_ids: list[int],
        style: str = "select",
    ) -> tuple[rolepanel_service.RolePanel | None, str | None]:
        """パネルをチャンネルに投稿し、DB に登録して永続 View を付ける。

        戻り値は `(パネル, 失敗理由)`。途中で失敗したら投稿したメッセージは残さない。
        """
        roles = [role for role_id in role_ids if (role := guild.get_role(role_id)) is not None]
        default_description = (
            "下のボタンからロールを選んでください。"
            if style == "button"
            else "下のメニューからロールを選んでください。"
        )
        embed = info_embed(title, description or default_description)
        field(embed, "選べるロール", "\n".join(f"• {role.mention}" for role in roles) or "なし", inline=False)
        field(embed, "選択モード", "1 つだけ選べます" if mode == "single" else "複数選べます", inline=False)
        field(embed, "操作方式", rolepanel_service.STYLE_LABELS.get(style, style), inline=False)
        try:
            message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("ロールパネルの投稿に失敗しました channel=%s", channel.id)
            return None, "パネルを投稿できませんでした（Bot の権限を確認してください）。"

        try:
            panel = await rolepanel_service.create_panel(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                channel_id=channel.id,
                title=title,
                description=description,
                mode=mode,
                role_ids=role_ids,
                style=style,
            )
        except ValueError as error:
            # 予約ロールとの重なりなど、設定そのものの問題はそのまま伝える。
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            return None, str(error)
        except Exception:
            # 登録できなかったパネルを残さない（ボタンを押しても «パネルが見つかりません» になるため）。
            logger.exception("ロールパネルの登録に失敗しました: %s", message.id)
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            return None, "パネルの登録に失敗しました。もう一度お試しください。"

        try:
            await message.edit(embed=panel_embed(panel, guild), view=self.panel_view(panel, guild))
        except discord.HTTPException:
            # ボタン無しのパネルを残さない（押しても何も起きないメッセージを見せない）。
            logger.warning("ロールパネルの表示更新に失敗しました: %s", message.id)
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            with contextlib.suppress(Exception):
                await rolepanel_service.delete_panel(self.bot.db, message.id, guild_id=guild.id)
            return None, "パネルの表示に失敗しました。もう一度お試しください。"
        return panel, None
