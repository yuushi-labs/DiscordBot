"""安全モード復元（第 3 段階）: 復元プランを Discord に適用する。

実行は `services/backup.build_preview()` が返す復元プラン（`BackupPreview.plan`）に
そのまま従う。プレビューと同じ計算を使うので、表示した内容と実際に変わる内容がずれない。
1 件失敗しても他を続け、結果（成功・スキップ・失敗）を必ず報告する。再実行では
`backup_restore_links` で作成済みの項目を既存として扱い、続きから復元する（冪等）。
ただし、対応の保存に失敗し、作成した項目の取り消しにも失敗した場合は対応が残らないため、
再実行で同じ項目がもう 1 つ作られる可能性がある（結果 Embed の警告と同じ条件）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

import discord

from services import backup as backup_service

from .constants import (
    RESTORE_CREATABLE_KINDS,
    RESTORE_FAILURE_LIMIT,
    RESTORE_NOTE_LIMIT,
    RESTORE_REASON,
    RESTORE_TEXT_KINDS,
    RESTORE_VOICE_KINDS,
)
from .values import _actor_top_position_for, _to_int_or_none

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RestoreOutcome:
    """復元の実行結果（報告・監査記録に使う件数と失敗の一覧）。"""

    created: int = 0
    updated: int = 0
    overwrites: int = 0
    positions: int = 0
    failed: int = 0
    # 作成できたが対応（リンク）を記録できなかった件数。再実行で重複しうることを伝える。
    link_failures: int = 0
    failures: list[str] = dataclass_field(default_factory=list)
    # 失敗ではないが知らせるべき調整（安全のための制限・位置を動かせなかった など）。
    notes: list[str] = dataclass_field(default_factory=list)

    def add_failure(self, label: str, exc: BaseException | None = None, *, reason: str | None = None) -> None:
        """1 件の失敗を記録する（Embed には上限まで、監査記録にも同じ内容を残す）。"""
        self.failed += 1
        detail = reason or _failure_reason(exc)
        logger.warning("復元に失敗しました: %s（%s）", label, detail)
        if len(self.failures) < RESTORE_FAILURE_LIMIT:
            self.failures.append(f"{label}: {detail}")

    def add_note(self, text: str) -> None:
        """失敗ではない注意点を記録する（同じ文言は 1 回だけ・上限まで）。"""
        if text in self.notes:
            return
        logger.info("復元の注意: %s", text)
        if len(self.notes) < RESTORE_NOTE_LIMIT:
            self.notes.append(text)


def _failure_reason(exc: BaseException | None) -> str:
    """失敗の理由を、内部情報を出さない短い日本語にする。"""
    if exc is None:
        return "理由不明"
    if isinstance(exc, discord.Forbidden):
        return "Bot の権限が足りません"
    if isinstance(exc, discord.NotFound):
        return "対象が見つかりません（削除された可能性）"
    if isinstance(exc, discord.HTTPException):
        return f"Discord のエラー（{getattr(exc, 'status', '不明')}）"
    if isinstance(exc, TimeoutError):
        return "応答がありません（時間切れ）"
    return "予期しないエラー"


def _restore_lock(client: Any, guild_id: int) -> asyncio.Lock:
    """ギルドごとの復元ロック（同じギルドで二重に復元を走らせない）。

    Bot インスタンスに持たせる（Cog の再読み込みや永続 View の再登録でも同じロックを使う）。
    """
    locks = getattr(client, "_backup_restore_locks", None)
    if not isinstance(locks, dict):
        locks = {}
        client._backup_restore_locks = locks  # noqa: SLF001 - Bot インスタンスに持たせる
    lock = locks.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[guild_id] = lock
    return lock


def _permissions(value: int | None) -> discord.Permissions:
    return discord.Permissions(int(value or 0))


def _overwrite(allow: int, deny: int) -> discord.PermissionOverwrite:
    return discord.PermissionOverwrite.from_pair(_permissions(allow), _permissions(deny))


def _role_create_kwargs(spec: backup_service.RestoreRole) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"name": spec.name or f"role-{spec.backup_id}", "reason": RESTORE_REASON}
    if spec.permissions is not None:
        kwargs["permissions"] = _permissions(spec.permissions)
    if spec.color is not None:
        kwargs["colour"] = discord.Colour(int(spec.color))
    if spec.hoist is not None:
        kwargs["hoist"] = bool(spec.hoist)
    if spec.mentionable is not None:
        kwargs["mentionable"] = bool(spec.mentionable)
    return kwargs


def _role_edit_kwargs(spec: backup_service.RestoreRole) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if spec.name:
        kwargs["name"] = spec.name
    if spec.permissions is not None:
        kwargs["permissions"] = _permissions(spec.permissions)
    if spec.color is not None:
        kwargs["colour"] = discord.Colour(int(spec.color))
    if spec.hoist is not None:
        kwargs["hoist"] = bool(spec.hoist)
    if spec.mentionable is not None:
        kwargs["mentionable"] = bool(spec.mentionable)
    return kwargs


def _channel_edit_kwargs(spec: backup_service.RestoreChannel) -> dict[str, Any]:
    """既存チャンネルの更新で渡す項目（種別ごとに意味のあるものだけ）。"""
    kwargs: dict[str, Any] = {}
    if spec.name:
        kwargs["name"] = spec.name
    if spec.topic_known and spec.kind in RESTORE_TEXT_KINDS:
        # トピックを消す変更（None）も空文字で反映する。
        kwargs["topic"] = spec.topic or ""
    if spec.slowmode_delay is not None and spec.kind in RESTORE_TEXT_KINDS:
        kwargs["slowmode_delay"] = spec.slowmode_delay
    if spec.nsfw is not None and spec.kind in (RESTORE_TEXT_KINDS | {"voice"}):
        kwargs["nsfw"] = bool(spec.nsfw)
    if spec.bitrate is not None and spec.kind in RESTORE_VOICE_KINDS:
        kwargs["bitrate"] = spec.bitrate
    if spec.user_limit is not None and spec.kind in RESTORE_VOICE_KINDS:
        kwargs["user_limit"] = spec.user_limit
    return kwargs


async def _create_channel(
    guild: Any,
    spec: backup_service.RestoreChannel,
    overwrites: dict[Any, discord.PermissionOverwrite],
    category: Any,
) -> Any:
    """バックアップの種別に合わせてチャンネルを作る。

    権限上書きは作成と同じリクエストで付ける（作った直後に公開される瞬間を作らない）。
    """
    kind = spec.kind
    if kind not in RESTORE_CREATABLE_KINDS:
        raise ValueError(f"種別 {kind} のチャンネルは復元できません")
    base: dict[str, Any] = {"reason": RESTORE_REASON}
    if overwrites:
        base["overwrites"] = overwrites
    if kind == "category":
        return await guild.create_category(spec.name, **base)
    if category is not None:
        base["category"] = category
    if kind in ("text", "news"):
        if spec.topic_known and spec.topic:
            base["topic"] = spec.topic
        if spec.slowmode_delay is not None:
            base["slowmode_delay"] = spec.slowmode_delay
        if spec.nsfw is not None:
            base["nsfw"] = bool(spec.nsfw)
        if kind == "news":
            base["news"] = True
        return await guild.create_text_channel(spec.name, **base)
    if kind in ("voice", "stage_voice"):
        if spec.bitrate is not None:
            base["bitrate"] = spec.bitrate
        if spec.user_limit is not None:
            base["user_limit"] = spec.user_limit
        if spec.nsfw is not None:
            base["nsfw"] = bool(spec.nsfw)
        if kind == "voice":
            return await guild.create_voice_channel(spec.name, **base)
        if spec.topic_known and spec.topic:
            base["topic"] = spec.topic
        return await guild.create_stage_channel(spec.name, **base)
    # forum / media
    if spec.topic_known and spec.topic:
        base["topic"] = spec.topic
    if spec.slowmode_delay is not None:
        base["slowmode_delay"] = spec.slowmode_delay
    if spec.nsfw is not None:
        base["nsfw"] = bool(spec.nsfw)
    # `media=True` は discord.py 2.6 以降。要件は 2.4 からなので、古い版では
    # フォーラムとして作成する（毎回失敗して再実行を繰り返さないため）。
    if kind == "media" and discord.version_info >= (2, 6):
        base["media"] = True
    return await guild.create_forum(spec.name, **base)


async def _save_restore_link(
    db: Any,
    guild_id: int,
    backup_id: int,
    kind: str,
    backup_target_id: int,
    live_id: int,
    outcome: RestoreOutcome,
    label: str,
    created: Any,
) -> bool:
    """作成した項目の対応を残す。残せなければ作ったものも取り消して冪等性を守る。

    対応が無いまま残すと、再実行で同じものを二重に作ってしまう。作ったばかり（中身が無い）
    ロール・チャンネルなので、対応を記録できなかったときは削除して元に戻す。
    戻り値は「作成を確定できたか」。
    """
    try:
        await backup_service.add_restore_link(
            db,
            guild_id,
            backup_id,
            kind=kind,
            backup_target_id=backup_target_id,
            live_id=live_id,
        )
        return True
    except Exception:
        logger.exception("復元した項目の対応を保存できませんでした guild=%s backup=%s", guild_id, backup_id)
        outcome.link_failures += 1
        delete = getattr(created, "delete", None)
        rolled_back = False
        if callable(delete):
            try:
                await delete(reason="復元の対応を記録できなかったため取り消しました")
                rolled_back = True
            except Exception:
                logger.exception("対応を記録できなかった項目を取り消せませんでした guild=%s live=%s", guild_id, live_id)
        reason = (
            "対応を記録できなかったため作成を取り消しました（再実行でやり直せます）"
            if rolled_back
            else "作成しましたが対応を記録できませんでした（再実行で重複する可能性）"
        )
        outcome.add_failure(label, reason=reason)
        return False


async def apply_restore_plan(
    db: Any,
    guild: Any,
    plan: backup_service.RestorePlan,
    *,
    backup_id: int,
    actor: Any = None,
    mask_names: bool = False,
) -> RestoreOutcome:
    """復元プランを Discord に適用する（1 件失敗しても続行し、続きは再実行で復元できる）。

    実行順は ロール → カテゴリ → チャンネル → 権限上書き → 位置調整。Discord の 429 は
    discord.py が自動で待つため、自前のリトライループは書かず、1 件ずつ順番に呼ぶ。
    既存のロール・チャンネルは削除しない（`delete()` は呼ばない）。
    `mask_names` は公開の返信になるときにチャンネル名を伏せる（結果をチャンネルに流さない）。
    """
    outcome = RestoreOutcome()
    roles: dict[int, Any] = {int(role.id): role for role in getattr(guild, "roles", []) or []}
    channels: dict[int, Any] = {int(channel.id): channel for channel in getattr(guild, "channels", []) or []}
    resolved_roles: dict[int, Any] = {}
    resolved_channels: dict[int, Any] = {}

    def bot_top_position() -> int | None:
        """Bot の最上位ロールの位置（毎回取り直す。途中の変更に追随する）。"""
        me = getattr(guild, "me", None)
        return _to_int_or_none(getattr(getattr(me, "top_role", None), "position", None))

    def actor_top_position() -> int | None:
        """実行者の最上位ロールの位置（毎回取り直す）。"""
        return _actor_top_position_for(actor, guild) if actor is not None else None

    def bot_permissions() -> Any:
        return getattr(getattr(guild, "me", None), "guild_permissions", None)

    def can_manage_roles() -> bool:
        """Bot がロールを作成・変更できるか（その時点の権限で判定）。"""
        permissions = bot_permissions()
        return bool(getattr(permissions, "manage_roles", False)) or bool(getattr(permissions, "administrator", False))

    def can_manage_channels(channel: Any = None) -> bool:
        """Bot がチャンネル（と権限上書き）を変更できるか（その時点の権限で判定）。"""
        me = getattr(guild, "me", None)
        if channel is not None and me is not None:
            permissions_for = getattr(channel, "permissions_for", None)
            if callable(permissions_for):
                try:
                    return bool(permissions_for(me).manage_channels)
                except Exception:
                    return False
        permissions = bot_permissions()
        return bool(getattr(permissions, "manage_channels", False)) or bool(
            getattr(permissions, "administrator", False)
        )

    def hierarchy_block(role: Any) -> str | None:
        """既存ロールが Bot・実行者の上にある（触れない）なら理由を返す（その時点の位置で判定）。"""
        if bool(getattr(role, "managed", False)):
            return "Bot 管理・連携ロールのため変更しません"
        position = _to_int_or_none(getattr(role, "position", None))
        if position is None:
            return None
        top = bot_top_position()
        if top is not None and position >= top:
            return f"Bot の最上位ロール以上（位置 {position}）のため変更しません"
        actor_top = actor_top_position()
        if actor_top is not None and position >= actor_top:
            return f"実行者より上のロール（位置 {position}）のため変更しません"
        return None

    def label_of(spec: backup_service.RestoreChannel) -> str:
        return _channel_label(spec, masked=mask_names)

    def role_target(role_id: int) -> Any:
        return resolved_roles.get(role_id) or roles.get(role_id)

    def overwrites_for(spec: backup_service.RestoreChannel) -> dict[Any, discord.PermissionOverwrite]:
        result: dict[Any, discord.PermissionOverwrite] = {}
        for item in spec.overwrites:
            role = role_target(item.role_id)
            if role is None and item.role_backup_id is not None:
                # 前回作った対応先が削除されていても、今回作り直したロールを使う。
                role = resolved_roles.get(item.role_backup_id)
            if role is None:
                outcome.add_failure(f"{label_of(spec)} の権限上書き", reason="対象のロールが見つかりません")
                continue
            result[role] = _overwrite(item.allow, item.deny)
        return result

    # 1. ロールの作成・更新
    for spec in plan.roles:
        label = f"ロール {spec.name or spec.backup_id}"
        if not can_manage_roles():
            outcome.add_failure(
                f"{label} の{'作成' if spec.creates else '更新'}", reason="Bot にロールの管理権限がありません"
            )
            continue
        if spec.creates:
            try:
                created = await guild.create_role(**_role_create_kwargs(spec))
            except Exception as exc:
                logger.exception("復元でロールを作成できませんでした guild=%s", guild.id)
                outcome.add_failure(f"{label} の作成", exc)
                continue
            roles[int(created.id)] = created
            resolved_roles[spec.backup_id] = created
            if not await _save_restore_link(
                db, guild.id, backup_id, "role", spec.backup_id, int(created.id), outcome, label, created
            ):
                roles.pop(int(created.id), None)
                resolved_roles.pop(spec.backup_id, None)
                continue
            outcome.created += 1
            continue
        role = roles.get(int(spec.current_id or 0))
        if role is None:
            outcome.add_failure(label, reason="見つかりません")
            continue
        blocked = hierarchy_block(role)
        if blocked is not None:
            outcome.add_note(f"{label} は{blocked}")
            continue
        resolved_roles[spec.backup_id] = role
        kwargs = _role_edit_kwargs(spec)
        if not kwargs:
            continue
        try:
            await role.edit(**kwargs, reason=RESTORE_REASON)
        except Exception as exc:
            logger.exception("復元でロールを更新できませんでした guild=%s role=%s", guild.id, role.id)
            outcome.add_failure(f"{label} の更新", exc)
            continue
        outcome.updated += 1

    # 2〜4. カテゴリ・チャンネルの作成・更新と権限上書き
    async def apply_channel(spec: backup_service.RestoreChannel) -> None:
        label = label_of(spec)
        category = None
        if spec.category_known and spec.category_id is not None:
            # 親カテゴリは「今回作ったカテゴリ（バックアップ上の ID）」→「実際の ID」の順で探す。
            candidate = resolved_channels.get(int(spec.category_backup_id or spec.category_id))
            if candidate is None:
                candidate = channels.get(int(spec.category_id))
            if candidate is None or getattr(candidate, "type", None) != discord.ChannelType.category:
                outcome.add_failure(
                    f"{label} の{'作成' if spec.creates else '更新'}", reason="カテゴリが見つかりません"
                )
                return
            category = candidate
        if spec.creates:
            if not can_manage_channels():
                outcome.add_failure(f"{label} の作成", reason="Bot にチャンネルの管理権限がありません")
                return
            overwrites = overwrites_for(spec)
            try:
                created = await _create_channel(guild, spec, overwrites, category)
            except Exception as exc:
                logger.exception("復元でチャンネルを作成できませんでした guild=%s", guild.id)
                outcome.add_failure(f"{label} の作成", exc)
                return
            channels[int(created.id)] = created
            resolved_channels[spec.backup_id] = created
            kind = backup_service.RESTORE_LINK_CHANNEL
            if not await _save_restore_link(
                db, guild.id, backup_id, kind, spec.backup_id, int(created.id), outcome, label, created
            ):
                channels.pop(int(created.id), None)
                resolved_channels.pop(spec.backup_id, None)
                return
            outcome.created += 1
            outcome.overwrites += len(overwrites)
            return
        channel = channels.get(int(spec.current_id or 0))
        if channel is None:
            outcome.add_failure(label, reason="見つかりません")
            return
        if not can_manage_channels(channel):
            outcome.add_failure(f"{label} の更新", reason="Bot にチャンネルの管理権限がありません")
            return
        kwargs = _channel_edit_kwargs(spec)
        # カテゴリ自身には親カテゴリを指定しない（指定できるのはチャンネルだけ）。
        if spec.category_known and spec.kind != backup_service.CHANNEL_TYPE_CATEGORY:
            kwargs["category"] = category
        if kwargs:
            try:
                await channel.edit(**kwargs, reason=RESTORE_REASON)
            except Exception as exc:
                logger.exception("復元でチャンネルを更新できませんでした guild=%s channel=%s", guild.id, channel.id)
                outcome.add_failure(f"{label} の更新", exc)
                return
            outcome.updated += 1
        for item in spec.overwrites:
            role = role_target(item.role_id)
            if role is None and item.role_backup_id is not None:
                role = resolved_roles.get(item.role_backup_id)
            if role is None:
                outcome.add_failure(f"{label} の権限上書き", reason="対象のロールが見つかりません")
                continue
            try:
                await channel.set_permissions(role, overwrite=_overwrite(item.allow, item.deny), reason=RESTORE_REASON)
            except Exception as exc:
                logger.exception("復元で権限上書きを適用できませんでした guild=%s channel=%s", guild.id, channel.id)
                outcome.add_failure(f"{label} の権限上書き", exc)
                continue
            outcome.overwrites += 1

    for category_spec in plan.categories:
        await apply_channel(category_spec)
    for channel_spec in plan.channels:
        await apply_channel(channel_spec)

    # 5. 位置調整（作成した分も含めて最後にまとめて並べる）
    role_moves: list[tuple[int, Any]] = []
    for role_spec in plan.roles:
        role = resolved_roles.get(role_spec.backup_id)
        if role is None or role_spec.position is None:
            continue
        top = bot_top_position()
        if top is not None and role_spec.position >= top:
            continue
        if _to_int_or_none(getattr(role, "position", None)) == role_spec.position:
            continue
        role_moves.append((role_spec.position, role))
    role_limit = max(0, len(getattr(guild, "roles", []) or []) - 1)
    for position, role in sorted(role_moves, key=lambda item: item[0]):
        if position > role_limit:
            # 置けない位置に無理に動かすと別の位置になり、次の差分が残り続ける。動かさずに伝える。
            outcome.add_note(
                f"ロール {getattr(role, 'name', role.id)} は位置 {position} に置けません"
                f"（現在のロール数では {role_limit} まで）。移動していません"
            )
            continue
        try:
            await role.edit(position=position, reason=RESTORE_REASON)
        except Exception as exc:
            logger.exception("復元でロールの位置を変更できませんでした guild=%s role=%s", guild.id, role.id)
            outcome.add_failure(f"ロール {getattr(role, 'name', role.id)} の位置", exc)
            continue
        outcome.positions += 1

    channel_moves: list[tuple[int, Any]] = []
    for channel_spec in plan.channel_items():
        channel = resolved_channels.get(channel_spec.backup_id)
        if channel is None and channel_spec.current_id is not None:
            channel = channels.get(int(channel_spec.current_id))
        if channel is None or channel_spec.position is None:
            continue
        if _to_int_or_none(getattr(channel, "position", None)) == channel_spec.position:
            continue
        channel_moves.append((channel_spec.position, channel))
    for position, channel in sorted(channel_moves, key=lambda item: item[0]):
        if not can_manage_channels(channel):
            outcome.add_failure("チャンネルの位置", reason="Bot にチャンネルの管理権限がありません")
            continue
        siblings = [
            other
            for other in getattr(guild, "channels", []) or []
            if getattr(other, "category_id", None) == getattr(channel, "category_id", None)
        ]
        limit = max(0, len(siblings) - 1)
        if position > limit:
            name = "非公開チャンネル" if mask_names else getattr(channel, "name", channel.id)
            outcome.add_note(
                f"{name} は位置 {position} に置けません（同じカテゴリのチャンネル数では {limit} まで）。"
                "移動していません"
            )
            continue
        try:
            await channel.edit(position=position, reason=RESTORE_REASON)
        except Exception as exc:
            logger.exception("復元でチャンネルの位置を変更できませんでした guild=%s channel=%s", guild.id, channel.id)
            name = "非公開チャンネル" if mask_names else getattr(channel, "name", channel.id)
            outcome.add_failure(f"{name} の位置", exc)
            continue
        outcome.positions += 1

    return outcome


def _channel_label(spec: backup_service.RestoreChannel, *, masked: bool = False) -> str:
    if masked:
        return "非公開チャンネル"
    return f"#{spec.name or spec.backup_id}"
