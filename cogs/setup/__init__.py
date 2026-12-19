"""`/setup` の 7 ページ設定（永続 View）— `cogs.setup` パッケージ。

1 つのメッセージを編集して Page 1〜7 を「◀ 前へ / 次へ ▶」で往復する。
進行状態は `message.id` をキーに SQLite（setup_sessions）へ保存し、再起動後も続きから再開できる。
旧ダッシュボードの `custom_id` は `views_pages.LegacyDashboardView` が受け、新しいページへ案内する。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `Setup` Cog（`/setup` コマンド・永続 View の登録と解除）
- `constants.py` — ラベル・下書きキー・部分適用の名前
- `embeds.py` — Embed ビルダー（Page 1〜7・部分適用結果・チェックリスト）
- `sessions.py` — セッション・下書き変換・保存ロック・記録待ちの作成物
- `validation.py` — 下書きの検証（ロール・ログチャンネル・ドライラン・AI 権限・ウェルカム再開）
- `apply.py` — Discord API 適用アダプター（変わった項目だけの保存・部分適用）
- `orchestrator.py` — 完了処理（部分適用の保存と Page 7 への帰還）
- `catalog.py` — 機能チェックリスト・一括プリフライト用スナップショットの組み立て
- `paging.py` — 7 ページの組み立てと「前へ/次へ」の共通ナビゲーション
- `views_wizard.py` / `views_ai.py` — Page 1〜4 / Page 5 の View と Modal
- `views_pages.py` — Page 6（便利機能）・Page 7（完了）・旧ダッシュボードの互換ハンドラ
- `views_checklist.py` — 機能チェックリスト・数値詳細 Modal
- `views_welcome.py` — ウェルカム設定の Modal と View
- `urls.py` — Web ダッシュボードの URL 解決

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.setup` から参照していた名前の
再輸出（既存の import・テストとの互換）を担う。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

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
from services import levels as levels_service
from services import logging as audit_service
from services import (
    settings_validation,
    setup_apply,
    setup_catalog,
    setup_preflight,
    setup_sessions,
    setup_state,
    tuning,
)
from services import starboard as starboard_service
from services import sticky as sticky_service
from services import tempvoice as tempvoice_service
from services import tickets as tickets_service
from services import verify as verify_service
from services import welcome as welcome_service
from services.ai_moderation import AiConfig
from services.backup import BackupLimitReached, PayloadTooLarge, create_snapshot, record_created
from services.guild_settings import GuildSettings, get_settings, has_settings, update_settings
from services.role_validation import overlap_problem, overlap_problems
from services.settings_validation import (
    check_ai_confidence,
    check_ai_heat,
    check_ai_threshold,
    validate_ai_thresholds,
)

from .apply import _apply_draft, _save_draft_partially
from .catalog import (
    _build_checklist,
    _catalog_snapshot,
    _channel_and_post_present,
    _channel_lookup,
    _message_present,
    _panel_states,
    _safe_call,
)
from .cog import Setup
from .constants import (
    _AI_KEYS,
    _AI_OUT_ACTION_LABELS,
    _BASE_KEYS,
    _ITEM_LABELS,
    _ROLE_KEYS,
    _SAVE_GROUP_KEYS,
    _THRESHOLD_KEYS,
    _WEIGHT_KEYS,
    EDITED_KEYS_KEY,
    PENDING_ASSET_KEY,
    PRESET_LABELS,
    PRESET_SUMMARIES,
    RETRY_KEYS_KEY,
    STEP_ORDER,
    WELCOME_MODAL_TIMEOUT_SECONDS,
    _changed_item_keys,
    _reasons_still_valid,
    _value_saved,
)
from .embeds import (
    CHECKLIST_FIELD_LIMIT,
    FEATURE_LINE_LIMIT,
    _add_feature_fields,
    _clip_text,
    _feature_line,
    _preset_line,
    checklist_embed,
    completion_embed,
    features_embed,
    partial_result_embed,
    preflight_embed,
    step1_embed,
    step2_embed,
    step3_embed,
    step4_embed,
    step5_embed,
    welcome_panel_embed,
)
from .orchestrator import _finish_setup, _finish_setup_locked, _setup_error_notice, _show_dashboard
from .sessions import (
    _SETUP_LOCKS,
    _ai_changes,
    _draft_from_settings,
    _drafts_apart,
    _edited_marks,
    _get_or_create_session,
    _load_session,
    _pending_assets,
    _record_setup_change,
    _remember_pending_asset,
    _retry_pending_assets,
    _same_draft,
    _session_not_found,
    _setup_lock,
)
from .validation import (
    _current_role_ids,
    _draft_role_groups,
    _dry_run_disable_problem,
    _item_problems,
    _log_draft_problem,
    _reference_role_problem,
    _role_item_problems,
    welcome_enable_problem,
)
from .views_ai import AiThresholdsModal, Step5View
from .views_checklist import ChecklistView, NumbersModal
from .views_pages import LegacyDashboardView, Step6View, Step7View
from .views_welcome import WelcomeMessagesModal, WelcomeSetupView
from .views_wizard import Step1View, Step2View, Step3View, Step4View

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

__all__ = [
    "CHECKLIST_FIELD_LIMIT",
    "EDITED_KEYS_KEY",
    "EPHEMERAL_SETTING_LABEL",
    "FEATURE_LINE_LIMIT",
    "PENDING_ASSET_KEY",
    "PRESET_LABELS",
    "PRESET_SUMMARIES",
    "RETRY_KEYS_KEY",
    "STEP_ORDER",
    "WELCOME_MODAL_TIMEOUT_SECONDS",
    "AiConfig",
    "AiThresholdsModal",
    "BackupLimitReached",
    "ChecklistView",
    "GuildSettings",
    "LegacyDashboardView",
    "NumbersModal",
    "PayloadTooLarge",
    "Setup",
    "Step1View",
    "Step2View",
    "Step3View",
    "Step4View",
    "Step5View",
    "Step6View",
    "Step7View",
    "WelcomeMessagesModal",
    "WelcomeSetupView",
    "_AI_KEYS",
    "_AI_OUT_ACTION_LABELS",
    "_BASE_KEYS",
    "_ITEM_LABELS",
    "_ROLE_KEYS",
    "_SAVE_GROUP_KEYS",
    "_SETUP_LOCKS",
    "_THRESHOLD_KEYS",
    "_WEIGHT_KEYS",
    "_add_feature_fields",
    "_ai_changes",
    "_apply_draft",
    "_build_checklist",
    "_catalog_snapshot",
    "_changed_item_keys",
    "_channel_and_post_present",
    "_channel_lookup",
    "_clip_text",
    "_current_role_ids",
    "_draft_from_settings",
    "_draft_role_groups",
    "_drafts_apart",
    "_dry_run_disable_problem",
    "_edited_marks",
    "_feature_line",
    "_finish_setup",
    "_finish_setup_locked",
    "_get_or_create_session",
    "_item_problems",
    "_load_session",
    "_log_draft_problem",
    "_message_present",
    "_panel_states",
    "_pending_assets",
    "_preset_line",
    "_reasons_still_valid",
    "_record_setup_change",
    "_reference_role_problem",
    "_remember_pending_asset",
    "_retry_pending_assets",
    "_role_item_problems",
    "_safe_call",
    "_same_draft",
    "_save_draft_partially",
    "_session_not_found",
    "_setup_error_notice",
    "_setup_lock",
    "_show_dashboard",
    "_value_saved",
    "announce_service",
    "audit_service",
    "backup_service",
    "channel_usable_problem",
    "check_ai_confidence",
    "check_ai_heat",
    "check_ai_threshold",
    "checklist_embed",
    "completion_embed",
    "create_snapshot",
    "ensure_setup_operator",
    "features_embed",
    "error_embed",
    "field",
    "get_settings",
    "guild_validation_snapshot",
    "has_settings",
    "info_embed",
    "levels_service",
    "logger",
    "member_has_permission",
    "overlap_problem",
    "overlap_problems",
    "partial_result_embed",
    "preflight_embed",
    "private_log_channel_problem",
    "record_created",
    "role_assign_problem",
    "settings_validation",
    "setup",
    "setup_apply",
    "setup_catalog",
    "setup_preflight",
    "setup_sessions",
    "setup_state",
    "snapshot_payload",
    "starboard_service",
    "step1_embed",
    "step2_embed",
    "step3_embed",
    "step4_embed",
    "step5_embed",
    "sticky_service",
    "success_embed",
    "tempvoice_room_ids",
    "tempvoice_service",
    "tickets_service",
    "tuning",
    "update_settings",
    "validate_ai_thresholds",
    "verify_service",
    "welcome_enable_problem",
    "welcome_panel_embed",
    "welcome_resume_problem",
    "welcome_service",
    "warning_embed",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.setup` をロードする）。"""
    await bot.add_cog(Setup(bot))
