"""スティッキーメッセージ（`sticky`）の設定・登録・再投稿の判定。

チャンネルの下部に残る固定メッセージ（スティッキー）を、ギルドごとに明示的に
ON にしたときだけ動かす（既定 OFF）。新着メッセージのたびに即座に削除・再投稿
すると連投でチャンネルが荒れるため、**デバウンス**（一定時間メッセージが
落ち着いてから実行）と**再投稿間隔の下限**を設ける。投稿済みメッセージの ID は
`sticky_messages.last_message_id` に永続化し、再起動後も古い 1 件を確実に消せる
ようにする（SPEC 9.14）。

この層は `discord` を import しない（Cog と将来の Web ダッシュボードで共有する）。
Discord への送信・削除は `cogs/sticky.py` が行い、ここは判定と DB 操作だけを持つ。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from services.database import Database
from services.timeutil import parse_datetime

logger = logging.getLogger(__name__)

# デバウンス（最後の新着から再投稿までの待ち時間）。
DEFAULT_DEBOUNCE_SECONDS = 5
MIN_DEBOUNCE_SECONDS = 1
MAX_DEBOUNCE_SECONDS = 60
# 再投稿間隔の下限（連投で何度も消して貼り直さないための最短間隔）。
DEFAULT_MIN_INTERVAL_SECONDS = 20
MIN_REPOST_INTERVAL_SECONDS = 10
MAX_REPOST_INTERVAL_SECONDS = 3600
# スティッキー本文の長さ（Discord の 1 メッセージ上限に合わせる）。
MIN_CONTENT_LENGTH = 1
MAX_CONTENT_LENGTH = 2000
# ギルドが登録できるスティッキーの数（DB と再投稿タスクの肥大化を防ぐ）。
MAX_STICKIES_PER_GUILD = 25
# 一覧で返す最大件数（`LIMIT -1`＝無制限を避ける）。
MAX_LISTED_STICKIES = 50
# 一時停止の理由（自動停止時のログ・一覧表示）の長さ。
MAX_PAUSE_REASON_LENGTH = 200


class SendingUnresolved(Exception):
    """送信途中の投稿を照合できず、削除を確定できない（登録と印は残す）。

    Cog の再読み込みでクラスが作り直されても同じ型で受け取れるよう、`services` 側に置く。
    """


@dataclass(slots=True)
class StickyConfig:
    """ギルド単位のスティッキー設定（既定は OFF）。"""

    guild_id: int
    enabled: bool = False
    debounce_seconds: int = DEFAULT_DEBOUNCE_SECONDS
    min_interval_seconds: int = DEFAULT_MIN_INTERVAL_SECONDS
    updated_at: str | None = None
    updated_by: int | None = None


@dataclass(slots=True)
class StickyMessage:
    """1 チャンネルのスティッキー（本文と、いま貼ってあるメッセージの ID）。"""

    guild_id: int
    channel_id: int
    content: str = ""
    paused: bool = False
    # 自動で停止した理由（権限不足・チャンネル削除など）。手動の一時停止では None。
    paused_reason: str | None = None
    # 送信の直前に記録する「送信中」の印（プロセス停止時の照合用）と、そのとき送った本文。
    pending_since: str | None = None
    pending_content: str | None = None
    last_message_id: int | None = None
    last_posted_at: str | None = None
    post_count: int = 0
    created_at: str | None = None
    created_by: int | None = None
    updated_at: str | None = None
    updated_by: int | None = None

    @property
    def active(self) -> bool:
        return not self.paused


@dataclass(slots=True)
class GuildStickies:
    """ギルドの設定と、そのギルドのスティッキー（チャンネル ID → 行）。"""

    config: StickyConfig
    stickies: dict[int, StickyMessage] = field(default_factory=dict)

    def active(self, channel_id: int) -> StickyMessage | None:
        """貼り直しの対象になるスティッキー（未登録・一時停止なら None）。"""
        sticky = self.stickies.get(channel_id)
        if sticky is None or not sticky.active:
            return None
        return sticky


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _safe_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 1 <= number <= 2**63 - 1:
        return None
    return number


def _validate_seconds(value: Any, *, minimum: int, maximum: int, label: str) -> int:
    """秒数を範囲内の整数として検証する（丸めずにエラーにする）。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} は {minimum}〜{maximum} 秒の整数で指定してください。")
    try:
        seconds = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} は {minimum}〜{maximum} 秒の整数で指定してください。") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{label} は {minimum}〜{maximum} 秒の整数で指定してください。")
    if not minimum <= seconds <= maximum:
        raise ValueError(f"{label} は {minimum}〜{maximum} 秒の範囲で指定してください。")
    return seconds


