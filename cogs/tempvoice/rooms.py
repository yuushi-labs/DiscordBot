"""ハブ VC への入室での部屋の作成・移動と、退出時の片付け・部屋主の譲渡。"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord.ext import commands

from services import tempvoice as tempvoice_service

from .base import TempVoiceBase
from .constants import ChannelLookup

logger = logging.getLogger(__name__)


class RoomsMixin(TempVoiceBase):
    """入室・退出イベントと、部屋の作成・片付け・部屋主の譲渡。"""

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """ハブ VC への入室で部屋を作り、部屋が空になったら片付ける。"""
        if member.bot or member.guild is None:
            return
        guild = member.guild
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        hub_id = settings.hub_channel_id
        after_channel = getattr(after, "channel", None)
        before_channel = getattr(before, "channel", None)
        if before_channel is not None and after_channel is not None and before_channel.id == after_channel.id:
            return  # ミュート・デフなど、同じチャンネル内の変化
        # 部屋への入室（入った順の記録）。停止中でも、記録がある部屋だけ扱う。
        if (
            after_channel is not None
            and after_channel.id != hub_id
            and getattr(before_channel, "id", None) != after_channel.id
        ):
            await self.handle_room_join(member, after_channel)
        # 部屋からの退出（空になったら片付ける・部屋主を譲る）。
        if before_channel is not None and before_channel.id != hub_id:
            if getattr(after_channel, "id", None) != before_channel.id:
                self.forget_arrival(int(before_channel.id), member.id)
            await self.handle_room_leave(member, before_channel)
        # ハブ VC への入室（部屋を作る）。
        if settings.enabled and after_channel is not None and hub_id is not None and after_channel.id == hub_id:
            await self.handle_hub_join(member, settings)

    async def handle_room_join(self, member: discord.Member, channel: Any) -> bool:
        """部屋への入室を、部屋のロックの中で記録する（空室の削除と競合させない）。

        入室と削除は同じ部屋のロックを取るため、必ずどちらかが先に終わる。

        - 入室が先: その人がいま部屋にいる状態で記録されるので、削除側が直前に
          取り直す人数で見つけ、部屋は消されない。
        - 削除が先: 入室は削除の完了を待ち、記録が無ければ何もしない（消えた部屋に
          対して「入室した」という記録だけを残さない）。この場合その人は Discord 側で
          部屋から外れるため、Bot が部屋を消したままにする状態にはならない。

        入室を記録できたら `True`。
        """
        channel_id = int(channel.id)
        async with self._room_lock(channel_id):
            room = await tempvoice_service.get_room(self.bot.db, channel_id)
            if room is None:
                self.forget_all_arrivals(channel_id)
                return False
            self.note_arrival(channel_id, member)
            return True

    async def handle_hub_join(
        self, member: discord.Member, settings: tempvoice_service.TempVoiceSettings | None = None
    ) -> None:
        """ハブ VC に入った人へ部屋を用意する（すでにあれば移動するだけ）。"""
        guild = member.guild
        if guild is None:
            return
        settings = settings or await tempvoice_service.get_settings(self.bot.db, guild.id)
        if not settings.enabled:
            return
        if problem := self.bot_permission_problem(guild):
            await self.notify_member(member, "部屋を作れません", problem)
            await self.record(
                guild, "tempvoice_denied", actor=member, detail={"reason": "bot_permissions", "problem": problem}
            )
            return
        if problem := self.hub_problem(guild, settings):
            logger.warning("ハブ VC が使えないため部屋を作りません guild=%s: %s", guild.id, problem)
            return
        async with self._user_lock(guild.id, member.id):
            existing = await tempvoice_service.get_room_by_owner(self.bot.db, guild.id, member.id)
            if existing is not None:
                state, channel = await self.lookup_voice_channel(guild, existing.channel_id)
                if state is ChannelLookup.FOUND:
                    if not existing.has_panel:
                        # パネルを置けなかった部屋（権限を直したあとの入り直し）は、ここで置き直す
                        # （パネルの無い部屋のまま移動させると、部屋主が何も操作できなくなる）。
                        refreshed = await self.post_panel(guild, existing, settings)
                        if refreshed is None or not refreshed.has_panel:
                            # 置き直せなかった（投稿先が無い・送信に失敗・記録に失敗）。部屋は残し
                            # （次の入り直しで再試行）、移動はしない。
                            await self.notify_member(
                                member,
                                "部屋を開けませんでした",
                                "コントロールパネルを登録できませんでした。少し待ってから入り直してください。",
                            )
                            return
                        existing = refreshed
                    await self.move_to_room(member, channel, existing)
                    return
                if state is ChannelLookup.MISSING:
                    # チャンネルが消えている記録は捨てて、作り直す。
                    await tempvoice_service.remove_room(self.bot.db, existing.channel_id)
                    self.forget_all_arrivals(existing.channel_id)
                    await self.delete_panel(guild, existing)
                else:
                    # 実在するかもしれない記録は消さない。確かめられないまま 2 つ目の部屋を作ると
                    # 1 人 1 部屋を壊すので、この入室は見送る（次の入室でやり直せる）。
                    logger.warning(
                        "既存の部屋の状態を確認できないため作成しません guild=%s channel=%s",
                        guild.id,
                        existing.channel_id,
                    )
                    await self.notify_member(
                        member,
                        "部屋を確認できませんでした",
                        "いまの部屋の状態を Discord から確認できませんでした。少し待ってから入り直してください。",
                    )
                    return
            async with self._guild_lock(guild.id):
                # 上限の判定から記録までをギルド単位で直列化する（残り 1 室の同時入室で超えない）。
                # 停止・削除と競合したときのために、ロックの中で設定を読み直す。
                live_settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
                if not live_settings.enabled or not live_settings.configured:
                    return
                settings = live_settings
                # カテゴリも、読み直したあとの設定で取り直す（別のカテゴリに変わっていても追従する）。
                # 未設定ならハブ VC のカテゴリを使う（設定の説明と同じ）。
                category = self.resolve_category(guild, settings)
                if settings.category_id is not None and category is None:
                    # 設定されたカテゴリが消えている。未分類のチャンネルとして作らずに中断する
                    # （あとで気づきにくい場所に部屋を作らない）。
                    logger.warning(
                        "部屋を作るカテゴリが見つからないため作成しません guild=%s category=%s",
                        guild.id,
                        settings.category_id,
                    )
                    await self.notify_member(
                        member,
                        "部屋を作れません",
                        "部屋を作るカテゴリが見つかりません（削除された可能性があります）。"
                        "サーバーの管理者に `/tempvoice setup` で設定し直してもらってください。",
                    )
                    await self.record(
                        guild,
                        "tempvoice_denied",
                        actor=member,
                        detail={"reason": "category_missing", "category_id": settings.category_id},
                    )
                    return
                problem = tempvoice_service.creation_problem(
                    owned_rooms=await tempvoice_service.count_owned(self.bot.db, guild.id, member.id),
                    guild_rooms=await tempvoice_service.count_rooms(self.bot.db, guild.id),
                    max_rooms=settings.max_rooms,
                    category_channels=len(category.channels) if category is not None else None,
                    has_category=category is not None,
                    guild_channels=len(guild.channels),
                )
                if problem:
                    await self.notify_member(member, "部屋を作れません", problem)
                    await self.record(
                        guild, "tempvoice_denied", actor=member, detail={"reason": "limit", "problem": problem}
                    )
                    return
                name = tempvoice_service.render_room_name(
                    settings.name_template,
                    user_name=getattr(member, "display_name", None) or str(member),
                    username=getattr(member, "name", None),
                )
                try:
                    channel = await guild.create_voice_channel(
                        name,
                        category=category,
                        user_limit=settings.default_user_limit,
                        reason=f"自動ボイスチャンネル: {member} の部屋",
                    )
                except discord.Forbidden:
                    await self.notify_member(
                        member,
                        "部屋を作れません",
                        "Bot に「チャンネルを管理」の権限がありません。サーバーの管理者に連絡してください。",
                    )
                    await self.record(guild, "tempvoice_denied", actor=member, detail={"reason": "forbidden"})
                    return
                except discord.HTTPException:
                    logger.exception("部屋を作成できませんでした guild=%s user=%s", guild.id, member.id)
                    await self.notify_member(
                        member, "部屋を作れません", "Discord 側で作成に失敗しました。少し待ってから入り直してください。"
                    )
                    await self.record(guild, "tempvoice_denied", actor=member, detail={"reason": "http_error"})
                    return
                try:
                    room = await tempvoice_service.add_room(
                        self.bot.db,
                        guild.id,
                        channel.id,
                        member.id,
                        hub_channel_id=settings.hub_channel_id,
                        name=channel.name,
                        user_limit=settings.default_user_limit,
                    )
                except ValueError:
                    # 同時に入室した別のイベントが先に部屋を作った（一意索引）。作ったばかりの部屋は消す。
                    await self.discard_channel(guild, channel, reason="自動ボイスチャンネル: 二重作成の取り消し")
                    return
                except Exception:  # noqa: BLE001 - DB の失敗で、記録の無い部屋を残さない
                    logger.exception("部屋を記録できませんでした guild=%s channel=%s", guild.id, channel.id)
                    # 記録できなかったことを確かめてから、作ったばかりの部屋を片付ける。
                    if await tempvoice_service.get_room(self.bot.db, channel.id) is None:
                        await self.discard_channel(
                            guild, channel, reason="自動ボイスチャンネル: 記録できなかったため取り消し"
                        )
                    return
            posted_room = await self.post_panel(guild, room, settings)
            if posted_room is None or not posted_room.has_panel:
                # パネルを置けなかった部屋は、部屋主が何も操作できないので作らない
                # （移動してから「操作できない部屋」を残さない）。`post_panel` は投稿先が無い・
                # 送信に失敗したときも、記録の無い部屋を返す（`None` だけを見ると見落とす）。
                await self.notify_member(
                    member,
                    "部屋を作れませんでした",
                    "コントロールパネルを登録できませんでした。少し待ってから入り直してください。",
                )
                await self.discard_channel(
                    guild, channel, reason="自動ボイスチャンネル: パネルを登録できなかったため取り消し"
                )
                return
            room = posted_room
            if not await self.move_to_room(member, channel, room):
                # ハブから別の場所へ移っていた・移動できなかったときは、空の部屋を残さない。
                # Discord 側の削除が成功した（またはすでに無い）ことを確かめてから記録を消す
                # （消せなかったときに記録だけ失うと、起動時の掃除でも見つけられない孤児になる）。
                if not await self.delete_channel(channel, reason="自動ボイスチャンネル: 移動できなかったため取り消し"):
                    logger.warning(
                        "移動できなかった部屋を削除できませんでした（記録を残して次の掃除で再試行します）"
                        " guild=%s channel=%s",
                        guild.id,
                        channel.id,
                    )
                    return
                await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                self.forget_all_arrivals(room.channel_id)
                await self.delete_panel(guild, room)
                return
            await self.record(
                guild,
                "tempvoice_create",
                actor=member,
                detail={"channel_id": channel.id, "name": channel.name},
            )

    async def remove_unsaved_hub(self, guild: discord.Guild, hub: discord.VoiceChannel | None) -> None:
        """設定を保存できなかったときに、この呼び出しで作ったハブ VC だけを片付ける。

        `hub` が `None`（もともとあった VC をハブに選んだ）ときは絶対に消さない。
        保存されているかを確かめ、この VC がハブとして記録されていなければ消す。
        """
        if hub is None:
            return
        try:
            settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        except Exception:  # noqa: BLE001 - 確かめられないときは、保存済みかもしれないハブを消さない
            logger.exception("保存できたか確認できないため、ハブ VC を残します guild=%s channel=%s", guild.id, hub.id)
            return
        if settings.hub_channel_id == int(hub.id):
            return  # 保存されているハブは消さない
        if not await self.delete_channel(hub, reason="自動ボイスチャンネル: 設定を保存できなかったため取り消し"):
            logger.warning("保存できなかったハブ VC を削除できませんでした guild=%s channel=%s", guild.id, hub.id)

    def resolve_category(self, guild: discord.Guild, settings: tempvoice_service.TempVoiceSettings) -> Any:
        """部屋を作るカテゴリを解決する。

        設定されたカテゴリがあればそれ（見つからなければ `None`）。未設定のときは
        ハブ VC のいまのカテゴリを使う（`/tempvoice setup` の「省略するとハブ VC と同じ
        カテゴリ」・Web の空欄「ハブ VC と同じカテゴリ」と同じ扱い）。
        """
        if settings.category_id:
            channel = guild.get_channel(settings.category_id)
            return channel if isinstance(channel, discord.CategoryChannel) else None
        hub = guild.get_channel(settings.hub_channel_id) if settings.hub_channel_id else None
        hub_category = getattr(hub, "category", None)
        return hub_category if isinstance(hub_category, discord.CategoryChannel) else None

    async def move_to_room(
        self, member: discord.Member, channel: discord.VoiceChannel, room: tempvoice_service.TempRoom
    ) -> bool:
        """ハブ VC から自分の部屋へ移動する（移動できたら `True`）。

        作っている間に本人が別の場所へ移っていたら、その場から引き抜かない
        （古いイベントで新しい行動を邪魔しない）。移動できなかったときは `False` を返し、
        呼び出し側が空の部屋を片付ける。
        """
        current = getattr(member.voice, "channel", None)
        if current == channel:
            await self.refresh_panel(member.guild, room)
            return True
        settings = await tempvoice_service.get_settings(self.bot.db, member.guild.id)
        if current is None or current.id != settings.hub_channel_id:
            return False  # もうハブにいない
        try:
            await member.move_to(channel, reason="自動ボイスチャンネル: 自分の部屋へ移動")
        except discord.Forbidden:
            await self.notify_member(
                member,
                "部屋に入れませんでした",
                "Bot に「メンバーを移動」の権限がありません。サーバーの管理者に連絡してください。",
            )
            await self.record(member.guild, "tempvoice_denied", actor=member, detail={"reason": "move_forbidden"})
            return False
        except discord.HTTPException:
            logger.exception("部屋への移動に失敗しました guild=%s user=%s", member.guild.id, member.id)
            await self.notify_member(
                member, "部屋に入れませんでした", "Discord 側で移動に失敗しました。もう一度入り直してください。"
            )
            return False
        await self.refresh_panel(member.guild, room)
        return True

    async def handle_room_leave(self, member: discord.Member, channel: Any) -> None:
        """自動で作った部屋から退出したときの片付け（空室の削除・部屋主の譲渡）。"""
        room = await tempvoice_service.get_room(self.bot.db, int(channel.id))
        if room is None:
            return  # ハブ VC や、自動で作った部屋ではない
        guild = member.guild
        async with self._room_lock(room.channel_id):
            state, live = await self.lookup_voice_channel(guild, room.channel_id)
            if state is ChannelLookup.UNKNOWN:
                # 権限不足・一時的な障害では「もう無い」と決めつけない（記録を残して次の掃除で確かめる）。
                return
            if state is ChannelLookup.MISSING:
                await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                self.forget_all_arrivals(room.channel_id)
                await self.delete_panel(guild, room)
                return
            members = self.human_members(live)
            if members:
                # 譲渡したときは新しい部屋主の記録でパネルを更新する（古い部屋主を出さない）。
                room = await self.reassign_owner_if_needed(guild, room, members) or room
                await self.refresh_panel(guild, room, channel=live)
                return
            # 判断に時間のかかる読み取りは、削除の直前の確認より前に済ませる。
            settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
            if settings.configured and not settings.delete_when_empty:
                return  # 空でも部屋を残す設定（起動時の掃除・上限で管理する）
            if not await self.delete_empty_room(
                guild, room, reason="自動ボイスチャンネル: 全員が退出したため削除", actor=member
            ):
                return

    async def delete_empty_room(
        self,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        *,
        reason: str,
        actor: discord.abc.User | None = None,
    ) -> bool:
        """0 人になった部屋を消す（削除の直前に人数を取り直す・失敗したら記録を残して再試行）。

        チャンネルを消せてから記録を消す（消せなかったときに、記録だけ失って
        誰も掃除できない部屋を残さない）。呼び出し側は部屋のロックを持っている前提。
        """
        state, live = await self.lookup_voice_channel(guild, room.channel_id)
        if state is ChannelLookup.UNKNOWN:
            return False  # 実在するか確かめられない。記録を残して次の掃除に回す
        if state is ChannelLookup.MISSING:
            await tempvoice_service.remove_room(self.bot.db, room.channel_id)
            self.forget_all_arrivals(room.channel_id)
            await self.delete_panel(guild, room)
            return True
        if self.human_members(live):
            return False  # 直前に誰かが入った（消さない）
        # ここまで部屋のロックを持っているので、入室の記録（同じロックを取る）は割り込めない。
        # 人数は gateway のキャッシュ（イベントの発火前に更新される）から見るので、ここより前に
        # 入った人は確実に見つかる。これより後に入る人は、Discord が部屋を消すのと同時になる。
        if not await self.delete_channel(live, reason=reason):
            return False  # 権限不足・一時的な失敗。記録は残して次の掃除で再試行する
        await tempvoice_service.remove_room(self.bot.db, room.channel_id)
        self.forget_all_arrivals(room.channel_id)
        await self.delete_panel(guild, room)
        await self.record(
            guild, "tempvoice_delete", actor=actor, detail={"channel_id": room.channel_id, "reason": reason}
        )
        return True

    async def reassign_owner_if_needed(
        self, guild: discord.Guild, room: tempvoice_service.TempRoom, members: list[discord.Member]
    ) -> tempvoice_service.TempRoom | None:
        """部屋主がいなくなっていれば、残留メンバーのいちばん早い人へ譲る。

        譲ったときは更新後の部屋を返す（呼び出し側はその記録でパネルを更新する）。
        """
        ids = {member.id for member in members}
        if room.owner_id in ids:
            return None
        candidates = tempvoice_service.owner_candidates(
            room.owner_id,
            [(member.id, self.member_join_key(room.channel_id, member)) for member in members],
            owner_still_present=False,
        )
        new_owner: int | None = None
        for candidate_id in candidates:
            # すでに別の部屋の部屋主である人は飛ばす（1 人 1 部屋）。
            if await tempvoice_service.get_room_by_owner(self.bot.db, guild.id, candidate_id) is not None:
                continue
            try:
                claimed = await tempvoice_service.claim_owner(
                    self.bot.db, room.channel_id, candidate_id, expected_owner_id=room.owner_id
                )
            except ValueError:
                continue
            if claimed:
                new_owner = candidate_id
                break
        if new_owner is None:
            return None  # 同時に別の人が譲り受けた・譲れる人がいない
        updated = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        if updated is None:
            return None
        synced = await self.sync_owner_overwrites(
            guild, updated, previous_owner_id=room.owner_id, channel=guild.get_channel(room.channel_id)
        )
        if synced is None:
            logger.warning("部屋主の自動譲渡で権限を付け替えられませんでした channel=%s", room.channel_id)
            return updated
        await self.record(
            guild,
            "tempvoice_transfer",
            actor=guild.get_member(new_owner),
            detail={"channel_id": room.channel_id, "from": room.owner_id, "to": new_owner, "reason": "owner_left"},
        )
        return updated
