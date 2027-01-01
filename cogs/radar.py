"""サーバー防衛レーダー（`/radar`）— 自サーバー内シグナルの集約と確信度バンド設定 UI。

新規参加者を `services/defense_radar.py` で採点し、確信度バンド（低 / 中 / 高）ごとに
決めた動作（記録のみ / 要確認キュー / 追加の認証 / 隔離 / タイムアウト）を行う。
第 1 弾の方針:

- **既定は無効（明示 opt-in）＋シャドウ運用**。シャドウ運用では記録・要確認キューの表示・
  フィードバック（「問題なし」/「正しかった」）だけを行い、自動処置はしない。
- **自動キック / 自動 BAN は無い**。キックや BAN が必要なら、キューを見た Mod が
  キューから手動で行う（この Cog はキック / BAN を実行しない）。
- 優先順位: `antiraid` ロックダウン ＞ `verify` ＞ 防衛レーダー ＞ 警告エスカレーション。
  上の機能が動いている間は証拠を追記するだけ（`services/defense_radar.py` の `action_plan()`）。
- 同じユーザー・同じ時間窓は 1 件のインシデントに集約する（サービス層の一意索引）。
- パネル・キューのボタンは `timeout=None` ＋固定 `custom_id` で `cog_load()` に登録し、
  対象のインシデントは `message_id` から DB で引く（`custom_id` に動的な値を埋めない）。
- 設定は Web ダッシュボード（`/guilds/<id>/radar`）と同じサービス・同じ DB を共有する。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeGuard

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    bot_client,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    member_is_moderator,
    parse_toggle_state,
    personal_reply,
    role_assign_problem,
    success_embed,
    warning_embed,
)
from services import defense_radar as radar
from services import defense_radar_network as radar_network
from services import guild_settings, lockdown, verify
from services.database import Database

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

PANEL_TITLE = "🛡️ サーバー防衛レーダー"
QUEUE_TITLE = "🛰️ 防衛レーダー — 要確認"
# キュー / インシデントの根拠を Embed に載せるときの行数（フィールドの上限 1024 文字に収める）。
MAX_EVIDENCE_LINES = 10
# 遅れて参加した人に「すでにタイムアウト中」と伝えるための許容（Discord の時刻の丸め）。
TIMEOUT_ACTIVE_SLACK = timedelta(seconds=5)


class RadarManagerOnly(commands.CheckFailure):
    """`/radar` の設定変更に必要な権限が無い。"""


def _manager_problem(interaction: discord.Interaction) -> str | None:
    """パネル・キューを操作してよいか（コマンドと同じ「サーバー管理」以上）。"""
    member = interaction.user
    if interaction.guild is None or not isinstance(member, discord.Member):
        return "この操作はサーバー内でのみ実行できます。"
    if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
        return None
    return "この操作には「サーバー管理」（`MANAGE_GUILD`）または管理者が必要です。"


def _is_text_channel(channel: object) -> TypeGuard[discord.TextChannel]:
    """キューを投稿できるテキストチャンネルか（テストで差し替えられるよう関数にする）。"""
    return isinstance(channel, discord.TextChannel)


def _format_timeout(member: discord.Member) -> bool:
    """すでにタイムアウト中か（`timed_out_until` が未来）。"""
    until = getattr(member, "timed_out_until", None)
    if until is None:
        return False
    return until > datetime.now(UTC) + TIMEOUT_ACTIVE_SLACK


def _target_problem(
    member: discord.Member,
    settings: radar.RadarSettings,
    base: guild_settings.GuildSettings,
) -> str | None:
    """自動処置をしてはいけない相手か（できれば理由を返す。fail-closed）。"""
    guild = member.guild
    if member.bot:
        return "Bot アカウントは対象にしません。"
    if member.id == guild.owner_id:
        return "サーバー所有者は対象にしません。"
    if member.guild_permissions.administrator:
        return "管理者権限を持つ人は対象にしません。"
    me = guild.me
    if me is None:
        return "Bot のメンバー情報を取得できないため、処置しません。"
    if member.top_role.position >= me.top_role.position:
        return "Bot と同じか上のロールを持つ人は対象にしません。"
    if member_is_moderator(member, base):
        return "管理者 / Mod ロールを持つ人は対象にしません。"
    if set(settings.exempt_role_ids) & {role.id for role in member.roles}:
        return "除外ロールを持つ人は対象にしません。"
    return None


def queue_embed(incident: radar.Incident, *, guild_name: str = "") -> discord.Embed:
    """要確認キュー / 通知の Embed（どのシグナルで何点かを必ず載せる）。"""
    description = f"<@{incident.user_id}> の参加を検知しました。"
    if guild_name:
        description = f"{guild_name}: {description}"
    embed = info_embed(f"{QUEUE_TITLE} #{incident.id}", description)
    field(embed, "スコア", f"**{incident.score} 点**（{incident.band_label}バンド）", inline=True)
    field(embed, "動作", incident.action_label, inline=True)
    field(embed, "状態", incident.status_label, inline=True)
    if incident.duration_seconds:
        field(embed, "継続時間", radar.format_duration(incident.duration_seconds), inline=True)
    field(embed, "シャドウ運用", "ON（自動処置なし）" if incident.shadow else "OFF", inline=True)
    lines = incident.signal_lines[:MAX_EVIDENCE_LINES]
    field(embed, "根拠（どのシグナルで何点か）", "\n".join(lines) if lines else "根拠はありません。", inline=False)
    field(
        embed,
        "操作",
        "「承認して処置」で対応、「問題なし」でフィードバック、「詳細根拠」で出典と有効期限を表示します。"
        "キック・BAN はこのパネルからは行いません（必要な場合は Discord から手動で行ってください）。",
        inline=False,
    )
    if incident.feedback_label:
        field(embed, "フィードバック", incident.feedback_label, inline=True)
    return embed


def incident_evidence_embed(incident: radar.Incident) -> discord.Embed:
    """インシデントの詳細根拠（出典・有効期限・生の事実）。"""
    embed = info_embed(f"🔎 インシデント #{incident.id} の根拠", f"<@{incident.user_id}>（{incident.score} 点）")
    field(embed, "バンド・動作", f"{incident.band_label} / {incident.action_label}", inline=True)
    field(embed, "状態", incident.status_label, inline=True)
    generated = "、".join(
        line for line in [str(item.get("detail") or "") for item in incident.signals if isinstance(item, dict)]
    )
    if generated:
        field(embed, "検知した内容", generated[:1024], inline=False)
    lines: list[str] = []
    for item in incident.signals:
        if not isinstance(item, dict):
            continue
        expires = str(item.get("expires_at") or "")
        lines.append(
            f"• {item.get('label', item.get('key', 'シグナル'))}: +{item.get('points', 0)}"
            f"（出典: {item.get('source') or 'レーダー'} / 有効期限: {expires[:19] or 'なし'}）"
        )
    field(embed, "出典と有効期限", "\n".join(lines[:MAX_EVIDENCE_LINES]) or "根拠はありません。", inline=False)
    facts = incident.facts_model
    field(
        embed,
        "採点に使った事実",
        f"アカウント年齢: {facts.account_age_hours if facts.account_age_hours is not None else '不明'}"
        f" / 直近 10 分の参加: {facts.joins_10m} 人"
        f" / 認証の失敗: {facts.verify_failures} 回"
        f" / 30 日の処分: {facts.prior_actions_30d} 件"
        f" / 90 日の処分: {facts.prior_actions_90d} 件",
        inline=False,
    )
    return embed


def panel_embed(
    settings: radar.RadarSettings,
    *,
    queue_count: int,
    preset_label: str | None = None,
) -> discord.Embed:
    """`/radar` パネルの Embed。"""
    embed = info_embed(
        PANEL_TITLE,
        "新規参加者のリスクシグナルを根拠付きで集め、確信度バンド（低 / 中 / 高）ごとの動作を決めます。\n"
        "**安全側の原則**: 導入直後はシャドウ運用（記録とキューのみ・自動処置なし）です。"
        "キック / BAN の自動処置はありません。",
    )
    field(embed, "レーダー", "ON" if settings.enabled else "OFF（記録のみ）", inline=True)
    field(embed, "シャドウ運用", "ON（自動処置なし）" if settings.shadow_mode else "OFF", inline=True)
    field(embed, "プリセット", preset_label or settings.preset_label, inline=True)
    field(
        embed,
        "ログ / キュー",
        f"<#{settings.log_channel_id}>" if settings.log_channel_id else "未設定（Web で設定）",
        inline=True,
    )
    field(embed, "猶予時間", radar.format_duration(settings.grace_seconds) or "0 秒", inline=True)
    field(embed, "要確認キュー", f"{queue_count} 件", inline=True)
    for band in settings.band_list:
        field(embed, f"{band.label}バンド", band.summary, inline=False)
    notify = "、".join(f"<@&{role_id}>" for role_id in settings.notify_role_ids) or "なし"
    field(embed, "通知先メンター", notify, inline=False)
    field(
        embed,
        "優先順位",
        "`antiraid` ロックダウン ＞ `verify` ＞ 防衛レーダー ＞ 警告エスカレーション。"
        "上の機能が動いている間は、レーダーは証拠の追記だけを行います。",
        inline=False,
    )
    field(
        embed,
        "詳しい設定",
        "シグナル別の重み・ON/OFF・バンド別の通知先・シミュレーションプレビュー・監査ログは "
        "Web ダッシュボード（`/guilds/<id>/radar`）で設定できます。",
        inline=False,
    )
    return embed


class RadarQueueView(discord.ui.View):
    """要確認キューのボタン（`message_id` からインシデントを引く。再起動後も動く）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _cog(self, interaction: discord.Interaction) -> Radar | None:
        cog = bot_client(interaction).get_cog("Radar")
        if not isinstance(cog, Radar):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "防衛レーダーの機能が読み込まれていません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None
        return cog

    async def _incident(self, interaction: discord.Interaction, cog: Radar) -> radar.Incident | None:
        message = getattr(interaction, "message", None)
        if message is None:
            return None
        return await radar.incident_by_message(cog.bot.db, message.id)

    @discord.ui.button(label="✅ 承認して処置", style=discord.ButtonStyle.success, custom_id="radar:queue:approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._cog(interaction)
        if cog is None:
            return
        incident = await self._incident(interaction, cog)
        if incident is None:
            await interaction.response.send_message(
                embed=error_embed("見つかりません", "このメッセージに紐づくインシデントがありません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await cog.handle_queue_action(interaction, incident, action="approve")

    @discord.ui.button(label="🙆 問題なし", style=discord.ButtonStyle.secondary, custom_id="radar:queue:dismiss")
    async def dismiss(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._cog(interaction)
        if cog is None:
            return
        incident = await self._incident(interaction, cog)
        if incident is None:
            await interaction.response.send_message(
                embed=error_embed("見つかりません", "このメッセージに紐づくインシデントがありません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await cog.handle_queue_action(interaction, incident, action="dismiss")

    @discord.ui.button(label="🔎 詳細根拠", style=discord.ButtonStyle.secondary, custom_id="radar:queue:evidence")
    async def evidence(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._cog(interaction)
        if cog is None:
            return
        incident = await self._incident(interaction, cog)
        if incident is None:
            await interaction.response.send_message(
                embed=error_embed("見つかりません", "このメッセージに紐づくインシデントがありません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await cog.handle_queue_evidence(interaction, incident)


class RadarPresetSelect(discord.ui.Select):
    """プリセットの切り替え（設定の正本はサービス層）。"""

    def __init__(self) -> None:
        super().__init__(
            custom_id="radar:panel:preset",
            placeholder="プリセットを選ぶ（標準 / ゆるめ / きびしめ）",
            row=2,
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=radar.PRESET_LABELS[radar.PRESET_STANDARD], value=radar.PRESET_STANDARD),
                discord.SelectOption(label=radar.PRESET_LABELS[radar.PRESET_LOOSE], value=radar.PRESET_LOOSE),
                discord.SelectOption(label=radar.PRESET_LABELS[radar.PRESET_STRICT], value=radar.PRESET_STRICT),
                discord.SelectOption(label=radar.PRESET_LABELS[radar.PRESET_CUSTOM], value=radar.PRESET_CUSTOM),
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = bot_client(interaction).get_cog("Radar")
        if not isinstance(cog, Radar):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "防衛レーダーの機能が読み込まれていません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await cog.handle_panel_preset(interaction, self.values[0])


class RadarPanelView(discord.ui.View):
    """`/radar` の設定パネル（`timeout=None` ＋固定 `custom_id`）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(RadarPresetSelect())

    async def _panel(self, interaction: discord.Interaction) -> Radar | None:
        cog = bot_client(interaction).get_cog("Radar")
        if not isinstance(cog, Radar):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "防衛レーダーの機能が読み込まれていません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None
        return cog

    @discord.ui.button(label="シャドウ運用 ON/OFF", style=discord.ButtonStyle.primary, custom_id="radar:panel:shadow")
    async def shadow(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._panel(interaction)
        if cog is None:
            return
        await cog.handle_panel_shadow(interaction)

    @discord.ui.button(label="低バンド", style=discord.ButtonStyle.secondary, custom_id="radar:panel:low")
    async def low(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._panel(interaction)
        if cog is not None:
            await cog.handle_panel_band(interaction, radar.BAND_LOW)

    @discord.ui.button(label="中バンド", style=discord.ButtonStyle.secondary, custom_id="radar:panel:mid")
    async def mid(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._panel(interaction)
        if cog is not None:
            await cog.handle_panel_band(interaction, radar.BAND_MID)

    @discord.ui.button(label="高バンド", style=discord.ButtonStyle.secondary, custom_id="radar:panel:high")
    async def high(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._panel(interaction)
        if cog is not None:
            await cog.handle_panel_band(interaction, radar.BAND_HIGH)

    @discord.ui.button(label="要確認キュー", style=discord.ButtonStyle.primary, custom_id="radar:panel:queue")
    async def queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._panel(interaction)
        if cog is not None:
            await cog.handle_panel_queue(interaction)

    @discord.ui.button(label="レーダー ON/OFF", style=discord.ButtonStyle.success, custom_id="radar:panel:enabled")
    async def enabled(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._panel(interaction)
        if cog is not None:
            await cog.handle_panel_enabled(interaction)

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="除外ロール（選ばなければそのまま・0 件にすると解除）",
        min_values=0,
        max_values=25,
        custom_id="radar:panel:exempt",
        row=3,
    )
    async def exempt(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        cog = await self._panel(interaction)
        if cog is not None:
            await cog.handle_panel_exempt(interaction, [role.id for role in select.values])

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="ログ / 要確認キューのチャンネルを選ぶ",
        channel_types=[discord.ChannelType.text],
        min_values=0,
        max_values=1,
        custom_id="radar:panel:log",
        row=4,
    )
    async def log_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        cog = await self._panel(interaction)
        if cog is not None:
            channel_id = select.values[0].id if select.values else None
            await cog.handle_panel_log(interaction, channel_id)

    @discord.ui.button(label="表示を更新", style=discord.ButtonStyle.secondary, custom_id="radar:panel:refresh")
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = await self._panel(interaction)
        if cog is None:
            return
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        embed, view = await cog.build_panel(guild.id)
        await interaction.response.edit_message(embed=embed, view=view)


class _RadarBandModal(discord.ui.Modal):
    """バンド 1 つの設定を編集する Modal（固定 `custom_id` をサブクラスで指定）。"""

    band: str = radar.BAND_LOW
    MODAL_ID: str = ""

    def __init__(self, bot: DiscordBot, guild_id: int, current: radar.BandSettings) -> None:
        super().__init__(timeout=None, title=f"防衛レーダー — {radar.BAND_LABELS[self.band]}バンド")
        self.custom_id = self.MODAL_ID
        self.bot = bot
        self.guild_id = guild_id
        self.threshold: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="しきい値（1〜100 点）",
            default=str(current.threshold),
            max_length=3,
            required=True,
        )
        self.action: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="動作（例: queue）",
            placeholder="log_only / queue / extra_verify / quarantine / timeout",
            default=current.action,
            max_length=20,
            required=True,
        )
        self.duration: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="隔離・タイムアウトの時間（分・空欄可）",
            default=str((current.duration_seconds or 0) // 60) if current.duration_seconds else "",
            max_length=5,
            required=False,
        )
        self.auto_release: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="時間経過で自動解除（yes / no）",
            default="yes" if current.auto_release else "no",
            max_length=3,
            required=True,
        )
        self.approval: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="Mod の承認を待つ（yes / no）",
            default="yes" if current.require_mod_approval else "no",
            max_length=3,
            required=True,
        )
        for item in (self.threshold, self.action, self.duration, self.auto_release, self.approval):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog = bot_client(interaction).get_cog("Radar")
        if not isinstance(cog, Radar):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "防衛レーダーの機能が読み込まれていません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await cog.handle_band_modal(
            interaction,
            band=self.band,
            threshold=str(self.threshold.value),
            action=str(self.action.value),
            duration_minutes=str(self.duration.value),
            auto_release=str(self.auto_release.value),
            require_mod_approval=str(self.approval.value),
        )


YES_WORDS = {"yes", "y", "on", "true", "1", "はい", "する", "on にする"}
NO_WORDS = {"no", "n", "off", "false", "0", "いいえ", "しない"}


def _parse_yes_no(value: object, *, field_name: str) -> bool:
    text = str(value or "").strip().lower()
    if text in YES_WORDS:
        return True
    if text in NO_WORDS:
        return False
    raise radar.RadarError(f"{field_name}は yes / no で指定してください。")


class RadarLowBandModal(_RadarBandModal):
    band = radar.BAND_LOW
    MODAL_ID = "radar:band:low"


class RadarMidBandModal(_RadarBandModal):
    band = radar.BAND_MID
    MODAL_ID = "radar:band:mid"


class RadarHighBandModal(_RadarBandModal):
    band = radar.BAND_HIGH
    MODAL_ID = "radar:band:high"


BAND_MODALS: dict[str, type[_RadarBandModal]] = {
    radar.BAND_LOW: RadarLowBandModal,
    radar.BAND_MID: RadarMidBandModal,
    radar.BAND_HIGH: RadarHighBandModal,
}


class Radar(commands.Cog):
    """サーバー防衛レーダー（設定パネル・要確認キュー・参加時の採点）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(RadarPanelView())
        self.bot.add_view(RadarQueueView())
        self.bot.add_view(RadarAppealDMView())

    async def cog_unload(self) -> None:
        self.release_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """接続後に隔離の自動解除（60 秒ごと）を始める（テストでは on_ready が来ないので動かない）。"""
        if not self.release_loop.is_running():
            self.release_loop.start()

    @tasks.loop(seconds=60)
    async def release_loop(self) -> None:
        """時間付きの隔離（`auto_release`）を解除する（再起動後も DB の予定から再開する）。"""
        try:
            await self.release_due()
        except Exception:  # noqa: BLE001 - 解除の失敗でループを止めない
            logger.exception("防衛レーダーの隔離解除に失敗しました")

    @release_loop.before_loop
    async def before_release_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def release_due(self) -> int:
        """期限到来した隔離を解除する（戻り値は処理した件数）。"""
        released = 0
        for release in await radar.due_releases(self.db, limit=20):
            guild = self.bot.get_guild(release.guild_id)
            if guild is None:
                await radar.finish_release(self.db, release.id, status="skipped")
                continue
            member = guild.get_member(release.user_id)
            role = guild.get_role(release.role_id) if release.role_id else None
            if member is None or role is None or all(item.id != role.id for item in member.roles):
                # 退出した・ロールが消えた・すでに外れている（解除する必要がない）。
                await radar.finish_release(self.db, release.id, status="skipped")
                continue
            try:
                await member.remove_roles(role, reason=f"防衛レーダー #{release.incident_id} の自動解除")
            except discord.HTTPException:
                logger.exception("防衛レーダーの隔離を解除できませんでした guild=%s user=%s", guild.id, member.id)
                await radar.finish_release(self.db, release.id, status="failed")
                continue
            await radar.finish_release(self.db, release.id, status="done")
            await radar.record_audit(
                self.db,
                guild.id,
                action="radar.release",
                summary=f"インシデント #{release.incident_id} の隔離を自動解除しました",
                changes=[f"対象: {release.user_id}", f"ロール: {role.id}"],
            )
            released += 1
        return released

    # ------------------------------------------------------------------ ユーティリティ
    @property
    def db(self) -> Database:
        return self.bot.db

    def action_context(self, guild: discord.Guild, base: guild_settings.GuildSettings) -> dict[str, Any]:
        """設定保存時の fail-closed 検証（Bot の権限・隔離ロールの階層）に使う事実。"""
        me = getattr(guild, "me", None)
        role = guild.get_role(base.quarantine_role_id) if base.quarantine_role_id else None
        return {
            "validate_actions": True,
            "bot_permissions": getattr(getattr(me, "guild_permissions", None), "value", None),
            "bot_top_role_position": getattr(getattr(me, "top_role", None), "position", None),
            "quarantine_role_id": base.quarantine_role_id,
            "quarantine_role_position": getattr(role, "position", None),
        }

    async def build_panel(self, guild_id: int) -> tuple[discord.Embed, RadarPanelView]:
        settings = await radar.get_settings(self.db, guild_id)
        queue_count = await radar.count_queue(self.db, guild_id)
        return panel_embed(settings, queue_count=queue_count), RadarPanelView()

    async def verify_pending(self, guild: discord.Guild, member: discord.Member) -> bool:
        """認証（Verify）がこの人の参加を止めているか（レーダーより優先）。"""
        try:
            settings = await verify.get_settings(self.db, guild.id)
        except Exception:  # noqa: BLE001 - 補助的な判定なので、読めなければ保留しない
            logger.exception("認証の設定を読めませんでした guild=%s", guild.id)
            return False
        if not settings.enabled:
            return False
        if settings.verified_role_id and any(role.id == settings.verified_role_id for role in member.roles):
            return False
        challenge = await verify.get_challenge(self.db, guild.id, member.id)
        return challenge is not None or bool(settings.verified_role_id)

    async def priority_state(self, guild: discord.Guild, member: discord.Member) -> radar.PriorityState:
        active = await lockdown.get_active(self.db, guild.id)
        return radar.PriorityState(
            lockdown_active=active is not None,
            verify_pending=await self.verify_pending(guild, member),
        )

    async def signal_facts(self, member: discord.Member) -> radar.SignalFacts:
        """採点に使う生の事実を集める（取得できない値は None のまま）。"""
        now = datetime.now(UTC)
        created = member.created_at
        age_hours = (now - created).total_seconds() / 3600 if created else None
        has_avatar = bool(getattr(member, "avatar", None) or getattr(member, "guild_avatar", None))
        failures = 0
        challenge = await verify.get_challenge(self.db, member.guild.id, member.id)
        if challenge is not None:
            failures = int(challenge.attempts)
        prior_30, prior_90 = await radar.prior_actions(self.db, member.guild.id, member.id, now=now)
        return radar.SignalFacts(
            account_age_hours=age_hours,
            has_avatar=has_avatar,
            verify_failures=failures,
            prior_actions_30d=prior_30,
            prior_actions_90d=prior_90,
        )

    async def announce_queue(self, guild: discord.Guild, incident: radar.Incident) -> None:
        """要確認キューを（バンド別の通知先またはログチャンネルへ）投稿する。

        - すでに判断済み・キューに載っていないインシデントは投稿しない。
        - 同じインシデントにすでにメッセージがあるときは、二重に投稿しない。
        - バンドに通知先（`notify_channel_id`）があればそこへ、無ければ全体のログチャンネルへ。
        """
        if incident.status != radar.STATUS_OPEN or not incident.queued:
            return
        if incident.message_id:
            return
        settings = await radar.get_settings(self.db, guild.id)
        band = settings.bands.get(incident.band)
        channel_id = (band.notify_channel_id if band and band.notify_channel_id else None) or settings.log_channel_id
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if not _is_text_channel(channel):
            logger.warning("防衛レーダーの通知チャンネルが見つかりません guild=%s channel=%s", guild.id, channel_id)
            return
        roles = [role for role in (guild.get_role(role_id) for role_id in settings.notify_role_ids) if role]
        content = " ".join(role.mention for role in roles) or None
        try:
            message = await channel.send(
                content=content,
                embed=queue_embed(incident, guild_name=guild.name),
                view=RadarQueueView(),
                allowed_mentions=discord.AllowedMentions(roles=roles, users=[], everyone=False),
            )
        except discord.HTTPException:
            logger.exception("防衛レーダーのキューを投稿できませんでした guild=%s incident=%s", guild.id, incident.id)
            return
        await radar.attach_message(self.db, incident.id, channel_id=channel.id, message_id=message.id)

    async def apply_action(
        self,
        member: discord.Member,
        incident: radar.Incident,
        settings: radar.RadarSettings,
        base: guild_settings.GuildSettings,
    ) -> tuple[bool, str]:
        """キューの承認を受けて処置を実行する（失敗しても例外にしない）。"""
        problem = _target_problem(member, settings, base)
        if problem:
            return False, problem
        guild = member.guild
        if incident.action == radar.ACTION_QUARANTINE:
            role = guild.get_role(base.quarantine_role_id) if base.quarantine_role_id else None
            if role is None:
                return False, "隔離ロールが未設定です（管理設定で隔離ロールを設定してください）。"
            if any(item.id == role.id for item in member.roles):
                return True, "すでに隔離されています。"
            reason = role_assign_problem(guild, role, actor=guild.me)
            if reason:
                return False, f"隔離ロールを付与できません: {reason}"
            try:
                await member.add_roles(role, reason=f"防衛レーダー #{incident.id}（Mod 承認）")
            except discord.HTTPException:
                logger.exception("防衛レーダーの隔離に失敗しました guild=%s user=%s", guild.id, member.id)
                return False, "隔離ロールを付与できませんでした（Bot の権限とロールの位置を確認してください）。"
            band = settings.bands.get(incident.band)
            duration = incident.duration_seconds or 0
            msg = f"隔離しました（{role.mention}）。"
            if band is not None and band.auto_release and duration > 0:
                # 時間付きの隔離は解除予定を DB に残す（再起動後も解除できる）。
                await radar.schedule_release(
                    self.db,
                    guild_id=guild.id,
                    incident_id=incident.id,
                    user_id=member.id,
                    action=incident.action,
                    role_id=role.id,
                    release_at=datetime.now(UTC) + timedelta(seconds=duration),
                )
                msg = f"隔離しました（{role.mention}）。{radar.format_duration(duration)}後に自動解除します。"
            await self._maybe_publish_and_dm_appeal(
                member,
                incident=incident,
                guild_id=guild.id,
                guild_name=guild.name,
                action_label="隔離",
                actor_id=int(getattr(guild.me, "id", 0) or member.id),
            )
            return True, msg
        if incident.action == radar.ACTION_TIMEOUT:
            duration = incident.duration_seconds or 0
            if duration <= 0:
                return False, "タイムアウトの時間が設定されていません。"
            if _format_timeout(member):
                return True, "すでにタイムアウト中です（時間は積み増していません）。"
            try:
                await member.timeout(timedelta(seconds=duration), reason=f"防衛レーダー #{incident.id}（Mod 承認）")
            except discord.HTTPException:
                logger.exception("防衛レーダーのタイムアウトに失敗しました guild=%s user=%s", guild.id, member.id)
                return False, "タイムアウトを実行できませんでした（Bot の権限を確認してください）。"
            await self._maybe_publish_and_dm_appeal(
                member,
                incident=incident,
                guild_id=guild.id,
                guild_name=guild.name,
                action_label="タイムアウト",
                actor_id=int(getattr(guild.me, "id", 0) or member.id),
            )
            return True, f"{radar.format_duration(duration)}のタイムアウトを行いました。"
        return True, "この動作は Discord 側の処置を行いません（記録のみ）。"

    # ------------------------------------------------------------------ 参加時の採点
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot or member.guild is None:
            return
        guild = member.guild
        try:
            settings = await radar.get_settings(self.db, guild.id)
            facts = await self.signal_facts(member)
            base = await guild_settings.get_settings(self.db, guild.id)
            state = await self.priority_state(guild, member)
            isolated = bool(base.quarantine_role_id) and any(
                role.id == base.quarantine_role_id for role in member.roles
            )
            decision = await radar.evaluate_join(
                self.db,
                guild.id,
                member.id,
                facts=facts,
                joined_at=member.joined_at or datetime.now(UTC),
                priority=state,
                already_isolated=isolated,
                already_timed_out=_format_timeout(member),
            )
        except Exception:  # noqa: BLE001 - 参加処理で他の機能を止めない
            logger.exception("防衛レーダーの採点に失敗しました guild=%s user=%s", guild.id, member.id)
            return
        incident = decision.incident
        if incident is None:
            return
        plan = decision.plan
        if plan.evidence_only:
            logger.info("防衛レーダー: 記録のみ（%s） guild=%s user=%s", plan.reason, guild.id, member.id)
            return
        if plan.execute:
            ok, message = await self.apply_action(member, incident, settings, base)
            if ok:
                await radar.record_audit(
                    self.db,
                    guild.id,
                    action=f"radar.action.{incident.action}",
                    summary=f"インシデント #{incident.id} で自動処置: {message}",
                    changes=[f"対象: {member.id}", f"動作: {incident.action_label}", message],
                )
                await radar.settle(self.db, guild.id, incident.id, status=radar.STATUS_APPROVED)
                return
            # 処置できなかったときは、Mod が拾えるよう要確認キューに載せ直す（理由も残す）。
            logger.warning("防衛レーダー: 処置を見送りました（%s） guild=%s user=%s", message, guild.id, member.id)
            await radar.record_audit(
                self.db,
                guild.id,
                action="radar.action.failed",
                summary=f"インシデント #{incident.id} の自動処置を見送りました: {message}",
                changes=[f"対象: {member.id}", f"動作: {incident.action_label}", message],
            )
            await radar.mark_queued(self.db, incident.id)
            refreshed = await radar.get_incident(self.db, guild.id, incident.id)
            if refreshed is not None:
                await self.announce_queue(guild, refreshed)
            return
        if plan.queued or plan.needs_verify:
            await self.announce_queue(guild, incident)

    # ------------------------------------------------------------------ パネルの操作
    async def handle_panel_shadow(self, interaction: discord.Interaction) -> None:
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        base = await guild_settings.get_settings(self.db, guild.id)
        try:
            current = await radar.get_settings(self.db, guild.id)
            saved, changes = await radar.update_settings(
                self.db,
                guild.id,
                shadow_mode=not current.shadow_mode,
                updated_by=interaction.user.id,
                **self.action_context(guild, base),
            )
        except radar.RadarError as error:
            await interaction.response.send_message(
                embed=error_embed("変更できません", str(error)),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.shadow_mode",
            summary=f"シャドウ運用を {'ON' if saved.shadow_mode else 'OFF'} にしました",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            changes=radar.describe_changes(changes),
        )
        embed, view = await self.build_panel(guild.id)
        await interaction.response.edit_message(embed=embed, view=view)

    async def handle_panel_enabled(self, interaction: discord.Interaction) -> None:
        """パネルの「レーダー ON/OFF」。"""
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        current = await radar.get_settings(self.db, guild.id)
        base = await guild_settings.get_settings(self.db, guild.id)
        try:
            saved, changes = await radar.update_settings(
                self.db,
                guild.id,
                enabled=not current.enabled,
                updated_by=interaction.user.id,
                expected_revision=current.revision,
                **self.action_context(guild, base),
            )
        except radar.RadarError as error:
            await interaction.response.send_message(
                embed=error_embed("変更できません", str(error)),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.enabled",
            summary=f"レーダーを {'ON' if saved.enabled else 'OFF'} にしました",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            changes=radar.describe_changes(changes),
        )
        embed, view = await self.build_panel(guild.id)
        await interaction.response.edit_message(embed=embed, view=view)

    async def handle_panel_exempt(self, interaction: discord.Interaction, role_ids: list[int]) -> None:
        """パネルの除外ロール（0 件で解除）。"""
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        current = await radar.get_settings(self.db, guild.id)
        try:
            saved, changes = await radar.update_settings(
                self.db,
                guild.id,
                exempt_role_ids=role_ids,
                updated_by=interaction.user.id,
                expected_revision=current.revision,
            )
        except radar.RadarError as error:
            await interaction.response.send_message(
                embed=error_embed("変更できません", str(error)),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.exempt_roles",
            summary=f"除外ロールを {len(saved.exempt_role_ids)} 件にしました",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            changes=radar.describe_changes(changes),
        )
        embed, view = await self.build_panel(guild.id)
        await interaction.response.edit_message(embed=embed, view=view)

    async def handle_panel_log(self, interaction: discord.Interaction, channel_id: int | None) -> None:
        """パネルのログ / 要確認キューのチャンネル（選ばなければ解除）。"""
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        current = await radar.get_settings(self.db, guild.id)
        try:
            saved, changes = await radar.update_settings(
                self.db,
                guild.id,
                log_channel_id=channel_id,
                updated_by=interaction.user.id,
                expected_revision=current.revision,
            )
        except radar.RadarError as error:
            await interaction.response.send_message(
                embed=error_embed("変更できません", str(error)),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.log_channel",
            summary=f"ログチャンネルを {saved.log_channel_id or '未設定'} にしました",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            changes=radar.describe_changes(changes),
        )
        embed, view = await self.build_panel(guild.id)
        await interaction.response.edit_message(embed=embed, view=view)

    async def handle_queue_evidence(self, interaction: discord.Interaction, incident: radar.Incident) -> None:
        """詳細根拠（管理者 / Mod だけに返す。ログチャンネルが見える人全員には出さない）。"""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        base = await guild_settings.get_settings(self.db, guild.id)
        if not member_is_moderator(interaction.user, base):
            await interaction.response.send_message(
                embed=error_embed("権限がありません", "詳細な根拠は管理者 / Mod ロールを持つ人だけが見られます。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        fresh = await radar.get_incident(self.db, guild.id, incident.id)
        await interaction.response.send_message(
            embed=incident_evidence_embed(fresh or incident),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_panel_preset(self, interaction: discord.Interaction, preset: str) -> None:
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        base = await guild_settings.get_settings(self.db, guild.id)
        try:
            saved, changes = await radar.update_settings(
                self.db,
                guild.id,
                preset=preset,
                updated_by=interaction.user.id,
                **self.action_context(guild, base),
            )
        except radar.RadarError as error:
            await interaction.response.send_message(
                embed=error_embed("変更できません", str(error)),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.preset",
            summary=f"プリセットを {saved.preset_label} にしました",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            changes=radar.describe_changes(changes),
        )
        embed, view = await self.build_panel(guild.id)
        await interaction.response.edit_message(embed=embed, view=view)

    async def handle_panel_band(self, interaction: discord.Interaction, band: str) -> None:
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        settings = await radar.get_settings(self.db, guild.id)
        modal_type = BAND_MODALS[band]
        await interaction.response.send_modal(modal_type(self.bot, guild.id, settings.bands[band]))

    async def handle_band_modal(
        self,
        interaction: discord.Interaction,
        *,
        band: str,
        threshold: str,
        action: str,
        duration_minutes: str,
        auto_release: str,
        require_mod_approval: str,
    ) -> None:
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        try:
            minutes = int(duration_minutes) if str(duration_minutes).strip() else 0
            fields: dict[str, Any] = {
                "threshold": radar.validate_threshold(threshold, band=band),
                "action": radar.validate_action(action),
                "duration_seconds": radar.validate_duration(minutes * 60, action=radar.validate_action(action))
                if minutes > 0
                else None,
                "auto_release": _parse_yes_no(auto_release, field_name="自動解除"),
                "require_mod_approval": _parse_yes_no(require_mod_approval, field_name="Mod 承認"),
            }
            saved, changes = await radar.update_band(self.db, guild.id, band, updated_by=interaction.user.id, **fields)
        except (radar.RadarError, ValueError) as error:
            await interaction.response.send_message(
                embed=error_embed("保存できません", str(error)),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.band",
            summary=f"{radar.BAND_LABELS[band]}バンドを変更しました",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            changes=radar.describe_changes(changes),
        )
        embed = panel_embed(saved, queue_count=await radar.count_queue(self.db, guild.id))
        await interaction.response.send_message(
            embed=embed, view=RadarPanelView(), ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_panel_queue(self, interaction: discord.Interaction) -> None:
        problem = _manager_problem(interaction)
        if problem:
            await interaction.response.send_message(
                embed=error_embed("権限がありません", problem),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild = interaction.guild
        assert guild is not None
        incidents = await radar.list_queue(self.db, guild.id, limit=5)
        if not incidents:
            await interaction.response.send_message(
                embed=info_embed("要確認キュー", "いま対応が必要なインシデントはありません。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        lines = [
            f"• #{item.id} <@{item.user_id}> {item.score} 点（{item.band_label}）: {item.action_label}"
            for item in incidents
        ]
        embed = info_embed(
            "要確認キュー（新しい順・最大 5 件）",
            "\n".join(lines) + "\n\n各メッセージのボタン（承認 / 問題なし / 詳細根拠）から操作できます。",
        )
        await interaction.response.send_message(
            embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_queue_action(
        self, interaction: discord.Interaction, incident: radar.Incident, *, action: str
    ) -> None:
        """キューのボタン（承認 / 問題なし）。押した人の権限を毎回確かめる。"""
        guild = interaction.guild
        if guild is None:
            # 権限の判定は `member_is_moderator()`（`discord.Member` でなければ False）に任せる（fail-closed）。
            await interaction.response.send_message(
                embed=error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        base = await guild_settings.get_settings(self.db, guild.id)
        if not member_is_moderator(interaction.user, base):
            await interaction.response.send_message(
                embed=error_embed("権限がありません", "この操作には管理者権限、または管理者/Mod ロールが必要です。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if incident.status not in {radar.STATUS_OPEN, radar.STATUS_APPROVING}:
            await interaction.response.send_message(
                embed=warning_embed(
                    "すでに処理済みです",
                    f"このインシデントは「{incident.status_label}」になっています（記録は書き換えません）。",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if action == "dismiss":
            settled = await radar.settle(
                self.db,
                guild.id,
                incident.id,
                status=radar.STATUS_DISMISSED,
                actor_id=interaction.user.id,
                note="キューから問題なし",
            )
            await interaction.response.send_message(
                embed=success_embed(
                    "問題なしとして記録しました",
                    "同じインシデントは二度キューに出ません。フィードバックは監査ログに残ります。",
                )
                if settled
                else error_embed("変更できません", "ほかの操作で先に処理されました。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self.refresh_queue_message(interaction, incident.id)
            return
        settings = await radar.get_settings(self.db, guild.id)
        # 処置の直前に **今の** 設定を確かめる（キューを作ったあとにシャドウ運用へ切り替えた
        # 場合、古いキューから処置できてしまわないように）。
        if not settings.enabled or settings.shadow_mode:
            settled = await radar.settle(
                self.db,
                guild.id,
                incident.id,
                status=radar.STATUS_APPROVED,
                actor_id=interaction.user.id,
                note="シャドウ運用（処置は実行しない）",
            )
            await interaction.response.send_message(
                embed=info_embed(
                    "「正しかった」として記録しました",
                    "このインシデントはシャドウ運用中（またはレーダーが無効）のため、自動処置は行っていません。"
                    "必要なら Discord の画面から手動で対応してください。"
                    "シャドウ運用を OFF にすると、次の検知から設定した動作を行います。",
                )
                if settled
                else error_embed("変更できません", "ほかの操作で先に処理されました。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self.refresh_queue_message(interaction, incident.id)
            return
        # 同時に 2 人が承認しても処置が二重に走らないよう、先に判断を確保する。
        claimed = await radar.claim(self.db, guild.id, incident.id, actor_id=interaction.user.id)
        if claimed is None:
            await interaction.response.send_message(
                embed=warning_embed(
                    "すでに処理中です",
                    "ほかの人が先に承認しました（処置は 1 回だけ行われます）。",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        member = guild.get_member(incident.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(incident.user_id)
            except discord.HTTPException:
                member = None
        if member is None:
            await radar.release_claim(self.db, guild.id, incident.id)
            await interaction.response.send_message(
                embed=error_embed("対象が見つかりません", "対象のメンバーがすでに退出しています（記録は残します）。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        ok, message = await self.apply_action(member, claimed, settings, base)
        if not ok:
            # 処置できなかったので確保を戻す（Mod がもう一度押せる）。
            await radar.release_claim(self.db, guild.id, incident.id)
            await interaction.response.send_message(
                embed=error_embed("処置できません", message),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await radar.settle(
            self.db, guild.id, incident.id, status=radar.STATUS_APPROVED, actor_id=interaction.user.id, note=message
        )
        await interaction.response.send_message(
            embed=success_embed("対応しました", message),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self.refresh_queue_message(interaction, incident.id)

    async def refresh_queue_message(self, interaction: discord.Interaction, incident_id: int) -> None:
        """キューのメッセージを最新の状態に描き直す（編集できなくても失敗させない）。"""
        guild = interaction.guild
        message = getattr(interaction, "message", None)
        if guild is None or message is None:
            return
        incident = await radar.get_incident(self.db, guild.id, incident_id)
        if incident is None:
            return
        try:
            await message.edit(embed=queue_embed(incident, guild_name=guild.name), view=RadarQueueView())
        except discord.HTTPException:
            logger.exception("防衛レーダーのキューを更新できませんでした guild=%s incident=%s", guild.id, incident_id)

    # ------------------------------------------------------------------ コマンド
    @hybrid_group(
        name="radar",
        description="サーバー防衛レーダー（新規参加者のリスク集約と確信度バンド）を設定します。",
        aliases=["r"],
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def radar_group(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        embed, view = await self.build_panel(guild.id)
        await personal_reply(ctx, embed=embed, view=view, force_ephemeral=True)

    @group_command(radar_group, name="panel", description="防衛レーダーの設定パネルを表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def panel(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        embed, view = await self.build_panel(guild.id)
        await personal_reply(ctx, embed=embed, view=view, force_ephemeral=True)

    @group_command(radar_group, name="status", description="防衛レーダーの状態と最近のインシデントを表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await radar.get_settings(self.db, guild.id)
        incidents = await radar.recent_incidents(self.db, guild.id, limit=5)
        embed, _ = await self.build_panel(guild.id)
        if incidents:
            lines = [
                f"• #{item.id} <@{item.user_id}> {item.score} 点（{item.band_label}）"
                f" → {item.action_label} / {item.status_label}"
                for item in incidents
            ]
            field(embed, "最近のインシデント", "\n".join(lines), inline=False)
        else:
            field(embed, "最近のインシデント", "まだありません。", inline=False)
        if not settings.enabled:
            field(
                embed,
                "いまは記録のみ",
                "レーダーが OFF のため、参加記録だけを残します（シミュレーションの元データ）。"
                "Web ダッシュボードで有効にできます。",
                inline=False,
            )
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @group_command(radar_group, name="queue", description="要確認キュー（未対応のインシデント）を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def queue(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        incidents = await radar.list_queue(self.db, guild.id, limit=10)
        total = await radar.count_queue(self.db, guild.id)
        if not incidents:
            await personal_reply(
                ctx,
                embed=info_embed("要確認キュー", "いま対応が必要なインシデントはありません。"),
                force_ephemeral=True,
            )
            return
        embed = info_embed("要確認キュー", f"未対応 {total} 件（新しい順・最大 10 件）")
        for item in incidents:
            field(
                embed,
                f"#{item.id} <@{item.user_id}> {item.score} 点（{item.band_label}バンド）",
                f"動作: {item.action_label}\n状態: {item.status_label}\n"
                + "\n".join(item.signal_lines[:MAX_EVIDENCE_LINES]),
                inline=False,
            )
        field(
            embed,
            "操作方法",
            "ログチャンネルに投稿された各インシデントのボタン（承認して処置 / 問題なし / 詳細根拠）から操作します。",
            inline=False,
        )
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @group_command(radar_group, name="preset", description="プリセット（ゆるめ / 標準 / きびしめ）を切り替えます。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(preset="適用するプリセット（loose / standard / strict）")
    @app_commands.choices(
        preset=[
            app_commands.Choice(name="ゆるめ（誤検知を少なく）", value=radar.PRESET_LOOSE),
            app_commands.Choice(name="標準", value=radar.PRESET_STANDARD),
            app_commands.Choice(name="きびしめ（見逃しを少なく）", value=radar.PRESET_STRICT),
        ]
    )
    async def preset(self, ctx: commands.Context, preset: str) -> None:
        guild = ctx.guild
        assert guild is not None
        base = await guild_settings.get_settings(self.db, guild.id)
        try:
            saved, changes = await radar.update_settings(
                self.db,
                guild.id,
                preset=radar.validate_preset(preset),
                updated_by=ctx.author.id,
                **self.action_context(guild, base),
            )
        except radar.RadarError as error:
            await personal_reply(ctx, embed=error_embed("変更できません", str(error)), force_ephemeral=True)
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.preset",
            summary=f"プリセットを {saved.preset_label} にしました",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            changes=radar.describe_changes(changes),
        )
        embed = success_embed(
            "プリセットを変更しました",
            f"現在: {saved.preset_label}\n" + ("変更点:\n" + "\n".join(radar.describe_changes(changes))),
        )
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @group_command(radar_group, name="shadow", description="シャドウ運用（自動処置なし）を ON / OFF します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(state="「on」または「off」（日本語の「はい」「いいえ」も可）")
    async def shadow(self, ctx: commands.Context, state: str) -> None:
        guild = ctx.guild
        assert guild is not None
        value = parse_toggle_state(state)
        if value is None:
            await personal_reply(
                ctx,
                embed=error_embed("指定が正しくありません", "`on` / `off`（はい / いいえ）で指定してください。"),
                force_ephemeral=True,
            )
            return
        base = await guild_settings.get_settings(self.db, guild.id)
        saved, changes = await radar.update_settings(
            self.db, guild.id, shadow_mode=value, updated_by=ctx.author.id, **self.action_context(guild, base)
        )
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.shadow_mode",
            summary=f"シャドウ運用を {'ON' if saved.shadow_mode else 'OFF'} にしました",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            changes=radar.describe_changes(changes),
        )
        message = (
            "シャドウ運用を ON にしました（記録とキューのみ・自動処置なし）。"
            if saved.shadow_mode
            else "シャドウ運用を OFF にしました。承認を待たないバンドでは自動処置が行われます（キック・BAN はありません）。"
        )
        await personal_reply(ctx, embed=success_embed("設定を変更しました", message), force_ephemeral=True)

    @group_command(radar_group, name="band", description="バンド（低 / 中 / 高）のしきい値と動作を変更します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(
        band="対象のバンド（低 / 中 / 高）",
        threshold="発火するスコア（1〜100）",
        action="動作（log_only / queue / extra_verify / quarantine / timeout）",
        duration_minutes="隔離・タイムアウトの時間（分）",
        auto_release="時間経過で自動解除するか（true / false）",
        require_mod_approval="Mod の承認を待つか（true / false）",
        enabled="バンドを有効にするか（true / false）",
    )
    @app_commands.choices(
        band=[
            app_commands.Choice(name="低バンド（low）", value=radar.BAND_LOW),
            app_commands.Choice(name="中バンド（mid）", value=radar.BAND_MID),
            app_commands.Choice(name="高バンド（high）", value=radar.BAND_HIGH),
        ]
    )
    async def band(
        self,
        ctx: commands.Context,
        band: str,
        threshold: int | None = None,
        action: str | None = None,
        duration_minutes: int | None = None,
        auto_release: bool | None = None,
        require_mod_approval: bool | None = None,
        enabled: bool | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        fields: dict[str, Any] = {}
        try:
            band_key = radar.validate_band(band)
            current = await radar.get_settings(self.db, guild.id)
            if threshold is not None:
                fields["threshold"] = radar.validate_threshold(threshold, band=band_key)
            if action is not None:
                fields["action"] = radar.validate_action(action)
            if duration_minutes is not None:
                chosen_action = str(fields.get("action") or current.bands[band_key].action)
                fields["duration_seconds"] = radar.validate_duration(
                    duration_minutes * 60, action=radar.validate_action(chosen_action)
                )
            if auto_release is not None:
                fields["auto_release"] = auto_release
            if require_mod_approval is not None:
                fields["require_mod_approval"] = require_mod_approval
            if enabled is not None:
                fields["enabled"] = enabled
        except radar.RadarError as error:
            await personal_reply(ctx, embed=error_embed("指定が正しくありません", str(error)), force_ephemeral=True)
            return
        if not fields:
            settings = await radar.get_settings(self.db, guild.id)
            await personal_reply(
                ctx,
                embed=info_embed(
                    f"{settings.bands[band_key].label}バンド",
                    settings.bands[band_key].summary
                    + "\n\n変更する項目を指定してください（例: `.!radar band 中 threshold:55 action:queue`）。",
                ),
                force_ephemeral=True,
            )
            return
        base = await guild_settings.get_settings(self.db, guild.id)
        try:
            saved, changes = await radar.update_settings(
                self.db,
                guild.id,
                bands={band_key: fields},
                updated_by=ctx.author.id,
                **self.action_context(guild, base),
            )
        except radar.RadarError as error:
            await personal_reply(ctx, embed=error_embed("変更できません", str(error)), force_ephemeral=True)
            return
        await radar.record_audit(
            self.db,
            guild.id,
            action="radar.settings.band",
            summary=f"{radar.BAND_LABELS[band_key]}バンドを変更しました",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            changes=radar.describe_changes(changes),
        )
        await personal_reply(
            ctx,
            embed=success_embed(
                "バンドを変更しました",
                saved.bands[band_key].summary + ("\n" + "\n".join(radar.describe_changes(changes)) if changes else ""),
            ),
            force_ephemeral=True,
        )

    @radar_group.group(name="network", description="防衛レーダー第 2 弾（opt-in 共有ネットワーク）を操作します")
    @commands.guild_only()
    async def network(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await self._send_network_status(ctx)

    async def _send_network_status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        g_settings = await guild_settings.get_settings(self.db, guild.id)
        if not isinstance(ctx.author, discord.Member) or not member_is_moderator(ctx.author, g_settings):
            await personal_reply(
                ctx,
                embed=error_embed("権限が足りません", "この操作にはサーバー管理権限が必要です。"),
                force_ephemeral=True,
            )
            return
        settings = await radar_network.get_settings(self.db, guild.id)
        signals = await radar_network.list_signals(self.db, guild_id=guild.id, limit=10)
        summary = await radar_network.trial_summary(self.db, guild.id, days=14)
        embed = info_embed(
            "🌐 防衛レーダー 共有ネットワーク（第 2 弾）",
            "受信・送信は別フラグでどちらも既定 OFF です。単独報告は上限 10 点、異議申立て中は 0 点凍結されます。",
        )
        embed.add_field(name="受信", value="ON" if settings.subscribe_enabled else "OFF", inline=True)
        embed.add_field(name="送信", value="ON" if settings.publish_enabled else "OFF", inline=True)
        embed.add_field(name="同意バージョン", value=settings.consent_version or "未同意", inline=True)
        embed.add_field(name="外部スコア上限", value=f"{settings.max_external_points} 点", inline=True)
        embed.add_field(name="最小確認サーバー数", value=f"{settings.min_corroboration_guilds}", inline=True)
        embed.add_field(
            name="自ギルド発信 / 保留異議（14日集計）",
            value=f"{summary.total_signals} 件 / {summary.pending_appeals} 件（表示上限: シグナル {len(signals)} 件）",
            inline=True,
        )
        embed.add_field(
            name=f"トライアル集計（{summary.days}日）",
            value=(
                f"発信 {summary.total_signals} 件 / 誤検知率 {summary.false_positive_rate * 100:.1f}% / "
                f"撤回率 {summary.retraction_rate * 100:.1f}%"
            ),
            inline=False,
        )
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @group_command(network, name="status", description="共有ネットワークの参加状況（受信 / 送信）を確認します")
    async def network_status(self, ctx: commands.Context) -> None:
        await self._send_network_status(ctx)

    @group_command(network, name="optin", description="共有ネットワークの受信 / 送信に明示同意（ON）します")
    @app_commands.describe(mode="対象（subscribe / publish / both）")
    async def network_optin(self, ctx: commands.Context, mode: str = "subscribe") -> None:
        await self._network_toggle(ctx, mode=mode, enabled=True)

    @group_command(network, name="optout", description="共有ネットワークの受信 / 送信を解除（OFF）します")
    @app_commands.describe(mode="対象（subscribe / publish / both）")
    async def network_optout(self, ctx: commands.Context, mode: str = "both") -> None:
        await self._network_toggle(ctx, mode=mode, enabled=False)

    async def _network_toggle(self, ctx: commands.Context, *, mode: str, enabled: bool) -> None:
        guild = ctx.guild
        assert guild is not None
        g_settings = await guild_settings.get_settings(self.db, guild.id)
        if not isinstance(ctx.author, discord.Member) or not member_is_moderator(ctx.author, g_settings):
            await personal_reply(
                ctx,
                embed=error_embed("権限が足りません", "この操作にはサーバー管理権限が必要です。"),
                force_ephemeral=True,
            )
            return
        key = mode.strip().lower()
        if key not in ("subscribe", "publish", "both"):
            await personal_reply(
                ctx,
                embed=error_embed("指定が正しくありません", "`subscribe` / `publish` / `both` から選んでください。"),
                force_ephemeral=True,
            )
            return
        sub = enabled if key in ("subscribe", "both") else None
        pub = enabled if key in ("publish", "both") else None
        try:
            saved = await radar_network.update_settings(
                self.db,
                guild.id,
                actor_id=ctx.author.id,
                subscribe_enabled=sub,
                publish_enabled=pub,
                note=f"Discord /radar network {'optin' if enabled else 'optout'} {key}",
            )
        except Exception:
            logger.exception("共有ネットワーク設定の更新に失敗しました guild=%s", guild.id)
            await personal_reply(
                ctx,
                embed=error_embed(
                    "更新できません", "設定の保存中にエラーが発生しました。時間をおいて再度お試しください。"
                ),
                force_ephemeral=True,
            )
            return
        await personal_reply(
            ctx,
            embed=success_embed(
                "共有ネットワーク設定を更新しました",
                f"受信: {'ON' if saved.subscribe_enabled else 'OFF'} / 送信: {'ON' if saved.publish_enabled else 'OFF'}",
            ),
            force_ephemeral=True,
        )

    @group_command(network, name="retract", description="自サーバーが発信した共有シグナルを撤回します")
    @app_commands.describe(signal_id="撤回するシグナル ID", reason="撤回理由（任意）")
    async def network_retract(self, ctx: commands.Context, signal_id: int, reason: str = "") -> None:
        guild = ctx.guild
        assert guild is not None
        g_settings = await guild_settings.get_settings(self.db, guild.id)
        if not isinstance(ctx.author, discord.Member) or not member_is_moderator(ctx.author, g_settings):
            await personal_reply(
                ctx,
                embed=error_embed("権限が足りません", "この操作にはサーバー管理権限が必要です。"),
                force_ephemeral=True,
            )
            return
        try:
            sig = await radar_network.retract_signal(
                self.db,
                guild.id,
                signal_id,
                actor_id=ctx.author.id,
                reason=reason,
            )
        except (LookupError, PermissionError) as error:
            await personal_reply(ctx, embed=error_embed("撤回できません", str(error)), force_ephemeral=True)
            return
        except Exception:
            logger.exception("共有シグナルの撤回に失敗しました guild=%s signal=%s", guild.id, signal_id)
            await personal_reply(
                ctx,
                embed=error_embed("撤回できません", "撤回処理中にエラーが発生しました。"),
                force_ephemeral=True,
            )
            return
        await personal_reply(
            ctx,
            embed=success_embed("シグナルを撤回しました", f"ID `#{sig.id}` を `{sig.status}` に更新しました。"),
            force_ephemeral=True,
        )

    async def _maybe_publish_and_dm_appeal(
        self,
        member: discord.Member,
        *,
        incident: radar.Incident,
        guild_id: int,
        guild_name: str,
        action_label: str,
        actor_id: int,
    ) -> None:
        """送信 opt-in 済みなら匿名化シグナルを発信し、本人へ異議申立て DM を送る（失敗しても処置は完了扱い）。"""
        try:
            net_settings = await radar_network.get_settings(self.db, guild_id)
            if not net_settings.publish_enabled or net_settings.consent_version != radar_network.CONSENT_VERSION:
                return
            sev = 3 if incident.band == "high" else (2 if incident.band == "mid" else 1)
            # インシデントの根拠（signals / facts）からカテゴリを推定し、スコアに応じた確信度を算出する。
            category = radar_network.CATEGORY_RAID_JOIN
            raw_signals = getattr(incident, "signals", ()) or ()
            signal_text = " ".join(str(s) for s in raw_signals).lower()
            if "phish" in signal_text or "link" in signal_text or "url" in signal_text:
                category = radar_network.CATEGORY_PHISHING_LINK
            elif "spam" in signal_text:
                category = radar_network.CATEGORY_SPAM_BURST
            elif "evasion" in signal_text or "history" in signal_text or "prior" in signal_text:
                category = radar_network.CATEGORY_BAN_EVASION
            raw_score = float(getattr(incident, "score", 0) or 0)
            confidence = round(min(1.0, max(0.3, raw_score / 100.0)), 2) if raw_score > 0 else 0.5
            signal = await radar_network.publish_signal(
                self.db,
                guild_id,
                member.id,
                actor_id=actor_id,
                category=category,
                severity=sev,
                confidence=confidence,
            )
            await self.send_appeal_dm(
                member,
                signal=signal,
                guild_id=guild_id,
                guild_name=guild_name,
                action_label=action_label,
            )
        except Exception:
            logger.exception(
                "防衛レーダー共有シグナル発信・異議 DM 送信に失敗しました guild=%s user=%s", guild_id, member.id
            )

    async def send_appeal_dm(
        self,
        member: discord.Member | discord.User,
        *,
        signal: radar_network.NetworkSignal,
        guild_id: int,
        guild_name: str,
        action_label: str,
    ) -> bool:
        """処置対象の本人に根拠 Embed＋「異議申し立て」ボタン付きの DM を送る。

        異議申立てを一般コマンドとして誰にでも出さず、対象者本人の DM からだけ
        送れるようにすることで、無関係なユーザーの誤送信を防ぐ。
        """
        embed = info_embed(
            "🛡️ 防衛レーダーによる対応のお知らせ",
            f"**{guild_name}** で `{action_label}` の対応が行われました。\n"
            "心当たりがない場合は、下のボタンから異議申し立てを送信できます（送信中は該当シグナルの採点が即時 0 点で凍結されます）。",
        )
        embed.add_field(
            name="対象シグナル", value=f"`#{signal.id}`（{signal.category} / 重大度 {signal.severity}）", inline=False
        )
        embed.add_field(name="有効期限", value=signal.expires_at, inline=False)
        embed.set_footer(text=f"guild:{guild_id} signal:{signal.id}")
        view = RadarAppealDMView()
        try:
            await member.send(embed=embed, view=view)
        except Exception:
            logger.info("防衛レーダー異議申立て DM を送信できませんでした: user=%s signal=%s", member.id, signal.id)
            return False
        return True


class RadarAppealModal(discord.ui.Modal, title="異議申し立て"):
    """処置 DM のボタンから開く異議申し立て入力フォーム。"""

    reason: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="理由（誤認と思われる点など）",
        style=discord.TextStyle.paragraph,
        max_length=radar_network.MAX_REASON_LENGTH,
        required=True,
        placeholder="例: 招待リンク経由で参加しただけで、連投や荒らしは行っていません。",
    )

    def __init__(self, bot: DiscordBot, *, signal_id: int, target_user_id: int, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.signal_id = signal_id
        self.target_user_id = target_user_id
        self.guild_id = guild_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.target_user_id:
            await interaction.response.send_message(
                embed=error_embed("送信できません", "対象者ご本人からのみ異議申し立てを送れます。"),
                ephemeral=True,
            )
            return
        current = await radar_network.get_signal(self.bot.db, self.signal_id)
        if (
            current is None
            or current.user_id != interaction.user.id
            or current.source_hash != radar_network.hash_source_guild(self.guild_id)
            or current.status != radar_network.STATUS_ACTIVE
        ):
            await interaction.response.send_message(
                embed=error_embed(
                    "送信できません",
                    "対象のシグナルはすでに期限切れ・撤回済み・または裁定待ちのため送信できません。",
                ),
                ephemeral=True,
            )
            return
        try:
            appeal = await radar_network.submit_appeal(
                self.bot.db,
                self.signal_id,
                submitted_by=interaction.user.id,
                reason=str(self.reason.value),
                guild_id=self.guild_id,
            )
        except (LookupError, ValueError) as error:
            await interaction.response.send_message(
                embed=error_embed("送信できません", str(error)),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=success_embed(
                "異議申し立てを受け付けました",
                f"申立て ID `#{appeal.id}`（対象シグナル `#{appeal.signal_id}` は裁定まで 0 点で凍結されます）。",
            ),
            ephemeral=True,
        )


class RadarAppealDMView(discord.ui.View):
    """処置 DM に添える永続「異議申し立てをする」ボタン（再起動後も動作）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="異議申し立てをする",
        style=discord.ButtonStyle.primary,
        emoji="📝",
        custom_id="moriq:radar:appeal",
    )
    async def open_appeal(self, interaction: discord.Interaction, button: discord.ui.Button[Any]) -> None:
        del button
        client = bot_client(interaction)
        target_guild_id: int | None = None
        target_signal_id: int | None = None
        if interaction.message and interaction.message.embeds:
            footer = interaction.message.embeds[0].footer
            footer_text = (footer.text or "") if footer is not None else ""
            for token in footer_text.split():
                if token.startswith("guild:") and token[6:].isdigit():
                    target_guild_id = int(token[6:])
                elif token.startswith("signal:") and token[7:].isdigit():
                    target_signal_id = int(token[7:])
        if target_guild_id is None or target_signal_id is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "対象を特定できません",
                    "この DM から対象のシグナル情報を読み取れませんでした。サーバーの管理者へ直接ご連絡ください。",
                ),
                ephemeral=True,
            )
            return
        target = await radar_network.get_signal(client.db, target_signal_id)
        if (
            target is None
            or target.user_id != interaction.user.id
            or target.source_hash != radar_network.hash_source_guild(target_guild_id)
            or target.status != radar_network.STATUS_ACTIVE
        ):
            await interaction.response.send_message(
                embed=info_embed(
                    "対象のシグナルはありません",
                    "この通知の対象シグナルは現在異議申し立てできません（期限切れ・撤回済み・すでに申立て中の可能性があります）。",
                ),
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            RadarAppealModal(
                client,
                signal_id=target.id,
                target_user_id=interaction.user.id,
                guild_id=target_guild_id,
            )
        )


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Radar(bot))
