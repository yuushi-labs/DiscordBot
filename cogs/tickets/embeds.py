"""チケットの Embed（パネル本体・案内・終了）を組み立てる。"""

from __future__ import annotations

import discord

from cogs.ui import field, info_embed
from services import tickets as ticket_service


def _panel_embed(title: str | None, description: str | None) -> discord.Embed:
    """パネル本体の Embed（タイトル・説明文を反映する）。"""
    embed = info_embed(
        ticket_service.clean_title(title),
        (description or "").strip() or ticket_service.DEFAULT_PANEL_DESCRIPTION,
    )
    embed.add_field(
        name="使い方",
        value="1. ボタンを押す\n2. 専用チャンネルで要件を書く\n3. 解決したら「チケットを閉じる」",
        inline=False,
    )
    embed.set_footer(text="チケットは 1 人 1 件まで。開いている間は新しく作れません。")
    return embed


def panel_embed(panel: ticket_service.TicketPanel | None = None) -> discord.Embed:
    """保存済みパネル（未指定なら既定）の見た目を組み立てる。"""
    title, description = ticket_service.panel_text(panel)
    return _panel_embed(title, description)


def closed_embed(ticket: ticket_service.Ticket) -> discord.Embed:
    return info_embed(
        "チケットを閉じました",
        f"作成者: <@{ticket.user_id}>\nチャンネル: `{ticket.channel_id}`",
    ).set_footer(text=f"チケット ID: {ticket.id}")


def ticket_status_embed(
    ticket: ticket_service.Ticket,
    *,
    number: int | None = None,
    channel_name: str | None = None,
) -> discord.Embed:
    """チケット冒頭の案内 Embed（担当者を反映する）。"""
    label = f"チケット #{number:04d}" if number else "サポートチケット"
    embed = info_embed(
        label,
        f"<@{ticket.user_id}> さん、お問い合わせありがとうございます。\n"
        "このチャンネルで要件を書いてください。スタッフが確認します。\n"
        "解決したら下の **チケットを閉じる** を押してください。",
    )
    field(embed, "担当者", f"<@{ticket.claimed_by}> が対応中" if ticket.claimed_by else "🙋 未担当", inline=True)
    field(embed, "状態", "🟢 対応中" if ticket.status == "open" else "🔒 終了", inline=True)
    if channel_name:
        embed.set_footer(text=f"{channel_name} ・ チケット ID: {ticket.id}")
    else:
        embed.set_footer(text=f"チケット ID: {ticket.id}")
    return embed
