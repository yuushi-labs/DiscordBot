"""管理 Cog の入力・権限の検証（purge の対象確認と警告の累積ルールの権限）。"""

from __future__ import annotations

import discord

from cogs.ui import channel_usable_problem, member_has_permission
from services import guild_settings, warn_escalation


def _purge_channel_problem(
    channel: discord.abc.GuildChannel,
    member: discord.abc.User | discord.Member,
    bot_member: discord.abc.User | discord.Member | None = None,
) -> str | None:
    """purge 実行時のチャンネル・権限の再検証。

    `channel_usable_problem` の引数は `(channel, member)` の順。逆に渡すと常に
    「サーバー内のテキストチャンネルでのみ行えます」になり、ボタンが動かなくなる。

    Bot 側の権限も見る。`read_message_history` が無いと Discord は例外ではなく
    空の履歴を返すため、「0 件削除しました」と成功表示してしまう。
    """
    if problem := channel_usable_problem(channel, member, permission="manage_messages"):
        return problem
    if isinstance(bot_member, discord.Member) and isinstance(channel, discord.TextChannel):
        permissions = channel.permissions_for(bot_member)
        missing = [
            label
            for name, label in (
                ("read_message_history", "メッセージ履歴を読む"),
                ("manage_messages", "メッセージの管理"),
            )
            if not getattr(permissions, name, False)
        ]
        if missing:
            return (
                f"Bot に {channel.mention} の「{'」「'.join(missing)}」権限がありません。"
                "チャンネルの権限を修正してから、もう一度「削除を実行」を押してください。"
            )
    return None


ESCALATION_PERMISSIONS: dict[str, tuple[str, str]] = {
    action: (permission, warn_escalation.ACTION_PERMISSION_LABELS[action])
    for action, permission in warn_escalation.ACTION_PERMISSIONS.items()
}


def escalation_target_problem(
    guild: discord.Guild,
    member: discord.Member,
    settings: guild_settings.GuildSettings,
) -> str | None:
    """自動処置をしてはいけない相手か（できれば理由を返す。fail-closed）。

    サーバー所有者・Bot 自身・Bot アカウント・Bot 以上/同位のロール・
    管理者/Mod ロール・除外ロール・管理者権限を持つ人は対象にしない。
    判断に迷う場合（Bot のメンバー情報が無い等）も処置しない。
    """
    me = guild.me
    if member.id == guild.owner_id:
        return "サーバー所有者は自動処置の対象外です。"
    if me is None:
        return "Bot のメンバー情報を取得できないため、自動処置を行いません。"
    if member.id == me.id:
        return "Bot 自身は自動処置の対象外です。"
    if member.bot:
        return "Bot アカウントは自動処置の対象外です。"
    if member.top_role >= me.top_role:
        return "対象のロールが Bot 以上に高いため、自動処置を行いません。"
    if member.guild_permissions.administrator:
        return "管理者権限を持つメンバーは自動処置の対象外です。"
    if member.guild_permissions.manage_guild:
        return "「サーバー管理」権限を持つメンバーは自動処置の対象外です。"
    role_ids = {role.id for role in member.roles}
    if role_ids & settings.admin_role_set:
        return "管理者/Mod ロールを持つメンバーは自動処置の対象外です。"
    if role_ids & settings.exempt_role_set:
        return "除外ロールを持つメンバーは自動処置の対象外です。"
    return None


def warn_rule_permission_problem(member: discord.abc.User | discord.Member, action: str) -> str | None:
    """ルールの変更に、その処置と同じ Discord 権限を求める（できなければ理由）。

    自動処置は Bot の権限で動くため、その処置を自分では実行できない人（例: `BAN` の
    権限が無いのに「サーバー管理」だけを持つ人）が BAN のルールを作れてしまうと、
    権限の範囲を超えた処置を Bot に指示できてしまう。
    """
    permission, label = ESCALATION_PERMISSIONS.get(action, ("", "この処置"))
    if not permission or member_has_permission(member, permission):
        return None
    return f"「{label}」の権限がないため、この処置のルールは変更できません（自動処置は Bot の権限で実行されます）。"


def escalation_bot_permission_problem(guild: discord.Guild, action: str) -> str | None:
    """Bot にその処置を行う権限があるか（できれば理由を返す）。"""
    permission, label = ESCALATION_PERMISSIONS.get(action, ("", "この処置"))
    me = guild.me
    if me is None:
        return "Bot のメンバー情報を取得できないため、自動処置を行いません。"
    if not permission or not getattr(me.guild_permissions, permission, False):
        return f"Bot に「{label}」の権限がないため、自動処置を行いません。"
    return None
