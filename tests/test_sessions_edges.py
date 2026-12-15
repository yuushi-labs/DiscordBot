"""`services/sessions.py` の壊れた値・境界の扱い（復号失敗・空 ID・鍵の移行）。

セッションは Web の認証そのものなので、壊れた保存値で例外にせず「認証しない」側へ
倒れること（fail-closed）と、旧形式（平文トークン・`app_meta` の鍵）の移行が
途中で失敗してもログインを止めないことを固定する。
"""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from services import sessions


def _encrypted_with_plaintext(plain: bytes, *, secret: str, salt: str) -> str:
    """`plain` に復号される暗号文を、正しい鍵とタグで組み立てる（復号の境界用）。

    復号は「暗号文 XOR 鍵ストリーム」なので、復号結果を狙ったバイト列にするには
    先に鍵ストリームと XOR した値を暗号文として入れる（そのまま入れると別のバイト列になる）。
    """
    key = sessions._token_key(secret, salt)  # noqa: SLF001 - 復号の境界を作るため内部関数を使う
    nonce = b"\x00" * 16
    cipher = bytes(a ^ b for a, b in zip(plain, sessions._keystream(key, nonce, len(plain)), strict=False))
    tag = hmac.new(key, b"tag" + nonce + cipher, hashlib.sha256).digest()[:16]
    return sessions.ENCRYPTED_PREFIX + base64.urlsafe_b64encode(nonce + cipher + tag).decode("ascii")


def test_encrypt_and_decrypt_round_trip():
    encrypted = sessions.encrypt_token("discord-access-token", "secret", "salt")
    assert encrypted.startswith(sessions.ENCRYPTED_PREFIX)
    assert encrypted != "discord-access-token"
    assert sessions.decrypt_token(encrypted, "secret", "salt") == "discord-access-token"


def test_encrypt_token_passes_through_when_key_or_value_is_missing():
    # 鍵が無い・トークンが空のときは暗号化しない（従来の平文のまま）。
    assert sessions.encrypt_token("", "secret", "salt") == ""
    assert sessions.encrypt_token("token", "", "salt") == "token"


def test_decrypt_token_treats_broken_values_as_missing():
    assert sessions.decrypt_token(None, "secret", "salt") is None
    assert sessions.decrypt_token("", "secret", "salt") is None
    # 平文（旧形式）はそのまま返す（呼び出し側が暗号化へ移行する）。
    assert sessions.decrypt_token("plain-token", "secret", "salt") == "plain-token"
    # 暗号文なのに鍵が無い。
    assert sessions.decrypt_token(sessions.ENCRYPTED_PREFIX + "AAAA", "", "salt") is None
    # base64 として壊れている。
    assert sessions.decrypt_token(sessions.ENCRYPTED_PREFIX + "!!!not-base64!!!", "secret", "salt") is None
    # 短すぎる（nonce + tag に満たない）。
    short = base64.urlsafe_b64encode(b"0123456789").decode("ascii")
    assert sessions.decrypt_token(sessions.ENCRYPTED_PREFIX + short, "secret", "salt") is None


def test_decrypt_token_rejects_tampered_ciphertext():
    encrypted = sessions.encrypt_token("discord-access-token", "secret", "salt")
    body = encrypted[len(sessions.ENCRYPTED_PREFIX) :]
    tampered = ("A" if body[0] != "A" else "B") + body[1:]
    assert sessions.decrypt_token(sessions.ENCRYPTED_PREFIX + tampered, "secret", "salt") is None


def test_decrypt_token_returns_none_for_invalid_utf8():
    value = _encrypted_with_plaintext(b"\xff\xfe", secret="secret", salt="salt")
    assert sessions.decrypt_token(value, "secret", "salt") is None


def test_decrypt_token_returns_an_empty_string_for_an_empty_plaintext():
    # 空文字も「復号できた」結果として返す（None と区別しないと呼び出し側が壊れる）。
    value = _encrypted_with_plaintext(b"", secret="secret", salt="salt")
    assert sessions.decrypt_token(value, "secret", "salt") == ""


def test_loads_falls_back_to_the_default():
    assert sessions._loads(None, []) == []  # noqa: SLF001
    assert sessions._loads("", {}) == {}  # noqa: SLF001
    assert sessions._loads("{broken", []) == []  # noqa: SLF001
    assert sessions._loads('{"a": 1}', {}) == {"a": 1}  # noqa: SLF001


async def test_create_then_get_round_trips_guilds_and_token(db):
    stored = await sessions.create(
        db,
        "session-1",
        user_id="123",
        name="ゆうし",
        csrf="csrf-1",
        guilds=[{"id": "1", "name": "A", "manage": True}, "壊れた要素"],
        access_token="discord-token",
        token_key="secret",
    )
    assert stored.session_id == sessions.session_key("session-1")
    # 保存された ID はハッシュで、生の値は残らない。
    cursor = await db.conn.execute("SELECT session_id, access_token FROM web_sessions")
    row = await cursor.fetchone()
    await cursor.close()
    assert row["session_id"] == sessions.session_key("session-1")
    assert not str(row["access_token"]).startswith("discord-token")

    loaded = await sessions.get(db, "session-1", token_key="secret")
    assert loaded is not None
    assert loaded.session_id == "session-1"
    assert loaded.access_token == "discord-token"
    assert loaded.guilds == [{"id": "1", "name": "A", "manage": True}]


