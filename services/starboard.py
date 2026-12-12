"""スターボード（`starboard`）の設定・許可チャンネル・スター集計・転載記録。

リアクション（既定 `⭐`）を集めたメッセージを、ギルドごとに指定した転載先
チャンネル（`board_channel_id`）へ Embed で紹介する。事故を避けるため、次の前提だけを
この層で守る（SPEC 9.17）。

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
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database

logger = logging.getLogger(__name__)

# リアクションの絵文字（既定は ⭐）。カスタム絵文字は `name:id` の形で保存する。
DEFAULT_EMOJI = "⭐"
# リアクションの種類（通常 / スーパー）。同じ人の 1 票として数えるが、片方だけ外しても票を消さない。
REACTION_NORMAL = "normal"
REACTION_BURST = "burst"
REACTION_TYPES = (REACTION_NORMAL, REACTION_BURST)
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
class PublishState:
    """転載してよいかを 1 回の読み取りで判断するための状態（設定＋転載対象の許可）。"""

    enabled: bool
    board_channel_id: int | None
    emoji: str
    threshold: int
    allowed: bool

    @property
    def active(self) -> bool:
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
    # 送信を確保した 1 本だけが記録・取り消しできるようにする所有トークン。
    claim_token: str | None = None
    # 実際に送信を試みた時刻（確保では動かさない）と、そのときの転載先。
    attempt_at: str | None = None
    pending_channel_id: int | None = None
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
    if isinstance(value, float) and not value.is_integer():
        # 12.9 のような値は ID ではない（int() で切り捨てて別の ID にしない）。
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

    `discord.PartialEmoji` / `discord.Emoji` のような文字列以外の値も受け取り、`str()` を
    通してから扱う（raw イベントの `payload.emoji` は `PartialEmoji` で届き、取得した
    メッセージの `reaction.emoji` も `Emoji` / `PartialEmoji` になりうる）。
    `<:name:id>` / `<a:name:id>` 形式は `name:id`（Discord が返す形）に直す。
    空白・改行・制御文字を含む値は、リアクションとして一致しないため拒否する。
    """
    if value is None:
        raise ValueError("絵文字が空です。`⭐` のような絵文字を指定してください。")
    if isinstance(value, str):
        text = value.strip()
    else:
        try:
            text = str(value).strip()
        except Exception as exc:  # noqa: BLE001 - 文字列化できない値は絵文字ではない
            raise ValueError("絵文字は文字列か絵文字オブジェクトで指定してください。") from exc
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


def normalize_reaction_type(value: Any) -> str:
    """リアクションの種類（`normal` / `burst`）を検証する。"""
    text = str(value or REACTION_NORMAL).strip().lower()
    if text not in REACTION_TYPES:
        raise ValueError("リアクションの種類が不正です。")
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


