"""荒らし対策の通知 Embed ビルダー（個人検知・AI 検知・分散スパム・`/antibot status`）。"""

from __future__ import annotations

from typing import Any

import discord

from cogs.ui import field, info_embed, warning_embed
from services import ai_moderation, antispam, ngword, ngword_automod, timeutil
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


def _ngword_pattern_text(pattern: str) -> str:
    """登録された単語・正規表現を Embed のインラインコード内に出す形にする。

    逆引用符はインラインコードを閉じてしまうので全角に置き換え、改行も空白にする。
    インラインコード内はメンション・マークダウンが解釈されないため、正規表現の
    バックスラッシュはそのまま残す（表示されたものをそのまま copy できる）。
    """
    return str(pattern).replace("`", "｀").replace("\n", " ").replace("\r", " ")[:120]


def _ngword_alert_embed(
    member: discord.Member,
    *,
    entry: ngword.NgwordEntry,
    action_label: str,
    action_result: str,
    dry_run: bool,
    total_heat: float | None = None,
) -> discord.Embed:
    """NGワード検知のログ Embed（本文そのものは載せず、一致した登録語と処置だけを出す）。"""
    title = "🚫 NGワード検知（お試し監視）" if dry_run else "🚫 NGワード検知"
    embed = warning_embed(title, f"対象: {member.mention}（{member}）")
    kind_label = ngword.KIND_LABELS.get(entry.kind, entry.kind)
    field(embed, "一致したワード", f"`{_ngword_pattern_text(entry.pattern)}`（{kind_label}）", inline=False)
    if total_heat is not None:
        field(embed, "Heat（加算後）", f"{total_heat:.1f}", inline=True)
    if dry_run:
        action_text = f"処罰せずログのみ（本番なら「{action_label}」を実行）"
    elif action_result:
        action_text = action_result
    else:
        action_text = f"処置: `{action_label}`"
    field(embed, "動作", action_text, inline=False)
    return embed


def _ngword_automod_skip_lines(skipped_detail: list[dict[str, Any]], *, limit: int = 5) -> str:
    """スキップ理由ごとの件数と例を 1 つの文字列にする（画面・Embed 共通の文面）。"""
    lines: list[str] = []
    for item in skipped_detail[:limit]:
        reason = str(item.get("reason") or "")
        label = ngword_automod.SKIP_REASON_LABELS.get(reason, reason or "理由不明")
        count = int(item.get("count") or 0)
        examples = [str(example) for example in (item.get("examples") or []) if example]
        example_text = ""
        if examples:
            example_text = "（例: " + "、".join(f"`{_ngword_pattern_text(example)}`" for example in examples[:3]) + "）"
        lines.append(f"• {label}: {count} 件{example_text}")
    return "\n".join(lines)


def _ngword_automod_status_embed(automod: ngword_automod.AutomodSyncSettings) -> discord.Embed:
    """`/filter automod status` の表示（自動同期の設定と最後の同期結果）。"""
    embed = info_embed(
        "🤖 Discord AutoMod 同期",
        "NGワードの単語・フレーズを Discord 純正 AutoMod の KEYWORD ルール（Moriq の専用ルール）へ同期します。"
        "正規表現は同期の対象外です。手動で作成した既存の AutoMod ルールには触れません。",
    )
    field(embed, "自動同期", "✅ ON" if automod.enabled else "⏸️ OFF（既定）", inline=True)
    field(
        embed,
        "管理ルール",
        f"ID `{automod.rule_id}`" if automod.rule_id is not None else "未作成",
        inline=True,
    )
    field(embed, "同期済み", f"{automod.synced_count} 語", inline=True)
    field(
        embed,
        "最終同期",
        f"{_format_detected_at(automod.last_synced_at)}（{automod.synced_count} 語・スキップ {automod.skipped_count} 件）"
        if automod.last_synced_at
        else "まだありません",
        inline=False,
    )
    if automod.skipped_detail:
        field(
            embed,
            "スキップした理由",
            _ngword_automod_skip_lines(automod.skipped_detail),
            inline=False,
        )
    if automod.last_error:
        field(
            embed,
            "最後のエラー",
            f"{_ngword_pattern_text(automod.last_error)}（試行: {_format_detected_at(automod.last_attempt_at)}）",
            inline=False,
        )
    field(
        embed,
        "使い方",
        "`.!filter automod status` / `sync`（今すぐ同期） / `toggle <on|off>`（自動同期の ON/OFF） / `remove`（管理ルールを削除）",
        inline=False,
    )
    return embed


