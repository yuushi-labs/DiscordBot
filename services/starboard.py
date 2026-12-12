"""スターボード（`starboard`）の設定・許可チャンネル・スター集計・転載記録。

リアクション（既定 `⭐`）を集めたメッセージを、ギルドごとに指定した転載先
チャンネル（`board_channel_id`）へ Embed で紹介する。事故を避けるため、次の前提だけを
この層で守る（SPEC 9.15）。

- **ギルドごとの明示 opt-in（既定 OFF）**: 設定行が無い・OFF のギルドでは、
  リアクションを受けても 1 行も書かない（`get_config()` は既定値を返すだけ）。
- **転載対象は明示許可制**: `starboard_channels` に登録されたチャンネルだけを対象に
  する。転載先チャンネル自身は許可から自動で外し、無限ループを作らない。
- **誰が星を付けたかを 1 行ずつ残す**（`starboard_stars`）: 投稿者本人の自己スターと
  Bot のリアクションは記録しない。同じ人が何度付け直しても 1 票。
- **転載は 1 メッセージにつき 1 件**: `(guild_id, source_message_id)` を主キーにし、
  送信前の「確保（claim） → 送信 → 記録」を条件付き UPDATE で行う（二重投稿を防ぐ）。

この層は `discord` を import しない（Cog と将来の Web ダッシュボードで共有する）。
Discord の権限判定・送信・Embed の組み立ては `cogs/starboard.py` が行う。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database

logger = logging.getLogger(__name__)

# リアクションの絵文字（既定は ⭐）。カスタム絵文字は `name:id` の形で保存する。
DEFAULT_EMOJI = "⭐"
MAX_EMOJI_LENGTH = 64
# 転載に必要なスター数（既定 3・1〜25）。多すぎる値は実質「転載しない」になるため上限を置く。
DEFAULT_THRESHOLD = 3
MIN_THRESHOLD = 1
MAX_THRESHOLD = 25
# 転載対象として許可できるチャンネル数（DB・一覧の肥大化を防ぐ）。
MAX_ALLOWED_CHANNELS = 50
# 一覧で返す最大件数（`LIMIT -1`＝無制限を避ける）。
MAX_LISTED_ENTRIES = 25
# 転載する本文の長さ（Embed の description 上限 4096 に余裕を持たせる）。
MAX_CONTENT_LENGTH = 1500
# 転載に載せる画像の数（1 枚目は Embed の画像、残りはリンク）。
MAX_IMAGES = 4
# 送信前の確保（`board_message_id` が NULL の行）を「落ちた送信」とみなして取り直すまでの猶予。
CLAIM_STALE_SECONDS = 300

_EMOJI_TAG_RE = re.compile(r"<a?:([A-Za-z0-9_]{2,32}):(\d{5,25})>")


class StarboardError(Exception):
    """スターボードの操作が前提を満たさない（呼び出し側で日本語のエラーにする）。"""


@dataclass(slots=True)
class StarboardConfig:
    """ギルド単位のスターボード設定（既定は OFF）。"""

    guild_id: int
    enabled: bool = False
    board_channel_id: int | None = None
    emoji: str = DEFAULT_EMOJI
    threshold: int = DEFAULT_THRESHOLD
    updated_at: str | None = None
    updated_by: int | None = None

    @property
    def active(self) -> bool:
        """リアクションを拾ってよい状態か（ON かつ転載先が決まっている）。"""
        return self.enabled and self.board_channel_id is not None


@dataclass(slots=True)
class StarboardEntry:
    """1 メッセージの転載記録。`board_message_id` が NULL の間は「送信中」。"""

    guild_id: int
    source_message_id: int
    source_channel_id: int
    board_channel_id: int | None = None
    board_message_id: int | None = None
    author_id: int = 0
    star_count: int = 0
    created_at: str | None = None
    updated_at: str | None = None

    @property
    def posted(self) -> bool:
        return self.board_message_id is not None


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


def validate_channel_id(value: Any) -> int:
    """チャンネル ID を検証する。"""
    channel_id = _safe_id(value)
    if channel_id is None:
        raise ValueError("チャンネル ID が不正です。")
    return channel_id


def validate_threshold(value: Any) -> int:
    """転載に必要なスター数を検証する（1〜25 の整数）。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"しきい値は {MIN_THRESHOLD}〜{MAX_THRESHOLD} の整数で指定してください。")
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"しきい値は {MIN_THRESHOLD}〜{MAX_THRESHOLD} の整数で指定してください。") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"しきい値は {MIN_THRESHOLD}〜{MAX_THRESHOLD} の整数で指定してください。")
    if not MIN_THRESHOLD <= count <= MAX_THRESHOLD:
        raise ValueError(f"しきい値は {MIN_THRESHOLD}〜{MAX_THRESHOLD} の範囲で指定してください。")
    return count


