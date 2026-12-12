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
権限判定・送信・コマンドだけを持つ（SPEC 9.15）。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import _clip, error_embed, field, info_embed, success_embed, warning_embed
from services import logging as audit_service
from services import starboard as starboard_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 転載先の Embed の色（⭐ の金色）。
EMBED_COLOR = discord.Color.gold()
# Bot 停止中に付いたスターを拾い直すときに見るリアクター数の上限（API 呼び出しを抑える）。
RECONCILE_USER_LIMIT = 200
# `/starboard list` に並べる件数（Embed のフィールド上限 25 に収める）。
LIST_ALLOWED_LIMIT = 10
LIST_ENTRY_LIMIT = 10


def _safe_text(value: Any) -> str:
    """利用者由来の表示名・本文を Embed に入れる前に無害化する。"""
    text = discord.utils.escape_mentions(str(value))
    return discord.utils.escape_markdown(text)


def _mention_channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "未設定"


class Starboard(commands.Cog):
    """リアクションを集めたメッセージを別チャンネルへ紹介するスターボード。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # メッセージ単位のロック（同じメッセージの転載を直列化する）。
        # 値は [ロック, 使用中の数]。使い終わったら片付けて増え続けないようにする。
        self._locks: dict[tuple[int, int], list[Any]] = {}

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        # 永続 View は持たない（確認ボタンを使わない）。将来追加するときは
        # `timeout=None` ＋ 固定 `custom_id` ＋ ここでの `add_view()` が必要（AGENTS.md）。
        return

    async def cog_unload(self) -> None:
        # 実行中の転載は完了まで待たない（送信は短く、失敗したら確保を外して次回に任せる）。
        self._locks.clear()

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
        try:
            if not await starboard_service.has_config(self.bot.db, payload.guild_id):
                return
            await starboard_service.clear_stars(self.bot.db, payload.guild_id, payload.message_id)
        except Exception:
            logger.exception(
                "スターボードのスター記録を片付けられませんでした guild=%s message=%s",
                payload.guild_id,
                payload.message_id,
            )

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
        if not starboard_service.matches_emoji(config.emoji, payload.emoji):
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
        # 自己スター・Bot のリアクションは `qualifies_reactor()` で弾いている。
        await starboard_service.add_star(self.bot.db, guild.id, payload.message_id, payload.user_id, config.emoji)
        async with self._message_lock(guild.id, payload.message_id):
            # ロックを取った後に読み直す（待っている間に別の経路が転載した可能性がある）。
            entry = await starboard_service.get_entry(self.bot.db, guild.id, payload.message_id)
            if entry is not None and entry.posted:
                count = await starboard_service.count_stars(self.bot.db, guild.id, payload.message_id, config.emoji)
                await starboard_service.set_entry_star_count(self.bot.db, guild.id, payload.message_id, count)
                return
            # 送信中の行（別の処理が送信中・落ちた送信）はここでは諦めず、しきい値に届いていれば
            # `_publish()` の確保に任せる（猶予を過ぎた送信中の行は `claim_post()` が取り直す）。
            count = await self._qualified_count(guild, message, config, author_id=author.id)
            if count < config.threshold:
                return
            await self._publish(guild, channel, message, config, count)

    async def _handle_remove(self, payload: Any) -> None:
        target = await self._event_target(payload)
        if target is None:
            return
        guild, config = target
        if not starboard_service.matches_emoji(config.emoji, payload.emoji):
            return
        removed = await starboard_service.remove_star(
            self.bot.db, guild.id, payload.message_id, payload.user_id, config.emoji
        )
        if not removed:
            return
        count = await starboard_service.count_stars(self.bot.db, guild.id, payload.message_id, config.emoji)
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
        await starboard_service.clear_stars(
            self.bot.db, guild.id, payload.message_id, emoji=config.emoji if emoji is not None else None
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
    ) -> int:
        """しきい値の判定に使うスター数（記録済み＋必要なら API から拾い直す）。

        Bot の停止中に付いたスターは記録に無い。記録だけでしきい値に届かないときは、
        メッセージのリアクションから**投稿者本人と Bot を除いた**人を拾い直して記録する
        （拾い直しはしきい値に届きうるときだけ・最大 `RECONCILE_USER_LIMIT` 人まで）。
        """
        count = await starboard_service.count_stars(self.bot.db, guild.id, message.id, config.emoji)
        if count >= config.threshold:
            return count
        reaction = self._matching_reaction(message, config.emoji)
        # `reaction.count` は投稿者・Bot を含む上限値。届かないなら拾い直す必要はない。
        if reaction is None or int(getattr(reaction, "count", 0)) < config.threshold:
            return count
        user_ids: list[int] = []
        try:
            async for user in reaction.users(limit=RECONCILE_USER_LIMIT):
                if starboard_service.qualifies_reactor(
                    reactor_id=getattr(user, "id", None),
                    reactor_is_bot=bool(getattr(user, "bot", False)),
                    author_id=author_id,
                    bot_id=getattr(self.bot.user, "id", None),
                ):
                    user_ids.append(user.id)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "スターボードのリアクションを取得できないため、記録済みのスター数で判定します message=%s",
                message.id,
            )
            return count
        await starboard_service.add_stars(self.bot.db, guild.id, message.id, user_ids, config.emoji)
        return await starboard_service.count_stars(self.bot.db, guild.id, message.id, config.emoji)

    async def _publish(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        message: Any,
        config: starboard_service.StarboardConfig,
        star_count: int,
    ) -> None:
        """転載する。設定・許可・チャンネルの安全性を読み直してから送る。"""
        latest = await starboard_service.get_config(self.bot.db, guild.id)
        if not latest.active or latest.board_channel_id == channel.id:
            return
        if not await starboard_service.is_allowed(self.bot.db, guild.id, channel.id):
            return
        # リアクションを受けてから送るまでの間に非公開化・NSFW 化されていないか、実行直前に再確認する。
        if self._target_problem(channel, guild) is not None:
            return
        board = guild.get_channel(latest.board_channel_id)
        problem = self._board_problem(board, guild)
        if problem is not None:
            logger.warning("スターボードの転載先を使えません guild=%s: %s", guild.id, problem)
            return
        claimed = await starboard_service.claim_post(
            self.bot.db,
            guild.id,
            source_message_id=message.id,
            source_channel_id=channel.id,
            author_id=message.author.id,
            star_count=star_count,
        )
        if not claimed:
            return
        embed = self._post_embed(message, channel, star_count=star_count, emoji=latest.emoji)
        try:
            posted = await board.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "スターボードの転載に失敗しました guild=%s channel=%s message=%s",
                guild.id,
                board.id,
                message.id,
            )
            await starboard_service.release_claim(self.bot.db, guild.id, message.id)
            return
        recorded = await starboard_service.complete_post(
            self.bot.db,
            guild.id,
            message.id,
            board_message_id=posted.id,
            board_channel_id=board.id,
            star_count=star_count,
        )
        if not recorded:
            # 別の経路が先に記録していた（＝二重転載）。自分が送った 1 件を取り消す。
            with suppress(discord.Forbidden, discord.HTTPException):
                await posted.delete()
            return
        logger.info(
            "スターボードに転載しました guild=%s message=%s board=%s stars=%s",
            guild.id,
            message.id,
            posted.id,
            star_count,
        )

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
        """転載元にしてよいチャンネルか（公開・非 NSFW・テキスト）。"""
        if not isinstance(channel, discord.TextChannel):
            return "転載元にはサーバー内のテキストチャンネルを指定してください。"
        if getattr(getattr(channel, "guild", None), "id", None) != guild.id:
            return "このサーバーのチャンネルを指定してください。"
        return starboard_service.channel_problem(
            is_text=True,
            nsfw=bool(getattr(channel, "nsfw", False)),
            everyone_can_view=bool(channel.permissions_for(guild.default_role).view_channel),
        )

    @staticmethod
    def _board_problem(board: Any, guild: discord.Guild) -> str | None:
        """転載先として使えるチャンネルか（テキスト・Bot の送信権限）。"""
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
            for name, label in (("send_messages", "メッセージを送信"), ("embed_links", "埋め込みリンク"))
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
        config = await starboard_service.get_config(self.bot.db, ctx.guild.id)
        allowed = await starboard_service.list_allowed(self.bot.db, ctx.guild.id)
        entries = await starboard_service.count_entries(self.bot.db, ctx.guild.id)
        problems = await self._allowed_problems(ctx.guild)
        await self._reply(
            ctx,
            self._status_embed(config, allowed_count=len(allowed), entry_count=entries, problems=problems),
        )

    # -- 管理者向けコマンド ---------------------------------------------------
    @commands.hybrid_group(
        name="starboard",
        description="リアクションを集めたメッセージを別チャンネルへ紹介するスターボードを管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def starboard_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @starboard_group.command(name="status", description="スターボードの現在の設定を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @starboard_group.command(name="enable", description="スターボードを ON にします（転載先の設定が必要です）。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def enable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await starboard_service.get_config(self.bot.db, ctx.guild.id)
        if config.board_channel_id is None:
            await self._reply(
                ctx,
                error_embed(
                    "転載先が未設定です",
                    "先に `/starboard channel` で転載先のチャンネルを設定してください。",
                ),
            )
            return
        problem = self._board_problem(ctx.guild.get_channel(config.board_channel_id), ctx.guild)
        if problem is not None:
            await self._reply(ctx, error_embed("ON にできません", problem))
            return
        saved = await self._save(ctx, enabled=True)
        if saved is None:
            return
        allowed = await starboard_service.list_allowed(self.bot.db, ctx.guild.id)
        problems = await self._allowed_problems(ctx.guild)
        lines = ["転載先: " + _mention_channel(config.board_channel_id)]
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

    @starboard_group.command(name="disable", description="スターボードを OFF にします（転載済みの投稿は残します）。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        saved = await self._save(ctx, enabled=False)
        if saved is None:
            return
        await self._reply(
            ctx,
            success_embed(
                "⭐ スターボードを OFF にしました",
                "リアクションを数えるのを止めました。すでに転載した投稿はそのまま残しています。",
            ),
        )

    @starboard_group.command(
        name="channel", description="スターボードの転載先チャンネルを設定します（転載対象からは自動で外します）。"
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
        if problem is not None:
            await self._reply(ctx, error_embed("転載先を設定できません", problem))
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
            body += "\n機能は OFF のままです。転載を始めるには `/starboard enable` を実行してください。"
        await self._reply(ctx, success_embed("⭐ 転載先を設定しました", body))

    @starboard_group.command(name="threshold", description="転載に必要なスターの数を設定します。")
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

    @starboard_group.command(name="emoji", description="リアクションに使う絵文字を設定します（既定 ⭐）。")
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

    @starboard_group.command(name="allow", description="転載対象にするチャンネルを許可します（公開・非 NSFW のみ）。")
    @app_commands.describe(channel="転載対象にするテキストチャンネル（省略すると実行したチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def allow_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        target = channel or ctx.channel
        problem = self._target_problem(target, ctx.guild)
        if problem is not None:
            await self._reply(ctx, error_embed("転載対象にできません", problem))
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
            body += "\n機能が OFF のままなので、転載するには `/starboard enable` を実行してください。"
        await self._reply(ctx, success_embed("⭐ 転載対象を許可しました", body))

    @starboard_group.command(name="disallow", description="転載対象からチャンネルを外します。")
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

    @starboard_group.command(name="list", description="転載対象のチャンネルと最近の転載を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def list_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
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
