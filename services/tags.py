"""カスタムタグ（サーバーごとの定型文・FAQ）を扱う。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from services.database import Database, clamp_limit

MAX_TAGS_PER_GUILD = 200
MAX_NAME = 32
MAX_CONTENT = 1800
NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_VARIABLE_RE = re.compile(r"\{(user|mention|server|channel)\}")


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

    1 回だけ置換する（ユーザー名に `{server}` のような文字列が含まれても、
    それが二重に展開されないようにする）。未知の `{}` はそのまま残す。
    """
    text = content or ""
    replacements = {
        "user": user,
        "mention": mention,
        "server": server,
        "channel": channel,
    }
    rendered = _VARIABLE_RE.sub(lambda match: str(replacements.get(match.group(1), match.group(0))), text)
    return rendered[:MAX_CONTENT]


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


async def set_tag(
    db: Database,
    *,
    guild_id: int,
    name: str,
    content: str,
    author_id: int,
    overwrite_allowed: bool = True,
) -> Tag:
    """タグを登録・更新する。

    `overwrite_allowed=False` のときは、既存タグを別の人が上書きできない
    （削除保護の迂回・作者の乗っ取りを防ぐ）。呼び出し側が「作者本人か
    manage_messages を持つ人」を判定して渡す。
    """
    tag_name = clean_name(name)
    tag_content = clean_content(content)
    now = _now()
    async with db.transaction() as conn:
        existing = await get_tag(db, guild_id, tag_name)
        if existing is not None and not overwrite_allowed and existing.author_id != int(author_id):
            raise ValueError(
                f"`{tag_name}` は別の人が登録したタグです。上書きできるのは登録者本人か「メッセージの管理」権限を持つ人だけです。"
            )
        if existing is None:
            cursor = await conn.execute("SELECT COUNT(*) AS total FROM tags WHERE guild_id = ?", (int(guild_id),))
            row = await cursor.fetchone()
            await cursor.close()
            if row is not None and int(row["total"]) >= MAX_TAGS_PER_GUILD:
                raise ValueError(f"タグはサーバーごとに {MAX_TAGS_PER_GUILD} 個までです。")
        created = existing.created_at if existing else now
        await conn.execute(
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
        (int(guild_id), clamp_limit(limit, default=MAX_TAGS_PER_GUILD, maximum=500)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def delete_tag(
    db: Database, guild_id: int, name: str, *, expected_author_id: int | None = None
) -> bool:
    """タグを削除する。

    `expected_author_id` を渡すと、**その人が登録したままのときだけ**消す（読んでから
    削除するまでの間に管理者が上書きしていたら消さない）。管理者が削除するときは
    省略する（`None`）。
    """
    sql = "DELETE FROM tags WHERE guild_id = ? AND name = ?"
    params: list[object] = [int(guild_id), clean_name(name)]
    if expected_author_id is not None:
        sql += " AND author_id = ?"
        params.append(int(expected_author_id))
    deleted = await db.write(sql, tuple(params))
    return bool(deleted)


async def increment_uses(db: Database, guild_id: int, name: str) -> None:
    await db.write(
        "UPDATE tags SET uses = uses + 1 WHERE guild_id = ? AND name = ?",
        (int(guild_id), clean_name(name)),
    )
