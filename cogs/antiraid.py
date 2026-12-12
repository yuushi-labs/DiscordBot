"""荒らし対策: Heat 式アンチスパム・アンチレイド（JoinGate / `/panic`）・Anti-Nuke。"""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from cogs.ui import (
    ensure_action,
    ensure_moderator,
    error_embed,
    field,
    info_embed,
    member_is_moderator,
    moderator_only,
    personal_reply,
    role_channel_overwrite_problem,
    role_hierarchy_problem,
    role_is_dangerous,
    success_embed,
    warning_embed,
)
from services import (
    ai_moderation,
    antinuke,
    antispam,
    detections,
    heat,
    lockdown,
    moderation,
    punishment_notice,
    raid,
    slowmode,
    timeutil,
    tuning,
    view_state,
)
from services.guild_settings import GuildSettings, get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

_AUDIT_ACTIONS = {
    discord.AuditLogAction.channel_delete: "channel_delete",
    discord.AuditLogAction.channel_create: "channel_create",
    discord.AuditLogAction.role_delete: "role_delete",
    discord.AuditLogAction.role_create: "role_create",
    discord.AuditLogAction.ban: "ban",
    discord.AuditLogAction.kick: "kick",
}

_STAGE_LABELS = {
    heat.Stage.DELETE: "削除",
    heat.Stage.WARN: "警告",
    heat.Stage.TIMEOUT: "タイムアウト",
    heat.Stage.QUARANTINE: "隔離",
    heat.Stage.KICK: "キック",
    heat.Stage.BAN: "BAN",
}

# 段階 → 処罰履歴のアクション種別（DM 通知のラベルにも使う）。
_STAGE_ACTIONS = {
    heat.Stage.WARN: moderation.ACTION_WARN,
    heat.Stage.TIMEOUT: moderation.ACTION_TIMEOUT,
    heat.Stage.QUARANTINE: moderation.ACTION_QUARANTINE,
    heat.Stage.KICK: moderation.ACTION_KICK,
    heat.Stage.BAN: moderation.ACTION_BAN,
}

# 対象メンバーへ DM で知らせる処置（警告はチャンネルで伝わるため DM しない）。
_DM_STAGES = frozenset({heat.Stage.TIMEOUT, heat.Stage.QUARANTINE, heat.Stage.KICK, heat.Stage.BAN})

# 分散スパムの通知に並べる投稿者の上限（Embed の長さ制限を守る）。
_CROSS_ALERT_USER_LIMIT = 8
# チャンネル履歴をメモリから捨てるまでの猶予（最終投稿からこの秒数を超えたら捨てる）。
_CHANNEL_HISTORY_IDLE_SECONDS = 120


def _cross_spam_alert_embed(
    *,
    cluster: antispam.CrossSpamCluster,
    channel: discord.abc.GuildChannel | None,
    added_heat: dict[int, float],
    queued: tuple[int, ...],
    dry_run: bool,
    slowmode_result: str,
) -> discord.Embed:
    """分散スパム（クロスユーザー連投）の通知 Embed。Heat は加算した人だけを並べる。"""
    title = "🧩 分散スパム検知（お試し監視）" if dry_run else "🧩 分散スパム検知"
    users = [f"<@{user_id}>" for user_id in cluster.author_ids[:_CROSS_ALERT_USER_LIMIT]]
    hidden = len(cluster.author_ids) - len(users)
    targets = " ".join(users) + (f" ほか {hidden} 人" if hidden > 0 else "")
    embed = warning_embed(title, f"対象: {targets}")
    field(embed, "検知項目", f"cross_spam（{cluster.kind}）", inline=True)
    heat_text = f"{len(added_heat)} 人"
    if queued:
        heat_text += f"（{len(queued)} 人は判定後に加算）"
    field(embed, "Heat 加算", heat_text, inline=True)
    field(embed, "チャンネル", channel.mention if channel is not None else "不明", inline=True)
    field(embed, "詳細", cluster.detail, inline=False)
    if added_heat:
        lines = [f"• <@{user_id}> 合計 {total:.1f}" for user_id, total in list(added_heat.items())[:10]]
        field(embed, "Heat（加算後）", "\n".join(lines), inline=False)
    if queued:
        users = " ".join(f"<@{user_id}>" for user_id in queued[:10])
        field(
            embed,
            "加算待ち",
            f"{users}\n個人単位の判定が終わってから加算します（この通知の時点では未加算）。",
            inline=False,
        )
    field(embed, "動作", slowmode_result, inline=False)
    field(
        embed,
        "解除",
        "この通知には解除ボタンがありません。Heat は投稿者ごとに加算しているので、"
        "誤検知の場合は Web ダッシュボードの検知履歴から 1 件ずつ解除してください。",
        inline=False,
    )
    return embed


def _alert_embed(
    member: discord.Member,
    *,
    rule: str,
    total_heat: float,
    stage: str,
    dry_run: bool,
    detail: str = "",
    action_result: str = "",
) -> discord.Embed:
    title = "🚨 荒らし検知（お試し監視）" if dry_run else "🚨 荒らし検知"
    if dry_run:
        action = "処罰せずログのみ（本番ならこの段階を実行）"
    elif action_result:
        action = action_result
    else:
        action = f"処置: `{stage}`"
    embed = warning_embed(title, f"対象: {member.mention}（{member}）")
    field(embed, "検知項目", rule, inline=True)
    field(embed, "Heat", f"{total_heat:.1f}", inline=True)
    field(embed, "段階", stage, inline=True)
    if detail:
        field(embed, "詳細", detail, inline=False)
    field(embed, "動作", action, inline=False)
    return embed


def _ai_alert_embed(
    member: discord.Member,
    outcome: ai_moderation.AiOutcome,
    *,
    heat: float,
    stage: str,
    dry_run: bool,
    action_result: str = "",
) -> discord.Embed:
    """AI 判定のログ Embed（本文は載せない。スコア・カテゴリ・確信度だけ）。"""
    judgment = outcome.judgment
    title = "🤖 AI 検知（お試し）" if dry_run else "🤖 AI 検知"
    embed = warning_embed(title, f"対象: {member.mention}（{member}）")
    if judgment is not None:
        field(embed, "悪質度", f"{judgment.score}/100", inline=True)
        field(
            embed,
            "カテゴリ",
            ai_moderation.CATEGORY_LABELS.get(judgment.category, judgment.category),
            inline=True,
        )
        field(embed, "確信度", f"{judgment.confidence:.2f}", inline=True)
        field(embed, "モデル", judgment.model[:64], inline=True)
    field(embed, "帯", "グレー（Heat 加算のみ）" if outcome.band == "gray" else "アウト（削除＋処置）", inline=True)
    field(embed, "Heat 加算", f"+{heat:.1f}", inline=True)
    field(embed, "段階", stage, inline=True)
    if dry_run:
        action = "処罰せずログのみ（本番ならこの段階を実行）"
    elif action_result:
        action = action_result
    else:
        action = f"処置: `{stage}`"
    field(embed, "動作", action, inline=False)
    field(embed, "判定", ai_moderation.outcome_summary(outcome), inline=False)
    return embed


async def _restore_channels(guild: discord.Guild, previous: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """保存済みの送信権限だけを戻す。復元できなかったチャンネルは残して返す。"""
    restored = 0
    remaining: dict[str, Any] = {}
    for channel_id, value in previous.items():
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            # ロックダウン中に削除されたチャンネルは復元対象から外す（残すと解除が終わらない）。
            logger.info("削除済みのチャンネルを復元対象から除外します channel=%s", channel_id)
            continue
        if not isinstance(channel, discord.TextChannel):
            remaining[channel_id] = value
            continue
        try:
            # 既存の上書きを残し、send_messages だけを変更前の値へ戻す。
            overwrite = channel.overwrites_for(guild.default_role)
            overwrite.send_messages = value
            await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="緊急ロックダウン解除")
            restored += 1
        except discord.NotFound:
            # 取得後に削除された場合も、復元できないだけで解除の完了を妨げない。
            logger.info("削除済みのチャンネルを復元対象から除外します channel=%s", channel_id)
        except discord.HTTPException:
            logger.warning("チャンネル権限の復元に失敗しました channel=%s", channel_id)
            remaining[channel_id] = value
    return restored, remaining


