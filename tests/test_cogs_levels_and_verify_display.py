"""レベル表示（`/levels rank` `/levels leaderboard`）と認証パネル（`/verify enable|disable|delete`）の境界。

- レベル機能が OFF のときは数字を出さず、有効化の案内を返す。
- ランキングはページ範囲外・0 ページを丁寧に断り、表示名は無害化する。
- 認証パネルは未設定・未投稿でも、状態に応じた日本語の案内を返す（例外を投げない）。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import levels as levels_cog
from cogs import verify as verify_cog
from services import levels as levels_service
from services import verify as verify_service

GUILD = 700
CHANNEL_ID = 800


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _member(member_id: int = 1, *, display_name: str = "ゆうし") -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.display_name = display_name
    member.name = display_name
    member.mention = f"<@{member_id}>"
    member.guild_permissions = discord.Permissions(administrator=True)
    member.roles = []
    return member


def _guild(members: dict[int, MagicMock] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "テストサーバー"
    guild.get_member = lambda member_id: (members or {}).get(member_id)
    guild.get_channel = lambda channel_id: None
    return guild


def _ctx(*, author=None, guild=None) -> SimpleNamespace:
    return SimpleNamespace(
        guild=guild or _guild(),
        channel=SimpleNamespace(id=CHANNEL_ID, mention=f"<#{CHANNEL_ID}>"),
        author=author or _member(),
        bot=SimpleNamespace(db=None),
        interaction=None,
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
    )


# --------------------------------------------------------------------------- #
# /levels rank・leaderboard
# --------------------------------------------------------------------------- #
async def test_rank_explains_when_levels_are_off(bot, db):
    cog: levels_cog.Levels = bot.get_cog("Levels")
    ctx = _ctx()

    await cog.rank.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "レベル機能はオフです" in _text(embed)
    assert "/levels toggle" in _text(embed)


async def test_rank_shows_progress_for_a_member_with_xp(bot, db):
    cog: levels_cog.Levels = bot.get_cog("Levels")
    await levels_service.save_config(db, GUILD, enabled=True)
    await levels_service.set_xp(db, GUILD, 1, 250)
    ctx = _ctx()

    await cog.rank.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    text = _text(embed)
    assert "250 XP" in text
    assert "順位" in text
    assert "次のレベルまで" in text


async def test_rank_escapes_display_names(bot, db):
    cog: levels_cog.Levels = bot.get_cog("Levels")
    await levels_service.save_config(db, GUILD, enabled=True)
    target = _member(5, display_name="**偽**さん")
    ctx = _ctx()

    await cog.rank.callback(cog, ctx, target)

    title = ctx.reply.await_args.kwargs["embed"].title or ""
    assert "**偽**" not in title
    assert "偽" in title


async def test_leaderboard_refuses_page_zero(bot, db):
    cog: levels_cog.Levels = bot.get_cog("Levels")
    await levels_service.save_config(db, GUILD, enabled=True)
    ctx = _ctx()

    await cog.leaderboard.callback(cog, ctx, 0)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "ページは 1 以上" in _text(embed)


async def test_leaderboard_explains_out_of_range_page(bot, db):
    cog: levels_cog.Levels = bot.get_cog("Levels")
    await levels_service.save_config(db, GUILD, enabled=True)
    await levels_service.set_xp(db, GUILD, 1, 100)
    ctx = _ctx()

    await cog.leaderboard.callback(cog, ctx, 99)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "そのページはありません" in _text(embed)
    assert "全 1 ページ" in _text(embed)


async def test_leaderboard_lists_members_and_escapes_names(bot, db):
    cog: levels_cog.Levels = bot.get_cog("Levels")
    await levels_service.save_config(db, GUILD, enabled=True)
    await levels_service.set_xp(db, GUILD, 1, 500)
    await levels_service.set_xp(db, GUILD, 2, 100)
    guild = _guild({1: _member(1, display_name="**一番**"), 2: _member(2, display_name="二番")})
    ctx = _ctx(guild=guild)

    await cog.leaderboard.callback(cog, ctx, 1)

    embed = ctx.reply.await_args.kwargs["embed"]
    text = _text(embed)
    assert "🥇" in text and "二番" in text
    assert "**一番**" not in text
    assert "500 XP" in text


async def test_leaderboard_without_any_xp_says_so(bot, db):
    cog: levels_cog.Levels = bot.get_cog("Levels")
    await levels_service.save_config(db, GUILD, enabled=True)
    ctx = _ctx()

    await cog.leaderboard.callback(cog, ctx, 1)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "まだ誰も XP を持っていません" in _text(embed)


# --------------------------------------------------------------------------- #
# /verify enable・disable・delete
# --------------------------------------------------------------------------- #
async def test_verify_enable_without_setup_explains(bot, db):
    cog: verify_cog.Verify = bot.get_cog("Verify")
    ctx = _ctx()

    await cog.enable.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "先に `/verify setup`" in _text(embed)


async def test_verify_disable_without_panel_explains(bot, db):
    cog: verify_cog.Verify = bot.get_cog("Verify")
    ctx = _ctx()

    await cog.disable.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "設置されていません" in _text(embed)


async def test_verify_delete_without_panel_explains(bot, db):
    cog: verify_cog.Verify = bot.get_cog("Verify")
    ctx = _ctx()

    await cog.delete.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.color == discord.Color.red()
    assert "削除できません" in _text(embed)


async def test_verify_enable_warns_when_the_panel_is_not_posted(bot, db):
    cog: verify_cog.Verify = bot.get_cog("Verify")
    await verify_service.save_settings(db, GUILD, mode="button", verified_role_id=55, enabled=False, updated_by=1)
    ctx = _ctx()

    await cog.enable.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "有効にしました" in _text(embed)
    assert "/verify publish" in _text(embed)


async def test_verify_disable_pauses_and_keeps_the_panel(bot, db):
    cog: verify_cog.Verify = bot.get_cog("Verify")
    await verify_service.save_settings(db, GUILD, mode="button", verified_role_id=55, enabled=True, updated_by=1)
    await verify_service.set_panel_message(db, GUILD, message_id=1234, posted_channel_id=CHANNEL_ID)
    ctx = _ctx()

    await cog.disable.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "一時停止しました" in _text(embed)
    settings = await verify_service.get_settings(db, GUILD)
    assert settings.enabled is False
    assert settings.message_id == 1234
