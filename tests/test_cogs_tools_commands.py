"""`/dice` `/choose` `/coinflip` `/embed` の Cog 側（コマンド・Modal・永続 View）の境界。

サービスの単体テスト（`tests/test_tools.py`）は入力の解析・検証だけを見ており、
Cog 側の「権限が無い」「投稿先が消えた」「Bot の投稿ではない」「`/embed` で投稿した
記録が無い」といった拒否経路は実行されていなかった。ここでは偽の ctx / Interaction で
ハンドラを直接呼び、拒否時の日本語応答と、拒否されたときに Discord を触らないことを固定する。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import tools as tools_module
from services import view_state

GUILD = 700
CHANNEL_ID = 800
MESSAGE_ID = 1234567890123456789


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _permissions(**kwargs) -> discord.Permissions:
    return discord.Permissions(**{"view_channel": True, "send_messages": True, "manage_messages": True, **kwargs})


def _member(
    member_id: int = 1, *, permissions: discord.Permissions | None = None, administrator: bool = False
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.display_name = "ゆうし"
    member.guild_permissions = permissions if permissions is not None else _permissions(administrator=administrator)
    return member


def _channel(channel_id: int = CHANNEL_ID, *, same_channel: bool = True) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    permissions = _permissions() if same_channel else _permissions(view_channel=False, send_messages=False)
    channel.permissions_for = MagicMock(return_value=permissions)
    channel.send = AsyncMock(return_value=SimpleNamespace(id=MESSAGE_ID, channel=SimpleNamespace(id=channel_id)))
    channel.fetch_message = AsyncMock()
    return channel


def _interaction(
    *,
    db=None,
    user: MagicMock | None = None,
    guild_id: int | None = GUILD,
    channel=None,
    guild=None,
    message=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        user=user if user is not None else _member(),
        guild=guild if guild is not None else SimpleNamespace(id=GUILD),
        guild_id=guild_id,
        channel=channel,
        client=SimpleNamespace(db=db, user=SimpleNamespace(id=999)),
        message=message,
        data={},
        response=SimpleNamespace(
            send_message=AsyncMock(),
            send_modal=AsyncMock(),
            is_done=lambda: False,
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _bot_with_user(bot) -> object:
    """`bot.user` はログイン前は `None` なので、Bot の投稿を判定できるように偽のユーザーを置く。"""
    bot._connection.user = SimpleNamespace(id=999)
    return bot


def _ctx(*, author=None, channel=None, guild=None, interaction=None, bot=None) -> SimpleNamespace:
    ctx = SimpleNamespace(
        guild=guild if guild is not None else SimpleNamespace(id=GUILD),
        channel=channel if channel is not None else _channel(),
        author=author if author is not None else _member(),
        bot=bot or SimpleNamespace(db=None, user=SimpleNamespace(id=999)),
        interaction=interaction,
    )
    ctx.reply = AsyncMock(return_value=SimpleNamespace(id=555))
    return ctx


def _sent_embed(interaction: SimpleNamespace) -> discord.Embed:
    return interaction.response.send_message.await_args.kwargs["embed"]


# --- 軽いツール（/dice /choose /coinflip） ---------------------------------


async def test_dice_replies_with_the_roll(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    await cog.dice.callback(cog, ctx, "2d6")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "2d6" in (embed.title or "")
    assert "のダイス" in (embed.footer.text or "")


async def test_dice_rejects_an_invalid_notation(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    await cog.dice.callback(cog, ctx, "abc")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "振れません"
    assert "2d6" in (embed.description or "")


async def test_choose_replies_with_one_option(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    await cog.choose.callback(cog, ctx, options="ラーメン|カレー")
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "🎯 選んだ結果"
    assert ("ラーメン" in (embed.description or "")) or ("カレー" in (embed.description or ""))


async def test_choose_rejects_a_single_option(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    await cog.choose.callback(cog, ctx, options="ラーメン")
    assert _sent_embed(SimpleNamespace(response=SimpleNamespace(send_message=ctx.reply))).title == "選べません"


async def test_coinflip_replies_with_a_side(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    await cog.coinflip.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "表" in (embed.description or "") or "裏" in (embed.description or "")


# --- /embed（作成フォームの入口） -----------------------------------------


async def test_embed_rejects_a_non_text_channel(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    voice = MagicMock(spec=discord.VoiceChannel)
    await cog.embed.callback(cog, ctx, voice)
    assert ctx.reply.await_args.kwargs["embed"].title == "作成できません"


async def test_embed_rejects_when_the_author_cannot_post(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot, author=_member(permissions=_permissions(view_channel=True, send_messages=False)))
    await cog.embed.callback(cog, ctx, _channel(same_channel=False))
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "作成できません"
    assert "投稿する権限がありません" in (embed.description or "")


async def test_embed_posts_a_button_and_records_the_channel(bot, db):
    cog = bot.get_cog("Tools")
    channel = _channel()
    ctx = _ctx(bot=bot)
    await cog.embed.callback(cog, ctx, channel)
    state = await view_state.get(db, 555)
    assert state is not None
    assert state.kind == "tools_embed"
    assert state.payload.get("channel_id") == CHANNEL_ID


# --- /embed edit（編集の入口） --------------------------------------------


async def test_embed_edit_rejects_a_non_text_channel(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    await cog.embed_edit.callback(cog, ctx, str(MESSAGE_ID), MagicMock(spec=discord.VoiceChannel))
    assert ctx.reply.await_args.kwargs["embed"].title == "編集できません"


async def test_embed_edit_rejects_without_manage_messages(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot, author=_member(permissions=_permissions(view_channel=True, manage_messages=False)))
    channel = _channel()
    channel.permissions_for = MagicMock(return_value=_permissions(view_channel=True, manage_messages=False))
    await cog.embed_edit.callback(cog, ctx, str(MESSAGE_ID), channel)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "メッセージを管理する権限がありません" in (embed.description or "")


async def test_embed_edit_rejects_a_broken_message_id(bot):
    cog = bot.get_cog("Tools")
    ctx = _ctx(bot=bot)
    await cog.embed_edit.callback(cog, ctx, "abc", _channel())
    assert ctx.reply.await_args.kwargs["embed"].title == "メッセージ ID が正しくありません"


async def test_embed_edit_reports_a_missing_message(bot):
    cog = bot.get_cog("Tools")
    channel = _channel()
    channel.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message"))
    ctx = _ctx(bot=bot)
    await cog.embed_edit.callback(cog, ctx, str(MESSAGE_ID), channel)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "メッセージが見つかりません" in (embed.description or "")


async def test_embed_edit_refuses_messages_the_bot_did_not_post(bot):
    # Bot のユーザーを置いたうえで作者を比べる（未ログインの `bot.user is None` 側で拒否させない）。
    _bot_with_user(bot)
    cog = bot.get_cog("Tools")
    channel = _channel()
    channel.fetch_message = AsyncMock(return_value=SimpleNamespace(id=MESSAGE_ID, author=SimpleNamespace(id=1234)))
    ctx = _ctx(bot=bot)
    await cog.embed_edit.callback(cog, ctx, str(MESSAGE_ID), channel)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "Bot が投稿した Embed だけ編集できます" in (embed.description or "")


async def test_embed_edit_refuses_messages_without_a_record(bot, db):
    _bot_with_user(bot)
    cog = bot.get_cog("Tools")
    channel = _channel()
    channel.fetch_message = AsyncMock(return_value=SimpleNamespace(id=MESSAGE_ID, embeds=[]))
    channel.fetch_message.return_value.author = SimpleNamespace(id=999)
    ctx = _ctx(bot=bot)
    await cog.embed_edit.callback(cog, ctx, str(MESSAGE_ID), channel)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "/embed` で投稿されたものではない" in (embed.description or "")


async def test_embed_edit_opens_a_button_view_for_prefix_calls(bot, db):
    _bot_with_user(bot)
    cog = bot.get_cog("Tools")
    channel = _channel()
    channel.fetch_message = AsyncMock(
        return_value=SimpleNamespace(id=MESSAGE_ID, embeds=[], author=SimpleNamespace(id=999))
    )
    await view_state.save(db, message_id=MESSAGE_ID, guild_id=GUILD, kind="tools_embed_post", payload={"channel_id": 0})
    ctx = _ctx(bot=bot)
    await cog.embed_edit.callback(cog, ctx, str(MESSAGE_ID), channel)
    kwargs = ctx.reply.await_args.kwargs
    assert "編集フォーム" in (kwargs["embed"].description or "")
    # 拡張の読み込みはモジュールを再実行するため、クラス同一性ではなく名前で確かめる。
    assert type(kwargs["view"]).__name__ == "EmbedEditOpenView"
    state = await view_state.get(db, 555)
    assert state is not None and state.kind == "tools_embed_edit"


async def test_embed_edit_opens_the_modal_for_slash_calls(bot, db):
    _bot_with_user(bot)
    cog = bot.get_cog("Tools")
    channel = _channel()
    embed = discord.Embed(title="古い", description="本文")
    embed.set_footer(text="フッター")
    channel.fetch_message = AsyncMock(
        return_value=SimpleNamespace(id=MESSAGE_ID, embeds=[embed], author=SimpleNamespace(id=999))
    )
    await view_state.save(db, message_id=MESSAGE_ID, guild_id=GUILD, kind="tools_embed_post", payload={"channel_id": 0})
    interaction = SimpleNamespace(response=SimpleNamespace(send_modal=AsyncMock()))
    ctx = _ctx(bot=bot, interaction=interaction)
    await cog.embed_edit.callback(cog, ctx, str(MESSAGE_ID), channel)
    modal = interaction.response.send_modal.await_args.args[0]
    assert type(modal).__name__ == "EmbedEditModal"
    assert modal.title_input.default == "古い"


# --- EmbedModal（作成フォームの送信） -------------------------------------


def _embed_modal(**values) -> tools_module.EmbedModal:
    modal = tools_module.EmbedModal(channel=_channel())
    modal.title_input._value = values.get("title", "お知らせ")
    modal.description_input._value = values.get("description", "本文")
    modal.color_input._value = values.get("color", "")
    modal.footer_input._value = values.get("footer", "")
    return modal


async def test_embed_modal_requires_manage_messages(bot):
    modal = _embed_modal()
    interaction = _interaction(db=bot.db, user=_member(administrator=False, permissions=discord.Permissions.none()))
    await modal.on_submit(interaction)
    embed = _sent_embed(interaction)
    assert "権限がありません" in embed.title
    assert modal.target_channel.send.await_count == 0


async def test_embed_modal_requires_the_author_to_be_able_to_post(bot):
    modal = _embed_modal()
    modal.target_channel = _channel(same_channel=False)
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert _sent_embed(interaction).title == "投稿できません"


async def test_embed_modal_reports_invalid_content(bot):
    modal = _embed_modal(title="", description="")
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert _sent_embed(interaction).title == "作成できません"


async def test_embed_modal_reports_a_failed_send(bot):
    modal = _embed_modal()
    modal.target_channel.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    embed = _sent_embed(interaction)
    assert "チャンネルの権限を確認してください" in (embed.description or "")


async def test_embed_modal_posts_and_records_the_message(bot, db):
    modal = _embed_modal(color="#5865F2", footer="フッター")
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    embed = _sent_embed(interaction)
    assert embed.title == "Embed を投稿しました"
    sent_embed = modal.target_channel.send.await_args.kwargs["embed"]
    assert sent_embed.title == "お知らせ"
    assert sent_embed.footer.text == "フッター"
    state = await view_state.get(db, MESSAGE_ID)
    assert state is not None and state.kind == "tools_embed_post"


async def test_embed_modal_on_error_explains_when_the_response_is_not_done(bot):
    modal = _embed_modal()
    interaction = _interaction(db=bot.db)
    await modal.on_error(interaction, RuntimeError("boom"))
    assert _sent_embed(interaction).title == "エラーが発生しました"


async def test_embed_modal_on_error_stays_silent_after_a_response(bot):
    modal = _embed_modal()
    interaction = _interaction(db=bot.db)
    interaction.response.is_done = lambda: True
    await modal.on_error(interaction, RuntimeError("boom"))
    interaction.response.send_message.assert_not_awaited()


# --- EmbedEditModal（編集フォームの送信） ---------------------------------


def _edit_modal() -> tools_module.EmbedEditModal:
    modal = tools_module.EmbedEditModal(channel=_channel(), message_id=MESSAGE_ID)
    modal.title_input._value = "新しいタイトル"
    modal.description_input._value = "新しい本文"
    modal.color_input._value = ""
    modal.footer_input._value = ""
    return modal


async def test_embed_edit_modal_requires_manage_messages(bot):
    modal = _edit_modal()
    interaction = _interaction(db=bot.db, user=_member(permissions=discord.Permissions.none()))
    await modal.on_submit(interaction)
    assert "権限がありません" in _sent_embed(interaction).title


async def test_embed_edit_modal_requires_channel_manage_permission(bot):
    modal = _edit_modal()
    modal.target_channel = _channel()
    modal.target_channel.permissions_for = MagicMock(
        return_value=_permissions(view_channel=True, manage_messages=False)
    )
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert "メッセージを管理する権限がありません" in (_sent_embed(interaction).description or "")


async def test_embed_edit_modal_reports_invalid_content(bot):
    modal = _edit_modal()
    modal.title_input._value = ""
    modal.description_input._value = ""
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert _sent_embed(interaction).title == "保存できません"


async def test_embed_edit_modal_reports_a_missing_message(bot):
    modal = _edit_modal()
    modal.target_channel.fetch_message = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message")
    )
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert "メッセージが見つかりません" in (_sent_embed(interaction).description or "")


async def test_embed_edit_modal_refuses_foreign_messages(bot):
    modal = _edit_modal()
    modal.target_channel.fetch_message = AsyncMock(return_value=SimpleNamespace(author=SimpleNamespace(id=1)))
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert "Bot が投稿した Embed だけ編集できます" in (_sent_embed(interaction).description or "")


async def test_embed_edit_modal_refuses_messages_without_a_record(bot, db):
    modal = _edit_modal()
    modal.target_channel.fetch_message = AsyncMock(return_value=SimpleNamespace(author=SimpleNamespace(id=999)))
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert "/embed` で投稿されたものではない" in (_sent_embed(interaction).description or "")


async def test_embed_edit_modal_reports_a_failed_edit(bot, db):
    await view_state.save(db, message_id=MESSAGE_ID, guild_id=GUILD, kind="tools_embed_post", payload={"channel_id": 0})
    message = SimpleNamespace(
        author=SimpleNamespace(id=999), edit=AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    )
    modal = _edit_modal()
    modal.target_channel.fetch_message = AsyncMock(return_value=message)
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert "時間をおいて再試行してください" in (_sent_embed(interaction).description or "")


async def test_embed_edit_modal_updates_the_message(bot, db):
    await view_state.save(db, message_id=MESSAGE_ID, guild_id=GUILD, kind="tools_embed_post", payload={"channel_id": 0})
    message = SimpleNamespace(author=SimpleNamespace(id=999), edit=AsyncMock())
    modal = _edit_modal()
    modal.target_channel.fetch_message = AsyncMock(return_value=message)
    interaction = _interaction(db=bot.db)
    await modal.on_submit(interaction)
    assert _sent_embed(interaction).title == "Embed を更新しました"
    assert message.edit.await_args.kwargs["embed"].title == "新しいタイトル"


async def test_embed_edit_modal_prefills_from_the_existing_embed():
    modal = tools_module.EmbedEditModal(channel=_channel(), message_id=MESSAGE_ID)
    modal.prefill(None)
    assert modal.title_input.default is None
    embed = discord.Embed(title="見出し", description="本文", color=discord.Color(0x5865F2))
    embed.set_footer(text="足元")
    modal.prefill(embed)
    assert modal.title_input.default == "見出し"
    assert modal.color_input.default == "#5865F2"
    assert modal.footer_input.default == "足元"


async def test_embed_edit_modal_on_error_explains_when_the_response_is_not_done(bot):
    modal = _edit_modal()
    interaction = _interaction(db=bot.db)
    await modal.on_error(interaction, RuntimeError("boom"))
    assert _sent_embed(interaction).title == "エラーが発生しました"


async def test_embed_edit_modal_on_error_stays_silent_after_a_response(bot):
    modal = _edit_modal()
    interaction = _interaction(db=bot.db)
    interaction.response.is_done = lambda: True
    await modal.on_error(interaction, RuntimeError("boom"))
    interaction.response.send_message.assert_not_awaited()


# --- EmbedOpenView（永続ボタン） ------------------------------------------


async def test_embed_open_view_requires_manage_messages(bot):
    view = tools_module.EmbedOpenView(_channel())
    interaction = _interaction(db=bot.db, user=_member(permissions=discord.Permissions.none()))
    await view.open_modal(interaction)
    assert "権限がありません" in _sent_embed(interaction).title
    interaction.response.send_modal.assert_not_awaited()


async def test_embed_open_view_restores_the_saved_channel_after_a_restart(bot, db):
    channel = _channel()
    await view_state.save(db, message_id=9001, guild_id=GUILD, kind="tools_embed", payload={"channel_id": CHANNEL_ID})
    view = tools_module.EmbedOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9001),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel)),
    )
    await view.open_modal(interaction)
    modal = interaction.response.send_modal.await_args.args[0]
    assert modal.target_channel is channel


async def test_embed_open_view_reports_a_deleted_saved_channel(bot, db):
    await view_state.save(db, message_id=9002, guild_id=GUILD, kind="tools_embed", payload={"channel_id": CHANNEL_ID})
    view = tools_module.EmbedOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9002),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=None)),
    )
    await view.open_modal(interaction)
    assert _sent_embed(interaction).title == "投稿先が見つかりません"


async def test_embed_open_view_requires_a_text_channel(bot):
    view = tools_module.EmbedOpenView()
    interaction = _interaction(db=bot.db, channel=MagicMock(spec=discord.VoiceChannel))
    await view.open_modal(interaction)
    assert "テキストチャンネルで実行してください" in (_sent_embed(interaction).description or "")


async def test_embed_open_view_requires_the_author_to_post(bot):
    view = tools_module.EmbedOpenView(_channel(same_channel=False))
    interaction = _interaction(db=bot.db)
    await view.open_modal(interaction)
    assert _sent_embed(interaction).title == "作成できません"


async def test_embed_open_view_opens_the_modal(bot):
    view = tools_module.EmbedOpenView(_channel())
    interaction = _interaction(db=bot.db)
    await view.open_modal(interaction)
    interaction.response.send_modal.assert_awaited_once()


# --- EmbedEditOpenView（プレフィックス用の編集ボタン） ---------------------


async def test_embed_edit_open_view_requires_manage_messages(bot):
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(db=bot.db, user=_member(permissions=discord.Permissions.none()))
    await view.open_modal(interaction)
    assert "権限がありません" in _sent_embed(interaction).title


async def test_embed_edit_open_view_ignores_a_call_without_a_message(bot):
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(db=bot.db, message=None)
    await view.open_modal(interaction)
    interaction.response.send_message.assert_not_awaited()


async def test_embed_edit_open_view_requires_a_recorded_message(bot, db):
    await view_state.save(db, message_id=9003, guild_id=GUILD, kind="tools_embed_edit", payload={})
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9003),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=_channel())),
    )
    await view.open_modal(interaction)
    assert "/embed edit <メッセージID>` からやり直してください" in (_sent_embed(interaction).description or "")


async def test_embed_edit_open_view_requires_channel_manage_permission(bot, db):
    await view_state.save(
        db,
        message_id=9004,
        guild_id=GUILD,
        kind="tools_embed_edit",
        payload={"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID},
    )
    channel = _channel()
    channel.permissions_for = MagicMock(return_value=_permissions(view_channel=True, manage_messages=False))
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9004),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel)),
    )
    await view.open_modal(interaction)
    assert "メッセージを管理する権限がありません" in (_sent_embed(interaction).description or "")


async def test_embed_edit_open_view_reports_a_missing_message(bot, db):
    await view_state.save(
        db,
        message_id=9005,
        guild_id=GUILD,
        kind="tools_embed_edit",
        payload={"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID},
    )
    channel = _channel()
    channel.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message"))
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9005),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel)),
    )
    await view.open_modal(interaction)
    assert "メッセージが見つかりません" in (_sent_embed(interaction).description or "")


async def test_embed_edit_open_view_refuses_foreign_messages(bot, db):
    await view_state.save(
        db,
        message_id=9006,
        guild_id=GUILD,
        kind="tools_embed_edit",
        payload={"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID},
    )
    channel = _channel()
    channel.fetch_message = AsyncMock(return_value=SimpleNamespace(author=SimpleNamespace(id=1)))
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9006),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel)),
    )
    await view.open_modal(interaction)
    assert "Bot が投稿した Embed だけ編集できます" in (_sent_embed(interaction).description or "")


async def test_embed_edit_open_view_refuses_messages_without_a_record(bot, db):
    await view_state.save(
        db,
        message_id=9007,
        guild_id=GUILD,
        kind="tools_embed_edit",
        payload={"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID},
    )
    channel = _channel()
    channel.fetch_message = AsyncMock(return_value=SimpleNamespace(author=SimpleNamespace(id=999)))
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9007),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel)),
    )
    await view.open_modal(interaction)
    assert "/embed` で投稿されたものではない" in (_sent_embed(interaction).description or "")


async def test_embed_edit_open_view_opens_the_modal_with_the_existing_content(bot, db):
    await view_state.save(
        db,
        message_id=9008,
        guild_id=GUILD,
        kind="tools_embed_edit",
        payload={"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID},
    )
    await view_state.save(
        db, message_id=MESSAGE_ID, guild_id=GUILD, kind="tools_embed_post", payload={"channel_id": CHANNEL_ID}
    )
    channel = _channel()
    message = SimpleNamespace(author=SimpleNamespace(id=999), embeds=[discord.Embed(title="古い", description="本文")])
    channel.fetch_message = AsyncMock(return_value=message)
    view = tools_module.EmbedEditOpenView()
    interaction = _interaction(
        db=bot.db,
        message=SimpleNamespace(id=9008),
        guild=SimpleNamespace(id=GUILD, get_channel=MagicMock(return_value=channel)),
    )
    await view.open_modal(interaction)
    modal = interaction.response.send_modal.await_args.args[0]
    assert type(modal).__name__ == "EmbedEditModal"
    assert modal.title_input.default == "古い"


# --- payload の読み取り（壊れた行で編集を許可しない） ---------------------


def test_payload_int_and_channel_id_treat_broken_values_conservatively():
    assert tools_module._payload_int(True) == 0
    assert tools_module._payload_int(12.9) == 0
    assert tools_module._payload_int(" 42 ") == 42
    assert tools_module._payload_int("²") == 0
    assert tools_module._payload_int(object()) == 0
    assert tools_module._payload_channel_id(None) == 0
    assert tools_module._payload_channel_id(True) is None
    assert tools_module._payload_channel_id("abc") is None
    assert tools_module._payload_channel_id("7") == 7


async def test_editable_message_refuses_an_unreadable_channel_record(bot, db):
    await view_state.save(
        db, message_id=MESSAGE_ID, guild_id=GUILD, kind="tools_embed_post", payload={"channel_id": "abc"}
    )
    allowed, reason = await tools_module._editable_message(bot.db, CHANNEL_ID, MESSAGE_ID)
    assert allowed is False
    assert "投稿元を読み取れない" in reason


async def test_editable_message_allows_records_from_another_channel_without_a_channel_id(bot, db):
    await view_state.save(db, message_id=MESSAGE_ID, guild_id=GUILD, kind="tools_embed_post", payload={})
    allowed, reason = await tools_module._editable_message(bot.db, CHANNEL_ID, MESSAGE_ID)
    assert allowed is True
    assert reason == ""


def test_can_post_and_can_manage_reject_non_members():
    channel = _channel()
    assert tools_module._can_post(channel, SimpleNamespace()) is False
    assert tools_module._can_manage(channel, SimpleNamespace()) is False
