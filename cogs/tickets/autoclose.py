"""チケットの自動クローズ（無反応 N 時間で事前通知 → 猶予 M 時間後に自動クローズ）。

- ギルド単位の opt-in（既定 OFF）。設定は `services.tickets` に保存する。
- 最終活動時刻の更新は `Tickets` Cog の `on_message`、期限の確認は 60 秒ごとの
  `tasks.loop` が行う。再起動しても DB の `last_activity_at` / `autoclose_warned_at` /
  `autoclose_state` から同じ状態に戻る（メモリ上の状態は無い）。
- 終了処理は `closing` で 1 回だけ予約してから会話ログを集めて送り、確定（`pending_delete`）
  したあとでチャンネルを削除する。途中で活動・設定の無効化があれば閉じない。削除に失敗しても
  会話ログを再送せず、次の周期で削除だけ再試行する。
- 権限不足・チャンネル削除・会話ログの保存失敗は、チケットを消さずに理由を監査ログへ
  残してスキップする（誤クローズ防止）。同じチケットはしばらく再試行を待たせ、同じ理由の
  監査ログを連投しない。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import discord

from cogs.ui import info_embed, warning_embed
from services import tickets as ticket_service
from services import timeutil

from .helpers import _number_from_name
from .transcript import _collect_messages, _send_transcript

if TYPE_CHECKING:
    from .cog import Tickets

logger = logging.getLogger(__name__)

# 期限確認の間隔（秒）。しきい値は時間単位なので 60 秒で十分に間に合う。
AUTOCLOSE_INTERVAL_SECONDS = 60
# スキップの監査ログを連投しないための記録上限（超えたら印を捨てる）。
_SKIP_AUDIT_LIMIT = 256
# 開いているチケットのチャンネル ID を覚えておく上限（名前が変わっても活動を拾うため）。
_KNOWN_CHANNEL_LIMIT = 1000
_AUTOCLOSE_ACTOR = "Moriq（自動クローズ）"


def _remember_channel(cog: Tickets, channel_id: int) -> None:
    value = int(channel_id)
    if value in cog._ticket_channel_ids:
        return
    if len(cog._ticket_channel_ids) < _KNOWN_CHANNEL_LIMIT:
        cog._ticket_channel_ids.add(value)
    else:
        # 上限を超えたら諦めて名前一致に頼らず、DB で確認する（取りこぼしを残さない）。
        cog._ticket_channel_cache_overflow = True


def remember_ticket_channel(client: object, channel_id: int) -> None:
    """チケットを作成した直後に、そのチャンネルを活動監視の対象として覚える。"""
    get_cog = getattr(client, "get_cog", None)
    cog = get_cog("Tickets") if callable(get_cog) else None
    if cog is not None and hasattr(cog, "_ticket_channel_ids"):
        _remember_channel(cog, channel_id)


def forget_ticket_channel(client: object, channel_id: int) -> None:
    """作成を取り消したチケットのチャンネルを活動監視の対象から外す。"""
    get_cog = getattr(client, "get_cog", None)
    cog = get_cog("Tickets") if callable(get_cog) else None
    if cog is not None and hasattr(cog, "_ticket_channel_ids"):
        cog._ticket_channel_ids.discard(int(channel_id))


async def seed_known_channels(cog: Tickets) -> None:
    """DB の開いているチケットから活動監視の対象を復元する（再起動・リロード後の取りこぼし防止）。"""
    try:
        channels = await ticket_service.open_ticket_channels(cog.bot.db)
    except Exception:
        logger.exception("チケットチャンネルの一覧を読み込めませんでした")
        return
    if len(channels) > _KNOWN_CHANNEL_LIMIT:
        cog._ticket_channel_ids = set(channels[:_KNOWN_CHANNEL_LIMIT])
        cog._ticket_channel_cache_overflow = True
    else:
        cog._ticket_channel_ids = set(channels)
        cog._ticket_channel_cache_overflow = False


def _clear_skip_audits(cog: Tickets, channel_id: int) -> None:
    for key in [key for key in cog._autoclose_skip_audited if key[0] == int(channel_id)]:
        cog._autoclose_skip_audited.discard(key)


def _resolve_now(now: datetime | str | None) -> datetime:
    parsed = timeutil.parse_datetime(now) if now is not None else None
    return parsed if parsed is not None else datetime.now(UTC)


async def handle_message_activity(cog: Tickets, message: discord.Message) -> bool:
    """チケットチャンネルへのメッセージで最終活動時刻を更新する（Bot・Webhook は無視）。"""
    if message.guild is None or message.author.bot:
        return False
    if getattr(message, "webhook_id", None) is not None:
        return False
    channel = message.channel
    if not isinstance(channel, discord.TextChannel):
        return False
    # 名前が `ticket-0001-...` でなくても、チケットと確認したチャンネル（DB の開票一覧・
    # これまでに見た ID）は拾う。上限を超えて ID を覚えきれないときは DB で確認する。
    if (
        _number_from_name(channel.name) is None
        and channel.id not in cog._ticket_channel_ids
        and not cog._ticket_channel_cache_overflow
    ):
        return False
    try:
        ticket = await ticket_service.get_by_channel(cog.bot.db, channel.id)
        if ticket is None or ticket.status != "open":
            return False
        updated = await ticket_service.touch_activity(cog.bot.db, channel.id)
    except Exception:
        logger.exception("チケットの最終活動時刻を更新できませんでした: %s", channel.id)
        return False
    if updated:
        _remember_channel(cog, channel.id)
    return updated


async def run_autoclose_pass(cog: Tickets, *, now: datetime | str | None = None) -> int:
    """期限が来たチケットを 1 回分処理する（1 件の失敗で他を止めない）。"""
    await seed_known_channels(cog)
    try:
        candidates = await ticket_service.autoclose_due(cog.bot.db, now=now)
    except Exception:
        logger.exception("チケット自動クローズの対象確認に失敗しました")
        return 0
    for candidate in candidates:
        _remember_channel(cog, candidate.ticket.channel_id)
    processed = 0
    for candidate in candidates:
        try:
            await process_candidate(cog, candidate, now=now)
            processed += 1
        except Exception:
            logger.exception("チケット自動クローズの処理に失敗しました: channel=%s", candidate.ticket.channel_id)
    return processed


async def process_candidate(
    cog: Tickets,
    candidate: ticket_service.AutocloseCandidate,
    *,
    now: datetime | str | None = None,
) -> None:
    """対象 1 件を処理する（事前通知・自動クローズ・削除待ちの再試行）。"""
    ticket = candidate.ticket
    stage = candidate.action
    current = _resolve_now(now)
    if stage != "delete":
        # 候補を読んでから処理するまでの間に設定が無効になったら何もしない。
        try:
            settings_now = await ticket_service.get_autoclose_settings(cog.bot.db, ticket.guild_id)
        except Exception:
            logger.exception("自動クローズ設定の取得に失敗しました: guild=%s", ticket.guild_id)
            return
        if not settings_now.enabled:
            return
    guild = cog.bot.get_guild(ticket.guild_id)
    if guild is None:
        await _record_skip(cog, ticket, stage, "guild_missing", "Bot がこのサーバーに参加していません。", now=current)
        return
    channel, problem, note = await _resolve_channel(guild, ticket.channel_id)
    if channel is None:
        if problem == "channel_missing":
            # Discord 側で消えている。開いているチケットは作成者が新しいチケットを開けるよう
            # DB の行を閉じ、削除待ちのものは印だけ消す。
            if stage == "delete":
                await ticket_service.finish_autoclose_delete(cog.bot.db, ticket.channel_id)
            else:
                await ticket_service.close_missing_channel(cog.bot.db, ticket.channel_id)
            cog._ticket_channel_ids.discard(ticket.channel_id)
        await _record_skip(cog, ticket, stage, problem or "channel_unavailable", note, now=current)
        return
    if stage == "delete":
        await _retry_delete(cog, ticket, channel, current)
        return
    needed = (
        ("view_channel", "send_messages")
        if stage == "warn"
        else ("view_channel", "read_message_history", "manage_channels")
    )
    missing = _missing_permissions(channel, guild.me, needed)
    if missing:
        await _record_skip(
            cog,
            ticket,
            stage,
            "missing_permission",
            f"Bot に必要な権限がありません: {', '.join(missing)}",
            now=current,
        )
        return
    if stage == "warn":
        await _send_warning(cog, candidate, channel, current)
        return
    await _autoclose(cog, candidate, guild, channel, current)


async def _resolve_channel(
    guild: discord.Guild,
    channel_id: int,
) -> tuple[discord.TextChannel | None, str | None, str | None]:
    """チケットチャンネルを取得する（削除と確認不能を区別する）。"""
    channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except discord.NotFound:
            return None, "channel_missing", "チケットチャンネルが Discord 側で削除されています。"
        except (discord.Forbidden, discord.HTTPException):
            return (
                None,
                "channel_unavailable",
                "チケットチャンネルを確認できませんでした（権限不足または一時的なエラー）。",
            )
    if not isinstance(channel, discord.TextChannel):
        return None, "not_text_channel", "チケットチャンネルがテキストチャンネルではありません。"
    return channel, None, None


def _missing_permissions(
    channel: discord.TextChannel,
    member: discord.Member | None,
    needed: tuple[str, ...],
) -> list[str]:
    if member is None:
        return list(needed)
    permissions = channel.permissions_for(member)
    if permissions.administrator:
        return []
    return [name for name in needed if not getattr(permissions, name, False)]


async def _retry_delete(
    cog: Tickets,
    ticket: ticket_service.Ticket,
    channel: discord.TextChannel,
    current: datetime,
) -> None:
    """閉じたあとチャンネル削除だけ残っているチケットの削除を再試行する（会話ログは再送しない）。"""
    missing = _missing_permissions(channel, channel.guild.me, ("manage_channels",))
    if missing:
        await _record_skip(
            cog,
            ticket,
            "delete",
            "missing_permission",
            f"Bot に必要な権限がありません: {', '.join(missing)}",
            now=current,
        )
        return
    try:
        await channel.delete(reason="チケット自動終了（終了処理の続き）")
    except discord.NotFound:
        pass
    except discord.HTTPException:
        logger.warning("自動クローズ後のチャンネル削除に失敗しました: %s", channel.id)
        await _record_skip(
            cog,
            ticket,
            "delete",
            "delete_failed",
            "会話ログは保存し、チケットは閉じましたが、チャンネルを削除できませんでした。",
            now=current,
        )
        return
    await ticket_service.finish_autoclose_delete(cog.bot.db, ticket.channel_id)
    _clear_skip_audits(cog, channel.id)
    cog._ticket_channel_ids.discard(ticket.channel_id)


async def _send_warning(
    cog: Tickets,
    candidate: ticket_service.AutocloseCandidate,
    channel: discord.TextChannel,
    current: datetime,
) -> None:
    ticket = candidate.ticket
    settings = candidate.settings
    embed = warning_embed(
        "⏰ まもなく自動で閉じます",
        f"このチケットは {settings.inactivity_hours} 時間反応がありません。\n"
        f"あと {settings.grace_hours} 時間以内にメッセージを送らないと、自動で閉じます。\n"
        "続ける場合はこのチャンネルにメッセージを送ってください。",
    )
    # メンションはチケットの作成者だけを許可する（@everyone・ロール・他の人に飛ばさない）。
    allowed = discord.AllowedMentions(users=[discord.Object(id=ticket.user_id)], roles=False, everyone=False)
    try:
        await channel.send(content=f"<@{ticket.user_id}>", embed=embed, allowed_mentions=allowed)
    except discord.Forbidden:
        await _record_skip(
            cog, ticket, "warn", "missing_permission", "チケットチャンネルへ通知を送る権限がありません。", now=current
        )
        return
    except discord.HTTPException:
        await _record_skip(cog, ticket, "warn", "send_failed", "事前通知の送信に失敗しました。", now=current)
        return
    marked = await ticket_service.mark_autoclose_warned(
        cog.bot.db,
        channel.id,
        at=current.isoformat(),
        # 通知を送っている間にメッセージが来ていたら、通知済みの印を付けない。
        expected_activity=ticket.last_activity_at or ticket.created_at,
        audit={
            "actor": _AUTOCLOSE_ACTOR,
            "actor_id": cog.bot.user.id if cog.bot.user is not None else None,
            "action": "ticket.autoclose.warned",
            "detail": {
                "ticket_id": ticket.id,
                "channel_id": ticket.channel_id,
                "user_id": ticket.user_id,
                "inactivity_hours": settings.inactivity_hours,
                "grace_hours": settings.grace_hours,
            },
        },
    )
    if marked:
        _clear_skip_audits(cog, channel.id)


async def _autoclose(
    cog: Tickets,
    candidate: ticket_service.AutocloseCandidate,
    guild: discord.Guild,
    channel: discord.TextChannel,
    current: datetime,
) -> None:
    ticket = candidate.ticket
    settings = candidate.settings
    claim_token = current.isoformat()
    # 終了処理を 1 回だけ予約する（収集中の返信・設定の無効化・手動終了があれば失敗する）。
    claimed = await ticket_service.claim_autoclose_close(
        cog.bot.db,
        channel.id,
        claim_token=claim_token,
        expected_warned_at=ticket.autoclose_warned_at,
        expected_activity=ticket.last_activity_at or ticket.created_at,
    )
    if not claimed:
        return
    try:
        messages, complete, truncated = await _collect_messages(channel)
        if not complete:
            await ticket_service.release_autoclose_claim(cog.bot.db, channel.id, claim_token=claim_token)
            await _record_skip(
                cog, ticket, "close", "transcript_failed", "会話ログを最後まで取得できませんでした。", now=current
            )
            return
        closer_id = cog.bot.user.id if cog.bot.user is not None else None
        embed = info_embed(
            "🔒 チケット終了（自動クローズ）",
            f"作成者: <@{ticket.user_id}>\nチャンネル: `{channel.name}` (`{channel.id}`)\n"
            f"理由: {settings.inactivity_hours} 時間無反応だったため自動で閉じました\n"
            f"チケット ID: `{ticket.id}`\n"
            + (f"担当者: <@{ticket.claimed_by}>" if ticket.claimed_by else "担当者: 未担当"),
        )
        if truncated:
            embed.add_field(
                name="⚠️ 会話ログの上限",
                value=f"会話が {ticket_service.MAX_TRANSCRIPT_MESSAGES} 件を超えたため、古い "
                f"{ticket_service.MAX_TRANSCRIPT_MESSAGES} 件だけを保存しました。",
                inline=False,
            )
        text = ticket_service.build_transcript(ticket, messages, channel_name=channel.name, closed_by=closer_id)
        sent, warning = await _send_transcript(
            cog.bot.db,
            cog.bot,
            guild,
            ticket,
            text,
            ticket_service.transcript_filename(ticket, channel.name),
            embed,
        )
        if not sent:
            # 会話ログを保存できるまで閉じない（手動の「チケットを閉じる」と同じ）。
            await ticket_service.release_autoclose_claim(cog.bot.db, channel.id, claim_token=claim_token)
            await _record_skip(
                cog,
                ticket,
                "close",
                "transcript_failed",
                warning or "会話ログを保存できませんでした。",
                now=current,
            )
            return
        closed = await ticket_service.finish_autoclose_close(
            cog.bot.db,
            channel.id,
            claim_token=claim_token,
            closed_by=closer_id,
            audit={
                "actor": _AUTOCLOSE_ACTOR,
                "actor_id": closer_id,
                "action": "ticket.autoclose.closed",
                "detail": {
                    "ticket_id": ticket.id,
                    "channel_id": ticket.channel_id,
                    "user_id": ticket.user_id,
                    "inactivity_hours": settings.inactivity_hours,
                    "grace_hours": settings.grace_hours,
                    "messages": len(messages),
                },
            },
        )
        if closed is None:
            # 収集中に活動・設定の無効化・手動操作があった: 閉じない（予約も解放する）。
            await ticket_service.release_autoclose_claim(cog.bot.db, channel.id, claim_token=claim_token)
            return
    except Exception:
        # 予期しない例外でも予約を残さない（次の周期で再試行できるように）。
        try:
            await ticket_service.release_autoclose_claim(cog.bot.db, channel.id, claim_token=claim_token)
        except Exception:
            logger.exception("自動クローズの予約を解除できませんでした: %s", channel.id)
        raise
    # ここではもう閉じている（pending_delete）。チャンネル削除に失敗しても会話ログは再送しない。
    try:
        await channel.delete(reason=f"チケット自動終了（{settings.inactivity_hours}時間無反応）")
    except discord.HTTPException:
        logger.warning("自動クローズ後のチャンネル削除に失敗しました: %s", channel.id)
        await _record_skip(
            cog,
            ticket,
            "delete",
            "delete_failed",
            "会話ログは保存し、チケットは閉じましたが、チャンネルを削除できませんでした。",
            now=current,
        )
        return
    await ticket_service.finish_autoclose_delete(cog.bot.db, channel.id)
    _clear_skip_audits(cog, channel.id)
    cog._ticket_channel_ids.discard(ticket.channel_id)


async def _record_skip(
    cog: Tickets,
    ticket: ticket_service.Ticket,
    stage: str,
    reason: str,
    message: str | None = None,
    *,
    now: datetime | None = None,
) -> None:
    """スキップの理由を監査ログに残し、次の確認まで待たせる（同じ対象・理由は 1 回だけ）。"""
    current = now or datetime.now(UTC)
    retry_until = current + timedelta(minutes=ticket_service.AUTOCLOSE_SKIP_RETRY_MINUTES)
    try:
        await ticket_service.defer_autoclose(cog.bot.db, ticket.channel_id, until=retry_until.isoformat())
    except Exception:
        logger.exception("自動クローズの再試行時刻を保存できませんでした: %s", ticket.channel_id)
    key = (int(ticket.channel_id), stage, reason)
    if key in cog._autoclose_skip_audited:
        return
    if len(cog._autoclose_skip_audited) >= _SKIP_AUDIT_LIMIT:
        cog._autoclose_skip_audited.clear()
    cog._autoclose_skip_audited.add(key)
    try:
        await ticket_service.record_autoclose_skip(cog.bot.db, ticket, stage=stage, reason=reason, message=message)
    except Exception:
        logger.exception("自動クローズのスキップを監査ログに記録できませんでした: %s", ticket.channel_id)
