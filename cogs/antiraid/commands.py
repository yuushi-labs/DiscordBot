"""`/antibot`（不正 Bot・外部 Webhook 監視の設定）と `/antiraid status` のコマンド。"""

from __future__ import annotations

import logging
from typing import Any

from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    error_embed,
    field,
    hybrid_command,
    hybrid_group,
    info_embed,
    member_has_permission,
    moderator_only,
    personal_reply,
    success_embed,
)
from services import detections, lockdown, slowmode
from services.guild_settings import get_settings, update_id_list, update_settings

from .base import AntiRaidBase
from .constants import _ANTIBOT_LIST_LABELS, _ANTIBOT_TOGGLE_LABELS, _ANTIBOT_USAGE
from .embeds import _antibot_status_embed, _format_detected_at
from .helpers import _parse_snowflake
from .panic import _incident_labels

logger = logging.getLogger(__name__)


class CommandsMixin(AntiRaidBase):
    """`/antibot` と `/antiraid` のハイブリッドコマンド。"""

    # -- /antibot -----------------------------------------------------------
    @hybrid_command(
        name="antibot",
        description="不正な Bot 追加・外部 Bot/Webhook の監視設定を表示し、切り替えます。",
    )
    @app_commands.describe(
        action="操作: status / on / off / webhook_on / webhook_off / autodelete_on / autodelete_off / allowbot など",
        value="対象（Bot ID・Webhook ID・#チャンネル）",
    )
    @commands.guild_only()
    @moderator_only()
    async def antibot(self, ctx: commands.Context, action: str | None = None, value: str | None = None) -> None:
        """許可外の Bot 追加と外部 Bot・Webhook の投稿監視を設定する（変更は管理者だけ）。"""
        assert ctx.guild is not None
        settings = await get_settings(self.bot.db, ctx.guild.id)
        mode = (action or "status").strip().lower()
        # 状態表示はモデレーター以上（`@moderator_only()`）。プライバシー設定を守るため
        # 公開の defer をせずにそのまま返信する（`personal_reply` が ephemeral を決める）。
        if mode == "status":
            await personal_reply(ctx, embed=_antibot_status_embed(settings))
            return
        if not member_has_permission(ctx.author, "administrator"):
            await ctx.send(
                embed=error_embed("権限がありません", "この設定の変更は管理者（Administrator）だけが行えます。")
            )
            return
        await ctx.defer()

        toggles = {
            "on": ("anti_bot_add_enabled", True),
            "off": ("anti_bot_add_enabled", False),
            "webhook_on": ("bot_webhook_guard_enabled", True),
            "webhook_off": ("bot_webhook_guard_enabled", False),
            "autodelete_on": ("webhook_auto_delete_enabled", True),
            "autodelete_off": ("webhook_auto_delete_enabled", False),
        }
        list_ops = {
            "allowbot": ("allowed_bot_ids", True),
            "unallowbot": ("allowed_bot_ids", False),
            "allowwebhook": ("allowed_webhook_ids", True),
            "unallowwebhook": ("allowed_webhook_ids", False),
            "exempt": ("bot_guard_exempt_channel_ids", True),
            "unexempt": ("bot_guard_exempt_channel_ids", False),
        }
        if mode in toggles:
            key, enabled = toggles[mode]
            updates: dict[str, Any] = {key: enabled}
            try:
                await update_settings(self.bot.db, ctx.guild.id, **updates)
            except ValueError as exc:
                await ctx.send(embed=error_embed("設定を保存できません", str(exc)))
                return
            await ctx.send(
                embed=success_embed(
                    "設定を変更しました",
                    f"`{_ANTIBOT_TOGGLE_LABELS[key]}` を **{'ON' if enabled else 'OFF'}** にしました。",
                )
            )
            return
        if mode in list_ops:
            key, add = list_ops[mode]
            target = _parse_snowflake(value)
            if target is None:
                await ctx.send(
                    embed=error_embed(
                        "使い方",
                        f"`/antibot {mode} <ID>` の形で指定してください（`#チャンネル` のメンションも可）。",
                    )
                )
                return
            try:
                _settings, changed = await update_id_list(
                    self.bot.db,
                    ctx.guild.id,
                    field=key,
                    target_id=target,
                    add=add,
                )
            except ValueError as exc:
                await ctx.send(embed=error_embed("設定を保存できません", str(exc)))
                return
            if not changed:
                await ctx.send(embed=info_embed("変更はありません", "すでに同じ状態です。"))
                return
            label = _ANTIBOT_LIST_LABELS[key]
            target_text = f"<#{target}>（`{target}`）" if key == "bot_guard_exempt_channel_ids" else f"`{target}`"
            message = (
                f"`{label}` に {target_text} を追加しました。"
                if add
                else f"`{label}` から {target_text} を削除しました。"
            )
            await ctx.send(embed=success_embed("設定を変更しました", message))
            return
        await ctx.send(embed=error_embed("使い方", _ANTIBOT_USAGE))

    # -- /antiraid status ---------------------------------------------------
    @hybrid_group(name="antiraid", description="荒らし対策の状態を確認します。", invoke_without_command=True)
    @commands.guild_only()
    @moderator_only()
    async def antiraid(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        if ctx.invoked_subcommand is None:
            await personal_reply(
                ctx, embed=info_embed("荒らし対策", "`.!antiraid status` で設定と最近の検知を表示します。")
            )

    @antiraid.command(name="status", description="荒らし対策の設定と最近の検知を表示します。")
    @commands.guild_only()
    @moderator_only()
    async def status(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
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
        if settings.panic_incident_actions_enabled:
            incident_state = f"ON（{settings.panic_incident_actions_hours}時間）"
        else:
            incident_state = "OFF"
        if active is not None and active.incident_actions.pending:
            incident_state += f"・未解除: {_incident_labels(active.incident_actions.pending)}"
        field(embed, "パニック時の追加アクション", incident_state, inline=True)
        field(embed, "不正なBot追加", "ON" if settings.anti_bot_add_enabled else "OFF", inline=True)
        field(embed, "外部Bot/Webhook", "ON" if settings.bot_webhook_guard_enabled else "OFF", inline=True)
        guards = await slowmode.active_guards(self.bot.db, ctx.guild.id)
        if guards:
            channels = "、".join(f"<#{guard.channel_id}>（元 {guard.original_delay} 秒）" for guard in guards[:5])
            field(embed, "一時スローモード", channels, inline=False)
        else:
            field(embed, "一時スローモード", "なし", inline=False)
        if recent:
            lines = [
                f"• {_format_detected_at(item.created_at)} <@{item.user_id}> `{item.rule}` → `{item.action}`"
                for item in recent
            ]
            field(embed, "最近の検知", "\n".join(lines), inline=False)
        else:
            field(embed, "最近の検知", "なし", inline=False)
        await personal_reply(ctx, embed=embed)
