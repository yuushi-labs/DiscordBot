"""チケットの権限・チャンネル・ロールの共通判定（Discord オブジェクトの取得と文面の組み立て）。"""

from __future__ import annotations

import logging
import re
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    bot_db,
    dangerous_role_permissions,
    error_embed,
    parse_message_id,
)
from services import guild_settings, tuning
from services import tickets as ticket_service

from .embeds import ticket_status_embed

logger = logging.getLogger(__name__)


def _role_state(role: discord.Role) -> dict[str, object]:
    """ロールを、サービス層の判定に渡す辞書へ変換する。"""
    return {
        "id": role.id,
        "exists": True,
        "name": role.name,
        "mention": role.mention,
        "is_default": role.is_default(),
        "managed": role.managed,
        # 危険権限の名前（`services/tuning` の一覧と揃えた判定）。
        "permissions": dangerous_role_permissions(role),
        "position": role.position,
    }


def _support_role_message(code: str, data: dict[str, object]) -> str:
    """サービス層の判定結果 `(コード, 値)` を、利用者向けの日本語にする（文面はサービス側で共有）。"""
    return ticket_service.describe_support_role(code, data)


def support_role_problems(
    guild: discord.Guild,
    role_ids: list[int],
    *,
    actor: discord.abc.User | discord.Member | None = None,
) -> tuple[list[str], list[str]]:
    """サポートロールを「今の」状態で検証する（選択時と確定時の両方で呼ぶ）。

    戻り値は `(保存できない問題, 警告)`。`RoleSelect` を表示してから確定するまでの間に
    ロールの権限・状態は変わり得るので、保存・設置の直前に必ずもう一度通す。
    拒否・警告の判断そのものは `services/tickets.evaluate_support_roles()` に置き、
    Discord オブジェクトの取得と文面の組み立てだけをここで行う。
    """
    if len(role_ids) > ticket_service.MAX_SUPPORT_ROLES:
        return [f"サポートロールは {ticket_service.MAX_SUPPORT_ROLES} 個までです。"], []
    states: list[dict[str, object]] = []
    for role_id in role_ids:
        role = guild.get_role(int(role_id))
        states.append(_role_state(role) if role is not None else {"id": int(role_id), "exists": False})
    me = guild.me
    member = actor if isinstance(actor, discord.Member) else None
    problems, warnings = ticket_service.evaluate_support_roles(
        states,
        bot_top_position=me.top_role.position if me is not None else None,
        bot_top_name=me.top_role.name if me is not None else None,
        actor_top_position=member.top_role.position if member is not None else None,
        actor_top_name=member.top_role.name if member is not None else None,
        actor_is_owner=bool(member is not None and member.id == guild.owner_id),
    )
    return (
        [_support_role_message(code, data) for code, data in problems],
        [_support_role_message(code, data) for code, data in warnings],
    )


async def _fresh_member(guild: discord.Guild, user: discord.abc.User) -> discord.Member | None:
    """操作する人の「今の」ギルドメンバーを返す（取れなければ `None` ＝ fail-closed）。"""
    member = guild.get_member(user.id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user.id)
    except discord.HTTPException:
        return None


def _can_manage_tickets(member: discord.abc.User | discord.Member | None) -> bool:
    """チケットパネルを設置・編集できる人か（コマンド時と押下時の両方で確認する）。"""
    if not isinstance(member, discord.Member):
        return False
    return bool(member.guild_permissions.administrator or member.guild_permissions.manage_channels)


def _publicly_viewable(channel: discord.TextChannel) -> bool:
    """チャンネルが「サーバーの誰でも見られる」か（プレフィックスの公開返信の判定）。

    `@everyone` の権限だけでなく、メンバー個別・ロール個別の閲覧拒否（カテゴリを含む）も
    確認する。拒否された人がいるチャンネルのパネル名を公開返信に出すと、その人に
    見えてはいけない情報が渡るため。
    """
    sources: list[discord.TextChannel | discord.CategoryChannel] = [channel]
    if channel.category is not None:
        sources.append(channel.category)
    for source in sources:
        for overwrite in source.overwrites.values():
            if overwrite.view_channel is False:
                return False
    default_role = channel.guild.default_role
    return bool(channel.permissions_for(default_role).view_channel)


