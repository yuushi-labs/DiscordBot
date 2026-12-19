"""`/rolepanel repost` / `delete` / `edit`。"""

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
    group_command,
    info_embed,
    success_embed,
    warning_embed,
)
from services import rolepanel as rolepanel_service

from .autocomplete import panel_autocomplete
from .commands_group import RolePanelGroupMixin
from .embeds import edit_embed, panel_embed
from .permissions import can_manage_roles, panel_access_problem, resolve_actor

logger = logging.getLogger(__name__)


class LifecycleCommandsMixin(RolePanelGroupMixin):
    """`/rolepanel repost` / `delete` / `edit`。"""

    @group_command(
        RolePanelGroupMixin.rolepanel,
        name="repost",
        description="ロールパネルを同じ設定・同じ専用IDのまま投稿し直します。",
    )
    @app_commands.describe(
        panel_id="パネルID（Embed 左下の専用ID。候補から選べます）",
        channel="投稿先のチャンネル（省略すると元のチャンネル）",
    )
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def repost(self, ctx: commands.Context, panel_id: str, channel: discord.TextChannel | None = None) -> None:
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
                embed=error_embed("操作できません", f"元のパネルを表示できません。\n{problem}"), mention_author=False
            )
            return

        target = channel or guild.get_channel(panel.channel_id) or ctx.channel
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

        await ctx.defer()
        # 再投稿は「メッセージの付け替え」と「ボタンの取り付け」の間が一時的な状態になる。
        # その間に別の再投稿や設定変更（add/remove/edit）が割り込まないよう、パネル単位で直列化する。
        async with self._panel_lock(panel.guild_id, panel.short_id):
            # ロックの後に読み直す（待っている間に権限・パネルが変わっているかもしれない）。
            actor = await resolve_actor(guild, ctx.author)
            if actor is None or not can_manage_roles(actor):
                await ctx.reply(
                    embed=error_embed("投稿できません", "「ロールの管理」権限がなくなったため実行できません。"),
                    mention_author=False,
                )
                return
            if problem := channel_usable_problem(target, actor):
                await ctx.reply(embed=error_embed("投稿できません", problem), mention_author=False)
                return
            if problem := channel_usable_problem(target, guild.me):
                await ctx.reply(
                    embed=error_embed("投稿できません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                    mention_author=False,
                )
                return
            latest = await rolepanel_service.get_panel(self.bot.db, panel.message_id)
            if latest is None:
                await ctx.reply(
                    embed=error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                    mention_author=False,
                )
                return
            if problem := panel_access_problem(guild, latest, actor):
                await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
                return
            try:
                # 操作ボタン（永続 View）は登録が終わるまで付けない。
                # 先に付けると、登録前の一瞬に押された人が «パネルが見つかりません» になる。
                message = await target.send(
                    embed=panel_embed(latest, guild), allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                logger.exception("ロールパネルの再投稿に失敗しました channel=%s", target.id)
                await ctx.reply(
                    embed=error_embed(
                        "投稿できません", "パネルを投稿できませんでした（Bot の権限を確認してください）。"
                    ),
                    mention_author=False,
                )
                return

            try:
                updated = await rolepanel_service.move_panel(
                    self.bot.db,
                    latest.message_id,
                    guild_id=guild.id,
                    new_message_id=message.id,
                    new_channel_id=target.id,
                )
            except Exception:
                logger.exception("ロールパネルの再投稿を登録できませんでした: %s", message.id)
                with contextlib.suppress(discord.HTTPException):
                    await message.delete()
                await ctx.reply(
                    embed=error_embed("投稿できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                    mention_author=False,
                )
                return
            if updated is None:
                with contextlib.suppress(discord.HTTPException):
                    await message.delete()
                await ctx.reply(
                    embed=error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                    mention_author=False,
                )
                return

            # 登録できたら、最新の設定を読み直して操作ボタンを付ける（描画と保存内容をずらさない）。
            if not await self._refresh_locked(guild, updated):
                logger.error("ロールパネルの再投稿に操作ボタンを付けられませんでした: %s", message.id)
                await self._recover_failed_repost(ctx, guild, original=latest, replacement=message)
                return

            # 旧メッセージが残っていれば消す（残っていなくても成功扱い）。
            old_channel = guild.get_channel(latest.channel_id)
            if isinstance(old_channel, discord.TextChannel) and latest.message_id != message.id:
                with contextlib.suppress(discord.HTTPException):
                    await old_channel.get_partial_message(latest.message_id).delete()

        await ctx.reply(
            embed=success_embed(
                "ロールパネルを投稿し直しました",
                f"{target.mention} に投稿しました（パネルID: `{updated.short_id}` / メッセージ ID: `{updated.message_id}`）。",
            ),
            mention_author=False,
        )

    async def _recover_failed_repost(
        self,
        ctx: commands.Context,
        guild: discord.Guild,
        *,
        original: rolepanel_service.RolePanel,
        replacement: discord.Message,
    ) -> None:
        """再投稿で操作ボタンを付けられなかったときの後始末（ロックを持ったまま呼ぶ）。

        元のメッセージがまだ残っていて、登録がまだ失敗した投稿を指している場合だけ元へ戻す。
        戻せない場合は、どちらの投稿が登録されているかを正直に伝える（黙って両方壊さない）。
        """
        original_available = False
        old_channel = guild.get_channel(original.channel_id)
        if isinstance(old_channel, discord.TextChannel):
            try:
                await old_channel.fetch_message(original.message_id)
                original_available = True
            except discord.HTTPException:
                logger.warning("再投稿の元メッセージを確認できませんでした: %s", original.message_id)

        if not original_available:
            await ctx.reply(
                embed=error_embed(
                    "投稿しましたが操作ボタンを付けられませんでした",
                    "元のメッセージは既に無いため、戻さずに新しい投稿を登録したままにしています。"
                    "`/rolepanel repost` でもう一度やり直してください。",
                ),
                mention_author=False,
            )
            return

        try:
            restored = await rolepanel_service.restore_panel_location(
                self.bot.db,
                guild_id=guild.id,
                expected_message_id=replacement.id,
                message_id=original.message_id,
                channel_id=original.channel_id,
            )
        except Exception:
            logger.exception(
                "再投稿の巻き戻しに失敗しました original=%s replacement=%s", original.message_id, replacement.id
            )
            await ctx.reply(
                embed=error_embed(
                    "投稿しましたが操作ボタンを付けられませんでした",
                    "登録の巻き戻しにも失敗しました。パネルは新しいメッセージに登録されています。"
                    "`/rolepanel list` で確認し、`/rolepanel repost` でやり直してください。",
                ),
                mention_author=False,
            )
            return
        if not restored:
            await ctx.reply(
                embed=error_embed(
                    "投稿しましたが操作ボタンを付けられませんでした",
                    "登録を元に戻せませんでした（別の操作で変更された可能性があります）。"
                    "`/rolepanel list` で状態を確認し、必要なら `/rolepanel repost` でやり直してください。",
                ),
                mention_author=False,
            )
            return
        with contextlib.suppress(discord.HTTPException):
            await replacement.delete()
        await ctx.reply(
            embed=error_embed(
                "投稿し直せませんでした",
                "元のパネルはそのまま使えます。時間をおいて、もう一度お試しください。",
            ),
            mention_author=False,
        )

    @group_command(
        RolePanelGroupMixin.rolepanel, name="delete", description="ロールパネルを削除します（確認ボタン付き）。"
    )
    @app_commands.describe(panel_id="パネルID（Embed 左下の専用ID。候補から選べます）")
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def delete_panel(self, ctx: commands.Context, panel_id: str) -> None:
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
            await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
            return
        view = self._build_delete_view(guild=guild, panel=panel, owner_id=ctx.author.id)
        channel = guild.get_channel(panel.channel_id)
        embed = warning_embed(
            "このロールパネルを削除しますか？",
            "削除するとパネルのメッセージも消え、元に戻せません。",
        )
        embed.add_field(name="パネルID", value=f"`{panel.short_id}`", inline=True)
        embed.add_field(name="タイトル", value=_clip(panel.title, 256), inline=True)
        embed.add_field(name="チャンネル", value=channel.mention if channel else "`不明`", inline=True)
        embed.add_field(name="対象ロール", value=f"{len(panel.role_ids)} 個", inline=True)
        embed.set_footer(text="この確認メニューは実行した人だけが操作できます。")
        if ctx.interaction is not None:
            await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            # プレフィックス実行の返信は誰でも読めるため、パネルの内容入りのメニューは出さない。
            await ctx.reply(
                embed=info_embed(
                    "確認メニューはスラッシュコマンドで開きます",
                    "削除は、パネルの内容を含む確認画面（実行した人だけに表示）で行います。\n"
                    "`/rolepanel delete` を実行してください。",
                ),
                mention_author=False,
            )

    @group_command(
        RolePanelGroupMixin.rolepanel,
        name="edit",
        description="パネルのタイトル・説明文・選択モード・対象ロールを編集します。",
    )
    @app_commands.describe(panel_id="パネルID（Embed 左下の専用ID。候補から選べます）")
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def edit(self, ctx: commands.Context, panel_id: str) -> None:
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
            await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
            return
        view = self._build_edit_view(guild=guild, panel=panel, owner_id=ctx.author.id)
        if ctx.interaction is not None:
            await ctx.interaction.response.send_message(embed=edit_embed(panel, guild), view=view, ephemeral=True)
        else:
            # プレフィックス実行の返信は誰でも読めるため、パネルの内容入りのメニューは出さない。
            await ctx.reply(
                embed=info_embed(
                    "編集メニューはスラッシュコマンドで開きます",
                    "編集は、パネルの内容を含むメニュー（実行した人だけに表示）で行います。\n"
                    "`/rolepanel edit` を実行してください。",
                ),
                mention_author=False,
            )
