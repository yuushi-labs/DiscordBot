"""パネル本体と編集メニューの Embed。"""

from __future__ import annotations

import discord

from cogs.ui import _clip, field, info_embed
from services import rolepanel as rolepanel_service

from .validation import can_assign


def panel_embed(panel: rolepanel_service.RolePanel, guild: discord.Guild) -> discord.Embed:
    default_description = (
        "下のボタンからロールを選んでください。"
        if panel.style == "button"
        else "下のメニューからロールを選んでください。"
    )
    embed = info_embed(panel.title, panel.description or default_description)
    lines = []
    for role_id in panel.role_ids:
        role = guild.get_role(role_id)
        lines.append(f"• {role.mention if role else f'`{role_id}`（削除済み）'}")
    embed.add_field(
        name="選べるロール",
        value="\n".join(lines) or "設定されたロールがありません。",
        inline=False,
    )
    embed.add_field(
        name="選択モード",
        value="1 つだけ選べます（別のロールを選ぶと切り替わります）"
        if not panel.multiple
        else "複数選べます（もう一度選ぶと外れます）",
        inline=False,
    )
    embed.add_field(
        name="操作方式",
        value=rolepanel_service.STYLE_LABELS.get(panel.style, panel.style),
        inline=True,
    )
    problems = [
        f"• {reason}"
        for role_id in panel.role_ids
        if (role := guild.get_role(role_id)) and (reason := can_assign(guild, role))
    ]
    if problems:
        field(embed, "⚠️ 設定に問題があります", "\n".join(problems), inline=False)
    # 専用 ID は Embed 左下（footer）に出す。操作はこの番号で行う。
    if panel.short_id:
        embed.set_footer(text=f"パネルID: {panel.short_id}")
    else:
        embed.set_footer(text=f"メッセージ ID: {panel.message_id}")
    return embed


def edit_embed(panel: rolepanel_service.RolePanel, guild: discord.Guild) -> discord.Embed:
    """`/rolepanel edit` の操作メニュー（実行者だけに見える）の Embed。"""
    embed = info_embed(f"パネルを編集 — パネルID: {panel.short_id}", _clip(panel.title, 256))
    embed.add_field(name="説明文", value=_clip(panel.description or "（なし）", 1024), inline=False)
    roles = [role for role_id in panel.role_ids if (role := guild.get_role(role_id)) is not None]
    missing = [role_id for role_id in panel.role_ids if guild.get_role(role_id) is None]
    lines = [f"• {role.mention}" for role in roles]
    lines.extend(f"• `{role_id}`（削除済み）" for role_id in missing)
    embed.add_field(name="対象ロール", value=_clip("\n".join(lines) or "なし", 1024), inline=False)
    embed.add_field(
        name="操作方式",
        value=rolepanel_service.STYLE_LABELS.get(panel.style, panel.style),
        inline=True,
    )
    embed.add_field(
        name="選択モード",
        value="`single`（1 つだけ）" if not panel.multiple else "`multi`（複数可）",
        inline=True,
    )
    embed.set_footer(text="下のメニューで編集できます。変更はすぐパネルに反映されます。")
    return embed
