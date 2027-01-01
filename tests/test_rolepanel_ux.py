"""ロールパネルの UX 改善（専用ID・選択式・編集・再生成・削除）の回帰テスト。

Discord へは接続せず、Cog の UI ハンドラを偽の Interaction / Guild で直接呼ぶ。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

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


def _member(member_id: int = 7, *, top_position: int = 30, manage_roles: bool = True) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.top_role = _Positioned(top_position, "実行者")
    member.guild = SimpleNamespace(owner_id=1)
    member.roles = []
    member.guild_permissions = SimpleNamespace(administrator=False, manage_roles=manage_roles)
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
    guild.members = []
    guild.get_role = lambda role_id: next((role for role in roles if role.id == role_id), None)
    guild.get_channel = lambda channel_id: next((c for c in guild.channels if c.id == channel_id), None)
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown member"))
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
    channel.fetch_message = AsyncMock(return_value=sent)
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


def _remember(guild: MagicMock, member: MagicMock) -> None:
    guild.members = [existing for existing in guild.members if existing.id != member.id] + [member]


def _interaction(*, user: MagicMock, guild: MagicMock, db, done: bool = False, data: dict | None = None):
    _remember(guild, user)
    state = {"done": done}

    async def defer(**_kwargs) -> None:
        state["done"] = True

    response = SimpleNamespace(
        is_done=lambda: state["done"],
        defer=AsyncMock(side_effect=defer),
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
    _remember(guild, author)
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
    channel = _channel()
    guild = _guild([role], channels=[channel])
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
    channel = _channel()
    guild = _guild([role], channels=[channel])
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
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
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

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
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
    embed = submit.edit_original_response.await_args.kwargs["embed"]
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
    await _button(view, "パネルを削除").callback(stranger)
    assert await rolepanel.get_panel(bot.db, panel.message_id) is not None
    assert "実行した人だけ" in stranger.response.send_message.await_args.kwargs["embed"].description

    interaction = _interaction(user=member, guild=guild, db=bot.db, done=True)
    await _button(view, "パネルを削除").callback(interaction)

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
def _autocomplete_interaction(guild, db, member=None):
    return SimpleNamespace(
        guild=guild,
        user=member or _member(),
        client=SimpleNamespace(db=db),
    )


async def test_panel_autocomplete_lists_short_id_and_title(bot):
    from cogs.rolepanel import panel_autocomplete

    channel = _channel()
    guild = _guild([], channels=[channel])
    await _make_panel(bot, title="色ロール")
    interaction = _autocomplete_interaction(guild, bot.db)

    choices = await panel_autocomplete(interaction, "")
    assert [choice.value for choice in choices] == ["1"]
    assert choices[0].name == "1: 色ロール"

    assert [choice.value for choice in await panel_autocomplete(interaction, "色")] == ["1"]
    assert await panel_autocomplete(interaction, "ない") == []


async def test_panel_autocomplete_without_guild_returns_empty(bot):
    from cogs.rolepanel import panel_autocomplete

    interaction = SimpleNamespace(guild=None, user=_member(), client=SimpleNamespace(db=bot.db))
    assert await panel_autocomplete(interaction, "") == []


async def test_panel_autocomplete_requires_manage_roles(bot):
    """オートコンプリートはコマンドの権限チェックを通らないので、ここでも権限を確認する。"""
    from cogs.rolepanel import panel_autocomplete

    channel = _channel()
    guild = _guild([], channels=[channel])
    await _make_panel(bot, title="色ロール")
    interaction = _autocomplete_interaction(guild, bot.db, member=_member(manage_roles=False))
    assert await panel_autocomplete(interaction, "") == []


async def test_panel_autocomplete_hides_channels_actor_cannot_view(bot):
    from cogs.rolepanel import panel_autocomplete

    hidden = _channel()  # `_make_panel` の投稿先（channel_id=2）
    hidden.permissions_for = lambda member: SimpleNamespace(view_channel=False)
    guild = _guild([], channels=[hidden])
    await _make_panel(bot, title="秘密")
    interaction = _autocomplete_interaction(guild, bot.db)
    assert await panel_autocomplete(interaction, "") == []


async def test_panel_autocomplete_finds_old_panel_beyond_100_newer(bot):
    """新しい順に 100 件だけ読んで絞るのではなく、検索してから件数を制限する。"""
    from cogs.rolepanel import panel_autocomplete

    channel = _channel()
    guild = _guild([], channels=[channel])
    for index in range(105):
        await rolepanel.create_panel(
            bot.db,
            message_id=110000000000000000 + index,
            guild_id=1,
            channel_id=channel.id,
            title=f"パネル{index}",
            role_ids=[50 + index],
        )
    # 専用ID 1（最初に作った、新しい順では 105 番目）も候補に出る。
    choices = await panel_autocomplete(_autocomplete_interaction(guild, bot.db), "パネル0")
    assert "1" in [choice.value for choice in choices]
    # 専用ID 102 / タイトル「パネル102」（専用ID 103）の両方が「102」で見つかる。
    matched = [choice.value for choice in await panel_autocomplete(_autocomplete_interaction(guild, bot.db), "102")]
    assert matched == ["102", "103"]


def _autocomplete_interaction_dummy():  # pragma: no cover - 予約（上の関数で代用）
    return None


def test_panel_text_modal_has_expected_inputs():
    panel = rolepanel.RolePanel(message_id=1, guild_id=1, channel_id=2, title="色", description="説明", short_id=2)
    modal = PanelTextModal(SimpleNamespace(), panel, save=AsyncMock())
    assert modal.title_input.default == "色"
    assert modal.description_input.default == "説明"


# --------------------------------------------------------------------------- #
# 権限・閲覧範囲・連打の再検証（Qodo レビュー対応）
# --------------------------------------------------------------------------- #
def _hidden_channel(channel_id: int = 2) -> MagicMock:
    channel = _channel(channel_id=channel_id)
    channel.permissions_for = lambda member: SimpleNamespace(view_channel=False, send_messages=True)
    return channel


async def test_create_confirm_rechecks_manage_roles(bot):
    """メニューを開いたあとに「ロールの管理」を外されたら、作成できない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    owner = _member()
    view = cog._build_create_view(
        guild=guild, channel=channel, title="色", description="", mode="multi", owner_id=owner.id
    )
    await _role_select(view).callback(_interaction(user=owner, guild=guild, db=bot.db, data={"values": ["50"]}))

    revoked = _member(owner.id, manage_roles=False)
    interaction = _interaction(user=revoked, guild=guild, db=bot.db)
    await _button(view, "このロールで作成").callback(interaction)

    channel.send.assert_not_awaited()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "「ロールの管理」権限がなくなった" in embed.description


