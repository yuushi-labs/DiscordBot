"""LIKE 検索のワイルドカードを無効化する（`%` / `_` を文字として検索する）。"""

from __future__ import annotations

# SQL 側は `LIKE ? ESCAPE '\'` と書く。
LIKE_ESCAPE = "\\"


def like_pattern(text: str) -> str:
    """部分一致用のパターンを作る（ユーザー入力をワイルドカードとして解釈させない）。"""
    escaped = str(text).replace(LIKE_ESCAPE, LIKE_ESCAPE * 2).replace("%", f"{LIKE_ESCAPE}%")
    escaped = escaped.replace("_", f"{LIKE_ESCAPE}_")
    return f"%{escaped}%"
