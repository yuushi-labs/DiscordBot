"""レベル・XP（`levels`）の設定・XP 計算・加算バッファ・ランキング・報酬ロール。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。ON でも、除外チャンネル・
クールダウン・Bot / Webhook / システムメッセージ・Bot のコマンド（`.!` など）は
XP の対象外にする（ファーム対策）。メッセージのたびに SQLite へ書き込まず、
メモリ上のバッファへ加算し、定期タスク（20 秒ごと）と Cog のアンロード時に
一括トランザクションで書き込む（SPEC 9.13）。

この層は `discord` を import しない（Cog と将来の Web ダッシュボードで共有する）。
報酬ロールの安全性の判定は `services/role_validation.py` にあり、Cog が
サーバーのスナップショット（辞書）を渡して付与のたびに再検証する。
"""

from __future__ import annotations

import json
import logging
import math
import random
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from services.database import Database

logger = logging.getLogger(__name__)

# クールダウン（連投で XP を稼げないようにする間隔）。
MIN_COOLDOWN_SECONDS = 5
MAX_COOLDOWN_SECONDS = 3600
DEFAULT_COOLDOWN_SECONDS = 60
# 1 メッセージあたりの XP（設定できる範囲と既定値）。
MIN_XP_PER_MESSAGE = 1
MAX_XP_PER_MESSAGE = 100
DEFAULT_XP_MIN = 15
DEFAULT_XP_MAX = 25
# 監視から除外できるチャンネルの上限（設定 JSON の肥大化を防ぐ）。
MAX_EXCLUDED_CHANNELS = 50
# 到達できる最大レベル（XP 関数とランキングの上限）。
MAX_LEVEL = 1000
# バッファが無制限に膨らまないための上限（超えたら加算をあきらめてログに残す）。
MAX_BUFFERED_USERS = 10000
# バッファをフラッシュする間隔（秒）。Cog の定期タスクと SPEC で共有する。
FLUSH_INTERVAL_SECONDS = 20
# ランキングの 1 ページあたりの件数。
LEADERBOARD_PAGE_SIZE = 10
# 管理者が 1 回で設定できる XP の上限（入力の検証用）。
MAX_XP_AMOUNT = 1_000_000
# DB に持てる累計 XP の上限（レベル上限を遥かに超える値。加算で切り詰めないための保険）。
MAX_STORED_XP = 10**9
# 報酬ロールの付与を一時的な失敗（権限不足・メンバー取得失敗）で諦めるまでの回数。
MAX_REWARD_ATTEMPTS = 5


@dataclass(slots=True)
class LevelConfig:
    """ギルド単位のレベル設定（既定はすべて OFF）。"""

    guild_id: int
    enabled: bool = False
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS
    excluded_channel_ids: list[int] = field(default_factory=list)
    notify_channel_id: int | None = None
    notify_enabled: bool = False
    xp_min: int = DEFAULT_XP_MIN
    xp_max: int = DEFAULT_XP_MAX
    updated_at: str | None = None
    updated_by: int | None = None

    @property
    def excluded_channel_set(self) -> set[int]:
        return set(self.excluded_channel_ids)


@dataclass(slots=True)
class LevelUser:
    """1 人の記録（XP・レベル・メッセージ数）。"""

    guild_id: int
    user_id: int
    xp: int = 0
    level: int = 0
    messages: int = 0
    updated_at: str | None = None


@dataclass(slots=True)
class PendingXP:
    """まだ DB に書いていない加算分（ギルド・ユーザーごと）。"""

    xp: int = 0
    messages: int = 0
    # 最後に XP を加算したチャンネル（通知先が未設定のときの送信先に使う）。
    channel_id: int | None = None


@dataclass(slots=True)
class LevelUp:
    """フラッシュで確定したレベルアップ 1 件。"""

    guild_id: int
    user_id: int
    old_level: int
    new_level: int
    xp: int
    messages: int
    channel_id: int | None = None

    @property
    def levels_gained(self) -> int:
        return max(0, self.new_level - self.old_level)


@dataclass(slots=True)
class RewardRole:
    """レベルに紐づく報酬ロール。"""

    guild_id: int
    level: int
    role_id: int
    created_at: str | None = None
    created_by: int | None = None


@dataclass(slots=True)
class PendingReward:
    """まだ付与していない報酬ロール（レベルアップで作られ、付与できたら消す）。"""

    guild_id: int
    user_id: int
    level: int
    role_id: int
    attempts: int = 0


@dataclass(slots=True)
class LeaderboardEntry:
    """ランキング 1 行。"""

    rank: int
    user_id: int
    xp: int
    level: int
    messages: int = 0


# --------------------------------------------------------------------------- #
# XP とレベル（純粋関数）
# --------------------------------------------------------------------------- #
def xp_for_level(level: int) -> int:
    """そのレベルに到達するのに必要な累計 XP を返す（Lv1=100 / Lv2=250 / Lv3=450 …）。

    `100 * L + 50 * L * (L - 1) / 2` を展開した `25L² + 75L`。レベルが上がるほど
    次のレベルまでに必要な XP が一定量ずつ増える（Lv10=3,250 / Lv20=11,500）。
    """
    if isinstance(level, bool) or not isinstance(level, int):
        raise ValueError("レベルは整数で指定してください。")
    if level <= 0:
        return 0
    capped = min(level, MAX_LEVEL)
    return 25 * capped * capped + 75 * capped


