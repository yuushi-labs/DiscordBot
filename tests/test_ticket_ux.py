"""チケットの UX 改善（選択式サポートロール・タイトル／説明文の編集・`/ticket edit`）の回帰テスト。

Discord へは接続せず、サービスの DB 操作と Cog の UI ハンドラを偽の Interaction / Guild で
直接呼ぶ。シロ指摘の「確定（submit）時の再検証」も、セレクト表示後に権限が変わったケースで固定する。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import tickets as tickets_module
from cogs.tickets import TicketPanelTextModal, panel_embed, support_role_problems
from services import database as database_module
from services import tickets as ticket_service


# --------------------------------------------------------------------------- #
# 偽の Discord オブジェクト
# --------------------------------------------------------------------------- #
class _Positioned:
    """`>=` 比較（階層判定）ができるロール。"""

    def __init__(self, position: int, name: str) -> None:
        self.position = position
        self.name = name


def _role(
    role_id: int = 50,
    *,
    position: int = 10,
    permissions: discord.Permissions | None = None,
    managed: bool = False,
    default: bool = False,
) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = f"ロール{role_id}"
    role.mention = f"<@&{role_id}>"
    role.position = position
    role.managed = managed
    role.is_default.return_value = default
    role.permissions = permissions if permissions is not None else discord.Permissions.none()
    return role


def _member(
    member_id: int = 7, *, top_position: int = 30, manage_channels: bool = True, administrator: bool = False
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.top_role = _Positioned(top_position, "実行者")
    member.roles = []
    member.guild_permissions = SimpleNamespace(administrator=administrator, manage_channels=manage_channels)
    return member


def _guild(
    roles: list[MagicMock],
    *,
    channels: list | None = None,
    bot_position: int = 50,
    owner_id: int = 1,
) -> MagicMock:
    guild = MagicMock()
    guild.id = 1
    guild.owner_id = owner_id
    me = MagicMock(spec=discord.Member)
    me.id = 999
    me.top_role = _Positioned(bot_position, "Bot")
    me.guild_permissions = SimpleNamespace(manage_channels=True, send_messages=True)
    guild.me = me
    guild.channels = channels or []
    guild.roles = roles
    guild.members = []
    guild.get_role = lambda role_id: next((role for role in roles if role.id == role_id), None)
    guild.get_channel = lambda channel_id: next((c for c in guild.channels if c.id == channel_id), None)
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown member"))
    guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown channel"))
    return guild


def _channel(
    channel_id: int = 2,
    *,
    sent_message_id: int = 987654321098765432,
    permissions: dict[str, bool] | None = None,
) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.name = "ticket-support"
    # 権限は呼び出し側で上書きできる（権限ガードの回帰を隠さない）。
    granted = {"view_channel": True, "send_messages": True, "manage_messages": True, "manage_channels": True}
    granted.update(permissions or {})
    channel.permissions_for = lambda member: SimpleNamespace(**granted)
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


def _interaction(
    *,
    user: MagicMock,
    guild: MagicMock,
    db,
    done: bool = False,
    data: dict | None = None,
    type_: discord.InteractionType = discord.InteractionType.component,
):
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
        type=type_,
    )


def _ctx(*, guild: MagicMock, channel: MagicMock, author: MagicMock, interaction=None):
    _remember(guild, author)
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        author=author,
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
        interaction=interaction,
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
# サービス層（タイトル・説明文・検索・更新）
# --------------------------------------------------------------------------- #
async def test_create_panel_stores_title_and_description(db):
    panel = await ticket_service.create_panel(
        db,
        message_id=111,
        guild_id=1,
        channel_id=2,
        support_role_ids=[50],
        title="  お問い合わせ  ",
        description="  ここから相談できます。  ",
    )
    stored = await ticket_service.get_panel(db, 111)
    assert stored is not None
    assert stored.title == "お問い合わせ"
    assert stored.description == "ここから相談できます。"
    assert panel.title == "お問い合わせ"


async def test_create_panel_blank_title_falls_back_to_default(db):
    await ticket_service.create_panel(db, message_id=112, guild_id=1, channel_id=2, title="   ")
    stored = await ticket_service.get_panel(db, 112)
    assert stored is not None
    assert stored.title == ticket_service.DEFAULT_PANEL_TITLE
    assert stored.description == ""


def test_clean_title_and_description_reject_too_long():
    assert ticket_service.clean_title("") == ticket_service.DEFAULT_PANEL_TITLE
    assert ticket_service.clean_title("タイ\nトル") == "タイ トル"
    with pytest.raises(ValueError):
        ticket_service.clean_title("あ" * (ticket_service.MAX_TITLE + 1))
    assert ticket_service.clean_description("   ") == ""
    with pytest.raises(ValueError):
        ticket_service.clean_description("あ" * (ticket_service.MAX_DESCRIPTION + 1))


def test_panel_text_uses_defaults_and_never_raises():
    assert ticket_service.panel_text(None) == (
        ticket_service.DEFAULT_PANEL_TITLE,
        ticket_service.DEFAULT_PANEL_DESCRIPTION,
    )
    broken = ticket_service.TicketPanel(
        message_id=1,
        guild_id=1,
        channel_id=2,
        title="あ" * (ticket_service.MAX_TITLE + 5),
        description="",
    )
    title, description = ticket_service.panel_text(broken)
    assert title == ticket_service.DEFAULT_PANEL_TITLE
    assert description == ticket_service.DEFAULT_PANEL_DESCRIPTION


async def test_get_panel_by_channel_returns_the_latest(db):
    await ticket_service.create_panel(db, message_id=201, guild_id=1, channel_id=9, title="古い")
    await ticket_service.create_panel(db, message_id=202, guild_id=1, channel_id=9, title="新しい")
    await ticket_service.create_panel(db, message_id=203, guild_id=2, channel_id=9, title="別ギルド")

    latest = await ticket_service.get_panel_by_channel(db, 1, 9)
    assert latest is not None
    assert latest.message_id == 202
    assert await ticket_service.get_panel_by_channel(db, 1, 999) is None


async def test_list_panels_is_scoped_to_the_guild(db):
    await ticket_service.create_panel(db, message_id=301, guild_id=1, channel_id=2, title="A")
    await ticket_service.create_panel(db, message_id=302, guild_id=2, channel_id=3, title="B")
    panels = await ticket_service.list_panels(db, 1)
    assert [panel.message_id for panel in panels] == [301]


async def test_update_panel_only_touches_the_given_fields(db):
    await ticket_service.create_panel(
        db, message_id=401, guild_id=1, channel_id=2, support_role_ids=[50], title="元", description="説明"
    )
    updated = await ticket_service.update_panel(db, 401, guild_id=1, title="新タイトル")
    assert updated is not None
    assert updated.title == "新タイトル"
    assert updated.description == "説明"
    assert updated.support_role_ids == [50]

    updated = await ticket_service.update_panel(db, 401, guild_id=1, support_role_ids=[])
    assert updated is not None
    assert updated.support_role_ids == []


async def test_update_panel_rejects_another_guild_and_concurrent_changes(db):
    await ticket_service.create_panel(db, message_id=402, guild_id=1, channel_id=2, support_role_ids=[50])
    assert await ticket_service.update_panel(db, 402, guild_id=2, title="乗っ取り") is None
    stored = await ticket_service.get_panel(db, 402)
    assert stored is not None and stored.title != "乗っ取り"

    with pytest.raises(ValueError):
        await ticket_service.update_panel(db, 402, guild_id=1, title="同時編集", expect_support_role_ids=[99])


async def test_migrate_from_v20_keeps_panels_and_adds_empty_text(tmp_path):
    import aiosqlite

    path = tmp_path / "v20.db"
    conn = await aiosqlite.connect(path)
    for version, script in database_module.MIGRATIONS:
        if version > 20:
            break
        await conn.executescript(script)
    await conn.execute("INSERT INTO schema_version (version) VALUES (20)")
    await conn.execute(
        "INSERT INTO ticket_panels (message_id, guild_id, channel_id, support_role_ids, counter, created_at) "
        "VALUES (500, 1, 2, '[50]', 3, '2026-12-12T00:00:00+00:00')"
    )
    await conn.commit()
    await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        panel = await ticket_service.get_panel(database, 500)
        assert panel is not None
        assert panel.title == ""
        assert panel.description == ""
        assert panel.support_role_ids == [50]
        assert panel.counter == 3
    finally:
        await database.close()


# --------------------------------------------------------------------------- #
# サポートロールの検証（選択時・確定時の再検証に使う）
# --------------------------------------------------------------------------- #
def test_support_roles_block_everyone_managed_and_administrator():
    everyone = _role(1, default=True)
    managed = _role(51, managed=True)
    admin = _role(52, permissions=discord.Permissions(administrator=True))
    guild = _guild([everyone, managed, admin])

    problems, _ = support_role_problems(guild, [1], actor=_member())
    assert any("@everyone" in problem for problem in problems)
    problems, _ = support_role_problems(guild, [51], actor=_member())
    assert any("managed" in problem for problem in problems)
    problems, _ = support_role_problems(guild, [52], actor=_member())
    assert any("administrator" in problem for problem in problems)


def test_support_roles_accept_staff_roles_with_a_warning():
    """モデレーション用のロール（manage_messages など）は拒否せず警告だけにする。"""
    staff = _role(50, permissions=discord.Permissions(manage_messages=True))
    guild = _guild([staff])
    problems, warnings = support_role_problems(guild, [50], actor=_member())
    assert problems == []
    assert any("manage_messages" in warning for warning in warnings)


def test_support_roles_warn_about_hierarchy_but_do_not_block():
    role = _role(50, position=80)  # Bot（50）より上位
    guild = _guild([role], bot_position=50)
    problems, warnings = support_role_problems(guild, [50], actor=_member(top_position=30))
    assert problems == []
    assert any("上位" in warning for warning in warnings)


def test_support_roles_report_deleted_roles_and_limits():
    guild = _guild([_role(50)])
    problems, _ = support_role_problems(guild, [123], actor=_member())
    assert any("見つかりません" in problem for problem in problems)
    problems, _ = support_role_problems(guild, list(range(1, 12)), actor=_member())
    assert any("10 個まで" in problem for problem in problems)


# --------------------------------------------------------------------------- #
# パネル Embed のカスタマイズ
# --------------------------------------------------------------------------- #
def test_panel_embed_uses_custom_title_and_description():
    panel = ticket_service.TicketPanel(
        message_id=1, guild_id=1, channel_id=2, title="質問コーナー", description="気軽にどうぞ"
    )
    embed = panel_embed(panel)
    assert embed.title == "質問コーナー"
    assert embed.description == "気軽にどうぞ"
    assert any(field.name == "使い方" for field in embed.fields)


def test_panel_embed_defaults_without_a_panel():
    embed = panel_embed()
    assert embed.title == ticket_service.DEFAULT_PANEL_TITLE
    assert embed.description == ticket_service.DEFAULT_PANEL_DESCRIPTION


async def test_text_modal_reports_no_change_and_validation_errors():
    calls: list[dict] = []

    async def save(_interaction, **_kwargs) -> None:
        calls.append(_kwargs)

    modal = TicketPanelTextModal(title_text="同じ", description_text="説明", save=save)
    modal.title_input._value = "同じ"
    modal.description_input._value = "説明"
    same = _interaction(user=_member(), guild=_guild([]), db=None)
    await modal.on_submit(same)
    assert calls == []
    assert "変更はありません" in same.response.send_message.await_args.kwargs["embed"].title

    modal = TicketPanelTextModal(title_text="", description_text="", save=save)
    modal.title_input._value = "あ" * (ticket_service.MAX_TITLE + 1)
    too_long = _interaction(user=_member(), guild=_guild([]), db=None)
    await modal.on_submit(too_long)
    assert calls == []
    assert "保存できません" in too_long.response.send_message.await_args.kwargs["embed"].title

    modal = TicketPanelTextModal(title_text="", description_text="", save=save)
    modal.title_input._value = "新タイトル"
    modal.description_input._value = ""
    saved = _interaction(user=_member(), guild=_guild([]), db=None)
    await modal.on_submit(saved)
    # 変えた項目だけを送る（未変更の説明文で他の人の同時編集を巻き戻さない）。
    assert calls == [{"title": "新タイトル", "description": None}]


# --------------------------------------------------------------------------- #
# /ticket panel（選択式・文字列の互換）
# --------------------------------------------------------------------------- #
async def test_panel_slash_without_roles_opens_the_ephemeral_menu(bot):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=channel, author=member, interaction=interaction)

    await cog.panel.callback(cog, ctx, None, None, None, None, None)

    channel.send.assert_not_awaited()
    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert _role_select(kwargs["view"]) is not None
    assert kwargs["embed"].title == ticket_service.DEFAULT_PANEL_TITLE


async def test_panel_prefix_with_roles_still_posts_immediately(bot, db):
    """.! の文字列指定（既存の使い方）はそのまま動く。"""
    cog = bot.get_cog("Tickets")
    role = _role(500000000000000050)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    ctx = _ctx(guild=guild, channel=channel, author=member)

    await cog.panel.callback(cog, ctx, None, None, "<@&500000000000000050>", "質問", "どうぞ")

    channel.send.assert_awaited_once()
    embed = channel.send.await_args.kwargs["embed"]
    assert embed.title == "質問"
    assert embed.description == "どうぞ"
    stored = await ticket_service.get_panel(db, channel.send.return_value.id)
    assert stored is not None and stored.support_role_ids == [500000000000000050]


async def test_panel_prefix_accepts_the_legacy_support_roles_string(bot, db):
    cog = bot.get_cog("Tickets")
    role = _role(500000000000000050)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    ctx = _ctx(guild=guild, channel=channel, author=member)

    await cog.panel.callback(cog, ctx, None, None, "<@&500000000000000050>")

    stored = await ticket_service.get_panel(db, channel.send.return_value.id)
    assert stored is not None and stored.support_role_ids == [500000000000000050]
    assert stored.title == ticket_service.DEFAULT_PANEL_TITLE


async def test_panel_rejects_administrator_roles_without_posting(bot):
    cog = bot.get_cog("Tickets")
    admin = _role(500000000000000052, permissions=discord.Permissions(administrator=True))
    channel = _channel()
    guild = _guild([admin], channels=[channel])
    member = _member()
    ctx = _ctx(guild=guild, channel=channel, author=member)

    await cog.panel.callback(cog, ctx, None, None, "<@&500000000000000052>")

    channel.send.assert_not_awaited()
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "administrator" in embed.description


# --------------------------------------------------------------------------- #
# 作成前のメニュー: RoleSelect → タイトル編集 → 設置（確定時に再検証）
# --------------------------------------------------------------------------- #
async def test_create_menu_publishes_with_selected_roles_and_title(bot, db):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)

    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))
    text = _button(view, "タイトル・説明を編集")
    modal_interaction = _interaction(user=member, guild=guild, db=bot.db)
    await text.callback(modal_interaction)
    modal = modal_interaction.response.send_modal.await_args.args[0]
    modal.title_input._value = "質問コーナー"
    modal.description_input._value = "お気軽に"

    submit = _interaction(user=member, guild=guild, db=bot.db)
    await modal.on_submit(submit)

    install = _interaction(user=member, guild=guild, db=bot.db, done=True)
    await _button(view, "設置する").callback(install)

    channel.send.assert_awaited_once()
    embed = channel.send.await_args.kwargs["embed"]
    assert embed.title == "質問コーナー"
    assert embed.description == "お気軽に"
    stored = await ticket_service.get_panel(db, channel.send.return_value.id)
    assert stored is not None
    assert stored.support_role_ids == [50]
    assert stored.title == "質問コーナー"
    assert "設置しました" in install.edit_original_response.await_args.kwargs["embed"].title


async def test_create_menu_revalidates_roles_at_submit(bot, db):
    """セレクト後に administrator が付いたロールは、設置ボタンの時点で拒否する（シロ指摘）。"""
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    role.permissions = discord.Permissions(administrator=True)

    install = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(install)

    channel.send.assert_not_awaited()
    embed = install.edit_original_response.await_args.kwargs["embed"]
    assert "administrator" in embed.description
    assert await ticket_service.get_panel(db, channel.send.return_value.id) is None


async def test_create_menu_rejects_other_users(bot):
    cog = bot.get_cog("Tickets")
    guild = _guild([_role(50)])
    channel = _channel()
    owner = _member(7)
    view = cog._build_panel_view(guild=guild, owner_id=owner.id, channel=channel, category_id=None)

    stranger = _interaction(user=_member(8), guild=guild, db=bot.db)
    await _button(view, "設置する").callback(stranger)
    embed = stranger.response.send_message.await_args.kwargs["embed"]
    assert "実行した人だけ" in embed.description
    channel.send.assert_not_awaited()


# --------------------------------------------------------------------------- #
# /ticket edit
# --------------------------------------------------------------------------- #
async def _make_panel(bot, *, guild_id: int = 1, channel_id: int = 2, title: str = "元タイトル"):
    return await ticket_service.create_panel(
        bot.db,
        message_id=110000000000000001,
        guild_id=guild_id,
        channel_id=channel_id,
        support_role_ids=[50],
        title=title,
        description="元の説明",
    )


async def test_edit_opens_the_menu_for_the_panel_in_this_channel(bot):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    await _make_panel(bot)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=channel, author=member, interaction=interaction)

    await cog.edit.callback(cog, ctx, None)

    assert interaction.response.defer.await_args.kwargs["ephemeral"] is True
    kwargs = interaction.edit_original_response.await_args.kwargs
    assert kwargs["embed"].title == "元タイトル"
    assert _role_select(kwargs["view"]) is not None
    assert _button(kwargs["view"], "サポートロールを外す") is not None


async def test_edit_saves_title_and_updates_the_panel_message(bot):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    text = _button(view, "タイトル・説明を編集")
    modal_interaction = _interaction(user=member, guild=guild, db=bot.db)
    await text.callback(modal_interaction)
    modal = modal_interaction.response.send_modal.await_args.args[0]
    modal.title_input._value = "新タイトル"
    submit = _interaction(user=member, guild=guild, db=bot.db)
    await modal.on_submit(submit)

    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.title == "新タイトル"
    assert stored.description == "元の説明"
    edited = channel.partials[panel.message_id].edit.await_args.kwargs["embed"]
    assert edited.title == "新タイトル"


async def test_edit_replaces_roles_and_can_clear_them(bot):
    cog = bot.get_cog("Tickets")
    old_role = _role(50)
    new_role = _role(60)
    channel = _channel()
    guild = _guild([old_role, new_role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["60"]}))
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [60]

    await _button(view, "サポートロールを外す").callback(_interaction(user=member, guild=guild, db=bot.db))
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == []


async def test_edit_rejects_a_role_that_became_administrator(bot):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    role.permissions = discord.Permissions(administrator=True)
    clear = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(clear)
    # 「外す」は通る（空にはできる）が、administrator のロールを選び直すのは拒否する。
    select = _interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]})
    await _role_select(view).callback(select)
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == []
    assert select.response.send_message.await_args is not None
    assert "administrator" in select.response.send_message.await_args.kwargs["embed"].description


async def test_edit_refuses_a_panel_from_another_guild(bot):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot, guild_id=99)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=channel, author=member, interaction=interaction)

    await cog.edit.callback(cog, ctx, str(panel.message_id))

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "見つかりません" in embed.title
    assert ctx.reply.await_count == 0


async def test_edit_prefix_only_guides_to_the_slash_command(bot):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    await _make_panel(bot)
    ctx = _ctx(guild=guild, channel=channel, author=member)

    await cog.edit.callback(cog, ctx, None)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "スラッシュコマンド" in embed.title


async def test_edit_menu_rejects_another_user(bot):
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    owner = _member(7)
    await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=owner.id,
        channel=channel,
        category_id=None,
        title_text="元タイトル",
        description_text="元の説明",
        panel=await ticket_service.get_panel(bot.db, 110000000000000001),
    )

    stranger = _interaction(user=_member(8), guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(stranger)
    embed = stranger.response.send_message.await_args.kwargs["embed"]
    assert "実行した人だけ" in embed.description


# --------------------------------------------------------------------------- #
# オートコンプリート
# --------------------------------------------------------------------------- #
async def test_panel_autocomplete_lists_visible_panels(bot):
    await _make_panel(bot, title="質問")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    _remember(guild, member)
    interaction = SimpleNamespace(
        guild=guild,
        user=member,
        client=SimpleNamespace(db=bot.db),
    )

    choices = await tickets_module.panel_autocomplete(interaction, "")
    assert len(choices) == 1
    assert choices[0].value == "110000000000000001"
    assert "質問" in choices[0].name

    assert await tickets_module.panel_autocomplete(interaction, "一致しない") == []


# --------------------------------------------------------------------------- #
# Kilo Code レビューの指摘（権限ガード・二重実行・公開範囲）
# --------------------------------------------------------------------------- #
async def test_panel_slash_rejects_a_channel_without_send_permission(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel(permissions={"send_messages": False})
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=channel, author=member, interaction=interaction)

    await cog.panel.callback(cog, ctx, None, None, None, None, None)

    interaction.response.send_message.assert_not_awaited()
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "投稿" in embed.description


async def test_create_menu_rejects_the_owner_who_lost_manage_channels(bot):
    """メニューを開いたあとに実行者の権限が外れていたら、設置させない（押下ごとに再検証）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)

    member.guild_permissions = SimpleNamespace(administrator=False, manage_channels=False)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    channel.send.assert_not_awaited()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "権限がなくなった" in embed.description


