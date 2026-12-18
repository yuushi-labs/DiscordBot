"""復元プレビュー（ドライラン差分）の計算と、その入力を組み立てる処理。"""

from __future__ import annotations

from typing import Any

import discord

from cogs.ui import snapshot_payload
from services import backup as backup_service

from .values import _actor_top_position_for, _to_int_or_none


def _hidden_channel_ids(guild: discord.Guild, author: Any) -> set[int]:
    """実行者が閲覧できないチャンネルの ID（プレビューで名前を伏せる）。

    判定できないときは伏せる（fail-closed）。`manage_guild` を持つだけの人が、自分に見えない
    非公開チャンネルの名前を差分から知ることはできない。
    """
    hidden: set[int] = set()
    for channel in getattr(guild, "channels", None) or []:
        channel_id = getattr(channel, "id", None)
        permissions_for = getattr(channel, "permissions_for", None)
        if channel_id is None:
            continue
        if not callable(permissions_for):
            continue
        try:
            if not permissions_for(author).view_channel:
                hidden.add(int(channel_id))
        except Exception:  # noqa: BLE001 - 判定できないときは伏せる
            hidden.add(int(channel_id))
    return hidden


def live_restore_links(guild: Any, links: dict[tuple[str, int], int] | None) -> dict[tuple[str, int], int]:
    """実際に存在する対応（リンク）だけを残す。

    復元で作った項目が後から削除されていると、保存された対応は存在しない ID を指す。それを
    そのまま使うと「無いもの」として別の項目を作ってしまうため、壊れたリンクは無視して
    バックアップ上の ID で照合し直す（消えていれば作り直す）。
    """
    if not links:
        return {}
    live_roles = {int(role.id) for role in getattr(guild, "roles", []) or [] if getattr(role, "id", None)}
    live_channels = {
        int(channel.id) for channel in getattr(guild, "channels", []) or [] if getattr(channel, "id", None)
    }
    result: dict[tuple[str, int], int] = {}
    for (kind, target), live_id in links.items():
        live = live_roles if kind == backup_service.RESTORE_LINK_ROLE else live_channels
        if int(live_id) in live:
            result[(kind, target)] = int(live_id)
    return result


def build_restore_preview(
    guild: Any,
    snapshot: backup_service.Backup,
    author: Any,
    *,
    links: dict[tuple[str, int], int] | None = None,
    mask_all_channels: bool = False,
    current_payload: dict[str, Any] | None = None,
) -> backup_service.BackupPreview:
    """`/backup preview` と復元の実行が共有する差分計算（プレビューと実行を一致させる）。

    `mask_all_channels` は、チャンネルに公開で返信するとき（実行者以外も読める）に
    すべてのチャンネル名を伏せるための指定。
    """
    me = getattr(guild, "me", None)
    top_role = getattr(me, "top_role", None) if me is not None else None
    hidden = _hidden_channel_ids(guild, author)
    if mask_all_channels:
        hidden |= {int(channel.id) for channel in getattr(guild, "channels", []) or [] if getattr(channel, "id", None)}
    return backup_service.build_preview(
        snapshot.payload,
        current_payload if current_payload is not None else snapshot_payload(guild),
        links=live_restore_links(guild, links),
        guild_id=guild.id,
        bot_top_position=_to_int_or_none(getattr(top_role, "position", None)),
        actor_top_position=_actor_top_position_for(author, guild),
        default_role_id=guild.id,
        schema_version=snapshot.schema_version,
        hidden_channel_ids=hidden,
    )
