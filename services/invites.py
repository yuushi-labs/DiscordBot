"""招待トラッカー（`invites`）の設定・招待キャッシュ・参加履歴の集計。

ギルド単位の明示 opt-in（既定 OFF）。OFF のギルドでは何も取得せず・保存しない。
有効なギルドだけが招待コードと `uses`（使用回数）のキャッシュを持ち、メンバー参加時に
最新の `guild.invites()` と比べて「どの招待コード・誰の作成した招待か」を特定する。

**帰属は推測しない（フェイルセーフ）**。次の場合は別の招待に帰属させず `unknown` として記録する:

- 招待一覧を取得できない（`manage_guild` 権限不足・レート制限・HTTP エラー）→ 理由を `resolution_detail` に残す
- キャッシュが無い（有効化直後・キャッシュ欠落）→ `cache_miss`
- 複数の招待で使用数が増えている（同時参加など）→ `ambiguous`
- どの招待の使用数も増えていない（一時招待が使用と同時に消えた・バニティ URL など）→
  `invite_gone` / `no_delta`
- 招待コードは分かっても招待者が分からない（退出済みなど）→ `inviter_unknown`
- バニティ URL の使用数が増えた場合は、招待者なしの `vanity` として記録する

参加 1 件は `invite_uses` に保存し、退出時に `state` を `left`（退出）または `fake`
（`fake_days` 以内の短期離脱）へ更新する。`new_account` は `new_account_days` 未満で
作られたアカウントかどうかの参考指標（0 で無効）。

この層は `discord` を import しない（Cog と Web ダッシュボードで共有する）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database
from services.revision import RevisionConflict, normalize_revision
from services.timeutil import parse_datetime

logger = logging.getLogger(__name__)

DEFAULT_FAKE_DAYS = 1
MIN_FAKE_DAYS = 1
MAX_FAKE_DAYS = 30
DEFAULT_NEW_ACCOUNT_DAYS = 7
MIN_NEW_ACCOUNT_DAYS = 0
MAX_NEW_ACCOUNT_DAYS = 90
# 招待コード・表示名の保存上限（DB と Embed を膨らませない）。
MAX_CODE_LENGTH = 64
MAX_NAME_LENGTH = 100
MAX_DETAIL_LENGTH = 64
# 履歴の取得上限。
DEFAULT_RECENT_LIMIT = 20
MAX_LIMIT = 200

# 帰属の種類。
RESOLUTIONS: dict[str, str] = {
    "invite": "招待コード",
    "vanity": "バニティ URL",
    "unknown": "特定できません",
}
# 特定できなかった理由（`resolution_detail`）の日本語表示。
DETAIL_LABELS: dict[str, str] = {
    "": "",
    "no_manage_guild": "Bot に「サーバー管理」権限がない",
    "rate_limited": "Discord のレート制限（HTTP 429）",
    "fetch_failed": "招待一覧を取得できなかった",
    "cache_miss": "招待キャッシュが無かった（有効化直後など）",
    "baseline_reset": "取得できなかった間の使用数を含むため、基準を作り直した",
    "ambiguous": "複数の招待で使用数が増えていて特定できない",
    "invite_gone": "一時招待などが使用と同時に消えた可能性がある",
    "no_delta": "どの招待の使用数も増えていない（バニティ URL・一時招待など）",
    "inviter_unknown": "招待コードは分かったが招待者が分からない",
}
# 参加者の状態。
STATES: dict[str, str] = {
    "regular": "在籍",
    "left": "退出",
    "fake": "Fake（短期離脱）",
}

_UNSET: Any = object()


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _clip(text: Any, limit: int) -> str:
    value = "" if text is None else str(text)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _safe_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 1 <= number <= 2**63 - 1:
        return None
    return number


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, number)


def _clean_code(value: Any) -> str:
    if value is None:
        return ""
    return _clip(str(value).strip(), MAX_CODE_LENGTH)


def _clean_name(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return _clip(text, MAX_NAME_LENGTH) if text else None


# --------------------------------------------------------------------------- #
# データクラス
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class InviteTrackerConfig:
    """ギルド単位の招待トラッカー設定（既定は OFF・Fake 判定 1 日・新規アカウント 7 日）。"""

    guild_id: int
    enabled: bool = False
    log_channel_id: int | None = None
    fake_days: int = DEFAULT_FAKE_DAYS
    new_account_days: int = DEFAULT_NEW_ACCOUNT_DAYS
    baseline_untrusted: bool = False
    revision: int = 0
    updated_at: str | None = None
    updated_by: int | None = None


@dataclass(slots=True)
class CachedInvite:
    """キャッシュした 1 招待（最後に取得したときの使用回数など）。"""

    guild_id: int
    code: str
    inviter_id: int | None = None
    inviter_name: str | None = None
    uses: int = 0
    max_uses: int = 0
    max_age: int = 0
    temporary: bool = False
    channel_id: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(slots=True)
class InviteUse:
    """参加 1 件の記録（招待の帰属と、その後の退出・Fake 判定）。"""

    id: int
    guild_id: int
    user_id: int
    user_name: str | None
    account_created_at: str | None
    invite_code: str | None
    inviter_id: int | None
    inviter_name: str | None
    resolution: str
    resolution_detail: str
    new_account: bool
    state: str
    joined_at: str
    left_at: str | None = None
    created_at: str | None = None


@dataclass(slots=True)
class Detection:
    """参加 1 件について、キャッシュと最新の招待一覧から判定した帰属結果。"""

    invite_code: str | None
    inviter_id: int | None
    inviter_name: str | None
    resolution: str
    detail: str = ""


@dataclass(slots=True)
class InviterStats:
    """招待者 1 人の集計（ランキング用）。"""

    inviter_id: int | None
    inviter_name: str | None
    total: int
    regular: int
    left: int
    fake: int
    new_accounts: int


@dataclass(slots=True)
class TrackerSummary:
    """ギルド全体の集計（状態画面・Web 用）。"""

    tracked: int = 0
    attributed: int = 0
    vanity: int = 0
    unknown: int = 0
    regular: int = 0
    left: int = 0
    fake: int = 0
    new_accounts: int = 0


# --------------------------------------------------------------------------- #
# 値の検証・表示ラベル
# --------------------------------------------------------------------------- #
def validate_fake_days(value: Any) -> int:
    """Fake 判定日数（1〜30 日）を検証する。"""
    message = f"Fake 判定日数は {MIN_FAKE_DAYS}〜{MAX_FAKE_DAYS} 日で指定してください。"
    if isinstance(value, bool) or value is None:
        raise ValueError(message)
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(message)
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not MIN_FAKE_DAYS <= days <= MAX_FAKE_DAYS:
        raise ValueError(message)
    return days


def validate_new_account_days(value: Any) -> int:
    """新規アカウントの参考指標にする日数（0〜90 日・0 で無効）を検証する。"""
    message = (
        f"新規アカウントの日数は {MIN_NEW_ACCOUNT_DAYS}〜{MAX_NEW_ACCOUNT_DAYS} 日で指定してください（0 で無効）。"
    )
    if isinstance(value, bool) or value is None:
        raise ValueError(message)
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(message)
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not MIN_NEW_ACCOUNT_DAYS <= days <= MAX_NEW_ACCOUNT_DAYS:
        raise ValueError(message)
    return days


def resolution_label(resolution: str) -> str:
    return RESOLUTIONS.get(str(resolution), str(resolution))


def state_label(state: str) -> str:
    return STATES.get(str(state), str(state))


def detail_label(detail: str) -> str:
    return DETAIL_LABELS.get(str(detail), str(detail))


def normalize_invite(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """招待オブジェクトの辞書を保存用に整える（コードが無い項目は `None`）。"""
    if not isinstance(raw, Mapping):
        return None
    code = _clean_code(raw.get("code"))
    if not code:
        return None
    created_at = raw.get("created_at")
    created_text: str | None = None
    if created_at is not None and str(created_at).strip():
        created_text = _clip(str(created_at).strip(), 64)
    return {
        "code": code,
        "inviter_id": _safe_id(raw.get("inviter_id")),
        "inviter_name": _clean_name(raw.get("inviter_name")),
        "uses": _int_or_zero(raw.get("uses")),
        "max_uses": _int_or_zero(raw.get("max_uses")),
        "max_age": _int_or_zero(raw.get("max_age")),
        "temporary": 1 if raw.get("temporary") else 0,
        "channel_id": _safe_id(raw.get("channel_id")),
        "created_at": created_text,
    }


def detect_used_invite(
    cached: Sequence[CachedInvite],
    fresh: Sequence[Mapping[str, Any]],
    *,
    vanity_code: str | None = None,
) -> Detection:
    """キャッシュと最新の招待一覧の `uses` の差分から、使われた招待を特定する（純粋関数）。

    推測で帰属させない。キャッシュが空・差分が無い・複数ある・招待者が分からない場合は
    安全側（`unknown` と理由）を返す。
    """
    vanity = _clean_code(vanity_code) or None
    if not cached:
        # キャッシュを初めて作るときは、以前の使用数と直前にいた参加者を区別できない。
        return Detection(None, None, None, "unknown", "cache_miss")
    cached_by_code = {item.code: item for item in cached}
    fresh_by_code: dict[str, Mapping[str, Any]] = {}
    for raw in fresh:
        normalized = normalize_invite(raw)
        if normalized is not None:
            fresh_by_code[str(normalized["code"])] = normalized
    candidates: list[tuple[Mapping[str, Any], int]] = []
    for code, invite in fresh_by_code.items():
        old = cached_by_code.get(code)
        if old is None:
            # キャッシュに無い新しい招待は、この参加より前の使用回数が分からない。
            continue
        delta = int(invite["uses"]) - int(old.uses)
        if delta > 0:
            candidates.append((invite, delta))
    if len(candidates) == 1:
        invite, _delta = candidates[0]
        code = str(invite["code"])
        if vanity is not None and code == vanity:
            return Detection(code, None, None, "vanity", "")
        inviter_id = _safe_id(invite.get("inviter_id"))
        if inviter_id is None:
            return Detection(code, None, None, "unknown", "inviter_unknown")
        return Detection(code, inviter_id, _clean_name(invite.get("inviter_name")), "invite", "")
    if len(candidates) > 1:
        return Detection(None, None, None, "unknown", "ambiguous")
    vanished = [
        item
        for item in cached
        if item.code not in fresh_by_code and (item.temporary or item.max_uses > 0 or item.max_age > 0)
    ]
    if vanished:
        return Detection(None, None, None, "unknown", "invite_gone")
    return Detection(None, None, None, "unknown", "no_delta")


def is_new_account(account_created_at: Any, *, new_account_days: int, now: datetime) -> bool:
    """アカウント作成から `new_account_days` 未満かを返す（0 以下・解釈不能なら False）。"""
    if new_account_days <= 0:
        return False
    created = parse_datetime(account_created_at)
    if created is None:
        return False
    return (now - created) < timedelta(days=new_account_days)


# --------------------------------------------------------------------------- #
# 行の変換
# --------------------------------------------------------------------------- #
def _row_to_config(row: Any) -> InviteTrackerConfig:
    return InviteTrackerConfig(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        log_channel_id=_safe_id(row["log_channel_id"]),
        fake_days=int(row["fake_days"]),
        new_account_days=int(row["new_account_days"]),
        baseline_untrusted=bool(row["baseline_untrusted"]),
        revision=int(row["revision"]),
        updated_at=row["updated_at"],
        updated_by=_safe_id(row["updated_by"]),
    )


def _row_to_cached(row: Any) -> CachedInvite:
    return CachedInvite(
        guild_id=int(row["guild_id"]),
        code=str(row["code"]),
        inviter_id=_safe_id(row["inviter_id"]),
        inviter_name=row["inviter_name"],
        uses=int(row["uses"] or 0),
        max_uses=int(row["max_uses"] or 0),
        max_age=int(row["max_age"] or 0),
        temporary=bool(row["temporary"]),
        channel_id=_safe_id(row["channel_id"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_use(row: Any) -> InviteUse:
    return InviteUse(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        user_name=row["user_name"],
        account_created_at=row["account_created_at"],
        invite_code=row["invite_code"],
        inviter_id=_safe_id(row["inviter_id"]),
        inviter_name=row["inviter_name"],
        resolution=str(row["resolution"]),
        resolution_detail=str(row["resolution_detail"] or ""),
        new_account=bool(row["new_account"]),
        state=str(row["state"]),
        joined_at=str(row["joined_at"]),
        left_at=row["left_at"],
        created_at=row["created_at"],
    )


def _check_revision(current_revision: int, expected_revision: Any) -> None:
    if expected_revision is None:
        return
    normalized = normalize_revision(expected_revision)
    if normalized == "absent":
        if current_revision == 0:
            return
    elif normalized is not None:
        try:
            if int(str(normalized)) == current_revision:
                return
        except (TypeError, ValueError):
            pass
    raise RevisionConflict("別の画面で設定が変更されました。画面を読み込み直してから、もう一度お試しください。")


async def _read_config_row(conn: Any, guild_id: int) -> Any:
    cursor = await conn.execute("SELECT * FROM invite_tracker_settings WHERE guild_id = ?", (int(guild_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _read_cache_rows(conn: Any, guild_id: int) -> list[CachedInvite]:
    cursor = await conn.execute(
        "SELECT * FROM invite_cache WHERE guild_id = ? ORDER BY code ASC",
        (int(guild_id),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row_to_cached(row) for row in rows]


async def _read_use_row(conn: Any, use_id: int) -> Any:
    cursor = await conn.execute("SELECT * FROM invite_uses WHERE id = ?", (int(use_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _replace_cache(conn: Any, guild_id: int, invites: Sequence[Mapping[str, Any]], now: str) -> None:
    """ギルドの招待キャッシュを最新の一覧で置き換える（消えた招待は削除する）。

    並行して古い一覧の取得結果が後から届いても、キャッシュの `uses` を下げない
    （残っている招待は `max(いまの値, 新しい値)` を保存する。古い写しで基準が戻り、
    次の参加が誤って帰属されるのを防ぐ）。招待者も分かる方（新しい値が無ければ前の値）を残す。
    """
    normalized: dict[str, dict[str, Any]] = {}
    for raw in invites:
        item = normalize_invite(raw)
        if item is not None:
            normalized[str(item["code"])] = item
    cached = {row.code: row for row in await _read_cache_rows(conn, guild_id)}
    await conn.execute("DELETE FROM invite_cache WHERE guild_id = ?", (int(guild_id),))
    for code, item in normalized.items():
        previous = cached.get(code)
        uses = max(int(item["uses"]), previous.uses) if previous is not None else int(item["uses"])
        inviter_id = item["inviter_id"]
        if inviter_id is None and previous is not None:
            inviter_id = previous.inviter_id
        inviter_name = item["inviter_name"]
        if not inviter_name and previous is not None:
            inviter_name = previous.inviter_name
        await conn.execute(
            """
            INSERT INTO invite_cache (
                guild_id, code, inviter_id, inviter_name, uses, max_uses, max_age,
                temporary, channel_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(guild_id),
                code,
                inviter_id,
                inviter_name,
                uses,
                item["max_uses"],
                item["max_age"],
                item["temporary"],
                item["channel_id"],
                item["created_at"],
                now,
            ),
        )