async def test_create_menu_blocks_a_second_install_while_publishing(bot):
    """設置中に「設置する」を連打しても、パネルは 1 枚しか作らない。"""
    import asyncio

    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    started = asyncio.Event()
    gate = asyncio.Event()
    sent = channel.send.return_value

    async def slow_send(**_kwargs):
        started.set()
        await gate.wait()
        return sent

    channel.send = AsyncMock(side_effect=slow_send)
    first = _interaction(user=member, guild=guild, db=bot.db)
    task = asyncio.create_task(_button(view, "設置する").callback(first))
    await asyncio.wait_for(started.wait(), timeout=5)

    second = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(second)
    blocked = second.response.send_message.await_args.kwargs["embed"]
    assert "設置しています" in blocked.title

    gate.set()
    await asyncio.wait_for(task, timeout=5)
    channel.send.assert_awaited_once()
    assert second.response.send_message.call_count == 1


async def test_save_draft_defers_a_modal_submit_as_ephemeral(bot):
    """Modal 送信では defer(ephemeral=True) で受け、実行者のメニューだけを書き換える。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)

    open_modal = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(open_modal)
    modal = open_modal.response.send_modal.await_args.args[0]
    modal.title_input._value = "新しいタイトル"

    submit = _interaction(
        user=member,
        guild=guild,
        db=bot.db,
        type_=discord.InteractionType.modal_submit,
    )
    await modal.on_submit(submit)

    assert submit.response.defer.await_args.kwargs["ephemeral"] is True
    edited = submit.edit_original_response.await_args.kwargs["embed"]
    assert edited.title == "新しいタイトル"


async def test_edit_save_rechecks_the_panel_channel_view_permission(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel(permissions={"view_channel": False})
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "見る権限" in embed.description
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [50]


async def test_list_is_ephemeral_for_slash_and_skips_unviewable_channels(bot):
    cog = bot.get_cog("Tickets")
    visible = _channel()
    hidden = _channel(3, permissions={"view_channel": False})
    guild = _guild([_role(50)], channels=[visible, hidden])
    member = _member()
    await ticket_service.create_panel(bot.db, message_id=110000000000000002, guild_id=1, channel_id=2, title="見える")
    await ticket_service.create_panel(bot.db, message_id=110000000000000003, guild_id=1, channel_id=3, title="見えない")
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=visible, author=member, interaction=interaction)

    await cog.list_panels.callback(cog, ctx)

    assert interaction.response.defer.await_args.kwargs["ephemeral"] is True
    kwargs = interaction.edit_original_response.await_args.kwargs
    assert [field.name for field in kwargs["embed"].fields] == ["見える"]
    assert "1 件" in kwargs["embed"].description


async def test_autocomplete_requires_manage_channels_and_view_permission(bot):
    hidden = _channel(3, permissions={"view_channel": False})
    guild = _guild([_role(50)], channels=[hidden])
    await ticket_service.create_panel(bot.db, message_id=110000000000000004, guild_id=1, channel_id=3, title="非公開")

    viewer = _member()
    _remember(guild, viewer)
    interaction = SimpleNamespace(guild=guild, user=viewer, client=SimpleNamespace(db=bot.db))
    # 閲覧できないチャンネルのパネルは候補に出さない。
    assert await tickets_module.panel_autocomplete(interaction, "") == []

    # 「チャンネルの管理」が無い人は候補を出さない。
    manager = _member(9, manage_channels=False)
    _remember(guild, manager)
    assert (
        await tickets_module.panel_autocomplete(
            SimpleNamespace(guild=guild, user=manager, client=SimpleNamespace(db=bot.db)), ""
        )
        == []
    )


def test_evaluate_support_roles_is_discord_free_and_structured():
    """拒否・警告の判断はサービス層の純粋関数にあり、コードと値だけを返す。"""
    roles = [
        {"id": 1, "exists": True, "name": "everyone", "mention": "@everyone", "is_default": True},
        {"id": 2, "exists": True, "name": "bot", "mention": "<@&2>", "managed": True},
        {"id": 3, "exists": True, "name": "admin", "mention": "<@&3>", "permissions": ["administrator"]},
        {
            "id": 4,
            "exists": True,
            "name": "staff",
            "mention": "<@&4>",
            "permissions": ["manage_messages"],
            "position": 40,
        },
        {"id": 5, "exists": False},
    ]
    problems, warnings = ticket_service.evaluate_support_roles(
        roles, bot_top_position=50, bot_top_name="Bot", actor_top_position=30, actor_top_name="実行者"
    )
    assert [code for code, _ in problems] == ["everyone", "managed", "blocked_permission", "missing"]
    assert [code for code, _ in warnings] == ["dangerous", "above_actor"]

    # サーバー所有者は「実行者より上位」の警告を出さない。
    _, owner_warnings = ticket_service.evaluate_support_roles(
        roles[3:4], bot_top_position=50, actor_top_position=0, actor_is_owner=True
    )
    assert [code for code, _ in owner_warnings] == ["dangerous"]


async def test_update_panel_detects_a_concurrent_role_change_even_when_setting_roles(db):
    await ticket_service.create_panel(db, message_id=402, guild_id=1, channel_id=2, support_role_ids=[50])
    with pytest.raises(ValueError):
        await ticket_service.update_panel(db, 402, guild_id=1, support_role_ids=[60], expect_support_role_ids=[99])
    stored = await ticket_service.get_panel(db, 402)
    assert stored is not None and stored.support_role_ids == [50]


async def test_edit_detects_a_role_change_since_the_menu_was_opened(bot):
    """メニューを開いた後に他の人がロールを変えていたら、古い画面のまま上書きしない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50), _role(60)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    # メニューを開いた後に、別の管理者がロールを入れ替えた。
    await ticket_service.update_panel(bot.db, panel.message_id, guild_id=1, support_role_ids=[60])

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "他の操作で" in embed.description
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [60]


