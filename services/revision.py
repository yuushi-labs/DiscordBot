"""同時編集の世代（revision）を扱う共通ヘルパー。"""

from __future__ import annotations

ABSENT_REVISION = "absent"


class RevisionConflict(ValueError):
    """画面を開いた時点の世代と、保存時点の世代が一致しない。"""


def normalize_revision(value: object) -> str | None:
    """送信された revision を正規化する。

    `None` は「revision を送っていない旧クライアント」として比較を省略する。
    空文字は「まだ行が無い状態」を表す `ABSENT_REVISION` として扱う。
    """
    if value is None:
        return None
    text = str(value).strip()
    return text or ABSENT_REVISION


def current_revision(updated_at: str | None) -> str:
    """DB の `updated_at` を比較用の revision にする。"""
    return str(updated_at) if updated_at else ABSENT_REVISION
