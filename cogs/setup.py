"""`/setup` 日本語ウィザードと完了ダッシュボード（永続 View）。

1 つのメッセージを編集して Step 1〜5（AI モデレーションは任意）→ ダッシュボードへ進む。
進行状態は `message.id` をキーに SQLite（setup_sessions）へ保存し、再起動後も続きから再開できる。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from cogs.ui import (
    EPHEMERAL_SETTING_LABEL,
    channel_usable_problem,
    ensure_setup_operator,
    error_embed,
    field,
    guild_validation_snapshot,
    info_embed,
    member_has_permission,
    private_log_channel_problem,
    role_assign_problem,
    snapshot_payload,
    success_embed,
    tempvoice_room_ids,
    warning_embed,
    welcome_resume_problem,
)
from services import announce as announce_service
from services import backup as backup_service
from services import heat as heat_service
from services import levels as levels_service
from services import logging as audit_service
from services import setup_apply, setup_catalog, setup_preflight, setup_sessions, setup_state, tuning
from services import starboard as starboard_service
from services import sticky as sticky_service
from services import tempvoice as tempvoice_service
from services import tickets as tickets_service
from services import verify as verify_service
from services import welcome as welcome_service
from services.ai_moderation import AiConfig
from services.backup import BackupLimitReached, PayloadTooLarge, create_snapshot, record_created
from services.guild_settings import (
    GuildSettings,
    check_ai_confidence,
    check_ai_heat,
    check_ai_threshold,
    get_settings,
    has_settings,
    update_settings,
    validate_ai_thresholds,
)
from services.role_validation import overlap_problem, overlap_problems

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

PRESET_LABELS: dict[str, str] = {
    "relaxed": "🟢 ゆるめ",
    "standard": "🟡 標準",
    "strict": "🔴 厳格",
}

PRESET_SUMMARIES: dict[str, str] = {
    "relaxed": "誤検知を最優先で避けます。警告・削除が中心で、自動タイムアウト以上はあまり行いません。",
    "standard": "警告 → タイムアウトの段階的処置をひと通り動かします。推奨。",
    "strict": "しきい値を低くして早めに止めます。新規アカウントの参加制限も強めます。",
}

STEP_ORDER = ("preset", "log", "roles", "quarantine", "ai")

# AI 設定として下書き・保存の対象になるキー（部分適用の規則は `services/setup_apply.py`）。
_AI_KEYS = setup_apply.AI_KEYS

_AI_OUT_ACTION_LABELS = {
    "delete": "削除のみ",
    "warn": "削除＋警告",
    "timeout": "削除＋タイムアウト",
}

# ウェルカム文面 Modal の寿命（秒）。固定 custom_id を使わないため、開いたまま放置した分は自動で破棄する。
WELCOME_MODAL_TIMEOUT_SECONDS = 300.0

# 数値詳細 Modal の入力上限は保存層と共有する（`services/heat.py` の MAX_*）。
# 経路（Modal・ダッシュボード・サービス直接呼び出し）で上限が食い違わないようにするため。

_WEIGHT_KEYS = ("invite", "everyone", "mass_mention", "emoji", "link")
_THRESHOLD_KEYS = ("delete", "warn", "timeout", "quarantine", "kick", "ban")


# --------------------------------------------------------------------------- #
# Embed ビルダー
# --------------------------------------------------------------------------- #
def _preset_line(preset: str | None) -> str:
    if not preset:
        return "未選択"
    return f"{PRESET_LABELS.get(preset, preset)}\n{PRESET_SUMMARIES.get(preset, '')}"


def step1_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Step 1 / 5 — プリセット＆モード",
        "まず運用の厳しさを選んでください。選んだ内容はあとからダッシュボードで変更できます。",
    )
    field(embed, "プリセット", _preset_line(draft.get("preset")), inline=False)
    field(
        embed,
        "お試し監視（ドライラン）",
        "ON（処罰せず検知ログのみ）" if draft.get("dry_run", True) else "OFF（本番）",
        inline=False,
    )
    return embed


def step2_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Step 2 / 5 — ログチャンネル",
        "管理ログと荒らし検知ログの出力先を選んでください。下のセレクトか自動作成ボタンを使います。",
    )
    channel_id = draft.get("log_channel_id")
    field(embed, "ログチャンネル", f"<#{channel_id}>" if channel_id else "未設定", inline=False)
    return embed


def step3_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Step 3 / 5 — 管理者/Mod ロール・除外ロール",
        "モデレーションと誤検知解除を操作できるロールと、荒らし検知から除外するロールを選びます。",
    )
    admin = draft.get("admin_role_ids") or []
    exempt = draft.get("exempt_role_ids") or []
    field(embed, "管理者/Mod ロール", " ".join(f"<@&{rid}>" for rid in admin) or "未設定", inline=False)
    field(embed, "除外ロール", " ".join(f"<@&{rid}>" for rid in exempt) or "なし", inline=False)
    return embed


def step4_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Step 4 / 5 — 隔離ロール（任意）",
        "段階的処置で使う隔離ロールを選ぶか、自動作成します。スキップするとタイムアウトまでを使います。",
    )
    role_id = draft.get("quarantine_role_id")
    field(embed, "隔離ロール", f"<@&{role_id}>" if role_id else "未設定（スキップ可）", inline=False)
    return embed


def step5_embed(draft: dict[str, Any]) -> discord.Embed:
    embed = info_embed(
        "Step 5 / 5 — AI モデレーション（任意）",
        "ローカル判定で何も検知しなかった投稿だけを Jev AI（TypeSafe）で補助判定します。既定は OFF です。",
    )
    enabled = bool(draft.get("ai_moderation_enabled", False))
    dry_run = bool(draft.get("ai_dry_run", True))
    field(embed, "AI 監視", "ON（このサーバーだけ）" if enabled else "OFF（既定）", inline=True)
    field(embed, "AI ドライラン", "ON（判定ログのみ）" if dry_run else "OFF（アウト帯で削除＋処置）", inline=True)
    field(
        embed,
        "しきい値",
        f"グレー {draft.get('ai_gray_threshold', 40)} / アウト {draft.get('ai_out_threshold', 70)}",
        inline=True,
    )
    field(
        embed,
        "アウト時の処置",
        _AI_OUT_ACTION_LABELS.get(draft.get("ai_out_action", "timeout"), "削除＋タイムアウト"),
        inline=True,
    )
    field(
        embed,
        "Heat 加算",
        f"グレー +{draft.get('ai_gray_heat', 3.0)} / アウト +{draft.get('ai_out_heat', 8.0)}",
        inline=True,
    )
    excluded = draft.get("ai_excluded_channel_ids") or []
    field(
        embed,
        "除外チャンネル",
        " ".join(f"<#{channel_id}>" for channel_id in excluded) or "なし（全テキストチャンネル）",
        inline=False,
    )
    field(
        embed,
        "外部送信について（メンバーへの告知）",
        "ON のとき、対象メッセージ 1 件の本文だけを TypeSafe / Jev AI へ送ります。"
        "ユーザー ID・名前・サーバー名は送らず、メンション・URL・メール・電話番号を伏せます。"
        "AI 単独の Kick / BAN は行わず、判断に迷ったときは何もしません。この設定はいつでも OFF にできます。"
        "サーバーのルールや案内でメンバーに知らせてください。",
        inline=False,
    )
    return embed


def dashboard_embed(
    settings: GuildSettings,
    *,
    levels: levels_service.LevelConfig | None = None,
    welcome: welcome_service.WelcomeSettings | None = None,
    checklist_summary: str | None = None,
) -> discord.Embed:
    embed = info_embed("⚙️ Moriq セットアップ（完了ダッシュボード）", "設定を確認・変更できます。")
    field(embed, "プリセット", PRESET_LABELS.get(settings.preset, settings.preset), inline=True)
    field(embed, "ドライラン", "ON" if settings.dry_run else "OFF", inline=True)
    field(
        embed,
        "ログチャンネル",
        f"<#{settings.log_channel_id}>" if settings.log_channel_id else "未設定",
        inline=True,
    )
    field(
        embed,
        "管理者/Mod ロール",
        " ".join(f"<@&{rid}>" for rid in settings.admin_role_ids) or "未設定",
        inline=False,
    )
    field(
        embed,
        "除外ロール",
        " ".join(f"<@&{rid}>" for rid in settings.exempt_role_ids) or "なし",
        inline=False,
    )
    field(
        embed,
        "隔離ロール",
        f"<@&{settings.quarantine_role_id}>" if settings.quarantine_role_id else "未設定",
        inline=True,
    )
    field(
        embed,
        EPHEMERAL_SETTING_LABEL,
        "ON（スラッシュコマンドの返信は実行した人だけに表示）"
        if settings.ephemeral_public_commands
        else "OFF（返信はチャンネルの全員に表示）",
        inline=False,
    )
    field(
        embed,
        "AI モデレーション（Jev AI）",
        (
            f"ON（{'ドライラン' if settings.ai_dry_run else '本番'}・"
            f"グレー {settings.ai_gray_threshold} / アウト {settings.ai_out_threshold}）"
            if settings.ai_moderation_enabled
            else "OFF（既定）"
        ),
        inline=False,
    )
    field(embed, "有効な機能", "アンチスパム・アンチレイド・Anti-Nuke", inline=False)
    if levels is not None:
        field(
            embed,
            "🏆 レベル機能",
            "ON（メッセージで XP を加算）" if levels.enabled else "OFF（既定）",
            inline=True,
        )
    if welcome is not None:
        channel = f"<#{welcome.channel_id}>" if welcome.channel_id else "未設定"
        field(
            embed,
            "👋 ウェルカム",
            f"{'ON' if welcome.enabled else 'OFF（既定）'}・通知先: {channel}",
            inline=True,
        )
    if checklist_summary:
        field(
            embed,
            "📋 機能チェックリスト",
            f"{checklist_summary}\n"
            "下の「📋 機能チェックリスト」で、機能ごとの状態（未設定と意図的OFF は別）と"
            "「🩺 一括プリフライト」を確認できます。",
            inline=False,
        )
    return embed


def welcome_panel_embed(settings: welcome_service.WelcomeSettings, guild: discord.Guild) -> discord.Embed:
    """`/setup` のウェルカム設定画面の Embed（`/welcome` と同じ項目をここでも見せる）。"""
    embed = info_embed(
        "👋 ウェルカム設定",
        "入室・退室メッセージの ON/OFF・通知先・文面をここから変更できます（`/welcome` と同じ設定）。"
        "このスイッチは、自動付与ロールが設定されていればその付与も同時に止めます。",
    )
    channel = guild.get_channel(settings.channel_id) if settings.channel_id else None
    field(embed, "状態", "ON" if settings.enabled else "OFF（既定）", inline=True)
    field(
        embed, "通知チャンネル", channel.mention if isinstance(channel, discord.TextChannel) else "未設定", inline=True
    )
    field(embed, "入室メッセージ", settings.join_message, inline=False)
    field(embed, "退室メッセージ", settings.leave_message, inline=False)
    field(
        embed,
        "使えるプレースホルダー",
        "`{user}`（名前） `{mention}`（メンション） `{server}`（サーバー名） `{count}`（メンバー数）",
        inline=False,
    )
    if settings.auto_role_ids:
        field(
            embed,
            "自動付与ロール",
            " ".join(f"<@&{role_id}>" for role_id in settings.auto_role_ids),
            inline=False,
        )
    if settings.enabled and settings.channel_id is None:
        note = "ON ですが通知チャンネルが無いため、メッセージは送られません。下のセレクトで選んでください。"
        if settings.auto_role_ids:
            note += "\n自動付与ロールは参加時に付与されます。"
        field(embed, "⚠️ 通知先が未設定です", note, inline=False)
    return embed


def welcome_enable_problem(interaction: discord.Interaction, settings: welcome_service.WelcomeSettings) -> str | None:
    """ウェルカムを ON に戻してよいか（自動付与ロールの再開は「ロールの管理」と階層が必要）。

    OFF のあいだも自動付与ロールの設定は残る。ON にすると参加者へロールを配るため、
    ロールを管理できない人（または対象ロールより下位の人）が有効化できないようにする。
    実際の可否は反転トランザクション内でも再確認する（`toggle_enabled(allow_role_resume=...)`）。
    """
    if settings.enabled or not settings.auto_role_ids:
        return None
    return welcome_resume_problem(interaction.guild, settings.auto_role_ids, interaction.user)


async def _record_setup_change(
    bot: DiscordBot,
    guild: discord.Guild,
    *,
    actor: discord.abc.User | discord.Member,
    changes: list[str],
) -> None:
    """`/setup` からの機能設定の変更を監査記録に残す（詳細監査ログが OFF のギルドでは書かない）。"""
    try:
        config = await audit_service.get_config(bot.db, guild.id)
        if not config.enabled:
            return
        await audit_service.record_event(
            bot.db,
            config,
            audit_service.LogEvent(
                event_type="settings_update",
                actor_id=actor.id,
                actor_name=str(actor),
                detail={"changes": changes},
            ),
        )
    except Exception:
        logger.exception("セットアップ画面の設定変更を監査記録に残せませんでした guild=%s", guild.id)


async def _dashboard_message(bot: DiscordBot, guild: discord.Guild) -> tuple[discord.Embed, DashboardView]:
    """ダッシュボードの Embed と View を作る（レベル・ウェルカムとチェックリストの集計も読む）。"""
    guild_id = guild.id
    settings = await get_settings(bot.db, guild_id)
    try:
        levels = await levels_service.get_config(bot.db, guild_id)
    except Exception:
        logger.exception("レベル設定を読めませんでした guild=%s", guild_id)
        levels = None
    try:
        welcome = await welcome_service.get_settings(bot.db, guild_id)
    except Exception:
        logger.exception("ウェルカム設定を読めませんでした guild=%s", guild_id)
        welcome = None
    try:
        summary: str | None = (await _build_checklist(bot, guild, deep=False)).summary()
    except Exception:
        # 集計に失敗してもダッシュボードは出す（チェックリストはボタンから開き直せる）。
        logger.exception("機能チェックリストを作れませんでした guild=%s", guild_id)
        summary = None
    return (
        dashboard_embed(settings, levels=levels, welcome=welcome, checklist_summary=summary),
        DashboardView(bot),
    )


# --------------------------------------------------------------------------- #
# ヘルパー
# --------------------------------------------------------------------------- #
def _draft_from_settings(settings: GuildSettings) -> dict[str, Any]:
    return {
        "preset": settings.preset,
        "dry_run": settings.dry_run,
        "log_channel_id": settings.log_channel_id,
        "admin_role_ids": list(settings.admin_role_ids),
        "exempt_role_ids": list(settings.exempt_role_ids),
        "quarantine_role_id": settings.quarantine_role_id,
        "ai_moderation_enabled": settings.ai_moderation_enabled,
        "ai_dry_run": settings.ai_dry_run,
        "ai_excluded_channel_ids": list(settings.ai_excluded_channel_ids),
        "ai_gray_threshold": settings.ai_gray_threshold,
        "ai_out_threshold": settings.ai_out_threshold,
        "ai_gray_heat": settings.ai_gray_heat,
        "ai_out_heat": settings.ai_out_heat,
        "ai_out_action": settings.ai_out_action,
        "ai_min_confidence": settings.ai_min_confidence,
    }


def _ai_changes(draft: dict[str, Any], current: GuildSettings) -> dict[str, Any]:
    """下書きの AI 設定のうち「利用者が実際に変えた」項目だけを返す。

    `_ai_base`（編集開始時の値）があればそれを基準にする。ダッシュボードを開いている間に
    `/ai off` などで別の変更が入っても、触っていない項目を古い値で上書きしない。
    """
    base = draft.get("_ai_base")
    changes: dict[str, Any] = {}
    for key in _AI_KEYS:
        if key not in draft:
            continue
        value = draft[key]
        if isinstance(base, dict) and base.get(key) == value:
            continue
        if isinstance(getattr(current, key), list):
            if sorted(value or []) != sorted(getattr(current, key) or []):
                changes[key] = list(value or [])
        elif value != getattr(current, key):
            changes[key] = value
    return changes


async def _session_not_found(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(
        embed=error_embed("セッションが見つかりません", "もう一度 `/setup` を実行してください。"),
        ephemeral=True,
    )


async def _load_session(interaction: discord.Interaction, bot: DiscordBot):
    # Modal 送信など `interaction.message` が無い経路でも例外にせず、案内を返して終了する
    # （通常はコンポーネント起点の送信に message が付くが、前提にしない）。
    if interaction.message is None:
        await _session_not_found(interaction)
        return None
    session = await setup_sessions.get(bot.db, interaction.message.id)
    if session is None:
        await _session_not_found(interaction)
    return session


async def _get_or_create_session(interaction: discord.Interaction, bot: DiscordBot):
    if interaction.message is None:
        await _session_not_found(interaction)
        return None
    session = await setup_sessions.get(bot.db, interaction.message.id)
    if session is not None:
        return session
    settings = await get_settings(bot.db, interaction.guild.id)
    return await setup_sessions.create(
        bot.db,
        message_id=interaction.message.id,
        guild_id=interaction.guild.id,
        step="preset",
        draft=_draft_from_settings(settings),
    )


def _reference_role_problem(
    guild: discord.Guild,
    role: discord.Role,
    actor: discord.abc.User | discord.Member,
) -> str | None:
    """参照用ロール（admin_role_ids / exempt_role_ids）の検証。

    Bot が付与するわけではないため、危険な権限（administrator など）は許す。
    拒否するのは `@everyone`（全員をモデレーター／免除にする）、外部連携（managed）
    ロール、実行者より上のロール。Web 側（services/role_validation.py）と同じ規則に
    そろえている。
    """
    if role.is_default():
        return "`@everyone` は指定できません（全員が対象になってしまいます）。"
    if role.managed:
        return f"`{role.name}` は外部連携（Bot・連携ロール）で管理されているため指定できません。"
    if (
        isinstance(actor, discord.Member)
        and actor.id != actor.guild.owner_id
        and role.position >= actor.top_role.position
    ):
        return f"`{role.name}` はあなたの最上位ロール（`{actor.top_role.name}`）以上にあるため指定できません。"
    return None


def _log_draft_problem(
    guild: discord.Guild,
    draft: dict[str, Any],
    current: GuildSettings | None = None,
) -> str | None:
    """ログチャンネルの下書きを保存前に検証する（変わったときだけ）。

    チケットの会話ログ・処罰の記録はログチャンネルへ送られる。`@everyone` が閲覧できる
    公開チャンネルを送信先にすると非公開の会話が全員に見えるため、保存を拒否する。
    送信の直前にも `cogs/tickets.py` が同じ判定で再確認する（後から公開に変えられた場合）。
    """
    raw = draft.get("log_channel_id")
    if not raw:
        return None
    try:
        channel_id = int(raw)
    except (TypeError, ValueError):
        return "ログチャンネルの指定が正しくありません。選び直してください。"
    if current is not None and channel_id == current.log_channel_id:
        # 未変更の値は検証しない（旧データが公開でも、他の項目の保存を止めない）。
        return None
    channel = guild.get_channel(channel_id)
    if channel is None:
        return f"ログチャンネル `{channel_id}` が見つかりません。選び直してください。"
    return private_log_channel_problem(channel, guild, guild.me)


def _dry_run_disable_problem(
    guild: discord.Guild,
    actor: discord.abc.User | discord.Member,
    current: GuildSettings,
) -> str | None:
    """ドライラン OFF（隔離を実発動）にする直前の確認（管理者限定 ＋ 隔離ロールの再検証）。

    `quarantine_role_id` を変えないままドライランだけを解除すると、これまでの「変更された値
    だけを検証する」判定を素通りしてしまう。設定済みの隔離ロールを、本番と同じ基準
    （危険な権限・チャンネル上書き・Bot 階層・admin/exempt との重なり）で再検証する。

    検証するのは**保存後に有効になる設定**（`current`＝ロール群の適用後に読み直した設定）で、
    画面の下書きではない。画面を開いている間に隔離ロールが別のロールへ変わり、そのロールが
    削除されていた場合に、古い下書きのロールを検証して解除してしまうのを避ける。
    """
    quarantine_id = current.quarantine_role_id
    if not quarantine_id:
        return None
    if not member_has_permission(actor, "administrator"):
        return "お試し監視（ドライラン）を OFF にして隔離を実発動するには管理者（Administrator）権限が必要です。"
    role = guild.get_role(int(quarantine_id))
    if role is None:
        return f"隔離ロール `{quarantine_id}` が見つかりません。隔離ロールを選び直してください。"
    if reason := role_assign_problem(guild, role, actor=actor, allow_dangerous=False):
        return f"本番（お試し監視 OFF）に切り替える前に隔離ロールを確認してください。\n{role.mention}: {reason}"

    groups = {
        "admin_role_ids": list(current.admin_role_ids),
        "exempt_role_ids": list(current.exempt_role_ids),
        "quarantine_role_id": [int(quarantine_id)],
    }
    if problem := overlap_problem(groups):
        return f"本番（お試し監視 OFF）に切り替える前に隔離ロールの重なりを確認してください。{problem}"
    return None


async def _apply_draft(
    bot: DiscordBot,
    guild_id: int,
    draft: dict[str, Any],
    *,
    actor_is_admin: bool = False,
    current: GuildSettings | None = None,
) -> GuildSettings:
    """下書きのうち、現在の設定から変わった項目だけを保存する。

    下書きに含まれる未変更の値で最新設定を上書きしない（他の操作の変更を守る）。
    `current` は呼び出し側が検証に使った基準を渡す（未指定なら読み直す）。検証した値と
    保存の基準をそろえ、検証の後・保存の前に別の保存が入っても、未検証の値を書き戻さない。
    `actor_is_admin` はドライラン解除の認可（実行者の管理者確認）を保存層へ伝える。
    """
    if current is None:
        current = await get_settings(bot.db, guild_id)
    changes: dict[str, Any] = {}
    if "preset" in draft and draft["preset"] and draft["preset"] != current.preset:
        changes["preset"] = draft["preset"]
    if "dry_run" in draft and bool(draft["dry_run"]) != current.dry_run:
        changes["dry_run"] = bool(draft["dry_run"])
    if "log_channel_id" in draft and draft["log_channel_id"] != current.log_channel_id:
        changes["log_channel_id"] = draft["log_channel_id"]
    if "admin_role_ids" in draft and list(draft["admin_role_ids"] or []) != current.admin_role_ids:
        changes["admin_role_ids"] = list(draft["admin_role_ids"] or [])
    if "exempt_role_ids" in draft and list(draft["exempt_role_ids"] or []) != current.exempt_role_ids:
        changes["exempt_role_ids"] = list(draft["exempt_role_ids"] or [])
    if "quarantine_role_id" in draft and draft["quarantine_role_id"] != current.quarantine_role_id:
        changes["quarantine_role_id"] = draft["quarantine_role_id"]
    for key, value in _ai_changes(draft, current).items():
        changes[key] = bool(value) if key in {"ai_moderation_enabled", "ai_dry_run"} else value
    if not changes:
        return current
    roles_changed = bool(set(changes) & set(_ROLE_KEYS))
    return await update_settings(
        bot.db,
        guild_id,
        dry_run_disable_authorized=actor_is_admin,
        # この経路は呼び出し前に Bot のライブ状態（ギルドのロール）で検証済み。ただし
        # 保存トランザクション内で、**検証した隔離 ID と管理者/除外ロールの構成**が保存対象と
        # 一致するかを比べ、違っていれば再検証する（検証の後に構成が変わったら解除しない）。
        # 同じ保存でロールを変える場合は、検証した構成が保存後の構成と違うため、
        # 保存後の値でトランザクション内の再検証に任せる。
        dry_run_disable_validated_roles=(
            None
            if roles_changed
            else (
                current.quarantine_role_id,
                list(current.admin_role_ids),
                list(current.exempt_role_ids),
            )
        ),
        # 検証した基準のログチャンネル（検証後に別の保存が直していれば上書きしない）。
        log_channel_checked_against=current.log_channel_id,
        # ドライラン ON のまま隔離ロールを設定する保存は、トランザクション内でドライランが
        # OFF に変わっていたら隔離ロールを書かない（別の保存が実処置を有効にしたあとに、
        # 解除の認可・再検証を経ていない値を有効にしない）。
        quarantine_requires_dry_run=("quarantine_role_id" in changes and current.dry_run and "dry_run" not in changes),
        **changes,
    )


# --------------------------------------------------------------------------- #
# 部分適用（適用できる分だけ保存し、できなかった項目と理由を残す）
# --------------------------------------------------------------------------- #
# 部分適用の規則（保存するまとまり・保存結果の照合・保留理由の確定）は
# `services/setup_apply.py` に置く。ここでは名前をそのまま使う。
_ROLE_KEYS = setup_apply.ROLE_KEYS
_BASE_KEYS = setup_apply.BASE_KEYS
_SAVE_GROUP_KEYS = setup_apply.SAVE_GROUP_KEYS
_changed_item_keys = setup_apply.changed_item_keys
_value_saved = setup_apply.value_saved
_reasons_still_valid = setup_apply.reasons_still_valid


def _current_role_ids(current: GuildSettings, key: str) -> list[int]:
    """現在値の ID の並び（`quarantine_role_id` は 0/1 件）。"""
    value = getattr(current, key)
    if key == "quarantine_role_id":
        return [int(value)] if value else []
    return [int(item) for item in (value or [])]


def _role_item_problems(
    guild: discord.Guild,
    draft: dict[str, Any],
    actor: discord.abc.User | discord.Member,
    current: GuildSettings,
    *,
    keys: Iterable[str],
) -> dict[str, str]:
    """ロール項目ごとの「保存できない理由」。

    判定するのは**実際に保存する構成**（変更対象は下書き、それ以外は現在値）で、下書き全体では
    ない。画面を開いた後に別の管理者が隔離ロールを変えた場合に、下書きに残る古い隔離ロールとの
    見かけ上の重なりで保存を止めない。個別の検証で保留にした項目の値は現在値に戻してから
    重なりを判定し、実際に保存する構成に重なりがある場合だけ拒否する。

    重なりは組み合わせの問題なので、重なっている項目のうち変更されたものへ理由を寄せる
    （割り当ては `services/role_validation.py` の `overlap_problems()` に任せる）。
    """
    wanted = [key for key in _ROLE_KEYS if key in keys]
    if not wanted:
        return {}

    def candidate(key: str) -> list[int]:
        """保存する値（変更対象なら下書き、それ以外は現在値）。"""
        if key not in keys:
            return _current_role_ids(current, key)
        value = draft.get(key)
        if key == "quarantine_role_id":
            return [int(value)] if value else []
        return [int(item) for item in (value or [])]

    problems: dict[str, str] = {}
    for key in wanted:
        for role_id in candidate(key):
            role = guild.get_role(role_id)
            if role is None:
                problems.setdefault(key, f"`{role_id}`: ロールが見つかりません。")
                continue
            if key == "quarantine_role_id":
                reason = role_assign_problem(guild, role, actor=actor, allow_dangerous=False)
            else:
                reason = _reference_role_problem(guild, role, actor)
            if reason:
                problems.setdefault(key, f"{role.mention}: {reason}")
    # 個別に保留にした項目は「保存しない」ので、その値は現在値に戻してから重なりを見る。
    groups = {key: (_current_role_ids(current, key) if key in problems else candidate(key)) for key in _ROLE_KEYS}
    # 重なりは「実際に保存する構成」で見るので、**個別に保留にした項目は変更として数えない**
    # （保留にした値を変更不能として重なりを寄せると、その項目は保存しないのに他の項目まで
    # 同じまとまりで拒否される）。変わる項目へ理由を寄せ、残りは保存できるようにする。
    for key, reason in overlap_problems(groups, changed=set(wanted) - set(problems)).items():
        problems.setdefault(key, reason)
    return problems


async def _draft_role_groups(
    bot: DiscordBot, guild_id: int, draft: Mapping[str, Any], *, quarantine: int | None
) -> dict[str, list[int]] | None:
    """重なり判定に使うロール構成（**触っていない項目は現在値**、隔離は指定の ID）。

    画面を開いた時点の下書きをそのまま使うと、開いた後に別の管理者が管理者/除外ロールを
    変えた場合に、古い値との見かけ上の重なりで選べなくなる（保存時は未変更の項目に現在値を
    使うため、実際には重ならない）。保存時と同じ基準（`_settings_base`）で「触った項目」を
    決め、触っていない項目は現在の設定を使う。

    設定を読めなかったときは `None` を返す（ここで例外を外へ出すと、defer していない操作では
    interaction の失敗になるだけで、何も表示されない）。
    """
    try:
        current = await get_settings(bot.db, guild_id)
    except Exception:
        logger.exception("ロールの重なり判定に使う設定を読めませんでした guild=%s", guild_id)
        return None
    base = draft.get("_settings_base")
    changed = setup_apply.changed_item_keys(draft, current, base=base if isinstance(base, Mapping) else None)
    groups: dict[str, list[int]] = {"quarantine_role_id": [quarantine] if quarantine else []}
    for key in ("admin_role_ids", "exempt_role_ids"):
        if key in changed:
            groups[key] = [int(item) for item in (draft.get(key) or [])]
        else:
            groups[key] = list(getattr(current, key))
    return groups


def _item_problems(
    guild: discord.Guild,
    draft: dict[str, Any],
    actor: discord.abc.User | discord.Member,
    current: GuildSettings,
    *,
    keys: Iterable[str],
    skipped: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """項目ごとの「保存できない理由」（部分適用で、他の項目を止めない）。

    `skipped` には、この保存で**すでに保存できなかった項目**を渡す（前のまとまりで
    隔離ロールを保存できていなければ、ドライランの解除も止める）。
    """
    problems: dict[str, str] = {}
    wanted = list(keys)
    already = skipped or {}
    if any(key in _ROLE_KEYS for key in wanted):
        problems.update(_role_item_problems(guild, draft, actor, current, keys=wanted))
    if "log_channel_id" in wanted and (problem := _log_draft_problem(guild, draft, current)):
        problems["log_channel_id"] = problem
    if "dry_run" in wanted and current.dry_run and not draft.get("dry_run", True):
        # 解除（オン → オフ）のときだけ、管理者限定と隔離ロールの再検証を行う。
        # ON に戻すのは安全側なので、同じ検証で止めない。
        if "quarantine_role_id" in problems or "quarantine_role_id" in already:
            # 隔離ロールを保存できないままドライランだけ解除すると、隔離を実発動できない。
            problems["dry_run"] = "隔離ロールの設定を保存できないため、お試し監視（ドライラン）は OFF にしていません。"
        elif problem := _dry_run_disable_problem(guild, actor, current):
            problems["dry_run"] = problem
    if any(key in _AI_KEYS for key in wanted) and not member_has_permission(actor, "administrator"):
        for key in wanted:
            if key in _AI_KEYS:
                problems[key] = "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。"
    return problems


async def _save_draft_partially(
    bot: DiscordBot,
    guild: discord.Guild,
    draft: dict[str, Any],
    *,
    actor: discord.abc.User | discord.Member,
    baseline: GuildSettings | None = None,
    base: Mapping[str, Any] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """下書きを「適用できる分だけ」保存し、`(保存した項目, できなかった項目と理由)` を返す。

    項目のまとまりごとに 1 トランザクションで保存する（ロール群 → ログ → 基本設定 → AI）。
    1 つのまとまりが失敗しても他は保存し、理由は呼び出し側が項目ごとに残す。
    読み直しや保存が予期しない例外になっても、**先に確定したまとまりの結果は失わない**
    （そのまとまりだけを「できなかった項目」にして次へ進む）。
    既存の `_apply_draft`（変わった項目だけを保存する冪等性・同時更新を上書きしない）を
    そのまま使い、保存できない項目は下書きから除いて渡す。

    **書き込みの対象は開始時に 1 回だけ決める**（`base`＝画面を開いた時点の値。無ければ
    `baseline`＝呼び出し時に読んだ設定）。まとまりごとの読み直しは検証と同時更新の検出に
    だけ使い、読み直しで増えた差分を「触った項目」として書き戻さない（開いている間の
    別の管理者の変更を巻き戻さない）。
    """
    applied: list[str] = []
    skipped: dict[str, str] = {}
    actor_is_admin = member_has_permission(actor, "administrator")
    if baseline is None:
        baseline = await get_settings(bot.db, guild.id)
    dirty = _changed_item_keys(draft, baseline, base=base)
    # ドライランを OFF → ON にする保存は、**先に `dry_run` を確定**させる（新しい隔離ロール
    # だけが先に保存され、基本設定の保存に失敗して「実処置が動く状態」が残るのを防ぐ）。
    dry_run_first = bool(draft.get("dry_run", baseline.dry_run)) and not baseline.dry_run
    for present in setup_apply.save_groups(dirty, dry_run_first=dry_run_first):
        if dry_run_first and "dry_run" in skipped and any(key in _ROLE_KEYS for key in present):
            # 試験運用への切り替えを確定できなかったので、隔離ロール（と他のロール）は変えない。
            for key in present:
                skipped.setdefault(
                    key,
                    "お試し監視（ドライラン）への切り替えを保存できなかったため、この項目は保存していません。",
                )
            continue
        try:
            # 検証と、保存の直前に別の保存が入っていないかの確認のため読み直す。
            current = await get_settings(bot.db, guild.id)
            problems = _item_problems(guild, draft, actor, current, keys=present, skipped=skipped)
            skipped.update({key: problems[key] for key in present if key in problems})
            subset = {key: draft[key] for key in present if key not in problems}
            if not subset:
                continue
            saved = await _apply_draft(bot, guild.id, subset, actor_is_admin=actor_is_admin, current=current)
        except ValueError as error:
            # サービス層の検査（重なり・しきい値・同時更新など）に合わせて、このまとまりだけ諦める。
            for key in present:
                skipped.setdefault(key, str(error))
            continue
        except Exception:
            # 読み直しや保存の予期しない失敗で、**先に確定したまとまりの結果を失わない**。
            # このまとまりだけを「できなかった項目」にし、次のまとまりへ進む。
            logger.exception("セットアップのまとまりを保存できませんでした guild=%s keys=%s", guild.id, present)
            for key in present:
                skipped.setdefault(
                    key,
                    "設定を読み直せなかったため、この項目は保存していません。時間をおいて、もう一度お試しください。",
                )
            continue
        for key in subset:
            # 同時更新の検出などでサービスが書き込みを見送った場合（例外は出ない）も、
            # 「保存した」と偽らない。
            if _value_saved(saved, key, draft[key]):
                applied.append(key)
            else:
                skipped[key] = (
                    "ほかの操作で設定が変わったため保存しませんでした。画面を読み直して、もう一度お試しください。"
                )
    return applied, skipped


def partial_result_embed(
    applied: list[str],
    skipped: dict[str, str],
    *,
    reasons_saved: bool = True,
    pending_assets: list[dict[str, Any]] | None = None,
    blocked_keys: Iterable[str] | None = None,
    retry_draft_lost: bool = False,
    draft_kept: bool = False,
) -> discord.Embed:
    """部分適用の結果（保存した項目と、できなかった項目・理由）。

    `reasons_saved=False` は「理由をギルドに残せなかった」ことを表し、チェックリストに残ると
    案内しない（記録の失敗を利用者に隠さない）。`pending_assets` は記録をやり直す作成物で、
    残っているときは次回の保存で再試行することを伝える。

    `blocked_keys` は**実際にチェックリストへ理由を残した項目**。`skipped` の項目でも、
    理由を残すまでの間にほかの経路で同じ値が保存されていれば残らないため、案内
    （「チェックリストに『要手動対応』として残ります」）は `blocked_keys` だけで判断する
    （`None` は従来どおり `skipped` のすべて）。`retry_draft_lost` は「再試行用の下書きを
    残せなかった」ことを表し、次に保存すれば直るという案内をしない。`draft_kept` は
    「保存の途中でほかの操作が下書きを書き換えたため、その入力に触らなかった」ことを表す。
    """
    lines: list[str] = []
    if applied:
        names = "・".join(_ITEM_LABELS.get(key, key) for key in dict.fromkeys(applied))
        lines.append(f"保存した項目: {names}")
    for key, reason in skipped.items():
        lines.append(f"❌ {_ITEM_LABELS.get(key, key)} — {reason}")
    notes: list[str] = []
    if not reasons_saved:
        # 全項目を保存できた場合でも、以前の「できなかった理由」を消せなかった可能性がある
        # （残ったままだとチェックリストが「要手動対応」のままになる）。隠さずに知らせる。
        notes.append(
            "※ できなかった理由を記録できませんでした。この画面の内容をお控えのうえ、時間をおいてもう一度お試しください。"
            if skipped
            else "※ チェックリストの「要手動対応」を更新できませんでした"
            "（前に保存できなかった理由が残っている場合があります）。時間をおいてもう一度お試しください。"
        )
    if retry_draft_lost:
        notes.append(
            "※ 再試行用の入力内容を残せませんでした。もう一度 `/setup` を開いて、必要な項目を選び直してください。"
        )
    if draft_kept:
        notes.append(
            "※ 保存の途中で、ほかの操作がこの画面の入力内容を更新しました。"
            "その入力は消さずに残しています（この画面の古い内容は保存していません）。"
        )
    if pending_assets:
        if retry_draft_lost:
            # 再試行用の下書きごと失っているので、「次に保存すれば自動で直る」とは言えない。
            notes.append(
                f"※ `/setup` が作成したものの記録待ちが {len(pending_assets)} 件あり、"
                "その控えも残せませんでした。お手数ですが、作成したロール・チャンネルを確認してください。"
            )
        else:
            notes.append(
                f"※ `/setup` が作成したものの記録が {len(pending_assets)} 件残っています。"
                "次に設定を保存するときに、自動で記録し直します。"
            )
    tail = ("\n\n" + "\n".join(notes)) if notes else ""
    if not skipped:
        body = "\n".join(lines) or "変更はありません。"
        return (
            success_embed("設定を保存しました", body + tail)
            if not notes
            else info_embed("設定を保存しました", body + tail)
        )
    if not applied:
        return error_embed("保存できませんでした", "\n".join(lines) + tail)
    recorded = set(skipped) if blocked_keys is None else set(blocked_keys)
    reminder = (
        "\n\nできなかった項目は「📋 機能チェックリスト」に「要手動対応」として残ります。"
        if reasons_saved and any(key in recorded for key in skipped)
        else ""
    )
    return warning_embed("一部だけ保存しました", "\n".join(lines) + reminder + tail)


def _drafts_apart(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """下書きが別の操作で書き換わっているか（記録待ちの作成物の控えは比べない）。"""
    left_rest = {key: value for key, value in left.items() if key != PENDING_ASSET_KEY}
    right_rest = {key: value for key, value in right.items() if key != PENDING_ASSET_KEY}
    return left_rest != right_rest


def _same_draft(left: Any, right: Any) -> bool:
    """保存に使う下書きが同じか（ロック待ちの間に別の操作が書き換えていないか）。"""
    left_draft = getattr(left, "draft", None)
    right_draft = getattr(right, "draft", None)
    if not isinstance(left_draft, Mapping) or not isinstance(right_draft, Mapping):
        return False
    return dict(left_draft) == dict(right_draft)


async def _finish_setup(interaction: discord.Interaction, bot: DiscordBot, session) -> None:
    """下書きを部分適用で保存し、ダッシュボードへ戻る（ウィザード完了・ダッシュボード編集の共通経路）。"""
    await interaction.response.defer()
    # 設定の適用から理由の確定まではギルド単位で直列化する（同じギルドの別の保存が間に挟まって、
    # 古い失敗理由が新しい成功を「要手動対応」に戻さないようにする）。
    # **画面の描き直しと結果の表示はロックの外で行う**（チェックリストの集計はギルドの
    # ライブ状態を読むため、待たせると他の保存が詰まる）。
    notice: tuple[str, str] | None = None
    result: dict[str, Any] | None = None
    async with _setup_lock(interaction.guild.id):
        # ロック待ちの間に、完了操作の連打や別の保存がセッションを消している・書き換えている
        # ことがある。押下時に読んだ古い下書きで保存すると、その間に別の管理者が変えた値を
        # 古い値へ戻してしまう（結果は「保存しました」と出てしまう）。ロックを取った後に
        # 読み直し、消えている・書き換わっていれば**押したときの下書きは保存しない**。
        try:
            latest = await setup_sessions.get(bot.db, session.message_id)
        except Exception:
            # defer 済みなので、外に出すと無反応になる（読めなかったことを必ず返す）。
            logger.exception("セッションを読み直せませんでした guild=%s", interaction.guild.id)
            latest = None
            notice = (
                "設定を保存できませんでした",
                "この画面の状態を読み直せませんでした。時間をおいて、`/setup` からもう一度お試しください。",
            )
        if notice is None and latest is None:
            # すでに完了している（先の完了操作が保存済み）。古い入力内容は保存しない。
            notice = (
                "この画面の設定はすでに保存が終わっています",
                "押したときの古い入力内容は保存していません。続けるときはダッシュボードからもう一度開いてください。",
            )
        if notice is None and latest is not None and not _same_draft(latest, session):
            # 別の操作が下書きを書き換えている（まだ完了していない入力）。押したときに
            # 見えていた内容ではないので、その人の未確定の入力を代わりに保存しない。
            notice = (
                "ほかの操作でこの画面の設定が変わりました",
                "押したときの古い入力内容は保存していません。ダッシュボードから開き直して、"
                "いまの内容を確認してください。",
            )
        if notice is None and latest is not None:
            result = await _finish_setup_locked(interaction, bot, latest)
    if notice is not None:
        # お知らせはロックの外で送る（送信待ちの間に同じギルドの他の保存を止めない）。
        try:
            await interaction.followup.send(embed=info_embed(*notice), ephemeral=True)
        except Exception:
            logger.exception("保存しなかった理由を送れませんでした guild=%s", interaction.guild.id)
        return
    if result is None:
        # 保存そのものに失敗した（理由は `_finish_setup_locked` が知らせている）。
        return
    # 結果は**先に**返す（ダッシュボードの描き直しは集計を伴い、遅くなり得るため、
    # 「保存できたか」の表示をその待ちに巻き込まない）。
    try:
        await interaction.followup.send(embed=partial_result_embed(**result), ephemeral=True)
    except Exception:
        logger.exception("保存結果を送れませんでした guild=%s", interaction.guild.id)
    try:
        embed, view = await _dashboard_message(bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)
    except Exception:
        logger.exception("ダッシュボードを表示できませんでした guild=%s", interaction.guild.id)
        await _setup_error_notice(interaction, "ダッシュボードを表示できませんでした")


async def _finish_setup_locked(interaction: discord.Interaction, bot: DiscordBot, session) -> dict[str, Any] | None:
    """`_finish_setup` の本体（ギルド単位のロックの中だけから呼ぶ）。

    保存の結果を `partial_result_embed()` の引数として返す（画面の描き直しと結果の表示は
    ロックの外で行う）。保存そのものに失敗したときは `None`（理由はここで知らせる）。
    """
    guild = interaction.guild
    draft = dict(session.draft)
    draft.pop("edit_mode", None)
    # 画面を開いた時点の設定（`_settings_base`）を基準にする。無ければ保存直前に読んだ設定を基準にする。
    base = draft.get("_settings_base")
    if not isinstance(base, Mapping):
        base = None
    attempted: list[str] = []
    applied: list[str] = []
    skipped: dict[str, str] = {}
    # 記録できていない作成物（再試行しても残った件数）。設定の保留と合わせて、両方空のときだけ
    # セッションを消す（作成物の記録待ちを残したまま消さない）。
    remaining_assets: list[dict[str, Any]] = _pending_assets(draft)
    try:
        # 作成済みなのに記録できなかった資産があれば、ここで記録をやり直す。
        remaining_assets = await _retry_pending_assets(bot, guild, session)
        # 設定の読み直し自体も失敗し得る（defer 済みなので、外に出すと無反応になる）。
        settings_now = await get_settings(bot.db, guild.id)
        # 前回の保存で保留になった項目を、利用者が選び直して**現在の値に戻した**場合は、
        # その項目の古い理由を消す（値を書き直す必要はない。控えた値をそのまま送っただけの
        # ときは値が現在と違うので、ここには入らない）。
        # **この画面で選んだ（`EDITED_KEYS_KEY`）項目だけ**を「戻した」とみなす
        # （`_goto()` が補った現在値だけで、触っていない項目の保留理由を消さない）。
        edited = set(draft.get(EDITED_KEYS_KEY) or [])
        reverted = [
            key
            for key in (draft.get(RETRY_KEYS_KEY) or [])
            if key in draft and key in edited and _value_saved(settings_now, key, draft[key])
        ]
        attempted = sorted(set(_changed_item_keys(draft, settings_now, base=base)) | set(reverted))
        applied, skipped = await _save_draft_partially(
            bot, guild, draft, actor=interaction.user, baseline=settings_now, base=base
        )
    except Exception:
        # 予期しない保存の失敗（DB の例外など）。defer 済みなので、何も返さずに終わると
        # 「押しても何も起きない」に見える。理由だけは必ず返す。
        logger.exception("セットアップの設定を保存できませんでした guild=%s", guild.id)
        await _setup_error_notice(interaction, "設定を保存できませんでした")
        return None
    # できなかった理由をギルドに残す（今回の保存で扱った項目だけ置き換え、他の項目の理由は残す）。
    reasons_saved = True
    blocked_keys: set[str] = set(skipped)
    try:
        # この判定の間に、別の管理者の保存で同じ値が入っていれば、古い失敗理由を残さない
        # （先に保存できた値を、あとから来た失敗理由で「要手動対応」に戻さない）。
        latest = await get_settings(bot.db, guild.id)
        still_blocked = _reasons_still_valid(draft, latest, skipped)
        # 案内（「チェックリストに残ります」）は、実際に理由が残った項目だけで出す。
        blocked_keys = set(still_blocked)
        await setup_state.merge_blocked(bot.db, guild.id, attempted=attempted, reasons=still_blocked)
    except Exception:
        # 理由を残せなかったことを結果に明記する（チェックリストに出る、と案内しない）。
        reasons_saved = False
        logger.exception("保存できなかった理由を残せませんでした guild=%s", guild.id)
    retry_draft_lost = False
    draft_kept = False
    # 保存の途中（ロール・チャンネル作成などの `await` の間）に、ほかの管理者が同じ画面の
    # 下書きを書き換えていることがある。こちらが削除・置き換えるとその入力を黙って消すため、
    # 書き換わっていたら**下書きには触らない**（下の削除・置き換えは下書きが同じときだけ行う）。
    expected_draft: dict[str, Any] | None = None
    try:
        stored = await setup_sessions.get(bot.db, session.message_id)
    except Exception:
        stored = None
        logger.exception("下書きの状態を確かめられませんでした guild=%s", guild.id)
    if stored is not None and _drafts_apart(stored.draft, draft):
        draft_kept = True
    elif stored is not None:
        expected_draft = dict(stored.draft)
    if draft_kept:
        logger.info("下書きが別の操作で書き換わったため、完了時の下書きの更新を行いません guild=%s", guild.id)
    elif skipped or remaining_assets:
        # 一部だけ保存できたときも、できなかった項目の入力値（選んだロールや数値）をセッションに残す
        # （理由だけ残して選び直しからにしない。次の保存で直せる）。
        # **下書きはマージではなく置き換える**: 失敗した項目以外の古い値を残すと、画面を開いて
        # いない間に別の管理者が変えた項目を、次の保存で古い値に戻してしまう。基準（`_settings_base` /
        # `_ai_base`）も保存後の値で置き直し、触っていない項目を「変更」と読み違えないようにする。
        try:
            latest = await get_settings(bot.db, guild.id)
            keep = [key for key in skipped if key in draft]
            if not member_has_permission(interaction.user, "administrator"):
                # AI の設定は管理者だけが保存できる。権限のない人の入力を再試行用に残すと、
                # 同じダッシュボードから別の Administrator が**別の項目**を保存したときに、
                # その人が確認していない AI の変更まで一緒に適用され得る。入力は残さず、
                # 権限のある人が AI の画面から入れ直す（結果の理由にもそう出る）。
                keep = [key for key in keep if key not in _AI_KEYS]
            retry_draft = {key: draft[key] for key in keep}
            # どの項目が「前回の保存で保留になった項目」かを控える（利用者が選び直して現在の値に
            # 戻したとき、その項目の古い理由だけを消せるようにする）。
            retry_draft[RETRY_KEYS_KEY] = sorted(skipped)
            retry_draft["_settings_base"] = {key: getattr(latest, key) for key in _BASE_KEYS}
            retry_draft["_ai_base"] = {key: getattr(latest, key) for key in _AI_KEYS}
            # 再試行で記録できた分は残さない（古い `draft` の控えを書き戻さない）。
            retry_draft[PENDING_ASSET_KEY] = remaining_assets
            saved = await setup_sessions.replace_draft(
                bot.db, session.message_id, step="dashboard", draft=retry_draft, expected_draft=expected_draft
            )
            if saved is None:
                try:
                    still = await setup_sessions.get(bot.db, session.message_id)
                except Exception:
                    still = None
                if still is not None:
                    # 置き換える直前に別の操作が書き換えた（その入力を消さない）。
                    logger.info("下書きが書き換わったため再試行用の下書きを置き換えませんでした guild=%s", guild.id)
                    draft_kept = True
                else:
                    # セッションが消えている（完了ボタンの連打など）。古い下書きは無いが、
                    # 再試行の入力も残せていないので、そのまま「次に保存すれば直る」とは案内しない。
                    logger.info("セッションが無いため再試行用の下書きを残せませんでした guild=%s", guild.id)
                    retry_draft_lost = True
        except Exception:
            logger.exception("セッションを残せませんでした guild=%s", guild.id)
            retry_draft_lost = True
            # **古い下書きを残さない**: 置き換えに失敗した古い下書きは、保存済みの値と
            # 現在の設定を混ぜた状態で残り、あとで別の管理者の変更を巻き戻し得る。
            # 再試行の入力は失うが、古い値からの再開より安全側に倒す。
            try:
                if not await setup_sessions.delete(bot.db, session.message_id, expected_draft=expected_draft):
                    draft_kept = True
            except Exception:
                logger.exception("古い下書きを破棄できませんでした guild=%s", guild.id)
    else:
        try:
            if not await setup_sessions.delete(bot.db, session.message_id, expected_draft=expected_draft):
                draft_kept = True
        except Exception:
            logger.exception("セッションを削除できませんでした guild=%s", guild.id)
    return {
        "applied": applied,
        "skipped": skipped,
        "reasons_saved": reasons_saved,
        "pending_assets": remaining_assets,
        "blocked_keys": blocked_keys,
        "retry_draft_lost": retry_draft_lost,
        "draft_kept": draft_kept,
    }


async def _setup_error_notice(interaction: discord.Interaction, title: str) -> None:
    """defer 後の失敗を、押した人にだけ見える形で知らせる（失敗しても例外にしない）。"""
    try:
        await interaction.followup.send(
            embed=error_embed(
                title,
                "一時的なエラーの可能性があります。時間をおいて、`/setup` からもう一度お試しください。",
            ),
            ephemeral=True,
        )
    except Exception:
        logger.exception("セットアップのエラー表示を送れませんでした")


async def _show_dashboard(interaction: discord.Interaction, bot: DiscordBot, session) -> None:
    """ダッシュボードからの項目編集を保存し、ダッシュボードへ戻る（部分適用）。"""
    await _finish_setup(interaction, bot, session)


# --------------------------------------------------------------------------- #
# Step 1
# --------------------------------------------------------------------------- #
class Step1View(discord.ui.View):
    def __init__(self, bot: DiscordBot, *, preset: str | None = None) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        for child in self.children:
            if not isinstance(child, discord.ui.Button):
                continue
            if child.custom_id == "setup:preset:relaxed":
                child.style = discord.ButtonStyle.success if preset == "relaxed" else discord.ButtonStyle.secondary
            elif child.custom_id == "setup:preset:standard":
                child.style = discord.ButtonStyle.primary if preset == "standard" else discord.ButtonStyle.secondary
            elif child.custom_id == "setup:preset:strict":
                child.style = discord.ButtonStyle.danger if preset == "strict" else discord.ButtonStyle.secondary
            elif child.custom_id == "setup:preset:next":
                child.disabled = preset is None

    async def _apply_preset(self, interaction: discord.Interaction, preset: str) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(
            self.bot.db, session.message_id, draft={"preset": preset, **_edited_marks(session.draft, "preset")}
        )
        draft = session.draft if session else {"preset": preset}
        await interaction.response.edit_message(embed=step1_embed(draft), view=Step1View(self.bot, preset=preset))

    @discord.ui.button(label="🟢 ゆるめ", style=discord.ButtonStyle.secondary, custom_id="setup:preset:relaxed", row=0)
    async def preset_relaxed(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._apply_preset(interaction, "relaxed")

    @discord.ui.button(label="🟡 標準", style=discord.ButtonStyle.secondary, custom_id="setup:preset:standard", row=0)
    async def preset_standard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._apply_preset(interaction, "standard")

    @discord.ui.button(label="🔴 厳格", style=discord.ButtonStyle.secondary, custom_id="setup:preset:strict", row=0)
    async def preset_strict(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._apply_preset(interaction, "strict")

    @discord.ui.button(
        label="🧪 お試し監視を切り替え",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dryrun:toggle",
        row=1,
    )
    async def toggle_dry_run(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        new_value = not bool(session.draft.get("dry_run", tuning.DEFAULT_DRY_RUN))
        # トグル時の早すぎる拒否はしない（同じ操作で隔離ロールを外す場合もあるため）。
        # 管理者限定と隔離ロールの再検証は、保存時の `_dry_run_disable_problem` と
        # `update_settings` のトランザクション内で行う。
        session = await setup_sessions.update(
            self.bot.db, session.message_id, draft={"dry_run": new_value, **_edited_marks(session.draft, "dry_run")}
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(
            embed=step1_embed(draft), view=Step1View(self.bot, preset=draft.get("preset"))
        )

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.primary, custom_id="setup:preset:next", row=1)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        if not session.draft.get("preset"):
            await interaction.response.send_message(
                embed=error_embed("プリセットを選んでください", "3 つのプリセットから 1 つ選ぶと次へ進めます。"),
                ephemeral=True,
            )
            return
        if session.draft.get("edit_mode"):
            await _show_dashboard(interaction, self.bot, session)
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="log")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step2_embed(draft), view=Step2View(self.bot))


# --------------------------------------------------------------------------- #
# Step 2
# --------------------------------------------------------------------------- #
class Step2View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.log_select = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text],
            custom_id="setup:log:select",
            placeholder="ログチャンネルを選択",
            min_values=1,
            max_values=1,
            row=0,
        )
        self.log_select.callback = self._on_select
        self.add_item(self.log_select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        channel_id = self.log_select.values[0].id
        channel = interaction.guild.get_channel(channel_id)
        if channel is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "ログチャンネルを設定できません", "チャンネルが見つかりません。もう一度選び直してください。"
                ),
                ephemeral=True,
            )
            return
        # 公開チャンネルを送信先にすると、チケットの会話ログや処罰の記録が全員に見える。
        if problem := private_log_channel_problem(channel, interaction.guild, interaction.guild.me):
            await interaction.response.send_message(
                embed=error_embed("このチャンネルはログ送信先に使えません", problem), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"log_channel_id": channel_id, **_edited_marks(session.draft, "log_channel_id")},
        )
        draft = session.draft if session else {}
        embed = step2_embed(draft)
        field(
            embed, "🔒 非公開チェック", "✅ 非公開（`@everyone` は閲覧できません）。Bot も投稿できます。", inline=False
        )
        await interaction.response.edit_message(embed=embed, view=Step2View(self.bot))

    @discord.ui.button(
        label="✨ #mod-log を自動作成",
        style=discord.ButtonStyle.success,
        custom_id="setup:log:create",
        row=1,
    )
    async def create_log(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        # Discord API の作成処理の前に応答を defer する（3 秒タイムアウト対策）。
        await interaction.response.defer()
        guild = interaction.guild
        record_retry = False
        record_retry_failed = False
        existing = discord.utils.get(guild.text_channels, name=tuning.MOD_LOG_CHANNEL_NAME)
        if existing is not None:
            # 既存の `#mod-log` が公開のままなら再利用しない（会話ログが全員に見えるため）。
            if problem := private_log_channel_problem(existing, guild, guild.me):
                await interaction.edit_original_response(
                    embed=error_embed(
                        "既存の #mod-log は再利用できません",
                        f"{problem}\n\n"
                        "既存のチャンネルの権限を直すか、上のセレクトから別の非公開チャンネルを選んでください。",
                    )
                )
                return
            channel = existing
        else:
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
            }
            if guild.me is not None:
                overwrites[guild.me] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, embed_links=True
                )
            try:
                channel = await guild.create_text_channel(tuning.MOD_LOG_CHANNEL_NAME, overwrites=overwrites)
            except discord.Forbidden:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "ログチャンネルを作成できません",
                        "Bot に「チャンネルの管理」権限がありません。セレクトから既存のチャンネルを選んでください。",
                    )
                )
                return
            except discord.HTTPException:
                logger.exception("ログチャンネルの作成に失敗しました")
                await interaction.edit_original_response(
                    embed=error_embed("ログチャンネルを作成できません", "時間をおいて、もう一度お試しください。")
                )
                return
            # 作ったものは名前ではなく ID で記録する（後から名前を変えても同じものとして扱う）。
            try:
                await setup_state.record_asset(
                    self.bot.db,
                    guild.id,
                    kind=setup_state.KIND_LOG_CHANNEL,
                    asset_id=channel.id,
                    name=channel.name,
                    created_by=interaction.user.id,
                )
            except Exception:
                logger.exception("作成したログチャンネルを記録できませんでした guild=%s", guild.id)
                # 記録だけ失敗したときは、次に保存するときに記録し直せるよう控えておく。
                # 控えられたかを確かめ、控えられていないのに「自動で直る」と案内しない。
                record_retry = await _remember_pending_asset(
                    self.bot,
                    session,
                    kind=setup_state.KIND_LOG_CHANNEL,
                    asset_id=channel.id,
                    name=channel.name,
                    created_by=interaction.user.id,
                )
                record_retry_failed = not record_retry
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"log_channel_id": channel.id, **_edited_marks(session.draft, "log_channel_id")},
        )
        draft = session.draft if session else {}
        embed = step2_embed(draft)
        if record_retry_failed:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "チャンネルは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "自動での記録し直しもできませんでした（記録が無くても、この設定はそのまま使えます）。",
                inline=False,
            )
        elif record_retry:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "チャンネルは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "次に保存するときに自動で記録し直します（記録できなくても、この設定はそのまま使えます）。",
                inline=False,
            )
        await interaction.edit_original_response(embed=embed, view=Step2View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:log:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="preset")
        draft = session.draft if session else {}
        await interaction.response.edit_message(
            embed=step1_embed(draft), view=Step1View(self.bot, preset=draft.get("preset"))
        )

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.primary, custom_id="setup:log:next", row=2)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        if not session.draft.get("log_channel_id"):
            await interaction.response.send_message(
                embed=error_embed("ログチャンネルを選んでください", "セレクトか自動作成ボタンで設定してください。"),
                ephemeral=True,
            )
            return
        if session.draft.get("edit_mode"):
            await _show_dashboard(interaction, self.bot, session)
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="roles")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))


# --------------------------------------------------------------------------- #
# Step 3
# --------------------------------------------------------------------------- #
class Step3View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.admin_select = discord.ui.RoleSelect(
            custom_id="setup:role:admin",
            placeholder="管理者/Mod ロールを選択（複数可）",
            min_values=1,
            max_values=5,
            row=0,
        )
        self.admin_select.callback = self._on_admin
        self.add_item(self.admin_select)
        self.exempt_select = discord.ui.RoleSelect(
            custom_id="setup:role:exempt",
            placeholder="除外ロールを選択（空でも可）",
            min_values=0,
            max_values=10,
            row=1,
        )
        self.exempt_select.callback = self._on_exempt
        self.add_item(self.exempt_select)

    async def _on_admin(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        role_ids = [role.id for role in self.admin_select.values]
        problem = [
            f"{role.name}: {reason}"
            for role in self.admin_select.values
            if (reason := _reference_role_problem(interaction.guild, role, interaction.user))
        ]
        if problem:
            await interaction.response.send_message(
                embed=error_embed("ロールを設定できません", "\n".join(problem)), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"admin_role_ids": role_ids, **_edited_marks(session.draft, "admin_role_ids")},
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))

    async def _on_exempt(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        role_ids = [role.id for role in self.exempt_select.values]
        problem = [
            f"{role.name}: {reason}"
            for role in self.exempt_select.values
            if (reason := _reference_role_problem(interaction.guild, role, interaction.user))
        ]
        if problem:
            await interaction.response.send_message(
                embed=error_embed("ロールを設定できません", "\n".join(problem)), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"exempt_role_ids": role_ids, **_edited_marks(session.draft, "exempt_role_ids")},
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:roles:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="log")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step2_embed(draft), view=Step2View(self.bot))

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.primary, custom_id="setup:roles:next", row=2)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        if not session.draft.get("admin_role_ids"):
            await interaction.response.send_message(
                embed=error_embed("管理者/Mod ロールを選んでください", "少なくとも 1 つ選択してください。"),
                ephemeral=True,
            )
            return
        if session.draft.get("edit_mode"):
            await _show_dashboard(interaction, self.bot, session)
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="quarantine")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step4_embed(draft), view=Step4View(self.bot))


# --------------------------------------------------------------------------- #
# Step 4
# --------------------------------------------------------------------------- #
class Step4View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.quarantine_select = discord.ui.RoleSelect(
            custom_id="setup:role:quarantine",
            placeholder="隔離ロールを選択（任意）",
            min_values=1,
            max_values=1,
            row=0,
        )
        self.quarantine_select.callback = self._on_select
        self.add_item(self.quarantine_select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        role_id = self.quarantine_select.values[0].id
        role = interaction.guild.get_role(role_id)
        if role is not None and (
            reason := role_assign_problem(interaction.guild, role, actor=interaction.user, allow_dangerous=False)
        ):
            await interaction.response.send_message(embed=error_embed("隔離ロールに使えません", reason), ephemeral=True)
            return
        groups = await _draft_role_groups(self.bot, interaction.guild.id, session.draft, quarantine=role_id)
        if groups is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "隔離ロールを選べませんでした",
                    "設定を読み込めませんでした。時間をおいて、もう一度選んでください。",
                ),
                ephemeral=True,
            )
            return
        if role is not None and (overlap_problem(groups)):
            await interaction.response.send_message(
                embed=error_embed(
                    "隔離ロールに使えません",
                    "このロールは管理者/Mod または除外ロールに指定されています。別のロールを選んでください。",
                ),
                ephemeral=True,
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"quarantine_role_id": role_id, **_edited_marks(session.draft, "quarantine_role_id")},
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step4_embed(draft), view=Step4View(self.bot))

    @discord.ui.button(
        label="🛡️ 隔離ロールを自動作成",
        style=discord.ButtonStyle.success,
        custom_id="setup:quarantine:create",
        row=1,
    )
    async def create_role(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        # Discord API の作成処理の前に応答を defer する。
        await interaction.response.defer()
        guild = interaction.guild
        record_retry = False
        record_retry_failed = False
        existing = discord.utils.get(guild.roles, name=tuning.QUARANTINE_ROLE_NAME)
        created = False
        if existing is not None:
            # 同名のロールは中身を確かめてから再利用する（危険な権限・非公開チャンネルの閲覧・
            # Bot の階層・実行者より上のロール・管理者/除外ロールとの重なり）。
            groups = await _draft_role_groups(self.bot, interaction.guild.id, session.draft, quarantine=existing.id)
            if groups is None:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "隔離ロールを作成できませんでした",
                        "設定を読み込めませんでした。時間をおいて、もう一度お試しください。",
                    )
                )
                return
            problems = [
                f"{existing.mention}: {reason}"
                for reason in (
                    role_assign_problem(guild, existing, actor=interaction.user, allow_dangerous=False),
                    overlap_problem(groups),
                )
                if reason
            ]
            if problems:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "既存の同名ロールは隔離ロールに使えません",
                        "\n".join(problems)
                        + "\n\n権限を直すか、上のセレクトから別のロールを選ぶか、スキップしてください。",
                    )
                )
                return
            role = existing
        else:
            try:
                role = await guild.create_role(
                    name=tuning.QUARANTINE_ROLE_NAME,
                    permissions=discord.Permissions(send_messages=False, send_messages_in_threads=False),
                    reason="Moriq の /setup による隔離ロール作成",
                )
            except discord.Forbidden:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "隔離ロールを作成できません",
                        "Bot に「ロールの管理」権限がありません。セレクトから既存のロールを選ぶか、スキップしてください。",
                    )
                )
                return
            except discord.HTTPException:
                logger.exception("隔離ロールの作成に失敗しました")
                await interaction.edit_original_response(
                    embed=error_embed("隔離ロールを作成できません", "時間をおいて、もう一度お試しください。")
                )
                return
            created = True
        if created:
            # 作ったものは名前ではなく ID で記録する（後から名前を変えても同じものとして扱う）。
            try:
                await setup_state.record_asset(
                    self.bot.db,
                    guild.id,
                    kind=setup_state.KIND_QUARANTINE_ROLE,
                    asset_id=role.id,
                    name=role.name,
                    created_by=interaction.user.id,
                )
            except Exception:
                logger.exception("作成した隔離ロールを記録できませんでした guild=%s", guild.id)
                # 記録だけ失敗したときは、次に保存するときに記録し直せるよう控えておく。
                # 控えられたかを確かめ、控えられていないのに「自動で直る」と案内しない。
                record_retry = await _remember_pending_asset(
                    self.bot,
                    session,
                    kind=setup_state.KIND_QUARANTINE_ROLE,
                    asset_id=role.id,
                    name=role.name,
                    created_by=interaction.user.id,
                )
                record_retry_failed = not record_retry
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"quarantine_role_id": role.id, **_edited_marks(session.draft, "quarantine_role_id")},
        )
        draft = session.draft if session else {}
        embed = step4_embed(draft)
        if record_retry_failed:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "隔離ロールは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "自動での記録し直しもできませんでした（記録が無くても、この設定はそのまま使えます）。",
                inline=False,
            )
        elif record_retry:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "隔離ロールは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "次に保存するときに自動で記録し直します（記録できなくても、この設定はそのまま使えます）。",
                inline=False,
            )
        await interaction.edit_original_response(embed=embed, view=Step4View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:quarantine:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="roles")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))

    @discord.ui.button(label="スキップ", style=discord.ButtonStyle.secondary, custom_id="setup:quarantine:skip", row=2)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._next(interaction, clear_quarantine=True)

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.success, custom_id="setup:quarantine:finish", row=2)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._next(interaction, clear_quarantine=False)

    async def _next(self, interaction: discord.Interaction, *, clear_quarantine: bool) -> None:
        """隔離ロールの選択を下書きに残したまま、Step 5（AI モデレーション）へ進む。"""
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        draft = dict(session.draft)
        if clear_quarantine:
            draft["quarantine_role_id"] = None
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            step="ai",
            draft={
                "quarantine_role_id": draft.get("quarantine_role_id"),
                # 隔離ロールを「外す」を選んだときだけ、この画面での選択として控える
                # （「次へ」だけ進んだときに、触っていない項目の保留理由を消さない）。
                **(_edited_marks(session.draft, "quarantine_role_id") if clear_quarantine else {}),
            },
        )
        if session is None:
            return
        if session.draft.get("edit_mode"):
            # ダッシュボードから開いた項目は、これまでどおり保存してダッシュボードへ戻る。
            await _show_dashboard(interaction, self.bot, session)
            return
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))


# --------------------------------------------------------------------------- #
# Step 5（AI モデレーション）
# --------------------------------------------------------------------------- #
class AiThresholdsModal(discord.ui.Modal, title="AI モデレーションのしきい値"):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None, custom_id="setup:ai:modal")
        self.bot = bot
        self.gray = discord.ui.TextInput(label="グレー帯のしきい値（1〜99）", max_length=2, required=True)
        self.out = discord.ui.TextInput(label="アウト帯のしきい値（1〜99）", max_length=2, required=True)
        self.gray_heat = discord.ui.TextInput(label="グレー帯の Heat 加算", max_length=6, required=True)
        self.out_heat = discord.ui.TextInput(label="アウト帯の Heat 加算", max_length=6, required=True)
        self.min_confidence = discord.ui.TextInput(label="確信度の下限（0〜1）", max_length=4, required=True)
        for item in (self.gray, self.out, self.gray_heat, self.out_heat, self.min_confidence):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await _load_session(interaction, self.bot)
        if session is None:
            return

        try:
            # 数値の規則は保存層（`services/guild_settings.py`）と同じものを使う。
            gray = check_ai_threshold(self.gray.value, field_name="グレー帯のしきい値")
            out = check_ai_threshold(self.out.value, field_name="アウト帯のしきい値")
            validate_ai_thresholds(gray, out)
            gray_heat = check_ai_heat(self.gray_heat.value, field_name="グレー帯の Heat")
            out_heat = check_ai_heat(self.out_heat.value, field_name="アウト帯の Heat")
            min_confidence = check_ai_confidence(self.min_confidence.value, field_name="確信度の下限")
        except ValueError as error:
            await interaction.response.send_message(
                embed=error_embed("入力が正しくありません", str(error)), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={
                "ai_gray_threshold": gray,
                "ai_out_threshold": out,
                "ai_gray_heat": gray_heat,
                "ai_out_heat": out_heat,
                "ai_min_confidence": min_confidence,
                **_edited_marks(
                    session.draft,
                    "ai_gray_threshold",
                    "ai_out_threshold",
                    "ai_gray_heat",
                    "ai_out_heat",
                    "ai_min_confidence",
                ),
            },
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step5_embed(draft), view=Step5View(self.bot))


class Step5View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.action_select = discord.ui.Select(
            custom_id="setup:ai:action",
            placeholder="アウト帯の処置を選ぶ",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="削除のみ", value="delete"),
                discord.SelectOption(label="削除＋警告", value="warn"),
                discord.SelectOption(label="削除＋タイムアウト", value="timeout"),
            ],
            row=2,
        )
        self.action_select.callback = self._on_action
        self.add_item(self.action_select)
        self.channel_select = discord.ui.ChannelSelect(
            custom_id="setup:ai:channels",
            placeholder="AI の対象外にするチャンネル（任意）",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=10,
            row=3,
        )
        self.channel_select.callback = self._on_channels
        self.add_item(self.channel_select)

    async def _draft(self, interaction: discord.Interaction):
        session = await _load_session(interaction, self.bot)
        return session

    @discord.ui.button(
        label="AI 監視を ON/OFF",
        style=discord.ButtonStyle.primary,
        custom_id="setup:ai:toggle",
        row=0,
    )
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        enabled = not bool(session.draft.get("ai_moderation_enabled", False))
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"ai_moderation_enabled": enabled, **_edited_marks(session.draft, "ai_moderation_enabled")},
        )
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    @discord.ui.button(
        label="AI ドライランを ON/OFF",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:ai:dryrun",
        row=0,
    )
    async def toggle_dry_run(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        dry_run = not bool(session.draft.get("ai_dry_run", True))
        session = await setup_sessions.update(
            self.bot.db, session.message_id, draft={"ai_dry_run": dry_run, **_edited_marks(session.draft, "ai_dry_run")}
        )
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    @discord.ui.button(
        label="しきい値を変更",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:ai:thresholds",
        row=1,
    )
    async def thresholds(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        draft = session.draft
        modal = AiThresholdsModal(self.bot)
        modal.gray.default = str(draft.get("ai_gray_threshold", 40))
        modal.out.default = str(draft.get("ai_out_threshold", 70))
        modal.gray_heat.default = str(draft.get("ai_gray_heat", 3.0))
        modal.out_heat.default = str(draft.get("ai_out_heat", 8.0))
        modal.min_confidence.default = str(draft.get("ai_min_confidence", 0.6))
        await interaction.response.send_modal(modal)

    async def _on_action(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        value = self.action_select.values[0]
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"ai_out_action": value, **_edited_marks(session.draft, "ai_out_action")},
        )
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    async def _on_channels(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={
                "ai_excluded_channel_ids": [channel.id for channel in self.channel_select.values],
                **_edited_marks(session.draft, "ai_excluded_channel_ids"),
            },
        )
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:ai:back", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="quarantine")
        await interaction.response.edit_message(embed=step4_embed(session.draft), view=Step4View(self.bot))

    @discord.ui.button(label="完了する ✅", style=discord.ButtonStyle.success, custom_id="setup:ai:finish", row=1)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """下書きを部分適用で保存してダッシュボードへ戻る（できなかった項目は理由を残す）。"""
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        await _finish_setup(interaction, self.bot, session)


# --------------------------------------------------------------------------- #
# 数値詳細 Modal
# --------------------------------------------------------------------------- #
class NumbersModal(discord.ui.Modal, title="数値詳細（暫定値の上書き）"):
    def __init__(self, bot: DiscordBot, settings: GuildSettings) -> None:
        super().__init__(timeout=None, custom_id="setup:numbers:modal")
        self.bot = bot
        overrides = settings.overrides or {}
        weights = {**tuning.HEAT_WEIGHTS, **(overrides.get("weights") or {})}
        thresholds = {
            **{
                stage: value * tuning.PRESET_MULTIPLIERS.get(settings.preset, 1.0)
                for stage, value in tuning.STANDARD_THRESHOLDS.items()
            },
            **(overrides.get("thresholds") or {}),
        }
        self.decay = discord.ui.TextInput(
            label="減衰量（Heat / 分）",
            default=str(overrides.get("decay_per_minute", tuning.HEAT_DECAY_PER_MINUTE)),
            required=True,
        )
        self.weight_input = discord.ui.TextInput(
            label="配点（招待,@everyone,大量メンション,絵文字,リンク）",
            default=",".join(str(weights.get(key, 0)) for key in _WEIGHT_KEYS),
            required=True,
        )
        self.threshold_input = discord.ui.TextInput(
            label="しきい値（削除,警告,タイムアウト,隔離,Kick,BAN）",
            default=",".join(str(round(thresholds.get(key, 0), 2)) for key in _THRESHOLD_KEYS),
            required=True,
        )
        self.add_item(self.decay)
        self.add_item(self.weight_input)
        self.add_item(self.threshold_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        try:
            decay = float(str(self.decay.value).strip())
            weights = [float(part) for part in str(self.weight_input.value).split(",")]
            thresholds = [float(part) for part in str(self.threshold_input.value).split(",")]
            if len(weights) != len(_WEIGHT_KEYS) or len(thresholds) != len(_THRESHOLD_KEYS):
                raise ValueError("個数が一致しません")
            for value in (decay, *weights, *thresholds):
                if not math.isfinite(value) or value < 0:
                    raise ValueError("0 以上の有限の数値にしてください")
            # 上限を設ける（しきい値の巨大化でアンチスパムを無効化・配点で即 BAN 化させない）。
            if decay > heat_service.MAX_DECAY_PER_MINUTE or any(value > heat_service.MAX_WEIGHT for value in weights):
                raise ValueError("上限を超えています")
            if any(value > heat_service.MAX_THRESHOLD for value in thresholds):
                raise ValueError("上限を超えています")
        except ValueError:
            # Python の例外文や入力値をそのまま Embed に出さない（固定の案内を返す）。
            await interaction.response.send_message(
                embed=error_embed(
                    "数値の形式が正しくありません",
                    "減衰量・配点・しきい値は、0 以上の数値をカンマ区切りで入力してください（個数も決められた数に合わせてください）。",
                ),
                ephemeral=True,
            )
            return
        overrides = {
            "decay_per_minute": decay,
            "weights": dict(zip(_WEIGHT_KEYS, weights, strict=True)),
            "thresholds": dict(zip(_THRESHOLD_KEYS, thresholds, strict=True)),
        }
        # 保存と集計の前に応答を確定させる（3 秒の期限切れで「保存できたのに失敗に見える」のを避ける）。
        await interaction.response.defer()
        try:
            await update_settings(self.bot.db, interaction.guild.id, overrides=overrides)
        except ValueError:
            # 不正値（しきい値の順序など）は保存せず、既存設定を維持する。
            await interaction.followup.send(
                embed=error_embed(
                    "数値を保存できませんでした",
                    "しきい値は 削除 → 警告 → タイムアウト → 隔離 → Kick → BAN の順に、同じか大きい数値にしてください。\n"
                    "既存の設定は変更していません。",
                ),
                ephemeral=True,
            )
            return
        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)


# --------------------------------------------------------------------------- #
# 司令塔（第 1 弾）: 機能チェックリスト・一括プリフライト・部分適用
# --------------------------------------------------------------------------- #
# 下書きの項目名（部分適用で「できなかった項目」を日本語で出す）。
_ITEM_LABELS: dict[str, str] = {
    "preset": "プリセット",
    "dry_run": "お試し監視（ドライラン）",
    "log_channel_id": "ログチャンネル",
    "admin_role_ids": "管理者/Mod ロール",
    "exempt_role_ids": "除外ロール",
    "quarantine_role_id": "隔離ロール",
    "ai_moderation_enabled": "AI 監視の ON/OFF",
    "ai_dry_run": "AI ドライラン",
    "ai_excluded_channel_ids": "AI の除外チャンネル",
    "ai_gray_threshold": "AI グレー帯しきい値",
    "ai_out_threshold": "AI アウト帯しきい値",
    "ai_gray_heat": "AI グレー帯 Heat",
    "ai_out_heat": "AI アウト帯 Heat",
    "ai_out_action": "AI アウト帯の処置",
    "ai_min_confidence": "AI 確信度の下限",
}


async def _safe_call(coro: Any, *, label: str, guild_id: int) -> Any:
    """読み取り 1 件の失敗で全体を止めない（できなかったことをログに残して `None`）。"""
    try:
        return await coro
    except Exception:
        logger.exception("%sを読めませんでした guild=%s", label, guild_id)
        return None


# ギルド単位の保存ロック（設定の適用から失敗理由の確定までを直列化する）。
_SETUP_LOCKS: dict[int, asyncio.Lock] = {}

# 記録に失敗した作成物をセッションに控える下書きのキー（設定項目ではない）。
PENDING_ASSET_KEY = "_pending_assets"
RETRY_KEYS_KEY = "_retry_keys"
"""前回の保存で保留になった項目（選び直して現在の値に戻したら、その理由だけを消す）。"""
EDITED_KEYS_KEY = "_edited_keys"
"""利用者がその画面で**実際に選んだ・変えた**項目。

