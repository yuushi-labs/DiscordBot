"""Bot プロセスと Web ダッシュボードの間で読み取り専用の状態を共有する。

同一プロセス（`python main.py`）で Bot と Web を動かすとき、Web 側から
「ギルド名・チャンネル名・ロール一覧・レイテンシ・稼働時間」を参照できるようにする。
`services/` は `discord` を import しない規約のため、Bot 側が組み立てた
JSON 互換のスナップショット（dict）を受け取って保持するだけにする。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

_STARTED_AT = datetime.now(UTC)
_snapshot: dict[str, Any] = {"ready": False, "guilds": [], "latency_ms": None, "updated_at": None}


def set_snapshot(snapshot: dict[str, Any]) -> None:
    """Bot が組み立てた最新のスナップショットを差し替える。"""
    global _snapshot
    _snapshot = dict(snapshot)
    _snapshot["updated_at"] = datetime.now(UTC).isoformat()


def get_snapshot() -> dict[str, Any]:
    """最新のスナップショット（未接続なら `ready: False`）。"""
    return dict(_snapshot)


def started_at() -> datetime:
    """このプロセス（＝ Bot と Web）の起動時刻。"""
    return _STARTED_AT


def uptime_seconds(*, now: datetime | None = None) -> int:
    moment = now or datetime.now(UTC)
    return max(0, int((moment - _STARTED_AT).total_seconds()))


def guild_ids() -> list[int]:
    """スナップショットにあるギルド ID の並び。"""
    result: list[int] = []
    for guild in _snapshot.get("guilds") or []:
        try:
            result.append(int(guild["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    return result


def find_guild(guild_id: int) -> dict[str, Any] | None:
    for guild in _snapshot.get("guilds") or []:
        try:
            if int(guild["id"]) == int(guild_id):
                return guild
        except (KeyError, TypeError, ValueError):
            continue
    return None
