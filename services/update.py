"""自己更新（`git pull` / `pip install` / `.env` の自動補完）の処理。オーナー専用 `/update` から使う。

- `git pull --ff-only` だけを使う（マージコミットや巻き戻しはしない）。
- 実行結果は「すでに最新 / 更新された / 失敗」の 3 つに分類し、失敗理由は日本語で案内する。
- `requirements*.txt` / `constraints.txt` が変わっていたら依存も入れ直す（足りないまま再起動して落ちるのを防ぐ）。
  `constraints.txt` があれば `pip install` に `-c constraints.txt` を付けてバージョンを固定する。
- `.env.example` に増えた項目だけを `.env` へ追記する（既存の値は変更・削除しない）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

GIT_TIMEOUT_SECONDS = 120.0
PIP_TIMEOUT_SECONDS = 600.0

# `.env` の自動補完で見るファイル名。
ENV_FILENAME = ".env"
ENV_EXAMPLE_FILENAME = ".env.example"

# `KEY=` / `export KEY=` のキー部分だけを見る（値の中身は解釈しない）。
# python-dotenv と同じく、英数字・`_`・`.`・`-` のキーと `'KEY'` のクォートを認める（既存キーの誤検知を防ぐ）。
# キーの原文（クォート込み）は書き戻しにも使う（キーの意味を変えないため）。
_ENV_ASSIGN_RE = re.compile(r"^(?P<key>'[^']*'|\"[^\"]*\"|[A-Za-z0-9_.-]+)\s*=")
_ENV_EXPORT_RE = re.compile(r"^export\s+")

# `/update` の同時実行で git pull / pip が競合しないよう、プロセス内で直列化する。
_UPDATE_LOCK = asyncio.Lock()

REQUIREMENTS_FILES = ("requirements.txt", "requirements-dev.txt")
# バージョン固定の constraints ファイル（任意。あれば pip install に `-c` で渡す）。
CONSTRAINTS_FILE = "constraints.txt"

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
        return any(Path(name).name in (*REQUIREMENTS_FILES, CONSTRAINTS_FILE) for name in self.changed_files)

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
    """`site-packages` へ依存を入れ直す（`requirements*.txt` があるものだけ）。

    `constraints.txt` があれば `-c constraints.txt` を付けてバージョンを固定する。
    """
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
    if (directory / CONSTRAINTS_FILE).exists():
        arguments += ["-c", CONSTRAINTS_FILE]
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


@dataclass(slots=True)
class EnvSyncResult:
    """`.env` の自動補完の結果（値は持たない。画面・ログに出してよいのはキー名だけ）。"""

    ok: bool
    added_keys: list[str] = field(default_factory=list)
    summary: str = ""
    detail: str = ""
    # `.env` / `.env.example` が無くて補完できなかった（案内だけを返す）。
    skipped: bool = False
    # `.env.example` の値が正しく閉じていない等で追加できなかったキー（キー名だけ）。
    malformed_keys: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added_keys)


@dataclass(slots=True)
class _EnvEntry:
    """`.env.example` の 1 項目（キー・既定値・説明コメント・複数行クォートの続き）。"""

    key: str
    key_token: str
    value: str
    comments: tuple[str, ...] = ()
    # 直前の項目との間に空行があるか（追記時に `.env.example` のグループ分けを保つ）。
    new_block: bool = False
    # 複数行クォートの 2 行目以降（そのまま写す）。
    extra_lines: list[str] = field(default_factory=list)
    # クォートが正しく閉じているか。閉じていない項目は `.env` へ写さない。
    closed: bool = True
    # `os.environ` に置ける名前・値か。置けない項目は `.env` へ写さない（起動を落とさない）。
    exportable: bool = True


def _quote_end(text: str, quote: str) -> int | None:
    """`text` の中で最初のエスケープされていないクォートの位置（なければ `None`）。"""
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == quote:
            return index
    return None


def _binding_closed(text: str, quote: str) -> bool:
    """クォートがこの行で正しく閉じているか（閉じた後は空白かコメントだけ）。"""
    end = _quote_end(text, quote)
    if end is None:
        return False
    rest = text[end + 1 :].strip()
    return not rest or rest.startswith("#")


def _logical_key(token: str) -> str:
    """キーの原文から比較用のキー名を作る（python-dotenv と同じく `'KEY'` のクォートは外す）。"""
    if len(token) >= 2 and token.startswith("'") and token.endswith("'"):
        return token[1:-1]
    return token


def _valid_env_name(name: str, value: str) -> bool:
    """dotenv が読めても `os.environ` に置けず起動を落とす名前・値を弾く。"""
    return bool(name) and "=" not in name and "\x00" not in name and "\x00" not in value


def _parse_env_entries(text: str) -> list[_EnvEntry]:
    """`.env` 形式のテキストから `KEY=VALUE` の一覧を順番どおりに取り出す（値は解釈しない）。

    - 空行・`#` コメント・`export KEY=...`・`KEY = value`・`'KEY'=value`（python-dotenv と同じ）を扱う。
    - 値の中の `=` / `#` / クォート / スペース・タブはそのまま保持する（追記時に原文を写す）。
    - 複数行にまたがるクォート値の続きを、誤ってキーとして拾わない（続きは `extra_lines` に保持）。
    - クォートの後に別の代入が続くなど正しく閉じていない項目は `closed=False` にし、追記の対象から外す。
    - キーの直前に続くコメント行は、そのキーの説明として覚えておく（追記時に一緒に写す）。
    """
    entries: list[_EnvEntry] = []
    comments: list[str] = []
    open_quote: str | None = None
    pending_blank = False
    current: _EnvEntry | None = None
    if text.startswith("\ufeff"):
        # BOM 付きでも先頭のキーを取りこぼさない（判定だけに使い、書き戻しには使わない）。
        text = text[1:]
    for raw_line in text.splitlines():
        # 右側の空白・タブは値の一部になり得るため落とさない（改行コードだけ外す）。
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        stripped = line.strip()
        if open_quote is not None:
            # 複数行クォートの続き。正しく閉じたら通常の行に戻る。
            if current is not None:
                current.extra_lines.append(line)
                end = _quote_end(stripped, open_quote)
                # NUL は値の部分だけで見る（閉じクォートの後のコメントは dotenv が捨てる）。
                value_part = stripped[:end] if end is not None else line
                if "\x00" in value_part:
                    current.exportable = False
                if end is not None and _binding_closed(stripped, open_quote):
                    current.closed = True
                    open_quote = None
                elif end is not None:
                    # クォートの後に別の代入が続くなど、正しく閉じていない。
                    current.closed = False
                    open_quote = None
            else:
                open_quote = None
            continue
        if not stripped:
            comments = []
            pending_blank = True
            continue
        if stripped.startswith("#"):
            comments.append(stripped)
            continue
        body = _ENV_EXPORT_RE.sub("", line.lstrip(), count=1)
        match = _ENV_ASSIGN_RE.match(body)
        if match is None:
            comments = []
            continue
        token = match.group("key")
        raw_value = body[match.end() :]
        if _logical_key(token) == "":
            # python-dotenv は `''=...` の行を丸ごと無効として読み飛ばす（続きの行は別の設定）。
            # 黙って捨てず、キー名 `''` として「追加できなかった項目」に残す。
            entries.append(
                _EnvEntry(
                    key="''",
                    key_token=token,
                    value=raw_value,
                    comments=tuple(comments),
                    new_block=pending_blank and bool(entries),
                    closed=False,
                    exportable=False,
                )
            )
            comments = []
            pending_blank = False
            continue
        value = raw_value.strip()
        entry = _EnvEntry(
            key=_logical_key(token),
            key_token=token,
            value=raw_value,
            comments=tuple(comments),
            new_block=pending_blank and bool(entries),
        )
        entries.append(entry)
        current = entry
        comments = []
        pending_blank = False
        # `'BAD=KEY'=value` のような、os.environ に置けない名前は追記しない（起動を落とさない）。
        # クォートの追跡は続ける（続きの行を別の設定として拾わない）。
        entry.exportable = _valid_env_name(entry.key, raw_value)
        if value[:1] in {'"', "'"}:
            quote = value[0]
            if _binding_closed(value[1:], quote):
                continue
            if _quote_end(value[1:], quote) is None:
                # 次の行以降に続く（閉じるまで値の一部）。
                open_quote = quote
            entry.closed = False
    return entries


def _missing_entries(example_text: str, env_text: str) -> tuple[list[tuple[_EnvEntry, bool]], list[str]]:
    """`.env` に無い項目を（項目, 直前に空行を入れるか）で返し、追加できなかったキーを別に返す。"""
    existing = {entry.key for entry in _parse_env_entries(env_text)}
    additions: list[tuple[_EnvEntry, bool]] = []
    seen: set[str] = set()
    malformed: list[str] = []
    pending_break = False
    for entry in _parse_env_entries(example_text):
        if not entry.closed or not entry.exportable:
            if entry.key not in existing:
                malformed.append(entry.key)
            continue
        if entry.key in existing or entry.key in seen:
            # 既にある項目が持っていたグループの区切りは、次の追記項目へ引き継ぐ。
            pending_break = pending_break or entry.new_block
            continue
        seen.add(entry.key)
        additions.append((entry, pending_break or entry.new_block))
        pending_break = False
    added = {entry.key for entry, _ in additions}
    # 同じキーの有効な宣言を追加したなら「追加できなかった」とは言わない（順序はテンプレート順）。
    return additions, [key for key in dict.fromkeys(malformed) if key not in added]


def _env_with_additions(env_text: str, additions: list[tuple[_EnvEntry, bool]], newline: str) -> str:
    """既存の `.env` の末尾に、不足していた項目を（例のグループ分けを保って）追記した内容を作る。"""
    blocks: list[str] = []
    for entry, break_before in additions:
        if blocks and break_before:
            blocks.append("")
        # キーは原文（`'KEY'` 等のクォート込み）のまま、値も原文のまま写す。
        lines = [*entry.comments, f"{entry.key_token}={entry.value}", *entry.extra_lines]
        blocks.append(newline.join(lines))
    prefix = env_text
    if prefix and not prefix.endswith("\n"):
        prefix += newline
    if prefix:
        # 既存の設定との間に空行を 1 行入れる。
        prefix += newline
    return prefix + newline.join(blocks) + newline


def _env_target(env_path: Path) -> Path:
    """`.env` がシンボリックリンクなら実体を返す（リンクを壊さず、読む先と書く先を揃える）。"""
    return Path(os.path.realpath(env_path)) if env_path.is_symlink() else env_path


def _read_env_bytes(path: Path) -> bytes:
    """`.env` の現在の中身を読む（書き込み直前の変更検知にも使う）。"""
    return path.read_bytes()


def _malformed_detail(keys: list[str]) -> str:
    if not keys:
        return ""
    return (
        "自動追加できなかった項目（`.env.example` の値のクォートが閉じていない、"
        "または環境変数名に使えない文字がある）: " + ", ".join(keys)
    )


class _EnvTargetChanged(Exception):
    """書き込み直前に `.env` のリンク先や中身が変わった（最新の状態からやり直す）。"""


class _EnvReadError(Exception):
    """置換直前の確認で `.env` を読めなかった（やり直したうえで、読み取りエラーとして報告する）。"""

    def __init__(self, error: OSError) -> None:
        super().__init__(str(error))
        self.error = error


def _replace_file_atomically(
    path: Path,
    content: str,
    *,
    link: Path | None = None,
    expected: bytes | None = None,
) -> None:
    """同じディレクトリに一時ファイルを作り、`0o600` にしてから `os.replace()` で差し替える。

    途中で失敗しても元のファイルは壊れず、書きかけの内容が残らない。`link` を渡すと、
    書き込み（fsync）の直後・置換の直前にリンク先がまだ `path` を指しているかを、
    `expected` を渡すとその時点で中身がまだ同じかを確かめ、変わっていれば置換せず
    `_EnvTargetChanged` でやり直させる。
    """
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            if link is not None and _env_target(link) != path:
                raise _EnvTargetChanged
            if expected is not None and _read_env_bytes(path) != expected:
                raise _EnvTargetChanged
        except OSError as error:
            # 置換の直前に対象が消えた・読めなくなったのもやり直す（原因は呼び出し側で区別する）。
            raise _EnvReadError(error) from error
        os.replace(temporary, path)
    finally:
        # 失敗時（と置換前）に一時ファイルを残さない。成功時はすでに消えている。
        with suppress(OSError):
            os.unlink(temporary)


def sync_env_from_example(
    repo: Path | None = None,
    *,
    example_name: str = ENV_EXAMPLE_FILENAME,
    env_name: str = ENV_FILENAME,
) -> EnvSyncResult:
    """`.env.example` にあって `.env` に無いキーだけを、既定値と説明コメントごと追記する。

    - `.env` に既にあるキー（`KEY=` の空値で明示されている場合も含む）の値・行には一切触れない。
    - `.env.example` から消えたキーも `.env` からは削除しない。
    - 差分が無ければ `.env` を書き換えない（更新時刻も変えない）。
    - `.env` が無いときは、環境変数だけで動いている可能性があるため勝手に作らずスキップする
      （`skipped=True` の案内を返す）。
    - `.env` を読んだ後にほかの書き手が保存していたら、その編集を上書きしないよう読み直してやり直す。
    - 値は結果に含めない（追加したキー名だけを返す）。
    """
    directory = Path(repo) if repo is not None else repo_root()
    example_path = directory / example_name
    env_path = directory / env_name
    if not example_path.is_file():
        return EnvSyncResult(ok=True, summary=f"`{example_name}` が無いためスキップしました", skipped=True)
    if not env_path.is_file():
        return EnvSyncResult(
            ok=True,
            summary=f"`{env_name}` が無いためスキップしました（`cp {example_name} {env_name}` で作成できます）",
            skipped=True,
        )

    read_error: OSError | None = None
    for _attempt in range(2):
        try:
            # `.env` のリンク先は毎回解決し直す（読む先と書く先を揃える）。
            target = _env_target(env_path)
            # 改行コード（CRLF）を変換しないよう、バイトで読んでから UTF-8 で復号する。
            example_text = example_path.read_bytes().decode("utf-8")
            env_bytes = _read_env_bytes(target)
            env_text = env_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as error:
            return EnvSyncResult(ok=False, summary=f"`{env_name}` を読み込めませんでした", detail=str(error))

        additions, malformed = _missing_entries(example_text, env_text)
        detail = _malformed_detail(malformed)
        if not additions:
            if malformed:
                summary = f"追加する項目はありません（追加できない形式の {len(malformed)} 項目は追加していません）"
            else:
                summary = "追加する項目はありません（既存の設定はそのままです）"
            return EnvSyncResult(ok=True, summary=summary, detail=detail, malformed_keys=malformed)

        # CRLF の `.env` に LF を混ぜない。
        newline = "\r\n" if "\r\n" in env_text else "\n"
        content = _env_with_additions(env_text, additions, newline)
        try:
            # 読んだ後にリンク先や中身が変わっていたら、最新の状態から作り直す。
            if _env_target(env_path) != target or _read_env_bytes(target) != env_bytes:
                continue
        except OSError as error:
            read_error = error
            continue
        try:
            # 置換の直前にも、リンク先（通常ファイルがシンボリックリンクに変わる場合も含む）と
            # 中身が変わっていないかを確かめる。
            _replace_file_atomically(target, content, link=env_path, expected=env_bytes)
        except _EnvTargetChanged:
            continue
        except _EnvReadError as failure:
            read_error = failure.error
            continue
        except OSError as error:
            return EnvSyncResult(ok=False, summary=f"`{env_name}` に書き込めませんでした", detail=str(error))

        keys = [entry.key for entry, _ in additions]
        logger.info("`.env` に不足していた項目を追加しました（値は出力しません）: %s", ", ".join(keys))
        return EnvSyncResult(
            ok=True,
            added_keys=keys,
            summary=f"{len(keys)} 件の項目を追加しました（既存の値は変更していません）",
            detail=detail,
            malformed_keys=malformed,
        )

    if read_error is not None:
        return EnvSyncResult(ok=False, summary=f"`{env_name}` を読み込めませんでした", detail=str(read_error))
    return EnvSyncResult(
        ok=False,
        summary="`.env` がほかの操作で書き換わったため、自動補完を見送りました（次回の起動か /update で再試行します）",
    )
