"""カスタムタグ（サーバーごとの定型文・FAQ）を扱う。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from services.database import Database

MAX_TAGS_PER_GUILD = 200
MAX_NAME = 32
MAX_CONTENT = 1800
NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


@dataclass(slots=True)
class Tag:
    guild_id: int
    name: str
    content: str
    author_id: int
    uses: int = 0
    created_at: str = ""
    updated_at: str = ""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(row) -> Tag:
    return Tag(
        guild_id=int(row["guild_id"]),
        name=str(row["name"]),
        content=str(row["content"]),
        author_id=int(row["author_id"]),
        uses=int(row["uses"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def clean_name(name: str) -> str:
    value = (name or "").strip().lower()
    if not NAME_RE.fullmatch(value):
        raise ValueError("タグ名は英小文字・数字・`-`・`_` の 32 文字以内で指定してください。")
    return value


def render_variables(
    content: str,
    *,
    user: str,
    mention: str,
    server: str,
    channel: str,
) -> str:
    """タグ本文の `{user}` `{mention}` `{server}` `{channel}` を展開する。

    未知の `{}` はそのまま残す（`str.format` はユーザー名の `{}` で例外になるため使わない）。
    """
    text = content or ""
    replacements = {
        "{user}": user,
        "{mention}": mention,
        "{server}": server,
        "{channel}": channel,
    }
    for key, value in replacements.items():
        text = text.replace(key, value)
    return text[:MAX_CONTENT]


def clean_content(content: str) -> str:
    value = (content or "").strip()
    if not value:
        raise ValueError("タグの内容を入力してください。")
    if len(value) > MAX_CONTENT:
        raise ValueError(f"タグの内容は {MAX_CONTENT} 文字以内にしてください。")
    return value


async def get_tag(db: Database, guild_id: int, name: str) -> Tag | None:
    cursor = await db.conn.execute(
        "SELECT * FROM tags WHERE guild_id = ? AND name = ?",
        (int(guild_id), clean_name(name)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def set_tag(db: Database, *, guild_id: int, name: str, content: str, author_id: int) -> Tag:
    tag_name = clean_name(name)
    tag_content = clean_content(content)
    existing = await get_tag(db, guild_id, tag_name)
    if existing is None:
        cursor = await db.conn.execute("SELECT COUNT(*) AS total FROM tags WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and int(row["total"]) >= MAX_TAGS_PER_GUILD:
            raise ValueError(f"タグはサーバーごとに {MAX_TAGS_PER_GUILD} 個までです。")
    now = _now()
    created = existing.created_at if existing else now
    await db.conn.execute(
        """
        INSERT INTO tags (guild_id, name, content, author_id, uses, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(guild_id, name) DO UPDATE SET
            content = excluded.content,
            author_id = excluded.author_id,
            updated_at = excluded.updated_at
        """,
        (int(guild_id), tag_name, tag_content, int(author_id), existing.uses if existing else 0, created, now),
    )
    await db.conn.commit()
    return Tag(
        guild_id=int(guild_id),
        name=tag_name,
        content=tag_content,
        author_id=int(author_id),
        uses=existing.uses if existing else 0,
        created_at=created,
        updated_at=now,
    )


async def list_tags(db: Database, guild_id: int, *, limit: int = MAX_TAGS_PER_GUILD) -> list[Tag]:
    cursor = await db.conn.execute(
        "SELECT * FROM tags WHERE guild_id = ? ORDER BY name ASC LIMIT ?",
        (int(guild_id), int(limit)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def delete_tag(db: Database, guild_id: int, name: str) -> bool:
    cursor = await db.conn.execute(
        "DELETE FROM tags WHERE guild_id = ? AND name = ?",
        (int(guild_id), clean_name(name)),
    )
    deleted = cursor.rowcount
    await cursor.close()
    await db.conn.commit()
    return bool(deleted)


async def increment_uses(db: Database, guild_id: int, name: str) -> None:
    await db.conn.execute(
        "UPDATE tags SET uses = uses + 1 WHERE guild_id = ? AND name = ?",
        (int(guild_id), clean_name(name)),
    )
    await db.conn.commit()
