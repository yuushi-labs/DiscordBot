"""`services/sessions.py` の壊れた値・境界の扱い（復号失敗・空 ID・鍵の移行）。

セッションは Web の認証そのものなので、壊れた保存値で例外にせず「認証しない」側へ
倒れること（fail-closed）と、旧形式（`enc:v1:` の独自暗号・平文トークン）を
読まない・書き換えないことを固定する。
"""

from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from services import sessions


def _sealed(
    plain: bytes,
    *,
    secret: str = "secret",
    salt: str = "salt",
    nonce: bytes = b"\x00" * sessions.NONCE_BYTES,
) -> str:
    """`plain` に復号される `enc:v2:` の暗号文を組み立てる（復号の境界用）。"""
    key = sessions._derive_key(secret, salt)  # noqa: SLF001 - 復号の境界を作るため内部関数を使う
    sealed = AESGCM(key).encrypt(nonce, plain, sessions._aad(salt))  # noqa: SLF001
    return sessions.ENCRYPTED_PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")


def _flipped(value: str, index: int) -> str:
    """`enc:v2:` の暗号文の `index` バイト目を反転させる（改ざんの再現）。"""
    body = value[len(sessions.ENCRYPTED_PREFIX) :]
    raw = bytearray(base64.urlsafe_b64decode(body.encode("ascii")))
    raw[index] ^= 0x01
    return sessions.ENCRYPTED_PREFIX + base64.urlsafe_b64encode(bytes(raw)).decode("ascii")


def test_encrypt_and_decrypt_round_trip():
    encrypted = sessions.encrypt_token("discord-access-token", "secret", "salt")
    assert encrypted.startswith("enc:v2:")
    assert encrypted != "discord-access-token"
    assert sessions.decrypt_token(encrypted, "secret", "salt") == "discord-access-token"


def test_encrypt_token_uses_a_fresh_nonce_every_time():
    # 同じ平文・同じ鍵・同じ salt でも、毎回新しい nonce で出力が変わる。
    first = sessions.encrypt_token("discord-access-token", "secret", "salt")
    second = sessions.encrypt_token("discord-access-token", "secret", "salt")
    assert first != second
    assert sessions.decrypt_token(first, "secret", "salt") == "discord-access-token"
    assert sessions.decrypt_token(second, "secret", "salt") == "discord-access-token"


def test_encrypt_token_returns_an_empty_string_for_an_empty_token():
    # dev セッションはトークンを持たない（空のまま保存する）。
    assert sessions.encrypt_token("", "secret", "salt") == ""
    assert sessions.encrypt_token("", "", "salt") == ""


def test_encrypt_token_refuses_to_return_plaintext_without_a_secret():
    # 平文を返すフォールバックは無い（非空のトークンには鍵が必須）。
    with pytest.raises(ValueError):
        sessions.encrypt_token("token", "", "salt")


def test_decrypt_token_treats_broken_values_as_missing():
    assert sessions.decrypt_token(None, "secret", "salt") is None
    assert sessions.decrypt_token("", "secret", "salt") is None
    # 平文（移行前の行）はもう読まない。
    assert sessions.decrypt_token("plain-token", "secret", "salt") is None
    # 旧形式（HMAC-XOR の `enc:v1:`）も読まない。
    legacy = "enc:v1:" + base64.urlsafe_b64encode(b"\x00" * 32 + b"legacy").decode("ascii")
    assert sessions.decrypt_token(legacy, "secret", "salt") is None
    # 暗号文なのに鍵が無い。
    encrypted = sessions.encrypt_token("token", "secret", "salt")
    assert sessions.decrypt_token(encrypted, "", "salt") is None
    # base64 として壊れている。
    assert sessions.decrypt_token(sessions.ENCRYPTED_PREFIX + "!!!not-base64!!!", "secret", "salt") is None
    # 短すぎる（nonce + 認証タグに満たない）。
    short = base64.urlsafe_b64encode(b"0123456789").decode("ascii")
    assert sessions.decrypt_token(sessions.ENCRYPTED_PREFIX + short, "secret", "salt") is None
    # 文字列でない値（TEXT 以外が入った行）。
    assert sessions.decrypt_token(b"enc:v2:AAAA", "secret", "salt") is None  # type: ignore[arg-type]


