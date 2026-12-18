"""部屋主用コントロールパネルの Embed と、部屋主・状態の表示ラベル。"""

from __future__ import annotations

import discord

from cogs.ui import field, info_embed
from services import tempvoice as tempvoice_service


def owner_label(guild: discord.Guild | None, owner_id: int) -> str:
    """部屋主の表示名（見つからなければ ID）。メンションは使わない（通知を飛ばさない）。"""
    member = guild.get_member(int(owner_id)) if guild is not None else None
    if member is not None:
        return member.display_name
    return f"ID `{owner_id}`"


def room_state_labels(room: tempvoice_service.TempRoom) -> str:
    """部屋の状態（ロック・非表示）を短い日本語にする。"""
    labels: list[str] = []
    if room.locked:
        labels.append("🔒 ロック中")
    if room.hidden:
        labels.append("🙈 非表示")
    return " / ".join(labels) if labels else "🟢 誰でも参加できます"


def panel_embed(
    room: tempvoice_service.TempRoom,
    *,
    guild: discord.Guild | None,
    member_count: int | None = None,
) -> discord.Embed:
    """部屋主用コントロールパネルの Embed。"""
    embed = info_embed(f"🔊 {room.name or '部屋'}", "この部屋の設定は、下のボタンから変更できます。")
    field(embed, "部屋主", owner_label(guild, room.owner_id), inline=True)
    field(
        embed,
        "人数制限",
        "無制限" if not room.user_limit else f"{room.user_limit} 人",
        inline=True,
    )
    field(embed, "状態", room_state_labels(room), inline=True)
    if member_count is not None:
        field(embed, "いまの人数", f"{member_count} 人", inline=True)
    field(
        embed,
        "ボタン",
        "🔒 ロック / 解除（部屋主以外の参加を止める）\n"
        "🙈 非表示 / 表示（一覧から隠す）\n"
        "👥 人数制限・✏️ 部屋名（入力フォーム）\n"
        "👑 譲渡・👢 キック（下のメニューから相手を選ぶ）\n"
        "🙋 部屋主がいないときに押すと、部屋主になれます",
        inline=False,
    )
    embed.set_footer(text="Moriq 自動ボイスチャンネル")
    return embed
