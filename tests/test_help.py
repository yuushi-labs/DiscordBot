from __future__ import annotations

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
