"""対象ロールの検証（階層・危険権限・予約ロール・チャンネル上書き）。"""

from __future__ import annotations

import discord

from cogs.ui import reserved_role_problem, role_assign_problem, role_hierarchy_problem
from services.guild_settings import GuildSettings


def can_assign(guild: discord.Guild, role: discord.Role) -> str | None:
    """Bot がそのロールを付け外しできるか。できない理由を返す（問題なければ `None`）。"""
    return role_hierarchy_problem(guild, role)


def role_setup_problems(
    guild: discord.Guild,
    roles: list[discord.Role],
    *,
    actor: discord.abc.User | discord.Member | None,
    settings: GuildSettings,
    allow_dangerous: bool = False,
) -> list[str]:
    """ロールを配布対象にできるか（階層・危険権限・予約ロール・チャンネル上書き）をまとめて検証する。

    `RoleSelect` で選んだあと、確定（作成ボタン・保存）を押すまでにロールの権限が
    変わることがあるため、保存の直前にもう一度この関数を通す。
    """
    problems: list[str] = []
    for role in roles:
        reason = role_assign_problem(guild, role, actor=actor, allow_dangerous=allow_dangerous)
        if reason is None:
            reason = reserved_role_problem(role, settings)
        if reason is not None:
            problems.append(f"{role.mention}: {reason}")
    return problems


def role_picker_problems(
    guild: discord.Guild,
    role_ids: list[int],
    *,
    actor: discord.abc.User | discord.Member | None,
    settings: GuildSettings,
) -> list[str]:
    """ロール ID の一覧（選択メニュー・編集メニューの値）を、最新の状態で検証する。"""
    problems: list[str] = []
    roles: list[discord.Role] = []
    for role_id in role_ids:
        role = guild.get_role(int(role_id))
        if role is None:
            problems.append(f"`{role_id}`: ロールが削除された可能性があります。")
            continue
        roles.append(role)
    problems.extend(role_setup_problems(guild, roles, actor=actor, settings=settings))
    return problems
