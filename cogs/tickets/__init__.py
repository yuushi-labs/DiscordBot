"""サポートチケット（`/ticket`）— `cogs.tickets` パッケージ。

パネルを設置し、ボタンから専用チャンネルを作成する。チケットチャンネルでは
スタッフの担当・担当解除・終了（会話ログ付き）を永続 View で行う。

- 1 人 1 件まで。終了処理（会話ログの保存）に失敗している間は、チャンネルを残して
  再試行できるようにする（二重作成は許さない）。
- 会話ログは非公開のログチャンネルへ送る。送信の直前に `@everyone` から閲覧できない
  ことを取り直して確認し、公開チャンネルには絶対に送らない（作成者の DM へ切り替える）。
- パネルの設置・編集は「チャンネルの管理」を持つ人だけ。押下のたびに権限を検証する。

判定・DB 操作は `services/tickets.py` にあり、この Cog は Discord の見せ方と操作だけを持つ。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `Tickets` Cog（Mixin の合成・永続 View の登録・ライフサイクル）
- `base.py` — Mixin が共有する型（`TYPE_CHECKING` のみ・実行時の中身なし）
- `constants.py` — ログの非公開理由・実行者のメニューの寿命
- `embeds.py` — パネル本体・チケット案内・終了の Embed
- `helpers.py` — 権限・チャンネル・ロールの共通判定と案内メッセージの更新
- `transcript.py` — 会話ログの収集・送信と担当・終了ログの記録
- `views.py` — 永続 View（作成・担当・担当解除・閉じる）と編集 Modal・事前フォームの提出処理
- `forms.py` — 事前フォームの Modal（固定 `custom_id`）と保留状態
- `panel.py` — パネルの設定メニュー（プレビュー・保存・再描画）
- `autoclose.py` — 自動クローズ（無反応の活動記録・定期確認・事前通知・クローズ・スキップの監査）
- `web_reply.py` — Web ダッシュボードからのスタッフ返信（送信直前の再検証・レート制限）
- `commands.py` — `/ticket` グループと各サブコマンド（事前フォームの `/ticket form` を含む）

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.tickets` から参照していた名前の
再輸出（既存の import・テストとの互換）を担う。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from services import guild_settings, tuning
from services import tickets as ticket_service

from .autoclose import (
    AUTOCLOSE_INTERVAL_SECONDS,
    handle_message_activity,
    process_candidate,
    remember_ticket_channel,
    run_autoclose_pass,
    seed_known_channels,
)
from .cog import Tickets
from .constants import EPHEMERAL_UI_TIMEOUT, TICKET_LEAK_NOTE
from .embeds import _panel_embed, closed_embed, panel_embed, ticket_status_embed
from .forms import (
    ANSWER_CUSTOM_IDS,
    FORM_MODAL_ID,
    TicketFormModal,
    clear_pending_forms,
    extract_modal_value,
)
from .helpers import (
    ChannelLookupError,
    _can_close,
    _can_manage_tickets,
    _fetch_category,
    _fresh_member,
    _is_staff,
    _member_is_staff,
    _number_from_name,
    _panel_view_problem,
    _publicly_viewable,
    _reply_command,
    _respond_panel,
    _role_state,
    _support_role_message,
    _text_channel,
    find_status_message,
    panel_autocomplete,
    refresh_status_message,
    support_role_problems,
)
from .panel import TicketPanelMixin
from .transcript import (
    _ADMIN_WARNED,
    _collect_messages,
    _fetch_user,
    _log_claim,
    _log_close,
    _notify_admins,
    _send_transcript,
)
from .views import (
    TicketCloseView,
    TicketControlView,
    TicketPanelTextModal,
    TicketPanelView,
    TicketUnclaimView,
    create_ticket_after_checks,
    handle_form_interaction,
    respond_if_existing_ticket,
)
from .web_reply import TicketWebReplyMixin, check_web_reply_rate

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

__all__ = [
    "ANSWER_CUSTOM_IDS",
    "AUTOCLOSE_INTERVAL_SECONDS",
    "EPHEMERAL_UI_TIMEOUT",
    "FORM_MODAL_ID",
    "TICKET_LEAK_NOTE",
    "ChannelLookupError",
    "TicketCloseView",
    "TicketControlView",
    "TicketFormModal",
    "TicketPanelMixin",
    "TicketPanelTextModal",
    "TicketPanelView",
    "TicketUnclaimView",
    "TicketWebReplyMixin",
    "Tickets",
    "_ADMIN_WARNED",
    "_can_close",
    "_can_manage_tickets",
    "_collect_messages",
    "_fetch_category",
    "_fetch_user",
    "_fresh_member",
    "_is_staff",
    "_log_claim",
    "_log_close",
    "_member_is_staff",
    "_notify_admins",
    "_number_from_name",
    "_panel_embed",
    "_panel_view_problem",
    "_publicly_viewable",
    "_reply_command",
    "_respond_panel",
    "_role_state",
    "_send_transcript",
    "_support_role_message",
    "_text_channel",
    "check_web_reply_rate",
    "clear_pending_forms",
    "closed_embed",
    "create_ticket_after_checks",
    "extract_modal_value",
    "find_status_message",
    "guild_settings",
    "handle_form_interaction",
    "handle_message_activity",
    "logger",
    "panel_autocomplete",
    "panel_embed",
    "process_candidate",
    "refresh_status_message",
    "remember_ticket_channel",
    "respond_if_existing_ticket",
    "run_autoclose_pass",
    "seed_known_channels",
    "setup",
    "support_role_problems",
    "ticket_service",
    "ticket_status_embed",
    "tuning",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.tickets` をロードする）。"""
    await bot.add_cog(Tickets(bot))
