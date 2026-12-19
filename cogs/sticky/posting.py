"""メッセージ受信からデバウンス・再投稿までの流れ（ロック・タスク管理・自動停止）。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from functools import partial
from typing import Any

import discord
from discord.ext import commands

from services import sticky as sticky_service

from .base import StickyBase
from .constants import MAX_WAIT_CHUNK_SECONDS
from .formatting import _mention_channel
from .messages import sticky_body_text, sticky_embed

logger = logging.getLogger(__name__)


class PostingMixin(StickyBase):
    """新着の受信・デバウンス・貼り直しと、投稿できないチャンネルの自動停止。"""

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        channel_id = getattr(message.channel, "id", None)
        if channel_id is None:
            return
        try:
            state = await self._guild_state(message.guild.id)
        except Exception:
            logger.exception("スティッキーの設定を読めませんでした（guild=%s）", message.guild.id)
            return
        if not state.config.enabled:
            return
        sticky = state.stickies.get(channel_id)
        if sticky is None:
            return
        if not sticky_service.should_track(
            state.config,
            sticky,
            is_bot=bool(getattr(message.author, "bot", False)),
            is_webhook=bool(message.webhook_id),
            is_system=bool(message.is_system()),
            message_id=message.id,
        ):
            return
        self._schedule(message.guild, message.channel)

    def _schedule(
        self,
        guild: discord.Guild,
        channel: Any,
        *,
        debounce: bool = True,
        force: bool = False,
    ) -> None:
        """そのチャンネルの再投稿を予約する（前の予約は取り消す）。

        `force=True` は本文を更新した直後など、最新メッセージが自分でも貼り直したいとき。
        """
        channel_id = channel.id
        if force:
            self._force_channels.add(channel_id)
        previous = self._tasks.pop(channel_id, None)
        if previous is not None and not previous.done():
            previous.cancel()
        task = asyncio.create_task(self._debounce_and_post(guild, channel, debounce=debounce))
        self._tasks[channel_id] = task
        self._task_guilds[channel_id] = guild.id
        task.add_done_callback(partial(self._forget_task, channel_id))

    async def _wait_guild_posts(self, guild_id: int) -> None:
        """そのギルドで送信中の貼り直しが終わるまで待つ（OFF の確定を送信と直列化する）。"""
        pending = [task for task, task_guild in list(self._inflight.items()) if task_guild == guild_id]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _forget_task(self, channel_id: int, task: asyncio.Task[None]) -> None:
        if self._tasks.get(channel_id) is task:
            self._tasks.pop(channel_id, None)
            self._task_guilds.pop(channel_id, None)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.error("スティッキーの再投稿タスクが失敗しました channel=%s", channel_id, exc_info=error)
        # 予約が残っていないチャンネルのロックは捨てる（チャンネル数の分だけ溜まらないように）。
        if channel_id not in self._tasks:
            lock = self._locks.get(channel_id)
            if lock is not None and not lock.locked():
                self._locks.pop(channel_id, None)

    def _cancel_guild(self, guild_id: int) -> int:
        """そのギルドの保留中タスクを取り消す（無効化・削除のとき）。"""
        canceled = 0
        for channel_id, task_guild in list(self._task_guilds.items()):
            if task_guild != guild_id:
                continue
            task = self._tasks.pop(channel_id, None)
            self._task_guilds.pop(channel_id, None)
            if task is not None and not task.done():
                task.cancel()
                canceled += 1
        return canceled

    def _lock_for(self, channel_id: int) -> asyncio.Lock:
        lock = self._locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[channel_id] = lock
        return lock

    def _config_lock(self, guild_id: int) -> asyncio.Lock:
        """ギルド単位の設定変更ロック（ON/OFF と予約・取消を直列化する）。"""
        lock = self._config_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._config_locks[guild_id] = lock
        return lock

    async def _debounce_and_post(
        self,
        guild: discord.Guild,
        channel: Any,
        *,
        debounce: bool = True,
    ) -> None:
        try:
            # デバウンス待ちの前に毎回 DB を読み直さない（新着のたびに読むと、すぐ取り消される
            # タスクのために 2 クエリずつ消費する）。待ったあとの判断は下のループで読み直す。
            state = await self._guild_state(guild.id)
            if not state.config.enabled:
                return
            sticky = state.active(channel.id)
            if sticky is None:
                return
            if debounce:
                await asyncio.sleep(state.config.debounce_seconds)
            # 再投稿間隔の下限まで待つ（待っている間に新着が来たら、このタスクは取り消され
            # 新しいタスクが残り時間から待ち直す）。間隔の残りが長くても、設定や停止状態を
            # 確認しながら残り時間がなくなるまで待つ（1 通だけで下部に戻らなくならないように）。
            waited = 0.0
            limit = sticky_service.MAX_REPOST_INTERVAL_SECONDS + sticky_service.MAX_DEBOUNCE_SECONDS
            while True:
                state = await self._guild_state(guild.id, fresh=True)
                if not state.config.enabled:
                    return
                sticky = state.active(channel.id)
                if sticky is None:
                    return
                wait = sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds)
                if wait > 0:
                    if waited >= limit:
                        logger.info(
                            "最短間隔を待ちきれないため、次の新着で貼り直します guild=%s channel=%s",
                            guild.id,
                            channel.id,
                        )
                        return
                    chunk = min(wait, MAX_WAIT_CHUNK_SECONDS)
                    await asyncio.sleep(chunk)
                    waited += chunk
                    continue
                async with self._lock_for(channel.id):
                    # ロック待ちの間に別の送信が済んで間隔が延びた・状態が変わった可能性がある。
                    state = await self._guild_state(guild.id, fresh=True)
                    if not state.config.enabled:
                        return
                    sticky = state.active(channel.id)
                    if sticky is None:
                        return
                    if (
                        sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds)
                        > 0
                    ):
                        # ロックを離して待ち直す（強制予約を捨てない）。
                        continue
                    force = channel.id in self._force_channels
                    # 送信中の 1 件は取り消しで中断しない（削除したのに記録できない、を防ぐ）。
                    post_task = asyncio.create_task(self._post(guild, channel, force=force))
                    self._inflight[post_task] = guild.id
                    post_task.add_done_callback(lambda finished: self._inflight.pop(finished, None))
                    try:
                        await asyncio.shield(post_task)
                    except asyncio.CancelledError:
                        with contextlib.suppress(BaseException):
                            await post_task
                        raise
                    if post_task.result() is None:
                        # 見送りの理由が「最短間隔」なら、強制予約を残して待ち直す
                        # （待っている間に間隔が延びた・設定が変わった場合）。
                        state = await self._guild_state(guild.id, fresh=True)
                        pending = state.active(channel.id) if state.config.enabled else None
                        if pending is not None and (
                            sticky_service.next_wait_seconds(
                                pending, min_interval_seconds=state.config.min_interval_seconds
                            )
                            > 0
                        ):
                            continue
                    # 投稿した・対象が無くなった・権限で止めたので、強制の意図は消費する。
                    self._force_channels.discard(channel.id)
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("スティッキーの再投稿に失敗しました guild=%s channel=%s", guild.id, channel.id)

    async def _auto_pause(self, guild: discord.Guild, channel_id: int, *, reason: str) -> None:
        """貼り直せないチャンネルを自動で一時停止する（新着のたびに失敗し続けない）。

        予約中のタスクは次に状態を読み直した時点で止まるため、ここでは取り消さない
        （実行中の自分自身を取り消してしまうのを避ける）。ログと監査記録を残す。
        """
        try:
            changed = await sticky_service.set_paused(self.bot.db, guild.id, channel_id, paused=True, reason=reason)
        except Exception:
            logger.exception("スティッキーを自動で一時停止できませんでした guild=%s channel=%s", guild.id, channel_id)
            return
        self.forget_guild(guild.id)
        if not changed:
            return
        logger.warning(
            "スティッキーを自動で一時停止しました guild=%s channel=%s reason=%s", guild.id, channel_id, reason
        )
        await self.record_admin_action(
            guild.id,
            actor_id=None,
            actor_name="システム",
            summary=f"{_mention_channel(channel_id)} のスティッキーを自動で一時停止しました（{reason}）。",
            target_id=channel_id,
            detail={"channels": [f"<#{channel_id}>"]},
        )

    async def _drop_missing_channel(self, guild: discord.Guild, channel_id: int) -> None:
        """チャンネルが存在しないとき、そのスティッキーの登録を解除する。"""
        if guild.get_channel(channel_id) is not None:
            # チャンネルは残っている（一時的な失敗）。次の新着で再開する。
            logger.info("スティッキーの投稿先が見つかりませんでした guild=%s channel=%s", guild.id, channel_id)
            return
        try:
            removed = await sticky_service.remove_sticky(self.bot.db, guild.id, channel_id)
        except Exception:
            logger.exception(
                "チャンネル消失に伴うスティッキーの解除に失敗しました guild=%s channel=%s", guild.id, channel_id
            )
            return
        self.forget_guild(guild.id)
        if removed is None:
            return
        logger.warning("チャンネルが存在しないためスティッキーを解除しました guild=%s channel=%s", guild.id, channel_id)
        await self.record_admin_action(
            guild.id,
            actor_id=None,
            actor_name="システム",
            summary=f"{_mention_channel(channel_id)} のスティッキーを、チャンネルが見つからないため解除しました。",
            target_id=channel_id,
            detail={"channels": [f"<#{channel_id}>"]},
        )

    async def _post(
        self, guild: discord.Guild, channel: discord.TextChannel, *, force: bool = False
    ) -> discord.Message | None:
        """現在のスティッキーを貼り直す（古い 1 件を消してから送る）。

        呼び出し側はチャンネルごとのロックを取っていること。`force=True` は本文を更新した
        直後など、最新メッセージが自分でも貼り直すとき（通常の新着では最新 ID を尊重する）。
        """
        state = await self._guild_state(guild.id, fresh=True)
        if not state.config.enabled:
            return None
        sticky = state.active(channel.id)
        if sticky is None:
            return None
        if sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds) > 0:
            # 直前に投稿したばかり。次の新着で再開する（ここで待つとタスクが長く残る）。
            return None
        if sticky.pending_since is not None:
            # 前回の送信が記録まで届いていない。照合できるまで貼り直さない（二重を防ぐ）。
            # 呼び出し側がチャンネルロックを持っているので、ロック内の版を使う。
            if not await self._reconcile_channel_locked(guild.id, channel.id, sticky=sticky):
                logger.warning(
                    "送信途中のスティッキーを照合できないため、貼り直しを見送ります guild=%s channel=%s",
                    guild.id,
                    channel.id,
                )
                return None
            state = await self._guild_state(guild.id, fresh=True)
            if not state.config.enabled:
                return None
            sticky = state.active(channel.id)
            if sticky is None:
                return None
            if sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds) > 0:
                # 引き継いだ投稿がさっきのもの。最短間隔を空けてから貼り直す（呼び出し側が待つ）。
                return None
        if not force and sticky_service.is_already_last(sticky, latest_message_id=channel.last_message_id):
            return None
        member = guild.me
        if member is None:
            logger.warning("スティッキーを投稿できません（Bot のメンバー情報がありません）guild=%s", guild.id)
            return None
        # 登録・再開と同じ権限検査を投稿前にも行い、足りなければ自動停止する。
        problem = self._post_channel_problem(guild, channel)
        if problem is not None:
            await self._auto_pause(
                guild,
                channel.id,
                reason=f"{problem}（自動停止しました。権限を戻してから `/sticky resume` で再開してください。）",
            )
            return None

        old_id = sticky.last_message_id
        # 記録の compare-and-set に使う「読んだ時点の値」。外部で消えていたら None に戻す。
        expected_id = old_id
        if old_id is not None:
            try:
                await channel.get_partial_message(old_id).delete()
            except discord.NotFound:
                # 外部で消えている。記録を消してから貼り直す。
                await sticky_service.clear_last_message(
                    self.bot.db, guild.id, channel.id, expected_last_message_id=old_id
                )
                expected_id = None
            except discord.Forbidden:
                # 削除できないまま貼ると重複するので、投稿せずに自動で止める。
                await self._auto_pause(
                    guild,
                    channel.id,
                    reason=(
                        "古いスティッキーを削除する権限（メッセージの管理）がないため自動停止しました。"
                        "権限を戻してから `/sticky resume` で再開してください。"
                    ),
                )
                return None
            except discord.HTTPException:
                logger.warning("古いスティッキーの削除に失敗しました guild=%s channel=%s", guild.id, channel.id)
                return None

        # 送信の直前に「送信中」を記録する。送信の途中でプロセスが止まっても、
        # 再起動後にチャンネルの直近メッセージと照合して投稿 ID を引き継げるようにする。
        body = sticky_body_text(sticky.content)
        if not await sticky_service.begin_send(
            self.bot.db,
            guild.id,
            channel.id,
            content=body,
            expected_created_at=sticky.created_at,
        ):
            return None
        try:
            message = await channel.send(
                embed=sticky_embed(sticky.content),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.NotFound:
            # チャンネル自体が消えているなら登録も解除する（孤児を残さない）。
            await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            await self._drop_missing_channel(guild, channel.id)
            return None
        except discord.Forbidden:
            await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            await self._auto_pause(
                guild,
                channel.id,
                reason="スティッキーを送信する権限がないため自動停止しました。権限を戻してから `/sticky resume` で再開してください。",
            )
            return None
        except discord.HTTPException:
            # 5xx などは「届いたか分からない」。印を残して、次に照合してから貼り直す
            # （消してしまうと、届いていた 1 件を見失って二重になる）。
            logger.warning(
                "スティッキーの投稿の結果が分かりません（印を残します）guild=%s channel=%s", guild.id, channel.id
            )
            return None

        try:
            recorded = await sticky_service.record_post(
                self.bot.db,
                guild.id,
                channel.id,
                message_id=message.id,
                expected_last_message_id=expected_id,
                expected_created_at=sticky.created_at,
            )
        except Exception:
            # 記録できなかった（DB エラー等）。古い 1 件はもう消しているので、残すと
            # 次回の貼り直しで二重になる。自分が貼った 1 件を取り消す。
            logger.exception("スティッキーの投稿を記録できませんでした guild=%s channel=%s", guild.id, channel.id)
            if await self._discard_message(guild, channel, message):
                # 貼った 1 件を消せたので、送信の印も残さない（次回の照合で詰まらない）。
                await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            return None
        self.forget_guild(guild.id)
        if not recorded:
            # 別の経路が先に投稿した・一時停止・削除・作り直された。自分が貼った 1 件は消す。
            logger.info("スティッキーの記録が更新されなかったため、貼った 1 件を消します channel=%s", channel.id)
            if await self._discard_message(guild, channel, message):
                await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            return None
        return message

    async def _discard_message(
        self, guild: discord.Guild, channel: discord.abc.GuildChannel, message: discord.Message
    ) -> bool:
        """記録できなかった 1 件を消す（残すとスティッキーが二重になる）。

        消せなかった場合は、そのメッセージ ID を理由に残して自動停止し、次の新着で
        別のスティッキーが貼られて二重になるのを防ぐ（一覧の理由から ID を確認できる）。
        """
        try:
            await message.delete()
        except discord.NotFound:
            return True
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "仮に貼ったスティッキーを消せませんでした guild=%s channel=%s message=%s",
                guild.id,
                channel.id,
                message.id,
            )
            await self._auto_pause(
                guild,
                channel.id,
                reason=(
                    f"記録できなかったメッセージ（ID {message.id}）を削除できないため自動停止しました。"
                    "チャンネルを確認して手動で削除し、`/sticky resume` で再開してください。"
                ),
            )
            return False
        return True

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """チャンネルが消えたら登録も消す（孤児の行とタスクを残さない）。"""
        if channel.guild is None:
            return
        task = self._tasks.pop(channel.id, None)
        self._task_guilds.pop(channel.id, None)
        if task is not None and not task.done():
            task.cancel()
        try:
            removed = await sticky_service.remove_sticky(self.bot.db, channel.guild.id, channel.id)
        except Exception:
            logger.exception("チャンネル削除に伴うスティッキーの後始末に失敗しました channel=%s", channel.id)
            return
        if removed is not None:
            self.forget_guild(channel.guild.id)
            logger.warning(
                "チャンネル削除に伴いスティッキーを削除しました guild=%s channel=%s", channel.guild.id, channel.id
            )
            await self.record_admin_action(
                channel.guild.id,
                actor_id=None,
                actor_name="システム",
                summary=f"{_mention_channel(channel.id)} のスティッキーを、チャンネル削除に伴い削除しました。",
                target_id=channel.id,
                detail={"channels": [f"<#{channel.id}>"]},
            )

    def _post_channel_problem(self, guild: discord.Guild, channel: discord.TextChannel) -> str | None:
        member = guild.me
        if member is None:
            return "Bot のメンバー情報を取得できません。少し待ってからやり直してください。"
        permissions = channel.permissions_for(member)
        if not permissions.send_messages:
            return f"{channel.mention} にメッセージを送る権限がありません。"
        if not permissions.embed_links:
            # スティッキーは Embed で投稿するため、この権限が無いと送信が拒否される。
            # 古い 1 件を消したあとに失敗すると見失うので、先に確認して止める。
            return (
                f"{channel.mention} で `リンクの埋め込み` 権限がありません。"
                "スティッキーは Embed で表示するため、権限を付けてから登録してください。"
            )
        if not permissions.manage_messages:
            return (
                f"{channel.mention} で `メッセージの管理` 権限がありません。"
                "古いスティッキーを消せず重複するため、権限を付けてから登録してください。"
            )
        return None

    async def _schedule_guild_stickies(self, guild: discord.Guild, *, force: bool = False) -> int:
        """ギルドの有効なスティッキーをすぐに貼り直す（ON・再開のとき）。

        `force=True` は最新メッセージが自分でも貼り直す（OFF 中に変えた本文を反映する）。
        """
        try:
            state = await self._guild_state(guild.id, fresh=True)
        except Exception:
            logger.exception("スティッキーの設定を読めませんでした guild=%s", guild.id)
            return 0
        if not state.config.enabled:
            return 0
        scheduled = 0
        for channel_id, sticky in state.stickies.items():
            if sticky.paused:
                continue
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            self._schedule(guild, channel, debounce=False, force=force)
            scheduled += 1
        return scheduled