def normalize_emoji(value: Any) -> str:
    """リアクションに使う絵文字を正規化する。

    `<:name:id>` / `<a:name:id>` 形式は `name:id`（Discord が返す形）に直す。
    空白・改行・制御文字を含む値は、リアクションとして一致しないため拒否する。
    """
    if not isinstance(value, str):
        raise ValueError("絵文字は文字列で指定してください。")
    text = value.strip()
    if not text:
        raise ValueError("絵文字が空です。`⭐` のような絵文字を指定してください。")
    match = _EMOJI_TAG_RE.fullmatch(text)
    if match is not None:
        text = f"{match.group(1)}:{match.group(2)}"
    if len(text) > MAX_EMOJI_LENGTH:
        raise ValueError(f"絵文字は {MAX_EMOJI_LENGTH} 文字までです。")
    if any(character.isspace() or ord(character) < 32 for character in text):
        raise ValueError("絵文字に空白や改行は使えません。")
    return text


def emoji_key(value: Any) -> str:
    """リアクションの絵文字を、設定値と比べられる文字列にする（一致しなければ空文字）。"""
    try:
        return normalize_emoji(value)
    except ValueError:
        return ""


def matches_emoji(configured: str, reaction: Any) -> bool:
    """設定した絵文字とリアクションが一致するか（カスタム絵文字は `name:id` で比較）。"""
    return bool(configured) and emoji_key(reaction) == configured


def channel_problem(*, is_text: bool, nsfw: bool, everyone_can_view: bool) -> str | None:
    """転載元にしてよいチャンネルかを判定する（よくない理由を返す）。

    `@everyone` が見られない非公開チャンネルや NSFW チャンネルから転載すると、
    見るべきでない人へ中身が漏れる。許可の設定時と、転載の実行直前に毎回通す。
    """
    if not is_text:
        return "転載元にはサーバー内のテキストチャンネルを指定してください。"
    if nsfw:
        return "NSFW チャンネルは転載元にできません（NSFW を解除してから許可してください）。"
    if not everyone_can_view:
        return (
            "`@everyone` が閲覧できない非公開チャンネルは転載元にできません。"
            "チャンネルの「チャンネルを見る」を `@everyone` に許可してから設定してください。"
        )
    return None


def is_safe_target(*, is_text: bool, nsfw: bool, everyone_can_view: bool) -> bool:
    """`channel_problem()` が問題なしを返すか（呼び出し側の読みやすさ用）。"""
    return channel_problem(is_text=is_text, nsfw=nsfw, everyone_can_view=everyone_can_view) is None


def qualifies_reactor(
    *,
    reactor_id: int | None,
    reactor_is_bot: bool,
    author_id: int | None,
    bot_id: int | None,
) -> bool:
    """そのリアクションをスターとして数えてよいか。

    メッセージ投稿者本人の自己スターと、Bot（この Bot 自身を含む）のリアクションは
    数えない。投稿者・リアクターが分からないときも数えない（fail-closed）。
    """
    if reactor_id is None or author_id is None:
        return False
    if reactor_is_bot:
        return False
    return reactor_id not in {author_id, bot_id}


def clip_content(value: Any, *, limit: int = MAX_CONTENT_LENGTH) -> str:
    """転載する本文を 1 つの文字列に整える（長すぎる本文は末尾を省略する）。

    メンション・マークダウンの無害化（`escape_mentions` / `escape_markdown`）は
    Discord の UI 層（`cogs/starboard.py`）で行う。
    """
    text = "" if value is None else str(value).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def image_urls(attachments: list[dict[str, Any]], *, limit: int = MAX_IMAGES) -> list[str]:
    """添付から画像の URL だけを順番に取り出す（`content_type` が画像のもの）。

    引数は `{"url": str, "content_type": str | None}` の辞書の並び（Discord 非依存）。
    """
    urls: list[str] = []
    for item in attachments or []:
        if not isinstance(item, dict):
            continue
        content_type = str(item.get("content_type") or "")
        url = str(item.get("url") or "")
        if not url or not content_type.startswith("image/"):
            continue
        urls.append(url)
        if len(urls) >= limit:
            break
    return urls


