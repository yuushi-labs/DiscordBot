"""deploy/ 配下のシェルスクリプト（自動デプロイ・バックアップ・死活監視）のテスト。

`deploy/auto-update.sh` は、一時的な git リポジトリ（bare の remote と clone）と、
モックの `systemctl`・Python・ヘルスチェックを使って bash から実際に動かして検証する。
"""

from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"

GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}

MOCK_PYTHON = """#!/usr/bin/env bash
printf 'python %s\\n' "$*" >> "${MOCK_LOG}"
if [[ "$*" == *"pip freeze"* ]]; then
    printf 'discord.py==2.0.0\\n'
    exit "${MOCK_FREEZE_EXIT:-0}"
fi
if [[ "$*" == *compileall* ]]; then
    exit "${MOCK_COMPILEALL_EXIT:-0}"
fi
if [[ "$*" == *"pip install"* ]]; then
    exit "${MOCK_PIP_EXIT:-0}"
fi
exit 0
"""

MOCK_SYSTEMCTL = """#!/usr/bin/env bash
printf 'systemctl %s\\n' "$*" >> "${MOCK_LOG}"
case "${1:-}" in
    is-active)
        printf '%s\\n' "${MOCK_ACTIVE_STATE:-active}"
        exit 0
        ;;
    restart)
        if [ -n "${MOCK_RESTART_APPEND_LOG:-}" ]; then
            printf '%s\\n' "${MOCK_RESTART_APPEND_LINE:-ログインしました: test (id=1)}" >> "${MOCK_RESTART_APPEND_LOG}"
        fi
        exit "${MOCK_RESTART_EXIT:-0}"
        ;;
    reset-failed) exit 0 ;;
esac
exit 0
"""

# ヘルスチェックのスタブ。MOCK_REPO の HEAD が MOCK_GOOD_SHA と同じときだけ成功する
# （更新後は失敗し、ロールバックで元のコミットに戻ると成功する、という挙動を再現できる）。
MOCK_HEALTHCHECK = """#!/usr/bin/env bash
printf 'healthcheck %s\\n' "$*" >> "${MOCK_LOG}"
if [ "${MOCK_HEALTHCHECK_ALWAYS:-0}" = "1" ]; then
    exit 0
fi
head=$(git -C "${MOCK_REPO}" rev-parse HEAD 2>/dev/null || true)
if [ -n "${MOCK_GOOD_SHA:-}" ] && [ "${head}" = "${MOCK_GOOD_SHA}" ]; then
    exit 0
fi
printf 'Moriq 死活監視 NG: テスト用の異常\\n' >&2
exit 1
"""


