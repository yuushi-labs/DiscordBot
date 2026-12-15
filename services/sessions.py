"""Web ダッシュボードのサーバーサイドセッション（SQLite）。

以前はセッション本体（ギルド一覧・アクセストークン・CSRF）を 1 つの Cookie に
JSON → Base64url → 署名して詰めていた。管理サーバーが多いユーザーでは
Cookie がブラウザの 1 件あたり上限（約 4KB）を超え、`Set-Cookie` がエラーなしで
捨てられて OAuth 承認後も `/login` に戻されていた。

ここではセッション本体を DB に保存し、ブラウザの Cookie には
短い `session_id`（署名付き）だけを持たせる。Cookie のサイズは
管理サーバーの数に関係なく常に約 100 バイトになる。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from services.database import Database

# セッションの既定の有効期間（12 時間）。
SESSION_TTL_SECONDS = 60 * 60 * 12
# アプリ全体で共有する設定（`SESSION_SECRET` 未設定時の署名鍵など）を入れるキー。
META_SESSION_SECRET = "session_secret"

logger = logging.getLogger(__name__)
# `SESSION_SECRET` 未設定時に使う鍵ファイル（DB の外・0600）。
SECRET_FILE_NAME = ".session_secret"
# 鍵ファイルの公開・修復をプロセス間で直列化するロックファイル。
SECRET_LOCK_FILE_NAME = ".session_secret.lock"
# DB に保存するアクセストークンの暗号文の先頭。
ENCRYPTED_PREFIX = "enc:v1:"


@dataclass(slots=True)
class StoredSession:
    """DB に保存されたセッション本体。"""

    session_id: str
    user_id: str
    name: str
    avatar: str | None = None
    guilds: list[dict[str, Any]] = field(default_factory=list)
    access_token: str | None = None
    csrf: str = ""
    dev: bool = False
    created_at: int = 0
    expires_at: int = 0

    def expired(self, now: int | None = None) -> bool:
        return int(self.expires_at) <= int(now if now is not None else time.time())


def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def session_key(session_id: str) -> str:
    """DB に保存する `session_id` のハッシュ（DB が漏れても Cookie を偽造できない）。"""
    return hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()


def _token_key(secret: str, salt: str) -> bytes:
    """セッション秘密から、そのセッション専用のトークン暗号鍵を作る。"""
    return hmac.new(secret.encode("utf-8"), f"discord-token:{salt}".encode(), hashlib.sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    blocks: list[bytes] = []
    counter = 0
    while sum(len(block) for block in blocks) < length:
        blocks.append(hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_token(token: str, secret: str, salt: str) -> str:
    """アクセストークンを、セッション秘密から導いた鍵で暗号化する（標準ライブラリのみ）。"""
    if not token or not secret:
        return token
    key = _token_key(secret, salt)
    nonce = os.urandom(16)
    raw = token.encode("utf-8")
    cipher = bytes(a ^ b for a, b in zip(raw, _keystream(key, nonce, len(raw)), strict=False))
    tag = hmac.new(key, b"tag" + nonce + cipher, hashlib.sha256).digest()[:16]
    body = base64.urlsafe_b64encode(nonce + cipher + tag).decode("ascii")
    return f"{ENCRYPTED_PREFIX}{body}"


def decrypt_token(value: str | None, secret: str, salt: str) -> str | None:
    """`encrypt_token` の逆。復号できない（鍵違い・改ざん）場合は `None`。"""
    if not value:
        return None
    if not value.startswith(ENCRYPTED_PREFIX):
        return value
    if not secret:
        return None
    try:
        raw = base64.urlsafe_b64decode(value[len(ENCRYPTED_PREFIX) :].encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None
    if len(raw) < 32:
        return None
    nonce, cipher, tag = raw[:16], raw[16:-16], raw[-16:]
    key = _token_key(secret, salt)
    expected = hmac.new(key, b"tag" + nonce + cipher, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(expected, tag):
        return None
    plain = bytes(a ^ b for a, b in zip(cipher, _keystream(key, nonce, len(cipher)), strict=False))
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _row(row: aiosqlite.Row, *, token_key: str = "") -> StoredSession:
    guilds = _loads(row["guilds_json"], [])
    return StoredSession(
        session_id=str(row["session_id"]),
        user_id=str(row["user_id"]),
        name=str(row["name"]),
        avatar=row["avatar"],
        guilds=[guild for guild in guilds if isinstance(guild, dict)] if isinstance(guilds, list) else [],
        access_token=decrypt_token(row["access_token"], token_key, str(row["session_id"])),
        csrf=str(row["csrf"] or ""),
        dev=bool(row["dev"]),
        created_at=int(row["created_at"]),
        expires_at=int(row["expires_at"]),
    )


async def _migrate_plaintext_token(db: Database, stored_key: str, token: str, token_key: str) -> bool:
    """旧版が保存した平文のアクセストークンを、読み出し時に暗号文へ置き換える。

    暗号化が入る前に作られたセッションは `access_token` が平文のまま残る。有効期限が来るまで
    そのまま使うと、DB やバックアップが漏れたときに Discord のトークンが読めてしまう。
    平文のままの値（`AND access_token = ?`）だけを条件付きで置き換え、別のコルーチンが
    同時に暗号化を済ませていた場合は何もしない。
    """
    if not token_key:
        return False
    encrypted = encrypt_token(token, token_key, stored_key)
    if not encrypted.startswith(ENCRYPTED_PREFIX):
        return False
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE web_sessions SET access_token = ? WHERE session_id = ? AND access_token = ?",
            (encrypted, stored_key, token),
        )
        migrated = cursor.rowcount == 1
        await cursor.close()
    return migrated


async def create(
    db: Database,
    session_id: str,
    *,
    user_id: str,
    name: str,
    csrf: str,
    guilds: list[dict[str, Any]] | None = None,
    avatar: str | None = None,
    access_token: str | None = None,
    dev: bool = False,
    ttl_seconds: int = SESSION_TTL_SECONDS,
    now: int | None = None,
    token_key: str = "",
) -> StoredSession:
    """セッションを 1 件保存する（同じ `session_id` は置き換える）。

    `session_id` は SHA-256 ハッシュにして保存し、アクセストークンは `token_key`
    （セッション秘密）から導いた鍵で暗号化する。どちらも DB ファイルが漏れた場合の
    セッション偽造・Discord API の悪用を防ぐため。
    """
    created = int(now if now is not None else time.time())
    stored_key = session_key(session_id)
    stored = StoredSession(
        session_id=stored_key,
        user_id=str(user_id),
        name=str(name)[:200] or "Discord ユーザー",
        avatar=avatar,
        guilds=list(guilds or []),
        access_token=access_token,
        csrf=csrf,
        dev=bool(dev),
        created_at=created,
        expires_at=created + max(1, int(ttl_seconds)),
    )
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO web_sessions
                (session_id, user_id, name, avatar, guilds_json, access_token, csrf, dev, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                user_id = excluded.user_id,
                name = excluded.name,
                avatar = excluded.avatar,
                guilds_json = excluded.guilds_json,
                access_token = excluded.access_token,
                csrf = excluded.csrf,
                dev = excluded.dev,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
            """,
            (
                stored.session_id,
                stored.user_id,
                stored.name,
                stored.avatar,
                json.dumps(stored.guilds, separators=(",", ":"), ensure_ascii=False),
                encrypt_token(access_token or "", token_key, stored_key) or None,
                stored.csrf,
                int(stored.dev),
                stored.created_at,
                stored.expires_at,
            ),
        )
    return stored


