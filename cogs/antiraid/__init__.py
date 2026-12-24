"""荒らし対策（Heat 式アンチスパム・アンチレイド・Anti-Nuke・不正 Bot/Webhook 監視）— `cogs.antiraid` パッケージ。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `AntiRaid` Cog 本体（状態の初期化・永続 View の登録・定期タスクの開始と解除）
- `base.py` — Mixin が共有する状態属性と、Mixin 間で呼び合うメソッドの型宣言
- `constants.py` — Heat の段階ラベル・監視処置の表示名・`/antibot` の案内文
- `helpers.py` — 共通ヘルパー（単調時計・payload の読み取り・メッセージ判定・ID 解析）
- `embeds.py` — 通知 Embed ビルダー（個人検知・AI 検知・分散スパム・`/antibot status`）
- `views_release.py` — 検知ログの「誤検知として解除」永続 View
- `panic.py` — 緊急ロックダウン（`/panic`・確認/解除パネル・権限の復元・解除処理）
- `slowmode_restore.py` — 一時スローモードの自動復元タスクと履歴の掃除
- `notifications.py` — 共通通知（検知ログの送信・処罰内容の DM・招待コードの取得）
- `bot_add_guard.py` — 不正な Bot 追加の監視（実行者特定・許可判定・Bot 停止と実行者への処置）
- `webhook_guard.py` — 外部 Bot・Webhook の投稿監視（強いシグナル・削除・編集の追跡）
- `actions.py` — 段階的処置（警告・タイムアウト・隔離・キック・BAN）と隔離ロールの付与
- `ai_review.py` — AI モデレーション（Jev AI）による補助判定と帯に応じた処置
- `spam.py` — アンチスパム（個人単位の Heat 検知・分散スパム検知・AI への委譲）
- `join_guard.py` — アンチレイド（参加急増・JoinGate の判定と処置）
- `anti_nuke.py` — Anti-Nuke（監査ログの危険操作の検知・ロール剥離・タイムアウト・追加トリガー）
- `commands.py` — `/antibot`・`/antinuke`・`/antiraid status` のハイブリッドコマンド
- `filter.py` — NGワードフィルタ（`/filter` のコマンドとメッセージ受信時の判定）

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.antiraid` から参照していた名前の
再輸出（既存の import・テストとの互換）を担う。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cogs.ui import (
    ensure_action,
    ensure_moderator,
    error_embed,
    field,
    info_embed,
    member_has_permission,
    member_is_moderator,
    moderator_only,
    personal_reply,
    private_log_channel_problem,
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
    bot_guard,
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
from services.guild_settings import GuildSettings, get_settings, update_id_list, update_settings

from .cog import AntiRaid
from .constants import (
    _ANTIBOT_LIST_LABELS,
    _ANTIBOT_TOGGLE_LABELS,
    _ANTIBOT_USAGE,
    _AUDIT_ACTIONS,
    _CHANNEL_HISTORY_IDLE_SECONDS,
    _CROSS_ALERT_USER_LIMIT,
    _DM_STAGES,
    _EXTRA_AUDIT_ACTIONS,
    _GUARD_ACTION_LABELS,
    _STAGE_ACTIONS,
    _STAGE_LABELS,
    _describe_guard_actions,
)
from .embeds import (
    _ai_alert_embed,
    _alert_embed,
    _antibot_status_embed,
    _cross_spam_alert_embed,
    _format_detected_at,
    _ngword_alert_embed,
    _ngword_list_embed,
    _ngword_status_embed,
    _ngword_test_embed,
)
from .helpers import (
    _diff_map,
    _message_changed,
    _message_scan_text,
    _message_webhook_id,
    _monotonic,
    _parse_snowflake,
    _payload_id,
    _PayloadAuthor,
    _PayloadMessage,
    _permission_map,
    _value,
)
from .panic import (
    PanicConfirmView,
    PanicPanelView,
    _apply_panic_incident_actions,
    _clear_incident_actions,
    _clear_incident_actions_for_guild,
    _discord_paused_text,
    _discord_time_iso,
    _incident_labels,
    _incident_until_matches,
    _release_lockdown,
    _release_lockdown_with_result,
    _restore_channels,
)
from .views_release import DetectionReleaseView

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

__all__ = [
    "AntiRaid",
    "DetectionReleaseView",
    "GuildSettings",
    "PanicConfirmView",
    "PanicPanelView",
    "_ANTIBOT_LIST_LABELS",
    "_ANTIBOT_TOGGLE_LABELS",
    "_ANTIBOT_USAGE",
    "_AUDIT_ACTIONS",
    "_CHANNEL_HISTORY_IDLE_SECONDS",
    "_CROSS_ALERT_USER_LIMIT",
    "_DM_STAGES",
    "_EXTRA_AUDIT_ACTIONS",
    "_GUARD_ACTION_LABELS",
    "_PayloadAuthor",
    "_PayloadMessage",
    "_STAGE_ACTIONS",
    "_STAGE_LABELS",
    "_ai_alert_embed",
    "_alert_embed",
    "_antibot_status_embed",
    "_cross_spam_alert_embed",
    "_describe_guard_actions",
    "_diff_map",
    "_format_detected_at",
    "_message_changed",
    "_message_scan_text",
    "_message_webhook_id",
    "_monotonic",
    "_ngword_alert_embed",
    "_ngword_list_embed",
    "_ngword_status_embed",
    "_ngword_test_embed",
    "_parse_snowflake",
    "_payload_id",
    "_permission_map",
    "_apply_panic_incident_actions",
    "_release_lockdown",
    "_restore_channels",
    "_value",
    "ai_moderation",
    "antinuke",
    "antispam",
    "bot_guard",
    "detections",
    "ensure_action",
    "ensure_moderator",
    "error_embed",
    "field",
    "get_settings",
    "heat",
    "info_embed",
    "lockdown",
    "logger",
    "member_has_permission",
    "member_is_moderator",
    "moderation",
    "moderator_only",
    "personal_reply",
    "private_log_channel_problem",
    "punishment_notice",
    "raid",
    "role_channel_overwrite_problem",
    "role_hierarchy_problem",
    "role_is_dangerous",
    "slowmode",
    "success_embed",
    "timeutil",
    "tuning",
    "update_id_list",
    "update_settings",
    "view_state",
    "warning_embed",
    "_clear_incident_actions",
    "_clear_incident_actions_for_guild",
    "_discord_paused_text",
    "_discord_time_iso",
    "_incident_labels",
    "_incident_until_matches",
    "_release_lockdown_with_result",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.antiraid` をロードする）。"""
    await bot.add_cog(AntiRaid(bot))
