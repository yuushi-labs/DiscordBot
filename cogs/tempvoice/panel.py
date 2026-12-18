"""部屋主用コントロールパネルの投稿・更新・削除。"""

from __future__ import annotations

import logging
from typing import Any

import discord

from services import tempvoice as tempvoice_service

from .base import TempVoiceBase
from .embeds import panel_embed
from .views import TempVoicePanelView

logger = logging.getLogger(__name__)


class PanelMixin(TempVoiceBase):
    """パネルの投稿先の解決・送信・更新・削除（失敗時は部屋主へ DM で知らせる）。"""

    async def post_panel(
        self,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        settings: tempvoice_service.TempVoiceSettings,
    ) -> tempvoice_service.TempRoom | None:
        """部屋主用のコントロールパネルを投稿し、位置を記録する（更新後の部屋を返す）。

        呼び出し側が、投稿したパネルの位置を持った部屋で続き（移動・失敗時の取り消し）を
        行えるようにする（投稿だけして位置を渡さないと、取り消しでパネルが残る）。
        送信したあとの DB 更新に失敗したときは、そのパネルを消してロールバックし、`None` を返す
        （位置を記録できていないのに、操作できない部屋へ移動させない）。
        """
        channel = guild.get_channel(settings.panel_channel_id) if settings.panel_channel_id else None
        owner = await self.member_or_none(guild, room.owner_id)
        if channel is not None and not self.panel_visible_to(channel, owner):
            logger.info(
                "投稿先が部屋主から見えないため、別の投稿先を探します guild=%s channel=%s",
                guild.id,
                getattr(channel, "id", None),
            )
            channel = None
        if channel is None:
            # 投稿先が消えている・部屋主から見えないなら、ハブ VC のカテゴリのテキストチャンネルを使う。
            channel = self.fallback_panel_channel(guild, settings, owner=owner)
        if not isinstance(channel, discord.TextChannel):
            logger.warning("コントロールパネルの投稿先が見つかりません guild=%s", guild.id)
            await self.notify_panel_problem(owner)
            return room
        embed = panel_embed(room, guild=guild)
        message = await self.send_panel(channel, embed, room)
        if message is None:
            fallback = self.fallback_panel_channel(guild, settings, owner=owner)
            if fallback is not None and fallback.id != channel.id:
                channel, message = fallback, await self.send_panel(fallback, embed, room)
        if message is None:
            logger.warning("コントロールパネルを送信できませんでした guild=%s channel=%s", guild.id, channel.id)
            # 投稿先が無い・部屋主から見えないと操作できないため、作った本人に知らせる。
            await self.notify_panel_problem(owner)
            return room
        try:
            updated = await tempvoice_service.update_room(
                self.bot.db,
                room.channel_id,
                control_channel_id=channel.id,
                control_message_id=message.id,
            )
        except Exception:  # noqa: BLE001 - DB の失敗で、DB に紐づかないパネルを残さない
            logger.exception(
                "パネルの位置を記録できませんでした（送ったパネルを片付けます） guild=%s channel=%s",
                guild.id,
                room.channel_id,
            )
            # 書き込みが実は通っていた場合に、記録済みのパネルを消さないよう読み直す。
            updated = await self.recorded_room(room, message)
            if updated is not None:
                return updated
            await self.discard_panel_message(channel, message)
            return None
        if updated is None:
            # 部屋の行が消えていた（`WHERE` が 1 行も更新しなかった）。送ったパネルは紐づけ先が無い。
            logger.warning(
                "パネルの位置を記録できませんでした（部屋の行がありません） guild=%s channel=%s",
                guild.id,
                room.channel_id,
            )
            await self.discard_panel_message(channel, message)
            return None
        return updated

    async def recorded_room(self, room: tempvoice_service.TempRoom, message: Any) -> tempvoice_service.TempRoom | None:
        """書き込みのあとに例外が出たとき、そのパネルが記録として残っているかを確かめる。"""
        try:
            recorded = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        except Exception:  # noqa: BLE001 - 読み直せないときは、孤児を残さない側に倒す
            logger.warning("パネルの記録を確かめられませんでした guild=%s channel=%s", room.guild_id, room.channel_id)
            return None
        if recorded is not None and recorded.has_panel and recorded.control_message_id == int(message.id):
            return recorded
        return None

    async def discard_panel_message(self, channel: Any, message: Any) -> None:
        """DB に紐づけられなかったパネルを消す（孤児を残さない）。

        消せないときは、後から手で片付けられるようにチャンネルとメッセージの ID をログに残す。
        """
        try:
            await message.delete()
        except discord.NotFound:
            return  # すでに消えている
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "紐づけられなかったパネルを削除できませんでした（手で削除してください） guild=%s channel=%s message=%s",
                getattr(getattr(channel, "guild", None), "id", None),
                getattr(channel, "id", None),
                getattr(message, "id", None),
            )

    async def notify_panel_problem(self, owner: discord.Member | None) -> None:
        """コントロールパネルを置けなかったことを部屋主に伝える（DM が閉じていても失敗にしない）。"""
        if owner is None:
            return
        await self.notify_member(
            owner,
            "コントロールパネルを置けませんでした",
            "投稿先の権限を確認してください（Bot に「メッセージを送信」「埋め込みリンク」の権限と、"
            "あなたが読めるチャンネルが必要です。管理者に相談してください）。",
        )

    async def send_panel(self, channel: Any, embed: discord.Embed, room: tempvoice_service.TempRoom) -> Any:
        """パネルを 1 枚送る（送れなければ `None`。呼び出し側が代替の投稿先を試す）。"""
        try:
            return await channel.send(
                embed=embed, view=TempVoicePanelView(room), allowed_mentions=discord.AllowedMentions.none()
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.info("パネルを送信できませんでした channel=%s", getattr(channel, "id", None))
            return None

    def panel_visible_to(self, channel: Any, member: discord.Member | None) -> bool:
        """部屋主がその投稿先を見られるか（見えないとパネルを開けず、部屋を操作できない）。"""
        if member is None:
            return False
        permissions = channel.permissions_for(member)
        return bool(getattr(permissions, "view_channel", False))

    def fallback_panel_channel(
        self,
        guild: discord.Guild,
        settings: tempvoice_service.TempVoiceSettings,
        *,
        owner: discord.Member | None = None,
    ) -> discord.TextChannel | None:
        """投稿先が無いときの代替（ハブ VC のカテゴリ内で、Bot も部屋主も使えるテキストチャンネル）。"""
        hub = guild.get_channel(settings.hub_channel_id) if settings.hub_channel_id else None
        category = getattr(hub, "category", None)
        if category is not None:
            for channel in category.text_channels:
                permissions = channel.permissions_for(guild.me)
                if permissions.send_messages and permissions.embed_links and self.panel_visible_to(channel, owner):
                    return channel
        return None

    async def refresh_panel(
        self,
        guild: discord.Guild | None,
        room: tempvoice_service.TempRoom,
        *,
        channel: Any = None,
    ) -> None:
        """パネルの表示を最新にする（失敗しても部屋の操作は成功のまま）。"""
        if guild is None or not room.has_panel:
            return
        control_channel_id = room.control_channel_id
        control_message_id = room.control_message_id
        if control_channel_id is None or control_message_id is None:
            return
        panel_channel = guild.get_channel(control_channel_id)
        if not isinstance(panel_channel, discord.abc.Messageable):
            return
        live = channel if channel is not None else guild.get_channel(room.channel_id)
        count = len(self.human_members(live)) if live is not None else None
        try:
            message = await panel_channel.fetch_message(control_message_id)
            await message.edit(embed=panel_embed(room, guild=guild, member_count=count), view=TempVoicePanelView(room))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("コントロールパネルを更新できませんでした guild=%s channel=%s", guild.id, room.channel_id)

    async def delete_panel(self, guild: discord.Guild, room: tempvoice_service.TempRoom) -> None:
        """部屋と一緒にコントロールパネルを消す（best effort）。"""
        if not room.has_panel:
            return
        control_channel_id = room.control_channel_id
        control_message_id = room.control_message_id
        if control_channel_id is None or control_message_id is None:
            return
        channel = guild.get_channel(control_channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return
        try:
            message = await channel.fetch_message(control_message_id)
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.info(
                "コントロールパネルを削除できませんでした guild=%s message=%s", guild.id, room.control_message_id
            )
