"""ロールパネルの UX 改善（専用ID・選択式・編集・再生成・削除）の回帰テスト。

Discord へは接続せず、Cog の UI ハンドラを偽の Interaction / Guild で直接呼ぶ。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.rolepanel import PanelTextModal, RolePanel, panel_embed
from services import rolepanel


# --------------------------------------------------------------------------- #
# 偽の Discord オブジェクト
# --------------------------------------------------------------------------- #
class _Positioned:
    """`>=` 比較（階層判定）ができるロール。"""

    def __init__(self, position: int, name: str) -> None:
        self.position = position
        self.name = name


def _role(role_id: int = 50, *, position: int = 10, permissions=None) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = f"ロール{role_id}"
    role.mention = f"<@&{role_id}>"
    role.position = position
    role.managed = False
    role.is_default.return_value = False
    role.permissions = permissions if permissions is not None else discord.Permissions.none()
    return role


def _member(member_id: int = 7, *, top_position: int = 30) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.top_role = _Positioned(top_position, "実行者")
    member.guild = SimpleNamespace(owner_id=1)
    member.roles = []
    return member


def _guild(roles: list[MagicMock], *, channels: list | None = None, bot_position: int = 50) -> MagicMock:
    guild = MagicMock()
    guild.id = 1
    guild.owner_id = 1
    me = MagicMock(spec=discord.Member)
    me.id = 999
    me.top_role = _Positioned(bot_position, "Bot")
    me.guild_permissions = SimpleNamespace(manage_roles=True, send_messages=True)
    guild.me = me
    guild.default_role = SimpleNamespace(permissions=SimpleNamespace(view_channel=True))
    guild.channels = channels or []
    guild.roles = roles
    guild.get_role = lambda role_id: next((role for role in roles if role.id == role_id), None)
    guild.get_channel = lambda channel_id: next((c for c in guild.channels if c.id == channel_id), None)
    return guild


def _channel(channel_id: int = 2, *, sent_message_id: int = 987654321098765432) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.name = "general"
    sent = MagicMock(spec=discord.Message)
    sent.id = sent_message_id
    sent.edit = AsyncMock()
    sent.delete = AsyncMock()
    channel.send = AsyncMock(return_value=sent)
    channel.partials: dict[int, MagicMock] = {}

    def partial(message_id: int) -> MagicMock:
        if message_id not in channel.partials:
            message = MagicMock(spec=discord.Message)
            message.id = message_id
            message.edit = AsyncMock()
            message.delete = AsyncMock()
            channel.partials[message_id] = message
        return channel.partials[message_id]

    channel.get_partial_message = partial
    return channel


def _interaction(*, user: MagicMock, guild: MagicMock, db, done: bool = False, data: dict | None = None):
    response = SimpleNamespace(
        is_done=lambda: done,
        defer=AsyncMock(),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        send_modal=AsyncMock(),
    )
    return SimpleNamespace(
        user=user,
        guild=guild,
        client=SimpleNamespace(db=db),
        data=data or {},
        response=response,
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
        message=None,
    )


def _ctx(*, guild: MagicMock, channel: MagicMock, author: MagicMock):
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        author=author,
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
        interaction=None,
    )


def _button(view: discord.ui.View, label: str) -> discord.ui.Button:
    for item in view.children:
        if isinstance(item, discord.ui.Button) and item.label == label:
            return item
    raise AssertionError(f"ボタンが見つかりません: {label}")


def _role_select(view: discord.ui.View) -> discord.ui.RoleSelect:
    for item in view.children:
        if isinstance(item, discord.ui.RoleSelect):
            return item
    raise AssertionError("RoleSelect が見つかりません")


# --------------------------------------------------------------------------- #
# 表示（専用ID）
# --------------------------------------------------------------------------- #
def test_panel_embed_shows_short_id_in_footer():
    panel = rolepanel.RolePanel(message_id=1, guild_id=1, channel_id=2, title="色", short_id=3)
    guild = SimpleNamespace(get_role=lambda role_id: None)
    embed = panel_embed(panel, guild)
    assert embed.footer.text == "パネルID: 3"


# --------------------------------------------------------------------------- #
# create: RoleSelect で選んで作成（確定時に再検証）
# --------------------------------------------------------------------------- #
async def test_create_view_confirm_publishes_panel_with_selected_roles(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    guild = _guild([role])
    channel = _channel()
    member = _member()
    view = cog._build_create_view(
        guild=guild, channel=channel, title="色ロール", description="好きな色", mode="multi", owner_id=member.id
    )

    select = _role_select(view)
    await select.callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))
    confirm = _button(view, "このロールで作成")
    interaction = _interaction(user=member, guild=guild, db=bot.db, done=True)
    await confirm.callback(interaction)

    channel.send.assert_awaited_once()
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "作成しました" in embed.title

    stored = await rolepanel.get_panel_by_short_id(bot.db, 1, 1)
    assert stored is not None
    assert stored.role_ids == [50]
    assert stored.message_id == channel.send.return_value.id
    # 投稿したパネルに専用IDの footer と永続 View が付く。
    edit_kwargs = channel.send.return_value.edit.await_args.kwargs
    assert edit_kwargs["embed"].footer.text == "パネルID: 1"
    assert edit_kwargs["view"].timeout is None


async def test_create_view_revalidates_role_that_became_dangerous(bot):
    """セレクト表示後に危険な権限が付いたロールは、作成ボタンの時点で拒否する（シロ指摘）。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    guild = _guild([role])
    channel = _channel()
    member = _member()
    view = cog._build_create_view(
        guild=guild, channel=channel, title="危険", description="", mode="multi", owner_id=member.id
    )
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    # 選択したあとで、そのロールに管理者権限が付いた。
    role.permissions = discord.Permissions(administrator=True)

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "このロールで作成").callback(interaction)

    channel.send.assert_not_awaited()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "危険な権限" in embed.description
    assert await rolepanel.get_panel_by_short_id(bot.db, 1, 1) is None


