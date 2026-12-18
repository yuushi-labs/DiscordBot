"""`cogs/antiraid/` の緊急ロックダウン・`/antibot`・`/antiraid status` の権限と境界。

アンチレイドの検知・処置そのものは `tests/test_detections.py` などで見ているが、
「サーバー管理を持たない人は確認ボタンを押せない」「すでにロックダウン中なら二重に
開始しない」「解除で復元できなかったチャンネルは残して再試行する」「`/antibot` の
変更は管理者だけ」といった権限・状態の分岐は実行されていなかった。ここでは偽の
Interaction と実 DB（`lockdowns` テーブル）で、状態が残る／残らないことを固定する。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import antiraid as antiraid_module
from services import detections, lockdown, slowmode

GUILD = 700
CHANNEL_ID = 800
PANEL_ID = 900
CONFIRM_ID = 901


def _member(member_id: int = 1, *, manage_guild: bool = True, administrator: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.display_name = "ゆうし"
    member.guild_permissions = discord.Permissions(
        manage_guild=manage_guild, administrator=administrator, manage_channels=True, view_channel=True
    )
    return member


def _channel(channel_id: int, *, fail: Exception | None = None, send_messages: bool = False) -> MagicMock:
    """ロックダウン中のチャンネル（`@everyone` の送信は既定で止まっている）。"""
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    overwrite = SimpleNamespace(send_messages=send_messages)
    channel.overwrites_for = MagicMock(return_value=overwrite)
    channel.set_permissions = AsyncMock(side_effect=fail)
    return channel


def _guild(channels: list[MagicMock] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "永山テストサーバー"
    guild.text_channels = channels if channels is not None else [_channel(11), _channel(12)]
    guild.default_role = SimpleNamespace(id=GUILD)
    guild.get_channel = MagicMock(
        side_effect=lambda channel_id: next((item for item in guild.text_channels if item.id == channel_id), None)
    )
    guild.get_role = MagicMock(return_value=None)
    guild.me = None
    return guild


def _interaction(*, db, guild=None, user=None, message_id: int = CONFIRM_ID) -> SimpleNamespace:
    guild = guild or _guild()
    message = SimpleNamespace(id=message_id, edit=AsyncMock())
    return SimpleNamespace(
        user=user if user is not None else _member(),
        guild=guild,
        guild_id=guild.id,
        message=message,
        channel=_channel(CHANNEL_ID),
        client=SimpleNamespace(db=db, user=SimpleNamespace(id=999)),
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=lambda: False,
        ),
        followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=PANEL_ID))),
        edit_original_response=AsyncMock(),
    )


def _ctx(*, db, guild=None, author=None) -> SimpleNamespace:
    ctx = SimpleNamespace(
        guild=guild or _guild(),
        channel=SimpleNamespace(id=CHANNEL_ID, mention=f"<#{CHANNEL_ID}>"),
        author=author if author is not None else _member(),
        bot=SimpleNamespace(db=db),
        interaction=None,
        invoked_subcommand=None,
    )
    ctx.reply = AsyncMock()
    ctx.send = AsyncMock(return_value=SimpleNamespace(id=CONFIRM_ID))
    ctx.defer = AsyncMock()
    return ctx


def _cog(bot) -> antiraid_module.AntiRaid:
    return bot.get_cog("AntiRaid")


def _globals(command) -> dict[str, object]:
    """拡張の読み込みはモジュールを再実行するため、Cog が実際に使う名前は関数の globals から差し替える。"""
    return command.callback.__globals__


async def _press(view, index: int, interaction) -> None:
    """`@discord.ui.button` はメソッドを Button に置き換えるため、子要素の callback を直接呼ぶ。"""
    await view.children[index].callback(interaction)


# --- チャンネル権限の復元 -------------------------------------------------


async def test_restore_channels_returns_only_the_send_permission():
    # ロックダウン中（送信 False）から、保存しておいた値（True）へ戻す。
    channel = _channel(11, send_messages=False)
    guild = _guild([channel])
    restored, remaining = await antiraid_module._restore_channels(guild, {"11": True})
    assert restored == 1
    assert remaining == {}
    kwargs = channel.set_permissions.await_args.kwargs
    assert kwargs["overwrite"].send_messages is True


async def test_restore_channels_skips_channels_deleted_meanwhile():
    guild = _guild([_channel(11)])
    restored, remaining = await antiraid_module._restore_channels(guild, {"999": True})
    assert restored == 0
    assert remaining == {}


async def test_restore_channels_keeps_channels_that_are_not_text():
    guild = _guild([_channel(11)])
    guild.get_channel = MagicMock(return_value=MagicMock(spec=discord.CategoryChannel))
    restored, remaining = await antiraid_module._restore_channels(guild, {"11": True})
    assert restored == 0
    assert remaining == {"11": True}


async def test_restore_channels_skips_a_channel_deleted_during_the_call():
    channel = _channel(11, fail=discord.NotFound(MagicMock(status=404), "Unknown Channel"))
    guild = _guild([channel])
    restored, remaining = await antiraid_module._restore_channels(guild, {"11": True})
    assert restored == 0
    assert remaining == {}


async def test_restore_channels_keeps_a_channel_that_failed():
    channel = _channel(11, fail=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    guild = _guild([channel])
    restored, remaining = await antiraid_module._restore_channels(guild, {"11": True})
    assert restored == 0
    assert remaining == {"11": True}


async def test_restore_channels_skips_a_key_that_is_not_a_channel_id():
    """壊れた・手で書き換えられたキーは復元対象から外し、他のチャンネルの復元を続ける。"""
    guild = _guild([_channel(11)])
    restored, remaining = await antiraid_module._restore_channels(guild, {"not-a-channel": True, "11": True})
    assert restored == 1
    assert remaining == {}


async def test_release_lockdown_finishes_even_with_an_unreadable_channel_key(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"bad": True, "11": True})
    restored, remaining, finished, _panel = await antiraid_module._release_lockdown(bot, guild)
    assert (restored, remaining, finished) == (1, {}, True)
    assert await lockdown.get_active(db, GUILD) is None


# --- payload の読み取り ---------------------------------------------------


def test_payload_id_rejects_values_that_could_point_at_another_target():
    assert antiraid_module._payload_id(True) is None
    assert antiraid_module._payload_id(1.5) is None
    assert antiraid_module._payload_id(0) is None
    assert antiraid_module._payload_id("-3") is None
    assert antiraid_module._payload_id("abc") is None
    assert antiraid_module._payload_id(object()) is None
    assert antiraid_module._payload_id(" 42 ") == 42


# --- 解除（コマンドとパネルで共通） ---------------------------------------


async def test_release_lockdown_reports_when_nothing_is_active(bot, db):
    restored, remaining, finished, panel = await antiraid_module._release_lockdown(bot, _guild())
    assert (restored, remaining, finished, panel) == (0, {}, False, None)


async def test_release_lockdown_restores_the_channels_and_clears_the_state(bot, db):
    guild = _guild([_channel(11), _channel(12)])
    await lockdown.begin(db, GUILD, {"11": True, "12": True})
    await lockdown.set_panel_message(db, GUILD, PANEL_ID)
    restored, remaining, finished, panel = await antiraid_module._release_lockdown(bot, guild)
    assert (restored, finished, panel) == (2, True, PANEL_ID)
    assert remaining == {}
    assert await lockdown.get_active(db, GUILD) is None


async def test_release_lockdown_keeps_the_state_when_a_channel_fails(bot, db):
    failing = _channel(11, fail=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    guild = _guild([failing, _channel(12)])
    await lockdown.begin(db, GUILD, {"11": True, "12": True})
    restored, remaining, finished, _panel = await antiraid_module._release_lockdown(bot, guild)
    assert restored == 1
    assert remaining == {"11": True}
    assert finished is True
    active = await lockdown.get_active(db, GUILD)
    assert active is not None
    assert active.previous == {"11": True}


# --- 解除パネルのボタン ---------------------------------------------------


async def test_panic_panel_requires_manage_guild(bot, db):
    view = antiraid_module.PanicPanelView(bot)
    interaction = _interaction(db=db, user=_member(manage_guild=False))
    await _press(view, 0, interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "権限がありません" in (embed.title or "")
    interaction.response.defer.assert_not_awaited()


async def test_panic_panel_reports_when_the_lockdown_is_already_over(bot, db):
    view = antiraid_module.PanicPanelView(bot)
    interaction = _interaction(db=db)
    await _press(view, 0, interaction)
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "解除できませんでした"


async def test_panic_panel_reports_the_channels_it_could_not_restore(bot, db):
    failing = _channel(11, fail=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    guild = _guild([failing])
    await lockdown.begin(db, GUILD, {"11": True})
    view = antiraid_module.PanicPanelView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "一部のチャンネルを復元できませんでした"
    assert await lockdown.get_active(db, GUILD) is not None


async def test_panic_panel_finishes_the_release(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    view = antiraid_module.PanicPanelView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "ロックダウンを解除しました"
    assert interaction.edit_original_response.await_args.kwargs["view"] is None
    assert await lockdown.get_active(db, GUILD) is None


# --- 確認パネルの「開始」 -------------------------------------------------


async def _claim_confirmation(db, message_id: int = CONFIRM_ID) -> None:
    from services import view_state

    await view_state.save(db, message_id=message_id, guild_id=GUILD, kind="panic_confirm", payload={"channel_count": 2})


async def test_panic_confirm_requires_manage_guild(bot, db):
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, user=_member(manage_guild=False))
    await _press(view, 0, interaction)
    assert "権限がありません" in (interaction.response.send_message.await_args.kwargs["embed"].title or "")


async def test_panic_confirm_gives_up_when_the_defer_fails(bot, db):
    await _claim_confirmation(db)
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db)
    interaction.response.defer = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    await _press(view, 0, interaction)
    interaction.followup.send.assert_not_awaited()


async def test_panic_confirm_refuses_a_second_press(bot, db):
    await _claim_confirmation(db)
    view = antiraid_module.PanicConfirmView(bot)
    first = _interaction(db=db)
    await _press(view, 0, first)
    assert first.followup.send.await_count == 1
    second = _interaction(db=db)
    await _press(view, 0, second)
    embed = second.followup.send.await_args.kwargs["embed"]
    assert embed.title == "この確認は操作済みです"


async def test_panic_confirm_refuses_when_a_lockdown_is_already_active(bot, db):
    await _claim_confirmation(db)
    await lockdown.begin(db, GUILD, {"11": True})
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db)
    await _press(view, 0, interaction)
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "すでにロックダウン中です"
    # 確認パネルは操作済みとして消す（押し直しても何も起きない）。
    assert interaction.message.edit.await_count == 0


async def test_panic_confirm_refuses_when_the_state_races(bot, db):
    await _claim_confirmation(db)
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db)
    original = antiraid_module.lockdown.begin
    antiraid_module.lockdown.begin = AsyncMock(return_value=None)
    try:
        await _press(view, 0, interaction)
    finally:
        antiraid_module.lockdown.begin = original
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "すでにロックダウン中です"


async def test_panic_confirm_locks_every_channel_and_records_it(bot, db):
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True), _channel(12, send_messages=True)])
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    panel_embed = interaction.followup.send.await_args
    assert "2 / 2" in (panel_embed.kwargs["embed"].description or "")
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.previous == {"11": True, "12": True}
    assert active.panel_message_id == PANEL_ID
    assert interaction.edit_original_response.await_args.kwargs["embed"].title == "ロックダウンを開始しました"


async def test_panic_confirm_keeps_going_when_a_channel_cannot_be_locked(bot, db):
    await _claim_confirmation(db)
    failing = _channel(11, fail=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    guild = _guild([failing, _channel(12)])
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    panel = interaction.followup.send.await_args.kwargs["embed"]
    assert "1 / 2" in (panel.description or "")


# --- 確認パネルの「中止」 -------------------------------------------------


async def test_panic_abort_requires_manage_guild(bot, db):
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, user=_member(manage_guild=False))
    await _press(view, 1, interaction)
    assert "権限がありません" in (interaction.response.send_message.await_args.kwargs["embed"].title or "")


async def test_panic_abort_refuses_without_a_message(bot, db):
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db)
    interaction.message = None
    await _press(view, 1, interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "この確認は操作済みです"


async def test_panic_abort_refuses_a_finished_confirmation(bot, db):
    await _claim_confirmation(db)
    view = antiraid_module.PanicConfirmView(bot)
    first = _interaction(db=db)
    await _press(view, 1, first)
    second = _interaction(db=db)
    await _press(view, 1, second)
    embed = second.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "この確認は操作済みです"


async def test_panic_abort_keeps_the_channels_unlocked(bot, db):
    from services import view_state

    await _claim_confirmation(db)
    guild = _guild([_channel(11)])
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 1, interaction)
    embed = interaction.response.edit_message.await_args.kwargs["embed"]
    assert embed.title == "中止しました"
    # 中止は `response.edit_message` でこの場で閉じ、確認の状態も消す（押し直せない）。
    assert interaction.response.edit_message.await_args.kwargs["view"] is None
    assert await view_state.get(db, CONFIRM_ID) is None
    assert guild.text_channels[0].set_permissions.await_count == 0
    assert await lockdown.get_active(db, GUILD) is None


# --- /panic ---------------------------------------------------------------


async def test_panic_group_explains_the_usage(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic.callback(cog, ctx)
    assert ctx.reply.await_args.kwargs["embed"].title == "緊急ロックダウン"


async def test_panic_on_refuses_when_already_locked(bot, db):
    cog = _cog(bot)
    await lockdown.begin(db, GUILD, {"11": True})
    ctx = _ctx(db=db)
    await cog.panic_on.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "すでにロックダウン中です"


async def test_panic_on_posts_the_confirmation_panel(bot, db):
    from services import view_state

    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_on.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "🚨 緊急ロックダウンの確認"
    assert "2 件" in (embed.description or "")
    state = await view_state.get(db, CONFIRM_ID)
    assert state is not None and state.kind == "panic_confirm"


async def test_panic_off_reports_when_nothing_is_active(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_off.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "解除できませんでした"


async def test_panic_off_reports_channels_it_could_not_restore(bot, db):
    cog = _cog(bot)
    failing = _channel(11, fail=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    guild = _guild([failing])
    await lockdown.begin(db, GUILD, {"11": True})
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_off.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "一部のチャンネルを復元できませんでした"


async def test_panic_off_finishes_and_deletes_the_panel_state(bot, db):
    from services import view_state

    cog = _cog(bot)
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    await lockdown.set_panel_message(db, GUILD, PANEL_ID)
    await view_state.save(db, message_id=PANEL_ID, guild_id=GUILD, kind="panic_panel", payload={})
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_off.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "ロックダウンを解除しました"
    assert "1 件" in (embed.description or "")
    assert await view_state.get(db, PANEL_ID) is None


# --- /antiraid status -----------------------------------------------------


async def test_antiraid_group_explains_the_usage(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.antiraid.callback(cog, ctx)
    assert ctx.reply.await_args.kwargs["embed"].title == "荒らし対策"


async def test_antiraid_status_shows_the_defaults(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.status.callback(cog, ctx)
    embed = ctx.reply.await_args.kwargs["embed"]
    values = {field.name: field.value for field in embed.fields}
    assert values["緊急ロックダウン"] == "なし"
    assert values["一時スローモード"] == "なし"
    assert values["最近の検知"] == "なし"


async def test_antiraid_status_shows_lockdown_guards_and_recent_detections(bot, db):
    cog = _cog(bot)
    await lockdown.begin(db, GUILD, {"11": True})
    await slowmode.begin(db, guild_id=GUILD, channel_id=CHANNEL_ID, original_delay=0, applied_delay=30, hold_seconds=60)
    await detections.record(
        db, guild_id=GUILD, user_id=5, rule="spam", heat=12.0, action="delete", dry_run=False, channel_id=CHANNEL_ID
    )
    ctx = _ctx(db=db)
    await cog.status.callback(cog, ctx)
    values = {field.name: field.value for field in ctx.reply.await_args.kwargs["embed"].fields}
    assert values["緊急ロックダウン"] == "有効"
    assert f"<#{CHANNEL_ID}>" in values["一時スローモード"]
    assert "<@5>" in values["最近の検知"]


# --- /antibot -------------------------------------------------------------


async def test_antibot_status_shows_the_current_settings(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.antibot.callback(cog, ctx, None, None)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "不正" in (embed.title or "") or "Bot" in (embed.description or "")


async def test_antibot_changes_require_administrator(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=False))
    await cog.antibot.callback(cog, ctx, "on", None)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "権限がありません"
    ctx.defer.assert_not_awaited()


async def test_antibot_toggles_a_switch(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=True))
    await cog.antibot.callback(cog, ctx, " on ", None)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "設定を変更しました"
    assert "ON" in (embed.description or "")


async def test_antibot_reports_a_rejected_toggle(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=True))
    globals_ = _globals(cog.antibot)
    original = globals_["update_settings"]
    globals_["update_settings"] = AsyncMock(side_effect=ValueError("だめです"))
    try:
        await cog.antibot.callback(cog, ctx, "webhook_on", None)
    finally:
        globals_["update_settings"] = original
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "設定を保存できません"


async def test_antibot_adds_an_allowed_bot(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=True))
    await cog.antibot.callback(cog, ctx, "allowbot", "123456789012345678")
    embed = ctx.send.await_args.kwargs["embed"]
    assert "追加しました" in (embed.description or "")


async def test_antibot_removes_an_allowed_bot(bot, db):
    from services.guild_settings import update_id_list

    cog = _cog(bot)
    await update_id_list(db, GUILD, field="allowed_bot_ids", target_id=123456789012345678, add=True)
    ctx = _ctx(db=db, author=_member(administrator=True))
    await cog.antibot.callback(cog, ctx, "unallowbot", "123456789012345678")
    embed = ctx.send.await_args.kwargs["embed"]
    assert "削除しました" in (embed.description or "")


async def test_antibot_reports_an_unchanged_list(bot, db):
    from services.guild_settings import update_id_list

    cog = _cog(bot)
    await update_id_list(db, GUILD, field="allowed_bot_ids", target_id=123456789012345678, add=True)
    ctx = _ctx(db=db, author=_member(administrator=True))
    await cog.antibot.callback(cog, ctx, "allowbot", "123456789012345678")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "変更はありません"


async def test_antibot_explains_how_to_specify_a_target(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=True))
    await cog.antibot.callback(cog, ctx, "allowbot", "not-an-id")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "使い方"


async def test_antibot_exempts_a_channel(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=True))
    await cog.antibot.callback(cog, ctx, "exempt", f"<#{CHANNEL_ID}>")
    embed = ctx.send.await_args.kwargs["embed"]
    assert "監視除外チャンネル" in (embed.description or "")
    assert f"<#{CHANNEL_ID}>" in (embed.description or "")


async def test_antibot_reports_a_rejected_list_change(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=True))
    globals_ = _globals(cog.antibot)
    original = globals_["update_id_list"]
    globals_["update_id_list"] = AsyncMock(side_effect=ValueError("上限です"))
    try:
        await cog.antibot.callback(cog, ctx, "allowwebhook", "123456789012345678")
    finally:
        globals_["update_id_list"] = original
    assert ctx.send.await_args.kwargs["embed"].title == "設定を保存できません"


async def test_antibot_explains_an_unknown_action(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db, author=_member(administrator=True))
    await cog.antibot.callback(cog, ctx, "unknown", None)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "使い方"
    assert "allowbot" in (embed.description or "")
