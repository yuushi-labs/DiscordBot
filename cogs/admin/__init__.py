"""管理: モデレーション・履歴・監査ログ — `cogs.admin` パッケージ。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `Admin` Cog（Mixin の合成・確認 View の登録と解除）
- `base.py` — Mixin 間で呼び合うメソッド・属性の型宣言（実行時は空の土台）
- `constants.py` — 確認の種類・削除ログの色・終了処理の待ち時間
- `records.py` — 処罰履歴・処罰ログの記録と、必須の記録を守るヘルパー
- `validation.py` — purge の対象確認と警告ルールの権限検証
- `confirm.py` — 確認 Embed と理由入力 Modal
- `views.py` — BAN / Kick / 一括削除 / ロックの永続 View と実行時の状態遷移
- `moderation_commands.py` — 警告・タイムアウト・キック・BAN・履歴のコマンド
- `channels.py` — 低速モード・ロック・ロック解除のコマンド
- `ai.py` — `/ai`（AI モデレーションの状態表示と切替）
- `warn_rules.py` — `/warnrule`（警告の累積ルールの管理）
- `escalation.py` — 警告の累積オート処置
- `audit_log.py` — 監査ログのリスナー

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.admin` から参照していた名前の
再輸出（既存の import・テストとの互換）を担う。

再輸出は読み取り専用の別名（同じオブジェクトを指すだけ）で、移動先のコードは各サブモジュールの
グローバル（`records` / `validation` / `views` / `warn_rules` / `escalation` など）を見る。
テストで `monkeypatch` するときは、実体を定義しているサブモジュール側を差し替えること
（`cogs.admin.<名前>` を差し替えても動作は変わらない）。

サービスモジュール `services.moderation` の再輸出を守るため、モデレーションコマンドの
サブモジュールは衝突しない名前として `moderation_commands.py` にしている。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cogs.ui import (
    channel_usable_problem,
    display_reason,
    ensure_action,
    error_embed,
    fetch_private_log_channel,
    field,
    info_embed,
    member_has_permission,
    member_outranks,
    moderator_only,
    personal_reply,
    private_log_channel_problem,
    store_reason,
    success_embed,
    warning_embed,
)
from services import ai_moderation, guild_settings, moderation, tuning, view_state, warn_escalation
from services import logging as audit_service
from services.guild_settings import get_settings, update_settings
from services.view_state import ViewState

from .cog import Admin
from .confirm import ReasonModal, _confirm_description, confirm_embed
from .constants import COLOR_DELETE, CONFIRM_KINDS, FINALIZE_DRAIN_TIMEOUT
from .records import _complete_mandatory, _log_punishment, _record_punishment, _settle_quietly
from .validation import (
    ESCALATION_PERMISSIONS,
    _purge_channel_problem,
    escalation_bot_permission_problem,
    escalation_target_problem,
    warn_rule_permission_problem,
)
from .views import (
    BanConfirmView,
    KickConfirmView,
    LockConfirmView,
    PurgeConfirmView,
    _claim,
    _fail,
    _finish,
    _hierarchy_problem,
    _tracks_execution,
    _view_for_kind,
)

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

__all__ = [
    "COLOR_DELETE",
    "CONFIRM_KINDS",
    "ESCALATION_PERMISSIONS",
    "FINALIZE_DRAIN_TIMEOUT",
    "Admin",
    "BanConfirmView",
    "KickConfirmView",
    "LockConfirmView",
    "PurgeConfirmView",
    "ReasonModal",
    "ViewState",
    "_claim",
    "_complete_mandatory",
    "_confirm_description",
    "_fail",
    "_finish",
    "_hierarchy_problem",
    "_log_punishment",
    "_purge_channel_problem",
    "_record_punishment",
    "_settle_quietly",
    "_tracks_execution",
    "_view_for_kind",
    "ai_moderation",
    "audit_service",
    "channel_usable_problem",
    "confirm_embed",
    "display_reason",
    "ensure_action",
    "error_embed",
    "escalation_bot_permission_problem",
    "escalation_target_problem",
    "fetch_private_log_channel",
    "field",
    "get_settings",
    "guild_settings",
    "info_embed",
    "logger",
    "member_has_permission",
    "member_outranks",
    "moderation",
    "moderator_only",
    "personal_reply",
    "private_log_channel_problem",
    "setup",
    "store_reason",
    "success_embed",
    "tuning",
    "update_settings",
    "view_state",
    "warn_escalation",
    "warn_rule_permission_problem",
    "warning_embed",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.admin` をロードする）。"""
    await bot.add_cog(Admin(bot))