def level_for_xp(xp: int) -> int:
    """累計 XP から到達レベルを返す（`MAX_LEVEL` で頭打ち）。"""
    if isinstance(xp, bool) or not isinstance(xp, int):
        raise ValueError("XP は整数で指定してください。")
    if xp <= 0:
        return 0
    # 25L² + 75L = xp を解いた近似値。丸めのぶれは前後 1 レベルの補正で吸収する。
    guess = (math.isqrt(5625 + 100 * xp) - 75) // 50
    level = max(0, min(guess, MAX_LEVEL))
    while level < MAX_LEVEL and xp_for_level(level + 1) <= xp:
        level += 1
    while level > 0 and xp_for_level(level) > xp:
        level -= 1
    return level


def level_progress(xp: int) -> tuple[int, int, int]:
    """現在のレベルと、そのレベル内での進捗（獲得済み / 次までに必要）を返す。"""
    level = level_for_xp(xp)
    current = xp_for_level(level)
    following = xp_for_level(min(level + 1, MAX_LEVEL))
    if level >= MAX_LEVEL:
        return level, 0, 0
    return level, max(0, xp - current), max(1, following - current)


def validate_cooldown(value: Any) -> int:
    """クールダウン（秒）を 5〜3600 の整数として検証する。"""
    if isinstance(value, bool):
        raise ValueError("クールダウンは 5〜3600 の整数（秒）で指定してください。")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("クールダウンは 5〜3600 の整数（秒）で指定してください。") from exc
    if not MIN_COOLDOWN_SECONDS <= number <= MAX_COOLDOWN_SECONDS:
        raise ValueError(
            f"クールダウンは {MIN_COOLDOWN_SECONDS}〜{MAX_COOLDOWN_SECONDS} 秒で指定してください。"
            "短くしすぎると連投で XP を稼げてしまいます。"
        )
    return number


def validate_xp_range(xp_min: Any, xp_max: Any) -> tuple[int, int]:
    """1 メッセージあたりの XP の範囲を検証する（1〜100・下限≦上限）。"""
    values: list[int] = []
    for label, value in (("下限", xp_min), ("上限", xp_max)):
        if isinstance(value, bool):
            raise ValueError(f"XP の{label}は {MIN_XP_PER_MESSAGE}〜{MAX_XP_PER_MESSAGE} の整数で指定してください。")
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"XP の{label}は {MIN_XP_PER_MESSAGE}〜{MAX_XP_PER_MESSAGE} の整数で指定してください。"
            ) from exc
        if not MIN_XP_PER_MESSAGE <= number <= MAX_XP_PER_MESSAGE:
            raise ValueError(f"XP の{label}は {MIN_XP_PER_MESSAGE}〜{MAX_XP_PER_MESSAGE} の整数で指定してください。")
        values.append(number)
    if values[0] > values[1]:
        raise ValueError("XP の下限は上限以下にしてください。")
    return values[0], values[1]


def validate_xp_amount(value: Any) -> int:
    """管理者が設定・加算する XP を 0〜1,000,000 の整数として検証する。"""
    if isinstance(value, bool):
        raise ValueError(f"XP は 0〜{MAX_XP_AMOUNT:,} の整数で指定してください。")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"XP は 0〜{MAX_XP_AMOUNT:,} の整数で指定してください。") from exc
    if not 0 <= number <= MAX_XP_AMOUNT:
        raise ValueError(f"XP は 0〜{MAX_XP_AMOUNT:,} の整数で指定してください。")
    return number


def should_award_xp(
    config: LevelConfig,
    *,
    channel_id: int | None,
    parent_channel_id: int | None = None,
    is_bot: bool = False,
    is_webhook: bool = False,
    is_system: bool = False,
    is_command: bool = False,
) -> bool:
    """そのメッセージに XP を付与してよいかを判定する（純粋関数）。

    Cog は Discord の値を真偽値・ID に直して渡す。OFF のギルド・Bot / Webhook /
    システムメッセージ・Bot コマンド・除外チャンネル（スレッドは親チャンネル）は
    付与しない。クールダウンは `CooldownTracker` で別に判定する。
    """
    if not config.enabled:
        return False
    if is_bot or is_webhook or is_system or is_command:
        return False
    excluded = config.excluded_channel_set
    if not excluded:
        return True
    if channel_id is not None and channel_id in excluded:
        return False
    return not (parent_channel_id is not None and parent_channel_id in excluded)


def roll_xp(config: LevelConfig, rng: Any | None = None) -> int:
    """1 メッセージ分の XP を設定範囲から選ぶ（`rng` を渡すとテストできる）。"""
    generator = rng or random
    low = max(MIN_XP_PER_MESSAGE, min(int(config.xp_min), int(config.xp_max)))
    high = max(low, min(int(config.xp_max), MAX_XP_PER_MESSAGE))
    return int(generator.randint(low, high))


class CooldownTracker:
    """ギルド・ユーザーごとの最終加算時刻をメモリで持ち、クールダウンを判定する。

    メッセージごとに DB を読まないためプロセス内の記録で足りる（再起動で消えても、
    次の 1 通が加算されるだけ）。`now` は単調増加の秒（`time.monotonic()`）を渡す。
    """

    __slots__ = ("_last",)

    def __init__(self) -> None:
        self._last: dict[tuple[int, int], float] = {}

    def allow(
        self,
        guild_id: int,
        user_id: int,
        *,
        cooldown_seconds: int,
        now: float,
    ) -> bool:
        """クールダウンが明けていれば記録を更新して `True`。"""
        key = (guild_id, user_id)
        last = self._last.get(key)
        if last is not None and now - last < max(0, int(cooldown_seconds)):
            return False
        self._last[key] = now
        return True

    def clear_guild(self, guild_id: int) -> int:
        keys = [key for key in self._last if key[0] == guild_id]
        for key in keys:
            del self._last[key]
        return len(keys)

    def prune(self, *, now: float, retention_seconds: float) -> int:
        """古い記録を捨てる（無制限にメモリを持たない）。戻り値は捨てた件数。"""
        cutoff = now - retention_seconds
        stale = [key for key, stamp in self._last.items() if stamp < cutoff]
        for key in stale:
            del self._last[key]
        return len(stale)

    def __len__(self) -> int:
        return len(self._last)


