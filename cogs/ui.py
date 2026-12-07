"""Cog 共通の Embed ビルダーと権限ヘルパー（Cog ではない）。"""

from __future__ import annotations

import logging
import re
from typing import Any

import discord
from discord.ext import commands

from services.database import Database
from services.guild_settings import GuildSettings, get_settings

logger = logging.getLogger(__name__)

COLOR_SUCCESS = discord.Color.green()
COLOR_WARNING = discord.Color.orange()
COLOR_ERROR = discord.Color.red()
COLOR_INFO = discord.Color.blurple()

REASON_MAX_LENGTH = 400
_ID_RE = re.compile(r"\d{5,25}")


def _split_role_tokens(text: str) -> list[str]:
    """ロール指定を分割する。引用符（"..." / '...'）で囲んだ名前は 1 つとして扱う。"""
    tokens: list[str] = []
    pattern = r'"([^"]*)"(?=[\s,、]|$)|\'([^\']*)\'(?=[\s,、]|$)|([^\s,、]+)'
    for double_quoted, single_quoted, bare in re.findall(pattern, text):
        value = double_quoted or single_quoted or bare
        if value and value.strip():
            tokens.append(value.strip())
    return tokens


def parse_role_ids(text: str, guild: discord.Guild) -> tuple[list[discord.Role], list[str]]:
    """メンション / ID / ロール名の入力からロールを解決する。

    戻り値は `(見つかったロール, 見つからなかった入力)`。重複は除く。
    """
    roles: list[discord.Role] = []
    missing: list[str] = []
    for token in _split_role_tokens(text or ""):
        if not token:
            continue
        match = _ID_RE.fullmatch(token.strip("<@&>"))
        if match:
            role = guild.get_role(int(match.group(0)))
        else:
            role = discord.utils.find(lambda item, name=token: item.name == name, guild.roles)
        if role is None:
            missing.append(token)
        elif all(role.id != existing.id for existing in roles):
            roles.append(role)
    return roles, missing


def _clip(text: str, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def info_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_INFO)


def success_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_SUCCESS)


def warning_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_WARNING)


def error_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_ERROR)


def field(embed: discord.Embed, name: str, value: str, *, inline: bool = True) -> discord.Embed:
    embed.add_field(name=_clip(name, 256), value=_clip(value, 1024) or "—", inline=inline)
    return embed


def store_reason(reason: str | None, *, default: str | None = "理由なし", limit: int = REASON_MAX_LENGTH) -> str | None:
    """DB・監査ログへ保存する理由を正規化する（エスケープは保存時に行わない）。"""
    if not reason or not reason.strip():
        return default
    text = reason.replace("\r\n", "\n").replace("\r", "\n").strip()
    return _clip(text, limit)


def display_reason(reason: str | None, *, default: str = "理由なし") -> str:
    """画面（Embed）に出すときだけマークダウンをエスケープする。"""
    text = store_reason(reason, default=None)
    if text is None:
        return default
    return _clip(discord.utils.escape_markdown(text), REASON_MAX_LENGTH)


def snapshot_payload(guild: discord.Guild) -> dict[str, Any]:
    """構成バックアップ用にチャンネル・ロール・権限を JSON 化する（保存は services/backup）。"""
    channels = []
    for channel in guild.channels:
        overwrites = []
        for target, overwrite in getattr(channel, "overwrites", {}).items():
            allow, deny = overwrite.pair()
            overwrites.append(
                {
                    "target_id": target.id,
                    "target_type": "role" if isinstance(target, discord.Role) else "member",
                    "allow": allow.value,
                    "deny": deny.value,
                }
            )
        channels.append(
            {
                "id": channel.id,
                "name": channel.name,
                "type": str(channel.type),
                "position": channel.position,
                "category_id": getattr(channel, "category_id", None),
                "overwrites": overwrites,
            }
        )
    return {
        "guild": {"id": guild.id, "name": guild.name},
        "channels": channels,
        "roles": [
            {
                "id": role.id,
                "name": role.name,
                "position": role.position,
                "permissions": role.permissions.value,
                "color": role.color.value,
                "hoist": role.hoist,
                "mentionable": role.mentionable,
            }
            for role in guild.roles
        ],
    }


def member_is_moderator(member: discord.abc.User | discord.Member, settings: GuildSettings) -> bool:
    """Discord 権限を優先し、無ければ Step 3 の管理者/Mod ロールで判定する。"""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
        return True
    admin_roles = set(settings.admin_role_ids)
    return any(role.id in admin_roles for role in member.roles)


