"""`/setup` 日本語ウィザードと完了ダッシュボード（永続 View）。

1 つのメッセージを編集して Step 1〜5（AI モデレーションは任意）→ ダッシュボードへ進む。
進行状態は `message.id` をキーに SQLite（setup_sessions）へ保存し、再起動後も続きから再開できる。
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from cogs.ui import (
    EPHEMERAL_SETTING_LABEL,
    channel_usable_problem,
    ensure_setup_operator,
    error_embed,
    field,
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
from services import heat as heat_service
from services import levels as levels_service
from services import logging as audit_service
from services import setup_sessions, tuning
from services import welcome as welcome_service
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
from services.role_validation import overlap_problem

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

# AI 設定として下書き・保存の対象になるキー（編集開始時の値との比較に使う）。
_AI_KEYS = (
    "ai_moderation_enabled",
    "ai_dry_run",
    "ai_excluded_channel_ids",
    "ai_gray_threshold",
    "ai_out_threshold",
    "ai_gray_heat",
    "ai_out_heat",
    "ai_out_action",
    "ai_min_confidence",
)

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


async def _dashboard_message(bot: DiscordBot, guild_id: int) -> tuple[discord.Embed, DashboardView]:
    """ダッシュボードの Embed と View を作る（レベル・ウェルカムの現在値も読む）。"""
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
    return dashboard_embed(settings, levels=levels, welcome=welcome), DashboardView(bot)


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


def _role_draft_problem(
    guild: discord.Guild,
    draft: dict[str, Any],
    actor: discord.abc.User | discord.Member,
    *,
    current: GuildSettings | None = None,
) -> str | None:
    """下書きのロール設定を保存前に検証する（変更された項目だけ）。

    参照用ロールは @everyone と実行者より上のロールを拒否し、隔離ロール（実際に付与する）
    は Bot の階層・`managed`・危険権限も検証する。未変更の値は、旧データが無効でも
    他の項目の保存を止めない。
    """
    problems: list[str] = []
    # 管理者/Mod・除外・隔離が同じロールを指さないこと（重なると隔離された本人が
    # モデレーター／免除者になる）。実際に変える項目が関わる重なりだけを問題にし、
    # 保存済みの旧データでプリセットなどの保存を止めない。
    groups = {
        "admin_role_ids": list(draft.get("admin_role_ids") or []),
        "exempt_role_ids": list(draft.get("exempt_role_ids") or []),
        "quarantine_role_id": [draft["quarantine_role_id"]] if draft.get("quarantine_role_id") else [],
    }
    if current is None:
        changed_roles = set(groups)
    else:
        changed_roles = {
            key
            for key, values, current_values in (
                ("admin_role_ids", groups["admin_role_ids"], current.admin_role_ids),
                ("exempt_role_ids", groups["exempt_role_ids"], current.exempt_role_ids),
                ("quarantine_role_id", groups["quarantine_role_id"], [current.quarantine_role_id]),
            )
            if set(values) != set(current_values)
        }
    if changed_roles and (problem := overlap_problem(groups, changed=changed_roles)):
        problems.append(problem)
    for key, allow_dangerous in (
        ("admin_role_ids", True),
        ("exempt_role_ids", True),
        ("quarantine_role_id", False),
    ):
        raw = draft.get(key)
        if current is not None and getattr(current, key) == raw:
            continue
        role_ids = [raw] if key == "quarantine_role_id" and raw else (raw or [])
        for role_id in role_ids:
            role = guild.get_role(int(role_id))
            if role is None:
                problems.append(f"`{role_id}`: ロールが見つかりません。")
                continue
            if key == "quarantine_role_id":
                if reason := role_assign_problem(guild, role, actor=actor, allow_dangerous=allow_dangerous):
                    problems.append(f"{role.mention}: {reason}")
            elif reason := _reference_role_problem(guild, role, actor):
                problems.append(f"{role.mention}: {reason}")
    # ドライランを OFF にする（隔離の実発動）経路は、隔離ロールが未変更でも再検証する。
    # 未変更の値は上の判定を素通りするため、ここで管理者限定＋危険ロール・重なりの確認を行う。
    if (
        current is not None
        and current.dry_run
        and not draft.get("dry_run", True)
        and (problem := _dry_run_disable_problem(guild, draft, actor, current))
    ):
        problems.append(problem)
    return "\n".join(problems) if problems else None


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
    draft: dict[str, Any],
    actor: discord.abc.User | discord.Member,
    current: GuildSettings,
) -> str | None:
    """ドライラン OFF（隔離を実発動）にする直前の確認（管理者限定 ＋ 隔離ロールの再検証）。

    `quarantine_role_id` を変えないままドライランだけを解除すると、これまでの「変更された値
    だけを検証する」判定を素通りしてしまう。設定済みの隔離ロールを、本番と同じ基準
    （危険な権限・チャンネル上書き・Bot 階層・admin/exempt との重なり）で再検証する。
    """
    quarantine_id = draft.get("quarantine_role_id", current.quarantine_role_id)
    if not quarantine_id:
        return None
    if not member_has_permission(actor, "administrator"):
        return "お試し監視（ドライラン）を OFF にして隔離を実発動するには管理者（Administrator）権限が必要です。"
    role = guild.get_role(int(quarantine_id))
    if role is None:
        return f"隔離ロール `{quarantine_id}` が見つかりません。隔離ロールを選び直してください。"
    if reason := role_assign_problem(guild, role, actor=actor, allow_dangerous=False):
        return f"本番（お試し監視 OFF）に切り替える前に隔離ロールを確認してください。\n{role.mention}: {reason}"

    def _draft_ids(key: str) -> list[int]:
        """下書きに無い項目だけ保存済みを使う（明示的な空配列は空のまま扱う）。"""
        value = draft.get(key, getattr(current, key))
        return list(value or [])

    groups = {
        "admin_role_ids": _draft_ids("admin_role_ids"),
        "exempt_role_ids": _draft_ids("exempt_role_ids"),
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
    return await update_settings(
        bot.db,
        guild_id,
        dry_run_disable_authorized=actor_is_admin,
        # この経路は呼び出し前に Bot のライブ状態（ギルドのロール）で検証済み。
        dry_run_disable_role_validated=True,
        # 検証した基準のログチャンネル（検証後に別の保存が直していれば上書きしない）。
        log_channel_checked_against=current.log_channel_id,
        **changes,
    )


async def _show_dashboard(interaction: discord.Interaction, bot: DiscordBot, session) -> None:
    """ダッシュボードからの項目編集を保存し、ダッシュボードへ戻る。"""
    draft = dict(session.draft)
    draft.pop("edit_mode", None)
    current = await get_settings(bot.db, interaction.guild.id)
    if problem := _role_draft_problem(interaction.guild, draft, interaction.user, current=current):
        await interaction.response.send_message(embed=error_embed("保存できません", problem), ephemeral=True)
        return
    if problem := _log_draft_problem(interaction.guild, draft, current):
        await interaction.response.send_message(embed=error_embed("保存できません", problem), ephemeral=True)
        return
    try:
        # ロールパネル・自動付与との重なり（サービス層の検査）でも保存を止め、
        # 下書きを残したまま理由を返す（修正してやり直せる）。
        await _apply_draft(
            bot,
            interaction.guild.id,
            draft,
            actor_is_admin=member_has_permission(interaction.user, "administrator"),
            current=current,
        )
    except ValueError as error:
        await interaction.response.send_message(embed=error_embed("保存できません", str(error)), ephemeral=True)
        return
    await setup_sessions.delete(bot.db, session.message_id)
    embed, view = await _dashboard_message(bot, interaction.guild.id)
    await interaction.response.edit_message(embed=embed, view=view)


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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"preset": preset})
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"dry_run": new_value})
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"log_channel_id": channel_id})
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"log_channel_id": channel.id})
        draft = session.draft if session else {}
        await interaction.edit_original_response(embed=step2_embed(draft), view=Step2View(self.bot))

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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"admin_role_ids": role_ids})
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"exempt_role_ids": role_ids})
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
        if role is not None and (
            overlap_problem(
                {
                    "admin_role_ids": list(session.draft.get("admin_role_ids") or []),
                    "exempt_role_ids": list(session.draft.get("exempt_role_ids") or []),
                    "quarantine_role_id": [role_id],
                }
            )
        ):
            await interaction.response.send_message(
                embed=error_embed(
                    "隔離ロールに使えません",
                    "このロールは管理者/Mod または除外ロールに指定されています。別のロールを選んでください。",
                ),
                ephemeral=True,
            )
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"quarantine_role_id": role_id})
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
        existing = discord.utils.get(guild.roles, name=tuning.QUARANTINE_ROLE_NAME)
        if existing is not None:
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"quarantine_role_id": role.id})
        draft = session.draft if session else {}
        await interaction.edit_original_response(embed=step4_embed(draft), view=Step4View(self.bot))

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
            self.bot.db, session.message_id, step="ai", draft={"quarantine_role_id": draft.get("quarantine_role_id")}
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"ai_moderation_enabled": enabled})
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"ai_dry_run": dry_run})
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
        session = await setup_sessions.update(self.bot.db, session.message_id, draft={"ai_out_action": value})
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
            draft={"ai_excluded_channel_ids": [channel.id for channel in self.channel_select.values]},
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
        if not await ensure_setup_operator(interaction):
            return
        session = await self._draft(interaction)
        if session is None:
            return
        draft = dict(session.draft)
        draft.pop("edit_mode", None)
        current = await get_settings(self.bot.db, interaction.guild.id)
        if _ai_changes(draft, current) and not member_has_permission(interaction.user, "administrator"):
            await interaction.response.send_message(
                embed=error_embed(
                    "保存できません",
                    "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。",
                ),
                ephemeral=True,
            )
            return
        if problem := _role_draft_problem(interaction.guild, draft, interaction.user, current=current):
            await interaction.response.send_message(embed=error_embed("保存できません", problem), ephemeral=True)
            return
        if problem := _log_draft_problem(interaction.guild, draft, current):
            await interaction.response.send_message(embed=error_embed("保存できません", problem), ephemeral=True)
            return
        try:
            await _apply_draft(
                self.bot,
                interaction.guild.id,
                draft,
                actor_is_admin=member_has_permission(interaction.user, "administrator"),
                current=current,
            )
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("保存できません", str(error)), ephemeral=True)
            return
        await setup_sessions.delete(self.bot.db, session.message_id)
        embed, view = await _dashboard_message(self.bot, interaction.guild.id)
        await interaction.response.edit_message(embed=embed, view=view)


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
        try:
            await update_settings(self.bot.db, interaction.guild.id, overrides=overrides)
        except ValueError:
            # 不正値（しきい値の順序など）は保存せず、既存設定を維持する。
            await interaction.response.send_message(
                embed=error_embed(
                    "数値を保存できませんでした",
                    "しきい値は 削除 → 警告 → タイムアウト → 隔離 → Kick → BAN の順に、同じか大きい数値にしてください。\n"
                    "既存の設定は変更していません。",
                ),
                ephemeral=True,
            )
            return
        embed, view = await _dashboard_message(self.bot, interaction.guild.id)
        await interaction.response.edit_message(embed=embed, view=view)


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
        settings = await get_settings(self.bot.db, interaction.guild.id)
        await update_settings(
            self.bot.db,
            interaction.guild.id,
            ephemeral_public_commands=not settings.ephemeral_public_commands,
        )
        embed, view = await _dashboard_message(self.bot, interaction.guild.id)
        await interaction.response.edit_message(embed=embed, view=view)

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
        embed, view = await _dashboard_message(self.bot, interaction.guild.id)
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
        label="🔁 最初からやり直す", style=discord.ButtonStyle.danger, custom_id="setup:dashboard:restart", row=4
    )
    async def restart(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        settings = await get_settings(self.bot.db, interaction.guild.id)
        draft = _draft_from_settings(settings)
        draft["preset"] = None
        draft["edit_mode"] = False
        session = await _get_or_create_session(interaction, self.bot)
        if session is None:
            return
        await setup_sessions.update(self.bot.db, session.message_id, step="preset", draft=draft)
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
        embed, view = await _dashboard_message(self.bot, interaction.guild.id)
        await interaction.response.edit_message(embed=embed, view=view)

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
            embed, view = await _dashboard_message(self.bot, ctx.guild.id)
            await ctx.send(embed=embed, view=view)
            return

        draft: dict[str, Any] = {"dry_run": tuning.DEFAULT_DRY_RUN, "preset": None}
        # 先に View なしで送信し、セッションを保存してから操作を有効にする。
        message = await ctx.send(embed=step1_embed(draft))
        await setup_sessions.create(
            self.bot.db, message_id=message.id, guild_id=ctx.guild.id, step="preset", draft=draft
        )
        await message.edit(view=Step1View(self.bot, preset=None))


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Setup(bot))
