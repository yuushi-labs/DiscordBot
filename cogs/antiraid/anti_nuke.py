"""Anti-Nuke（監査ログの危険操作を検知し、実行者から危険権限ロールを剥離してタイムアウト）。

監査ログの操作は 2 種類に分かれる:
- 従来のトリガー（チャンネル/ロールの作成・削除、BAN/Kick、`administrator` 付与）:
  検知し、ドライランでなければ実行者の危険権限ロールを剥奪してタイムアウトする。
- 追加トリガー（Webhook 作成・削除、メンバー Prune、危険なロール権限の付与、招待削除、
  サーバー設定の変更）: **既定は検知＋アラート通知のみ**。正規の管理者（オーナー・
  `administrator`・管理者/Mod ロール・除外ロール）と Bot 自身は検知の対象外。
  `manage_guild` だけの実行者は（この操作の実行に必要な権限でもあるため）検知は行うが、
  自動処罰の対象にはしない。自動処罰はギルド単位の明示 opt-in
  （`antinuke_extra_punish_enabled`）かつドライラン OFF のときだけ、処罰対象の実行者に行う。
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any, NamedTuple

import discord
from discord.ext import commands

from cogs.ui import error_embed, permission_label, private_log_channel_problem
from services import antinuke, detections, moderation, tuning
from services import logging as audit_service
from services.guild_settings import GuildSettings, get_settings

from .base import AntiRaidBase
from .constants import _AUDIT_ACTIONS, _EXTRA_AUDIT_ACTIONS
from .helpers import _diff_map, _permission_map

logger = logging.getLogger(__name__)

# 追加トリガーの検知を詳細監査ログ（`audit_log_events`）に残すときのイベント種別。
_ANTINUKE_AUDIT_EVENT = "antinuke_detection"


class _AuditMatch(NamedTuple):
    """監査ログ 1 件から判定した内容（種別・対象の説明・補足）。"""

    action: str
    target: str = ""
    detail: str = ""


def _clean_name(value: object, limit: int = 60) -> str:
    """ユーザー入力を含む名前を Embed に安全に載せる（メンション・Markdown を打ち消す）。"""
    if not isinstance(value, str):
        return ""
    text = discord.utils.escape_mentions(discord.utils.escape_markdown(value.strip()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _object_name(obj: Any) -> str:
    return _clean_name(getattr(obj, "name", None))


def _entry_target_id(entry: discord.AuditLogEntry, target: Any) -> int | None:
    raw = getattr(target, "id", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    raw = getattr(entry, "target_id", None)
    if raw is None:
        raw = getattr(entry, "_target_id", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _channel_label(guild: discord.Guild, channel_id: object) -> str:
    """チャンネル ID を `#名前`（取得できなければ ID）にする。"""
    if isinstance(channel_id, bool):
        return ""
    if isinstance(channel_id, int):
        key = channel_id
    elif isinstance(channel_id, str) and channel_id.isascii() and channel_id.isdigit():
        key = int(channel_id)
    else:
        return ""
    channel = guild.get_channel(key) if hasattr(guild, "get_channel") else None
    name = _object_name(channel) if channel is not None else ""
    return f"#{name}" if name else f"チャンネル ID {key}"


async def _record_detection_audit(
    db: Any,
    guild_id: int,
    *,
    actor_id: int,
    actor_name: str,
    match: _AuditMatch,
    count: int,
    threshold: int,
    result: str,
    extra: bool,
) -> None:
    """詳細監査ログが ON のギルドにだけ、実行者・種別・回数・しきい値・対象を残す。

    記録に失敗しても検知・通知は止めない（監査ログは差し込みであり、守りの本体ではない）。
    """
    try:
        config = await audit_service.get_config(db, guild_id)
        if not config.enabled:
            return
        detail: dict[str, Any] = {
            "trigger": f"{antinuke.describe_action(match.action)}（{match.action}）",
            "count": count,
            "threshold": threshold,
            "result": antinuke.describe_action_result(result),
        }
        if match.target:
            detail["target"] = match.target
        if match.detail:
            detail["permissions"] = match.detail
        if extra:
            detail["notice"] = "追加トリガー（既定は検知のみ・自動処罰は任意）"
        await audit_service.record_event(
            db,
            config,
            audit_service.LogEvent(
                event_type=_ANTINUKE_AUDIT_EVENT,
                actor_id=actor_id,
                actor_name=actor_name,
                detail=detail,
            ),
        )
    except Exception:  # noqa: BLE001 - フェイルセーフ: 監査ログの失敗で検知を止めない
        logger.exception("Anti-Nuke の監査ログを記録できませんでした guild=%s", guild_id)


class AntiNukeMixin(AntiRaidBase):
    """監査ログの危険操作（チャンネル/ロール削除・BAN/Kick・管理者付与・追加トリガー）の検知と処置。"""

    # -- アンチ Nuke --------------------------------------------------------
    def _admin_granted(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> bool:
        if entry.action is not discord.AuditLogAction.member_role_update:
            return False
        before_roles = getattr(getattr(entry, "before", None), "roles", None) or []
        after_roles = getattr(getattr(entry, "after", None), "roles", None) or []
        before = {role.id for role in before_roles}
        after = {role.id for role in after_roles}
        for role_id in after - before:
            role = guild.get_role(role_id)
            if role is not None and role.permissions.administrator:
                return True
        return False

    def _classify_audit_entry(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> _AuditMatch | None:
        """監査ログ 1 件を Anti-Nuke の種別へ分類する（対象外は `None`）。"""
        action = _AUDIT_ACTIONS.get(entry.action)
        if action is not None:
            return _AuditMatch(action, self._legacy_target_text(entry, guild))

        extra_action = _EXTRA_AUDIT_ACTIONS.get(entry.action)
        if extra_action == "webhook_create" or extra_action == "webhook_delete":
            return _AuditMatch(extra_action, self._webhook_target_text(entry, guild))
        if extra_action == "member_prune":
            return _AuditMatch("member_prune", self._prune_target_text(entry))
        if extra_action == "invite_delete":
            return _AuditMatch("invite_delete", self._invite_target_text(entry, guild))
        if extra_action == "guild_update":
            fields = antinuke.changed_guild_fields(entry.before, entry.after)
            if not fields:
                # 権限や通知設定など、対象外のサーバー設定だけが変わった場合は検知しない。
                return None
            return _AuditMatch("guild_update", f"変更点: {'・'.join(fields)}")

        if entry.action is discord.AuditLogAction.member_role_update and self._admin_granted(entry, guild):
            target = getattr(entry, "target", None)
            target_id = _entry_target_id(entry, target)
            return _AuditMatch("admin_grant", f"<@{target_id}>" if target_id else "メンバー")
        if entry.action is discord.AuditLogAction.role_update:
            # ロール名だけの変更では差分に `permissions` が無い（discord.py は変更分だけを入れる）。
            # 権限の変更がある場合だけ判定する。
            before_permissions = getattr(entry.before, "permissions", None) if entry.before else None
            after_permissions = getattr(entry.after, "permissions", None) if entry.after else None
            if before_permissions is None or after_permissions is None:
                return None
            before_map = _diff_map(before_permissions)
            after_map = _diff_map(after_permissions)
            role = getattr(entry, "target", None)
            role_name = _object_name(role)
            role_id = _entry_target_id(entry, role)
            role_text = f"@{role_name}（ID {role_id}）" if role_name else f"ロール ID {role_id or '不明'}"
            if antinuke.role_update_adds_administrator(before_map, after_map):
                return _AuditMatch("admin_grant", role_text)
            granted = [
                name
                for name in antinuke.role_update_adds_dangerous_permissions(before_map, after_map)
                if name != "administrator"
            ]
            if granted:
                detail = "、".join(f"{permission_label(name)}（{name}）" for name in granted)
                return _AuditMatch("role_perm_grant", f"ロール「{role_text}」", detail)
        return None

    def _legacy_target_text(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> str:
        target = getattr(entry, "target", None)
        name = _object_name(target)
        target_id = _entry_target_id(entry, target)
        if entry.action in (discord.AuditLogAction.channel_delete, discord.AuditLogAction.channel_create):
            if name:
                return f"#{name}"
            return f"チャンネル ID {target_id}" if target_id else "チャンネル"
        if entry.action in (discord.AuditLogAction.role_delete, discord.AuditLogAction.role_create):
            if name:
                return f"@{name}"
            return f"ロール ID {target_id}" if target_id else "ロール"
        if name:
            return name
        return f"<@{target_id}>" if target_id else ""

    def _webhook_target_text(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> str:
        target = getattr(entry, "target", None)
        name = _object_name(target)
        target_id = _entry_target_id(entry, target)
        channel_id = getattr(target, "channel_id", None)
        if channel_id is None:
            channel = getattr(target, "channel", None)
            channel_id = getattr(channel, "id", None)
        channel_text = _channel_label(guild, channel_id) if channel_id is not None else ""
        label = f"Webhook「{name}」" if name else (f"Webhook ID {target_id}" if target_id else "Webhook")
        return f"{label}（{channel_text}）" if channel_text else label

    def _prune_target_text(self, entry: discord.AuditLogEntry) -> str:
        extra = getattr(entry, "extra", None)
        removed = getattr(extra, "members_removed", None)
        days = getattr(extra, "delete_member_days", None)
        parts: list[str] = []
        if removed is not None:
            parts.append(f"{removed} 人のメンバーを一括キック")
        else:
            parts.append("メンバーの一括キック（Prune）")
        if days is not None:
            parts.append(f"{days} 日以上非アクティブ")
        return "（".join([parts[0], "・".join(parts[1:])]) + "）" if len(parts) > 1 else parts[0]

    def _invite_target_text(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> str:
        target = getattr(entry, "target", None)
        channel = getattr(target, "channel", None)
        channel_id = getattr(target, "channel_id", None)
        if channel_id is None and channel is not None:
            channel_id = getattr(channel, "id", None)
        channel_text = _channel_label(guild, channel_id) if channel_id is not None else ""
        if channel_text:
            return f"招待（{channel_text}）"
        return "招待"

    def _extra_trigger_exempt(
        self,
        member: discord.Member | None,
        *,
        actor_id: int,
        guild: discord.Guild,
        settings: GuildSettings,
    ) -> bool:
        """追加トリガーで「正規の管理者」として検知の対象外にするか。

        オーナー・`administrator`・管理者/Mod ロール・除外ロールは対象外。`manage_guild` だけの
        実行者は、`guild_update` / `member_prune` / `invite_delete` / `role_perm_grant` の実行に
        必要な権限でもあるため検知は行う（自動処罰の対象にはしない。`_extra_punish_excluded()`）。
        """
        permissions = getattr(member, "guild_permissions", None) if member is not None else None
        return antinuke.is_trusted_actor(
            actor_id=actor_id,
            guild_owner_id=getattr(guild, "owner_id", None),
            has_administrator=bool(getattr(permissions, "administrator", False)),
            role_ids=[role.id for role in getattr(member, "roles", [])] if member is not None else [],
            admin_role_ids=settings.admin_role_set,
            exempt_role_ids=settings.exempt_role_set,
        )

    def _extra_punish_excluded(
        self,
        member: discord.Member | None,
        *,
        actor_id: int,
        guild: discord.Guild,
        settings: GuildSettings,
    ) -> bool:
        """追加トリガーの自動処罰（opt-in）の対象外にする実行者か。

        `administrator` / `manage_guild` 権限・オーナー・管理者/Mod ロール・除外ロールは
        検知しても自動処罰しない（正規の管理者を誤爆させない）。
        """
        permissions = getattr(member, "guild_permissions", None) if member is not None else None
        return not antinuke.can_punish_extra_actor(
            actor_id=actor_id,
            guild_owner_id=getattr(guild, "owner_id", None),
            has_administrator=bool(getattr(permissions, "administrator", False)),
            has_manage_guild=bool(getattr(permissions, "manage_guild", False)),
            role_ids=[role.id for role in getattr(member, "roles", [])] if member is not None else [],
            admin_role_ids=settings.admin_role_set,
            exempt_role_ids=settings.exempt_role_set,
        )

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        if entry.guild is None or entry.user_id is None:
            return
        if self.bot.user is not None and entry.user_id == self.bot.user.id:
            return
        guild = entry.guild
        # サーバー所有者は処罰できない（剥奪しても意味がなく、復旧もできない）。
        if entry.user_id == guild.owner_id:
            return
        member = guild.get_member(entry.user_id)
        settings = await get_settings(self.bot.db, guild.id)
        if member is not None:
            exempt = settings.exempt_role_set
            if exempt and any(role.id in exempt for role in member.roles):
                return

        match = self._classify_audit_entry(entry, guild)
        if match is None or not antinuke.is_dangerous(match.action):
            return
        extra = antinuke.is_extra_trigger(match.action)
        extra_punish_excluded = False
        if extra:
            # 追加トリガーはギルドごとに検知の ON/OFF ができる（既定 ON）。
            if not settings.antinuke_extra_detection_enabled:
                return
            # 正規の管理者（オーナー・administrator・管理者/Mod ロール・除外ロール）は
            # 管理作業で発火しやすいため検知の対象にしない（誤爆防止）。`manage_guild` だけの
            # 実行者は検知するが、自動処罰の対象にはしない。
            if self._extra_trigger_exempt(member, actor_id=entry.user_id, guild=guild, settings=settings):
                return
            extra_punish_excluded = self._extra_punish_excluded(
                member, actor_id=entry.user_id, guild=guild, settings=settings
            )

        key = (guild.id, entry.user_id, match.action)
        now = time.monotonic()
        if now - self._audit_cooldown.get(key, 0.0) < 60:
            return
        stamps = self._audit_counts[key]
        stamps.append(now)
        while stamps and now - stamps[0] > tuning.ANTINUKE_WINDOW_SECONDS:
            stamps.popleft()
        triggered, count = antinuke.should_trigger(match.action, list(stamps), now, tuning.ANTINUKE_WINDOW_SECONDS)
        if not triggered:
            return
        self._audit_cooldown[key] = now
        stamps.clear()
        threshold = antinuke.threshold_for(match.action) or count

        # 追加トリガーは「ドライラン OFF」かつ「自動処罰の opt-in が ON」のときだけ処罰する。
        # 正規の管理者（manage_guild だけの実行者を含む）は opt-in でも処罰しない（alert_only）。
        should_punish = not settings.dry_run and (
            not extra or (settings.antinuke_extra_punish_enabled and not extra_punish_excluded)
        )
        role_stripped = False
        timed_out = False
        if settings.dry_run:
            action_taken = "dry_run"
        elif not should_punish:
            action_taken = "alert_only"
        elif member is None:
            action_taken = "failed"
        else:
            try:
                safe_roles = [
                    role
                    for role in member.roles
                    if role.is_default() or antinuke.is_safe_role(_permission_map(role.permissions))
                ]
                await member.edit(roles=safe_roles, reason=f"Anti-Nuke: {match.action}")
                role_stripped = True
            except discord.HTTPException:
                logger.warning("Anti-Nuke の権限剥奪に失敗しました user=%s", entry.user_id)
            if role_stripped:
                try:
                    await member.timeout(timedelta(days=tuning.MAX_TIMEOUT_DAYS), reason=f"Anti-Nuke: {match.action}")
                    timed_out = True
                except discord.HTTPException:
                    logger.warning("Anti-Nuke のタイムアウトに失敗しました user=%s", entry.user_id)
                if timed_out:
                    await self._notify_punishment(
                        member,
                        action=moderation.ACTION_TIMEOUT,
                        rule="Anti-Nuke（サーバー破壊操作）",
                        detail=(
                            f"操作: {antinuke.describe_action(match.action)}（{tuning.ANTINUKE_WINDOW_SECONDS} 秒以内に "
                            f"{count} 回・しきい値 {threshold} 回）"
                        ),
                        duration_text=f"{tuning.MAX_TIMEOUT_DAYS}日間",
                    )
            action_taken = antinuke.action_result(role_stripped=role_stripped, timed_out=timed_out)

        await detections.record(
            self.bot.db,
            guild_id=guild.id,
            user_id=entry.user_id,
            rule=f"antinuke:{match.action}",
            heat=float(count),
            action=action_taken,
            dry_run=settings.dry_run,
            channel_id=settings.log_channel_id,
        )
        if should_punish and role_stripped:
            # 実際に処置できたときだけ処罰履歴へ残す（ドライラン・失敗・検知のみは残さない）。
            await moderation.record(
                self.bot.db,
                guild_id=guild.id,
                user_id=entry.user_id,
                moderator_id=None,
                action=moderation.ACTION_ANTINUKE,
                reason=f"Anti-Nuke: {match.action}（{antinuke.describe_action_result(action_taken)}）",
            )
        await _record_detection_audit(
            self.bot.db,
            guild.id,
            actor_id=entry.user_id,
            actor_name=_clean_name(getattr(member, "name", None) if member is not None else None)
            or f"ID {entry.user_id}",
            match=match,
            count=count,
            threshold=threshold,
            result=action_taken,
            extra=extra,
        )

        lines = [
            f"実行者: <@{entry.user_id}>",
            f"操作: {antinuke.describe_action(match.action)}（`{match.action}`）",
        ]
        if match.target:
            lines.append(f"対象: {match.target}")
        if match.detail:
            lines.append(f"詳細: {match.detail}")
        lines.append(f"回数: {count} 回 / しきい値: {threshold} 回（{tuning.ANTINUKE_WINDOW_SECONDS} 秒以内）")
        lines.append(f"動作: {antinuke.describe_action_result(action_taken)}")
        if extra and not settings.dry_run and not settings.antinuke_extra_punish_enabled:
            lines.append("追加トリガーは既定で検知のみです（自動処罰は `/antinuke punish_on` で有効にできます）。")
        elif extra and not settings.dry_run and settings.antinuke_extra_punish_enabled and extra_punish_excluded:
            lines.append("サーバー管理（manage_guild）を持つ実行者は自動処罰の対象にしません（検知のみ）。")
        embed = error_embed("🚨 Anti-Nuke 検知", "\n".join(lines))
        await self._notify_owner(embed)
        if settings.log_channel_id is not None:
            channel = guild.get_channel(settings.log_channel_id)
            if isinstance(channel, discord.TextChannel):
                if problem := private_log_channel_problem(channel, guild, guild.me):
                    logger.warning("Anti-Nuke ログの送信を中止しました guild=%s: %s", guild.id, problem)
                else:
                    try:
                        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                    except discord.HTTPException:
                        logger.warning("Anti-Nuke ログの送信に失敗しました guild=%s", guild.id)

    async def _notify_owner(self, embed: discord.Embed) -> None:
        try:
            application = self.bot.application or await self.bot.application_info()
            owner = getattr(application, "owner", None)
            if owner is not None:
                await owner.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("オーナーへの DM 通知に失敗しました（ログチャンネルへ出力します）")