def _ngword_automod_result_embed(report: ngword_automod.SyncReport) -> discord.Embed:
    """`/filter automod sync`・`toggle`・`remove` の結果表示。"""
    if not report.ok:
        embed = warning_embed("Discord AutoMod と同期できませんでした", report.error or "不明なエラー")
        field(embed, "NGワード本体", "変わっていません（登録・設定はそのままです）。", inline=False)
        return embed
    titles = {
        "created": "✅ Discord AutoMod に同期しました（専用ルールを作成）",
        "updated": "✅ Discord AutoMod に同期しました（専用ルールを更新）",
        "deleted": "✅ Discord AutoMod の管理ルールを削除しました",
        "unchanged": "ℹ️ Discord AutoMod 同期（変更なし）",
    }
    embed = info_embed(titles.get(report.action, "Discord AutoMod 同期"))
    if report.action in {"created", "updated"}:
        field(embed, "同期した語数", f"{report.synced_count} 語", inline=True)
        field(embed, "スキップ", f"{report.skipped_count} 件", inline=True)
        if report.rule_id is not None:
            field(embed, "ルール ID", f"`{report.rule_id}`", inline=True)
    if report.skipped_detail:
        field(embed, "スキップした理由", _ngword_automod_skip_lines(report.skipped_detail), inline=False)
    if report.notes:
        field(embed, "補足", "\n".join(report.notes), inline=False)
    return embed


def _ngword_status_embed(
    settings: ngword.NgwordSettings,
    counts: dict[str, int],
    guild_settings: GuildSettings | None,
    automod: ngword_automod.AutomodSyncSettings | None = None,
) -> discord.Embed:
    """`/filter status` の表示。"""
    embed = info_embed(
        "🚫 NGワードフィルタ",
        "単語・フレーズ・正規表現に一致する投稿を検知します（日本語の崩し書きは正規化して照合します）。",
    )
    field(embed, "状態", "✅ 有効" if settings.enabled else "⏸️ 無効（既定）", inline=True)
    field(embed, "処置", ngword.ACTION_LABELS.get(settings.action, settings.action), inline=True)
    if guild_settings is None:
        dry_text = "不明"
    elif guild_settings.dry_run:
        dry_text = "ON（記録のみ）"
    else:
        dry_text = "OFF（本番）"
    field(embed, "ドライラン（管理設定）", dry_text, inline=True)
    field(
        embed,
        "登録数",
        f"単語・フレーズ {counts.get(ngword.KIND_WORD, 0)} / {ngword.MAX_WORDS} 語・"
        f"正規表現 {counts.get(ngword.KIND_REGEX, 0)} / {ngword.MAX_REGEXES} 本",
        inline=False,
    )
    roles = settings.excluded_role_ids
    role_text = "、".join(f"<@&{role_id}>" for role_id in roles[:10]) + (
        f" ほか {len(roles) - 10} 件" if len(roles) > 10 else ""
    )
    field(embed, "除外ロール", role_text or "なし", inline=False)
    channels = settings.excluded_channel_ids
    channel_text = "、".join(f"<#{channel_id}>" for channel_id in channels[:10]) + (
        f" ほか {len(channels) - 10} 件" if len(channels) > 10 else ""
    )
    field(embed, "除外チャンネル", channel_text or "なし", inline=False)
    if automod is not None:
        if automod.rule_id is not None:
            automod_text = (
                f"{'自動同期 ON' if automod.enabled else '自動同期 OFF'}・同期済み {automod.synced_count} 語"
                f"（ルール ID `{automod.rule_id}`）"
            )
        else:
            automod_text = "未同期（`/filter automod sync` で同期）"
        if automod.last_error:
            automod_text += f"・最後のエラー: {_ngword_pattern_text(automod.last_error)}"
        field(embed, "Discord AutoMod 同期", automod_text, inline=False)
    field(
        embed,
        "使い方",
        "`.!filter status` / `toggle` / `action <delete|heat|warn>` / `add <単語>` / `remove <単語>` / `list` / "
        "`test <文章>` / `exclude [role] [channel] [state]` / `automod <status|sync|toggle|remove>`",
        inline=False,
    )
    return embed


