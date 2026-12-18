"""警告の累積ルール（`/warnrule`）の管理コマンド。"""

from __future__ import annotations

import logging
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    display_reason,
    error_embed,
    field,
    hybrid_group,
    info_embed,
    moderator_only,
    personal_reply,
    success_embed,
)
from services import logging as audit_service
from services import warn_escalation
from services.guild_settings import get_settings

from .base import AdminBase
from .validation import warn_rule_permission_problem

logger = logging.getLogger(__name__)


class WarnRulesMixin(AdminBase):
    """`/warnrule`（ルールの一覧・追加・変更・ON/OFF・削除）。"""

    async def _audit_rule_change(
        self,
        guild_id: int,
        actor: discord.abc.User,
        *,
        summary: str,
        changes: list[str],
    ) -> None:
        """`/warnrule` の変更を詳細監査ログに残す（失敗しても応答は変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="warn_rule_admin_action",
                    actor_id=getattr(actor, "id", None),
                    actor_name=str(actor),
                    detail={"summary": summary, "changes": changes},
                ),
            )
        except Exception:
            logger.exception("警告ルールの変更を監査ログに記録できませんでした guild=%s", guild_id)

    @hybrid_group(
        name="warnrule",
        description="警告の累積オート処置（何回でタイムアウト・キック・BAN にするか）を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @moderator_only()
    async def warnrule(self, ctx: commands.Context) -> None:
        """ルールの概要を表示する（引数なしで実行したとき）。"""
        await self._show_warn_rules(ctx)

    async def _show_warn_rules(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        rules = await warn_escalation.list_rules(self.bot.db, ctx.guild.id)
        settings = await get_settings(self.bot.db, ctx.guild.id)
        embed = info_embed(
            "⚠️ 警告の累積オート処置",
            "警告がたまると、しきい値ごとに 1 回だけ自動でタイムアウト・キック・BAN を行います。\n"
            "`/warnrule add しきい値 action:timeout duration:10分 window:全期間` で追加し、"
            "`/warnrule toggle 番号 on` で有効にします（作成しただけでは OFF）。",
        )
        if settings.dry_run:
            field(
                embed,
                "お試し監視モード（ドライラン）",
                "このサーバーはドライランが ON のため、条件を満たしても実際の処置は行いません"
                "（予定は `/warn` の応答と、詳細監査ログが ON のときの監査ログに残します）。"
                "`/setup` でドライランを OFF にすると発動します。",
                inline=False,
            )
        if not rules:
            field(
                embed,
                "ルール",
                "まだありません（OFF のままなので、警告を記録しても自動処置は行いません）。",
                inline=False,
            )
        else:
            # Embed の 1 フィールドは 1,024 文字まで。ルール数と理由の長さで超えないよう、
            # 1 つのフィールドにまとめて切り詰める（一覧が丸ごと表示されなくなるのを防ぐ）。
            lines: list[str] = []
            for rule in rules:
                reason = f" / 理由: {display_reason(rule.reason)}" if rule.reason else ""
                lines.append(
                    f"• #{rule.id} {'ON' if rule.enabled else 'OFF'} — {rule.label}{reason}（世代 {rule.revision}）"
                )
            text = "\n".join(lines)
            if len(text) > 1000:
                # 黙って途中で切らず、省略したことを伝える（残りは Web の画面で確認できる）。
                text = text[:980] + "\n…（以下省略。残りは Web の「警告ルール」で確認できます）"
            field(embed, f"ルール（{len(rules)} 件）", text, inline=False)
        recent = await warn_escalation.recent_firings(self.bot.db, ctx.guild.id, limit=5)
        if recent:
            field(
                embed,
                "最近の発動",
                "\n".join(
                    f"• {discord.utils.format_dt(datetime.fromisoformat(item.created_at), 'R')} "
                    f"<@{item.user_id}> {item.action_text} — {item.status_label}（しきい値 {item.threshold} 回）"
                    + (
                        # 結果不明は、どの段階を何のために確認するのかが分かるように理由も添える。
                        f"\n　理由: {display_reason(item.reason)[:120]}"
                        if item.status == warn_escalation.STATUS_UNCERTAIN
                        else ""
                    )
                    for item in recent
                )[:1000],
                inline=False,
            )
        # 対象者のメンションと結果不明の理由を含むので、スラッシュ実行では実行者だけに出す
        # （プレフィックス実行は `/warn` などと同じく通常返信になる）。
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @warnrule.command(name="list", description="登録済みの警告ルールを一覧表示します。")
    @commands.guild_only()
    @moderator_only()
    async def warnrule_list(self, ctx: commands.Context) -> None:
        await self._show_warn_rules(ctx)

    @warnrule.command(name="add", description="警告ルールを追加します（作成しただけでは OFF）。")
    @app_commands.describe(
        threshold="何回目の警告で発動するか（1〜50）",
        action="処置（timeout / kick / ban）",
        duration="タイムアウトの長さ（timeout のとき必須。例: 10分 / 1時間 / 30秒）",
        window="警告を数える期間（例: 全期間 / 7日 / 30日。省略すると全期間）",
        reason="自動処置の理由（省略すると「警告の累積（N 回）」）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_add(
        self,
        ctx: commands.Context,
        threshold: int,
        action: str,
        duration: str = "",
        window: str = "全期間",
        reason: str = "",
    ) -> None:
        assert ctx.guild is not None
        if problem := warn_rule_permission_problem(ctx.author, str(action).strip().lower()):
            await ctx.reply(embed=error_embed("追加できません", problem), mention_author=False)
            return
        try:
            seconds = warn_escalation.parse_duration_text(duration) if str(duration or "").strip() else 0
            rule = await warn_escalation.create_rule(
                self.bot.db,
                guild_id=ctx.guild.id,
                threshold=threshold,
                window_days=warn_escalation.parse_window_text(window),
                action=action,
                duration_seconds=seconds,
                reason=reason,
                enabled=False,
                created_by=ctx.author.id,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("追加できません", str(error)), mention_author=False)
            return
        await self._audit_rule_change(
            ctx.guild.id, ctx.author, summary=f"警告ルールを追加: {rule.label}", changes=[f"作成: {rule.label}（OFF）"]
        )
        await ctx.reply(
            embed=success_embed(
                "警告ルールを追加しました（OFF）",
                f"#{rule.id} {rule.label}\n`/warnrule toggle 番号:{rule.id} state:on` で有効にすると発動します。",
            ),
            mention_author=False,
        )

    @warnrule.command(name="edit", description="警告ルールを変更します（指定した項目だけ）。")
    @app_commands.describe(
        rule_id="変更するルールの番号（`/warnrule list` で確認できます）",
        threshold="新しいしきい値（省略すると変更しません）",
        action="新しい処置（timeout / kick / ban）",
        duration="タイムアウトの長さ（例: 10分 / 1時間）",
        window="警告を数える期間（例: 全期間 / 7日）",
        reason="自動処置の理由",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_edit(
        self,
        ctx: commands.Context,
        rule_id: int,
        threshold: int | None = None,
        action: str | None = None,
        duration: str | None = None,
        window: str | None = None,
        reason: str | None = None,
    ) -> None:
        assert ctx.guild is not None
        current_rule = await warn_escalation.get_rule(self.bot.db, ctx.guild.id, rule_id)
        if current_rule is None:
            await ctx.reply(
                embed=error_embed("ルールがありません", f"#{rule_id} のルールは見つかりません。"), mention_author=False
            )
            return
        next_action = str(action).strip().lower() if action else current_rule.action
        if problem := warn_rule_permission_problem(ctx.author, next_action):
            await ctx.reply(embed=error_embed("変更できません", problem), mention_author=False)
            return
        try:
            rule, changes = await warn_escalation.update_rule(
                self.bot.db,
                ctx.guild.id,
                rule_id,
                threshold=threshold,
                action=action,
                duration_seconds=warn_escalation.parse_duration_text(duration) if duration else None,
                window_days=warn_escalation.parse_window_text(window) if window is not None else None,
                reason=reason,
                updated_by=ctx.author.id,
                # 読んだ状態のままのときだけ保存する（別の管理者の変更を上書きしない）。
                expected_revision=current_rule.revision,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        if not changes:
            await ctx.reply(
                embed=info_embed("変更はありません", "指定した内容はすでに同じです。"), mention_author=False
            )
            return
        await self._audit_rule_change(
            ctx.guild.id,
            ctx.author,
            summary=f"警告ルールを変更: #{rule.id}",
            changes=warn_escalation.describe_changes(rule, changes),
        )
        await ctx.reply(
            embed=success_embed("警告ルールを変更しました", f"#{rule.id} {rule.label}"), mention_author=False
        )

    @warnrule.command(name="toggle", description="警告ルールの ON/OFF を切り替えます。")
    @app_commands.describe(
        rule_id="対象のルールの番号（`/warnrule list` で確認できます）",
        state="on / off（省略すると今の逆）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_toggle(self, ctx: commands.Context, rule_id: int, state: str | None = None) -> None:
        assert ctx.guild is not None
        requested = (state or "").strip().lower()
        if requested not in {"", "on", "off"}:
            await ctx.reply(
                embed=error_embed("使い方", "`state` は `on` か `off` で指定してください。"), mention_author=False
            )
            return
        current = await warn_escalation.get_rule(self.bot.db, ctx.guild.id, rule_id)
        if current is None:
            await ctx.reply(
                embed=error_embed(
                    "ルールがありません", f"#{rule_id} のルールは見つかりません（削除された可能性があります）。"
                ),
                mention_author=False,
            )
            return
        if problem := warn_rule_permission_problem(ctx.author, current.action):
            await ctx.reply(embed=error_embed("変更できません", problem), mention_author=False)
            return
        target = (not current.enabled) if requested == "" else requested == "on"
        if target == current.enabled:
            await ctx.reply(
                embed=info_embed(
                    "変更はありません", f"#{current.id} はすでに {'ON' if current.enabled else 'OFF'} です。"
                ),
                mention_author=False,
            )
            return
        try:
            rule, _changes = await warn_escalation.update_rule(
                self.bot.db,
                ctx.guild.id,
                rule_id,
                enabled=target,
                updated_by=ctx.author.id,
                # 読んだ状態のままのときだけ切り替える（同時の変更を打ち消さない）。
                expected_revision=current.revision,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        await self._audit_rule_change(
            ctx.guild.id,
            ctx.author,
            summary=f"警告ルールを {'ON' if rule.enabled else 'OFF'}: #{rule.id}",
            changes=[f"状態: {'ON' if current.enabled else 'OFF'} → {'ON' if rule.enabled else 'OFF'}"],
        )
        await ctx.reply(
            embed=success_embed(
                "警告ルールを変更しました",
                f"#{rule.id} {rule.label}\n状態: {'ON' if current.enabled else 'OFF'} → {'ON' if rule.enabled else 'OFF'}",
            ),
            mention_author=False,
        )

    @warnrule.command(name="remove", description="警告ルールを削除します（発動の記録は残します）。")
    @app_commands.describe(
        rule_id="削除するルールの番号（`/warnrule list` で確認できます）",
        revision="削除してよい設定の世代（一覧の表示との同時編集を検知。省略すると読み取った世代で消す）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_remove(self, ctx: commands.Context, rule_id: int, revision: int | None = None) -> None:
        assert ctx.guild is not None
        current = await warn_escalation.get_rule(self.bot.db, ctx.guild.id, rule_id)
        if current is None:
            await ctx.reply(
                embed=error_embed("ルールがありません", f"#{rule_id} のルールは見つかりません。"), mention_author=False
            )
            return
        # 削除も、その処置を実行できる権限を求める（追加・編集・ON/OFF と同じ。
        # 権限のない人が Bot の権限で動く処置のルールを消せてしまうのを防ぐ）。
        if problem := warn_rule_permission_problem(ctx.author, current.action):
            await ctx.reply(embed=error_embed("削除できません", problem), mention_author=False)
            return
        # 読んだ世代のままのときだけ消す（削除の途中に別の管理者が編集したルールを、
        # 古い削除で消さない）。
        expected_revision = current.revision if revision is None else int(revision)
        if expected_revision != current.revision:
            await ctx.reply(
                embed=error_embed(
                    "削除できません",
                    "ほかの操作でこのルールが変更されました（設定の世代が違います）。"
                    "`/warnrule list` で読み直してから、もう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        removed = await warn_escalation.delete_rule(
            self.bot.db, ctx.guild.id, rule_id, expected_revision=expected_revision
        )
        if not removed:
            await ctx.reply(
                embed=error_embed(
                    "削除できませんでした",
                    "ほかの操作でこのルールが変更・削除された可能性があります。"
                    "`/warnrule list` で読み直してから、もう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        await self._audit_rule_change(
            ctx.guild.id,
            ctx.author,
            summary=f"警告ルールを削除: #{current.id}",
            changes=[f"削除: {current.label}"],
        )
        await ctx.reply(
            embed=success_embed("警告ルールを削除しました", f"#{current.id} {current.label}"), mention_author=False
        )