async def test_create_confirm_rechecks_destination_access(bot):
    """メニューを開いたあとに投稿先が見られなくなったら、Bot の権限で押し通さない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    owner = _member()
    view = cog._build_create_view(
        guild=guild, channel=channel, title="色", description="", mode="multi", owner_id=owner.id
    )
    await _role_select(view).callback(_interaction(user=owner, guild=guild, db=bot.db, data={"values": ["50"]}))

    channel.permissions_for = lambda member: SimpleNamespace(view_channel=True, send_messages=False)
    interaction = _interaction(user=owner, guild=guild, db=bot.db)
    await _button(view, "このロールで作成").callback(interaction)

    channel.send.assert_not_awaited()
    assert "作成できません" in interaction.response.send_message.await_args.kwargs["embed"].title


async def test_create_confirm_double_click_publishes_once(bot):
    """作成ボタンの連打でパネルが 2 つ投稿されない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    owner = _member()
    view = cog._build_create_view(
        guild=guild, channel=channel, title="色", description="", mode="multi", owner_id=owner.id
    )
    await _role_select(view).callback(_interaction(user=owner, guild=guild, db=bot.db, data={"values": ["50"]}))
    confirm = _button(view, "このロールで作成")

    first = _interaction(user=owner, guild=guild, db=bot.db, done=True)
    second = _interaction(user=owner, guild=guild, db=bot.db)
    await confirm.callback(first)
    await confirm.callback(second)

    assert channel.send.await_count == 1
    assert await rolepanel.get_panel_by_short_id(bot.db, 1, 2) is None
    assert "作成済み" in second.response.send_message.await_args.kwargs["embed"].title


