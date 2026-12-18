"""荒らし対策の通知 Embed ビルダー（個人検知・AI 検知・分散スパム・`/antibot status`）。"""

from __future__ import annotations

from typing import Any

import discord

from cogs.ui import field, info_embed, warning_embed
from services import ai_moderation, antispam, timeutil
from services.guild_settings import GuildSettings

from .constants import _ANTIBOT_USAGE, _CROSS_ALERT_USER_LIMIT


def _cross_spam_alert_embed(
    *,
    cluster: antispam.CrossSpamCluster,
    channel: discord.abc.GuildChannel | discord.Thread | None,
    added_heat: dict[int, float],
    queued: tuple[int, ...],
    dry_run: bool,
    slowmode_result: str,
) -> discord.Embed:
    """分散スパム（クロスユーザー連投）の通知 Embed。Heat は加算した人だけを並べる。"""
    title = "🧩 分散スパム検知（お試し監視）" if dry_run else "🧩 分散スパム検知"
    users = [f"<@{user_id}>" for user_id in cluster.author_ids[:_CROSS_ALERT_USER_LIMIT]]
    hidden = len(cluster.author_ids) - len(users)
    targets = " ".join(users) + (f" ほか {hidden} 人" if hidden > 0 else "")
    embed = warning_embed(title, f"対象: {targets}")
    field(embed, "検知項目", f"cross_spam（{cluster.kind}）", inline=True)
    heat_text = f"{len(added_heat)} 人"
    if queued:
        heat_text += f"（{len(queued)} 人は判定後に加算）"
    field(embed, "Heat 加算", heat_text, inline=True)
    field(embed, "チャンネル", channel.mention if channel is not None else "不明", inline=True)
    field(embed, "詳細", cluster.detail, inline=False)
    if added_heat:
        lines = [f"• <@{user_id}> 合計 {total:.1f}" for user_id, total in list(added_heat.items())[:10]]
        field(embed, "Heat（加算後）", "\n".join(lines), inline=False)
    if queued:
        queued_users = " ".join(f"<@{user_id}>" for user_id in queued[:10])
        field(
            embed,
            "加算待ち",
            f"{queued_users}\n個人単位の判定が終わってから加算します（この通知の時点では未加算）。",
            inline=False,
        )
    field(embed, "動作", slowmode_result, inline=False)
    field(
        embed,
        "解除",
        "この通知には解除ボタンがありません。Heat は投稿者ごとに加算しているので、"
        "誤検知の場合は Web ダッシュボードの検知履歴から 1 件ずつ解除してください。",
        inline=False,
    )
    return embed


def _alert_embed(
    member: discord.Member,
    *,
    rule: str,
    total_heat: float,
    stage: str,
    dry_run: bool,
    detail: str = "",
    action_result: str = "",
) -> discord.Embed:
    title = "🚨 荒らし検知（お試し監視）" if dry_run else "🚨 荒らし検知"
    if dry_run:
        action = "処罰せずログのみ（本番ならこの段階を実行）"
    elif action_result:
        action = action_result
    else:
        action = f"処置: `{stage}`"
    embed = warning_embed(title, f"対象: {member.mention}（{member}）")
    field(embed, "検知項目", rule, inline=True)
    field(embed, "Heat", f"{total_heat:.1f}", inline=True)
    field(embed, "段階", stage, inline=True)
    if detail:
        field(embed, "詳細", detail, inline=False)
    field(embed, "動作", action, inline=False)
    return embed


def _ai_alert_embed(
    member: discord.Member,
    outcome: ai_moderation.AiOutcome,
    *,
    heat: float,
    stage: str,
    dry_run: bool,
    action_result: str = "",
) -> discord.Embed:
    """AI 判定のログ Embed（本文は載せない。スコア・カテゴリ・確信度だけ）。"""
    judgment = outcome.judgment
    title = "🤖 AI 検知（お試し）" if dry_run else "🤖 AI 検知"
    embed = warning_embed(title, f"対象: {member.mention}（{member}）")
    if judgment is not None:
        field(embed, "悪質度", f"{judgment.score}/100", inline=True)
        field(
            embed,
            "カテゴリ",
            ai_moderation.CATEGORY_LABELS.get(judgment.category, judgment.category),
            inline=True,
        )
        field(embed, "確信度", f"{judgment.confidence:.2f}", inline=True)
        field(embed, "モデル", judgment.model[:64], inline=True)
    field(embed, "帯", "グレー（Heat 加算のみ）" if outcome.band == "gray" else "アウト（削除＋処置）", inline=True)
    field(embed, "Heat 加算", f"+{heat:.1f}", inline=True)
    field(embed, "段階", stage, inline=True)
    if dry_run:
        action = "処罰せずログのみ（本番ならこの段階を実行）"
    elif action_result:
        action = action_result
    else:
        action = f"処置: `{stage}`"
    field(embed, "動作", action, inline=False)
    field(embed, "判定", ai_moderation.outcome_summary(outcome), inline=False)
    return embed


def _format_detected_at(value: Any) -> str:
    """検知時刻を相対時刻にする（壊れた値でも `/antiraid status` を落とさない）。"""
    moment = timeutil.parse_datetime(value)
    if moment is None:
        return "時刻不明"
    return discord.utils.format_dt(moment, "R")


def _antibot_status_embed(settings: GuildSettings) -> discord.Embed:
    """`/antibot status` の表示（設定と有効な対象の件数）。"""
    embed = info_embed(
        "🤖 不正 Bot・外部 Webhook の監視", "許可外の Bot 追加と外部 Bot/Webhook の荒らし投稿を監視します。"
    )
    field(embed, "不正なBot追加", "ON" if settings.anti_bot_add_enabled else "OFF（既定）", inline=True)
    field(embed, "外部Bot/Webhook", "ON" if settings.bot_webhook_guard_enabled else "OFF（既定）", inline=True)
    field(embed, "ドライラン", "ON（ログのみ）" if settings.dry_run else "OFF", inline=True)
    field(
        embed,
        "Webhookの自動削除",
        "ON" if settings.webhook_auto_delete_enabled else "OFF（既定）",
        inline=True,
    )
    field(embed, "許可Bot", f"{len(settings.allowed_bot_ids)} 件", inline=True)
    field(embed, "許可Webhook", f"{len(settings.allowed_webhook_ids)} 件", inline=True)
    excluded = settings.bot_guard_exempt_channel_ids
    field(
        embed,
        "監視除外チャンネル",
        "、".join(f"<#{channel_id}>" for channel_id in excluded[:10]) + (" ほか" if len(excluded) > 10 else "")
        if excluded
        else "なし",
        inline=False,
    )
    field(
        embed,
        "判定の条件",
        "Bot 追加は実行者がオーナー・管理者・管理者/Mod ロール・除外ロールのときだけ許可します。"
        "投稿の監視は招待リンク・@everyone/@here・大量メンションだけで動き、"
        "Webhook 本体の削除は「許可外・2 回以上の違反・自動削除 ON」の 3 条件が揃ったときだけです。",
        inline=False,
    )
    field(embed, "使い方", _ANTIBOT_USAGE, inline=False)
    return embed
