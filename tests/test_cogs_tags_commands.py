"""`/tag` の Cog 側（一覧のセレクト・登録・呼び出し・削除）の境界。

`services/tags.py` の単体テスト（`tests/test_tags.py`）は DB の振る舞いだけを見ており、
Cog 側の「名前が不正」「見つからない」「別の人が登録したタグは消せない」
「確認してから削除するまでの間に上書きされた」といった拒否経路と、
一覧のセレクト（永続 View）の応答は実行されていなかった。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands

from cogs import tags as tags_module
from services import tags as tag_service

GUILD = 700
CHANNEL_ID = 800


def _member(member_id: int = 1, *, administrator: bool = False, manage_messages: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.display_name = "ゆうし"
    member.guild_permissions = discord.Permissions(
        administrator=administrator, manage_messages=manage_messages, view_channel=True
    )
    return member


def _ctx(*, author=None) -> SimpleNamespace:
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD, name="永山テストサーバー"),
        channel=SimpleNamespace(id=CHANNEL_ID, mention=f"<#{CHANNEL_ID}>"),
        author=author if author is not None else _member(),
        bot=SimpleNamespace(db=None),
        interaction=None,
    )
    ctx.reply = AsyncMock()
    ctx.send = AsyncMock()
    return ctx


def _interaction(*, db, guild=True, data=None, user=None, channel=None) -> SimpleNamespace:
    return SimpleNamespace(
        guild=SimpleNamespace(id=GUILD, name="永山テストサーバー") if guild else None,
        user=user if user is not None else _member(),
        channel=channel if channel is not None else SimpleNamespace(mention=f"<#{CHANNEL_ID}>"),
        client=SimpleNamespace(db=db),
        data=data or {},
        response=SimpleNamespace(send_message=AsyncMock()),
    )


def _cog(bot) -> tags_module.Tags:
    return bot.get_cog("Tags")


def _embed_fields(embed: discord.Embed) -> list[str]:
    return [field.name for field in embed.fields]


# --- タグのセレクト（永続 View） -----------------------------------------


async def test_tag_select_refuses_calls_outside_a_guild():
    view = tags_module.TagSelectView()
    interaction = _interaction(db=None, guild=False)
    await view.show_tag(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "操作できません"


async def test_tag_select_reports_an_empty_selection():
    view = tags_module.TagSelectView()
    interaction = _interaction(db=None, data={"values": []})
    await view.show_tag(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "タグがありません"


async def test_tag_select_reports_the_placeholder_option():
    view = tags_module.TagSelectView()
    interaction = _interaction(db=None, data={"values": ["(empty)"]})
    await view.show_tag(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "タグがありません"


async def test_tag_select_reports_an_invalid_name(bot, db):
    view = tags_module.TagSelectView()
    interaction = _interaction(db=db, data={"values": ["BAD NAME"]})
    await view.show_tag(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "タグ名が正しくありません"


async def test_tag_select_reports_a_deleted_tag(bot, db):
    view = tags_module.TagSelectView()
    interaction = _interaction(db=db, data={"values": ["faq"]})
    await view.show_tag(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "タグが見つかりません"


async def test_tag_select_shows_the_tag_and_counts_the_use(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="{user} さんへ: 本文", author_id=1)
    view = tags_module.TagSelectView()
    interaction = _interaction(db=db, data={"values": ["faq"]})
    await view.show_tag(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "本文" in (embed.description or "")
    assert "ゆうし さんへ" in (embed.description or "")
    stored = await tag_service.get_tag(db, GUILD, "faq")
    assert stored is not None and stored.uses == 1


# --- /tag（使い方） -------------------------------------------------------


async def test_tag_group_explains_the_usage(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.tag.callback(cog, ctx)
    assert ctx.reply.await_args.kwargs["embed"].title == "タグの使い方"


# --- /tag set -------------------------------------------------------------


async def test_set_tag_reports_an_invalid_name(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.set_tag.callback(cog, ctx, "BAD NAME", content="本文")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "登録できません"


async def test_set_tag_reports_an_empty_content(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.set_tag.callback(cog, ctx, "faq", content="   ")
    assert ctx.reply.await_args.kwargs["embed"].title == "登録できません"


async def test_set_tag_refuses_overwriting_someone_elses_tag(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="元の本文", author_id=99)
    cog = _cog(bot)
    ctx = _ctx(author=_member(member_id=1))
    await cog.set_tag.callback(cog, ctx, "faq", content="新しい本文")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "登録できません"
    assert "上書きできるのは登録者本人" in (embed.description or "")


async def test_set_tag_allows_moderators_to_overwrite(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="元の本文", author_id=99)
    cog = _cog(bot)
    ctx = _ctx(author=_member(member_id=2, manage_messages=True))
    await cog.set_tag.callback(cog, ctx, "faq", content="新しい本文")
    assert ctx.reply.await_args.kwargs["embed"].title == "タグを保存しました"
    stored = await tag_service.get_tag(db, GUILD, "faq")
    assert stored is not None and stored.content == "新しい本文"


async def test_set_tag_saves_a_new_tag(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.set_tag.callback(cog, ctx, "FAQ", content="本文")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "タグを保存しました"
    assert "`faq`" in (embed.description or "")
    assert await tag_service.get_tag(db, GUILD, "faq") is not None


# --- /tag get -------------------------------------------------------------


async def test_get_tag_reports_an_invalid_name(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.get_tag.callback(cog, ctx, "BAD NAME")
    assert ctx.reply.await_args.kwargs["embed"].title == "タグ名が正しくありません"


async def test_get_tag_reports_a_missing_tag(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.get_tag.callback(cog, ctx, "faq")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "タグが見つかりません"
    assert "登録されていません" in (embed.description or "")


async def test_get_tag_renders_the_variables_and_counts_the_use(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="{mention} / {server} / {channel}", author_id=1)
    cog = _cog(bot)
    ctx = _ctx()
    await cog.get_tag.callback(cog, ctx, "faq")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "<@1>" in (embed.description or "")
    assert "永山テストサーバー" in (embed.description or "")
    assert f"<#{CHANNEL_ID}>" in (embed.description or "")
    assert "利用回数: 1" in (embed.footer.text or "")


# --- /tag list ------------------------------------------------------------


async def test_list_tags_explains_an_empty_list(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.list_tags.callback(cog, ctx)
    kwargs = ctx.reply.await_args.kwargs
    assert "タグなし" in _embed_fields(kwargs["embed"])
    assert kwargs["view"] is None


async def test_list_tags_shows_the_names_and_a_select(bot, db):
    for index in range(3):
        await tag_service.set_tag(db, guild_id=GUILD, name=f"tag{index}", content="本文", author_id=1)
    cog = _cog(bot)
    ctx = _ctx()
    await cog.list_tags.callback(cog, ctx)
    kwargs = ctx.reply.await_args.kwargs
    embed = kwargs["embed"]
    assert "登録数: 3 件" in (embed.description or "")
    assert "`tag0`" in embed.fields[0].value
    assert kwargs["view"] is not None
    assert "下のメニューから選ぶと" in (embed.footer.text or "")


async def test_list_tags_splits_a_long_list_into_fields(bot, db):
    # 1 項目は `` `名前` `` で 4 文字以上。32 文字（上限いっぱい）の名前を 40 件入れれば
    # 1,000 文字の分割しきい値を確実に超え、フィールドが複数に分かれる。
    for index in range(40):
        await tag_service.set_tag(db, guild_id=GUILD, name=f"t{index:02d}" + "x" * 29, content="本文", author_id=1)
    cog = _cog(bot)
    ctx = _ctx()
    await cog.list_tags.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    tag_fields = [field for field in embed.fields if field.name == "タグ"]
    assert len(tag_fields) >= 2, "1 フィールド 1,000 文字の上限で複数に分かれるはず"
    assert all(len(field.value) <= 1024 for field in tag_fields)
    assert sum(field.value.count("`") for field in tag_fields) >= 80  # 40 件 × 前後 2 個


# --- /tag delete ----------------------------------------------------------


async def test_delete_tag_reports_an_invalid_name(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.delete_tag.callback(cog, ctx, "BAD NAME")
    assert ctx.reply.await_args.kwargs["embed"].title == "タグ名が正しくありません"


async def test_delete_tag_reports_a_missing_tag(bot, db):
    cog = _cog(bot)
    ctx = _ctx()
    await cog.delete_tag.callback(cog, ctx, "faq")
    assert ctx.reply.await_args.kwargs["embed"].title == "タグが見つかりません"


async def test_delete_tag_refuses_other_peoples_tags(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="本文", author_id=99)
    cog = _cog(bot)
    ctx = _ctx(author=_member(member_id=1))
    await cog.delete_tag.callback(cog, ctx, "faq")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "削除できません"
    assert await tag_service.get_tag(db, GUILD, "faq") is not None


async def test_delete_tag_removes_the_authors_own_tag(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="本文", author_id=1)
    cog = _cog(bot)
    ctx = _ctx(author=_member(member_id=1))
    await cog.delete_tag.callback(cog, ctx, "faq")
    assert ctx.reply.await_args.kwargs["embed"].title == "タグを削除しました"
    assert await tag_service.get_tag(db, GUILD, "faq") is None


async def test_delete_tag_lets_moderators_remove_any_tag(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="本文", author_id=99)
    cog = _cog(bot)
    ctx = _ctx(author=_member(member_id=2, administrator=True))
    await cog.delete_tag.callback(cog, ctx, "faq")
    assert ctx.reply.await_args.kwargs["embed"].title == "タグを削除しました"


async def test_delete_tag_explains_an_overwrite_between_read_and_delete(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="本文", author_id=1)
    cog = _cog(bot)
    ctx = _ctx(author=_member(member_id=1))
    original = tags_module.tag_service.delete_tag
    seen: dict[str, object] = {}

    async def fake_delete(*args, **kwargs):
        # コマンドが渡した条件（作者 ID）を控え、その直前にほかの人が上書きした状況を作ってから
        # 本物の `delete_tag()` に委譲する（条件付き DELETE が効いているかまで通る）。
        seen.update(kwargs)
        await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="差し替え", author_id=99)
        return await original(*args, **kwargs)

    tags_module.tag_service.delete_tag = fake_delete
    try:
        await cog.delete_tag.callback(cog, ctx, "faq")
    finally:
        tags_module.tag_service.delete_tag = original
    # 作者本人の削除は「読んだときの作者」を条件に渡す。
    assert seen.get("expected_author_id") == 1
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "削除できませんでした"
    assert "上書きしました" in (embed.description or "")
    # 差し替えられたタグは消えていない。
    current = await tag_service.get_tag(db, GUILD, "faq")
    assert current is not None and current.author_id == 99


async def test_delete_tag_explains_a_removal_between_read_and_delete(bot, db):
    await tag_service.set_tag(db, guild_id=GUILD, name="faq", content="本文", author_id=1)
    cog = _cog(bot)
    ctx = _ctx(author=_member(member_id=1))
    original = tags_module.tag_service.delete_tag

    async def fake_delete(*args, **kwargs):
        # 読み取りから削除までの間に、ほかの人が先に削除した状況を作る。
        assert await original(db, GUILD, "faq") is True
        return False

    tags_module.tag_service.delete_tag = fake_delete
    try:
        await cog.delete_tag.callback(cog, ctx, "faq")
    finally:
        tags_module.tag_service.delete_tag = original
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "削除できませんでした"
    assert "削除しました" in (embed.description or "")


# --- 表示のヘルパー -------------------------------------------------------


def test_tag_embed_adds_the_use_count_footer_only_when_known():
    without = tags_module.tag_embed("faq", "本文")
    assert without.footer.text is None
    with_uses = tags_module.tag_embed("faq", "本文", uses=3)
    assert "利用回数: 3" in (with_uses.footer.text or "")


async def test_tag_select_marks_an_empty_list():
    view = tags_module.TagSelectView()
    select = view.children[0]
    assert select.options[0].value == tags_module._EMPTY_VALUE


async def test_tag_select_limits_the_options_to_25():
    tags = [tag_service.Tag(guild_id=GUILD, name=f"tag{index}", content="本文", author_id=1) for index in range(30)]
    view = tags_module.TagSelectView(tags)
    select = view.children[0]
    assert len(select.options) == 25


def test_tag_commands_are_hybrid_and_guild_only(bot):
    """`/tag` はハイブリッド（`/` と `.!` の両方）で、サブコマンドはすべてギルド限定。"""
    group = tags_module.Tags.tag
    assert isinstance(group, commands.HybridGroup)
    for name in ("set", "get", "list", "delete"):
        command = group.get_command(name)
        assert isinstance(command, commands.HybridCommand), name
        # `@commands.guild_only()` は `__commands_checks__` にチェックを積む（DM で実行させない）。
        assert command.checks, f"{name} にギルド限定のチェックがありません"
