"""コントロールパネルの操作（ボタン・セレクト）と Modal 提出の処理。"""

from __future__ import annotations

import logging
from typing import Any, cast

import discord
from discord.ext import commands

from cogs.ui import error_embed, info_embed, success_embed, warning_embed
from services import tempvoice as tempvoice_service

from .base import TempVoiceBase
from .constants import MODAL_LIMIT, MODAL_LIMIT_INPUT, MODAL_RENAME, MODAL_RENAME_INPUT
from .embeds import owner_label
from .views import TempVoiceLimitModal, TempVoiceRenameModal, extract_modal_value

logger = logging.getLogger(__name__)


class PanelActionsMixin(TempVoiceBase):
    """パネル操作の権限検証と、ロック・人数制限・部屋名・譲渡・キックの実行。"""

    async def handle_panel_action(self, interaction: discord.Interaction, action: str) -> None:
        """コントロールパネルのボタン・セレクトを処理する（押すたびに権限を検証する）。"""
        guild = interaction.guild
        if guild is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        if interaction.user.bot:
            await self.respond(interaction, error_embed("操作できません", "Bot のアカウントは操作できません。"))
            return
        message = interaction.message
        if message is None:
            await self.respond(interaction, error_embed("操作できません", "このパネルは操作できません。"))
            return
        if action in {"lock", "hide", "claim", "transfer", "kick"}:
            # 権限の上書き・チャンネル編集は 3 秒を超えることがあるため、先に応答を保留する
            # （Modal を開く limit / rename は保留できないので、そのまま返す）。
            await self.defer(interaction)
        found = await tempvoice_service.get_room_by_panel(self.bot.db, message.id)
        if found is None or found.guild_id != guild.id:
            # 別のギルドのパネル（メッセージ ID の取り違え）では操作させない。
            await self.respond(
                interaction,
                warning_embed(
                    "この部屋は終了しました", "パネルの部屋はすでに削除されています。ハブ VC から入り直してください。"
                ),
            )
            return
        # 同じ部屋の操作（ロックと非表示の同時押し・譲渡など）を直列化し、判断に使う状態を
        # ロックの中で読み直す（古い状態から両方を上書きして片方が消えるのを防ぐ）。
        async with self._room_lock(found.channel_id):
            room = await tempvoice_service.get_room(self.bot.db, found.channel_id)
            if room is None:
                await self.respond(
                    interaction,
                    warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。"),
                )
                return
            channel = guild.get_channel(room.channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
                return
            actor = interaction.user
            is_owner = actor.id == room.owner_id
            can_manage = isinstance(actor, discord.Member) and actor.guild_permissions.manage_channels
            if action == "claim":
                await self.handle_claim(interaction, guild, room, channel)
                return
            if not (is_owner or can_manage):
                await self.respond(
                    interaction,
                    error_embed(
                        "操作できません", "この部屋の設定を変えられるのは部屋主と「チャンネルを管理」を持つ人だけです。"
                    ),
                )
                return
            if action == "lock":
                await self.toggle_flag(interaction, guild, room, channel, "locked")
            elif action == "hide":
                await self.toggle_flag(interaction, guild, room, channel, "hidden")
            elif action == "limit":
                await self.open_limit_modal(interaction, room)
            elif action == "rename":
                await self.open_rename_modal(interaction, room)
            elif action == "transfer":
                await self.handle_transfer(interaction, guild, room, channel)
            elif action == "kick":
                await self.handle_kick(interaction, guild, room, channel)
            else:  # pragma: no cover - 未知の操作
                await self.respond(interaction, error_embed("操作できません", "この操作には対応していません。"))

    async def handle_claim(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
    ) -> None:
        """部屋主がいない部屋で「部屋主になる」を押した人へ譲る。"""
        members = self.human_members(channel)
        ids = {member.id for member in members}
        actor = interaction.user
        if room.owner_id in ids:
            await self.respond(
                interaction,
                error_embed("操作できません", f"この部屋には部屋主（{owner_label(guild, room.owner_id)}）がいます。"),
            )
            return
        if actor.id not in ids:
            await self.respond(
                interaction,
                error_embed(
                    "操作できません",
                    "部屋主になれるのは、いまこの部屋にいる人だけです。先にボイスチャンネルへ入ってください。",
                ),
            )
            return
        try:
            claimed = await tempvoice_service.claim_owner(
                self.bot.db, room.channel_id, actor.id, expected_owner_id=room.owner_id
            )
        except ValueError as error:
            await self.respond(interaction, error_embed("部屋主になれません", str(error)))
            return
        if not claimed:
            await self.respond(interaction, warning_embed("譲れませんでした", "ほかの人が先に部屋主になりました。"))
            return
        updated = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        if updated is None:
            await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
            return
        synced = await self.sync_owner_overwrites(guild, updated, previous_owner_id=room.owner_id, channel=channel)
        if synced is None:
            await self.respond(
                interaction,
                warning_embed(
                    "部屋主は変わりましたが、権限を付け替えられませんでした",
                    "Bot に「ロールの管理」の権限があるか確認してください（部屋主は変わりました）。",
                ),
            )
            return
        updated = synced
        await self.edit_panel(interaction, guild, updated, channel, member_count=len(members))
        await self.respond(interaction, success_embed("部屋主になりました", "この部屋の設定を変更できます。"))
        await self.record(
            guild,
            "tempvoice_transfer",
            actor=actor,
            detail={"channel_id": room.channel_id, "from": room.owner_id, "to": actor.id, "reason": "claim"},
        )

    async def toggle_flag(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
        flag: str,
    ) -> None:
        """ロック・非表示を切り替え、@everyone の上書きを付け直す。"""
        if problem := self.overwrite_permission_problem(guild):
            await self.respond(interaction, error_embed("変更できません", problem))
            return
        current = bool(getattr(room, flag))
        updates = {"locked": room.locked, "hidden": room.hidden}
        updates[flag] = not current
        locked, hidden = updates["locked"], updates["hidden"]
        # 前の部屋主の許可を戻せなかった分があれば、ここで再試行する。
        saved_overwrites = await self.retry_pending_restore(guild, room, channel)
        try:
            saved = await self.apply_overwrites(
                guild,
                channel,
                owner_id=room.owner_id,
                locked=locked,
                hidden=hidden,
                saved=saved_overwrites,
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("部屋の権限を変更できませんでした guild=%s channel=%s", guild.id, room.channel_id)
            await self.respond(
                interaction,
                error_embed("変更できません", "Bot に「ロールの管理」と「チャンネルを管理」の権限が必要です。"),
            )
            return
        updated = await tempvoice_service.update_room(
            self.bot.db, room.channel_id, locked=locked, hidden=hidden, saved_overwrites=saved
        )
        if updated is None:
            await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
            return
        await self.edit_panel(interaction, guild, updated, channel)
        if flag == "locked":
            title = "🔒 ロックしました" if locked else "🔓 ロックを解除しました"
            if locked:
                body = (
                    "「@everyone」の接続を拒否しました（部屋主には個別に許可しています）。"
                    "ロールやカテゴリの設定で「接続」を許可されている人は、そのまま参加できます。"
                )
            elif hidden:
                body = "ロックを解除しました。非表示のままなので、まだ一覧に出ず、参加もできません（「表示に戻す」で公開されます）。"
            else:
                body = "誰でも参加できるようになりました（元の権限の設定に戻しました）。"
        else:
            title = "🙈 非表示にしました" if hidden else "👁 一覧に表示しました"
            body = (
                "チャンネル一覧から隠れます（部屋主だけが見られます）。" if hidden else "チャンネル一覧に表示されます。"
            )
        await self.respond(interaction, success_embed(title, body))
        await self.record(
            guild,
            "tempvoice_update",
            actor=interaction.user,
            detail={"channel_id": room.channel_id, flag: not current},
        )

    async def open_limit_modal(self, interaction: discord.Interaction, room: tempvoice_service.TempRoom) -> None:
        if interaction.guild is not None:
            self._modal_rooms[(interaction.guild.id, interaction.user.id)] = room.channel_id
        await interaction.response.send_modal(TempVoiceLimitModal(current=room.user_limit))

    async def open_rename_modal(self, interaction: discord.Interaction, room: tempvoice_service.TempRoom) -> None:
        if interaction.guild is not None:
            self._modal_rooms[(interaction.guild.id, interaction.user.id)] = room.channel_id
        await interaction.response.send_modal(TempVoiceRenameModal(current=room.name))

    async def handle_limit_submit(self, interaction: discord.Interaction, value: str) -> None:
        """人数制限の Modal 提出（`on_interaction` から受け取る）。"""
        guild = interaction.guild
        if guild is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        await self.defer(interaction)
        found = await self.room_for_modal(interaction)
        if found is None:
            await self.respond(
                interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
            )
            return
        # ボタン操作と同じ部屋ロックの中で、部屋と操作者を確かめ直す（提出を待つ間に
        # 譲渡が終わっていたら、もう部屋主ではないので拒否する）。
        async with self._room_lock(found.channel_id):
            room = await tempvoice_service.get_room(self.bot.db, found.channel_id)
            if room is None:
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            channel = guild.get_channel(room.channel_id)
            if not await self.verify_operator(interaction, guild, room):
                return
            try:
                limit = tempvoice_service.validate_user_limit(value)
            except ValueError as error:
                await self.respond(interaction, error_embed("変更できません", str(error)))
                return
            if not isinstance(channel, discord.VoiceChannel):
                await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
                return
            try:
                await channel.edit(user_limit=limit, reason=f"人数制限の変更（{interaction.user}）")
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("人数制限を変更できませんでした guild=%s channel=%s", guild.id, room.channel_id)
                await self.respond(
                    interaction,
                    error_embed("変更できません", "Discord 側で変更に失敗しました。時間をおいてお試しください。"),
                )
                return
            updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, user_limit=limit)
            if updated is None:
                # 編集の直後に一括削除が走った（行がもう無い）。成功を返さず、記録もしない。
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            await self.refresh_panel(guild, updated, channel=channel)
            await self.respond(
                interaction,
                success_embed("人数制限を変更しました", "無制限" if not limit else f"{limit} 人まで参加できます。"),
            )
            await self.record(
                guild,
                "tempvoice_update",
                actor=interaction.user,
                detail={"channel_id": room.channel_id, "user_limit": limit},
            )

    async def handle_rename_submit(self, interaction: discord.Interaction, value: str) -> None:
        """部屋名の Modal 提出（`on_interaction` から受け取る）。"""
        guild = interaction.guild
        if guild is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        await self.defer(interaction)
        found = await self.room_for_modal(interaction)
        if found is None:
            await self.respond(
                interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
            )
            return
        async with self._room_lock(found.channel_id):
            room = await tempvoice_service.get_room(self.bot.db, found.channel_id)
            if room is None:
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            channel = guild.get_channel(room.channel_id)
            if not await self.verify_operator(interaction, guild, room):
                return
            name = tempvoice_service.sanitize_room_name(value)
            if not isinstance(channel, discord.VoiceChannel):
                await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
                return
            try:
                await channel.edit(name=name, reason=f"部屋名の変更（{interaction.user}）")
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("部屋名を変更できませんでした guild=%s channel=%s", guild.id, room.channel_id)
                await self.respond(
                    interaction,
                    error_embed("変更できません", "Discord 側で変更に失敗しました。時間をおいてお試しください。"),
                )
                return
            updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, name=name)
            if updated is None:
                # 編集の直後に一括削除が走った（行がもう無い）。成功を返さず、記録もしない。
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            await self.refresh_panel(guild, updated, channel=channel)
            await self.respond(interaction, success_embed("部屋名を変更しました", f"新しい名前: **{name}**"))
            await self.record(
                guild, "tempvoice_update", actor=interaction.user, detail={"channel_id": room.channel_id, "name": name}
            )

    async def handle_transfer(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
    ) -> None:
        """セレクトで選んだ人へ部屋主を譲る。"""
        target_id = self.selected_user_id(interaction)
        members = self.human_members(channel)
        ids = {member.id for member in members}
        if target_id is None or target_id not in ids:
            await self.respond(interaction, error_embed("譲れません", "譲れるのは、いまこの部屋にいる人だけです。"))
            return
        if target_id == room.owner_id:
            await self.respond(interaction, info_embed("そのままです", "選んだ人はすでに部屋主です。"))
            return
        try:
            claimed = await tempvoice_service.claim_owner(
                self.bot.db, room.channel_id, target_id, expected_owner_id=room.owner_id
            )
        except ValueError as error:
            await self.respond(interaction, error_embed("譲れません", str(error)))
            return
        if not claimed:
            await self.respond(interaction, warning_embed("譲れませんでした", "ほかの人が先に部屋主を変えました。"))
            return
        updated = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        if updated is None:
            await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
            return
        synced = await self.sync_owner_overwrites(guild, updated, previous_owner_id=room.owner_id, channel=channel)
        if synced is None:
            await self.respond(
                interaction,
                warning_embed(
                    "部屋主は変わりましたが、権限を付け替えられませんでした",
                    "Bot に「ロールの管理」の権限があるか確認してください（部屋主は変わりました）。",
                ),
            )
            return
        updated = synced
        await self.edit_panel(interaction, guild, updated, channel)
        await self.respond(
            interaction,
            success_embed("部屋主を譲りました", f"新しい部屋主: {owner_label(guild, target_id)}"),
        )
        await self.record(
            guild,
            "tempvoice_transfer",
            actor=interaction.user,
            detail={"channel_id": room.channel_id, "from": room.owner_id, "to": target_id, "reason": "transfer"},
        )

    async def handle_kick(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
    ) -> None:
        """セレクトで選んだ人を部屋から出す（ボイスチャンネルから切断する）。"""
        target_id = self.selected_user_id(interaction)
        target = guild.get_member(target_id) if target_id is not None else None
        if target is None:
            await self.respond(interaction, error_embed("出せません", "選んだ人が見つかりません。"))
            return
        if target.id == room.owner_id:
            await self.respond(interaction, error_embed("出せません", "部屋主は部屋から出せません。"))
            return
        if target.bot:
            await self.respond(interaction, error_embed("出せません", "Bot は部屋から出せません。"))
            return
        if getattr(target.voice, "channel", None) != channel:
            await self.respond(interaction, error_embed("出せません", "選んだ人はこの部屋にいません。"))
            return
        try:
            await target.move_to(None, reason=f"自動ボイスチャンネル: 部屋主による退出（{interaction.user}）")
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("部屋から出せませんでした guild=%s user=%s", guild.id, target.id)
            await self.respond(
                interaction,
                error_embed("出せません", "Bot に「メンバーを移動」の権限がないか、Discord 側で失敗しました。"),
            )
            return
        await self.respond(
            interaction, success_embed("部屋から出しました", f"{target.display_name} を退出させました。")
        )
        await self.record(
            guild,
            "tempvoice_kick",
            actor=interaction.user,
            detail={"channel_id": room.channel_id, "target_id": target.id},
        )

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Modal の提出を、登録の寿命に依存せず受け付ける（検証と同じ方針）。"""
        if interaction.type is not discord.InteractionType.modal_submit:
            return
        data = cast(dict[str, Any], interaction.data) if isinstance(interaction.data, dict) else {}
        custom_id = data.get("custom_id")
        if custom_id == MODAL_LIMIT:
            value = extract_modal_value(data.get("components"), MODAL_LIMIT_INPUT)
            if value is not None:
                await self.handle_limit_submit(interaction, value)
        elif custom_id == MODAL_RENAME:
            value = extract_modal_value(data.get("components"), MODAL_RENAME_INPUT)
            if value is not None:
                await self.handle_rename_submit(interaction, value)
