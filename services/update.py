"""自己更新（`git pull` / `pip install`）の処理。オーナー専用 `/update` から使う。

- `git pull --ff-only` だけを使う（マージコミットや巻き戻しはしない）。
- 実行結果は「すでに最新 / 更新された / 失敗」の 3 つに分類し、失敗理由は日本語で案内する。
- `requirements*.txt` が変わっていたら依存も入れ直す（足りないまま再起動して落ちるのを防ぐ）。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

GIT_TIMEOUT_SECONDS = 120.0
PIP_TIMEOUT_SECONDS = 600.0

# `/update` の同時実行で git pull / pip が競合しないよう、プロセス内で直列化する。
_UPDATE_LOCK = asyncio.Lock()

REQUIREMENTS_FILES = ("requirements.txt", "requirements-dev.txt")

# `git` の出力をロケールに依存させない（日本語環境でも「already up to date」を判定できる）。
_GIT_ENV = {"LC_ALL": "C", "LANG": "C"}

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


async def _git_output(directory: Path, *args: str, timeout: float = 30.0) -> tuple[int, str]:
    """git を 1 回実行し、(終了コード, 出力) を返す。タイムアウト時は kill 後に wait する。"""
    env = {**os.environ, **_GIT_ENV}
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=str(directory),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, NotADirectoryError, PermissionError) as error:
        return 127, str(error)
    try:
        raw_out, raw_err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        # kill した子プロセスを回収する（ゾンビを残さない）。
        with suppress(Exception):
            await process.wait()
        return 124, f"{timeout:.0f} 秒以内に終わりませんでした。"
    output = (raw_out or b"").decode("utf-8", "replace") + (raw_err or b"").decode("utf-8", "replace")
    return int(process.returncode or 0), output


async def git_pull(repo: Path | None = None, *, timeout: float = GIT_TIMEOUT_SECONDS) -> PullResult:
    """`git pull --ff-only` を実行して結果を分類する（例外は投げず結果に含める）。

    変更ファイルは diffstat の文字列解析ではなく `git diff --name-only` で取得する
    （省略形の行を取りこぼして pip を飛ばさない）。「すでに最新」はロケールに
    依存しないよう HEAD のハッシュ比較で判定する。
    """
    directory = Path(repo) if repo is not None else repo_root()
    async with _UPDATE_LOCK:
        before_code, before = await _git_output(directory, "rev-parse", "HEAD", timeout=30.0)
        before_hash = before.splitlines()[-1].strip() if before_code == 0 and before else ""
        env = {**os.environ, **_GIT_ENV}
        try:
            process = await asyncio.create_subprocess_exec(
                "git",
                "pull",
                "--ff-only",
                cwd=str(directory),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (FileNotFoundError, NotADirectoryError, PermissionError) as error:
            return PullResult(ok=False, already_latest=False, summary="git を実行できません", detail=str(error))
        try:
            raw_out, raw_err = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            process.kill()
            with suppress(Exception):
                await process.wait()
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

        after_code, after = await _git_output(directory, "rev-parse", "HEAD", timeout=30.0)
        after_hash = after.splitlines()[-1].strip() if after_code == 0 and after else ""
        if before_hash and after_hash and before_hash == after_hash:
            return PullResult(ok=True, already_latest=True, summary="すでに最新です", detail=_tail(output))
        if not before_hash and not after_hash and is_already_latest(output):
            return PullResult(ok=True, already_latest=True, summary="すでに最新です", detail=_tail(output))

        files: list[str] = []
        if before_hash and after_hash:
            code, names = await _git_output(
                directory, "diff", "--name-only", f"{before_hash}..{after_hash}", timeout=30.0
            )
            if code == 0:
                files = [line.strip() for line in names.splitlines() if line.strip()]
        if not files:
            files = changed_files_from(output)
        summary = "最新のコードに更新しました"
        if files:
            summary += f"（{len(files)} ファイル）"
        detail = (
            f"Updating {before_hash}..{after_hash}\n{_tail(output)}" if before_hash and after_hash else _tail(output)
        )
        return PullResult(ok=True, already_latest=False, summary=summary, detail=detail, changed_files=files)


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
    async with _UPDATE_LOCK:
        return await _install_requirements(repo, files=files, timeout=timeout)


async def _install_requirements(
    repo: Path | None = None,
    *,
    files: tuple[str, ...] = REQUIREMENTS_FILES,
    timeout: float = PIP_TIMEOUT_SECONDS,
) -> InstallResult:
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
        # 残した pip が後から書き込まないよう、プロセスを終了させて回収する。
        process.kill()
        with suppress(Exception):
            await process.wait()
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
