from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from cogs.ui import ephemeral_public_enabled, personal_reply
from services import guild_settings
from services.database import Database


def _ctx(db, *, guild_id: int | None = 100, interaction: bool = True) -> SimpleNamespace:
    """`personal_reply` が必要とする最小限の Context（`.!` と `/` の両方を再現）。"""
    ctx = SimpleNamespace(
        interaction=object() if interaction else None,
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        reply=AsyncMock(),
    )
    ctx.bot = SimpleNamespace(db=db)
    return ctx


async def test_ephemeral_disabled_by_default(db: Database):
    ctx = _ctx(db)
    assert await ephemeral_public_enabled(ctx) is False
    await personal_reply(ctx, "こんにちは")
    assert ctx.reply.await_args.kwargs["ephemeral"] is False


async def test_ephemeral_enabled_by_guild_setting(db: Database):
    await guild_settings.update_settings(db, 100, ephemeral_public_commands=True)
    ctx = _ctx(db)
    assert await ephemeral_public_enabled(ctx) is True
    await personal_reply(ctx, "こんにちは", mention_author=False)
    assert ctx.reply.await_args.kwargs["ephemeral"] is True
    assert ctx.reply.await_args.kwargs["mention_author"] is False


async def test_ephemeral_setting_is_per_guild(db: Database):
    await guild_settings.update_settings(db, 100, ephemeral_public_commands=True)
    other = _ctx(db, guild_id=200)
    assert await ephemeral_public_enabled(other) is False


async def test_prefix_command_cannot_be_ephemeral(db: Database):
    """.! プレフィックス実行は Discord の仕様上 ephemeral にできない（常に通常返信）。"""
    await guild_settings.update_settings(db, 100, ephemeral_public_commands=True)
    ctx = _ctx(db, interaction=False)
    assert await ephemeral_public_enabled(ctx) is False
    await personal_reply(ctx, "こんにちは")
    assert ctx.reply.await_args.kwargs["ephemeral"] is False


async def test_force_ephemeral_shows_the_reply_only_to_the_runner(db: Database):
    """`force_ephemeral=True` はギルドの設定に関係なく、スラッシュ実行を実行者だけに出す。"""
    ctx = _ctx(db)
    await personal_reply(ctx, "こんにちは", force_ephemeral=True)
    assert ctx.reply.await_args.kwargs["ephemeral"] is True
    # プレフィックス実行では ephemeral を使えないので、従来どおり通常返信になる。
    prefix = _ctx(db, interaction=False)
    await personal_reply(prefix, "こんにちは", force_ephemeral=True)
    assert prefix.reply.await_args.kwargs["ephemeral"] is False


async def test_dm_context_is_not_ephemeral(db: Database):
    """ギルド外（DM）では設定を読まずに通常返信する。"""
    await guild_settings.update_settings(db, 100, ephemeral_public_commands=True)
    ctx = _ctx(db, guild_id=None)
    assert await ephemeral_public_enabled(ctx) is False


async def test_missing_database_does_not_break_reply():
    ctx = SimpleNamespace(interaction=object(), guild=SimpleNamespace(id=1), reply=AsyncMock())
    ctx.bot = SimpleNamespace()  # db を持たない（テスト用の Bot など）
    assert await ephemeral_public_enabled(ctx) is False
    await personal_reply(ctx, "こんにちは")
    assert ctx.reply.await_args.kwargs["ephemeral"] is False
