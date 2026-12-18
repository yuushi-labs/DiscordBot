"""チャンネル操作のコマンド（低速モード・ロック・ロック解除）。"""

from __future__ import annotations

from typing import Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import channel_usable_problem, error_embed, hybrid_command, success_embed
from services import moderation, view_state

from .base import AdminBase
from .confirm import confirm_embed
from .records import _record_punishment
from .views import LockConfirmView


class ChannelsMixin(AdminBase):
    """低速モード・ロック・ロック解除のコマンド。"""

    @hybrid_command(name="slowmode", description="チャンネルの低速モードを設定します。")
    @app_commands.describe(seconds="秒数（0 で解除、最大 21600）", channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def slowmode(
        self,
        ctx: commands.Context,
        seconds: int,
        channel: discord.TextChannel | None = None,
    ) -> None:
        assert ctx.guild is not None
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("設定できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author, permission="manage_channels"):
            await ctx.reply(embed=error_embed("設定できません", problem), mention_author=False)
            return
        assert ctx.guild.me is not None
        if problem := channel_usable_problem(target, ctx.guild.me, permission="manage_channels"):
            await ctx.reply(
                embed=error_embed("設定できません", f"Bot がこのチャンネルを操作できません。\n{problem}"),
                mention_author=False,
            )
            return
        seconds = max(0, min(seconds, 21600))
        await ctx.defer()
        try:
            await target.edit(slowmode_delay=seconds, reason=f"低速モード設定（{ctx.author.id}）")
        except discord.HTTPException:
            await ctx.send(embed=error_embed("設定できませんでした", "Bot に「チャンネルの管理」権限がありません。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=0,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_SLOWMODE,
            reason=f"{target.mention}: {seconds} 秒",
        )
        await ctx.send(embed=success_embed("低速モードを設定しました", f"{target.mention}: {seconds} 秒"))

    @hybrid_command(name="lock", description="チャンネルをロックします（確認 Button 付き）。")
    @app_commands.describe(channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def lock(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
    ) -> None:
        assert ctx.guild is not None
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("ロックできません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author, permission="manage_channels"):
            await ctx.reply(embed=error_embed("ロックできません", problem), mention_author=False)
            return
        await ctx.defer()
        payload = {"channel_id": target.id, "actor_id": ctx.author.id}
        message = await ctx.send(embed=confirm_embed("lock_confirm", payload), view=LockConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="lock_confirm",
            payload=payload,
        )

    @hybrid_command(name="unlock", description="チャンネルのロックを解除します。")
    @app_commands.describe(channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def unlock(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
    ) -> None:
        assert ctx.guild is not None
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("解除できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author, permission="manage_channels"):
            await ctx.reply(embed=error_embed("解除できません", problem), mention_author=False)
            return
        await ctx.defer()
        try:
            # 既存の上書きを残し、send_messages だけを未設定に戻す。
            overwrite = target.overwrites_for(ctx.guild.default_role)
            cast(Any, overwrite).send_messages = None
            await target.set_permissions(ctx.guild.default_role, overwrite=overwrite, reason="チャンネルロック解除")
        except discord.HTTPException:
            await ctx.send(embed=error_embed("解除できませんでした", "Bot に「チャンネルの管理」権限がありません。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=0,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_UNLOCK,
            reason=target.mention,
        )
        await ctx.send(embed=success_embed("ロックを解除しました", target.mention))