async def _fetch_category(guild: discord.Guild, category_id: int) -> discord.CategoryChannel | None:
    """カテゴリをキャッシュから、無ければ REST で取得する（他の種別は `None`）。"""
    channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(int(category_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(category_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
    return channel if isinstance(channel, discord.CategoryChannel) else None


class ChannelLookupError(Exception):
    """チャンネルの有無を確認できなかった（権限不足・一時的なエラー）。削除とは区別する。"""


async def _text_channel(guild: discord.Guild, channel_id: int | None) -> discord.TextChannel | None:
    """テキストチャンネルをキャッシュから、無ければ REST で取得する（キャッシュ切れを「削除」と誤判定しない）。

    本当に無い（`NotFound`）ときだけ `None`。権限不足や一時的な失敗は `ChannelLookupError` にして、
    呼び出し側が「削除済み」と取り違えて閲覧・編集を許可しないようにする（fail-closed）。
    """
    if channel_id is None:
        return None
    channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except discord.NotFound:
            return None
        except (discord.Forbidden, discord.HTTPException) as error:
            raise ChannelLookupError(str(error)) from error
    return channel if isinstance(channel, discord.TextChannel) else None


async def _panel_view_problem(
    guild: discord.Guild,
    panel: ticket_service.TicketPanel,
    member: discord.abc.User | discord.Member | None,
    *,
    fetch: bool = True,
) -> str | None:
    """パネルの元チャンネルを見られるか（見られない理由を返す）。

    チャンネルが既に無いパネルは「誰にも見えない」ので、管理権限だけで扱えるよう許可する。
    見られるチャンネルなのに閲覧権限が無い場合は、パネルの内容を見せない・変えない。
    """
    channel = guild.get_channel(panel.channel_id)
    if channel is None:
        if not fetch:
            # オートコンプリートは REST を呼ばない（50 件分の取得でレート制限を消費しない）。
            return f"`{panel.channel_id}` のチャンネルがキャッシュにありません。"
        # キャッシュに無いだけかもしれない。取り直して、本当に無いときだけ「削除」として扱う。
        try:
            channel = await _text_channel(guild, panel.channel_id)
        except ChannelLookupError:
            # 権限不足・一時的な失敗は「確認できない」として拒否する（見せてはいけない可能性）。
            return "パネルのチャンネルを確認できませんでした。時間をおいてやり直してください。"
        if channel is None:
            return None
    if not isinstance(channel, discord.TextChannel):
        return f"`{panel.channel_id}` はテキストチャンネルではありません。"
    if not isinstance(member, discord.Member) or not channel.permissions_for(member).view_channel:
        return f"{channel.mention} を見る権限がありません。"
    return None


async def _respond_panel(
    interaction: discord.Interaction,
    embed: discord.Embed,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """実行者だけのメニューを、応答済み・保留中でも更新できるように返す。"""
    if interaction.response.is_done():
        try:
            await interaction.edit_original_response(embed=embed, view=view)
            return
        except discord.HTTPException:
            logger.warning("チケットパネルのメニューを更新できませんでした", exc_info=True)
        extra: dict[str, Any] = {"view": view} if view is not None else {}
        await interaction.followup.send(
            embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **extra
        )
        return
    await interaction.response.edit_message(embed=embed, view=view)


async def _reply_command(ctx: commands.Context, embed: discord.Embed, *, view: discord.ui.View | None = None) -> None:
    """コマンドの結果を返す（スラッシュは defer 済みの実行者だけの応答、`.!` は通常返信）。"""
    if ctx.interaction is not None:
        await ctx.interaction.edit_original_response(embed=embed, view=view)
        return
    if view is None:
        await ctx.reply(embed=embed, mention_author=False)
        return
    await ctx.reply(embed=embed, view=view, mention_author=False)


def _number_from_name(name: str | None) -> int | None:
    """チャンネル名 `ticket-0012-user` から連番を取り出す（取れなければ `None`）。"""
    match = re.match(r"^ticket-(\d{1,6})-", name or "")
    return int(match.group(1)) if match else None


async def _member_is_staff(member: discord.Member, guild: discord.Guild, db: object) -> bool:
    """チャンネル管理権限か、設定済みの管理者/Mod ロールを持つスタッフか。"""
    if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
        return True
    try:
        settings = await guild_settings.get_settings(db, guild.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("ギルド設定の取得に失敗しました")
        return False
    return any(role.id in settings.admin_role_set for role in member.roles)


async def _is_staff(interaction: discord.Interaction, ticket: ticket_service.Ticket) -> bool:
    """チャンネル管理権限か、設定済みの管理者/Mod ロールを持つスタッフか。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
        return False
    if await _member_is_staff(interaction.user, interaction.guild, bot_db(interaction)):
        return True
    await interaction.response.send_message(
        embed=error_embed(
            "スタッフ専用の操作です",
            "チケットの担当・クローズは「チャンネルの管理」権限か、`/setup` で設定した管理者/Mod ロールを持つ人だけが行えます。",
        ),
        ephemeral=True,
    )
    return False


async def find_status_message(client: discord.Client, channel: discord.TextChannel) -> discord.Message | None:
    """チケット冒頭の案内メッセージ（Bot が「チケット ID」をフッターに入れた Embed）を探す。"""
    try:
        async for message in channel.history(limit=50, oldest_first=True):
            if client.user is None or message.author.id != client.user.id or not message.embeds:
                continue
            embed = message.embeds[0]
            footer = (embed.footer.text if embed.footer else "") or ""
            if "チケット ID" in footer:
                return message
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("チケットの案内メッセージを検索できませんでした: %s", channel.id)
    return None


async def refresh_status_message(
    client: discord.Client,
    channel: discord.TextChannel,
    ticket: ticket_service.Ticket,
) -> bool:
    """チケット冒頭の Embed（担当者欄）を最新の状態にする。"""
    message = await find_status_message(client, channel)
    if message is None:
        return False
    try:
        await message.edit(
            embed=ticket_status_embed(ticket, number=_number_from_name(channel.name), channel_name=channel.name)
        )
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        logger.warning("チケット案内メッセージの更新に失敗しました: %s", channel.id)
        return False
    return True


async def _can_close(interaction: discord.Interaction, ticket: ticket_service.Ticket) -> bool:
    """チケット作成者か、チャンネル管理権限を持つ人だけ閉じられる。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
        return False
    if interaction.user.id == ticket.user_id:
        return True
    return await _is_staff(interaction, ticket)


async def panel_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """`message_id` の候補（`#チャンネル: タイトル`）を返す。

    オートコンプリートはコマンドの権限チェックを通らないため、ここでも
    「チャンネルの管理」権限と、パネルのチャンネルの閲覧権限を確認する。
    """
    guild = interaction.guild
    db = getattr(interaction.client, "db", None)
    if guild is None or db is None or not isinstance(interaction.user, discord.Member):
        return []
    if not _can_manage_tickets(interaction.user):
        return []
    try:
        panels = await ticket_service.list_panels(db, guild.id)
    except Exception:  # noqa: BLE001 - 候補が出ないだけでコマンド自体は動かす
        logger.exception("チケットパネルの候補を取得できませんでした guild=%s", guild.id)
        return []
    choices: list[app_commands.Choice[str]] = []
    # 入力がメッセージ ID の形なら、一覧の LIMIT より先にその 1 件を直接引く
    # （閲覧できない新しいパネルが 50 件あっても、正しい ID を入力すれば選べる）。
    text = (current or "").strip()
    if text.isdigit() and 5 <= len(text) <= 25:
        try:
            direct_id = parse_message_id(text)
        except ValueError:
            direct_id = 0
        if direct_id and direct_id <= tuning.MAX_SNOWFLAKE:
            direct = await ticket_service.get_panel(db, direct_id)
            if (
                direct is not None
                and direct.guild_id == guild.id
                and await _panel_view_problem(guild, direct, interaction.user) is None
            ):
                channel = await _text_channel(guild, direct.channel_id)
                where = f"#{channel.name}" if channel is not None else "チャンネル削除済み"
                title, _ = ticket_service.panel_text(direct)
                choices.append(app_commands.Choice(name=_clip(f"{where}: {title}", 100), value=str(direct.message_id)))
                return choices
    for panel in panels:
        # 見られない（チャンネルが無い・テキストではない・閲覧権限が無い）パネルは候補に出さない。
        if await _panel_view_problem(guild, panel, interaction.user, fetch=False) is not None:
            continue
        cached = guild.get_channel(panel.channel_id)
        # チャンネルが消えたパネルも整理できるよう候補には出すが、そうと分かる表示にする。
        where = f"#{cached.name}" if isinstance(cached, discord.TextChannel) else "チャンネル削除済み"
        title, _ = ticket_service.panel_text(panel)
        label = f"{where}: {title}"
        if current and current.lower() not in label.lower() and current not in str(panel.message_id):
            continue
        choices.append(app_commands.Choice(name=_clip(label, 100), value=str(panel.message_id)))
        if len(choices) >= 25:
            break
    return choices
