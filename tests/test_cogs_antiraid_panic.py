"""`cogs/antiraid/` の緊急ロックダウン・`/antibot`・`/antiraid status` の権限と境界。

アンチレイドの検知・処置そのものは `tests/test_detections.py` などで見ているが、
「サーバー管理を持たない人は確認ボタンを押せない」「すでにロックダウン中なら二重に
開始しない」「解除で復元できなかったチャンネルは残して再試行する」「`/antibot` の
変更は管理者だけ」といった権限・状態の分岐は実行されていなかった。ここでは偽の
Interaction と実 DB（`lockdowns` テーブル）で、状態が残る／残らないことを固定する。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
    restored, remaining, finished, _panel, _skipped = await antiraid_module._release_lockdown(bot, guild)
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
    restored, remaining, finished, panel, skipped = await antiraid_module._release_lockdown(bot, _guild())
    assert (restored, remaining, finished, panel, skipped) == (0, {}, False, None, [])


async def test_release_lockdown_restores_the_channels_and_clears_the_state(bot, db):
    guild = _guild([_channel(11), _channel(12)])
    await lockdown.begin(db, GUILD, {"11": True, "12": True})
    await lockdown.set_panel_message(db, GUILD, PANEL_ID)
    restored, remaining, finished, panel, _skipped = await antiraid_module._release_lockdown(bot, guild)
    assert (restored, finished, panel) == (2, True, PANEL_ID)
    assert remaining == {}
    assert await lockdown.get_active(db, GUILD) is None


async def test_release_lockdown_keeps_the_state_when_a_channel_fails(bot, db):
    failing = _channel(11, fail=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    guild = _guild([failing, _channel(12)])
    await lockdown.begin(db, GUILD, {"11": True, "12": True})
    restored, remaining, finished, _panel, _skipped = await antiraid_module._release_lockdown(bot, guild)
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


# --- Incident Actions（招待の一時停止・DM 制限） -----------------------------


def _incident_record(*, pending: list[str] | None = None, until: str | None = None):
    moment = until or (datetime.now(UTC) + timedelta(hours=12)).isoformat()
    return lockdown.IncidentActions(
        applied=["invites", "dms"],
        pending=["invites", "dms"] if pending is None else pending,
        until=moment,
        applied_at=datetime.now(UTC).isoformat(),
        actor_id=1,
    )


def _paused_like_record(guild, record, bot) -> None:
    """Discord 側の現在の一時停止期限を記録と同じ値にし、解除直前の取得もその値を返す。"""
    moment = datetime.fromisoformat(record.until)
    guild.invites_paused_until = moment
    guild.dms_paused_until = moment
    bot.fetch_guild = AsyncMock(return_value=guild)


async def test_panic_confirm_does_not_touch_incident_actions_by_default(bot, db):
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True)])
    guild.edit = AsyncMock()
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    guild.edit.assert_not_awaited()
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.incident_actions.pending == []


async def test_panic_confirm_applies_incident_actions_when_opted_in(bot, db):
    from datetime import UTC, datetime, timedelta

    from services.guild_settings import update_settings

    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=12)
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True)])
    guild.edit = AsyncMock()
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    before = datetime.now(UTC)
    await _press(view, 0, interaction)

    kwargs = guild.edit.await_args.kwargs
    assert set(kwargs) == {"invites_disabled_until", "dms_disabled_until"}
    until = kwargs["invites_disabled_until"]
    assert until == kwargs["dms_disabled_until"]
    assert until.tzinfo is not None
    assert timedelta(hours=11, minutes=59) <= until - before <= timedelta(hours=12, minutes=1)

    active = await lockdown.get_active(db, GUILD)
    assert active is not None
    assert active.incident_actions.pending == ["invites", "dms"]
    assert active.incident_actions.until == until.isoformat()
    panel = interaction.followup.send.await_args.kwargs["embed"]
    assert "招待の一時停止・DM 制限" in (panel.description or "")
    assert interaction.edit_original_response.await_args.kwargs["embed"].title == "ロックダウンを開始しました"


async def test_panic_confirm_clamps_configured_hours_to_24(bot, db):
    from datetime import UTC, datetime, timedelta

    from services.guild_settings import update_settings

    saved = await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=72)
    assert saved.panic_incident_actions_hours == 24
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True)])
    guild.edit = AsyncMock()
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    before = datetime.now(UTC)
    await _press(view, 0, interaction)
    until = guild.edit.await_args.kwargs["invites_disabled_until"]
    assert until - before <= timedelta(hours=24, minutes=1)
    assert timedelta(hours=23, minutes=59) <= until - before


async def test_panic_confirm_keeps_locking_when_incident_actions_are_forbidden(bot, db):
    from services.guild_settings import update_settings

    await update_settings(db, GUILD, panic_incident_actions_enabled=True)
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True), _channel(12, send_messages=True)])
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)

    assert guild.text_channels[0].set_permissions.await_count == 1
    assert guild.text_channels[1].set_permissions.await_count == 1
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.previous == {"11": True, "12": True}
    assert active.incident_actions.pending == []
    panel = interaction.followup.send.await_args.kwargs["embed"]
    assert "適用できませんでした" in (panel.description or "")
    assert "チャンネルのロックは完了しています" in (panel.description or "")
    assert interaction.edit_original_response.await_args.kwargs["embed"].title == "ロックダウンを開始しました"


async def test_panic_confirm_records_incident_results_in_audit_log(bot, db):
    import json

    from services import logging as audit_service
    from services.guild_settings import update_settings

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=12)
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True)])
    guild.edit = AsyncMock()
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)

    cursor = await db.conn.execute(
        "SELECT event_type, actor_id, detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC",
        (GUILD,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert row["event_type"] == "antiraid_panic"
    assert row["actor_id"] == 1
    detail = json.loads(row["detail"])
    assert detail["reason"] == "緊急ロックダウン開始"
    assert "招待の一時停止・DM 制限を設定" in detail["result"]
    assert detail.get("error", "") == ""


async def test_panic_confirm_records_failure_reason_in_audit_log(bot, db):
    import json

    from services import logging as audit_service
    from services.guild_settings import update_settings

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    await update_settings(db, GUILD, panic_incident_actions_enabled=True)
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True)])
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)

    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC",
        (GUILD,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    detail = json.loads(row["detail"])
    assert "失敗" in detail["result"]
    assert "サーバーの管理" in detail["error"]


async def test_release_clears_only_the_incident_actions_moriq_set(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record(pending=["dms"])
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    restored, remaining, finished, _panel, _skipped = await antiraid_module._release_lockdown(bot, guild)
    assert (restored, remaining, finished) == (1, {}, True)
    guild.edit.assert_awaited_once_with(dms_disabled_until=None)
    assert await lockdown.get_active(db, GUILD) is None
    latest = await lockdown.get_latest(db, GUILD)
    assert latest is not None
    assert latest.incident_actions.pending == []
    assert latest.incident_actions.cleared_at is not None


async def test_release_clears_both_incident_actions_on_success(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    await antiraid_module._release_lockdown(bot, guild)
    guild.edit.assert_awaited_once_with(invites_disabled_until=None, dms_disabled_until=None)


async def test_release_keeps_lockdown_active_when_incident_clear_fails_and_retry_succeeds(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))

    (
        restored,
        remaining,
        finished,
        _panel,
        pending,
        error,
        skipped,
    ) = await antiraid_module._release_lockdown_with_result(bot, guild)
    assert (restored, remaining, finished) == (1, {}, True)
    assert pending == ["invites", "dms"]
    assert skipped == []
    assert "サーバーの管理" in error
    active = await lockdown.get_active(db, GUILD)
    assert active is not None  # 再試行できるよう有効なまま
    assert active.previous == {}
    assert active.incident_actions.pending == ["invites", "dms"]
    assert "サーバーの管理" in active.incident_actions.last_error

    guild.edit = AsyncMock()
    (
        restored,
        remaining,
        finished,
        _panel,
        pending,
        error,
        skipped,
    ) = await antiraid_module._release_lockdown_with_result(bot, guild)
    assert (restored, remaining, finished, pending, error, skipped) == (0, {}, True, [], "", [])
    guild.edit.assert_awaited_once_with(invites_disabled_until=None, dms_disabled_until=None)
    assert await lockdown.get_active(db, GUILD) is None


async def test_panic_off_reports_incident_clear_failure(bot, db):
    cog = _cog(bot)
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_off.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "招待停止・DM制限を解除できませんでした"
    assert "サーバーの管理" in (embed.description or "")
    assert await lockdown.get_active(db, GUILD) is not None


async def test_panic_off_mentions_incident_actions_cleared(bot, db):
    cog = _cog(bot)
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_off.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "ロックダウンを解除しました"
    assert "招待の一時停止・DM 制限も解除しました" in (embed.description or "")


async def test_panic_panel_release_reports_incident_clear_failure(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    view = antiraid_module.PanicPanelView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "招待停止・DM制限を解除できませんでした"


async def test_panic_panel_release_mentions_incident_actions_cleared(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    view = antiraid_module.PanicPanelView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.title == "ロックダウンを解除しました"
    assert "招待の一時停止・DM 制限も解除しました" in (embed.description or "")


async def test_panic_on_confirmation_mentions_incident_actions_when_enabled(bot, db):
    from services.guild_settings import update_settings

    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=12)
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_on.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "🚨 緊急ロックダウンの確認"
    assert "招待の一時停止・DM 制限" in (embed.description or "")
    assert "12 時間" in (embed.description or "")


async def test_panic_incident_status_shows_settings_live_state_and_pending(bot, db):
    from datetime import UTC, datetime

    from services.guild_settings import update_settings

    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=8)
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    await lockdown.set_incident_actions(
        db, GUILD, started_at=started.started_at, incident_actions=_incident_record(pending=["dms"])
    )
    guild = _guild()
    until = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    guild.invites_paused_until = until
    guild.dms_paused_until = None
    cog = _cog(bot)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx, None, None)
    values = {field.name: field.value for field in ctx.send.await_args.kwargs["embed"].fields}
    assert values["設定"] == "ON"
    assert "8 時間" in values["期限"]
    assert values["Discord の招待の一時停止"] != "なし"
    assert values["Discord の DM 制限"] == "なし"
    assert values["Moriq が設定した未解除"] == "DM 制限"


async def test_panic_incident_toggles_settings_and_audits(bot, db):
    from services import logging as audit_service
    from services.guild_settings import get_settings

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_incident.callback(cog, ctx, "on", None)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "設定を変更しました"
    assert "ON" in (embed.description or "")
    assert (await get_settings(db, GUILD)).panic_incident_actions_enabled is True

    ctx2 = _ctx(db=db)
    await cog.panic_incident.callback(cog, ctx2, "off", None)
    assert (await get_settings(db, GUILD)).panic_incident_actions_enabled is False

    cursor = await db.conn.execute("SELECT detail FROM audit_log_events WHERE guild_id = ? ORDER BY id ASC", (GUILD,))
    rows = await cursor.fetchall()
    await cursor.close()
    assert len(rows) == 2
    assert "OFF → ON" in rows[0]["detail"]
    assert "ON → OFF" in rows[1]["detail"]


async def test_panic_incident_hours_clamps_and_rejects_invalid(bot, db):
    from services.guild_settings import get_settings

    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_incident.callback(cog, ctx, "hours", "72")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "設定を変更しました"
    assert "24 時間" in (embed.description or "")
    assert (await get_settings(db, GUILD)).panic_incident_actions_hours == 24

    ctx2 = _ctx(db=db)
    await cog.panic_incident.callback(cog, ctx2, "hours", "abc")
    assert ctx2.send.await_args.kwargs["embed"].title == "使い方"


async def test_panic_incident_clear_reports_nothing_and_clears_pending(bot, db):
    cog = _cog(bot)
    guild = _guild()
    guild.edit = AsyncMock()
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx, "clear", None)
    assert ctx.send.await_args.kwargs["embed"].title == "解除するものはありません"
    guild.edit.assert_not_awaited()

    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    ctx2 = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx2, "clear", None)
    embed = ctx2.send.await_args.kwargs["embed"]
    assert embed.title == "追加アクションを解除しました"
    assert "チャンネルのロックダウンは続いています" in (embed.description or "")
    guild.edit.assert_awaited_once_with(invites_disabled_until=None, dms_disabled_until=None)
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.incident_actions.pending == []


async def test_panic_incident_clear_keeps_pending_on_failure(bot, db):
    cog = _cog(bot)
    guild = _guild()
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx, "clear", None)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "解除できませんでした"
    assert "サーバーの管理" in (embed.description or "")
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.incident_actions.pending == ["invites", "dms"]


async def test_panic_incident_explains_unknown_action(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_incident.callback(cog, ctx, "unknown", None)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "使い方"
    assert "status" in (embed.description or "")


async def test_antiraid_status_shows_incident_actions_setting_and_pending(bot, db):
    from services.guild_settings import update_settings

    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=12)
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    await lockdown.set_incident_actions(
        db, GUILD, started_at=started.started_at, incident_actions=_incident_record(pending=["invites"])
    )
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.status.callback(cog, ctx)
    values = {field.name: field.value for field in ctx.reply.await_args.kwargs["embed"].fields}
    assert "ON（12時間）" in values["パニック時の追加アクション"]
    assert "招待の一時停止" in values["パニック時の追加アクション"]


# --- Qodo レビュー反映（権利の境界・期限切れ・ロールバック・監査の順序） ------


async def test_apply_does_not_claim_a_pause_discord_already_has(bot, db):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    guild = _guild()
    existing = datetime.now(UTC) + timedelta(hours=3)
    guild.invites_paused_until = existing
    guild.dms_paused_until = None
    guild.edit = AsyncMock()
    settings = SimpleNamespace(panic_incident_actions_enabled=True, panic_incident_actions_hours=12)
    started = await lockdown.begin(db, GUILD, {"11": True})
    assert started is not None
    record, error, attempted = await antiraid_module._apply_panic_incident_actions(
        db, guild, settings, started_at=started.started_at, actor_id=1
    )
    assert error is None and record is not None
    assert attempted == ["dms"]
    kwargs = guild.edit.await_args.kwargs
    assert set(kwargs) == {"dms_disabled_until"}  # すでに一時停止中の招待は触らない
    assert record.applied == ["dms"] and record.pending == ["dms"]


async def test_apply_skips_when_discord_already_paused_both(bot, db):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    guild = _guild()
    existing = datetime.now(UTC) + timedelta(hours=3)
    guild.invites_paused_until = existing
    guild.dms_paused_until = existing
    guild.edit = AsyncMock()
    settings = SimpleNamespace(panic_incident_actions_enabled=True, panic_incident_actions_hours=12)
    started = await lockdown.begin(db, GUILD, {"11": True})
    assert started is not None
    record, error, attempted = await antiraid_module._apply_panic_incident_actions(
        db, guild, settings, started_at=started.started_at
    )
    assert (record, error, attempted) == (None, None, [])
    guild.edit.assert_not_awaited()


async def test_apply_reports_when_saving_and_rollback_both_fail(bot, db):
    from types import SimpleNamespace

    guild = _guild()
    edit_calls: list[dict] = []

    async def fake_edit(**kwargs):
        edit_calls.append(kwargs)
        if len(edit_calls) == 1:
            # 適用直後は Discord 側の期限が設定した until と一致している。
            guild.invites_paused_until = kwargs["invites_disabled_until"]
            guild.dms_paused_until = kwargs["dms_disabled_until"]
            return None
        raise discord.Forbidden(MagicMock(status=403), "Missing Access")

    guild.edit = AsyncMock(side_effect=fake_edit)
    settings = SimpleNamespace(panic_incident_actions_enabled=True, panic_incident_actions_hours=12)
    started = await lockdown.begin(db, GUILD, {"11": True})
    assert started is not None
    original = antiraid_module.lockdown.set_incident_actions
    antiraid_module.lockdown.set_incident_actions = AsyncMock(return_value=False)
    try:
        record, error, attempted = await antiraid_module._apply_panic_incident_actions(
            db, guild, settings, started_at=started.started_at
        )
    finally:
        antiraid_module.lockdown.set_incident_actions = original
    assert record is None
    assert attempted == ["invites", "dms"]
    assert "元に戻すことにも失敗" in (error or "")
    assert guild.edit.await_count == 2


async def test_release_clears_expired_incident_record_without_discord_call(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    expired = lockdown.IncidentActions(
        applied=["invites", "dms"],
        pending=["invites", "dms"],
        until="2020-01-01T00:00:00+00:00",
        applied_at="2019-12-31T00:00:00+00:00",
    )
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=expired)
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    (
        restored,
        remaining,
        finished,
        _panel,
        pending,
        error,
        skipped,
    ) = await antiraid_module._release_lockdown_with_result(bot, guild)
    assert (restored, remaining, finished, pending, error, skipped) == (1, {}, True, [], "", [])
    guild.edit.assert_not_awaited()
    assert await lockdown.get_active(db, GUILD) is None


async def test_manual_clear_closes_expired_record_without_discord_call(bot, db):
    guild = _guild()
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    expired = lockdown.IncidentActions(
        applied=["dms"],
        pending=["dms"],
        until="2020-01-01T00:00:00+00:00",
        applied_at="2019-12-31T00:00:00+00:00",
    )
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=expired)
    cog = _cog(bot)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx, "clear", None)
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "追加アクションを解除しました"
    assert "期限切れ" in (embed.description or "")
    guild.edit.assert_not_awaited()
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.incident_actions.pending == []


async def test_panic_off_writes_no_release_audit_when_nothing_is_active(bot, db):
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_off.callback(cog, ctx)
    assert ctx.send.await_args.kwargs["embed"].title == "解除できませんでした"
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM audit_log_events WHERE guild_id = ?", (GUILD,))
    row = await cursor.fetchone()
    await cursor.close()
    assert row["n"] == 0


async def test_panic_panel_writes_no_release_audit_when_nothing_is_active(bot, db):
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    view = antiraid_module.PanicPanelView(bot)
    interaction = _interaction(db=db)
    await _press(view, 0, interaction)
    assert interaction.edit_original_response.await_args.kwargs["embed"].title == "解除できませんでした"
    cursor = await db.conn.execute("SELECT COUNT(*) AS n FROM audit_log_events WHERE guild_id = ?", (GUILD,))
    row = await cursor.fetchone()
    await cursor.close()
    assert row["n"] == 0


async def test_panic_confirm_audits_when_incident_actions_are_already_set_by_discord(bot, db):
    import json
    from datetime import UTC, datetime, timedelta

    from services import logging as audit_service
    from services.guild_settings import update_settings

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    await update_settings(db, GUILD, panic_incident_actions_enabled=True)
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True)])
    existing = datetime.now(UTC) + timedelta(hours=2)
    guild.invites_paused_until = existing
    guild.dms_paused_until = existing
    guild.edit = AsyncMock()
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)
    guild.edit.assert_not_awaited()
    cursor = await db.conn.execute("SELECT detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC", (GUILD,))
    row = await cursor.fetchone()
    await cursor.close()
    detail = json.loads(row["detail"])
    assert "すでに設定済み" in detail["result"]
    panel = interaction.followup.send.await_args.kwargs["embed"]
    assert "適用できませんでした" not in (panel.description or "")


# --- 解除前の until 照合（管理者が途中で変更した一時停止を外さない） ---


async def _latest_audit_detail(db) -> dict:
    import json

    cursor = await db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC LIMIT 1",
        (GUILD,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return json.loads(row["detail"]) if row is not None else {}


def test_incident_until_matches_requires_same_deadline_and_allows_second_rounding():
    until = datetime(2026, 12, 25, 12, 0, 0, 900000, tzinfo=UTC)
    recorded = until.isoformat()
    # Discord の秒精度への丸め（1 秒以内）は同じ期限とみなす。
    assert antiraid_module._incident_until_matches(until.replace(microsecond=0), recorded) is True
    assert antiraid_module._incident_until_matches(until + timedelta(seconds=1), recorded) is True
    assert antiraid_module._incident_until_matches(until + timedelta(seconds=30), recorded) is False
    assert antiraid_module._incident_until_matches(None, recorded) is False
    assert antiraid_module._incident_until_matches(until, None) is False
    assert antiraid_module._incident_until_matches(until, "not-a-date") is False
    assert antiraid_module._incident_until_matches("2026-12-25T12:00:00+00:00", recorded) is False


async def test_release_skips_an_incident_action_extended_by_admin(bot, db):
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    # 管理者が Discord 側で招待の一時停止だけを延長した。
    guild.invites_paused_until = datetime.fromisoformat(record.until) + timedelta(hours=6)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    cog = _cog(bot)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_off.callback(cog, ctx)

    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "ロックダウンを解除しました"
    assert "DM 制限を解除しました。" in (embed.description or "")
    assert "招待の一時停止は外部で変更/解除されていたため未解除（スキップ）しました。" in (embed.description or "")
    # 一致した DM 制限だけを戻し、延長された招待の一時停止には触れない。
    guild.edit.assert_awaited_once_with(dms_disabled_until=None)
    assert await lockdown.get_active(db, GUILD) is None
    latest = await lockdown.get_latest(db, GUILD)
    assert latest is not None
    assert latest.incident_actions.pending == []
    assert latest.incident_actions.skipped == ["invites"]
    detail = await _latest_audit_detail(db)
    assert detail["reason"] == "緊急ロックダウン解除（/panic off）"
    assert "外部で変更/解除されていたため未解除（スキップ）: 招待の一時停止" in detail["result"]
    assert "未解除: " not in detail["result"]


async def test_release_skips_when_admin_changed_both_and_reports_in_response_and_audit(bot, db):
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    guild.invites_paused_until = datetime.fromisoformat(record.until) + timedelta(hours=6)
    guild.dms_paused_until = None  # 管理者がすでに解除済み
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    cog = _cog(bot)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_off.callback(cog, ctx)

    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "ロックダウンを解除しました"
    assert "招待の一時停止・DM 制限も解除しました" not in (embed.description or "")
    assert "招待の一時停止・DM 制限は外部で変更/解除されていたため未解除（スキップ）しました。" in (
        embed.description or ""
    )
    guild.edit.assert_not_awaited()
    latest = await lockdown.get_latest(db, GUILD)
    assert latest is not None
    assert latest.incident_actions.pending == []
    assert latest.incident_actions.skipped == ["invites", "dms"]
    detail = await _latest_audit_detail(db)
    assert "外部で変更/解除されていたため未解除（スキップ）: 招待の一時停止・DM 制限" in detail["result"]
    assert "招待の一時停止・DM 制限を解除" not in detail["result"]


async def test_release_clears_a_pause_within_second_rounding_tolerance(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    # 記録はマイクロ秒付き、Discord 側は秒に丸められている。
    rounded = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=12)
    guild.invites_paused_until = rounded
    guild.dms_paused_until = rounded
    bot.fetch_guild = AsyncMock(return_value=guild)
    record.until = (rounded + timedelta(milliseconds=900)).isoformat()
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    (
        restored,
        remaining,
        finished,
        _panel,
        pending,
        error,
        skipped,
    ) = await antiraid_module._release_lockdown_with_result(bot, guild)
    assert finished is True and pending == [] and error == "" and skipped == []
    guild.edit.assert_awaited_once_with(invites_disabled_until=None, dms_disabled_until=None)


async def test_manual_clear_skips_changed_item_and_keeps_matching_clear(bot, db):
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    guild = _guild()
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    guild.invites_paused_until = datetime.fromisoformat(record.until) + timedelta(hours=3)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    cog = _cog(bot)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx, "clear", None)

    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "追加アクションを解除しました"
    assert "DM 制限を解除しました。" in (embed.description or "")
    assert "招待の一時停止は外部で変更/解除されていたため未解除（スキップ）しました。" in (embed.description or "")
    guild.edit.assert_awaited_once_with(dms_disabled_until=None)
    active = await lockdown.get_active(db, GUILD)
    assert active is not None
    assert active.incident_actions.pending == []
    assert active.incident_actions.skipped == ["invites"]
    detail = await _latest_audit_detail(db)
    assert "外部で変更/解除されていたため未解除（スキップ）: 招待の一時停止" in detail["result"]


async def test_manual_clear_with_all_items_changed_reports_skipped_without_clearing(bot, db):
    guild = _guild()
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    guild.invites_paused_until = datetime.fromisoformat(record.until) + timedelta(hours=3)
    guild.dms_paused_until = datetime.fromisoformat(record.until) + timedelta(hours=4)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    cog = _cog(bot)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx, "clear", None)

    embed = ctx.send.await_args.kwargs["embed"]
    assert "外部で変更/解除されていたため未解除（スキップ）" in (embed.title or "")
    assert "招待の一時停止・DM 制限は外部で変更/解除されていたため未解除（スキップ）しました。" in (
        embed.description or ""
    )
    assert "招待の一時停止・DM 制限も解除しました" not in (embed.description or "")
    guild.edit.assert_not_awaited()
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.incident_actions.pending == []
    assert active.incident_actions.skipped == ["invites", "dms"]


async def test_panic_confirm_reports_only_the_failed_action_when_the_other_was_already_paused(bot, db):
    import json

    from services import logging as audit_service
    from services.guild_settings import update_settings

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    await update_settings(db, GUILD, panic_incident_actions_enabled=True)
    await _claim_confirmation(db)
    guild = _guild([_channel(11, send_messages=True)])
    existing = datetime.now(UTC) + timedelta(hours=2)
    guild.invites_paused_until = existing
    guild.dms_paused_until = None
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    view = antiraid_module.PanicConfirmView(bot)
    interaction = _interaction(db=db, guild=guild)
    await _press(view, 0, interaction)

    panel = interaction.followup.send.await_args.kwargs["embed"]
    description = panel.description or ""
    assert "DM 制限は適用できませんでした" in description
    assert "招待の一時停止は適用できませんでした" not in description
    assert "すでに Discord 側で設定済みの招待の一時停止には触れていません" in description
    cursor = await db.conn.execute("SELECT detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC", (GUILD,))
    row = await cursor.fetchone()
    await cursor.close()
    detail = json.loads(row["detail"])
    assert "DM 制限の適用に失敗" in detail["result"]
    assert "既存の招待の一時停止は変更なし" in detail["result"]


async def test_panic_incident_settings_are_audited_as_incident_settings(bot, db):
    from services import logging as audit_service

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    cog = _cog(bot)
    ctx = _ctx(db=db)
    await cog.panic_incident.callback(cog, ctx, "on", None)
    cursor = await db.conn.execute(
        "SELECT event_type, detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC", (GUILD,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert row["event_type"] == "antiraid_incident_settings"
    assert "OFF → ON" in row["detail"]


async def test_release_checks_fresh_guild_state_instead_of_stale_cache(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    # キャッシュには Moriq が設定した期限が残っている（GUILD_UPDATE を取りこぼした状態）。
    # 取得し直した Discord の現在値では、招待の一時停止だけが延長されている。
    fresh = _guild()
    fresh.invites_paused_until = datetime.fromisoformat(record.until) + timedelta(hours=6)
    fresh.dms_paused_until = datetime.fromisoformat(record.until)
    bot.fetch_guild = AsyncMock(return_value=fresh)
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()

    (
        restored,
        remaining,
        finished,
        _panel,
        pending,
        error,
        skipped,
    ) = await antiraid_module._release_lockdown_with_result(bot, guild)
    assert finished is True and pending == [] and error == ""
    assert skipped == ["invites"]
    bot.fetch_guild.assert_awaited_once_with(guild.id)
    guild.edit.assert_awaited_once_with(dms_disabled_until=None)
    latest = await lockdown.get_latest(db, GUILD)
    assert latest is not None
    assert latest.incident_actions.skipped == ["invites"]


async def test_release_keeps_pending_when_current_guild_state_cannot_be_fetched(bot, db):
    guild = _guild([_channel(11)])
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    bot.fetch_guild = AsyncMock(side_effect=RuntimeError("network down"))
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()

    (
        restored,
        remaining,
        finished,
        _panel,
        pending,
        error,
        skipped,
    ) = await antiraid_module._release_lockdown_with_result(bot, guild)
    assert (restored, remaining, finished) == (1, {}, True)
    assert pending == ["invites", "dms"]
    assert skipped == []
    assert "現在の状態を取得できませんでした" in error
    assert "Discord への通信に失敗しました" in error
    guild.edit.assert_not_awaited()
    active = await lockdown.get_active(db, GUILD)
    assert active is not None
    assert active.incident_actions.pending == ["invites", "dms"]


async def test_manual_clear_checks_fresh_guild_state_and_keeps_pending_on_fetch_failure(bot, db):
    guild = _guild()
    await lockdown.begin(db, GUILD, {"11": True})
    started = await lockdown.get_active(db, GUILD)
    assert started is not None
    record = _incident_record()
    _paused_like_record(guild, record, bot)
    bot.fetch_guild = AsyncMock(side_effect=RuntimeError("network down"))
    await lockdown.set_incident_actions(db, GUILD, started_at=started.started_at, incident_actions=record)
    guild.edit = AsyncMock()
    cog = _cog(bot)
    ctx = _ctx(db=db, guild=guild)
    await cog.panic_incident.callback(cog, ctx, "clear", None)

    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "解除できませんでした"
    assert "現在の状態を取得できませんでした" in (embed.description or "")
    guild.edit.assert_not_awaited()
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.incident_actions.pending == ["invites", "dms"]