_NGWORD_LIST_LIMIT = 20


def _ngword_list_embed(entries: list[ngword.NgwordEntry]) -> discord.Embed:
    """`/filter list` の表示（登録順・上限まで。残りは Web 画面への案内）。"""
    words = [entry for entry in entries if entry.kind == ngword.KIND_WORD]
    regexes = [entry for entry in entries if entry.kind == ngword.KIND_REGEX]
    embed = info_embed("🚫 NGワード一覧")
    if not entries:
        embed.description = "登録はありません。`/filter add word:<単語>` で追加できます。"
        return embed
    word_lines = [f"• `#{entry.id}` `{_ngword_pattern_text(entry.pattern)}`" for entry in words[:_NGWORD_LIST_LIMIT]]
    if len(words) > _NGWORD_LIST_LIMIT:
        word_lines.append(f"ほか {len(words) - _NGWORD_LIST_LIMIT} 語")
    field(
        embed,
        f"単語・フレーズ（{len(words)} / {ngword.MAX_WORDS}）",
        "\n".join(word_lines) or "なし",
        inline=False,
    )
    regex_lines = [f"• `#{entry.id}` `{_ngword_pattern_text(entry.pattern)}`" for entry in regexes[:_NGWORD_LIST_LIMIT]]
    if len(regexes) > _NGWORD_LIST_LIMIT:
        regex_lines.append(f"ほか {len(regexes) - _NGWORD_LIST_LIMIT} 本")
    field(
        embed,
        f"正規表現（{len(regexes)} / {ngword.MAX_REGEXES}）",
        "\n".join(regex_lines) or "なし",
        inline=False,
    )
    return embed


def _ngword_test_embed(
    entry: ngword.NgwordEntry | None,
    *,
    normalized: tuple[str, str],
    settings: ngword.NgwordSettings,
    dry_run: bool,
    actionable: bool,
) -> discord.Embed:
    """`/filter test` の判定プレビュー（実行した人だけに見える ephemeral 応答向け）。"""
    embed = info_embed("🚫 NGワード判定テスト")
    if entry is None:
        field(embed, "判定", "❌ 一致しませんでした", inline=False)
    else:
        kind_label = ngword.KIND_LABELS.get(entry.kind, entry.kind)
        field(
            embed,
            "判定",
            f"✅ 一致: `#{entry.id}` `{_ngword_pattern_text(entry.pattern)}`（{kind_label}）",
            inline=False,
        )
        action_label = ngword.ACTION_LABELS.get(settings.action, settings.action)
        if not settings.enabled:
            action_text = "現在は無効（OFF）のため、実際には処置されません。"
        elif not actionable:
            action_text = "この投稿は除外ロール・除外チャンネル等で対象外になります。"
        elif dry_run:
            action_text = f"ドライラン ON のため記録のみです（本番なら「{action_label}」）。"
        else:
            action_text = (
                f"本番なら「{action_label}」を実行します。{ngword.ACTION_DESCRIPTIONS.get(settings.action, '')}"
            )
        field(embed, "この設定での動作", action_text, inline=False)
    word_text, regex_text = normalized
    field(embed, "正規化した本文（単語の照合）", f"`{word_text or '（空）'}`", inline=False)
    if regex_text != word_text:
        field(embed, "正規化した本文（正規表現の照合）", f"`{regex_text or '（空）'}`", inline=False)
    field(
        embed,
        "補足",
        "コードブロック（閉じられていないものは末尾まで）・カスタム絵文字・メンションは判定の対象外です。インラインコードは逆引用符でのすり抜けを防ぐため判定します。"
        "正規表現は正規化した本文（全角→半角・不可視文字除去・小文字化）に照合します。",
        inline=False,
    )
    return embed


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
