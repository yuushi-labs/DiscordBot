"""Web ダッシュボードからの登録・再開・解除（`/sticky` と同じ手順を呼ぶ）。"""

from __future__ import annotations

import logging
from typing import Any

import discord

from services import sticky as sticky_service

from .base import StickyBase
from .messages import SendingUnresolved

logger = logging.getLogger(__name__)


class WebMixin(StickyBase):
    """Web からの操作を Discord 側の貼り直し・削除へ橋渡しする。"""

    def web_channel_problem(self, guild_id: int, channel_id: int) -> str | None:
        """Web からの登録・再開の前に、貼り直せるチャンネルかを確かめる（コマンドと同じ条件）。"""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return "Bot がこのサーバーに参加していません。"
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return "固定メッセージを置くテキストチャンネルが見つかりません。"
        return self._post_channel_problem(guild, channel)

    async def web_sync(self, guild_id: int, *, channel_id: int | None = None) -> dict[str, Any]:
        """Web で設定・登録を変えたあと、貼り直しをすぐ反映する（コマンドと同じ手順）。

        `channel_id` ありはそのチャンネルだけ（ON なら強制で貼り直す）、なしはギルド全体
        （ON なら全登録を強制で貼り直し、OFF なら進行中を待って予約を取り消す）。
        戻り値は `{"ok": bool, "reason": str | None}`。
        """
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        if channel_id is not None:
            channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                try:
                    channel = await guild.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden):
                    channel = None
            if not isinstance(channel, discord.TextChannel):
                return {"ok": False, "reason": "固定メッセージを置くテキストチャンネルが見つかりません。"}
            config = await sticky_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                # OFF のあいだは投稿しないので、送信権限を理由に保存を失敗させない。
                self.forget_guild(guild_id)
                return {"ok": True, "reason": None}
            problem = self._post_channel_problem(guild, channel)
            if problem is not None:
                return {"ok": False, "reason": problem}
            self._schedule(guild, channel, debounce=False, force=True)
            self.forget_guild(guild_id)
            return {"ok": True, "reason": None}
        async with self._config_lock(guild_id):
            try:
                # 予約の対象を読む前に、最新の設定・登録を読み直す（失敗を「対象ゼロ」と混同しない）。
                state = await self._guild_state(guild_id, fresh=True)
            except Exception:
                logger.exception("スティッキーの設定を読み直せませんでした guild=%s", guild_id)
                return {"ok": False, "reason": "設定を読み直せませんでした。少し待ってから、もう一度お試しください。"}
            if state.config.enabled:
                await self._prune_guild_missing_channels(guild)
                await self._schedule_guild_stickies(guild, force=True)
            else:
                # OFF を確定してから予約を取り消す（待つ間に ON に戻された予約を消さない）。
                await self._wait_guild_posts(guild_id)
                latest = await sticky_service.get_config(self.bot.db, guild_id)
                if not latest.enabled:
                    self._cancel_guild(guild_id)
        self.forget_guild(guild_id)
        return {"ok": True, "reason": None}

    async def web_delete(
        self,
        guild_id: int,
        channel_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None,
        expected_created_at: str | None = None,
    ) -> dict[str, Any]:
        """Web からの登録解除。Discord に貼ってある投稿も消す（`/sticky remove` と同じ処理）。"""
        try:
            removed = await self.delete_sticky(
                guild_id,
                channel_id,
                actor_id=actor_id,
                actor_name=actor_name,
                expected_created_at=expected_created_at,
            )
        except SendingUnresolved:
            return {
                "ok": False,
                "reason": "送信の結果を確認できないため解除できません。少し待ってから、もう一度お試しください。",
            }
        except (discord.Forbidden, discord.HTTPException):
            return {
                "ok": False,
                "reason": "Discord の固定メッセージを削除できませんでした（Bot の「メッセージの管理」権限を確認してください）。",
            }
        if removed is None:
            return {"ok": False, "reason": "そのチャンネルの固定メッセージは登録されていません。"}
        return {"ok": True, "reason": None}