def _permission_map(permissions: discord.Permissions) -> dict[str, bool]:
    return {name: bool(getattr(permissions, name, False)) for name in antinuke.DANGEROUS_PERMISSION_NAMES}


def _diff_map(diff: Any) -> dict[str, bool]:
    return {name: bool(getattr(diff, name, False)) for name in antinuke.DANGEROUS_PERMISSION_NAMES}


async def _release_lockdown(bot: DiscordBot, guild: discord.Guild) -> tuple[int, dict[str, Any], bool, int | None]:
    """ロックダウンを解除する（ギルド単位で排他し、世代を照合して復旧情報を消す）。

    パネルのボタンと `/panic off` が同時に走っても、古い解除が新しいロックダウンの
    復旧情報を消さないよう、取得した `started_at` の行だけを `finish()` で更新する。
    戻り値は (復元件数, 復元できなかったチャンネル, 完了したか, パネルのメッセージ ID)。
    """
    async with lockdown.guild_lock(guild.id):
        active = await lockdown.get_active(bot.db, guild.id)
        if active is None:
            return 0, {}, False, None
        restored, remaining = await _restore_channels(guild, active.previous)
        finished = await lockdown.finish(bot.db, guild.id, remaining=remaining, started_at=active.started_at)
        return restored, remaining, finished, active.panel_message_id


class DetectionReleaseView(discord.ui.View):
    def __init__(self, cog: AntiRaid) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.bot = cog.bot

    @discord.ui.button(
        label="誤検知として解除", style=discord.ButtonStyle.secondary, custom_id="antiraid:alert:release"
    )
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await view_state.get(self.bot.db, interaction.message.id)
        if state is None or state.kind != "detection_alert":
            await interaction.response.send_message(
                embed=error_embed("解除できません", "この検知ログの情報が見つかりません。"), ephemeral=True
            )
            return
        detection_id = int(state.payload["detection_id"])
        user_id = int(state.payload["user_id"])
        await interaction.response.defer()

        # 検知の解除（一度きり・guild/user 一致）は最初の 1 回だけ確定する。
        # すでに解除済みなら副作用を一切実行しない。
        if not state.payload.get("released"):
            released = await detections.release_and_reset_heat(
                self.bot.db,
                detection_id,
                guild_id=interaction.guild.id,
                user_id=user_id,
                released_by=interaction.user.id,
            )
            if not released:
                await view_state.delete(self.bot.db, interaction.message.id)
                await interaction.edit_original_response(
                    embed=info_embed(
                        "解除済みです",
                        "この検知はすでに解除されています（ボタンはもう使えません）。"
                        "現在かかっている処置は、必要ならサーバーのメンバー設定から解除してください。",
                    ),
                    view=None,
                )
                return
            # Heat は release_and_reset_heat でリセット済み。段階の重複判定も消す。
            self.cog.forget_stage(interaction.guild.id, user_id)

        # Discord 側の処置解除（冪等）。失敗しても「解除済み」の記録は残し、
        # ボタンを残して失敗した処置だけ再試行できるようにする。
        member = interaction.guild.get_member(user_id)
        failures: list[str] = []
        if member is not None:
            settings = await get_settings(self.bot.db, interaction.guild.id)
            if member.is_timed_out():
                try:
                    await member.timeout(None, reason=f"誤検知のため解除（{interaction.user.id}）")
                except discord.HTTPException:
                    failures.append("タイムアウトの解除")
            role_id = settings.quarantine_role_id
            if role_id and member.get_role(role_id) is not None:
                role = interaction.guild.get_role(role_id)
                if role is not None:
                    try:
                        await member.remove_roles(role, reason="誤検知のため解除")
                    except discord.HTTPException:
                        failures.append("隔離ロールの解除")

        if failures:
            await view_state.update_payload(
                self.bot.db,
                interaction.message.id,
                kind="detection_alert",
                fields={"released": True, "pending_failures": failures},
                require_status=None,
            )
            await interaction.edit_original_response(
                embed=error_embed(
                    "一部の処置を解除できませんでした",
                    "次の処置を解除できませんでした: "
                    + "、".join(failures)
                    + "\n検知の解除記録は保存済みです。ボタンをもう一度押すと、失敗した処置だけを再試行します。",
                )
            )
            return

        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed("誤検知として解除しました", f"対象: <@{user_id}> の処置を解除しました。"),
            view=None,
        )


class PanicPanelView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="緊急ロックダウンを解除", style=discord.ButtonStyle.success, custom_id="antiraid:panic:off"
    )
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン解除"):
            return
        await interaction.response.defer()
        restored, remaining, finished, _panel_message_id = await _release_lockdown(self.bot, interaction.guild)
        if finished is False:
            await interaction.edit_original_response(
                embed=info_embed(
                    "解除できませんでした",
                    "ロックダウンは解除済みか、新しいロックダウンが始まっています。`/antiraid status` で確認してください。",
                )
            )
            return
        if remaining:
            await interaction.edit_original_response(
                embed=error_embed(
                    "一部のチャンネルを復元できませんでした",
                    f"{restored} 件を復元し、{len(remaining)} 件は失敗しました。もう一度押すと残りを再試行します。",
                )
            )
            return
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。"),
            view=None,
        )


class PanicConfirmView(discord.ui.View):
    """全チャンネルをロックする前に出す確認パネル（永続）。"""

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="ロックダウンを開始", style=discord.ButtonStyle.danger, custom_id="antiraid:panic:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン"):
            return
        # 状態を確保する前に defer する（defer の失敗で `executing` が残らないように）。
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            logger.warning("緊急ロックダウンの応答に失敗しました")
            return
        state = await view_state.claim(self.bot.db, interaction.message.id, "panic_confirm")
        if state is None:
            await interaction.followup.send(
                embed=error_embed("この確認は操作済みです", "すでに開始または中止されています。"), ephemeral=True
            )
            return
        guild = interaction.guild
        view_state.mark_active(self.bot.db, interaction.message.id)
        try:
            # 開始（元の権限の取得 → 変更）を解除と排他する。解除中に開始すると、
            # 復旧情報が消えた後に残りのチャンネルをロックしてしまうため。
            async with lockdown.guild_lock(guild.id):
                if await lockdown.get_active(self.bot.db, guild.id) is not None:
                    await interaction.edit_original_response(
                        embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"), view=None
                    )
                    await view_state.delete(self.bot.db, interaction.message.id)
                    return

                # 対象のチャンネルは一度だけ取得し、復旧情報と実際にロックする対象を一致させる。
                channels = list(guild.text_channels)
                previous: dict[str, Any] = {}
                for channel in channels:
                    previous[str(channel.id)] = channel.overwrites_for(guild.default_role).send_messages
                if await lockdown.begin(self.bot.db, guild.id, previous) is None:
                    await interaction.edit_original_response(
                        embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"), view=None
                    )
                    await view_state.delete(self.bot.db, interaction.message.id)
                    return

                locked = 0
                for channel in channels:
                    try:
                        overwrite = channel.overwrites_for(guild.default_role)
                        overwrite.send_messages = False
                        await channel.set_permissions(
                            guild.default_role, overwrite=overwrite, reason="緊急ロックダウン"
                        )
                        locked += 1
                    except discord.HTTPException:
                        logger.warning("チャンネルのロックに失敗しました channel=%s", channel.id)
        finally:
            view_state.unmark_active(self.bot.db, interaction.message.id)

        embed = error_embed(
            "🚨 緊急ロックダウンを開始しました",
            f"{locked} / {len(previous)} 件のテキストチャンネルで `@everyone` の送信を停止しました。\n"
            "解除するには下のボタンか `/panic off` を使います。",
        )
        message = await interaction.followup.send(embed=embed, view=PanicPanelView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind="panic_panel",
            payload={"channels": previous},
        )
        await lockdown.set_panel_message(self.bot.db, guild.id, message.id)
        await moderation.record(
            self.bot.db,
            guild_id=guild.id,
            user_id=0,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_LOCK,
            reason="緊急ロックダウン",
        )
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed("ロックダウンを開始しました", f"{locked} 件のチャンネルをロックしました。")
        )

    @discord.ui.button(label="中止", style=discord.ButtonStyle.secondary, custom_id="antiraid:panic:abort")
    async def abort(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン"):
            return
        if interaction.message is None or not await view_state.claim(
            self.bot.db, interaction.message.id, "panic_confirm", status="canceled"
        ):
            await interaction.response.send_message(
                embed=error_embed("この確認は操作済みです", "すでに開始または中止されています。"), ephemeral=True
            )
            return
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=info_embed("中止しました", "チャンネルはロックしていません。"), view=None
        )


