"""サーバー構成バックアップ（`backup`）— `cogs.backup` パッケージ。

- 1 ギルドあたり合計 3 枠まで。手動（`manual`）は自動（`auto`）で押し出さない。
  3 枠すべてが手動のときは自動保存を見送り、理由を設定状態と監査ログに残す。
- 定期自動保存はギルドごとの明示 opt-in（既定 OFF・既定 24 時間・下限 6 時間）。
  前回の自動保存と同じ内容なら保存しない（`services/backup.py`）。
- `/backup delete` はサーバーオーナー限定。実行の直前にオーナーを再確認し、
  永続 View の確認 Button を挟む（状態は `view_states` に保存する）。
- メッセージ履歴・メンバーのロール付与・BAN・招待・Webhook・絵文字は対象外。
  対象外の文言は `services/backup.py` の `OUT_OF_SCOPE_TEXT` を唯一の出どころにする。

判定・DB 操作は `services/backup.py` にあり、この Cog は Discord の見せ方と操作、
スナップショットの組み立て（`cogs/ui.py` の `snapshot_payload`）だけを持つ（SPEC 9.15）。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `Backup` Cog（Mixin の合成・永続 View の登録・ライフサイクル）
- `base.py` — Mixin が共有する型（`TYPE_CHECKING` のみ・実行時の中身なし）
- `constants.py` — 上限・種別・`view_states` の種別名
- `formatting.py` — Embed に出す文字列の整形
- `values.py` — DB の payload・Discord のオブジェクトから値を安全に読む
- `preview.py` — 復元プレビュー（ドライラン差分）の計算
- `embeds.py` — プレビュー・復元結果の Embed ビルダー
- `restore.py` — 安全モード復元の適用（`apply_restore_plan`）
- `views.py` — 削除・復元の確認 View / Modal と復元結果の監査記録
- `audit.py` — 監査記録と管理ログへの通知
- `commands_snapshot.py` — `/backup` グループと作成・一覧・詳細
- `commands_restore.py` — プレビュー・差分・復元・削除
- `commands_auto.py` — 定期自動保存の設定
- `auto_save.py` — 定期自動保存のループ

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.backup` から参照していた名前の
再輸出（既存の import・テストとの互換）を担う。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cogs.ui import (
    ephemeral_public_enabled,
    error_embed,
    field,
    info_embed,
    parse_toggle_state,
    personal_reply,
    snapshot_payload,
    success_embed,
    tempvoice_room_ids,
    toggle_state_choices,
    warning_embed,
)
from services import backup as backup_service
from services import logging as audit_service
from services import view_state

from .audit import audit_event, notify_log_channel, record_backup_deleted
from .cog import Backup
from .constants import (
    AUTO_CHECK_HOURS,
    BACKUP_SUBCOMMANDS,
    DELETE_KIND,
    LIST_EMBED_BUDGET,
    LIST_PAGE_SIZE,
    PREVIEW_EMBED_BUDGET,
    PREVIEW_NAME_LIMIT,
    PREVIEW_STRIP_LIMIT,
    PREVIEW_UPDATE_LIMIT,
    RESTORE_CREATABLE_KINDS,
    RESTORE_FAILURE_LIMIT,
    RESTORE_KIND,
    RESTORE_NOTE_LIMIT,
    RESTORE_REASON,
    RESTORE_TEXT_KINDS,
    RESTORE_TTL_SECONDS,
    RESTORE_VOICE_KINDS,
    SHOW_ROLE_BUDGET,
    SHOW_ROLE_LIMIT,
)
from .embeds import _EmbedWriter, preview_embed, restore_result_embed
from .formatting import (
    _channel_breakdown,
    _created_by,
    _format_hash,
    _format_size,
    _format_time,
    _joined_names,
    _kind_badge,
    _limited_lines,
    _named_list,
    _remaining_slots,
    _safe_text,
)
from .preview import _hidden_channel_ids, build_restore_preview, live_restore_links
from .restore import (
    RestoreOutcome,
    _channel_edit_kwargs,
    _channel_label,
    _create_channel,
    _failure_reason,
    _overwrite,
    _permissions,
    _restore_lock,
    _role_create_kwargs,
    _role_edit_kwargs,
    _save_restore_link,
    apply_restore_plan,
)
from .values import _actor_top_position_for, _payload_int, _to_int_or_none
from .views import (
    BackupDeleteView,
    BackupRestoreModal,
    BackupRestoreView,
    GuildOwnerOnly,
    _discard_restore_state,
    _ensure_guild_owner,
    _record_restore,
    _restore_expired,
    _restore_expires_at,
    _state_problem,
    guild_owner_only,
)

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

__all__ = [
    "AUTO_CHECK_HOURS",
    "BACKUP_SUBCOMMANDS",
    "DELETE_KIND",
    "LIST_EMBED_BUDGET",
    "LIST_PAGE_SIZE",
    "PREVIEW_EMBED_BUDGET",
    "PREVIEW_NAME_LIMIT",
    "PREVIEW_STRIP_LIMIT",
    "PREVIEW_UPDATE_LIMIT",
    "RESTORE_CREATABLE_KINDS",
    "RESTORE_FAILURE_LIMIT",
    "RESTORE_KIND",
    "RESTORE_NOTE_LIMIT",
    "RESTORE_REASON",
    "RESTORE_TEXT_KINDS",
    "RESTORE_TTL_SECONDS",
    "RESTORE_VOICE_KINDS",
    "SHOW_ROLE_BUDGET",
    "SHOW_ROLE_LIMIT",
    "Backup",
    "BackupDeleteView",
    "BackupRestoreModal",
    "BackupRestoreView",
    "GuildOwnerOnly",
    "RestoreOutcome",
    "_EmbedWriter",
    "_actor_top_position_for",
    "_channel_breakdown",
    "_channel_edit_kwargs",
    "_channel_label",
    "_create_channel",
    "_created_by",
    "_discard_restore_state",
    "_ensure_guild_owner",
    "_failure_reason",
    "_format_hash",
    "_format_size",
    "_format_time",
    "_hidden_channel_ids",
    "_joined_names",
    "_kind_badge",
    "_limited_lines",
    "_named_list",
    "_overwrite",
    "_payload_int",
    "_permissions",
    "_record_restore",
    "_remaining_slots",
    "_restore_expired",
    "_restore_expires_at",
    "_restore_lock",
    "_role_create_kwargs",
    "_role_edit_kwargs",
    "_safe_text",
    "_save_restore_link",
    "_state_problem",
    "_to_int_or_none",
    "apply_restore_plan",
    "audit_event",
    "audit_service",
    "backup_service",
    "build_restore_preview",
    "ephemeral_public_enabled",
    "error_embed",
    "field",
    "guild_owner_only",
    "info_embed",
    "live_restore_links",
    "logger",
    "notify_log_channel",
    "parse_toggle_state",
    "personal_reply",
    "preview_embed",
    "record_backup_deleted",
    "restore_result_embed",
    "setup",
    "snapshot_payload",
    "success_embed",
    "tempvoice_room_ids",
    "toggle_state_choices",
    "view_state",
    "warning_embed",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.backup` をロードする）。"""
    await bot.add_cog(Backup(bot))
