"""防衛レーダーの Modal・スラッシュコマンドの UX 回帰テスト。

- バンド編集 Modal の `TextInput.label` が Discord の上限（45 文字）に収まり、問題なく組み立てられること
- `/radar band` のバンド引数が日本語の選択肢になっていること
- `cogs/**/*.py` のどこにも 45 文字を超える `TextInput(label=...)` の直書きが無いこと
  （超えると実際の Discord で Modal を開けず、操作そのものが失敗する）
"""

from __future__ import annotations

import ast
import pathlib
from types import SimpleNamespace

import discord

from cogs import radar as radar_cog
from services import defense_radar as radar

COGS_DIR = pathlib.Path(__file__).resolve().parent.parent / "cogs"
TEXT_INPUT_LABEL_LIMIT = 45
TEXT_INPUT_PLACEHOLDER_LIMIT = 100


# --------------------------------------------------------------------------- #
# Modal のラベル上限
# --------------------------------------------------------------------------- #
def test_band_edit_modals_build_with_labels_within_discord_limit():
    bot = SimpleNamespace()
    for band, modal_cls in radar_cog.BAND_MODALS.items():
        current = radar.BandSettings(band=band)
        modal = modal_cls(bot, guild_id=1, current=current)  # type: ignore[arg-type]
        inputs = [item for item in modal.children if isinstance(item, discord.ui.TextInput)]
        assert len(inputs) == 5, band
        for item in inputs:
            assert item.label, f"{band}バンドの入力欄にラベルがありません"
            assert len(item.label) <= TEXT_INPUT_LABEL_LIMIT, f"{band}バンド: {item.label!r}"
            if item.placeholder:
                assert len(item.placeholder) <= TEXT_INPUT_PLACEHOLDER_LIMIT, f"{band}バンド: {item.placeholder!r}"

        action = modal.action
        assert len(action.label) <= 30
        assert action.placeholder
        for token in radar.ACTIONS:
            assert token in action.placeholder, f"動作の例に {token} がありません"


# --------------------------------------------------------------------------- #
# `/radar band` の選択肢
# --------------------------------------------------------------------------- #
async def test_radar_band_slash_command_has_band_choices(bot):
    tree_group = bot.tree.get_command("radar")
    assert tree_group is not None
    children = {child.name: child for child in tree_group.commands}
    band_command = children["band"]
    params = {param.name: param for param in band_command.parameters}
    band_param = params["band"]
    assert band_param.required is True
    assert [choice.value for choice in band_param.choices] == list(radar.BANDS)
    assert [choice.name for choice in band_param.choices] == [
        "低バンド（low）",
        "中バンド（mid）",
        "高バンド（high）",
    ]


# --------------------------------------------------------------------------- #
# 横断ガード: cogs 全体に 45 文字超の TextInput ラベルを書かせない
# --------------------------------------------------------------------------- #
def _literal_text_input_labels(tree: ast.AST) -> list[tuple[int, str]]:
    """`TextInput(label="...")`（位置引数を含む）の文字列リテラルを集める。"""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if name != "TextInput":
            continue
        label_node: ast.expr | None = None
        for keyword in node.keywords:
            if keyword.arg == "label":
                label_node = keyword.value
        if label_node is None and node.args:
            label_node = node.args[0]
        if isinstance(label_node, ast.Constant) and isinstance(label_node.value, str):
            found.append((node.lineno, label_node.value))
    return found


def test_text_input_label_scanner_detects_overlong_literal():
    source = 'discord.ui.TextInput(label="' + "あ" * (TEXT_INPUT_LABEL_LIMIT + 1) + '")'
    tree = ast.parse(source)
    assert _literal_text_input_labels(tree) == [(1, "あ" * (TEXT_INPUT_LABEL_LIMIT + 1))]


def test_no_cog_has_text_input_label_over_discord_limit():
    offenders: list[str] = []
    for path in sorted(COGS_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for lineno, label in _literal_text_input_labels(tree):
            if len(label) > TEXT_INPUT_LABEL_LIMIT:
                offenders.append(f"{path.relative_to(COGS_DIR.parent)}:{lineno}（{len(label)} 文字）{label!r}")
    assert not offenders, "Discord の TextInput ラベル上限は 45 文字です:\n" + "\n".join(offenders)
