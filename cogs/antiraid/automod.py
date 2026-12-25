"""NGワードの Discord 純正 AutoMod（KEYWORD ルール）同期。

Moriq の登録語（`services/ngword.py`）のうち、Discord AutoMod のキーワードに安全に
載せられる語だけを、Bot が作成した専用ルール（管理タグ `AUTOMOD_RULE_NAME`・保存した
ルール ID）へ同期する。**管理者が手動で作成した既存の AutoMod ルールには一切触れない**
（読み取りだけで、編集・削除の対象は名前と作成者・保存 ID が一致する自分のルールだけ）。

- 同期の計画・上限のクランプ・スキップの集計は `services/ngword_automod.py`（Discord 非依存）。
- このモジュールは Discord API の呼び出し、権限の確認、結果の記録と監査ログを担う。
- 失敗しても NGワード本体の登録・設定は変更しない（`last_error` に理由を残すだけ）。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord

from cogs.ui import private_log_channel_problem
from services import ngword, ngword_automod
from services.guild_settings import get_settings as get_guild_settings

from .base import AntiRaidBase

logger = logging.getLogger(__name__)

_PERMISSION_ERROR = "Bot に「サーバー管理（Manage Server）」権限がないため、Discord AutoMod に同期できません。"


class AutomodSyncMixin(AntiRaidBase):
    """Discord AutoMod 同期の実行（`automod_sync` / `automod_remove`）と自動同期。"""

    # -- Discord オブジェクトの変換 ------------------------------------------
    @staticmethod
    def _automod_trigger_type(trigger: Any) -> int:
        value = getattr(trigger, "type", None)
        raw = getattr(value, "value", value)
        if raw is None:
            return 0
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    def _automod_existing_rule(self, rule: Any) -> ngword_automod.ExistingRule:
        trigger = getattr(rule, "trigger", None)
        keywords_raw = getattr(trigger, "keyword_filter", None) or ()
        keywords = tuple(str(keyword) for keyword in keywords_raw)
        creator_id = getattr(rule, "creator_id", None)
        return ngword_automod.ExistingRule(
            id=int(rule.id),
            name=str(getattr(rule, "name", "") or ""),
            creator_id=int(creator_id) if isinstance(creator_id, int) and not isinstance(creator_id, bool) else None,
            trigger_type=self._automod_trigger_type(trigger),
            keywords=keywords,
        )

    def _automod_alert_channel_id(self, guild: discord.Guild, guild_settings: Any) -> int | None:
        """検知ログチャンネルが非公開テキストに設定されているときだけ、AutoMod の通知先にする。"""
        channel_id = getattr(guild_settings, "log_channel_id", None)
        if channel_id is None:
            return None
        channel = guild.get_channel(int(channel_id)) if callable(getattr(guild, "get_channel", None)) else None
        if not isinstance(channel, discord.TextChannel):
            return None
        if private_log_channel_problem(channel, guild, guild.me):
            return None
        return int(channel.id)

    @staticmethod
    def _automod_me_can_manage(guild: discord.Guild) -> bool:
        me = getattr(guild, "me", None)
        permissions = getattr(me, "guild_permissions", None)
        if permissions is None:
            return False
        return bool(getattr(permissions, "manage_guild", False) or getattr(permissions, "administrator", False))

    # -- 結果の記録 ---------------------------------------------------------
    async def _automod_failed(
        self,
        guild_id: int,
        error: str,
        *,
        actor_id: int | None,
        actor_name: str | None,
    ) -> ngword_automod.SyncReport:
        """失敗を記録して結果を返す（NGワード本体や登録には触れない）。"""
        try:
            await ngword_automod.record_sync_failure(self.bot.db, guild_id, error=error)
        except Exception:
            logger.exception("AutoMod 同期の失敗を記録できませんでした guild=%s", guild_id)
        await self._record_ngword_event(
            guild_id,
            event_type="ngword_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            detail={"summary": "Discord AutoMod の同期に失敗", "changes": [f"失敗: {error}"]},
        )
        return ngword_automod.SyncReport(ok=False, action="failed", error=error)

    def _automod_notes(self, *, exempt: ngword_automod.ExemptPlan) -> list[str]:
        notes: list[str] = []
        if exempt.dropped_roles:
            notes.append(
                f"除外ロールが Discord の上限（{ngword_automod.MAX_EXEMPT_ROLES} 件）を超えたため、"
                f"{len(exempt.role_ids)} 件だけ反映しました（{exempt.dropped_roles} 件は未反映）。"
            )
        if exempt.dropped_channels:
            notes.append(
                f"除外チャンネルが Discord の上限（{ngword_automod.MAX_EXEMPT_CHANNELS} 件）を超えたため、"
                f"{len(exempt.channel_ids)} 件だけ反映しました（{exempt.dropped_channels} 件は未反映）。"
            )
        return notes

    def _automod_lock(self, guild_id: int) -> asyncio.Lock:
        """同じギルドの同期・削除を 1 本ずつ実行する（同時実行で専用ルールを二重に作らない）。"""
        key = int(guild_id)
        lock = self._automod_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._automod_locks[key] = lock
        return lock

    # -- 同期 ---------------------------------------------------------------
    async def automod_sync(
        self,
        guild: discord.Guild,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> ngword_automod.SyncReport:
        """NGワードを Discord の AutoMod（KEYWORD ルール）へ同期する。"""
        async with self._automod_lock(guild.id):
            return await self._automod_sync_locked(guild, actor_id=actor_id, actor_name=actor_name)

    async def _automod_sync_locked(
        self,
        guild: discord.Guild,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> ngword_automod.SyncReport:
        db = self.bot.db
        guild_id = int(guild.id)
        try:
            filter_settings = await ngword.get_settings(db, guild_id)
            entries = await ngword.list_entries(db, guild_id)
            guild_settings = await get_guild_settings(db, guild_id)
            sync_settings = await ngword_automod.get_settings(db, guild_id)
        except Exception:
            logger.exception("AutoMod 同期の設定を読み込めませんでした guild=%s", guild_id)
            return await self._automod_failed(
                guild_id,
                "NGワードの設定を読み込めませんでした。",
                actor_id=actor_id,
                actor_name=actor_name,
            )
        if not self._automod_me_can_manage(guild):
            return await self._automod_failed(guild_id, _PERMISSION_ERROR, actor_id=actor_id, actor_name=actor_name)
        try:
            raw_rules = list(await guild.fetch_automod_rules())
        except discord.Forbidden:
            return await self._automod_failed(guild_id, _PERMISSION_ERROR, actor_id=actor_id, actor_name=actor_name)
        except discord.HTTPException as error:
            return await self._automod_failed(
                guild_id,
                f"Discord の AutoMod ルールを取得できませんでした（HTTP {getattr(error, 'status', '?')}）。",
                actor_id=actor_id,
                actor_name=actor_name,
            )
        raw_by_id = {int(rule.id): rule for rule in raw_rules}
        rules = [self._automod_existing_rule(rule) for rule in raw_rules]
        bot_user_id = int(self.bot.user.id) if self.bot.user is not None else None
        managed, problem = ngword_automod.resolve_managed_rule(
            rules, stored_rule_id=sync_settings.rule_id, bot_user_id=bot_user_id
        )
        if problem is not None:
            return await self._automod_failed(guild_id, problem, actor_id=actor_id, actor_name=actor_name)
        managed_raw = raw_by_id.get(managed.id) if managed is not None else None

        plan = ngword_automod.build_keyword_plan(entries)
        skipped_detail = plan.skipped_detail()
        exempt = ngword_automod.build_exempt_plan(
            guild_id=guild_id,
            excluded_role_ids=filter_settings.excluded_role_ids,
            admin_role_ids=guild_settings.admin_role_ids,
            exempt_role_ids=guild_settings.exempt_role_ids,
            excluded_channel_ids=filter_settings.excluded_channel_ids,
        )
        # 除外が Discord の上限（ロール 20 件・チャンネル 50 件）を超えると、除外されるはずの
        # メンバーを Discord 側のルールがブロックしてしまう。切り詰めて有効化せず失敗にする。
        if exempt.dropped_roles or exempt.dropped_channels:
            overflow = []
            if exempt.dropped_roles:
                overflow.append(
                    f"除外ロールが Discord の上限（{ngword_automod.MAX_EXEMPT_ROLES} 件）を "
                    f"{exempt.dropped_roles} 件超えています"
                )
            if exempt.dropped_channels:
                overflow.append(
                    f"除外チャンネルが Discord の上限（{ngword_automod.MAX_EXEMPT_CHANNELS} 件）を "
                    f"{exempt.dropped_channels} 件超えています"
                )
            return await self._automod_failed(
                guild_id,
                "・".join(overflow)
                + "。除外されるはずのメンバーを Discord 側のルールがブロックしないよう同期しませんでした。"
                "フィルタの除外を減らしてから、もう一度同期してください（Moriq 側の判定はそのまま動きます）。",
                actor_id=actor_id,
                actor_name=actor_name,
            )
        notes = self._automod_notes(exempt=exempt)

        # 同期できる語が無い: 自分の管理ルールがあれば削除して片付ける（手動ルールには触れない）。
        if not plan.keywords:
            if managed_raw is None:
                await ngword_automod.record_sync_success(
                    db, guild_id, rule_id=None, synced_count=0, skipped_detail=skipped_detail
                )
                notes.append("同期できる単語がなく、作成するルールもありません（変更なし）。")
                report = ngword_automod.SyncReport(
                    ok=True,
                    action="unchanged",
                    rule_id=None,
                    synced_count=0,
                    skipped_detail=skipped_detail,
                    notes=notes,
                )
                await self._record_ngword_event(
                    guild_id,
                    event_type="ngword_admin_action",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    detail={"summary": "Discord AutoMod 同期: 同期できる単語なし（変更なし）", "changes": notes},
                )
                return report
            try:
                await managed_raw.delete(reason=ngword_automod.AUDIT_REASON)
            except discord.Forbidden:
                return await self._automod_failed(guild_id, _PERMISSION_ERROR, actor_id=actor_id, actor_name=actor_name)
            except discord.HTTPException as error:
                return await self._automod_failed(
                    guild_id,
                    f"Discord AutoMod の管理ルールを削除できませんでした（HTTP {getattr(error, 'status', '?')}）。",
                    actor_id=actor_id,
                    actor_name=actor_name,
                )
            await ngword_automod.record_rule_removed(db, guild_id, skipped_detail=skipped_detail)
            notes.append("同期できる単語がないため、Moriq の管理ルールを削除しました。")
            report = ngword_automod.SyncReport(
                ok=True, action="deleted", rule_id=None, synced_count=0, skipped_detail=skipped_detail, notes=notes
            )
            await self._record_ngword_event(
                guild_id,
                event_type="ngword_admin_action",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=managed.id if managed else None,
                detail={"summary": "Discord AutoMod の管理ルールを削除（同期できる単語なし）", "changes": notes},
            )
            return report

        if managed_raw is None:
            slot_problem = ngword_automod.rule_slot_problem(rules, creating=True)
            if slot_problem is not None:
                return await self._automod_failed(guild_id, slot_problem, actor_id=actor_id, actor_name=actor_name)

        # Discord 側のルールも、全体ドライラン中は無効にする（Moriq が記録だけの間に
        # Discord が投稿をブロックしないように）。有効なのはフィルタ ON かつドライラン OFF のときだけ。
        rule_enabled = bool(filter_settings.enabled and not guild_settings.dry_run)
        payload = ngword_automod.build_rule_payload(
            plan.keywords,
            enabled=rule_enabled,
            exempt=exempt,
            alert_channel_id=self._automod_alert_channel_id(guild, guild_settings),
        )
        if any(not entry.pattern.isascii() for _keyword, entry in plan.items):
            notes.append(ngword_automod.NORMALIZATION_NOTE)
        trigger = discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=payload.keywords)
        actions = [
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.block_message, custom_message=payload.custom_message
            )
        ]
        if payload.alert_channel_id is not None:
            actions.append(
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.send_alert_message, channel_id=payload.alert_channel_id
                )
            )
        exempt_roles = [discord.Object(id=role_id) for role_id in payload.exempt_role_ids]
        exempt_channels = [discord.Object(id=channel_id) for channel_id in payload.exempt_channel_ids]
        try:
            if managed_raw is not None:
                rule = await managed_raw.edit(
                    name=payload.name,
                    trigger=trigger,
                    actions=actions,
                    enabled=payload.enabled,
                    exempt_roles=exempt_roles,
                    exempt_channels=exempt_channels,
                    reason=ngword_automod.AUDIT_REASON,
                )
                action_name = "updated"
            else:
                rule = await guild.create_automod_rule(
                    name=payload.name,
                    event_type=discord.AutoModRuleEventType.message_send,
                    trigger=trigger,
                    actions=actions,
                    enabled=payload.enabled,
                    exempt_roles=exempt_roles,
                    exempt_channels=exempt_channels,
                    reason=ngword_automod.AUDIT_REASON,
                )
                action_name = "created"
        except discord.Forbidden:
            return await self._automod_failed(guild_id, _PERMISSION_ERROR, actor_id=actor_id, actor_name=actor_name)
        except discord.HTTPException as error:
            return await self._automod_failed(
                guild_id,
                f"Discord AutoMod のルールを保存できませんでした（HTTP {getattr(error, 'status', '?')}）。",
                actor_id=actor_id,
                actor_name=actor_name,
            )
        if not filter_settings.enabled:
            notes.append("NGワードフィルタが無効（OFF）のため、Discord のルールも無効にして同期しました。")
        elif guild_settings.dry_run:
            notes.append(
                "全体ドライランが ON のため、Discord のルールも無効にして同期しました"
                "（本番（ドライラン OFF）にすると有効になります）。"
            )
        rule_id = int(rule.id)
        await ngword_automod.record_sync_success(
            db,
            guild_id,
            rule_id=rule_id,
            synced_count=len(payload.keywords),
            skipped_detail=skipped_detail,
        )
        report = ngword_automod.SyncReport(
            ok=True,
            action=action_name,
            rule_id=rule_id,
            synced_count=len(payload.keywords),
            skipped_detail=skipped_detail,
            notes=notes,
        )
        verb = "作成" if action_name == "created" else "更新"
        changes = [
            f"Discord AutoMod の専用ルールを{verb}: {len(payload.keywords)} 語（ルール ID {rule_id}）",
            f"ルールの有効状態: {'ON' if payload.enabled else 'OFF（フィルタが無効）'}",
        ]
        if skipped_detail:
            changes.append(f"スキップ {report.skipped_count} 件")
        changes.extend(notes)
        await self._record_ngword_event(
            guild_id,
            event_type="ngword_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=rule_id,
            detail={"summary": f"Discord AutoMod と同期（{verb}）", "changes": changes},
        )
        return report

    # -- 管理ルールの削除 ---------------------------------------------------
    async def automod_remove(
        self,
        guild: discord.Guild,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> ngword_automod.SyncReport:
        """Moriq が作成した専用ルールだけを削除する（手動ルールには触れない）。"""
        async with self._automod_lock(guild.id):
            return await self._automod_remove_locked(guild, actor_id=actor_id, actor_name=actor_name)

    async def _automod_remove_locked(
        self,
        guild: discord.Guild,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> ngword_automod.SyncReport:
        db = self.bot.db
        guild_id = int(guild.id)
        try:
            sync_settings = await ngword_automod.get_settings(db, guild_id)
        except Exception:
            logger.exception("AutoMod 同期の設定を読み込めませんでした guild=%s", guild_id)
            return await self._automod_failed(
                guild_id,
                "Discord AutoMod 同期の設定を読み込めませんでした。",
                actor_id=actor_id,
                actor_name=actor_name,
            )
        if not self._automod_me_can_manage(guild):
            return await self._automod_failed(guild_id, _PERMISSION_ERROR, actor_id=actor_id, actor_name=actor_name)
        try:
            raw_rules = list(await guild.fetch_automod_rules())
        except discord.Forbidden:
            return await self._automod_failed(guild_id, _PERMISSION_ERROR, actor_id=actor_id, actor_name=actor_name)
        except discord.HTTPException as error:
            return await self._automod_failed(
                guild_id,
                f"Discord の AutoMod ルールを取得できませんでした（HTTP {getattr(error, 'status', '?')}）。",
                actor_id=actor_id,
                actor_name=actor_name,
            )
        raw_by_id = {int(rule.id): rule for rule in raw_rules}
        rules = [self._automod_existing_rule(rule) for rule in raw_rules]
        bot_user_id = int(self.bot.user.id) if self.bot.user is not None else None
        managed, problem = ngword_automod.resolve_managed_rule(
            rules, stored_rule_id=sync_settings.rule_id, bot_user_id=bot_user_id
        )
        if problem is not None:
            return await self._automod_failed(guild_id, problem, actor_id=actor_id, actor_name=actor_name)
        if managed is None or managed.id not in raw_by_id:
            if sync_settings.rule_id is not None:
                # Discord 側で先に削除されていた: 保存していたルール ID・件数を片付ける。
                await ngword_automod.clear_missing_rule(db, guild_id)
                notes = [
                    "Discord 上に管理ルールが見つからなかったため、保存していた同期状態（ルール ID・件数）を片付けました。"
                ]
                summary = "Discord AutoMod 管理ルールの削除: Discord 上に無いため保存状態をクリア"
            else:
                notes = ["削除する Moriq の管理ルールはありませんでした。"]
                summary = "Discord AutoMod 管理ルールの削除: 対象なし"
            await self._record_ngword_event(
                guild_id,
                event_type="ngword_admin_action",
                actor_id=actor_id,
                actor_name=actor_name,
                detail={"summary": summary, "changes": notes},
            )
            return ngword_automod.SyncReport(ok=True, action="unchanged", rule_id=None, notes=notes)
        try:
            await raw_by_id[managed.id].delete(reason=ngword_automod.AUDIT_REASON)
        except discord.Forbidden:
            return await self._automod_failed(guild_id, _PERMISSION_ERROR, actor_id=actor_id, actor_name=actor_name)
        except discord.HTTPException as error:
            return await self._automod_failed(
                guild_id,
                f"Discord AutoMod の管理ルールを削除できませんでした（HTTP {getattr(error, 'status', '?')}）。",
                actor_id=actor_id,
                actor_name=actor_name,
            )
        await ngword_automod.record_rule_removed(db, guild_id)
        notes = [f"Moriq の管理ルール（ID {managed.id}）を削除しました。NGワードの登録とフィルタ設定は変わりません。"]
        await self._record_ngword_event(
            guild_id,
            event_type="ngword_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=managed.id,
            detail={"summary": "Discord AutoMod の管理ルールを削除", "changes": notes},
        )
        return ngword_automod.SyncReport(ok=True, action="deleted", rule_id=None, notes=notes)

    # -- 自動同期（NGワードの変更後）------------------------------------------
    async def automod_autosync_after_change(self, guild: discord.Guild) -> str | None:
        """自動同期が ON のときだけ同期し、コマンドの応答に添える一行を返す。"""
        try:
            sync_settings = await ngword_automod.get_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("AutoMod 同期の設定を読み込めませんでした guild=%s", guild.id)
            return None
        if not sync_settings.enabled:
            return None
        report = await self.automod_sync(guild, actor_id=None, actor_name="自動同期")
        if not report.ok:
            return f"Discord AutoMod 自動同期に失敗しました: {report.error or '不明なエラー'}"
        if report.action == "deleted":
            return "Discord AutoMod 自動同期: 同期できる単語がないため管理ルールを削除しました。"
        if report.action == "unchanged":
            return "Discord AutoMod 自動同期: 同期できる単語がなく、変更はありません。"
        line = f"Discord AutoMod 自動同期: {report.synced_count} 語を同期しました"
        if report.skipped_count:
            line += f"（スキップ {report.skipped_count} 件）"
        return line + "。"
