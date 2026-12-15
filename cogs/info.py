"""情報・統計（`/userinfo` `/serverinfo` `/avatar` `/ping` `/dashboard`）。"""

from __future__ import annotations

import platform
import time
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import field, info_embed, personal_reply
from config.settings import derive_dashboard_url
from services import info as info_service

if TYPE_CHECKING:
    from main import DiscordBot

# Embed に出す利用者・サーバー由来のテキストで崩すマークダウン記号。
# `[` `]` はリンク構文（`[文字](URL)`）を作らせないために含める。
_MARKDOWN_CHARS = frozenset("\\*_~`|>[]")


def _date(moment: datetime | discord.utils.Snowflake | None) -> str:
    if moment is None:
        return "不明"
    return f"<t:{int(moment.timestamp())}:F> (<t:{int(moment.timestamp())}:R>)"


def _safe_text(value: object) -> str:
    """利用者・サーバー由来の文字列を Embed に入れる前に無害化する（メンション・マークダウン）。

    表示名やサーバー名は本人以外も自由に付けられるため、`**` や `<@123>` をそのまま
    出すと、Bot の案内を装った見た目や壊れたメンション表示になる。`levels`・`logging`・
    `starboard` と同じくメンションとマークダウンを崩す（表示上の違いはない）。

    `escape_mentions` は `@` 始まりしか崩さないので、チャンネルリンク `<#123>` は別に崩す。
    マークダウンは `discord.utils.escape_markdown` ではなく 1 文字ずつ崩す：同関数は
    `[x](x) **a** [y](y)` のような「リンク様の並び」を行全体のリンクとして扱い、先頭の
    `[` しか崩さないため `**a**` が太字のまま残る（discord.py 2.7.1 で確認）。
    リンクを無効化するには `[` `]` も崩す必要がある。
    """
    text = discord.utils.escape_mentions(str(value)).replace("<#", "<\u200b#")
    return "".join(f"\\{char}" if char in _MARKDOWN_CHARS else char for char in text)


def dashboard_public_url(settings: object | None) -> tuple[str, bool]:
    """公開ダッシュボードの URL と「公開 URL かどうか」を返す。

    `Settings.dashboard_url`（`WEB_PUBLIC_URL` → `DISCORD_REDIRECT_URI` のオリジン →
    `http://{WEB_HOST}:{WEB_PORT}`）を使う。テストなどで `Settings` を持たない Bot でも
    動くよう、無い場合はローカル既定から組み立てる。
    """
    url = getattr(settings, "dashboard_url", None)
    public = bool(getattr(settings, "dashboard_url_is_public", False))
    if isinstance(url, str) and url:
        return url, public
    return derive_dashboard_url(), False


def dashboard_embed(url: str, *, public: bool) -> discord.Embed:
    """`/dashboard` の案内 Embed（公開 URL・権限別の使い方）。"""
    description = f"ブラウザから開く管理画面です: {url}"
    if not public:
        description += "\n-# いまは公開 URL が未設定のため、サーバー内部の URL を表示しています（外からは開けません）。"
    embed = info_embed("🌐 Web ダッシュボード", description)
    field(
        embed,
        "🛡️ サーバー管理者の人へ",
        "`/setup` で初期設定したあと、ダッシュボードで細かい設定を変えられます。\n"
        "プリセット・ログチャンネル・管理者/Mod ロール・Heat のしきい値、ウェルカム文面、"
        "統計（検知・処罰・チケット・コマンド）、検知ログと誤検知解除、設定変更の履歴。\n"
        "「Discord でログイン」から、**自分が管理者（ADMINISTRATOR / サーバー管理）のサーバーだけ**が表示されます。",
        inline=False,
    )
    field(
        embed,
        "👤 一般メンバーの人へ",
        "ダッシュボードは管理画面なので、管理権限のあるサーバーだけが見えます。\n"
        "コマンドの使い方は `/help` で確認できます（`.!help` でも可）。",
        inline=False,
    )
    embed.set_footer(text="ダッシュボードは HTTPS で公開し、Discord ログインでのみ使えます。")
    return embed


def dashboard_view(url: str) -> discord.ui.View:
    """公開 URL を開くリンクボタン（`custom_id` を持たない、その場限りの View）。"""
    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label="ダッシュボードを開く",
            style=discord.ButtonStyle.link,
            url=url,
            emoji="🌐",
        )
    )
    return view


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

        embed = info_embed(f"{_safe_text(target.display_name)} の情報", f"{target.mention}")
        embed.set_thumbnail(url=target.display_avatar.url)
        field(embed, "ユーザー名", _safe_text(target.name), inline=True)
        field(embed, "表示名", _safe_text(target.display_name), inline=True)
        field(embed, "Bot", "はい" if target.bot else "いいえ", inline=True)
        field(embed, "アカウント作成", _date(target.created_at), inline=False)
        field(embed, "サーバー参加", _date(target.joined_at), inline=False)
        roles = [role.mention for role in reversed(target.roles) if not role.is_default()]
        field(embed, f"ロール（{len(roles)}）", " ".join(roles[:30]) or "なし", inline=False)
        field(embed, "処罰履歴", f"合計 {summary.total} 件（警告 {summary.warnings} 件）", inline=True)
        field(embed, "最終処罰", _date_iso(summary.last_at), inline=True)
        embed.set_footer(text=f"ユーザー ID: {target.id}")
        await personal_reply(ctx, embed=embed, mention_author=False)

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

        embed = info_embed(_safe_text(guild.name), _safe_text(guild.description or "説明は設定されていません。"))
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
        await personal_reply(ctx, embed=embed, mention_author=False)

    @commands.hybrid_command(name="avatar", description="ユーザーのアバター画像を大きく表示します。")
    @app_commands.describe(member="表示するメンバー（省略すると自分）")
    async def avatar(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        embed = info_embed(f"{_safe_text(target.display_name)} のアバター")
        embed.set_image(url=target.display_avatar.url)
        embed.add_field(name="画像リンク", value=f"[元の画像を開く]({target.display_avatar.url})", inline=False)
        await personal_reply(ctx, embed=embed, mention_author=False)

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
        await personal_reply(ctx, embed=embed, mention_author=False)

    @commands.hybrid_command(name="dashboard", description="Web ダッシュボードの URL と使い方を表示します。")
    async def dashboard(self, ctx: commands.Context) -> None:
        url, public = dashboard_public_url(getattr(self.bot, "settings", None))
        await personal_reply(ctx, embed=dashboard_embed(url, public=public), view=dashboard_view(url))


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Info(bot))
