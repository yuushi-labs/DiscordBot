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
    _clip,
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
# Discord の Embed の上限（フィールド 25 個・全文字数 6000）に対する余裕を見た上限。
MAX_FIELDS = 25
EMBED_CHAR_BUDGET = 5500
# 表示しきれなかった項目の案内（続き）を入れるために空けておく文字数。
CONTINUATION_RESERVE = 260
# 続きの案内を除いて並べるフィールドの上限（集計 1 + 問題 + ヒント 1 + 続き 1 を残す）。
MAX_FINDING_FIELDS = MAX_FIELDS - 3

SEVERITY_ICONS: dict[str, str] = perm_audit_service.SEVERITY_ICONS


def _safe_text(value: Any) -> str:
    """利用者由来の文字列（ロール名・チャンネル名など）を Embed に入れる前に無害化する。"""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def count_admin_members(guild: discord.Guild) -> tuple[int | None, int | None]:
    """「管理者」権限を持つ人間と Bot の実人数を数える（ギルド単位で 1 人 1 回）。

    - 管理者権限のロールを 1 つ以上持つメンバーと、**ギルドのオーナー**（ロールに関係なく
      管理者として扱われる）を数える。両方に当てはまるオーナーは 1 人として数える。
    - `guild.members` のキャッシュが完全でない（`chunked` が False＝参加直後・一覧の読み込み中）
      ときは、少なく数えた値を事実として扱わないよう `(None, None)` を返す（監査は人数の判定を
      見送り、ヒントに残す）。
    - 人数の集計は Web の画面を開いたとき・コマンド実行時だけ行い、20 秒ごとのスナップショット
      更新では数えない（Raspberry Pi の負荷を抑えるため）。
    """
    if getattr(guild, "chunked", True) is False:
        return None, None
    admin_role_ids = {
        role.id
        for role in getattr(guild, "roles", None) or []
        if not role.is_default() and getattr(role.permissions, "administrator", False)
    }
    owner_id = getattr(guild, "owner_id", None)
    humans = 0
    bots = 0
    owner_counted = False
    for member in getattr(guild, "members", None) or []:
        is_admin_role = any(role.id in admin_role_ids for role in getattr(member, "roles", None) or [])
        is_owner = owner_id is not None and getattr(member, "id", None) == owner_id
        if not (is_admin_role or is_owner):
            continue
        if getattr(member, "bot", False):
            bots += 1
        else:
            humans += 1
        if is_owner:
            owner_counted = True
    if owner_id is not None and not owner_counted:
        # オーナーは常に管理者として扱われる（メンバー一覧にオーナーが無くても 1 人と数える）。
        humans += 1
    return humans, bots


def _fit_field(embed: discord.Embed, name: str, value: str, *, inline: bool = False, reserve: int = 0) -> bool:
    """Embed の 25 フィールド・6000 文字の上限に収まるときだけフィールドを追加する。"""
    if len(embed.fields) >= MAX_FIELDS:
        return False
    name = _clip(name, 256)
    value = _clip(value, 1024) or "—"
    if len(embed) + len(name) + len(value) > EMBED_CHAR_BUDGET - reserve:
        return False
    field(embed, name, value, inline=inline)
    return True


def _hint_line(hint: perm_audit_service.Hint) -> str:
    return f"・{_safe_text(hint.title)}: {_safe_text(hint.detail)}"


def _add_hints(embed: discord.Embed, hints: list[perm_audit_service.Hint], *, detail: bool) -> int:
    """設定のヒントを Embed に追加し、表示しきれなかった件数を返す。"""
    if not hints:
        return 0
    limit = len(hints) if detail else min(len(hints), MAX_HINTS)
    name = "💡 設定のヒント（減点対象ではありません）"
    lines: list[str] = []
    for hint in hints[:limit]:
        line = _hint_line(hint)
        trial = "\n".join([*lines, line])
        if len(trial) > 1024 or len(embed) + len(name) + len(trial) > EMBED_CHAR_BUDGET - CONTINUATION_RESERVE:
            break
        lines.append(line)
    omitted = len(hints) - len(lines)
    if lines and not detail and omitted > 0:
        # 概要表示では残りの件数だけを添える。
        suffix = f"・他 {omitted} 件"
        trial = "\n".join([*lines, suffix])
        if len(trial) <= 1024 and len(embed) + len(name) + len(trial) <= EMBED_CHAR_BUDGET - CONTINUATION_RESERVE:
            lines.append(suffix)
            omitted = 0
    if lines:
        _fit_field(embed, name, "\n".join(lines), inline=False, reserve=CONTINUATION_RESERVE)
    return omitted


