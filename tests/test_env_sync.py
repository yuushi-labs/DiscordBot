"""`.env.example` → `.env` の自動補完（`services/update.sync_env_from_example`）のテスト。"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest
from dotenv import dotenv_values

import main as main_module
from services import update as update_module
from services.update import EnvSyncResult, _parse_env_entries, sync_env_from_example

REPOSITORY_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _example(tmp_path: Path, text: str) -> Path:
    return _write(tmp_path / ".env.example", text)


def _env(tmp_path: Path, text: str) -> Path:
    return _write(tmp_path / ".env", text)


# ----------------------------------------------------------- 追加と既存値の保護
def test_adds_only_missing_keys_and_keeps_existing_values(tmp_path: Path):
    _env(
        tmp_path,
        "DISCORD_TOKEN=super-secret-token\nDB_PATH=custom/path.db\n",
    )
    _example(
        tmp_path,
        "# Bot のトークン\n"
        "DISCORD_TOKEN=\n"
        "# SQLite の保存先\n"
        "DB_PATH=data/discordbot.db\n"
        "# 新しい機能の有効化\n"
        "# 2 行目の説明\n"
        "NEW_FEATURE_KEY=on\n",
    )

    result = sync_env_from_example(tmp_path)

    assert result.ok is True
    assert result.added_keys == ["NEW_FEATURE_KEY"]
    assert result.changed is True
    assert (tmp_path / ".env").read_text(encoding="utf-8") == (
        "DISCORD_TOKEN=super-secret-token\n"
        "DB_PATH=custom/path.db\n"
        "\n"
        "# 新しい機能の有効化\n"
        "# 2 行目の説明\n"
        "NEW_FEATURE_KEY=on\n"
    )


def test_example_blank_line_groups_are_preserved(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "# グループ 1\nA=1\nB=2\n\n# グループ 2\nC=3\n")

    sync_env_from_example(tmp_path)

    assert (tmp_path / ".env").read_text(encoding="utf-8") == (
        "DISCORD_TOKEN=x\n\n# グループ 1\nA=1\nB=2\n\n# グループ 2\nC=3\n"
    )


def test_empty_existing_key_counts_as_present(tmp_path: Path):
    original = "DISCORD_TOKEN=\nJEV_API_KEY=\n"
    _env(tmp_path, original)
    _example(tmp_path, "DISCORD_TOKEN=example\nJEV_API_KEY=abc123\n")

    result = sync_env_from_example(tmp_path)

    assert result.ok is True
    assert result.added_keys == []
    assert (tmp_path / ".env").read_text(encoding="utf-8") == original


def test_removed_keys_are_not_deleted(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\nOLD_KEY=keep-me\n")
    _example(tmp_path, "DISCORD_TOKEN=\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == []
    assert "OLD_KEY=keep-me" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_no_difference_does_not_touch_file(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\nNEW_KEY=1\n")
    _example(tmp_path, "DISCORD_TOKEN=\nNEW_KEY=2\n")
    path = tmp_path / ".env"
    before_stat = os.stat(path)
    before = path.read_bytes()

    result = sync_env_from_example(tmp_path)

    assert result.ok is True
    assert result.added_keys == []
    assert path.read_bytes() == before
    assert os.stat(path).st_mtime_ns == before_stat.st_mtime_ns
    assert not [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]


def test_sync_is_idempotent(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "DISCORD_TOKEN=\nNEW_KEY=on\n")

    first = sync_env_from_example(tmp_path)
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    second = sync_env_from_example(tmp_path)

    assert first.added_keys == ["NEW_KEY"]
    assert second.added_keys == []
    assert (tmp_path / ".env").read_text(encoding="utf-8") == content


# --------------------------------------------------------------- `.env` のパース
def test_values_with_equals_hash_quotes_and_spaces_are_preserved(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(
        tmp_path,
        'EQ_VALUE=a=b=c\nHASH_VALUE=abc#def\nQUOTED="a = b # c"\nSPACED="  padded value  "\nEMPTY=\n',
    )

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["EQ_VALUE", "HASH_VALUE", "QUOTED", "SPACED", "EMPTY"]
    lines = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
    assert "EQ_VALUE=a=b=c" in lines
    assert "HASH_VALUE=abc#def" in lines
    assert 'QUOTED="a = b # c"' in lines
    assert 'SPACED="  padded value  "' in lines


def test_present_keys_with_equals_in_value_are_not_duplicated(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\nEQ_VALUE=a=b=c\nHASH_VALUE=abc#def\n")
    _example(tmp_path, "EQ_VALUE=default\nHASH_VALUE=default\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == []


def test_keys_with_dots_and_hyphens_are_recognised(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\nMY-KEY=1\nMY.KEY=2\nA1=3\n")
    _example(tmp_path, "MY-KEY=other\nMY.KEY=other\nA1=other\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == []


def test_export_and_spaced_assignment_are_recognised(tmp_path: Path):
    _env(tmp_path, "export EXPORTED=1\nSPACED_KEY = value\n")
    _example(tmp_path, "export EXPORTED=2\nSPACED_KEY = other\nNEW_EXPORTED=3\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["NEW_EXPORTED"]
    added = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()[-1]
    assert added == "NEW_EXPORTED=3"  # `export` は付け直さない


def test_example_with_bom_keeps_first_key_detectable(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "\ufeffNEW_KEY=on\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["NEW_KEY"]


def test_comment_lines_are_not_keys(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "# FAKE=1\n# COMMENTED=2\nREAL=3\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["REAL"]


def test_multiline_quoted_value_continuation_is_not_a_key(tmp_path: Path):
    _env(tmp_path, 'DISCORD_TOKEN=x\nMULTI="first\nFAKE_KEY=99"\n')
    _example(tmp_path, 'MULTI="default"\nFAKE_KEY=1\n')

    result = sync_env_from_example(tmp_path)

    # `.env` の複数行クォートの中身（FAKE_KEY=99）をキーと誤認しない。
    assert result.added_keys == ["FAKE_KEY"]


def test_duplicate_keys_in_example_are_added_once(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "DUP=first\nDUP=second\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["DUP"]
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert content.count("DUP=") == 1


def test_single_quoted_keys_are_recognised(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n'WEB_PORT'=9000\n")
    _example(tmp_path, "WEB_PORT=8080\n")

    result = sync_env_from_example(tmp_path)

    # python-dotenv と同じく `'KEY'=...` はそのキーの設定として扱う（重複追記しない）。
    assert result.added_keys == []


def test_escaped_single_quote_in_multiline_value(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\nMULTI='line one \\' quoted\nFAKE_KEY=99'\n")
    _example(tmp_path, "MULTI='x'\nFAKE_KEY=1\n")

    result = sync_env_from_example(tmp_path)

    # `\'` はクォートを閉じない（複数行の続きをキーと誤認しない）。
    assert result.added_keys == ["FAKE_KEY"]


def test_multiline_default_is_copied_intact(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, 'MULTI="line1\nline2"\nAFTER=1\n')

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["MULTI", "AFTER"]
    values = dotenv_values(tmp_path / ".env")
    assert values["MULTI"] == "line1\nline2"
    assert values["AFTER"] == "1"


def test_unterminated_example_value_is_not_written(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, 'BROKEN="abc\nNEXT=1\n')

    result = sync_env_from_example(tmp_path)

    assert result.ok is True
    assert result.added_keys == []
    assert result.malformed_keys == ["BROKEN"]
    assert "追加できない形式" in result.summary
    assert "BROKEN" in result.detail
    assert "BROKEN" not in (tmp_path / ".env").read_text(encoding="utf-8")


def test_malformed_template_does_not_override_existing_setting(tmp_path: Path):
    _env(tmp_path, "WEB_PORT=9000\n")
    _example(tmp_path, 'BROKEN="abc\nWEB_PORT="8080"\n')

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == []
    assert result.malformed_keys == ["BROKEN"]
    assert "BROKEN" not in (tmp_path / ".env").read_text(encoding="utf-8")
    # 壊れた複数行の続きにある代入を、既存の設定の上書きに使わない。
    assert dotenv_values(tmp_path / ".env")["WEB_PORT"] == "9000"


def test_quoted_key_token_is_written_as_is(tmp_path: Path):
    _env(tmp_path, "WEB_PORT=9000\n")
    _example(tmp_path, "'WEB_PORT '=8080\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["WEB_PORT "]
    values = dotenv_values(tmp_path / ".env")
    assert values["WEB_PORT"] == "9000"  # 既存の設定は変わらない
    assert values["WEB_PORT "] == "8080"  # 例と同じキーとして読める


def test_multiline_whitespace_is_preserved(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, 'MULTI="a \t\nb\t\nc"\nAFTER=1\n')

    sync_env_from_example(tmp_path)

    assert dotenv_values(tmp_path / ".env")["MULTI"] == dotenv_values(tmp_path / ".env.example")["MULTI"]


def test_symlink_retargeted_during_sync_keeps_old_file(tmp_path: Path, monkeypatch):
    first = _write(tmp_path / "first.env", "DISCORD_TOKEN=x\n")
    second = _write(tmp_path / "second.env", "DISCORD_TOKEN=y\n")
    (tmp_path / ".env").symlink_to(first)
    _example(tmp_path, "NEW_KEY=on\n")
    calls = {"count": 0}

    def racing_target(path: Path) -> Path:
        calls["count"] += 1
        # 最初の解決の後で、デプロイが `.env` のリンク先を切り替えたことにする。
        return second if calls["count"] >= 2 else first

    monkeypatch.setattr(update_module, "_env_target", racing_target)

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["NEW_KEY"]
    assert first.read_text(encoding="utf-8") == "DISCORD_TOKEN=x\n"  # 古い実体は変わらない
    assert "NEW_KEY=on" in second.read_text(encoding="utf-8")


def test_group_boundary_survives_present_first_key(tmp_path: Path):
    _env(tmp_path, "C=3\n")  # 2 つ目のグループの先頭だけ既にある
    _example(tmp_path, "A=1\nB=2\n\nC=3\nD=4\n")

    sync_env_from_example(tmp_path)

    assert (tmp_path / ".env").read_text(encoding="utf-8") == "C=3\n\nA=1\nB=2\n\nD=4\n"


def test_repository_env_example_keys_match_dotenv():
    detected = {entry.key for entry in _parse_env_entries(REPOSITORY_EXAMPLE.read_text(encoding="utf-8"))}

    # 実際のローダー（python-dotenv）が読むキーと完全に一致する（取りこぼしも重複もしない）。
    assert detected == set(dotenv_values(REPOSITORY_EXAMPLE).keys())


def test_repository_example_copies_no_oauth_callback(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    (tmp_path / ".env.example").write_bytes(REPOSITORY_EXAMPLE.read_bytes())

    result = sync_env_from_example(tmp_path)

    assert "DISCORD_REDIRECT_URI" in result.added_keys
    # 例の既定値がそのまま入って OAuth2 / ダッシュボード URL の判定を変えないこと。
    assert dotenv_values(tmp_path / ".env")["DISCORD_REDIRECT_URI"] == ""


# ------------------------------------------------------------- 安全なファイル操作
def test_written_file_has_0600_permission(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "DISCORD_TOKEN=\nNEW_KEY=on\n")

    sync_env_from_example(tmp_path)

    assert stat.S_IMODE(os.stat(tmp_path / ".env").st_mode) == 0o600


def test_crlf_line_endings_are_preserved(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\r\nDB_PATH=data/db\r\n")
    _example(tmp_path, "DISCORD_TOKEN=\nNEW_KEY=on\n")

    sync_env_from_example(tmp_path)

    content = (tmp_path / ".env").read_bytes().decode("utf-8")
    assert "NEW_KEY=on\r\n" in content
    assert "\n" not in content.replace("\r\n", "")


def test_missing_trailing_newline_is_fixed_before_appending(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x")
    _example(tmp_path, "NEW_KEY=on\n")

    sync_env_from_example(tmp_path)

    assert (tmp_path / ".env").read_text(encoding="utf-8") == "DISCORD_TOKEN=x\n\nNEW_KEY=on\n"


def test_symlinked_env_stays_a_symlink(tmp_path: Path):
    real = _write(tmp_path / "real.env", "DISCORD_TOKEN=x\n")
    (tmp_path / ".env").symlink_to(real)
    _example(tmp_path, "NEW_KEY=on\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["NEW_KEY"]
    assert (tmp_path / ".env").is_symlink()
    assert "NEW_KEY=on" in real.read_text(encoding="utf-8")


def test_missing_env_is_skipped_and_not_created(tmp_path: Path):
    _example(tmp_path, "DISCORD_TOKEN=\nNEW_KEY=on\n")

    result = sync_env_from_example(tmp_path)

    assert result.ok is True
    assert result.skipped is True
    assert result.added_keys == []
    assert "スキップ" in result.summary
    assert "cp .env.example .env" in result.summary
    assert not (tmp_path / ".env").exists()


def test_missing_example_is_skipped(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")

    result = sync_env_from_example(tmp_path)

    assert result.ok is True
    assert result.skipped is True
    assert result.added_keys == []
    assert "スキップ" in result.summary


def test_invalid_utf8_fails_without_writing(tmp_path: Path):
    path = tmp_path / ".env"
    path.write_bytes(b"DISCORD_TOKEN=\xff\xfe\n")
    _example(tmp_path, "NEW_KEY=on\n")

    result = sync_env_from_example(tmp_path)

    assert result.ok is False
    assert result.added_keys == []
    assert path.read_bytes() == b"DISCORD_TOKEN=\xff\xfe\n"


def test_invalid_env_name_is_not_written(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "'BAD=KEY'=value\nGOOD=1\n")

    result = sync_env_from_example(tmp_path)

    # dotenv は読めても os.environ に置けない名前は追記しない（次回の起動を落とさない）。
    assert result.added_keys == ["GOOD"]
    assert "BAD=KEY" in result.malformed_keys
    assert "BAD=KEY" not in (tmp_path / ".env").read_text(encoding="utf-8")
    assert dotenv_values(tmp_path / ".env")["GOOD"] == "1"


def test_invalid_env_name_does_not_expose_quoted_continuation(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "'BAD=KEY'=\"multi\nWEB_PORT=9000\nend\"\nGOOD=1\n")

    result = sync_env_from_example(tmp_path)

    # 不正な名前の項目の複数行値の中身を、別の設定として拾わない。
    assert result.added_keys == ["GOOD"]
    assert "BAD=KEY" in result.malformed_keys
    assert "WEB_PORT" not in (tmp_path / ".env").read_text(encoding="utf-8")


def test_nul_in_continuation_is_not_written(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, 'MULTI="a\nb\x00c"\nGOOD=1\n')

    result = sync_env_from_example(tmp_path)

    # NUL を含む値は os.environ に置けず起動が落ちるので追記しない。
    assert result.added_keys == ["GOOD"]
    assert "MULTI" in result.malformed_keys
    assert "MULTI" not in (tmp_path / ".env").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "example_text",
    [
        'X_KEY="a" junk\nX_KEY=on\n',  # 壊れた宣言が先
        'X_KEY=on\nX_KEY="a" junk\n',  # 壊れた宣言が後
    ],
)
def test_malformed_declaration_does_not_contradict_added_key(tmp_path: Path, example_text: str):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, example_text)

    result = sync_env_from_example(tmp_path)

    # 同じキーの有効な宣言を追加したなら、「追加できなかった」とは言わない。
    assert result.added_keys == ["X_KEY"]
    assert result.malformed_keys == []


def test_concurrent_edit_by_another_writer_is_not_lost(tmp_path: Path, monkeypatch):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "NEW_KEY=on\n")
    real_read = update_module._read_env_bytes
    calls = {"count": 0}

    def racing_read(path: Path) -> bytes:
        calls["count"] += 1
        if calls["count"] == 2:
            # 書き込み直前の確認のタイミングで、他の書き手が保存したことにする。
            path.write_text("DISCORD_TOKEN=x\nOPERATOR_EDIT=1\n", encoding="utf-8")
        return real_read(path)

    monkeypatch.setattr(update_module, "_read_env_bytes", racing_read)

    result = sync_env_from_example(tmp_path)

    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert result.added_keys == ["NEW_KEY"]
    assert "OPERATOR_EDIT=1" in content  # 他の書き手の編集を消さない
    assert "NEW_KEY=on" in content


def test_symlink_retargeted_while_staging_keeps_old_file(tmp_path: Path, monkeypatch):
    first = _write(tmp_path / "first.env", "DISCORD_TOKEN=x\n")
    second = _write(tmp_path / "second.env", "DISCORD_TOKEN=y\n")
    (tmp_path / ".env").symlink_to(first)
    _example(tmp_path, "NEW_KEY=on\n")
    calls = {"count": 0}

    def racing_target(path: Path) -> Path:
        calls["count"] += 1
        # 3 回目（一時ファイルの書き込み後・置換の直前）に、リンクが切り替わったことにする。
        return second if calls["count"] >= 3 else first

    monkeypatch.setattr(update_module, "_env_target", racing_target)

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["NEW_KEY"]
    assert first.read_text(encoding="utf-8") == "DISCORD_TOKEN=x\n"  # 古い実体には書かない
    assert "NEW_KEY=on" in second.read_text(encoding="utf-8")


def test_regular_env_replaced_by_symlink_while_staging_keeps_original(tmp_path: Path, monkeypatch):
    original = _write(tmp_path / ".env", "DISCORD_TOKEN=x\n")
    second = _write(tmp_path / "second.env", "DISCORD_TOKEN=y\n")
    _example(tmp_path, "NEW_KEY=on\n")
    calls = {"count": 0}

    def racing_target(path: Path) -> Path:
        calls["count"] += 1
        # 3 回目（staging の後・置換の直前）に、通常ファイルがシンボリックリンクに変わったことにする。
        return second if calls["count"] >= 3 else original

    monkeypatch.setattr(update_module, "_env_target", racing_target)

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["NEW_KEY"]
    assert original.read_text(encoding="utf-8") == "DISCORD_TOKEN=x\n"
    assert "NEW_KEY=on" in second.read_text(encoding="utf-8")


def test_empty_single_quoted_name_is_ignored_like_dotenv(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "''=\"start\nGOOD=1\n")

    result = sync_env_from_example(tmp_path)

    # python-dotenv は `''=...` の行を無効として読み飛ばし、次の行は独立した設定として読む。
    assert result.added_keys == ["GOOD"]
    assert result.malformed_keys == ["''"]  # 黙って捨てず、キー名だけ知らせる
    assert dotenv_values(tmp_path / ".env")["GOOD"] == "1"


def test_nul_only_in_comment_does_not_block_the_default(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, 'MULTI="a\nb" # \x00note\nGOOD=1\n')

    result = sync_env_from_example(tmp_path)

    # 閉じクォートの後のコメントは dotenv が捨てるので、値には影響しない。
    assert result.added_keys == ["MULTI", "GOOD"]
    assert dotenv_values(tmp_path / ".env")["MULTI"] == "a\nb"


def test_vanishing_env_during_final_check_is_retried_not_written(tmp_path: Path, monkeypatch):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "NEW_KEY=on\n")
    real_read = update_module._read_env_bytes
    calls = {"count": 0}

    def vanishing_read(path: Path) -> bytes:
        calls["count"] += 1
        if calls["count"] == 3:
            # 置換直前の確認中に、デプロイが一度ファイルを入れ替えている（一時的に消える）。
            path.unlink()
        return real_read(path)

    monkeypatch.setattr(update_module, "_read_env_bytes", vanishing_read)

    result = sync_env_from_example(tmp_path)

    assert result.ok is False
    assert "読み込めませんでした" in result.summary
    assert calls["count"] >= 4  # 即失敗せず、もう一度スナップショットを取っている


def test_unreadable_env_reports_read_error_not_concurrent_edit(tmp_path: Path, monkeypatch):
    _env(tmp_path, "DISCORD_TOKEN=x\n")
    _example(tmp_path, "NEW_KEY=on\n")
    real_read = update_module._read_env_bytes
    calls = {"count": 0}

    def failing_read(path: Path) -> bytes:
        calls["count"] += 1
        if calls["count"] >= 3:  # 置換直前の確認から読めない（権限エラー等）
            raise PermissionError("denied")
        return real_read(path)

    monkeypatch.setattr(update_module, "_read_env_bytes", failing_read)

    result = sync_env_from_example(tmp_path)

    assert result.ok is False
    assert "読み込めませんでした" in result.summary
    assert "書き換わった" not in result.summary  # 実際には編集されていないので誤解させない


def test_result_never_contains_values(tmp_path: Path):
    _env(tmp_path, "DISCORD_TOKEN=EXISTING-SECRET\n")
    _example(tmp_path, "DISCORD_TOKEN=EXAMPLE-SECRET\nADDED_KEY=ADDED-SECRET\n")

    result = sync_env_from_example(tmp_path)

    assert result.added_keys == ["ADDED_KEY"]
    assert "EXISTING-SECRET" not in repr(result)
    assert "ADDED-SECRET" not in repr(result)


# ------------------------------------------------------- 起動時・`/update` の結線
async def test_main_syncs_env_before_loading_settings(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(main_module, "sync_env_at_startup", lambda: calls.append("sync"))

    def fake_load_settings():
        calls.append("load")
        raise RuntimeError("設定の読み込みで停止（テスト用）")

    monkeypatch.setattr(main_module, "load_settings", fake_load_settings)

    with pytest.raises(RuntimeError):
        await main_module.main()

    assert calls == ["sync", "load"]


def test_startup_helper_logs_key_names_only(monkeypatch, caplog):
    monkeypatch.setattr(
        main_module.update_service,
        "sync_env_from_example",
        lambda *args, **kwargs: EnvSyncResult(ok=True, added_keys=["NEW_KEY"], summary="1 件"),
    )
    with caplog.at_level(logging.WARNING):
        main_module.sync_env_at_startup()
    assert "NEW_KEY" in caplog.text


def test_startup_helper_logs_setup_hint(monkeypatch, caplog):
    monkeypatch.setattr(
        "main.update_service.sync_env_from_example",
        lambda *args, **kwargs: EnvSyncResult(
            ok=True, summary="`.env` が無いためスキップしました（`cp .env.example .env` で作成できます）", skipped=True
        ),
    )
    with caplog.at_level(logging.WARNING):
        main_module.sync_env_at_startup()
    assert ".env` が無いためスキップ" in caplog.text


def test_startup_helper_logs_malformed_keys(monkeypatch, caplog):
    monkeypatch.setattr(
        "main.update_service.sync_env_from_example",
        lambda *args, **kwargs: EnvSyncResult(
            ok=True, added_keys=["OK_KEY"], malformed_keys=["BROKEN_KEY"], summary="1 件の項目を追加しました"
        ),
    )
    with caplog.at_level(logging.WARNING):
        main_module.sync_env_at_startup()
    assert "OK_KEY" in caplog.text
    assert "BROKEN_KEY" in caplog.text


def test_startup_helper_does_not_raise_on_failure(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(main_module.update_service, "sync_env_from_example", boom)
    main_module.sync_env_at_startup()  # 例外を外に出さない