def validate_level(value: Any) -> int:
    """報酬ロールの対象レベルを 1〜1000 の整数として検証する。"""
    if isinstance(value, bool):
        raise ValueError(f"レベルは 1〜{MAX_LEVEL} の整数で指定してください。")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"レベルは 1〜{MAX_LEVEL} の整数で指定してください。") from exc
    if not 1 <= number <= MAX_LEVEL:
        raise ValueError(f"レベルは 1〜{MAX_LEVEL} の整数で指定してください。")
    return number


# --------------------------------------------------------------------------- #
# 設定
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _safe_id(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_int_list(value: Any) -> list[int]:
    if not value:
        return []
    try:
        raw = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        logger.warning("level_config のチャンネル一覧が読めません: %r", value)
        return []
    if not isinstance(raw, list):
        return []
    result: list[int] = []
    for item in raw:
        number = _safe_id(item)
        if number is not None and number > 0 and number not in result:
            result.append(number)
    return result


def _safe_cooldown(value: Any) -> int:
    try:
        return validate_cooldown(value)
    except ValueError:
        return DEFAULT_COOLDOWN_SECONDS


def _safe_xp_range(row: Any) -> tuple[int, int]:
    try:
        return validate_xp_range(row["xp_min"], row["xp_max"])
    except (ValueError, KeyError, IndexError):
        return DEFAULT_XP_MIN, DEFAULT_XP_MAX


def _coerce_id_list(value: Any, *, field_name: str) -> list[int]:
    """ID の配列を検証する（文字列を 1 文字ずつ分解しない）。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set)):
        raise ValueError(f"{field_name} は ID の配列で指定してください。")
    result: list[int] = []
    for item in value:
        if isinstance(item, bool):
            raise ValueError(f"{field_name} は数値の ID で指定してください。")
        try:
            number = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name} は数値の ID で指定してください。") from exc
        if number <= 0:
            raise ValueError(f"{field_name} の ID が不正です。")
        if number not in result:
            result.append(number)
    if len(result) > MAX_EXCLUDED_CHANNELS:
        raise ValueError(f"{field_name} は {MAX_EXCLUDED_CHANNELS} 個までです。")
    return result


def _row_to_config(row: Any) -> LevelConfig:
    xp_min, xp_max = _safe_xp_range(row)
    return LevelConfig(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        cooldown_seconds=_safe_cooldown(row["cooldown_seconds"]),
        excluded_channel_ids=_safe_int_list(row["excluded_channel_ids"]),
        notify_channel_id=_safe_id(row["notify_channel_id"]),
        notify_enabled=bool(row["notify_enabled"]),
        xp_min=xp_min,
        xp_max=xp_max,
        updated_at=row["updated_at"],
        updated_by=_safe_id(row["updated_by"]),
    )


async def get_config(db: Database, guild_id: int) -> LevelConfig:
    """設定を返す。未保存なら既定値（OFF）を返し、DB には書き込まない。

    XP を加算するかの判断に使うため `db.read()` で読む（未 commit の値を見ない）。
    """
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM level_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return LevelConfig(guild_id=guild_id)
    return _row_to_config(row)


async def has_config(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM level_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def save_config(
    db: Database,
    guild_id: int,
    *,
    updated_by: int | None = None,
    exclude_add: int | None = None,
    exclude_remove: int | None = None,
    exclude_toggle: int | None = None,
    **fields: Any,
) -> tuple[LevelConfig, dict[str, dict[str, Any]]]:
    """設定を部分更新する（upsert）。戻り値は（新しい設定, 変わった項目）。

    変わった項目は `{キー: {"old": 旧値, "new": 新値}}`。変化が無ければ書き込まない
    （`updated_at` / `updated_by` も動かさない）。

    - 除外チャンネルの追加・解除は 1 件ずつ渡す（同じトランザクション内の最新の
      一覧へ反映し、同時に別のチャンネルを除外した管理者の変更を上書きしない）。
    - `exclude_toggle` は「入っていなければ追加、入っていれば解除」を **書き込み
      トランザクション内の最新の一覧**で決める（画面で読んでから反転すると、同時操作で
      片方の変更が失われるため）。
    - 通知は「チャンネル未設定」または `notify_enabled=False` のどちらでも止まる。
    """
    allowed = {
        "enabled",
        "cooldown_seconds",
        "excluded_channel_ids",
        "notify_channel_id",
        "notify_enabled",
        "xp_min",
        "xp_max",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"更新できない設定です: {', '.join(sorted(unknown))}")
    if "excluded_channel_ids" in fields and (exclude_add is not None or exclude_remove is not None):
        raise ValueError("除外チャンネルの一覧と、追加・解除は同時に指定できません。")
    if exclude_add is not None and exclude_remove is not None:
        raise ValueError("除外の追加と解除は同時に指定できません。")
    if exclude_toggle is not None and (exclude_add is not None or exclude_remove is not None):
        raise ValueError("除外の切り替えと、追加・解除は同時に指定できません。")
    if exclude_toggle is not None and "excluded_channel_ids" in fields:
        raise ValueError("除外チャンネルの一覧と、切り替えは同時に指定できません。")
    for key, label in (("enabled", "レベル機能の ON/OFF"), ("notify_enabled", "レベルアップ通知")):
        if key in fields and not isinstance(fields[key], bool):
            raise ValueError(f"{label} は True / False で指定してください。")

    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM level_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        current = _row_to_config(row) if row is not None else LevelConfig(guild_id=guild_id)

        new_channel = (
            _safe_id(fields["notify_channel_id"]) if "notify_channel_id" in fields else current.notify_channel_id
        )
        if "notify_channel_id" in fields and fields["notify_channel_id"] is not None:
            if isinstance(fields["notify_channel_id"], bool):
                raise ValueError("通知チャンネル ID は数値で指定してください。")
            if new_channel is None or not 1 <= new_channel <= 2**63 - 1:
                raise ValueError("通知チャンネル ID が不正です。")
        new_excluded = (
            _coerce_id_list(fields["excluded_channel_ids"], field_name="XP の対象から外すチャンネル")
            if "excluded_channel_ids" in fields
            else list(current.excluded_channel_ids)
        )
        if exclude_add is not None:
            added = _safe_id(exclude_add)
            if added is None or added <= 0:
                raise ValueError("除外するチャンネル ID が不正です。")
            if added not in new_excluded:
                new_excluded.append(added)
        if exclude_remove is not None:
            removed = _safe_id(exclude_remove)
            if removed is None or removed <= 0:
                raise ValueError("解除するチャンネル ID が不正です。")
            new_excluded = [channel_id for channel_id in new_excluded if channel_id != removed]
        if exclude_toggle is not None:
            toggled = _safe_id(exclude_toggle)
            if toggled is None or toggled <= 0:
                raise ValueError("除外を切り替えるチャンネル ID が不正です。")
            if toggled in new_excluded:
                new_excluded = [channel_id for channel_id in new_excluded if channel_id != toggled]
            else:
                new_excluded.append(toggled)
        new_excluded = _coerce_id_list(new_excluded, field_name="XP の対象から外すチャンネル")

        new_cooldown = (
            validate_cooldown(fields["cooldown_seconds"]) if "cooldown_seconds" in fields else current.cooldown_seconds
        )
        new_min = fields.get("xp_min", current.xp_min)
        new_max = fields.get("xp_max", current.xp_max)
        new_xp_min, new_xp_max = validate_xp_range(new_min, new_max)
        new_notify_enabled = bool(fields.get("notify_enabled", current.notify_enabled))

        new_config = LevelConfig(
            guild_id=guild_id,
            enabled=bool(fields.get("enabled", current.enabled)),
            cooldown_seconds=new_cooldown,
            excluded_channel_ids=new_excluded,
            notify_channel_id=new_channel,
            notify_enabled=new_notify_enabled,
            xp_min=new_xp_min,
            xp_max=new_xp_max,
            updated_at=current.updated_at,
            updated_by=current.updated_by,
        )
        changes: dict[str, dict[str, Any]] = {}
        for key in sorted(allowed):
            old_value = getattr(current, key)
            new_value = getattr(new_config, key)
            if old_value != new_value:
                changes[key] = {
                    "old": list(old_value) if isinstance(old_value, list) else old_value,
                    "new": list(new_value) if isinstance(new_value, list) else new_value,
                }
        if not changes:
            return current, {}

        stamp = _iso(_now())
        new_config.updated_at = stamp
        new_config.updated_by = _safe_id(updated_by)
        await conn.execute(
            """
            INSERT INTO level_config (
                guild_id, enabled, cooldown_seconds, excluded_channel_ids,
                notify_channel_id, notify_enabled, xp_min, xp_max, updated_at, updated_by
            ) VALUES (
                :guild_id, :enabled, :cooldown_seconds, :excluded_channel_ids,
                :notify_channel_id, :notify_enabled, :xp_min, :xp_max, :updated_at, :updated_by
            )
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                cooldown_seconds = excluded.cooldown_seconds,
                excluded_channel_ids = excluded.excluded_channel_ids,
                notify_channel_id = excluded.notify_channel_id,
                notify_enabled = excluded.notify_enabled,
                xp_min = excluded.xp_min,
                xp_max = excluded.xp_max,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            {
                "guild_id": guild_id,
                "enabled": int(new_config.enabled),
                "cooldown_seconds": new_config.cooldown_seconds,
                "excluded_channel_ids": json.dumps(new_config.excluded_channel_ids),
                "notify_channel_id": new_config.notify_channel_id,
                "notify_enabled": int(new_config.notify_enabled),
                "xp_min": new_config.xp_min,
                "xp_max": new_config.xp_max,
                "updated_at": new_config.updated_at,
                "updated_by": new_config.updated_by,
            },
        )
    return new_config, changes


