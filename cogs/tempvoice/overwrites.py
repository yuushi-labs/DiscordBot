"""ロック・非表示のためのチャンネル権限の上書き（控え・適用・解除・譲渡時の付け替え）。"""

from __future__ import annotations

import logging
from typing import Any

import discord

from services import tempvoice as tempvoice_service

from .base import TempVoiceBase

logger = logging.getLogger(__name__)


class OverwritesMixin(TempVoiceBase):
    """`@everyone` と部屋主の、Bot が管理する項目だけを変える権限の上書き。"""

    # ロック・非表示で Bot が管理する権限（これ以外の項目は触らない）。
    EVERYONE_FIELDS: tuple[str, ...] = ("view_channel", "connect")
    OWNER_FIELDS: tuple[str, ...] = ("view_channel", "connect", "speak")

    def _managed_values(
        self, overwrite: discord.PermissionOverwrite | None, fields: tuple[str, ...]
    ) -> dict[str, bool | None]:
        """上書きから、Bot が管理する項目の値だけを取り出す（未設定は `None`）。"""
        if overwrite is None:
            return dict.fromkeys(fields)
        return {name: getattr(overwrite, name) for name in fields}

    @staticmethod
    def _with_values(
        overwrite: discord.PermissionOverwrite | None, values: dict[str, bool | None]
    ) -> discord.PermissionOverwrite:
        """いまの上書きを複製し、指定した項目だけ差し替える（他の権限は保つ）。"""
        merged = (
            discord.PermissionOverwrite(**dict(overwrite)) if overwrite is not None else discord.PermissionOverwrite()
        )
        for name, value in values.items():
            setattr(merged, name, value)
        return merged

    @staticmethod
    def _overwrite_is_empty(overwrite: discord.PermissionOverwrite) -> bool:
        """許可も拒否も無い上書きか（空なら削除してカテゴリの設定に戻す）。"""
        allow, deny = overwrite.pair()
        return allow.value == 0 and deny.value == 0

    def capture_overwrites(
        self, guild: discord.Guild, channel: discord.VoiceChannel, owner_id: int | None
    ) -> dict[str, Any]:
        """ロック・非表示にする前の `@everyone` と部屋主の値を控える（解除で元に戻すため）。"""
        owner = guild.get_member(int(owner_id)) if owner_id is not None else None
        return {
            "everyone": self._managed_values(channel.overwrites_for(guild.default_role), self.EVERYONE_FIELDS),
            "owner": self._managed_values(
                channel.overwrites_for(owner) if owner is not None else None, self.OWNER_FIELDS
            ),
            "owner_id": owner_id,
        }

    def planned_overwrites(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        *,
        owner_id: int | None,
        locked: bool,
        hidden: bool,
        saved: dict[str, Any],
    ) -> list[tuple[Any, discord.PermissionOverwrite | None, str]]:
        """`(対象, 設定する上書き or None, 理由)` の一覧を作る（他サービスに依存しない純粋な組み立て）。

        - ロック = `@everyone` の「接続」を拒否、非表示 = 「チャンネルを見る」も拒否。
        - 解除したら、控えておいた元の値へ戻す（`None` は「未設定」＝カテゴリに従う）。
        - 部屋主には、ロック中・非表示中でも入れるよう個別の許可を付ける（危険な権限は付けない）。
        """
        restricted = locked or hidden
        saved_everyone = saved.get("everyone")
        saved_owner = saved.get("owner")
        base_everyone: dict[str, Any] = saved_everyone if isinstance(saved_everyone, dict) else {}
        base_owner: dict[str, Any] = saved_owner if isinstance(saved_owner, dict) else {}
        plan: list[tuple[Any, discord.PermissionOverwrite | None, str]] = []

        everyone_values = {
            "view_channel": (False if hidden else base_everyone.get("view_channel"))
            if restricted
            else base_everyone.get("view_channel"),
            "connect": (False if (locked or hidden) else base_everyone.get("connect"))
            if restricted
            else base_everyone.get("connect"),
        }
        everyone = self._with_values(channel.overwrites_for(guild.default_role), everyone_values)
        plan.append(
            (
                guild.default_role,
                None if self._overwrite_is_empty(everyone) else everyone,
                "部屋のロック・非表示" if restricted else "部屋の公開設定を戻す",
            )
        )

        owner = None
        if owner_id is not None:
            owner = guild.get_member(int(owner_id))
        if owner is None:
            return plan
        owner_values: dict[str, bool | None] = (
            {"view_channel": True, "connect": True, "speak": True}
            if restricted
            else {name: base_owner.get(name) for name in self.OWNER_FIELDS}
        )
        merged_owner = self._with_values(channel.overwrites_for(owner), owner_values)
        plan.append(
            (
                owner,
                None if self._overwrite_is_empty(merged_owner) else merged_owner,
                "部屋主だけは入れるようにする" if restricted else "部屋主の個別許可を外す",
            )
        )
        return plan

    async def apply_overwrites(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        *,
        owner_id: int | None,
        locked: bool,
        hidden: bool,
        saved: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """ロック・非表示の権限を付け直し、次に保存する「元の値」を返す。

        `@everyone` と部屋主の、Bot が管理する項目だけを変える（メッセージの送信など
        ほかの権限はそのまま）。メンバー個別の上書きには `discord.Member` が必要なので、
        いまのメンバーを引き直して使う。
        """
        restricted = locked or hidden
        originals = dict(saved or {})
        if restricted and not originals:
            originals = self.capture_overwrites(guild, channel, owner_id)
        plan = self.planned_overwrites(guild, channel, owner_id=owner_id, locked=locked, hidden=hidden, saved=originals)
        applied: list[tuple[Any, discord.PermissionOverwrite | None]] = []
        try:
            for target, overwrite, reason in plan:
                previous = channel.overwrites_for(target)
                await channel.set_permissions(target, overwrite=overwrite, reason=reason)
                applied.append((target, None if self._overwrite_is_empty(previous) else previous))
        except (discord.Forbidden, discord.HTTPException):
            # 途中で失敗したら、変えた分を元に戻す（拒否だけ残ってパネルと食い違うのを防ぐ）。
            for target, previous in reversed(applied):
                try:
                    await channel.set_permissions(target, overwrite=previous, reason="権限の変更を元に戻す")
                except (discord.Forbidden, discord.HTTPException):
                    logger.warning("権限の変更を戻せませんでした channel=%s", getattr(channel, "id", None))
            raise
        return originals if restricted else {}

    async def retry_pending_restore(
        self, guild: discord.Guild, room: tempvoice_service.TempRoom, channel: Any
    ) -> dict[str, Any] | None:
        """前の部屋主の許可を戻せなかった分を、権限を触るついでに再試行する。

        戻せた項目だけ控えから外す（戻せたのに残すと、解除で古い値に戻してしまう）。
        戻せなかった（403・一時障害）項目は残し、次回また試す。更新後の控えを返す。
        """
        saved = dict(room.saved_overwrites or {})
        pending = saved.get("pending_restore")
        if not pending or not isinstance(pending, list) or not isinstance(channel, discord.VoiceChannel):
            return room.saved_overwrites
        remaining: list[dict[str, Any]] = []
        for item in pending:
            if not isinstance(item, dict) or item.get("user_id") is None:
                continue
            raw_values = item.get("values")
            values: dict[str, Any] = raw_values if isinstance(raw_values, dict) else {}
            member = await self.member_or_none(guild, int(item["user_id"]))
            if member is None:
                continue  # もうサーバーにいない（上書きは意味を持たない）
            restore = self._with_values(
                channel.overwrites_for(member), {name: values.get(name) for name in self.OWNER_FIELDS}
            )
            try:
                await channel.set_permissions(
                    member,
                    overwrite=None if self._overwrite_is_empty(restore) else restore,
                    reason="前の部屋主の許可を戻す（再試行）",
                )
            except (discord.Forbidden, discord.HTTPException):
                remaining.append(item)
                continue
            logger.info("前の部屋主の許可を戻しました channel=%s user=%s", room.channel_id, item.get("user_id"))
        if remaining:
            saved["pending_restore"] = remaining
        else:
            saved.pop("pending_restore", None)
        await tempvoice_service.update_room(self.bot.db, room.channel_id, saved_overwrites=saved)
        return saved

    async def sync_owner_overwrites(
        self,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        *,
        previous_owner_id: int | None,
        channel: Any,
    ) -> tempvoice_service.TempRoom | None:
        """部屋主が変わったとき、前の部屋主を元に戻し、新しい部屋主を許可する。

        権限の付け替えに失敗したときは `None` を返す（呼び出し側が警告を出す）。


        ロック・非表示中は「元の値」の控え（`saved_overwrites`）も部屋主に合わせて
        入れ替え、解除したときに新しい部屋主の元の状態へ戻るようにする。
        """
        if not isinstance(channel, discord.VoiceChannel):
            return room
        if not room.locked and not room.hidden:
            return room
        saved = dict(room.saved_overwrites or {})
        restore_failed = False
        pending_items = [item for item in saved.get("pending_restore") or [] if isinstance(item, dict)]
        pending_by_user: dict[int, dict[str, Any]] = {}
        for item in pending_items:
            if item.get("user_id") is not None:
                pending_by_user[int(item["user_id"])] = item

        def original_values_for(member_id: int) -> tuple[dict[str, Any], bool]:
            """その人の「制限される前の値」と、控えが見つかったか。

            過去に部屋主だった人の控え（`pending_restore`）を優先する。ロック中に付けた
            一時許可（`view_channel` 等）を「元の値」と取り違えて、解除時に付け直さないため。
            """
            item = pending_by_user.get(int(member_id))
            if item is not None:
                raw_values = item.get("values")
                values: dict[str, Any] = raw_values if isinstance(raw_values, dict) else {}
                return values, True
            if saved.get("owner_id") is not None and int(saved["owner_id"]) == int(member_id):
                base = saved.get("owner")
                return (base if isinstance(base, dict) else {}), True
            return {}, False

        previous_base: dict[str, Any] = {}
        if previous_owner_id is not None and previous_owner_id != room.owner_id:
            previous = await self.member_or_none(guild, previous_owner_id)
            if previous is not None:
                previous_base, _ = original_values_for(previous_owner_id)
                restore = self._with_values(
                    channel.overwrites_for(previous), {name: previous_base.get(name) for name in self.OWNER_FIELDS}
                )
                try:
                    await channel.set_permissions(
                        previous,
                        overwrite=None if self._overwrite_is_empty(restore) else restore,
                        reason="部屋主が変わったため許可を元に戻す",
                    )
                except (discord.Forbidden, discord.HTTPException):
                    # 前の部屋主（退出した人）にロック・非表示を無視して入れる許可が残るため、
                    # 成功扱いにせず、戻せなかったことを控えに残して次の権限操作で再試行する。
                    restore_failed = True
                    logger.warning(
                        "前の部屋主の許可を戻せませんでした channel=%s user=%s", room.channel_id, previous_owner_id
                    )
        owner = await self.member_or_none(guild, room.owner_id)
        if owner is None:
            logger.warning("新しい部屋主が見つかりません channel=%s owner=%s", room.channel_id, room.owner_id)
            return None
        # 控えは、付与の成否によらず新しい部屋主のものにしておく（DB の部屋主と控えを食い違わせない）。
        owner_base, owner_had_record = original_values_for(room.owner_id)
        if owner_had_record:
            # 過去の部屋主だった人を譲り先にしたときは、控えてある元の値を使う
            # （いま残っている一時許可を元の値として控えない）。
            saved["owner"] = {name: owner_base.get(name) for name in self.OWNER_FIELDS}
        else:
            saved["owner"] = self._managed_values(channel.overwrites_for(owner), self.OWNER_FIELDS)
        saved["owner_id"] = room.owner_id
        saved.setdefault("everyone", self._managed_values(None, self.EVERYONE_FIELDS))
        # 新しい部屋主自身の控えは `owner` に移したので、保留の一覧からは外す（二重に適用しない）。
        pending = [
            item
            for item in pending_items
            if item.get("user_id") is not None and int(item["user_id"]) != int(room.owner_id)
        ]
        if restore_failed and previous_owner_id is not None:
            pending = [item for item in pending if int(item["user_id"]) != int(previous_owner_id)]
            pending.append(
                {
                    "user_id": int(previous_owner_id),
                    "values": {name: previous_base.get(name) for name in self.OWNER_FIELDS},
                }
            )
        if pending:
            saved["pending_restore"] = pending
        else:
            saved.pop("pending_restore", None)
        updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, saved_overwrites=saved)
        granted = self._with_values(
            channel.overwrites_for(owner), {"view_channel": True, "connect": True, "speak": True}
        )
        try:
            await channel.set_permissions(owner, overwrite=granted, reason="新しい部屋主を許可する")
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("新しい部屋主の許可を付けられませんでした channel=%s", room.channel_id)
            return None
        updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, saved_overwrites=saved)
        if restore_failed:
            return None
        return updated or room