async def test_get_returns_none_for_empty_or_expired_sessions(db):
    await sessions.create(db, "session-2", user_id="1", name="n", csrf="c", now=1000, ttl_seconds=10)
    assert await sessions.get(db, "") is None
    assert await sessions.get(db, "session-2", now=1009) is not None
    assert await sessions.get(db, "session-2", now=1010) is None


async def test_delete_and_update_guilds_reject_empty_session_ids(db):
    assert await sessions.delete(db, "") is False
    assert await sessions.update_guilds(db, "", []) is False


async def test_update_guilds_returns_false_when_the_session_is_gone(db):
    assert await sessions.update_guilds(db, "missing", [{"id": "1"}]) is False


async def test_get_migrates_a_plaintext_token_to_encrypted_form(db):
    await sessions.create(db, "session-3", user_id="1", name="n", csrf="c", access_token="plain-token")
    loaded = await sessions.get(db, "session-3", token_key="secret")
    assert loaded is not None and loaded.access_token == "plain-token"
    cursor = await db.conn.execute(
        "SELECT access_token FROM web_sessions WHERE session_id = ?", (sessions.session_key("session-3"),)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert str(row["access_token"]).startswith(sessions.ENCRYPTED_PREFIX)
    # 2 回目は暗号文を復号して読む。
    again = await sessions.get(db, "session-3", token_key="secret")
    assert again is not None and again.access_token == "plain-token"


async def test_get_keeps_working_when_the_migration_fails(db, monkeypatch):
    await sessions.create(db, "session-4", user_id="1", name="n", csrf="c", access_token="plain-token")

    async def _broken(*args, **kwargs):
        raise RuntimeError("移行できません")

    monkeypatch.setattr(sessions, "_migrate_plaintext_token", _broken)
    loaded = await sessions.get(db, "session-4", token_key="secret")
    # 移行に失敗してもログインは続き、平文のまま読める（例外にしない）。
    assert loaded is not None and loaded.access_token == "plain-token"


async def test_migrate_plaintext_token_skips_when_there_is_nothing_to_do(db):
    assert await sessions._migrate_plaintext_token(db, "key", "plain", "") is False  # noqa: SLF001
    encrypted = sessions.encrypt_token("plain", "secret", "key")
    assert await sessions._migrate_plaintext_token(db, "key", encrypted, "secret") is False  # noqa: SLF001


async def test_resolve_secret_prefers_the_configured_value(db):
    assert await sessions.resolve_secret(db, "configured-secret-value") == "configured-secret-value"


async def test_resolve_secret_adopts_a_valid_existing_file(db, tmp_path):
    existing = "existing-secret-value-0123456789abcdef"
    (tmp_path / sessions.SECRET_FILE_NAME).write_text(existing, encoding="utf-8")
    assert await sessions.resolve_secret(db, "") == existing


async def test_resolve_secret_migrates_legacy_app_meta_key_and_removes_the_row(db, tmp_path):
    legacy = "legacy-secret-value-0123456789abcdef"
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO app_meta (key, value, updated_at) VALUES (?, ?, ?)",
            (sessions.META_SESSION_SECRET, legacy, "2026-01-01T00:00:00+00:00"),
        )
    assert await sessions.resolve_secret(db, "") == legacy
    # 鍵ファイルへ移し、`app_meta` の平文は消す。
    assert (tmp_path / sessions.SECRET_FILE_NAME).read_text(encoding="utf-8").strip() == legacy
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS total FROM app_meta WHERE key = ?", (sessions.META_SESSION_SECRET,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert int(row["total"]) == 0


async def test_resolve_secret_adopts_a_key_published_while_the_lock_fails(db, tmp_path, monkeypatch):
    """ロックを取れなかったときも、別プロセスが公開済みの鍵を読み直して採用する。

    ロック無しで DB の鍵を保存すると、鍵ファイルを使うプロセスと署名鍵が食い違う。
    """
    winner = "winner-secret-value-0123456789abcdef"
    secret_path = tmp_path / sessions.SECRET_FILE_NAME

    def _no_lock(lock_path):
        # ロック中に別プロセスが鍵を公開した状況を作る。
        secret_path.write_text(winner, encoding="utf-8")
        return None

    monkeypatch.setattr(sessions, "_acquire_secret_lock", _no_lock)
    assert await sessions.resolve_secret(db, "") == winner
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS total FROM app_meta WHERE key = ?", (sessions.META_SESSION_SECRET,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert int(row["total"]) == 0  # DB には鍵を書かない


@pytest.mark.parametrize("value", ["", "short", "x" * 31])
async def test_resolve_secret_repairs_a_broken_file(db, tmp_path, value):
    (tmp_path / sessions.SECRET_FILE_NAME).write_text(value, encoding="utf-8")
    secret = await sessions.resolve_secret(db, "")
    assert len(secret) >= 32
    assert (tmp_path / sessions.SECRET_FILE_NAME).read_text(encoding="utf-8").strip() == secret