def test_decrypt_token_rejects_tampering():
    encrypted = sessions.encrypt_token("discord-access-token", "secret", "salt")
    # nonce の改ざん。
    assert sessions.decrypt_token(_flipped(encrypted, 0), "secret", "salt") is None
    # 暗号文の改ざん。
    assert sessions.decrypt_token(_flipped(encrypted, sessions.NONCE_BYTES), "secret", "salt") is None
    # 認証タグの改ざん。
    assert sessions.decrypt_token(_flipped(encrypted, -1), "secret", "salt") is None


def test_decrypt_token_rejects_another_salt_or_secret():
    encrypted = sessions.encrypt_token("discord-access-token", "secret", "salt")
    # 別セッション行（別 salt）への暗号文の移植は、AAD が合わずに復号できない。
    assert sessions.decrypt_token(encrypted, "secret", "another-salt") is None
    # 別のセッション秘密（鍵の入れ替え・鍵ファイルの消失）。
    assert sessions.decrypt_token(encrypted, "another-secret", "salt") is None


def test_decrypt_token_truncated_tail_is_rejected():
    encrypted = sessions.encrypt_token("discord-access-token", "secret", "salt")
    body = encrypted[len(sessions.ENCRYPTED_PREFIX) :]
    raw = base64.urlsafe_b64decode(body.encode("ascii"))
    for cut in (1, sessions.TAG_BYTES, len(raw) - sessions.NONCE_BYTES):
        truncated = sessions.ENCRYPTED_PREFIX + base64.urlsafe_b64encode(raw[:cut]).decode("ascii")
        assert sessions.decrypt_token(truncated, "secret", "salt") is None


def test_decrypt_token_returns_none_for_invalid_utf8():
    value = _sealed(b"\xff\xfe")
    assert sessions.decrypt_token(value, "secret", "salt") is None


def test_decrypt_token_returns_an_empty_string_for_an_empty_plaintext():
    # 空文字も「復号できた」結果として返す（None と区別しないと呼び出し側が壊れる）。
    value = _sealed(b"")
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
    assert str(row["access_token"]).startswith(sessions.ENCRYPTED_PREFIX)
    assert "discord-token" not in str(row["access_token"])

    loaded = await sessions.get(db, "session-1", token_key="secret")
    assert loaded is not None
    assert loaded.session_id == "session-1"
    assert loaded.access_token == "discord-token"
    assert loaded.guilds == [{"id": "1", "name": "A", "manage": True}]


async def test_create_refuses_to_store_a_token_without_a_secret(db):
    with pytest.raises(ValueError):
        await sessions.create(
            db,
            "session-plain",
            user_id="1",
            name="n",
            csrf="c",
            access_token="plain-token",
            token_key="",
        )
    # 例外にした行は残さず、DB に平文も書かない。
    cursor = await db.conn.execute("SELECT COUNT(*) AS total FROM web_sessions")
    row = await cursor.fetchone()
    await cursor.close()
    assert int(row["total"]) == 0


async def test_create_stores_none_for_an_empty_token(db):
    await sessions.create(db, "session-empty", user_id="1", name="n", csrf="c", access_token=None, token_key="secret")
    cursor = await db.conn.execute(
        "SELECT access_token FROM web_sessions WHERE session_id = ?", (sessions.session_key("session-empty"),)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row["access_token"] is None
    loaded = await sessions.get(db, "session-empty", token_key="secret")
    assert loaded is not None and loaded.access_token is None


@pytest.mark.parametrize(
    "legacy",
    [
        "plain-token",
        "enc:v1:" + base64.urlsafe_b64encode(b"\x00" * 32 + b"legacy").decode("ascii"),
    ],
)
async def test_get_treats_legacy_values_as_missing_without_rewriting_the_row(db, legacy):
    """旧形式（平文・`enc:v1:`）の行は読まず、DB の行も書き換えない（クリーン切替）。"""
    await sessions.create(db, "session-legacy", user_id="1", name="n", csrf="c", token_key="secret")
    await db.write(
        "UPDATE web_sessions SET access_token = ? WHERE session_id = ?",
        (legacy, sessions.session_key("session-legacy")),
    )
    loaded = await sessions.get(db, "session-legacy", token_key="secret")
    assert loaded is not None
    assert loaded.access_token is None
    cursor = await db.conn.execute(
        "SELECT access_token FROM web_sessions WHERE session_id = ?", (sessions.session_key("session-legacy"),)
    )
    row = await cursor.fetchone()
    await cursor.close()
    # 平文・v1 の行を v2 で上書きしない（誤認して再暗号化しない）。
    assert row["access_token"] == legacy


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