def member_has_permission(member: discord.abc.User | discord.Member, permission: str) -> bool:
    """操作別の Discord 権限を持っているか（管理者は全権限を持つものとして扱う）。"""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    return bool(getattr(member.guild_permissions, permission, False))


EPHEMERAL_SETTING_LABEL = "一般コマンドの返信を実行した人だけに表示"


async def ephemeral_public_enabled(ctx: commands.Context) -> bool:
    """ギルド設定 `ephemeral_public_commands` が ON かどうか。

    スラッシュコマンド（interaction）だけを対象にする。`.!` プレフィックス実行は
    Discord の仕様上 ephemeral にできないため、常に `False`（通常の返信）。
    """
    if ctx.interaction is None or ctx.guild is None:
        return False
    db: Database | None = getattr(ctx.bot, "db", None)
    if db is None:
        return False
    try:
        settings = await get_settings(db, ctx.guild.id)
    except Exception:  # noqa: BLE001 - 返信自体を止めない
        logger.exception("一般コマンドの表示設定を読めませんでした（guild=%s）", ctx.guild.id)
        return False
    return settings.ephemeral_public_commands


async def personal_reply(
    ctx: commands.Context,
    content: str | None = None,
    *,
    mention_author: bool = False,
    **kwargs: Any,
) -> discord.Message:
    """一般向けコマンドの返信（共通ヘルパー）。

    `/setup` や Web ダッシュボードで「一般コマンドの返信を実行した人だけに表示」を
    ON にしたギルドでは、スラッシュ実行の返信を `ephemeral=True`（実行者にだけ表示）
    にする。`.!` プレフィックス実行では `Context.send` が `ephemeral` を無視するため、
    従来どおりチャンネルへの通常返信になる。
    """
    ephemeral = await ephemeral_public_enabled(ctx)
    return await ctx.reply(content, mention_author=mention_author, ephemeral=ephemeral, **kwargs)


def moderator_only():
    """モデレーションコマンド用のチェック。"""

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return False
        db: Database = ctx.bot.db  # type: ignore[attr-defined]
        settings = await get_settings(db, ctx.guild.id)
        return member_is_moderator(ctx.author, settings)

    return commands.check(predicate)


async def _respond(interaction: discord.Interaction, embed: discord.Embed) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def ensure_moderator(interaction: discord.Interaction) -> bool:
    """永続 View のハンドラ冒頭で毎回呼ぶ。False のときは応答済み。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await _respond(interaction, error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"))
        return False
    db: Database = interaction.client.db  # type: ignore[attr-defined]
    settings = await get_settings(db, interaction.guild.id)
    if not member_is_moderator(interaction.user, settings):
        await _respond(
            interaction,
            error_embed("権限がありません", "この操作には管理者権限、または管理者/Mod ロールが必要です。"),
        )
        return False
    return True


async def ensure_action(interaction: discord.Interaction, permission: str, *, action_label: str) -> bool:
    """確認 Button 用。コマンドと同じ操作別の Discord 権限を毎回検証する。

    `ban_members` / `kick_members` / `manage_messages` / `manage_channels` のいずれかを要求する。
    False のときは応答済み。
    """
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await _respond(interaction, error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"))
        return False
    if not member_has_permission(interaction.user, permission):
        await _respond(
            interaction,
            error_embed(
                f"{action_label}の権限がありません",
                f"この操作には `{permission}` 権限が必要です。コマンドを実行できる人だけが確認を押せます。",
            ),
        )
        return False
    return True


async def ensure_setup_operator(interaction: discord.Interaction) -> bool:
    """`/setup` のウィザード・ダッシュボード用。

    コマンド自体はサーバー管理権限のみだが、設定済みの管理者/Mod ロールを持つ人も
    ダッシュボードの操作を続けられるようにする。
    """
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await _respond(interaction, error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"))
        return False
    db: Database = interaction.client.db  # type: ignore[attr-defined]
    settings = await get_settings(db, interaction.guild.id)
    if not member_is_moderator(interaction.user, settings):
        await _respond(
            interaction,
            error_embed(
                "権限がありません",
                "`/setup` はサーバー管理者（サーバー管理権限）または設定済みの管理者/Mod ロールのみ操作できます。",
            ),
        )
        return False
    return True