async def get(db: Database, session_id: str, *, now: int | None = None, token_key: str = "") -> StoredSession | None:
    """セッションを読み出す（見つからない・期限切れは `None`）。

    認可の判断に使うため `db.read()` で読む（ログアウト・更新の書き込みと排他し、
    未 commit の値を見ない）。
    """
    if not session_id:
        return None
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM web_sessions WHERE session_id = ?", (session_key(session_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return None
    stored = _row(row, token_key=token_key)
    if stored.expired(now):
        return None
    raw_token = row["access_token"]
    if token_key and raw_token and not str(raw_token).startswith(ENCRYPTED_PREFIX):
        # 暗号化前の平文トークン（旧版のセッション）。読み出し時に暗号化へ移行し、
        # DB ・バックアップに平文が残る時間を最短にする。移行に失敗してもログインは続ける。
        try:
            await _migrate_plaintext_token(db, str(row["session_id"]), str(raw_token), token_key)
        except Exception:  # noqa: BLE001 - 移行の失敗でログインを止めない
            logger.warning("旧形式（平文）のアクセストークンを暗号化へ移行できませんでした", exc_info=True)
    # 呼び出し側（Web）は生の `session_id` で delete / update_guilds を呼ぶ。
    stored.session_id = session_id
    return stored


async def delete(db: Database, session_id: str) -> bool:
    """セッションを削除する（ログアウト）。"""
    if not session_id:
        return False
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM web_sessions WHERE session_id = ?", (session_key(session_id),))
    return cursor.rowcount > 0