def describe_change(key: str, values: dict[str, Any]) -> str:
    """設定の変更内容を 1 行の日本語にする（結果表示・監査記録用）。"""
    old, new = values.get("old"), values.get("new")
    if key == "enabled":
        return f"スターボード: {'ON' if old else 'OFF'} → {'ON' if new else 'OFF'}"
    if key == "board_channel_id":
        return f"転載先: <#{old}> → <#{new}>" if old else f"転載先: 未設定 → <#{new}>"
    if key == "emoji":
        return f"絵文字: {old} → {new}"
    if key == "threshold":
        return f"しきい値: {old} 個 → {new} 個"
    return f"{key}: {old} → {new}"


def _row_to_config(row: Any) -> StarboardConfig:
    try:
        threshold = validate_threshold(row["threshold"])
    except (ValueError, KeyError):
        threshold = DEFAULT_THRESHOLD
    try:
        emoji = normalize_emoji(row["emoji"])
    except (ValueError, KeyError):
        emoji = DEFAULT_EMOJI
    return StarboardConfig(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        board_channel_id=_safe_id(row["board_channel_id"]),
        emoji=emoji,
        threshold=threshold,
        updated_at=row["updated_at"],
        updated_by=_safe_id(row["updated_by"]),
    )


def _row_to_entry(row: Any) -> StarboardEntry:
    return StarboardEntry(
        guild_id=int(row["guild_id"]),
        source_message_id=int(row["source_message_id"]),
        source_channel_id=int(row["source_channel_id"]),
        board_channel_id=_safe_id(row["board_channel_id"]),
        board_message_id=_safe_id(row["board_message_id"]),
        author_id=int(row["author_id"] or 0),
        star_count=int(row["star_count"] or 0),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# --------------------------------------------------------------------------- #
# 設定
# --------------------------------------------------------------------------- #
async def get_config(db: Database, guild_id: int) -> StarboardConfig:
    """設定を返す。未保存なら OFF の既定値を返し、DB には書き込まない。"""
    cursor = await db.conn.execute("SELECT * FROM starboard_config WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return StarboardConfig(guild_id=guild_id)
    return _row_to_config(row)


async def has_config(db: Database, guild_id: int) -> bool:
    cursor = await db.conn.execute("SELECT 1 FROM starboard_config WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None


async def save_config(
    db: Database,
    guild_id: int,
    *,
    updated_by: int | None = None,
    **fields: Any,
) -> tuple[StarboardConfig, dict[str, dict[str, Any]]]:
    """設定を部分更新する（upsert）。戻り値は（新しい設定, 変わった項目）。

    変わった項目は `{キー: {"old": 旧値, "new": 新値}}`。変化が無ければ書き込まない
    （`updated_at` / `updated_by` も動かさない）。転載先に指定したチャンネルは、
    同じトランザクションで転載対象の許可から外す（転載先自身を転載しない）。
    """
    allowed = {"enabled", "board_channel_id", "emoji", "threshold"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"更新できない設定です: {', '.join(sorted(unknown))}")
    if "enabled" in fields and not isinstance(fields["enabled"], bool):
        raise ValueError("スターボードの ON/OFF は True / False で指定してください。")

    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM starboard_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        current = _row_to_config(row) if row is not None else StarboardConfig(guild_id=guild_id)

        new_config = StarboardConfig(
            guild_id=guild_id,
            enabled=bool(fields.get("enabled", current.enabled)),
            board_channel_id=(
                _safe_id(fields["board_channel_id"]) if "board_channel_id" in fields else current.board_channel_id
            ),
            emoji=normalize_emoji(fields["emoji"]) if "emoji" in fields else current.emoji,
            threshold=validate_threshold(fields["threshold"]) if "threshold" in fields else current.threshold,
            updated_at=current.updated_at,
            updated_by=current.updated_by,
        )
        if new_config.enabled and new_config.board_channel_id is None:
            raise ValueError("先に転載先のチャンネルを設定してください（`/starboard channel`）。")

        changes: dict[str, dict[str, Any]] = {}
        for key in sorted(allowed):
            old_value = getattr(current, key)
            new_value = getattr(new_config, key)
            if old_value != new_value:
                changes[key] = {"old": old_value, "new": new_value}
        if not changes:
            return current, {}

        if new_config.board_channel_id is not None:
            # 転載先そのものは転載対象にしない（スターボードの投稿にリアクションが付いても
            # 別の転載を生まないようにする）。
            cursor = await conn.execute(
                "DELETE FROM starboard_channels WHERE guild_id = ? AND channel_id = ?",
                (guild_id, new_config.board_channel_id),
            )
            if cursor.rowcount:
                logger.info(
                    "転載先に指定されたチャンネルを転載対象から外しました guild=%s channel=%s",
                    guild_id,
                    new_config.board_channel_id,
                )
            await cursor.close()

        stamp = _iso(_now())
        new_config.updated_at = stamp
        new_config.updated_by = _safe_id(updated_by)
        await conn.execute(
            """
            INSERT INTO starboard_config (
                guild_id, enabled, board_channel_id, emoji, threshold, updated_at, updated_by
            ) VALUES (
                :guild_id, :enabled, :board_channel_id, :emoji, :threshold, :updated_at, :updated_by
            )
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                board_channel_id = excluded.board_channel_id,
                emoji = excluded.emoji,
                threshold = excluded.threshold,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            {
                "guild_id": guild_id,
                "enabled": int(new_config.enabled),
                "board_channel_id": new_config.board_channel_id,
                "emoji": new_config.emoji,
                "threshold": new_config.threshold,
                "updated_at": new_config.updated_at,
                "updated_by": new_config.updated_by,
            },
        )
    return new_config, changes


async def touch_config(db: Database, guild_id: int, *, updated_by: int | None) -> None:
    """設定以外の管理操作（許可・解除）の更新者を残す（行が無ければ OFF で作る）。"""
    stamp = _iso(_now())
    await db.write(
        """
        INSERT INTO starboard_config (guild_id, enabled, updated_at, updated_by)
        VALUES (?, 0, ?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
            updated_at = excluded.updated_at,
            updated_by = excluded.updated_by
        """,
        (guild_id, stamp, _safe_id(updated_by)),
    )


# --------------------------------------------------------------------------- #
# 転載対象（明示許可制）
# --------------------------------------------------------------------------- #
async def list_allowed(db: Database, guild_id: int) -> list[int]:
    """転載対象として許可されたチャンネル ID を、許可した順に返す。"""
    cursor = await db.conn.execute(
        "SELECT channel_id FROM starboard_channels WHERE guild_id = ? ORDER BY added_at ASC, channel_id ASC LIMIT ?",
        (guild_id, MAX_ALLOWED_CHANNELS),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [int(row["channel_id"]) for row in rows]


async def is_allowed(db: Database, guild_id: int, channel_id: int) -> bool:
    cursor = await db.conn.execute(
        "SELECT 1 FROM starboard_channels WHERE guild_id = ? AND channel_id = ?",
        (guild_id, channel_id),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None


async def allow_channel(
    db: Database,
    guild_id: int,
    channel_id: int,
    *,
    actor_id: int | None = None,
) -> bool:
    """転載対象にチャンネルを許可する。すでに許可済みなら `False`。

    転載先チャンネル自身と、上限（`MAX_ALLOWED_CHANNELS`）を超える許可は拒否する。
    「公開・非 NSFW か」の Discord 側の判定は Cog が行ってから呼ぶ。
    """
    safe_channel = validate_channel_id(channel_id)
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT board_channel_id FROM starboard_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and _safe_id(row["board_channel_id"]) == safe_channel:
            raise ValueError("転載先のチャンネル自身は転載対象にできません。")
        cursor = await conn.execute("SELECT COUNT(*) AS n FROM starboard_channels WHERE guild_id = ?", (guild_id,))
        count_row = await cursor.fetchone()
        await cursor.close()
        if count_row is not None and int(count_row["n"]) >= MAX_ALLOWED_CHANNELS:
            raise ValueError(f"転載対象にできるチャンネルは {MAX_ALLOWED_CHANNELS} 件までです。")
        cursor = await conn.execute(
            """
            INSERT INTO starboard_channels (guild_id, channel_id, added_at, added_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, channel_id) DO NOTHING
            """,
            (guild_id, safe_channel, _iso(_now()), _safe_id(actor_id)),
        )
        created = cursor.rowcount == 1
        await cursor.close()
    return created


async def disallow_channel(db: Database, guild_id: int, channel_id: int) -> bool:
    """転載対象から外す（許可されていなければ `False`）。"""
    safe_channel = validate_channel_id(channel_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "DELETE FROM starboard_channels WHERE guild_id = ? AND channel_id = ?",
            (guild_id, safe_channel),
        )
        removed = cursor.rowcount == 1
        await cursor.close()
    return removed


# --------------------------------------------------------------------------- #
# スターの集計
# --------------------------------------------------------------------------- #
async def add_star(db: Database, guild_id: int, source_message_id: int, user_id: int, emoji: str) -> bool:
    """1 人 1 票のスターを記録する（既に記録済みなら `False`）。"""
    message_id = validate_channel_id(source_message_id)
    safe_user = validate_channel_id(user_id)
    key = normalize_emoji(emoji)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO starboard_stars (guild_id, source_message_id, user_id, emoji, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, source_message_id, user_id, emoji) DO NOTHING
            """,
            (guild_id, message_id, safe_user, key, _iso(_now())),
        )
        created = cursor.rowcount == 1
        await cursor.close()
    return created


async def add_stars(
    db: Database,
    guild_id: int,
    source_message_id: int,
    user_ids: list[int],
    emoji: str,
) -> None:
    """複数人のスターを 1 トランザクションでまとめて記録する（照合時の拾い直し用）。"""
    message_id = validate_channel_id(source_message_id)
    key = normalize_emoji(emoji)
    rows = [
        (guild_id, message_id, int(user_id), key, _iso(_now())) for user_id in user_ids if _safe_id(user_id) is not None
    ]
    if not rows:
        return
    async with db.transaction() as conn:
        await conn.executemany(
            """
            INSERT INTO starboard_stars (guild_id, source_message_id, user_id, emoji, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, source_message_id, user_id, emoji) DO NOTHING
            """,
            rows,
        )


async def remove_star(db: Database, guild_id: int, source_message_id: int, user_id: int, emoji: str) -> bool:
    """スターを取り消す（記録が無ければ `False`）。"""
    message_id = validate_channel_id(source_message_id)
    safe_user = validate_channel_id(user_id)
    key = normalize_emoji(emoji)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            DELETE FROM starboard_stars
            WHERE guild_id = ? AND source_message_id = ? AND user_id = ? AND emoji = ?
            """,
            (guild_id, message_id, safe_user, key),
        )
        removed = cursor.rowcount == 1
        await cursor.close()
    return removed


async def count_stars(db: Database, guild_id: int, source_message_id: int, emoji: str) -> int:
    """そのメッセージに付いたスターの数（記録済みの分だけ）。"""
    key = normalize_emoji(emoji)
    cursor = await db.conn.execute(
        """
        SELECT COUNT(*) AS n FROM starboard_stars
        WHERE guild_id = ? AND source_message_id = ? AND emoji = ?
        """,
        (guild_id, int(source_message_id), key),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["n"]) if row is not None else 0


async def clear_stars(db: Database, guild_id: int, source_message_id: int, *, emoji: str | None = None) -> int:
    """リアクションが消えたメッセージのスター記録を消す（`emoji` 指定でその絵文字だけ）。"""
    async with db.transaction() as conn:
        if emoji is None:
            cursor = await conn.execute(
                "DELETE FROM starboard_stars WHERE guild_id = ? AND source_message_id = ?",
                (guild_id, int(source_message_id)),
            )
        else:
            cursor = await conn.execute(
                "DELETE FROM starboard_stars WHERE guild_id = ? AND source_message_id = ? AND emoji = ?",
                (guild_id, int(source_message_id), normalize_emoji(emoji)),
            )
        deleted = cursor.rowcount
        await cursor.close()
    return int(deleted or 0)


# --------------------------------------------------------------------------- #
# 転載の記録（1 メッセージ 1 件・二重投稿の防止）
# --------------------------------------------------------------------------- #
async def get_entry(db: Database, guild_id: int, source_message_id: int) -> StarboardEntry | None:
    cursor = await db.conn.execute(
        "SELECT * FROM starboard_entries WHERE guild_id = ? AND source_message_id = ?",
        (guild_id, int(source_message_id)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row_to_entry(row) if row is not None else None


async def list_entries(db: Database, guild_id: int, *, limit: int = MAX_LISTED_ENTRIES) -> list[StarboardEntry]:
    """ギルドの転載記録を新しい順に返す。"""
    cursor = await db.conn.execute(
        "SELECT * FROM starboard_entries WHERE guild_id = ? ORDER BY created_at DESC, source_message_id DESC LIMIT ?",
        (guild_id, max(1, min(int(limit), MAX_LISTED_ENTRIES))),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row_to_entry(row) for row in rows]


async def count_entries(db: Database, guild_id: int) -> int:
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM starboard_entries WHERE guild_id = ?", (guild_id,))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["n"]) if row is not None else 0


async def claim_post(
    db: Database,
    guild_id: int,
    *,
    source_message_id: int,
    source_channel_id: int,
    author_id: int,
    star_count: int,
    now: datetime | None = None,
) -> bool:
    """転載の権利を確保する（送信前）。確保できたら `True`。

    `(guild_id, source_message_id)` が未登録なら「送信中」の行を作る。すでに行がある
    場合は確保しない（転載済み・別の処理が送信中）。ただし `CLAIM_STALE_SECONDS` 以上
    前に作られた「送信中」の行は、落ちた送信とみなして取り直す（永久に転載できない
    状態を残さない）。
    """
    message_id = validate_channel_id(source_message_id)
    channel_id = validate_channel_id(source_channel_id)
    stamp = _iso(now or _now())
    stale_before = _iso((now or _now()) - timedelta(seconds=CLAIM_STALE_SECONDS))
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO starboard_entries (
                guild_id, source_message_id, source_channel_id, author_id, star_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, source_message_id) DO NOTHING
            """,
            (guild_id, message_id, channel_id, int(author_id), int(star_count), stamp, stamp),
        )
        if cursor.rowcount == 1:
            await cursor.close()
            return True
        await cursor.close()
        cursor = await conn.execute(
            """
            UPDATE starboard_entries
            SET updated_at = ?, star_count = ?
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL AND updated_at < ?
            """,
            (stamp, int(star_count), guild_id, message_id, stale_before),
        )
        reclaimed = cursor.rowcount == 1
        await cursor.close()
    return reclaimed


async def complete_post(
    db: Database,
    guild_id: int,
    source_message_id: int,
    *,
    board_message_id: int,
    board_channel_id: int,
    star_count: int,
) -> bool:
    """送信できた転載の ID を記録する（確保した行だけを条件付きで更新する）。"""
    safe_board_message = validate_channel_id(board_message_id)
    safe_board_channel = validate_channel_id(board_channel_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE starboard_entries
            SET board_message_id = ?, board_channel_id = ?, star_count = ?, updated_at = ?
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL
            """,
            (
                safe_board_message,
                safe_board_channel,
                int(star_count),
                _iso(_now()),
                guild_id,
                int(source_message_id),
            ),
        )
        completed = cursor.rowcount == 1
        await cursor.close()
    return completed


async def release_claim(db: Database, guild_id: int, source_message_id: int) -> bool:
    """送信に失敗した確保を取り消す（送信済みの行は消さない）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            DELETE FROM starboard_entries
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL
            """,
            (guild_id, int(source_message_id)),
        )
        released = cursor.rowcount == 1
        await cursor.close()
    return released


async def set_entry_star_count(db: Database, guild_id: int, source_message_id: int, star_count: int) -> bool:
    """転載済みメッセージのスター数を更新する（転載の有無は変えない）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE starboard_entries SET star_count = ?, updated_at = ? WHERE guild_id = ? AND source_message_id = ?",
            (int(star_count), _iso(_now()), guild_id, int(source_message_id)),
        )
        changed = cursor.rowcount == 1
        await cursor.close()
    return changed


async def delete_entry(db: Database, guild_id: int, source_message_id: int) -> bool:
    """転載記録を消す（転載先のメッセージは呼び出し側で扱う）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "DELETE FROM starboard_entries WHERE guild_id = ? AND source_message_id = ?",
            (guild_id, int(source_message_id)),
        )
        deleted = cursor.rowcount == 1
        await cursor.close()
    return deleted
