from __future__ import annotations

import pytest

from services import welcome


async def test_defaults_without_row(db):
    settings = await welcome.get_settings(db, 1)
    assert settings.enabled is False
    assert settings.channel_id is None
    assert settings.join_message == welcome.DEFAULT_JOIN_MESSAGE
    assert settings.auto_role_ids == []


async def test_update_settings_partial(db):
    await welcome.update_settings(db, 1, channel_id=10, join_message="ようこそ {user} さん", enabled=True)
    settings = await welcome.update_settings(db, 1, auto_role_ids=[5, 6, 5])
    assert settings.channel_id == 10
    assert settings.join_message == "ようこそ {user} さん"
    assert settings.leave_message == welcome.DEFAULT_LEAVE_MESSAGE
    assert settings.auto_role_ids == [5, 6]
    assert settings.enabled is True


async def test_expected_revision_is_checked_inside_the_write_transaction(db):
    first = await welcome.update_settings(db, 1, join_message="最初", expected_revision="absent")
    with pytest.raises(welcome.RevisionConflict):
        await welcome.update_settings(db, 1, join_message="古い画面", expected_revision="absent")
    updated = await welcome.update_settings(db, 1, join_message="次の画面", expected_revision=first.updated_at)
    assert updated.join_message == "次の画面"


async def test_update_rejects_unknown_and_invalid(db):
    with pytest.raises(ValueError):
        await welcome.update_settings(db, 1, unknown=1)
    with pytest.raises(ValueError):
        await welcome.update_settings(db, 1, join_message="   ")
    with pytest.raises(ValueError):
        await welcome.update_settings(db, 1, auto_role_ids=list(range(1, 15)))


def test_render_placeholders():
    text = welcome.render(
        "{mention} さん、{server} へようこそ！{user} / {count} 人 / {unknown}",
        user="ゆうし",
        mention="<@1>",
        server="永山",
        count=12,
    )
    assert text == "<@1> さん、永山 へようこそ！ゆうし / 12 人 / {unknown}"


def test_render_does_not_expand_placeholders_inside_values():
    # 置換後の値に含まれるプレースホルダ文字列が二重に展開されないこと。
    kw = {"mention": "<@1>", "count": 3}
    assert welcome.render("{user}", user="{server}", server="SERVER", **kw) == "{server}"
    assert welcome.render("{server}", server="{count}", user="U", **kw) == "{count}"
    assert welcome.render("{user}", user="{count}", server="S", **kw) == "{count}"


def test_render_does_not_break_on_braces():
    assert welcome.render("{user} {", user="a", mention="b", server="c", count=1) == "a {"


def test_render_clips_long_text():
    text = welcome.render("{user}", user="あ" * 2000, mention="", server="", count=0)
    assert len(text) == welcome.MAX_MESSAGE


async def test_embed_title_and_color(db):
    settings = await welcome.update_settings(db, 1, embed_title="{server} へようこそ", embed_color="#2f6b4f")
    assert settings.embed_title == "{server} へようこそ"
    assert settings.embed_color == 0x2F6B4F
    assert welcome.parse_color(None) == welcome.DEFAULT_EMBED_COLOR
    assert welcome.parse_color("2F6B4F") == 0x2F6B4F
    with pytest.raises(ValueError):
        welcome.parse_color("#GGGGGG")
    with pytest.raises(ValueError):
        await welcome.update_settings(db, 1, embed_title="  ")