`_goto()` は下書きに現在値を補うため、「下書きの値が現在と同じ」だけでは「選び直して
戻した」と言えない（触っていない項目まで保留理由が消える）。選択・変更のハンドラだけが
この印を付け、`_finish_setup_locked()` は印のある項目だけを「戻した」と判定する。
保存のたびに次の試行用の下書きを作るときは引き継がない（選択の記録は 1 回の試行のもの）。
"""


def _edited_marks(draft: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    """利用者が選んだ項目を下書きに控えるための差分（`setup_sessions.update()` に渡す）。"""
    return {EDITED_KEYS_KEY: sorted(set(draft.get(EDITED_KEYS_KEY) or []) | set(keys))}


def _setup_lock(guild_id: int) -> asyncio.Lock:
    """そのギルドの保存ロック（無ければ作る）。"""
    lock = _SETUP_LOCKS.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        _SETUP_LOCKS[guild_id] = lock
    return lock


def _pending_assets(draft: Mapping[str, Any]) -> list[dict[str, Any]]:
    """記録をやり直す作成物（`kind` と `asset_id` を持つものだけ）。"""
    value = draft.get(PENDING_ASSET_KEY) if isinstance(draft, Mapping) else None
    if not isinstance(value, list):
        return []
    return [
        dict(entry)
        for entry in value
        if isinstance(entry, Mapping) and entry.get("kind") in setup_state.KINDS and entry.get("asset_id")
    ]


async def _remember_pending_asset(
    bot: DiscordBot,
    session: Any,
    *,
    kind: str,
    asset_id: int,
    name: str,
    created_by: int | None,
) -> bool:
    """記録に失敗した作成物をセッションに控える（次の保存で記録し直す）。戻り値は控えられたか。

    作成済みの ID を控えるだけで、同名の既存資産を勝手に「Bot が作成した」と記録することはしない。
    """
    if session is None:
        return False
    pending = _pending_assets(session.draft)
    entry = {"kind": kind, "asset_id": int(asset_id), "name": str(name or ""), "created_by": created_by}
    if not any(item.get("kind") == kind and item.get("asset_id") == entry["asset_id"] for item in pending):
        pending.append(entry)
    try:
        # 戻り値を確かめ、**セッションに実際に控えられたときだけ**自動の再試行を案内する。
        updated = await setup_sessions.update(bot.db, session.message_id, draft={PENDING_ASSET_KEY: pending})
    except Exception:
        logger.exception("記録待ちの作成物を控えられませんでした kind=%s", kind)
        return False
    return updated is not None


async def _retry_pending_assets(bot: DiscordBot, guild: discord.Guild, session: Any) -> list[dict[str, Any]]:
    """控えておいた作成物の ID 記録をやり直し、**まだ残った作成物**を返す。"""
    pending = _pending_assets(session.draft)
    if not pending:
        return []
    remaining: list[dict[str, Any]] = []
    for entry in pending:
        try:
            await setup_state.record_asset(
                bot.db,
                guild.id,
                kind=str(entry["kind"]),
                asset_id=int(entry["asset_id"]),
                name=str(entry.get("name") or ""),
                created_by=entry.get("created_by"),
            )
        except Exception:
            logger.exception("作成した資産の記録をやり直せませんでした guild=%s kind=%s", guild.id, entry.get("kind"))
            remaining.append(entry)
    try:
        await setup_sessions.update(bot.db, session.message_id, draft={PENDING_ASSET_KEY: remaining})
    except Exception:
        # 控えを更新できなくても、**記録できた作成物を未記録として返さない**（利用者に
        # 「記録が残っています」と嘘を言わない）。記録できなかった分だけを返し、呼び出し側が
        # 結果の下書きに書き直す（古い控えはその下書きで置き換わる）。
        logger.exception("記録待ちの作成物を更新できませんでした guild=%s", guild.id)
    return remaining


def _channel_lookup(guild: discord.Guild) -> Any:
    """キャッシュからチャンネル（スレッドを含む）を引く関数（無ければ `None`）。"""
    getter = getattr(guild, "get_channel_or_thread", None)
    if getter is not None:
        return getter
    return getattr(guild, "get_channel", None)


async def _channel_and_post_present(
    guild: discord.Guild, channel_id: int, message_id: int
) -> tuple[bool | None, bool | None]:
    """`(チャンネルの実在, 投稿の実在)` を返す（`True` / `False`＝無い / `None`＝確認できず）。

    保存済みの ID があるだけでは、「投稿を削除しても完了に見える」ため、読み取りで確かめる。
    **キャッシュに無いことを「削除済み」と決めつけない**: REST で取りに行き、`NotFound` のとき
    だけ「無い」、権限不足（`Forbidden`）・一時エラーは「確認できず」（状態を変えない）にする。
    """
    lookup = _channel_lookup(guild)
    channel: Any = lookup(channel_id) if lookup is not None else None
    if channel is None:
        # キャッシュに無いだけのことがある（再起動直後・未購読のチャンネルなど）。
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.NotFound:
            # チャンネルが無ければ、そこに投稿もしようがない。
            return False, False
        except discord.Forbidden:
            logger.warning(
                "投稿を確認できませんでした（チャンネルを取得する権限がありません）guild=%s channel=%s",
                guild.id,
                channel_id,
            )
            return None, None
        except Exception:
            logger.warning("チャンネルを取得できませんでした guild=%s channel=%s", guild.id, channel_id, exc_info=True)
            return None, None
    try:
        await channel.fetch_message(message_id)
    except discord.NotFound:
        return True, False
    except Exception:
        logger.warning("投稿を確認できませんでした guild=%s channel=%s", guild.id, channel_id, exc_info=True)
        return True, None
    return True, True


async def _message_present(guild: discord.Guild, channel_id: int, message_id: int) -> bool | None:
    """投稿（認証パネル・チケットパネルなど）が実在するか（`True` / `False`＝削除済み / `None`＝確認できず）。"""
    _, present = await _channel_and_post_present(guild, channel_id, message_id)
    return present


async def _panel_states(guild: discord.Guild, panels: Iterable[Any], *, deep: bool) -> list[dict[str, Any]]:
    """パネルごとの `(投稿先, チャンネルの実在, 投稿の実在)` を返す（`deep=False` は実在を確かめない）。

    `deep=False` はダッシュボードの集計用で、投稿の実在確認（`fetch_message()`）をしない
    （キャッシュにあるチャンネルだけ `True`、それ以外は「確認できず」の `None`）。
    1 件ずつ直列に通信するため、画面を開くたびに最大 50 回待つことになり、保存の直後の
    描き直しまで遅くなる（`None` は「確認できず」で、削除とは区別する）。
    `deep=True`（チェックリストを明示的に開いたとき）は、**最後の 1 件まで確認する**。
    1 件でも残っていれば打ち切ると、その後に控えている削除・破損したパネルを見落とし、
    「壊れているものが 1 つでもあれば要対応」という判定に反する（1 件でも投稿が消えて
    いれば開けないため、正常なパネルがあっても「完了」にはできない）。

    **チャンネルの実在もパネルごとに返す**（`channel_present`）: 投稿の実在確認は REST で
    キャッシュ外のチャンネルも見るため、ギルドのチャンネル一覧（スナップショット）に無い
    だけのチャンネルを、判定側が「削除済み」と読み違えないようにする。
    """
    states: list[dict[str, Any]] = []
    lookup = _channel_lookup(guild)
    for panel in panels:
        entry: dict[str, Any] = {"channel_id": panel.channel_id, "present": None, "channel_present": None}
        states.append(entry)
        if not deep:
            # 通信はしない。キャッシュにあることだけを「実在」の根拠にする（無い＝未確認）。
            entry["channel_present"] = True if lookup is not None and lookup(panel.channel_id) is not None else None
            continue
        channel_present, present = await _channel_and_post_present(guild, panel.channel_id, panel.message_id)
        entry["channel_present"] = channel_present
        entry["present"] = present
    return states


async def _catalog_snapshot(bot: DiscordBot, guild: discord.Guild, *, deep: bool = True) -> dict[str, Any]:
    """機能チェックリスト・プリフライト用のスナップショットを作る。

    `services/` は `discord` を import しないため、ギルドのライブ状態（ロール・チャンネル・
    Bot の権限）と、各サービスの設定を `dict` にそろえて渡す（`cogs/ui.py` の
    `guild_validation_snapshot()` を Web と同じ形で使う）。
    """
    guild_id = guild.id
    settings = await get_settings(bot.db, guild_id)
    features: dict[str, dict[str, Any]] = {}

    logging_config = await _safe_call(
        audit_service.get_config(bot.db, guild_id), label="監査ログの設定", guild_id=guild_id
    )
    if logging_config is None:
        features["logging"] = {"unknown": True}
    if logging_config is not None:
        features["logging"] = {
            "configured": logging_config.updated_at is not None,
            "enabled": bool(logging_config.enabled),
            "log_channel_id": logging_config.log_channel_id,
            "retention_days": logging_config.retention_days,
        }

    level_config = await _safe_call(levels_service.get_config(bot.db, guild_id), label="レベル設定", guild_id=guild_id)
    if level_config is None:
        features["levels"] = {"unknown": True}
    if level_config is not None:
        rewards = await _safe_call(
            levels_service.rewards(bot.db, guild_id), label="レベル報酬ロール", guild_id=guild_id
        )
        if rewards is None:
            # 報酬ロールを読めなかったときは「報酬なし」ではなく「読めない」にする（誤って未登録に見せない）。
            features["levels"] = {"unknown": True}
        else:
            features["levels"] = {
                "configured": level_config.updated_at is not None,
                "enabled": bool(level_config.enabled),
                "reward_role_ids": [reward.role_id for reward in rewards],
            }

    welcome_config = await _safe_call(
        welcome_service.get_settings(bot.db, guild_id), label="ウェルカム設定", guild_id=guild_id
    )
    if welcome_config is None:
        features["welcome"] = {"unknown": True}
    if welcome_config is not None:
        features["welcome"] = {
            "configured": welcome_config.updated_at is not None,
            "enabled": bool(welcome_config.enabled),
            "channel_id": welcome_config.channel_id,
            "auto_role_ids": list(welcome_config.auto_role_ids),
        }

    verify_config = await _safe_call(
        verify_service.get_settings(bot.db, guild_id), label="認証パネルの設定", guild_id=guild_id
    )
    if verify_config is None:
        features["verify"] = {"unknown": True}
    if verify_config is not None:
        if (
            deep
            and verify_config.posted
            and verify_config.posted_channel_id is not None
            and verify_config.message_id is not None
        ):
            # 投稿済みでも、パネル（メッセージ）が削除されていればメンバーは押せない。
            # 実在確認はチェックリストを開いたとき（`deep=True`）だけ行う（ダッシュボードの
            # 集計・保存後の描き直しを Discord API の応答待ちに巻き込まない）。
            posted_present = await _message_present(guild, verify_config.posted_channel_id, verify_config.message_id)
        else:
            posted_present = None
        features["verify"] = {
            "configured": bool(verify_config.created_at or verify_config.updated_at or verify_config.verified_role_id),
            "enabled": bool(verify_config.enabled),
            "posted": verify_config.posted,
            "posted_channel_id": verify_config.posted_channel_id,
            "posted_present": posted_present,
            "mode": verify_config.mode,
            "verified_role_id": verify_config.verified_role_id,
            "unverified_role_id": verify_config.unverified_role_id,
        }

    tempvoice_config = await _safe_call(
        tempvoice_service.get_settings(bot.db, guild_id), label="自動ボイスチャンネルの設定", guild_id=guild_id
    )
    if tempvoice_config is None:
        features["tempvoice"] = {"unknown": True}
    if tempvoice_config is not None:
        features["tempvoice"] = {
            # 削除した設定は「意図的OFF」ではなく「未設定」として扱う（行は残るが使っていない）。
            "configured": bool(
                (tempvoice_config.updated_at or tempvoice_config.hub_channel_id) and not tempvoice_config.deleted_at
            ),
            "enabled": bool(tempvoice_config.enabled),
            "hub_channel_id": tempvoice_config.hub_channel_id,
            # 未指定ならハブと同じカテゴリ（指定があるときだけ実在を確かめる）。
            "category_id": tempvoice_config.category_id,
            "panel_channel_id": tempvoice_config.panel_channel_id,
        }

    starboard_config = await _safe_call(
        starboard_service.get_config(bot.db, guild_id), label="スターボードの設定", guild_id=guild_id
    )
    if starboard_config is None:
        features["starboard"] = {"unknown": True}
    if starboard_config is not None:
        allowed = await _safe_call(
            starboard_service.list_allowed(bot.db, guild_id), label="スターボードの転載元", guild_id=guild_id
        )
        if allowed is None:
            # 転載元の一覧を読めなかったときは「0 件（未登録）」ではなく「読めない」にする。
            features["starboard"] = {"unknown": True}
        else:
            features["starboard"] = {
                "configured": starboard_config.updated_at is not None,
                "enabled": bool(starboard_config.enabled),
                "board_channel_id": starboard_config.board_channel_id,
                "allowed_channels": len(allowed),
                # 許可行が残っていても削除・非公開になっていれば転載できない。
                "allowed_channel_ids": list(allowed),
            }

    sticky_config = await _safe_call(
        sticky_service.get_config(bot.db, guild_id), label="固定メッセージの設定", guild_id=guild_id
    )
    if sticky_config is None:
        features["sticky"] = {"unknown": True}
    if sticky_config is not None:
        stickies = await _safe_call(
            sticky_service.list_stickies(bot.db, guild_id), label="固定メッセージ", guild_id=guild_id
        )
        if stickies is None:
            # 一覧を読めなかったときは「0 件（未登録）」ではなく「未読」にする。
            features["sticky"] = {"unknown": True}
        else:
            features["sticky"] = {
                "configured": sticky_config.updated_at is not None,
                "enabled": bool(sticky_config.enabled),
                "count": len(stickies),
                # 停止中の項目は実行側が処理しないため、有効件数と分けて渡す。
                "active": sum(1 for sticky in stickies if sticky.active),
                "paused": sum(1 for sticky in stickies if not sticky.active),
            }

    backup_config = await _safe_call(
        backup_service.get_config(bot.db, guild_id), label="バックアップの設定", guild_id=guild_id
    )
    if backup_config is None:
        features["backup"] = {"unknown": True}
    if backup_config is not None:
        # ダッシュボードの集計は件数しか使わないので、本文（最大 2 MiB）を読まずに数える。
        count = await _safe_call(
            backup_service.count_snapshots(bot.db, guild_id), label="バックアップの件数", guild_id=guild_id
        )
        if count is None:
            # 件数を読めなかったときは「0 件（未設定）」ではなく「未読」にする。
            features["backup"] = {"unknown": True}
        else:
            features["backup"] = {
                "configured": backup_config.updated_at is not None,
                "auto_enabled": bool(backup_config.auto_enabled),
                "count": int(count),
            }

    panels = await _safe_call(
        tickets_service.list_all_panels(bot.db, guild_id), label="チケットパネル", guild_id=guild_id
    )
    if panels is None:
        # パネルを読めなかったときに「パネル 0 件（未設定）」と出さない（未読として扱う）。
        features["tickets"] = {"unknown": True}
    else:
        panel_states = await _panel_states(guild, panels, deep=deep)
        features["tickets"] = {
            "panels": len(panels),
            # 投稿先と投稿そのものが残っているか（メンバーが押せるか）まで確かめる。
            # **パネルごとに組で渡す**（別のパネルの投稿先と存在を組み合わせない）。
            "panel_channel_ids": list(dict.fromkeys(panel.channel_id for panel in panels)),
            "panels_detail": panel_states,
            # 旧来の単一フラグは `panels_detail` から導く（実在確認を二度行わない）。
            "panel_present": (
                True
                if any(entry.get("present") is True for entry in panel_states)
                else (None if any(entry.get("present") is None for entry in panel_states) else False)
            )
            if panels
            else None,
        }

    announcements = await _safe_call(
        announce_service.list_all(bot.db, guild_id), label="定期アナウンス", guild_id=guild_id
    )
    if announcements is None:
        # 登録を読めなかったときに「登録 0 件（未設定）」と出さない（未読として扱う）。
        features["announce"] = {"unknown": True}
    else:
        features["announce"] = {
            "total": len(announcements),
            "enabled": sum(1 for announcement in announcements if announcement.enabled),
            # 有効な登録の投稿先（削除・権限喪失に気付けるように、チェックリストで照合する）。
            "enabled_channel_ids": list(
                dict.fromkeys(announcement.channel_id for announcement in announcements if announcement.enabled)
            ),
        }

    # AI モデレーションが実際に動かせるか（鍵が無ければ ON でも判定しない）。鍵の値は渡さない。
    features["ai"] = {"available": bool(AiConfig.from_env().enabled)}

    exists = await _safe_call(has_settings(bot.db, guild_id), label="ギルド設定の有無", guild_id=guild_id)
    blocked = await _safe_call(
        setup_state.list_blocked(bot.db, guild_id), label="保存できなかった理由", guild_id=guild_id
    )
    assets = await _safe_call(
        setup_state.list_assets(bot.db, guild_id), label="作成したロール・チャンネル", guild_id=guild_id
    )
    live = guild_validation_snapshot(guild)
    return setup_catalog.build_snapshot(
        guild_id=guild_id,
        settings={
            "exists": bool(exists),
            "preset": settings.preset,
            "dry_run": bool(settings.dry_run),
            "log_channel_id": settings.log_channel_id,
            "admin_role_ids": list(settings.admin_role_ids),
            "exempt_role_ids": list(settings.exempt_role_ids),
            "quarantine_role_id": settings.quarantine_role_id,
            "ai_moderation_enabled": bool(settings.ai_moderation_enabled),
            "ai_dry_run": bool(settings.ai_dry_run),
            "ai_gray_threshold": settings.ai_gray_threshold,
            "ai_out_threshold": settings.ai_out_threshold,
            "anti_bot_add_enabled": bool(settings.anti_bot_add_enabled),
            "bot_webhook_guard_enabled": bool(settings.bot_webhook_guard_enabled),
            # Webhook の自動削除は `manage_webhooks` が要る（ON のときだけ権限を数える）。
            "webhook_auto_delete_enabled": bool(settings.webhook_auto_delete_enabled),
            # 監視除外のチャンネルは Webhook の自動削除もしない（診断で数えない）。
            "bot_guard_exempt_channel_ids": list(settings.bot_guard_exempt_channel_ids),
        },
        features=features,
        roles=live.get("roles") or [],
        channels=live.get("channels") or [],
        bot_permissions=int(live.get("bot_permissions") or 0),
        bot_top_role_position=live.get("bot_top_role_position"),
        assets=setup_state.assets_payload(assets or []),
        blocked=blocked or {},
        # 読み取れなかったものを「未設定」「記録なし」と混同しない（取得失敗は否定値と区別する）。
        settings_unknown=exists is None,
        assets_unknown=assets is None,
        blocked_unknown=blocked is None,
    )


async def _build_checklist(bot: DiscordBot, guild: discord.Guild, *, deep: bool = True) -> setup_catalog.Checklist:
    """機能チェックリストを作る（読み取りのみ・何度実行しても同じ）。

    `deep=False` は設定を変えたあとのダッシュボードの集計用で、投稿の実在確認のような
    通信を伴う確認をしない（未確認として扱い、削除とは区別する）。実在確認は、利用者が
    「📋 機能チェックリスト」を明示的に開いたとき（`deep=True`）に行う。
    """
    return setup_catalog.build_checklist(await _catalog_snapshot(bot, guild, deep=deep))


FEATURE_LINE_LIMIT = 300
"""チェックリスト 1 項目の上限（長いロール名で後ろの項目を押し出さない）。"""

CHECKLIST_FIELD_LIMIT = 950
"""1 フィールドに入れる上限（Discord の 1,024 文字より少し小さく取り、超える分は分割する）。"""


def _clip_text(text: str, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _feature_line(item: setup_catalog.FeatureItem) -> str:
    """チェックリストの 1 行（Embed のフィールドに収まる長さにまとめる）。

    左から順に切ると、長いロール名を含む詳細が上限を使い切って「できなかった理由」と
    「始め方」が消える。人の手が要る情報（始め方 → 理由）の枠を先に確保し、残りに詳細を収める。
    保留理由は最大 300 文字になり得るため、理由の枠も確保したうえで切り詰める。
    """
    head = f"{item.status_label} **{item.label}**（{item.requirement_label}）"
    hint = f"始め方: {item.spec.setup_hint}" if item.status is not setup_catalog.FeatureStatus.COMPLETE else ""
    reason = f"↳ {item.reason}" if item.reason else ""
    # 見出しだけで上限に達する場合は、後ろを載せる余白が無い（見出しは機能名なので優先する）。
    if hint and len(head) + 1 + len(hint) > FEATURE_LINE_LIMIT:
        hint = _clip_text(hint, max(0, FEATURE_LINE_LIMIT - len(head) - 1))
    reason_budget = FEATURE_LINE_LIMIT - len(head) - (1 + len(hint) if hint else 0) - 1
    if reason and len(reason) > reason_budget:
        reason = _clip_text(reason, max(0, reason_budget))
    detail_budget = (
        FEATURE_LINE_LIMIT - len(head) - (1 + len(hint) if hint else 0) - (1 + len(reason) if reason else 0) - 1
    )
    parts = [head]
    if item.detail and detail_budget > 0:
        parts.append(_clip_text(item.detail, detail_budget))
    if reason:
        parts.append(reason)
    if hint:
        parts.append(hint)
    return "\n".join(parts)


def _add_feature_fields(embed: discord.Embed, title: str, items: Iterable[setup_catalog.FeatureItem]) -> None:
    """分類の項目を、フィールドの文字数上限を超えないよう分割して入れる。

    長いロール名や理由で 1 フィールドが切り詰められ、後ろの項目（と「できなかった理由」）が
    見えなくなるのを避ける。分割したときは見出しに `(1/2)` を付ける。
    """
    chunks: list[list[str]] = [[]]
    size = 0
    for item in items:
        line = _feature_line(item)
        if chunks[-1] and size + len(line) + 1 > CHECKLIST_FIELD_LIMIT:
            chunks.append([])
            size = 0
        chunks[-1].append(line)
        size += len(line) + 1
    total = len(chunks)
    for index, lines in enumerate(chunks, start=1):
        name = title if total == 1 else f"{title} ({index}/{total})"
        field(embed, name, "\n".join(lines), inline=False)


def checklist_embed(checklist: setup_catalog.Checklist) -> discord.Embed:
    """機能チェックリストの Embed（完了・未設定・意図的OFF・権限不足・要手動対応を分けて出す）。

    ロックチャンネル名・ロール名（非公開の送信先を含む）が入るため、**この画面は
    実行した人だけに見える形（ephemeral）で開く**前提で作る（共有メッセージに診断結果を出さない）。
    """
    embed = info_embed(
        "📋 機能チェックリスト",
        "このサーバーで使える機能と、いまの状態です。**完了 / 未設定 / 意図的OFF / 権限不足 / 要手動対応** を"
        "別々に数えています（意図的に OFF にしたものは「未設定」と混ぜません）。\n"
        "危険な自動処置（AI モデレーション・不正 Bot 監視・ロックダウンなど）は**既定 OFF** で、"
        "ON にしない限り動きません。AI モデレーションは**ドライラン既定 ON** です。",
    )
    field(embed, "集計", checklist.summary(), inline=False)
    for category, items in checklist.by_category().items():
        _add_feature_fields(embed, setup_catalog.CATEGORY_LABELS.get(category, category), items)
    if checklist.read_problems:
        # 読めなかったものを「未設定」「記録なし」と混同させない（取得失敗を否定値に読み替えない）。
        field(
            embed,
            "⚠️ 確認できなかったもの",
            "\n".join(f"・{text}" for text in checklist.read_problems),
            inline=False,
        )
    if checklist.required_remaining:
        names = "・".join(f"`{item.label}`" for item in checklist.required_remaining)
        field(
            embed,
            "次にやること",
            f"必須の {names} がまだ完了していません。"
            "ダッシュボードの「🔁 最初からやり直す」からウィザードを開き直すか、"
            "各機能のコマンドで設定できます。",
            inline=False,
        )
    return embed


def preflight_embed(result: setup_preflight.PreflightResult) -> discord.Embed:
    """一括プリフライトの結果 Embed（読み取りだけで、設定は変えない）。"""
    embed = info_embed(
        "🩺 一括プリフライト",
        "Bot の権限・ロール階層・ログチャンネルの非公開性・`/setup` が作成したものの有無を"
        "まとめて確認しました。**この操作は何も変更していません**（読み取りのみ）。",
    )
    field(embed, "結果", result.summary(), inline=False)
    for check in result.checks:
        label = setup_preflight.STATUS_LABELS.get(check.status, check.status)
        field(embed, f"{label} {check.label}", check.detail, inline=False)
    if result.warnings:
        field(
            embed,
            "⚠️ 注意",
            "\n".join(f"・{text}" for text in result.warnings[:4]),
            inline=False,
        )
    return embed


class ChecklistView(discord.ui.View):
    """`/setup` ダッシュボードから開く機能チェックリスト（永続 View・実行者だけに見える画面）。

    ロール名や非公開チャンネル名を出すため、この画面は ephemeral（実行者だけ）で開く。
    共有メッセージ（ダッシュボード）には集計の件数だけを出す。
    """

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="🩺 一括プリフライトを実行",
        style=discord.ButtonStyle.primary,
        custom_id="setup:checklist:preflight",
        row=0,
    )
    async def preflight(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        # 既存の設定をまとめて読むため、先に応答を確定させる（3 秒の期限切れ対策）。
        await interaction.response.defer()
        try:
            # プリフライトは権限・ロール階層・ログチャンネル・作成物の診断だけで、投稿の
            # 実在（`fetch_message()`）を使わない。パネルが多いギルドでも Discord API の
            # 応答待ちにしないよう、浅い集計で作る（実在確認は「読み直す」で行う）。
            checklist = await _build_checklist(self.bot, interaction.guild, deep=False)
        except Exception:
            logger.exception("一括プリフライトに失敗しました guild=%s", interaction.guild.id)
            await interaction.edit_original_response(
                embed=error_embed(
                    "プリフライトを実行できませんでした",
                    "設定の一部を読めませんでした。時間をおいて、もう一度お試しください。",
                ),
                view=ChecklistView(self.bot),
            )
            return
        await interaction.edit_original_response(
            embed=preflight_embed(checklist.preflight), view=ChecklistView(self.bot)
        )

    @discord.ui.button(
        label="📋 チェックリストを読み直す",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:checklist:refresh",
        row=0,
    )
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        await interaction.response.defer()
        try:
            checklist = await _build_checklist(self.bot, interaction.guild)
        except Exception:
            logger.exception("機能チェックリストを作れませんでした guild=%s", interaction.guild.id)
            await interaction.edit_original_response(
                embed=error_embed(
                    "チェックリストを作れませんでした",
                    "設定の一部を読めませんでした。時間をおいて、もう一度お試しください。",
                ),
                view=ChecklistView(self.bot),
            )
            return
        await interaction.edit_original_response(embed=checklist_embed(checklist), view=ChecklistView(self.bot))

    @discord.ui.button(
        label="◀ ダッシュボードへ戻る",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:checklist:dashboard",
        row=1,
    )
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """ダッシュボードへ戻る（押下のたびに権限を再確認し、共有メッセージに診断結果を出さない）。"""
        if not await ensure_setup_operator(interaction):
            return
        await interaction.response.defer()
        # 戻り先は**この操作を行った人だけに見える**メッセージ（ephemeral）のままにし、
        # ロール名・非公開チャンネル名を含む診断結果を公開チャンネルへ出さない。
        # defer() の後は応答が「保留」で確定しているため、ここで例外を外へ出すと
        # interaction の失敗になるだけで、画面は診断結果を出したまま何も起きない。
        # 読めなかったときは、この操作をした人だけに見える形で理由と再試行の導線を返す。
        try:
            embed, view = await _dashboard_message(self.bot, interaction.guild)
        except Exception:
            logger.exception("ダッシュボードを表示できませんでした guild=%s", interaction.guild.id)
            await self._show_back_failure(interaction)
            return
        await interaction.edit_original_response(embed=embed, view=view)

    async def _show_back_failure(self, interaction: discord.Interaction) -> None:
        """ダッシュボードへ戻れなかったことを、押した人にだけ見える形で知らせる。

        この View の `◀ ダッシュボードへ戻る` をそのまま残すので、もう一度押せばやり直せる
        ことを本文で案内する（ephemeral のままなので、診断結果は公開チャンネルに出ない）。
        案内自体を送れなかった場合も例外にしない（interaction の失敗を重ねない）。
        """
        try:
            await interaction.edit_original_response(
                embed=error_embed(
                    "ダッシュボードを表示できませんでした",
                    "設定の一部を読めませんでした。時間をおいて、もう一度「◀ ダッシュボードへ戻る」を押してください。",
                ),
                view=ChecklistView(self.bot),
            )
        except Exception:
            logger.exception("ダッシュボードのエラー表示を更新できませんでした guild=%s", interaction.guild.id)


# --------------------------------------------------------------------------- #
# 完了ダッシュボード
# --------------------------------------------------------------------------- #
class DashboardView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="⚙️ 数値詳細(Modal)", style=discord.ButtonStyle.primary, custom_id="setup:dashboard:numbers", row=0
    )
    async def numbers(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        settings = await get_settings(self.bot.db, interaction.guild.id)
        await interaction.response.send_modal(NumbersModal(self.bot, settings))

    @discord.ui.button(
        label="💾 今すぐ構成バックアップ",
        style=discord.ButtonStyle.success,
        custom_id="setup:dashboard:backup",
        row=0,
    )
    async def backup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        # 保存と監査記録で 3 秒を超えても「失敗」に見えないよう、先に応答を保留する。
        await interaction.response.defer(ephemeral=True)
        try:
            snapshot = await create_snapshot(
                self.bot.db,
                guild_id=interaction.guild.id,
                payload=snapshot_payload(
                    interaction.guild,
                    exclude_channel_ids=await tempvoice_room_ids(self.bot.db, interaction.guild.id),
                ),
                created_by=interaction.user.id,
            )
        except BackupLimitReached as exc:
            await interaction.followup.send(
                embed=warning_embed("バックアップを作成できません", str(exc)), ephemeral=True
            )
            return
        except PayloadTooLarge as exc:
            await interaction.followup.send(embed=error_embed("バックアップを作成できません", str(exc)), ephemeral=True)
            return
        except Exception:
            logger.exception("構成バックアップを作成できませんでした guild=%s", interaction.guild.id)
            await interaction.followup.send(
                embed=error_embed("バックアップを作成できませんでした", "時間をおいて、もう一度やり直してください。"),
                ephemeral=True,
            )
            return
        # コマンドからの作成と同じ監査記録を残す（返信より先に。返信が失敗しても記録を失わない）。
        await record_created(
            self.bot.db,
            interaction.guild.id,
            snapshot,
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
        )
        await interaction.followup.send(
            embed=success_embed(
                "構成バックアップを保存しました",
                f"バックアップ ID: `{snapshot.id}`（{snapshot.kind_label}）\n"
                "一覧・詳細・削除は `/backup list` から行えます。",
            ),
            ephemeral=True,
        )

    @discord.ui.button(
        label="プリセット変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:preset", row=1
    )
    async def edit_preset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "preset")

    @discord.ui.button(label="ログCH変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:log", row=1)
    async def edit_log(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "log")

    @discord.ui.button(
        label="ロール変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:roles", row=2
    )
    async def edit_roles(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "roles")

    @discord.ui.button(
        label="隔離ロール変更",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:quarantine",
        row=2,
    )
    async def edit_quarantine(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "quarantine")

    @discord.ui.button(
        label="🤖 AI 設定変更",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:ai",
        row=2,
    )
    async def edit_ai(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "ai")

    @discord.ui.button(
        label="👁️ 一般コマンドの表示を切り替え",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:ephemeral",
        row=2,
    )
    async def toggle_ephemeral(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """一般向けコマンドの返信を「実行した人だけに表示」へ切り替える。

        `.!` プレフィックス実行は Discord の仕様上 ephemeral にできないため、
        その旨も Embed に明記する（切り替えはスラッシュコマンドだけに効く）。
        """
        if not await ensure_setup_operator(interaction):
            return
        # 設定の保存と集計の前に応答を確定させる（3 秒の期限切れで「押し直し」を誘発しない）。
        await interaction.response.defer()
        settings = await get_settings(self.bot.db, interaction.guild.id)
        await update_settings(
            self.bot.db,
            interaction.guild.id,
            ephemeral_public_commands=not settings.ephemeral_public_commands,
        )
        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)

    @discord.ui.button(
        label="🏆 レベル ON/OFF",
        style=discord.ButtonStyle.primary,
        custom_id="setup:dashboard:levels",
        row=3,
    )
    async def toggle_levels(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """レベル機能の ON/OFF を切り替える（`/levels toggle` と同じ権限と安全条件）。"""
        if not await ensure_setup_operator(interaction):
            return
        if not member_has_permission(interaction.user, "administrator"):
            await interaction.response.send_message(
                embed=error_embed(
                    "権限がありません",
                    "レベル機能の ON/OFF は `/levels toggle` と同じく管理者（Administrator）権限が必要です。",
                ),
                ephemeral=True,
            )
            return
        levels_cog = self.bot.get_cog("Levels")
        if levels_cog is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "操作できません",
                    "レベル機能が読み込まれていません。少し待ってから、もう一度お試しください。",
                ),
                ephemeral=True,
            )
            return
        # 設定の読み書きとバッファの破棄をレベル Cog のロックに任せる（フラッシュと競合させない）。
        # 反転先はロック内の最新の設定から決める（同時操作で変更を失わない）。
        await interaction.response.defer()
        before, after = await levels_cog.apply_enabled_change(
            interaction.guild.id,
            enabled=None,
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
        )
        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)
        note = f"レベル機能: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}"
        await interaction.followup.send(
            embed=(
                success_embed("🏆 レベル機能を切り替えました", note)
                if before != after
                else info_embed("変更はありません", note)
            ),
            ephemeral=True,
        )

    @discord.ui.button(
        label="👋 ウェルカム設定",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:welcome",
        row=3,
    )
    async def open_welcome(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        settings = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        await interaction.response.edit_message(
            embed=welcome_panel_embed(settings, interaction.guild), view=WelcomeSetupView(self.bot)
        )

    @discord.ui.button(
        label="📋 機能チェックリスト",
        style=discord.ButtonStyle.primary,
        custom_id="setup:dashboard:checklist",
        row=4,
    )
    async def open_checklist(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """機能ごとの状態（完了・未設定・意図的OFF・権限不足・要手動対応）とプリフライトを開く。

        ロール名・チャンネル名（非公開の送信先を含む）を含むため、**実行した人だけに見える**
        （ephemeral）画面で開く。ダッシュボードの共有メッセージは件数の集計だけを出す。
        """
        if not await ensure_setup_operator(interaction):
            return
        # `thinking=True` を付けて**新しい非公開の応答**を作る。付けないと discord.py は既存メッセージの
        # 更新として扱い、共有ダッシュボードの Embed を診断結果（ロール名・非公開チャンネル名）で
        # 置き換えてしまう（`ephemeral` が効かない）。
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            checklist = await _build_checklist(self.bot, interaction.guild)
        except Exception:
            logger.exception("機能チェックリストを作れませんでした guild=%s", interaction.guild.id)
            await interaction.edit_original_response(
                embed=error_embed(
                    "チェックリストを作れませんでした",
                    "設定の一部を読めませんでした。時間をおいて、もう一度お試しください。",
                ),
                view=ChecklistView(self.bot),
            )
            return
        await interaction.edit_original_response(embed=checklist_embed(checklist), view=ChecklistView(self.bot))

    @discord.ui.button(
        label="🔁 最初からやり直す", style=discord.ButtonStyle.danger, custom_id="setup:dashboard:restart", row=4
    )
    async def restart(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        settings = await get_settings(self.bot.db, interaction.guild.id)
        draft = _draft_from_settings(settings)
        draft["preset"] = None
        draft["edit_mode"] = False
        # 古い基準（`_settings_base` / `_ai_base`）を引き継がない。この画面を開いた時点の値で置き直す。
        draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
        draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
        session = await _get_or_create_session(interaction, self.bot)
        if session is None:
            return
        # 記録できていない作成物（作ったのに ID を残せなかったもの）だけは引き継ぐ。
        # 新しく作ったものを記録し直す機会を、やり直しで失わない。
        pending = _pending_assets(session.draft)
        if pending:
            draft[PENDING_ASSET_KEY] = pending
        # 置き換える（マージすると、前回の下書きの古い値が残る）。
        saved = await setup_sessions.replace_draft(self.bot.db, session.message_id, step="preset", draft=draft)
        if saved is None:
            # セッションを置き換えられなかった（完了処理と同時に押されたなど）。Step 1 を
            # 描いても次のボタンでセッションが見つからないため、開き直しを案内する。
            await interaction.response.send_message(
                embed=error_embed(
                    "最初からやり直せませんでした",
                    "画面の状態を保存できませんでした。時間をおいて、`/setup` から開き直してください。",
                ),
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(embed=step1_embed(draft), view=Step1View(self.bot, preset=None))

    async def _goto(self, interaction: discord.Interaction, step: str) -> None:
        if not await ensure_setup_operator(interaction):
            return
        settings = await get_settings(self.bot.db, interaction.guild.id)
        session = await _get_or_create_session(interaction, self.bot)
        if session is None:
            return
        draft = {**_draft_from_settings(settings), **session.draft, "edit_mode": True}
        draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
        draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
        session = await setup_sessions.update(self.bot.db, session.message_id, step=step, draft=draft)
        draft = session.draft if session else draft
        if step == "preset":
            embed, view = step1_embed(draft), Step1View(self.bot, preset=draft.get("preset"))
        elif step == "log":
            embed, view = step2_embed(draft), Step2View(self.bot)
        elif step == "roles":
            embed, view = step3_embed(draft), Step3View(self.bot)
        elif step == "ai":
            embed, view = step5_embed(draft), Step5View(self.bot)
        else:
            embed, view = step4_embed(draft), Step4View(self.bot)
        await interaction.response.edit_message(embed=embed, view=view)


# --------------------------------------------------------------------------- #
# ウェルカム設定（ダッシュボードから開く）
# --------------------------------------------------------------------------- #
class WelcomeMessagesModal(discord.ui.Modal, title="ウェルカムメッセージの文面"):
    def __init__(self, bot: DiscordBot, settings: welcome_service.WelcomeSettings) -> None:
        # `custom_id` は固定しない。discord.py は同じ `custom_id` の View/Modal を 1 つだけ保持するため、
        # 同時に開いた別の編集が後のインスタンスに置き換わり、送信内容が別のインスタンスへ届く。
        # インスタンスごとに一意な ID を自動生成させ、有限の寿命（`timeout`）を持たせる。
        super().__init__(timeout=WELCOME_MODAL_TIMEOUT_SECONDS)
        self.bot = bot
        # 開いた時点の値を控え、送信時に **変更された項目だけ** を保存する
        # （触っていない項目で、開いている間に別の管理者が変えた文面を古い値へ戻さない）。
        self._original_join = settings.join_message
        self._original_leave = settings.leave_message
        self.join_message = discord.ui.TextInput(
            label="入室メッセージ",
            default=settings.join_message,
            style=discord.TextStyle.paragraph,
            max_length=welcome_service.MAX_MESSAGE,
            required=True,
        )
        self.leave_message = discord.ui.TextInput(
            label="退室メッセージ",
            default=settings.leave_message,
            style=discord.TextStyle.paragraph,
            max_length=welcome_service.MAX_MESSAGE,
            required=True,
        )
        self.add_item(self.join_message)
        self.add_item(self.leave_message)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        if interaction.guild is None:
            return
        join_message = str(self.join_message.value)
        leave_message = str(self.leave_message.value)
        fields: dict[str, object] = {}
        if join_message != self._original_join:
            fields["join_message"] = join_message
        if leave_message != self._original_leave:
            fields["leave_message"] = leave_message
        # DB と監査記録の前に応答を保留する（3 秒の期限切れで「失敗」に見せない）。
        await interaction.response.defer()
        # 監査記録には「送信内容」ではなく、サービスがトランザクション内で確定した差分を使う
        # （正規化で同じ文面になった・別の管理者が先に同じ変更をした場合を「変更」と数えない）。
        committed: dict[str, tuple[object, object]] = {}
        try:
            if fields:
                # 文字数・空文字の検証はサービス層（`/welcome` と同じ規則）に任せる。
                updated = await welcome_service.update_settings(
                    self.bot.db, interaction.guild.id, changes=committed, **fields
                )
            else:
                updated = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        except ValueError as error:
            await interaction.followup.send(embed=error_embed("保存できません", str(error)), ephemeral=True)
            return
        labels = {"join_message": "入室メッセージ", "leave_message": "退室メッセージ"}
        changed = [labels[key] for key in committed if key in labels]
        if not changed:
            await self._edit_panel(interaction, updated)
            await interaction.followup.send(
                embed=info_embed("変更はありません", "文面は変わっていません。"), ephemeral=True
            )
            return
        await _record_setup_change(
            self.bot,
            interaction.guild,
            actor=interaction.user,
            changes=[f"ウェルカムの{'・'.join(changed)}の文面を変更"],
        )
        await self._edit_panel(interaction, updated)
        await interaction.followup.send(
            embed=success_embed("文面を保存しました", f"{'・'.join(changed)}を更新しました。"),
            ephemeral=True,
        )

    async def _edit_panel(self, interaction: discord.Interaction, settings: welcome_service.WelcomeSettings) -> None:
        """モーダルを開いた元のメッセージ（パネル）を更新する（defer 後はこちらを使う）。"""
        if interaction.guild is None or interaction.message is None:
            return
        try:
            await interaction.message.edit(
                embed=welcome_panel_embed(settings, interaction.guild), view=WelcomeSetupView(self.bot)
            )
        except discord.HTTPException:
            logger.warning("ウェルカム設定パネルを更新できませんでした guild=%s", interaction.guild.id)


class WelcomeSetupView(discord.ui.View):
    """`/setup` ダッシュボードから開くウェルカム設定（永続 View）。"""

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.channel_select = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text],
            custom_id="setup:welcome:channel",
            placeholder="通知チャンネルを選択",
            min_values=1,
            max_values=1,
            row=0,
        )
        self.channel_select.callback = self._on_channel
        self.add_item(self.channel_select)

    @discord.ui.button(
        label="ON / OFF",
        style=discord.ButtonStyle.primary,
        custom_id="setup:welcome:toggle",
        row=1,
    )
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        if interaction.guild is None:
            return
        current = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        problem = welcome_enable_problem(interaction, current)
        if problem:
            await interaction.response.send_message(embed=error_embed("有効にできません", problem), ephemeral=True)
            return
        # 「このロールなら再開してよい」と確認した範囲。反転トランザクション内でロールが
        # 増えていたら再開しない（確認していないロールを配らない）。
        approved = list(current.auto_role_ids) if not current.enabled and current.auto_role_ids else []
        # 設定の保存の前に応答を保留する（3 秒の期限切れで「失敗」に見せない）。
        await interaction.response.defer()
        # 反転はサービス側の 1 トランザクションで行う（読んでから反転すると同時操作で失われる）。
        # 変更前後の値もサービスが返す（commit 後の読み直しで別の操作の結果を混ぜない）。
        try:
            updated, was_enabled = await welcome_service.toggle_enabled(
                self.bot.db,
                interaction.guild.id,
                allow_role_resume=problem is None,
                approved_auto_role_ids=approved,
            )
        except ValueError as error:
            await interaction.followup.send(embed=error_embed("有効にできません", str(error)), ephemeral=True)
            return
        note = f"ウェルカム: {'ON' if was_enabled else 'OFF'} → {'ON' if updated.enabled else 'OFF'}"
        await _record_setup_change(self.bot, interaction.guild, actor=interaction.user, changes=[note])
        await interaction.edit_original_response(
            embed=welcome_panel_embed(updated, interaction.guild), view=WelcomeSetupView(self.bot)
        )
        body = note
        if updated.auto_role_ids:
            body += (
                "\n自動付与ロールが設定されているため、参加時のロール付与も再開します。"
                if updated.enabled
                else "\n自動付与ロールが設定されているため、その付与も停止します。"
            )
        if updated.enabled and updated.channel_id is None:
            body += "\n通知チャンネルが未設定のため、メッセージは送られません。上のセレクトで選んでください。"
        await interaction.followup.send(embed=success_embed("👋 ウェルカムを切り替えました", body), ephemeral=True)

    @discord.ui.button(
        label="✏️ 文面を編集",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:welcome:message",
        row=1,
    )
    async def edit_messages(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        settings = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        await interaction.response.send_modal(WelcomeMessagesModal(self.bot, settings))

    @discord.ui.button(
        label="◀ ダッシュボードへ戻る",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:welcome:back",
        row=2,
    )
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        # ダッシュボードの集計を読む前に応答を確定させる（3 秒の期限切れ対策）。
        await interaction.response.defer()
        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)

    async def _on_channel(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        if interaction.guild is None:
            return
        target = interaction.guild.get_channel(self.channel_select.values[0].id)
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("設定できません", "テキストチャンネルを選んでください。"), ephemeral=True
            )
            return
        if problem := channel_usable_problem(target, interaction.user):
            await interaction.response.send_message(embed=error_embed("設定できません", problem), ephemeral=True)
            return
        me = interaction.guild.me
        if me is not None:
            permissions = target.permissions_for(me)
            if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                await interaction.response.send_message(
                    embed=error_embed(
                        "設定できません",
                        f"Bot が {target.mention} に Embed を投稿できません"
                        "（閲覧・送信・埋め込みリンクの権限を確認してください）。",
                    ),
                    ephemeral=True,
                )
                return
        # 設定の保存の前に応答を保留する（3 秒の期限切れで「失敗」に見せない）。
        await interaction.response.defer()
        # 監査記録には、サービスがトランザクション内で確定した変更前後を使う。
        committed: dict[str, tuple[object, object]] = {}
        updated = await welcome_service.update_settings(
            self.bot.db, interaction.guild.id, changes=committed, channel_id=target.id
        )
        change = committed.get("channel_id")
        if change is None:
            await interaction.edit_original_response(
                embed=welcome_panel_embed(updated, interaction.guild), view=WelcomeSetupView(self.bot)
            )
            await interaction.followup.send(
                embed=info_embed("変更はありません", f"通知先はすでに {target.mention} です。"), ephemeral=True
            )
            return
        old_label = f"<#{change[0]}>" if change[0] else "未設定"
        await _record_setup_change(
            self.bot,
            interaction.guild,
            actor=interaction.user,
            changes=[f"ウェルカムの通知先: {old_label} → <#{target.id}>"],
        )
        await interaction.edit_original_response(
            embed=welcome_panel_embed(updated, interaction.guild), view=WelcomeSetupView(self.bot)
        )
        body = f"{target.mention} に送ります。"
        if not updated.enabled:
            body += "\n現在は OFF です。ON にするには「ON / OFF」を押してください。"
        await interaction.followup.send(embed=success_embed("通知チャンネルを設定しました", body), ephemeral=True)


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #
class Setup(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_load(self) -> None:
        self._views = [
            Step1View(self.bot),
            Step2View(self.bot),
            Step3View(self.bot),
            Step4View(self.bot),
            Step5View(self.bot),
            DashboardView(self.bot),
            ChecklistView(self.bot),
            WelcomeSetupView(self.bot),
        ]
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        # DB の接続状態にかかわらず、既存ボタンから操作できないよう View を止める。
        for view in self._views:
            view.stop()
        self._views.clear()
        if not self.bot.db.connected:
            return
        try:
            await setup_sessions.cleanup_old(self.bot.db)
        except Exception:  # noqa: BLE001 - 終了処理を止めない
            logger.exception("古いセットアップセッションの掃除に失敗しました")

    @commands.hybrid_command(name="setup", description="日本語ウィザードで Bot を初期設定します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def setup_command(self, ctx: commands.Context) -> None:
        await ctx.defer()
        configured = await has_settings(self.bot.db, ctx.guild.id)
        if configured:
            embed, view = await _dashboard_message(self.bot, ctx.guild)
            await ctx.send(embed=embed, view=view)
            return

        draft: dict[str, Any] = {"dry_run": tuning.DEFAULT_DRY_RUN, "preset": None}
        # 新規ウィザードでも、古い基準（以前のセッションの `_settings_base` / `_ai_base`）を
        # 引き継がず、開始時点の値を基準にする（触っていない項目を「変更」と読み違えない）。
        settings = await get_settings(self.bot.db, ctx.guild.id)
        draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
        draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
        # 先に View なしで送信し、セッションを保存してから操作を有効にする。
        message = await ctx.send(embed=step1_embed(draft))
        await setup_sessions.create(
            self.bot.db, message_id=message.id, guild_id=ctx.guild.id, step="preset", draft=draft
        )
        await message.edit(view=Step1View(self.bot, preset=None))


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Setup(bot))
