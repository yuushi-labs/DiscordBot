"""スターボード（`starboard`）: ⭐ を集めたメッセージを転載先チャンネルへ紹介する。

- ギルドごとの明示 opt-in（既定 OFF）。OFF・設定行なしのギルドでは、リアクションを
  受けても DB に何も書かず、何もしない。
- 転載対象は**明示許可制**（`/starboard allow` で許可したチャンネルだけ）。許可の設定時と、
  リアクションを受けたとき・転載の実行直前に毎回、対象チャンネルが **`@everyone` が
  閲覧できる公開チャンネル**かつ **非 NSFW** であることを確かめる（非公開化・NSFW 化された
  チャンネルからは絶対に転載しない）。転載先チャンネル自身は転載対象から自動で外す。
- 投稿者本人の自己スターと Bot のリアクションは数えない（`services/starboard.py`）。
- 転載は 1 メッセージにつき 1 件。メッセージ単位のロックと、DB の「確保 → 送信 → 記録」
  の条件付き UPDATE で二重投稿を防ぐ。再起動前のメッセージにも raw イベントで反応する。
- 送信・返信はすべて `allowed_mentions=discord.AllowedMentions.none()`。本文・表示名は
  `escape_mentions` / `escape_markdown` と長さ制限を通す（メンション誤爆を防ぐ）。

判定・DB 操作は `services/starboard.py` にあり、この Cog は Discord のイベント受信・
権限判定・送信・コマンドだけを持つ（SPEC 9.17）。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    channel_has_view_deny,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_toggle_state,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import logging as audit_service
from services import starboard as starboard_service
from services.timeutil import parse_datetime

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 転載先の Embed の色（⭐ の金色）。
EMBED_COLOR = discord.Color.gold()
# リアクションからスターを数え直すときに見るリアクター数の上限（API 呼び出しを抑える）。
RECONCILE_USER_LIMIT = 200
# 再起動後に「送ったが記録できなかった」転載を探すときに遡る、転載先のメッセージ数。
RECONCILE_HISTORY_LIMIT = 100
# 転載先の履歴から既存の転載を探した結果。
HISTORY_FOUND = "found"
HISTORY_ABSENT = "absent"
HISTORY_UNKNOWN = "unknown"
# `/starboard list` に並べる件数（Embed のフィールド上限 25 に収める）。
LIST_ALLOWED_LIMIT = 10
LIST_ENTRY_LIMIT = 10


def _safe_text(value: Any) -> str:
    """利用者由来の表示名・本文を Embed に入れる前に無害化する。"""
    text = discord.utils.escape_mentions(str(value))
    return discord.utils.escape_markdown(text)


def _mention_channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "未設定"


def _reaction_type(payload: Any) -> str:
    """raw イベントのリアクションの種類（通常 / スーパー）を返す。

    `payload.event_type` は追加・取り消しの種別（`REACTION_ADD` / `REACTION_REMOVE`）なので、
    リアクションの種類は `payload.type`（`ReactionType`）で判定する。
    """
    burst = getattr(getattr(discord, "ReactionType", None), "burst", None)
    if burst is not None and getattr(payload, "type", None) is burst:
        return starboard_service.REACTION_BURST
    return starboard_service.REACTION_NORMAL


def _has_view_deny(channel: Any) -> bool:
    """ロール・メンバー単位の上書きで「チャンネルを見る」を拒否している人がいるか。

    判定の本体は `cogs.ui.channel_has_view_deny`（Web のスナップショット検証と共通）。
    """
    return channel_has_view_deny(channel)


class Starboard(commands.Cog):
    """リアクションを集めたメッセージを別チャンネルへ紹介するスターボード。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # メッセージ単位のロック（同じメッセージの転載を直列化する）。
        # 値は [ロック, 使用中の数]。使い終わったら片付けて増え続けないようにする。
        self._locks: dict[tuple[int, int], list[Any]] = {}
        # ギルド単位の設定ロック（toggle の「読んでから反転」を直列化する）。
        self._config_locks: dict[int, asyncio.Lock] = {}

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        # 永続 View は持たない（確認ボタンを使わない）。将来追加するときは
        # `timeout=None` ＋ 固定 `custom_id` ＋ ここでの `add_view()` が必要（AGENTS.md）。
        return

    async def cog_unload(self) -> None:
        # 実行中の転載は完了まで待たない（送信は短く、失敗したら確保を外して次回に任せる）。
        self._locks.clear()
        self._config_locks.clear()

    def _config_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._config_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._config_locks[guild_id] = lock
        return lock

    @asynccontextmanager
    async def _message_lock(self, guild_id: int, message_id: int):
        """同じメッセージの転載を 1 本に直列化する（使い終わったら片付ける）。"""
        key = (guild_id, message_id)
        entry = self._locks.get(key)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._locks[key] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0:
                self._locks.pop(key, None)

    # -- リアクションの受信 ---------------------------------------------------
    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        try:
            await self._handle_add(payload)
        except Exception:
            logger.exception(
                "スターボードのリアクション処理に失敗しました guild=%s message=%s",
                payload.guild_id,
                payload.message_id,
            )

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        try:
            await self._handle_remove(payload)
        except Exception:
            logger.exception(
                "スターボードのスター取り消しに失敗しました guild=%s message=%s",
                payload.guild_id,
                payload.message_id,
            )

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        try:
            await self._handle_clear(payload, emoji=None)
        except Exception:
            logger.exception(
                "スターボードのスター一括削除に失敗しました guild=%s message=%s",
                payload.guild_id,
                payload.message_id,
            )

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent) -> None:
        try:
            await self._handle_clear(payload, emoji=str(payload.emoji))
        except Exception:
            logger.exception(
                "スターボードの絵文字単位のスター削除に失敗しました guild=%s message=%s",
                payload.guild_id,
                payload.message_id,
            )

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """転載元が消えたら、そのメッセージのスター記録だけ片付ける（転載は残す）。"""
        if payload.guild_id is None:
            return
        await self._clear_deleted_stars(payload.guild_id, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        """一括削除でも、消えた転載元のスター記録をまとめて片付ける。"""
        if payload.guild_id is None or not payload.message_ids:
            return
        await self._clear_deleted_stars(payload.guild_id, list(payload.message_ids))

    async def _clear_deleted_stars(self, guild_id: int, message_ids: list[int]) -> None:
        try:
            if not await starboard_service.has_config(self.bot.db, guild_id):
                return
            # 追加ハンドラと同じメッセージ単位のロックを使い、取得待ちの追加が票を書いた
            # あとで消す（削除した投稿の票が復活しない）。ロックは ID の小さい順に取り、
            # 消すのは 1 つのトランザクションにまとめる（一括削除で DB を占有しない）。
            targets = sorted({int(message_id) for message_id in message_ids})
            async with AsyncExitStack() as stack:
                for message_id in targets:
                    await stack.enter_async_context(self._message_lock(guild_id, message_id))
                await starboard_service.clear_stars_many(self.bot.db, guild_id, targets)
        except Exception:
            logger.exception(
                "スターボードのスター記録を片付けられませんでした guild=%s messages=%s",
                guild_id,
                len(message_ids),
            )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """転載対象のチャンネルが消えたら許可を外す（上限の枠を解放する）。"""
        guild = getattr(channel, "guild", None)
        if guild is None:
            return
        try:
            if not await starboard_service.has_config(self.bot.db, guild.id):
                return
            if not await starboard_service.disallow_channel(self.bot.db, guild.id, channel.id):
                return
            logger.info(
                "スターボードの転載対象から、削除されたチャンネルを外しました guild=%s channel=%s",
                guild.id,
                channel.id,
            )
        except Exception:
            logger.exception("スターボードの許可を外せませんでした guild=%s channel=%s", guild.id, channel.id)

    async def _event_target(self, payload: Any) -> tuple[discord.Guild, starboard_service.StarboardConfig] | None:
        """raw イベントが対象にできるギルドと設定を返す（対象外なら None）。

        DM・未設定・OFF・転載先未設定・転載先自身のリアクションは対象外。
        """
        if payload.guild_id is None:
            return None
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return None
        config = await starboard_service.get_config(self.bot.db, guild.id)
        if not config.active:
            return None
        if payload.channel_id == config.board_channel_id:
            return None
        if not await starboard_service.is_allowed(self.bot.db, guild.id, payload.channel_id):
            return None
        return guild, config

    async def _handle_add(self, payload: Any) -> None:
        target = await self._event_target(payload)
        if target is None:
            return
        guild, config = target
        # リアクションの絵文字は `PartialEmoji` で届く（文字列ではない）。
        emoji = starboard_service.emoji_key(payload.emoji)
        if not starboard_service.matches_emoji(config.emoji, emoji):
            return
        # 追加・取り消し・クリアをメッセージ単位で直列化する（届いた順に処理し、
        # 取得待ちの間に別のイベントが割り込んで票が復活するのを防ぐ）。
        async with self._message_lock(guild.id, payload.message_id):
            # ロックを待つ間に OFF・許可解除・転載先の変更がありうる。記録の前にもう一度確かめる。
            latest = await starboard_service.get_config(self.bot.db, guild.id)
            if not latest.active or latest.board_channel_id == payload.channel_id:
                return
            if not await starboard_service.is_allowed(self.bot.db, guild.id, payload.channel_id):
                return
            reactor = await self._resolve_reactor(guild, payload.user_id)
            if reactor is None:
                return
            if payload.user_id == getattr(self.bot.user, "id", None) or getattr(reactor, "bot", False):
                return
            channel = guild.get_channel(payload.channel_id)
            if not isinstance(channel, discord.TextChannel):
                return
            problem = self._target_problem(channel, guild)
            if problem is not None:
                logger.debug("スターボードの転載対象にできないチャンネルです guild=%s: %s", guild.id, problem)
                return
            message = await self._fetch_message(channel, payload.message_id)
            if message is None:
                return
            author = getattr(message, "author", None)
            if author is None or getattr(author, "bot", False):
                return
            if not starboard_service.qualifies_reactor(
                reactor_id=payload.user_id,
                reactor_is_bot=bool(getattr(reactor, "bot", False)),
                author_id=getattr(author, "id", None),
                bot_id=getattr(self.bot.user, "id", None),
            ):
                return
            # 取得を待つ間に、チャンネルが非公開・NSFW になっていないかもう一度確かめる。
            channel = guild.get_channel(payload.channel_id)
            if not isinstance(channel, discord.TextChannel):
                return
            if self._target_problem(channel, guild) is not None:
                return
            # 自己スター・Bot のリアクションは `qualifies_reactor()` で弾いている。
            # 書き込みと同じトランザクションで「いまも転載してよい設定か」を確かめる。
            added = await starboard_service.add_star(
                self.bot.db,
                guild.id,
                payload.message_id,
                payload.user_id,
                emoji,
                reaction_type=_reaction_type(payload),
                require_channel_id=channel.id,
            )
            if added is None:
                return
            entry = await starboard_service.get_entry(self.bot.db, guild.id, payload.message_id)
            if entry is not None and entry.posted:
                count = await starboard_service.count_stars(self.bot.db, guild.id, payload.message_id, emoji)
                await starboard_service.set_entry_star_count(self.bot.db, guild.id, payload.message_id, count)
                return
            # 送信中の行（別の処理が送信中・落ちた送信）はここでは諦めず、しきい値に届いていれば
            # `_publish()` の確保に任せる（猶予を過ぎた送信中の行は `claim_post()` が取り直す）。
            qualified = await self._qualified_count(
                guild, message, config, author_id=author.id, emoji=emoji, channel_id=channel.id
            )
            if qualified is None or qualified < config.threshold:
                return
            await self._publish(guild, channel, message, config, qualified)

    async def _handle_remove(self, payload: Any) -> None:
        target = await self._event_target(payload)
        if target is None:
            return
        guild, config = target
        emoji = starboard_service.emoji_key(payload.emoji)
        if not starboard_service.matches_emoji(config.emoji, emoji):
            return
        async with self._message_lock(guild.id, payload.message_id):
            latest = await starboard_service.get_config(self.bot.db, guild.id)
            if not latest.active:
                return
            if not await starboard_service.is_allowed(self.bot.db, guild.id, payload.channel_id):
                return
            removed = await starboard_service.remove_star(
                self.bot.db,
                guild.id,
                payload.message_id,
                payload.user_id,
                emoji,
                reaction_type=_reaction_type(payload),
            )
            if not removed:
                return
            count = await starboard_service.count_stars(self.bot.db, guild.id, payload.message_id, emoji)
            entry = await starboard_service.get_entry(self.bot.db, guild.id, payload.message_id)
            if entry is not None and entry.posted:
                await starboard_service.set_entry_star_count(self.bot.db, guild.id, payload.message_id, count)

    async def _handle_clear(self, payload: Any, *, emoji: str | None) -> None:
        target = await self._event_target(payload)
        if target is None:
            return
        guild, config = target
        if emoji is not None and not starboard_service.matches_emoji(config.emoji, emoji):
            return
        async with self._message_lock(guild.id, payload.message_id):
            latest = await starboard_service.get_config(self.bot.db, guild.id)
            if not latest.active:
                return
            if not await starboard_service.is_allowed(self.bot.db, guild.id, payload.channel_id):
                return
            await starboard_service.clear_stars(
                self.bot.db,
                guild.id,
                payload.message_id,
                emoji=starboard_service.emoji_key(emoji) if emoji is not None else None,
            )
            entry = await starboard_service.get_entry(self.bot.db, guild.id, payload.message_id)
            if entry is not None and entry.posted:
                count = await starboard_service.count_stars(self.bot.db, guild.id, payload.message_id, config.emoji)
                await starboard_service.set_entry_star_count(self.bot.db, guild.id, payload.message_id, count)

    async def _resolve_reactor(self, guild: discord.Guild, user_id: int) -> Any:
        """リアクションした人を解決する（Bot かどうかの判定に使う）。不明なら None。"""
        if getattr(self.bot.user, "id", None) == user_id:
            return self.bot.user
        member = guild.get_member(user_id)
        if member is not None:
            return member
        user = self.bot.get_user(user_id)
        if user is not None:
            return user
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            # 退出済み・取得できない相手は数えない（Bot かどうかを確かめられないため）。
            return None

    @staticmethod
    async def _fetch_message(channel: discord.TextChannel, message_id: int) -> Any:
        try:
            return await channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.debug("スターボードの転載元メッセージを取得できませんでした message=%s", message_id)
            return None

    @staticmethod
    def _matching_reaction(message: Any, emoji: str) -> Any:
        for reaction in getattr(message, "reactions", None) or []:
            if starboard_service.matches_emoji(emoji, getattr(reaction, "emoji", "")):
                return reaction
        return None

    async def _qualified_count(
        self,
        guild: discord.Guild,
        message: Any,
        config: starboard_service.StarboardConfig,
        *,
        author_id: int | None,
        emoji: str,
        channel_id: int,
    ) -> int | None:
        """しきい値の判定に使うスター数（しきい値に届きうるときは Discord から数え直す）。

        Bot の停止中に付いた・外されたスターは記録とずれる。記録だけでしきい値に届かない
        ときは、メッセージのリアクションから拾い直して記録する。記録がしきい値に届いて
        いるときも、**転載する前に一度だけ**リアクションから数え直し、記録を置き換える
        （外されたスターを票として残さない）。数え直せないとき（権限不足・件数が多すぎる）は
        記録済みの数で判定する（`None` は数えられなかったことを表す）。
        """
        stored = await starboard_service.count_stars(self.bot.db, guild.id, message.id, emoji)
        reaction = self._matching_reaction(message, emoji)
        if reaction is None:
            if not (getattr(message, "reactions", None) or []):
                # 取得できたメッセージにリアクションが 1 つも無い（＝停止中に全部外された）。
                # 記録だけが残っているので、数え直して 0 にする。
                await starboard_service.replace_stars(
                    self.bot.db, guild.id, message.id, {}, emoji, require_channel_id=channel_id
                )
                return 0
            # ほかの絵文字のリアクションはあるが、対象の絵文字が無い（取得が欠けている可能性）。
            # 記録を消さず、記録済みの数で判定する。
            return stored
        reaction_total = int(getattr(reaction, "count", 0))
        if stored < config.threshold and reaction_total < config.threshold:
            # どちらも届かない（記録は信頼できる下限）。数え直す必要はない。
            return stored
        users = await self._reaction_users(reaction, author_id=author_id)
        if users is None:
            return stored
        saved = await starboard_service.replace_stars(
            self.bot.db, guild.id, message.id, users, emoji, require_channel_id=channel_id
        )
        if saved is None:
            return None
        return await starboard_service.count_stars(self.bot.db, guild.id, message.id, emoji)

    async def _reaction_users(self, reaction: Any, *, author_id: int | None) -> dict[str, list[int]] | None:
        """リアクションした人のうち、数えてよい人（自己スター・Bot を除く）の ID を集める。

        通常リアクションとスーパーリアクションの両方から集める。取得できない（権限不足・
        API エラー）ときは `None`（数え直せない）。
        """
        raw_total = 0
        collected: dict[str, list[int]] = {
            starboard_service.REACTION_NORMAL: [],
            starboard_service.REACTION_BURST: [],
        }
        try:
            types: list[tuple[str, Any]] = [(starboard_service.REACTION_NORMAL, None)]
            burst = getattr(getattr(discord, "ReactionType", None), "burst", None)
            if burst is not None:
                types.append((starboard_service.REACTION_BURST, burst))
            for kind, type_value in types:
                count = 0
                async for user in reaction.users(limit=RECONCILE_USER_LIMIT, type=type_value):
                    count += 1
                    raw_total += 1
                    user_id = getattr(user, "id", None)
                    if starboard_service.qualifies_reactor(
                        reactor_id=user_id,
                        reactor_is_bot=bool(getattr(user, "bot", False)),
                        author_id=author_id,
                        bot_id=getattr(self.bot.user, "id", None),
                    ):
                        collected[kind].append(int(user.id))
                    if count >= RECONCILE_USER_LIMIT:
                        break
        except (discord.Forbidden, discord.HTTPException, TypeError):
            logger.warning(
                "スターボードのリアクションを取得できないため、記録済みのスター数で判定します",
                exc_info=True,
            )
            return None
        if raw_total < int(getattr(reaction, "count", 0)):
            # 全員を読み切れていない（上限に達した）。一部の記録で置き換えて票を失わない。
            logger.info(
                "スターボードのリアクションが多く、全員を確認できないため記録済みの数で判定します count=%s read=%s",
                getattr(reaction, "count", 0),
                raw_total,
            )
            return None
        return collected

    async def _publish(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        message: Any,
        config: starboard_service.StarboardConfig,
        star_count: int,
    ) -> None:
        """転載する。確保したあとにもう一度、設定・許可・チャンネルの安全性を確かめてから送る。"""
        reason, state = await self._state_problem(guild, channel, config, None)
        if reason is not None or state is None or state.board_channel_id is None:
            logger.info("スターボードの転載を見送りました guild=%s message=%s: %s", guild.id, message.id, reason)
            return
        board = guild.get_channel(state.board_channel_id)
        previous = await starboard_service.get_entry(self.bot.db, guild.id, message.id)
        # 前回の送信結果が分からない行（`attempt_at` があるのに未記録）を引き継ぐ。
        # 送信を試みていない行（確保だけ・失敗して送っていない行）は、二重の心配がない。
        recovering = previous is not None and not previous.posted and previous.attempt_at is not None
        # 前回の試行先に投稿が無いと履歴で確かめられたか（確かめられたら試行を置き換える）。
        conclusive_absence = False
        token = await starboard_service.claim_post(
            self.bot.db,
            guild.id,
            source_message_id=message.id,
            source_channel_id=channel.id,
            author_id=message.author.id,
            star_count=star_count,
        )
        if token is None:
            return

        async def abort(note: str, *, keep: bool) -> None:
            logger.info("スターボードの転載を見送りました guild=%s message=%s: %s", guild.id, message.id, note)
            if keep:
                # 送信したかどうかを確かめられていない行は残す（消すと次のリアクションで
                # 二重に転載してしまう）。
                logger.warning(
                    "スターボードの転載結果が未確定のため、確保を残します guild=%s message=%s", guild.id, message.id
                )
                return
            await starboard_service.release_claim(self.bot.db, guild.id, message.id, token=token)

        # 確保のあと（DB の書き込みを待つ間）に状態が変わっていないか、1 回の読み取りで確かめる。
        reason, _ = await self._state_problem(guild, channel, config, getattr(board, "id", None))
        if reason is not None or not isinstance(board, discord.TextChannel):
            await abort(reason or "転載先のチャンネルが見つかりません", keep=recovering)
            return
        if recovering:
            assert previous is not None  # recovering は previous があるときだけ True
            # 前回の送信が「送ったが記録できなかった」可能性がある。**そのときの転載先**に
            # 同じ元メッセージの投稿が既にあれば、それを引き継ぐ（再起動で二重に転載しない）。
            destination = guild.get_channel(previous.pending_channel_id) if previous.pending_channel_id else None
            history_state, existing = await self._find_existing_post(
                destination, message, attempt_at=previous.attempt_at
            )
            if history_state == HISTORY_FOUND and existing is not None:
                raw_board_id = getattr(destination, "id", None)
                board_channel_id = (
                    int(raw_board_id) if raw_board_id is not None else int(previous.pending_channel_id or 0)
                )
                await starboard_service.complete_post(
                    self.bot.db,
                    guild.id,
                    message.id,
                    token=token,
                    board_message_id=existing.id,
                    board_channel_id=board_channel_id,
                    star_count=star_count,
                )
                logger.info(
                    "スターボードの転載を再起動後に引き継ぎました guild=%s message=%s board=%s",
                    guild.id,
                    message.id,
                    existing.id,
                )
                return
            if history_state == HISTORY_UNKNOWN:
                # 履歴を確かめられないまま送ると二重になりうる。送らずに確保を残す。
                logger.warning(
                    "スターボードの転載先の履歴を確かめられないため、転載しませんでした guild=%s message=%s",
                    guild.id,
                    message.id,
                )
                return
            # 前回の試行先には投稿が無いと確かめられた（今回の試行で置き換えてよい）。
            conclusive_absence = True
        # 「送ったが記録できなかった」を後から確かめられるよう、送る前に試行時刻と転載先を残す。
        marked = await starboard_service.mark_attempt(
            self.bot.db,
            guild.id,
            message.id,
            token=token,
            board_channel_id=board.id,
            reset=conclusive_absence,
        )
        if not marked:
            await abort("確保が変わっていました", keep=False)
            return
        # 記録を待つ間にも状態が変わりうる。送る直前にもう一度、同じ転載先で確かめる。
        reason, _ = await self._state_problem(guild, channel, config, board.id)
        if reason is not None:
            # まだ送っていないので、記録した試行を取り消す（送っていない記録を残さない）。
            await starboard_service.clear_attempt(self.bot.db, guild.id, message.id, token=token)
            await abort(reason, keep=recovering and not conclusive_absence)
            return
        embed = self._post_embed(message, channel, star_count=star_count, emoji=config.emoji)
        try:
            posted = await board.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            # 失敗の応答だけでは「送れていない」と決められない（内部で再試行して別の応答を
            # 受けていることがある）。記録を残し、次の機会に履歴で確かめる。
            logger.warning(
                "スターボードの転載に失敗しました guild=%s channel=%s message=%s",
                guild.id,
                board.id,
                message.id,
            )
            await abort("送信に失敗しました（結果不明）", keep=True)
            return
        recorded = await starboard_service.complete_post(
            self.bot.db,
            guild.id,
            message.id,
            token=token,
            board_message_id=posted.id,
            board_channel_id=board.id,
            star_count=star_count,
        )
        if not recorded:
            current = await starboard_service.get_entry(self.bot.db, guild.id, message.id)
            if current is None or not current.posted or current.board_message_id == posted.id:
                # 記録がまだ無い・未確定・この投稿を指している。消してはいけない
                # （Cog のリロード前の処理が、復旧で引き継いだ投稿を消してしまわない）。
                logger.info(
                    "スターボードの転載は別の確保が扱っています（投稿は消しません） guild=%s message=%s board=%s",
                    guild.id,
                    message.id,
                    posted.id,
                )
                return
            # 別の投稿が記録されている（＝二重転載）。自分が送った 1 件を取り消す。
            logger.warning(
                "スターボードの転載を記録できなかったため、送った投稿を取り消します guild=%s message=%s",
                guild.id,
                message.id,
            )
            try:
                await posted.delete()
            except (discord.Forbidden, discord.HTTPException):
                logger.warning(
                    "スターボードの重複投稿を削除できませんでした（手動で確認してください） "
                    "guild=%s message=%s board=%s",
                    guild.id,
                    message.id,
                    posted.id,
                )
            return
        logger.info(
            "スターボードに転載しました guild=%s message=%s board=%s stars=%s",
            guild.id,
            message.id,
            posted.id,
            star_count,
        )
        # リロード前の送信が遅れて届いていた場合などに、同じ元メッセージの転載が 2 つ残らないよう、
        # 記録した 1 件以外の重複を片付ける（記録は残さない）。転載先を変えていた場合は、
        # 前回の転載先に残った重複も片付ける。
        await self._remove_duplicate_posts(board, message, keep_id=posted.id)
        if previous is not None and previous.pending_channel_id not in {None, board.id}:
            previous_board = guild.get_channel(previous.pending_channel_id)
            if previous_board is not None and previous_board is not board:
                await self._remove_duplicate_posts(previous_board, message, keep_id=posted.id)

    async def _remove_duplicate_posts(self, board: Any, message: Any, *, keep_id: int) -> None:
        """転載先に残った、同じ元メッセージの重複投稿を消す（記録した 1 件は残す）。"""
        jump_url = str(getattr(message, "jump_url", "") or "")
        if not jump_url or not isinstance(board, discord.TextChannel):
            return
        bot_id = getattr(self.bot.user, "id", None)
        duplicates: list[Any] = []
        try:
            async for posted in board.history(limit=RECONCILE_HISTORY_LIMIT):
                if getattr(posted, "id", None) == keep_id:
                    continue
                if getattr(getattr(posted, "author", None), "id", None) != bot_id:
                    continue
                for embed in getattr(posted, "embeds", None) or []:
                    if str(getattr(embed, "url", "") or "") == jump_url:
                        duplicates.append(posted)
                        break
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "スターボードの重複確認に失敗しました（手動で確認してください） board=%s message=%s",
                getattr(board, "id", None),
                getattr(message, "id", None),
            )
            return
        for duplicate in duplicates:
            try:
                await duplicate.delete()
                logger.info(
                    "スターボードの重複した転載を削除しました guild=%s message=%s board=%s",
                    getattr(getattr(message, "guild", None), "id", None),
                    getattr(message, "id", None),
                    duplicate.id,
                )
            except (discord.Forbidden, discord.HTTPException):
                logger.warning(
                    "スターボードの重複した転載を削除できませんでした（手動で確認してください） board=%s message=%s",
                    getattr(board, "id", None),
                    getattr(message, "id", None),
                )

    async def _state_problem(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        config: starboard_service.StarboardConfig,
        board_id: int | None,
    ) -> tuple[str | None, starboard_service.PublishState | None]:
        """転載してよい状態かを、設定＋許可を 1 回の読み取りで確かめる。

        戻り値は（よくない理由, 読んだ状態）。`board_id` を渡すと、転載先がその
        チャンネルのままかも確かめる（送信と記録は、確かめた同じ転載先で行う）。
        """
        state = await starboard_service.get_publish_state(self.bot.db, guild.id, channel.id)
        if state is None or not state.active:
            return "スターボードが OFF・転載先未設定です", state
        if not state.allowed:
            return "転載対象から外されました", state
        if state.board_channel_id == channel.id:
            return "転載先が転載対象になっています", state
        if board_id is not None and state.board_channel_id != board_id:
            return "転載先が変わりました", state
        if state.emoji != config.emoji or state.threshold != config.threshold:
            # 数えたときと違うルールでは転載しない（古い票を新しい絵文字・しきい値で出さない）。
            return "絵文字またはしきい値が変わりました", state
        problem = self._target_problem(channel, guild)
        if problem is not None:
            return problem, state
        board = guild.get_channel(state.board_channel_id) if state.board_channel_id is not None else None
        return self._board_problem(board, guild), state

    async def _find_existing_post(self, board: Any, message: Any, *, attempt_at: str | None) -> tuple[str, Any | None]:
        """転載先に、同じ元メッセージの転載が既にないか探す（再起動時の重複防止）。

        戻り値は（`HISTORY_FOUND` / `HISTORY_ABSENT` / `HISTORY_UNKNOWN`, 見つかった投稿）。
        転載先が無い・履歴を読む権限が無い・履歴を読めないとき・直近の窓を使い切っても
        前回の送信時刻まで届かないときは `HISTORY_UNKNOWN`（「無い」と決めつけない＝
        二重投稿を避ける）。
        """
        jump_url = str(getattr(message, "jump_url", "") or "")
        if not jump_url or not isinstance(board, discord.TextChannel):
            return HISTORY_UNKNOWN, None
        me = getattr(getattr(board, "guild", None), "me", None)
        if me is None:
            # Bot のメンバー情報が分からない（権限を確かめられない）。履歴を読めば分かるので進む。
            me = getattr(self.bot, "user", None)
        if me is not None and not getattr(board.permissions_for(me), "read_message_history", False):
            # 権限が無いと Discord は例外ではなく空の履歴を返すため、権限で先に判断する。
            logger.warning(
                "スターボードの転載先で「メッセージ履歴を読む」権限がないため、重複を確認できません board=%s",
                board.id,
            )
            return HISTORY_UNKNOWN, None
        bot_id = getattr(self.bot.user, "id", None)
        attempt_time = parse_datetime(attempt_at)
        seen = 0
        oldest_created_at: datetime | None = None
        try:
            async for posted in board.history(limit=RECONCILE_HISTORY_LIMIT):
                seen += 1
                oldest_created_at = getattr(posted, "created_at", None) or oldest_created_at
                if getattr(getattr(posted, "author", None), "id", None) != bot_id:
                    continue
                for embed in getattr(posted, "embeds", None) or []:
                    if str(getattr(embed, "url", "") or "") == jump_url:
                        return HISTORY_FOUND, posted
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "スターボードの転載先の履歴を読めないため、重複の確認をしませんでした board=%s",
                getattr(board, "id", None),
            )
            return HISTORY_UNKNOWN, None
        if seen < RECONCILE_HISTORY_LIMIT:
            return HISTORY_ABSENT, None
        # 窓を使い切った。前回の送信時刻より古いところまで見えていれば「無い」と判断できる。
        if attempt_time is not None and oldest_created_at is not None and oldest_created_at < attempt_time:
            return HISTORY_ABSENT, None
        return HISTORY_UNKNOWN, None

    # -- Embed ----------------------------------------------------------------
    def _post_embed(
        self,
        message: Any,
        channel: discord.TextChannel,
        *,
        star_count: int,
        emoji: str,
    ) -> discord.Embed:
        jump_url = str(getattr(message, "jump_url", "") or "")
        body = starboard_service.clip_content(getattr(message, "content", ""))
        embed = discord.Embed(
            description=_safe_text(body) if body else "（本文なし）",
            color=EMBED_COLOR,
            timestamp=getattr(message, "created_at", None) or datetime.now(UTC),
            url=jump_url or None,
        )
        author = getattr(message, "author", None)
        if author is not None:
            name = _clip(_safe_text(author), 256)
            avatar = getattr(getattr(author, "display_avatar", None), "url", None)
            if avatar:
                embed.set_author(name=name, icon_url=str(avatar))
            else:
                embed.set_author(name=name)
        attachments = [
            {
                "url": str(getattr(item, "url", "") or ""),
                "content_type": getattr(item, "content_type", None),
            }
            for item in getattr(message, "attachments", None) or []
        ]
        images = starboard_service.image_urls(attachments)
        if images:
            embed.set_image(url=images[0])
            if len(images) > 1:
                field(embed, "ほかの画像", "\n".join(images[1:]), inline=False)
        link = f"[元のメッセージを開く]({jump_url})" if jump_url else "リンクなし"
        field(embed, "スター", f"{emoji} **{star_count}** ・ {link}", inline=False)
        embed.set_footer(text=f"#{getattr(channel, 'name', '')} のスターボード")
        return embed

    # -- 権限・安全性の判定 ---------------------------------------------------
    @staticmethod
    def _target_problem(channel: Any, guild: discord.Guild) -> str | None:
        """転載元にしてよいチャンネルか（公開・非 NSFW・見られない人がいない）。"""
        if not isinstance(channel, discord.TextChannel):
            return "転載元にはサーバー内のテキストチャンネルを指定してください。"
        if getattr(getattr(channel, "guild", None), "id", None) != guild.id:
            return "このサーバーのチャンネルを指定してください。"
        return starboard_service.channel_problem(
            is_text=True,
            nsfw=bool(getattr(channel, "nsfw", False)),
            everyone_can_view=bool(channel.permissions_for(guild.default_role).view_channel),
            restricted=_has_view_deny(channel),
        )

    @staticmethod
    def _board_problem(board: Any, guild: discord.Guild) -> str | None:
        """転載先として使えるチャンネルか（サーバー内のテキスト・Bot の送信権限）。

        転載先そのものの公開・NSFW は見ない（公開・非 NSFW の条件は転載元チャンネルにだけ
        掛かる。9.17 の「転載対象は明示許可制」を参照）。
        """
        if not isinstance(board, discord.TextChannel):
            return "転載先にはサーバー内のテキストチャンネルを指定してください。"
        if getattr(getattr(board, "guild", None), "id", None) != guild.id:
            return "このサーバーのチャンネルを指定してください。"
        me = guild.me
        if me is None:
            return "Bot のメンバー情報を取得できませんでした。"
        permissions = board.permissions_for(me)
        missing = [
            label
            for name, label in (
                ("send_messages", "メッセージを送信"),
                ("embed_links", "埋め込みリンク"),
                # 「送ったが記録できなかった」転載を再起動後に確かめるために必要。
                ("read_message_history", "メッセージ履歴を読む"),
            )
            if not getattr(permissions, name, False)
        ]
        if missing:
            return (
                f"Bot に {board.mention} の「{'」「'.join(missing)}」権限がありません。"
                "チャンネルの権限を修正してから、もう一度設定してください。"
            )
        return None

    async def _allowed_problems(self, guild: discord.Guild) -> list[tuple[int, str]]:
        """許可済みチャンネルのうち、いま転載できないもの（削除・非公開・NSFW）を返す。"""
        problems: list[tuple[int, str]] = []
        for channel_id in await starboard_service.list_allowed(self.bot.db, guild.id):
            channel = guild.get_channel(channel_id)
            if channel is None:
                problems.append((channel_id, "チャンネルが見つかりません（削除された可能性があります）"))
                continue
            problem = self._target_problem(channel, guild)
            if problem is not None:
                problems.append((channel_id, problem))
        return problems

    async def _prune_missing_channels(self, guild: discord.Guild) -> list[int]:
        """削除されたチャンネルの許可を外す（上限の枠を埋めたままにしない）。"""
        removed: list[int] = []
        for channel_id in await starboard_service.list_allowed(self.bot.db, guild.id):
            if guild.get_channel(channel_id) is not None:
                continue
            try:
                if await starboard_service.disallow_channel(self.bot.db, guild.id, channel_id):
                    removed.append(channel_id)
            except Exception:
                logger.exception("スターボードの許可を外せませんでした guild=%s channel=%s", guild.id, channel_id)
        return removed

    # -- 共通 UI --------------------------------------------------------------
    async def _defer(self, ctx: commands.Context) -> None:
        """スラッシュ実行は 3 秒ルールに間に合わせるため、DB・送信の前に応答を保留する。"""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        """管理向けの返信（スラッシュでは実行者だけに表示する）。"""
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("スターボードの返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _save(self, ctx: commands.Context, **fields: Any) -> tuple[Any, dict] | None:
        if ctx.guild is None:
            return None
        try:
            config, changes = await starboard_service.save_config(
                self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
            )
        except ValueError as exc:
            await self._reply(ctx, error_embed("設定を保存できませんでした", str(exc)))
            return None
        if changes:
            await self._record_settings_change(ctx, changes)
        return config, changes

    async def _record_settings_change(self, ctx: commands.Context, changes: dict[str, dict[str, Any]]) -> None:
        """設定変更を監査記録に残す（詳細監査ログが OFF のギルドでは書き込まない）。"""
        if ctx.guild is None:
            return
        summary = [starboard_service.describe_change(key, values) for key, values in changes.items()]
        try:
            config = await audit_service.get_config(self.bot.db, ctx.guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="settings_update",
                    actor_id=ctx.author.id,
                    actor_name=str(ctx.author),
                    detail={"changes": summary},
                ),
            )
        except Exception:
            logger.exception("スターボード設定の変更を監査記録に残せませんでした guild=%s", ctx.guild.id)

    async def _record_admin_action(self, ctx: commands.Context, *, summary: str, target_id: int | None) -> None:
        """許可・解除を監査記録に残し、設定の最終変更者を更新する。"""
        if ctx.guild is None:
            return
        try:
            await starboard_service.touch_config(self.bot.db, ctx.guild.id, updated_by=ctx.author.id)
        except Exception:
            logger.exception("スターボードの更新者を記録できませんでした guild=%s", ctx.guild.id)
        try:
            config = await audit_service.get_config(self.bot.db, ctx.guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="starboard_admin_action",
                    actor_id=ctx.author.id,
                    actor_name=str(ctx.author),
                    target_id=target_id,
                    detail={"summary": summary},
                ),
            )
        except Exception:
            logger.exception("スターボードの管理操作を監査記録に残せませんでした guild=%s", ctx.guild.id)

    def _status_embed(
        self,
        config: starboard_service.StarboardConfig,
        *,
        allowed_count: int,
        entry_count: int,
        problems: list[tuple[int, str]],
    ) -> discord.Embed:
        if config.active:
            state = "ON（リアクションを数えて転載します）"
        elif config.enabled:
            state = "ON ですが転載先が未設定です（何もしません）"
        else:
            state = "OFF（何もしません）"
        embed = info_embed(
            "⭐ スターボード（starboard）",
            "リアクションを集めたメッセージを、指定したチャンネルへ Embed で紹介します（既定 OFF）。",
        )
        field(embed, "状態", state)
        field(embed, "転載先", _mention_channel(config.board_channel_id))
        field(embed, "絵文字", config.emoji)
        field(embed, "しきい値", f"{config.threshold} 個")
        field(embed, "転載対象", f"{allowed_count} 件（明示許可制）")
        field(embed, "転載済み", f"{entry_count} 件")
        if config.updated_at:
            who = f"<@{config.updated_by}>" if config.updated_by else "不明"
            field(embed, "最終変更", f"{config.updated_at}\n{who}", inline=False)
        if problems:
            detail = "\n".join(f"{_mention_channel(channel_id)}: {reason}" for channel_id, reason in problems[:5])
            field(embed, "⚠️ 転載できない転載対象", detail, inline=False)
        return embed

    async def _show_status(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        await self._prune_missing_channels(ctx.guild)
        config = await starboard_service.get_config(self.bot.db, ctx.guild.id)
        allowed = await starboard_service.list_allowed(self.bot.db, ctx.guild.id)
        entries = await starboard_service.count_entries(self.bot.db, ctx.guild.id)
        problems = await self._allowed_problems(ctx.guild)
        await self._reply(
            ctx,
            self._status_embed(config, allowed_count=len(allowed), entry_count=entries, problems=problems),
        )

    # -- 管理者向けコマンド ---------------------------------------------------
    @hybrid_group(
        name="starboard",
        description="リアクションを集めたメッセージを別チャンネルへ紹介するスターボードを管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def starboard_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @group_command(starboard_group, name="status", description="スターボードの現在の設定を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    async def _apply_enabled(self, ctx: commands.Context, *, enabled: bool | None) -> None:
        """スターボードの ON/OFF を確定する（`toggle` と互換コマンドの共通処理）。

        `enabled=None` は現在の逆へ反転で、反転先はギルド単位のロックの中で最新の設定から
        決める（同時操作で片方の変更が失われるため）。ON にするときは、転載先が設定済みで
        Bot が送れるチャンネルかを必ず確認する（従来の `enable` と同じ事前条件を
        toggle でも省略しない）。応答には「変更前 → 変更後」を必ず出す。
        """
        if ctx.guild is None:
            return
        async with self._config_lock(ctx.guild.id):
            config = await starboard_service.get_config(self.bot.db, ctx.guild.id)
            target = (not config.enabled) if enabled is None else enabled
            note = starboard_service.describe_change("enabled", {"old": config.enabled, "new": target})
            problem: str | None = None
            if config.enabled != target and target:
                if config.board_channel_id is None:
                    problem = "先に `/starboard channel` で転載先のチャンネルを設定してください。"
                else:
                    problem = self._board_problem(ctx.guild.get_channel(config.board_channel_id), ctx.guild)
            saved = await self._save(ctx, enabled=target) if config.enabled != target and problem is None else None
        if config.enabled == target:
            await self._reply(
                ctx,
                info_embed(
                    "変更はありません",
                    f"スターボードは **{'ON' if target else 'OFF'}** のままです。"
                    "状態を反転させるには `state` を省略して `/starboard toggle` を実行してください。",
                ),
            )
            return
        if problem is not None:
            title = "転載先が未設定です" if config.board_channel_id is None else "ON にできません"
            await self._reply(ctx, error_embed(title, problem))
            return
        if saved is None:
            return
        if not target:
            await self._reply(
                ctx,
                success_embed(
                    "⭐ スターボードを OFF にしました",
                    f"{note}\nリアクションを数えるのを止めました。すでに転載した投稿はそのまま残しています。",
                ),
            )
            return
        allowed = await starboard_service.list_allowed(self.bot.db, ctx.guild.id)
        problems = await self._allowed_problems(ctx.guild)
        lines = [note, "転載先: " + _mention_channel(config.board_channel_id)]
        if not allowed:
            lines.append("転載対象がまだありません。`/starboard allow` でチャンネルを許可してください。")
        if problems:
            lines.append("次のチャンネルは今は転載できません（公開・非 NSFW に戻すと再開します）:")
            lines.extend(f"{_mention_channel(channel_id)}: {reason}" for channel_id, reason in problems[:5])
        embed = (
            warning_embed("⭐ スターボードを ON にしました（確認が必要です）", "\n".join(lines))
            if (not allowed or problems)
            else success_embed("⭐ スターボードを ON にしました", "\n".join(lines))
        )
        await self._reply(ctx, embed)

    @group_command(
        starboard_group,
        name="toggle",
        description="スターボードの ON/OFF を切り替えます（state を省略すると現在の逆へ切り替えます）。",
    )
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def toggle_command(self, ctx: commands.Context, state: str | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            target = parse_toggle_state(state)
        except ValueError as exc:
            await self._reply(ctx, error_embed("切り替えできません", str(exc)))
            return
        await self._apply_enabled(ctx, enabled=target)

    @group_command(
        starboard_group,
        name="enable",
        description="スターボードを ON にします（互換用。スラッシュは /starboard toggle state:on）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def enable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=True)

    @group_command(
        starboard_group,
        name="disable",
        description="スターボードを OFF にします（互換用。スラッシュは /starboard toggle state:off）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=False)

    @group_command(
        starboard_group,
        name="channel",
        description="スターボードの転載先チャンネルを設定します（転載対象からは自動で外します）。",
    )
    @app_commands.describe(channel="転載先のテキストチャンネル（省略すると実行したチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def channel_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        target = channel or ctx.channel
        problem = self._board_problem(target, ctx.guild)
        if problem is not None or not isinstance(target, discord.TextChannel):
            await self._reply(
                ctx, error_embed("転載先を設定できません", problem or "テキストチャンネルを指定してください。")
            )
            return
        was_allowed = await starboard_service.is_allowed(self.bot.db, ctx.guild.id, target.id)
        saved = await self._save(ctx, board_channel_id=target.id)
        if saved is None:
            return
        config, changes = saved
        body = f"転載先を {target.mention} にしました。"
        if was_allowed:
            body += "\n転載先自身は転載対象から自動で外しました。"
        if not changes:
            body = f"転載先はすでに {target.mention} です。"
        if not config.enabled:
            body += "\n機能は OFF のままです。転載を始めるには `/starboard toggle state:on` を実行してください。"
        await self._reply(ctx, success_embed("⭐ 転載先を設定しました", body))

    @group_command(starboard_group, name="threshold", description="転載に必要なスターの数を設定します。")
    @app_commands.describe(
        count=f"必要なスター数（{starboard_service.MIN_THRESHOLD}〜{starboard_service.MAX_THRESHOLD}）"
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def threshold_command(self, ctx: commands.Context, count: int) -> None:
        await self._defer(ctx)
        saved = await self._save(ctx, threshold=count)
        if saved is None:
            return
        config, changes = saved
        if not changes:
            await self._reply(ctx, info_embed("変更はありません", f"しきい値は {config.threshold} 個のままです。"))
            return
        await self._reply(
            ctx,
            success_embed(
                "⭐ しきい値を変更しました",
                "\n".join(starboard_service.describe_change(k, v) for k, v in changes.items()),
            ),
        )

    @group_command(starboard_group, name="emoji", description="リアクションに使う絵文字を設定します（既定 ⭐）。")
    @app_commands.describe(emoji="数えるリアクションの絵文字（例: ⭐ / 🔥 / カスタム絵文字）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def emoji_command(self, ctx: commands.Context, emoji: str) -> None:
        await self._defer(ctx)
        saved = await self._save(ctx, emoji=emoji)
        if saved is None:
            return
        config, changes = saved
        if not changes:
            await self._reply(ctx, info_embed("変更はありません", f"絵文字は {config.emoji} のままです。"))
            return
        await self._reply(
            ctx,
            success_embed(
                "⭐ 絵文字を変更しました",
                f"これからは {config.emoji} のリアクションを数えます（それ以前のスターは数えません）。",
            ),
        )

    @group_command(
        starboard_group, name="allow", description="転載対象にするチャンネルを許可します（公開・非 NSFW のみ）。"
    )
    @app_commands.describe(channel="転載対象にするテキストチャンネル（省略すると実行したチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def allow_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        target = channel or ctx.channel
        problem = self._target_problem(target, ctx.guild)
        if problem is not None or not isinstance(target, discord.TextChannel):
            await self._reply(
                ctx, error_embed("転載対象にできません", problem or "テキストチャンネルを指定してください。")
            )
            return
        config = await starboard_service.get_config(self.bot.db, ctx.guild.id)
        if config.board_channel_id == target.id:
            await self._reply(
                ctx,
                error_embed(
                    "転載対象にできません",
                    "転載先のチャンネル自身は転載対象にできません（`/starboard channel` で別のチャンネルを指定してください）。",
                ),
            )
            return
        try:
            created = await starboard_service.allow_channel(
                self.bot.db, ctx.guild.id, target.id, actor_id=ctx.author.id
            )
        except ValueError as exc:
            await self._reply(ctx, error_embed("転載対象にできません", str(exc)))
            return
        if not created:
            await self._reply(ctx, info_embed("すでに許可されています", f"{target.mention} は転載対象に許可済みです。"))
            return
        await self._record_admin_action(
            ctx, summary=f"{target.mention} を転載対象に許可しました。", target_id=target.id
        )
        body = f"{target.mention} を転載対象に許可しました。"
        if not config.active:
            body += "\n機能が OFF のままなので、転載するには `/starboard toggle state:on` を実行してください。"
        await self._reply(ctx, success_embed("⭐ 転載対象を許可しました", body))

    @group_command(starboard_group, name="disallow", description="転載対象からチャンネルを外します。")
    @app_commands.describe(channel="転載対象から外すテキストチャンネル（省略すると実行したチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disallow_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await self._reply(
                ctx, error_embed("チャンネルを指定してください", "テキストチャンネルを指定してください。")
            )
            return
        removed = await starboard_service.disallow_channel(self.bot.db, ctx.guild.id, target.id)
        if not removed:
            await self._reply(
                ctx, info_embed("許可されていません", f"{target.mention} は転載対象に許可されていません。")
            )
            return
        await self._record_admin_action(
            ctx, summary=f"{target.mention} を転載対象から外しました。", target_id=target.id
        )
        await self._reply(
            ctx,
            success_embed(
                "⭐ 転載対象から外しました",
                f"{target.mention} のリアクションは数えません。すでに転載した投稿は残しています。",
            ),
        )

    @group_command(starboard_group, name="list", description="転載対象のチャンネルと最近の転載を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def list_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        await self._prune_missing_channels(ctx.guild)
        config = await starboard_service.get_config(self.bot.db, ctx.guild.id)
        allowed = await starboard_service.list_allowed(self.bot.db, ctx.guild.id)
        entries = await starboard_service.list_entries(self.bot.db, ctx.guild.id)
        embed = info_embed(
            "⭐ スターボードの一覧",
            f"転載対象 {len(allowed)} 件 / 転載済み {await starboard_service.count_entries(self.bot.db, ctx.guild.id)} 件"
            f"（絵文字 {config.emoji}・しきい値 {config.threshold} 個）",
        )
        if not allowed:
            field(embed, "転載対象", "なし（`/starboard allow` で許可してください）", inline=False)
        for channel_id in allowed[:LIST_ALLOWED_LIMIT]:
            channel = ctx.guild.get_channel(channel_id)
            if channel is None:
                status = "⚠️ 見つかりません"
            else:
                problem = self._target_problem(channel, ctx.guild)
                status = f"⚠️ {problem}" if problem else "✅ 転載できます"
            field(embed, _mention_channel(channel_id), _clip(status, 1024), inline=False)
        if len(allowed) > LIST_ALLOWED_LIMIT:
            field(embed, "ほか", f"{len(allowed) - LIST_ALLOWED_LIMIT} 件は表示していません。", inline=False)
        if entries:
            lines = []
            for entry in entries[:LIST_ENTRY_LIMIT]:
                jump = (
                    f"https://discord.com/channels/{entry.guild_id}/{entry.source_channel_id}/{entry.source_message_id}"
                )
                lines.append(f"[{entry.star_count} 個]({jump}) ・ <#{entry.source_channel_id}>")
            field(embed, "最近の転載", "\n".join(lines), inline=False)
            if len(entries) > LIST_ENTRY_LIMIT:
                field(embed, "ほか", f"{len(entries) - LIST_ENTRY_LIMIT} 件は表示していません。", inline=False)
        await self._reply(ctx, embed)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Starboard(bot))
