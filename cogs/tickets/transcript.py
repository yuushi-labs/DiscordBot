"""チケットの会話ログ（Transcript）の収集・送信と、担当・終了ログの記録。"""

from __future__ import annotations

import io
import logging
from typing import Any

import discord

from cogs.ui import bot_db, fetch_private_log_channel, info_embed, warning_embed
from services import guild_settings
from services import tickets as ticket_service

from .constants import TICKET_LEAK_NOTE

logger = logging.getLogger(__name__)


async def _collect_messages(channel: discord.TextChannel) -> tuple[list[dict[str, object]], bool, bool]:
    """削除前のチャンネルから会話を集める（古い順・最大 500 件）。

    戻り値は `(メッセージ, 最後まで取得できたか, 上限で切り捨てたか)`。取得に失敗した
    場合は `False` を返し、呼び出し側は会話ログの保存成功として扱わない。
    """
    collected: list[dict[str, object]] = []
    complete = True
    me = channel.guild.me
    if me is not None and not channel.permissions_for(me).read_message_history:
        # 履歴を読めないと空の一覧が返り、空の Transcript を保存して削除してしまう。
        logger.warning("チケットの会話履歴を読む権限がありません: %s", channel.id)
        return collected, False, False
    try:
        # 上限より 1 件多く読んで、切り捨てが起きたかを判定する（無言で捨てない）。
        async for message in channel.history(limit=ticket_service.MAX_TRANSCRIPT_MESSAGES + 1, oldest_first=True):
            collected.append(
                {
                    "author": message.author.display_name,
                    "author_id": message.author.id,
                    "created_at": message.created_at.isoformat(timespec="minutes"),
                    "content": message.content,
                    "attachments": [attachment.url for attachment in message.attachments],
                }
            )
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("チケットの会話履歴を取得できませんでした: %s", channel.id)
        complete = False
    truncated = len(collected) > ticket_service.MAX_TRANSCRIPT_MESSAGES
    if truncated:
        collected = collected[: ticket_service.MAX_TRANSCRIPT_MESSAGES]
        logger.warning(
            "チケットの会話が上限（%s 件）を超えたため、古い %s 件だけを保存します: %s",
            ticket_service.MAX_TRANSCRIPT_MESSAGES,
            len(collected),
            channel.id,
        )
    return collected, complete, truncated


