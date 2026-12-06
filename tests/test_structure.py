from __future__ import annotations

import ast
import re
from pathlib import Path

from discord.ext import commands

ROOT = Path(__file__).resolve().parents[1]
CUSTOM_ID_RE = re.compile(r'custom_id="([^"]+)"')
JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{25,}")


def test_all_commands_are_hybrid(bot):
    commands_found = list(bot.walk_commands())
    assert commands_found, "コマンドが 1 件も登録されていません"
    for command in commands_found:
        assert isinstance(command, (commands.HybridCommand, commands.HybridGroup)), command.qualified_name


def test_help_command_is_disabled(bot):
    assert bot.help_command is None


def test_command_descriptions_are_japanese(bot):
    for command in bot.walk_commands():
        assert command.description, f"{command.qualified_name} の description が空です"
        assert JAPANESE_RE.search(command.description), command.qualified_name


def test_hybrid_arguments_have_descriptions(bot):
    for command in bot.walk_commands():
        parameters = getattr(getattr(command, "app_command", None), "parameters", None)
        for parameter in parameters or []:
            assert parameter.description, f"{command.qualified_name} の引数 {parameter.name} に説明がありません"
            assert JAPANESE_RE.search(parameter.description), command.qualified_name


def _custom_ids() -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted((ROOT / "cogs").glob("*.py")):
        for custom_id in CUSTOM_ID_RE.findall(path.read_text(encoding="utf-8")):
            assert custom_id not in found, (
                f"custom_id が重複しています: {custom_id} ({path.name} / {found.get(custom_id)})"
            )
            found[custom_id] = path.name
    return found


def test_custom_ids_are_static_unique_and_well_named():
    found = _custom_ids()
    assert found, "custom_id が見つかりません"
    for custom_id in found:
        assert re.fullmatch(r"[a-z]+(?::[a-z_]+)+", custom_id), custom_id
        assert not re.search(r"\d{3,}", custom_id), f"動的な値らしき数字: {custom_id}"


def test_persistent_views_are_registered_and_never_timeout(bot):
    views = bot.persistent_views
    assert len(views) >= 3
    for view in views:
        assert view.timeout is None, type(view).__name__


def test_custom_ids_are_documented_in_catalog():
    catalog = (ROOT / "cogs" / "README.md").read_text(encoding="utf-8")
    for custom_id in _custom_ids():
        assert f"`{custom_id}`" in catalog, f"cogs/README.md に未記載の custom_id: {custom_id}"


def test_services_layer_has_no_discord_import():
    for path in sorted((ROOT / "services").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "discord" for alias in node.names), path.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "discord", path.name


def test_services_are_documented_in_catalog():
    catalog = (ROOT / "services" / "README.md").read_text(encoding="utf-8")
    for path in sorted((ROOT / "services").glob("*.py")):
        if path.name == "__init__.py":
            continue
        assert f"`services/{path.name}`" in catalog or f"`{path.name}`" in catalog, path.name


def test_no_hardcoded_token():
    for path in sorted(ROOT.rglob("*.py")):
        if any(part in {".venv", ".git", "__pycache__"} for part in path.parts):
            continue
        assert not TOKEN_RE.search(path.read_text(encoding="utf-8")), path


def test_env_example_present_and_env_ignored():
    assert (ROOT / ".env.example").exists()
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore
    assert "!.env.example" in gitignore


def test_main_uses_two_char_prefix_and_no_default_help():
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    assert 'commands.when_mentioned_or(".!")' in source
    assert "help_command=None" in source
