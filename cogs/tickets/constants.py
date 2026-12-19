"""チケット機能で共有する定数。"""

from __future__ import annotations

TICKET_LEAK_NOTE = "チケットの会話ログには、利用者の非公開の相談内容が含まれるため、"
# 実行者だけに見えるメニューの寿命（その場の操作だけなので永続化しない）。
EPHEMERAL_UI_TIMEOUT = 900
