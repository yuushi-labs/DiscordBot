"""サーバー統計カウンター（`/counter`）— チャンネル名にメンバー数・オンライン数などを自動表示する。

- ギルドごとの**明示的な opt-in（既定 OFF）**。`/counter toggle state:on` か Web ダッシュボードで
  ON にしたギルドだけ、登録したカウンターのチャンネル名を自動で更新する。
- 1 ギルド最大 5 個（`/counter add`・Web）。テンプレートには `{count}` を埋め込む
  （例: `👥 メンバー: {count}`）。チャンネル名は **上書き** される（元に戻す処理はしない）。
- **Discord のレート制限を守る**: 更新間隔は最短 10 分（ギルド設定・既定 15 分）で、
  **値が変わったときだけ** `channel.edit(name=...)` を呼ぶ。同じチャンネルへの編集は
  前回の編集から 10 分経つまで見送る。429・HTTP エラー・`Forbidden` はログに記録して
  次の回に回し、連続 3 回失敗したら自動で停止する（`auto_disabled=1`）。
- 判定・DB 操作は `services/counters.py`（Discord 非依存）。この Cog は Discord の
  チャンネル編集・権限判定・コマンド・監査ログだけを持つ。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    _clip,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_toggle_state,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import counters as counters_service
from services import logging as audit_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# ループが設定を確認する間隔（秒）。実際の更新はギルドごとの `interval_seconds`（最短 10 分）に従う。
LOOP_SECONDS = 60
# 1 回のループで扱うギルド数の上限（超えた分は次の回に回す）。
MAX_GUILDS_PER_CYCLE = 50
# 1 回の更新で Embed に並べる結果の行数（`/counter update`）。
MAX_RESULT_LINES = 10

KIND_CHOICES = [
    app_commands.Choice(name=f"{label}（{kind}）", value=kind) for kind, label in counters_service.KINDS.items()
]

STATUS_LABELS: dict[str, str] = {
    "edited": "🔄 更新しました",
    "unchanged": "✅ 変更なし",
    "rate_limited": "⏳ レート制限のため見送り",
    "failed": "❌ 失敗",
}


@dataclass(slots=True)
class UpdateResult:
    """1 カウンターの更新結果（コマンドの表示とログ用）。"""

    channel_id: int
    kind: str
    status: str
    detail: str = ""
    value: int | None = None
    name: str | None = None
    auto_disabled: bool = False


def _safe_text(value: Any) -> str:
    """利用者由来の文字列を Embed に入れる前に無害化する（メンション・マークダウン）。"""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def _timestamp(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        moment = datetime.fromisoformat(str(iso))
    except ValueError:
        return _safe_text(iso)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return f"<t:{int(moment.timestamp())}:f>"


def _can_manage_channel(channel: Any, me: Any) -> bool:
    """Bot がそのチャンネル名を編集できるか（実効権限で確かめる）。"""
    if me is None:
        return False
    try:
        permissions = channel.permissions_for(me)
    except Exception:  # noqa: BLE001 - 権限を計算できないチャンネルは編集しない
        return False
    return bool(getattr(permissions, "manage_channels", False) or getattr(permissions, "administrator", False))


def _config_line(config: counters_service.CounterConfig, count: int) -> str:
    state = "🟢 ON" if config.enabled else "⚪ OFF"
    return (
        f"状態: **{state}** ・ 更新間隔: {counters_service.format_interval(config.interval_seconds)}"
        f" ・ 登録: {count}/{counters_service.MAX_COUNTERS_PER_GUILD} 件"
    )


def _counter_summary(
    counter: counters_service.Counter,
    *,
    preview_value: int | None,
    cooldown: int,
) -> str:
    lines = [
        f"種類: {counters_service.kind_label(counter.kind)}（`{counter.kind}`）",
        f"テンプレート: {_safe_text(counter.template)}",
    ]
    if preview_value is not None:
        try:
            rendered = counters_service.preview_name(counter.template, preview_value)
            lines.append(f"現在の値: {counters_service.format_count(preview_value)} → `{_safe_text(rendered)}`")
        except ValueError:
            lines.append(f"現在の値: {counters_service.format_count(preview_value)}")
    elif counter.last_value is not None:
        lines.append(f"前回の値: {counters_service.format_count(counter.last_value)}")
    if counter.last_name:
        lines.append(f"チャンネル名: `{_safe_text(counter.last_name)}`")
    if counter.last_checked_at:
        lines.append(f"最終確認: {_timestamp(counter.last_checked_at)}")
    if counter.last_edit_at:
        lines.append(f"最終編集: {_timestamp(counter.last_edit_at)}")
    if cooldown > 0:
        lines.append(f"次の編集まで: あと {cooldown} 秒（レート制限を守るため）")
    if counter.auto_disabled:
        lines.append("⚠️ 連続失敗のため自動停止しました。原因を直してから `/counter toggle` で ON に戻してください。")
    if counter.last_error:
        lines.append(f"直近のエラー: {_safe_text(_clip(counter.last_error, 200))}")
    return "\n".join(lines)


def _list_embed(
    config: counters_service.CounterConfig,
    counters: list[counters_service.Counter],
    *,
    stats: dict[str, int | None],
    now: datetime | None = None,
) -> discord.Embed:
    """`/counter` `/counter list` の一覧 Embed。"""
    embed = info_embed("📊 統計カウンター", _config_line(config, len(counters)))
    if not counters:
        embed.description = (
            f"{_config_line(config, 0)}\n\nまだカウンターは登録されていません。"
            "`/counter add` で追加できます（例: `/counter add channel:#メンバー数 kind:members`）。"
        )
        embed.set_footer(text="チャンネル名は上書きされます・1 ギルド最大 5 個・最短 10 分間隔")
        return embed
    for counter in counters:
        preview_value = stats.get(counter.kind)
        if preview_value is None:
            preview_value = counter.last_value
        if counter.auto_disabled:
            state = "⚠️ 自動停止"
        elif counter.enabled:
            state = "🟢 ON"
        else:
            state = "⚪ OFF"
        name = f"{state} <#{counter.channel_id}>"
        value = _counter_summary(
            counter,
            preview_value=preview_value,
            cooldown=counters_service.edit_cooldown_remaining(counter, now=now),
        )
        field(embed, name, value, inline=False)
    embed.set_footer(text="チャンネル名は上書きされます・1 ギルド最大 5 個・最短 10 分間隔")
    return embed


class Counters(commands.Cog):
    """サーバーのメンバー数などをチャンネル名に自動表示する統計カウンター。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # ギルドごとの最終実行時刻（単調時計）。再起動後は最初のループで 1 回確認する。
        self._last_cycle: dict[int, float] = {}
        # ループとコマンド・Web からの同時更新を直列化する（ギルド単位）。
        self._locks: dict[int, asyncio.Lock] = {}
        # 直近の更新で集めた値（Web の現在値プレビュー用。毎回メンバーを数え直さない）。
        self._stats_cache: dict[int, dict[str, int | None]] = {}

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        if self.bot.is_ready() and not self.counter_loop.is_running():
            self.counter_loop.start()

    async def cog_unload(self) -> None:
        if self.counter_loop.is_running():
            self.counter_loop.cancel()
        self._last_cycle.clear()
        self._locks.clear()
        self._stats_cache.clear()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.counter_loop.is_running():
            self.counter_loop.start()

    def _lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[guild_id] = lock
        return lock

    def _guild_due(self, config: counters_service.CounterConfig, *, now: float) -> bool:
        """そのギルドを今回のループで確認する時刻か（更新間隔は最短 10 分）。"""
        last = self._last_cycle.get(config.guild_id)
        if last is None:
            return True
        return now - last >= max(counters_service.MIN_INTERVAL_SECONDS, config.interval_seconds)

    def web_stats(self, guild_id: int) -> dict[str, int | None] | None:
        """Web の現在値プレビュー用に、直近の更新で集めた値を返す（未確認のギルドは `None`）。"""
        cached = self._stats_cache.get(int(guild_id))
        return dict(cached) if cached is not None else None

    @staticmethod
    def _author_can_manage_channel(channel: Any, author: Any) -> bool:
        """実行者がそのチャンネルを管理できるか（チャンネル単位の上書きを含む）。"""
        if author is None:
            return False
        try:
            permissions = channel.permissions_for(author)
        except Exception:  # noqa: BLE001 - 権限を計算できないチャンネルは操作させない
            return False
        return bool(getattr(permissions, "manage_channels", False) or getattr(permissions, "administrator", False))

    # -- 定期更新ループ -------------------------------------------------------
    @tasks.loop(seconds=LOOP_SECONDS)
    async def counter_loop(self) -> None:
        try:
            configs = await counters_service.enabled_configs(self.bot.db)
        except Exception:
            logger.exception("統計カウンターの設定を読み込めませんでした")
            return
        active = {int(config.guild_id) for config in configs}
        for stale in [guild_id for guild_id in self._last_cycle if guild_id not in active]:
            self._last_cycle.pop(stale, None)
        now = time.monotonic()
        processed = 0
        for config in configs:
            if processed >= MAX_GUILDS_PER_CYCLE:
                break
            if not self._guild_due(config, now=now):
                continue
            self._last_cycle[config.guild_id] = now
            processed += 1
            try:
                results = await self.update_guild(config.guild_id)
            except Exception:
                logger.exception("統計カウンターの更新に失敗しました guild=%s", config.guild_id)
                continue
            failed = [result for result in results if result.status == "failed"]
            if failed:
                logger.warning(
                    "統計カウンターの更新で失敗がありました guild=%s failed=%s",
                    config.guild_id,
                    len(failed),
                )

    @counter_loop.before_loop
    async def before_counter_loop(self) -> None:
        await self.bot.wait_until_ready()

    # -- チャンネル・値の取得 -------------------------------------------------
    def web_channel_problem(self, guild: Any, channel: Any) -> str | None:
        """Web から追加する前に、カウンターに使えるチャンネルかを確かめる（コマンドと同じ条件）。"""
        problem = counters_service.channel_type_problem(str(getattr(channel, "type", "")))
        if problem is not None:
            return problem
        if not _can_manage_channel(channel, getattr(guild, "me", None)):
            return "Bot にそのチャンネルの「チャンネルの管理」権限がありません。"
        return None

    def _channel_problem(self, guild: Any, channel: Any) -> str | None:
        return self.web_channel_problem(guild, channel)

    async def _guild_stats(self, guild: Any, *, need_online: bool) -> dict[str, int | None]:
        """ギルドの現在の値を集める（メンバー数・Bot 数・オンライン数など）。"""
        members = getattr(guild, "members", None) or []
        member_count = getattr(guild, "member_count", None)
        if member_count is None:
            member_count = len(members)
        total = max(0, int(member_count))
        bots = sum(1 for member in members if getattr(member, "bot", False))
        online = getattr(guild, "approximate_presence_count", None)
        if need_online and not (isinstance(online, int) and not isinstance(online, bool)):
            try:
                fetched = await self.bot.fetch_guild(int(guild.id), with_counts=True)
                online = getattr(fetched, "approximate_presence_count", None)
            except (discord.NotFound, discord.Forbidden):
                online = None
            except discord.HTTPException:
                logger.warning(
                    "統計カウンターのオンライン数を取得できませんでした guild=%s", getattr(guild, "id", None)
                )
                online = None
            except Exception:
                logger.exception("統計カウンターのオンライン数取得で想定外の失敗 guild=%s", getattr(guild, "id", None))
                online = None
        boosts = getattr(guild, "premium_subscription_count", None)
        channels = getattr(guild, "channels", None) or []
        roles = getattr(guild, "roles", None) or []
        return {
            "members": total,
            "humans": max(0, total - bots),
            "bots": bots,
            "online": online if isinstance(online, int) and not isinstance(online, bool) else None,
            "boosts": boosts if isinstance(boosts, int) and not isinstance(boosts, bool) else 0,
            "channels": len(channels),
            "roles": len(roles),
        }

    # -- 更新本体 -------------------------------------------------------------
    async def update_guild(
        self,
        guild_id: int,
        *,
        channel_id: int | None = None,
        manual: bool = False,
    ) -> list[UpdateResult]:
        """ギルドの有効なカウンターを確認し、値が変わったものだけチャンネル名を更新する。"""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            logger.warning("統計カウンターの対象ギルドが見つかりません guild=%s", guild_id)
            return []
        async with self._lock(guild_id):
            config = await counters_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                self._stats_cache.pop(int(guild_id), None)
                return []
            counters = await counters_service.list_counters(self.bot.db, guild_id)
            targets = [
                counter
                for counter in counters
                if counter.enabled and (channel_id is None or counter.channel_id == channel_id)
            ]
            if not targets:
                return []
            need_online = any(counter.kind == "online" for counter in targets)
            stats = await self._guild_stats(guild, need_online=need_online)
            self._stats_cache[int(guild_id)] = dict(stats)
            now_dt = datetime.now(UTC)
            now_iso = now_dt.isoformat()
            results: list[UpdateResult] = []
            for counter in targets:
                try:
                    result = await self._update_counter(guild, counter, stats, now_dt=now_dt, now_iso=now_iso)
                except Exception:
                    # 1 件の想定外の失敗で、同じギルドの他のカウンターを止めない。
                    logger.exception(
                        "統計カウンターの更新で想定外の失敗 guild=%s channel=%s",
                        guild_id,
                        counter.channel_id,
                    )
                    result = UpdateResult(
                        channel_id=counter.channel_id,
                        kind=counter.kind,
                        status="failed",
                        detail="想定外のエラーが発生しました。次の更新で再試行します。",
                    )
                results.append(result)
            # 1 チャンネルだけの手動更新では、ギルド全体の定期確認の時刻を進めない。
            if channel_id is None:
                self._last_cycle[guild_id] = time.monotonic()
            if manual:
                logger.info(
                    "統計カウンターを手動更新しました guild=%s results=%s",
                    guild_id,
                    [(item.channel_id, item.status) for item in results],
                )
            return results

    async def _update_counter(
        self,
        guild: Any,
        counter: counters_service.Counter,
        stats: dict[str, int | None],
        *,
        now_dt: datetime,
        now_iso: str,
    ) -> UpdateResult:
        channel = guild.get_channel(counter.channel_id) if hasattr(guild, "get_channel") else None
        if channel is None:
            return await self._fail(
                guild, counter, "チャンネルが見つかりません（削除された可能性があります）。", at=now_iso
            )
        problem = self._channel_problem(guild, channel)
        if problem is not None:
            return await self._fail(guild, counter, problem, at=now_iso)
        value = stats.get(counter.kind)
        if value is None:
            message = counters_service.KIND_UNAVAILABLE_MESSAGES.get(
                counter.kind, counters_service.DEFAULT_UNAVAILABLE_MESSAGE
            )
            return await self._fail(guild, counter, message, at=now_iso)
        try:
            new_name = counters_service.render_name(counter.template, int(value))
        except ValueError as error:
            return await self._fail(guild, counter, str(error), at=now_iso)
        current_name = str(getattr(channel, "name", "") or "")
        # テキスト・お知らせ・フォーラムは Discord が名前を正規化（小文字・空白→ハイフン等）して
        # 保存するため、描画した名前と一致しないことがある。値が前回と同じで、今の名前が
        # 「描画した名前」か「前回 Bot が編集して Discord が返した名前」なら変更なしとみなす。
        same_value = counter.last_value == int(value)
        name_matches_last = counter.last_name is not None and current_name == counter.last_name
        if current_name == new_name or (same_value and name_matches_last):
            kept_name = current_name or new_name
            await counters_service.mark_checked(self.bot.db, counter.id, value=int(value), name=kept_name, at=now_iso)
            return UpdateResult(
                channel_id=counter.channel_id,
                kind=counter.kind,
                status="unchanged",
                value=int(value),
                name=kept_name,
            )
        remaining = counters_service.edit_cooldown_remaining(counter, now=now_dt)
        if remaining > 0:
            # 前回の編集から 10 分経っていない。値の確認だけ記録して次の回に回す。
            await counters_service.mark_observed(self.bot.db, counter.id, at=now_iso)
            return UpdateResult(
                channel_id=counter.channel_id,
                kind=counter.kind,
                status="rate_limited",
                detail=f"前回の編集から 10 分経っていないため見送りました（あと {remaining} 秒）。",
                value=int(value),
                name=new_name,
            )
        try:
            edited = await channel.edit(name=new_name, reason="統計カウンターによる自動更新")
        except discord.Forbidden:
            return await self._fail(
                guild,
                counter,
                "Bot にそのチャンネルの「チャンネルの管理」権限がありません。",
                at=now_iso,
                edit_attempted=True,
            )
        except discord.NotFound:
            return await self._fail(
                guild,
                counter,
                "チャンネルが見つかりません（削除された可能性があります）。",
                at=now_iso,
                edit_attempted=True,
            )
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            if status == 429:
                message = "Discord のレート制限（HTTP 429）に達しました。次の回に回します。"
            else:
                message = f"Discord への更新に失敗しました（HTTP {status if status is not None else '不明'}）。"
            return await self._fail(guild, counter, message, at=now_iso, edit_attempted=True)
        # Discord が保存した実際の名前（正規化後の名前）を記録し、次回の比較に使う。
        actual_name = str(getattr(edited, "name", None) or new_name)
        await counters_service.mark_edited(self.bot.db, counter.id, value=int(value), name=actual_name, at=now_iso)
        return UpdateResult(
            channel_id=counter.channel_id,
            kind=counter.kind,
            status="edited",
            value=int(value),
            name=actual_name,
        )

    async def _fail(
        self,
        guild: Any,
        counter: counters_service.Counter,
        reason: str,
        *,
        at: str,
        edit_attempted: bool = False,
    ) -> UpdateResult:
        """失敗を記録し、自動停止が必要なら詳細監査ログにも残す。"""
        updated, newly_disabled = await counters_service.mark_failure(
            self.bot.db,
            counter.id,
            error=reason,
            at=at,
            edit_attempted=edit_attempted,
        )
        logger.warning(
            "統計カウンターの更新に失敗しました guild=%s channel=%s kind=%s: %s",
            getattr(guild, "id", None),
            counter.channel_id,
            counter.kind,
            reason,
        )
        failures = updated.failure_count if updated is not None else counter.failure_count + 1
        if newly_disabled or failures == 1:
            summary = (
                f"統計カウンターを自動停止: <#{counter.channel_id}>（{reason}）"
                if newly_disabled
                else f"統計カウンターの更新に失敗: <#{counter.channel_id}>"
            )
            await self.record_event(
                int(guild.id),
                event_type="counter_error",
                actor_id=None,
                actor_name="統計カウンター",
                target_id=counter.channel_id,
                detail={
                    "summary": summary,
                    "error": _clip(reason, counters_service.MAX_ERROR_LENGTH),
                    "notice": (f"連続失敗 {failures} 回（{counters_service.MAX_CONSECUTIVE_FAILURES} 回で自動停止）"),
                },
            )
        return UpdateResult(
            channel_id=counter.channel_id,
            kind=counter.kind,
            status="failed",
            detail=reason,
            auto_disabled=newly_disabled,
        )

    # -- 監査ログ -------------------------------------------------------------
    async def record_event(
        self,
        guild_id: int,
        *,
        event_type: str,
        actor_id: int | None,
        actor_name: str | None,
        target_id: int | None = None,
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
                    detail=detail or {},
                ),
            )
        except Exception:
            logger.exception("統計カウンターの監査記録に失敗しました guild=%s", guild_id)

    # -- 返信ヘルパー ---------------------------------------------------------
    async def _defer(self, ctx: commands.Context) -> None:
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("統計カウンターの返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # -- コマンド -------------------------------------------------------------
    @hybrid_group(
        name="counter",
        description="サーバーの統計カウンター（チャンネル名の自動更新）を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def counter_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_list(ctx)

    async def _show_list(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        config = await counters_service.get_config(self.bot.db, ctx.guild.id)
        counters = await counters_service.list_counters(self.bot.db, ctx.guild.id)
        stats = await self._guild_stats(ctx.guild, need_online=any(c.kind == "online" and c.enabled for c in counters))
        embed = _list_embed(config, counters, stats=stats)
        await self._reply(ctx, embed)

    @group_command(counter_group, name="list", description="登録済みの統計カウンターと現在の状態を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def list_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_list(ctx)

    @group_command(
        counter_group,
        name="add",
        description="チャンネル名にメンバー数などを表示するカウンターを追加します。",
    )
    @app_commands.describe(
        channel="カウンターを表示するチャンネル（ボイスチャンネル推奨。このチャンネルの名前は上書きされます）",
        kind="数える種類（members / humans / bots / online / boosts / channels / roles）",
        template="チャンネル名のテンプレート（省略時は種類ごとの既定。`{count}` が必要）",
    )
    @app_commands.choices(kind=KIND_CHOICES)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True, manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def add_command(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel,
        kind: str,
        template: str | None = None,
    ) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        if not self._author_can_manage_channel(channel, getattr(ctx, "author", None)):
            await self._reply(
                ctx, error_embed("追加できません", "そのチャンネルの「チャンネルの管理」権限がありません。")
            )
            return
        problem = self._channel_problem(ctx.guild, channel)
        if problem is not None:
            await self._reply(ctx, error_embed("追加できません", problem))
            return
        try:
            kind_value = counters_service.validate_kind(kind)
            chosen_template = template if template is not None and str(template).strip() else None
            counter = await counters_service.add_counter(
                self.bot.db,
                ctx.guild.id,
                channel.id,
                kind_value,
                chosen_template,
                actor_id=ctx.author.id,
            )
        except ValueError as error:
            await self._reply(ctx, error_embed("追加できません", str(error)))
            return
        await self.record_event(
            ctx.guild.id,
            event_type="counter_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=channel.id,
            detail={
                "summary": f"統計カウンターを追加: #{getattr(channel, 'name', channel.id)}",
                "channels": [f"<#{channel.id}>"],
                "changes": [
                    f"種類: {counters_service.kind_label(counter.kind)}",
                    f"テンプレート: {counter.template}",
                ],
                "notice": "チャンネル名は自動で上書きされます",
            },
        )
        config = await counters_service.get_config(self.bot.db, ctx.guild.id)
        lines = [
            f"チャンネル: <#{channel.id}>",
            f"種類: {counters_service.kind_label(counter.kind)}",
            f"テンプレート: {_safe_text(counter.template)}",
            "",
            "⚠️ **このチャンネルの名前はカウンターによって上書きされます**（元の名前に自動では戻りません）。",
            f"値が変わったときだけ、最短 {counters_service.MIN_INTERVAL_MINUTES} 分間隔で名前を更新します"
            "（Discord のレート制限を守るため）。",
        ]
        if not config.enabled:
            lines.append(
                "ギルド全体は OFF です。`/counter toggle state:on`（または Web ダッシュボード）で ON にすると更新が始まります。"
            )
            embed = warning_embed("📊 統計カウンターを追加しました（ギルドは OFF）", "\n".join(lines))
        else:
            embed = success_embed("📊 統計カウンターを追加しました", "\n".join(lines))
        await self._reply(ctx, embed)

    @group_command(
        counter_group,
        name="remove",
        description="登録済みの統計カウンターを削除します（チャンネル名はそのまま残ります）。",
    )
    @app_commands.describe(channel="削除するカウンターのチャンネル")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def remove_command(self, ctx: commands.Context, channel: discord.abc.GuildChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            removed = await counters_service.remove_counter(
                self.bot.db, ctx.guild.id, channel.id, actor_id=ctx.author.id
            )
        except ValueError as error:
            await self._reply(ctx, error_embed("削除できません", str(error)))
            return
        if not removed:
            await self._reply(
                ctx,
                warning_embed("見つかりません", "そのチャンネルのカウンターは登録されていません。"),
            )
            return
        await self.record_event(
            ctx.guild.id,
            event_type="counter_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=channel.id,
            detail={
                "summary": f"統計カウンターを削除: #{getattr(channel, 'name', channel.id)}",
                "channels": [f"<#{channel.id}>"],
                "changes": [f"削除: <#{channel.id}>"],
            },
        )
        await self._reply(
            ctx,
            success_embed(
                "📊 統計カウンターを削除しました",
                f"<#{channel.id}> の名前は自動で更新されなくなります（今のチャンネル名はそのまま残ります）。",
            ),
        )

    @group_command(
        counter_group,
        name="toggle",
        description="統計カウンターの ON/OFF を切り替えます（channel を指定するとそのカウンターだけ）。",
    )
    @app_commands.describe(
        state="on で ON、off で OFF（省略すると現在と逆）",
        channel="このチャンネルのカウンターだけを切り替える（省略するとギルド全体の ON/OFF）",
    )
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True, manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def toggle_command(
        self,
        ctx: commands.Context,
        state: str | None = None,
        channel: discord.abc.GuildChannel | None = None,
    ) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            wanted = parse_toggle_state(state)
        except ValueError as error:
            await self._reply(ctx, error_embed("切り替えできません", str(error)))
            return
        if channel is not None:
            await self._toggle_one(ctx, channel, wanted)
            return
        async with self._lock(ctx.guild.id):
            config = await counters_service.get_config(self.bot.db, ctx.guild.id)
            target = (not config.enabled) if wanted is None else wanted
            try:
                _, changes = await counters_service.save_config(
                    self.bot.db, ctx.guild.id, enabled=target, updated_by=ctx.author.id
                )
            except ValueError as error:
                await self._reply(ctx, error_embed("切り替えできません", str(error)))
                return
        if not changes:
            await self._reply(
                ctx,
                info_embed(
                    "変更はありません",
                    f"統計カウンターは **{'ON' if target else 'OFF'}** のままです。"
                    "状態を反転させるには `state` を省略して `/counter toggle` を実行してください。",
                ),
            )
            return
        await self.record_event(
            ctx.guild.id,
            event_type="counter_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={
                "summary": f"統計カウンターを {'ON' if target else 'OFF'} にした",
                "changes": [f"統計カウンター: {'OFF' if config.enabled else 'ON'} → {'ON' if target else 'OFF'}"],
            },
        )
        counters = await counters_service.list_counters(self.bot.db, ctx.guild.id)
        note = "" if counters else "\nまだカウンターがありません。`/counter add` で追加してください。"
        if target:
            # 次のループですぐ確認させる（前回の実行時刻を忘れる）。
            self._last_cycle.pop(ctx.guild.id, None)
            embed = success_embed(
                "📊 統計カウンターを ON にしました",
                f"OFF → ON\n最短 {counters_service.MIN_INTERVAL_MINUTES} 分間隔・値が変わったときだけ更新します。"
                f"{note}",
            )
        else:
            embed = success_embed("📊 統計カウンターを OFF にしました", f"ON → OFF{note}")
        await self._reply(ctx, embed)

    async def _toggle_one(self, ctx: commands.Context, channel: discord.abc.GuildChannel, wanted: bool | None) -> None:
        if ctx.guild is None:
            return
        if not self._author_can_manage_channel(channel, getattr(ctx, "author", None)):
            await self._reply(
                ctx, error_embed("切り替えできません", "そのチャンネルの「チャンネルの管理」権限がありません。")
            )
            return
        async with self._lock(ctx.guild.id):
            current = await counters_service.get_counter(self.bot.db, ctx.guild.id, channel.id)
            if current is None:
                await self._reply(
                    ctx, error_embed("切り替えできません", "そのチャンネルのカウンターは登録されていません。")
                )
                return
            target = (not current.enabled) if wanted is None else wanted
            try:
                _, changes = await counters_service.set_counter_enabled(
                    self.bot.db, ctx.guild.id, channel.id, target, actor_id=ctx.author.id
                )
            except ValueError as error:
                await self._reply(ctx, error_embed("切り替えできません", str(error)))
                return
        if not changes:
            await self._reply(
                ctx,
                info_embed(
                    "変更はありません",
                    f"<#{channel.id}> のカウンターは **{'ON' if target else 'OFF'}** のままです。",
                ),
            )
            return
        await self.record_event(
            ctx.guild.id,
            event_type="counter_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=channel.id,
            detail={
                "summary": (
                    f"統計カウンターを再開: #{getattr(channel, 'name', channel.id)}"
                    if target
                    else f"統計カウンターを停止: #{getattr(channel, 'name', channel.id)}"
                ),
                "channels": [f"<#{channel.id}>"],
                "changes": [f"カウンター: {'OFF' if current.enabled else 'ON'} → {'ON' if target else 'OFF'}"],
            },
        )
        if target:
            self._last_cycle.pop(ctx.guild.id, None)
            embed = success_embed(
                "📊 カウンターを ON に戻しました",
                f"<#{channel.id}>: OFF → ON\n失敗回数をリセットしたので、次の更新から再開します。",
            )
        else:
            embed = warning_embed(
                "📊 カウンターを OFF にしました",
                f"<#{channel.id}>: ON → OFF\n次回からこのチャンネル名は更新しません（今の名前はそのまま残ります）。",
            )
        await self._reply(ctx, embed)

    @group_command(
        counter_group,
        name="update",
        description="登録済みの統計カウンターを今すぐ確認・更新します（レート制限は守ります）。",
    )
    @app_commands.describe(channel="このチャンネルのカウンターだけ更新する（省略すると登録済みすべて）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True, manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def update_command(self, ctx: commands.Context, channel: discord.abc.GuildChannel | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        if channel is not None and not self._author_can_manage_channel(channel, getattr(ctx, "author", None)):
            await self._reply(
                ctx, error_embed("更新できません", "そのチャンネルの「チャンネルの管理」権限がありません。")
            )
            return
        config = await counters_service.get_config(self.bot.db, ctx.guild.id)
        if not config.enabled:
            await self._reply(
                ctx,
                warning_embed(
                    "統計カウンターは OFF です",
                    "`/counter toggle state:on` で ON にしてから実行してください。",
                ),
            )
            return
        results = await self.update_guild(
            ctx.guild.id, channel_id=channel.id if channel is not None else None, manual=True
        )
        if not results:
            if channel is not None:
                message = "そのチャンネルの有効なカウンターは登録されていません。"
            else:
                message = "有効なカウンターが登録されていません。`/counter add` で追加できます。"
            await self._reply(ctx, info_embed("更新対象がありません", message))
            return
        lines = [_result_line(result) for result in results[:MAX_RESULT_LINES]]
        if len(results) > MAX_RESULT_LINES:
            lines.append(f"…ほか {len(results) - MAX_RESULT_LINES} 件")
        body = "\n".join(lines)
        if any(result.status == "edited" for result in results):
            embed = success_embed("📊 統計カウンターを更新しました", body)
        elif any(result.status == "failed" for result in results):
            embed = warning_embed("📊 統計カウンターの更新（一部失敗）", body)
        else:
            embed = info_embed("📊 統計カウンターの確認結果", body)
        await self._reply(ctx, embed)


def _result_line(result: UpdateResult) -> str:
    head = f"{STATUS_LABELS.get(result.status, result.status)} <#{result.channel_id}>"
    if result.name and result.status in {"edited", "unchanged"}:
        head += f" → `{_safe_text(result.name)}`"
    if result.detail:
        head += f"（{_safe_text(result.detail)}）"
    if result.auto_disabled:
        head += " ※連続失敗のため自動停止しました"
    return head


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Counters(bot))
