"""NGワードフィルタ（`/filter`）と、メッセージ受信時の NGワード判定。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。一致した投稿は、フィルタの
処置設定（`delete` 削除のみ / `heat` 削除＋Heat加算 / `warn` 削除＋警告）に従って
処理し、ギルドの全体ドライラン（`dry_run`）が ON の間は削除・Heat 加算・警告を
行わず記録だけ残す。本文そのものは永続ログに保存しない。

**安全側の原則**:
- 除外ロール・除外チャンネル（スレッドは親チャンネルも照合）・管理者/Mod ロール・
  荒らし対策の除外ロール・Bot/Webhook は対象にしない。
- `heat` の段階的処置は既存の安全策（初回 BAN の禁止・隔離ロール未設定なら
  タイムアウトまで）をそのまま通す。
- 設定の閲覧と判定テストはモデレーター以上、変更はサーバー管理（`manage_guild`）。
"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    error_embed,
    group_command,
    hybrid_group,
    info_embed,
    member_is_moderator,
    moderator_only,
    parse_toggle_state,
    personal_reply,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import detections, heat, moderation, ngword, ngword_automod, tuning
from services import logging as audit_service
from services.guild_settings import GuildSettings
from services.guild_settings import get_settings as get_guild_settings
from services.revision import RevisionConflict, current_revision

from .base import AntiRaidBase
from .embeds import (
    _ngword_alert_embed,
    _ngword_automod_result_embed,
    _ngword_automod_status_embed,
    _ngword_list_embed,
    _ngword_status_embed,
    _ngword_test_embed,
)
from .helpers import _message_webhook_id, _monotonic

logger = logging.getLogger(__name__)

NGWORD_RULE = "ngword"


class FilterMixin(AntiRaidBase):
    """NGワードフィルタの検知（`_ngword_review`）と `/filter` コマンド。"""

    # -- 監査ログ -----------------------------------------------------------
    async def _record_ngword_event(
        self,
        guild_id: int,
        *,
        event_type: str,
        actor_id: int | None,
        actor_name: str | None,
        target_id: int | None = None,
        target_name: str | None = None,
        channel_id: int | None = None,
        message_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """詳細監査ログが ON のギルドだけ記録する（記録の失敗で結果を変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type=event_type,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=target_id,
                    target_name=target_name,
                    channel_id=channel_id,
                    message_id=message_id,
                    detail=detail or {},
                ),
            )
        except Exception:
            logger.exception("NGワードフィルタの監査記録に失敗しました guild=%s event=%s", guild_id, event_type)

    async def _record_filter_admin(
        self,
        guild: discord.Guild,
        actor: discord.abc.User | discord.Member,
        *,
        summary: str,
        changes: list[str] | None = None,
    ) -> None:
        await self._record_ngword_event(
            guild.id,
            event_type="ngword_admin_action",
            actor_id=actor.id,
            actor_name=str(actor),
            detail={"summary": summary, "changes": changes or [summary]},
        )

    # -- メッセージ判定 -----------------------------------------------------
    def _excluded_channel(self, channel: Any, excluded: set[int]) -> bool:
        """除外チャンネルか（スレッドは親チャンネルも照合する）。"""
        channel_id = getattr(channel, "id", None)
        if isinstance(channel_id, int) and channel_id in excluded:
            return True
        parent_id = getattr(channel, "parent_id", None)
        return isinstance(parent_id, int) and parent_id in excluded

    async def _ngword_review(self, message: discord.Message, settings: GuildSettings) -> str:
        """NGワードに一致した投稿を処理する。

        戻り値: `"none"`（フィルタ OFF・除外対象・一致なし。通常のスパム判定へ続ける）/
        `"continue"`（一致して記録・通知した。フィルタ自体は削除・Heat 加算・警告の実処置を
        していない＝全体ドライラン中か削除のみのとき。投稿は通常のスパム判定の履歴・時間窓にも
        残し、スパムシグナルがあれば Heat 加算などへ続ける）/
        `"stop"`（`heat`・`warn` の実処置をした。同じ投稿で処置を重ねないよう、呼び出し側は
        履歴だけ残して通常のスパム判定を打ち切る）。

        記録は `detections`（ルール `ngword`）と詳細監査ログ（本文は保存しない）へ、
        通知は検知ログチャンネル（非公開のみ）へ行う。
        """
        if message.guild is None or not isinstance(message.author, discord.Member) or message.author.bot:
            return "none"
        guild = message.guild
        try:
            filter_settings = await ngword.get_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("NGワードの設定を読めませんでした guild=%s", guild.id)
            return "none"
        if not filter_settings.enabled:
            return "none"
        if self._excluded_channel(message.channel, filter_settings.excluded_channel_set):
            return "none"
        author_role_ids = {role.id for role in message.author.roles}
        if author_role_ids & filter_settings.excluded_role_set:
            return "none"
        # 呼び出し側（on_message / on_message_edit）でも確認しているが、将来の別経路から呼ばれても
        # 管理者/Mod・荒らし対策の除外ロールが処置されないよう、この層でも確認する。
        if author_role_ids & settings.exempt_role_set or member_is_moderator(message.author, settings):
            return "none"
        try:
            entries = await ngword.list_entries(self.bot.db, guild.id)
        except Exception:
            logger.exception("NGワードの一覧を読めませんでした guild=%s", guild.id)
            return "none"
        if not entries:
            return "none"
        try:
            entry = ngword.match_entries(entries, message.content)
        except Exception:
            logger.exception("NGワードの判定に失敗しました guild=%s", guild.id)
            return "none"
        if entry is None:
            return "none"

        action = filter_settings.action
        dry_run = settings.dry_run
        stop_after = (not dry_run) and action in (ngword.ACTION_HEAT, ngword.ACTION_WARN)
        result = "stop" if stop_after else "continue"
        try:
            total_heat = await heat.get_heat(
                self.bot.db,
                guild.id,
                message.author.id,
                preset=settings.preset,
                overrides=settings.overrides,
            )
        except Exception:
            logger.exception("NGワード検知時の Heat を読めませんでした guild=%s", guild.id)
            total_heat = 0.0
        record_action = "log_only"
        action_label = ngword.ACTION_LABELS.get(action, action)
        action_result = ""
        if not dry_run:
            stage: heat.Stage | None = None
            applied_action: str | None = None
            try:
                if action == ngword.ACTION_HEAT:
                    weight = heat.weights_for(settings.overrides).get(
                        NGWORD_RULE, tuning.HEAT_WEIGHTS.get(NGWORD_RULE, 0.0)
                    )
                    total_heat, reached = await heat.register_violation(
                        self.bot.db,
                        guild.id,
                        message.author.id,
                        weight,
                        preset=settings.preset,
                        overrides=settings.overrides,
                    )
                    # 初回違反で BAN まで飛ばないよう既存の安全策を通す（初回 BAN の禁止・隔離なしキャップ）。
                    prior = await moderation.enforced_actions(self.bot.db, guild.id, message.author.id)
                    reached = heat.effective_stage(reached, prior)
                    reached = heat.cap_stage(reached, quarantine_available=bool(settings.quarantine_role_id))
                    # 一致した投稿は Heat 水準にかかわらず削除する。
                    stage = heat.Stage.DELETE if reached is heat.Stage.NONE else reached
                elif action == ngword.ACTION_WARN:
                    stage = heat.Stage.WARN
                else:
                    stage = heat.Stage.DELETE
                applied_action = await self._apply_action(
                    message,
                    message.author,
                    settings,
                    stage,
                    rule=NGWORD_RULE,
                    detail=(f"NGワード「{entry.pattern}」に一致（{ngword.KIND_LABELS.get(entry.kind, entry.kind)}）"),
                    notice=(
                        f"{message.author.mention} NGワードに一致する投稿を検知しました。繰り返すと処置が強くなります。"
                    ),
                )
            except Exception:
                logger.exception("NGワードの処置に失敗しました guild=%s", guild.id)
                applied_action = None
            record_action = applied_action or "failed"
            applied = applied_action is not None
            action_result = "" if applied else "処置に失敗しました（未処置）"
            action_label = record_action if applied else (str(stage) if stage is not None else "failed")
            if not applied:
                # 処置に失敗したときは通常のスパム判定側でも救えないよう打ち切らない。
                result = "continue"

        detection_id = 0
        try:
            detection_id = await detections.record(
                self.bot.db,
                guild_id=guild.id,
                user_id=message.author.id,
                rule=NGWORD_RULE,
                heat=total_heat,
                action=record_action,
                dry_run=dry_run,
                channel_id=message.channel.id,
                message_id=message.id,
            )
        except Exception:
            logger.exception("NGワードの検知を記録できませんでした guild=%s", guild.id)
        await self._record_ngword_event(
            guild.id,
            event_type="ngword_detection",
            actor_id=None,
            actor_name=None,
            target_id=message.author.id,
            target_name=str(message.author),
            channel_id=message.channel.id,
            message_id=message.id,
            detail={
                "summary": "NGワードに一致した投稿を検知",
                "matched": entry.pattern,
                "kind": ngword.KIND_LABELS.get(entry.kind, entry.kind),
                "action": record_action,
                "dry_run": "ON" if dry_run else "OFF",
                "heat": f"{total_heat:.1f}",
            },
        )

        # 同じ人が続けて一致したとき、検知ログへの通知が埋もれないよう少し間隔を空ける
        # （検知の記録は毎回残る）。
        now = _monotonic()
        alert_key = (guild.id, message.author.id)
        # クールダウンで通知を省くときも古い記録は掃除する（大量の別ユーザーで増え続けない）。
        if len(self._ngword_alert) > 2048:
            cutoff = now - tuning.NGWORD_ALERT_COOLDOWN_SECONDS
            for key in [key for key, stamp in self._ngword_alert.items() if stamp <= cutoff]:
                self._ngword_alert.pop(key, None)
        last = self._ngword_alert.get(alert_key)
        if last is not None and now - last < tuning.NGWORD_ALERT_COOLDOWN_SECONDS:
            return result
        self._ngword_alert[alert_key] = now
        embed = _ngword_alert_embed(
            message.author,
            entry=entry,
            action_label=action_label,
            action_result=action_result,
            dry_run=dry_run,
            total_heat=total_heat if (action == ngword.ACTION_HEAT and not dry_run) else None,
        )
        await self._send_alert(
            guild,
            settings,
            embed,
            {
                "detection_id": detection_id,
                "user_id": message.author.id,
                "stage": record_action,
                "channel_id": message.channel.id,
            },
        )
        return result

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        """編集後の本文も NGワード判定する（無害な投稿にあとから NG ワードを書き足すすり抜け対策）。"""
        if before.content == after.content:
            return
        if after.guild is None:
            return
        if self.bot.user is not None and after.author.id == self.bot.user.id:
            return
        if after.author.bot or _message_webhook_id(after) is not None:
            return
        if not isinstance(after.author, discord.Member):
            return
        try:
            settings = await get_guild_settings(self.bot.db, after.guild.id)
        except Exception:
            logger.exception("ギルド設定を読めませんでした guild=%s", after.guild.id)
            return
        exempt = settings.exempt_role_set
        if exempt and any(role.id in exempt for role in after.author.roles):
            return
        if member_is_moderator(after.author, settings):
            return
        await self._ngword_review(after, settings)

    # -- コマンド -----------------------------------------------------------
    async def _filter_status_embed(self, guild: discord.Guild) -> discord.Embed:
        settings = await ngword.get_settings(self.bot.db, guild.id)
        counts = await ngword.count_entries(self.bot.db, guild.id)
        guild_settings: GuildSettings | None = None
        try:
            guild_settings = await get_guild_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("ギルド設定を読めませんでした guild=%s", guild.id)
        automod: ngword_automod.AutomodSyncSettings | None = None
        try:
            automod = await ngword_automod.get_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("Discord AutoMod 同期の設定を読めませんでした guild=%s", guild.id)
        return _ngword_status_embed(settings, counts, guild_settings, automod)

    @hybrid_group(
        name="filter",
        description="NGワードフィルタ（単語・フレーズ・正規表現）の設定と判定テストを行います。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @moderator_only()
    async def filter_group(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        await personal_reply(ctx, embed=await self._filter_status_embed(ctx.guild))

    @group_command(filter_group, name="status", description="NGワードフィルタの設定と登録数を表示します。")
    @commands.guild_only()
    @moderator_only()
    async def filter_status(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        await personal_reply(ctx, embed=await self._filter_status_embed(ctx.guild))

    @group_command(filter_group, name="toggle", description="NGワードフィルタを ON / OFF にします。")
    @app_commands.describe(state="on で有効、off で無効（省略時は切り替え）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_toggle(self, ctx: commands.Context, state: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            target = parse_toggle_state(state)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await ngword.get_settings(self.bot.db, guild.id)
        enabling = (not current.enabled) if target is None else target
        if enabling == current.enabled:
            body = "すでに ON になっています。" if enabling else "すでに OFF になっています。"
            await ctx.reply(embed=info_embed("変更ありません", body), mention_author=False)
            return
        try:
            updated = await ngword.update_settings(
                self.bot.db,
                guild.id,
                enabled=enabling,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました",
                    "ほかの操作で設定が変わっています。もう一度 `/filter status` で確認してから操作してください。",
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        summary = "NGワードフィルタを有効にしました。" if updated.enabled else "NGワードフィルタを無効にしました。"
        await self._record_filter_admin(guild, ctx.author, summary=summary)
        auto_note = await self._automod_autosync_with_defer(ctx, guild)
        body = summary + (f"\n{auto_note}" if auto_note else "")
        await ctx.reply(embed=success_embed("設定を変更しました", body), mention_author=False)

    @group_command(filter_group, name="action", description="NGワードに一致したときの処置を設定します。")
    @app_commands.describe(action="delete=削除のみ / heat=削除＋Heat加算 / warn=削除＋警告")
    @app_commands.choices(
        action=[
            app_commands.Choice(name="削除のみ (delete)", value=ngword.ACTION_DELETE),
            app_commands.Choice(name="削除＋Heat加算・段階的処置 (heat)", value=ngword.ACTION_HEAT),
            app_commands.Choice(name="削除＋警告 (warn)", value=ngword.ACTION_WARN),
        ]
    )
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_action(self, ctx: commands.Context, action: str) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            new_action = ngword.validate_action(action)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await ngword.get_settings(self.bot.db, guild.id)
        if new_action == current.action:
            await ctx.reply(embed=info_embed("変更ありません", "すでにその処置です。"), mention_author=False)
            return
        try:
            updated = await ngword.update_settings(
                self.bot.db,
                guild.id,
                action=new_action,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed("設定が変わりました", "もう一度 `/filter status` で確認してから操作してください。"),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        label = ngword.ACTION_LABELS.get(updated.action, updated.action)
        summary = f"NGワードの処置を「{label}」に変更しました。{ngword.ACTION_DESCRIPTIONS.get(updated.action, '')}"
        await self._record_filter_admin(guild, ctx.author, summary=summary)
        await ctx.reply(embed=success_embed("設定を変更しました", summary), mention_author=False)

    @group_command(filter_group, name="add", description="NGワード（単語・フレーズ、または正規表現）を追加します。")
    @app_commands.describe(
        word="追加する単語・フレーズ（1 語 100 文字まで）",
        regex="True なら正規表現として追加します（後方参照・入れ子/隣り合う繰り返しは不可）",
    )
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_add(self, ctx: commands.Context, *, word: str, regex: bool = False) -> None:
        guild = ctx.guild
        assert guild is not None
        if regex:
            try:
                entry = await ngword.add_regex(self.bot.db, guild.id, word, created_by=ctx.author.id)
            except ValueError as error:
                await ctx.reply(embed=error_embed("追加できません", str(error)), mention_author=False)
                return
            counts = await ngword.count_entries(self.bot.db, guild.id)
            summary = f"正規表現を追加: {entry.pattern}"
            await self._record_filter_admin(
                guild,
                ctx.author,
                summary=summary,
                changes=[
                    f"正規表現 `{entry.id}`: {entry.pattern}（{counts[ngword.KIND_REGEX]}/{ngword.MAX_REGEXES} 本）"
                ],
            )
            embed = success_embed("正規表現を追加しました", f"`{entry.pattern}`（#{entry.id}）")
            await ctx.reply(embed=embed, mention_author=False)
            return
        try:
            result = await ngword.add_words(self.bot.db, guild.id, word, created_by=ctx.author.id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("追加できません", str(error)), mention_author=False)
            return
        lines: list[str] = []
        changes: list[str] = []
        if result.added:
            added_text = "、".join(f"`{entry.pattern}`（#{entry.id}）" for entry in result.added[:10])
            lines.append(
                f"追加: {added_text}" + (f" ほか {len(result.added) - 10} 語" if len(result.added) > 10 else "")
            )
            changes.extend(f"単語 #{entry.id}: {entry.pattern}" for entry in result.added[:20])
        if result.duplicates:
            lines.append("すでに登録済み: " + "、".join(f"`{word}`" for word in result.duplicates[:10]))
        if result.rejected:
            lines.append(
                "追加できなかったもの: "
                + " / ".join(f"`{word[:30]}`（{reason}）" for word, reason in result.rejected[:5])
            )
        if not lines:
            await ctx.reply(
                embed=info_embed("追加できませんでした", "追加できる単語がありませんでした。"), mention_author=False
            )
            return
        body = "\n".join(lines)
        if result.added:
            await self._record_filter_admin(
                guild, ctx.author, summary=f"NGワードを {len(result.added)} 語追加", changes=changes
            )
            auto_note = await self._automod_autosync_with_defer(ctx, guild)
            if auto_note:
                body = f"{body}\n{auto_note}"
            await ctx.reply(embed=success_embed("NGワードを追加しました", body), mention_author=False)
        elif result.duplicates and not result.rejected:
            await ctx.reply(embed=info_embed("すでに登録されています", body), mention_author=False)
        else:
            await ctx.reply(embed=warning_embed("一部または全部を追加できませんでした", body), mention_author=False)

    @group_command(filter_group, name="remove", description="NGワード（単語・フレーズ・正規表現）を削除します。")
    @app_commands.describe(word="削除する単語・フレーズまたは正規表現の文字列（`/filter list` の表示と同じ形）")
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_remove(self, ctx: commands.Context, *, word: str) -> None:
        guild = ctx.guild
        assert guild is not None
        entry = await ngword.remove_by_value(self.bot.db, guild.id, word)
        if entry is None:
            await ctx.reply(
                embed=error_embed(
                    "見つかりません",
                    "その単語・正規表現は登録されていません。`/filter list` で一覧を確認してください"
                    "（単語は表記ゆれを正規化して照合します）。",
                ),
                mention_author=False,
            )
            return
        label = ngword.KIND_LABELS.get(entry.kind, entry.kind)
        summary = f"{label}を削除: {entry.pattern}"
        await self._record_filter_admin(
            guild, ctx.author, summary=summary, changes=[f"削除 #{entry.id}: {entry.pattern}"]
        )
        body = f"`{entry.pattern}`（#{entry.id}・{label}）"
        if entry.kind == ngword.KIND_WORD:
            auto_note = await self._automod_autosync_with_defer(ctx, guild)
            if auto_note:
                body = f"{body}\n{auto_note}"
        await ctx.reply(embed=success_embed("NGワードを削除しました", body), mention_author=False)

    @group_command(filter_group, name="list", description="登録されている NGワードと正規表現の一覧を表示します。")
    @commands.guild_only()
    @moderator_only()
    async def filter_list(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        entries = await ngword.list_entries(self.bot.db, ctx.guild.id)
        await personal_reply(ctx, embed=_ngword_list_embed(entries), force_ephemeral=True)

    @group_command(
        filter_group,
        name="test",
        description="入力した文章を現在の NGワード設定で判定テストします（実行した人だけに表示）。",
    )
    @app_commands.describe(text="判定を試す文章（1000 文字まで）")
    @commands.guild_only()
    @moderator_only()
    async def filter_test(self, ctx: commands.Context, *, text: str) -> None:
        guild = ctx.guild
        assert guild is not None
        if len(text) > ngword.MAX_TEST_CHARS:
            await ctx.reply(
                embed=error_embed(
                    "文章が長すぎます", f"テストできる文章は {ngword.MAX_TEST_CHARS} 文字以内にしてください。"
                ),
                mention_author=False,
            )
            return
        try:
            settings = await ngword.get_settings(self.bot.db, guild.id)
            entries = await ngword.list_entries(self.bot.db, guild.id)
            entry = ngword.match_entries(entries, text)
        except Exception:
            logger.exception("NGワードの判定テストに失敗しました guild=%s", guild.id)
            await ctx.reply(
                embed=error_embed(
                    "確認できませんでした",
                    "NGワードの設定を読み込めませんでした。時間をおいてもう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        normalized = ngword.normalize_preview(text)
        guild_settings: GuildSettings | None = None
        try:
            guild_settings = await get_guild_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("ギルド設定を読めませんでした guild=%s", guild.id)
        dry_run = guild_settings.dry_run if guild_settings is not None else True
        # 判定テストは「一般のメンバーが今のチャンネルに投稿した場合」を想定する。
        # 実行者自身のロール（管理者・Mod 等）や投稿者の除外ロールは使わず、現在の
        # チャンネルが除外チャンネル（またはスレッドの親）かどうかだけを見る。
        actionable = not self._excluded_channel(ctx.channel, settings.excluded_channel_set)
        embed = _ngword_test_embed(
            entry,
            normalized=normalized,
            settings=settings,
            dry_run=dry_run,
            actionable=actionable,
        )
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @group_command(
        filter_group,
        name="exclude",
        description="NGワード判定の対象外にするロール・チャンネルを設定します（省略時は現在の除外を表示）。",
    )
    @app_commands.describe(
        role="対象外にするロール",
        channel="対象外にするチャンネル",
        state="on=除外に追加 / off=除外から削除（省略時は切り替え）",
    )
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_exclude(
        self,
        ctx: commands.Context,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
        state: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        if role is None and channel is None:
            await personal_reply(ctx, embed=await self._filter_status_embed(guild))
            return
        try:
            target_state = parse_toggle_state(state)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        if role is not None and role.id == guild.id:
            await ctx.reply(
                embed=error_embed(
                    "指定できません", "@everyone は除外ロールに指定できません（全員が対象外になります）。"
                ),
                mention_author=False,
            )
            return
        current = await ngword.get_settings(self.bot.db, guild.id)
        roles = list(current.excluded_role_ids)
        channels = list(current.excluded_channel_ids)
        lines: list[str] = []
        if role is not None:
            was = role.id in roles
            want = (not was) if target_state is None else target_state
            if want == was:
                lines.append(f"ロール {role.mention} は{'すでに除外されています' if want else '除外されていません'}。")
            elif want:
                roles.append(role.id)
                lines.append(f"ロール {role.mention} を除外に追加しました。")
            else:
                roles.remove(role.id)
                lines.append(f"ロール {role.mention} を除外から削除しました。")
        if channel is not None:
            was = channel.id in channels
            want = (not was) if target_state is None else target_state
            if want == was:
                lines.append(
                    f"チャンネル {channel.mention} は{'すでに除外されています' if want else '除外されていません'}。"
                )
            elif want:
                channels.append(channel.id)
                lines.append(f"チャンネル {channel.mention} を除外に追加しました。")
            else:
                channels.remove(channel.id)
                lines.append(f"チャンネル {channel.mention} を除外から削除しました。")
        if roles == current.excluded_role_ids and channels == current.excluded_channel_ids:
            await ctx.reply(embed=info_embed("変更ありません", "\n".join(lines)), mention_author=False)
            return
        try:
            await ngword.update_settings(
                self.bot.db,
                guild.id,
                excluded_role_ids=roles,
                excluded_channel_ids=channels,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed("設定が変わりました", "もう一度 `/filter status` で確認してから操作してください。"),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        await self._record_filter_admin(guild, ctx.author, summary="NGワードの除外設定を変更", changes=lines)
        auto_note = await self._automod_autosync_with_defer(ctx, guild)
        body = "\n".join(lines + ([auto_note] if auto_note else []))
        await ctx.reply(embed=success_embed("除外設定を変更しました", body), mention_author=False)

    # -- Discord 純正 AutoMod 同期（`/filter automod`）--------------------------
    async def _automod_status_embed_for(self, guild: discord.Guild) -> discord.Embed:
        automod = await ngword_automod.get_settings(self.bot.db, guild.id)
        return _ngword_automod_status_embed(automod)

    async def _automod_autosync_with_defer(self, ctx: commands.Context, guild: discord.Guild) -> str | None:
        """自動同期が ON のときだけ、先に応答を defer してから同期する。

        スラッシュコマンドの応答期限（3 秒）を、同期の Discord REST 呼び出しで超えないようにする。
        自動同期が OFF のときは defer しない（通常どおりの即時返信のまま）。
        """
        try:
            sync_settings = await ngword_automod.get_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("Discord AutoMod 同期の設定を読み込めませんでした guild=%s", guild.id)
            return None
        if not sync_settings.enabled:
            return None
        await ctx.defer()
        return await self.automod_autosync_after_change(guild)

    @filter_group.group(
        name="automod",
        description="NGワードを Discord 純正 AutoMod（KEYWORD ルール）へ同期します。",
    )
    @commands.guild_only()
    @moderator_only()
    async def filter_automod(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            assert ctx.guild is not None
            await personal_reply(ctx, embed=await self._automod_status_embed_for(ctx.guild))

    @group_command(
        filter_automod,
        name="status",
        description="Discord AutoMod 同期の設定と状態（最終同期・スキップ理由・エラー）を表示します。",
    )
    @commands.guild_only()
    @moderator_only()
    async def filter_automod_status(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        await personal_reply(ctx, embed=await self._automod_status_embed_for(ctx.guild))

    @group_command(
        filter_automod,
        name="sync",
        description="NGワードを Discord の AutoMod ルール（KEYWORD）へ今すぐ同期します。",
    )
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_automod_sync(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        await ctx.defer()
        report = await self.automod_sync(guild, actor_id=ctx.author.id, actor_name=str(ctx.author))
        await ctx.send(embed=_ngword_automod_result_embed(report), mention_author=False)

    @group_command(
        filter_automod,
        name="toggle",
        description="NGワード変更時の Discord AutoMod 自動同期を ON / OFF にします。",
    )
    @app_commands.describe(state="on で有効、off で無効（省略時は切り替え）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_automod_toggle(self, ctx: commands.Context, state: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            target = parse_toggle_state(state)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await ngword_automod.get_settings(self.bot.db, guild.id)
        enabling = (not current.enabled) if target is None else target
        if enabling == current.enabled:
            body = "すでに ON になっています。" if enabling else "すでに OFF になっています。"
            await ctx.reply(embed=info_embed("変更ありません", body), mention_author=False)
            return
        # ON にすると初回同期で Discord の REST を呼ぶため、先に応答を defer する。
        await ctx.defer()
        try:
            updated = await ngword_automod.update_settings(
                self.bot.db,
                guild.id,
                enabled=enabling,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.send(
                embed=warning_embed(
                    "設定が変わりました",
                    "ほかの操作で設定が変わっています。もう一度 `/filter automod status` で確認してから操作してください。",
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.send(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        if updated.enabled:
            summary = (
                "Discord AutoMod の自動同期を ON にしました。NGワードの追加・削除・除外の変更時に自動で同期します。"
            )
            report = await self.automod_sync(guild, actor_id=ctx.author.id, actor_name=str(ctx.author))
            if report.ok:
                if report.action in {"created", "updated"}:
                    result_line = f"初回同期: {report.synced_count} 語を Discord AutoMod に同期しました（スキップ {report.skipped_count} 件）。"
                elif report.action == "deleted":
                    result_line = "初回同期: 同期できる単語がないため、管理ルールを削除しました。"
                else:
                    result_line = "初回同期: 同期できる単語がなく、変更はありません。"
                body = f"{summary}\n{result_line}"
                embed = success_embed("設定を変更しました", body)
            else:
                body = f"{summary}\n初回同期は失敗しました: {report.error or '不明なエラー'}（設定は保存されています）"
                embed = warning_embed("設定を変更しました（同期は失敗）", body)
            await self._record_filter_admin(guild, ctx.author, summary=summary, changes=[body])
        else:
            summary = (
                "Discord AutoMod の自動同期を OFF にしました。既存の管理ルールは残ります"
                "（削除するには `/filter automod remove`）。"
            )
            await self._record_filter_admin(guild, ctx.author, summary=summary)
            embed = success_embed("設定を変更しました", summary)
        await ctx.send(embed=embed, mention_author=False)

    @group_command(
        filter_automod,
        name="remove",
        description="Moriq が作成した Discord AutoMod の管理ルールだけを削除します（手動ルールには触れません）。",
    )
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def filter_automod_remove(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        await ctx.defer()
        report = await self.automod_remove(guild, actor_id=ctx.author.id, actor_name=str(ctx.author))
        await ctx.send(embed=_ngword_automod_result_embed(report), mention_author=False)