async def test_panel_locks_are_released_after_use(bot):
    """使っていないパネルのロックは辞書に残さない（長期稼働で増え続けない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    await _button(view, "サポートロールを外す").callback(_interaction(user=member, guild=guild, db=bot.db))

    assert cog._panel_locks == {}
    assert cog._panel_lock_users == {}


async def test_panel_view_problem_fetches_a_channel_missing_from_cache(bot):
    """キャッシュに無いだけのチャンネルを「削除済み」と誤判定しない（REST で取り直す）。"""
    channel = _channel(permissions={"view_channel": False})
    guild = _guild([_role(50)], channels=[])
    guild.get_channel = lambda channel_id: None
    guild.fetch_channel = AsyncMock(return_value=channel)
    member = _member()
    _remember(guild, member)
    panel = ticket_service.TicketPanel(message_id=1, guild_id=1, channel_id=2)

    problem = await tickets_module._panel_view_problem(guild, panel, member)
    assert problem is not None and "見る権限" in problem

    # REST でも見つからない（本当に削除済み）なら、管理権限だけで扱えるよう許可する。
    guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown channel"))
    assert await tickets_module._panel_view_problem(guild, panel, member) is None


async def test_prefix_list_hides_panels_with_a_member_level_view_deny(bot):
    """`@everyone` が見られても、個人・ロール単位の閲覧拒否があるチャンネルは公開返信に出さない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    channel.category = None
    denied_member = MagicMock(spec=discord.Member)
    denied_member.id = 999
    denied_member.name = "denied"
    channel.overwrites = {denied_member: SimpleNamespace(view_channel=False)}
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    await ticket_service.create_panel(bot.db, message_id=110000000000000005, guild_id=1, channel_id=2, title="限定公開")
    ctx = _ctx(guild=guild, channel=channel, author=member)

    await cog.list_panels.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "表示できるチケットパネルはありません" in embed.title

    # カテゴリ側の閲覧拒否も同じ扱いにする。
    category = MagicMock(spec=discord.CategoryChannel)
    category.overwrites = {denied_member: SimpleNamespace(view_channel=False)}
    channel.category = category
    denied = _ctx(guild=guild, channel=channel, author=member)
    await cog.list_panels.callback(cog, denied)
    assert "表示できるチケットパネルはありません" in denied.reply.await_args.kwargs["embed"].title

    # 閲覧拒否が無ければ公開返信に出す（`.!` でも見えるパネルは案内する）。
    channel.category = None
    channel.overwrites = {}
    allowed = _ctx(guild=guild, channel=channel, author=member)
    await cog.list_panels.callback(cog, allowed)
    shown = allowed.reply.await_args.kwargs["embed"]
    assert [field.name for field in shown.fields] == ["限定公開"]


