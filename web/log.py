"""Web ダッシュボード共通のロガー。

分割前は `web/app.py` の 1 ファイルだったため、ダッシュボードのログはすべてロガー名
`web.app` で出力されていた。既存のログ監視・フィルタやテスト（`caplog` の
`logger="web.app"`）との互換を保つため、分割後も同じロガー名を使う。
"""

import logging

logger = logging.getLogger("web.app")
