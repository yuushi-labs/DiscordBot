from __future__ import annotations

import pytest

from cogs import help as help_cog


def test_every_loaded_cog_has_a_genre(bot):
    grouped = help_cog.commands_by_genre(bot)
    other = grouped["other"]
    assert not other, f"ジャンル未分類のコマンドがあります: {[command.qualified_name for command in other]}"


def test_every_genre_has_commands(bot):
    grouped = help_cog.commands_by_genre(bot)
    for genre in help_cog.GENRES:
        if genre.key in {"overview", "other"}:
            continue
        assert grouped[genre.key], f"{genre.label} にコマンドがありません"


def test_overview_embed_has_index(bot):
    embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["overview"])
    assert embed.title and "概要" in embed.title
    names = [field.name for field in embed.fields]
    assert "ジャンル一覧" in names
    assert "使い方" in names


def test_genre_embed_lists_usage_for_both_prefixes(bot):
    embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["tools"])
    text = "\n".join(field.value for field in embed.fields)
    assert "`/poll" in text
    assert "`.!poll" in text


def test_genre_for_unknown_cog_falls_back(bot):
    command = next(iter(bot.walk_commands()))
    assert help_cog.genre_for(command).key in {genre.key for genre in help_cog.GENRES}


def test_help_view_has_expected_children(bot):
    view = help_cog.build_help_view(bot, 0)
    ids = {child.custom_id for child in view.children if getattr(child, "custom_id", None)}
    assert ids == {"help:page:prev", "help:page:home", "help:page:next", "help:genre:select"}
    assert view.timeout is None


async def test_paging_uses_the_message_page_after_restart(bot, monkeypatch):
    """永続 View の初期ページ（0）ではなく、表示中の Embed から前後を決める。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    tools_embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["tools"])
    interaction = MagicMock()
    interaction.message = SimpleNamespace(embeds=[tools_embed])
    interaction.response = SimpleNamespace(edit_message=AsyncMock())

    view = help_cog.HelpView(bot, 0)  # 再起動直後の登録済み View を想定
    await view.next_page(interaction)

    edited = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "情報・統計" in edited.title


def test_search_commands_by_keyword(bot):
    found = help_cog.search_commands(bot, "チケット")
    assert found
    assert any("ticket" in command.qualified_name for command in found)
    assert help_cog.search_commands(bot, "そんなコマンドはない") == []


def test_permission_badges(bot):
    owner = next(command for command in bot.walk_commands() if command.cog_name == "Owner")
    assert "オーナー" in help_cog.permission_badge(owner)
    admin = next(command for command in bot.walk_commands() if command.qualified_name == "ban")
    assert "管理者" in help_cog.permission_badge(admin)
    everyone = next(command for command in bot.walk_commands() if command.qualified_name == "dice")
    assert "全員" in help_cog.permission_badge(everyone)


def test_search_embed_lists_usage(bot):
    embed = help_cog.build_search_embed(bot, "poll")
    text = "\n".join(field.value for field in embed.fields)
    assert "/poll" in text and ".!poll" in text
    assert "全員" in text


def test_persistent_help_view_shares_cog_registry(bot):
    """初期 View と Cog が同じ登録リストを共有し、cog_unload で追加分も止められる。"""
    cog = bot.get_cog("Help")
    assert cog is not None
    assert cog._view._registry is cog._views
    assert cog._view in cog._views


async def test_paging_replaces_view_in_registry(bot):
    """置き換えた View は登録リストから外れ、新しい View だけが残る。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    registry: list = []
    view = help_cog.build_help_view(bot, 0, registry)
    registry.append(view)
    interaction = MagicMock()
    interaction.message = SimpleNamespace(embeds=[])
    interaction.response = SimpleNamespace(edit_message=AsyncMock())

    await view.next_page(interaction)

    assert view not in registry
    assert registry and registry[-1] is not view


async def test_paging_failure_leaves_no_new_view(bot):
    """表示更新に失敗したら、登録した新しい View を停止して登録から外す。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    registry: list = []
    view = help_cog.build_help_view(bot, 0, registry)
    registry.append(view)
    interaction = MagicMock()
    interaction.message = SimpleNamespace(embeds=[])
    interaction.response = SimpleNamespace(edit_message=AsyncMock(side_effect=RuntimeError("boom")))

    with pytest.raises(RuntimeError):
        await view.next_page(interaction)

    assert registry == [view]
