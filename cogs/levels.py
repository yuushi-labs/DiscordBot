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
import logging
import random
import time
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    _clip,
    ensure_action,
    error_embed,
    field,
    guild_validation_snapshot,
    info_embed,
    personal_reply,
    success_embed,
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
SNAPSHOT_TTL_SECONDS = 60
# クールダウンの記録が無制限に残らないよう、この時間を過ぎた行を捨てる。
COOLDOWN_RETENTION_SECONDS = 3600
RESET_KIND = "levels_reset"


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

    @discord.ui.button(label="リセットする", style=discord.ButtonStyle.danger, custom_id="levels:reset:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="XP のリセット"):
            return
        if interaction.guild is None or interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このサーバー内でだけ実行できます。"), ephemeral=True
            )
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, RESET_KIND)
        if state is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "この確認はすでに処理されています",
                    "二重にリセットしないため、もう一度 `/levels reset` からやり直してください。",
                ),
                ephemeral=True,
            )
            return
        raw_member_id = state.payload.get("member_id")
        member_id = int(raw_member_id) if raw_member_id is not None else None
        try:
            if member_id is not None:
                deleted = await levels_service.reset_user(db, interaction.guild.id, member_id)
                self.cog.buffer.clear_user(interaction.guild.id, member_id)
                detail = f"<@{member_id}> の XP を削除しました。" if deleted else "記録が無いため削除していません。"
            else:
                deleted_count = await levels_service.reset_guild(db, interaction.guild.id)
                self.cog.buffer.clear_guild(interaction.guild.id)
                detail = f"サーバー全員の XP を削除しました（{deleted_count} 人）。"
        except Exception:
            logger.exception("XP のリセットに失敗しました guild=%s", interaction.guild.id)
            await view_state.release_claim(db, interaction.message.id, token=state.payload.get("claim_token"))
            await interaction.response.send_message(
                embed=error_embed(
                    "リセットできませんでした", "時間をおいて、もう一度 `/levels reset` から実行してください。"
                ),
                ephemeral=True,
            )
            return
        self.cog.forget_config(interaction.guild.id)
        await interaction.response.edit_message(
            embed=success_embed("🧹 XP をリセットしました", detail),
            view=None,
        )

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="levels:reset:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="XP のリセット"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, RESET_KIND, status=view_state.STATUS_CANCELED)
        if state is None:
            await interaction.response.send_message(
                embed=error_embed("この確認はすでに処理されています"), ephemeral=True
            )
            return
        await interaction.response.edit_message(
            embed=info_embed("リセットを中止しました", "XP は変更していません。"), view=None
        )


