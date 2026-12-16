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
