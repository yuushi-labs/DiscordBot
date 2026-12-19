"""管理操作の監査記録と、スティッキーの削除（貼ってある投稿も消す）。"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

import discord

from services import logging as audit_service
from services import sticky as sticky_service

from .base import StickyBase
from .formatting import _mention_channel
from .messages import SendingUnresolved

logger = logging.getLogger(__name__)


class AdminActionMixin(StickyBase):
    """登録・削除・一時停止の監査記録と、削除の本体（`/sticky remove`・Web 共通）。"""

    async def record_admin_action(
        self,
        guild_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None,
        summary: str,
        target_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """設定以外の管理操作（登録・削除・一時停止）を記録する。"""
        if actor_id is not None:
            # 自動の操作（actor_id が None）で最終変更者を NULL に上書きしない。
            try:
                await sticky_service.touch_config(self.bot.db, guild_id, updated_by=actor_id)
            except Exception:
                logger.exception("スティッキーの管理操作の更新者を記録できませんでした guild=%s", guild_id)
        self.forget_guild(guild_id)
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="sticky_admin_action",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=target_id,
                    detail={"summary": summary, **(detail or {})},
                ),
            )
        except Exception:
            logger.exception("スティッキーの管理操作を監査記録に残せませんでした guild=%s", guild_id)

    async def delete_sticky(
        self,
        guild_id: int,
        channel_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None = None,
        expected_created_at: str | None = None,
        allow_unresolved: bool = False,
    ) -> bool | None:
        """登録を消し、貼ってあったメッセージも消す。

        貼ってあるメッセージの削除を先に確かめてから登録を消す（削除に失敗したときに
        投稿 ID を失わない）。削除できなかった場合は例外（`Forbidden` / `HTTPException`）
        を送出し、登録は残す。登録が無い・確認した登録と違う場合は None。

        `allow_unresolved=True` は、送信途中の投稿を照合できないときでも管理者の指示で
        印ごと消す（残った投稿は手動で確認・削除してもらう）。
        """
        # 進行中の貼り直し（削除→送信）と直列化する。
        async with self._lock_for(channel_id):
            sticky = await sticky_service.get_sticky(self.bot.db, guild_id, channel_id)
            if sticky is None:
                return None
            if expected_created_at is not None and sticky.created_at != expected_created_at:
                # 確認した登録ではない（作り直された）ので、予約にも触らない。
                return None
            if sticky.pending_since is not None:
                # 送信途中の投稿が残っているかもしれない。照合できるまで削除しない
                # （投稿 ID を知らないまま登録を消すと、孤児の投稿が残る）。
                if not allow_unresolved and not await self._reconcile_channel_locked(
                    guild_id, channel_id, sticky=sticky
                ):
                    # 印はそのまま残す（登録を消すときに一緒に消える。途中で失敗しても
                    # 印が残り、次の貼り直しで二重にならない）。
                    note = self._reconcile_notes.get(channel_id, "送信の結果を確認できませんでした")
                    raise SendingUnresolved(note)
                if allow_unresolved:
                    logger.warning(
                        "送信途中の印を残したまま、管理者の指示で削除します guild=%s channel=%s",
                        guild_id,
                        channel_id,
                    )
                sticky = await sticky_service.get_sticky(self.bot.db, guild_id, channel_id)
                if sticky is None:
                    return None
            task = self._tasks.pop(channel_id, None)
            self._task_guilds.pop(channel_id, None)
            if task is not None and not task.done():
                task.cancel()
            if sticky.last_message_id is not None:
                guild = self.bot.get_guild(guild_id)
                channel: Any = guild.get_channel(channel_id) if guild is not None else None
                if channel is None and guild is not None:
                    # キャッシュに無いだけかもしれない。REST で取り直す。
                    try:
                        channel = await guild.fetch_channel(channel_id)
                    except discord.NotFound:
                        channel = None
                # 取り直せないときも、ID だけでメッセージを消せる口を使う
                # （キャッシュに無いことを理由に投稿 ID を失わない）。
                messageable = channel if channel is not None else self.bot.get_partial_messageable(channel_id)
                with contextlib.suppress(discord.NotFound):
                    await messageable.get_partial_message(sticky.last_message_id).delete()
                # Forbidden / HTTPException は呼び出し側で扱う（登録は残す）。
            removed = await sticky_service.remove_sticky(
                self.bot.db, guild_id, channel_id, expected_created_at=sticky.created_at
            )
        self.forget_guild(guild_id)
        if removed is None:
            return None
        await self.record_admin_action(
            guild_id,
            actor_id=actor_id,
            actor_name=actor_name,
            summary=f"{_mention_channel(channel_id)} のスティッキーを削除しました。",
            target_id=channel_id,
            detail={"channels": [f"<#{channel_id}>"]},
        )
        return True