def build_audit_embed(result: perm_audit_service.AuditResult, *, detail: bool = False) -> discord.Embed:
    """権限監査の結果を Embed にする（コマンドの応答とテストで共有）。

    Discord の Embed の上限（フィールド 25 個・全文字数 6000）に収まるよう、詳細表示でも
    入りきらない項目は打ち切って、省略した件数と Web ダッシュボードの画面を案内する。
    """
    if not result.available:
        embed = warning_embed("🔐 権限監査", _safe_text(result.reason or "権限監査を実行できませんでした。"))
        embed.set_footer(text="読み取り専用の診断です・権限は変更しません")
        return embed
    embed = info_embed(
        f"🔐 権限監査スコア: {result.score} / 100（ランク {result.rank}・{result.rank_label}）",
        f"重大 {len(result.high)} 件・注意 {len(result.medium)} 件・軽微 {len(result.low)} 件。\n"
        "読み取り専用の診断で、権限や設定は変更しません。",
    )
    embed.set_footer(text="読み取り専用の診断です・権限は変更しません・スコアは目安です")
    members_text = "確認できません" if result.admin_member_count is None else f"{result.admin_member_count} 人"
    bots_text = "確認できません" if result.admin_bot_count is None else f"{result.admin_bot_count} 体"
    _fit_field(
        embed,
        "集計",
        f"ロール {result.role_count} 個 ・ チャンネル {result.channel_count} 個\n"
        f"管理者権限のロール {result.admin_role_count} 個 ・ メンバー（人間）{members_text} ・ Bot {bots_text}",
        inline=False,
    )
    findings = list(result.findings)
    if not findings:
        _fit_field(embed, "検出した問題", "ありません。いまの設定を保ちましょう。", inline=False)
    limit = len(findings) if detail else min(len(findings), MAX_FINDINGS)
    shown = 0
    for finding in findings[:limit]:
        if len(embed.fields) >= MAX_FINDING_FIELDS:
            break
        icon = SEVERITY_ICONS.get(finding.severity, "・")
        value = f"{_safe_text(finding.detail)}\n💡 対処: {_safe_text(finding.suggestion)}"
        if not _fit_field(
            embed,
            f"{icon} {finding.title}（-{finding.deduction}点）",
            value,
            inline=False,
            reserve=CONTINUATION_RESERVE,
        ):
            break
        shown += 1
    omitted_findings = len(findings) - shown
    if omitted_findings and not detail and len(findings) > MAX_FINDINGS:
        # 概要表示の省略（上位 5 件まで）は詳細コマンドを案内する。
        _fit_field(
            embed,
            "ほかの項目",
            f"他 {omitted_findings} 件あります。すべての項目と設定のヒントは `/audit permissions detail:true` で確認できます。",
            inline=False,
            reserve=CONTINUATION_RESERVE,
        )
        omitted_findings = 0
    omitted_hints = _add_hints(embed, list(result.hints), detail=detail)
    if omitted_findings or omitted_hints:
        parts: list[str] = []
        if omitted_findings:
            parts.append(f"問題 {omitted_findings} 件")
        if omitted_hints:
            parts.append(f"設定のヒント {omitted_hints} 件")
        message = (
            f"表示しきれなかった {'・'.join(parts)} があります。"
            "すべての項目は Web ダッシュボードの「🔐 権限監査」画面で確認できます。"
        )
        _fit_field(embed, "続き", message, inline=False)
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
                logger.warning("権限監査の返信を送れませんでした（長さ超過・interaction の期限切れ）", exc_info=True)
                try:
                    await interaction.followup.send(
                        content="権限監査の結果を表示できませんでした。Web ダッシュボードの「🔐 権限監査」画面で確認してください。",
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    logger.warning("権限監査の代替メッセージも送れませんでした", exc_info=True)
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
