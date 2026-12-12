"""`services/sessions.py::resolve_secret` の鍵ファイル権限（0600 で作成されること）。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from services import sessions
from services.database import Database


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_resolve_secret_persists_key_with_0600(tmp_path, monkeypatch):
    # 既定の umask 022 でも、生成直後から 0600 になること（chmod の猶予なし）。
    monkeypatch.setattr(os, "umask", os.umask(0o022))
    database = Database(tmp_path / "app.db")
    await database.connect()
    try:
        secret = await sessions.resolve_secret(database, "")
        secret_path = tmp_path / sessions.SECRET_FILE_NAME
        assert len(secret) >= 32
        assert secret_path.read_text(encoding="utf-8").strip() == secret
        assert _mode(secret_path) == 0o600
        # 2 回目は同じ鍵を再利用する（セッションが無効にならない）。
        assert await sessions.resolve_secret(database, "") == secret
    finally:
        await database.close()


async def test_resolve_secret_never_world_readable_even_if_chmod_fails(tmp_path, monkeypatch):
    # chmod が失敗する環境でも、鍵ファイルが 0644 で残らないこと。
    # （旧実装は write_text で 0644 作成→chmod の順だったため、
    #   その間に異常終了すると他ユーザーに読める形で残っていた）
    def _failing_chmod(*args, **kwargs):
        raise OSError("chmod unavailable")

    # 緩い権限のまま残った前回の .tmp を再現しておく。
    stale = tmp_path / (sessions.SECRET_FILE_NAME + ".tmp")
    stale.write_text("stale", encoding="utf-8")
    os.chmod(stale, 0o644)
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