# --------------------------------------------------------------------------- #
# 加算バッファ（メッセージごとに DB へ書かない）
# --------------------------------------------------------------------------- #
class XPBuffer:
    """ギルド・ユーザーごとの未確定 XP をメモリに溜める。

    1 メッセージごとに SQLite へコミットすると Raspberry Pi の SD カードと
    WAL に負担がかかるため、`flush()` でまとめて 1 トランザクションで書き込む。
    参照系（`/rank`・`/leaderboard`）は `pending_xp()` を足して未確定分も表示する。
    """

    __slots__ = ("_pending",)

    def __init__(self) -> None:
        self._pending: dict[tuple[int, int], PendingXP] = {}

    def add(self, guild_id: int, user_id: int, xp: int, *, channel_id: int | None = None) -> bool:
        """加算する。バッファの上限に達していて新規の利用者なら `False`。"""
        if xp <= 0:
            return False
        key = (guild_id, user_id)
        entry = self._pending.get(key)
        if entry is None:
            if len(self._pending) >= MAX_BUFFERED_USERS:
                logger.warning("XP バッファが上限に達したため加算をあきらめました guild=%s", guild_id)
                return False
            entry = PendingXP()
            self._pending[key] = entry
        entry.xp += int(xp)
        entry.messages += 1
        if channel_id is not None:
            entry.channel_id = channel_id
        return True

    def pending_xp(self, guild_id: int, user_id: int) -> int:
        entry = self._pending.get((guild_id, user_id))
        return entry.xp if entry is not None else 0

    def guild_pending(self, guild_id: int) -> dict[int, int]:
        """そのギルドの未確定 XP（ユーザー ID → XP）。"""
        return {user_id: entry.xp for (guild_key, user_id), entry in self._pending.items() if guild_key == guild_id}

    def size(self) -> int:
        return len(self._pending)

    def total_xp(self) -> int:
        return sum(entry.xp for entry in self._pending.values())

    def clear_guild(self, guild_id: int) -> int:
        """そのギルドの未確定分を捨てる（OFF にしたとき）。戻り値は捨てた利用者数。"""
        keys = [key for key in self._pending if key[0] == guild_id]
        for key in keys:
            del self._pending[key]
        return len(keys)

    def clear_user(self, guild_id: int, user_id: int) -> bool:
        """その利用者の未確定分を捨てる（XP のリセット時）。戻り値は捨てたかどうか。"""
        return self._pending.pop((guild_id, user_id), None) is not None

    def drain(self) -> dict[tuple[int, int], PendingXP]:
        """未確定分をすべて取り出す（`flush()` 専用）。失敗時は `restore()` で戻す。"""
        drained = self._pending
        self._pending = {}
        return drained

    def restore(self, entries: Mapping[tuple[int, int], PendingXP]) -> None:
        """フラッシュに失敗した分を戻す（加算を取りこぼさない）。"""
        for key, value in entries.items():
            entry = self._pending.get(key)
            if entry is None:
                self._pending[key] = PendingXP(xp=value.xp, messages=value.messages, channel_id=value.channel_id)
            else:
                entry.xp += value.xp
                entry.messages += value.messages
                # 既存側に新しい通知先があれば、復元値の古い値で上書きしない。
                if entry.channel_id is None and value.channel_id is not None:
                    entry.channel_id = value.channel_id