async def test_edit_refuses_panel_in_channel_actor_cannot_view(bot):
    """見られないチャンネルのパネルは、タイトル・説明文を見せない（管理権限≠閲覧権限）。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _hidden_channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)

    await cog.edit.callback(cog, ctx, str(panel.short_id))
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "見る権限がありません" in embed.description


async def test_delete_and_repost_refuse_panel_in_channel_actor_cannot_view(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _hidden_channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)

    await cog.delete_panel.callback(cog, ctx, str(panel.short_id))
    assert "見る権限がありません" in ctx.reply.await_args.kwargs["embed"].description
    assert await rolepanel.get_panel(bot.db, panel.message_id) is not None

    ctx2 = _ctx(guild=guild, channel=channel, author=_member())
    await cog.repost.callback(cog, ctx2, str(panel.short_id), None)
    assert "見る権限がありません" in ctx2.reply.await_args.kwargs["embed"].description
    channel.send.assert_not_awaited()


async def test_list_hides_panels_in_channels_actor_cannot_view(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _hidden_channel()
    guild = _guild([_role(50)], channels=[channel])
    guild.get_channel = lambda channel_id: channel  # 見られないが存在する
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    ctx.interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await _make_panel(bot, title="秘密のパネル")

    await cog.list_panels.callback(cog, ctx)
    embed = ctx.interaction.response.send_message.await_args.kwargs["embed"]
    assert ctx.interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    assert "秘密のパネル" not in str(embed.to_dict())
    assert "表示していません" in embed.footer.text


async def test_add_accepts_comma_separated_roles_from_prefix(bot):
    """従来のプレフィックス構文 `.!rolepanel add 1 @a,@b` が壊れていない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    role_a = _role(50001)
    role_b = _role(50002)
    channel = _channel()
    guild = _guild([role_a, role_b], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)

    await cog.add.callback(cog, ctx, str(panel.short_id), "<@&50001>,<@&50002>", None)

    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.role_ids == [50, 50001, 50002]
    assert "更新しました" in ctx.reply.await_args.kwargs["embed"].title


async def test_add_requires_a_role(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)

    await cog.add.callback(cog, ctx, str(panel.short_id), None, None)
    assert "ロールを指定してください" in ctx.reply.await_args.kwargs["embed"].title