class Levels(commands.Cog):
    """XP の付与・レベル・ランキング・報酬ロール。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 未確定 XP（メッセージごとに DB へ書かず、ここからまとめて書き込む）。
        self.buffer = levels_service.XPBuffer()
        # クールダウン（ギルド・ユーザーごとの最終加算時刻）。
        self._cooldowns: dict[tuple[int, int], float] = {}
        # 設定・スナップショットの短いキャッシュ（毎メッセージの DB 読み取りを避ける）。
        self._config_cache: dict[int, tuple[levels_service.LevelConfig, float]] = {}
        self._snapshots: dict[int, tuple[dict[str, Any], float]] = {}
        # 設定変更とフラッシュを同じロックで直列化する（OFF と書き込みの競合を防ぐ）。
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
        self._config_cache.pop(guild_id, None)
        self._snapshots.pop(guild_id, None)

    async def _config_for(self, guild_id: int, *, fresh: bool = False) -> levels_service.LevelConfig:
        now = time.monotonic()
        if not fresh:
            cached = self._config_cache.get(guild_id)
            if cached is not None and cached[1] > now:
                return cached[0]
        config = await levels_service.get_config(self.bot.db, guild_id)
        self._config_cache[guild_id] = (config, now + CONFIG_TTL_SECONDS)
        return config

    def _snapshot_for(self, guild: discord.Guild) -> dict[str, Any]:
        now = time.monotonic()
        cached = self._snapshots.get(guild.id)
        if cached is not None and cached[1] > now:
            return cached[0]
        snapshot = guild_validation_snapshot(guild)
        self._snapshots[guild.id] = (snapshot, now + SNAPSHOT_TTL_SECONDS)
        return snapshot

    # -- XP の加算 -----------------------------------------------------------
    def _is_command_message(self, message: discord.Message) -> bool:
        """Bot のコマンド（`.!`・メンション起動）で始まる投稿は XP の対象外。"""
        content = (message.content or "").lstrip()
        if not content:
            return False
        prefixes = [".!"]
        user = self.bot.user
        if user is not None:
            prefixes.extend((f"<@{user.id}>", f"<@!{user.id}>"))
        return content.startswith(tuple(prefixes))

    @staticmethod
    def _channel_excluded(config: levels_service.LevelConfig, channel: Any) -> bool:
        """除外チャンネル（スレッドは親チャンネルの設定にも従う）か。"""
        excluded = config.excluded_channel_set
        if not excluded:
            return False
        channel_id = getattr(channel, "id", None)
        if channel_id in excluded:
            return True
        parent_id = getattr(channel, "parent_id", None)
        return parent_id is not None and parent_id in excluded

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or message.webhook_id:
            return
        if message.is_system():
            return
        if self._is_command_message(message):
            return
        try:
            config = await self._config_for(message.guild.id)
        except Exception:
            logger.exception("レベル設定を読めませんでした（guild=%s）", message.guild.id)
            return
        # OFF・設定行なしのギルドではバッファにも DB にも何も書かない。
        if not config.enabled:
            return
        if self._channel_excluded(config, message.channel):
            return
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        last = self._cooldowns.get(key)
        if last is not None and now - last < config.cooldown_seconds:
            return
        self._cooldowns[key] = now
        channel_id = getattr(message.channel, "id", None)
        self.buffer.add(
            message.guild.id,
            message.author.id,
            random.randint(config.xp_min, config.xp_max),
            channel_id=channel_id,
        )

    def _prune_cooldowns(self) -> None:
        cutoff = time.monotonic() - COOLDOWN_RETENTION_SECONDS
        stale = [key for key, stamp in self._cooldowns.items() if stamp < cutoff]
        for key in stale:
            del self._cooldowns[key]

    # -- バッファの書き込みとレベルアップ ------------------------------------
    @tasks.loop(seconds=levels_service.FLUSH_INTERVAL_SECONDS)
    async def flush_loop(self) -> None:
        await self._flush()
        self._prune_cooldowns()

    @flush_loop.before_loop
    async def before_flush_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _flush(self, *, announce: bool = True) -> None:
        async with self._flush_lock:
            try:
                level_ups = await levels_service.flush(self.bot.db, self.buffer)
            except Exception:
                logger.exception("XP バッファの書き込みに失敗しました（次の周期で再試行します）")
                return
        if level_ups and announce:
            await self._announce_level_ups(level_ups)

    async def _announce_level_ups(self, events: list[levels_service.LevelUp]) -> None:
        for event in events:
            guild = self.bot.get_guild(event.guild_id)
            if guild is None:
                logger.warning("レベルアップしましたがギルドが見つかりません guild=%s", event.guild_id)
                continue
            try:
                config = await self._config_for(guild.id, fresh=True)
            except Exception:
                logger.exception("レベル設定を読めませんでした（guild=%s）", guild.id)
                continue
            if not config.enabled:
                continue
            member = await self._resolve_member(guild, event.user_id, need=event.levels_gained > 0)
            await self._grant_rewards(
                guild,
                event.user_id,
                from_level=event.old_level + 1,
                to_level=event.new_level,
                member=member,
            )
            if config.notify_enabled:
                await self._notify_level_up(guild, config, event, member)

    async def _resolve_member(self, guild: discord.Guild, user_id: int, *, need: bool) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is not None or not need:
            return member
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def _grant_rewards(
        self,
        guild: discord.Guild,
        user_id: int,
        *,
        from_level: int,
        to_level: int,
        member: discord.Member | None,
    ) -> list[str]:
        """到達したレベルの報酬ロールを、付与のたびに再検証して付与する。

        戻り値は付与できなかった理由の一覧（コマンドの結果表示に使う）。
        """
        try:
            rewards = await levels_service.rewards_between(
                self.bot.db, guild.id, from_level=from_level, to_level=to_level
            )
        except Exception:
            logger.exception("報酬ロールを読めませんでした guild=%s", guild.id)
            return ["報酬ロールの設定を読み込めませんでした。"]
        if not rewards:
            return []
        if member is None:
            reason = "対象メンバーがサーバーにいないため付与できませんでした。"
            for reward in rewards:
                await self._record_reward_skipped(guild, user_id, reward, reason)
            return [reason]
        settings = await get_settings(self.bot.db, guild.id)
        reserved = _reserved_roles(settings)
        snapshot = self._snapshot_for(guild)
        problems: list[str] = []
        for reward in rewards:
            problem = role_validation.reward_role_problem(snapshot, reward.role_id, reserved_role_ids=reserved)
            role = guild.get_role(reward.role_id)
            if problem is not None:
                problems.append(f"Lv{reward.level}: {problem}")
                await self._record_reward_skipped(guild, user_id, reward, problem)
                continue
            if role is None:
                reason = f"ロール `{reward.role_id}` が見つかりません（削除された可能性があります）。"
                problems.append(f"Lv{reward.level}: {reason}")
                await self._record_reward_skipped(guild, user_id, reward, reason)
                continue
            if role in member.roles:
                continue
            try:
                await member.add_roles(role, reason=f"レベルアップ報酬（Lv{reward.level}）")
            except (discord.Forbidden, discord.HTTPException):
                reason = f"`{role.name}` を付与できませんでした（Bot の権限・ロールの位置を確認してください）。"
                problems.append(f"Lv{reward.level}: {reason}")
                await self._record_reward_skipped(guild, user_id, reward, reason)
        return problems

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
            channel = guild.get_channel(fallback_id) if fallback_id else None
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
        """スラッシュ実行は 3 秒ルールに間に合わせるため、DB・送信の前に応答を保留する。"""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer()

    def _status_embed(
        self,
        guild: discord.Guild,
        config: levels_service.LevelConfig,
        *,
        participants: int | None,
        rewards: int | None,
    ) -> discord.Embed:
        embed = info_embed(
            "🏆 レベル・XP（levels）",
            "メッセージで XP を貯めてレベルアップする機能です（既定 OFF）。",
        )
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

    async def _show_status(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        config = await self._config_for(ctx.guild.id, fresh=True)
        try:
            participants = await levels_service.count_users(self.bot.db, ctx.guild.id)
            rewards = await levels_service.count_rewards(self.bot.db, ctx.guild.id)
        except Exception:
            logger.exception("レベル機能の件数を取得できませんでした guild=%s", ctx.guild.id)
            participants = rewards = None
        await ctx.send(embed=self._status_embed(ctx.guild, config, participants=participants, rewards=rewards))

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

    async def _save(self, ctx: commands.Context, **fields: Any) -> None:
        if ctx.guild is None:
            return
        # フラッシュと同じロックで排他する（OFF の確定と書き込みがすれ違わないように）。
        async with self._flush_lock:
            old = await levels_service.get_config(self.bot.db, ctx.guild.id)
            try:
                new, changes = await levels_service.save_config(
                    self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
                )
            except ValueError as exc:
                await ctx.send(embed=error_embed("設定を保存できませんでした", str(exc)))
                return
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
        await self._show_status(ctx)

    async def _record_settings_change(self, ctx: commands.Context, changes: dict[str, dict[str, Any]]) -> None:
        """設定変更を監査記録に残す（詳細監査ログが OFF のギルドでは書き込まない）。"""
        if ctx.guild is None:
            return
        detail = {"changes": [self._describe_change(key, values) for key, values in changes.items()]}
        try:
            config = await audit_service.get_config(self.bot.db, ctx.guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="settings_update",
                    actor_id=ctx.author.id,
                    actor_name=str(ctx.author),
                    detail=detail,
                ),
            )
        except Exception:
            logger.exception("レベル設定の変更を監査記録に残せませんでした guild=%s", ctx.guild.id)

    # -- 管理者向けコマンド ---------------------------------------------------
    @commands.hybrid_group(
        name="levels",
        description="レベル・XP・ランキング・報酬ロールの設定を管理者向けに管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def levels_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @levels_group.command(name="status", description="レベル機能の現在の設定を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @levels_group.command(name="enable", description="レベル機能を ON にします（XP の記録を開始します）。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def enable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._save(ctx, enabled=True)

    @levels_group.command(name="disable", description="レベル機能を OFF にします（XP の加算と記録を停止します）。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._save(ctx, enabled=False)

    @levels_group.command(name="cooldown", description="XP を加算する間隔（クールダウン）を秒で設定します。")
    @app_commands.describe(
        seconds=f"クールダウン（{levels_service.MIN_COOLDOWN_SECONDS}〜{levels_service.MAX_COOLDOWN_SECONDS} 秒）"
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def cooldown_command(self, ctx: commands.Context, seconds: int) -> None:
        await self._defer(ctx)
        await self._save(ctx, cooldown_seconds=seconds)

    @levels_group.command(name="xprange", description="1 メッセージで加算する XP の範囲を設定します。")
    @app_commands.describe(
        minimum=f"1 メッセージあたりの最小 XP（{levels_service.MIN_XP_PER_MESSAGE}〜{levels_service.MAX_XP_PER_MESSAGE}）",
        maximum=f"1 メッセージあたりの最大 XP（{levels_service.MIN_XP_PER_MESSAGE}〜{levels_service.MAX_XP_PER_MESSAGE}）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def xprange_command(self, ctx: commands.Context, minimum: int, maximum: int) -> None:
        await self._defer(ctx)
        await self._save(ctx, xp_min=minimum, xp_max=maximum)

    @levels_group.command(name="exclude", description="XP を加算しないチャンネルを追加します。")
    @app_commands.describe(channel="XP の対象から外すチャンネル（スレッドは親チャンネルの設定に従います）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def exclude_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await self._config_for(ctx.guild.id, fresh=True)
        if channel.id in config.excluded_channel_set:
            await ctx.send(embed=info_embed("すでに除外されています", f"{channel.mention} では XP を加算しません。"))
            return
        await self._save(ctx, exclude_add=channel.id)

    @levels_group.command(name="include", description="XP の対象外にしているチャンネルを戻します。")
    @app_commands.describe(channel="XP の対象に戻すチャンネル")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def include_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await self._config_for(ctx.guild.id, fresh=True)
        if channel.id not in config.excluded_channel_set:
            await ctx.send(embed=info_embed("除外されていません", f"{channel.mention} では XP を加算しています。"))
            return
        await self._save(ctx, exclude_remove=channel.id)

    @levels_group.command(name="notify", description="レベルアップの通知先を設定します（省略すると通知を止めます）。")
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
            await ctx.send(
                embed=error_embed(
                    "通知先に設定できません",
                    f"{channel.mention} で Bot がメッセージを送る権限がありません。",
                )
            )
            return
        await self._save(ctx, notify_channel_id=channel.id, notify_enabled=True)

    @levels_group.command(name="reward", description="設定済みの報酬ロール（レベルとロールの対応）を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def reward_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        rows = await levels_service.rewards(self.bot.db, ctx.guild.id)
        embed = info_embed("🎁 レベル報酬ロール", "指定したレベルに到達すると、該当のロールを付与します。")
        if not rows:
            embed.description = "報酬ロールはまだ設定されていません。`/levels reward_add` で追加できます。"
        else:
            lines = []
            for row in rows:
                role = ctx.guild.get_role(row.role_id)
                label = role.mention if role is not None else f"`{row.role_id}`（削除済み）"
                lines.append(f"**Lv{row.level}** → {label}")
            field(embed, "設定済み", _clip("\n".join(lines), 1000), inline=False)
        await ctx.send(embed=embed)

    @levels_group.command(name="reward_add", description="レベルに到達したときに付与するロールを設定します。")
    @app_commands.describe(level="対象のレベル（1〜1000）", role="付与するロール")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def reward_add_command(self, ctx: commands.Context, level: int, role: discord.Role) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            target = levels_service.validate_level(level)
        except ValueError as exc:
            await ctx.send(embed=error_embed("報酬ロールを設定できません", str(exc)))
            return
        settings = await get_settings(self.bot.db, ctx.guild.id)
        problem = role_validation.reward_role_problem(
            self._snapshot_for(ctx.guild), role.id, reserved_role_ids=_reserved_roles(settings)
        )
        if problem is not None:
            await ctx.send(embed=error_embed("報酬ロールに設定できません", problem))
            return
        try:
            reward, previous = await levels_service.set_reward(
                self.bot.db, ctx.guild.id, target, role.id, created_by=ctx.author.id
            )
        except ValueError as exc:
            await ctx.send(embed=error_embed("報酬ロールを設定できません", str(exc)))
            return
        embed = success_embed(
            "報酬ロールを設定しました",
            f"**Lv{reward.level}** に到達したら {role.mention} を付与します。",
        )
        if previous is not None and previous != role.id:
            embed.add_field(name="置き換え", value=f"以前のロール: `{previous}`", inline=False)
        embed.set_footer(text="付与のたびに危険権限・Bot の階層を再検証します。")
        await ctx.send(embed=embed)

    @levels_group.command(name="reward_remove", description="レベルに設定した報酬ロールを削除します。")
    @app_commands.describe(level="削除する報酬のレベル")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def reward_remove_command(self, ctx: commands.Context, level: int) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            removed = await levels_service.remove_reward(self.bot.db, ctx.guild.id, level)
        except ValueError as exc:
            await ctx.send(embed=error_embed("報酬ロールを削除できません", str(exc)))
            return
        if not removed:
            await ctx.send(embed=info_embed("設定がありません", f"Lv{level} の報酬ロールは設定されていません。"))
            return
        await ctx.send(embed=success_embed("報酬ロールを削除しました", f"Lv{level} の設定を削除しました。"))

    @levels_group.command(name="addxp", description="メンバーの XP を加算・減算します（報酬ロールも付与します）。")
    @app_commands.describe(member="対象のメンバー", amount="増減する XP（負の値で減算）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def addxp_command(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            user, old_level = await levels_service.add_xp(self.bot.db, ctx.guild.id, member.id, amount)
        except ValueError as exc:
            await ctx.send(embed=error_embed("XP を変更できません", str(exc)))
            return
        problems: list[str] = []
        if user.level > old_level:
            problems = await self._grant_rewards(
                ctx.guild, member.id, from_level=old_level + 1, to_level=user.level, member=member
            )
        embed = success_embed("XP を変更しました", f"{member.mention}: **{user.xp:,} XP**（Lv{user.level}）")
        if problems:
            field(embed, "⚠️ 付与できなかった報酬", _clip("\n".join(problems), 1000), inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False))

    @levels_group.command(
        name="setxp", description="メンバーの XP を指定した値に置き換えます（報酬ロールも付与します）。"
    )
    @app_commands.describe(member="対象のメンバー", amount="設定する累計 XP（0 以上）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def setxp_command(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            user, old_level = await levels_service.set_xp(self.bot.db, ctx.guild.id, member.id, amount)
        except ValueError as exc:
            await ctx.send(embed=error_embed("XP を変更できません", str(exc)))
            return
        problems: list[str] = []
        if user.level > old_level:
            problems = await self._grant_rewards(
                ctx.guild, member.id, from_level=old_level + 1, to_level=user.level, member=member
            )
        embed = success_embed("XP を設定しました", f"{member.mention}: **{user.xp:,} XP**（Lv{user.level}）")
        if problems:
            field(embed, "⚠️ 付与できなかった報酬", _clip("\n".join(problems), 1000), inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False))

    @levels_group.command(name="reset", description="XP をリセットします（確認ボタンが必要です）。")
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
            "実行するには下の「リセットする」を押してください（押せるのは管理者だけです）。",
        )
        message = await ctx.send(embed=embed, view=LevelsResetView(self))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind=RESET_KIND,
            payload={"member_id": member.id if member is not None else None, "status": view_state.STATUS_PENDING},
        )

    # -- ユーザー向けコマンド -------------------------------------------------
    @commands.hybrid_command(
        name="rank", description="自分の（または指定したメンバーの）レベル・XP・順位を表示します。"
    )
    @app_commands.describe(member="表示するメンバー（省略すると自分）")
    @commands.guild_only()
    async def rank(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        if ctx.guild is None:
            return
        target = member or ctx.author
        config = await self._config_for(ctx.guild.id)
        if not config.enabled:
            await personal_reply(
                ctx,
                embed=info_embed(
                    "レベル機能はオフです",
                    "このサーバーではレベル機能が有効になっていません。管理者が `/levels enable` で有効にできます。",
                ),
            )
            return
        user = await levels_service.get_user(self.bot.db, ctx.guild.id, target.id)
        xp = user.xp + self.buffer.pending_xp(ctx.guild.id, target.id)
        level, into, need = levels_service.level_progress(xp)
        rank = await levels_service.rank_position(self.bot.db, ctx.guild.id, xp)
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

    @commands.hybrid_command(name="leaderboard", description="サーバーのレベルランキング（上位 10 人）を表示します。")
    @app_commands.describe(page="表示するページ（1 始まり）")
    @commands.guild_only()
    async def leaderboard(self, ctx: commands.Context, page: int = 1) -> None:
        if ctx.guild is None:
            return
        config = await self._config_for(ctx.guild.id)
        if not config.enabled:
            await personal_reply(
                ctx,
                embed=info_embed(
                    "レベル機能はオフです",
                    "このサーバーではレベル機能が有効になっていません。管理者が `/levels enable` で有効にできます。",
                ),
            )
            return
        if page < 1:
            await personal_reply(
                ctx, embed=error_embed("ページが正しくありません", "ページは 1 以上で指定してください。")
            )
            return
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
