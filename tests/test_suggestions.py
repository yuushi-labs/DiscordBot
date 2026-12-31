"""匿名意見箱 / 目安箱（services/suggestions.py & cogs/suggestions.py）のテスト。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

from cogs import help as help_cog
from cogs.suggestions import suggestion_embed
from services import suggestions as suggest_service
from services.database import SCHEMA_VERSION

GUILD_ID = 10001
CH_ID = 20001
LOG_ID = 20002
USER_A = 30001
USER_B = 30002
STAFF = 40001


async def test_settings_save_and_get(db):
    assert await suggest_service.get_settings(db, GUILD_ID) is None
    saved = await suggest_service.save_settings(
        db,
        GUILD_ID,
        channel_id=CH_ID,
        log_channel_id=LOG_ID,
        auto_thread=True,
        anonymous=True,
        cooldown_seconds=120,
    )
    assert saved.channel_id == CH_ID
    assert saved.log_channel_id == LOG_ID
    assert saved.auto_thread is True
    assert saved.anonymous is True
    assert saved.cooldown_seconds == 120

    loaded = await suggest_service.get_settings(db, GUILD_ID)
    assert loaded == saved


async def test_settings_clamp_cooldown(db):
    saved = await suggest_service.save_settings(db, GUILD_ID, channel_id=CH_ID, cooldown_seconds=999999)
    assert saved.cooldown_seconds == suggest_service.MAX_COOLDOWN_SECONDS
    zero = await suggest_service.save_settings(db, GUILD_ID, channel_id=CH_ID, cooldown_seconds=-10)
    assert zero.cooldown_seconds == 0


async def test_create_validation_and_cooldown(db):
    with pytest.raises(ValueError):
        await suggest_service.create_suggestion(db, GUILD_ID, USER_A, "   ")
    with pytest.raises(ValueError):
        await suggest_service.create_suggestion(db, GUILD_ID, USER_A, "a" * (suggest_service.MAX_CONTENT_LENGTH + 1))

    item = await suggest_service.create_suggestion(db, GUILD_ID, USER_A, "ボイスチャンネルを増やしてほしいです")
    assert item.id >= 1
    assert item.status == suggest_service.STATUS_OPEN
    assert item.author_id == USER_A

    # 直後はクールダウン中
    wait = await suggest_service.remaining_cooldown(db, GUILD_ID, USER_A, 60)
    assert 1 <= wait <= 60
    # 別ユーザーは影響を受けない
    assert await suggest_service.remaining_cooldown(db, GUILD_ID, USER_B, 60) == 0
    # 時間経過後は投稿可
    future = datetime.fromisoformat(item.created_at).astimezone(UTC) + timedelta(seconds=61)
    assert await suggest_service.remaining_cooldown(db, GUILD_ID, USER_A, 60, now=future) == 0


async def test_attach_and_get_by_message(db):
    item = await suggest_service.create_suggestion(db, GUILD_ID, USER_A, "イベント増やしたい")
    await suggest_service.attach_message(db, item.id, channel_id=CH_ID, message_id=999001, thread_id=888001)
    fetched = await suggest_service.get_by_message(db, 999001)
    assert fetched is not None
    assert fetched.id == item.id
    assert fetched.thread_id == 888001


async def test_toggle_votes_and_list_order(db):
    s1 = await suggest_service.create_suggestion(db, GUILD_ID, USER_A, "案1")
    s2 = await suggest_service.create_suggestion(db, GUILD_ID, USER_B, "案2")

    # 賛成→同じボタンで取消→反対に切替
    assert await suggest_service.toggle_vote(db, s1.id, USER_A, 1) == (1, 0, 1)
    assert await suggest_service.toggle_vote(db, s1.id, USER_A, 1) == (0, 0, 0)
    assert await suggest_service.toggle_vote(db, s1.id, USER_A, -1) == (0, 1, -1)
    assert await suggest_service.toggle_vote(db, s2.id, USER_A, 1) == (1, 0, 1)
    assert await suggest_service.toggle_vote(db, s2.id, USER_B, 1) == (2, 0, 1)

    with pytest.raises(ValueError):
        await suggest_service.toggle_vote(db, s1.id, USER_A, 2)

    ranked = await suggest_service.list_suggestions(db, GUILD_ID)
    assert [row[0].id for row in ranked] == [s2.id, s1.id]
    assert ranked[0][1:] == (2, 0)
    assert ranked[1][1:] == (0, 1)


async def test_update_status_and_embed_anonymity(db):
    item = await suggest_service.create_suggestion(db, GUILD_ID, USER_A, "絵文字を追加してほしい")
    anon_embed = suggestion_embed(item, up_count=3, down_count=1, anonymous=True)
    assert str(USER_A) not in str(anon_embed.to_dict())
    assert "匿名目安箱" in (anon_embed.footer.text or "")

    named_embed = suggestion_embed(item, up_count=3, down_count=1, anonymous=False)
    assert f"<@{USER_A}>" in str(named_embed.to_dict())

    updated = await suggest_service.update_status(
        db,
        GUILD_ID,
        item.id,
        status=suggest_service.STATUS_APPROVED,
        staff_id=STAFF,
        note="週末に追加します！",
    )
    assert updated is not None
    assert updated.status == suggest_service.STATUS_APPROVED
    assert updated.staff_id == STAFF
    assert updated.staff_note == "週末に追加します！"

    filtered = await suggest_service.list_suggestions(db, GUILD_ID, status=suggest_service.STATUS_APPROVED)
    assert [r[0].id for r in filtered] == [item.id]

    assert await db.schema_version() == SCHEMA_VERSION


# --------------------------------------------------------------------------- #
# プレフィックス実行の遮断（メッセージ削除＋スラッシュ専用案内）
# --------------------------------------------------------------------------- #
def _prefix_ctx(*, delete_error: Exception | None = None, content: str = ".!suggest send 秘密の相談内容"):
    message = SimpleNamespace(
        id=555001,
        content=content,
        delete=AsyncMock(side_effect=delete_error),
    )
    channel = SimpleNamespace(id=CH_ID, send=AsyncMock())
    author = SimpleNamespace(id=USER_A, mention=f"<@{USER_A}>")
    return SimpleNamespace(
        interaction=None,
        message=message,
        channel=channel,
        author=author,
        guild=SimpleNamespace(id=GUILD_ID),
    )


class _FakePrefixMessage:
    """`bot.process_commands`（実ディスパッチ）を通すための最小限のメッセージ。"""

    def __init__(self, content: str, *, channel: Any, author: Any, guild: Any) -> None:
        self.id = 555001
        self.content = content
        self.channel = channel
        self.author = author
        self.guild = guild
        self.mentions: list[Any] = []
        self.mention_everyone = False
        self._state = SimpleNamespace()
        self.delete = AsyncMock()
        self.reply = AsyncMock()
        self.created_at = datetime.now(UTC)


def _fake_prefix_message(content: str) -> tuple[_FakePrefixMessage, Any]:
    channel = SimpleNamespace(id=CH_ID, send=AsyncMock())
    author = SimpleNamespace(id=USER_A, mention=f"<@{USER_A}>", bot=False, display_name="tester")
    guild = SimpleNamespace(id=GUILD_ID, get_channel=lambda _id: None)
    return _FakePrefixMessage(content, channel=channel, author=author, guild=guild), channel


async def _real_prefix_dispatch(bot, content: str) -> tuple[_FakePrefixMessage, Any, list[commands.CommandError]]:
    """`on_message` → `process_commands` → `bot.invoke` と同じ実ディスパッチ経路で実行する。"""
    message, channel = _fake_prefix_message(content)
    errors: list[commands.CommandError] = []

    async def _record_error(ctx: commands.Context[Any], error: commands.CommandError) -> None:
        del ctx
        errors.append(error)

    bot.add_listener(_record_error, "on_command_error")
    previous_user = bot._connection.user
    bot._connection.user = SimpleNamespace(id=999999)
    try:
        await bot.process_commands(message)
    finally:
        bot._connection.user = previous_user
    return message, channel, errors


async def test_prefix_suggest_deletes_message_and_sends_mention_notice_without_echo(bot):
    group = bot.get_command("suggest")
    assert isinstance(group, commands.HybridGroup)
    ctx = _prefix_ctx()

    await group.invoke(ctx)

    ctx.message.delete.assert_awaited_once()
    ctx.channel.send.assert_awaited_once()
    args, kwargs = ctx.channel.send.call_args
    text = args[0]
    assert f"<@{USER_A}>" in text
    assert "スラッシュコマンド専用" in text
    assert "保存・投稿されていません" in text
    assert "秘密の相談内容" not in text
    allowed = kwargs["allowed_mentions"]
    assert allowed.everyone is False
    assert allowed.roles is False
    assert allowed.users is True
    # 保存・投稿（DB 書き込み）は一切起きない
    assert await suggest_service.list_suggestions(bot.db, GUILD_ID) == []


async def test_prefix_suggest_subcommand_never_reaches_send_callback(bot):
    group = bot.get_command("suggest")
    ctx = _prefix_ctx(content=".!suggest send 送信したい本文")

    await group.invoke(ctx)

    ctx.message.delete.assert_awaited_once()
    assert await suggest_service.list_suggestions(bot.db, GUILD_ID) == []
    text = ctx.channel.send.call_args.args[0]
    assert "送信したい本文" not in text


async def test_prefix_suggest_survives_when_message_delete_is_forbidden(bot):
    error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    group = bot.get_command("suggest")
    ctx = _prefix_ctx(delete_error=error)

    await group.invoke(ctx)

    ctx.message.delete.assert_awaited_once()
    ctx.channel.send.assert_awaited_once()
    text = ctx.channel.send.call_args.args[0]
    assert f"<@{USER_A}>" in text
    assert "スラッシュコマンド専用" in text
    assert "削除できなかった" in text


async def test_slash_suggest_commands_are_preserved(bot):
    tree_group = bot.tree.get_command("suggest")
    assert tree_group is not None
    children = {child.name: child for child in tree_group.commands}
    assert set(children) == {"setup", "panel", "send", "status", "list"}
    for name, child in children.items():
        assert getattr(child, "guild_only", None) is True, name
    for name in ("setup", "panel", "status"):
        assert children[name].default_permissions is not None and children[name].default_permissions.manage_guild
    assert {param.name for param in children["send"].parameters} == {"content"}
    assert {param.name for param in children["setup"].parameters} == {
        "channel",
        "log_channel",
        "auto_thread",
        "anonymous",
        "cooldown_seconds",
    }
    # プレフィックス用のハイブリッドにも同じスラッシュコマンドが付いている
    group = bot.get_command("suggest")
    assert group is not None
    assert {child.app_command.name for child in group.commands} == set(children)


async def test_slash_suggest_commands_schema_is_unchanged(bot):
    """スラッシュ `/suggest` 5 サブコマンドの説明・引数型・必須・選択肢・Range が変わっていない。"""
    tree_group = bot.tree.get_command("suggest")
    assert tree_group is not None
    children = {child.name: child for child in tree_group.commands}
    assert {name: child.description for name, child in children.items()} == {
        "setup": "目安箱の投稿先・匿名設定・自動スレッドを設定します",
        "panel": "「意見を送る」ボタン付きの目安箱パネルを設置します",
        "send": "目安箱に意見・アイデアを送ります",
        "status": "意見のステータスと運営メモを更新します",
        "list": "スコア順の意見一覧を表示します",
    }
    opt = discord.AppCommandOptionType

    def params(name: str) -> dict[str, Any]:
        return {param.name: param for param in children[name].parameters}

    setup = params("setup")
    assert set(setup) == {"channel", "log_channel", "auto_thread", "anonymous", "cooldown_seconds"}
    assert (setup["channel"].type, setup["channel"].required) == (opt.channel, True)
    assert (setup["log_channel"].type, setup["log_channel"].required) == (opt.channel, False)
    assert (setup["auto_thread"].type, setup["auto_thread"].required) == (opt.boolean, False)
    assert (setup["anonymous"].type, setup["anonymous"].required) == (opt.boolean, False)
    assert (setup["cooldown_seconds"].type, setup["cooldown_seconds"].required) == (opt.integer, False)
    assert (setup["cooldown_seconds"].min_value, setup["cooldown_seconds"].max_value) == (0, 86400)

    panel = params("panel")
    assert set(panel) == {"channel"}
    assert (panel["channel"].type, panel["channel"].required) == (opt.channel, False)

    send = params("send")
    assert set(send) == {"content"}
    assert (send["content"].type, send["content"].required) == (opt.string, True)

    expected_choices = ["open", "considering", "approved", "denied", "implemented"]
    status = params("status")
    assert set(status) == {"suggestion_id", "status", "note"}
    assert (status["suggestion_id"].type, status["suggestion_id"].required) == (opt.integer, True)
    assert (status["suggestion_id"].min_value, status["suggestion_id"].max_value) == (1, 10**9)
    assert (status["status"].type, status["status"].required) == (opt.string, True)
    assert [choice.value for choice in status["status"].choices] == expected_choices
    assert (status["note"].type, status["note"].required) == (opt.string, False)

    listing = params("list")
    assert set(listing) == {"status"}
    assert (listing["status"].type, listing["status"].required) == (opt.string, False)
    assert [choice.value for choice in listing["status"].choices] == expected_choices

    for name in ("setup", "panel", "status"):
        assert children[name].default_permissions is not None
        assert children[name].default_permissions.manage_guild is True
    for name in ("send", "list"):
        assert children[name].default_permissions is None


# --------------------------------------------------------------------------- #
# 実ディスパッチ（process_commands → bot.invoke）でのプレフィックス遮断
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("content", "secret_fragments"),
    [
        (".!suggest", []),
        (".!suggest send", []),
        (".!suggest send 秘密の意見", ["秘密の意見"]),
        (".!suggest status abc 秘密メモ", ["abc", "秘密メモ"]),
        (".!suggest setup 存在しないチャンネル", ["存在しないチャンネル"]),
        (".!suggest unknown 秘密メモ", ["unknown", "秘密メモ"]),
    ],
)
async def test_prefix_suggest_real_dispatch_blocks_argument_error_patterns(
    bot, content: str, secret_fragments: list[str]
):
    message, channel, errors = await _real_prefix_dispatch(bot, content)

    # メッセージ削除を試行し、スラッシュ専用案内だけを送る
    message.delete.assert_awaited_once()
    channel.send.assert_awaited_once()
    args, kwargs = channel.send.call_args
    text = args[0]
    assert f"<@{USER_A}>" in text
    assert "スラッシュコマンド専用" in text
    assert "保存・投稿されていません" in text
    for fragment in secret_fragments:
        assert fragment not in text
    allowed = kwargs["allowed_mentions"]
    assert allowed.everyone is False
    assert allowed.roles is False
    assert allowed.users is True

    # エラー Embed は送らない（on_command_error へ流れない）
    assert errors == []
    message.reply.assert_not_awaited()

    # DB への保存は一切起きない（意見・設定とも）
    assert await suggest_service.list_suggestions(bot.db, GUILD_ID) == []
    assert await suggest_service.get_settings(bot.db, GUILD_ID) is None


@pytest.mark.parametrize(
    ("subcommand", "content"),
    [
        ("send", ".!suggest send"),
        ("send", ".!suggest send 秘密の意見"),
        ("status", ".!suggest status abc 秘密メモ"),
        ("status", ".!suggest status 1 open 秘密メモ"),
        ("setup", ".!suggest setup 存在しないチャンネル"),
        ("panel", ".!suggest panel 存在しないチャンネル"),
        ("list", ".!suggest list 不明なステータス"),
    ],
)
async def test_prefix_suggest_subcommand_direct_invoke_is_blocked_before_parsing(bot, subcommand: str, content: str):
    """サブコマンド単体の invoke（引数解析を含む）でも、解析より前に遮断される。"""
    group = bot.get_command("suggest")
    assert isinstance(group, commands.HybridGroup)
    sub = next(cmd for cmd in group.commands if cmd.name == subcommand)

    message, channel = _fake_prefix_message(content)
    previous_user = bot._connection.user
    bot._connection.user = SimpleNamespace(id=999999)
    try:
        ctx = await bot.get_context(message)
        ctx.command = sub
        await sub.invoke(ctx)
    finally:
        bot._connection.user = previous_user

    message.delete.assert_awaited_once()
    channel.send.assert_awaited_once()
    text = channel.send.call_args.args[0]
    assert f"<@{USER_A}>" in text
    assert "スラッシュコマンド専用" in text
    assert "保存・投稿されていません" in text
    assert await suggest_service.list_suggestions(bot.db, GUILD_ID) == []
    assert await suggest_service.get_settings(bot.db, GUILD_ID) is None


async def test_suggest_commands_appear_in_help_genre_and_search(bot):
    assert help_cog.GENRE_BY_COG["Suggestions"].key == "tools"
    owner = help_cog.Viewer(is_bot_owner=True)
    grouped = help_cog.commands_by_genre(bot, owner)
    names = {command.qualified_name for command in grouped["tools"]}
    assert {"suggest setup", "suggest panel", "suggest send", "suggest status", "suggest list"} <= names
    assert "suggest" not in names  # 親グループは二重表示しない
    found = {command.qualified_name for command in help_cog.search_commands(bot, "suggest", owner)}
    assert "suggest send" in found
    genre = help_cog.GENRE_BY_KEY["tools"]
    embeds = [help_cog.build_genre_embed(bot, genre, sub_page, owner) for sub_page in range(1, 4)]
    text = "\n".join(embed_field.value for embed in embeds for embed_field in embed.fields)
    assert "/suggest send" in text
    assert "/suggest setup" in text
