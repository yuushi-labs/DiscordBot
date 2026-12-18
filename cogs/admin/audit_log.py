"""監査ログ（メッセージ削除/編集・参加/退出・チャンネル/ロール変更）のリスナー。"""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from cogs.ui import field, info_embed, private_log_channel_problem, success_embed, warning_embed
from services.guild_settings import get_settings

from .base import AdminBase
from .constants import COLOR_DELETE

logger = logging.getLogger(__name__)


class AuditLogMixin(AdminBase):
    """ギルドの出来事を `log_channel_id` の非公開チャンネルへ記録する。"""

    async def _log(self, guild: discord.Guild, embed: discord.Embed) -> None:
        settings = await get_settings(self.bot.db, guild.id)
        if settings.log_channel_id is None:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        # 削除・編集されたメッセージの本文などが入る。公開チャンネルへは送らない。
        if problem := private_log_channel_problem(channel, guild, guild.me):
            logger.warning("ログの送信を中止しました guild=%s: %s", guild.id, problem)
            return
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            logger.warning("ログの送信に失敗しました guild=%s", guild.id)

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        embed = discord.Embed(
            title="メッセージ削除",
            description=f"チャンネル: {getattr(message.channel, 'mention', message.channel)}\n投稿者: {message.author.mention}",
            color=COLOR_DELETE,
        )
        if message.content:
            field(embed, "内容", message.content[:1000], inline=False)
        await self._log(message.guild, embed)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        embed = info_embed(
            "メッセージ編集",
            f"チャンネル: {getattr(after.channel, 'mention', after.channel)}\n投稿者: {after.author.mention}\n[メッセージへ飛ぶ]({after.jump_url})",
        )
        field(embed, "変更前", before.content[:1000] or "（なし）", inline=False)
        field(embed, "変更後", after.content[:1000] or "（なし）", inline=False)
        await self._log(after.guild, embed)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        created = discord.utils.format_dt(member.created_at, "f")
        embed = success_embed(
            "メンバー参加", f"{member.mention}（{member}）が参加しました。\nアカウント作成: {created}"
        )
        await self._log(member.guild, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        embed = warning_embed("メンバー退出", f"{member.mention}（{member}）が退出しました。")
        await self._log(member.guild, embed)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, info_embed("チャンネル作成", f"{channel.mention}（{channel.name}）"))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, warning_embed("チャンネル削除", f"`{channel.name}`"))

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        await self._log(role.guild, info_embed("ロール作成", f"{role.mention}（{role.name}）"))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self._log(role.guild, warning_embed("ロール削除", f"`{role.name}`"))

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel) -> None:
        changes: list[str] = []
        for attribute, label in (
            ("name", "名前"),
            ("topic", "トピック"),
            ("category_id", "カテゴリ"),
            ("position", "位置"),
            ("slowmode_delay", "低速モード"),
            ("nsfw", "NSFW"),
        ):
            old, new = getattr(before, attribute, None), getattr(after, attribute, None)
            if old != new:
                changes.append(f"{label}: {old} → {new}")
        if not changes:
            return
        embed = info_embed("チャンネル変更", f"{after.mention}\n" + "\n".join(changes))
        await self._log(after.guild, embed)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        changes: list[str] = []
        for attribute, label in (
            ("name", "名前"),
            ("color", "色"),
            ("hoist", "ホイスト"),
            ("mentionable", "メンション可"),
        ):
            old, new = getattr(before, attribute, None), getattr(after, attribute, None)
            if old != new:
                changes.append(f"{label}: {old} → {new}")
        added = [name for name, value in after.permissions if value and not getattr(before.permissions, name, False)]
        removed = [name for name, value in before.permissions if value and not getattr(after.permissions, name, False)]
        if added:
            changes.append("追加された権限: " + ", ".join(f"`{name}`" for name in added))
        if removed:
            changes.append("剥奪された権限: " + ", ".join(f"`{name}`" for name in removed))
        if not changes:
            return
        embed = info_embed("ロール変更", f"{after.mention}（{after.name}）\n" + "\n".join(changes))
        await self._log(after.guild, embed)
