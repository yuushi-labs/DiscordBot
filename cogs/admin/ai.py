"""AI モデレーション（Jev AI）の状態表示と切替（`/ai`）。"""

from __future__ import annotations

from typing import Any

from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed, field, hybrid_command, info_embed, member_has_permission
from services import ai_moderation
from services.guild_settings import get_settings, update_settings

from .base import AdminBase


class AiModerationMixin(AdminBase):
    """`/ai`（状態・使用額の表示と ON/OFF・ドライランの切替）。"""

    @hybrid_command(
        name="ai",
        description="AI モデレーション（Jev AI）の状態を表示し、ON/OFF を切り替えます。",
    )
    @app_commands.describe(action="操作（変更は管理者のみ）")
    @app_commands.choices(
        action=[
            app_commands.Choice(name="状態を見る", value="status"),
            app_commands.Choice(name="AI 監視を ON にする", value="on"),
            app_commands.Choice(name="AI 監視を OFF にする", value="off"),
            app_commands.Choice(name="お試し監視を ON にする", value="dryrun_on"),
            app_commands.Choice(name="お試し監視を OFF にする", value="dryrun_off"),
        ]
    )
    @commands.guild_only()
    async def ai_status(self, ctx: commands.Context, action: str | None = None) -> None:
        """AI 監視の状態と当サイクルの使用額を表示する（切り替えは管理者だけ）。"""
        await ctx.defer()
        assert ctx.guild is not None
        settings = await get_settings(self.bot.db, ctx.guild.id)
        mode = (action or "status").strip().lower()
        changes: dict[str, dict[str, Any]] = {
            "on": {"ai_moderation_enabled": True},
            "off": {"ai_moderation_enabled": False},
            "dryrun_on": {"ai_dry_run": True},
            "dryrun_off": {"ai_dry_run": False},
        }
        if mode != "status" and mode not in changes:
            await ctx.send(
                embed=error_embed(
                    "使い方",
                    "スラッシュの選択肢から操作を選ぶか、`.!ai status` / `.!ai on` / `.!ai off` / "
                    "`.!ai dryrun_on` / `.!ai dryrun_off` のいずれかを指定してください。",
                )
            )
            return
        if mode != "status":
            if not member_has_permission(ctx.author, "administrator"):
                await ctx.send(
                    embed=error_embed(
                        "権限がありません", "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。"
                    )
                )
                return
            settings = await update_settings(self.bot.db, ctx.guild.id, **changes[mode])
        moderator = ai_moderation.AiModerator(self.bot.db)
        usage = await moderator.usage()
        configured = moderator.enabled
        embed = info_embed("🤖 AI モデレーション（Jev AI）", "ローカル判定の補助として文章の悪質度を判定します。")
        field(embed, "API キー", "設定済み" if configured else "未設定（AI 判定は動きません）", inline=True)
        field(embed, "このサーバー", "ON" if settings.ai_moderation_enabled else "OFF（既定）", inline=True)
        field(
            embed,
            "AI ドライラン",
            "ON（判定ログのみ）" if settings.ai_dry_run else "OFF（アウト帯で削除＋処置）",
            inline=True,
        )
        field(
            embed,
            "しきい値",
            f"グレー {settings.ai_gray_threshold} / アウト {settings.ai_out_threshold}",
            inline=True,
        )
        field(embed, "アウト時の処置", settings.ai_out_action, inline=True)
        field(
            embed,
            "当サイクルの使用額",
            f"{ai_moderation.format_usd(usage.estimated_usd)} / {ai_moderation.format_usd(usage.budget_usd)}"
            + ("（上限到達のため停止中）" if usage.stopped else ""),
            inline=False,
        )
        field(
            embed,
            "サイクル",
            ai_moderation.cycle_label(usage.cycle_key, reset_day=moderator.config.cycle_reset_day),
            inline=False,
        )
        field(
            embed,
            "外部送信",
            "ON のとき、対象メッセージ 1 件の本文だけを TypeSafe / Jev AI へ送ります"
            "（ユーザー ID・名前・サーバー名は送らず、メンション・URL・メール・電話番号を伏せます）。",
            inline=False,
        )
        await ctx.send(embed=embed)