async def test_edit_rejects_a_message_id_outside_the_sqlite_range(bot):
    """SQLite の整数範囲を超える ID は、検索する前にエラーとして返す（例外にしない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=channel, author=member, interaction=interaction)

    await cog.edit.callback(cog, ctx, "9223372036854775808")

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "メッセージIDは数字で" in embed.description


async def test_install_twice_is_blocked_after_success(bot):
    """設置が終わったメニューのボタンが残っていても、二重設置はしない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))
    first = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(first)

    second = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(second)

    channel.send.assert_awaited_once()
    embed = second.response.send_message.await_args.kwargs["embed"]
    assert "設置済み" in embed.title


async def test_save_rechecks_permission_after_waiting_for_the_lock(bot, monkeypatch):
    """ロック待ちの間に実行者の権限が外れていたら、保存しない。"""
    from contextlib import asynccontextmanager

    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    @asynccontextmanager
    async def revoked_lock(_message_id):
        member.guild_permissions = SimpleNamespace(administrator=False, manage_channels=False)
        yield

    monkeypatch.setattr(cog, "_panel_lock", revoked_lock)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "権限がなくなった" in embed.description
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [50]


async def test_panel_view_problem_is_fail_closed_when_the_channel_cannot_be_checked(bot):
    """権限不足・一時的なエラーでチャンネルを確認できないときは、閲覧を許可しない。"""
    guild = _guild([_role(50)], channels=[])
    guild.get_channel = lambda channel_id: None
    guild.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    member = _member()
    _remember(guild, member)
    panel = ticket_service.TicketPanel(message_id=1, guild_id=1, channel_id=2)

    problem = await tickets_module._panel_view_problem(guild, panel, member)
    assert problem is not None and "確認できません" in problem


