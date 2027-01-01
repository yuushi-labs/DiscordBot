"""コマンドの打ち間違い候補（CommandNotFound）と引数エラー案内（main.py）のテスト。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

import main as main_module
from cogs.help import Viewer

GUILD_ID = 91001
CH_ID = 92001
USER_ID = 93001
ADMIN_ID = 93002


def _regular_author() -> Any:
    return SimpleNamespace(id=USER_ID, mention=f"<@{USER_ID}>", guild_permissions=None, roles=())


def _admin_author() -> Any:
    return SimpleNamespace(
        id=ADMIN_ID,
        mention=f"<@{ADMIN_ID}>",
        guild_permissions=SimpleNamespace(administrator=True),
        roles=(),
    )


def _prefix_ctx(
    content: str = ".!hepl",
    *,
    prefix: str | None = ".!",
    guild: Any = "default",
    author: Any = None,
) -> Any:
    if guild == "default":
        guild = SimpleNamespace(id=GUILD_ID, owner_id=777, get_channel=lambda _id: None)
    if author is None:
        author = _regular_author()
    invoked_with = None
    if prefix and content.startswith(prefix):
        rest = content[len(prefix) :].strip()
        invoked_with = rest.split()[0] if rest else None
    return SimpleNamespace(
        message=SimpleNamespace(content=content),
        prefix=prefix,
        invoked_with=invoked_with,
        guild=guild,
        channel=SimpleNamespace(id=CH_ID),
        author=author,
        reply=AsyncMock(return_value=None),
        interaction=None,
    )


# === 入力フィルタ（明らかにコマンドでない雑談・記号は対象外）===


@pytest.mark.parametrize("raw", ["", "   ", "...", "!!!", "？？？", "123", "aaaa", "a"])
def test_suggestable_tokens_ignores_obvious_non_commands(raw: str) -> None:
    assert main_module._suggestable_tokens(raw) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("hepl", ["hepl"]),
        ("HELP", ["help"]),
        ("hepl!", ["hepl"]),
        ("ＨＥＬＰ", ["help"]),
        ("hepl チケット", ["hepl", "チケット"]),
        ("r stauts", ["r", "stauts"]),
    ],
)
def test_suggestable_tokens_accepts_typo_like_input(raw: str, expected: list[str]) -> None:
    assert main_module._suggestable_tokens(raw) == expected


def test_normalize_for_typo_handles_fullwidth_and_punctuation() -> None:
    assert main_module._normalize_for_typo("  ！Ｈｅｌｐ！ ") == "help"
    assert main_module._normalize_for_typo("...") == ""


# === 近似候補（権限・隠しコマンドを漏らさない）===


def test_prefix_suggestions_find_close_visible_commands(bot) -> None:
    viewer = Viewer()
    assert main_module.prefix_command_suggestions(bot, viewer, "hepl") == ["help"]
    assert main_module.prefix_command_suggestions(bot, viewer, "hepl!") == ["help"]
    assert main_module.prefix_command_suggestions(bot, viewer, "dachebord") == ["dashboard"]
    assert main_module.prefix_command_suggestions(bot, viewer, "rankk") == ["rank"]
    # エイリアス（`dash`）も候補になる
    assert main_module.prefix_command_suggestions(bot, viewer, "dsh") == ["dash"]


def test_prefix_suggestions_stay_quiet_for_unrelated_input(bot) -> None:
    viewer = Viewer()
    for raw in ("foo", "zzzz", "...", "!!!", "123", "aaaa", "今日はいい天気"):
        assert main_module.prefix_command_suggestions(bot, viewer, raw) == []


def test_prefix_suggestions_never_leak_admin_or_owner_commands_to_members(bot) -> None:
    regular = Viewer()
    # `ban` は管理者専用（🛡️ メンバーをBAN）。一般メンバーには候補を出さない。
    assert main_module.prefix_command_suggestions(bot, regular, "bn") == []
    # `update` は Bot オーナー専用（👑 オーナー）。
    assert main_module.prefix_command_suggestions(bot, regular, "updat") == []
    assert main_module.prefix_command_suggestions(bot, Viewer(is_admin=True), "updat") == []

    admin = Viewer(is_admin=True)
    assert main_module.prefix_command_suggestions(bot, admin, "bn") == ["ban"]
    assert main_module.prefix_command_suggestions(bot, Viewer(is_bot_owner=True), "updat") == ["update"]


def test_prefix_suggestions_use_multiword_paths_only_when_all_tokens_match(bot) -> None:
    admin = Viewer(is_admin=True)
    assert main_module.prefix_command_suggestions(bot, admin, "ticket panle") == ["ticket panel"]
    # `ticket close` などと長い共通部分（`ticket `）があっても、別の語には誤爆しない。
    assert "ticket close" not in main_module.prefix_command_suggestions(bot, admin, "ticket panle")
    assert main_module.prefix_command_suggestions(bot, admin, "role temp ad") == ["role temp add"]
    # サブコマンドが管理者専用なら、一般メンバーには親グループだけを出す
    assert main_module.prefix_command_suggestions(bot, Viewer(), "ticket panle") == ["ticket"]


def test_prefix_suggestions_include_group_aliases_in_multiword_paths(bot) -> None:
    admin = Viewer(is_admin=True)
    assert main_module.prefix_command_suggestions(bot, admin, "r stauts") == ["r status"]


def test_prefix_suggestions_respect_max_candidates(monkeypatch) -> None:
    monkeypatch.setattr(
        main_module,
        "visible_prefix_invocations",
        lambda _bot, _viewer: ["help", "held", "helm", "helo", "hell"],
    )
    result = main_module.prefix_command_suggestions(object(), Viewer(), "help", max_candidates=3)
    assert len(result) == 3
    assert main_module.TYPO_SUGGESTION_MAX_CANDIDATES == 3


def test_prefix_suggestions_skip_guild_only_commands_in_dm(bot) -> None:
    dm_viewer = Viewer(is_bot_owner=False, is_guild_owner=False, is_admin=False, in_guild=False)
    # `rank` は全員向けだがサーバー専用（guild_only）
    assert main_module.prefix_command_suggestions(bot, dm_viewer, "rnak") == []
    assert "rank" in main_module.prefix_command_suggestions(bot, Viewer(), "rnak")
    # DM でも全員向けコマンドは案内する
    assert main_module.prefix_command_suggestions(bot, dm_viewer, "hepl") == ["help"]


# === クールダウン ===


def test_typo_cooldown_suppresses_repeat_replies_per_key() -> None:
    now = [100.0]
    cooldown = main_module.TypoSuggestionCooldown(seconds=20.0, clock=lambda: now[0])
    key = (GUILD_ID, CH_ID, USER_ID)
    assert cooldown.allow(key) is True
    now[0] = 110.0
    assert cooldown.allow(key) is False
    # 別のユーザー・別のチャンネルは独立
    assert cooldown.allow((GUILD_ID, CH_ID, ADMIN_ID)) is True
    assert cooldown.allow((GUILD_ID, CH_ID + 1, USER_ID)) is True
    now[0] = 120.0
    assert cooldown.allow(key) is True


def test_typo_cooldown_prunes_old_entries_and_stays_bounded() -> None:
    now = [0.0]
    cooldown = main_module.TypoSuggestionCooldown(seconds=5.0, max_entries=2, clock=lambda: now[0])
    for index in range(5):
        assert cooldown.allow((index, 0, 0)) is True
    assert len(cooldown._last_sent) <= 2
    now[0] = 100.0
    assert cooldown.allow((99, 0, 0)) is True
    assert len(cooldown._last_sent) <= 2


# === CommandNotFound の返信 ===


async def test_reply_command_suggestion_sends_single_candidate(bot) -> None:
    ctx = _prefix_ctx(".!hepl")
    cooldown = main_module.TypoSuggestionCooldown()
    text = await main_module.reply_command_suggestion(bot, ctx, cooldown=cooldown)
    assert text is not None
    assert "もしかして `.!help` ですか？" in text
    ctx.reply.assert_awaited_once()
    args, kwargs = ctx.reply.call_args
    assert args[0] == text
    assert kwargs["mention_author"] is False


async def test_reply_command_suggestion_uses_mention_prefix_content(bot) -> None:
    ctx = _prefix_ctx("<@999> hepl", prefix="<@999> ")
    text = await main_module.reply_command_suggestion(bot, ctx)
    assert text is not None
    assert "もしかして `.!help` ですか？" in text


async def test_reply_command_suggestion_uses_admin_permissions_from_guild(bot) -> None:
    ctx = _prefix_ctx(".!bn", author=_admin_author())
    text = await main_module.reply_command_suggestion(bot, ctx)
    assert text is not None
    assert "もしかして `.!ban` ですか？" in text
    # 一般メンバーには管理者専用コマンドを案内しない
    member_ctx = _prefix_ctx(".!bn")
    assert await main_module.reply_command_suggestion(bot, member_ctx) is None
    member_ctx.reply.assert_not_awaited()


async def test_reply_command_suggestion_does_not_leak_admin_commands_in_dm(bot) -> None:
    ctx = _prefix_ctx(".!bn", guild=None)
    assert await main_module.reply_command_suggestion(bot, ctx) is None
    ctx.reply.assert_not_awaited()


async def test_reply_command_suggestion_stays_quiet_for_chatter_and_unknown(bot) -> None:
    for content in (".!...", ".!!!", ".!123", ".!aaaa", ".!a", ".!foo"):
        ctx = _prefix_ctx(content)
        assert await main_module.reply_command_suggestion(bot, ctx) is None
        ctx.reply.assert_not_awaited()


async def test_reply_command_suggestion_respects_cooldown(bot) -> None:
    cooldown = main_module.TypoSuggestionCooldown()
    first = _prefix_ctx(".!hepl")
    second = _prefix_ctx(".!dachebord")
    assert await main_module.reply_command_suggestion(bot, first, cooldown=cooldown) is not None
    # 同じ (ギルド, チャンネル, ユーザー) の連投は抑える
    assert await main_module.reply_command_suggestion(bot, second, cooldown=cooldown) is None
    second.reply.assert_not_awaited()
    # 別ユーザーは返す
    other = _prefix_ctx(".!hepl", author=_admin_author())
    assert await main_module.reply_command_suggestion(bot, other, cooldown=cooldown) is not None


async def test_reply_command_suggestion_swallows_http_failure(bot) -> None:
    ctx = _prefix_ctx(".!hepl")
    response = SimpleNamespace(status=403, reason="Forbidden")
    ctx.reply = AsyncMock(side_effect=discord.HTTPException(response, "missing permissions"))
    assert await main_module.reply_command_suggestion(bot, ctx) is None


# === 引数エラー（MissingRequiredArgument / BadArgument / BadLiteralArgument など）===


def _missing_member_error(command: commands.Command[Any, Any, Any]) -> commands.MissingRequiredArgument:
    param = next(iter(command.clean_params.values()))
    return commands.MissingRequiredArgument(param)


def _fake_param(name: str) -> Any:
    # discord.py は param.displayed_name を見るが、テスト用の簡易パラメータには無いので補う
    return SimpleNamespace(name=name, displayed_name=name)


def test_missing_required_argument_includes_usage_and_example(bot) -> None:
    command = bot.get_command("ban")
    assert command is not None
    embed = main_module.command_error_embed(_missing_member_error(command), command=command, prefix=".!")
    assert embed.title == "引数が足りません"
    assert "「メンバー」を指定してください。" in embed.description
    assert "使い方: `.!ban <member> [reason]`" in embed.description
    assert "例: `.!ban @ユーザー 理由`" in embed.description
    assert "使い方は `/help` で確認できます。" in embed.description


def test_bad_argument_uses_slash_usage_and_example_when_invoked_by_slash(bot) -> None:
    command = bot.get_command("timeout")
    assert command is not None
    embed = main_module.command_error_embed(commands.BadArgument("bad"), command=command, prefix="/")
    assert embed.title == "引数が正しくありません"
    assert "指定した値の形式や対象を確認して、もう一度実行してください。" in embed.description
    assert "使い方: `/timeout <member> <minutes> [reason]`" in embed.description
    assert "例: `/timeout @ユーザー 10 理由`" in embed.description


def test_bad_argument_normalizes_mention_prefix_to_dot_bang(bot) -> None:
    command = bot.get_command("timeout")
    embed = main_module.command_error_embed(commands.BadArgument("bad"), command=command, prefix="<@999> ")
    assert "使い方: `.!timeout <member> <minutes> [reason]`" in embed.description
    assert "例: `.!timeout @ユーザー 10 理由`" in embed.description


def test_bad_literal_argument_lists_choices_and_usage(bot) -> None:
    command = bot.get_command("warnrule toggle")
    assert command is not None
    error = commands.BadLiteralArgument.__new__(commands.BadLiteralArgument)
    Exception.__init__(error, "bad literal")
    error.param = _fake_param("state")
    error.literals = ("on", "off", "`x`")
    error.errors = []
    embed = main_module.command_error_embed(error, command=command, prefix=".!")
    assert embed.title == "引数が正しくありません"
    assert "「状態」は `on` / `off` / `x` のいずれかを指定してください。" in embed.description
    assert "使い方: `.!warnrule toggle <rule_id> [state]`" in embed.description


def test_generic_user_input_error_gets_usage_without_example_when_none_defined(bot) -> None:
    command = bot.get_command("warnrule toggle")
    assert command is not None
    embed = main_module.command_error_embed(commands.TooManyArguments("too many"), command=command, prefix=".!")
    assert embed.title == "引数が正しくありません"
    assert "使い方: `.!warnrule toggle <rule_id> [state]`" in embed.description
    assert "例:" not in embed.description


async def test_argument_error_without_command_keeps_existing_text() -> None:
    async def _dummy(ctx: commands.Context[Any]) -> None:
        return None

    command = commands.Command(_dummy, name="dummy")
    missing = commands.MissingRequiredArgument(_fake_param("member"))
    embed = main_module.command_error_embed(missing, command=command)
    # command を渡すとシグネチャが無くても使い方だけ添える
    assert "使い方: `.!dummy`" in embed.description

    original_missing = main_module.command_error_embed(missing)
    assert original_missing.description == "「メンバー」を指定してください。使い方は `/help` で確認できます。"
    original_bad = main_module.command_error_embed(commands.BadArgument("bad"))
    assert (
        original_bad.description
        == "指定した値の形式や対象を確認して、もう一度実行してください。使い方は `/help` で確認できます。"
    )


# === on_command_error / DiscordBot への組み込み ===


async def test_discord_bot_has_typo_cooldown() -> None:
    bot = main_module.DiscordBot(settings=SimpleNamespace(dev_guild_id=None), db=SimpleNamespace(connected=False))
    assert isinstance(bot.typo_cooldown, main_module.TypoSuggestionCooldown)


async def test_on_command_error_replies_with_suggestion_for_command_not_found(bot) -> None:
    ctx = _prefix_ctx(".!hepl")
    await main_module.DiscordBot.on_command_error(bot, ctx, commands.CommandNotFound('Command "hepl" is not found'))
    ctx.reply.assert_awaited_once()
    assert "もしかして `.!help` ですか？" in ctx.reply.call_args.args[0]
    assert ctx.reply.call_args.kwargs["mention_author"] is False


async def test_on_command_error_includes_command_usage_in_embed(bot) -> None:
    bot._record_command = AsyncMock()
    ctx = _prefix_ctx(".!ban")
    ctx.command = bot.get_command("ban")
    ctx.guild = SimpleNamespace(id=GUILD_ID)
    error = _missing_member_error(ctx.command)
    await main_module.DiscordBot.on_command_error(bot, ctx, error)
    ctx.reply.assert_awaited_once()
    embed = ctx.reply.call_args.kwargs["embed"]
    assert "使い方: `.!ban <member> [reason]`" in embed.description
    assert "例: `.!ban @ユーザー 理由`" in embed.description
