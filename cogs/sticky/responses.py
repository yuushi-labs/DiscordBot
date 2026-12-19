"""管理向けの返信（スラッシュは実行者だけに表示する）と、対象チャンネルの解決。"""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from .base import StickyBase

logger = logging.getLogger(__name__)


class ResponseMixin(StickyBase):
    """コマンドの返信・保留・確認メッセージの送信。"""

    async def _defer(self, ctx: commands.Context) -> None:
        """スラッシュ実行は 3 秒ルールに間に合わせるため、DB・送信の前に応答を保留する。

        `ephemeral=True` で保留する（保留の公開範囲を後続の返信が引き継ぐため、非公開
        チャンネルの本文プレビューが公開側に出ないようにする）。
        """
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        """管理向けの返信（スラッシュでは実行者だけに表示する）。

        interaction が期限切れになると `ctx.send()` は通常の公開送信へ落ちるため、
        スラッシュでは followup を直接使い、送れないときは何も投稿しない。
        """
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("スティッキーの返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _send_admin_prompt(self, ctx: commands.Context, embed: discord.Embed) -> discord.Message | None:
        """確認用のメッセージを送る（スラッシュでは実行者だけに表示し、失敗したら何も出さない）。"""
        interaction = ctx.interaction
        if interaction is not None:
            try:
                return await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                    wait=True,
                )
            except discord.HTTPException:
                logger.warning("スティッキーの確認を送れませんでした（interaction の期限切れ）", exc_info=True)
                return None
        return await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _slash(ctx: commands.Context) -> bool:
        """スラッシュ実行か（本文プレビューを実行者だけに見せられるか）。"""
        return ctx.interaction is not None

    def _target_channel(self, ctx: commands.Context, channel: discord.TextChannel | None) -> discord.TextChannel | None:
        """操作対象のチャンネル（省略時は実行したチャンネル）。テキストチャンネル以外は None。"""
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            return None
        return target