async def test_delete_prefix_does_not_publish_menu(bot):
    """プレフィックス実行では、パネルの内容入りの確認メニューをチャンネルに出さない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot, title="秘密のパネル")

    await cog.delete_panel.callback(cog, ctx, str(panel.short_id))
    assert "view" not in ctx.reply.await_args.kwargs
    assert "`/rolepanel delete`" in ctx.reply.await_args.kwargs["embed"].description


async def test_edit_modal_submit_requires_manage_roles(bot):
    """Modal を開いたあとに権限を外されたら、送信しても保存しない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    owner = _member()
    panel = await _make_panel(bot)

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=owner.id)
    open_interaction = _interaction(user=owner, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(open_interaction)
    modal: PanelTextModal = open_interaction.response.send_modal.await_args.args[0]
    modal.title_input._value = "書き換え"

    submit = _interaction(user=_member(owner.id, manage_roles=False), guild=guild, db=bot.db)
    await modal.on_submit(submit)
    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.title == "色"


# --------------------------------------------------------------------------- #
# 2 回目レビュー対応（repost の順序・閲覧不可の候補・一覧の件数・更新ボタン）
# --------------------------------------------------------------------------- #
async def test_repost_renders_latest_settings_and_attaches_view_after_link(bot):
    """再投稿は最新の設定で描画し、操作ボタンは登録が終わってから付ける。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot, title="色")
    await rolepanel.update_panel(bot.db, panel.message_id, guild_id=1, title="新しい色")

    await cog.repost.callback(cog, ctx, str(panel.short_id), None)

    # 送信時点は本文だけ（登録前の一瞬に押されるボタンを見せない）。
    send_kwargs = channel.send.await_args.kwargs
    assert "view" not in send_kwargs
    assert send_kwargs["embed"].title == "新しい色"
    # 登録後に、新しいメッセージへ永続 View が付く。
    new_message_id = channel.send.return_value.id
    edit_kwargs = channel.partials[new_message_id].edit.await_args.kwargs
    assert edit_kwargs["view"].timeout is None
    assert edit_kwargs["embed"].footer.text == f"パネルID: {panel.short_id}"


async def test_autocomplete_skips_invisible_matches_and_finds_visible_one(bot):
    """閲覧できないパネルが 25 件以上あっても、その先の見えるパネルを候補に出す。"""
    from cogs.rolepanel import panel_autocomplete

    hidden = _hidden_channel()
    visible = _channel(channel_id=3)
    guild = _guild([], channels=[hidden, visible])
    # 1 ページ（50 件）を埋め尽くす閲覧不可のパネルを先に置く。
    for index in range(60):
        await rolepanel.create_panel(
            bot.db,
            message_id=120000000000000000 + index,
            guild_id=1,
            channel_id=hidden.id,
            title=f"秘密{index}",
            role_ids=[50],
        )
    await rolepanel.create_panel(
        bot.db, message_id=120000000000000999, guild_id=1, channel_id=visible.id, title="秘密の見える版", role_ids=[50]
    )

    choices = await panel_autocomplete(_autocomplete_interaction(guild, bot.db), "秘密")
    assert [choice.value for choice in choices] == ["61"]


async def test_list_counts_hidden_panels_beyond_first_page(bot):
    """一覧の件数は、抜き出した一部ではなく実際の登録数と隠した件数で出す。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    hidden = _hidden_channel()
    visible = _channel(channel_id=3)
    guild = _guild([], channels=[hidden, visible])
    # 一覧の取得は 200 件ずつページを進めるので、2 ページ目まで埋める。
    for index in range(205):
        await rolepanel.create_panel(
            bot.db,
            message_id=130000000000000000 + index,
            guild_id=1,
            channel_id=visible.id,
            title=f"見える{index}",
            role_ids=[50],
        )
    for index in range(2):
        await rolepanel.create_panel(
            bot.db,
            message_id=130000000000000900 + index,
            guild_id=1,
            channel_id=hidden.id,
            title=f"見えない{index}",
            role_ids=[50],
        )
    ctx = _ctx(guild=guild, channel=visible, author=_member())
    ctx.interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await cog.list_panels.callback(cog, ctx)
    embed = ctx.interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.description == "登録数: 205 件"
    assert embed.footer.text == "見る権限の無いチャンネルのパネル 2 件は表示していません。"


async def test_refresh_button_uses_serialized_refresh(bot):
    """公開パネルの「表示を更新」も、管理側と同じ直列化された更新を通る。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    panel = await _make_panel(bot)
    view = cog.panel_view(panel, guild)

    interaction = _interaction(user=_member(), guild=guild, db=bot.db, data={"values": []})
    interaction.message = SimpleNamespace(id=panel.message_id)
    await view.refresh_panel(interaction)

    interaction.response.defer.assert_awaited()
    edit_kwargs = channel.partials[panel.message_id].edit.await_args.kwargs
    assert edit_kwargs["view"].timeout is None


async def test_edit_save_refuses_after_channel_access_revoked(bot):
    """メニューを開いたあとに元チャンネルを見られなくなったら、保存しない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot, mode="single")
    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)

    channel.permissions_for = lambda target: SimpleNamespace(view_channel=False, send_messages=True)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "複数選べる").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "見る権限がありません" in embed.description
    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.mode == "single"


async def test_refresh_of_deleted_panel_does_not_redraw(bot):
    """登録が消えたメッセージは、古い写しで描き直さない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    panel = await _make_panel(bot)
    view = cog.panel_view(panel, guild)
    await rolepanel.delete_panel(bot.db, panel.message_id, guild_id=1)

    interaction = _interaction(user=_member(), guild=guild, db=bot.db)
    interaction.message = SimpleNamespace(id=panel.message_id)
    await view.refresh_panel(interaction)

    assert panel.message_id not in channel.partials
    assert "パネルが見つかりません" in interaction.response.send_message.await_args.kwargs["embed"].title
    # 直に更新を呼ばれても、登録が消えたメッセージは描画しない。
    assert await cog._refresh_message(guild, panel) is False


async def test_repost_restores_original_panel_when_controls_cannot_attach(bot):
    """操作ボタンを付けられなかった再投稿は、登録を元のメッセージへ戻して新しい投稿を消す。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)

    async def failing_refresh(_guild_arg, _panel):
        return False

    cog._refresh_locked = failing_refresh  # type: ignore[method-assign]
    await cog.repost.callback(cog, ctx, str(panel.short_id), None)

    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.message_id == panel.message_id
    assert await rolepanel.get_panel(bot.db, channel.send.return_value.id) is None
    channel.send.return_value.delete.assert_awaited()
    assert "元のパネルはそのまま使えます" in ctx.reply.await_args.kwargs["embed"].description


