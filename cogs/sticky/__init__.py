"""スティッキーメッセージ（`sticky`）— `cogs.sticky` パッケージ。

チャンネルの下部に残る固定メッセージを、新着が落ち着いたら貼り直す。ギルドごとの
明示 opt-in（既定 OFF）で、OFF のギルドではメッセージを受けてもタイマーを立てず
DB にも何も書かない。デバウンスと再投稿間隔の下限、チャンネルごとのロックと
タスク管理で、二重投稿・競合・Bot 自身の投稿による再帰トリガーを防ぐ。

判定・DB 操作は `services/sticky.py` にあり、この Cog は Discord のイベント受信・
送信と削除・コマンドだけを持つ（SPEC 9.14）。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `Sticky` Cog（Mixin の合成・永続 View の登録・ライフサイクル）
- `base.py` — Mixin が共有する状態と、Mixin 間で呼び合うメソッドの型宣言
- `constants.py` — キャッシュ・照合・Embed・確認の種別の定数
- `formatting.py` — Embed に出す文字列の整形（無害化・チャンネル表記・プレビュー）
- `messages.py` — 本文・Embed の組み立てと、投稿の照合
- `views.py` — 削除確認の永続 View
- `cache.py` — ギルド設定と登録の短いキャッシュ
- `reconcile.py` — 送信途中の印の照合と、消えたチャンネルの登録解除
- `posting.py` — メッセージ受信・デバウンス・貼り直し・自動停止
- `admin_actions.py` — 管理操作の監査記録と、スティッキーの削除
- `web.py` — Web ダッシュボードからの登録・再開・解除
- `responses.py` — 管理向けの返信・保留・対象チャンネルの解決
- `settings.py` — 設定の表示・保存と、設定変更の監査記録
- `commands.py` — `/sticky` のハイブリッドコマンド

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.sticky` から参照していた
名前の再輸出（既存の import・テストとの互換）を担う。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cogs.ui import (
    _clip,
    ensure_action,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_toggle_state,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import logging as audit_service
from services import sticky as sticky_service
from services import view_state
from services.timeutil import parse_datetime

from .cog import Sticky
from .constants import (
    CONFIG_TTL_SECONDS,
    EMBED_DESCRIPTION_LIMIT,
    LIST_EMBED_BUDGET,
    MAX_WAIT_CHUNK_SECONDS,
    RECONCILE_CLOCK_SKEW_SECONDS,
    RECONCILE_HISTORY_LIMIT,
    REMOVE_KIND,
    STICKY_EMBED_FOOTER,
    STICKY_EMBED_TITLE,
)
from .formatting import _mention_channel, _preview, _safe_text
from .messages import SendingUnresolved, is_sticky_embed, message_matches, sticky_body_text, sticky_embed
from .views import StickyRemoveView

if TYPE_CHECKING:
    from main import DiscordBot

# 互換のための名前（実体のログは各サブモジュールの logger が出す）。
logger = logging.getLogger(__name__)

__all__ = [
    "CONFIG_TTL_SECONDS",
    "EMBED_DESCRIPTION_LIMIT",
    "LIST_EMBED_BUDGET",
    "MAX_WAIT_CHUNK_SECONDS",
    "RECONCILE_CLOCK_SKEW_SECONDS",
    "RECONCILE_HISTORY_LIMIT",
    "REMOVE_KIND",
    "STICKY_EMBED_FOOTER",
    "STICKY_EMBED_TITLE",
    "SendingUnresolved",
    "Sticky",
    "StickyRemoveView",
    "_clip",
    "_mention_channel",
    "_preview",
    "_safe_text",
    "audit_service",
    "ensure_action",
    "error_embed",
    "field",
    "group_command",
    "hybrid_group",
    "info_embed",
    "is_sticky_embed",
    "logger",
    "message_matches",
    "parse_datetime",
    "parse_toggle_state",
    "setup",
    "sticky_body_text",
    "sticky_embed",
    "sticky_service",
    "success_embed",
    "toggle_state_choices",
    "view_state",
    "warning_embed",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.sticky` をロードする）。"""
    await bot.add_cog(Sticky(bot))
