"""`/antibot`（不正 Bot・外部 Webhook 監視の設定）と `/antiraid status` のコマンド。"""

from __future__ import annotations

import logging
from typing import Any

import discord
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
from services import antinuke, detections, lockdown, slowmode, tuning
from services import logging as audit_service
from services.guild_settings import GuildSettings, get_settings, update_id_list, update_settings

from .base import AntiRaidBase
from .constants import _ANTIBOT_LIST_LABELS, _ANTIBOT_TOGGLE_LABELS, _ANTIBOT_USAGE
from .embeds import _antibot_status_embed, _format_detected_at
from .helpers import _parse_snowflake
from .panic import _incident_labels

logger = logging.getLogger(__name__)

# Anti-Nuke 追加トリガーの設定変更を詳細監査ログに残すときのイベント種別（Web と同じ）。
_ANTINUKE_SETTINGS_AUDIT_EVENT = "antiraid_antinuke_settings"
_ANTINUKE_TOGGLE_LABELS = {
    "antinuke_extra_detection_enabled": "追加トリガーの検知",
    "antinuke_extra_punish_enabled": "追加トリガーの自動処罰",
}
_ANTINUKE_USAGE = "`.!antinuke status` / `detect_on` / `detect_off` / `punish_on` / `punish_off`"


def _antinuke_status_embed(settings: GuildSettings) -> Any:
    """`/antinuke status` の Embed（追加トリガーの設定としきい値）。"""
    embed = info_embed(
        "Anti-Nuke（追加トリガー）",
        "既定は「検知＋アラート通知のみ」です。自動処罰（危険ロール剥奪＋タイムアウト）は"
        "管理者が opt-in し、お試し監視（ドライラン）が OFF のときだけ行います。",
    )
    field(embed, "追加トリガーの検知", "ON" if settings.antinuke_extra_detection_enabled else "OFF", inline=True)
    punish = "ON" if settings.antinuke_extra_punish_enabled else "OFF"
    if settings.antinuke_extra_punish_enabled and settings.dry_run:
        punish += "（ドライラン中は実行されません）"
    field(embed, "追加トリガーの自動処罰", punish, inline=True)
    field(embed, "お試し監視（ドライラン）", "ON" if settings.dry_run else "OFF", inline=True)
    lines = [
        f"• {antinuke.describe_action(action)}（`{action}`）: {threshold} 回 / {tuning.ANTINUKE_WINDOW_SECONDS} 秒"
        for action, threshold in antinuke.EXTRA_THRESHOLDS.items()
    ]
    field(embed, "対象トリガーとしきい値", "\n".join(lines), inline=False)
    field(
        embed,
        "対象外（誤爆防止）",
        "サーバー所有者・Bot 自身・除外ロール・正規の管理者（`administrator`・管理者/Mod ロール）。"
        "`manage_guild` だけの実行者は検知しますが自動処罰の対象にしません",
        inline=False,
    )
    return embed


async def _record_antinuke_settings_audit(
    db: Any,
    guild_id: int,
    *,
    actor_id: int | None,
    actor_name: str | None,
    changes: list[str],
) -> None:
    """Anti-Nuke 追加トリガーの設定変更を詳細監査ログに残す（詳細監査ログが ON のときだけ）。"""
    try:
        config = await audit_service.get_config(db, guild_id)
        if not config.enabled:
            return
        await audit_service.record_event(
            db,
            config,
            audit_service.LogEvent(
                event_type=_ANTINUKE_SETTINGS_AUDIT_EVENT,
                actor_id=actor_id,
                actor_name=actor_name,
                detail={"changes": changes, "summary": "Anti-Nuke 追加トリガーの設定変更"},
            ),
        )
    except Exception:  # noqa: BLE001 - 監査記録の失敗で保存結果を変えない
        logger.exception("Anti-Nuke の設定変更を監査ログに記録できませんでした guild=%s", guild_id)