def validate_debounce(value: Any) -> int:
    """デバウンス（新着が落ち着くまでの待ち時間）を検証する。"""
    return _validate_seconds(
        value,
        minimum=MIN_DEBOUNCE_SECONDS,
        maximum=MAX_DEBOUNCE_SECONDS,
        label="デバウンス",
    )


def validate_interval(value: Any) -> int:
    """再投稿間隔の下限を検証する（短すぎる設定で連投に対応しないようにする）。"""
    return _validate_seconds(
        value,
        minimum=MIN_REPOST_INTERVAL_SECONDS,
        maximum=MAX_REPOST_INTERVAL_SECONDS,
        label="再投稿間隔の下限",
    )


def _clip_reason(value: Any) -> str | None:
    """一時停止の理由を 1 行にまとめ、長さを制限する。"""
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text[:MAX_PAUSE_REASON_LENGTH] or None


def validate_channel_id(value: Any) -> int:
    """チャンネル ID を検証する。"""
    channel_id = _safe_id(value)
    if channel_id is None:
        raise ValueError("チャンネル ID が不正です。")
    return channel_id


def validate_content(value: Any) -> str:
    """スティッキー本文を検証する（空・長すぎる本文を拒否する）。"""
    if not isinstance(value, str):
        raise ValueError("スティッキーの本文は文字列で指定してください。")
    # 前後の空白・改行だけは落とす（本文中の改行・マークダウンはそのまま使う）。
    content = value.strip()
    if len(content) < MIN_CONTENT_LENGTH:
        raise ValueError("スティッキーの本文が空です。表示したい文面を指定してください。")
    if len(content) > MAX_CONTENT_LENGTH:
        raise ValueError(f"スティッキーの本文は {MAX_CONTENT_LENGTH} 文字までです（現在 {len(content)} 文字）。")
    return content


def next_wait_seconds(
    sticky: StickyMessage,
    *,
    min_interval_seconds: int,
    now: datetime | None = None,
) -> float:
    """再投稿できるようになるまでの残り秒数（0 以上）。

    前回の投稿時刻が読めない（未投稿・壊れた値）なら 0（すぐ投稿してよい）。
    """
    posted_at = parse_datetime(sticky.last_posted_at)
    if posted_at is None:
        return 0.0
    base = now or _now()
    elapsed = (base.astimezone(UTC) - posted_at).total_seconds()
    return max(0.0, float(min_interval_seconds) - elapsed)


def is_already_last(sticky: StickyMessage, *, latest_message_id: int | None) -> bool:
    """最新メッセージがすでに現在のスティッキーか（なら再投稿しない）。"""
    if latest_message_id is None or sticky.last_message_id is None:
        return False
    return int(latest_message_id) == int(sticky.last_message_id)


def should_track(
    config: StickyConfig,
    sticky: StickyMessage | None,
    *,
    is_bot: bool,
    is_webhook: bool,
    is_system: bool,
    message_id: int | None,
) -> bool:
    """そのメッセージで再投稿を予約してよいか。

    Bot 自身の投稿（スティッキーを含む）・Webhook・システムメッセージは対象外にし、
    スティッキー自身のメッセージでも再帰しない（無限に貼り直さない）。
    """
    if not config.enabled:
        return False
    if sticky is None or sticky.paused:
        return False
    if is_bot or is_webhook or is_system:
        return False
    if message_id is None or sticky.last_message_id is None:
        return True
    return int(message_id) != int(sticky.last_message_id)


def _row_to_config(row: Any) -> StickyConfig:
    return StickyConfig(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        debounce_seconds=_safe_debounce(row["debounce_seconds"]),
        min_interval_seconds=_safe_interval(row["min_interval_seconds"]),
        updated_at=row["updated_at"],
        updated_by=_safe_id(row["updated_by"]),
    )


