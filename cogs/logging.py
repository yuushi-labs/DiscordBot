"""詳細監査ログ（`logging`）: サーバー内の出来事を非公開ログチャンネルへ記録する。

- ギルドごとの明示 opt-in（既定 OFF）。設定されるまで DB 記録も送信もしない。
- ログ送信先は `@everyone` が閲覧できない非公開のテキストチャンネルだけを許可し、
  送信の直前にもう一度確認する（公開に変わっていたら送らずに警告する）。
- 削除・編集されたメッセージ本文は「本文の記録」を ON にしたときだけ扱い、
  OFF では投稿者・チャンネル・時刻・メッセージ ID などのメタ情報だけを残す。
- 送信はすべて `discord.AllowedMentions.none()`（本文や表示名によるメンション誤爆を防ぐ）。
- Discord の監査ログから実行者を特定するときは、対象・時刻・条件が厳密に一致した
  1 件だけを採用し、取得できない・一致しない場合は「不明（未特定）」にする。

判定・DB 操作は `services/logging.py` にあり、この Cog は Discord 側の
イベント受信・Embed の組み立て・コマンドだけを持つ（SPEC 9.12）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import error_embed, field, info_embed, success_embed, warning_embed
from services import logging as audit_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

UNKNOWN_ACTOR = "不明（未特定）"

EVENT_TITLES: dict[str, str] = {
    "message_delete": "🗑️ メッセージ削除",
    "message_bulk_delete": "🗑️ メッセージ一括削除",
    "message_edit": "✏️ メッセージ編集",
    "member_join": "📥 メンバー参加",
    "member_leave": "📤 メンバー退出",
    "member_kick": "👢 メンバーをキック",
    "member_ban": "🔨 BAN",
    "member_unban": "🔓 BAN 解除",
    "member_timeout": "⏳ タイムアウト",
    "member_timeout_release": "⏳ タイムアウト解除",
    "member_roles": "🎭 ロール変更",
    "channel_create": "📁 チャンネル作成",
    "channel_delete": "📁 チャンネル削除",
    "channel_update": "📁 チャンネル変更",
    "role_create": "🛡️ ロール作成",
    "role_delete": "🛡️ ロール削除",
    "role_update": "🛡️ ロール変更",
    "settings_update": "⚙️ Bot 設定変更",
}

EVENT_COLORS: dict[str, discord.Color] = {
    "message_delete": discord.Color.dark_red(),
    "message_bulk_delete": discord.Color.dark_red(),
    "message_edit": discord.Color.orange(),
    "member_join": discord.Color.green(),
    "member_leave": discord.Color.dark_grey(),
    "member_kick": discord.Color.red(),
    "member_ban": discord.Color.dark_red(),
    "member_unban": discord.Color.green(),
    "member_timeout": discord.Color.orange(),
    "member_timeout_release": discord.Color.green(),
    "member_roles": discord.Color.orange(),
    "channel_create": discord.Color.blue(),
    "channel_delete": discord.Color.dark_red(),
    "channel_update": discord.Color.blue(),
    "role_create": discord.Color.blue(),
    "role_delete": discord.Color.dark_red(),
    "role_update": discord.Color.blue(),
    "settings_update": discord.Color.blurple(),
}

DETAIL_LABELS: dict[str, str] = {
    "summary": "内容",
    "changes": "変更",
    "author": "投稿者",
    "attachments": "添付ファイル",
    "message_created_at": "メッセージ作成",
    "account_created_at": "アカウント作成",
    "member_count": "メンバー数",
    "roles_added": "付与したロール",
    "roles_removed": "外したロール",
    "duration": "期間",
    "count": "件数",
    "before_content": "変更前の本文",
    "notice": "補足",
}

CONFIG_LABELS: dict[str, str] = {
    "enabled": "監査ログ",
    "log_channel_id": "ログ送信先",
    "excluded_channel_ids": "監視から除外するチャンネル",
    "record_content": "本文の記録",
    "retention_days": "保持日数",
}


def _mention_channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "未設定"


def _format_config_value(key: str, value: Any) -> str:
    if key == "enabled":
        return "ON" if value else "OFF"
    if key == "record_content":
        return "ON" if value else "OFF"
    if key == "log_channel_id":
        return _mention_channel(value)
    if key == "excluded_channel_ids":
        return f"{len(value or [])} 件"
    if key == "retention_days":
        return f"{value} 日"
    return str(value)


def _actor_text(event: audit_service.LogEvent) -> str:
    if event.actor_id is not None:
        name = event.actor_name or "名前不明"
        return f"{discord.utils.escape_markdown(name)} (`{event.actor_id}`)"
    return f"{UNKNOWN_ACTOR}（監査ログで特定できませんでした）"


def _summary_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "\n".join(discord.utils.escape_mentions(str(item)) for item in value) or "—"
    return discord.utils.escape_mentions(str(value))


def event_embed(event: audit_service.LogEvent) -> discord.Embed:
    """監査イベント 1 件の Embed を組み立てる（メンションは常に無効化して送る）。"""
    embed = discord.Embed(
        title=EVENT_TITLES.get(event.event_type, "📝 監査イベント"),
        color=EVENT_COLORS.get(event.event_type, discord.Color.blurple()),
        timestamp=datetime.now(UTC),
    )
    field(embed, "実行者", _actor_text(event), inline=False)
    if event.target_name or event.target_id:
        target = discord.utils.escape_markdown(event.target_name or "名前不明")
        if event.target_id:
            target = f"{target} (`{event.target_id}`)"
        field(embed, "対象", target, inline=True)
    if event.channel_id:
        field(embed, "チャンネル", _mention_channel(event.channel_id), inline=True)
    if event.message_id:
        field(embed, "メッセージ ID", str(event.message_id), inline=True)
    for key, value in event.detail.items():
        label = DETAIL_LABELS.get(key)
        if label is None or value in (None, "", []):
            continue
        field(embed, label, _summary_text(value), inline=key not in {"changes", "roles_added", "roles_removed"})
    if event.content is not None:
        field(embed, "本文", event.content, inline=False)
    return embed


def log_channel_problem(
    channel: Any,
    guild: discord.Guild,
    me: discord.Member | None = None,
) -> str | None:
    """ログ送信先として使えるチャンネルかを検証する（公開なら拒否）。

    `@everyone` が閲覧できるチャンネル（`view_channel` が許可されている）は、
    削除されたメッセージ本文などが漏れるため設定を拒否する。カテゴリの権限や
    チャンネル単位の上書きは `permissions_for()` が合成して判定する。
    """
    if not isinstance(channel, discord.TextChannel):
        return "ログ送信先には、サーバー内のテキストチャンネルを指定してください。"
    if channel.guild.id != guild.id:
        return "このサーバーのチャンネルを指定してください。"
    if channel.permissions_for(guild.default_role).view_channel:
        return (
            f"{channel.mention} は `@everyone` が閲覧できる公開チャンネルです。"
            "監査ログには削除・編集されたメッセージの情報が含まれるため、"
            "`@everyone` の「チャンネルを見る」を拒否した非公開チャンネルを指定してください。"
        )
    if me is not None:
        permissions = channel.permissions_for(me)
        missing = [
            label
            for name, label in (("send_messages", "メッセージを送信"), ("embed_links", "埋め込みリンク"))
            if not getattr(permissions, name, False)
        ]
        if missing:
            return (
                f"Bot に {channel.mention} の「{'」「'.join(missing)}」権限がありません。"
                "チャンネルの権限を修正してから、もう一度設定してください。"
            )
    return None


class AuditLogging(commands.Cog):
    """詳細監査ログの記録と設定。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_unload(self) -> None:
        if self.cleanup_loop.is_running():
            self.cleanup_loop.cancel()

    # -- 定期クリーンアップ ---------------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # 接続後に開始する（オフラインのテストでは動かさない）。初回は起動時クリーンアップを兼ねる。
        if not self.cleanup_loop.is_running():
            self.cleanup_loop.start()

    @tasks.loop(hours=1)
    async def cleanup_loop(self) -> None:
        try:
            deleted = await audit_service.cleanup_expired(self.bot.db)
        except Exception:
            logger.exception("監査ログの期限切れ削除に失敗しました")
            return
        if deleted:
            logger.info("保持期限を過ぎた監査ログを %s 件削除しました", deleted)

    @cleanup_loop.before_loop
    async def before_cleanup_loop(self) -> None:
        await self.bot.wait_until_ready()

    # -- 記録と送信 -----------------------------------------------------------
    async def _active_config(self, guild: discord.Guild | None) -> audit_service.LoggingConfig | None:
        if guild is None or guild.unavailable:
            return None
        config = await audit_service.get_config(self.bot.db, guild.id)
        if not config.enabled or config.log_channel_id is None:
            return None
        return config

    async def _emit(
        self,
        guild: discord.Guild,
        config: audit_service.LoggingConfig,
        event: audit_service.LogEvent,
        *,
        deliver: bool = True,
    ) -> None:
        """イベントを保存し、設定が ON ならログチャンネルへ送る。"""
        try:
            await audit_service.record_event(self.bot.db, config, event)
        except Exception:
            logger.exception("監査ログの保存に失敗しました guild=%s type=%s", guild.id, event.event_type)
        if not deliver or not config.enabled or config.log_channel_id is None:
            return
        channel = guild.get_channel(config.log_channel_id)
        if channel is None:
            await self._warn(
                guild,
                config,
                f"ログ送信先 <#{config.log_channel_id}> が見つかりません（削除された可能性があります）。"
                "監査ログの送信を停止しました。",
            )
            return
        problem = log_channel_problem(channel, guild, guild.me)
        if problem is not None:
            await self._warn(guild, config, problem)
            return
        try:
            await channel.send(
                embed=event_embed(event),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("監査ログの送信に失敗しました guild=%s channel=%s", guild.id, channel.id)

    async def _warn(
        self,
        guild: discord.Guild,
        config: audit_service.LoggingConfig,
        reason: str,
    ) -> None:
        """公開チャンネル等で送信を止めたことを記録し、必要なときだけオーナーへ知らせる。"""
        logger.warning("監査ログの送信を停止しました guild=%s: %s", guild.id, reason)
        try:
            recorded = await audit_service.set_warning(self.bot.db, guild.id, reason)
        except Exception:
            logger.exception("監査ログの警告を保存できませんでした guild=%s", guild.id)
            return
        if not recorded:
            return
        owner: discord.User | None = guild.owner
        if owner is None:
            try:
                owner = await self.bot.fetch_user(guild.owner_id)
            except (discord.HTTPException, discord.NotFound):
                return
        embed = warning_embed(
            "⚠️ 詳細監査ログの送信を停止しました",
            f"サーバー「{discord.utils.escape_markdown(guild.name)}」で、監査ログの送信先を安全に使えません。\n\n"
            f"{reason}\n\n"
            "`/logging channel` で `@everyone` が閲覧できない非公開チャンネルを設定し直してください。",
        )
        try:
            await owner.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            logger.info("監査ログの警告 DM を送れませんでした guild=%s", guild.id)

    # -- 監査ログ（実行者） ---------------------------------------------------
    async def _audit_candidates(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction | None = None,
        *,
        limit: int = 10,
        require_change: str | None = None,
    ) -> list[dict[str, Any]]:
        """`guild.audit_logs()` を読み、判定用の辞書にそろえる（権限が無ければ空）。"""
        candidates: list[dict[str, Any]] = []
        try:
            async for entry in guild.audit_logs(limit=limit, action=action):
                if require_change is not None:
                    changes = {name for name, _ in entry.changes}
                    if require_change not in changes:
                        continue
                candidates.append(
                    {
                        "action": entry.action.name,
                        "target_id": getattr(entry.target, "id", None),
                        "created_at": entry.created_at.isoformat(),
                        "user_id": entry.user_id,
                        "user_name": str(entry.user) if entry.user else None,
                        "count": getattr(entry.extra, "count", None),
                    }
                )
        except (discord.Forbidden, discord.HTTPException):
            logger.info("監査ログを取得できませんでした guild=%s action=%s", guild.id, action)
            return []
        return candidates

    async def _audit_actor(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int | None,
        *,
        require_change: str | None = None,
        count: int | None = None,
    ) -> tuple[int | None, str | None]:
        """厳密に一致した 1 件だけを実行者として返す（推測しない）。"""
        candidates = await self._audit_candidates(guild, action, require_change=require_change)
        match = audit_service.select_audit_actor(
            candidates,
            action=action.name,
            target_id=target_id,
            happened_at=datetime.now(UTC),
            count=count,
        )
        if match is None:
            return None, None
        return match.get("user_id"), match.get("user_name")

    # -- メッセージ -----------------------------------------------------------
    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        config = await self._active_config(message.guild)
        channel_id = getattr(message.channel, "id", None)
        if config is None or channel_id is None or not config.monitors_channel(channel_id):
            return
        author = message.author
        if author.bot:
            return
        detail: dict[str, Any] = {
            "author": f"{author} (`{author.id}`)",
            "message_created_at": message.created_at.isoformat(),
        }
        if message.attachments:
            detail["attachments"] = f"{len(message.attachments)} 件"
        await self._emit(
            message.guild,
            config,
            audit_service.LogEvent(
                event_type="message_delete",
                channel_id=channel_id,
                message_id=message.id,
                content=message.content or None,
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        if not messages:
            return
        first = messages[0]
        guild = first.guild
        config = await self._active_config(guild)
        channel_id = getattr(first.channel, "id", None)
        if config is None or channel_id is None or not config.monitors_channel(channel_id):
            return
        if not any(not message.author.bot for message in messages):
            return
        actor_id, actor_name = await self._audit_actor(
            guild, discord.AuditLogAction.message_bulk_delete, channel_id, count=len(messages)
        )
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="message_bulk_delete",
                actor_id=actor_id,
                actor_name=actor_name,
                channel_id=channel_id,
                detail={"count": f"{len(messages)} 件"},
            ),
        )

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.content == after.content:
            return
        config = await self._active_config(after.guild)
        channel_id = getattr(after.channel, "id", None)
        if config is None or channel_id is None or not config.monitors_channel(channel_id):
            return
        author = after.author
        if author.bot:
            return
        await self._emit(
            after.guild,
            config,
            audit_service.LogEvent(
                event_type="message_edit",
                actor_id=author.id,
                actor_name=str(author),
                channel_id=channel_id,
                message_id=after.id,
                content=after.content or None,
                detail={"before_content": before.content or None},
            ),
        )

    # -- メンバー -------------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        config = await self._active_config(member.guild)
        if config is None or member.bot:
            return
        await self._emit(
            member.guild,
            config,
            audit_service.LogEvent(
                event_type="member_join",
                actor_id=member.id,
                actor_name=str(member),
                target_id=member.id,
                target_name=str(member),
                detail={
                    "account_created_at": member.created_at.isoformat(),
                    "member_count": member.guild.member_count,
                },
            ),
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        guild = member.guild
        config = await self._active_config(guild)
        if config is None or member.bot:
            return
        # キックかどうかは監査ログの一致で判断する（BAN は on_member_ban が扱う）。
        candidates = await self._audit_candidates(guild)
        moment = datetime.now(UTC)
        ban = audit_service.select_audit_actor(candidates, action="ban", target_id=member.id, happened_at=moment)
        if ban is not None:
            return
        kick = audit_service.select_audit_actor(candidates, action="kick", target_id=member.id, happened_at=moment)
        if kick is not None:
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="member_kick",
                    actor_id=kick.get("user_id"),
                    actor_name=kick.get("user_name"),
                    target_id=member.id,
                    target_name=str(member),
                ),
            )
            return
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="member_leave",
                actor_id=member.id,
                actor_name=str(member),
                target_id=member.id,
                target_name=str(member),
            ),
        )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        config = await self._active_config(guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(guild, discord.AuditLogAction.ban, user.id)
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="member_ban",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=user.id,
                target_name=str(user),
            ),
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        config = await self._active_config(guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(guild, discord.AuditLogAction.unban, user.id)
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="member_unban",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=user.id,
                target_name=str(user),
            ),
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        config = await self._active_config(after.guild)
        if config is None or after.bot:
            return
        guild = after.guild
        if before.timed_out_until != after.timed_out_until:
            actor_id, actor_name = await self._audit_actor(
                guild,
                discord.AuditLogAction.member_update,
                after.id,
                require_change="communication_disabled_until",
            )
            until = after.timed_out_until
            if until is not None:
                await self._emit(
                    guild,
                    config,
                    audit_service.LogEvent(
                        event_type="member_timeout",
                        actor_id=actor_id,
                        actor_name=actor_name,
                        target_id=after.id,
                        target_name=str(after),
                        detail={"duration": f"<t:{int(until.timestamp())}:f> まで"},
                    ),
                )
            else:
                await self._emit(
                    guild,
                    config,
                    audit_service.LogEvent(
                        event_type="member_timeout_release",
                        actor_id=actor_id,
                        actor_name=actor_name,
                        target_id=after.id,
                        target_name=str(after),
                    ),
                )
        if set(after.roles) != set(before.roles):
            added = [role for role in after.roles if role not in before.roles]
            removed = [role for role in before.roles if role not in after.roles]
            actor_id, actor_name = await self._audit_actor(
                guild,
                discord.AuditLogAction.member_role_update,
                after.id,
                require_change="$add" if added else "$remove",
            )
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="member_roles",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=after.id,
                    target_name=str(after),
                    detail={
                        "roles_added": [role.name for role in added] or None,
                        "roles_removed": [role.name for role in removed] or None,
                    },
                ),
            )

    # -- チャンネル・ロール ---------------------------------------------------
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        config = await self._active_config(channel.guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(channel.guild, discord.AuditLogAction.channel_create, channel.id)
        await self._emit(
            channel.guild,
            config,
            audit_service.LogEvent(
                event_type="channel_create",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=channel.id,
                target_name=channel.name,
                channel_id=channel.id,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        config = await self._active_config(channel.guild)
        if config is None or not config.monitors_channel(channel.id):
            return
        actor_id, actor_name = await self._audit_actor(channel.guild, discord.AuditLogAction.channel_delete, channel.id)
        await self._emit(
            channel.guild,
            config,
            audit_service.LogEvent(
                event_type="channel_delete",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=channel.id,
                target_name=channel.name,
                channel_id=channel.id,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel) -> None:
        config = await self._active_config(after.guild)
        if config is None or not config.monitors_channel(after.id):
            return
        changes: list[str] = []
        for attribute, label in (
            ("name", "名前"),
            ("topic", "トピック"),
            ("nsfw", "NSFW"),
            ("slowmode_delay", "低速モード"),
            ("bitrate", "ビットレート"),
            ("user_limit", "人数上限"),
        ):
            previous = getattr(before, attribute, None)
            current = getattr(after, attribute, None)
            if previous != current:
                changes.append(f"{label}: {previous} → {current}")
        if getattr(before, "overwrites", None) != getattr(after, "overwrites", None):
            changes.append("権限の上書きを変更")
        if not changes:
            return
        actor_id, actor_name = await self._audit_actor(after.guild, discord.AuditLogAction.channel_update, after.id)
        await self._emit(
            after.guild,
            config,
            audit_service.LogEvent(
                event_type="channel_update",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=after.id,
                target_name=after.name,
                channel_id=after.id,
                detail={"changes": changes},
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        config = await self._active_config(role.guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(role.guild, discord.AuditLogAction.role_create, role.id)
        await self._emit(
            role.guild,
            config,
            audit_service.LogEvent(
                event_type="role_create",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=role.id,
                target_name=role.name,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        config = await self._active_config(role.guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(role.guild, discord.AuditLogAction.role_delete, role.id)
        await self._emit(
            role.guild,
            config,
            audit_service.LogEvent(
                event_type="role_delete",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=role.id,
                target_name=role.name,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        config = await self._active_config(after.guild)
        if config is None:
            return
        changes: list[str] = []
        if before.name != after.name:
            changes.append(f"名前: {before.name} → {after.name}")
        if before.colour != after.colour:
            changes.append(f"色: {before.colour} → {after.colour}")
        if before.permissions.value != after.permissions.value:
            changes.append("権限を変更")
        if before.hoist != after.hoist:
            changes.append(f"メンバー一覧での表示: {before.hoist} → {after.hoist}")
        if before.mentionable != after.mentionable:
            changes.append(f"メンション可否: {before.mentionable} → {after.mentionable}")
        if not changes:
            return
        actor_id, actor_name = await self._audit_actor(after.guild, discord.AuditLogAction.role_update, after.id)
        await self._emit(
            after.guild,
            config,
            audit_service.LogEvent(
                event_type="role_update",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=after.id,
                target_name=after.name,
                detail={"changes": changes},
            ),
        )

    # -- 設定コマンド ---------------------------------------------------------
    def _status_embed(
        self,
        guild: discord.Guild,
        config: audit_service.LoggingConfig,
        stored: int,
    ) -> discord.Embed:
        embed = info_embed(
            "🛡️ 詳細監査ログ（logging）",
            "サーバー内の削除・編集・参加・処罰・構成変更を、非公開のログチャンネルへ記録します。"
            "ギルドごとの明示 opt-in で、既定は OFF です。",
        )
        field(embed, "状態", "ON" if config.enabled else "OFF（既定）", inline=True)
        field(embed, "ログ送信先", _mention_channel(config.log_channel_id), inline=True)
        field(embed, "保存中の記録", f"{stored} 件", inline=True)
        excluded = config.excluded_channel_ids
        field(
            embed,
            "監視から除外しているチャンネル",
            "\n".join(f"<#{channel_id}>" for channel_id in excluded) if excluded else "なし（ログ送信先は自動で除外）",
            inline=False,
        )
        field(
            embed,
            "本文の記録",
            "ON（削除・編集された本文も保存・送信）"
            if config.record_content
            else "OFF（メタ情報のみ。本文は保存も送信もしない）",
            inline=True,
        )
        field(embed, "保持期間", f"{config.retention_days} 日（1〜30 日）", inline=True)
        if config.updated_at:
            who = f"<@{config.updated_by}>" if config.updated_by else "不明"
            field(embed, "最終変更", f"{config.updated_at}\n{who}", inline=False)
        if config.last_warning:
            field(embed, "⚠️ 直近の警告", config.last_warning, inline=False)
        return embed

    async def _show_status(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        try:
            stored = await audit_service.count_events(self.bot.db, ctx.guild.id)
        except Exception:
            logger.exception("監査ログの件数を取得できませんでした guild=%s", ctx.guild.id)
            stored = 0
        await ctx.send(embed=self._status_embed(ctx.guild, config, stored))

    async def _save(self, ctx: commands.Context, **fields: Any) -> None:
        if ctx.guild is None:
            return
        old = await audit_service.get_config(self.bot.db, ctx.guild.id)
        try:
            new, changes = await audit_service.save_config(
                self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
            )
        except ValueError as exc:
            await ctx.send(embed=error_embed("設定を保存できませんでした", str(exc)))
            return
        if changes:
            labels = [
                f"{CONFIG_LABELS.get(key, key)}: "
                f"{_format_config_value(key, values['old'])} → {_format_config_value(key, values['new'])}"
                for key, values in changes.items()
            ]
            event = audit_service.LogEvent(
                event_type="settings_update",
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                detail={"changes": labels},
            )
            # 設定変更自体も監査記録に残す（OFF にする操作は、直前まで ON だった設定で記録）。
            if old.enabled or new.enabled:
                await self._emit(ctx.guild, new if new.enabled else old, event, deliver=new.enabled)
        await self._show_status(ctx)

    @commands.hybrid_group(
        name="logging",
        description="詳細監査ログ（削除・編集・参加・処罰・設定変更）の設定を管理者向けに管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def logging_group(self, ctx: commands.Context) -> None:
        await self._show_status(ctx)

    @logging_group.command(name="status", description="詳細監査ログの現在の設定と保存件数を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._show_status(ctx)

    @logging_group.command(name="enable", description="詳細監査ログを ON にします（ログ送信先の設定が必要です）。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def enable_command(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        if config.log_channel_id is None:
            await ctx.send(
                embed=error_embed(
                    "ログ送信先が未設定です",
                    "先に `/logging channel` で、`@everyone` が閲覧できない非公開のテキストチャンネルを指定してください。",
                )
            )
            return
        channel = ctx.guild.get_channel(config.log_channel_id)
        problem = (
            "ログ送信先のチャンネルが見つかりません（削除された可能性があります）。"
            "`/logging channel` で設定し直してください。"
            if channel is None
            else log_channel_problem(channel, ctx.guild, ctx.guild.me)
        )
        if problem is not None:
            await ctx.send(embed=error_embed("監査ログを有効にできません", problem))
            return
        await self._save(ctx, enabled=True)

    @logging_group.command(name="disable", description="詳細監査ログを OFF にします（記録と送信を停止します）。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disable_command(self, ctx: commands.Context) -> None:
        await self._save(ctx, enabled=False)

    @logging_group.command(name="channel", description="ログの送信先チャンネルを設定します（非公開のみ）。")
    @app_commands.describe(channel="ログの送信先にする非公開のテキストチャンネル")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def channel_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        if ctx.guild is None:
            return
        problem = log_channel_problem(channel, ctx.guild, ctx.guild.me)
        if problem is not None:
            await ctx.send(embed=error_embed("ログ送信先に設定できません", problem))
            return
        await self._save(ctx, log_channel_id=channel.id)

    @logging_group.command(name="content", description="削除・編集されたメッセージ本文を記録するかを切り替えます。")
    @app_commands.describe(enabled="本文も記録するなら True、メタ情報だけなら False")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def content_command(self, ctx: commands.Context, enabled: bool) -> None:
        await self._save(ctx, record_content=enabled)

    @logging_group.command(name="retention", description="監査ログの保持日数を変更します（1〜30 日）。")
    @app_commands.describe(days="保持する日数（1〜30）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def retention_command(self, ctx: commands.Context, days: int) -> None:
        try:
            audit_service.validate_retention(days)
        except ValueError as exc:
            await ctx.send(embed=error_embed("保持日数を変更できません", str(exc)))
            return
        await self._save(ctx, retention_days=days)

    @logging_group.command(name="exclude", description="監視から除外するチャンネルを追加します。")
    @app_commands.describe(channel="監査ログの監視対象から外すチャンネル")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def exclude_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        if channel.id == config.log_channel_id:
            await ctx.send(
                embed=error_embed(
                    "除外できません",
                    "ログ送信先のチャンネルは、無限ループを防ぐため自動で監視対象から外れています。",
                )
            )
            return
        if channel.id in config.excluded_channel_set:
            await ctx.send(embed=info_embed("すでに除外されています", f"{channel.mention} は監視対象外です。"))
            return
        await self._save(ctx, excluded_channel_ids=[*config.excluded_channel_ids, channel.id])

    @logging_group.command(name="include", description="監視から除外しているチャンネルを戻します。")
    @app_commands.describe(channel="監査ログの監視対象に戻すチャンネル")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def include_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        if channel.id not in config.excluded_channel_set:
            await ctx.send(embed=info_embed("除外されていません", f"{channel.mention} は監視対象です。"))
            return
        await self._save(ctx, excluded_channel_ids=[item for item in config.excluded_channel_ids if item != channel.id])

    @logging_group.command(name="test", description="ログ送信先へテスト用の記録を 1 件送ります。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def test_command(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        if config.log_channel_id is None:
            await ctx.send(
                embed=error_embed(
                    "ログ送信先が未設定です",
                    "先に `/logging channel` で非公開のテキストチャンネルを指定してください。",
                )
            )
            return
        channel = ctx.guild.get_channel(config.log_channel_id)
        problem = (
            "ログ送信先のチャンネルが見つかりません。"
            if channel is None
            else log_channel_problem(channel, ctx.guild, ctx.guild.me)
        )
        if problem is not None:
            await ctx.send(embed=error_embed("テスト送信を中止しました", problem))
            return
        try:
            await channel.send(
                embed=success_embed(
                    "🧪 詳細監査ログのテスト送信",
                    f"このチャンネルをログ送信先として利用できます。設定した実行者: {ctx.author.mention}",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            await ctx.send(
                embed=error_embed(
                    "テスト送信に失敗しました",
                    f"{channel.mention} へ送信できませんでした。Bot の権限を確認してください。",
                )
            )
            return
        await ctx.send(
            embed=success_embed("テスト送信しました", f"{channel.mention} を確認してください。"),
        )


__all__ = ["AuditLogging", "event_embed", "log_channel_problem"]


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(AuditLogging(bot))
