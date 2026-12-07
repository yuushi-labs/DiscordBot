from __future__ import annotations

import pytest

from services import tags


async def test_set_get_update(db):
    tag = await tags.set_tag(db, guild_id=1, name="Rule", content="丁寧に", author_id=2)
    assert tag.name == "rule"
    stored = await tags.get_tag(db, 1, "rule")
    assert stored is not None
    assert stored.content == "丁寧に"
    assert stored.author_id == 2

    updated = await tags.set_tag(db, guild_id=1, name="rule", content="やさしく", author_id=3)
    assert updated.content == "やさしく"
    assert updated.author_id == 3
    assert await tags.get_tag(db, 2, "rule") is None


async def test_name_and_content_validation(db):
    with pytest.raises(ValueError):
        tags.clean_name("日本語")
    with pytest.raises(ValueError):
        tags.clean_name("a" * 40)
    with pytest.raises(ValueError):
        tags.clean_content("  ")
    with pytest.raises(ValueError):
        await tags.set_tag(db, guild_id=1, name="ok", content="あ" * 2000, author_id=1)


async def test_list_increment_and_delete(db):
    await tags.set_tag(db, guild_id=1, name="b", content="B", author_id=1)
    await tags.set_tag(db, guild_id=1, name="a", content="A", author_id=1)
    listed = await tags.list_tags(db, 1)
    assert [tag.name for tag in listed] == ["a", "b"]

    await tags.increment_uses(db, 1, "a")
    assert (await tags.get_tag(db, 1, "a")).uses == 1

    assert await tags.delete_tag(db, 1, "a") is True
    assert await tags.delete_tag(db, 1, "a") is False
    assert [tag.name for tag in await tags.list_tags(db, 1)] == ["b"]


def test_render_variables():
    text = tags.render_variables(
        "{mention} さん、{server} の {channel} へようこそ（{user} / {unknown}）",
        user="ゆうし",
        mention="<@1>",
        server="永山",
        channel="#general",
    )
    assert text == "<@1> さん、永山 の #general へようこそ（ゆうし / {unknown}）"