def _safe_debounce(value: Any) -> int:
    try:
        return validate_debounce(value)
    except ValueError:
        return DEFAULT_DEBOUNCE_SECONDS


def _safe_interval(value: Any) -> int:
    try:
        return validate_interval(value)
    except ValueError:
        return DEFAULT_MIN_INTERVAL_SECONDS


def _row_to_sticky(row: Any) -> StickyMessage:
    return StickyMessage(
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        content=str(row["content"]),
        paused=bool(row["paused"]),
        paused_reason=row["paused_reason"],
        pending_since=row["pending_since"],
        pending_content=row["pending_content"],
        last_message_id=_safe_id(row["last_message_id"]),
        last_posted_at=row["last_posted_at"],
        post_count=int(row["post_count"] or 0),
        created_at=row["created_at"],
        created_by=_safe_id(row["created_by"]),
        updated_at=row["updated_at"],
        updated_by=_safe_id(row["updated_by"]),
    )


async def get_config(db: Database, guild_id: int) -> StickyConfig:
    """設定を返す。未保存なら OFF の既定値を返し、DB には書き込まない。

    貼り直しの判断に使うため `db.read()` で読む（未 commit の値を見ない）。
    """
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM sticky_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return StickyConfig(guild_id=guild_id)
    return _row_to_config(row)


