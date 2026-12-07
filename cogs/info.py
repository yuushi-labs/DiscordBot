"""情報・統計（`/userinfo` `/serverinfo` `/avatar` `/ping`）。"""

from __future__ import annotations

import platform
import time
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import field, info_embed
from services import info as info_service

if TYPE_CHECKING:
    from main import DiscordBot


def _date(moment: datetime | discord.utils.Snowflake | None) -> str:
    if moment is None:
        return "不明"
    return f"<t:{int(moment.timestamp())}:F> (<t:{int(moment.timestamp())}:R>)"


def _date_iso(value: str | None) -> str:
    """ISO 8601 文字列（DB 保存値）を日時表示へ変換する。"""
    if not value:
        return "なし"
    try:
        return _date(datetime.fromisoformat(value))
    except ValueError:
        return "不明"


class Info(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self.started_at = time.monotonic()

    @commands.hybrid_command(name="userinfo", description="ユーザーの情報を表示します。")
    @app_commands.describe(member="調べるメンバー（省略すると自分）")
    @commands.guild_only()
    async def userinfo(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        assert isinstance(target, discord.Member)
        guild = ctx.guild
        assert guild is not None
        summary = await info_service.punishment_summary(self.bot.db, guild.id, target.id)

        embed = info_embed(f"{target.display_name} の情報", f"{target.mention}")
        embed.set_thumbnail(url=target.display_avatar.url)
        field(embed, "ユーザー名", f"{target.name}", inline=True)
        field(embed, "表示名", f"{target.display_name}", inline=True)
        field(embed, "Bot", "はい" if target.bot else "いいえ", inline=True)
        field(embed, "アカウント作成", _date(target.created_at), inline=False)
        field(embed, "サーバー参加", _date(target.joined_at), inline=False)
        roles = [role.mention for role in reversed(target.roles) if not role.is_default()]
        field(embed, f"ロール（{len(roles)}）", " ".join(roles[:30]) or "なし", inline=False)
        field(embed, "処罰履歴", f"合計 {summary.total} 件（警告 {summary.warnings} 件）", inline=True)
        field(embed, "最終処罰", _date_iso(summary.last_at), inline=True)
        embed.set_footer(text=f"ユーザー ID: {target.id}")
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="serverinfo", description="サーバーの統計情報を表示します。")
    @commands.guild_only()
    async def serverinfo(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        members = guild.members
        bots = sum(1 for member in members if member.bot)
        humans = len(members) - bots
        text_channels = len(guild.text_channels)
        voice_channels = len(guild.voice_channels)
        categories = len(guild.categories)

        embed = info_embed(guild.name, guild.description or "説明は設定されていません。")
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        field(embed, "オーナー", f"<@{guild.owner_id}>", inline=True)
        field(embed, "作成日", _date(guild.created_at), inline=False)
        field(embed, "メンバー", f"合計 {len(members)} 人（人間 {humans} / Bot {bots}）", inline=True)
        field(
            embed,
            "チャンネル",
            f"テキスト {text_channels} / ボイス {voice_channels} / カテゴリ {categories}",
            inline=False,
        )
        field(embed, "ロール数", f"{len(guild.roles)}", inline=True)
        field(
            embed,
            "ブースト",
            f"レベル {guild.premium_tier} / {guild.premium_subscription_count} ブースト",
            inline=True,
        )
        field(embed, "絵文字・スタンプ", f"{len(guild.emojis)} / {len(guild.stickers)}", inline=True)
        embed.set_footer(text=f"サーバー ID: {guild.id}")
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="avatar", description="ユーザーのアバター画像を大きく表示します。")
    @app_commands.describe(member="表示するメンバー（省略すると自分）")
    async def avatar(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        embed = info_embed(f"{target.display_name} のアバター")
        embed.set_image(url=target.display_avatar.url)
        embed.add_field(name="画像リンク", value=f"[元の画像を開く]({target.display_avatar.url})", inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="ping", description="Bot の応答速度・DB 応答・稼働時間を表示します。")
    async def ping(self, ctx: commands.Context) -> None:
        latency = self.bot.latency
        gateway_text = f"{round(latency * 1000)} ms" if latency == latency else "計測中"
        try:
            db_ms = await info_service.db_latency_ms(self.bot.db)
        except Exception:
            db_ms = float("nan")
        uptime = info_service.format_uptime(time.monotonic() - self.started_at)

        embed = info_embed("🏓 Pong!", "現在の応答状況です。")
        field(embed, "Gateway レイテンシ", gateway_text, inline=True)
        field(embed, "DB 応答", f"{db_ms:.1f} ms" if db_ms == db_ms else "計測できません", inline=True)
        field(embed, "稼働時間", uptime, inline=True)
        field(embed, "Python", platform.python_version(), inline=True)
        field(embed, "discord.py", discord.__version__, inline=True)
        await ctx.reply(embed=embed, mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Info(bot))