# --------------------------------------------------------------------------- #
# 書き込み（フラッシュ）と参照
# --------------------------------------------------------------------------- #
async def flush(db: Database, buffer: XPBuffer) -> list[LevelUp]:
    """バッファを一括で書き込み、レベルアップした利用者を返す。

    - 書き込みは 1 つのトランザクションで行う。
    - 同じトランザクション内で各ギルドの**最新の設定**を読み、OFF（または行が無い）
      ギルドの分は書き込まずに捨てる（OFF のギルドに DB 行を作らない）。
    - レベルアップした分の報酬ロールは同じトランザクションで `level_pending_rewards` に残し、
      付与が終わるまで再開できるようにする（シャットダウンで取りこぼさない）。
    - 失敗したら取り出した分をバッファへ戻して例外を投げる（加算を取りこぼさない）。
    """
    drained = buffer.drain()
    if not drained:
        return []
    level_ups: list[LevelUp] = []
    try:
        async with db.transaction() as conn:
            configs: dict[int, bool] = {}
            for (guild_id, user_id), pending in drained.items():
                if pending.xp <= 0:
                    continue
                if guild_id not in configs:
                    cursor = await conn.execute("SELECT enabled FROM level_config WHERE guild_id = ?", (guild_id,))
                    row = await cursor.fetchone()
                    await cursor.close()
                    configs[guild_id] = bool(row["enabled"]) if row is not None else False
                if not configs[guild_id]:
                    continue
                cursor = await conn.execute(
                    "SELECT xp, level, messages FROM level_users WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
                row = await cursor.fetchone()
                await cursor.close()
                old_xp = int(row["xp"]) if row is not None else 0
                old_level = int(row["level"]) if row is not None else 0
                old_messages = int(row["messages"]) if row is not None else 0
                new_xp = old_xp + pending.xp
                new_level = level_for_xp(new_xp)
                new_messages = old_messages + pending.messages
                await conn.execute(
                    """
                    INSERT INTO level_users (guild_id, user_id, xp, level, messages, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET
                        xp = excluded.xp,
                        level = excluded.level,
                        messages = excluded.messages,
                        updated_at = excluded.updated_at
                    """,
                    (guild_id, user_id, new_xp, new_level, new_messages, _iso(_now())),
                )
                if new_level > old_level:
                    # 付与する報酬は同じトランザクションで「付与待ち」に残す（シャットダウンでも失わない）。
                    await _enqueue_rewards(
                        conn,
                        guild_id,
                        user_id,
                        from_level=old_level + 1,
                        to_level=new_level,
                        now=_iso(_now()),
                    )
                    level_ups.append(
                        LevelUp(
                            guild_id=guild_id,
                            user_id=user_id,
                            old_level=old_level,
                            new_level=new_level,
                            xp=new_xp,
                            messages=new_messages,
                            channel_id=pending.channel_id,
                        )
                    )
    except BaseException:
        buffer.restore(drained)
        raise
    return level_ups


async def get_user(db: Database, guild_id: int, user_id: int) -> LevelUser:
    """1 人の記録（未参加なら 0 のまま返す）。"""
    cursor = await db.conn.execute(
        "SELECT guild_id, user_id, xp, level, messages, updated_at FROM level_users WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return LevelUser(guild_id=guild_id, user_id=user_id)
    return LevelUser(
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        xp=int(row["xp"]),
        level=int(row["level"]),
        messages=int(row["messages"]),
        updated_at=row["updated_at"],
    )


async def count_users(db: Database, guild_id: int) -> int:
    """XP を持つ利用者の人数。"""
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM level_users WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["n"]) if row is not None else 0


async def rank_position(
    db: Database,
    guild_id: int,
    xp: int,
    *,
    pending: Mapping[int, int] | None = None,
    exclude_user_id: int | None = None,
) -> int:
    """その XP の順位（1 始まり）。同点は同順位として扱う。

    未確定 XP（`pending`）も他の利用者の合計に足して比較する。`exclude_user_id` には
    順位を調べる本人を渡す（本人の未確定分は `xp` に含めて呼び出しているため、
    二重に数えない）。
    """
    if xp <= 0:
        return 0
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS n FROM level_users WHERE guild_id = ? AND xp > ?", (guild_id, xp)
    )
    row = await cursor.fetchone()
    await cursor.close()
    count = int(row["n"]) if row is not None else 0
    for user_id, extra in (pending or {}).items():
        if extra <= 0 or user_id == exclude_user_id:
            continue
        stored = await get_user(db, guild_id, user_id)
        # 保存済みが自分より上なら上で数えられている。未確定分ではじめて追い越した分だけ足す。
        if stored.xp <= xp < stored.xp + extra:
            count += 1
    return count + 1