# --------------------------------------------------------------------------- #
# 設定（ギルド単位の ON/OFF・ログ CH・Fake 判定日数・新規アカウント日数）
# --------------------------------------------------------------------------- #
async def get_config(db: Database, guild_id: int) -> InviteTrackerConfig:
    """設定を返す。未保存なら OFF（既定値・revision 0）を返し、DB には書き込まない。"""
    async with db.read() as conn:
        row = await _read_config_row(conn, guild_id)
    if row is None:
        return InviteTrackerConfig(guild_id=int(guild_id))
    return _row_to_config(row)


async def enabled_configs(db: Database) -> list[InviteTrackerConfig]:
    """ON になっているギルドの設定を返す（起動時のキャッシュ準備用）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM invite_tracker_settings WHERE enabled = 1 ORDER BY guild_id")
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_config(row) for row in rows]


async def save_config(
    db: Database,
    guild_id: int,
    *,
    enabled: bool | None = None,
    log_channel_id: Any = _UNSET,
    fake_days: Any = None,
    new_account_days: Any = None,
    updated_by: int | None = None,
    expected_revision: Any = None,
) -> tuple[InviteTrackerConfig, dict[str, dict[str, Any]]]:
    """設定を部分更新する（upsert）。戻り値は（新しい設定, 変わった項目）。

    `log_channel_id` は未指定なら変更しない。`None` を渡すと通知先を解除する。
    変わった項目は `{キー: {"old": 旧値, "new": 新値}}`。変化が無ければ書き込まない。
    """
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("招待トラッカーの ON/OFF は True / False で指定してください。")
    new_channel: int | None | Any = _UNSET
    if log_channel_id is not _UNSET:
        new_channel = None if log_channel_id is None else _safe_id(log_channel_id)
        if log_channel_id is not None and new_channel is None:
            raise ValueError("ログチャンネルの ID が不正です。")
    new_fake_days = validate_fake_days(fake_days) if fake_days is not None else None
    new_account = validate_new_account_days(new_account_days) if new_account_days is not None else None
    actor = _safe_id(updated_by)
    now = _iso(_now())

    async with db.transaction() as conn:
        row = await _read_config_row(conn, guild_id)
        current = _row_to_config(row) if row is not None else InviteTrackerConfig(guild_id=int(guild_id))
        _check_revision(current.revision, expected_revision)
        target_enabled = current.enabled if enabled is None else enabled
        target_channel = current.log_channel_id if new_channel is _UNSET else new_channel
        target_fake = current.fake_days if new_fake_days is None else new_fake_days
        target_new_account = current.new_account_days if new_account is None else new_account
        # ON/OFF を切り替えたら基準を信用しない（ON の間・OFF の間に増えた使用数を次の参加に
        # 帰属させない。有効化時や起動時の refresh_cache、次の参加で基準を作り直す）。
        target_untrusted = True if target_enabled != current.enabled else current.baseline_untrusted
        changes: dict[str, dict[str, Any]] = {}
        if target_enabled != current.enabled:
            changes["enabled"] = {"old": current.enabled, "new": target_enabled}
        if target_channel != current.log_channel_id:
            changes["log_channel_id"] = {"old": current.log_channel_id, "new": target_channel}
        if target_fake != current.fake_days:
            changes["fake_days"] = {"old": current.fake_days, "new": target_fake}
        if target_new_account != current.new_account_days:
            changes["new_account_days"] = {"old": current.new_account_days, "new": target_new_account}
        if not changes:
            return current, {}
        new_revision = current.revision + 1
        await conn.execute(
            """
            INSERT INTO invite_tracker_settings (
                guild_id, enabled, log_channel_id, fake_days, new_account_days,
                baseline_untrusted, revision, updated_at, updated_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                log_channel_id = excluded.log_channel_id,
                fake_days = excluded.fake_days,
                new_account_days = excluded.new_account_days,
                baseline_untrusted = excluded.baseline_untrusted,
                revision = excluded.revision,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                int(guild_id),
                int(target_enabled),
                target_channel,
                target_fake,
                target_new_account,
                int(target_untrusted),
                new_revision,
                now,
                actor,
            ),
        )
    saved = InviteTrackerConfig(
        guild_id=int(guild_id),
        enabled=target_enabled,
        log_channel_id=target_channel,
        fake_days=target_fake,
        new_account_days=target_new_account,
        baseline_untrusted=bool(target_untrusted),
        revision=new_revision,
        updated_at=now,
        updated_by=actor,
    )
    return saved, changes


