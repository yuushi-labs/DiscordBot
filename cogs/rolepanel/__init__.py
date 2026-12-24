"""ロールパネル（`/rolepanel`）— セレクトでロールを付け外しするパネル（`cogs.rolepanel` パッケージ）。

パネルにはギルド内で一意な専用 ID（Embed 左下の `パネルID: 3`）を付け、`add` / `remove` /
`edit` / `delete` / `repost` はその専用 ID で操作する（従来のメッセージ ID でも解決できる）。
ロールはメンションや ID の手打ちなしで、実行した人だけに見えるロール選択メニューから選べる。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `RolePanel` Cog 本体（Mixin の合成・永続 View の登録と解除）
- `base.py` — Mixin 間で呼び合うメソッド・属性の型宣言と、パネルごとのロックの状態
- `constants.py` — 一時 UI の寿命（`EPHEMERAL_UI_TIMEOUT`）
- `helpers.py` — 実行した人だけの応答・セレクト値の取り出し・失敗通知
- `permissions.py` — 操作者の権限・チャンネル閲覧範囲の再検証
- `validation.py` — 対象ロールの検証（階層・危険権限・予約ロール・チャンネル上書き）
- `embeds.py` — パネル本体と編集メニューの Embed
- `views.py` — 永続 View（セレクト式 `RolePanelView`）・操作の共通処理とタイトル・説明文の編集 Modal
- `views_buttons.py` — 永続 View（ボタン式 `RolePanelButtonView`・固定スロット 20 個）
- `autocomplete.py` — `panel_id` のオートコンプリート
- `locks.py` — パネル単位の更新ロックと、最新の行を読み直して描画する処理
- `commands_group.py` — `/rolepanel` グループのルート（使い方の案内）
- `commands_create.py` — `/rolepanel create` と、パネルの投稿・登録
- `commands_roles.py` — `/rolepanel add` / `remove` / `list`
- `commands_lifecycle.py` — `/rolepanel repost` / `delete` / `edit`
- `views_create.py` — `create` のロール選択メニュー（実行者だけ・永続化しない）
- `views_delete.py` — `delete` の確認メニュー（実行者だけ・永続化しない）
- `views_edit.py` — `edit` の操作メニュー（実行者だけ・永続化しない）

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.rolepanel` から参照していた名前の
再輸出（既存の import・テストとの互換）を担う。`custom_id`・公開シンボル・コマンド名は
分割前と変えていない。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cogs.ui import (
    _clip,
    bot_db,
    channel_usable_problem,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_role_ids,
    reserved_role_problem,
    role_assign_problem,
    role_channel_overwrite_problem,
    role_hierarchy_problem,
    role_is_dangerous,
    success_embed,
    warning_embed,
)
from services import rolepanel as rolepanel_service
from services.guild_settings import GuildSettings, get_settings

from .autocomplete import panel_autocomplete
from .base import _RefreshLock
from .cog import RolePanel
from .constants import EPHEMERAL_UI_TIMEOUT
from .embeds import edit_embed, panel_embed
from .helpers import _respond_ephemeral, _selected_values, send_failure_notice
from .permissions import (
    can_manage_roles,
    channel_access_problem,
    ensure_panel_manager,
    panel_access_problem,
    resolve_actor,
)
from .validation import can_assign, role_picker_problems, role_setup_problems
from .views import PanelTextModal, RolePanelView
from .views_buttons import RolePanelButtonView

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

__all__ = [
    "EPHEMERAL_UI_TIMEOUT",
    "GuildSettings",
    "PanelTextModal",
    "RolePanel",
    "RolePanelButtonView",
    "RolePanelView",
    "_RefreshLock",
    "_clip",
    "_respond_ephemeral",
    "_selected_values",
    "bot_db",
    "can_assign",
    "can_manage_roles",
    "channel_access_problem",
    "channel_usable_problem",
    "edit_embed",
    "ensure_panel_manager",
    "error_embed",
    "field",
    "get_settings",
    "group_command",
    "hybrid_group",
    "info_embed",
    "logger",
    "panel_access_problem",
    "panel_autocomplete",
    "panel_embed",
    "parse_role_ids",
    "reserved_role_problem",
    "resolve_actor",
    "role_assign_problem",
    "role_channel_overwrite_problem",
    "role_hierarchy_problem",
    "role_is_dangerous",
    "role_picker_problems",
    "role_setup_problems",
    "rolepanel_service",
    "send_failure_notice",
    "setup",
    "success_embed",
    "warning_embed",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.rolepanel` をロードする）。"""
    await bot.add_cog(RolePanel(bot))
