from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from services import update as update_service

ALREADY_LATEST = """From github.com:yuushi-labs/DiscordBot
 * branch            main       -> FETCH_HEAD
Already up to date.
"""

UPDATED_WITH_REQUIREMENTS = """Updating 13b01c3..9f8e7d6
Fast-forward
 cogs/owner.py       | 12 ++++++++++--
 requirements.txt    |  1 +
 services/update.py  |  140 +++++++++++++++++++++++++++++++++++++++++++++++
 3 files changed, 149 insertions(+), 4 deletions(-)
"""


class FakeProcess:
    def __init__(self, *, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


def _patch_exec(monkeypatch, process, recorded: list[list[str]] | None = None):
    """`process` は FakeProcess / Exception / `(args) -> FakeProcess` のいずれか。"""

    async def fake_create(*args, **kwargs):
        if recorded is not None:
            recorded.append(list(args))
        chosen = process(list(args)) if callable(process) else process
        if isinstance(chosen, Exception):
            raise chosen
        return chosen

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)


def test_already_latest_detection():
    assert update_service.is_already_latest(ALREADY_LATEST) is True
    assert update_service.is_already_latest("Already up-to-date.") is True
    assert update_service.is_already_latest(UPDATED_WITH_REQUIREMENTS) is False


def test_changed_files_from_diffstat():
    files = update_service.changed_files_from(UPDATED_WITH_REQUIREMENTS)
    assert files == ["cogs/owner.py", "requirements.txt", "services/update.py"]


def test_changed_files_ignores_noise():
    assert update_service.changed_files_from("Fast-forward\n 2 files changed, 3 insertions(+)") == []


def test_failure_hints_are_actionable():
    assert "未コミット" in update_service.failure_hint(
        "error: Your local changes to the following files would be overwritten"
    )
    assert "コンフリクト" in update_service.failure_hint("CONFLICT (content): Merge conflict in cogs/owner.py")
    assert "Git リポジトリ" in update_service.failure_hint(
        "fatal: not a git repository (or any of the parent directories)"
    )
    assert "認証" in update_service.failure_hint("fatal: Authentication failed for 'https://github.com/…'")
    assert "fast-forward" in update_service.failure_hint("fatal: Not possible to fast-forward, aborting."), (
        "fast-forward 不可は手動対応が必要と分かる文言にする"
    )


async def test_git_pull_reports_already_latest(monkeypatch, tmp_path: Path):
    recorded: list[list[str]] = []

    def fake(args):
        if args[1:3] == ["rev-parse", "HEAD"]:
            return FakeProcess(stdout=b"13b01c3aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n")
        return FakeProcess(stdout=ALREADY_LATEST.encode())

    _patch_exec(monkeypatch, fake, recorded)
    result = await update_service.git_pull(tmp_path)
    assert result.ok is True
    assert result.already_latest is True
    assert result.updated is False
    assert result.requirements_changed is False
    assert ["git", "pull", "--ff-only"] in recorded


