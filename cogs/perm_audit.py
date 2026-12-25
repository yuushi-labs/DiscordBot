"""権限監査スコア（`/audit`）— サーバーの危険な権限付与を読み取り専用で採点する。

- **ギルド単位の opt-in は不要（読み取り専用の診断）**。サーバーの管理権限（`manage_guild`
  または管理者）を持つ人だけが実行でき、スラッシュ実行では実行者だけに表示する（ephemeral）。
- 判定そのものは `services/perm_audit.py`（Discord 非依存）。この Cog はスナップショットの
  組み立て・実人数（管理者権限を持つ人間・Bot）の集計・Embed の表示だけを持つ。
- **権限や設定を変更する処理は一切しない**（自動修正もしない）。改善のヒントを出すだけ。
- Web ダッシュボードの `/guilds/{id}/audit` と同じ `services/perm_audit.analyze()` を使う。
  管理者権限を持つ実人数は、Web から `main.web_action` の `perm_audit.member_counts` で数える。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    field,
    group_command,
    guild_validation_snapshot,
    hybrid_group,
    info_embed,
    warning_embed,
)
from services import guild_settings
from services import logging as audit_logging
from services import perm_audit as perm_audit_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 省略表示（detail=False）で並べる問題の件数と、表示する設定ヒントの件数。
MAX_FINDINGS = 5
MAX_HINTS = 4

SEVERITY_ICONS: dict[str, str] = perm_audit_service.SEVERITY_ICONS


def _safe_text(value: Any) -> str:
    """利用者由来の文字列（ロール名・チャンネル名など）を Embed に入れる前に無害化する。"""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def count_admin_members(guild: discord.Guild) -> tuple[int, int]:
    """「管理者」権限を持つロールを持つ人間と Bot の数を数える（ギルド単位の重複は除く）。

    `guild.members` のキャッシュを一度だけ走査し、管理者権限のロールを 1 つ以上持つ
    メンバーを数える。人数の集計は Web の画面を開いたとき・コマンド実行時だけ行い、
    20 秒ごとのスナップショット更新では数えない（Raspberry Pi の負荷を抑えるため）。
    """
    admin_role_ids = {
        role.id
        for role in getattr(guild, "roles", None) or []
        if not role.is_default() and getattr(role.permissions, "administrator", False)
    }
    if not admin_role_ids:
        return 0, 0
    humans = 0
    bots = 0
    for member in getattr(guild, "members", None) or []:
        if not any(role.id in admin_role_ids for role in getattr(member, "roles", None) or []):
            continue
        if getattr(member, "bot", False):
            bots += 1
        else:
            humans += 1
    return humans, bots


def build_audit_embed(result: perm_audit_service.AuditResult, *, detail: bool = False) -> discord.Embed:
    """権限監査の結果を Embed にする（コマンドの応答とテストで共有）。"""
    if not result.available:
        embed = warning_embed("🔐 権限監査", _safe_text(result.reason or "権限監査を実行できませんでした。"))
        embed.set_footer(text="読み取り専用の診断です・権限は変更しません")
        return embed
    embed = info_embed(
        f"🔐 権限監査スコア: {result.score} / 100（ランク {result.rank}・{result.rank_label}）",
        f"重大 {len(result.high)} 件・注意 {len(result.medium)} 件・軽微 {len(result.low)} 件。\n"
        "読み取り専用の診断で、権限や設定は変更しません。",
    )
    members_text = "確認できません" if result.admin_member_count is None else f"{result.admin_member_count} 人"
    bots_text = "確認できません" if result.admin_bot_count is None else f"{result.admin_bot_count} 体"
    field(
        embed,
        "集計",
        f"ロール {result.role_count} 個 ・ チャンネル {result.channel_count} 個\n"
        f"管理者権限のロール {result.admin_role_count} 個 ・ メンバー（人間）{members_text} ・ Bot {bots_text}",
        inline=False,
    )
    findings = list(result.findings)
    if not findings:
        field(embed, "検出した問題", "ありません。いまの設定を保ちましょう。", inline=False)
    shown = findings if detail else findings[:MAX_FINDINGS]
    for finding in shown:
        icon = SEVERITY_ICONS.get(finding.severity, "・")
        field(
            embed,
            f"{icon} {finding.title}（-{finding.deduction}点）",
            f"{_safe_text(finding.detail)}\n💡 対処: {_safe_text(finding.suggestion)}",
            inline=False,
        )
    if not detail and len(findings) > len(shown):
        field(
            embed,
            "ほかの項目",
            f"他 {len(findings) - len(shown)} 件あります。すべての項目と設定のヒントは `/audit permissions detail:true` で確認できます。",
            inline=False,
        )
    hints = list(result.hints)
    if hints:
        lines = [f"・{_safe_text(hint.title)}: {_safe_text(hint.detail)}" for hint in hints[:MAX_HINTS]]
        if len(hints) > MAX_HINTS:
            lines.append(f"・他 {len(hints) - MAX_HINTS} 件")
        field(embed, "💡 設定のヒント（減点対象ではありません）", "\n".join(lines), inline=False)
    embed.set_footer(text="読み取り専用の診断です・権限は変更しません・スコアは目安です")
    return embed


class PermAudit(commands.Cog):
    """サーバーの権限監査（安全度スコア・危険な権限・改善提案）を読み取り専用で表示する。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    # -- 返信ヘルパー ---------------------------------------------------------
    async def _defer(self, ctx: commands.Context) -> None:
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("権限監査の返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _run_audit(self, ctx: commands.Context, *, detail: bool) -> None:
        guild = ctx.guild
        if guild is None:
            return
        snapshot = guild_validation_snapshot(guild)
        settings = await guild_settings.get_settings(self.bot.db, guild.id)
        logging_config = await audit_logging.get_config(self.bot.db, guild.id)
        admin_members, admin_bots = count_admin_members(guild)
        result = perm_audit_service.analyze(
            snapshot,
            settings,
            admin_members=admin_members,
            admin_bots=admin_bots,
            logging_log_channel_id=logging_config.log_channel_id if logging_config.enabled else None,
        )
        await self._reply(ctx, build_audit_embed(result, detail=detail))

    # -- コマンド -------------------------------------------------------------
    @hybrid_group(
        name="audit",
        description="サーバーの権限監査（安全度スコア・危険な権限・改善提案）を読み取り専用で表示します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def audit_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._run_audit(ctx, detail=False)

    @group_command(
        audit_group,
        name="permissions",
        description="権限監査のスコアと改善提案を表示します（読み取り専用・設定は変更しません）。",
    )
    @app_commands.describe(detail="すべての検出項目と設定のヒントを表示する（省略すると上位 5 件）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def permissions_command(self, ctx: commands.Context, detail: bool = False) -> None:
        await self._defer(ctx)
        await self._run_audit(ctx, detail=detail)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(PermAudit(bot))
