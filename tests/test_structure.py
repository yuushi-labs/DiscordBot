from __future__ import annotations

import ast
import re
from pathlib import Path

from discord.ext import commands

ROOT = Path(__file__).resolve().parents[1]
JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{25,}")


def _cog_trees() -> dict[str, ast.Module]:
    """`cogs/` 配下の全 Python ファイル（分割したパッケージのサブモジュールを含む）を読む。"""
    return {
        path.relative_to(ROOT).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "cogs").rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def _custom_id_keywords(tree: ast.Module) -> list[tuple[str, ast.AST, str]]:
    """`custom_id=` キーワードをすべて集める（引用符の形式に依存しない）。"""
    found: list[tuple[str, ast.AST, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "custom_id":
                continue
            if not isinstance(keyword.value, ast.Constant) or not isinstance(keyword.value.value, str):
                raise AssertionError("custom_id は文字列定数で指定してください")
            found.append((keyword.value.value, keyword.value, ""))
    return found


def _custom_ids() -> dict[str, str]:
    found: dict[str, str] = {}
    for filename, tree in _cog_trees().items():
        for custom_id, node, _ in _custom_id_keywords(tree):
            assert custom_id not in found, (
                f"custom_id が重複しています: {custom_id} ({filename} / {found.get(custom_id)})"
            )
            found[custom_id] = filename
            # 数字が埋め込まれた動的な custom_id を拒否する（例: setup:step:123）。
            assert not re.search(r"\d", custom_id), f"custom_id に数字が含まれています: {custom_id}"
            assert isinstance(node, ast.Constant)
    return found


def _base_names(node: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for base in node.bases:
        if isinstance(base, ast.Attribute):
            names.add(base.attr)
        elif isinstance(base, ast.Name):
            names.add(base.id)
    return names


def _view_custom_ids() -> dict[str, set[str]]:
    """永続 View クラス（`discord.ui.View` 派生）ごとの custom_id 集合を返す。"""
    views: dict[str, set[str]] = {}
    for tree in _cog_trees().values():
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or "View" not in _base_names(node):
                continue
            ids: set[str] = set()
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                for keyword in sub.keywords:
                    if keyword.arg != "custom_id":
                        continue
                    assert isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str)
                    ids.add(keyword.value.value)
            # timeout=None で生成される View だけを永続 View とみなす。
            views[node.name] = ids
    return views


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


def test_custom_ids_are_static_unique_and_well_named():
    found = _custom_ids()
    assert found, "custom_id が見つかりません"
    for custom_id in found:
        assert re.fullmatch(r"[a-z]+(?::[a-z_]+)+", custom_id), custom_id


def test_persistent_views_are_registered_and_never_timeout(bot):
    registered = {type(view).__name__: view for view in bot.persistent_views}
    expected = _view_custom_ids()
    # Cog の cog_load() で登録した永続 View を、クラス名と custom_id の両方で照合する。
    missing = set(expected) - set(registered)
    assert not missing, f"add_view() されていない永続 View があります: {sorted(missing)}"
    for name, custom_ids in expected.items():
        view = registered[name]
        assert view.timeout is None, name
        actual = {child.custom_id for child in view.children if getattr(child, "custom_id", None)}
        assert custom_ids <= actual, f"{name} の custom_id が登録されていません: {sorted(custom_ids - actual)}"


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


def test_every_cog_file_is_loaded_in_main():
    """`cogs/` の Cog を増やしたのに main.py へ登録し忘れるのを防ぐ。"""
    import re

    source = (ROOT / "main.py").read_text(encoding="utf-8")
    loaded = set(re.findall(r'"(cogs\.[a-z_]+)"', source))
    cog_files = {f"cogs.{path.stem}" for path in (ROOT / "cogs").glob("*.py") if path.stem not in {"__init__", "ui"}}
    # パッケージに分割した Cog（`cogs/setup/` など）も、拡張名はトップレベルのパッケージ名で登録する。
    cog_files |= {
        f"cogs.{path.name}"
        for path in (ROOT / "cogs").iterdir()
        if path.is_dir() and path.name != "__pycache__" and (path / "__init__.py").exists()
    }
    assert cog_files <= loaded, f"main.py に未登録の Cog: {sorted(cog_files - loaded)}"


def test_antiraid_package_keeps_service_module_reexports():
    """`cogs/antiraid/` の分割後も、パッケージ属性が同じ名前の Cog サブモジュールで上書きされない。

    分割前の `cogs/antiraid.py` から参照できたサービスモジュール（`cogs.antiraid.antispam` など）を
    そのまま使えることを固定する（同名のサブモジュールを置くと import 時に差し替わる）。
    """
    import cogs.antiraid as antiraid
    from services import antinuke, antispam, bot_guard, lockdown, raid, slowmode

    assert antiraid.antispam is antispam
    assert antiraid.antinuke is antinuke
    assert antiraid.bot_guard is bot_guard
    assert antiraid.lockdown is lockdown
    assert antiraid.raid is raid
    assert antiraid.slowmode is slowmode


def test_admin_package_keeps_service_module_reexports():
    """`cogs/admin/` の分割後も、パッケージ属性が同じ名前の Cog サブモジュールで上書きされない。

    分割前の `cogs/admin.py` から参照できたサービスモジュール（`cogs.admin.moderation` など）を
    そのまま使えることを固定する（同名のサブモジュールを置くと import 時に差し替わる）。
    """
    import cogs.admin as admin
    from services import ai_moderation, guild_settings, moderation, tuning, view_state, warn_escalation
    from services import logging as audit_service

    assert admin.moderation is moderation
    assert admin.ai_moderation is ai_moderation
    assert admin.guild_settings is guild_settings
    assert admin.tuning is tuning
    assert admin.view_state is view_state
    assert admin.warn_escalation is warn_escalation
    assert admin.audit_service is audit_service


def test_rolepanel_package_keeps_public_symbols():
    """`cogs/rolepanel/` の分割後も、従来の公開シンボルとサービスモジュールを再輸出している。"""
    import cogs.rolepanel as rolepanel
    from services import rolepanel as rolepanel_service

    assert rolepanel.rolepanel_service is rolepanel_service
    public_names = (
        "RolePanel",
        "RolePanelView",
        "PanelTextModal",
        "panel_embed",
        "edit_embed",
        "panel_autocomplete",
        "can_assign",
        "role_setup_problems",
        "role_picker_problems",
        "can_manage_roles",
        "panel_access_problem",
        "ensure_panel_manager",
        "EPHEMERAL_UI_TIMEOUT",
    )
    for name in public_names:
        assert hasattr(rolepanel, name), f"cogs.rolepanel に {name} がありません"
        assert name in rolepanel.__all__, f"cogs.rolepanel.__all__ に {name} がありません"


def test_sticky_package_keeps_service_module_reexports():
    """`cogs/sticky/` の分割後も、パッケージ属性が同じ名前の Cog サブモジュールで上書きされない。

    分割前の `cogs/sticky.py` から参照できたサービスモジュール（`cogs.sticky.sticky_service`
    など）をそのまま使えることを固定する（同名のサブモジュールを置くと import 時に差し替わる）。
    """
    import cogs.sticky as sticky
    from services import logging as audit_service
    from services import sticky as sticky_service
    from services import view_state

    assert sticky.sticky_service is sticky_service
    assert sticky.view_state is view_state
    assert sticky.audit_service is audit_service


def test_sticky_package_reexports_public_symbols():
    """従来の `from cogs.sticky import ...` がパッケージの再輸出でそのまま動く。"""
    import cogs.sticky as sticky
    from cogs.sticky.cog import Sticky
    from cogs.sticky.messages import message_matches, sticky_embed
    from cogs.sticky.views import StickyRemoveView

    assert sticky.Sticky is Sticky
    assert sticky.StickyRemoveView is StickyRemoveView
    assert sticky.message_matches is message_matches
    assert sticky.sticky_embed is sticky_embed
    assert sticky.SendingUnresolved is sticky.sticky_service.SendingUnresolved
    assert all(hasattr(sticky, name) for name in sticky.__all__)


def test_tickets_package_reexports_legacy_names():
    """`cogs/tickets.py` の分割後も、従来の import 名で同じオブジェクトを参照できる。"""
    import cogs.tickets as tickets
    from cogs.tickets import transcript, views
    from services import guild_settings, tuning
    from services import tickets as ticket_service

    assert tickets.Tickets.__module__ == "cogs.tickets.cog"
    assert tickets.TicketPanelView is views.TicketPanelView
    assert tickets.TicketControlView is views.TicketControlView
    assert tickets.TicketUnclaimView is views.TicketUnclaimView
    assert tickets.TicketCloseView is views.TicketCloseView
    assert tickets.TicketPanelTextModal is views.TicketPanelTextModal
    assert tickets._ADMIN_WARNED is transcript._ADMIN_WARNED
    assert tickets.ticket_service is ticket_service
    assert tickets.guild_settings is guild_settings
    assert tickets.tuning is tuning
    assert callable(tickets._send_transcript)
    assert callable(tickets.support_role_problems)
    assert callable(tickets.panel_embed)


def test_key_id_arguments_have_autocomplete(bot):
    """長い ID を手入力させない（評価 U3-01）。"""
    expected = {
        "backup show": "backup_id",
        "backup preview": "backup_id",
        "backup restore": "backup_id",
        "backup delete": "backup_id",
        "giveaway end": "message_id",
        "giveaway edit": "message_id",
        "giveaway reroll": "message_id",
        "announce edit": "announcement_id",
        "announce toggle": "announcement_id",
        "remind cancel": "number",
    }
    for qualified_name, parameter_name in expected.items():
        command = bot.get_command(qualified_name)
        assert command is not None, qualified_name
        parameters = {parameter.name: parameter for parameter in command.app_command.parameters}
        assert parameters[parameter_name].autocomplete is not None, f"{qualified_name} {parameter_name}"
