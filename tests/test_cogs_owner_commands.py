"""オーナー専用の Cog 管理・同期コマンドの境界。

`tests/test_owner_restart_update.py` は `/restart` `/update` を見ているが、
`/cog load|unload|reload` の名前検証・失敗理由の分類・`/sync` の開発ギルドと
グローバルの 2 段同期は実行されていなかった。ここでは偽の Bot で直接呼び、
Discord の拡張を実際に読み込まずに分岐を固定する。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from discord.ext import commands

from cogs import owner as owner_module


def _cog(bot=None) -> tuple[owner_module.Owner, SimpleNamespace]:
    if bot is None:
        bot = SimpleNamespace(
            extensions={"cogs.admin": object(), "cogs.help": object()},
            load_extension=AsyncMock(),
            unload_extension=AsyncMock(),
            reload_extension=AsyncMock(),
            restart=AsyncMock(),
            settings=SimpleNamespace(dev_guild_id=None),
            tree=SimpleNamespace(sync=AsyncMock(return_value=[]), copy_global_to=MagicMock()),
        )
    return owner_module.Owner(bot), bot


def _ctx(*, invoked_subcommand=None) -> SimpleNamespace:
    return SimpleNamespace(
        author=SimpleNamespace(id=1),
        guild=SimpleNamespace(id=100),
        interaction=None,
        invoked_subcommand=invoked_subcommand,
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
        bot=SimpleNamespace(db=None),
    )


# --- 失敗理由の分類 -------------------------------------------------------


def _http_error() -> object:
    return SimpleNamespace(status=400, reason="Bad Request")


def test_extension_error_hints_cover_each_failure():
    assert "すでに読み込まれています" in owner_module._extension_error_hint(
        commands.ExtensionAlreadyLoaded("cogs.admin")
    )
    assert "読み込まれていません" in owner_module._extension_error_hint(commands.ExtensionNotLoaded("cogs.admin"))
    assert "見つかりません" in owner_module._extension_error_hint(commands.ExtensionNotFound("cogs.admin"))
    assert "setup()` 関数がありません" in owner_module._extension_error_hint(commands.NoEntryPointError("cogs.admin"))
    assert "ログ" in owner_module._extension_error_hint(commands.ExtensionError("boom", name="cogs.admin"))


# --- /cog ---------------------------------------------------------------


async def test_cog_group_without_a_subcommand_explains_the_usage():
    cog, _ = _cog()
    ctx = _ctx(invoked_subcommand=None)
    await cog.manage.callback(cog, ctx)
    assert ctx.reply.await_args.kwargs["embed"].title == "Cog 管理"


async def test_cog_group_with_a_subcommand_stays_silent():
    cog, _ = _cog()
    ctx = _ctx(invoked_subcommand="list")
    await cog.manage.callback(cog, ctx)
    ctx.reply.assert_not_awaited()


async def test_cog_list_shows_the_loaded_extensions():
    cog, _ = _cog()
    ctx = _ctx()
    await cog.list_cogs.callback(cog, ctx)
    body = ctx.reply.await_args.kwargs["embed"].description
    assert "`cogs.admin`" in body
    assert "`cogs.help`" in body


async def test_cog_list_says_none_when_nothing_is_loaded():
    cog, bot = _cog()
    bot.extensions = {}
    ctx = _ctx()
    await cog.list_cogs.callback(cog, ctx)
    assert ctx.reply.await_args.kwargs["embed"].description == "なし"


async def test_cog_load_rejects_an_invalid_name():
    cog, bot = _cog()
    ctx = _ctx()
    await cog.load_cog.callback(cog, ctx, "Admin!")
    assert ctx.reply.await_args.kwargs["embed"].title == "Cog 名が不正です"
    bot.load_extension.assert_not_awaited()
    ctx.defer.assert_not_awaited()


async def test_cog_load_reports_a_failure_with_a_hint():
    cog, bot = _cog()
    bot.load_extension = AsyncMock(side_effect=commands.NoEntryPointError("cogs.admin"))
    ctx = _ctx()
    await cog.load_cog.callback(cog, ctx, "admin")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "ロードに失敗しました"
    assert "setup()` 関数がありません" in (embed.description or "")


async def test_cog_load_succeeds():
    cog, bot = _cog()
    ctx = _ctx()
    await cog.load_cog.callback(cog, ctx, "admin")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "ロード完了"
    assert "`cogs.admin`" in (embed.description or "")
    ctx.defer.assert_awaited_once()


async def test_cog_unload_rejects_an_invalid_name():
    cog, bot = _cog()
    ctx = _ctx()
    await cog.unload_cog.callback(cog, ctx, "cogs/admin")
    assert ctx.reply.await_args.kwargs["embed"].title == "Cog 名が不正です"
    bot.unload_extension.assert_not_awaited()


async def test_cog_unload_reports_a_failure_with_a_hint():
    cog, bot = _cog()
    bot.unload_extension = AsyncMock(side_effect=commands.ExtensionNotLoaded("cogs.admin"))
    ctx = _ctx()
    await cog.unload_cog.callback(cog, ctx, "admin")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "アンロードに失敗しました"
    assert "読み込まれていません" in (embed.description or "")


async def test_cog_unload_succeeds():
    cog, bot = _cog()
    ctx = _ctx()
    await cog.unload_cog.callback(cog, ctx, "admin")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "アンロード完了"
    assert "停止しました" in (embed.description or "")


async def test_cog_reload_rejects_an_invalid_name():
    cog, bot = _cog()
    ctx = _ctx()
    await cog.reload_cog.callback(cog, ctx, "admin ")
    assert ctx.reply.await_args.kwargs["embed"].title == "Cog 名が不正です"
    bot.reload_extension.assert_not_awaited()


async def test_cog_reload_reports_a_failure_with_a_hint():
    cog, bot = _cog()
    bot.reload_extension = AsyncMock(side_effect=commands.ExtensionNotFound("cogs.admin"))
    ctx = _ctx()
    await cog.reload_cog.callback(cog, ctx, "admin")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "リロードに失敗しました"
    assert "見つかりません" in (embed.description or "")


async def test_cog_reload_succeeds():
    cog, bot = _cog()
    ctx = _ctx()
    await cog.reload_cog.callback(cog, ctx, "admin")
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "リロード完了"
    assert "再読み込みしました" in (embed.description or "")


# --- /sync --------------------------------------------------------------


async def test_sync_only_updates_the_global_commands():
    cog, bot = _cog()
    bot.tree.sync = AsyncMock(return_value=[object(), object()])
    ctx = _ctx()
    await cog.sync.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert "グローバル: 2 件" in (embed.description or "")
    assert bot.tree.sync.await_count == 1


async def test_sync_also_copies_to_the_dev_guild():
    cog, bot = _cog()
    bot.settings = SimpleNamespace(dev_guild_id=1234)
    bot.tree.sync = AsyncMock(side_effect=[[object()], [object(), object(), object()]])
    ctx = _ctx()
    await cog.sync.callback(cog, ctx)
    embed = ctx.send.await_args.kwargs["embed"]
    assert "開発ギルド（1234）: 1 件" in (embed.description or "")
    assert "グローバル: 3 件" in (embed.description or "")
    bot.tree.copy_global_to.assert_called_once()


# --- `.env` の補完結果の表示 ----------------------------------------------


def _embed_field_names(embed) -> list[str]:
    return [field.name for field in embed.fields]


def test_env_sync_field_lists_added_keys_without_values():
    embed = owner_module.info_embed("見出し")
    result = owner_module.update_service.EnvSyncResult(ok=True, added_keys=["A", "B"], summary="2 件")
    owner_module._env_sync_field(embed, result, note="次回の起動から有効です。")
    body = embed.fields[0].value
    assert "`A`" in body and "`B`" in body
    assert "次回の起動から有効です。" in body


def test_env_sync_field_truncates_many_added_keys():
    embed = owner_module.info_embed("見出し")
    result = owner_module.update_service.EnvSyncResult(ok=True, added_keys=[f"K{index}" for index in range(25)])
    owner_module._env_sync_field(embed, result)
    assert "ほか 5 項目" in embed.fields[0].value


def test_env_sync_field_explains_a_failure():
    embed = owner_module.info_embed("見出し")
    result = owner_module.update_service.EnvSyncResult(ok=False, summary="書けませんでした")
    owner_module._env_sync_field(embed, result)
    assert "既存の設定は変更していません" in embed.fields[0].value


def test_env_sync_field_explains_a_skipped_file():
    embed = owner_module.info_embed("見出し")
    result = owner_module.update_service.EnvSyncResult(ok=True, skipped=True, summary="`.env` がありません")
    owner_module._env_sync_field(embed, result)
    assert _embed_field_names(embed) == ["`.env` の自動補完"]
    assert "`.env` がありません" in embed.fields[0].value


def test_env_sync_field_reports_malformed_keys_by_name_only():
    embed = owner_module.info_embed("見出し")
    result = owner_module.update_service.EnvSyncResult(ok=True, malformed_keys=[f"M{index}" for index in range(22)])
    owner_module._env_sync_field(embed, result)
    assert _embed_field_names(embed) == ["`.env` に追加できなかった項目"]
    assert "ほか 2 項目" in embed.fields[0].value
    assert "手で確認してください" in embed.fields[0].value
