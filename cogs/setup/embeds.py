"""`/setup` の Embed ビルダー（Step 1〜5・ダッシュボード・部分適用結果・チェックリスト・プリフライト）。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import discord

from cogs.ui import (
    EPHEMERAL_SETTING_LABEL,
    error_embed,
    field,
    info_embed,
    success_embed,
    warning_embed,
)
from services import levels as levels_service
from services import setup_catalog, setup_preflight
from services import welcome as welcome_service
from services.guild_settings import GuildSettings

from .constants import _AI_OUT_ACTION_LABELS, _ITEM_LABELS, PRESET_LABELS, PRESET_SUMMARIES


# --------------------------------------------------------------------------- #
# Embed ビルダー
# --------------------------------------------------------------------------- #
def _preset_line(preset: str | None) -> str:
    if not preset:
        return "未選択"
    return f"{PRESET_LABELS.get(preset, preset)}\n{PRESET_SUMMARIES.get(preset, '')}"


def step1_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Page 1 / 7 — 基本（プリセット・お試し・返信の表示）",
        "`/setup` にはサーバーの管理権限が必要です。まず運用の厳しさを選んでください。選んだ内容はあとからこのページや完了ページで変更でき、基本設定は全7ページの最後のページの保存ボタンで反映されます。",
    )
    field(embed, "プリセット", _preset_line(draft.get("preset")), inline=False)
    field(
        embed,
        "お試し監視（ドライラン）",
        "ON（処罰せず検知ログのみ）" if draft.get("dry_run", True) else "OFF（本番）",
        inline=False,
    )
    field(
        embed,
        EPHEMERAL_SETTING_LABEL,
        (
            "ON（スラッシュコマンドの返信は実行した人だけに表示）"
            if draft.get("ephemeral_public_commands", False)
            else "OFF（返信はチャンネルの全員に表示）"
        )
        + "\n`.!` プレフィックスでの実行は、Discord の仕様上いつでも全員に表示されます。",
        inline=False,
    )
    field(
        embed,
        "この画面の表示範囲",
        "スラッシュ（`/setup`）で開いた場合は実行した人だけに表示されます。"
        "`.!setup`（プレフィックス）で開いた場合はチャンネルの全員に見えます。"
        "管理者ロールやAI判定のしきい値などが表示されるため、公開チャンネルでの実行には注意してください。",
        inline=False,
    )
    return embed


def step2_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Page 2 / 7 — ログチャンネル",
        "管理ログと荒らし検知ログの出力先を選んでください。下のセレクトか自動作成ボタンを使います。",
    )
    channel_id = draft.get("log_channel_id")
    field(embed, "ログチャンネル", f"<#{channel_id}>" if channel_id else "未設定", inline=False)
    return embed


def step3_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Page 3 / 7 — 管理者・除外ロール",
        "モデレーションと誤検知解除を操作できるロールと、荒らし検知から除外するロールを選びます。",
    )
    admin = draft.get("admin_role_ids") or []
    exempt = draft.get("exempt_role_ids") or []
    field(embed, "管理者/Mod ロール", " ".join(f"<@&{rid}>" for rid in admin) or "未設定", inline=False)
    field(embed, "除外ロール", " ".join(f"<@&{rid}>" for rid in exempt) or "なし", inline=False)
    return embed


def step4_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Page 4 / 7 — 隔離ロール（任意）",
        "段階的処置で使う隔離ロールを選ぶか、自動作成します。スキップするとタイムアウトまでを使います。",
    )
    role_id = draft.get("quarantine_role_id")
    field(embed, "隔離ロール", f"<@&{role_id}>" if role_id else "未設定（スキップ可）", inline=False)
    return embed


def step5_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Page 5 / 7 — AI モデレーション（任意）",
        "ローカル判定で何も検知しなかった投稿だけを Jev AI（TypeSafe）で補助判定します。既定は OFF です。",
    )
    enabled = bool(draft.get("ai_moderation_enabled", False))
    dry_run = bool(draft.get("ai_dry_run", True))
    field(embed, "AI 監視", "ON（このサーバーだけ）" if enabled else "OFF（既定）", inline=True)
    field(embed, "AI ドライラン", "ON（判定ログのみ）" if dry_run else "OFF（アウト帯で削除＋処置）", inline=True)
    field(
        embed,
        "しきい値",
        f"グレー {draft.get('ai_gray_threshold', 40)} / アウト {draft.get('ai_out_threshold', 70)}",
        inline=True,
    )
    field(
        embed,
        "アウト時の処置",
        _AI_OUT_ACTION_LABELS.get(draft.get("ai_out_action", "timeout"), "削除＋タイムアウト"),
        inline=True,
    )
    field(
        embed,
        "Heat 加算",
        f"グレー +{draft.get('ai_gray_heat', 3.0)} / アウト +{draft.get('ai_out_heat', 8.0)}",
        inline=True,
    )
    excluded = draft.get("ai_excluded_channel_ids") or []
    field(
        embed,
        "除外チャンネル",
        " ".join(f"<#{channel_id}>" for channel_id in excluded) or "なし（全テキストチャンネル）",
        inline=False,
    )
    field(
        embed,
        "外部送信について（メンバーへの告知）",
        "ON のとき、対象メッセージ 1 件の本文だけを TypeSafe / Jev AI へ送ります。"
        "ユーザー ID・名前・サーバー名は送らず、メンション・URL・メール・電話番号を伏せます。"
        "AI 単独の Kick / BAN は行わず、判断に迷ったときは何もしません。この設定はいつでも OFF にできます。"
        "サーバーのルールや案内でメンバーに知らせてください。",
        inline=False,
    )
    return embed


def completion_embed(
    settings: GuildSettings,
    *,
    levels: levels_service.LevelConfig | None = None,
    welcome: welcome_service.WelcomeSettings | None = None,
    checklist_summary: str | None = None,
    dashboard_url: str | None = None,
    pending_changes: Iterable[str] | None = None,
) -> discord.Embed:
    embed = info_embed(
        "Page 7 / 7 — 完了 & 機能チェックリスト",
        "設定を確認して保存します。前のページへは「◀ 前へ」で戻れます。",
    )
    pending = sorted(set(pending_changes or ()))
    if pending:
        field(
            embed,
            "⚠️ 未保存の変更",
            "、".join(_ITEM_LABELS.get(key, key) for key in pending)
            + "\n下の「✅ 設定を保存して完了」でまとめて保存します。",
            inline=False,
        )
    field(embed, "プリセット", PRESET_LABELS.get(settings.preset, settings.preset), inline=True)
    field(embed, "ドライラン", "ON" if settings.dry_run else "OFF", inline=True)
    field(
        embed,
        "ログチャンネル",
        f"<#{settings.log_channel_id}>" if settings.log_channel_id else "未設定",
        inline=True,
    )
    field(
        embed,
        "管理者/Mod ロール",
        " ".join(f"<@&{rid}>" for rid in settings.admin_role_ids) or "未設定",
        inline=False,
    )
    field(
        embed,
        "除外ロール",
        " ".join(f"<@&{rid}>" for rid in settings.exempt_role_ids) or "なし",
        inline=False,
    )
    field(
        embed,
        "隔離ロール",
        f"<@&{settings.quarantine_role_id}>" if settings.quarantine_role_id else "未設定",
        inline=True,
    )
    field(
        embed,
        EPHEMERAL_SETTING_LABEL,
        (
            "ON（スラッシュコマンドの返信は実行した人だけに表示）"
            if settings.ephemeral_public_commands
            else "OFF（返信はチャンネルの全員に表示）"
        )
        + "\n`.!` プレフィックスでの実行は、Discord の仕様上いつでも全員に表示されます。"
        "設定は Page 1 の「👁️ 返信の表示」で切り替えられます。",
        inline=False,
    )
    field(
        embed,
        "AI モデレーション（Jev AI）",
        (
            f"ON（{'ドライラン' if settings.ai_dry_run else '本番'}・"
            f"グレー {settings.ai_gray_threshold} / アウト {settings.ai_out_threshold}）"
            if settings.ai_moderation_enabled
            else "OFF（既定）"
        ),
        inline=False,
    )
    field(embed, "有効な機能", "アンチスパム・アンチレイド・Anti-Nuke", inline=False)
    if levels is not None:
        field(
            embed,
            "🏆 レベル機能",
            "ON（メッセージで XP を加算）" if levels.enabled else "OFF（既定）",
            inline=True,
        )
    if welcome is not None:
        channel = f"<#{welcome.channel_id}>" if welcome.channel_id else "未設定"
        field(
            embed,
            "👋 ウェルカム",
            f"{'ON' if welcome.enabled else 'OFF（既定）'}・通知先: {channel}",
            inline=True,
        )
    if checklist_summary:
        field(
            embed,
            "📋 機能チェックリスト",
            f"{checklist_summary}\n"
            "下の「📋 機能チェックリスト」で、機能ごとの状態（未設定と意図的OFF は別）と"
            "「🩺 一括プリフライト」を確認できます。",
            inline=False,
        )
    if dashboard_url:
        field(
            embed,
            "🌐 Web ダッシュボード",
            f"ブラウザから細かい設定・統計・ログを確認できます: {dashboard_url}\n"
            "下の「🌐 Web で開く」からも開けます（Discord でログイン）。",
            inline=False,
        )
    field(
        embed,
        "この画面の表示範囲",
        "スラッシュ（`/setup`）で開いた場合は実行した人だけに表示されます。"
        "`.!setup`（プレフィックス）で開いた場合はチャンネルの全員に見えます。"
        "管理者ロールやAI判定のしきい値などが表示されるため、公開チャンネルでの実行には注意してください。",
        inline=False,
    )
    return embed


def features_embed(
    settings: GuildSettings,
    *,
    levels: levels_service.LevelConfig | None = None,
    welcome: welcome_service.WelcomeSettings | None = None,
    dashboard_url: str | None = None,
) -> discord.Embed:
    """Page 6（便利機能）の Embed。押した時点で保存される操作をまとめる。"""
    embed = info_embed(
        "Page 6 / 7 — 便利機能",
        "このページのボタンは押した時点で保存されます。設定全体を保存して完了するときは「次へ ▶」で完了ページへ進みます。",
    )
    field(
        embed,
        "🏆 レベル機能",
        "ON（メッセージで XP を加算）" if levels is not None and levels.enabled else "OFF（既定）",
        inline=True,
    )
    if welcome is not None:
        channel = f"<#{welcome.channel_id}>" if welcome.channel_id else "未設定"
        field(
            embed,
            "👋 ウェルカム",
            f"{'ON' if welcome.enabled else 'OFF（既定）'}・通知先: {channel}",
            inline=True,
        )
    field(
        embed,
        "⚙️ 数値詳細",
        f"プリセット: {PRESET_LABELS.get(settings.preset, settings.preset)}\n"
        "Heat の配点・減衰・しきい値を上書きできます（空欄の項目は既定値）。",
        inline=False,
    )
    field(
        embed,
        "💾 構成バックアップ",
        "いまのサーバー構成（ロール・チャンネル）をすぐに保存します。最大 3 枠・2MB まで。"
        "一覧・復元は `/backup list` から行えます。",
        inline=False,
    )
    if dashboard_url:
        field(
            embed,
            "🌐 Web ダッシュボード",
            f"細かい設定・統計・ログはブラウザから確認できます: {dashboard_url}",
            inline=False,
        )
    return embed


def welcome_panel_embed(settings: welcome_service.WelcomeSettings, guild: discord.Guild) -> discord.Embed:
    """`/setup` のウェルカム設定画面の Embed（`/welcome` と同じ項目をここでも見せる）。"""
    embed = info_embed(
        "👋 ウェルカム設定",
        "入室・退室メッセージの ON/OFF・通知先・文面をここから変更できます（`/welcome` と同じ設定）。"
        "このスイッチは、自動付与ロールが設定されていればその付与も同時に止めます。",
    )
    channel = guild.get_channel(settings.channel_id) if settings.channel_id else None
    field(embed, "状態", "ON" if settings.enabled else "OFF（既定）", inline=True)
    field(
        embed, "通知チャンネル", channel.mention if isinstance(channel, discord.TextChannel) else "未設定", inline=True
    )
    field(embed, "入室メッセージ", settings.join_message, inline=False)
    field(embed, "退室メッセージ", settings.leave_message, inline=False)
    field(
        embed,
        "使えるプレースホルダー",
        "`{user}`（名前） `{mention}`（メンション） `{server}`（サーバー名） `{count}`（メンバー数）",
        inline=False,
    )
    if settings.auto_role_ids:
        field(
            embed,
            "自動付与ロール",
            " ".join(f"<@&{role_id}>" for role_id in settings.auto_role_ids),
            inline=False,
        )
    if settings.enabled and settings.channel_id is None:
        note = "ON ですが通知チャンネルが無いため、メッセージは送られません。下のセレクトで選んでください。"
        if settings.auto_role_ids:
            note += "\n自動付与ロールは参加時に付与されます。"
        field(embed, "⚠️ 通知先が未設定です", note, inline=False)
    return embed


def partial_result_embed(
    applied: list[str],
    skipped: dict[str, str],
    *,
    reasons_saved: bool = True,
    pending_assets: list[dict[str, Any]] | None = None,
    blocked_keys: Iterable[str] | None = None,
    retry_draft_lost: bool = False,
    draft_kept: bool = False,
) -> discord.Embed:
    """部分適用の結果（保存した項目と、できなかった項目・理由）。

    `reasons_saved=False` は「理由をギルドに残せなかった」ことを表し、チェックリストに残ると
    案内しない（記録の失敗を利用者に隠さない）。`pending_assets` は記録をやり直す作成物で、
    残っているときは次回の保存で再試行することを伝える。

    `blocked_keys` は**実際にチェックリストへ理由を残した項目**。`skipped` の項目でも、
    理由を残すまでの間にほかの経路で同じ値が保存されていれば残らないため、案内
    （「チェックリストに『要手動対応』として残ります」）は `blocked_keys` だけで判断する
    （`None` は従来どおり `skipped` のすべて）。`retry_draft_lost` は「再試行用の下書きを
    残せなかった」ことを表し、次に保存すれば直るという案内をしない。`draft_kept` は
    「保存の途中でほかの操作が下書きを書き換えたため、その入力に触らなかった」ことを表す。
    """
    lines: list[str] = []
    if applied:
        names = "・".join(_ITEM_LABELS.get(key, key) for key in dict.fromkeys(applied))
        lines.append(f"保存した項目: {names}")
    for key, reason in skipped.items():
        lines.append(f"❌ {_ITEM_LABELS.get(key, key)} — {reason}")
    notes: list[str] = []
    if not reasons_saved:
        # 全項目を保存できた場合でも、以前の「できなかった理由」を消せなかった可能性がある
        # （残ったままだとチェックリストが「要手動対応」のままになる）。隠さずに知らせる。
        notes.append(
            "※ できなかった理由を記録できませんでした。この画面の内容をお控えのうえ、時間をおいてもう一度お試しください。"
            if skipped
            else "※ チェックリストの「要手動対応」を更新できませんでした"
            "（前に保存できなかった理由が残っている場合があります）。時間をおいてもう一度お試しください。"
        )
    if retry_draft_lost:
        notes.append(
            "※ 再試行用の入力内容を残せませんでした。もう一度 `/setup` を開いて、必要な項目を選び直してください。"
        )
    if draft_kept:
        notes.append(
            "※ 保存の途中で、ほかの操作がこの画面の入力内容を更新しました。"
            "その入力は消さずに残しています（この画面の古い内容は保存していません）。"
        )
    if pending_assets:
        if retry_draft_lost:
            # 再試行用の下書きごと失っているので、「次に保存すれば自動で直る」とは言えない。
            notes.append(
                f"※ `/setup` が作成したものの記録待ちが {len(pending_assets)} 件あり、"
                "その控えも残せませんでした。お手数ですが、作成したロール・チャンネルを確認してください。"
            )
        else:
            notes.append(
                f"※ `/setup` が作成したものの記録が {len(pending_assets)} 件残っています。"
                "次に設定を保存するときに、自動で記録し直します。"
            )
    tail = ("\n\n" + "\n".join(notes)) if notes else ""
    if not skipped:
        body = "\n".join(lines) or "変更はありません。"
        return (
            success_embed("設定を保存しました", body + tail)
            if not notes
            else info_embed("設定を保存しました", body + tail)
        )
    if not applied:
        return error_embed("保存できませんでした", "\n".join(lines) + tail)
    recorded = set(skipped) if blocked_keys is None else set(blocked_keys)
    reminder = (
        "\n\nできなかった項目は「📋 機能チェックリスト」に「要手動対応」として残ります。"
        if reasons_saved and any(key in recorded for key in skipped)
        else ""
    )
    return warning_embed("一部だけ保存しました", "\n".join(lines) + reminder + tail)


FEATURE_LINE_LIMIT = 300
"""チェックリスト 1 項目の上限（長いロール名で後ろの項目を押し出さない）。"""

CHECKLIST_FIELD_LIMIT = 950
"""1 フィールドに入れる上限（Discord の 1,024 文字より少し小さく取り、超える分は分割する）。"""


def _clip_text(text: str, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _feature_line(item: setup_catalog.FeatureItem) -> str:
    """チェックリストの 1 行（Embed のフィールドに収まる長さにまとめる）。

    左から順に切ると、長いロール名を含む詳細が上限を使い切って「できなかった理由」と
    「始め方」が消える。人の手が要る情報（始め方 → 理由）の枠を先に確保し、残りに詳細を収める。
    保留理由は最大 300 文字になり得るため、理由の枠も確保したうえで切り詰める。
    """
    head = f"{item.status_label} **{item.label}**（{item.requirement_label}）"
    hint = f"始め方: {item.spec.setup_hint}" if item.status is not setup_catalog.FeatureStatus.COMPLETE else ""
    reason = f"↳ {item.reason}" if item.reason else ""
    # 見出しだけで上限に達する場合は、後ろを載せる余白が無い（見出しは機能名なので優先する）。
    if hint and len(head) + 1 + len(hint) > FEATURE_LINE_LIMIT:
        hint = _clip_text(hint, max(0, FEATURE_LINE_LIMIT - len(head) - 1))
    reason_budget = FEATURE_LINE_LIMIT - len(head) - (1 + len(hint) if hint else 0) - 1
    if reason and len(reason) > reason_budget:
        reason = _clip_text(reason, max(0, reason_budget))
    detail_budget = (
        FEATURE_LINE_LIMIT - len(head) - (1 + len(hint) if hint else 0) - (1 + len(reason) if reason else 0) - 1
    )
    parts = [head]
    if item.detail and detail_budget > 0:
        parts.append(_clip_text(item.detail, detail_budget))
    if reason:
        parts.append(reason)
    if hint:
        parts.append(hint)
    return "\n".join(parts)


def _add_feature_fields(embed: discord.Embed, title: str, items: Iterable[setup_catalog.FeatureItem]) -> None:
    """分類の項目を、フィールドの文字数上限を超えないよう分割して入れる。

    長いロール名や理由で 1 フィールドが切り詰められ、後ろの項目（と「できなかった理由」）が
    見えなくなるのを避ける。分割したときは見出しに `(1/2)` を付ける。
    """
    chunks: list[list[str]] = [[]]
    size = 0
    for item in items:
        line = _feature_line(item)
        if chunks[-1] and size + len(line) + 1 > CHECKLIST_FIELD_LIMIT:
            chunks.append([])
            size = 0
        chunks[-1].append(line)
        size += len(line) + 1
    total = len(chunks)
    for index, lines in enumerate(chunks, start=1):
        name = title if total == 1 else f"{title} ({index}/{total})"
        field(embed, name, "\n".join(lines), inline=False)


def checklist_embed(checklist: setup_catalog.Checklist) -> discord.Embed:
    """機能チェックリストの Embed（完了・未設定・意図的OFF・権限不足・要手動対応を分けて出す）。

    ロックチャンネル名・ロール名（非公開の送信先を含む）が入るため、**この画面は
    実行した人だけに見える形（ephemeral）で開く**前提で作る（共有メッセージに診断結果を出さない）。
    """
    embed = info_embed(
        "📋 機能チェックリスト",
        "このサーバーで使える機能と、いまの状態です。**完了 / 未設定 / 意図的OFF / 権限不足 / 要手動対応** を"
        "別々に数えています（意図的に OFF にしたものは「未設定」と混ぜません）。\n"
        "危険な自動処置（AI モデレーション・不正 Bot 監視・ロックダウンなど）は**既定 OFF** で、"
        "ON にしない限り動きません。AI モデレーションは**ドライラン既定 ON** です。",
    )
    field(embed, "集計", checklist.summary(), inline=False)
    for category, items in checklist.by_category().items():
        _add_feature_fields(embed, setup_catalog.CATEGORY_LABELS.get(category, category), items)
    if checklist.read_problems:
        # 読めなかったものを「未設定」「記録なし」と混同させない（取得失敗を否定値に読み替えない）。
        field(
            embed,
            "⚠️ 確認できなかったもの",
            "\n".join(f"・{text}" for text in checklist.read_problems),
            inline=False,
        )
    if checklist.required_remaining:
        names = "・".join(f"`{item.label}`" for item in checklist.required_remaining)
        field(
            embed,
            "次にやること",
            f"必須の {names} がまだ完了していません。"
            "ダッシュボードの「🔁 最初からやり直す」からウィザードを開き直すか、"
            "各機能のコマンドで設定できます。",
            inline=False,
        )
    return embed


def preflight_embed(result: setup_preflight.PreflightResult) -> discord.Embed:
    """一括プリフライトの結果 Embed（読み取りだけで、設定は変えない）。"""
    embed = info_embed(
        "🩺 一括プリフライト",
        "Bot の権限・ロール階層・ログチャンネルの非公開性・`/setup` が作成したものの有無を"
        "まとめて確認しました。**この操作は何も変更していません**（読み取りのみ）。",
    )
    field(embed, "結果", result.summary(), inline=False)
    for check in result.checks:
        label = setup_preflight.STATUS_LABELS.get(check.status, check.status)
        field(embed, f"{label} {check.label}", check.detail, inline=False)
    if result.warnings:
        field(
            embed,
            "⚠️ 注意",
            "\n".join(f"・{text}" for text in result.warnings[:4]),
            inline=False,
        )
    return embed
