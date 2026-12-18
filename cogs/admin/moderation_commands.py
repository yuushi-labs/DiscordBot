"""モデレーションコマンド（警告・タイムアウト・キック・BAN・履歴）。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    display_reason,
    error_embed,
    hybrid_command,
    info_embed,
    member_has_permission,
    member_outranks,
    moderator_only,
    store_reason,
    success_embed,
    warning_embed,
)
from services import moderation, tuning, view_state

from .base import AdminBase
from .confirm import confirm_embed
from .records import _log_punishment, _record_punishment
from .views import BanConfirmView, KickConfirmView, PurgeConfirmView

logger = logging.getLogger(__name__)


class ModerationMixin(AdminBase):
    """警告・タイムアウト・キック・BAN・履歴のコマンドと処罰ログ。"""

    async def _log_punishment(
        self, guild: discord.Guild, action: str, user_id: int, moderator_id: int, reason: str | None
    ) -> None:
        await _log_punishment(self.bot, guild, action, user_id, moderator_id, reason)

    @hybrid_command(name="warn", description="メンバーに警告を記録し、本人へ通知します。")
    @app_commands.describe(member="対象メンバー", reason="警告の理由")
    @commands.guild_only()
    @moderator_only()
    async def warn(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        await ctx.defer()
        assert ctx.guild is not None
        # 警告は履歴に残り、AntiRaid の BAN 前提（enforced_actions）の材料にもなる。
        # 自分より上位の管理者・オーナー・自分自身に記録できないよう、他の処置と同じ階層を要求する。
        me = ctx.guild.me
        if me is not None and member.top_role >= me.top_role:
            await ctx.send(embed=error_embed("警告できません", "対象のロールが Bot 以上に高いため記録できません。"))
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.send(embed=error_embed("警告できません", problem))
            return
        reason_text = store_reason(reason)
        saved = await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=member.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_WARN,
            reason=reason_text,
        )
        if not saved:
            # 警告は履歴の記録自体が主処理。保存できていないのに通知・成功表示はしない。
            await ctx.send(
                embed=error_embed(
                    "警告を記録できませんでした", "履歴の保存に失敗しました。時間をおいて、もう一度実行してください。"
                )
            )
            return
        notified = True
        try:
            await member.send(
                embed=warning_embed(
                    "警告を受けました",
                    f"サーバー: {ctx.guild.name}\n理由: {display_reason(reason_text)}",
                )
            )
        except asyncio.CancelledError:
            # 中断は通知失敗と区別する（そのまま上位へ渡す。警告の記録は済んでいる）。
            raise
        except (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError) as error:
            # 本人への DM は best-effort。通信のタイムアウト・切断（`OSError` は `ConnectionError`
            # を含む）でも、しきい値に達したときの自動処置・応答・監査ログを止めない。
            # 送れなかったことは応答の「本人への DM」行に出す。
            logger.warning("警告の DM を送れませんでした guild=%s user=%s: %s", ctx.guild.id, member.id, error)
            notified = False
        # 累積ルールに達していれば、この警告のあと 1 つだけ自動処置する。
        # 処置の失敗・見送りはこの 1 行にまとめ、警告の記録（すでに確定）は変えない。
        # 想定外の例外でも警告の応答を壊さない（中の処理もそれぞれ失敗を握りつぶす）。
        try:
            escalation_line = await self._apply_warn_escalation(ctx.guild, member)
        except Exception:
            logger.exception("警告の自動処置を実行できませんでした guild=%s", ctx.guild.id)
            escalation_line = None
        lines = [
            f"対象: {member.mention}",
            f"理由: {display_reason(reason_text)}",
            f"本人への DM: {'送信済み' if notified else '送信できませんでした'}",
        ]
        if escalation_line:
            lines.append(escalation_line)
        await ctx.send(embed=warning_embed("警告を記録しました", "\n".join(lines)))
        await self._log_punishment(ctx.guild, moderation.ACTION_WARN, member.id, ctx.author.id, reason_text)

    @hybrid_command(name="timeout", description="メンバーにタイムアウト（ミュート）を付与します。")
    @app_commands.describe(member="対象メンバー", minutes="タイムアウトの長さ（分）", reason="理由")
    @commands.guild_only()
    @moderator_only()
    @commands.bot_has_guild_permissions(moderate_members=True)
    async def timeout(
        self,
        ctx: commands.Context,
        member: discord.Member,
        minutes: int,
        reason: str | None = None,
    ) -> None:
        assert ctx.guild is not None
        assert ctx.guild.me is not None
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("処置できません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.reply(embed=error_embed("処置できません", problem), mention_author=False)
            return
        if not member_has_permission(ctx.author, "moderate_members"):
            # Mod ロールだけ（manage_guild のみ）の人が、権限のないタイムアウトを実行できないようにする。
            await ctx.reply(
                embed=error_embed(
                    "タイムアウトできません",
                    "この操作には「メンバーをタイムアウト」権限が必要です。",
                ),
                mention_author=False,
            )
            return
        minutes = moderation.clamp_timeout_minutes(minutes)
        if minutes <= 0:
            await ctx.reply(embed=error_embed("期間が不正です", "1 分以上を指定してください。"), mention_author=False)
            return
        await ctx.defer()
        reason_text = store_reason(reason)
        try:
            await member.timeout(timedelta(minutes=minutes), reason=reason_text)
        except discord.HTTPException:
            await ctx.send(embed=error_embed("タイムアウトできませんでした", "Bot の権限を確認してください。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=member.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_TIMEOUT,
            reason=reason_text,
            expires_at=moderation.expiry_after(minutes * 60),
        )
        await ctx.send(
            embed=success_embed(
                "タイムアウトしました",
                f"対象: {member.mention}\n期間: {minutes} 分\n理由: {display_reason(reason_text)}",
            )
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_TIMEOUT, member.id, ctx.author.id, reason_text)

    @hybrid_command(name="kick", description="メンバーをキックします（確認 Button 付き）。")
    @app_commands.describe(member="対象メンバー", reason="理由（あとから Modal でも入力できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(kick_members=True)
    @commands.bot_has_guild_permissions(kick_members=True)
    async def kick(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        assert ctx.guild is not None
        assert ctx.guild.me is not None
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("キックできません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.reply(embed=error_embed("キックできません", problem), mention_author=False)
            return
        await ctx.defer()
        reason_text = store_reason(reason)
        payload = {"user_id": member.id, "reason": reason_text, "actor_id": ctx.author.id}
        message = await ctx.send(embed=confirm_embed("kick_confirm", payload), view=KickConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="kick_confirm",
            payload=payload,
        )

    @hybrid_command(name="ban", description="メンバーを BAN します（確認 Button 付き）。")
    @app_commands.describe(member="対象メンバー", reason="理由（あとから Modal でも入力できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(ban_members=True)
    @commands.bot_has_guild_permissions(ban_members=True)
    async def ban(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        assert ctx.guild is not None
        assert ctx.guild.me is not None
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("BAN できません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.reply(embed=error_embed("BAN できません", problem), mention_author=False)
            return
        await ctx.defer()
        reason_text = store_reason(reason)
        payload = {"user_id": member.id, "reason": reason_text, "actor_id": ctx.author.id}
        message = await ctx.send(embed=confirm_embed("ban_confirm", payload), view=BanConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="ban_confirm",
            payload=payload,
        )

    @hybrid_command(name="unban", description="BAN を解除します。")
    @app_commands.describe(user="BAN 解除するユーザー", reason="理由")
    @commands.guild_only()
    @commands.has_guild_permissions(ban_members=True)
    @commands.bot_has_guild_permissions(ban_members=True)
    async def unban(
        self,
        ctx: commands.Context,
        user: discord.User,
        reason: str | None = None,
    ) -> None:
        await ctx.defer()
        assert ctx.guild is not None
        reason_text = store_reason(reason)
        try:
            await ctx.guild.unban(user, reason=reason_text)
        except discord.NotFound:
            await ctx.send(embed=error_embed("BAN されていません", "このユーザーは BAN されていない可能性があります。"))
            return
        except discord.HTTPException:
            await ctx.send(embed=error_embed("解除できませんでした", "Bot の権限を確認してください。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=user.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_UNBAN,
            reason=reason_text,
        )
        await ctx.send(
            embed=success_embed("BAN を解除しました", f"対象: {user.mention}\n理由: {display_reason(reason_text)}")
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_UNBAN, user.id, ctx.author.id, reason_text)

    @hybrid_command(name="purge", description="メッセージを一括削除します（確認 Button 付き）。")
    @app_commands.describe(count="削除する件数（最大 100）", member="このユーザーの発言だけを削除")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @commands.bot_has_guild_permissions(manage_messages=True)
    async def purge(
        self,
        ctx: commands.Context,
        count: int,
        member: discord.Member | None = None,
    ) -> None:
        assert ctx.guild is not None
        count = max(1, min(count, tuning.PURGE_MAX))
        await ctx.defer()
        payload = {
            "channel_id": ctx.channel.id,
            "count": count,
            "member_id": member.id if member else None,
        }
        message = await ctx.send(embed=confirm_embed("purge_confirm", payload), view=PurgeConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="purge_confirm",
            payload=payload,
        )

    @hybrid_command(name="history", description="メンバーの警告・処罰履歴を表示します。")
    @app_commands.describe(member="履歴を表示するメンバー")
    @commands.guild_only()
    @moderator_only()
    async def history(self, ctx: commands.Context, member: discord.Member) -> None:
        assert ctx.guild is not None
        records = await moderation.history_for_user(self.bot.db, ctx.guild.id, member.id, limit=10)
        if not records:
            await ctx.reply(
                embed=info_embed("履歴なし", f"{member.mention} の履歴はありません。"), mention_author=False
            )
            return
        lines = [
            f"• {discord.utils.format_dt(datetime.fromisoformat(record.created_at), 'f')} "
            f"{moderation.ACTION_LABELS.get(record.action, record.action)} — {display_reason(record.reason)}"
            for record in records
        ]
        embed = info_embed("処罰履歴", f"対象: {member.mention}\n\n" + "\n".join(lines))
        await ctx.reply(embed=embed, mention_author=False)