def channel_problem(
    *,
    is_text: bool,
    nsfw: bool,
    everyone_can_view: bool,
    restricted: bool = False,
) -> str | None:
    """転載元にしてよいチャンネルかを判定する（よくない理由を返す）。

    `@everyone` が見られない非公開チャンネルや NSFW チャンネルから転載すると、
    見るべきでない人へ中身が漏れる。許可の設定時と、転載の実行直前に毎回通す。
    `restricted` は、ロール・メンバー単位の上書きで「チャンネルを見る」を明示的に
    拒否している人がいるか（`@everyone` が閲覧できても、その人だけは転載先で本文を
    読めてしまうため、転載元にしない）。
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
    if restricted:
        return (
            "ロール・メンバー単位で「チャンネルを見る」を拒否している人がいるチャンネルは"
            "転載元にできません（その人だけが転載先で本文を読めてしまうため）。"
            "上書きを外してから設定してください。"
        )
    return None


def is_safe_target(
    *,
    is_text: bool,
    nsfw: bool,
    everyone_can_view: bool,
    restricted: bool = False,
) -> bool:
    """`channel_problem()` が問題なしを返すか（呼び出し側の読みやすさ用）。"""
    return (
        channel_problem(
            is_text=is_text,
            nsfw=nsfw,
            everyone_can_view=everyone_can_view,
            restricted=restricted,
        )
        is None
    )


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


async def _publish_allowed(conn: Any, guild_id: int, channel_id: int, emoji: str) -> bool:
    """書き込みと同じトランザクションで「いまも転載してよい設定か」を確かめる。"""
    cursor = await conn.execute(
        """
        SELECT 1
        FROM starboard_config c
        WHERE c.guild_id = ?
          AND c.enabled = 1
          AND c.board_channel_id IS NOT NULL
          AND c.board_channel_id <> ?
          AND c.emoji = ?
          AND EXISTS (
              SELECT 1 FROM starboard_channels s
              WHERE s.guild_id = c.guild_id AND s.channel_id = ?
          )
        """,
        (guild_id, int(channel_id), emoji, int(channel_id)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None


def _board_channel_value(fields: dict[str, Any], current: StarboardConfig) -> int | None:
    """`board_channel_id` の保存値を決める（明示の `None` だけが「未設定」）。

    不正な値（0・負数・数字でない文字列）を「未設定」として黙って保存しない。
    """
    if "board_channel_id" not in fields:
        return current.board_channel_id
    value = fields["board_channel_id"]
    if value is None:
        return None
    return validate_channel_id(value)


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
        claim_token=row["claim_token"],
        attempt_at=row["attempt_at"],
        pending_channel_id=_safe_id(row["pending_channel_id"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# --------------------------------------------------------------------------- #
# 設定
# --------------------------------------------------------------------------- #
async def get_config(db: Database, guild_id: int) -> StarboardConfig:
    """設定を返す。未保存なら OFF の既定値を返し、DB には書き込まない。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM starboard_config WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return StarboardConfig(guild_id=guild_id)
    return _row_to_config(row)


