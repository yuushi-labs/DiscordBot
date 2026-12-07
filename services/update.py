"""自己更新（`git pull` / `pip install`）の処理。オーナー専用 `/update` から使う。

- `git pull --ff-only` だけを使う（マージコミットや巻き戻しはしない）。
- 実行結果は「すでに最新 / 更新された / 失敗」の 3 つに分類し、失敗理由は日本語で案内する。
- `requirements*.txt` が変わっていたら依存も入れ直す（足りないまま再起動して落ちるのを防ぐ）。
"""

from __future__ import annotations

import asyncio
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

GIT_TIMEOUT_SECONDS = 120.0
PIP_TIMEOUT_SECONDS = 600.0

REQUIREMENTS_FILES = ("requirements.txt", "requirements-dev.txt")

# `git pull` の diffstat（例: ` cogs/owner.py | 10 +++++++---`）からファイル名を拾う。
_DIFFSTAT_RE = re.compile(r"^\s+(\S.*?)\s+\|\s+\d+\s*[+-]*\s*$")
_COMMIT_RANGE_RE = re.compile(r"^Updating ([0-9a-f]+)\.\.([0-9a-f]+)", re.MULTILINE)


def repo_root() -> Path:
    """このリポジトリのルート（`services/` の 1 つ上）。"""
    return Path(__file__).resolve().parents[1]


@dataclass(slots=True)
class PullResult:
    """`git pull` の結果（Embed 表示に必要な情報だけを持つ）。"""

    ok: bool
    already_latest: bool
    summary: str
    detail: str = ""
    changed_files: list[str] = field(default_factory=list)

    @property
    def updated(self) -> bool:
        return self.ok and not self.already_latest

    @property
    def requirements_changed(self) -> bool:
        return any(Path(name).name in REQUIREMENTS_FILES for name in self.changed_files)

    @property
    def commit_range(self) -> str:
        """`旧ハッシュ..新ハッシュ`（分からなければ空）。"""
        match = _COMMIT_RANGE_RE.search(self.detail)
        return f"{match.group(1)}..{match.group(2)}" if match else ""


def is_already_latest(output: str) -> bool:
    """`git pull` の出力が「すでに最新」かどうか。"""
    lowered = (output or "").lower()
    return "already up to date" in lowered or "already up-to-date" in lowered


def changed_files_from(output: str) -> list[str]:
    """diffstat から変更されたファイル名を取り出す（重複なし・順序維持）。"""
    files: list[str] = []
    for line in (output or "").splitlines():
        match = _DIFFSTAT_RE.match(line)
        if not match:
            continue
        name = match.group(1).strip().strip('"')
        if name and name not in files and not name.endswith("|"):
            files.append(name)
    return files


def failure_hint(output: str) -> str:
    """`git pull` の失敗出力を、そのまま実行できる日本語の案内にする。"""
    lowered = (output or "").lower()
    if "your local changes" in lowered or "please commit your changes or stash them" in lowered:
        return "ローカルに未コミットの変更があります。`git stash` か `git commit` してから実行してください。"
    if "conflict" in lowered or "automatic merge failed" in lowered:
        return "コンフリクトしています。ラズパイ側で `git status` / `git pull` を手で解決してください。"
    if "not a git repository" in lowered:
        return "Git リポジトリが見つかりません（`git clone` したフォルダで起動しているか確認してください）。"
    if "could not read username" in lowered or "authentication failed" in lowered or "permission denied" in lowered:
        return "GitHub の認証に失敗しました。ラズパイ側の認証情報を確認してください。"
    if "could not resolve host" in lowered or "network" in lowered or "timed out" in lowered:
        return "ネットワークに接続できませんでした。回線を確認して再試行してください。"
    if "no tracking information" in lowered or "no upstream" in lowered:
        return "追跡ブランチがありません。`git branch --set-upstream-to=origin/main` を実行してください。"
    if "diverging" in lowered or "not possible to fast-forward" in lowered:
        return "ローカルとリモートが分かれています（fast-forward できません）。手でマージしてください。"
    return "`git pull` に失敗しました。下の出力を確認してください。"


def _tail(text: str, *, limit: int = 1200) -> str:
    value = (text or "").strip()
    return value if len(value) <= limit else "…" + value[-limit:]


async def git_pull(repo: Path | None = None, *, timeout: float = GIT_TIMEOUT_SECONDS) -> PullResult:
    """`git pull --ff-only` を実行して結果を分類する（例外は投げず結果に含める）。"""
    directory = Path(repo) if repo is not None else repo_root()
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            "pull",
            "--ff-only",
            cwd=str(directory),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, NotADirectoryError, PermissionError) as error:
        return PullResult(ok=False, already_latest=False, summary="git を実行できません", detail=str(error))
    try:
        raw_out, raw_err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        return PullResult(
            ok=False,
            already_latest=False,
            summary="git pull がタイムアウトしました",
            detail=f"{timeout:.0f} 秒以内に終わりませんでした。",
        )

    output = (raw_out or b"").decode("utf-8", "replace") + (raw_err or b"").decode("utf-8", "replace")
    if process.returncode != 0:
        return PullResult(
            ok=False,
            already_latest=False,
            summary=failure_hint(output),
            detail=_tail(output),
        )
    if is_already_latest(output):
        return PullResult(ok=True, already_latest=True, summary="すでに最新です", detail=_tail(output))
    files = changed_files_from(output)
    summary = "最新のコードに更新しました"
    if files:
        summary += f"（{len(files)} ファイル）"
    return PullResult(ok=True, already_latest=False, summary=summary, detail=_tail(output), changed_files=files)


@dataclass(slots=True)
class InstallResult:
    ok: bool
    summary: str
    detail: str = ""


async def install_requirements(
    repo: Path | None = None,
    *,
    files: tuple[str, ...] = REQUIREMENTS_FILES,
    timeout: float = PIP_TIMEOUT_SECONDS,
) -> InstallResult:
    """`site-packages` へ依存を入れ直す（`requirements*.txt` があるものだけ）。"""
    directory = Path(repo) if repo is not None else repo_root()
    targets = [name for name in files if (directory / name).exists()]
    if not targets:
        return InstallResult(ok=True, summary="依存ファイルが無いためスキップしました")
    arguments = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    for name in targets:
        arguments += ["-r", name]
    try:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            cwd=str(directory),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, NotADirectoryError, PermissionError) as error:
        return InstallResult(ok=False, summary="pip を実行できません", detail=str(error))
    try:
        raw_out, raw_err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        # 残した pip が後から書き込まないよう、プロセスを終了させる。
        process.kill()
        return InstallResult(
            ok=False, summary="pip install がタイムアウトしました", detail=f"{timeout:.0f} 秒以内に終わりませんでした。"
        )
    output = (raw_out or b"").decode("utf-8", "replace") + (raw_err or b"").decode("utf-8", "replace")
    if process.returncode != 0:
        return InstallResult(
            ok=False,
            summary="依存パッケージのインストールに失敗しました（再起動はしません）",
            detail=_tail(output),
        )
    return InstallResult(ok=True, summary="依存パッケージを更新しました", detail=_tail(output))
