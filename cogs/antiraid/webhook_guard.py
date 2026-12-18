"""外部 Bot・Webhook の投稿監視（強いシグナルの検知・削除・Webhook 自動削除・編集の追跡）。"""

from __future__ import annotations

import logging
from typing import Any, cast

import discord
from discord.ext import commands

from cogs.ui import field, warning_embed
from services import bot_guard, detections, tuning
from services.guild_settings import GuildSettings, get_settings

from .bot_add_guard import BotGuardMixin
from .constants import _describe_guard_actions
from .helpers import _message_changed, _message_scan_text, _message_webhook_id, _PayloadMessage

logger = logging.getLogger(__name__)


class WebhookGuardMixin(BotGuardMixin):
    """外部 Bot・Webhook の投稿監視と、編集イベントからの再判定。"""

    def _guard_channel_exempt(self, message: discord.Message, settings: GuildSettings) -> bool:
        """監視しないチャンネル（スレッドは親も照合）か。"""
        exempt = settings.bot_guard_exempt_channel_set
        if not exempt:
            return False
        channel_ids = {message.channel.id}
        parent_id = getattr(message.channel, "parent_id", None)
        if parent_id is not None:
            channel_ids.add(int(parent_id))
        return bool(channel_ids & exempt)

    def _guard_source_allowed(
        self,
        message: discord.Message,
        settings: GuildSettings,
        webhook_id: int | None,
    ) -> bool:
        """許可リストにある送信元か。

        スラッシュコマンドへの Bot の応答には `webhook_id`（アプリ ID）が付くため、
        Webhook の許可だけではなく Bot の許可（`author.id`）でも許可する。
        """
        if webhook_id is not None and int(webhook_id) in settings.allowed_webhook_id_set:
            return True
        return message.author.id in settings.allowed_bot_id_set

    async def _resolve_channel(self, guild: discord.Guild, channel_id: int) -> Any:
        """チャンネル・スレッドをキャッシュから探し、無ければ取得する。"""
        channel = guild.get_channel(channel_id)
        if channel is not None:
            return channel
        get_thread = getattr(guild, "get_thread", None)
        if get_thread is not None:
            thread = get_thread(channel_id)
            if thread is not None:
                return thread
        try:
            return await self.bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    def _can_delete_message(self, message: discord.Message) -> bool:
        """このチャンネルで投稿を削除できるか（実効権限で確認）。"""
        me = getattr(message.guild, "me", None) if message.guild is not None else None
        return self._channel_permission(message.channel, me, "manage_messages")

    async def _delete_webhook(self, message: discord.Message, *, hits: int) -> bool:
        """許可外 Webhook を削除する（チャンネルの実効権限と同じギルドの Webhook かを確認してから）。"""
        guild = message.guild
        webhook_id = _message_webhook_id(message)
        if guild is None or webhook_id is None:
            return False
        me = getattr(guild, "me", None)
        if not self._channel_permission(message.channel, me, "manage_webhooks"):
            return False
        # 取得の間に設定が変わっていたら削除しない。
        settings = await get_settings(self.bot.db, guild.id)
        if settings.dry_run or not settings.webhook_auto_delete_enabled:
            return False
        try:
            webhook = await self.bot.fetch_webhook(webhook_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("Webhook の取得に失敗しました guild=%s webhook=%s", guild.id, webhook_id)
            return False
        if getattr(webhook, "guild_id", None) != guild.id:
            logger.warning("別ギルドの Webhook は削除しません guild=%s webhook=%s", guild.id, webhook_id)
            return False
        settings = await get_settings(self.bot.db, guild.id)
        if settings.dry_run or not settings.webhook_auto_delete_enabled:
            return False
        try:
            await webhook.delete(reason=f"荒らし対策: 許可外 Webhook の繰り返し違反（{hits} 回）")
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("Webhook の削除に失敗しました guild=%s webhook=%s", guild.id, webhook_id)
            return False
        return True

    async def _guard_external_message(self, message: discord.Message) -> None:
        """外部 Bot・Webhook の投稿を、強いシグナル（招待・全体メンション・大量メンション）だけで止める。"""
        if message.guild is None:
            return
        guild = message.guild
        settings = await get_settings(self.bot.db, guild.id)
        if not settings.bot_webhook_guard_enabled or self._guard_channel_exempt(message, settings):
            return
        webhook_id = _message_webhook_id(message)
        is_webhook = webhook_id is not None
        if self._guard_source_allowed(message, settings, webhook_id):
            return
        own_invite_codes, invites_verified = await self._own_invite_codes(guild)
        if not invites_verified:
            # 招待一覧を取得できない間は招待での検知ができない。黙って監視が弱くならないよう警告する。
            logger.warning(
                "招待一覧を取得できないため、外部 Bot/Webhook の招待検知を一時的に無効にしています guild=%s",
                guild.id,
            )
        signals = bot_guard.strong_signals(
            _message_scan_text(message),
            mention_count=len(message.mentions) + len(message.role_mentions),
            everyone=message.mention_everyone,
            own_invite_codes=own_invite_codes,
            include_invites=invites_verified,
        )
        if not signals:
            return
        # 招待一覧の取得中に設定が変わっていたら、最新の設定で判断し直す（古い判定で削除しない）。
        # 招待コードは 5 分キャッシュ（`_own_invite_codes`）を使い回し、ここでは取り直さない
        # （削除してよいかの判断に使うのは設定の有効/除外/許可リストなので、最新設定の再確認で足りる）。
        settings = await get_settings(self.bot.db, guild.id)
        if not settings.bot_webhook_guard_enabled or self._guard_channel_exempt(message, settings):
            return
        if self._guard_source_allowed(message, settings, webhook_id):
            return
        target_id = int(webhook_id) if webhook_id is not None else message.author.id
        kind = bot_guard.KIND_WEBHOOK if is_webhook else bot_guard.KIND_BOT_MESSAGE
        rule = "botguard:" + bot_guard.signal_rule(signals)
        detail = " / ".join(signal.detail for signal in signals if signal.detail)
        dry_run = settings.dry_run
        performed: list[str] = []
        failed: list[str] = []
        recorded = False
        event_id = 0
        message_id = getattr(message, "id", None)
        if dry_run:
            # 同じメッセージの再編集で回数が増えないよう、記録済みかは読み取りで確認する。
            duplicate = bool(
                message_id is not None
                and await bot_guard.has_message_event(self.bot.db, guild_id=guild.id, message_id=int(message_id))
            )
            prior_hits = await bot_guard.count_events(
                self.bot.db,
                guild_id=guild.id,
                kind=kind,
                target_id=target_id,
                window_hours=tuning.ANTIBOT_REPEAT_WINDOW_HOURS,
            )
            hits = prior_hits if duplicate else prior_hits + 1
            can_delete = self._can_delete_message(message)
            planned = ["delete"] if can_delete else []
            if is_webhook and bot_guard.should_delete_webhook(
                allowed=False,
                hits=hits,
                auto_delete_enabled=settings.webhook_auto_delete_enabled,
                dry_run=False,
            ):
                planned.append("webhook_delete")
            # 実行しなかった予定も検知履歴に残す（お試し監視で何が起きるか分かるように）。
            action = "dry_run:" + "+".join(planned) if planned else "dry_run"
            preview = (
                f"本番なら: {_describe_guard_actions(planned)}"
                if planned
                else "処罰せずログのみ（できる処置がありません）"
            )
        else:
            # 件数の確認と記録を 1 トランザクションで行う（同時投稿でも escalation を取りこぼさない）。
            # 同じメッセージは一意なので、投稿と編集が同時に届いても 1 回だけ数える。
            event_id, hits, recorded = await bot_guard.record_violation(
                self.bot.db,
                guild_id=guild.id,
                kind=kind,
                target_id=target_id,
                actor_id=message.author.id,
                channel_id=message.channel.id,
                message_id=message_id,
                window_hours=tuning.ANTIBOT_REPEAT_WINDOW_HOURS,
            )
            if not recorded:
                logger.debug("同じメッセージの違反は記録済みです guild=%s message=%s", guild.id, message_id)
            if self._can_delete_message(message):
                try:
                    await message.delete()
                    performed.append("delete")
                except discord.HTTPException:
                    failed.append("投稿の削除に失敗しました")
            else:
                failed.append("投稿を削除できませんでした（メッセージ管理の権限がありません）")
            if is_webhook and bot_guard.should_delete_webhook(
                allowed=False,
                hits=hits,
                auto_delete_enabled=settings.webhook_auto_delete_enabled,
                dry_run=False,
            ):
                if await self._delete_webhook(message, hits=hits):
                    performed.append("webhook_delete")
                else:
                    failed.append("Webhook の削除に失敗しました")
            action = "+".join(performed) if performed else "failed"
            if recorded and event_id:
                # 同じメッセージの再配信で、成功した記録を失敗で上書きしない。
                await bot_guard.set_event_detail(self.bot.db, event_id, action)
            preview = _describe_guard_actions(performed)

        if dry_run or recorded:
            # 同じメッセージの編集で検知件数が増えないようにする（ドライランは毎回残す）。
            await detections.record(
                self.bot.db,
                guild_id=guild.id,
                user_id=target_id,
                rule=rule,
                heat=0.0,
                action=action,
                dry_run=dry_run,
                channel_id=message.channel.id,
                message_id=message_id,
            )
        title = "🧹 外部 Bot/Webhook の投稿を検知（お試し監視）" if dry_run else "🧹 外部 Bot/Webhook の投稿を検知"
        source = f"Webhook（`{webhook_id}`）" if is_webhook else f"Bot: {message.author.mention}"
        embed = warning_embed(title, f"送信元: {source}")
        field(embed, "検知項目", detail or rule, inline=False)
        field(embed, "動作", preview, inline=False)
        if failed:
            field(embed, "未実行・失敗", "\n".join(failed), inline=False)
        await self._send_guard_log(guild, settings, embed)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """外部 Bot・Webhook が投稿を編集して荒らしのシグナルを入れた場合も監視する。

        `on_message_edit` はキャッシュにあるメッセージしか届かないため、再起動前の投稿や
        キャッシュから落ちた投稿・スレッドも拾える `on_raw_message_edit` を使う。
        `payload.message` は discord.py 2.5 以降にしか無いので使わず、payload のデータと
        取得したメッセージだけで判定する（部分更新で著者が省略されても取得して確認する）。
        """
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        data = cast(dict[str, Any], payload.data or {})
        author_data = data.get("author") or {}
        cached = getattr(payload, "cached_message", None)
        known_bot = bool(author_data.get("bot") or data.get("webhook_id"))
        if cached is not None:
            if self.bot.user is not None and cached.author.id == self.bot.user.id:
                return
            known_bot = known_bot or bool(cached.author.bot) or _message_webhook_id(cached) is not None
        # 著者が分かっていて人間の編集なら、取得せずに終わる。
        if "author" in data and not known_bot:
            return
        # 監視していないギルドでは、チャンネル・メッセージの取得（Discord の REST 枠）を使わない。
        settings = await get_settings(self.bot.db, guild.id)
        if not settings.bot_webhook_guard_enabled:
            return
        channel = await self._resolve_channel(guild, payload.channel_id)
        if channel is None:
            return
        try:
            message: Any = await channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            # 履歴を読む権限が無いチャンネルでも、payload が完全なら投稿の削除だけは行える。
            if not data.get("author"):
                return
            webhook_id = data.get("webhook_id")
            if webhook_id is None and cached is not None:
                webhook_id = _message_webhook_id(cached)
            # 通常の Bot は `member`（サーバー内のメンバー情報）を持つ。Webhook の投稿には付かない。
            regular_bot = bool((data.get("author") or {}).get("bot")) and data.get("member") is not None
            if webhook_id is None and "webhook_id" not in data and not regular_bot and cached is None:
                # Webhook かどうか確認できない（許可済み Webhook かもしれない）ときは、
                # 推測で消さずに何もしない。
                logger.info(
                    "送信元を確認できない編集のため、処置しません guild=%s message=%s", guild.id, payload.message_id
                )
                return
            message = _PayloadMessage(
                guild=guild,
                channel=channel,
                message_id=payload.message_id,
                data=data,
                webhook_id=webhook_id,
            )
        if self.bot.user is not None and message.author.id == self.bot.user.id:
            return
        if not (message.author.bot or _message_webhook_id(message) is not None):
            return
        if cached is not None and isinstance(message, discord.Message) and not _message_changed(cached, message):
            return  # 本文・Embed・メンションが変わらない編集（ピン留めなど）
        await self._guard_external_message(message)