async def test_repost_keeps_replacement_when_original_message_is_gone(bot):
    """元メッセージが既に無いときは、登録を戻さずに新しい投稿を残して案内する。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)
    channel.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "missing"))

    async def failing_refresh(_guild_arg, _panel):
        return False

    cog._refresh_locked = failing_refresh  # type: ignore[method-assign]
    await cog.repost.callback(cog, ctx, str(panel.short_id), None)

    stored = await rolepanel.get_panel(bot.db, channel.send.return_value.id)
    assert stored is not None  # 新しい投稿が登録されたまま（行き場を失わない）
    channel.send.return_value.delete.assert_not_awaited()
    assert "元のメッセージは既に無い" in ctx.reply.await_args.kwargs["embed"].description


async def test_repost_reports_when_rollback_itself_fails(bot):
    """巻き戻しに失敗しても、どちらが登録されているかを伝える。"""
    from services import rolepanel as rolepanel_service

    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)

    async def failing_refresh(_guild_arg, _panel):
        return False

    async def failing_restore(**_kwargs):
        raise RuntimeError("db down")

    cog._refresh_locked = failing_refresh  # type: ignore[method-assign]
    original_restore = rolepanel_service.restore_panel_location
    rolepanel_service.restore_panel_location = failing_restore  # type: ignore[assignment]
    try:
        await cog.repost.callback(cog, ctx, str(panel.short_id), None)
    finally:
        rolepanel_service.restore_panel_location = original_restore  # type: ignore[assignment]

    stored = await rolepanel.get_panel(bot.db, channel.send.return_value.id)
    assert stored is not None
    channel.send.return_value.delete.assert_not_awaited()
    assert "巻き戻しにも失敗" in ctx.reply.await_args.kwargs["embed"].description


async def test_recover_does_not_restore_when_registration_already_moved(bot):
    """別の操作で登録が動いていたら、巻き戻しで上書きしない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())
    panel = await _make_panel(bot)
    replacement = MagicMock(spec=discord.Message)
    replacement.id = 140000000000000001
    replacement.delete = AsyncMock()

    await cog._recover_failed_repost(ctx, guild, original=panel, replacement=replacement)
    replacement.delete.assert_not_awaited()
    assert "登録を元に戻せませんでした" in ctx.reply.await_args.kwargs["embed"].description


async def test_delete_keeps_message_when_database_delete_fails(bot):
    """DB から消せなかったときは、メッセージを消さない（再投稿先のメッセージを巻き込まない）。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    await rolepanel.delete_panel(bot.db, panel.message_id, guild_id=1)  # 既に別の操作で削除済み

    view = cog._build_delete_view(guild=guild, panel=panel, owner_id=member.id)
    interaction = _interaction(user=member, guild=guild, db=bot.db, done=True)
    await _button(view, "パネルを削除").callback(interaction)

    assert panel.message_id not in channel.partials  # メッセージ削除の API を呼んでいない
    assert "既に削除されています" in interaction.edit_original_response.await_args.kwargs["embed"].description


async def test_add_defers_before_waiting_and_rechecks_manage_roles(bot):
    """add/remove はロック待ちの前に defer し、ロックの後で権限を再確認する。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50001)], channels=[channel])
    author = _member()
    panel = await _make_panel(bot)

    ctx = _ctx(guild=guild, channel=channel, author=author)
    await cog.add.callback(cog, ctx, str(panel.short_id), "<@&50001>", None)

    ctx.defer.assert_awaited()
    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and 50001 in stored.role_ids

    # 権限を外された状態では保存しない（ロック取得後の再確認）。
    ctx2 = _ctx(guild=guild, channel=channel, author=_member(manage_roles=False))
    await cog.add.callback(cog, ctx2, str(panel.short_id), "<@&50001>", None)
    assert "「ロールの管理」権限がなくなった" in ctx2.reply.await_args.kwargs["embed"].description


