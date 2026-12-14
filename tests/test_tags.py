from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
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


async def test_delete_tag_only_when_the_author_is_unchanged(db):
    """読んだときの作者のままのときだけ消す（管理者が上書きした新しいタグを消さない）。"""
    from services import tags

    await tags.set_tag(db, guild_id=1, name="rule", content="元の本文", author_id=7)
    assert await tags.delete_tag(db, 1, "rule", expected_author_id=8) is False
    assert await tags.get_tag(db, 1, "rule") is not None
    assert await tags.delete_tag(db, 1, "rule", expected_author_id=7) is True
    assert await tags.get_tag(db, 1, "rule") is None


# --------------------------------------------------------------------------- #
# Cog（`/tag delete` は作者の確認を DELETE の条件にする）
# --------------------------------------------------------------------------- #
def _member(member_id: int, *, administrator: bool = False, manage_messages: bool = False):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.guild_permissions = SimpleNamespace(administrator=administrator, manage_messages=manage_messages)
    return member


def _ctx(db, member, *, guild_id: int = 1):
    ctx = SimpleNamespace(
        interaction=None,
        guild=SimpleNamespace(id=guild_id),
        author=member,
        reply=AsyncMock(),
    )
    ctx.bot = SimpleNamespace(db=db)
    return ctx


def _loaded_tags_cog_module():
    return sys.modules["cogs.tags"]


async def test_tag_delete_by_the_author_does_not_remove_an_overwritten_tag(bot, db, monkeypatch):
    """確認してから削除するまでの間に、モデレーターがタグを差し替えていたら消さない。"""
    cog = bot.get_cog("Tags")
    await tags.set_tag(db, guild_id=1, name="rule", content="元の本文", author_id=1)
    # 削除の直前にモデレーターが上書きした（作者が 2 に変わった）。
    await tags.set_tag(db, guild_id=1, name="rule", content="差し替え後", author_id=2)
    # 作者本人が見ていたのは上書き前の状態（作者 1）のタグ。
    stale = tags.Tag(guild_id=1, name="rule", content="元の本文", author_id=1)
    real_get = tags.get_tag

    async def stale_get(_db, _guild_id, _name):
        return stale

    monkeypatch.setattr(_loaded_tags_cog_module().tag_service, "get_tag", stale_get)
    ctx = _ctx(db, _member(1))

    await cog.delete_tag.callback(cog, ctx, "rule")

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "削除できませんでした" in embed.title
    stored = await real_get(db, 1, "rule")
    assert stored is not None, "差し替えられた新しいタグを消さない"
    assert stored.author_id == 2 and stored.content == "差し替え後"


async def test_tag_delete_by_the_author_removes_their_own_tag(bot, db):
    cog = bot.get_cog("Tags")
    await tags.set_tag(db, guild_id=1, name="mine", content="私のタグ", author_id=5)
    ctx = _ctx(db, _member(5))

    await cog.delete_tag.callback(cog, ctx, "mine")

    assert "削除しました" in ctx.reply.await_args.kwargs["embed"].title
    assert await tags.get_tag(db, 1, "mine") is None


async def test_tag_delete_by_a_moderator_removes_someone_elses_tag(bot, db):
    cog = bot.get_cog("Tags")
    await tags.set_tag(db, guild_id=1, name="other", content="他人のタグ", author_id=9)
    ctx = _ctx(db, _member(5, manage_messages=True))

    await cog.delete_tag.callback(cog, ctx, "other")

    assert "削除しました" in ctx.reply.await_args.kwargs["embed"].title
    assert await tags.get_tag(db, 1, "other") is None


async def test_tag_delete_reports_when_the_tag_was_already_removed(bot, db, monkeypatch):
    """削除しようとしたら既に消えていた（上書きではない）場合も、理由を取り違えない。"""
    cog = bot.get_cog("Tags")
    await tags.set_tag(db, guild_id=1, name="gone", content="本文", author_id=5)
    stale = tags.Tag(guild_id=1, name="gone", content="本文", author_id=5)
    real_get = tags.get_tag
    calls = {"n": 0}

    async def stale_get(_db, _guild_id, _name):
        # 最初の読み取りだけ「削除前」のタグを返し、そのあとは実際の DB を読む。
        calls["n"] += 1
        return stale if calls["n"] == 1 else await real_get(_db, _guild_id, _name)

    monkeypatch.setattr(_loaded_tags_cog_module().tag_service, "get_tag", stale_get)
    # 確認したあとに、ほかの人がタグを削除した。
    await tags.delete_tag(db, 1, "gone")
    ctx = _ctx(db, _member(5))

    await cog.delete_tag.callback(cog, ctx, "gone")

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "削除できませんでした" in embed.title
    assert "削除しました" in embed.description
    assert "上書き" not in embed.description


async def test_tag_delete_by_an_author_with_moderation_permission_is_unconditional(bot, db, monkeypatch):
    """作者でも「メッセージの管理」を持つ人はモデレーターとして消せる（作者条件を付けない）。"""
    cog = bot.get_cog("Tags")
    await tags.set_tag(db, guild_id=1, name="mine", content="本文", author_id=5)
    stale = tags.Tag(guild_id=1, name="mine", content="本文", author_id=5)
    real_get = tags.get_tag
    calls = {"n": 0}

    async def stale_get(_db, _guild_id, _name):
        calls["n"] += 1
        return stale if calls["n"] == 1 else await real_get(_db, _guild_id, _name)

    monkeypatch.setattr(_loaded_tags_cog_module().tag_service, "get_tag", stale_get)
    # 読んだあとに別の人が上書きした（作者が変わった）。
    await tags.set_tag(db, guild_id=1, name="mine", content="差し替え後", author_id=6)
    ctx = _ctx(db, _member(5, manage_messages=True))

    await cog.delete_tag.callback(cog, ctx, "mine")

    assert "削除しました" in ctx.reply.await_args.kwargs["embed"].title
    assert await real_get(db, 1, "mine") is None
