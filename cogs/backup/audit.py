"""バックアップ操作の監査記録（作成・削除・設定変更・自動保存・復元）。"""

from __future__ import annotations

import logging
from typing import Any

import discord

from services import backup as backup_service
from services import logging as audit_service

logger = logging.getLogger(__name__)


async def audit_event(
    bot: Any,
    guild: discord.Guild,
    event_type: str,
    *,
    actor_id: int | None = None,
    actor_name: str | None = None,
    detail: dict[str, Any] | None = None,
    notify: discord.Embed | None = None,
) -> None:
    """詳細監査ログが ON のギルドだけ記録し、必要なら管理ログチャンネルへも送る。

    保存・設定変更・削除・復元のあとは、Discord への返信より先にこれを呼ぶ（返信が失敗しても
    記録が残るように）。手動バックアップの作成の監査記録は `/backup create` と `/setup` の
    ダッシュボードの共通経路である `services/backup.py` の `record_created()` が扱う。
    """
    config = await backup_service.record_audit(
        bot.db,
        guild.id,
        event_type,
        actor_id=actor_id,
        actor_name=actor_name,
        detail=detail,
    )
    if config is None or notify is None:
        return
    # 通知の直前に設定を読み直す（記録の後に OFF・送信先変更されても古い宛先へ送らない）。
    try:
        live = await audit_service.get_config(bot.db, guild.id)
    except Exception:
        logger.exception("監査ログの設定を読み直せませんでした guild=%s", guild.id)
        return
    if not live.enabled or live.log_channel_id is None:
        return
    await notify_log_channel(guild, live, notify)


async def notify_log_channel(guild: discord.Guild, config: audit_service.LoggingConfig, embed: discord.Embed) -> None:
    """管理ログチャンネルへ通知する（公開チャンネルに変わっていたら送らない）。"""
    if config.log_channel_id is None:
        return
    channel = guild.get_channel(config.log_channel_id)
    if not isinstance(channel, discord.TextChannel):
        return
    if channel.permissions_for(guild.default_role).view_channel:
        # 詳細監査ログと同じ基準（`@everyone` が見られるチャンネルには送らない）。
        logger.warning("管理ログチャンネルが公開のため通知しません guild=%s channel=%s", guild.id, channel.id)
        return
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("管理ログチャンネルへ通知できませんでした guild=%s channel=%s", guild.id, channel.id)


async def record_backup_deleted(bot: Any, guild: discord.Guild, deleted: backup_service.Backup, actor: Any) -> None:
    """削除を監査記録に残す。"""
    await audit_event(
        bot,
        guild,
        "backup_delete",
        actor_id=getattr(actor, "id", None),
        actor_name=str(actor),
        detail={
            "backup_id": deleted.id,
            "kind": deleted.kind,
            "created_at": deleted.created_at,
            "roles": deleted.role_count,
            "channels": deleted.channel_count,
        },
    )