async def test_create_view_rejects_other_users_and_empty_selection(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    guild = _guild([_role(50)])
    channel = _channel()
    owner = _member(7)
    view = cog._build_create_view(
        guild=guild, channel=channel, title="色", description="", mode="multi", owner_id=owner.id
    )

    stranger = _interaction(user=_member(8), guild=guild, db=bot.db)
    await _button(view, "このロールで作成").callback(stranger)
    embed = stranger.response.send_message.await_args.kwargs["embed"]
    assert "実行した人だけ" in embed.description
    channel.send.assert_not_awaited()


# --------------------------------------------------------------------------- #
# edit: モード変更・ロール入れ替え・Modal
# --------------------------------------------------------------------------- #
async def _make_panel(bot, *, mode: str = "multi", role_ids: list[int] | None = None, title: str = "色"):
    return await rolepanel.create_panel(
        bot.db,
        message_id=110000000000000001,
        guild_id=1,
        channel_id=2,
        title=title,
        description="説明",
        mode=mode,
        role_ids=role_ids or [50],
    )


async def test_edit_view_switches_mode_and_updates_panel_message(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "1 つだけ選べる").callback(interaction)

    stored = await rolepanel.get_panel_by_short_id(bot.db, 1, panel.short_id)
    assert stored is not None and stored.mode == "single"
    assert stored.short_id == panel.short_id
    # 元メッセージは即座に更新され、専用IDが保たれる。
    edit_kwargs = channel.partials[panel.message_id].edit.await_args.kwargs
    assert edit_kwargs["embed"].footer.text == f"パネルID: {panel.short_id}"
    assert edit_kwargs["view"].timeout is None
    embed = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "`single`" in embed.fields[-1].value


async def test_edit_view_replaces_roles_with_role_select(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    old_role = _role(50)
    new_role = _role(60)
    channel = _channel()
    guild = _guild([old_role, new_role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)
    interaction = _interaction(user=member, guild=guild, db=bot.db, data={"values": ["60"]})
    await _role_select(view).callback(interaction)

    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.role_ids == [60]
    channel.partials[panel.message_id].edit.assert_awaited()


async def test_edit_view_rejects_role_that_became_reserved(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot, mode="single")
    # パネル作成後に、このロールが管理者/Mod ロールへ指定された（旧データ・直接保存を想定）。
    await bot.db.write("INSERT INTO guild_settings (guild_id, admin_role_ids, updated_at) VALUES (1, '[50]', 'now')")

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "複数選べる").callback(interaction)

    embed = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "管理者/Mod ロール" in embed.description
    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.mode == "single"  # 変更されていない


async def test_edit_view_modal_updates_title_and_description(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)
    open_interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(open_interaction)
    modal: PanelTextModal = open_interaction.response.send_modal.await_args.args[0]
    assert modal.guild is guild

    modal.title_input._value = "新しいタイトル"
    modal.description_input._value = "新しい説明"
    submit = _interaction(user=member, guild=guild, db=bot.db)
    await modal.on_submit(submit)

    stored = await rolepanel.get_panel_by_short_id(bot.db, 1, panel.short_id)
    assert stored is not None
    assert stored.title == "新しいタイトル" and stored.description == "新しい説明"
    assert stored.mode == "multi" and stored.role_ids == [50]
    channel.partials[panel.message_id].edit.assert_awaited()
    embed = submit.response.edit_message.await_args.kwargs["embed"]
    assert "新しいタイトル" in embed.description


async def test_edit_view_rejects_empty_title_in_modal(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    guild = _guild([_role(50)])
    channel = _channel()
    guild.channels = [channel]
    member = _member()
    panel = await _make_panel(bot)

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(interaction)
    modal: PanelTextModal = interaction.response.send_modal.await_args.args[0]
    modal.title_input._value = "   "

    submit = _interaction(user=member, guild=guild, db=bot.db)
    await modal.on_submit(submit)
    assert submit.response.send_message.await_args.kwargs["ephemeral"] is True
    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.title == "色"


# --------------------------------------------------------------------------- #
# repost / delete
# --------------------------------------------------------------------------- #
async def test_repost_keeps_short_id_and_deletes_old_message(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)

    ctx = _ctx(guild=guild, channel=channel, author=member)
    await cog.repost.callback(cog, ctx, str(panel.short_id), None)

    stored = await rolepanel.get_panel_by_short_id(bot.db, 1, panel.short_id)
    assert stored is not None
    assert stored.message_id == channel.send.return_value.id
    assert stored.channel_id == channel.id
    # 旧メッセージは削除を試みる。
    channel.partials[panel.message_id].delete.assert_awaited()
    embed = ctx.reply.await_args.kwargs["embed"]
    assert f"`{panel.short_id}`" in embed.description


async def test_repost_unknown_panel_reports_error(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())

    await cog.repost.callback(cog, ctx, "99", None)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "パネルが見つかりません" in embed.title
    channel.send.assert_not_awaited()


async def test_delete_view_confirms_and_removes_panel(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)

    view = cog._build_delete_view(guild=guild, panel=panel, owner_id=member.id)
    stranger = _interaction(user=_member(8), guild=guild, db=bot.db)
    await _button(view, "削除する").callback(stranger)
    assert await rolepanel.get_panel(bot.db, panel.message_id) is not None
    assert "実行した人だけ" in stranger.response.send_message.await_args.kwargs["embed"].description

    interaction = _interaction(user=member, guild=guild, db=bot.db, done=True)
    await _button(view, "削除する").callback(interaction)

    assert await rolepanel.get_panel(bot.db, panel.message_id) is None
    channel.partials[panel.message_id].delete.assert_awaited()
    assert "削除しました" in interaction.edit_original_response.await_args.kwargs["embed"].title


async def test_delete_view_cancel_keeps_panel(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)

    view = cog._build_delete_view(guild=guild, panel=panel, owner_id=member.id)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "キャンセル").callback(interaction)
    assert await rolepanel.get_panel(bot.db, panel.message_id) is not None
    assert "キャンセル" in interaction.response.edit_message.await_args.kwargs["embed"].title


# --------------------------------------------------------------------------- #
# オートコンプリート
# --------------------------------------------------------------------------- #
async def test_panel_autocomplete_lists_short_id_and_title(bot):
    from cogs.rolepanel import panel_autocomplete

    await _make_panel(bot, title="色ロール")
    interaction = SimpleNamespace(guild=SimpleNamespace(id=1), client=SimpleNamespace(db=bot.db))

    choices = await panel_autocomplete(interaction, "")
    assert [choice.value for choice in choices] == ["1"]
    assert choices[0].name == "1: 色ロール"

    assert [choice.value for choice in await panel_autocomplete(interaction, "色")] == ["1"]
    assert await panel_autocomplete(interaction, "ない") == []


async def test_panel_autocomplete_without_guild_returns_empty(bot):
    from cogs.rolepanel import panel_autocomplete

    interaction = SimpleNamespace(guild=None, client=SimpleNamespace(db=bot.db))
    assert await panel_autocomplete(interaction, "") == []


def test_panel_text_modal_has_expected_inputs():
    panel = rolepanel.RolePanel(message_id=1, guild_id=1, channel_id=2, title="色", description="説明", short_id=2)
    modal = PanelTextModal(SimpleNamespace(), panel, save=AsyncMock())
    assert modal.title_input.default == "色"
    assert modal.description_input.default == "説明"