class CommandsMixin(AntiRaidBase):
    """`/antibot` と `/antiraid` のハイブリッドコマンド。"""

    # -- 返信ヘルパー（管理向け設定コマンド） ---------------------------------
    async def _defer_admin(self, ctx: commands.Context) -> None:
        """管理向け設定コマンドの保留（`ephemeral=True`。チャンネルに流さず実行者だけに見せる）。"""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply_admin(self, ctx: commands.Context, embed: discord.Embed) -> None:
        """管理向け設定コマンドの返信（スラッシュでは実行者だけに表示する）。

        interaction が期限切れになると `ctx.send()` は通常の公開送信へ落ちるため、
        スラッシュでは followup を直接使い、送れないときは何も投稿しない。
        """
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("荒らし対策設定の返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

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
        # ここから先は管理者の設定変更。チャンネルに流さず実行者だけに見せる。
        await self._defer_admin(ctx)
        if not member_has_permission(ctx.author, "administrator"):
            await self._reply_admin(
                ctx,
                error_embed("権限がありません", "この設定の変更は管理者（Administrator）だけが行えます。"),
            )
            return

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
                await self._reply_admin(ctx, embed=error_embed("設定を保存できません", str(exc)))
                return
            await self._reply_admin(
                ctx,
                embed=success_embed(
                    "設定を変更しました",
                    f"`{_ANTIBOT_TOGGLE_LABELS[key]}` を **{'ON' if enabled else 'OFF'}** にしました。",
                ),
            )
            return
        if mode in list_ops:
            key, add = list_ops[mode]
            target = _parse_snowflake(value)
            if target is None:
                await self._reply_admin(
                    ctx,
                    embed=error_embed(
                        "使い方",
                        f"`/antibot {mode} <ID>` の形で指定してください（`#チャンネル` のメンションも可）。",
                    ),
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
                await self._reply_admin(ctx, embed=error_embed("設定を保存できません", str(exc)))
                return
            if not changed:
                await self._reply_admin(ctx, embed=info_embed("変更はありません", "すでに同じ状態です。"))
                return
            label = _ANTIBOT_LIST_LABELS[key]
            target_text = f"<#{target}>（`{target}`）" if key == "bot_guard_exempt_channel_ids" else f"`{target}`"
            message = (
                f"`{label}` に {target_text} を追加しました。"
                if add
                else f"`{label}` から {target_text} を削除しました。"
            )
            await self._reply_admin(ctx, embed=success_embed("設定を変更しました", message))
            return
        await self._reply_admin(ctx, embed=error_embed("使い方", _ANTIBOT_USAGE))

    # -- /antinuke -----------------------------------------------------------
    @hybrid_command(
        name="antinuke",
        description="Anti-Nuke の追加トリガー（Webhook・Prune・ロール権限変更・招待削除・サーバー設定変更）の設定と状態を表示・変更します。",
    )
    @app_commands.describe(
        action="操作: status（状態表示）/ detect_on / detect_off / punish_on / punish_off",
    )
    @commands.guild_only()
    @moderator_only()
    async def antinuke_command(self, ctx: commands.Context, action: str | None = None) -> None:
        """追加トリガーの状態表示（モデレーター以上）と、検知・自動処罰の切替（管理者のみ）。"""
        assert ctx.guild is not None
        settings = await get_settings(self.bot.db, ctx.guild.id)
        mode = (action or "status").strip().lower()
        if mode == "status":
            await personal_reply(ctx, embed=_antinuke_status_embed(settings))
            return
        # ここから先は管理者の設定変更。チャンネルに流さず実行者だけに見せる。
        await self._defer_admin(ctx)
        toggles = {
            "detect_on": ("antinuke_extra_detection_enabled", True),
            "detect_off": ("antinuke_extra_detection_enabled", False),
            "punish_on": ("antinuke_extra_punish_enabled", True),
            "punish_off": ("antinuke_extra_punish_enabled", False),
        }
        if mode not in toggles:
            await self._reply_admin(ctx, error_embed("使い方", _ANTINUKE_USAGE))
            return
        if not member_has_permission(ctx.author, "administrator"):
            await self._reply_admin(
                ctx,
                error_embed("権限がありません", "この設定の変更は管理者（Administrator）だけが行えます。"),
            )
            return
        key, enabled = toggles[mode]
        before_value = bool(getattr(settings, key))
        try:
            if key == "antinuke_extra_detection_enabled":
                await update_settings(self.bot.db, ctx.guild.id, antinuke_extra_detection_enabled=enabled)
            else:
                await update_settings(self.bot.db, ctx.guild.id, antinuke_extra_punish_enabled=enabled)
        except ValueError as exc:
            await self._reply_admin(ctx, embed=error_embed("設定を保存できません", str(exc)))
            return
        await _record_antinuke_settings_audit(
            self.bot.db,
            ctx.guild.id,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            changes=[
                f"{_ANTINUKE_TOGGLE_LABELS[key]}: {'ON' if before_value else 'OFF'} → {'ON' if enabled else 'OFF'}"
            ],
        )
        lines = [f"`{_ANTINUKE_TOGGLE_LABELS[key]}` を **{'ON' if enabled else 'OFF'}** にしました。"]
        if key == "antinuke_extra_punish_enabled" and enabled:
            lines.append(
                "お試し監視（ドライラン）が OFF のときだけ、危険ロールの剥奪とタイムアウトを実行します。"
                "正規の管理者（`administrator` / `manage_guild`・管理者/Mod ロール）・除外ロール・オーナー・Bot 自身は対象外です。"
            )
        if key == "antinuke_extra_detection_enabled" and not enabled:
            lines.append("検知が OFF のあいだは、追加トリガーの自動処罰も動きません。")
        await self._reply_admin(ctx, embed=success_embed("設定を変更しました", "\n".join(lines)))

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
        extra_state = "検知 " + ("ON" if settings.antinuke_extra_detection_enabled else "OFF")
        extra_state += "・自動処罰 " + ("ON" if settings.antinuke_extra_punish_enabled else "OFF")
        field(embed, "Anti-Nuke 追加トリガー", extra_state, inline=False)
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