async def has_config(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM sticky_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def save_config(
    db: Database,
    guild_id: int,
    *,
    updated_by: int | None = None,
    **fields: Any,
) -> tuple[StickyConfig, dict[str, dict[str, Any]]]:
    """設定を部分更新する（upsert）。戻り値は（新しい設定, 変わった項目）。

    変わった項目は `{キー: {"old": 旧値, "new": 新値}}`。変化が無ければ書き込まない
    （`updated_at` / `updated_by` も動かさない）。
    """
    allowed = {"enabled", "debounce_seconds", "min_interval_seconds"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"更新できない設定です: {', '.join(sorted(unknown))}")
    if "enabled" in fields and not isinstance(fields["enabled"], bool):
        raise ValueError("スティッキーの ON/OFF は True / False で指定してください。")

    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM sticky_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        current = _row_to_config(row) if row is not None else StickyConfig(guild_id=guild_id)

        new_config = StickyConfig(
            guild_id=guild_id,
            enabled=bool(fields.get("enabled", current.enabled)),
            debounce_seconds=(
                validate_debounce(fields["debounce_seconds"])
                if "debounce_seconds" in fields
                else current.debounce_seconds
            ),
            min_interval_seconds=(
                validate_interval(fields["min_interval_seconds"])
                if "min_interval_seconds" in fields
                else current.min_interval_seconds
            ),
            updated_at=current.updated_at,
            updated_by=current.updated_by,
        )
        changes: dict[str, dict[str, Any]] = {}
        for key in sorted(allowed):
            old_value = getattr(current, key)
            new_value = getattr(new_config, key)
            if old_value != new_value:
                changes[key] = {"old": old_value, "new": new_value}
        if not changes:
            return current, {}

        stamp = _iso(_now())
        new_config.updated_at = stamp
        new_config.updated_by = _safe_id(updated_by)
        await conn.execute(
            """
            INSERT INTO sticky_config (
                guild_id, enabled, debounce_seconds, min_interval_seconds, updated_at, updated_by
            ) VALUES (
                :guild_id, :enabled, :debounce_seconds, :min_interval_seconds, :updated_at, :updated_by
            )
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                debounce_seconds = excluded.debounce_seconds,
                min_interval_seconds = excluded.min_interval_seconds,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            {
                "guild_id": guild_id,
                "enabled": int(new_config.enabled),
                "debounce_seconds": new_config.debounce_seconds,
                "min_interval_seconds": new_config.min_interval_seconds,
                "updated_at": new_config.updated_at,
                "updated_by": new_config.updated_by,
            },
        )
    return new_config, changes


async def touch_config(db: Database, guild_id: int, *, updated_by: int | None) -> None:
    """設定以外の管理操作（登録・削除・一時停止）の更新者を残す（行が無ければ作る）。"""
    stamp = _iso(_now())
    await db.write(
        """
        INSERT INTO sticky_config (guild_id, enabled, updated_at, updated_by)
        VALUES (?, 0, ?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
            updated_at = excluded.updated_at,
            updated_by = excluded.updated_by
        """,
        (guild_id, stamp, _safe_id(updated_by)),
    )


async def get_sticky(db: Database, guild_id: int, channel_id: int) -> StickyMessage | None:
    cursor = await db.conn.execute(
        "SELECT * FROM sticky_messages WHERE guild_id = ? AND channel_id = ?",
        (guild_id, channel_id),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row_to_sticky(row) if row is not None else None


async def list_stickies(db: Database, guild_id: int) -> list[StickyMessage]:
    """ギルドのスティッキーを登録順に返す。"""
    cursor = await db.conn.execute(
        "SELECT * FROM sticky_messages WHERE guild_id = ? ORDER BY created_at ASC, channel_id ASC LIMIT ?",
        (guild_id, MAX_LISTED_STICKIES),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row_to_sticky(row) for row in rows]


async def count_stickies(db: Database, guild_id: int) -> int:
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM sticky_messages WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["n"]) if row is not None else 0


async def load_guild(db: Database, guild_id: int) -> GuildStickies:
    """設定とスティッキーをまとめて読む（メッセージごとの読み取りを 2 回に抑える）。"""
    config = await get_config(db, guild_id)
    stickies = await list_stickies(db, guild_id)
    return GuildStickies(config=config, stickies={sticky.channel_id: sticky for sticky in stickies})


async def upsert_sticky(
    db: Database,
    guild_id: int,
    channel_id: int,
    content: str,
    *,
    actor_id: int | None = None,
) -> tuple[StickyMessage, bool, dict[str, dict[str, Any]]]:
    """1 チャンネルのスティッキーを登録・更新する。

    戻り値は（行, 新規作成か, 変わった項目）。本文が同じなら書き込まない。
    投稿済みのメッセージ ID（`last_message_id`）は本文を変えても保持し、
    次の再投稿で古い 1 件を消してから貼り直せるようにする。
    """
    safe_channel = validate_channel_id(channel_id)
    safe_content = validate_content(content)
    created = False
    changes: dict[str, dict[str, Any]] = {}
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM sticky_messages WHERE guild_id = ? AND channel_id = ?",
            (guild_id, safe_channel),
        )
        row = await cursor.fetchone()
        await cursor.close()
        stamp = _iso(_now())
        if row is None:
            cursor = await conn.execute("SELECT COUNT(*) AS n FROM sticky_messages WHERE guild_id = ?", (guild_id,))
            count_row = await cursor.fetchone()
            await cursor.close()
            if count_row is not None and int(count_row["n"]) >= MAX_STICKIES_PER_GUILD:
                raise ValueError(f"1 つのサーバーに登録できるスティッキーは {MAX_STICKIES_PER_GUILD} 件までです。")
            await conn.execute(
                """
                INSERT INTO sticky_messages (
                    guild_id, channel_id, content, paused, post_count, created_at, created_by, updated_at, updated_by
                ) VALUES (?, ?, ?, 0, 0, ?, ?, ?, ?)
                """,
                (guild_id, safe_channel, safe_content, stamp, _safe_id(actor_id), stamp, _safe_id(actor_id)),
            )
            created = True
        else:
            current = _row_to_sticky(row)
            if current.content != safe_content:
                changes["content"] = {"old": current.content, "new": safe_content}
                await conn.execute(
                    """
                    UPDATE sticky_messages
                    SET content = ?, updated_at = ?, updated_by = ?
                    WHERE guild_id = ? AND channel_id = ?
                    """,
                    (safe_content, stamp, _safe_id(actor_id), guild_id, safe_channel),
                )
        # 結果は同じトランザクション内で読み直す（コミット後に別の /sticky set が
        # 保存した本文を、この呼び出しの結果として返さないため）。
        cursor = await conn.execute(
            "SELECT * FROM sticky_messages WHERE guild_id = ? AND channel_id = ?",
            (guild_id, safe_channel),
        )
        saved_row = await cursor.fetchone()
        await cursor.close()
        if saved_row is None:  # 直後に別の経路で削除された場合（呼び出し側でエラーにする）
            raise RuntimeError("スティッキーの保存後に読み直せませんでした。")
        saved = _row_to_sticky(saved_row)
    return saved, created, changes


async def remove_sticky(
    db: Database,
    guild_id: int,
    channel_id: int,
    *,
    expected_created_at: str | None = None,
) -> StickyMessage | None:
    """スティッキーを削除し、削除した行を返す（投稿済みメッセージの削除に使う）。

    `expected_created_at` を渡すと、その登録（作成時刻＝世代を表す不変の値）と一致した
    ときだけ削除する。確認画面を出したあとに作り直された登録を誤って消さないため。
    """
    safe_channel = validate_channel_id(channel_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM sticky_messages WHERE guild_id = ? AND channel_id = ?",
            (guild_id, safe_channel),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        removed = _row_to_sticky(row)
        if expected_created_at is not None and removed.created_at != expected_created_at:
            return None
        await conn.execute(
            "DELETE FROM sticky_messages WHERE guild_id = ? AND channel_id = ?",
            (guild_id, safe_channel),
        )
    return removed


async def set_paused(
    db: Database,
    guild_id: int,
    channel_id: int | None,
    *,
    paused: bool,
    actor_id: int | None = None,
    reason: str | None = None,
) -> list[int]:
    """一時停止・再開する。`channel_id` が None ならギルドの全スティッキーが対象。

    `reason` は自動停止（権限不足など）の理由として残し、再開すると消す。
    戻り値は状態が変わったチャンネル ID の一覧（変わらなければ空）。
    """
    note = _clip_reason(reason) if paused else None
    stamp = _iso(_now())
    changed: list[int] = []
    async with db.transaction() as conn:
        if channel_id is None:
            cursor = await conn.execute(
                "SELECT channel_id FROM sticky_messages WHERE guild_id = ? AND paused <> ? ORDER BY channel_id",
                (guild_id, int(paused)),
            )
            changed = [int(row["channel_id"]) for row in await cursor.fetchall()]
            await cursor.close()
            if not changed:
                return []
            await conn.execute(
                "UPDATE sticky_messages SET paused = ?, paused_reason = ?, updated_at = ?, updated_by = ? "
                "WHERE guild_id = ? AND paused <> ?",
                (int(paused), note, stamp, _safe_id(actor_id), guild_id, int(paused)),
            )
        else:
            safe_channel = validate_channel_id(channel_id)
            cursor = await conn.execute(
                "SELECT paused FROM sticky_messages WHERE guild_id = ? AND channel_id = ?",
                (guild_id, safe_channel),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return []
            if bool(row["paused"]) == bool(paused):
                return []
            await conn.execute(
                "UPDATE sticky_messages SET paused = ?, paused_reason = ?, updated_at = ?, updated_by = ? "
                "WHERE guild_id = ? AND channel_id = ?",
                (int(paused), note, stamp, _safe_id(actor_id), guild_id, safe_channel),
            )
            changed = [safe_channel]
    return changed


async def record_post(
    db: Database,
    guild_id: int,
    channel_id: int,
    *,
    message_id: int,
    posted_at: datetime | None = None,
    expected_last_message_id: int | None,
    expected_created_at: str | None = None,
) -> bool:
    """貼り直したメッセージの ID を、読んだ時点の値と一致したときだけ記録する。

    条件付き UPDATE（compare-and-set）なので、別の経路が先に投稿した・一時停止された・
    削除・作り直された場合は記録せず `False` を返す（呼び出し側は自分が貼った 1 件を消す）。
    `expected_created_at` は登録の世代（作成時刻）で、削除して作り直された登録に
    古い投稿 ID を記録しないために使う。
    """
    safe_message = _safe_id(message_id)
    if safe_message is None:
        raise ValueError("メッセージ ID が不正です。")
    stamp = _iso(posted_at or _now())
    generation = str(expected_created_at) if expected_created_at is not None else None
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE sticky_messages
            SET last_message_id = ?, last_posted_at = ?, post_count = post_count + 1, pending_since = NULL,
                pending_content = NULL
            WHERE guild_id = ? AND channel_id = ? AND paused = 0 AND last_message_id IS ?
              AND (? IS NULL OR created_at = ?)
            """,
            (
                safe_message,
                stamp,
                guild_id,
                channel_id,
                expected_last_message_id,
                generation,
                generation,
            ),
        )
        changed = cursor.rowcount
        await cursor.close()
    return changed == 1


async def begin_send(
    db: Database,
    guild_id: int,
    channel_id: int,
    *,
    content: str | None = None,
    expected_created_at: str | None = None,
    now: datetime | None = None,
) -> bool:
    """送信の直前に「送信中」を記録する（プロセスが止まっても再起動後に照合できるように）。

    実際に送る本文（`content`）も一緒に保存する。送信後に本文が変わっても、照合は
    そのとき送った本文で行える（以前の送信を見失わない）。
    一時停止・削除・作り直し（世代の不一致）のときは記録せず `False` を返す。
    """
    generation = str(expected_created_at) if expected_created_at is not None else None
    stamp = _iso(now or _now())
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE sticky_messages
            SET pending_since = ?, pending_content = ?
            WHERE guild_id = ? AND channel_id = ? AND paused = 0 AND (? IS NULL OR created_at = ?)
            """,
            (stamp, content, guild_id, channel_id, generation, generation),
        )
        changed = cursor.rowcount
        await cursor.close()
    return changed == 1


async def clear_sending(db: Database, guild_id: int, channel_id: int) -> None:
    """「送信中」の印を消す（送信に失敗したとき）。"""
    await db.write(
        "UPDATE sticky_messages SET pending_since = NULL, pending_content = NULL WHERE guild_id = ? AND channel_id = ?",
        (guild_id, channel_id),
    )


async def adopt_message(
    db: Database,
    guild_id: int,
    channel_id: int,
    *,
    message_id: int,
    posted_at: datetime | None = None,
    expected_last_message_id: int | None = None,
    expected_created_at: str | None = None,
) -> bool:
    """再起動後の照合で見つけた投稿を、そのスティッキーの投稿として引き継ぐ。"""
    safe_message = _safe_id(message_id)
    if safe_message is None:
        raise ValueError("メッセージ ID が不正です。")
    generation = str(expected_created_at) if expected_created_at is not None else None
    stamp = _iso(posted_at or _now())
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE sticky_messages
            SET last_message_id = ?, last_posted_at = ?, post_count = post_count + 1, pending_since = NULL,
                pending_content = NULL
            WHERE guild_id = ? AND channel_id = ? AND last_message_id IS ?
              AND (? IS NULL OR created_at = ?)
            """,
            (safe_message, stamp, guild_id, channel_id, expected_last_message_id, generation, generation),
        )
        changed = cursor.rowcount
        await cursor.close()
    return changed == 1


async def pending_channels(db: Database) -> list[tuple[int, int]]:
    """「送信中」の印が残っている（＝送信の途中で止まった）ギルドとチャンネルを返す。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT guild_id, channel_id FROM sticky_messages WHERE pending_since IS NOT NULL"
            " ORDER BY guild_id, channel_id"
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [(int(row["guild_id"]), int(row["channel_id"])) for row in rows]


async def clear_last_message(
    db: Database,
    guild_id: int,
    channel_id: int,
    *,
    expected_last_message_id: int | None,
) -> bool:
    """投稿済みメッセージの記録を消す（外部で消された 1 件を忘れるとき）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE sticky_messages
            SET last_message_id = NULL
            WHERE guild_id = ? AND channel_id = ? AND last_message_id IS ?
            """,
            (guild_id, channel_id, expected_last_message_id),
        )
        changed = cursor.rowcount
        await cursor.close()
    return changed == 1


def describe_change(key: str, values: dict[str, Any]) -> str:
    """変更内容を 1 行の日本語にする（監査記録・結果表示用）。"""
    old, new = values.get("old"), values.get("new")
    labels = {
        "enabled": "スティッキー機能",
        "debounce_seconds": "デバウンス",
        "min_interval_seconds": "再投稿間隔の下限",
        "content": "本文",
    }
    label = labels.get(key, key)
    if key == "enabled":
        return f"{label}: {'ON' if old else 'OFF'} → {'ON' if new else 'OFF'}"
    if key in {"debounce_seconds", "min_interval_seconds"}:
        return f"{label}: {old} 秒 → {new} 秒"
    if key == "content":
        return f"{label}: {len(str(old or ''))} 文字 → {len(str(new or ''))} 文字"
    return f"{label}: {old} → {new}"