async def _send_transcript(
    db: object,
    client: discord.Client,
    guild: discord.Guild,
    ticket: ticket_service.Ticket,
    text: str,
    filename: str,
    closure_embed: discord.Embed,
) -> tuple[bool, str | None]:
    """Transcript をログチャンネル（未設定なら作成者の DM）へ送る。

    戻り値は `(送れたか, ログ送信先についての警告)`。ログチャンネルが `@everyone` から
    閲覧できる公開チャンネル（または確認できない・削除されている）場合、そのチャンネルには
    **絶対に送らない**（警告ログ＋管理者への DM＋作成者への DM に切り替える）。
    会話ログには利用者の非公開の相談内容が含まれるため。
    """
    try:
        settings = await guild_settings.get_settings(db, guild.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("ログチャンネル設定の取得に失敗しました")
        settings = None
    log_channel: discord.TextChannel | None = None
    warning: str | None = None
    channel_id = settings.log_channel_id if settings else None
    if channel_id:
        # キャッシュ（`get_channel`）は権限変更が Gateway で届くまで古いことがあるため、
        # 送信の直前に Discord から取り直す（削除・権限確認不能もここで分かる）。
        log_channel, warning = await fetch_private_log_channel(guild, channel_id, leak_note=TICKET_LEAK_NOTE)
        if warning is not None:
            logger.warning(
                "チケット会話ログの送信を中止しました guild=%s channel=%s: %s", guild.id, channel_id, warning
            )
        elif log_channel is not None:
            # 送信に失敗したときに同じ File を使い回すと中身が空になるため、送信先ごとに作り直す。
            try:
                await log_channel.send(
                    embed=closure_embed,
                    file=discord.File(io.BytesIO(text.encode("utf-8")), filename=filename),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                # 正常に送れたら「同じ理由の警告を送った」印を消す（次に壊れたらまた知らせる）。
                _ADMIN_WARNED.pop((guild.id, channel_id), None)
                return True, None
            except discord.HTTPException:
                logger.warning("チケット終了ログの送信に失敗しました（DM へ切り替えます）")
    # 作成者への DM を先に試し、管理者への警告は実際の結果で作る。
    creator_sent = False
    try:
        user = guild.get_member(ticket.user_id) or await _fetch_user(client, ticket.user_id)
        if user is not None:
            await user.send(embed=closure_embed, file=discord.File(io.BytesIO(text.encode("utf-8")), filename=filename))
            creator_sent = True
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("チケットログを DM で送れませんでした: %s", ticket.user_id)
    if warning is not None and settings is not None and channel_id:
        await _notify_admins(guild, settings, channel_id, warning, creator_sent=creator_sent)
    if creator_sent:
        return True, warning
    return False, warning


# 送信を止めた理由が変わったときだけ管理者へ DM する（再試行で同じ DM を繰り返さない）。
_ADMIN_WARNED: dict[tuple[int, int], str] = {}


async def _notify_admins(
    guild: discord.Guild,
    settings: guild_settings.GuildSettings,
    log_channel_id: int,
    problem: str,
    *,
    creator_sent: bool,
) -> None:
    """ログ送信先が使えないことを管理者へ DM で知らせる（失敗しても終了処理は続ける）。

    送信先の公開チャンネルには書かない（それ自体が漏えいになるため）。オーナーと、
    管理者権限または管理者/Mod ロールを持つメンバーへ 1 人 1 回だけ送る。同じチャンネルで
    同じ理由の警告は、理由が変わるまで繰り返さない（「閉じる」の再試行で毎回送らない）。
    """
    key = (guild.id, log_channel_id)
    if _ADMIN_WARNED.get(key) == problem:
        return
    if len(_ADMIN_WARNED) >= 256:
        _ADMIN_WARNED.clear()
    _ADMIN_WARNED[key] = problem
    delivery = (
        "会話ログはチケット作成者へ DM で送りました。"
        if creator_sent
        else "会話ログはチケット作成者への DM でも送れませんでした（内容はどこにも保存されていません）。"
    )
    embed = warning_embed(
        "⚠️ チケット会話ログの送信を中止しました",
        f"サーバー「{guild.name}」で、チケットの会話ログを設定済みのログチャンネルへ送れませんでした。\n\n"
        f"{problem}\n\n"
        f"{delivery}\n"
        "`/setup` の「ログCH変更」で `@everyone` が閲覧できない非公開チャンネルを設定し直してください。",
    )
    recipients: dict[int, discord.User | discord.Member] = {}
    owner = guild.owner
    if owner is not None:
        recipients[owner.id] = owner
    admin_role_ids = settings.admin_role_set
    for member in guild.members:
        if member.bot or member.id in recipients:
            continue
        if member.guild_permissions.administrator or any(role.id in admin_role_ids for role in member.roles):
            recipients[member.id] = member
    for user in list(recipients.values())[:10]:
        try:
            await user.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            logger.info("チケットログの警告 DM を送れませんでした: %s", user.id)


async def _fetch_user(client: discord.Client, user_id: int) -> discord.User | None:
    try:
        return await client.fetch_user(user_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


async def _log_claim(
    interaction: discord.Interaction,
    ticket: ticket_service.Ticket,
    channel: discord.abc.GuildChannel | discord.Thread | discord.PartialMessageable | Any,
) -> None:
    """担当者決定をログチャンネルへ残す（未設定なら何もしない）。"""
    if interaction.guild is None:
        return
    try:
        settings = await guild_settings.get_settings(bot_db(interaction), interaction.guild.id)
    except Exception:
        logger.exception("ログチャンネル設定の取得に失敗しました")
        return
    log_channel = interaction.guild.get_channel(settings.log_channel_id) if settings.log_channel_id else None
    if not isinstance(log_channel, discord.TextChannel):
        return
    # 公開チャンネルにはチケットの担当者・作成者も残さない（送信直前に権限を取り直す）。
    fresh, problem = await fetch_private_log_channel(interaction.guild, log_channel.id, leak_note=TICKET_LEAK_NOTE)
    if fresh is None:
        logger.warning("チケット担当ログの送信を中止しました（%s）: %s", problem, log_channel.id)
        return
    embed = info_embed(
        "🙋 チケット担当者決定",
        f"担当者: {interaction.user.mention}\n作成者: <@{ticket.user_id}>\n"
        f"チャンネル: `{getattr(channel, 'name', str(channel.id))}` (`{channel.id}`)\nチケット ID: `{ticket.id}`",
    )
    try:
        await fresh.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        logger.warning("チケット担当ログの送信に失敗しました")


async def _log_close(
    interaction: discord.Interaction,
    ticket: ticket_service.Ticket,
    channel: discord.abc.GuildChannel | discord.Thread | discord.PartialMessageable | Any,
) -> tuple[bool, str | None]:
    """終了ログと会話ログ（Markdown）を送る。送れたら `(True, 警告)`。"""
    if interaction.guild is None:
        return False, None
    ch_name = getattr(channel, "name", str(channel.id))
    embed = info_embed(
        "🔒 チケット終了",
        f"作成者: <@{ticket.user_id}>\nチャンネル: `{ch_name}` (`{channel.id}`)\n"
        f"閉じた人: {interaction.user.mention}\nチケット ID: `{ticket.id}`\n"
        + (f"担当者: <@{ticket.claimed_by}>" if ticket.claimed_by else "担当者: 未担当"),
    )
    if isinstance(channel, discord.TextChannel):
        messages, complete, truncated = await _collect_messages(channel)
        if not complete:
            logger.warning("会話ログを最後まで取得できなかったため、保存成功として扱いません: %s", channel.id)
            return False, None
        if truncated:
            embed.add_field(
                name="⚠️ 会話ログの上限",
                value=f"会話が {ticket_service.MAX_TRANSCRIPT_MESSAGES} 件を超えたため、古い "
                f"{ticket_service.MAX_TRANSCRIPT_MESSAGES} 件だけを保存しました。",
                inline=False,
            )
    else:
        messages = []
    text = ticket_service.build_transcript(ticket, messages, channel_name=ch_name, closed_by=interaction.user.id)
    return await _send_transcript(
        bot_db(interaction),
        interaction.client,
        interaction.guild,
        ticket,
        text,
        ticket_service.transcript_filename(ticket, ch_name),
        embed,
    )