class AntiRaid(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._recent: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(
            lambda: deque(maxlen=tuning.RECENT_HISTORY + 2)
        )
        # チャンネル単位の直近投稿（複数人の分散スパム判定用。プロセス内メモリ）。
        self._channel_recent: dict[tuple[int, int], deque[antispam.ChannelPost]] = defaultdict(
            lambda: deque(maxlen=tuning.CHANNEL_HISTORY_MAX)
        )
        # 同じ顔ぶれのクラスタで通知を繰り返さないための記録（チャンネル + 顔ぶれ単位）。
        self._cross_alert: dict[tuple[int, int, frozenset[int]], float] = {}
        # 分散スパムで Heat を加算した時刻（ユーザー単位。同じ人に繰り返し加算しない）。
        self._cross_heat: dict[tuple[int, int], float] = {}
        # 個人単位の判定がまだ終わっていない投稿者（その人の処置段階をクラスタの Heat で
        # 押し上げないよう、加算を後回しにする）。重なった処理で消し合わないよう件数で持つ。
        self._pending_local: dict[tuple[int, int], int] = {}
        self._deferred_cross: dict[tuple[int, int], tuple[float, int]] = {}
        self._last_stage: dict[tuple[int, int], str] = {}
        self._joins: dict[int, deque[float]] = defaultdict(deque)
        self._audit_counts: dict[tuple[int, int, str], deque[float]] = defaultdict(deque)
        self._audit_cooldown: dict[tuple[int, int, str], float] = {}
        self._invite_cache: dict[int, tuple[float, set[str], bool]] = {}
        self._views: list[discord.ui.View] = []
        # Jev AI（TypeSafe）による補助判定。API キー未設定・ギルド未 opt-in なら何もしない。
        self.ai = ai_moderation.AiModerator(self.bot.db)

    async def cog_load(self) -> None:
        # 再起動前に実行中のまま残った確認（結果不明）を `interrupted` へ移し、
        # 二重処置せずに「結果を確認してください」と案内できるようにする。
        # 起動時に未精算の AI 仮予約（通信中の再起動など）を安全側で確定計上する。
        try:
            await self.ai.startup_recovery()
        except Exception:
            logger.warning("AI 仮予約の回収に失敗しました（起動は続行します）", exc_info=True)
        moved = await view_state.recover_interrupted(self.bot.db)
        if moved:
            logger.info("中断した確認を %s 件復旧しました", moved)
        self._views = [DetectionReleaseView(self), PanicPanelView(self.bot), PanicConfirmView(self.bot)]
        for view in self._views:
            self.bot.add_view(view)
        # 接続済みの Bot に読み込み直したときは `on_ready` が来ないため、ここでも開始する
        # （reload で復元タスクが止まったままにならないように）。
        if self.bot.is_ready() and not self._slowmode_restore.is_running():
            self._slowmode_restore.start()

    async def cog_unload(self) -> None:
        if self._slowmode_restore.is_running():
            self._slowmode_restore.cancel()
        for view in self._views:
            view.stop()
        self._views.clear()
        # 未精算の仮予約は次回起動時に回収される。HTTP クライアントだけ閉じる。
        with suppress(Exception):
            await self.ai.client.aclose()

    def forget_stage(self, guild_id: int, user_id: int) -> None:
        self._last_stage.pop((guild_id, user_id), None)

    # -- 一時スローモードの自動復元 ------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self._slowmode_restore.is_running():
            self._slowmode_restore.start()

    @tasks.loop(seconds=tuning.SLOWMODE_RESTORE_CHECK_SECONDS)
    async def _slowmode_restore(self) -> None:
        try:
            await self.restore_slowmodes()
        except Exception:
            # タスクが例外で止まると、以降どのチャンネルも復元されなくなる。
            logger.exception("一時スローモードの自動復元タスクでエラーが発生しました")

    async def restore_slowmodes(self, *, now: datetime | None = None) -> int:
        """復元予定時刻を過ぎた一時スローモードを元の秒数に戻す（再起動後も動く）。

        戻せないチャンネルは記録を閉じ、失敗が繰り返されないようにする（404 は削除済み、
        403 は権限喪失で、どちらも再試行しても変わらない）。
        """
        try:
            guards = await slowmode.due(self.bot.db, now=now)
        except Exception:
            logger.exception("一時スローモードの復元待ちを取得できませんでした")
            return 0
        current = timeutil.parse_datetime(now) or datetime.now(UTC)
        restored = 0
        for guard in guards:
            try:
                done = await self._restore_guard(guard, now=current)
            except Exception:
                # 想定外の失敗が 1 件あっても、他のチャンネルの復元は続ける。
                logger.exception("一時スローモードの復元中にエラーが発生しました channel=%s", guard.channel_id)
                continue
            if done:
                restored += 1
        self._prune_channel_history()
        return restored

    async def _restore_guard(self, guard: slowmode.ChannelGuard, *, now: datetime) -> bool:
        """1 件の一時スローモードを戻す。戻せた（又は閉じてよいと判断した）ら True。

        キャッシュに無いチャンネルは API で取り直す（ギルドが一時的に利用できないだけの
        ことがあり、そこで諦めると 10 秒のまま残ってしまう）。権限不足・接続断は
        記録を残して次の周期で再試行し、一定時間たっても戻せないときだけ諦める。
        """
        try:
            # キャッシュは古いことがある（編集直後の遅延・再接続）。復元の判断は API の値で行う。
            channel = await self.bot.fetch_channel(guard.channel_id)
        except discord.NotFound:
            await self._close_guard(guard)
            return False
        except (discord.Forbidden, discord.HTTPException, OSError):
            logger.warning("チャンネルを取得できないため復元を保留します channel=%s", guard.channel_id)
            return await self._abandon_stale_guard(guard, now=now)
        current = max(0, int(getattr(channel, "slowmode_delay", 0) or 0))
        if not slowmode.still_ours(guard, current):
            # モデレーターが後から変えた値は上書きしない（自動復元だけ閉じる）。
            logger.info("スローモードが変更済みのため自動復元しません channel=%s", guard.channel_id)
            await self._close_guard(guard)
            return False
        try:
            await channel.edit(
                slowmode_delay=slowmode.restore_delay(guard),
                reason="荒らし対策: 一時スローモードの自動復元",
            )
        except discord.NotFound:
            await self._close_guard(guard)
            return False
        except discord.Forbidden:
            logger.warning("権限がないため一時スローモードを戻せませんでした channel=%s", guard.channel_id)
            return await self._abandon_stale_guard(guard, now=now)
        except (discord.HTTPException, OSError):
            # 一時的な失敗は次回の周期で再試行する（24 時間たっても戻せなければ諦める）。
            logger.warning("一時スローモードの復元に失敗しました（再試行します） channel=%s", guard.channel_id)
            return await self._abandon_stale_guard(guard, now=now)
        await self._close_guard(guard)
        return True

    async def _close_guard(self, guard: slowmode.ChannelGuard) -> None:
        """復元待ちを閉じる（DB 失敗でタスク全体を止めない）。"""
        try:
            await slowmode.finish(self.bot.db, guard.channel_id)
        except Exception:
            logger.exception("一時スローモードの記録を閉じられませんでした channel=%s", guard.channel_id)

    async def _abandon_stale_guard(self, guard: slowmode.ChannelGuard, *, now: datetime) -> bool:
        """権限不足などが続いたガードを、一定時間後に諦めて閉じるか判定する。"""
        applied_at = timeutil.parse_datetime(guard.applied_at)
        if applied_at is None or (now - applied_at).total_seconds() >= tuning.SLOWMODE_RESTORE_MAX_AGE_SECONDS:
            logger.warning(
                "一時スローモードを戻せないまま期限を過ぎたため諦めます channel=%s（元 %s 秒）",
                guard.channel_id,
                guard.original_delay,
            )
            await self._close_guard(guard)
            return False
        return False

    def _prune_channel_history(self) -> None:
        """使われなくなったチャンネルの履歴・クラスタ記録をメモリから捨てる。"""
        now = time.monotonic()
        idle = [
            key
            for key, posts in self._channel_recent.items()
            if not posts or now - posts[-1].timestamp > _CHANNEL_HISTORY_IDLE_SECONDS
        ]
        for key in idle:
            self._channel_recent.pop(key, None)
        # 後回し中の加算（`_deferred_cross`）は判定中のハンドラが持つので、時刻で消さない。
        for mapping in (self._cross_alert, self._cross_heat):
            for key, value in list(mapping.items()):
                stamp = value[0] if isinstance(value, tuple) else value
                if now - stamp > _CHANNEL_HISTORY_IDLE_SECONDS:
                    mapping.pop(key, None)

    async def _notify_punishment(
        self,
        member: discord.Member,
        *,
        action: str,
        rule: str,
        detail: str | None = None,
        duration_text: str | None = None,
        upcoming: bool = False,
    ) -> bool:
        """処罰内容を対象メンバーへ DM で伝える（DM 拒否などでも処置は続行する）。"""
        guild_name = getattr(getattr(member, "guild", None), "name", "") or "サーバー"
        notice = punishment_notice.build_notice(
            guild_name=guild_name,
            action=action,
            rule=rule,
            detail=detail,
            duration_text=duration_text,
            upcoming=upcoming,
        )
        try:
            await member.send(
                embed=warning_embed(notice.title, notice.description),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.info("処罰の DM を送れませんでした user=%s action=%s", getattr(member, "id", 0), action)
            return False
        return True

    # -- 共通 ---------------------------------------------------------------
    async def _send_alert(
        self,
        guild: discord.Guild,
        settings: GuildSettings,
        embed: discord.Embed,
        payload: dict[str, Any],
    ) -> None:
        if settings.log_channel_id is None:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            message = await channel.send(embed=embed, view=DetectionReleaseView(self))
        except discord.HTTPException:
            logger.warning("検知ログの送信に失敗しました guild=%s", guild.id)
            return
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind="detection_alert",
            payload=payload,
        )

    async def _send_notice(self, guild: discord.Guild, settings: GuildSettings, embed: discord.Embed) -> bool:
        """検知ログへ View なしで通知する（複数人のクラスタ通知など、解除ボタンを持たせないもの）。"""
        if settings.log_channel_id is None:
            return False
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return False
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("検知ログへの通知に失敗しました guild=%s", guild.id)
            return False
        return True

    async def _own_invite_codes(self, guild: discord.Guild) -> tuple[set[str], bool]:
        """自サーバーの招待コード（5 分キャッシュ）と、一覧を取得できたか。

        取得に失敗したときはバニティ URL だけの不完全な集合になる。招待コードを
        「自サーバーのものではない」と決めつけないよう、呼び出し側は 2 つ目の戻り値を見る。
        """
        cached = self._invite_cache.get(guild.id)
        now = time.monotonic()
        if cached is not None and now - cached[0] < 300:
            return cached[1], cached[2]
        codes: set[str] = set()
        if guild.vanity_url_code:
            codes.add(guild.vanity_url_code)
        verified = True
        try:
            for invite in await guild.invites():
                codes.add(invite.code)
        except discord.HTTPException:
            verified = False
            logger.debug("招待一覧を取得できませんでした guild=%s", guild.id)
        self._invite_cache[guild.id] = (now, codes, verified)
        return codes, verified

    async def _quarantine(self, member: discord.Member, settings: GuildSettings) -> str:
        """隔離ロールを付与する。ロールが無い/消えている場合はタイムアウトで代用し、実際の処置を返す。"""
        guild = member.guild
        role_id = settings.quarantine_role_id
        if role_id and (role_id in settings.admin_role_set or role_id in settings.exempt_role_set):
            # 設定の重なりが後から生じた場合（旧データ・手動編集）は隔離ロールとして使わない。
            logger.warning(
                "隔離ロールが管理者/除外ロールと重なっているため、タイムアウトで代用します: guild=%s", guild.id
            )
            role_id = None
        if role_id:
            role = guild.get_role(role_id)
            # 設定後に権限が変わった・Bot より上へ移動した隔離ロールは使わない（付与直前の再検証）。
            if role is not None and (
                role_hierarchy_problem(guild, role) is not None
                or role_is_dangerous(role)
                or role_channel_overwrite_problem(guild, role) is not None
            ):
                logger.warning(
                    "隔離ロールが危険な権限を持つか Bot より上にあるため、タイムアウトで代用します: guild=%s role=%s",
                    guild.id,
                    role_id,
                )
                role = None
            if role is not None:
                # ロールを付けるだけでは既存チャンネルで投稿できてしまうため、各チャンネルに拒否上書きを入れる。
                for channel in guild.text_channels:
                    try:
                        overwrite = channel.overwrites_for(role)
                        for name in tuning.QUARANTINE_DENY_PERMISSIONS:
                            setattr(overwrite, name, False)
                        await channel.set_permissions(role, overwrite=overwrite, reason="荒らし対策: 隔離")
                    except discord.HTTPException:
                        logger.warning("隔離の権限上書きに失敗しました channel=%s", channel.id)
                await member.add_roles(role, reason="荒らし対策: 隔離")
                return "quarantine"
        await member.timeout(
            timedelta(minutes=tuning.TIMEOUT_MINUTES), reason="荒らし対策: 隔離（ロール未設定のためタイムアウト）"
        )
        return "timeout"

    async def _apply_action(
        self,
        message: discord.Message,
        member: discord.Member,
        settings: GuildSettings,
        stage: heat.Stage,
        *,
        rule: str = "",
        detail: str = "",
        notice: str | None = None,
    ) -> str | None:
        """段階的処置を実行し、実際に行った処置名を返す（失敗は `None`）。

        隔離ロールが使えずタイムアウトで代用した場合は `timeout` を返す
        （検知記録・通知も実際の処置にそろえる）。成功した処置は履歴にも残す。
        """
        deleted = True
        try:
            await message.delete()
        except discord.NotFound:
            deleted = True  # すでに削除済みなら目的は達成している
        except discord.HTTPException:
            deleted = False
            logger.warning("スパムメッセージを削除できませんでした message=%s", message.id)

        if stage is heat.Stage.DELETE:
            # 削除できなかったのに「削除で処置した」と記録・通知しない。
            return "delete" if deleted else None

        reason = f"荒らし対策: {_STAGE_LABELS.get(stage, stage)}"
        action = str(stage)  # 実際の処置名（隔離→タイムアウトの代用で変わる）
        action_key = _STAGE_ACTIONS.get(stage)
        if stage is heat.Stage.TIMEOUT:
            duration_text: str | None = f"{tuning.TIMEOUT_MINUTES}分間"
        elif stage is heat.Stage.QUARANTINE and not settings.quarantine_role_id:
            # 隔離ロール未設定のときはタイムアウトで代用する。
            duration_text = f"{tuning.TIMEOUT_MINUTES}分間"
        else:
            duration_text = None
        # Kick / BAN は追放後には DM を送れないため、実行前に伝える。
        if stage in _DM_STAGES and stage in (heat.Stage.KICK, heat.Stage.BAN):
            # 実行前の通知なので「受けました」と断定しない（失敗する可能性がある）。
            await self._notify_punishment(
                member,
                action=action_key,
                rule=rule,
                detail=detail,
                duration_text=duration_text,
                upcoming=True,
            )
        expires_at = None
        try:
            if stage is heat.Stage.WARN:
                await message.channel.send(
                    embed=warning_embed(
                        "警告",
                        notice or f"{member.mention} スパム行為を検知しました。繰り返すと処置が強くなります。",
                    )
                )
            elif stage is heat.Stage.TIMEOUT:
                await member.timeout(timedelta(minutes=tuning.TIMEOUT_MINUTES), reason=reason)
                expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
            elif stage is heat.Stage.QUARANTINE:
                applied_kind = await self._quarantine(member, settings)
                if applied_kind == "timeout":
                    # 隔離ロールが無い/消えている場合は実際の処置（タイムアウト）で記録・通知する。
                    action = str(heat.Stage.TIMEOUT)
                    action_key = moderation.ACTION_TIMEOUT
                    duration_text = f"{tuning.TIMEOUT_MINUTES}分間"
                    expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
            elif stage is heat.Stage.KICK:
                await member.kick(reason=reason)
            elif stage is heat.Stage.BAN:
                await member.ban(reason=reason)
        except discord.HTTPException:
            logger.warning("段階的処置に失敗しました user=%s stage=%s", member.id, stage)
            return None

        if stage in _DM_STAGES and stage not in (heat.Stage.KICK, heat.Stage.BAN):
            # タイムアウト・隔離は処置できたことを確かめてから伝える。
            await self._notify_punishment(
                member, action=action_key, rule=rule, detail=detail, duration_text=duration_text
            )

        if action_key is not None:
            await moderation.record(
                self.bot.db,
                guild_id=message.guild.id,
                user_id=member.id,
                moderator_id=None,
                action=action_key,
                reason=reason,
                expires_at=expires_at,
                message_id=message.id,
            )
        return action

    # -- AI モデレーション（補助判定） --------------------------------------
    async def _ai_review(self, message: discord.Message, settings: GuildSettings) -> None:
        """ローカルで何も検知しなかった投稿を Jev AI に回し、帯に応じてログ・Heat・処置を行う。

        - AI 単独で Kick / Ban はしない（アウト帯でも削除＋警告〜タイムアウトまで）。
        - AI ドライラン（既定 ON）と全体ドライラン中は Heat も加算せずログだけ残す。
        - 判断不能・低確信度は何もしない（ローカル判定に委ねる）。
        """
        if not self.ai.available(settings):
            return
        if message.channel.id in settings.ai_excluded_channel_set:
            return
        try:
            outcome = await self.ai.evaluate(message.guild.id, settings, message.content)
        except Exception:
            # AI の失敗でローカル判定・他のイベントを止めない（本文はログに出さない）。
            logger.warning("AI 判定中にエラーが発生しました guild=%s", message.guild.id, exc_info=True)
            return
        if not outcome.judged or outcome.band == "none" or outcome.judgment is None:
            return

        # 判定中に設定が変わっている可能性がある（`/ai off`・ドライラン・除外 CH・しきい値）。
        # 処置の直前に最新設定を取り直し、無効化・除外・免除・しきい値を再確認する。
        latest = await get_settings(self.bot.db, message.guild.id)
        if (
            not self.ai.available(latest)
            or message.channel.id in latest.ai_excluded_channel_set
            or member_is_moderator(message.author, latest)
        ):
            return
        if latest.exempt_role_set and any(role.id in latest.exempt_role_set for role in message.author.roles):
            return
        judgment = outcome.judgment
        band, ai_heat, ai_action, reason = ai_moderation.decide(
            judgment, latest, min_confidence=latest.ai_min_confidence
        )
        if band == "none":
            return
        outcome = ai_moderation.AiOutcome(
            status=outcome.status, judgment=judgment, band=band, heat=ai_heat, action=ai_action, reason=reason
        )
        settings = latest
        dry_run = latest.dry_run or latest.ai_dry_run
        rule = f"ai:{judgment.category}"
        total_heat = await heat.get_heat(
            self.bot.db,
            message.guild.id,
            message.author.id,
            preset=settings.preset,
            overrides=settings.overrides,
        )
        action = "log_only"
        applied = True
        if not dry_run and outcome.heat > 0:
            total_heat, _stage = await heat.register_violation(
                self.bot.db,
                message.guild.id,
                message.author.id,
                outcome.heat,
                preset=settings.preset,
                overrides=settings.overrides,
            )
        if not dry_run and outcome.band == "out":
            # アウト帯の処置は既存のローカル安全策の範囲内（削除＋警告〜タイムアウト）に限る。
            stage = {
                "delete": heat.Stage.DELETE,
                "warn": heat.Stage.WARN,
                "timeout": heat.Stage.TIMEOUT,
            }.get(settings.ai_out_action or "timeout", heat.Stage.TIMEOUT)
            applied_action = await self._apply_action(
                message,
                message.author,
                settings,
                stage,
                rule=rule,
                detail=ai_moderation.outcome_summary(outcome),
                notice=(
                    f"{message.author.mention} AI 判定により不適切な投稿を検知しました。繰り返すと処置が強くなります。"
                ),
            )
            action = applied_action or "failed"
            applied = applied_action is not None
        elif not dry_run:
            action = "ai_heat"

        detection_id = await detections.record(
            self.bot.db,
            guild_id=message.guild.id,
            user_id=message.author.id,
            rule=rule,
            heat=total_heat,
            action=action,
            dry_run=dry_run,
            channel_id=message.channel.id,
            message_id=message.id,
        )
        await ai_moderation.record_judgment(
            self.bot.db,
            guild_id=message.guild.id,
            user_id=message.author.id,
            channel_id=message.channel.id,
            message_id=message.id,
            outcome=outcome,
            action=action,
            heat=outcome.heat,
            dry_run=dry_run,
        )
        if applied:
            stage_text = action
            action_result = ""
        elif settings.ai_out_action == "delete":
            stage_text = "削除に失敗しました"
            action_result = "削除に失敗しました（未処置）"
        else:
            # 削除は先に実行している。追加の処置（タイムアウト等）だけが失敗した可能性がある。
            stage_text = "一部の処置に失敗（削除は実行済みの可能性）"
            action_result = "追加の処置に失敗しました（削除は実行済みの可能性）"
        embed = _ai_alert_embed(
            message.author,
            outcome,
            heat=outcome.heat,
            stage=stage_text,
            dry_run=dry_run,
            action_result=action_result,
        )
        await self._send_alert(
            message.guild,
            settings,
            embed,
            {
                "detection_id": detection_id,
                "user_id": message.author.id,
                "stage": action,
                "channel_id": message.channel.id,
                "ai": True,
            },
        )

    # -- アンチスパム -------------------------------------------------------
    def _can_manage_channel(self, channel: discord.abc.GuildChannel) -> bool:
        """そのチャンネルで `channel.edit()` できるか（チャンネル上書きを反映して判定する）。"""
        me = getattr(channel.guild, "me", None)
        if me is None:
            return False
        try:
            return bool(channel.permissions_for(me).manage_channels)
        except (AttributeError, TypeError):
            # 判定できない種類のチャンネルはギルド全体の権限で代用する。
            permissions = getattr(me, "guild_permissions", None)
            return bool(permissions and permissions.manage_channels)

    async def _guard_channel(self, channel: discord.abc.GuildChannel, settings: GuildSettings) -> str:
        """検知したチャンネルを一時スローモードにする。実行したこと（又はできなかった理由）を返す。

        元の秒数を保存して一定時間後に自動で戻す。ドライラン中・権限不足・クールダウン中は
        変更せず、その旨を返して通知だけにとどめる（安全にフォールバック）。
        """
        seconds = tuning.CROSS_SPAM_SLOWMODE_SECONDS
        if settings.dry_run:
            return f"処置せずログのみ（本番なら {seconds} 秒の一時スローモード）"
        if not isinstance(channel, discord.TextChannel):
            return "テキストチャンネル以外なのでスローモードは変更せず通知のみ"
        if not self._can_manage_channel(channel):
            return "Bot にチャンネル管理権限がないため通知のみ"
        original = max(0, int(getattr(channel, "slowmode_delay", 0) or 0))
        if original >= seconds:
            # すでに同じかそれ以上に遅い。元の値を壊さないよう触らない。
            return f"すでにスローモード {original} 秒のため変更なし"
        guard = await slowmode.begin(
            self.bot.db,
            guild_id=channel.guild.id,
            channel_id=channel.id,
            original_delay=original,
            applied_delay=seconds,
        )
        if guard is None:
            return "一時スローモードはクールダウン中（又は発動中）のため通知のみ"
        try:
            await channel.edit(slowmode_delay=seconds, reason="荒らし対策: 分散スパム（クロスユーザー連投）")
        except discord.HTTPException:
            # 設定できなかったら復元待ちを残さない（後で元の値へ戻す必要がない）。
            await slowmode.finish(self.bot.db, channel.id)
            logger.warning("一時スローモードを設定できませんでした channel=%s", channel.id)
            return "スローモードを設定できませんでした（通知のみ）"
        minutes = max(1, tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS // 60)
        return f"{seconds} 秒のスローモードを一時設定（{minutes} 分後に元の {original} 秒へ自動復元）"

    async def _handle_cross_spam(
        self,
        message: discord.Message,
        settings: GuildSettings,
        now: float,
        own_invite_codes: set[str],
        *,
        history: tuple[antispam.ChannelPost, ...] = (),
        include_invites: bool = True,
    ) -> bool:
        """チャンネル直近の投稿から分散スパムを検知し、Heat 加算・通知・一時スローモードを行う。

        件数だけでは発火させない（`antispam.detect_cross_spam` が類似又は同じリンクで
        つながった投稿だけをクラスタとして返す）。Heat はそのクラスタの投稿者にだけ付け、
        同じ時間帯に普通に会話していた人には付けない。
        戻り値は「分散スパムとして扱った（AI 判定へ回さない）」かどうか。
        """
        channel_key = (message.guild.id, message.channel.id)
        cluster = antispam.detect_cross_spam(
            list(history),
            author_id=message.author.id,
            content=message.content,
            now=now,
            own_invite_codes=own_invite_codes,
            include_invites=include_invites,
        )
        if cluster is None:
            return False

        # 同じ顔ぶれのクラスタで、短時間に何度も通知・加算を繰り返さない。
        # 別の顔ぶれのクラスタが交互に来ても、それぞれのクールダウンを保つ。
        alert_key = (*channel_key, frozenset(cluster.author_ids))
        previous = self._cross_alert.get(alert_key)
        if previous is not None and now - previous < tuning.CROSS_SPAM_CLUSTER_COOLDOWN_SECONDS:
            return True
        self._cross_alert[alert_key] = now

        weight = antispam.total_weight([antispam.Signal("cross_spam")], heat.weights_for(settings.overrides))
        added: dict[int, float] = {}
        queued: list[int] = []
        for user_id in cluster.author_ids:
            heat_key = (message.guild.id, user_id)
            if heat_key in self._pending_local:
                # その人の個人単位の判定が終わるまで加算を後回しにする（処置段階を押し上げない）。
                # クールダウン中の人・すでに積んでいる人は「加算待ち」に数えない
                # （通知で実際には加算されない人を待ちとして見せない）。
                last_heat = self._cross_heat.get(heat_key)
                if last_heat is not None and now - last_heat < tuning.CROSS_SPAM_CLUSTER_COOLDOWN_SECONDS:
                    continue
                if heat_key not in self._deferred_cross:
                    self._deferred_cross[heat_key] = (weight, message.channel.id)
                    queued.append(user_id)
                continue
            total_heat = await self._add_cross_heat(
                message,
                settings,
                user_id,
                weight,
                now,
                channel_id=message.channel.id,
                message_id=message.id if user_id == message.author.id else None,
            )
            if total_heat is not None:
                added[user_id] = total_heat

        slowmode_result = await self._guard_channel(message.channel, settings)
        embed = _cross_spam_alert_embed(
            cluster=cluster,
            channel=message.channel,
            added_heat=added,
            queued=tuple(queued),
            dry_run=settings.dry_run,
            slowmode_result=slowmode_result,
        )
        await self._send_notice(message.guild, settings, embed)
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not isinstance(message.author, discord.Member):
            return
        settings = await get_settings(self.bot.db, message.guild.id)
        exempt = settings.exempt_role_set
        if exempt and any(role.id in exempt for role in message.author.roles):
            return
        if member_is_moderator(message.author, settings):
            return

        key = (message.guild.id, message.author.id)
        history = self._recent[key]
        now = time.monotonic()
        # 個人単位の判定が終わるまでは「判定中」として登録する（履歴に載せる前に行い、
        # 別のハンドラが先にクラスタの Heat を加算して処置段階を押し上げないようにする）。
        self._pending_local[key] = self._pending_local.get(key, 0) + 1

        released = False

        async def release() -> None:
            """「判定中」を 1 つ解除する（最後の 1 つなら後回しにした加算を反映する）。

            何度呼ばれても 1 回だけ効く（個人単位の判定直後と、例外時の後始末の両方から
            呼ばれるため。2 回目で別の投稿の「判定中」を消してしまわないようにする）。
            """
            nonlocal released
            if released:
                return
            released = True
            remaining = self._pending_local.get(key, 1) - 1
            if remaining > 0:
                self._pending_local[key] = remaining
                return
            self._pending_local.pop(key, None)
            await self._flush_deferred_cross(message, settings, key)

        try:
            await self._process_message(message, settings, key, history, now, on_local_done=release)
        finally:
            if not released:
                # 判定の途中で失敗しても「判定中」を残さない。
                await release()

    async def _process_message(
        self,
        message: discord.Message,
        settings: GuildSettings,
        key: tuple[int, int],
        history: deque[tuple[float, str]],
        now: float,
        *,
        on_local_done: Callable[[], Awaitable[None]],
    ) -> None:
        """1 投稿分の判定。個人単位の判定が終わった時点で「判定中」を解除する。

        「判定中」のあいだは他のハンドラがこの投稿者へクラスタの Heat を加算しない。
        ゆっくりした後続処理（通知・スローモード・AI 判定）まで待たせないよう、
        個人単位の判定が終わったらすぐ解除する。
        """
        # チャンネル履歴は待ち合わせの前に記録する（後から届いた投稿を先に処理したときに、
        # 時刻の順序と時間窓がずれないように）。自分の投稿は判定で同じ投稿者として除外される。
        channel_posts = self._channel_recent[(message.guild.id, message.channel.id)]
        channel_posts.append(antispam.ChannelPost(author_id=message.author.id, content=message.content, timestamp=now))
        # 待ち合わせの間に履歴が押し出されても取りこぼさないよう、その時点の写しを渡す。
        channel_snapshot = tuple(channel_posts)
        own_invite_codes, invites_verified = await self._own_invite_codes(message.guild)
        signals = antispam.detect_signals(
            message.content,
            mention_count=len(message.mentions) + len(message.role_mentions),
            everyone=message.mention_everyone,
            own_invite_codes=own_invite_codes,
        )
        rapid = antispam.detect_rapid([stamp for stamp, _ in history] + [now], now)
        if rapid is not None:
            signals.append(rapid)
        similar = antispam.detect_similar([content for _, content in history], message.content)
        if similar is not None:
            signals.append(similar)
        history.append((now, message.content))

        # 個人単位の判定を先に確定させる（分散スパムの Heat が同じ投稿の処置段階を
        # 押し上げないように、処置を決めた後にクラスタを見る）。
        try:
            if signals:
                await self._handle_local_signals(message, settings, key, signals)
        finally:
            await on_local_done()

        # 複数人の分散スパム（クロスユーザー連投）。個人単位のシグナルが無くても、
        # チャンネル内で別ユーザーの投稿と類似又は同じリンクでつながれば検知する。
        clustered = await self._handle_cross_spam(
            message, settings, now, own_invite_codes, history=channel_snapshot, include_invites=invites_verified
        )
        if signals:
            return

        # ローカルでも分散スパムでも検知しなかった投稿だけを AI へ回す。
        if not clustered:
            await self._ai_review(message, settings)

    async def _add_cross_heat(
        self,
        message: discord.Message,
        settings: GuildSettings,
        user_id: int,
        weight: float,
        now: float,
        *,
        channel_id: int,
        message_id: int | None = None,
    ) -> float | None:
        """分散スパムの Heat を 1 人分加算し、検知として記録する（クールダウン中は None）。"""
        heat_key = (message.guild.id, user_id)
        last_heat = self._cross_heat.get(heat_key)
        if last_heat is not None and now - last_heat < tuning.CROSS_SPAM_CLUSTER_COOLDOWN_SECONDS:
            return None
        # 先にクールダウンを予約して、同時に来た別のクラスタと二重に加算しないようにする。
        self._cross_heat[heat_key] = now
        try:
            total_heat, _stage = await heat.register_violation(
                self.bot.db,
                message.guild.id,
                user_id,
                weight,
                preset=settings.preset,
                overrides=settings.overrides,
            )
        except Exception:
            # 加算そのものが失敗したときだけ予約を取り消す（自分が入れた予約のときだけ。
            # 別の呼び出しが新しい予約を入れていれば、そちらを消さない）。
            if self._cross_heat.get(heat_key) == now:
                if last_heat is None:
                    self._cross_heat.pop(heat_key, None)
                else:
                    self._cross_heat[heat_key] = last_heat
            raise
        try:
            await detections.record(
                self.bot.db,
                guild_id=message.guild.id,
                user_id=user_id,
                rule="cross_spam",
                heat=total_heat,
                action="log_only" if settings.dry_run else "cross_spam_alert",
                dry_run=settings.dry_run,
                channel_id=channel_id,
                message_id=message_id,
            )
        except Exception:
            # Heat は加算済みなので、クールダウンは残したまま記録の失敗だけログに残す。
            logger.exception("分散スパムの検知を記録できませんでした guild=%s user=%s", message.guild.id, user_id)
        return total_heat

    async def _handle_local_signals(
        self,
        message: discord.Message,
        settings: GuildSettings,
        key: tuple[int, int],
        signals: list[antispam.Signal],
    ) -> None:
        """1 投稿分のシグナルから Heat を加算し、段階的処置・記録・通知を行う。"""
        await self._apply_local_signals(message, settings, key, signals)

    async def _flush_deferred_cross(
        self, message: discord.Message, settings: GuildSettings, key: tuple[int, int]
    ) -> None:
        """後回しにした分散スパムの Heat を、個人単位の判定が終わった後に加算する。"""
        deferred = self._deferred_cross.pop(key, None)
        if deferred is None:
            return
        weight, channel_id = deferred
        try:
            await self._add_cross_heat(message, settings, key[1], weight, time.monotonic(), channel_id=channel_id)
        except Exception:
            # 後回し分の記録に失敗しても、現在の投稿の判定（クラスタ・AI）は続ける。
            logger.exception("後回しにした分散スパムの Heat を記録できませんでした guild=%s user=%s", key[0], key[1])

    async def _apply_local_signals(
        self,
        message: discord.Message,
        settings: GuildSettings,
        key: tuple[int, int],
        signals: list[antispam.Signal],
    ) -> None:
        weights = heat.weights_for(settings.overrides)
        total_heat, stage = await heat.register_violation(
            self.bot.db,
            message.guild.id,
            message.author.id,
            antispam.total_weight(signals, weights),
            preset=settings.preset,
            overrides=settings.overrides,
        )
        if stage is heat.Stage.NONE:
            self._last_stage.pop(key, None)
            return

        # 初回違反で BAN まで飛ばないよう、過去の処置履歴を確認して安全側に丸める。
        prior = await moderation.enforced_actions(self.bot.db, message.guild.id, message.author.id)
        stage = heat.effective_stage(stage, prior)
        # 隔離ロール未設定のサーバーではタイムアウトまでに留める（SPEC 9.5 Step 4）。
        stage = heat.cap_stage(stage, quarantine_available=bool(settings.quarantine_role_id))

        action = str(stage)
        applied = True
        if not settings.dry_run:
            applied_action = await self._apply_action(
                message,
                message.author,
                settings,
                stage,
                rule=antispam.combine_rule(signals),
                detail=" / ".join(signal.detail for signal in signals if signal.detail),
            )
            # 隔離がタイムアウトで代用された場合も、実際の処置で記録・通知する。
            action = applied_action or "failed"
            applied = applied_action is not None

        detection_id = await detections.record(
            self.bot.db,
            guild_id=message.guild.id,
            user_id=message.author.id,
            rule=antispam.combine_rule(signals),
            heat=total_heat,
            action=action,
            dry_run=settings.dry_run,
            channel_id=message.channel.id,
            message_id=message.id,
        )

        previous_stage = self._last_stage.get(key)
        self._last_stage[key] = action
        if previous_stage == action:
            return
        embed = _alert_embed(
            message.author,
            rule=antispam.combine_rule(signals),
            total_heat=total_heat,
            # 隔離がタイムアウトで代用された場合は、実際の処置を表示する。
            stage=action if applied else str(stage),
            dry_run=settings.dry_run,
            detail=" / ".join(signal.detail for signal in signals if signal.detail),
            action_result="" if applied else "処置に失敗しました（未処置）",
        )
        await self._send_alert(
            message.guild,
            settings,
            embed,
            {
                "detection_id": detection_id,
                "user_id": message.author.id,
                "stage": action,
                "channel_id": message.channel.id,
            },
        )

    # -- アンチレイド -------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        settings = await get_settings(self.bot.db, member.guild.id)
        exempt = settings.exempt_role_set
        if exempt and any(role.id in exempt for role in member.roles):
            return
        now = time.monotonic()
        joins = self._joins[member.guild.id]
        joins.append(now)
        while joins and now - joins[0] > tuning.RAID_JOIN_WINDOW_SECONDS:
            joins.popleft()

        is_raid = raid.is_raid(list(joins), now)
        age_days = (datetime.now(UTC) - member.created_at).total_seconds() / 86400
        reasons = raid.join_gate_reasons(age_days, member.avatar is not None, str(member))
        if not is_raid and not reasons:
            return
        # 設定取得中に自動ロールが付与された場合も、判定前に除外する。
        exempt = settings.exempt_role_set
        if exempt and any(role.id in exempt for role in member.roles):
            return

        rule = "raid" if is_raid else "join_gate"
        action = "quarantine" if settings.quarantine_role_id else "timeout"
        applied = True
        history_action: str | None = None
        expires_at: str | None = None
        if not settings.dry_run:
            try:
                if settings.quarantine_role_id:
                    applied_kind = await self._quarantine(member, settings)
                    if applied_kind == "timeout":
                        action = "timeout"
                        history_action = moderation.ACTION_TIMEOUT
                        expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
                    else:
                        history_action = moderation.ACTION_QUARANTINE
                else:
                    await member.timeout(
                        timedelta(minutes=tuning.TIMEOUT_MINUTES), reason="JoinGate: 新規/不審アカウント"
                    )
                    history_action = moderation.ACTION_TIMEOUT
                    expires_at = moderation.expiry_after(tuning.TIMEOUT_MINUTES * 60)
            except discord.HTTPException:
                logger.warning("JoinGate の処置に失敗しました user=%s", member.id)
                applied = False
            else:
                # 成功した自動処置だけを処罰履歴へ残す。
                if history_action is not None:
                    await self._notify_punishment(
                        member,
                        action=history_action,
                        rule="JoinGate（参加ゲート）" if rule == "join_gate" else "参加急増（レイド）",
                        detail="\n".join(reasons) or "短時間の参加急増",
                        duration_text=(
                            f"{tuning.TIMEOUT_MINUTES}分間" if history_action == moderation.ACTION_TIMEOUT else None
                        ),
                    )
                    await moderation.record(
                        self.bot.db,
                        guild_id=member.guild.id,
                        user_id=member.id,
                        moderator_id=None,
                        action=history_action,
                        reason="JoinGate: レイド参加" if rule == "raid" else "JoinGate: 新規/不審アカウント",
                        expires_at=expires_at,
                    )

        detection_id = await detections.record(
            self.bot.db,
            guild_id=member.guild.id,
            user_id=member.id,
            rule=rule,
            heat=0.0,
            action=action if applied else "failed",
            dry_run=settings.dry_run,
            channel_id=settings.log_channel_id,
        )
        embed = warning_embed(
            "🚨 参加ゲート検知（お試し監視）" if settings.dry_run else "🚨 参加ゲート検知",
            f"対象: {member.mention}（{member}）",
        )
        field(embed, "判定", "参加急増（レイド）" if is_raid else "不審なアカウント", inline=False)
        field(embed, "理由", "\n".join(reasons) or "短時間の参加急増", inline=False)
        field(
            embed,
            "動作",
            "処罰せずログのみ"
            if settings.dry_run
            else (f"処置: `{action}`" if applied else "処置に失敗しました（未処置）"),
            inline=False,
        )
        await self._send_alert(
            member.guild,
            settings,
            embed,
            {"detection_id": detection_id, "user_id": member.id, "stage": action if applied else "failed"},
        )

    # -- アンチ Nuke --------------------------------------------------------
    def _admin_granted(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> bool:
        if entry.action is not discord.AuditLogAction.member_role_update:
            return False
        before = {role.id for role in (entry.before.roles or [])} if entry.before else set()
        after = {role.id for role in (entry.after.roles or [])} if entry.after else set()
        for role_id in after - before:
            role = guild.get_role(role_id)
            if role is not None and role.permissions.administrator:
                return True
        return False

    def _audit_action(self, entry: discord.AuditLogEntry, guild: discord.Guild) -> str | None:
        action = _AUDIT_ACTIONS.get(entry.action)
        if action is not None:
            return action
        if entry.action is discord.AuditLogAction.member_role_update and self._admin_granted(entry, guild):
            return "admin_grant"
        if entry.action is discord.AuditLogAction.role_update:
            # ロール名だけの変更では差分に `permissions` が無い（discord.py は変更分だけを入れる）。
            # 権限の変更がある場合だけ、管理者権限の付与を「管理者付与」として検知する。
            before_permissions = getattr(entry.before, "permissions", None) if entry.before else None
            after_permissions = getattr(entry.after, "permissions", None) if entry.after else None
            if (
                before_permissions is not None
                and after_permissions is not None
                and antinuke.role_update_adds_administrator(_diff_map(before_permissions), _diff_map(after_permissions))
            ):
                return "admin_grant"
        return None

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

        action = self._audit_action(entry, guild)
        if action is None or not antinuke.is_dangerous(action):
            return

        key = (guild.id, entry.user_id, action)
        now = time.monotonic()
        if now - self._audit_cooldown.get(key, 0.0) < 60:
            return
        stamps = self._audit_counts[key]
        stamps.append(now)
        while stamps and now - stamps[0] > tuning.ANTINUKE_WINDOW_SECONDS:
            stamps.popleft()
        triggered, count = antinuke.should_trigger(action, list(stamps), now, tuning.ANTINUKE_WINDOW_SECONDS)
        if not triggered:
            return
        self._audit_cooldown[key] = now
        stamps.clear()

        action_taken = "dry_run"
        role_stripped = False
        timed_out = False
        if not settings.dry_run and member is None:
            action_taken = "failed"
        if not settings.dry_run and member is not None:
            try:
                safe_roles = [
                    role
                    for role in member.roles
                    if role.is_default() or antinuke.is_safe_role(_permission_map(role.permissions))
                ]
                await member.edit(roles=safe_roles, reason=f"Anti-Nuke: {action}")
                role_stripped = True
            except discord.HTTPException:
                logger.warning("Anti-Nuke の権限剥奪に失敗しました user=%s", entry.user_id)
            if role_stripped:
                try:
                    await member.timeout(timedelta(days=tuning.MAX_TIMEOUT_DAYS), reason=f"Anti-Nuke: {action}")
                    timed_out = True
                except discord.HTTPException:
                    logger.warning("Anti-Nuke のタイムアウトに失敗しました user=%s", entry.user_id)
                if timed_out:
                    await self._notify_punishment(
                        member,
                        action=moderation.ACTION_TIMEOUT,
                        rule="Anti-Nuke（サーバー破壊操作）",
                        detail=f"操作: {action}（{tuning.ANTINUKE_WINDOW_SECONDS} 秒以内に {count} 回）",
                        duration_text=f"{tuning.MAX_TIMEOUT_DAYS}日間",
                    )
            action_taken = antinuke.action_result(role_stripped=role_stripped, timed_out=timed_out)

        await detections.record(
            self.bot.db,
            guild_id=guild.id,
            user_id=entry.user_id,
            rule=f"antinuke:{action}",
            heat=float(count),
            action=action_taken,
            dry_run=settings.dry_run,
            channel_id=settings.log_channel_id,
        )
        if not settings.dry_run and role_stripped:
            # 実際に処置できたときだけ処罰履歴へ残す（ドライラン・失敗は残さない）。
            await moderation.record(
                self.bot.db,
                guild_id=guild.id,
                user_id=entry.user_id,
                moderator_id=None,
                action=moderation.ACTION_ANTINUKE,
                reason=f"Anti-Nuke: {action}（{antinuke.describe_action_result(action_taken)}）",
            )

        embed = error_embed(
            "🚨 Anti-Nuke 検知",
            f"実行者: <@{entry.user_id}>\n操作: `{action}`（{tuning.ANTINUKE_WINDOW_SECONDS} 秒以内に {count} 回）\n"
            f"動作: {antinuke.describe_action_result(action_taken)}",
        )
        await self._notify_owner(embed)
        if settings.log_channel_id is not None:
            channel = guild.get_channel(settings.log_channel_id)
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.send(embed=embed)
                except discord.HTTPException:
                    logger.warning("Anti-Nuke ログの送信に失敗しました guild=%s", guild.id)

    async def _notify_owner(self, embed: discord.Embed) -> None:
        try:
            application = self.bot.application or await self.bot.application_info()
            owner = getattr(application, "owner", None)
            if owner is not None:
                await owner.send(embed=embed)
        except discord.HTTPException:
            logger.warning("オーナーへの DM 通知に失敗しました（ログチャンネルへ出力します）")

    # -- /panic -------------------------------------------------------------
    @commands.hybrid_group(
        name="panic", description="緊急ロックダウン（新規投稿の遮断）を操作します。", invoke_without_command=True
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def panic(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed("緊急ロックダウン", "`.!panic on` で開始、`.!panic off` で解除します。"),
                mention_author=False,
            )

    @panic.command(name="on", description="全テキストチャンネルをロックし、緊急ロックダウンを開始します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_on(self, ctx: commands.Context) -> None:
        await ctx.defer()
        active = await lockdown.get_active(self.bot.db, ctx.guild.id)
        if active is not None:
            await ctx.send(embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"))
            return
        embed = error_embed(
            "🚨 緊急ロックダウンの確認",
            f"対象: このサーバーのテキストチャンネル {len(ctx.guild.text_channels)} 件\n"
            "`@everyone` の送信権限を停止します。\n\n「ロックダウンを開始」を押すと実行します。",
        )
        message = await ctx.send(embed=embed, view=PanicConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="panic_confirm",
            payload={"channel_count": len(ctx.guild.text_channels)},
        )

    @panic.command(name="off", description="緊急ロックダウンを解除します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_off(self, ctx: commands.Context) -> None:
        await ctx.defer()
        restored, remaining, finished, panel_message_id = await _release_lockdown(self.bot, ctx.guild)
        if finished is False:
            await ctx.send(
                embed=info_embed(
                    "解除できませんでした",
                    "ロックダウンは解除済みか、新しいロックダウンが始まっています。`/antiraid status` で確認してください。",
                )
            )
            return
        if panel_message_id is not None:
            await view_state.delete(self.bot.db, panel_message_id)
        if remaining:
            await ctx.send(
                embed=error_embed(
                    "一部のチャンネルを復元できませんでした",
                    f"{restored} 件を復元し、{len(remaining)} 件は失敗しました。`/panic off` をもう一度実行すると残りを再試行します。",
                )
            )
            return
        await ctx.send(embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。"))

    # -- /antiraid status ---------------------------------------------------
    @commands.hybrid_group(name="antiraid", description="荒らし対策の状態を確認します。", invoke_without_command=True)
    @commands.guild_only()
    @moderator_only()
    async def antiraid(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await personal_reply(
                ctx, embed=info_embed("荒らし対策", "`.!antiraid status` で設定と最近の検知を表示します。")
            )

    @antiraid.command(name="status", description="荒らし対策の設定と最近の検知を表示します。")
    @commands.guild_only()
    @moderator_only()
    async def status(self, ctx: commands.Context) -> None:
        settings = await get_settings(self.bot.db, ctx.guild.id)
        recent = await detections.recent(self.bot.db, ctx.guild.id, limit=5)
        embed = info_embed("荒らし対策の状態", f"プリセット: `{settings.preset}`")
        field(embed, "ドライラン", "ON" if settings.dry_run else "OFF", inline=True)
        field(
            embed,
            "ログチャンネル",
            f"<#{settings.log_channel_id}>" if settings.log_channel_id else "未設定",
            inline=True,
        )
        field(
            embed,
            "隔離ロール",
            f"<@&{settings.quarantine_role_id}>" if settings.quarantine_role_id else "未設定",
            inline=True,
        )
        active = await lockdown.get_active(self.bot.db, ctx.guild.id)
        field(embed, "緊急ロックダウン", "有効" if active is not None else "なし", inline=True)
        guards = await slowmode.active_guards(self.bot.db, ctx.guild.id)
        if guards:
            channels = "、".join(f"<#{guard.channel_id}>（元 {guard.original_delay} 秒）" for guard in guards[:5])
            field(embed, "一時スローモード", channels, inline=False)
        else:
            field(embed, "一時スローモード", "なし", inline=False)
        if recent:
            lines = [
                f"• {discord.utils.format_dt(datetime.fromisoformat(item.created_at), 'R')} "
                f"<@{item.user_id}> `{item.rule}` → `{item.action}`"
                for item in recent
            ]
            field(embed, "最近の検知", "\n".join(lines), inline=False)
        else:
            field(embed, "最近の検知", "なし", inline=False)
        await personal_reply(ctx, embed=embed)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(AntiRaid(bot))
