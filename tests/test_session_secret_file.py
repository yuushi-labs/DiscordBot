"""`services/sessions.py::resolve_secret` の鍵ファイル権限（0600 で作成されること）。"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

import pytest

from services import sessions
from services.database import Database


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_resolve_secret_persists_key_with_0600(tmp_path, monkeypatch):
    # 既定の umask 022 でも、生成直後から 0600 になること（chmod の猶予なし）。
    # umask はプロセス全体の設定なので、monkeypatch では戻せない（属性の差し替えでは
    # マスク自体は戻らない）。元のマスクを保存して finally で必ず戻す。
    if not hasattr(os, "umask"):
        pytest.skip("os.umask が無い環境")
    previous_mask = os.umask(0o022)
    database = Database(tmp_path / "app.db")
    try:
        await database.connect()
        secret = await sessions.resolve_secret(database, "")
        secret_path = tmp_path / sessions.SECRET_FILE_NAME
        assert len(secret) >= 32
        assert secret_path.read_text(encoding="utf-8").strip() == secret
        assert _mode(secret_path) == 0o600
        # 2 回目は同じ鍵を再利用する（セッションが無効にならない）。
        assert await sessions.resolve_secret(database, "") == secret
    finally:
        await database.close()
        os.umask(previous_mask)


async def test_resolve_secret_never_world_readable_even_if_chmod_fails(tmp_path, monkeypatch):
    # chmod が失敗する環境でも、鍵ファイルが 0644 で残らないこと。
    # （旧実装は write_text で 0644 作成→chmod の順だったため、
    #   その間に異常終了すると他ユーザーに読める形で残っていた）
    def _failing_chmod(*args, **kwargs):
        raise OSError("chmod unavailable")

    monkeypatch.setattr(os, "chmod", _failing_chmod)

    database = Database(tmp_path / "app.db")
    await database.connect()
    try:
        secret = await sessions.resolve_secret(database, "")
        secret_path = tmp_path / sessions.SECRET_FILE_NAME
        assert secret_path.read_text(encoding="utf-8").strip() == secret
        assert _mode(secret_path) == 0o600
    finally:
        await database.close()


async def test_resolve_secret_adopts_first_publisher_key(tmp_path, monkeypatch):
    # 同時初回起動で負けた側は、先着プロセスが公開した鍵を採用する。
    winner = "winner-secret-value-0123456789abcdef"
    secret_path = tmp_path / sessions.SECRET_FILE_NAME

    def _losing_link(src, dst):
        secret_path.write_text(winner, encoding="utf-8")
        raise FileExistsError("already published")

    monkeypatch.setattr(os, "link", _losing_link)
    database = Database(tmp_path / "app.db")
    await database.connect()
    try:
        assert await sessions.resolve_secret(database, "") == winner
        assert secret_path.read_text(encoding="utf-8").strip() == winner
    finally:
        await database.close()


async def test_resolve_secret_works_without_fchmod(tmp_path, monkeypatch):
    # Windows の Python 3.11/3.12 には `os.fchmod` が無い。無くても例外で起動が止まらず、
    # `os.open` の 0600 指定で鍵ファイルが作られること。
    monkeypatch.delattr(os, "fchmod", raising=False)
    database = Database(tmp_path / "app.db")
    await database.connect()
    try:
        secret = await sessions.resolve_secret(database, "")
        secret_path = tmp_path / sessions.SECRET_FILE_NAME
        assert len(secret) >= 32
        assert secret_path.read_text(encoding="utf-8").strip() == secret
    finally:
        await database.close()


async def test_resolve_secret_without_hardlink_adopts_existing_valid_key(tmp_path, monkeypatch):
    # ハードリンクが使えない環境でも、公開中に先着が置いた鍵を採用する（無条件置換しない）。
    winner = "winner-secret-value-0123456789abcdef"
    secret_path = tmp_path / sessions.SECRET_FILE_NAME

    def _failing_link(src, dst):
        secret_path.write_text(winner, encoding="utf-8")
        raise OSError(errno.EPERM, "hard links unsupported")

    monkeypatch.setattr(os, "link", _failing_link)
    database = Database(tmp_path / "app.db")
    await database.connect()
    try:
        assert await sessions.resolve_secret(database, "") == winner
        assert secret_path.read_text(encoding="utf-8").strip() == winner
    finally:
        await database.close()


async def test_resolve_secret_repairs_short_key_without_hardlink(tmp_path, monkeypatch):
    # 既存ファイルが短くて壊れている場合は、ハードリンクなしでも自分の鍵で確定する。
    secret_path = tmp_path / sessions.SECRET_FILE_NAME
    secret_path.write_text("short", encoding="utf-8")

    def _failing_link(src, dst):
        raise OSError(errno.EPERM, "hard links unsupported")

    monkeypatch.setattr(os, "link", _failing_link)
    database = Database(tmp_path / "app.db")
    await database.connect()
    try:
        secret = await sessions.resolve_secret(database, "")
        assert len(secret) >= 32
        assert secret_path.read_text(encoding="utf-8").strip() == secret
        assert await sessions.resolve_secret(database, "") == secret
    finally:
        await database.close()


async def test_resolve_secret_db_fallback_persists_and_reuses(tmp_path, monkeypatch):
    # 鍵ファイルに書き込めない環境では DB の鍵を使い、次回も同じ鍵を返す。
    def _failing_open(*args, **kwargs):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(os, "open", _failing_open)
    database = Database(tmp_path / "app.db")
    await database.connect()
    try:
        first = await sessions.resolve_secret(database, "")
        assert len(first) >= 32
        assert not (tmp_path / sessions.SECRET_FILE_NAME).exists()
        cursor = await database.conn.execute(
            "SELECT value FROM app_meta WHERE key = ?", (sessions.META_SESSION_SECRET,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None and str(row["value"]) == first
        assert await sessions.resolve_secret(database, "") == first
    finally:
        await database.close()
