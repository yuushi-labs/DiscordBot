"""Bot プロセスと Web ダッシュボードの間で状態と操作を橋渡しする。

同一プロセス（`python main.py`）で Bot と Web を動かすとき、Web 側から
「ギルド名・チャンネル名・ロール一覧・レイテンシ・稼働時間」を参照できるようにする。
`services/` は `discord` を import しない規約のため、Bot 側が組み立てた
JSON 互換のスナップショット（dict）を受け取って保持するだけにする。

スナップショットは読み取り専用の値だが、一部の操作（構成バックアップの作成など）は
Discord のライブ状態を必要とするため、Bot 側が登録した**操作ランナー**を経由して
呼び出す。Web は `discord` を持たず、`run_action()` に名前と dict を渡すだけにする。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

_STARTED_AT = datetime.now(UTC)
_snapshot: dict[str, Any] = {"ready": False, "guilds": [], "latency_ms": None, "updated_at": None}

ActionRunner = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
_action_runner: ActionRunner | None = None


class BotUnavailable(RuntimeError):
    """Bot が動いていないため、Discord 側の処理が必要な操作を実行できない。"""


def set_snapshot(snapshot: dict[str, Any]) -> None:
    """Bot が組み立てた最新のスナップショットを差し替える。"""
    global _snapshot
    _snapshot = dict(snapshot)
    _snapshot["updated_at"] = datetime.now(UTC).isoformat()


def get_snapshot() -> dict[str, Any]:
    """最新のスナップショット（未接続なら `ready: False`）。"""
    return dict(_snapshot)


def set_action_runner(runner: ActionRunner | None) -> None:
    """Bot 側の操作ランナーを登録する（`None` で解除）。"""
    global _action_runner
    _action_runner = runner


def has_action_runner() -> bool:
    """Bot 側の操作を呼べる状態か（テスト・画面の出し分け用）。"""
    return _action_runner is not None


async def run_action(name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Bot 側の操作を実行する（未登録なら `BotUnavailable`）。

    タイムアウトは意図的に付けていない。`sticky.sync` は「送信中の貼り直しが終わるのを待つ」
    処理を含み、待っている側でキャンセルすると、送信途中の投稿タスクまで取り消して
    重複・欠落を作り得る（ブラウザを閉じたときと同じ中断になる）。Bot が応答しない
    場合は、各操作側の REST タイムアウトと、画面の再読み込みで回復する前提にしている。
    """
    runner = _action_runner
    if runner is None:
        raise BotUnavailable(
            "Bot が起動していないため、この操作は実行できません（`python main.py` で起動してください）。"
        )
    result = await runner(str(name), dict(payload or {}))
    return result if isinstance(result, dict) else {}


async def notify_config_changed(module: str, guild_id: int) -> bool:
    """Bot のメモリ上の設定キャッシュを捨てる（Web からの保存をすぐ反映させる）。

    Bot が動いていない・対応する Cog が無い場合でも、設定は DB に保存済みなので
    何もせず `False` を返す（呼び出し側は保存を成功として扱う）。
    """
    try:
        result = await run_action("config.changed", {"module": module, "guild_id": int(guild_id)})
    except BotUnavailable:
        return False
    except Exception:  # noqa: BLE001 - キャッシュ破棄の失敗で保存を失敗にしない
        logger.exception("Bot の設定キャッシュを破棄できませんでした module=%s guild=%s", module, guild_id)
        return False
    # 対応する Cog が無い（`changed: False`）ときは「破棄した」と返さない。
    return bool(result.get("changed"))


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