async def test_git_pull_reports_update_and_requirements(monkeypatch, tmp_path: Path):
    hashes = iter(["13b01c3aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "9f8e7d6bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"])

    def fake(args):
        if args[1:3] == ["rev-parse", "HEAD"]:
            return FakeProcess(stdout=next(hashes).encode() + b"\n")
        if args[1:2] == ["diff"]:
            return FakeProcess(stdout=b"cogs/owner.py\nrequirements.txt\n")
        return FakeProcess(stdout=UPDATED_WITH_REQUIREMENTS.encode())

    _patch_exec(monkeypatch, fake)
    result = await update_service.git_pull(tmp_path)
    assert result.updated is True
    assert result.requirements_changed is True
    assert "2 ファイル" in result.summary
    assert result.changed_files == ["cogs/owner.py", "requirements.txt"]


async def test_git_pull_reports_update_when_only_constraints_changed(monkeypatch, tmp_path: Path):
    hashes = iter(["13b01c3aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "9f8e7d6bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"])

    def fake(args):
        if args[1:3] == ["rev-parse", "HEAD"]:
            return FakeProcess(stdout=next(hashes).encode() + b"\n")
        if args[1:2] == ["diff"]:
            return FakeProcess(stdout=b"constraints.txt\n")
        return FakeProcess(stdout=b"Updating 13b01c3..9f8e7d6\nFast-forward\n")

    _patch_exec(monkeypatch, fake)
    result = await update_service.git_pull(tmp_path)
    assert result.updated is True
    assert result.requirements_changed is True
    assert result.changed_files == ["constraints.txt"]


async def test_git_pull_failure_keeps_detail_and_hint(monkeypatch, tmp_path: Path):
    process = FakeProcess(stdout=b"", stderr=b"error: Your local changes would be overwritten", returncode=1)
    _patch_exec(monkeypatch, process)
    result = await update_service.git_pull(tmp_path)
    assert result.ok is False
    assert result.updated is False
    assert "未コミット" in result.summary
    assert "Your local changes" in result.detail


async def test_git_pull_handles_missing_git(monkeypatch, tmp_path: Path):
    _patch_exec(monkeypatch, FileNotFoundError("git"))
    result = await update_service.git_pull(tmp_path)
    assert result.ok is False
    assert "git を実行できません" in result.summary


async def test_git_pull_timeout_kills_process(monkeypatch, tmp_path: Path):
    process = FakeProcess()

    async def never_ends():
        await asyncio.Event().wait()

    process.communicate = never_ends  # type: ignore[method-assign]
    _patch_exec(monkeypatch, process)
    result = await update_service.git_pull(tmp_path, timeout=0.01)
    assert result.ok is False
    assert "タイムアウト" in result.summary
    assert process.killed is True


async def test_install_requirements_skips_when_no_files(monkeypatch, tmp_path: Path):
    recorded: list[list[str]] = []
    _patch_exec(monkeypatch, FakeProcess(), recorded)
    result = await update_service.install_requirements(tmp_path)
    assert result.ok is True
    assert recorded == []


async def test_install_requirements_runs_pip_for_existing_files(monkeypatch, tmp_path: Path):
    (tmp_path / "requirements.txt").write_text("discord.py\n", encoding="utf-8")
    recorded: list[list[str]] = []
    _patch_exec(monkeypatch, FakeProcess(stdout=b"Successfully installed"), recorded)
    result = await update_service.install_requirements(tmp_path)
    assert result.ok is True
    assert "pip" in recorded[0]
    assert "-r" in recorded[0]
    assert "requirements.txt" in recorded[0]


async def test_install_requirements_passes_constraints_when_present(monkeypatch, tmp_path: Path):
    (tmp_path / "requirements.txt").write_text("discord.py\n", encoding="utf-8")
    (tmp_path / "constraints.txt").write_text("discord.py==2.7.1\n", encoding="utf-8")
    recorded: list[list[str]] = []
    _patch_exec(monkeypatch, FakeProcess(stdout=b"Successfully installed"), recorded)
    result = await update_service.install_requirements(tmp_path)
    assert result.ok is True
    args = recorded[0]
    assert args[args.index("-r") : args.index("-r") + 2] == ["-r", "requirements.txt"]
    assert args[args.index("-c") : args.index("-c") + 2] == ["-c", "constraints.txt"]


async def test_install_requirements_failure_is_reported(monkeypatch, tmp_path: Path):
    (tmp_path / "requirements.txt").write_text("broken\n", encoding="utf-8")
    _patch_exec(monkeypatch, FakeProcess(stderr=b"ERROR: No matching distribution found", returncode=1))
    result = await update_service.install_requirements(tmp_path)
    assert result.ok is False
    assert "再起動はしません" in result.summary
    assert "No matching distribution" in result.detail


@pytest.mark.parametrize("output", ["", "Already up to date."])
def test_no_changed_files_for_empty_output(output: str):
    assert update_service.changed_files_from(output) == []
