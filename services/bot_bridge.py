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
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

_STARTED_AT = datetime.now(UTC)
_snapshot: dict[str, Any] = {
    "ready": False,
    "gateway_connected": None,
    "guilds": [],
    "latency_ms": None,
    "updated_at": None,
}

# Bot の `bridge_loop` は 20 秒ごとにスナップショットを更新する（main.py）。
# 4 回以上更新が途絶えたらプロセス停止・ハングとみなし、古い ready を信じない。
# 経過時間の判定は壁時計の巻き戻りに影響されないよう単調時計（`time.monotonic()`）を使う。
SNAPSHOT_REFRESH_SECONDS: int = 20
SNAPSHOT_TTL_SECONDS: float = 90.0

# ゲートウェイ接続のライブ状態（`main.DiscordBot` の on_ready / on_resumed / on_disconnect が更新）。
# 20 秒ごとのスナップショットを待たずに切断・再接続完了を即座に反映する。
# `None` は未観測（古いテストのスナップショットだけが持つ値で判断する）。
_gateway_connected: bool | None = None
_updated_monotonic: float | None = None

ActionRunner = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
_action_runner: ActionRunner | None = None


class BotUnavailable(RuntimeError):
    """Bot が動いていないため、Discord 側の処理が必要な操作を実行できない。"""


def set_snapshot(snapshot: dict[str, Any], *, now: datetime | None = None) -> None:
    """Bot が組み立てた最新のスナップショットを差し替える。"""
    global _snapshot, _updated_monotonic
    _snapshot = dict(snapshot)
    if now is None:
        # 本番は壁時計に依存しない（単調時計だけを記録する）。
        _snapshot["updated_at"] = datetime.now(UTC).isoformat()
        _updated_monotonic = time.monotonic()
    else:
        _snapshot["updated_at"] = now.isoformat()
        # テストで過去の `now` を渡した場合はその分だけ単調時計も遡らせ、経過時間の判定が
        # 壁時計とそろうようにする。
        backdated = max(0.0, (datetime.now(UTC) - now).total_seconds())
        _updated_monotonic = time.monotonic() - backdated


def set_gateway_connected(connected: bool | None) -> None:
    """ゲートウェイ接続のライブ状態を更新する（Bot のイベントハンドラから呼ぶ）。"""
    global _gateway_connected
    _gateway_connected = connected


def gateway_connected() -> bool | None:
    """ゲートウェイ接続のライブ状態（未観測なら `None`）。"""
    return _gateway_connected


def get_snapshot() -> dict[str, Any]:
    """最新のスナップショット（未接続なら `ready: False`）。"""
    return dict(_snapshot)


def _snapshot_updated_at() -> datetime | None:
    raw = _snapshot.get("updated_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def snapshot_age_seconds(*, now: datetime | None = None) -> float | None:
    """スナップショットの最終更新からの経過秒数（一度も更新されていなければ `None`）。

    `now` を渡さない本番の判定は、壁時計の巻き戻りで古いスナップショットを新鮮と
    誤認しないよう単調時計（`time.monotonic()`）の差分を使う。`now` を渡したときは
    `updated_at` との差分を使う（テストの時刻固定用）。
    """
    if now is None and _updated_monotonic is not None:
        return max(0.0, time.monotonic() - _updated_monotonic)
    updated_at = _snapshot_updated_at()
    if updated_at is None:
        return None
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - updated_at).total_seconds())


def snapshot_is_stale(*, now: datetime | None = None, ttl_seconds: float | None = None) -> bool:
    """スナップショットが古い（更新が TTL を超えて途絶えた・鮮度を確かめられない）か。"""
    age = snapshot_age_seconds(now=now)
    ttl = SNAPSHOT_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    return age is None or age > ttl


def snapshot_status(*, now: datetime | None = None, ttl_seconds: float | None = None) -> dict[str, Any]:
    """死活監視・画面向けの稼働状態（鮮度とゲートウェイ接続を反映した実効 `ready`）。

    生の `ready`（discord.py のキャッシュ準備完了）は切断直後〜再接続中も `True` の
    ことがあり、プロセスが止まっても最後の値が残る。ここでは次の両方を満たすときだけ
    実効 `ready` を `True` にする（満たさなければ `stale` / `gateway_connected` で理由が分かる）。

    - スナップショットが `SNAPSHOT_TTL_SECONDS` 以内に更新されている（`stale: False`）
    - `gateway_connected` が `False` ではない（旧形式・不明の `None` は判定できないので妨げない）
    """
    snapshot = get_snapshot()
    age = snapshot_age_seconds(now=now)
    ttl = SNAPSHOT_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    stale = age is None or age > ttl
    snapshot_ready = bool(snapshot.get("ready"))
    # ライブ状態（イベントで即時更新）を優先し、未観測ならスナップショットの値を使う。
    gateway_state = _gateway_connected if _gateway_connected is not None else snapshot.get("gateway_connected")
    return {
        "ready": snapshot_ready and not stale and gateway_state is not False,
        "snapshot_ready": snapshot_ready,
        "stale": stale,
        "age_seconds": None if age is None else int(age),
        "updated_at": snapshot.get("updated_at"),
        "latency_ms": snapshot.get("latency_ms"),
        "gateway_connected": gateway_state,
    }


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
