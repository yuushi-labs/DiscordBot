"""復元プレビュー・復元結果の Embed を組み立てる（秘密値は表示しない）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from cogs.ui import field, info_embed, success_embed, warning_embed
from services import backup as backup_service

from .constants import (
    PREVIEW_EMBED_BUDGET,
    PREVIEW_STRIP_LIMIT,
    PREVIEW_UPDATE_LIMIT,
    RESTORE_FAILURE_LIMIT,
    RESTORE_NOTE_LIMIT,
)
from .formatting import _format_time, _joined_names, _kind_badge, _limited_lines, _named_list, _safe_text

if TYPE_CHECKING:
    from .restore import RestoreOutcome


class _EmbedWriter:
    """Embed の上限（1 フィールド 1024 文字・25 フィールド・合計 6000 文字）に収める。"""

    def __init__(self, embed: discord.Embed, budget: int = PREVIEW_EMBED_BUDGET) -> None:
        self.embed = embed
        self.budget = budget
        self.used = len(embed.title or "") + len(embed.description or "")
        self.dropped = False

    def add(self, name: str, value: str) -> bool:
        """1 フィールドを追加する。切り詰めたときは `dropped` にしてフッターで知らせる。"""
        if len(self.embed.fields) >= 25:
            self.dropped = True
            return False
        room = self.budget - self.used - len(name) - 2
        if room <= 20:
            self.dropped = True
            return False
        # `field()` の 1024 文字と残りの予算の小さい方で切る。切ったら必ず知らせる。
        limit = min(1024, room)
        text = value
        if len(text) > limit:
            text = text[: max(0, limit - 1)] + "…"
            self.dropped = True
        field(self.embed, name, text)
        self.used += len(name) + len(text)
        return True


def preview_embed(
    snapshot: backup_service.Backup,
    preview: backup_service.BackupPreview,
    *,
    title: str | None = None,
    note: str | None = None,
) -> discord.Embed:
    """ドライラン差分の Embed を組み立てる（秘密値は表示しない）。

    名前・件数・変更の種類だけを見せ、チャンネルのトピック本文や権限のビット列、
    Webhook URL などは出さない（`services/backup.py` も値を持ち込まない）。
    `title` と `note` は `/backup restore` のように同じ差分を実行の確認に使うときに差し込む。
    """
    description = (
        f"バックアップ `#{snapshot.id}`（{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}）を"
        "安全モードで復元したときの差分です。\n"
        f"作成 {len(preview.creates)} 件・更新 {len(preview.updates)} 件・"
        f"変更なし {len(preview.unchanged)} 件・スキップ {len(preview.skips)} 件・"
        f"剥離 {preview.stripped_count} 件\n"
    )
    if preview.has_changes:
        description += "この表示はサーバーにも DB にも何も書き込みません。"
    elif preview.skips:
        description += "復元してもサーバーは変わりません（差分はすべてスキップされます）。"
    else:
        description += "今の構成との差分はありません（このバックアップはサーバーにも DB にも何も変更しません）。"
    if note:
        description += f"\n{note}"
    embed = info_embed(title or f"🔍 復元プレビュー（ドライラン）#{snapshot.id}", description)
    writer = _EmbedWriter(embed)

    for kind, label in (
        (backup_service.PREVIEW_KIND_ROLE, "ロール"),
        (backup_service.PREVIEW_KIND_CATEGORY, "カテゴリ"),
        (backup_service.PREVIEW_KIND_CHANNEL, "チャンネル"),
    ):
        items = preview.creates_of(kind)
        writer.add(f"作成（{label}）", f"{len(items)} 件\n{_named_list(items)}" if items else "なし")

    role_updates = [change for change in preview.updates if change.item.kind == backup_service.PREVIEW_KIND_ROLE]
    other_updates = [change for change in preview.updates if change.item.kind != backup_service.PREVIEW_KIND_ROLE]
    for title, entries in (("更新（ロール）", role_updates), ("更新（カテゴリ・チャンネル）", other_updates)):
        if not entries:
            continue
        lines = [f"{_safe_text(entry.item.name)}: {_safe_text(' / '.join(entry.changes))}" for entry in entries]
        writer.add(title, _limited_lines(lines, PREVIEW_UPDATE_LIMIT))

    if preview.stripped:
        lines = []
        for strip in preview.stripped:
            if strip.target_kind == "channel":
                label = f"#{strip.channel_name or strip.channel_id} → {strip.role_name}"
            else:
                label = strip.role_name
            lines.append(f"{_safe_text(label)}: {', '.join(strip.permissions)}")
        writer.add(
            "⚠️ 剥離される危険権限",
            _limited_lines(lines, PREVIEW_STRIP_LIMIT) + "\n" + backup_service.PREVIEW_STRIP_NOTICE,
        )

    if preview.skips:
        lines = []
        for reason, label in backup_service.SKIP_REASON_LABELS.items():
            skips = [skip for skip in preview.skips if skip.reason == reason]
            if not skips:
                continue
            lines.append(f"{label}: {len(skips)} 件（{_joined_names([skip.item.name for skip in skips])}）")
        writer.add("スキップ", _limited_lines(lines, len(lines)))

    writer.add(
        "変更なし",
        f"ロール {len(preview.unchanged_of(backup_service.PREVIEW_KIND_ROLE))} 件・"
        f"カテゴリ {len(preview.unchanged_of(backup_service.PREVIEW_KIND_CATEGORY))} 件・"
        f"チャンネル {len(preview.unchanged_of(backup_service.PREVIEW_KIND_CHANNEL))} 件",
    )
    writer.add("注記", "\n".join(f"・{note}" for note in preview.notes))
    writer.add("対象外", backup_service.OUT_OF_SCOPE_TEXT)
    if writer.dropped:
        embed.set_footer(text="文字数の上限のため、一部の項目は表示を省略しました。")
    return embed


def restore_result_embed(
    snapshot: backup_service.Backup,
    preview: backup_service.BackupPreview,
    outcome: RestoreOutcome,
) -> discord.Embed:
    """復元の結果を報告する Embed（件数・失敗・スキップ・剥離の案内）。"""
    title = "♻️ 安全モード復元を実行しました" if outcome.failed == 0 else "⚠️ 安全モード復元を実行しました（一部失敗）"
    lines = [
        f"バックアップ `#{snapshot.id}`（{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}）",
        "",
        f"作成 {outcome.created} 件・更新 {outcome.updated} 件・権限上書き {outcome.overwrites} 件・"
        f"位置調整 {outcome.positions} 件・失敗 {outcome.failed} 件",
        f"スキップ {len(preview.skips)} 件・剥離した危険権限 {preview.stripped_count} 件",
        "",
        "既存のチャンネル・ロールは削除していません。",
    ]
    embed = success_embed(title, "\n".join(lines)) if outcome.failed == 0 else warning_embed(title, "\n".join(lines))
    if outcome.failures:
        retry = (
            f"\n同じバックアップでもう一度 `/backup restore {snapshot.id}` を実行すると、"
            "失敗した分から続きを復元できます（成功した分は作り直しません）。"
        )
        if outcome.link_failures:
            retry = (
                "\n対応を記録できなかった項目は、再実行で同じものがもう 1 つ作られる可能性があります。"
                "サーバーの状態を確認してからやり直してください。"
            )
        field(
            embed,
            "失敗した項目",
            _limited_lines(outcome.failures, RESTORE_FAILURE_LIMIT) + retry,
            inline=False,
        )
    if outcome.notes:
        field(
            embed,
            "注意（自動で調整したこと）",
            _limited_lines(outcome.notes, RESTORE_NOTE_LIMIT),
            inline=False,
        )
    if preview.stripped_count:
        lines = []
        for strip in preview.stripped[:PREVIEW_STRIP_LIMIT]:
            if strip.target_kind == "channel":
                label = f"#{strip.channel_name or strip.channel_id} → {strip.role_name}"
            else:
                label = strip.role_name
            lines.append(f"{_safe_text(label)}: {', '.join(strip.permissions)}")
        field(
            embed,
            "⚠️ 付与しなかった危険権限",
            _limited_lines(lines, PREVIEW_STRIP_LIMIT) + "\n" + backup_service.PREVIEW_STRIP_NOTICE,
            inline=False,
        )
    if preview.skips:
        skip_lines = []
        for reason, label in backup_service.SKIP_REASON_LABELS.items():
            skips = [skip for skip in preview.skips if skip.reason == reason]
            if not skips:
                continue
            skip_lines.append(f"{label}: {len(skips)} 件（{_joined_names([skip.item.name for skip in skips])}）")
        field(embed, "スキップ（変更していません）", _limited_lines(skip_lines, len(skip_lines)), inline=False)
    field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
    return embed
