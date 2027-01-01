"""レベル・XP（`levels`）: XP の付与・レベルアップ・ランキング・報酬ロール。

- ギルドごとの明示 opt-in（既定 OFF）。OFF・設定行なしのギルドではメッセージを
  受けてもバッファにも DB にも何も書かない。
- メッセージごとに SQLite へ即時コミットせず、メモリ上のバッファに加算して
  20 秒ごと・Cog のアンロード時に一括トランザクションで書き込む。
- Bot / Webhook / システムメッセージと、Bot のコマンド（`.!` など）は XP の対象外。
  クールダウンと除外チャンネルで連投によるファームを防ぐ。
- 報酬ロールは登録時だけでなく、レベルアップで実際に付与するたびに
  `services/role_validation.py` で危険権限・チャンネル上書き・Bot 階層・`managed` /
  `@everyone` を再検証し、不適格なら付与せず警告と監査記録を残す。
- 送信はすべて `AllowedMentions` を明示し、`@everyone` / `@here` / ロールへの
  誤爆メンションを防ぐ。

判定・DB 操作は `services/levels.py` にあり、この Cog は Discord のイベント受信・
Embed の組み立て・コマンドだけを持つ（SPEC 9.13）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    _clip,
    ensure_action,
    ephemeral_public_enabled,
    error_embed,
    field,
    group_command,
    guild_validation_snapshot,
    hybrid_command,
    hybrid_group,
    info_embed,
    parse_toggle_state,
    personal_reply,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import levels as levels_service
from services import logging as audit_service
from services import role_validation, view_state
from services.guild_settings import GuildSettings, get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

CONFIG_TTL_SECONDS = 30
# クールダウンの記録が無制限に残らないよう、この時間を過ぎた行を捨てる。
COOLDOWN_RETENTION_SECONDS = 3600
RESET_KIND = "levels_reset"

# `member_id` が「読めない値」だったことを表す番兵（`None` は「全員」の意味）。
_UNREADABLE = object()


def _payload_member_id(value: object) -> int | None | object:
    """確認画面の payload から対象メンバーを読む。

    `int()` は `True` を 1・`12.9` を 12 にしてしまうため、壊れた行・手で書き換えられた行で
    **別のメンバー**の XP を消してしまう。bool・小数・`Infinity`（JSON に書ける）・正でない値・
    数字でない文字列は「読めない」（`_UNREADABLE`）として区別し、呼び出し側で中止する。
    記録なし（`None`）だけは「全員」として扱う。
    """
    if value is None:
        return None
    if isinstance(value, (bool, float)):
        return _UNREADABLE
    if isinstance(value, int):
        return value if value > 0 else _UNREADABLE
    if isinstance(value, str):
        # `str.isdigit()` は上付き数字（`²`）も真になり `int()` が失敗する。長すぎる数字列も
        # `ValueError` になるため、事前判定ではなく変換自体を捕まえる。
        try:
            number = int(value.strip())
        except (TypeError, ValueError, OverflowError):
            return _UNREADABLE
        return number if number > 0 else _UNREADABLE
    return _UNREADABLE


def progress_bar(ratio: float, *, width: int = 10) -> str:
    """進捗を `█████░░░░░` 形式にする（0〜1 に丸める）。"""
    clamped = max(0.0, min(1.0, float(ratio)))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


def _safe_text(value: Any) -> str:
    """利用者由来の表示名を Embed に入れる前に無害化する。"""
    text = discord.utils.escape_mentions(str(value))
    return discord.utils.escape_markdown(text)


def _mention_channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "未設定"


def _reserved_roles(settings: GuildSettings) -> dict[int, str]:
    """報酬ロールとして配ってはいけない予約ロール（管理者/Mod・除外・隔離）。"""
    reserved: dict[int, str] = {}
    for role_id in settings.admin_role_set:
        reserved.setdefault(role_id, "管理者/Mod ロール")
    for role_id in settings.exempt_role_set:
        reserved.setdefault(role_id, "荒らし対策の除外ロール")
    if settings.quarantine_role_id:
        reserved.setdefault(settings.quarantine_role_id, "隔離ロール")
    return reserved


class LevelsResetView(discord.ui.View):
    """XP リセットの確認（`timeout=None`・状態は `view_states` の `message.id` キー）。"""

    def __init__(self, cog: Levels) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="XP をリセット", style=discord.ButtonStyle.danger, custom_id="levels:reset:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="XP のリセット"):
            return
        if interaction.guild is None or interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このサーバー内でだけ実行できます。"), ephemeral=True
            )
            return
        # 権限検証の後、状態の確保（DB）より先に応答を保留する（3 秒ルール）。
        await interaction.response.defer()
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, RESET_KIND)
        if state is None:
            await interaction.followup.send(
                embed=error_embed(
                    "この確認はすでに処理されています",
                    "二重にリセットしないため、もう一度 `/levels reset` からやり直してください。",
                ),
                ephemeral=True,
            )
            return
        raw_member_id = state.payload.get("member_id")
        member_id = _payload_member_id(raw_member_id) if "member_id" in state.payload else _UNREADABLE
        if member_id is not None and not isinstance(member_id, int):
            # 対象が「読めない」だけでなく「項目ごと欠けている」場合も、全員リセットとは解釈しない。
            # 1 人だけの確認が壊れていただけで全員の XP を消してしまうため（fail-closed）。
            await view_state.release_claim(db, interaction.message.id, token=state.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed(
                    "リセットできませんでした",
                    "確認の対象を読み取れませんでした。もう一度 `/levels reset` から実行してください。",
                ),
                ephemeral=True,
            )
            return
        try:
            deleted, detail = await self.cog.reset_levels(interaction.guild.id, member_id)
        except Exception:
            logger.exception("XP のリセットに失敗しました guild=%s", interaction.guild.id)
            await view_state.release_claim(db, interaction.message.id, token=state.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed(
                    "リセットできませんでした", "時間をおいて、もう一度 `/levels reset` から実行してください。"
                ),
                ephemeral=True,
            )
            return
        await self.cog.record_admin_action(
            interaction.guild.id,
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            summary=detail,
            target_id=member_id,
            detail={"deleted": deleted},
        )
        await interaction.edit_original_response(
            embed=success_embed("🧹 XP をリセットしました", detail),
            view=None,
        )

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="levels:reset:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="XP のリセット"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        await interaction.response.defer()
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, RESET_KIND, status=view_state.STATUS_CANCELED)
        if state is None:
            await interaction.followup.send(embed=error_embed("この確認はすでに処理されています"), ephemeral=True)
            return
        await interaction.edit_original_response(
            embed=info_embed("リセットを中止しました", "XP は変更していません。"), view=None
        )


class Levels(commands.Cog):
    """XP の付与・レベル・ランキング・報酬ロール。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 未確定 XP（メッセージごとに DB へ書かず、ここからまとめて書き込む）。
        self.buffer = levels_service.XPBuffer()
        # クールダウン（ギルド・ユーザーごとの最終加算時刻。判定はサービス側）。
        self.cooldowns = levels_service.CooldownTracker()
        # 設定の短いキャッシュ（毎メッセージの DB 読み取りを避ける）。
        self._config_cache: dict[int, tuple[levels_service.LevelConfig, float]] = {}
        # Web からの保存で破棄したあとに古い読み取りが書き戻さないための世代番号。
        self._config_epoch: dict[int, int] = {}
        # 書き込みと設定変更・管理操作を同じロックで直列化する（OFF やリセットとの競合を防ぐ）。
        self._flush_lock = asyncio.Lock()

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        self.bot.add_view(LevelsResetView(self))
        if self.bot.is_ready() and not self.flush_loop.is_running():
            self.flush_loop.start()

    async def cog_unload(self) -> None:
        if self.flush_loop.is_running():
            self.flush_loop.cancel()
        # 溜まっている XP を書き出し、レベルアップした分の報酬ロール・通知も処理する
        # （discord.py は Cog のアンロード後に HTTP を閉じるため送信できる）。
        await self._flush()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.flush_loop.is_running():
            self.flush_loop.start()

    # -- キャッシュ -----------------------------------------------------------
    def forget_config(self, guild_id: int) -> None:
        # 破棄したあとに「破棄前に始まった読み取り」が古い値を書き戻さないよう、世代を進める。
        self._config_cache.pop(guild_id, None)
        self._config_epoch[guild_id] = self._config_epoch.get(guild_id, 0) + 1

    async def _config_for(self, guild_id: int, *, fresh: bool = False) -> levels_service.LevelConfig:
        now = time.monotonic()
        if not fresh:
            cached = self._config_cache.get(guild_id)
            if cached is not None and cached[1] > now:
                return cached[0]
        epoch = self._config_epoch.get(guild_id, 0)
        config = await levels_service.get_config(self.bot.db, guild_id)
        if self._config_epoch.get(guild_id, 0) == epoch:
            self._config_cache[guild_id] = (config, now + CONFIG_TTL_SECONDS)
        return config

    # -- XP の加算 -----------------------------------------------------------
    def _is_command_message(self, message: discord.Message) -> bool:
        """Bot のコマンド（`.!`・メンション起動）で始まる投稿か（XP の対象外）。"""
        content = (message.content or "").lstrip()
        if not content:
            return False
        prefixes = [".!"]
        user = self.bot.user
        if user is not None:
            prefixes.extend((f"<@{user.id}>", f"<@!{user.id}>"))
        return content.startswith(tuple(prefixes))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        try:
            config = await self._config_for(message.guild.id)
        except Exception:
            logger.exception("レベル設定を読めませんでした（guild=%s）", message.guild.id)
            return
        channel_id = getattr(message.channel, "id", None)
        parent_id = getattr(message.channel, "parent_id", None)
        # 判定はサービス側（`should_award_xp`）に置き、Discord の値だけをフラグ・ID に直して渡す。
        if not levels_service.should_award_xp(
            config,
            channel_id=channel_id,
            parent_channel_id=parent_id,
            is_bot=bool(message.author.bot),
            is_webhook=bool(message.webhook_id),
            is_system=bool(message.is_system()),
            is_command=self._is_command_message(message),
        ):
            return
        if not self.cooldowns.allow(
            message.guild.id,
            message.author.id,
            cooldown_seconds=config.cooldown_seconds,
            now=time.monotonic(),
        ):
            return
        self.buffer.add(
            message.guild.id,
            message.author.id,
            levels_service.roll_xp(config),
            channel_id=channel_id,
        )

    def _prune_cooldowns(self) -> None:
        self.cooldowns.prune(now=time.monotonic(), retention_seconds=COOLDOWN_RETENTION_SECONDS)

    # -- バッファの書き込みとレベルアップ ------------------------------------
    @tasks.loop(seconds=levels_service.FLUSH_INTERVAL_SECONDS)
    async def flush_loop(self) -> None:
        await self._flush()
        # 前回の終了時に残った報酬付与（level_pending_rewards）を再開する。
        await self._resume_pending_rewards()
        self._prune_cooldowns()

    @flush_loop.before_loop
    async def before_flush_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _flush(self, *, announce: bool = True) -> None:
        async with self._flush_lock:
            # 書き込みを `shield` で包み、Cog のアンロードでタスクをキャンセルされても
            # commit の前後でロールバック→復元（二重加算）が起きないようにする。
            write_task = asyncio.create_task(levels_service.flush(self.bot.db, self.buffer))
            try:
                level_ups = await asyncio.shield(write_task)
            except asyncio.CancelledError:
                # 進行中の書き込みは最後まで待つ（結果は使わない）。
                with contextlib.suppress(BaseException):
                    await write_task
                raise
            except Exception:
                logger.exception("XP バッファの書き込みに失敗しました（次の周期で再試行します）")
                return
        if level_ups and announce:
            await self._announce_level_ups(level_ups)

    async def _announce_level_ups(self, events: list[levels_service.LevelUp]) -> None:
        # ギルド単位にまとめ、付与待ちの報酬を先に処理してから通知する。
        guilds: dict[int, discord.Guild] = {}
        for event in events:
            guild = self.bot.get_guild(event.guild_id)
            if guild is None:
                logger.warning("レベルアップしましたがギルドが見つかりません guild=%s", event.guild_id)
                continue
            guilds[event.guild_id] = guild
        for guild in guilds.values():
            try:
                config = await self._config_for(guild.id, fresh=True)
            except Exception:
                logger.exception("レベル設定を読めませんでした（guild=%s）", guild.id)
                continue
            if not config.enabled:
                continue
            await self._process_pending_rewards(guild)
            if not config.notify_enabled:
                continue
            for event in (item for item in events if item.guild_id == guild.id):
                member = await self._resolve_member(guild, event.user_id, need=False)
                await self._notify_level_up(guild, config, event, member)

    async def _resume_pending_rewards(self) -> None:
        """`level_pending_rewards` に残っているギルドの付与を再開する（起動後・定期）。"""
        try:
            guild_ids = await levels_service.pending_reward_guilds(self.bot.db)
        except Exception:
            logger.exception("報酬の付与待ちを読めませんでした")
            return
        for guild_id in guild_ids:
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                config = await self._config_for(guild_id, fresh=True)
            except Exception:
                logger.exception("レベル設定を読めませんでした（guild=%s）", guild_id)
                continue
            if not config.enabled:
                continue
            await self._process_pending_rewards(guild)

    async def _resolve_member(self, guild: discord.Guild, user_id: int, *, need: bool) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is not None or not need:
            return member
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def _process_pending_rewards(self, guild: discord.Guild, *, user_id: int | None = None) -> list[str]:
        """`level_pending_rewards` の報酬ロールを、付与のたびに再検証して付与する。

        付与・確定した不適格・付与済みは待ち行列から消す。メンバー不在や権限不足などの
        一時的な失敗は残し（上限 `MAX_REWARD_ATTEMPTS` 回まで）、次の周期で再試行する。
        戻り値は付与できなかった理由の一覧（コマンドの結果表示に使う）。
        """
        # 定期タスクとアンロードが同時に同じ行を処理しないよう、フラッシュと同じロックで排他する。
        async with self._flush_lock:
            return await self._process_pending_rewards_locked(guild, user_id=user_id)

    async def _process_pending_rewards_locked(self, guild: discord.Guild, *, user_id: int | None = None) -> list[str]:
        """`_process_pending_rewards()` の本体（`_flush_lock` を取った状態で呼ぶ）。"""
        try:
            rows = await levels_service.pending_rewards(self.bot.db, guild.id)
            if not rows:
                await levels_service.cleanup_pending_rewards(self.bot.db, guild.id)
                return []
        except Exception:
            logger.exception("報酬の付与待ちを読めませんでした guild=%s", guild.id)
            return ["報酬ロールの付与待ちを読み込めませんでした。"]
        if user_id is not None:
            rows = [row for row in rows if row.user_id == user_id]
        if not rows:
            return []
        problems: list[str] = []
        for row in rows:
            # 1 件ごとに設定とロール・チャンネルのスナップショットを読み直し、最新値で検証する。
            settings = await get_settings(self.bot.db, guild.id)
            reserved = _reserved_roles(settings)
            snapshot = guild_validation_snapshot(guild)
            reward = levels_service.RewardRole(guild_id=guild.id, level=row.level, role_id=row.role_id)
            role = guild.get_role(row.role_id)
            problem = role_validation.reward_role_problem(snapshot, row.role_id, reserved_role_ids=reserved)
            if problem is None and role is None:
                problem = f"ロール `{row.role_id}` が見つかりません（削除された可能性があります）。"
            if problem is not None:
                # 確定した不適格は再試行しない（監査記録を残して待ち行列から消す）。
                await levels_service.finish_pending_reward(self.bot.db, guild.id, row.user_id, row.level)
                problems.append(f"Lv{row.level}: {problem}")
                await self._record_reward_skipped(guild, row.user_id, reward, problem)
                continue
            assert role is not None  # problem が None ならロールは存在する
            member = await self._resolve_member(guild, row.user_id, need=True)
            if member is None:
                reason = "対象メンバーがサーバーにいないため付与できませんでした。"
                problems.append(f"Lv{row.level}: {reason}")
                await self._reward_retry_failed(guild, row, reason)
                continue
            if role in member.roles:
                await levels_service.finish_pending_reward(self.bot.db, guild.id, row.user_id, row.level)
                continue
            try:
                await member.add_roles(role, reason=f"レベルアップ報酬（Lv{row.level}）")
            except (discord.Forbidden, discord.HTTPException):
                reason = f"`{role.name}` を付与できませんでした（Bot の権限・ロールの位置を確認してください）。"
                problems.append(f"Lv{row.level}: {reason}")
                await self._reward_retry_failed(guild, row, reason)
                continue
            await levels_service.finish_pending_reward(self.bot.db, guild.id, row.user_id, row.level)
        return problems

    async def _reward_retry_failed(self, guild: discord.Guild, row: levels_service.PendingReward, reason: str) -> None:
        """一時的な失敗を数え、上限に達したら諦めて監査記録を残す。"""
        attempts, dropped = await levels_service.fail_pending_reward(self.bot.db, guild.id, row.user_id, row.level)
        if dropped:
            reward = levels_service.RewardRole(guild_id=guild.id, level=row.level, role_id=row.role_id)
            await self._record_reward_skipped(guild, row.user_id, reward, f"{reason}（{attempts} 回試行して断念）")

    async def _record_reward_skipped(
        self,
        guild: discord.Guild,
        user_id: int,
        reward: levels_service.RewardRole,
        reason: str,
    ) -> None:
        """付与できなかった報酬ロールを警告ログと監査記録（`audit_log_events`）に残す。"""
        logger.warning(
            "レベル報酬ロールを付与できませんでした guild=%s user=%s level=%s role=%s: %s",
            guild.id,
            user_id,
            reward.level,
            reward.role_id,
            reason,
        )
        try:
            config = await audit_service.get_config(self.bot.db, guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="level_reward_skipped",
                    actor_id=self.bot.user.id if self.bot.user else None,
                    actor_name=str(self.bot.user) if self.bot.user else None,
                    target_id=user_id,
                    channel_id=None,
                    detail={
                        "level": reward.level,
                        "role": f"`{reward.role_id}`",
                        "reason": reason,
                    },
                ),
            )
        except Exception:
            logger.exception("報酬ロールのスキップを監査記録に残せませんでした guild=%s", guild.id)

    async def _notify_level_up(
        self,
        guild: discord.Guild,
        config: levels_service.LevelConfig,
        event: levels_service.LevelUp,
        member: discord.Member | None,
    ) -> None:
        """レベルアップを通知する（通知先未設定なら最後に投稿されたチャンネルへ）。"""
        if config.notify_channel_id is not None:
            # 設定した通知先が削除されていたら、別のチャンネルへ漏らさずに止める。
            channel = guild.get_channel(config.notify_channel_id) or guild.get_thread(config.notify_channel_id)
            if channel is None:
                logger.info(
                    "レベルアップ通知の送信先が見つかりません guild=%s channel=%s", guild.id, config.notify_channel_id
                )
                return
        else:
            fallback_id = event.channel_id
            # 既定の通知先は、投稿されたチャンネル（スレッド内ならそのスレッド）を使う。
            channel = None
            if fallback_id is not None:
                channel = guild.get_channel(fallback_id) or guild.get_thread(fallback_id)
            if channel is None:
                logger.info("レベルアップ通知の送信先が見つかりません guild=%s channel=%s", guild.id, fallback_id)
                return
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        me = guild.me
        if me is not None and not channel.permissions_for(me).send_messages:
            logger.info("レベルアップ通知を送る権限がありません guild=%s channel=%s", guild.id, channel.id)
            return
        who = member.mention if member is not None else f"<@{event.user_id}>"
        level, into, need = levels_service.level_progress(event.xp)
        embed = success_embed(
            "🎉 レベルアップ！",
            f"{who} が **Lv{event.new_level}** になりました。",
        )
        field(embed, "XP", f"{event.xp:,} XP（次のレベルまで {max(0, need - into):,} XP）", inline=False)
        embed.set_footer(text=f"{guild.name} のレベル機能")
        try:
            # メンションは本人だけを許可する（@everyone / @here / ロールへ誤爆させない）。
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("レベルアップ通知を送れませんでした guild=%s channel=%s", guild.id, channel.id)

    # -- 共通 UI -------------------------------------------------------------
    async def _defer(self, ctx: commands.Context) -> None:
        """管理向けコマンドの保留（`ephemeral=True`。チャンネルに流さず実行者だけに見せる）。"""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(
        self,
        ctx: commands.Context,
        embed: discord.Embed,
        *,
        view: discord.ui.View | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> discord.Message | None:
        """管理向けの返信（スラッシュでは実行者だけに表示する）。

        interaction が期限切れになると `ctx.send()` は通常の公開送信へ落ちるため、
        スラッシュでは followup を直接使い、送れないときは何も投稿しない。
        """
        mentions = allowed_mentions or discord.AllowedMentions.none()
        interaction = ctx.interaction
        if interaction is not None:
            try:
                kwargs: dict[str, Any] = {"embed": embed, "ephemeral": True, "allowed_mentions": mentions}
                if view is not None:
                    kwargs["view"] = view
                return await interaction.followup.send(**kwargs)
            except discord.HTTPException:
                logger.warning("レベル設定の返信を送れませんでした（interaction の期限切れ）", exc_info=True)
                return None
        if view is not None:
            return await ctx.send(embed=embed, view=view, allowed_mentions=mentions)
        return await ctx.send(embed=embed, allowed_mentions=mentions)

    async def _defer_user(self, ctx: commands.Context) -> None:
        """一般向けコマンドの保留（`ephemeral_public_commands` に合わせて見え方を決める）。"""
        if ctx.interaction is None or ctx.interaction.response.is_done():
            return
        await ctx.defer(ephemeral=await ephemeral_public_enabled(ctx))

    def _status_embed(
        self,
        guild: discord.Guild,
        config: levels_service.LevelConfig,
        *,
        participants: int | None,
        rewards: int | None,
        change_note: str | None = None,
    ) -> discord.Embed:
        embed = info_embed(
            "🏆 レベル・XP（levels）",
            "メッセージで XP を貯めてレベルアップする機能です（既定 OFF）。",
        )
        if change_note:
            # `toggle` は冪等ではないため、何から何に変わったかを必ず応答に残す。
            field(embed, "変更", change_note, inline=False)
        field(embed, "状態", "ON（XP を加算しています）" if config.enabled else "OFF（何も記録していません）")
        field(
            embed, "クールダウン", f"{config.cooldown_seconds} 秒（{config.xp_min}〜{config.xp_max} XP / 1 メッセージ）"
        )
        field(
            embed,
            "レベルアップ通知",
            f"ON → {_mention_channel(config.notify_channel_id)}" if config.notify_enabled else "OFF",
        )
        excluded = config.excluded_channel_ids
        field(
            embed,
            "XP の対象外チャンネル",
            f"{len(excluded)} 件（{' '.join(f'<#{channel_id}>' for channel_id in excluded[:5])}"
            f"{' ほか' if len(excluded) > 5 else ''}）",
            inline=False,
        )
        if participants is not None:
            field(embed, "記録済み", f"{participants} 人 / 報酬ロール {rewards if rewards is not None else 0} 件")
        if config.updated_at:
            who = f"<@{config.updated_by}>" if config.updated_by else "不明"
            field(embed, "最終変更", f"{config.updated_at}\n{who}", inline=False)
        return embed

    async def _show_status(self, ctx: commands.Context, *, change_note: str | None = None) -> None:
        if ctx.guild is None:
            return
        config = await self._config_for(ctx.guild.id, fresh=True)
        participants: int | None
        rewards: int | None
        try:
            participants = await levels_service.count_users(self.bot.db, ctx.guild.id)
            rewards = await levels_service.count_rewards(self.bot.db, ctx.guild.id)
        except Exception:
            logger.exception("レベル機能の件数を取得できませんでした guild=%s", ctx.guild.id)
            participants = None
            rewards = None
        await self._reply(
            ctx,
            embed=self._status_embed(
                ctx.guild, config, participants=participants, rewards=rewards, change_note=change_note
            ),
        )

    def _describe_change(self, key: str, values: dict[str, Any]) -> str:
        old, new = values.get("old"), values.get("new")
        labels = {
            "enabled": "レベル機能",
            "cooldown_seconds": "クールダウン",
            "excluded_channel_ids": "対象外チャンネル",
            "notify_channel_id": "通知先",
            "notify_enabled": "レベルアップ通知",
            "xp_min": "XP の下限",
            "xp_max": "XP の上限",
        }
        label = labels.get(key, key)
        if key in {"enabled", "notify_enabled"}:
            return f"{label}: {'ON' if old else 'OFF'} → {'ON' if new else 'OFF'}"
        if key == "notify_channel_id":
            return f"{label}: {_mention_channel(old)} → {_mention_channel(new)}"
        if key == "excluded_channel_ids":
            return f"{label}: {len(old or [])} 件 → {len(new or [])} 件"
        if key == "cooldown_seconds":
            return f"{label}: {old} 秒 → {new} 秒"
        return f"{label}: {old} → {new}"

    async def _write_config(
        self, ctx: commands.Context, *, flip_enabled: bool = False, **fields: Any
    ) -> tuple[levels_service.LevelConfig, dict[str, dict[str, Any]]] | None:
        """設定を保存して監査記録まで行う（応答はしない）。

        `flip_enabled=True` のときは **ロックを取った後に最新の設定を読んで** ON/OFF を
        反転する（画面で読んでから反転すると、同時操作で片方の変更が失われるため）。
        戻り値は（保存後の設定, 変わった項目）。失敗時は `None`（エラーはここで返す）。
        """
        if ctx.guild is None:
            return None
        # フラッシュと同じロックで排他する（OFF の確定と書き込みがすれ違わないように）。
        async with self._flush_lock:
            old = await levels_service.get_config(self.bot.db, ctx.guild.id)
            if flip_enabled:
                fields["enabled"] = not old.enabled
            try:
                new, changes = await levels_service.save_config(
                    self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
                )
            except ValueError as exc:
                await self._reply(ctx, embed=error_embed("設定を保存できませんでした", str(exc)))
                return None
            if old.enabled and not new.enabled:
                # OFF にしたら未確定分は捨てる（OFF のギルドに DB 行を作らない）。
                cleared = self.buffer.clear_guild(ctx.guild.id)
                if cleared:
                    logger.info(
                        "レベル機能の OFF に伴い未確定の XP を破棄しました guild=%s users=%s", ctx.guild.id, cleared
                    )
            self._config_cache[ctx.guild.id] = (new, time.monotonic() + CONFIG_TTL_SECONDS)
        if changes:
            await self._record_settings_change(ctx, changes)
        return new, changes

    async def _save(self, ctx: commands.Context, *, change_note: str | None = None, **fields: Any) -> None:
        """設定を保存して現在の状態を返す（`/levels` の各コマンド用）。"""
        result = await self._write_config(ctx, **fields)
        if result is None:
            return
        await self._show_status(ctx, change_note=change_note)

    async def _record_settings_change(self, ctx: commands.Context, changes: dict[str, dict[str, Any]]) -> None:
        """設定変更を監査記録に残す（コマンドからの変更）。"""
        if ctx.guild is None:
            return
        await self._record_settings_change_for(
            ctx.guild.id, changes, actor_id=ctx.author.id, actor_name=str(ctx.author)
        )

    async def _record_settings_change_for(
        self,
        guild_id: int,
        changes: dict[str, dict[str, Any]],
        *,
        actor_id: int | None,
        actor_name: str | None,
    ) -> None:
        """設定変更を監査記録に残す（詳細監査ログが OFF のギルドでは書き込まない）。

        `/levels` と `/setup` の両方から使うため、実行者の `Context` ではなく ID で受け取る。
        """
        detail = {"changes": [self._describe_change(key, values) for key, values in changes.items()]}
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="settings_update",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    detail=detail,
                ),
            )
        except Exception:
            logger.exception("レベル設定の変更を監査記録に残せませんでした guild=%s", guild_id)

    async def apply_enabled_change(
        self,
        guild_id: int,
        *,
        enabled: bool | None,
        actor_id: int | None,
        actor_name: str | None,
    ) -> tuple[bool, bool]:
        """`/setup` のダッシュボードからレベル機能の ON/OFF を変える。

        `enabled=None` は現在の逆へ反転で、反転先はロック内の最新の設定から決める
        （ダッシュボードで読んでから反転すると、同時操作で変更が失われるため）。
        コマンドと同じロック・キャッシュ・OFF 時のバッファ破棄を通す（設定画面から
        変えても、20 秒後のフラッシュが OFF のギルドへ書き込まない）。
        戻り値は（変更前, 変更後）。変化が無ければ同じ値を 2 つ返す。
        """
        async with self._flush_lock:
            old = await levels_service.get_config(self.bot.db, guild_id)
            target = (not old.enabled) if enabled is None else enabled
            if old.enabled == target:
                self._config_cache[guild_id] = (old, time.monotonic() + CONFIG_TTL_SECONDS)
                return old.enabled, old.enabled
            new, changes = await levels_service.save_config(self.bot.db, guild_id, updated_by=actor_id, enabled=target)
            if not new.enabled:
                cleared = self.buffer.clear_guild(guild_id)
                if cleared:
                    logger.info(
                        "レベル機能の OFF に伴い未確定の XP を破棄しました guild=%s users=%s", guild_id, cleared
                    )
            self._config_cache[guild_id] = (new, time.monotonic() + CONFIG_TTL_SECONDS)
        if changes:
            await self._record_settings_change_for(guild_id, changes, actor_id=actor_id, actor_name=actor_name)
        return old.enabled, new.enabled

    async def record_admin_action(
        self,
        guild_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None,
        summary: str,
        target_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """設定以外の管理操作（報酬ロール・XP 編集・リセット）を記録する。

        `level_config.updated_by` / `updated_at` を更新し、詳細監査ログが ON のギルドでは
        `level_admin_action` の監査イベント（対象・変更前後・実行者）も残す。
        """
        try:
            await levels_service.touch_config(self.bot.db, guild_id, updated_by=actor_id)
        except Exception:
            logger.exception("レベルの管理操作の更新者を記録できませんでした guild=%s", guild_id)
        self.forget_config(guild_id)
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="level_admin_action",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=target_id,
                    detail={"summary": summary, **(detail or {})},
                ),
            )
        except Exception:
            logger.exception("レベルの管理操作を監査記録に残せませんでした guild=%s", guild_id)

    async def reset_levels(self, guild_id: int, member_id: int | None) -> tuple[int, str]:
        """XP のリセット（DB の削除と未確定分の破棄をフラッシュと排他する）。

        戻り値は（削除した人数, 結果の説明）。
        """
        async with self._flush_lock:
            if member_id is not None:
                deleted = await levels_service.reset_user(self.bot.db, guild_id, member_id)
                self.buffer.clear_user(guild_id, member_id)
                detail = f"<@{member_id}> の XP を削除しました。" if deleted else "記録が無いため削除していません。"
                return (1 if deleted else 0, detail)
            count = await levels_service.reset_guild(self.bot.db, guild_id)
            self.buffer.clear_guild(guild_id)
        return (count, f"サーバー全員の XP を削除しました（{count} 人）。")

    # -- 管理者向けコマンド ---------------------------------------------------
    @hybrid_group(
        name="levels",
        description="レベル・XP・ランキング・報酬ロールの設定を管理者向けに管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def levels_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @group_command(levels_group, name="status", description="レベル機能の現在の設定を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    async def _apply_enabled(self, ctx: commands.Context, *, enabled: bool | None) -> None:
        """レベル機能の ON/OFF を確定する（`toggle` と互換コマンドの共通処理）。

        `enabled=None` は「現在の逆へ反転」で、反転先は書き込みロックの中で最新の設定から
        決める（同時操作で変更が失われないように）。応答には必ず「変更前 → 変更後」を出す
        （`toggle` は冪等ではなく、同じ状態への `on` と反転の区別がつかないため）。
        変化が無ければ何も書き換えない。
        """
        if ctx.guild is None:
            return
        fields: dict[str, Any] = {} if enabled is None else {"enabled": enabled}
        result = await self._write_config(ctx, flip_enabled=enabled is None, **fields)
        if result is None:
            return
        new, changes = result
        if (change := changes.get("enabled")) is not None:
            await self._show_status(ctx, change_note=self._describe_change("enabled", change))
            return
        await self._reply(
            ctx,
            embed=info_embed(
                "変更はありません",
                f"レベル機能は **{'ON' if new.enabled else 'OFF'}** のままです。"
                "状態を反転させるには `state` を省略して `/levels toggle` を実行してください。",
            ),
        )

    @group_command(
        levels_group,
        name="toggle",
        description="レベル機能の ON/OFF を切り替えます（state を省略すると現在の逆へ切り替えます）。",
    )
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def toggle_command(self, ctx: commands.Context, state: str | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            target = parse_toggle_state(state)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("切り替えできません", str(exc)))
            return
        await self._apply_enabled(ctx, enabled=target)

    @group_command(
        levels_group,
        name="enable",
        description="レベル機能を ON にします（互換用。スラッシュは /levels toggle state:on）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def enable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=True)

    @group_command(
        levels_group,
        name="disable",
        description="レベル機能を OFF にします（互換用。スラッシュは /levels toggle state:off）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=False)

    @group_command(levels_group, name="cooldown", description="XP を加算する間隔（クールダウン）を秒で設定します。")
    @app_commands.describe(
        seconds=f"クールダウン（{levels_service.MIN_COOLDOWN_SECONDS}〜{levels_service.MAX_COOLDOWN_SECONDS} 秒）"
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def cooldown_command(self, ctx: commands.Context, seconds: int) -> None:
        await self._defer(ctx)
        await self._save(ctx, cooldown_seconds=seconds)

    @group_command(levels_group, name="xprange", description="1 メッセージで加算する XP の範囲を設定します。")
    @app_commands.describe(
        minimum=f"1 メッセージあたりの最小 XP（{levels_service.MIN_XP_PER_MESSAGE}〜{levels_service.MAX_XP_PER_MESSAGE}）",
        maximum=f"1 メッセージあたりの最大 XP（{levels_service.MIN_XP_PER_MESSAGE}〜{levels_service.MAX_XP_PER_MESSAGE}）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def xprange_command(self, ctx: commands.Context, minimum: int, maximum: int) -> None:
        await self._defer(ctx)
        await self._save(ctx, xp_min=minimum, xp_max=maximum)

    @group_command(
        levels_group,
        name="channel",
        description="XP の対象外チャンネルを切り替えます（未除外なら除外に追加、除外中なら対象に戻します）。",
    )
    @app_commands.describe(channel="除外に追加するチャンネル（すでに除外中なら対象に戻します）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def channel_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        result = await self._write_config(ctx, exclude_toggle=channel.id)
        if result is None:
            return
        change = result[1].get("excluded_channel_ids")
        if change is None:
            # 同時操作で既に同じ状態になっていた（書き込みトランザクション内で判定した結果）。
            await self._reply(
                ctx, embed=info_embed("変更はありません", f"{channel.mention} の除外状態は変わりませんでした。")
            )
            return
        added = channel.id in set(change["new"]) and channel.id not in set(change["old"])
        note = (
            f"{channel.mention} の XP: 対象 → 除外（XP を加算しません）"
            if added
            else f"{channel.mention} の XP: 除外中 → 対象（XP を加算します）"
        )
        await self._show_status(ctx, change_note=note)

    @group_command(
        levels_group,
        name="exclude",
        description="XP を加算しないチャンネルを追加します（互換用。スラッシュは /levels channel）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def exclude_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await self._config_for(ctx.guild.id, fresh=True)
        if channel.id in config.excluded_channel_set:
            await self._reply(
                ctx, embed=info_embed("すでに除外されています", f"{channel.mention} では XP を加算しません。")
            )
            return
        await self._save(
            ctx,
            exclude_add=channel.id,
            change_note=f"{channel.mention} の XP: 対象 → 除外（XP を加算しません）",
        )

    @group_command(
        levels_group,
        name="include",
        description="XP の対象外にしているチャンネルを戻します（互換用。スラッシュは /levels channel）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def include_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await self._config_for(ctx.guild.id, fresh=True)
        if channel.id not in config.excluded_channel_set:
            await self._reply(
                ctx, embed=info_embed("除外されていません", f"{channel.mention} では XP を加算しています。")
            )
            return
        await self._save(
            ctx,
            exclude_remove=channel.id,
            change_note=f"{channel.mention} の XP: 除外中 → 対象（XP を加算します）",
        )

    @group_command(
        levels_group, name="notify", description="レベルアップの通知先を設定します（省略すると通知を止めます）。"
    )
    @app_commands.describe(channel="レベルアップを通知するチャンネル（省略すると通知 OFF）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def notify_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        if channel is None:
            await self._save(ctx, notify_enabled=False)
            return
        me = ctx.guild.me
        if me is not None and not channel.permissions_for(me).send_messages:
            await self._reply(
                ctx,
                embed=error_embed(
                    "通知先に設定できません",
                    f"{channel.mention} で Bot がメッセージを送る権限がありません。",
                ),
            )
            return
        await self._save(ctx, notify_channel_id=channel.id, notify_enabled=True)

    async def _reward_list(self, ctx: commands.Context) -> None:
        """設定済みの報酬ロール（レベルとロールの対応）を表示する。"""
        if ctx.guild is None:
            return
        rows = await levels_service.rewards(self.bot.db, ctx.guild.id)
        embed = info_embed("🎁 レベル報酬ロール", "指定したレベルに到達すると、該当のロールを付与します。")
        if not rows:
            embed.description = "報酬ロールはまだ設定されていません。`/levels reward type:add` で追加できます。"
        else:
            lines = []
            for row in rows:
                role = ctx.guild.get_role(row.role_id)
                label = role.mention if role is not None else f"`{row.role_id}`（削除済み）"
                lines.append(f"**Lv{row.level}** → {label}")
            field(embed, "設定済み", _clip("\n".join(lines), 1000), inline=False)
        await self._reply(ctx, embed=embed)

    async def _reward_add(self, ctx: commands.Context, level: int, role: discord.Role) -> None:
        """レベルに到達したときに付与するロールを設定する（登録時に再検証）。"""
        if ctx.guild is None:
            return
        try:
            target = levels_service.validate_level(level)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("報酬ロールを設定できません", str(exc)))
            return
        settings = await get_settings(self.bot.db, ctx.guild.id)
        problem = role_validation.reward_role_problem(
            # 登録の直前の最新のロール・チャンネル情報で検証する（キャッシュを使わない）。
            guild_validation_snapshot(ctx.guild),
            role.id,
            reserved_role_ids=_reserved_roles(settings),
        )
        if problem is not None:
            await self._reply(ctx, embed=error_embed("報酬ロールに設定できません", problem))
            return
        try:
            reward, previous = await levels_service.set_reward(
                self.bot.db, ctx.guild.id, target, role.id, created_by=ctx.author.id
            )
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("報酬ロールを設定できません", str(exc)))
            return
        embed = success_embed(
            "報酬ロールを設定しました",
            f"**Lv{reward.level}** に到達したら {role.mention} を付与します。",
        )
        if previous is not None and previous != role.id:
            embed.add_field(name="置き換え", value=f"以前のロール: `{previous}`", inline=False)
        embed.set_footer(text="付与のたびに危険権限・Bot の階層を再検証します。")
        # 返信より先に記録する（送信が失敗しても更新の事実と実行者を残す）。
        await self.record_admin_action(
            ctx.guild.id,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            summary=f"Lv{reward.level} の報酬ロールを設定: <@&{role.id}>",
            detail={"level": reward.level, "role": f"<@&{role.id}>", "before": previous, "after": role.id},
        )
        await self._reply(ctx, embed=embed)

    async def _reward_remove(self, ctx: commands.Context, level: int) -> None:
        """レベルに設定した報酬ロールを削除する。"""
        if ctx.guild is None:
            return
        try:
            removed = await levels_service.remove_reward(self.bot.db, ctx.guild.id, level)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("報酬ロールを削除できません", str(exc)))
            return
        if not removed:
            await self._reply(
                ctx, embed=info_embed("設定がありません", f"Lv{level} の報酬ロールは設定されていません。")
            )
            return
        # 返信より先に記録する（送信が失敗しても更新の事実と実行者を残す）。
        await self.record_admin_action(
            ctx.guild.id,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            summary=f"Lv{level} の報酬ロールを削除",
            detail={"level": level},
        )
        await self._reply(ctx, embed=success_embed("報酬ロールを削除しました", f"Lv{level} の設定を削除しました。"))

    @group_command(
        levels_group,
        name="reward",
        description="レベルに到達したときに付与する報酬ロールを、一覧表示・追加・削除します。",
    )
    @app_commands.describe(
        type="list（一覧）/ add（追加）/ remove（削除）",
        level="対象のレベル（1〜1000。add・remove で必要）",
        role="付与するロール（add で必要）",
    )
    @app_commands.choices(
        type=[
            app_commands.Choice(name="list（一覧を表示）", value="list"),
            app_commands.Choice(name="add（追加・置き換え）", value="add"),
            app_commands.Choice(name="remove（削除）", value="remove"),
        ]
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def reward_command(
        self,
        ctx: commands.Context,
        type: str = "list",
        level: int | None = None,
        role: discord.Role | None = None,
    ) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        kind = str(type or "list").strip().lower()
        if kind == "list":
            await self._reward_list(ctx)
            return
        if kind == "add":
            if level is None or role is None:
                await self._reply(
                    ctx,
                    embed=error_embed(
                        "報酬ロールを設定できません",
                        "`type:add` には `level` と `role` が必要です。例: `/levels reward type:add level:5 role:@Lv5`",
                    ),
                )
                return
            await self._reward_add(ctx, level, role)
            return
        if kind == "remove":
            if level is None:
                await self._reply(
                    ctx,
                    embed=error_embed(
                        "報酬ロールを削除できません",
                        "`type:remove` には `level` が必要です。例: `/levels reward type:remove level:5`",
                    ),
                )
                return
            await self._reward_remove(ctx, level)
            return
        await self._reply(
            ctx,
            embed=error_embed(
                "指定が正しくありません",
                "`type` には `list`（一覧）・`add`（追加）・`remove`（削除）のいずれかを指定してください。",
            ),
        )

    @group_command(
        levels_group,
        name="reward_add",
        description="レベルに到達したときに付与するロールを設定します（互換用。スラッシュは /levels reward type:add）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def reward_add_command(self, ctx: commands.Context, level: int, role: discord.Role) -> None:
        await self._defer(ctx)
        await self._reward_add(ctx, level, role)

    @group_command(
        levels_group,
        name="reward_remove",
        description="レベルに設定した報酬ロールを削除します（互換用。スラッシュは /levels reward type:remove）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def reward_remove_command(self, ctx: commands.Context, level: int) -> None:
        await self._defer(ctx)
        await self._reward_remove(ctx, level)

    @group_command(
        levels_group, name="addxp", description="メンバーの XP を加算・減算します（報酬ロールも付与します）。"
    )
    @app_commands.describe(member="対象のメンバー", amount="増減する XP（負の値で減算）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def addxp_command(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            delta = levels_service.validate_xp_amount(abs(amount)) * (1 if amount >= 0 else -1)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("XP を変更できません", str(exc)))
            return
        before, after = await self._set_total_xp(ctx.guild.id, member.id, delta=delta)
        problems = await self._reward_after_edit(ctx.guild, member)
        embed = success_embed(
            "XP を変更しました",
            f"{member.mention}: {before:,} XP → **{after:,} XP**（Lv{levels_service.level_for_xp(after)}）",
        )
        if problems:
            field(embed, "⚠️ 付与できなかった報酬", _clip("\n".join(problems), 1000), inline=False)
        # 返信より先に記録する（送信が失敗しても更新の事実と実行者を残す）。
        await self.record_admin_action(
            ctx.guild.id,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            summary=f"<@{member.id}> の XP を {before:,} → {after:,} に変更",
            target_id=member.id,
            detail={"xp_before": before, "xp_after": after},
        )
        await self._reply(ctx, embed, allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False))

    @group_command(
        levels_group, name="setxp", description="メンバーの XP を指定した値に置き換えます（報酬ロールも付与します）。"
    )
    @app_commands.describe(member="対象のメンバー", amount="設定する累計 XP（0 以上）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def setxp_command(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            target = levels_service.validate_xp_amount(amount)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("XP を変更できません", str(exc)))
            return
        before, after = await self._set_total_xp(ctx.guild.id, member.id, total=target)
        problems = await self._reward_after_edit(ctx.guild, member)
        embed = success_embed(
            "XP を設定しました",
            f"{member.mention}: {before:,} XP → **{after:,} XP**（Lv{levels_service.level_for_xp(after)}）",
        )
        if problems:
            field(embed, "⚠️ 付与できなかった報酬", _clip("\n".join(problems), 1000), inline=False)
        # 返信より先に記録する（送信が失敗しても更新の事実と実行者を残す）。
        await self.record_admin_action(
            ctx.guild.id,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            summary=f"<@{member.id}> の XP を {before:,} → {after:,} に設定",
            target_id=member.id,
            detail={"xp_before": before, "xp_after": after},
        )
        await self._reply(ctx, embed, allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False))

    async def _set_total_xp(
        self,
        guild_id: int,
        user_id: int,
        *,
        total: int | None = None,
        delta: int | None = None,
    ) -> tuple[int, int]:
        """未確定 XP も含めた累計 XP を編集する（フラッシュと排他する）。

        戻り値は（変更前の累計, 変更後の累計）。`setxp` は未確定分も含めて
        置き換え、`addxp` は未確定分込みの累計に増減を加える（その後バッファからは消すので
        同じ XP が二重に加算されない）。
        """
        async with self._flush_lock:
            stored = await levels_service.get_user(self.bot.db, guild_id, user_id)
            pending = self.buffer.pending_xp(guild_id, user_id)
            before = stored.xp + pending
            target = total if total is not None else max(0, before + int(delta or 0))
            user, _ = await levels_service.set_xp(self.bot.db, guild_id, user_id, target)
            self.buffer.clear_user(guild_id, user_id)
        return (before, user.xp)

    async def _reward_after_edit(self, guild: discord.Guild, member: discord.Member) -> list[str]:
        """XP 編集でレベルが上がった分の報酬ロールを付与する。

        `set_xp()` が同じトランザクションで付与待ち（`level_pending_rewards`）を作るので、
        ここでその待ち行列を処理する（即時に失敗しても次の周期で再試行される）。
        """
        return await self._process_pending_rewards(guild, user_id=member.id)

    @group_command(levels_group, name="reset", description="XP をリセットします（確認ボタンが必要です）。")
    @app_commands.describe(member="このメンバーだけリセットする（省略するとサーバー全員）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def reset_command(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        target = f"{member.mention} の XP" if member is not None else "このサーバー全員の XP"
        embed = warning_embed(
            "⚠️ XP のリセット",
            f"{target} を削除します。**元に戻せません。**\n"
            "ランキングの順位・レベルも消えます（報酬ロールは外しません）。\n"
            "実行するには下の「XP をリセット」を押してください（押せるのは管理者だけです）。",
        )
        message = await self._reply(ctx, embed=embed, view=LevelsResetView(self))
        if message is None:
            return
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind=RESET_KIND,
            payload={"member_id": member.id if member is not None else None, "status": view_state.STATUS_PENDING},
        )

    # -- ユーザー向けコマンド -------------------------------------------------
    @hybrid_command(
        name="rank", description="自分の（または指定したメンバーの）レベル・XP・順位を表示します。", aliases=["rk"]
    )
    @app_commands.describe(member="表示するメンバー（省略すると自分）")
    @commands.guild_only()
    async def rank(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        if ctx.guild is None:
            return
        target = member or ctx.author
        # ロック取得で 3 秒を超えないよう、読み取りの前に応答を保留する。
        await self._defer_user(ctx)
        config = await self._config_for(ctx.guild.id)
        if not config.enabled:
            await personal_reply(
                ctx,
                embed=info_embed(
                    "レベル機能はオフです",
                    "このサーバーではレベル機能が有効になっていません。管理者が `/levels toggle` で有効にできます。",
                ),
            )
            return
        # フラッシュと読み取りを排他し、保存済み XP と未確定 XP の間に書き込みが挟まらないようにする。
        async with self._flush_lock:
            user = await levels_service.get_user(self.bot.db, ctx.guild.id, target.id)
            pending = self.buffer.guild_pending(ctx.guild.id)
            xp = user.xp + pending.get(target.id, 0)
            rank = await levels_service.rank_position(
                self.bot.db, ctx.guild.id, xp, pending=pending, exclude_user_id=target.id
            )
        level, into, need = levels_service.level_progress(xp)
        embed = info_embed(
            f"🏆 {_safe_text(getattr(target, 'display_name', target))} のランク",
            f"**Lv{level}** ・ {xp:,} XP",
        )
        field(embed, "順位", f"{rank} 位" if rank else "まだ記録がありません", inline=True)
        field(embed, "メッセージ数", f"{user.messages:,}", inline=True)
        if level >= levels_service.MAX_LEVEL:
            field(embed, "進捗", "最大レベルに到達しています 🎉", inline=False)
        else:
            field(
                embed,
                "次のレベルまで",
                f"{progress_bar(into / need)} {into:,} / {need:,} XP（あと {max(0, need - into):,} XP）",
                inline=False,
            )
        await personal_reply(ctx, embed=embed)

    @hybrid_command(name="leaderboard", description="サーバーのレベルランキング（上位 10 人）を表示します。")
    @app_commands.describe(page="表示するページ（1 始まり）")
    @commands.guild_only()
    async def leaderboard(self, ctx: commands.Context, page: int = 1) -> None:
        if ctx.guild is None:
            return
        # ロック取得で 3 秒を超えないよう、読み取りの前に応答を保留する。
        await self._defer_user(ctx)
        config = await self._config_for(ctx.guild.id)
        if not config.enabled:
            await personal_reply(
                ctx,
                embed=info_embed(
                    "レベル機能はオフです",
                    "このサーバーではレベル機能が有効になっていません。管理者が `/levels toggle` で有効にできます。",
                ),
            )
            return
        if page < 1:
            await personal_reply(
                ctx, embed=error_embed("ページが正しくありません", "ページは 1 以上で指定してください。")
            )
            return
        async with self._flush_lock:
            entries, total, pages = await levels_service.leaderboard(
                self.bot.db,
                ctx.guild.id,
                page=page,
                pending=self.buffer.guild_pending(ctx.guild.id),
            )
        if page > pages:
            await personal_reply(
                ctx,
                embed=info_embed("そのページはありません", f"ランキングは全 {pages} ページ（{total} 人）です。"),
            )
            return
        embed = info_embed(
            "🏆 レベルランキング",
            f"上位 {levels_service.LEADERBOARD_PAGE_SIZE} 人を表示しています（{total} 人が記録済み）。",
        )
        if not entries:
            embed.description = "まだ誰も XP を持っていません。メッセージを送ると XP が貯まります。"
        else:
            medals = {1: "🥇", 2: "🥈", 3: "🥉"}
            lines = []
            for entry in entries:
                member = ctx.guild.get_member(entry.user_id)
                name = _safe_text(member.display_name) if member is not None else f"ID {entry.user_id}"
                lines.append(
                    f"{medals.get(entry.rank, f'{entry.rank}.')} {name} — **Lv{entry.level}** / {entry.xp:,} XP"
                )
            field(embed, f"ページ {page} / {pages}", _clip("\n".join(lines), 1000), inline=False)
        await personal_reply(ctx, embed=embed)


__all__ = ["Levels", "LevelsResetView", "progress_bar"]


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Levels(bot))
