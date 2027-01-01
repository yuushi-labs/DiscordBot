"""管理系の設定コマンドの返信は実行者だけに返る（UI/UX 監査 UX-05）ことと、

破壊的操作の確認ボタンのラベルが何を消す／リセットするかを名乗る（UX-06）ことの回帰テスト。

- 管理・設定系のスラッシュコマンドは `ephemeral=True` で保留し、`followup.send(..., ephemeral=True)` で返す
  （`cogs/logging.py`・`cogs/levels.py`・`cogs/antiraid/commands.py`・`cogs/event.py`）。
- 全員・主催者向けのコマンドと状態表示（`/event create`・`/antibot status` など）は公開のまま。
- 確認ボタンのラベルは「削除する」「リセットする」「閉じる」だけで終わらせず、対象を書く。
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

GUILD = 700


def _member(member_id: int = 7, *, administrator: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.guild_permissions = discord.Permissions(administrator=administrator)
    member.roles = []
    member.__str__ = lambda _self: "管理者"  # type: ignore[method-assign]
    return member


def _slash_ctx(db, *, member: MagicMock | None = None, guild=None) -> SimpleNamespace:
    """スラッシュ実行の Context（`ctx.defer()` と `ctx.reply()` を受ける）。"""
    return SimpleNamespace(
        guild=guild if guild is not None else SimpleNamespace(id=GUILD, name="テスト"),
        author=member or _member(administrator=True),
        bot=SimpleNamespace(db=db),
        interaction=SimpleNamespace(
            response=SimpleNamespace(is_done=lambda: False),
            followup=SimpleNamespace(send=AsyncMock()),
        ),
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
    )


def _loaded(module_name: str):
    """`load_extension()` が作り直した、いま読み込まれているモジュール。"""
    return sys.modules[module_name]


def _label(view: discord.ui.View, custom_id: str | None = None) -> str:
    for child in view.children:
        if custom_id is None or getattr(child, "custom_id", None) == custom_id:
            return str(child.label)
    raise AssertionError(f"ボタンが見つかりません: {custom_id}")


# --------------------------------------------------------------------------- #
# UX-05: 管理系設定コマンドの返信は実行者だけに
# --------------------------------------------------------------------------- #
async def test_logging_toggle_replies_ephemerally_for_slash(bot, db):
    cog = bot.get_cog("AuditLogging")
    ctx = _slash_ctx(db)

    await cog.toggle_command.callback(cog, ctx, "off")

    ctx.defer.assert_awaited_once()
    assert ctx.defer.await_args.kwargs["ephemeral"] is True
    ctx.send.assert_not_awaited()
    kwargs = ctx.interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert "変更はありません" in (kwargs["embed"].title or "")


async def test_levels_toggle_replies_ephemerally_for_slash(bot, db):
    cog = bot.get_cog("Levels")
    ctx = _slash_ctx(db)

    await cog.toggle_command.callback(cog, ctx, "on")

    ctx.defer.assert_awaited_once()
    assert ctx.defer.await_args.kwargs["ephemeral"] is True
    ctx.send.assert_not_awaited()
    kwargs = ctx.interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    embed = kwargs["embed"]
    assert "レベル・XP" in (embed.title or "") or "🏆" in (embed.title or "")


async def test_antiraid_admin_change_replies_ephemerally_for_slash(bot, db):
    cog = bot.get_cog("AntiRaid")
    moderator = _member(5, administrator=False)
    ctx = _slash_ctx(db, member=moderator)

    await cog.antinuke_command.callback(cog, ctx, "detect_off")

    ctx.defer.assert_awaited_once()
    assert ctx.defer.await_args.kwargs["ephemeral"] is True
    ctx.send.assert_not_awaited()
    kwargs = ctx.interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert "権限がありません" in (kwargs["embed"].title or "")


async def test_antibot_admin_change_replies_ephemerally_for_slash(bot, db):
    cog = bot.get_cog("AntiRaid")
    moderator = _member(5, administrator=False)
    ctx = _slash_ctx(db, member=moderator)

    await cog.antibot.callback(cog, ctx, "webhook_on", None)

    assert ctx.defer.await_args.kwargs["ephemeral"] is True
    ctx.send.assert_not_awaited()
    kwargs = ctx.interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert "権限がありません" in (kwargs["embed"].title or "")


async def test_antibot_status_stays_personal_reply(bot, db):
    """状態表示は従来どおり（`ephemeral_public_commands` に従う `personal_reply`）。"""
    cog = bot.get_cog("AntiRaid")
    ctx = _slash_ctx(db)

    await cog.antibot.callback(cog, ctx, "status", None)

    ctx.defer.assert_not_awaited()
    ctx.reply.assert_awaited_once()
    assert ctx.reply.await_args.kwargs["ephemeral"] is False


async def test_event_admin_config_replies_ephemerally_for_slash(bot, db):
    cog = bot.get_cog("Event")
    ctx = _slash_ctx(db)

    await cog.toggle_command.callback(cog, ctx, "on")

    ctx.defer.assert_awaited_once()
    assert ctx.defer.await_args.kwargs["ephemeral"] is True
    ctx.send.assert_not_awaited()
    ctx.reply.assert_awaited_once()
    assert ctx.reply.await_args.kwargs["ephemeral"] is True
    assert "ON にしました" in (ctx.reply.await_args.kwargs["embed"].title or "")


async def test_event_public_commands_keep_the_guild_setting(bot, db):
    """全員向けの `/event`（案内）は `force_ephemeral` を付けない（公開のまま）。"""
    cog = bot.get_cog("Event")
    ctx = _slash_ctx(db)

    await cog.event_group.callback(cog, ctx)

    ctx.reply.assert_awaited_once()
    assert ctx.reply.await_args.kwargs["ephemeral"] is False


# --------------------------------------------------------------------------- #
# UX-06: 確認ボタンのラベルが対象を名乗る
# --------------------------------------------------------------------------- #
async def test_confirm_button_labels_name_the_target(bot):
    rolepanel = _loaded("cogs.rolepanel.views_delete")
    sticky = _loaded("cogs.sticky.views")
    announce = _loaded("cogs.announce")
    tempvoice = _loaded("cogs.tempvoice.views")
    levels = _loaded("cogs.levels")
    invites = _loaded("cogs.invites")
    tickets = _loaded("cogs.tickets.views")

    # ロールパネル削除（`rolepanel delete` の実行者限定メニュー・custom_id なし）
    panel = SimpleNamespace(short_id="abc", title="ロールパネル")
    guild = SimpleNamespace(id=GUILD, get_channel=lambda _id: None)
    delete_view = rolepanel.DeleteViewMixin._build_delete_view(MagicMock(), guild=guild, panel=panel, owner_id=1)
    assert _label(delete_view) == "パネルを削除"

    assert _label(sticky.StickyRemoveView(MagicMock()), "sticky:remove:confirm") == "スティッキーを削除"
    assert _label(announce.AnnounceRemoveConfirmView(MagicMock()), "announce:remove:confirm") == "アナウンスを削除"
    assert _label(tempvoice.TempVoiceDeleteConfirmView(), "tempvoice:delete:confirm") == "部屋を削除"
    assert _label(levels.LevelsResetView(MagicMock()), "levels:reset:confirm") == "XP をリセット"
    assert _label(invites.InvitesResetView(MagicMock()), "invites:reset:confirm") == "招待履歴をリセット"
    assert _label(tickets.TicketCloseView(), "tickets:close:confirm") == "チケットを閉じる"
