"""自動ボイスチャンネル（Temp Voice）の定数と、チャンネル取得結果の列挙型。"""

from __future__ import annotations

import enum

# 部屋を作るのに必要な Bot の権限（足りなければ作成せず案内する）。
BOT_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("manage_channels", "チャンネルを管理"),
    ("move_members", "メンバーを移動"),
)
# ハブ VC を自動作成するときの名前。
DEFAULT_HUB_NAME = "➕ 部屋を作る"
# 人数制限の Modal の見出し（Discord の上限は 45 文字）。
LIMIT_MODAL_TITLE = "人数制限を変更"
RENAME_MODAL_TITLE = "部屋名を変更"
# コントロールパネル・Modal の `custom_id` は、動的な値を入れずに固定の文字列で書く
# （`tempvoice:panel:*` / `tempvoice:modal:*` / `tempvoice:delete:*`。部屋はメッセージ ID から引く）。
MODAL_LIMIT = "tempvoice:modal:limit"
MODAL_LIMIT_INPUT = "tempvoice:modal:limit_value"
MODAL_RENAME = "tempvoice:modal:rename"
MODAL_RENAME_INPUT = "tempvoice:modal:name_value"


class ChannelLookup(enum.Enum):
    """チャンネルを取得した結果（「もう無い」と決めつけてよい範囲を分ける）。"""

    FOUND = "found"
    #: Discord が 404 を返した（もう無いと確認できた）。
    MISSING = "missing"
    #: 403・一時的な HTTP 障害で、存在するか確かめられなかった（記録は消さない）。
    UNKNOWN = "unknown"