# --------------------------------------------------------------------------- #
# 招待キャッシュ
# --------------------------------------------------------------------------- #
async def list_cache(db: Database, guild_id: int) -> list[CachedInvite]:
    async with db.read() as conn:
        return await _read_cache_rows(conn, guild_id)


async def replace_cache(
    db: Database,
    guild_id: int,
    invites: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> int:
    """招待キャッシュを最新の一覧で置き換える。戻り値はキャッシュした件数。"""
    stamp = _iso(now or _now())
    async with db.transaction() as conn:
        await _replace_cache(conn, guild_id, invites, stamp)
        # 招待一覧から作り直した基準は信用できる（取得失敗・OFF の間の印を外す）。
        await conn.execute(
            "UPDATE invite_tracker_settings SET baseline_untrusted = 0 WHERE guild_id = ?", (int(guild_id),)
        )
        rows = await _read_cache_rows(conn, guild_id)
    return len(rows)


async def upsert_cached_invite(
    db: Database,
    guild_id: int,
    invite: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """1 件の招待をキャッシュに追加・更新する（`on_invite_create` 用）。"""
    item = normalize_invite(invite)
    if item is None:
        return False
    stamp = _iso(now or _now())
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO invite_cache (
                guild_id, code, inviter_id, inviter_name, uses, max_uses, max_age,
                temporary, channel_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, code) DO UPDATE SET
                inviter_id = COALESCE(excluded.inviter_id, invite_cache.inviter_id),
                inviter_name = COALESCE(excluded.inviter_name, invite_cache.inviter_name),
                uses = MAX(invite_cache.uses, excluded.uses),
                max_uses = excluded.max_uses,
                max_age = excluded.max_age,
                temporary = excluded.temporary,
                channel_id = excluded.channel_id,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (
                int(guild_id),
                item["code"],
                item["inviter_id"],
                item["inviter_name"],
                item["uses"],
                item["max_uses"],
                item["max_age"],
                item["temporary"],
                item["channel_id"],
                item["created_at"],
                stamp,
            ),
        )
    return True


async def delete_cached_invite(db: Database, guild_id: int, code: str) -> bool:
    """1 件の招待をキャッシュから消す（`on_invite_delete` 用）。"""
    clean = _clean_code(code)
    if not clean:
        return False
    removed = await db.write(
        "DELETE FROM invite_cache WHERE guild_id = ? AND code = ?",
        (int(guild_id), clean),
    )
    return removed > 0


# --------------------------------------------------------------------------- #
# 参加・退出の記録
# --------------------------------------------------------------------------- #
async def record_join(
    db: Database,
    guild_id: int,
    *,
    user_id: Any,
    user_name: Any = None,
    account_created_at: Any = None,
    fresh_invites: Sequence[Mapping[str, Any]] | None = None,
    vanity_code: str | None = None,
    fetch_detail: str = "",
    now: datetime | None = None,
) -> InviteUse | None:
    """メンバー参加 1 件を記録する（無効なギルド・すでに在籍中のメンバーの重複参加は `None`）。

    - すでに `state='regular'` の記録があるメンバーは、重複した参加イベントとみなして
      新しい行を作らない（同じ人が在籍中に 2 件数えられてランキングが膨らむのを防ぐ）。
    - `fresh_invites` が `None` のときは招待一覧を取得できなかったものとして、理由
      （`fetch_detail`）付きの `unknown` を記録し、基準を信用しない印（`baseline_untrusted`）を立てる
      （キャッシュは変更しない）。
    - `fresh_invites` が一覧（空でも）のとき、基準が信用できない（取得失敗の後・OFF から ON に
      戻した直後で、まだ一覧から作り直していない）なら、たまった使用数の増加分を誰にも帰属させず
      `unknown`（`baseline_reset`／キャッシュが空なら `cache_miss`）として記録し、この一覧で
      基準を作り直す。信用できる基準のときだけ `uses` の差分で使われた招待を特定する。
    """
    safe_user = _safe_id(user_id)
    if safe_user is None:
        raise ValueError("メンバーの ID が不正です。")
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    stamp = _iso(moment)
    detail = _clip(fetch_detail or "fetch_failed", MAX_DETAIL_LENGTH)
    async with db.transaction() as conn:
        config_row = await _read_config_row(conn, guild_id)
        if config_row is None or not bool(config_row["enabled"]):
            # 機能が OFF（または有効化と同時に OFF に戻された）なら記録しない。
            return None
        active_cursor = await conn.execute(
            "SELECT id FROM invite_uses WHERE guild_id = ? AND user_id = ? AND state = 'regular' LIMIT 1",
            (int(guild_id), safe_user),
        )
        active_row = await active_cursor.fetchone()
        await active_cursor.close()
        if active_row is not None:
            # 在籍中のメンバーの参加イベントが重複して届いた（新しい行を作らない）。
            return None
        cached = await _read_cache_rows(conn, guild_id)
        untrusted = bool(config_row["baseline_untrusted"])
        if fresh_invites is None:
            detection = Detection(None, None, None, "unknown", detail or "fetch_failed")
            await conn.execute(
                "UPDATE invite_tracker_settings SET baseline_untrusted = 1 WHERE guild_id = ?", (int(guild_id),)
            )
        else:
            if untrusted:
                # 取得できなかった間・OFF の間に増えた使用数を含む可能性があるため、推測しない。
                reason = "baseline_reset" if cached else "cache_miss"
                detection = Detection(None, None, None, "unknown", reason)
            else:
                detection = detect_used_invite(cached, fresh_invites, vanity_code=vanity_code)
            await _replace_cache(conn, guild_id, fresh_invites, stamp)
            if untrusted:
                await conn.execute(
                    "UPDATE invite_tracker_settings SET baseline_untrusted = 0 WHERE guild_id = ?",
                    (int(guild_id),),
                )
        new_account_flag = is_new_account(
            account_created_at,
            new_account_days=int(config_row["new_account_days"]),
            now=moment,
        )
        cursor = await conn.execute(
            """
            INSERT INTO invite_uses (
                guild_id, user_id, user_name, account_created_at, invite_code, inviter_id, inviter_name,
                resolution, resolution_detail, new_account, state, joined_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'regular', ?, ?)
            """,
            (
                int(guild_id),
                safe_user,
                _clean_name(user_name),
                _iso_or_none(account_created_at),
                detection.invite_code,
                detection.inviter_id,
                detection.inviter_name,
                detection.resolution,
                _clip(detection.detail, MAX_DETAIL_LENGTH),
                1 if new_account_flag else 0,
                stamp,
                stamp,
            ),
        )
        use_id = cursor.lastrowid
        await cursor.close()
        if use_id is None:  # pragma: no cover - AUTOINCREMENT の INSERT 直後
            raise ValueError("参加を記録できませんでした。")
        row = await _read_use_row(conn, int(use_id))
    return _row_to_use(row) if row is not None else None


def _iso_or_none(value: Any) -> str | None:
    if value is None or not str(value).strip():
        return None
    parsed = parse_datetime(value)
    return parsed.isoformat() if parsed is not None else None


async def record_leave(
    db: Database,
    guild_id: int,
    user_id: Any,
    *,
    now: datetime | None = None,
) -> InviteUse | None:
    """メンバー退出を記録する（無効なギルド・記録の無いメンバーは `None`）。

    直近の在籍記録（`state='regular'`）を 1 件だけ更新する。参加から `fake_days` 日
    未満の退出は `fake`、それ以外は `left` にする。
    """
    safe_user = _safe_id(user_id)
    if safe_user is None:
        return None
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    stamp = _iso(moment)
    async with db.transaction() as conn:
        config_row = await _read_config_row(conn, guild_id)
        if config_row is None or not bool(config_row["enabled"]):
            return None
        fake_days = max(MIN_FAKE_DAYS, int(config_row["fake_days"]))
        cursor = await conn.execute(
            """
            SELECT * FROM invite_uses
            WHERE guild_id = ? AND user_id = ? AND state = 'regular'
            ORDER BY id DESC LIMIT 1
            """,
            (int(guild_id), safe_user),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        joined = parse_datetime(row["joined_at"])
        if joined is None:
            # 壊れた参加時刻は勝手に Fake と決めつけず、通常の退出として扱う。
            new_state = "left"
        elif (moment - joined) < timedelta(days=fake_days):
            new_state = "fake"
        else:
            new_state = "left"
        await conn.execute(
            "UPDATE invite_uses SET state = ?, left_at = ? WHERE id = ?",
            (new_state, stamp, int(row["id"])),
        )
        updated = await _read_use_row(conn, int(row["id"]))
    return _row_to_use(updated) if updated is not None else None


async def find_latest_use(db: Database, guild_id: int, user_id: Any) -> InviteUse | None:
    """そのメンバーの最新の参加記録（退出後も含む）を返す。"""
    safe_user = _safe_id(user_id)
    if safe_user is None:
        return None
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT * FROM invite_uses
            WHERE guild_id = ? AND user_id = ?
            ORDER BY joined_at DESC, id DESC LIMIT 1
            """,
            (int(guild_id), safe_user),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_use(row) if row is not None else None


async def recent_uses(db: Database, guild_id: int, *, limit: int = DEFAULT_RECENT_LIMIT) -> list[InviteUse]:
    """新しい順の参加記録（Web の一覧用）。"""
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM invite_uses WHERE guild_id = ? ORDER BY joined_at DESC, id DESC LIMIT ?",
            (int(guild_id), safe_limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_use(row) for row in rows]


async def leaderboard(db: Database, guild_id: int, *, limit: int = 10) -> list[InviterStats]:
    """招待者ごとの集計を、在籍（有効）が多い順に返す（招待コードを特定できた分だけ）。"""
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT inviter_id,
                   MAX(inviter_name) AS inviter_name,
                   COUNT(*) AS total,
                   SUM(CASE WHEN state = 'regular' THEN 1 ELSE 0 END) AS regular,
                   SUM(CASE WHEN state = 'left' THEN 1 ELSE 0 END) AS left,
                   SUM(CASE WHEN state = 'fake' THEN 1 ELSE 0 END) AS fake,
                   SUM(CASE WHEN new_account = 1 THEN 1 ELSE 0 END) AS new_accounts
            FROM invite_uses
            WHERE guild_id = ? AND resolution = 'invite' AND inviter_id IS NOT NULL
            GROUP BY inviter_id
            ORDER BY regular DESC, total DESC, inviter_id ASC
            LIMIT ?
            """,
            (int(guild_id), safe_limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [
        InviterStats(
            inviter_id=_safe_id(row["inviter_id"]),
            inviter_name=row["inviter_name"],
            total=int(row["total"] or 0),
            regular=int(row["regular"] or 0),
            left=int(row["left"] or 0),
            fake=int(row["fake"] or 0),
            new_accounts=int(row["new_accounts"] or 0),
        )
        for row in rows
    ]


async def count_inviters(db: Database, guild_id: int) -> int:
    """招待コードを特定できた招待者の人数（ランキングの合計表示用）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT COUNT(DISTINCT inviter_id) AS n FROM invite_uses
            WHERE guild_id = ? AND resolution = 'invite' AND inviter_id IS NOT NULL
            """,
            (int(guild_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["n"]) if row is not None else 0


async def summary(db: Database, guild_id: int) -> TrackerSummary:
    """ギルド全体の集計（追跡件数・帰属の内訳・状態の内訳）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT COUNT(*) AS tracked,
                   SUM(CASE WHEN resolution = 'invite' THEN 1 ELSE 0 END) AS attributed,
                   SUM(CASE WHEN resolution = 'vanity' THEN 1 ELSE 0 END) AS vanity,
                   SUM(CASE WHEN resolution = 'unknown' THEN 1 ELSE 0 END) AS unknown,
                   SUM(CASE WHEN state = 'regular' THEN 1 ELSE 0 END) AS regular,
                   SUM(CASE WHEN state = 'left' THEN 1 ELSE 0 END) AS left,
                   SUM(CASE WHEN state = 'fake' THEN 1 ELSE 0 END) AS fake,
                   SUM(CASE WHEN new_account = 1 THEN 1 ELSE 0 END) AS new_accounts
            FROM invite_uses WHERE guild_id = ?
            """,
            (int(guild_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return TrackerSummary()
    return TrackerSummary(
        tracked=int(row["tracked"] or 0),
        attributed=int(row["attributed"] or 0),
        vanity=int(row["vanity"] or 0),
        unknown=int(row["unknown"] or 0),
        regular=int(row["regular"] or 0),
        left=int(row["left"] or 0),
        fake=int(row["fake"] or 0),
        new_accounts=int(row["new_accounts"] or 0),
    )


async def reset_history(
    db: Database,
    guild_id: int,
    *,
    expected_revision: Any = None,
) -> int:
    """参加履歴（`invite_uses`）を削除し、削除件数を返す。

    招待キャッシュ（`invite_cache`）は残す（次の参加から引き続き帰属できる）。
    設定は変更しないが、`expected_revision` が渡されたときは設定の世代を照合する
    （古い画面からのリセットを拒否する）。
    """
    async with db.transaction() as conn:
        row = await _read_config_row(conn, guild_id)
        current_revision = int(row["revision"]) if row is not None else 0
        _check_revision(current_revision, expected_revision)
        cursor = await conn.execute("DELETE FROM invite_uses WHERE guild_id = ?", (int(guild_id),))
        deleted = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        await cursor.close()
    return int(deleted)