# --------------------------------------------------------------------------- #
# パネルメニューの失敗経路（チャンネルの変化・権限・登録/更新の失敗）
# --------------------------------------------------------------------------- #
async def _delete_panel(bot, message_id: int) -> None:
    """パネルの登録を消す（メニューを開いたまま、別の管理者が削除した状況）。"""
    await bot.db.conn.execute("DELETE FROM ticket_panels WHERE message_id = ?", (message_id,))
    await bot.db.conn.commit()


async def test_create_menu_refuses_when_the_channel_cannot_be_checked(bot):
    """設置先を確認できない（権限不足・一時的な失敗）ときは、下書きも保存しない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[])
    guild.get_channel = lambda channel_id: None
    guild.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)

    interaction = _interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]})
    await _role_select(view).callback(interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "確認できませんでした" in embed.description
    channel.send.assert_not_awaited()


async def test_create_menu_refuses_when_the_channel_was_deleted(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[])
    guild.get_channel = lambda channel_id: None
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)

    interaction = _interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]})
    await _role_select(view).callback(interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "設置先のチャンネルが見つかりません" in embed.description


async def test_create_menu_refuses_an_empty_role_selection(bot):
    """空の値・数値でない値は「ロールを選んでください」で返す（0 件のまま設置させない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)

    interaction = _interaction(user=member, guild=guild, db=bot.db, data={"values": ["not-a-role"]})
    await _role_select(view).callback(interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "ロールを選んでください" in embed.title
    assert interaction.response.edit_message.await_count == 0


async def test_create_menu_reports_warnings_when_the_bot_role_is_low(bot):
    """Bot より上のロールは警告を添えて設置する（通知が届かない設定に気づかせる）。"""
    cog = bot.get_cog("Tickets")
    role = _role(50, position=80)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    channel.send.assert_awaited_once()
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "⚠️ 注意" in [field.name for field in embed.fields]


async def test_publish_refuses_without_a_channel(bot):
    """メニューを開いた時点でチャンネルが決まっていなければ設置しない。"""
    cog = bot.get_cog("Tickets")
    guild = _guild([_role(50)])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=None, category_id=None)

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "設置先のチャンネルが見つかりません" in embed.description