def _run(cmd: list[str], cwd: Path, env: dict[str, str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True, timeout=60)
    if check and result.returncode != 0:
        raise AssertionError(f"{cmd} failed ({result.returncode}):\n{result.stdout}\n{result.stderr}")
    return result


def _create_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO t (value) VALUES ('backup-test')")
        connection.commit()
    finally:
        connection.close()


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _path_without_flock(target_dir: Path) -> Path:
    """flock を含まない PATH 用のディレクトリ（必要なコマンドだけシンボリックリンクする）。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    names = (
        "bash",
        "cat",
        "chmod",
        "date",
        "dirname",
        "env",
        "find",
        "git",
        "grep",
        "id",
        "mkdir",
        "mktemp",
        "mv",
        "python3",
        "rm",
        "sed",
        "sleep",
        "tail",
        "timeout",
        "tr",
        "wc",
    )
    for name in names:
        resolved = shutil.which(name)
        if resolved:
            (target_dir / name).symlink_to(resolved)
    return target_dir


@dataclass
class DeployEnv:
    """一時リポジトリとモック一式。`run()` で `deploy/auto-update.sh` を実行する。"""

    tmp_path: Path
    work: Path
    seed: Path
    mockbin: Path
    mock_log: Path
    healthcheck: Path
    base_env: dict[str, str]

    def head(self, repo: Path) -> str:
        return _run(["git", "rev-parse", "HEAD"], repo, self.base_env).stdout.strip()

    def commit_upstream(self, files: dict[str, str], message: str = "update") -> str:
        """seed（updater）リポジトリで変更をコミットして origin/main へ push し、その SHA を返す。"""
        for relative, content in files.items():
            path = self.seed / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        _run(["git", "add", "-A"], self.seed, self.base_env)
        _run(["git", "commit", "-m", message], self.seed, self.base_env)
        _run(["git", "push", "origin", "main"], self.seed, self.base_env)
        return self.head(self.seed)

    def run(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        self.mock_log.write_text("", encoding="utf-8")
        env = {
            **self.base_env,
            "PATH": f"{self.mockbin}:{os.environ['PATH']}",
            "USE_SUDO": "0",
            "PYTHON": str(self.mockbin / "python"),
            "HEALTHCHECK_SCRIPT": str(self.healthcheck),
            "HEALTHCHECK_ENV_FILE": str(self.tmp_path / "no-healthcheck.env"),
            "HEALTHCHECK_TIMEOUT": "0",
            "HEALTHCHECK_INTERVAL": "1",
            "READY_LOG_FILE": str(self.tmp_path / "no-bot.log"),
            "MOCK_LOG": str(self.mock_log),
            "MOCK_REPO": str(self.work),
        }
        env.update(overrides)
        return subprocess.run(
            ["bash", str(self.work / "deploy" / "auto-update.sh")],
            cwd=str(self.work),
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )

    def mock_calls(self) -> list[str]:
        return [line for line in self.mock_log.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def deploy_env(tmp_path: Path) -> DeployEnv:
    home = tmp_path / "home"
    home.mkdir()
    base_env = {**os.environ, **GIT_IDENTITY, "HOME": str(home)}

    remote = tmp_path / "remote.git"
    _run(["git", "init", "--bare", "--initial-branch=main", str(remote)], tmp_path, base_env)

    # 上流の更新を作る用の作業リポジトリ（seed）と、自動デプロイ対象の作業ツリー（work）。
    seed = tmp_path / "seed"
    seed.mkdir()
    _run(["git", "init", "--initial-branch=main"], seed, base_env)
    _run(["git", "remote", "add", "origin", str(remote)], seed, base_env)
    deploy_dir = seed / "deploy"
    deploy_dir.mkdir()
    for name in ("auto-update.sh", "backup.sh", "healthcheck.sh"):
        shutil.copy2(DEPLOY / name, deploy_dir / name)
        (deploy_dir / name).chmod(0o755)
    (seed / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (seed / "requirements.txt").write_text("discord.py>=2\n", encoding="utf-8")
    (seed / ".gitignore").write_text("data/\n.env\n__pycache__/\n", encoding="utf-8")
    _run(["git", "add", "-A"], seed, base_env)
    _run(["git", "commit", "-m", "initial"], seed, base_env)
    _run(["git", "push", "-u", "origin", "main"], seed, base_env)

    work = tmp_path / "repo"
    _run(["git", "clone", str(remote), str(work)], tmp_path, base_env)
    _create_db(work / "data" / "discordbot.db")

    mockbin = tmp_path / "mockbin"
    mockbin.mkdir()
    _write_executable(mockbin / "python", MOCK_PYTHON)
    _write_executable(mockbin / "systemctl", MOCK_SYSTEMCTL)
    healthcheck = tmp_path / "mock-healthcheck.sh"
    _write_executable(healthcheck, MOCK_HEALTHCHECK)
    mock_log = tmp_path / "mock.log"
    mock_log.write_text("", encoding="utf-8")

    return DeployEnv(
        tmp_path=tmp_path,
        work=work,
        seed=seed,
        mockbin=mockbin,
        mock_log=mock_log,
        healthcheck=healthcheck,
        base_env=base_env,
    )


@pytest.mark.parametrize("script", sorted(DEPLOY.glob("*.sh")), ids=lambda path: path.name)
def test_deploy_scripts_pass_bash_syntax_check(script: Path):
    result = subprocess.run(["bash", "-n", str(script)], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, f"{script.name}: {result.stderr}"


def test_auto_update_scripts_are_executable():
    assert os.access(DEPLOY / "auto-update.sh", os.X_OK)
    assert os.access(DEPLOY / "auto-update-cron.example", os.R_OK)
    cron = (DEPLOY / "auto-update-cron.example").read_text(encoding="utf-8")
    assert "0 4,12,20 * * * discordbot /opt/discordbot/deploy/auto-update.sh" in cron


def test_auto_update_exits_quietly_when_up_to_date(deploy_env: DeployEnv):
    result = deploy_env.run(MOCK_GOOD_SHA=deploy_env.head(deploy_env.work))
    assert result.returncode == 0, result.stderr
    assert "更新なし" in result.stdout
    assert deploy_env.mock_calls() == []
    assert not (deploy_env.work / "data" / "backups").exists()


def test_auto_update_applies_update_with_backup_dependencies_and_healthcheck(deploy_env: DeployEnv):
    new_sha = deploy_env.commit_upstream({"main.py": "print('v2')\n", "requirements.txt": "discord.py>=2.4\n"})
    result = deploy_env.run(MOCK_GOOD_SHA=new_sha)
    assert result.returncode == 0, result.stderr
    assert deploy_env.head(deploy_env.work) == new_sha
    calls = deploy_env.mock_calls()
    assert any("pip install" in call and "requirements.txt" in call for call in calls)
    assert any("compileall" in call for call in calls)
    assert "systemctl restart discordbot" in calls
    assert any(call.startswith("healthcheck ") for call in calls)
    backups = list((deploy_env.work / "data" / "backups").glob("discordbot-*.db"))
    assert len(backups) == 1
    assert "更新完了" in result.stdout


def test_auto_update_passes_constraints_when_updating_dependencies(deploy_env: DeployEnv):
    new_sha = deploy_env.commit_upstream(
        {
            "main.py": "print('v2c')\n",
            "requirements.txt": "discord.py>=2.4\n",
            "constraints.txt": "discord.py==2.7.1\n",
        }
    )
    result = deploy_env.run(MOCK_GOOD_SHA=new_sha)
    assert result.returncode == 0, result.stderr
    calls = deploy_env.mock_calls()
    pip_call = next(call for call in calls if "pip install" in call)
    assert "requirements.txt" in pip_call
    assert "-c" in pip_call and "constraints.txt" in pip_call


def test_auto_update_runs_pip_when_only_constraints_changed(deploy_env: DeployEnv):
    new_sha = deploy_env.commit_upstream({"constraints.txt": "discord.py==2.7.1\n"})
    result = deploy_env.run(MOCK_GOOD_SHA=new_sha)
    assert result.returncode == 0, result.stderr
    calls = deploy_env.mock_calls()
    pip_call = next(call for call in calls if "pip install" in call)
    assert "-c" in pip_call and "constraints.txt" in pip_call
    assert "systemctl restart discordbot" in calls


def test_auto_update_skips_pip_when_requirements_unchanged(deploy_env: DeployEnv):
    new_sha = deploy_env.commit_upstream({"main.py": "print('v3')\n"})
    result = deploy_env.run(MOCK_GOOD_SHA=new_sha)
    assert result.returncode == 0, result.stderr
    assert deploy_env.head(deploy_env.work) == new_sha
    calls = deploy_env.mock_calls()
    assert not any("pip install" in call for call in calls)
    assert "systemctl restart discordbot" in calls
    assert "更新完了" in result.stdout


def test_auto_update_passes_with_real_healthcheck_script(deploy_env: DeployEnv):
    new_sha = deploy_env.commit_upstream({"main.py": "print('real-healthcheck')\n"})
    result = deploy_env.run(
        MOCK_GOOD_SHA=new_sha,
        HEALTHCHECK_SCRIPT=str(deploy_env.work / "deploy" / "healthcheck.sh"),
        WEB_ENABLED="false",
        MOCK_ACTIVE_STATE="active",
    )
    assert result.returncode == 0, result.stderr
    assert deploy_env.head(deploy_env.work) == new_sha
    assert "systemctl is-active discordbot" in deploy_env.mock_calls()


def test_auto_update_requires_ready_log_line_after_restart(deploy_env: DeployEnv):
    log_file = deploy_env.tmp_path / "bot.log"
    log_file.write_text("ログインしました: old (id=1)\n", encoding="utf-8")
    new_sha = deploy_env.commit_upstream({"main.py": "print('ready-log')\n"})
    result = deploy_env.run(
        MOCK_GOOD_SHA=new_sha,
        READY_LOG_FILE=str(log_file),
        MOCK_RESTART_APPEND_LOG=str(log_file),
        MOCK_RESTART_APPEND_LINE="ログインしました: new (id=1)",
    )
    assert result.returncode == 0, result.stderr
    assert deploy_env.head(deploy_env.work) == new_sha
    assert "更新完了" in result.stdout


def test_auto_update_rolls_back_when_ready_log_line_never_appears(deploy_env: DeployEnv):
    log_file = deploy_env.tmp_path / "bot.log"
    log_file.write_text("ログインしました: old (id=1)\n", encoding="utf-8")
    prev_sha = deploy_env.head(deploy_env.work)
    deploy_env.commit_upstream({"main.py": "print('no-ready-log')\n"})
    result = deploy_env.run(
        READY_LOG_FILE=str(log_file),
        MOCK_HEALTHCHECK_ALWAYS="1",
    )
    assert result.returncode == 1
    assert deploy_env.head(deploy_env.work) == prev_sha
    assert "ログインしました" in result.stderr


def test_auto_update_rolls_back_with_pip_freeze_snapshot(deploy_env: DeployEnv):
    prev_sha = deploy_env.head(deploy_env.work)
    deploy_env.commit_upstream({"requirements.txt": "discord.py>=2.4\n", "main.py": "print('snapshot')\n"})
    result = deploy_env.run(MOCK_GOOD_SHA=prev_sha)
    assert result.returncode == 1
    assert deploy_env.head(deploy_env.work) == prev_sha
    calls = deploy_env.mock_calls()
    assert any("pip freeze" in call for call in calls)
    snapshot = deploy_env.work / "data" / ".auto-update-pip-freeze.txt"
    assert any("pip install" in call and str(snapshot) in call for call in calls)
    assert not snapshot.exists()
    assert "ロールバック成功" in result.stdout


def test_auto_update_aborts_rollback_when_head_changed_by_another_update(deploy_env: DeployEnv):
    prev_sha = deploy_env.head(deploy_env.work)
    new_sha = deploy_env.commit_upstream({"main.py": "print('concurrent')\n"})
    concurrent_healthcheck = deploy_env.tmp_path / "concurrent-healthcheck.sh"
    _write_executable(
        concurrent_healthcheck,
        "#!/usr/bin/env bash\n"
        'printf \'healthcheck %s\\n\' "$*" >> "${MOCK_LOG}"\n'
        'git -C "${MOCK_REPO}" -c user.name=test -c user.email=test@example.com commit --allow-empty -m concurrent >/dev/null 2>&1\n'
        "exit 1\n",
    )
    result = deploy_env.run(HEALTHCHECK_SCRIPT=str(concurrent_healthcheck))
    assert result.returncode == 1
    head = deploy_env.head(deploy_env.work)
    assert head not in (prev_sha, new_sha)
    assert "ロールバックを中止" in result.stderr


def test_healthcheck_unit_option_overrides_env_file(deploy_env: DeployEnv):
    env_file = deploy_env.tmp_path / "healthcheck.env"
    env_file.write_text("UNIT=other-unit\nWEB_ENABLED=false\n", encoding="utf-8")
    result = subprocess.run(
        [
            "bash",
            str(DEPLOY / "healthcheck.sh"),
            "--quiet",
            "--unit",
            "discordbot",
            "--env-file",
            str(env_file),
        ],
        env={
            **deploy_env.base_env,
            "PATH": f"{deploy_env.mockbin}:{os.environ['PATH']}",
            "MOCK_LOG": str(deploy_env.mock_log),
            "MOCK_ACTIVE_STATE": "active",
        },
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    calls = deploy_env.mock_calls()
    assert "systemctl is-active discordbot" in calls
    assert not any("other-unit" in call for call in calls)


def test_auto_update_rolls_back_when_healthcheck_fails(deploy_env: DeployEnv):
    prev_sha = deploy_env.head(deploy_env.work)
    deploy_env.commit_upstream({"main.py": "print('bad v2')\n"})
    result = deploy_env.run(MOCK_GOOD_SHA=prev_sha)
    assert result.returncode == 1
    assert deploy_env.head(deploy_env.work) == prev_sha
    calls = deploy_env.mock_calls()
    assert calls.count("systemctl restart discordbot") == 2
    assert "systemctl reset-failed discordbot" in calls
    assert "ロールバック成功" in result.stdout


def test_auto_update_rolls_back_when_syntax_check_fails(deploy_env: DeployEnv):
    prev_sha = deploy_env.head(deploy_env.work)
    deploy_env.commit_upstream({"main.py": "def broken(:\n"})
    result = deploy_env.run(MOCK_GOOD_SHA=prev_sha, MOCK_COMPILEALL_EXIT="1")
    assert result.returncode == 1
    assert deploy_env.head(deploy_env.work) == prev_sha
    calls = deploy_env.mock_calls()
    assert any("compileall" in call for call in calls)
    assert not any("restart" in call for call in calls)
    assert "ロールバック完了" in result.stdout


def test_auto_update_rolls_back_when_pip_fails(deploy_env: DeployEnv):
    prev_sha = deploy_env.head(deploy_env.work)
    deploy_env.commit_upstream({"requirements.txt": "nonexistent-package==0\n"})
    result = deploy_env.run(MOCK_GOOD_SHA=prev_sha, MOCK_PIP_EXIT="1")
    assert result.returncode == 1
    assert deploy_env.head(deploy_env.work) == prev_sha
    calls = deploy_env.mock_calls()
    assert not any("restart" in call for call in calls)
    assert "pip install" in result.stdout


def test_auto_update_aborts_when_backup_fails(deploy_env: DeployEnv):
    prev_sha = deploy_env.head(deploy_env.work)
    deploy_env.commit_upstream({"main.py": "print('v6')\n"})
    result = deploy_env.run(DB_PATH=str(deploy_env.work / "missing.db"))
    assert result.returncode == 1
    assert deploy_env.head(deploy_env.work) == prev_sha
    assert "バックアップ" in result.stderr
    assert deploy_env.mock_calls() == []


def test_auto_update_refuses_when_repo_has_local_changes(deploy_env: DeployEnv):
    deploy_env.commit_upstream({"main.py": "print('v4')\n"})
    prev_sha = deploy_env.head(deploy_env.work)
    (deploy_env.work / "main.py").write_text("local edit\n", encoding="utf-8")
    result = deploy_env.run()
    assert result.returncode == 1
    assert "未コミット" in result.stderr
    assert deploy_env.head(deploy_env.work) == prev_sha
    assert deploy_env.mock_calls() == []


def test_auto_update_skips_when_already_running(deploy_env: DeployEnv):
    deploy_env.commit_upstream({"main.py": "print('v5')\n"})
    prev_sha = deploy_env.head(deploy_env.work)
    lock_path = deploy_env.work / "data" / ".auto-update.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = deploy_env.run()
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    assert result.returncode == 0
    assert "スキップ" in result.stdout
    assert deploy_env.head(deploy_env.work) == prev_sha
    assert deploy_env.mock_calls() == []


def test_auto_update_fallback_lock_skips_when_active_and_cleans_stale_lock(deploy_env: DeployEnv):
    noflock = _path_without_flock(deploy_env.tmp_path / "noflock")
    path = f"{deploy_env.mockbin}:{noflock}"
    lockdir = deploy_env.work / "data" / ".auto-update.lock.d"
    lockdir.mkdir(parents=True, exist_ok=True)
    (lockdir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

    # 生きている PID のロックがあればスキップし、そのロックには触らない。
    result = deploy_env.run(PATH=path)
    assert result.returncode == 0, result.stderr
    assert "スキップ" in result.stdout
    assert lockdir.exists()

    # 終了済みプロセスの残した古いロックは片付けて通常どおり動く（終了時にも片付く）。
    finished = subprocess.Popen(["bash", "-c", "exit 0"])
    finished.wait(timeout=10)
    (lockdir / "pid").write_text(f"{finished.pid}\n", encoding="utf-8")
    result = deploy_env.run(PATH=path)
    assert result.returncode == 0, result.stderr
    assert "更新なし" in result.stdout
    assert not lockdir.exists()


def test_auto_update_shows_help():
    result = subprocess.run(
        ["bash", str(DEPLOY / "auto-update.sh"), "--help"], text=True, capture_output=True, timeout=30
    )
    assert result.returncode == 0
    assert "自動デプロイ" in result.stdout
    assert "HEALTHCHECK_TIMEOUT" in result.stdout