async def update_guilds(db: Database, session_id: str, guilds: list[dict[str, Any]]) -> bool:
    """セッションに保存したギルド一覧を更新する（ログイン後に参加サーバーが増えたとき）。"""
    if not session_id:
        return False
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE web_sessions SET guilds_json = ? WHERE session_id = ?",
            (json.dumps(list(guilds), separators=(",", ":"), ensure_ascii=False), session_key(session_id)),
        )
    return cursor.rowcount > 0


async def delete_user_sessions(db: Database, user_id: str) -> int:
    """指定ユーザーのセッションをすべて削除する（権限変更時の強制ログアウトなど）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (str(user_id),))
    return cursor.rowcount


async def cleanup(db: Database, *, now: int | None = None) -> int:
    """期限切れセッションを削除して件数を返す（起動時とログイン時に呼ぶ）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (int(now or time.time()),))
    return cursor.rowcount


def _acquire_secret_lock(lock_path: os.PathLike[str]) -> int | None:
    """鍵ファイルの公開・修復を直列化するプロセス間ロックを取る（取れなければ `None`）。

    保持区間は同期処理だけ（`await` を挟まない）ため、同一プロセス内の同時呼び出しと
    競合しない。ハードリンクが使えない環境でも、ロック内での読み直しにより
    先に決まった鍵を採用できる。
    """
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None
    try:
        if sys.platform == "win32":
            # Windows は `msvcrt.locking` で 1 バイトの範囲をロックする（範囲が EOF を超えてもよい）。
            # 先にバイトを書かないのは、空のロックファイルで他のプロセスのロック範囲と
            # 取り合わないようにするため（書き込みはロックの取得と無関係）。
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
    except (AttributeError, ImportError, OSError):
        with suppress(OSError):
            os.close(fd)
        return None
    return fd


def _release_secret_lock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except (AttributeError, ImportError, OSError):
        pass
    finally:
        with suppress(OSError):
            os.close(fd)


