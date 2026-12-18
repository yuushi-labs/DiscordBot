"""定期自動保存の設定コマンド（`/backup auto ...`）と、その読み書きの直列化。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    ephemeral_public_enabled,
    error_embed,
    field,
    info_embed,
    parse_toggle_state,
    personal_reply,
    success_embed,
    toggle_state_choices,
)
from services import backup as backup_service

from .audit import audit_event
from .base import BackupMixinBase
from .commands_snapshot import SnapshotCommandsMixin
from .formatting import _created_by, _format_time, _remaining_slots, _safe_text

logger = logging.getLogger(__name__)


class AutoCommandsMixin(BackupMixinBase):
    """定期自動保存の設定コマンドと、その読み書きの直列化。"""

    def _auto_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._auto_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._auto_locks[guild_id] = lock
        return lock

    # -- 定期自動保存 ---------------------------------------------------------
    @SnapshotCommandsMixin.backup_group.group(
        name="auto",
        description="定期自動保存の設定を表示・変更します（既定 OFF・最小6時間）。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_group(self, ctx: commands.Context) -> None:
        if ctx.subcommand_passed:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "サブコマンドが正しくありません",
                    f"`{_safe_text(ctx.subcommand_passed)}` は見つかりません。"
                    "`toggle`・`interval`・`status` のいずれかを指定してください。"
                    "（スラッシュは `/backup auto toggle` など）",
                ),
            )
            return
        await self._show_auto(ctx)

    @auto_group.command(name="status", description="定期自動保存の設定と状態を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_status(self, ctx: commands.Context) -> None:
        await self._show_auto(ctx)

    async def _show_auto(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            return
        config = await backup_service.get_config(self.bot.db, guild.id)
        manual, auto = await backup_service.slot_counts(self.bot.db, guild.id)
        embed = info_embed(
            "🕒 定期自動保存の設定",
            "ON にしたギルドだけ、一定間隔で構成バックアップを自動保存します（変更が無ければ保存しません）。",
        )
        field(embed, "状態", "✅ ON" if config.auto_enabled else "⏸️ OFF（既定）")
        field(embed, "間隔", f"{config.interval_hours} 時間")
        field(embed, "次回の予定", _format_time(config.next_due_at()))
        field(embed, "前回の自動保存", _format_time(config.last_auto_at))
        if config.last_skip_reason:
            reason = {
                backup_service.SKIP_UNCHANGED: "前回から変更なし",
                backup_service.SKIP_MANUAL_FULL: "手動のバックアップで満杯",
                backup_service.SKIP_TOO_LARGE: "サイズ上限超過",
            }.get(config.last_skip_reason, config.last_skip_reason)
            field(embed, "前回の見送り", f"{_format_time(config.last_skip_at)}（{reason}）")
        field(embed, "枠", _remaining_slots(manual, auto))
        if config.updated_at:
            field(embed, "最終変更", f"{_format_time(config.updated_at)} / {_created_by(config.updated_by)}")
        field(
            embed,
            "設定",
            "`/backup auto toggle`（省略で反転）・`/backup auto toggle state:on|off`・`/backup auto interval <時間>`",
            inline=False,
        )
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)

    @auto_group.command(
        name="toggle",
        description="定期自動保存の ON/OFF を切り替えます（state を省略すると現在の逆へ切り替えます）。",
    )
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_toggle(self, ctx: commands.Context, state: str | None = None) -> None:
        if ctx.guild is None:
            return
        try:
            target = parse_toggle_state(state)
        except ValueError as exc:
            await personal_reply(ctx, embed=error_embed("切り替えできません", str(exc)))
            return
        # 設定の読み取り→保存で 3 秒を超えても「失敗」に見えないよう、先に応答を保留する。
        await self._defer(ctx)
        # 読み取りと反転先の決定をギルド単位のロックで直列化する（同時操作で変更を失わない）。
        # 応答（Discord への送信）はロックの外で行う（他のサーバーの設定変更を待たせない）。
        read_error = False
        async with self._auto_lock(ctx.guild.id):
            if target is None:
                try:
                    config = await backup_service.get_config(self.bot.db, ctx.guild.id)
                except Exception:
                    logger.exception("自動保存の設定を読めませんでした guild=%s", ctx.guild.id)
                    read_error = True
                else:
                    target = not config.auto_enabled
            result = None if read_error else await self._write_auto(ctx, auto_enabled=target)
        if read_error:
            await personal_reply(
                ctx, embed=error_embed("設定を変更できませんでした", "時間をおいて、もう一度やり直してください。")
            )
            return
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
        elif result is not None:
            await self._reply_auto(ctx, *result)

    @auto_group.command(
        name="on",
        description="定期自動保存を ON にします（互換用。スラッシュは /backup auto toggle state:on）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_on(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        # `auto_toggle` と同じギルド単位のロックで直列化する（反転の読み取りとすれ違わないように）。
        async with self._auto_lock(ctx.guild.id if ctx.guild else 0):
            result = await self._write_auto(ctx, auto_enabled=True)
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
        elif result is not None:
            await self._reply_auto(ctx, *result)

    @auto_group.command(
        name="off",
        description="定期自動保存を OFF にします（互換用。スラッシュは /backup auto toggle state:off）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_off(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        # `auto_toggle` と同じギルド単位のロックで直列化する（反転の読み取りとすれ違わないように）。
        async with self._auto_lock(ctx.guild.id if ctx.guild else 0):
            result = await self._write_auto(ctx, auto_enabled=False)
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
        elif result is not None:
            await self._reply_auto(ctx, *result)

    @auto_group.command(name="interval", description="定期自動保存の間隔（時間）を変更します。")
    @app_commands.describe(
        hours=f"間隔（時間）。{backup_service.MIN_INTERVAL_HOURS}〜{backup_service.MAX_INTERVAL_HOURS} の整数"
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_interval(self, ctx: commands.Context, hours: int) -> None:
        # ロック待ちを含めて 3 秒を超えても「失敗」に見えないよう、先に応答を保留する。
        await self._defer(ctx)
        await self._save_auto(ctx, interval_hours=hours)

    async def _defer(self, ctx: commands.Context) -> None:
        """スラッシュ実行は 3 秒ルールに間に合わせるため、DB の前に応答を保留する。"""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=await ephemeral_public_enabled(ctx))

    async def _write_auto(
        self,
        ctx: commands.Context,
        *,
        auto_enabled: bool | None = None,
        interval_hours: int | None = None,
    ) -> tuple[Any, dict[str, dict[str, Any]]] | str:
        """設定を保存して監査記録まで行う（応答はしない）。

        戻り値は（保存後の設定, 変わった項目）か、失敗理由の文字列。
        Discord への送信は呼び出し側がロックの外で行う。
        """
        guild = ctx.guild
        if guild is None:
            return "この操作はサーバー内でだけ実行できます。"
        try:
            config, changes = await backup_service.save_config(
                self.bot.db,
                guild.id,
                auto_enabled=auto_enabled,
                interval_hours=interval_hours,
                updated_by=ctx.author.id,
            )
        except ValueError as exc:
            return str(exc)
        except Exception:
            logger.exception("自動保存の設定を変更できませんでした guild=%s", guild.id)
            return "時間をおいて、もう一度やり直してください。"
        if changes:
            await audit_event(
                self.bot,
                guild,
                "backup_settings_update",
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                detail={"changes": [backup_service.describe_change(key, values) for key, values in changes.items()]},
            )
        return config, changes

    async def _reply_auto(
        self,
        ctx: commands.Context,
        config: Any,
        changes: dict[str, dict[str, Any]],
    ) -> None:
        if not changes:
            await personal_reply(
                ctx,
                embed=info_embed(
                    "変更はありません",
                    f"現在: {'ON' if config.auto_enabled else 'OFF'}・{config.interval_hours} 時間ごとです。"
                    "状態は `/backup auto status` で確認できます。",
                ),
            )
            return
        description = "\n".join(backup_service.describe_change(key, values) for key, values in changes.items())
        await personal_reply(
            ctx,
            embed=success_embed(
                "🕒 定期自動保存の設定を変更しました",
                f"{description}\n現在: {'ON' if config.auto_enabled else 'OFF'}・{config.interval_hours} 時間ごと",
            ),
        )

    async def _save_auto(
        self,
        ctx: commands.Context,
        *,
        auto_enabled: bool | None = None,
        interval_hours: int | None = None,
    ) -> None:
        """設定を保存して結果を返す（`/backup auto interval` などの共通処理）。"""
        if ctx.guild is None:
            return
        async with self._auto_lock(ctx.guild.id):
            result = await self._write_auto(ctx, auto_enabled=auto_enabled, interval_hours=interval_hours)
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
            return
        await self._reply_auto(ctx, *result)
