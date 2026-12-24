"""ボタン式ロールパネル（`RolePanelButtonView`）の回帰テスト。

固定スロットの `custom_id`（`rolepanel:button:a` 〜 `t`）で、メッセージ ID から DB の
パネルを引き直してロールを付け外しする。永続 View（パネル未指定で登録するインスタンス）の
コールバックも同じように動くこと、無効なスロット・表示形式の変更・付与直前の再検証を確かめる。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from cogs.rolepanel import RolePanelButtonView, rolepanel_service
from cogs.rolepanel.views_buttons import BUTTON_SLOTS
from services import rolepanel

from .test_rolepanel_ux import _channel, _guild, _interaction, _member, _role


async def _make_button_panel(bot, *, mode: str = "multi", role_ids: list[int] | None = None):
    return await rolepanel.create_panel(
        bot.db,
        message_id=110000000000000002,
        guild_id=1,
        channel_id=2,
        title="ボタン式",
        description="説明",
        mode=mode,
        role_ids=role_ids or [50, 51],
        style="button",
    )


def _msg(message_id: int):
    return SimpleNamespace(id=message_id)


def _press_interaction(*, user, guild, db, message_id: int, slot: str):
    interaction = _interaction(user=user, guild=guild, db=db, data={"custom_id": slot})
    interaction.message = _msg(message_id)
    return interaction


def test_view_builds_twenty_fixed_slots_and_labels():
    guild = _guild([_role(50), _role(51)])
    panel = rolepanel.RolePanel(message_id=1, guild_id=1, channel_id=2, title="t", role_ids=[50, 51], style="button")
    view = RolePanelButtonView(panel, guild)
    items = [item for item in view.children if isinstance(item, discord.ui.Button)]
    slot_buttons = [item for item in items if item.custom_id in BUTTON_SLOTS]
    assert [button.custom_id for button in slot_buttons] == list(BUTTON_SLOTS)
    assert slot_buttons[0].label == "ロール50"
    assert slot_buttons[1].label == "ロール51"
    assert slot_buttons[0].disabled is False and slot_buttons[1].disabled is False
    assert slot_buttons[2].disabled is True
    # 20 個 + 表示更新 + 所持ロール確認。5 行に収まる。
    assert len(items) == 22
    assert max(item.row for item in items) == 4
    assert view.timeout is None


def test_registered_view_without_panel_disables_all_slots():
    view = RolePanelButtonView()
    slots = [item for item in view.children if item.custom_id in BUTTON_SLOTS]
    assert len(slots) == 20
    assert all(item.disabled for item in slots)


async def test_press_slot_adds_role_via_persistent_view(bot):
    role_a = _role(50)
    role_b = _role(51)
    channel = _channel()
    guild = _guild([role_a, role_b], channels=[channel])
    member = _member()
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    member.roles = []
    panel = await _make_button_panel(bot)

    # 登録される永続 View（パネル未指定）のコールバックでも DB から引き直して動く。
    view = RolePanelButtonView()
    interaction = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:a"
    )
    await view.press_slot(interaction)

    member.add_roles.assert_awaited_once_with(role_a, reason="ロールパネル")
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "ロールを変更しました" in embed.title
    assert role_a.mention in embed.description


async def test_press_slot_single_mode_switches_roles(bot):
    role_a = _role(50)
    role_b = _role(51)
    channel = _channel()
    guild = _guild([role_a, role_b], channels=[channel])
    member = _member()
    member.roles = [role_a]
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    panel = await _make_button_panel(bot, mode="single")

    view = RolePanelButtonView(panel, guild)
    interaction = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:b"
    )
    await view.press_slot(interaction)

    member.add_roles.assert_awaited_once_with(role_b, reason="ロールパネル")
    member.remove_roles.assert_awaited_once_with(role_a, reason="ロールパネル")


async def test_press_slot_rejects_out_of_range_and_wrong_style(bot):
    role_a = _role(50)
    guild = _guild([role_a])
    member = _member()
    panel = await _make_button_panel(bot, role_ids=[50])
    view = RolePanelButtonView(panel, guild)

    # 2 番目のスロットはロールが 1 個しかないので使えない。
    interaction = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:b"
    )
    await view.press_slot(interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "使えません" in embed.title

    # 表示形式がセレクト式に変わっていたら押させない。
    await rolepanel.update_panel(bot.db, panel.message_id, guild_id=1, style="select")
    interaction2 = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:a"
    )
    await view.press_slot(interaction2)
    embed2 = interaction2.response.send_message.await_args.kwargs["embed"]
    assert "古くなって" in embed2.title

    # 未登録のスロット名は拒否する。
    interaction3 = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:zzz"
    )
    await view.press_slot(interaction3)
    assert interaction3.response.send_message.await_args.kwargs["ephemeral"] is True


async def test_press_slot_revalidates_dangerous_role_before_granting(bot):
    dangerous = _role(50, permissions=discord.Permissions(administrator=True))
    guild = _guild([dangerous])
    member = _member()
    member.roles = []
    member.add_roles = AsyncMock()
    panel = await _make_button_panel(bot, role_ids=[50])

    view = RolePanelButtonView(panel, guild)
    interaction = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:a"
    )
    await view.press_slot(interaction)

    member.add_roles.assert_not_awaited()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "変更できません" in embed.title


async def test_refresh_and_check_buttons_delegate(bot):
    role_a = _role(50)
    channel = _channel()
    guild = _guild([role_a], channels=[channel])
    member = _member()
    panel = await _make_button_panel(bot, role_ids=[50])
    refresh = AsyncMock(return_value=True)
    view = RolePanelButtonView(panel, guild, refresh=refresh)

    refresh_button = next(item for item in view.children if item.custom_id == "rolepanel:button:refresh")
    check_button = next(item for item in view.children if item.custom_id == "rolepanel:button:check")

    interaction = _interaction(user=member, guild=guild, db=bot.db)
    interaction.message = _msg(panel.message_id)
    await refresh_button.callback(interaction)
    refresh.assert_awaited_once()
    interaction.response.defer.assert_awaited()

    check_interaction = _interaction(user=member, guild=guild, db=bot.db)
    check_interaction.message = _msg(panel.message_id)
    await check_button.callback(check_interaction)
    embed = check_interaction.response.send_message.await_args.kwargs["embed"]
    assert "あなたの所持ロール" in embed.title
    # パネル View の型は操作方式で切り替わる。
    cog = bot.get_cog("RolePanel")
    # 拡張のロードでパッケージが再実行されるため、クラスは名前で確かめる。
    assert type(cog.panel_view(panel, guild)).__name__ == "RolePanelButtonView"
    select_panel = await rolepanel.create_panel(
        bot.db, message_id=110000000000000003, guild_id=1, channel_id=2, title="選択式", role_ids=[50]
    )
    assert type(cog.panel_view(select_panel, guild)).__name__ == "RolePanelView"


async def test_rolepanel_embed_shows_style_and_button_default_text():
    guild = _guild([_role(50)])
    panel = rolepanel.RolePanel(message_id=1, guild_id=1, channel_id=2, title="t", role_ids=[50], style="button")
    embed = rolepanel_service.STYLE_LABELS
    from cogs.rolepanel import panel_embed

    built = panel_embed(panel, guild)
    assert "ボタン" in built.description
    values = {f.name: f.value for f in built.fields}
    assert values["操作方式"] == embed["button"]


async def test_press_slot_refuses_when_button_label_is_stale(bot):
    """Web 保存などでメッセージが古いまま（並びが変わった）ときは、違うロールを配らず拒否する。"""
    role_a = _role(50)
    role_b = _role(51)
    guild = _guild([role_a, role_b])
    member = _member()
    member.roles = []
    member.add_roles = AsyncMock()
    panel = await _make_button_panel(bot)

    # Web で並びを入れ替えた（DB は [51, 50]）が、画面のボタンは古い表示のまま（a="ロール50"）。
    await rolepanel.update_panel(bot.db, panel.message_id, guild_id=1, role_ids=[51, 50])
    interaction = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:a"
    )
    interaction.message = SimpleNamespace(
        id=panel.message_id,
        components=[SimpleNamespace(children=[SimpleNamespace(custom_id="rolepanel:button:a", label="ロール50")])],
    )
    await RolePanelButtonView().press_slot(interaction)

    member.add_roles.assert_not_awaited()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "古くなって" in embed.title


async def test_press_slot_accepts_when_button_label_matches(bot):
    role_a = _role(50)
    guild = _guild([role_a])
    member = _member()
    member.roles = []
    member.add_roles = AsyncMock()
    panel = await _make_button_panel(bot, role_ids=[50])
    interaction = _press_interaction(
        user=member, guild=guild, db=bot.db, message_id=panel.message_id, slot="rolepanel:button:a"
    )
    interaction.message = SimpleNamespace(
        id=panel.message_id,
        components=[SimpleNamespace(children=[SimpleNamespace(custom_id="rolepanel:button:a", label="ロール50")])],
    )
    await RolePanelButtonView().press_slot(interaction)
    member.add_roles.assert_awaited_once_with(role_a, reason="ロールパネル")
