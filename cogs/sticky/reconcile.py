"""送信途中の印（`pending_since`）の照合と、消えたチャンネルの登録解除。"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import discord

from services import sticky as sticky_service
from services.timeutil import parse_datetime

from .base import StickyBase
from .constants import RECONCILE_CLOCK_SKEW_SECONDS, RECONCILE_HISTORY_LIMIT
from .messages import message_matches

logger = logging.getLogger(__name__)


class ReconcileMixin(StickyBase):
    """起動時の照合（二重投稿の防止）と、消えたチャンネルの後始末。"""

    async def _prune_missing_channels(self) -> None:
        """起動時に、存在しないチャンネルの登録を解除する（削除イベントを取りこぼした分）。"""
        for guild in list(self.bot.guilds):
            await self._prune_guild_missing_channels(guild)

    async def _prune_guild_missing_channels(self, guild: discord.Guild) -> None:
        """そのギルドの、消えたチャンネルの登録を解除する。"""
        try:
            state = await self._guild_state(guild.id, fresh=True)
        except Exception:
            logger.exception("スティッキーの設定を読めませんでした guild=%s", guild.id)
            return
        for channel_id in list(state.stickies):
            if guild.get_channel(channel_id) is not None:
                continue
            try:
                # キャッシュに無いだけなら、ここで見つかる。
                await guild.fetch_channel(channel_id)
            except discord.NotFound:
                await self._drop_missing_channel(guild, channel_id)
            except Exception:
                logger.warning(
                    "スティッキーのチャンネルを確認できませんでした guild=%s channel=%s", guild.id, channel_id
                )

    async def _reconcile_sending(self) -> None:
        try:
            pending = await sticky_service.pending_channels(self.bot.db)
        except Exception:
            logger.exception("送信途中のスティッキーを読めませんでした")
            return
        for guild_id, channel_id in pending:
            await self._reconcile_channel(guild_id, channel_id)

    async def _reconcile_channel(
        self, guild_id: int, channel_id: int, *, sticky: sticky_service.StickyMessage | None = None
    ) -> bool:
        """送信中の印の照合（チャンネルロックを取る版）。"""
        # 送信中の貼り直しと重ならないように、送信と同じチャンネルロックの中で照合する。
        async with self._lock_for(channel_id):
            return await self._reconcile_channel_locked(guild_id, channel_id, sticky=sticky)

    async def _reconcile_channel_locked(
        self, guild_id: int, channel_id: int, *, sticky: sticky_service.StickyMessage | None = None
    ) -> bool:
        """送信途中の印（`pending_since`）を、チャンネルの投稿と照合する。

        戻り値は「このチャンネルで貼り直してよいか」。照合できたら True（印を引き継ぐか
        消す）。履歴を取れない・遡りきれないときは **印を残して False** を返し、貼り直しを
        止める（二重に貼るより、次に照合できるまで待つほうが安全）。
        """
        if sticky is None:
            try:
                sticky = await sticky_service.get_sticky(self.bot.db, guild_id, channel_id)
            except Exception:
                logger.exception("スティッキーを読めませんでした guild=%s channel=%s", guild_id, channel_id)
                return False
        if sticky is None:
            # 登録が無い（印を保持する行も無い）。
            self._reconcile_notes.pop(channel_id, None)
            return True
        if sticky.pending_since is None:
            self._reconcile_notes.pop(channel_id, None)
            return True
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            # キャッシュに無いだけかもしれない。投稿が残っている可能性を消せないので印は残す。
            logger.warning(
                "送信途中のスティッキーを照合できません（サーバーが見つかりません。印を残します）guild=%s channel=%s",
                guild_id,
                channel_id,
            )
            self._reconcile_notes[channel_id] = "サーバーが見つかりません"
            return False
        channel: Any = guild.get_channel(channel_id)
        if channel is None:
            # キャッシュに無いだけかもしれないので、取り直してから判断する。
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.NotFound:
                await sticky_service.clear_sending(self.bot.db, guild_id, channel_id)
                return True
            except Exception:
                logger.warning(
                    "送信途中のスティッキーのチャンネルを取得できませんでした guild=%s channel=%s", guild_id, channel_id
                )
                self._reconcile_notes[channel_id] = "チャンネルを取得できません"
                return False
        # 履歴を読む権限が無いと、履歴は空で返る。「投稿が無い」と取り違えないよう先に確かめる。
        member = guild.me
        if member is not None and not channel.permissions_for(member).read_message_history:
            logger.warning(
                "送信途中のスティッキーを照合できません（履歴の閲覧権限がありません。印を残します）guild=%s channel=%s",
                guild_id,
                channel_id,
            )
            self._reconcile_notes[channel_id] = "メッセージ履歴を読む権限がありません"
            return False
        since = parse_datetime(sticky.pending_since)
        cutoff = since - timedelta(seconds=RECONCILE_CLOCK_SKEW_SECONDS) if since is not None else None
        # 照合するのは「そのとき送った本文」（送信後に /sticky set で変わっていても見失わない）。
        expected = (sticky.pending_content or sticky.content).strip()
        candidates: list[Any] = []
        examined = 0
        truncated = False
        # 上限より 1 件多く取って、切り詰められた（見きれない）ことを検出できるようにする。
        history_kwargs: dict[str, Any] = {"limit": RECONCILE_HISTORY_LIMIT + 1}
        if since is not None:
            history_kwargs["after"] = cutoff
        try:
            async for message in channel.history(**history_kwargs):
                examined += 1
                if examined > RECONCILE_HISTORY_LIMIT:
                    truncated = True
                    break
                created_at = getattr(message, "created_at", None)
                if cutoff is not None and created_at is not None and created_at < cutoff:
                    # 印より前に投稿されたものまで遡った（これより古いものは対象外）。
                    break
                if message.author.id != getattr(self.bot.user, "id", None):
                    continue
                if not message_matches(message, expected):
                    continue
                candidates.append(message)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "送信途中のスティッキーを照合できませんでした（印を残します）guild=%s channel=%s", guild_id, channel_id
            )
            self._reconcile_notes[channel_id] = "メッセージ履歴を取得できません"
            return False
        except Exception:
            logger.exception(
                "送信途中のスティッキーの照合に失敗しました（印を残します）guild=%s channel=%s", guild_id, channel_id
            )
            self._reconcile_notes[channel_id] = "メッセージ履歴を取得できません"
            return False
        if truncated:
            # 履歴を見きれていない。1 件だけ見つかっても、それが唯一とは限らないので引き継がない。
            logger.warning(
                "送信途中のスティッキーを探しきれませんでした（印を残します）guild=%s channel=%s",
                guild_id,
                channel_id,
            )
            self._reconcile_notes[channel_id] = "履歴が 200 件を超えているため、送信した投稿を特定できませんでした"
            return False
        # 同じ本文の投稿が 1 件だけなら、それを引き継ぐ。複数あるときは、どれが送信した
        # ものか履歴から区別できないので、取り違えて別の投稿を消さないよう印を残して
        # 管理者の確認に回す（`/sticky remove force: true` で片付けられる）。
        if len(candidates) > 1:
            logger.warning(
                "送信途中のスティッキーと本文が同じ投稿が複数あるため、引き継ぎません（印を残します）"
                " guild=%s channel=%s count=%s",
                guild_id,
                channel_id,
                len(candidates),
            )
            self._reconcile_notes[channel_id] = "同じ本文の投稿が複数あり、どれが送ったものか決められません"
            return False
        adopted = candidates[0] if candidates else None
        if adopted is None:
            # 印より後の投稿に見つからなかった＝送信は届いていない。印だけ消す。
            await sticky_service.clear_sending(self.bot.db, guild_id, channel_id)
            self._reconcile_notes.pop(channel_id, None)
            return True
        ok = await sticky_service.adopt_message(
            self.bot.db,
            guild_id,
            channel_id,
            message_id=adopted.id,
            posted_at=adopted.created_at,
            expected_last_message_id=sticky.last_message_id,
            expected_created_at=sticky.created_at,
        )
        self.forget_guild(guild_id)
        if not ok:
            # 登録が作り直された・別経路が先に記録した。取り違えないよう印は残して止める。
            logger.warning(
                "送信途中のスティッキーの投稿を引き継げませんでした（印を残します）guild=%s channel=%s message=%s",
                guild_id,
                channel_id,
                adopted.id,
            )
            return False
        logger.warning(
            "送信途中だったスティッキーの投稿を引き継ぎました guild=%s channel=%s message=%s",
            guild_id,
            channel_id,
            adopted.id,
        )
        self._reconcile_notes.pop(channel_id, None)
        return True
