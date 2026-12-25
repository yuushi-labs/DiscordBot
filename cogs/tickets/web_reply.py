"""Web ダッシュボードからのチケット返信（Staff 代理送信）の Cog 側処理。

Web 側のルート（`web/routes/tickets.py`）は discord のオブジェクトを持たないため、
`bot_bridge.run_action("ticket.web_reply", ...)` でこの Cog を呼び、送信の直前に
すべて再検証する（fail-closed）。

- ギルド単位の opt-in（`ticket_web_reply_settings.enabled`、既定 OFF）が ON のときだけ送る。
- 送信の直前に DB のチケット状態（オープン・`closing` でない）を確かめ直す。
- チャンネルはキャッシュを使わず `guild.fetch_channel()` で取り直し、存在・種別・Bot の送信権限
  （`view_channel` と `send_messages`）を確認してから送る。
- 本文は `AllowedMentions.none()` で送り、メンションは飛ばさない。送信者はスタッフ表示名で明示する。
- 同じ人の連続送信はレート制限（3 秒の間隔・1 分 5 件まで）で止める。
- 送信できたら最終活動時刻を更新する（自動クローズの事前通知・進行中のクローズを取り消す）。
"""

from __future__ import annotations

import logging
import time
from typing import Any

import discord

from services import tickets as ticket_service

from .base import TicketsMixinBase

logger = logging.getLogger(__name__)


def check_web_reply_rate(history: dict[str, list[float]], key: str, *, now: float | None = None) -> str | None:
    """同じ人の連続返信を制限する（問題があれば理由、記録できたら `None`）。

    `history` は Cog が持つ送信時刻の一覧（キーは送信者の ID など）。成功・失敗を問わず試行を記録する。
    """
    current = time.monotonic() if now is None else float(now)
    entries = [
        float(stamp)
        for stamp in history.get(key, [])
        if current - float(stamp) < ticket_service.WEB_REPLY_WINDOW_SECONDS
    ]
    if entries and current - entries[-1] < ticket_service.WEB_REPLY_MIN_INTERVAL_SECONDS:
        return "返信が続いています。少し待ってから、もう一度送信してください。"
    if len(entries) >= ticket_service.WEB_REPLY_MAX_PER_WINDOW:
        return "短時間に返信が続いています。少し待ってから、もう一度送信してください。"
    entries.append(current)
    history[key] = entries
    if len(history) > 1024:
        for old_key in [
            old
            for old, stamps in history.items()
            if not stamps or current - stamps[-1] >= ticket_service.WEB_REPLY_WINDOW_SECONDS
        ]:
            history.pop(old_key, None)
    return None


class TicketWebReplyMixin(TicketsMixinBase):
    async def web_reply(
        self,
        guild_id: int,
        ticket_id: int,
        *,
        body: object,
        actor_id: object = None,
        actor_name: object = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Web ダッシュボードのスタッフ返信をチケットチャンネルへ送る。

        戻り値は `{"ok": True, "ticket_id", "channel_id", "message_id", "length"}` か
        `{"ok": False, "reason"}`。失敗の理由は画面にそのまま出せる日本語にする。
        """
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        try:
            settings = await ticket_service.get_web_reply_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("Web 返信の設定を読み込めませんでした guild=%s", guild.id)
            return {"ok": False, "reason": "設定を確認できませんでした。時間をおいて再度お試しください。"}
        if not settings.enabled:
            return {
                "ok": False,
                "reason": "Web からの返信は無効になっています。先にチケット画面で「Web からの返信」を有効にしてください。",
            }
        try:
            clean_body = ticket_service.clean_web_reply_body(body)
        except ValueError as error:
            return {"ok": False, "reason": str(error)}
        if int(ticket_id) <= 0:
            return {"ok": False, "reason": "チケットが見つかりません。"}
        ticket = await ticket_service.get_ticket_by_id(self.bot.db, int(ticket_id))
        if ticket is None or ticket.guild_id != guild.id:
            return {"ok": False, "reason": "チケットが見つかりません。"}
        if ticket.status != "open" or ticket.autoclose_state == "closing":
            return {"ok": False, "reason": "このチケットはすでに閉じています（または終了処理中です）。"}
        actor_key = str(actor_id or ticket_service.clean_staff_name(actor_name) or "unknown")
        rate_problem = check_web_reply_rate(self._web_reply_history, actor_key, now=now)
        if rate_problem is not None:
            return {"ok": False, "reason": rate_problem}

        # キャッシュは削除・権限変更が遅れることがあるため、送信の直前に Discord から取り直す。
        try:
            channel = await guild.fetch_channel(ticket.channel_id)
        except discord.NotFound:
            return {"ok": False, "reason": "チケットのチャンネルが見つかりません（削除された可能性があります）。"}
        except discord.Forbidden:
            return {"ok": False, "reason": "チケットのチャンネルを確認できません（Bot の権限を確認してください）。"}
        except discord.HTTPException:
            logger.warning("チケットチャンネルを取得できませんでした: %s", ticket.channel_id)
            return {
                "ok": False,
                "reason": "チケットのチャンネルを確認できませんでした。時間をおいて再度お試しください。",
            }
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
            return {"ok": False, "reason": "チケットのチャンネルがテキストチャンネルではありません。"}
        me = guild.me
        if me is None:
            return {"ok": False, "reason": "Bot のメンバー情報を取得できませんでした。"}
        permissions = channel.permissions_for(me)
        if not permissions.view_channel or not permissions.send_messages:
            return {"ok": False, "reason": "Bot にこのチケットチャンネルへ送信する権限がありません。"}

        # 送る直前に DB の状態をもう一度確かめる（取得中に閉じられた・削除された場合に送らない）。
        latest = await ticket_service.get_ticket_by_id(self.bot.db, ticket.id)
        if (
            latest is None
            or latest.guild_id != guild.id
            or latest.channel_id != ticket.channel_id
            or latest.status != "open"
            or latest.autoclose_state == "closing"
        ):
            return {"ok": False, "reason": "このチケットはすでに閉じています（または終了処理中です）。"}

        content = ticket_service.web_reply_content(actor_name, clean_body)
        try:
            sent = await channel.send(content=content, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            return {"ok": False, "reason": "Bot にこのチケットチャンネルへ送信する権限がありません。"}
        except discord.HTTPException:
            logger.warning("Web 返信の送信に失敗しました: channel=%s", ticket.channel_id)
            return {"ok": False, "reason": "Discord への送信に失敗しました。時間をおいて再度お試しください。"}
        try:
            await ticket_service.touch_activity(self.bot.db, ticket.channel_id)
        except Exception:
            logger.exception("Web 返信後に最終活動時刻を更新できませんでした: %s", ticket.channel_id)
        return {
            "ok": True,
            "ticket_id": ticket.id,
            "channel_id": ticket.channel_id,
            "message_id": getattr(sent, "id", None),
            "length": len(clean_body),
        }
