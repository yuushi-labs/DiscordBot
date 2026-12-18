"""`deploy/healthcheck.sh` が `/api/status` の鮮度（stale）を失敗として扱うことのテスト。

Cookie 付きの `/api/status` 確認部分だけを、モックの `curl` と環境変数で確かめる。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HEALTHCHECK = ROOT / "deploy" / "healthcheck.sh"

MOCK_CURL = """#!/usr/bin/env bash
if [[ " $* " == *" --config - "* ]]; then
    cat >/dev/null
fi
url="${@: -1}"
case "${url}" in
    */login) printf '200' ;;
    */api/status)
        if [[ " $* " == *" -w "* ]]; then
            printf '200'
        else
            printf '%s' "${MOCK_STATUS_JSON}"
        fi
        ;;
    *) printf '000' ;;
esac
"""


def _run_healthcheck(tmp_path: Path, payload: str) -> subprocess.CompletedProcess[str]:
    mockbin = tmp_path / "mockbin"
    mockbin.mkdir(exist_ok=True)
    curl = mockbin / "curl"
    curl.write_text(MOCK_CURL, encoding="utf-8")
    curl.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{mockbin}:{os.environ['PATH']}",
        "CHECK_UNIT": "no",
        "WEB_ENABLED": "true",
        "WEB_HOST": "127.0.0.1",
        "WEB_PORT": "8080",
        "HEALTHCHECK_COOKIE": "pickle_dashboard=test-session",
        "HEALTHCHECK_ENV_FILE": str(tmp_path / "missing.env"),
        "MOCK_STATUS_JSON": payload,
    }
    return subprocess.run(
        ["bash", str(HEALTHCHECK)],
        cwd=str(ROOT),
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_healthcheck_passes_when_status_is_fresh_and_ready(tmp_path: Path):
    status = {"ready": True, "stale": False, "age_seconds": 1}
    result = _run_healthcheck(tmp_path, json.dumps(status))
    assert result.returncode == 0, result.stderr
    assert "ok:" in result.stdout
    assert "ready=確認済み" in result.stdout


def test_healthcheck_fails_when_status_is_stale(tmp_path: Path):
    status = {"ready": False, "snapshot_ready": True, "stale": True, "age_seconds": 120}
    result = _run_healthcheck(tmp_path, json.dumps(status))
    assert result.returncode == 1
    assert "stale=true" in result.stderr
    assert "120 秒" in result.stderr


def test_healthcheck_fails_when_bot_is_not_connected(tmp_path: Path):
    status = {"ready": False, "stale": False, "age_seconds": 2}
    result = _run_healthcheck(tmp_path, json.dumps(status))
    assert result.returncode == 1
    assert "ready=false" in result.stderr


@pytest.mark.parametrize("payload", ["not-json", "{}"])
def test_healthcheck_fails_on_unusable_status_payload(tmp_path: Path, payload: str):
    result = _run_healthcheck(tmp_path, payload)
    assert result.returncode == 1
    assert "ready=" in result.stderr