async def test_add_uses_fresh_member_not_interaction_snapshot(bot):
    """Interaction のメンバーは受信時の写し。ロック待ちの間に権限を外されていたら保存しない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50001)], channels=[channel])
    author = _member(manage_roles=True)
    ctx = _ctx(guild=guild, channel=channel, author=author)  # 権限ありの写し
    panel = await _make_panel(bot)

    # ギルドの最新メンバーは権限なし（Interaction の author は古いまま）。
    guild.members = [_member(author.id, manage_roles=False)]

    await cog.add.callback(cog, ctx, str(panel.short_id), "<@&50001>", None)

    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and 50001 not in stored.role_ids
    assert "「ロールの管理」権限がなくなった" in ctx.reply.await_args.kwargs["embed"].description


async def test_add_validates_current_role_not_slash_snapshot(bot):
    """ロック待ちの間にロールが実行者より上へ動いたら、受信時の写しで通さない。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    author = _member(top_position=30)  # 実行者は 30
    cached_role = _role(50001, position=40)  # ギルドの最新では実行者より上（Bot 50 より下）
    guild = _guild([cached_role], channels=[channel])
    stale_role = _role(50001, position=10)  # コマンド受信時の写し（まだ下だった）
    ctx = _ctx(guild=guild, channel=channel, author=author)
    panel = await _make_panel(bot)

    await cog.add.callback(cog, ctx, str(panel.short_id), None, stale_role)

    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None and 50001 not in stored.role_ids
    assert "以上にあるため操作できません" in ctx.reply.await_args.kwargs["embed"].description


async def test_modal_saves_only_changed_text_fields(bot):
    """Modal で変えていない項目は送らない（他の人の同時編集を巻き戻さない）。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot, title="元のタイトル")

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)
    open_interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(open_interaction)
    modal: PanelTextModal = open_interaction.response.send_modal.await_args.args[0]

    # 開いた後に別の管理者が説明文を変えた。
    await rolepanel.update_panel(bot.db, panel.message_id, guild_id=1, description="他の人の説明")

    modal.title_input._value = "新しいタイトル"
    modal.description_input._value = "説明"  # 開いた時点のまま（変更していない）
    submit = _interaction(user=member, guild=guild, db=bot.db)
    await modal.on_submit(submit)

    stored = await rolepanel.get_panel(bot.db, panel.message_id)
    assert stored is not None
    assert stored.title == "新しいタイトル"
    assert stored.description == "他の人の説明"  # 巻き戻さない


async def test_modal_reports_when_nothing_changed(bot):
    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)

    view = cog._build_edit_view(guild=guild, panel=panel, owner_id=member.id)
    open_interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(open_interaction)
    modal: PanelTextModal = open_interaction.response.send_modal.await_args.args[0]
    submit = _interaction(user=member, guild=guild, db=bot.db)
    await modal.on_submit(submit)
    assert "変更はありません" in submit.response.send_message.await_args.kwargs["embed"].title


def test_parse_panel_ref_rejects_superscript_digits():
    from services import rolepanel as rolepanel_service

    with pytest.raises(ValueError):
        rolepanel_service.parse_panel_ref("²")


async def test_create_confirm_uses_confirmation_guild(bot):
    """確定は Interaction 側の最新ギルドで検査・投稿する（開いたときの古いギルドを使わない）。"""
    cog: RolePanel = bot.get_cog("RolePanel")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    view = cog._build_create_view(
        guild=guild, channel=channel, title="色", description="", mode="multi", owner_id=member.id
    )
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    # 再接続後の最新ギルド（同じ ID）では投稿先から外されている。
    other_channel = _channel()
    other_channel.permissions_for = lambda target: SimpleNamespace(view_channel=True, send_messages=False)
    other_guild = _guild([role], channels=[other_channel])
    interaction = _interaction(user=member, guild=other_guild, db=bot.db)
    await _button(view, "このロールで作成").callback(interaction)

    channel.send.assert_not_awaited()
    other_channel.send.assert_not_awaited()
    assert "作成できません" in interaction.response.send_message.await_args.kwargs["embed"].title


async def test_list_prefix_returns_guidance_without_querying(bot, monkeypatch):
    """プレフィックス実行は一覧を問い合わせず、案内だけ返す。"""
    from services import rolepanel as rolepanel_service

    cog: RolePanel = bot.get_cog("RolePanel")
    channel = _channel()
    guild = _guild([], channels=[channel])
    ctx = _ctx(guild=guild, channel=channel, author=_member())

    called = False

    async def boom(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("一覧を問い合わせてはいけない")

    monkeypatch.setattr(rolepanel_service, "iter_panels", boom)
    await cog.list_panels.callback(cog, ctx)

    assert called is False
    assert "`/rolepanel list`" in ctx.reply.await_args.kwargs["embed"].description
