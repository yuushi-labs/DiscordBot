"""`cogs.sticky` の定数（キャッシュ・照合・Embed・確認の種別）。

値は `services/sticky.py` の上限と対応する。変えるときは `tests/test_sticky.py` と
`cogs/README.md` も同じ PR で更新する。
"""

from __future__ import annotations

# 設定の短いキャッシュ（毎メッセージの DB 読み取りを避ける）。
CONFIG_TTL_SECONDS = 30
# 再投稿間隔の下限を待つときの 1 回の待ち時間（停止・無効化に早く反応するため刻む）。
MAX_WAIT_CHUNK_SECONDS = 30
# 送信途中の印を照合するときに遡るメッセージ数の上限（これを超えて見つからない場合は
# 印を残して貼り直しを止める＝二重に貼るより安全側に倒す）。
RECONCILE_HISTORY_LIMIT = 200
# 送信前の印（`pending_since`）と投稿時刻の時計のずれを見込む猶予。
RECONCILE_CLOCK_SKEW_SECONDS = 300
# 削除確認 Button の状態（`view_states` の種別）。
REMOVE_KIND = "sticky_remove"
# `/sticky list` の Embed の合計文字数の目安（Discord の上限 6000 文字に余裕を持たせる）。
LIST_EMBED_BUDGET = 5200
# スティッキーを Embed で表示するときの見出しとフッター（固定メッセージだと分かるようにする）。
STICKY_EMBED_TITLE = "📌 固定メッセージ"
STICKY_EMBED_FOOTER = "このメッセージは常に最新の下に表示されます"
# Embed の説明文の上限（Discord の仕様）。本文の上限が将来これを超えても、
# 実際に投稿される文と照合用の記録（`pending_content`）が食い違わないよう clip する。
EMBED_DESCRIPTION_LIMIT = 4096
