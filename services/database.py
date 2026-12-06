"""SQLite（WAL）への非同期アクセスをまとめる唯一の入口。

Bot プロセスと将来の Web ダッシュボードが同じ `.db` を共有する前提のため、
接続時に WAL・busy_timeout・foreign_keys を必ず設定する（SPEC 第 2 章）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA_VERSION = 1

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id           INTEGER PRIMARY KEY,
    preset             TEXT    NOT NULL DEFAULT 'standard',
    dry_run            INTEGER NOT NULL DEFAULT 1,
    log_channel_id     INTEGER,
    admin_role_ids     TEXT    NOT NULL DEFAULT '[]',
    exempt_role_ids    TEXT    NOT NULL DEFAULT '[]',
    quarantine_role_id INTEGER,
    overrides          TEXT    NOT NULL DEFAULT '{}',
    updated_at         TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS heat_state (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    heat       REAL    NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS punishments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    moderator_id INTEGER,
    action       TEXT    NOT NULL,
    reason       TEXT,
    expires_at   TEXT,
    created_at   TEXT    NOT NULL,
    message_id   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_punishments_guild_user
    ON punishments (guild_id, user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS detections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    channel_id  INTEGER,
    message_id  INTEGER,
    rule        TEXT    NOT NULL,
    heat        REAL    NOT NULL,
    action      TEXT    NOT NULL,
    dry_run     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    released_at TEXT,
    released_by INTEGER
);
CREATE INDEX IF NOT EXISTS idx_detections_guild_user
    ON detections (guild_id, user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS setup_sessions (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    step       TEXT    NOT NULL,
    draft      TEXT    NOT NULL DEFAULT '{}',
    updated_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS view_states (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    payload    TEXT    NOT NULL DEFAULT '{}',
    updated_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS backups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    created_at TEXT    NOT NULL,
    payload    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_backups_guild
    ON backups (guild_id, created_at DESC);
"""

# v2: 緊急ロックダウンの復旧情報（ギルドごとに有効なものは 1 件だけ）。
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS lockdowns (
    guild_id        INTEGER PRIMARY KEY,
    panel_message_id INTEGER,
    previous        TEXT    NOT NULL DEFAULT '{}',
    active          INTEGER NOT NULL DEFAULT 1,
    started_at      TEXT    NOT NULL,
    released_at     TEXT,
    updated_at      TEXT    NOT NULL
);
"""

MIGRATIONS: tuple[tuple[int, str], ...] = ((1, SCHEMA_V1), (2, SCHEMA_V2))

# `pragma()` で受け付ける名前（SQL へ文字列を直接埋め込むため、許可制にする）。
_ALLOWED_PRAGMAS: frozenset[str] = frozenset({"journal_mode", "busy_timeout", "foreign_keys"})


class Database:
    """SQLite への非同期アクセスをまとめる唯一の入口。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        # 接続は 1 本を全サービスで共有するため、トランザクションの排他も接続単位で行う。
        # （モジュールごとの asyncio.Lock では、別サービスが同じ接続で BEGIN / commit できてしまう）
        self._write_lock = asyncio.Lock()
        # このプロセスで実行中の確認メッセージ（`message.id`）。
        # プロセス停止で残った `executing` と、今も動いている処置を区別するために使う。
        self.active_claims: set[int] = set()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() を先に呼んでください。")
        return self._conn

    @property
    def connected(self) -> bool:
        return self._conn is not None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA busy_timeout=5000;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.commit()
            self._conn = conn
            await self.migrate()
        except BaseException:
            # 初期化の途中で失敗したら接続を閉じ、未接続の状態に戻す。
            self._conn = None
            await conn.close()
            raise

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def migrate(self) -> None:
        current = await self.schema_version()
        for version, sql in MIGRATIONS:
            if version <= current:
                continue
            await self.conn.executescript(sql)
            await self.conn.execute("DELETE FROM schema_version")
            await self.conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            await self.conn.commit()

    async def schema_version(self) -> int:
        await self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        cursor = await self.conn.execute("SELECT version FROM schema_version LIMIT 1")
        row = await cursor.fetchone()
        await cursor.close()
        return int(row["version"]) if row else 0

    async def pragma(self, name: str) -> str:
        """PRAGMA の値を文字列で返す（テスト・診断用）。"""
        if name not in _ALLOWED_PRAGMAS:
            raise ValueError(f"参照できない PRAGMA です: {name}")
        cursor = await self.conn.execute(f"PRAGMA {name};")  # noqa: S608 - 許可制の名前のみ
        row = await cursor.fetchone()
        await cursor.close()
        return str(row[0]) if row else ""

    async def backup_to(self, target: str | Path) -> Path:
        """WAL 中の DB を一貫性のある 1 ファイルへ複製する（`VACUUM INTO`）。"""
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        await self.conn.execute("VACUUM INTO ?", (str(target),))
        await self.conn.commit()
        return target

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """接続単位で排他した書き込みトランザクション（`BEGIN IMMEDIATE` 〜 commit / rollback）。

        接続は全サービスで 1 本を共有するため、`BEGIN` から `commit()` までをロックで
        直列化しないと、別サービスの `BEGIN` が失敗したり、別サービスの `commit()` /
        `rollback()` が進行中の書き込みを確定・破棄してしまう。

        注意: このブロック内で commit() するサービス関数を呼ぶと、その書き込みは
        ロールバックできない。トランザクション内では commit しない生 SQL だけを使う。
        """
        async with self._write_lock:
            conn = self.conn
            try:
                # `BEGIN` の待機中にキャンセルされると、aiosqlite はキューにある BEGIN を
                # 実行してしまうことがある。開始からロールバックまでを try に入れる。
                await conn.execute("BEGIN IMMEDIATE")
                yield conn
            except BaseException:
                await conn.rollback()
                raise
            else:
                await conn.commit()

    async def write(self, sql: str, parameters: Sequence[Any] = ()) -> int:
        """1 文だけの書き込みを、他サービスのトランザクションと排他した状態で実行する。"""
        async with self.transaction() as conn:
            cursor = await conn.execute(sql, parameters)
            return cursor.rowcount
