"""操作者の権限・チャンネル閲覧範囲の再検証。"""

from __future__ import annotations

import discord

from cogs.ui import error_embed
from services import rolepanel as rolepanel_service


async def resolve_actor(guild: discord.Guild, user: discord.abc.User | discord.Member | None) -> discord.Member | None:
    """操作する人の「今の」ギルドメンバーを返す（取れなければ `None` ＝ fail-closed）。

    Interaction の `user` / `Context.author` は受信時の写しで、待っている間に外されたロールが
    反映されない。権限判定は必ずギルドの最新メンバーで行う（キャッシュに無ければ API で取る）。
    """
    user_id = getattr(user, "id", 0)
    if not user_id:
        return None
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


def can_manage_roles(member: discord.abc.User | discord.Member | None) -> bool:
    """その人が今も「ロールの管理」権限を持つか（コマンド実行時のチェックは古くなるため再確認する）。"""
    if not isinstance(member, discord.Member):
        return False
    return bool(member.guild_permissions.administrator or member.guild_permissions.manage_roles)


def channel_access_problem(channel: object, member: discord.abc.User | discord.Member | None) -> str | None:
    """その人がチャンネルを見られるか（見られない理由を返す）。"""
    if not isinstance(member, discord.Member) or not isinstance(channel, discord.TextChannel):
        return "この操作はサーバー内のテキストチャンネルでのみ行えます。"
    if not channel.permissions_for(member).view_channel:
        return f"{channel.mention} を見る権限がありません。"
    return None


def panel_access_problem(guild: discord.Guild, panel: rolepanel_service.RolePanel, member) -> str | None:
    """パネルの元チャンネルを見られるか。

    チャンネルが既に無い場合は「誰にも見えないパネル」なので、整理（削除・再投稿）できるよう
    管理権限だけで許可する。見られるチャンネルなのに閲覧権限が無い場合は、タイトルや説明文を
    見せない・コピーさせない・削除させないため拒否する。
    """
    channel = guild.get_channel(panel.channel_id)
    if channel is None:
        return None
    return channel_access_problem(channel, member)


async def ensure_panel_manager(interaction: discord.Interaction, owner_id: int) -> bool:
    """管理メニューを押した人が、開始した本人で、今も「ロールの管理」権限を持つか。"""
    if interaction.user.id != owner_id:
        await interaction.response.send_message(
            embed=error_embed("操作できません", "このメニューは実行した人だけが使えます。"),
            ephemeral=True,
        )
        return False
    if not can_manage_roles(interaction.user):
        await interaction.response.send_message(
            embed=error_embed(
                "操作できません",
                "「ロールの管理」権限がなくなったため、この操作は実行できません。権限を確認してください。",
            ),
            ephemeral=True,
        )
        return False
    return True