async def has_config(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM starboard_config WHERE guild_id = ?", (guild_id,))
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
            board_channel_id=_board_channel_value(fields, current),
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
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT channel_id FROM starboard_channels WHERE guild_id = ? "
            "ORDER BY added_at ASC, channel_id ASC LIMIT ?",
            (guild_id, MAX_ALLOWED_CHANNELS),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [int(row["channel_id"]) for row in rows]


async def is_allowed(db: Database, guild_id: int, channel_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute(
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
        cursor = await conn.execute(
            "SELECT 1 FROM starboard_channels WHERE guild_id = ? AND channel_id = ?",
            (guild_id, safe_channel),
        )
        existing = await cursor.fetchone()
        await cursor.close()
        if existing is not None:
            # すでに許可済み（上限に達していても「許可済み」を返す）。
            return False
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
async def add_star(
    db: Database,
    guild_id: int,
    source_message_id: int,
    user_id: int,
    emoji: str,
    *,
    reaction_type: str = REACTION_NORMAL,
    require_channel_id: int | None = None,
) -> bool | None:
    """スターを記録する（同じ人の同じ種類の付け直しは増えない）。

    `require_channel_id` を渡すと、**同じトランザクションの中で**「ON・転載先あり・その
    チャンネルが転載対象・絵文字が一致」を確かめてから書き込む（確かめてから書くまでの間に
    OFF・許可解除が入るのを防ぐ）。条件を満たさなければ書かずに `None` を返す。
    """
    message_id = validate_channel_id(source_message_id)
    safe_user = validate_channel_id(user_id)
    key = normalize_emoji(emoji)
    kind = normalize_reaction_type(reaction_type)
    channel_id = validate_channel_id(require_channel_id) if require_channel_id is not None else None
    async with db.transaction() as conn:
        if channel_id is not None and not await _publish_allowed(conn, guild_id, channel_id, key):
            return None
        cursor = await conn.execute(
            """
            INSERT INTO starboard_stars (guild_id, source_message_id, user_id, emoji, reaction_type, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, source_message_id, user_id, emoji, reaction_type) DO NOTHING
            """,
            (guild_id, message_id, safe_user, key, kind, _iso(_now())),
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
    *,
    reaction_type: str = REACTION_NORMAL,
) -> None:
    """複数人のスターを 1 トランザクションでまとめて記録する（照合時の拾い直し用）。"""
    message_id = validate_channel_id(source_message_id)
    key = normalize_emoji(emoji)
    kind = normalize_reaction_type(reaction_type)
    rows = [
        (guild_id, message_id, int(user_id), key, kind, _iso(_now()))
        for user_id in user_ids
        if _safe_id(user_id) is not None
    ]
    if not rows:
        return
    async with db.transaction() as conn:
        await conn.executemany(
            """
            INSERT INTO starboard_stars (guild_id, source_message_id, user_id, emoji, reaction_type, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, source_message_id, user_id, emoji, reaction_type) DO NOTHING
            """,
            rows,
        )


async def remove_star(
    db: Database,
    guild_id: int,
    source_message_id: int,
    user_id: int,
    emoji: str,
    *,
    reaction_type: str = REACTION_NORMAL,
) -> bool:
    """スターを取り消す（その種類の記録が無ければ `False`）。

    通常とスーパーの両方を付けている人が片方だけ外したときは、もう片方の記録が残るので
    票は消えない（`count_stars()` は人を重複なく数える）。
    """
    message_id = validate_channel_id(source_message_id)
    safe_user = validate_channel_id(user_id)
    key = normalize_emoji(emoji)
    kind = normalize_reaction_type(reaction_type)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            DELETE FROM starboard_stars
            WHERE guild_id = ? AND source_message_id = ? AND user_id = ? AND emoji = ? AND reaction_type = ?
            """,
            (guild_id, message_id, safe_user, key, kind),
        )
        removed = cursor.rowcount == 1
        await cursor.close()
    return removed


async def count_stars(db: Database, guild_id: int, source_message_id: int, emoji: str) -> int:
    """そのメッセージに付いたスターの数（記録済みの分だけ）。"""
    key = normalize_emoji(emoji)
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT COUNT(DISTINCT user_id) AS n FROM starboard_stars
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


async def clear_stars_many(
    db: Database,
    guild_id: int,
    source_message_ids: list[int],
    *,
    emoji: str | None = None,
) -> int:
    """複数メッセージのスター記録を 1 トランザクションで消す（一括削除の後始末用）。"""
    message_ids = [int(message_id) for message_id in source_message_ids if _safe_id(message_id) is not None]
    if not message_ids:
        return 0
    placeholders = ", ".join("?" for _ in message_ids)
    async with db.transaction() as conn:
        if emoji is None:
            cursor = await conn.execute(
                f"DELETE FROM starboard_stars WHERE guild_id = ? AND source_message_id IN ({placeholders})",  # noqa: S608
                (guild_id, *message_ids),
            )
        else:
            cursor = await conn.execute(
                f"DELETE FROM starboard_stars WHERE guild_id = ? AND source_message_id IN ({placeholders}) "  # noqa: S608
                "AND emoji = ?",
                (guild_id, *message_ids, normalize_emoji(emoji)),
            )
        deleted = cursor.rowcount
        await cursor.close()
    return int(deleted or 0)


async def replace_stars(
    db: Database,
    guild_id: int,
    source_message_id: int,
    users_by_type: dict[str, list[int]],
    emoji: str,
    *,
    require_channel_id: int | None = None,
) -> int | None:
    """そのメッセージのスター記録を、渡した人だけに置き換える（照合時の数え直し）。

    Discord のリアクションから数え直した結果で記録を丸ごと置き換えるため、Bot の停止中に
    外されたスター（記録だけが残った票）も消える。戻り値は置き換え後の記録数。
    """
    message_id = validate_channel_id(source_message_id)
    key = normalize_emoji(emoji)
    channel_id = validate_channel_id(require_channel_id) if require_channel_id is not None else None
    stamp = _iso(_now())
    rows: list[tuple[int, int, int, str, str, str]] = []
    for reaction_type, user_ids in users_by_type.items():
        kind = normalize_reaction_type(reaction_type)
        for user_id in {int(value) for value in user_ids if _safe_id(value) is not None}:
            rows.append((guild_id, message_id, user_id, key, kind, stamp))
    async with db.transaction() as conn:
        if channel_id is not None and not await _publish_allowed(conn, guild_id, channel_id, key):
            return None
        await conn.execute(
            "DELETE FROM starboard_stars WHERE guild_id = ? AND source_message_id = ? AND emoji = ?",
            (guild_id, message_id, key),
        )
        if rows:
            await conn.executemany(
                """
                INSERT INTO starboard_stars (guild_id, source_message_id, user_id, emoji, reaction_type, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, source_message_id, user_id, emoji, reaction_type) DO NOTHING
                """,
                rows,
            )
    return len({row[2] for row in rows})


async def get_publish_state(db: Database, guild_id: int, channel_id: int) -> PublishState | None:
    """転載の可否を判断する状態を、**1 文の SELECT** でまとめて読む。

    設定（ON・転載先・絵文字・しきい値）と転載対象の許可を別々に読むと、その間の設定変更で
    「許可は古い・転載先は新しい」といった食い違った判断になる。1 文で読んで同時点の値にする。
    設定行が無ければ `None`。
    """
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT c.enabled AS enabled,
                   c.board_channel_id AS board_channel_id,
                   c.emoji AS emoji,
                   c.threshold AS threshold,
                   EXISTS(
                       SELECT 1 FROM starboard_channels s
                       WHERE s.guild_id = c.guild_id AND s.channel_id = ?
                   ) AS allowed
            FROM starboard_config c
            WHERE c.guild_id = ?
            """,
            (int(channel_id), guild_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return None
    try:
        threshold = validate_threshold(row["threshold"])
    except (ValueError, KeyError):
        threshold = DEFAULT_THRESHOLD
    try:
        emoji = normalize_emoji(row["emoji"])
    except (ValueError, KeyError):
        emoji = DEFAULT_EMOJI
    return PublishState(
        enabled=bool(row["enabled"]),
        board_channel_id=_safe_id(row["board_channel_id"]),
        emoji=emoji,
        threshold=threshold,
        allowed=bool(row["allowed"]),
    )


# --------------------------------------------------------------------------- #
# 転載の記録（1 メッセージ 1 件・二重投稿の防止）
# --------------------------------------------------------------------------- #
async def get_entry(db: Database, guild_id: int, source_message_id: int) -> StarboardEntry | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM starboard_entries WHERE guild_id = ? AND source_message_id = ?",
            (guild_id, int(source_message_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_entry(row) if row is not None else None


async def list_entries(db: Database, guild_id: int, *, limit: int = MAX_LISTED_ENTRIES) -> list[StarboardEntry]:
    """ギルドの**転載済み**の記録を新しい順に返す（送信中の確保は含めない）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM starboard_entries WHERE guild_id = ? AND board_message_id IS NOT NULL "
            "ORDER BY created_at DESC, source_message_id DESC LIMIT ?",
            (guild_id, max(1, min(int(limit), MAX_LISTED_ENTRIES))),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_entry(row) for row in rows]


async def count_entries(db: Database, guild_id: int) -> int:
    """ギルドの**転載済み**の件数（送信中の確保は数えない）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS n FROM starboard_entries WHERE guild_id = ? AND board_message_id IS NOT NULL",
            (guild_id,),
        )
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
) -> str | None:
    """転載の権利を確保し、所有トークンを返す（確保できなければ `None`）。

    `(guild_id, source_message_id)` が未登録なら「送信中」の行を作る。すでに転載済み・
    別の処理が送信中なら確保しない。`CLAIM_STALE_SECONDS` 以上前に作られた「送信中」の行は、
    落ちた送信とみなして取り直し、**新しい所有トークン**を発行する（取り直したあとに
    古い送信が完了・取り消しをしても、新しい確保を壊さない）。
    """
    message_id = validate_channel_id(source_message_id)
    channel_id = validate_channel_id(source_channel_id)
    stamp = _iso(now or _now())
    stale_before = _iso((now or _now()) - timedelta(seconds=CLAIM_STALE_SECONDS))
    token = secrets.token_hex(16)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO starboard_entries (
                guild_id, source_message_id, source_channel_id, author_id, star_count,
                claim_token, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, source_message_id) DO NOTHING
            """,
            (guild_id, message_id, channel_id, int(author_id), int(star_count), token, stamp, stamp),
        )
        if cursor.rowcount == 1:
            await cursor.close()
            return token
        await cursor.close()
        cursor = await conn.execute(
            """
            UPDATE starboard_entries
            SET updated_at = ?, star_count = ?, claim_token = ?
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL AND updated_at < ?
            """,
            (stamp, int(star_count), token, guild_id, message_id, stale_before),
        )
        reclaimed = cursor.rowcount == 1
        await cursor.close()
    return token if reclaimed else None


async def mark_attempt(
    db: Database,
    guild_id: int,
    source_message_id: int,
    *,
    token: str,
    board_channel_id: int,
    now: datetime | None = None,
    reset: bool = False,
) -> bool:
    """送信を試みる直前に、試行時刻と転載先を記録する（確保した所有トークンの行だけ）。

    `reset=False` では最も早い試行時刻と、その転載先のペアを保つ（取り直しても、
    最初に送った可能性のある時刻・転載先を失わない。復旧時の履歴検索はこのペアで
    既存投稿を探すため、時刻だけ残して転載先を変えると二重転載の原因になる）。
    `reset=True` は、前回の試行先に投稿が無いことを履歴で確かめられたときに使う
    （前回の試行は解決済みなので、今回の試行時刻・転載先で置き換える）。
    """
    if not token:
        return False
    stamp = _iso(now or _now())
    attempt = stamp if reset else None
    board_id = validate_channel_id(board_channel_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE starboard_entries
            SET attempt_at = COALESCE(?, attempt_at, ?),
                pending_channel_id = COALESCE(?, pending_channel_id, ?),
                updated_at = ?
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL AND claim_token = ?
            """,
            (
                attempt,
                stamp,
                board_id if reset else None,
                board_id,
                stamp,
                guild_id,
                int(source_message_id),
                str(token),
            ),
        )
        changed = cursor.rowcount == 1
        await cursor.close()
    return changed


async def clear_attempt(db: Database, guild_id: int, source_message_id: int, *, token: str) -> bool:
    """送信の直前に記録した試行を取り消す（送っていないことが確かなとき）。

    前回の未確定の試行を引き継いでいる行では、履歴で投稿が無いことを確かめたうえで
    呼ぶ（確かめていない未確定の記録は消さない）。
    """
    if not token:
        return False
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE starboard_entries
            SET attempt_at = NULL, pending_channel_id = NULL, updated_at = ?
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL AND claim_token = ?
            """,
            (_iso(_now()), guild_id, int(source_message_id), str(token)),
        )
        changed = cursor.rowcount == 1
        await cursor.close()
    return changed


async def complete_post(
    db: Database,
    guild_id: int,
    source_message_id: int,
    *,
    token: str,
    board_message_id: int,
    board_channel_id: int,
    star_count: int,
) -> bool:
    """送信できた転載の ID を記録する（確保した所有トークンが一致したときだけ）。"""
    safe_board_message = validate_channel_id(board_message_id)
    safe_board_channel = validate_channel_id(board_channel_id)
    if not token:
        return False
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE starboard_entries
            SET board_message_id = ?, board_channel_id = ?, star_count = ?, updated_at = ?, claim_token = NULL
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL AND claim_token = ?
            """,
            (
                safe_board_message,
                safe_board_channel,
                int(star_count),
                _iso(_now()),
                guild_id,
                int(source_message_id),
                str(token),
            ),
        )
        completed = cursor.rowcount == 1
        await cursor.close()
    return completed


async def release_claim(db: Database, guild_id: int, source_message_id: int, *, token: str) -> bool:
    """送信に失敗した確保を取り消す（自分の所有トークンの「送信中」の行だけ）。"""
    if not token:
        return False
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            DELETE FROM starboard_entries
            WHERE guild_id = ? AND source_message_id = ? AND board_message_id IS NULL AND claim_token = ?
            """,
            (guild_id, int(source_message_id), str(token)),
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
