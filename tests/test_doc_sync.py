"""ドキュメント（README.md・services/README.md）と実装のスキーマ情報が同期しているかを検証する。

`services/database.py` の `SCHEMA_VERSION` と実際の `CREATE TABLE` 定義数を正として、
README に書かれたスキーマバージョン・テーブル数がずれたらテストを落とす。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCHEMA_VERSION_PATTERN = re.compile(r"^SCHEMA_VERSION\s*=\s*(\d+)\s*$", re.MULTILINE)
CREATE_TABLE_PATTERN = re.compile(r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
SCHEMA_PAIR_PATTERN = re.compile(r"スキーマ v(\d+)・(\d+) テーブル")


def _database_source() -> str:
    return (ROOT / "services" / "database.py").read_text(encoding="utf-8")


def _schema_version() -> int:
    match = SCHEMA_VERSION_PATTERN.search(_database_source())
    assert match is not None, "services/database.py に SCHEMA_VERSION の定義がありません"
    return int(match.group(1))


def _table_names() -> set[str]:
    """`services/database.py` の CREATE TABLE 定義から一意なテーブル名を集める。

    `schema_version` は `SCHEMA_V1` に加えて `schema_version()` の防御的な CREATE TABLE でも
    作られるため、重複を除いた一意なテーブル数を実テーブル数として扱う。
    """
    return set(CREATE_TABLE_PATTERN.findall(_database_source()))


def _expected_counts() -> tuple[str, str]:
    return str(_schema_version()), str(len(_table_names()))


def test_schema_version_and_table_names_are_readable():
    assert _schema_version() >= 1
    tables = _table_names()
    assert "schema_version" in tables
    assert len(tables) >= 2


def test_readme_schema_version_and_table_count_match_database():
    version, count = _expected_counts()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    expected = f"SQLite（スキーマ v{version}・{count} テーブル）"
    assert expected in readme, f"README.md に {expected!r} の記載が必要です"


def test_services_readme_schema_version_and_table_count_match_database():
    version, count = _expected_counts()
    text = (ROOT / "services" / "README.md").read_text(encoding="utf-8")
    assert f"（**スキーマ v{version}**・{count} テーブル。" in text
    assert f"## テーブル対応（スキーマ v{version}・{count} テーブル）" in text
    assert f"接続の唯一の入口（スキーマ v{version}）" in text
    assert f"現在のスキーマバージョン（v{version}。" in text


def test_all_schema_table_count_mentions_are_current():
    expected = _expected_counts()
    for relative in (Path("README.md"), Path("services") / "README.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        pairs = SCHEMA_PAIR_PATTERN.findall(text)
        assert pairs, f"{relative} にスキーマバージョンとテーブル数の記載がありません"
        stale = [pair for pair in pairs if pair != expected]
        assert not stale, (
            f"{relative} に古いスキーマ表記があります: {stale}（現在: v{expected[0]}・{expected[1]} テーブル）"
        )


def test_spec_md_current_schema_claims_match_database():
    version, count = _expected_counts()
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    # 決定履歴は当時の記録なので対象外とし、現在の仕様を書く本文（第 12 章より前）だけを照合する。
    current = spec.split("## 12. 決定履歴", 1)[0]
    schema_constants = re.findall(r"`SCHEMA_VERSION = (\d+)`・(\d+) テーブル", current)
    assert schema_constants, "SPEC.md に SCHEMA_VERSION とテーブル数の現在値の記載がありません"
    assert all(pair == (version, count) for pair in schema_constants), (
        f"SPEC.md の SCHEMA_VERSION・テーブル数が services/database.py と一致しません: {schema_constants}"
    )
    all_tables = re.findall(r"全 (\d+) テーブル（`SCHEMA_VERSION = (\d+)`）", current)
    assert all_tables, "SPEC.md に全テーブル数と SCHEMA_VERSION の現在値の記載がありません"
    assert all((table_count, schema_version) == (count, version) for table_count, schema_version in all_tables), (
        f"SPEC.md の全テーブル数・SCHEMA_VERSION が services/database.py と一致しません: {all_tables}"
    )


def test_services_readme_table_list_matches_database_definitions():
    text = (ROOT / "services" / "README.md").read_text(encoding="utf-8")
    marker = "## テーブル対応"
    assert marker in text, "services/README.md にテーブル対応の節がありません"
    section = text.split(marker, 1)[1].split("\n---", 1)[0]
    documented = set(re.findall(r"^\| `([a-z_][a-z0-9_]*)` \|", section, re.MULTILINE))
    tables = _table_names()
    assert documented == tables, (
        "services/README.md のテーブル一覧が services/database.py と一致しません: "
        f"不足={sorted(tables - documented)} / 余分={sorted(documented - tables)}"
    )


def test_security_operations_and_rehearsal_log_are_present_and_linked():
    """第 11 章の棚卸しで追加したセキュリティ運用基準と実機リハーサル記録の入口が消えていないか。"""
    security = ROOT / "docs" / "SECURITY_OPERATIONS.md"
    rehearsal = ROOT / "deploy" / "REHEARSAL_LOG.md"
    assert security.exists(), "docs/SECURITY_OPERATIONS.md がありません"
    assert rehearsal.exists(), "deploy/REHEARSAL_LOG.md がありません"

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    deploy_readme = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    for text, name in ((readme, "README.md"), (spec, "SPEC.md")):
        assert "docs/SECURITY_OPERATIONS.md" in text, f"{name} から docs/SECURITY_OPERATIONS.md への参照がありません"
        assert "deploy/REHEARSAL_LOG.md" in text, f"{name} から deploy/REHEARSAL_LOG.md への参照がありません"
    assert "REHEARSAL_LOG.md" in deploy_readme
    assert "docs/SECURITY_OPERATIONS.md" in deploy_readme

    security_text = security.read_text(encoding="utf-8")
    for secret_name in ("DISCORD_TOKEN", "DISCORD_CLIENT_SECRET", "SESSION_SECRET", "JEV_API_KEY"):
        assert secret_name in security_text, f"SECURITY_OPERATIONS.md に {secret_name} の記載がありません"
    for heading in (
        "## 2. 脅威モデル",
        "## 3. 秘密情報の一覧と管理",
        "### 3.3 ローテーション手順",
        "## 4. インシデント対応",
    ):
        assert heading in security_text, f"SECURITY_OPERATIONS.md に {heading!r} がありません"

    rehearsal_text = rehearsal.read_text(encoding="utf-8")
    # 自動テストの成功を実機の実績として書かないルールと、未実施であることの明記が消えないようにする。
    assert "自動テスト" in rehearsal_text
    assert "未実施" in rehearsal_text
    assert "復旧所要時間" in rehearsal_text


def _mypy_target_dirs() -> list[str]:
    """`pyproject.toml` の `[tool.mypy] files` に定義された対象ディレクトリを返す。"""
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = pyproject.split("[tool.mypy]", 1)[1].split("\n[", 1)[0]
    match = re.search(r"^files\s*=\s*\[([^\]]+)\]", section, re.MULTILINE)
    assert match is not None, "pyproject.toml の [tool.mypy] に files が見つかりません"
    return re.findall(r'"([^"]+)"', match.group(1))


def _mypy_snippets(text: str) -> list[str]:
    """`mypy` を含む行（折り返された箇条書きの次行を含む）を返す。"""
    lines = text.splitlines()
    snippets: list[str] = []
    for idx, line in enumerate(lines):
        if "mypy" not in line.lower():
            continue
        snippet = line
        if idx + 1 < len(lines) and lines[idx + 1].startswith("  "):
            snippet = f"{line}\n{lines[idx + 1]}"
        snippets.append(snippet)
    return snippets


def test_mypy_target_docs_and_ci_comment_match_pyproject():
    """`pyproject.toml` の mypy 対象と README・SPEC・ci.yml の記述がずれないようにする。"""
    targets = _mypy_target_dirs()
    assert targets, "pyproject.toml の [tool.mypy] files が空です"

    expected_plain = "・".join(f"{t}/" for t in targets)
    expected_inline = "・".join(f"`{t}/`" for t in targets)
    stale_patterns = (
        re.compile(r"services/`?\s*(?:と|and)\s*`?web/", re.IGNORECASE),
        re.compile(r"services/`?\s*のみ"),
        re.compile(r"残るは.*cogs/", re.IGNORECASE),
        re.compile(r"次は\s*`?cogs/`?\s*へ広げ"),
    )

    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
    spec_current = (ROOT / "SPEC.md").read_text(encoding="utf-8").split("## 12. 決定履歴", 1)[0]

    ci_mypy_lines = _mypy_snippets(ci_text)
    readme_mypy_lines = _mypy_snippets(readme_text)
    spec_mypy_lines = _mypy_snippets(spec_current)

    assert any(expected_plain in s for s in ci_mypy_lines), f"ci.yml の mypy コメントに {expected_plain!r} がありません"
    assert any(expected_inline in s for s in readme_mypy_lines), (
        f"README.md の mypy 対象表記に {expected_inline!r} がありません"
    )
    assert any(f"mypy`（{expected_inline}" in s for s in spec_mypy_lines), (
        f"SPEC.md の mypy 対象表記に {expected_inline!r} がありません"
    )

    for name, snippets in (
        (".github/workflows/ci.yml", ci_mypy_lines),
        ("README.md", readme_mypy_lines),
        ("SPEC.md", spec_mypy_lines),
    ):
        for snippet in snippets:
            matched = [p.pattern for p in stale_patterns if p.search(snippet)]
            assert not matched, f"{name} の mypy 記述に古い対象表現が残っています ({matched}): {snippet!r}"