async def resolve_secret(db: Database, configured: str) -> str:
    """セッション Cookie の署名鍵・トークン暗号鍵を決める。

    `SESSION_SECRET` が設定されていればそれを使う。未設定でも再起動のたびに鍵が変わって
    既存セッションが全部無効になるのを避けるため、DB の**外**（DB と同じディレクトリの
    `.session_secret`、0600）に一度だけ生成した鍵を保存する。DB ファイルが漏れても
    アクセストークンを復号できないようにするため、鍵を `app_meta` に置かない。
    旧版が `app_meta` に保存した鍵があればファイルへ移行して行を削除する。
    """
    if configured:
        return configured
    path = db.path.parent / SECRET_FILE_NAME
    with suppress(OSError):
        if path.exists():
            value = path.read_text(encoding="utf-8").strip()
            if len(value) >= 32:
                return value

    # 旧版の `app_meta` に保存された鍵を引き継ぐ（あれば）。
    legacy = ""
    with suppress(Exception):
        cursor = await db.conn.execute("SELECT value FROM app_meta WHERE key = ?", (META_SESSION_SECRET,))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and row["value"]:
            legacy = str(row["value"])
    generated = legacy or secrets.token_urlsafe(48)

    adopted: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 公開・修復はプロセス間ロックで直列化する。ハードリンクが使えない環境でも
        # ロック内での読み直しにより先に決まった鍵を採用でき、無条件の置換で
        # 他プロセスが採用済みの鍵を上書きしない。ロックを取れない場合は DB 保存へ落とす。
        lock_fd = _acquire_secret_lock(path.parent / SECRET_LOCK_FILE_NAME)
        if lock_fd is None:
            # ロックを取れないとき（Windows で待ち時間を超えた等）は、別プロセスが先に公開した
            # 鍵を読み直して採用する。ロック無しで DB の鍵を保存すると、鍵ファイルを使う
            # プロセスと署名鍵が食い違うため。
            with suppress(OSError):
                raced = path.read_text(encoding="utf-8").strip()
                if len(raced) >= 32:
                    return raced
            raise OSError("セッション鍵ファイルのロックを作成できません")
        try:
            existing = ""
            with suppress(OSError):
                existing = path.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                adopted = existing
            else:
                # 一時ファイルはプロセスごとに分ける（共有の `.tmp` だと同時起動時に上書きし合う）。
                temporary = path.parent / f".{SECRET_FILE_NAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
                # 書き込み時から 0600 で作る。`write_text` → `chmod` の順だと、chmod するまでの間は
                # 通常の umask（0644）で鍵ファイルが存在し、その間に異常終了すると
                # 他ユーザーに読める権限のまま残ってしまう。
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                fd_owned = True
                try:
                    # Windows の Python 3.11/3.12 には `os.fchmod` が無い。`os.open` の
                    # 0600 指定だけでも作成直後から緩い権限にならない環境ではそれで足り、
                    # 無い環境では DB フォールバックより起動失敗を避けることを優先する。
                    fchmod = getattr(os, "fchmod", None)
                    if fchmod is not None:
                        fchmod(fd, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        fd_owned = False
                        handle.write(generated)
                except BaseException:
                    if fd_owned:
                        with suppress(OSError):
                            os.close(fd)
                    with suppress(OSError):
                        os.unlink(temporary)
                    raise
                try:
                    # 排他リンクで公開する（先に置いたプロセスの鍵を採用し、自分の鍵で上書きしない）。
                    os.link(temporary, path)
                    published = True
                except FileExistsError:
                    published = False
                except OSError:
                    # ハードリンクが使えない環境。無条件に置換せず、まず読み直す。
                    published = False
                if published:
                    with suppress(OSError):
                        os.unlink(temporary)
                    adopted = generated
                else:
                    # 同時起動で負けた側は、先着プロセスが公開した鍵を採用する
                    # （自分の生成値を返すと、プロセスごとに署名鍵が食い違って固定される）。
                    existing = ""
                    with suppress(OSError):
                        existing = path.read_text(encoding="utf-8").strip()
                    if len(existing) >= 32:
                        with suppress(OSError):
                            os.unlink(temporary)
                        adopted = existing
                    else:
                        # 既存ファイルが無い・壊れている場合は、ロック内で自分の鍵で置き換えて確定する。
                        os.replace(temporary, path)
                        adopted = generated
        finally:
            _release_secret_lock(lock_fd)
        with suppress(AttributeError, OSError):
            os.chmod(path, 0o600)
    except OSError:
        # 書き込めない環境（読み取り専用など）では、従来どおり DB に保存して動作を優先する。
        logger.warning("セッション鍵ファイルを書き込めないため、DB に保存します: %s", path)
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO app_meta (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO NOTHING
                """,
                (META_SESSION_SECRET, generated, datetime.now(UTC).isoformat()),
            )
            cursor = await conn.execute("SELECT value FROM app_meta WHERE key = ?", (META_SESSION_SECRET,))
            row = await cursor.fetchone()
            await cursor.close()
        if row is not None and row["value"]:
            # 同時起動した別プロセスが保存した鍵を採用する（自分の生成値を返さない）。
            return str(row["value"])
        return generated

    if legacy:
        with suppress(Exception):
            async with db.transaction() as conn:
                await conn.execute("DELETE FROM app_meta WHERE key = ?", (META_SESSION_SECRET,))
    return adopted if adopted is not None else generated
