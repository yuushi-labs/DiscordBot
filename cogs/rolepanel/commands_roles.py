"""`/rolepanel add` / `remove` / `list`。"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import _clip, error_embed, group_command, info_embed, parse_role_ids, success_embed
from services import rolepanel as rolepanel_service
from services.guild_settings import get_settings

from .autocomplete import panel_autocomplete
from .commands_group import RolePanelGroupMixin
from .permissions import can_manage_roles, panel_access_problem, resolve_actor
from .validation import role_picker_problems

logger = logging.getLogger(__name__)


class RolesCommandsMixin(RolePanelGroupMixin):
    """`/rolepanel add` / `remove` / `list`。"""

    @group_command(
        RolePanelGroupMixin.rolepanel, name="add", description="既存のロールパネルに対象ロールを追加します。"
    )
    @app_commands.describe(
        panel_id="パネルID（Embed 左下の専用ID。候補から選べます）",
        roles="追加するロール（メンション・ID・名前をカンマかスペース区切り）",
        role="追加するロール（スラッシュでは選択式・任意）",
    )
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def add(
        self,
        ctx: commands.Context,
        panel_id: str,
        roles: str | None = None,
        role: discord.Role | None = None,
    ) -> None:
        await self._combine_roles(ctx, panel_id, roles=roles, role=role, adding=True)

    @group_command(RolePanelGroupMixin.rolepanel, name="remove", description="ロールパネルから対象ロールを外します。")
    @app_commands.describe(
        panel_id="パネルID（Embed 左下の専用ID。候補から選べます）",
        roles="外すロール（メンション・ID・名前をカンマかスペース区切り）",
        role="外すロール（スラッシュでは選択式・任意）",
    )
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def remove(
        self,
        ctx: commands.Context,
        panel_id: str,
        roles: str | None = None,
        role: discord.Role | None = None,
    ) -> None:
        await self._combine_roles(ctx, panel_id, roles=roles, role=role, adding=False)

    async def _combine_roles(
        self,
        ctx: commands.Context,
        panel_id: str,
        *,
        roles: str | None,
        role: discord.Role | None,
        adding: bool,
    ) -> None:
        """`roles`（メンション・ID・名前の一覧）と `role`（スラッシュのロール選択）をまとめる。

        プレフィックスではカンマ区切りの `roles` をそのまま受け取れるよう、リスト側を先に
        解釈する（従来の `.!rolepanel add 1 @a,@b` を壊さない）。
        """
        guild = ctx.guild
        assert guild is not None
        resolved, missing = parse_role_ids(roles, guild) if roles else ([], [])
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        targets = [*resolved]
        if role is not None and all(existing.id != role.id for existing in targets):
            targets.append(role)
        if not targets:
            await ctx.reply(
                embed=error_embed(
                    "ロールを指定してください",
                    "`role`（スラッシュの選択）か `roles`（メンション・ID・名前をカンマ区切り）で指定してください。",
                ),
                mention_author=False,
            )
            return
        await self._change_roles(ctx, panel_id, targets, adding=adding)

    async def _change_roles(
        self,
        ctx: commands.Context,
        panel_id: str,
        roles: list[discord.Role],
        *,
        adding: bool,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            panel = await rolepanel_service.resolve_panel(self.bot.db, guild.id, panel_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("パネルIDが正しくありません", str(error)), mention_author=False)
            return
        if panel is None:
            await ctx.reply(
                embed=error_embed(
                    "パネルが見つかりません",
                    f"`{panel_id}` のパネルはこのサーバーに登録されていません。`/rolepanel list` で専用IDを確認してください。",
                ),
                mention_author=False,
            )
            return
        if problem := panel_access_problem(guild, panel, ctx.author):
            await ctx.reply(
                embed=error_embed("操作できません", problem),
                mention_author=False,
            )
            return
        # ロック待ちやメッセージ更新で 3 秒を超えても失敗しないよう、先に応答を保留する
        # （プレフィックス実行では何もしない）。
        await ctx.defer()
        # 再投稿（メッセージ ID の付け替え）と直列化する。ロックの後に読み直し、
        # 権限が変わっていればもう一度確認する。
        async with self._panel_lock(panel.guild_id, panel.short_id):
            actor = await resolve_actor(guild, ctx.author)
            if actor is None or not can_manage_roles(actor):
                await ctx.reply(
                    embed=error_embed("変更できません", "「ロールの管理」権限がなくなったため実行できません。"),
                    mention_author=False,
                )
                return
            current = await rolepanel_service.get_panel(self.bot.db, panel.message_id)
            if current is None:
                await ctx.reply(
                    embed=error_embed("パネルが見つかりません", "削除された可能性があります。"),
                    mention_author=False,
                )
                return
            if problem := panel_access_problem(guild, current, actor):
                await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
                return
            if adding:
                settings = await get_settings(self.bot.db, guild.id)
                # スラッシュの Role は受信時の写し（階層・権限が古い）。ID から最新のロールを引き直して検証する。
                problems = role_picker_problems(guild, [role.id for role in roles], actor=actor, settings=settings)
                if problems:
                    await ctx.reply(
                        embed=error_embed("追加できません", _clip("\n".join(problems), 1000)), mention_author=False
                    )
                    return
            try:
                updated = (
                    await rolepanel_service.add_roles(
                        self.bot.db, current.message_id, [role.id for role in roles], guild_id=guild.id
                    )
                    if adding
                    else await rolepanel_service.remove_roles(
                        self.bot.db, current.message_id, [role.id for role in roles], guild_id=guild.id
                    )
                )
            except ValueError as error:
                await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
                return
            if updated is None:
                await ctx.reply(
                    embed=error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                    mention_author=False,
                )
                return
            refreshed = await self._refresh_locked(guild, updated)
        description = f"パネルID: `{updated.short_id}` / 対象ロール: {len(updated.role_ids)} 個"
        if not refreshed:
            description += "\n⚠️ 元のメッセージを更新できませんでした。`/rolepanel repost` で投稿し直してください。"
        await ctx.reply(embed=success_embed("ロールパネルを更新しました", description), mention_author=False)

    @group_command(
        RolePanelGroupMixin.rolepanel, name="list", description="このサーバーのロールパネル一覧を表示します。"
    )
    @commands.has_guild_permissions(manage_roles=True)
    async def list_panels(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        # パネルのタイトル・ID は、そのチャンネルを見られない人には見せない。
        # プレフィックス実行では内容を出さないので、問い合わせる前に案内だけ返す。
        if ctx.interaction is None:
            await ctx.reply(
                embed=info_embed(
                    "一覧はスラッシュコマンドで表示します",
                    "パネルの一覧にはタイトルや専用IDが含まれるため、実行した人だけに見える形で表示します。\n"
                    "`/rolepanel list` を実行してください。",
                ),
                mention_author=False,
            )
            return
        # 見られないチャンネルのパネルは、タイトルも含めて見せない（管理権限≠閲覧権限）。
        # 件数は「一部の抜き出し」ではなく、実際の登録数を数える（1 回のクエリを分割して読む）。
        visible_count = 0
        hidden = 0
        newest: list[rolepanel_service.RolePanel] = []
        async for batch in rolepanel_service.iter_panels(self.bot.db, guild.id):
            for panel in batch:
                if panel_access_problem(guild, panel, ctx.author) is not None:
                    hidden += 1
                    continue
                visible_count += 1
                newest.append(panel)
                newest.sort(key=lambda item: item.created_at, reverse=True)
                del newest[10:]
        embed = info_embed("ロールパネル一覧", f"登録数: {visible_count} 件")
        if not visible_count:
            embed.add_field(name="パネルなし", value="`/rolepanel create` で作成できます。", inline=False)
        for panel in newest:
            channel = guild.get_channel(panel.channel_id)
            embed.add_field(
                name=_clip(f"#{panel.short_id} {panel.title}", 100),
                value=(
                    f"パネルID: `{panel.short_id}`\n"
                    f"メッセージ ID: `{panel.message_id}`\n"
                    f"チャンネル: {channel.mention if channel else '`不明`'}\n"
                    f"ロール数: {len(panel.role_ids)} / モード: `{panel.mode}`"
                ),
                inline=False,
            )
        if hidden:
            embed.set_footer(text=f"見る権限の無いチャンネルのパネル {hidden} 件は表示していません。")
        await ctx.interaction.response.send_message(embed=embed, ephemeral=True)