async def test_publish_refuses_when_the_channel_went_away(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    # メニューを開いた後に、別の管理者がチャンネルを削除した。
    guild.channels = []
    guild.get_channel = lambda channel_id: None

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "設置先のチャンネルが見つかりません" in embed.description
    channel.send.assert_not_awaited()


async def test_publish_refuses_when_the_runner_lost_send_permission(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    channel.permissions_for = lambda target: SimpleNamespace(
        view_channel=True, send_messages=False, embed_links=True, read_message_history=True
    )

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    assert "「投稿する」権限がありません" in interaction.edit_original_response.await_args.kwargs["embed"].description
    channel.send.assert_not_awaited()


async def test_publish_reports_a_missing_category(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=555)
    guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown channel"))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    assert "カテゴリが見つかりません" in interaction.edit_original_response.await_args.kwargs["embed"].description
    channel.send.assert_not_awaited()


async def test_publish_fetches_a_category_that_is_not_in_the_cache(bot):
    """カテゴリがキャッシュに無いだけなら取り直して設置する（「削除済み」と決めつけない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    category = MagicMock(spec=discord.CategoryChannel)
    category.id = 555
    category.name = "サポート"
    guild = _guild([_role(50)], channels=[channel])
    guild.get_channel = lambda channel_id: channel if channel_id == channel.id else None
    guild.fetch_channel = AsyncMock(return_value=category)
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=555)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    stored = await ticket_service.get_panel(bot.db, channel.send.return_value.id)
    assert stored is not None and stored.category_id == 555


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (discord.Forbidden(MagicMock(status=403), "Missing Permissions"), "投稿する権限がありません"),
        (discord.HTTPException(MagicMock(status=500), "boom"), "時間をおいて再試行してください"),
    ],
)
async def test_publish_reports_a_failed_post(bot, error, expected):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    channel.send = AsyncMock(side_effect=error)
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    assert expected in interaction.edit_original_response.await_args.kwargs["embed"].description


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("別の人が先に設置しました。"), "別の人が先に設置しました。"),
        (RuntimeError("db is gone"), "パネルの登録に失敗しました"),
    ],
)
async def test_publish_deletes_the_message_when_registration_fails(bot, monkeypatch, error, expected):
    """登録できなかったパネルは投稿を取り消す（押しても作成できない案内を残さない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    async def broken(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(tickets_module.ticket_service, "create_panel", broken)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    channel.send.return_value.delete.assert_awaited_once()
    assert expected in interaction.edit_original_response.await_args.kwargs["embed"].description


async def test_menu_close_button_keeps_the_panel(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "閉じる").callback(interaction)

    embed = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "設定メニューを閉じました" in embed.title
    assert "パネルはそのまま使えます" in embed.description


async def test_menu_refuses_a_member_who_left_the_guild(bot):
    """押した人がサーバーから抜けていて取得できないときは、fail-closed で操作させない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    # 押した人はサーバーを抜けていて、キャッシュからも REST からも取得できない。
    guild.members = []
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))

    await _button(view, "閉じる").callback(interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "権限がなくなった" in embed.description


def test_preview_shows_a_role_that_is_no_longer_available_by_id(bot):
    """消えたロールは ID で示す（メニューの表示が欠けない）。"""
    cog = bot.get_cog("Tickets")
    guild = _guild([_role(50)])

    embed = cog._preview_embed(
        guild=guild,
        channel=None,
        category_id=None,
        title_text="",
        description_text="",
        role_ids=[999],
        panel=None,
    )

    values = {field.name: field.value for field in embed.fields}
    assert values["設置先"] == "—"
    assert values["サポートロール"] == "`999`"


async def test_edit_reports_a_panel_removed_while_the_menu_was_open(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    await _delete_panel(bot, panel.message_id)

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "パネルが見つかりません"
    assert "/ticket panel" in embed.description


async def test_edit_reports_a_panel_removed_while_waiting_for_the_lock(bot, monkeypatch):
    """保存の直前（ロック取得後）にもう一度読み、消えていたら上書きしない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    original = ticket_service.get_panel
    calls = {"count": 0}

    async def vanishing_get_panel(database, message_id):
        calls["count"] += 1
        if calls["count"] >= 2:
            return None
        return await original(database, message_id)

    monkeypatch.setattr(tickets_module.ticket_service, "get_panel", vanishing_get_panel)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "パネルが見つかりません"
    stored = await original(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [50]


async def test_edit_refuses_roles_that_became_administrator_before_saving(bot):
    """メニューを開いた後にロールが administrator になっていたら、保存しない。"""
    cog = bot.get_cog("Tickets")
    role = _role(50)
    channel = _channel()
    guild = _guild([role], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    role.permissions = discord.Permissions(administrator=True)

    text = _button(view, "タイトル・説明を編集")
    modal_interaction = _interaction(user=member, guild=guild, db=bot.db)
    await text.callback(modal_interaction)
    modal = modal_interaction.response.send_modal.await_args.args[0]
    modal.title_input._value = "新しいタイトル"
    submit = _interaction(user=member, guild=guild, db=bot.db)
    await modal.on_submit(submit)

    embed = submit.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "保存できません"
    assert "administrator" in embed.description
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.title == panel.title


async def test_edit_reports_a_rejected_update(bot, monkeypatch):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    async def rejected(*_args, **_kwargs):
        raise ValueError("他の操作でパネルが変更されています。")

    monkeypatch.setattr(tickets_module.ticket_service, "update_panel", rejected)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "他の操作でパネルが変更されています。" in embed.description


async def test_edit_reports_a_panel_that_disappeared_after_the_update(bot, monkeypatch):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    async def gone(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tickets_module.ticket_service, "update_panel", gone)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    assert interaction.edit_original_response.await_args.kwargs["embed"].title == "パネルが見つかりません"


async def test_edit_warns_when_the_panel_message_cannot_be_refreshed(bot):
    """DB は更新できても、元のメッセージを更新できなければ、その旨を添えて知らせる。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    # 保存の直前にパネルのチャンネルが削除された。
    guild.channels = []
    guild.get_channel = lambda channel_id: channel if channel_id == member.id else None
    guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown channel"))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "⚠️ パネルを更新できませんでした" in [field.name for field in embed.fields]
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == []


async def test_refresh_reports_a_channel_that_cannot_be_checked(bot):
    """パネルのチャンネルを確認できないときは、更新できたと偽らず `False` を返す（fail-closed）。"""
    cog = bot.get_cog("Tickets")
    guild = _guild([_role(50)], channels=[])
    guild.get_channel = lambda channel_id: None
    guild.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    panel = ticket_service.TicketPanel(message_id=1, guild_id=1, channel_id=2)

    assert await cog._refresh_panel_message(guild, panel) is False


async def test_edit_warns_when_the_panel_message_cannot_be_edited(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    channel.partials[panel.message_id] = MagicMock(spec=discord.Message)
    channel.partials[panel.message_id].edit = AsyncMock(
        side_effect=discord.Forbidden(MagicMock(status=403), "Missing Permissions")
    )

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "⚠️ パネルを更新できませんでした" in [field.name for field in embed.fields]
    # メッセージを更新できなくても、保存した内容（ロール解除）は DB に残る。
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == []


async def test_edit_refuses_a_panel_channel_that_is_not_text(bot):
    cog = bot.get_cog("Tickets")
    voice = MagicMock(spec=discord.VoiceChannel)
    voice.id = 2
    voice.mention = "<#2>"
    guild = _guild([_role(50)], channels=[voice])
    member = _member()
    await _make_panel(bot)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=_channel(), author=member, interaction=interaction)

    await cog.edit.callback(cog, ctx, None)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "操作できません"
    assert "テキストチャンネルではありません" in embed.description


async def test_autocomplete_returns_nothing_outside_a_guild(bot):
    assert (
        await tickets_module.panel_autocomplete(
            SimpleNamespace(guild=None, user=_member(), client=SimpleNamespace(db=bot.db)), ""
        )
        == []
    )


async def test_autocomplete_returns_nothing_when_the_panels_cannot_be_listed(bot, monkeypatch):
    """候補が作れないだけで、コマンド自体は使える（例外にしない）。"""
    guild = _guild([_role(50)])
    member = _member()
    _remember(guild, member)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(tickets_module.ticket_service, "list_panels", broken)
    interaction = SimpleNamespace(guild=guild, user=member, client=SimpleNamespace(db=bot.db))

    assert await tickets_module.panel_autocomplete(interaction, "") == []


async def test_autocomplete_resolves_a_message_id_beyond_the_list(bot):
    """一覧に出ない（チャンネルが消えた）パネルも、ID を入れれば候補に出す。"""
    guild = _guild([_role(50)], channels=[])
    member = _member()
    _remember(guild, member)
    panel = await ticket_service.create_panel(
        bot.db, message_id=110000000000000009, guild_id=1, channel_id=2, title="削除済み"
    )
    interaction = SimpleNamespace(guild=guild, user=member, client=SimpleNamespace(db=bot.db))

    choices = await tickets_module.panel_autocomplete(interaction, str(panel.message_id))

    assert [choice.value for choice in choices] == [str(panel.message_id)]
    assert choices[0].name.startswith("チャンネル削除済み: 削除済み")


async def test_autocomplete_stops_at_the_choice_limit(bot):
    """候補は 25 件で打ち切る（上限を超えると Discord 側で失敗する）。"""
    guild = _guild([_role(50)], channels=[_channel()])
    member = _member()
    _remember(guild, member)
    for index in range(26):
        await ticket_service.create_panel(
            bot.db, message_id=110000000000000100 + index, guild_id=1, channel_id=2, title=f"パネル{index}"
        )
    interaction = SimpleNamespace(guild=guild, user=member, client=SimpleNamespace(db=bot.db))

    assert len(await tickets_module.panel_autocomplete(interaction, "")) == 25


# --------------------------------------------------------------------------- #
# メニューの状態整合（連打・同時操作・離脱）
# --------------------------------------------------------------------------- #
async def test_create_menu_refuses_the_draft_when_there_is_no_channel(bot):
    """設置先が決まっていないメニューでは、下書きの更新もしない。"""
    cog = bot.get_cog("Tickets")
    guild = _guild([_role(50)])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=None, category_id=None)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(interaction)
    modal = interaction.response.send_modal.await_args.args[0]
    modal.title_input._value = "タイトル"

    submit = _interaction(user=member, guild=guild, db=bot.db, type_=discord.InteractionType.modal_submit)
    await modal.on_submit(submit)

    # 設置先の確認は保留（defer）より前に済ませるので、その場でメニューを書き換えて返す。
    embed = submit.response.edit_message.await_args.kwargs["embed"]
    assert "設置先のチャンネルが見つかりません" in embed.description


async def test_installed_menu_refuses_further_buttons(bot):
    """設置が終わったメニューの他のボタンは「設置済み」で返す（二重操作をさせない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _button(view, "設置する").callback(_interaction(user=member, guild=guild, db=bot.db))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "閉じる").callback(interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "設置済みです" in embed.title


async def test_menu_refuses_buttons_while_the_install_is_in_progress(bot):
    """設置の送信中に押された他のボタンは「設置しています」で返す（状態を壊さない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_send(**_kwargs):
        started.set()
        await release.wait()
        return sent

    sent = MagicMock(spec=discord.Message)
    sent.id = 987654321098765433
    channel.send = AsyncMock(side_effect=slow_send)
    task = asyncio.create_task(_button(view, "設置する").callback(_interaction(user=member, guild=guild, db=bot.db)))
    try:
        # 停止したまま CI を止めないよう、待機と後片付けには上限を置く。
        await asyncio.wait_for(started.wait(), timeout=5)
        other = _interaction(user=member, guild=guild, db=bot.db)
        await _button(view, "閉じる").callback(other)

        embed = other.response.send_message.await_args.kwargs["embed"]
        assert "設置しています" in embed.title
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=5)
    channel.send.assert_awaited_once()


async def test_edit_menu_refuses_a_member_who_left_the_guild(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    guild.members = []
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))

    await _button(view, "サポートロールを外す").callback(interaction)

    assert "権限がなくなった" in interaction.response.send_message.await_args.kwargs["embed"].description
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [50]


async def test_create_menu_refuses_the_modal_for_a_member_who_left_the_guild(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    guild.members = []
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))

    await _button(view, "タイトル・説明を編集").callback(interaction)

    assert interaction.response.send_modal.await_count == 0
    assert "権限がなくなった" in interaction.response.send_message.await_args.kwargs["embed"].description


async def test_create_menu_refuses_the_select_for_a_member_who_left_the_guild(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    interaction = _interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]})
    guild.members = []
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))

    await _role_select(view).callback(interaction)

    assert interaction.response.send_message.await_args.kwargs["embed"].title == "操作できません"


async def test_save_refuses_when_the_channel_view_was_revoked_while_waiting(bot, monkeypatch):
    """ロック待ちの間にチャンネルの閲覧権限まで外れていたら、保存しない。"""
    from contextlib import asynccontextmanager

    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    @asynccontextmanager
    async def revoked_lock(_message_id):
        channel.permissions_for = lambda target: SimpleNamespace(
            view_channel=False, send_messages=True, read_message_history=True
        )
        yield

    monkeypatch.setattr(cog, "_panel_lock", revoked_lock)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "サポートロールを外す").callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "保存できません"
    assert "見る権限" in embed.description
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [50]


async def test_edit_save_warns_about_roles_above_the_bot(bot):
    """Bot より上のロールは警告を添えて保存する（通知が届かない設定を黙って残さない）。"""
    cog = bot.get_cog("Tickets")
    # 既存の保存値（50）とは別の、Bot より上位のロール（60）を選び直す。
    saved = _role(50)
    high = _role(60, position=70)
    channel = _channel()
    guild = _guild([saved, high], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )

    interaction = _interaction(user=member, guild=guild, db=bot.db, data={"values": ["60"]})
    await _role_select(view).callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "⚠️ 注意" in [field.name for field in embed.fields]
    stored = await ticket_service.get_panel(bot.db, panel.message_id)
    assert stored is not None and stored.support_role_ids == [60]


async def test_create_menu_reports_the_draft_when_the_channel_cannot_be_checked(bot):
    """下書きを保存する時点で設置先を確認できなければ、内容を更新しない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[])
    guild.get_channel = lambda channel_id: None
    guild.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(interaction)
    modal = interaction.response.send_modal.await_args.args[0]
    modal.title_input._value = "タイトル"

    submit = _interaction(user=member, guild=guild, db=bot.db, type_=discord.InteractionType.modal_submit)
    await modal.on_submit(submit)

    embed = submit.response.edit_message.await_args.kwargs["embed"]
    assert "確認できませんでした" in embed.description


async def test_publish_reports_a_member_that_cannot_be_fetched_again(bot):
    """設置の直前にメンバーを取得できなくなったら、投稿しない（fail-closed）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))
    calls = {"count": 0}

    def get_member(member_id):
        calls["count"] += 1
        return member if calls["count"] == 1 else None

    guild.get_member = get_member
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    guild.get_member = get_member
    await _button(view, "設置する").callback(interaction)

    channel.send.assert_not_awaited()
    assert (
        "メンバー情報を取得できませんでした"
        in interaction.edit_original_response.await_args.kwargs["embed"].description
    )


async def test_publish_reports_a_channel_it_cannot_check(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))
    guild.get_channel = lambda channel_id: channel if channel_id == member.id else None
    guild.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    channel.send.assert_not_awaited()
    assert (
        "設置先のチャンネルが見つかりません"
        in interaction.edit_original_response.await_args.kwargs["embed"].description
    )


async def test_edit_refuses_a_channel_the_runner_cannot_view(bot):
    cog = bot.get_cog("Tickets")
    channel = _channel(permissions={"view_channel": False})
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    await _make_panel(bot)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=channel, author=member, interaction=interaction)

    await cog.edit.callback(cog, ctx, None)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "操作できません"
    assert "見る権限" in embed.description


async def test_list_explains_when_there_is_no_panel(bot):
    cog = bot.get_cog("Tickets")
    guild = _guild([_role(50)], channels=[_channel()])
    ctx = _ctx(guild=guild, channel=_channel(), author=_member())

    await cog.list_panels.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "チケットパネルはありません"
    assert "/ticket panel" in embed.description


async def test_list_stops_at_the_field_limit(bot):
    """パネルが多くても Embed の上限で失敗しない（残りは「ほか」で示す）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    for index in range(26):
        await ticket_service.create_panel(
            bot.db, message_id=110000000000000200 + index, guild_id=1, channel_id=2, title=f"パネル{index}"
        )
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    ctx = _ctx(guild=guild, channel=channel, author=member, interaction=interaction)

    await cog.list_panels.callback(cog, ctx)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert len(embed.fields) == 25
    assert embed.fields[-1].name == "ほか"


# --------------------------------------------------------------------------- #
# 残りの失敗経路（カテゴリの種別・オートコンプリート・メニューの再送）
# --------------------------------------------------------------------------- #
async def test_publish_reports_a_category_that_is_not_a_category_channel(bot):
    """カテゴリとして渡された ID がテキストチャンネルなら、設置しない。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    guild.get_channel = lambda channel_id: None
    guild.fetch_channel = AsyncMock(return_value=_channel(555))
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=555)
    await _role_select(view).callback(_interaction(user=member, guild=guild, db=bot.db, data={"values": ["50"]}))

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "設置する").callback(interaction)

    channel.send.assert_not_awaited()
    assert "カテゴリが見つかりません" in interaction.edit_original_response.await_args.kwargs["embed"].description


async def test_autocomplete_skips_a_panel_whose_channel_is_not_cached(bot):
    """オートコンプリートは REST を呼ばない（キャッシュに無いパネルは候補に出さない）。"""
    guild = _guild([_role(50)], channels=[])
    member = _member()
    _remember(guild, member)
    await ticket_service.create_panel(bot.db, message_id=110000000000000007, guild_id=1, channel_id=2, title="消えた")
    interaction = SimpleNamespace(guild=guild, user=member, client=SimpleNamespace(db=bot.db))

    assert await tickets_module.panel_autocomplete(interaction, "") == []


async def test_autocomplete_ignores_a_number_outside_the_snowflake_range(bot):
    """SQLite の範囲を超える数字でも例外にせず、一覧の絞り込みとして扱う。"""
    guild = _guild([_role(50)], channels=[])
    member = _member()
    _remember(guild, member)
    interaction = SimpleNamespace(guild=guild, user=member, client=SimpleNamespace(db=bot.db))

    assert await tickets_module.panel_autocomplete(interaction, "9223372036854775808") == []


async def test_menu_falls_back_to_a_new_message_when_the_edit_fails(bot):
    """メニューの更新（`edit_original_response`）が失敗しても、内容は新しい返信で届ける。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    panel = await _make_panel(bot)
    view = cog._build_panel_view(
        guild=guild,
        owner_id=member.id,
        channel=channel,
        category_id=None,
        title_text=panel.title,
        description_text=panel.description,
        panel=panel,
    )
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    interaction.response.is_done = lambda: True
    interaction.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500), "unknown interaction")
    )

    await _button(view, "サポートロールを外す").callback(interaction)

    kwargs = interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert "サポートロール" in [field.name for field in kwargs["embed"].fields]


async def test_draft_updates_only_the_description(bot):
    """説明文だけを変えたときは、タイトルを送らない（他の人の同時編集を巻き戻さない）。"""
    cog = bot.get_cog("Tickets")
    channel = _channel()
    guild = _guild([_role(50)], channels=[channel])
    member = _member()
    view = cog._build_panel_view(guild=guild, owner_id=member.id, channel=channel, category_id=None)
    interaction = _interaction(user=member, guild=guild, db=bot.db)
    await _button(view, "タイトル・説明を編集").callback(interaction)
    modal = interaction.response.send_modal.await_args.args[0]
    modal.description_input._value = "説明だけ変更"

    submit = _interaction(user=member, guild=guild, db=bot.db, type_=discord.InteractionType.modal_submit)
    await modal.on_submit(submit)

    embed = submit.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == ticket_service.DEFAULT_PANEL_TITLE
    assert embed.description == "説明だけ変更"


async def test_edit_without_a_message_id_refuses_a_non_text_channel(bot):
    cog = bot.get_cog("Tickets")
    guild = _guild([_role(50)])
    member = _member()
    voice = MagicMock(spec=discord.VoiceChannel)
    voice.id = 2
    ctx = _ctx(guild=guild, channel=voice, author=member)

    await cog.edit.callback(cog, ctx, None)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "操作できません"
    assert "メッセージIDを指定してください" in embed.description