async def leaderboard(
    db: Database,
    guild_id: int,
    *,
    page: int = 1,
    per_page: int = LEADERBOARD_PAGE_SIZE,
    pending: Mapping[int, int] | None = None,
) -> tuple[list[LeaderboardEntry], int, int]:
    """ランキングを返す（未確定 XP も合算する）。

    戻り値は（そのページの行, 総人数, 総ページ数）。未確定分で順位が入れ替わる
    利用者がいるため、上位 `page * per_page` 件に未確定分の利用者を足して並べ直す。
    """
    per_page = max(1, min(int(per_page), 25))
    page = max(1, int(page))
    extra = {user_id: xp for user_id, xp in (pending or {}).items() if xp > 0}
    need = page * per_page
    cursor = await db.conn.execute(
        "SELECT user_id, xp, level, messages FROM level_users WHERE guild_id = ? ORDER BY xp DESC, user_id ASC LIMIT ?",
        (guild_id, need + len(extra)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    merged: dict[int, LevelUser] = {}
    for row in rows:
        merged[int(row["user_id"])] = LevelUser(
            guild_id=guild_id,
            user_id=int(row["user_id"]),
            xp=int(row["xp"]),
            level=int(row["level"]),
            messages=int(row["messages"]),
        )
    pending_only = 0
    for user_id, xp in extra.items():
        entry = merged.get(user_id)
        if entry is None:
            entry = await get_user(db, guild_id, user_id)
            if entry.updated_at is None:
                # DB に行がまだ無い（未フラッシュだけの）利用者。総人数に含める。
                pending_only += 1
            merged[user_id] = entry
        entry.xp += xp
        entry.level = level_for_xp(entry.xp)
    ordered = sorted(merged.values(), key=lambda item: (-item.xp, item.user_id))
    total = await count_users(db, guild_id) + pending_only
    pages = max(1, (total + per_page - 1) // per_page)
    start = (page - 1) * per_page
    window = ordered[start : start + per_page]
    entries = [
        LeaderboardEntry(
            rank=start + index + 1, user_id=item.user_id, xp=item.xp, level=item.level, messages=item.messages
        )
        for index, item in enumerate(window)
    ]
    return entries, total, pages


async def set_xp(
    db: Database,
    guild_id: int,
    user_id: int,
    xp: int,
    *,
    messages: int | None = None,
) -> tuple[LevelUser, int]:
    """管理者向け: XP を指定値に置き換える。戻り値は（新しい記録, 変更前のレベル）。

    累計 XP の上限は `MAX_STORED_XP`（レベル上限を遥かに超える値）で、通常のメッセージで
    増えた累計を切り詰めない。管理者の入力値（`MAX_XP_AMOUNT` 以下）の検証は呼び出し側で行う。
    """
    amount = int(xp)
    if amount < 0 or amount > MAX_STORED_XP:
        raise ValueError("XP は 0 以上の整数で指定してください。")
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT xp, level, messages FROM level_users WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        row = await cursor.fetchone()
        await cursor.close()
        old_level = int(row["level"]) if row is not None else 0
        old_messages = int(row["messages"]) if row is not None else 0
        new_level = level_for_xp(amount)
        new_messages = old_messages if messages is None else max(0, int(messages))
        await conn.execute(
            """
            INSERT INTO level_users (guild_id, user_id, xp, level, messages, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                xp = excluded.xp,
                level = excluded.level,
                messages = excluded.messages,
                updated_at = excluded.updated_at
            """,
            (guild_id, user_id, amount, new_level, new_messages, _iso(_now())),
        )
        if new_level > old_level:
            await _enqueue_rewards(
                conn, guild_id, user_id, from_level=old_level + 1, to_level=new_level, now=_iso(_now())
            )
    return (
        LevelUser(
            guild_id=guild_id,
            user_id=user_id,
            xp=amount,
            level=new_level,
            messages=new_messages,
        ),
        old_level,
    )


async def add_xp(db: Database, guild_id: int, user_id: int, amount: int) -> tuple[LevelUser, int]:
    """管理者向け: 現在の XP に加算する（負の値で減算）。戻り値は（新しい記録, 変更前のレベル）。"""
    delta = int(amount)
    if not -MAX_XP_AMOUNT <= delta <= MAX_XP_AMOUNT:
        raise ValueError(f"増減は -{MAX_XP_AMOUNT:,}〜{MAX_XP_AMOUNT:,} の整数で指定してください。")
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT xp, level, messages FROM level_users WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        row = await cursor.fetchone()
        await cursor.close()
        old_xp = int(row["xp"]) if row is not None else 0
        old_level = int(row["level"]) if row is not None else 0
        old_messages = int(row["messages"]) if row is not None else 0
        new_xp = max(0, min(old_xp + delta, MAX_STORED_XP))
        new_level = level_for_xp(new_xp)
        await conn.execute(
            """
            INSERT INTO level_users (guild_id, user_id, xp, level, messages, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                xp = excluded.xp,
                level = excluded.level,
                messages = excluded.messages,
                updated_at = excluded.updated_at
            """,
            (guild_id, user_id, new_xp, new_level, old_messages, _iso(_now())),
        )
        if new_level > old_level:
            await _enqueue_rewards(
                conn, guild_id, user_id, from_level=old_level + 1, to_level=new_level, now=_iso(_now())
            )
    return (
        LevelUser(guild_id=guild_id, user_id=user_id, xp=new_xp, level=new_level, messages=old_messages),
        old_level,
    )


async def reset_user(db: Database, guild_id: int, user_id: int) -> bool:
    """1 人の XP を削除する。戻り値は削除したかどうか。

    付与待ちの報酬（`level_pending_rewards`）も同じトランザクションで捨てる。
    残すと、リセット後に定期処理・再開処理が古いレベルの報酬ロールを付与してしまう。
    （メモリ上の未確定 XP は呼び出し側の Cog が `XPBuffer.clear_user` で捨てる。）
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM level_users WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
        deleted = cursor.rowcount
        await cursor.close()
        await conn.execute("DELETE FROM level_pending_rewards WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
    return bool(deleted and deleted > 0)


async def reset_guild(db: Database, guild_id: int) -> int:
    """ギルド全員の XP を削除する（設定は残す）。戻り値は削除件数。

    付与待ちの報酬も全員分まとめて捨てる（`reset_user` と同じ理由）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM level_users WHERE guild_id = ?", (guild_id,))
        deleted = max(cursor.rowcount, 0)
        await cursor.close()
        await conn.execute("DELETE FROM level_pending_rewards WHERE guild_id = ?", (guild_id,))
    return deleted


# --------------------------------------------------------------------------- #
# 報酬ロール
# --------------------------------------------------------------------------- #
async def rewards(db: Database, guild_id: int) -> list[RewardRole]:
    """ギルドの報酬ロール（レベルの昇順）。"""
    cursor = await db.conn.execute(
        "SELECT guild_id, level, role_id, created_at, created_by FROM level_rewards WHERE guild_id = ? ORDER BY level ASC",
        (guild_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        RewardRole(
            guild_id=int(row["guild_id"]),
            level=int(row["level"]),
            role_id=int(row["role_id"]),
            created_at=row["created_at"],
            created_by=_safe_id(row["created_by"]),
        )
        for row in rows
    ]


async def rewards_between(db: Database, guild_id: int, *, from_level: int, to_level: int) -> list[RewardRole]:
    """`from_level` 〜 `to_level`（両端を含む）の報酬ロール。"""
    if to_level < from_level:
        return []
    cursor = await db.conn.execute(
        """
        SELECT guild_id, level, role_id, created_at, created_by FROM level_rewards
        WHERE guild_id = ? AND level BETWEEN ? AND ?
        ORDER BY level ASC
        """,
        (guild_id, int(from_level), int(to_level)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        RewardRole(
            guild_id=int(row["guild_id"]),
            level=int(row["level"]),
            role_id=int(row["role_id"]),
            created_at=row["created_at"],
            created_by=_safe_id(row["created_by"]),
        )
        for row in rows
    ]


async def set_reward(
    db: Database,
    guild_id: int,
    level: int,
    role_id: int,
    *,
    created_by: int | None = None,
) -> tuple[RewardRole, int | None]:
    """レベルに報酬ロールを設定する（同じレベルは置き換え）。戻り値は（新設定, 以前のロール ID）。"""
    target = validate_level(level)
    role = _safe_id(role_id)
    if role is None or role <= 0:
        raise ValueError("報酬ロールの ID が不正です。")
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT role_id FROM level_rewards WHERE guild_id = ? AND level = ?", (guild_id, target)
        )
        row = await cursor.fetchone()
        await cursor.close()
        previous = int(row["role_id"]) if row is not None else None
        await conn.execute(
            """
            INSERT INTO level_rewards (guild_id, level, role_id, created_at, created_by)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, level) DO UPDATE SET
                role_id = excluded.role_id,
                created_at = excluded.created_at,
                created_by = excluded.created_by
            """,
            (guild_id, target, role, _iso(_now()), _safe_id(created_by)),
        )
    return RewardRole(guild_id=guild_id, level=target, role_id=role, created_by=created_by), previous


async def remove_reward(db: Database, guild_id: int, level: int) -> bool:
    """レベルの報酬設定を削除する。戻り値は削除したかどうか。"""
    target = validate_level(level)
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM level_rewards WHERE guild_id = ? AND level = ?", (guild_id, target))
        deleted = cursor.rowcount
        await cursor.close()
    return bool(deleted and deleted > 0)


async def touch_config(db: Database, guild_id: int, *, updated_by: int | None) -> None:
    """設定以外の管理操作（報酬ロール・XP 編集・リセット）でも更新者・更新日時を残す。

    設定行が無いギルドでは何もしない（OFF のギルドに行を作らない）。
    """
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE level_config SET updated_at = ?, updated_by = ? WHERE guild_id = ?",
            (_iso(_now()), _safe_id(updated_by), guild_id),
        )


async def count_rewards(db: Database, guild_id: int) -> int:
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM level_rewards WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["n"]) if row is not None else 0


# --------------------------------------------------------------------------- #
# 報酬ロールの付与待ち（シャットダウンで取りこぼさない）
# --------------------------------------------------------------------------- #
async def _enqueue_rewards(
    conn: Any,
    guild_id: int,
    user_id: int,
    *,
    from_level: int,
    to_level: int,
    now: str,
) -> int:
    """到達したレベルのうち、報酬が設定されているものを付与待ちにする（トランザクション内用）。"""
    if to_level < from_level:
        return 0
    cursor = await conn.execute(
        """
        INSERT OR IGNORE INTO level_pending_rewards (guild_id, user_id, level, created_at)
        SELECT ?, ?, level, ? FROM level_rewards
        WHERE guild_id = ? AND level BETWEEN ? AND ?
        """,
        (guild_id, user_id, now, guild_id, int(from_level), int(to_level)),
    )
    inserted = max(cursor.rowcount, 0)
    await cursor.close()
    return inserted


async def pending_rewards(db: Database, guild_id: int) -> list[PendingReward]:
    """付与待ちの報酬（報酬が削除された行は対象外。`cleanup_pending_rewards()` で掃除）。"""
    cursor = await db.conn.execute(
        """
        SELECT p.guild_id, p.user_id, p.level, p.attempts, r.role_id
        FROM level_pending_rewards AS p
        JOIN level_rewards AS r ON r.guild_id = p.guild_id AND r.level = p.level
        WHERE p.guild_id = ?
        ORDER BY p.level ASC, p.user_id ASC
        """,
        (guild_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        PendingReward(
            guild_id=int(row["guild_id"]),
            user_id=int(row["user_id"]),
            level=int(row["level"]),
            role_id=int(row["role_id"]),
            attempts=int(row["attempts"]),
        )
        for row in rows
    ]


async def finish_pending_reward(db: Database, guild_id: int, user_id: int, level: int) -> bool:
    """付与待ちを完了（または確定した不適格）として削除する。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "DELETE FROM level_pending_rewards WHERE guild_id = ? AND user_id = ? AND level = ?",
            (guild_id, user_id, int(level)),
        )
        deleted = max(cursor.rowcount, 0)
        await cursor.close()
    return deleted > 0


async def fail_pending_reward(
    db: Database,
    guild_id: int,
    user_id: int,
    level: int,
    *,
    max_attempts: int = MAX_REWARD_ATTEMPTS,
) -> tuple[int, bool]:
    """一時的な失敗を数える。上限に達したら諦めて削除する。

    戻り値は（試行回数, 削除したか）。権限不足などが続くたびに永久に再試行しない。
    """
    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE level_pending_rewards SET attempts = attempts + 1, last_attempt_at = ?
            WHERE guild_id = ? AND user_id = ? AND level = ?
            """,
            (_iso(_now()), guild_id, user_id, int(level)),
        )
        cursor = await conn.execute(
            "SELECT attempts FROM level_pending_rewards WHERE guild_id = ? AND user_id = ? AND level = ?",
            (guild_id, user_id, int(level)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        attempts = int(row["attempts"]) if row is not None else 0
        dropped = False
        if attempts >= max(1, int(max_attempts)):
            cursor = await conn.execute(
                "DELETE FROM level_pending_rewards WHERE guild_id = ? AND user_id = ? AND level = ?",
                (guild_id, user_id, int(level)),
            )
            dropped = max(cursor.rowcount, 0) > 0
            await cursor.close()
    return attempts, dropped


async def cleanup_pending_rewards(db: Database, guild_id: int) -> int:
    """報酬が削除された付与待ちの行を消す（孤児を残さない）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            DELETE FROM level_pending_rewards
            WHERE guild_id = ? AND NOT EXISTS (
                SELECT 1 FROM level_rewards
                WHERE level_rewards.guild_id = level_pending_rewards.guild_id
                  AND level_rewards.level = level_pending_rewards.level
            )
            """,
            (guild_id,),
        )
        deleted = max(cursor.rowcount, 0)
        await cursor.close()
    return deleted


async def pending_reward_guilds(db: Database) -> list[int]:
    """付与待ちが残っているギルド（アンロード・起動直後の再開用）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT DISTINCT guild_id FROM level_pending_rewards")
        rows = await cursor.fetchall()
        await cursor.close()
    return [int(row["guild_id"]) for row in rows]


__all__ = [
    "MAX_EXCLUDED_CHANNELS",
    "MAX_LEVEL",
    "MAX_REWARD_ATTEMPTS",
    "MAX_STORED_XP",
    "MAX_XP_AMOUNT",
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_XP_MAX",
    "DEFAULT_XP_MIN",
    "FLUSH_INTERVAL_SECONDS",
    "LEADERBOARD_PAGE_SIZE",
    "LevelConfig",
    "LevelUp",
    "LevelUser",
    "LeaderboardEntry",
    "PendingReward",
    "PendingXP",
    "RewardRole",
    "CooldownTracker",
    "XPBuffer",
    "add_xp",
    "cleanup_pending_rewards",
    "count_rewards",
    "count_users",
    "fail_pending_reward",
    "finish_pending_reward",
    "flush",
    "get_config",
    "get_user",
    "has_config",
    "leaderboard",
    "level_for_xp",
    "level_progress",
    "pending_reward_guilds",
    "pending_rewards",
    "rank_position",
    "remove_reward",
    "reset_guild",
    "reset_user",
    "rewards",
    "rewards_between",
    "roll_xp",
    "save_config",
    "set_reward",
    "set_xp",
    "should_award_xp",
    "touch_config",
    "validate_cooldown",
    "validate_level",
    "validate_xp_amount",
    "validate_xp_range",
    "xp_for_level",
]
