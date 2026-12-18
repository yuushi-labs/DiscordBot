"""複数人の分散スパム（クロスユーザー連投）の Cog 連携テスト。

- ④ 3〜4 人が末尾ランダム文字列付きの類似スパムを送ると Heat・通知・一時スローモードが動く
- ⑤ 複数人が普通の会話を連投しても Heat も通知も付かない
- ⑥ ソルト付きの類似文は検知し、短い挨拶では誤検知しない
- 巻き添え防止（同じ時間帯に普通に会話していた人には Heat を付けない）
"""

from __future__ import annotations

import contextlib
import importlib
import types
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services import antispam, detections, guild_settings, heat, slowmode, tuning

GUILD = 99
CHANNEL = 11
LOG_CHANNEL = 555

# `_channel()` が作ったチャンネル（`_guard_channel` が API から取り直す先）。
_CHANNELS: dict[int, object] = {}


@pytest.fixture(autouse=True)
async def _live_channel(bot):
    """一時スローモードは適用前に API から最新状態を取り直す。手元のチャンネルを返す。"""

    async def _fetch(channel_id: int):
        channel = _CHANNELS.get(channel_id)
        if channel is None:
            raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "unknown channel")
        return channel

    bot.fetch_channel = AsyncMock(side_effect=_fetch)  # type: ignore[method-assign]


def _member(member_id: int):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = False
    member.roles = []
    member.guild_permissions = discord.Permissions(send_messages=True)
    member.mention = f"<@{member_id}>"
    member.timeout = AsyncMock()
    member.send = AsyncMock()
    return member


def _log_channel():
    channel = MagicMock(spec=discord.TextChannel)
    sent = MagicMock()
    sent.id = 777
    channel.send = AsyncMock(return_value=sent)
    channel.id = LOG_CHANNEL
    # 検知ログの送信先は非公開（`@everyone` から閲覧できない）であること。
    channel.permissions_for = MagicMock(
        return_value=discord.Permissions(view_channel=False, send_messages=True, embed_links=True)
    )
    return channel


def _channel(*, slowmode_delay: int = 0, manage_channels: bool = True, log_channel=None):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL
    channel.mention = f"<#{CHANNEL}>"
    channel.slowmode_delay = slowmode_delay

    async def _edit(*, slowmode_delay: int | None = None, reason: str | None = None) -> None:
        if slowmode_delay is not None:
            channel.slowmode_delay = slowmode_delay

    channel.edit = AsyncMock(side_effect=_edit)
    channel.send = AsyncMock()
    channel.permissions_for = MagicMock(return_value=discord.Permissions(manage_channels=manage_channels))
    guild = MagicMock()
    guild.id = GUILD
    guild.name = "永山テストサーバー"
    guild.vanity_url_code = None
    guild.invites = AsyncMock(return_value=[])
    guild.me = MagicMock()
    guild.me.guild_permissions = discord.Permissions(manage_channels=manage_channels)
    guild.get_channel = MagicMock(return_value=log_channel if log_channel is not None else _log_channel())
    # ログ送信先の判定（`@everyone` の閲覧）は同じギルドのチャンネルで行う。
    guild.get_channel(LOG_CHANNEL).guild = guild
    channel.guild = guild
    _CHANNELS[CHANNEL] = channel
    return channel


def _message(content: str, *, author, channel, message_id: int = 500):
    message = MagicMock()
    message.id = message_id
    message.guild = channel.guild
    message.author = author
    message.content = content
    message.mentions = []
    message.role_mentions = []
    message.mention_everyone = False
    message.channel = channel
    message.delete = AsyncMock()
    return message


def _cog(bot):
    cog = bot.get_cog("AntiRaid")
    assert cog is not None
    return cog


def _antispam_module():
    """アンチスパム処理が `_monotonic` を参照するモジュール（`cogs/antiraid/antispam.py`）。"""
    return importlib.import_module("cogs.antiraid.antispam")


async def _enable(db, *, dry_run: bool = False):
    return await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL, dry_run=dry_run)


async def _get_heat(db, user_id: int) -> float:
    return await heat.get_heat(db, GUILD, user_id)


async def test_salted_similar_cluster_adds_heat_and_slowmode(bot, db):
    # ④ 3 人が末尾ランダム文字列付きの類似スパムを送る。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=3)
    spammers = [_member(1001), _member(1002), _member(1003)]
    salted = [
        "Discordサーバーを無料で配布しています。今すぐ参加してください a8F3kL9z",
        "Discordサーバーを無料で配布しています。今すぐ参加してください x7K2pQ9",
        "Discordサーバーを無料で配布しています。今すぐ参加してください m4N8vB2",
    ]
    for index, (author, content) in enumerate(zip(spammers, salted, strict=True)):
        await cog.on_message(_message(content, author=author, channel=channel, message_id=600 + index))

    # クラスタの投稿者だけに Heat が付く。
    for author in spammers:
        assert await _get_heat(db, author.id) == pytest.approx(6.0, abs=0.1)
    # 通知は 1 回だけ、Heat 加算の人数とスローモード発動を載せる。
    log = channel.guild.get_channel(LOG_CHANNEL)
    assert log.send.await_count == 1
    embed = log.send.await_args.kwargs["embed"]
    values = " ".join(field.value for field in embed.fields)
    assert "cross_spam" in values
    assert "3 人" in values
    assert "10 秒のスローモードを一時設定" in values
    # 元のスローモード秒数を保存し、10 秒へ変更している。
    channel.edit.assert_awaited_once()
    assert channel.edit.await_args.kwargs["slowmode_delay"] == 10
    guard = await slowmode.get(db, CHANNEL)
    assert guard is not None
    assert guard.original_delay == 3


async def test_unrelated_talkers_are_not_punished(bot, db):
    # 巻き添え防止: 同じ時間帯に普通に会話していた人には Heat を付けない。
    await _enable(db, dry_run=True)  # 処置はしないが Heat 計算は行う
    cog = _cog(bot)
    channel = _channel()
    await cog.on_message(_message("今日の部活どうする？", author=_member(2001), channel=channel))
    await cog.on_message(_message("無料配布中です。今すぐこちらへ a8F3kL9z", author=_member(2002), channel=channel))
    await cog.on_message(_message("無料配布中です。今すぐこちらへ x7K2pQ9", author=_member(2003), channel=channel))
    await cog.on_message(_message("無料配布中です。今すぐこちらへ m4N8vB2", author=_member(2004), channel=channel))

    assert await _get_heat(db, 2001) == 0.0
    for user_id in (2002, 2003, 2004):
        assert await _get_heat(db, user_id) == pytest.approx(6.0, abs=0.1)


async def test_normal_conversation_is_not_detected(bot, db):
    # ⑤ 複数人が短時間に普通の別々の会話を連投しても発火しない。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    conversation = ["おはよう 1", "今日もよろしく", "わかりました！", "それはいいね", "おつかれさまです"]
    for index, content in enumerate(conversation):
        await cog.on_message(_message(content, author=_member(3000 + index), channel=channel, message_id=700 + index))

    for index in range(len(conversation)):
        assert await _get_heat(db, 3000 + index) == 0.0
    assert channel.edit.await_count == 0
    assert channel.guild.get_channel(LOG_CHANNEL).send.await_count == 0


async def test_short_greetings_with_number_suffix_are_not_similar(bot, db):
    # ⑥ 短い挨拶（おはよう 1 / おはよう 2 ...）は分散スパムとして扱わない。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    for index, content in enumerate(["おはよう 1", "おはよう 2", "おはよう 3", "おはよう 4"]):
        await cog.on_message(_message(content, author=_member(4000 + index), channel=channel, message_id=800 + index))

    for index in range(4):
        assert await _get_heat(db, 4000 + index) == 0.0
    assert channel.edit.await_count == 0


async def test_dry_run_notifies_but_does_not_change_slowmode(bot, db):
    await _enable(db, dry_run=True)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=5)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(5000 + index),
                channel=channel,
                message_id=900 + index,
            )
        )

    assert channel.edit.await_count == 0
    assert await slowmode.get(db, CHANNEL) is None
    log = channel.guild.get_channel(LOG_CHANNEL)
    assert log.send.await_count == 1
    values = " ".join(field.value for field in log.send.await_args.kwargs["embed"].fields)
    assert "処置せずログのみ" in values


async def test_without_manage_channels_only_notifies(bot, db):
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(manage_channels=False)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(6000 + index),
                channel=channel,
                message_id=1000 + index,
            )
        )

    assert channel.edit.await_count == 0
    assert await slowmode.get(db, CHANNEL) is None
    log = channel.guild.get_channel(LOG_CHANNEL)
    assert log.send.await_count == 1
    values = " ".join(field.value for field in log.send.await_args.kwargs["embed"].fields)
    assert "チャンネル管理権限がないため通知のみ" in values


async def test_shared_link_cluster_is_detected(bot, db):
    await _enable(db, dry_run=True)
    cog = _cog(bot)
    channel = _channel()
    contents = [
        "見てこれ https://evil.example/join",
        "登録はここから https://evil.example/join",
        "まだ間に合う https://evil.example/join",
        "ここから https://evil.example/join",
    ]
    for index, content in enumerate(contents):
        await cog.on_message(_message(content, author=_member(7000 + index), channel=channel, message_id=1100 + index))

    # リンク単体のシグナル（1.0）に分散スパム（6.0）が上乗せされる。
    for index in range(4):
        assert await _get_heat(db, 7000 + index) == pytest.approx(7.0, abs=0.1)
    log = channel.guild.get_channel(LOG_CHANNEL)
    titles = [call.kwargs["embed"].title for call in log.send.await_args_list]
    assert any("分散スパム検知" in str(title) for title in titles)


async def test_restore_slowmodes_returns_original_delay(bot, db):
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=7)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(8000 + index),
                channel=channel,
                message_id=1200 + index,
            )
        )
    assert channel.edit.await_args.kwargs["slowmode_delay"] == 10

    # 復元は API で最新状態を取得する。
    bot.fetch_channel = AsyncMock(return_value=channel)  # type: ignore[method-assign]
    later = datetime.now(UTC) + timedelta(seconds=tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS + 1)
    assert await cog.restore_slowmodes(now=later) == 1
    assert channel.edit.await_args.kwargs["slowmode_delay"] == 7
    assert await slowmode.active_guards(db, GUILD) == []


async def test_short_identical_replies_are_not_cluster(bot, db):
    # 13: 3 人が同じ「草」と返すのは会話。Heat も通知もスローモードも付かない。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    for index in range(3):
        await cog.on_message(_message("草", author=_member(9000 + index), channel=channel, message_id=1300 + index))

    for index in range(3):
        assert await _get_heat(db, 9000 + index) == 0.0
    assert channel.edit.await_count == 0
    assert channel.guild.get_channel(LOG_CHANNEL).send.await_count == 0


async def test_cluster_heat_does_not_escalate_the_same_message(bot, db):
    # 3: 分散スパムの Heat で、その投稿だけが削除・警告されない（処置は個人単位の判定だけ）。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    contents = [
        "見てこれ https://evil.example/join",
        "登録はここから https://evil.example/join",
        "まだ間に合う https://evil.example/join",
        "ここから https://evil.example/join",
    ]
    messages = []
    for index, content in enumerate(contents):
        message = _message(content, author=_member(9100 + index), channel=channel, message_id=1400 + index)
        messages.append(message)
        await cog.on_message(message)

    # リンク単体では削除段階に届かないので、削除も警告も実行されない。
    for message in messages:
        message.delete.assert_not_awaited()
    assert all(
        call.kwargs.get("embed") is None or "警告" not in str(call.kwargs.get("embed").title)
        for call in channel.send.await_args_list
    )
    # 分散スパムの通知は出ている。
    titles = [call.kwargs["embed"].title for call in channel.guild.get_channel(LOG_CHANNEL).send.await_args_list]
    assert any("分散スパム検知" in str(title) for title in titles)


async def test_restore_uses_api_when_channel_is_not_cached(bot, db):
    # 2: キャッシュに無いだけのチャンネルは API で取り直して復元する（諦めない）。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=2)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(9200 + index),
                channel=channel,
                message_id=1500 + index,
            )
        )
    bot.get_channel = lambda channel_id: None  # type: ignore[method-assign]
    bot.fetch_channel = AsyncMock(return_value=channel)  # type: ignore[method-assign]
    later = datetime.now(UTC) + timedelta(seconds=tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS + 1)
    assert await cog.restore_slowmodes(now=later) == 1
    assert channel.slowmode_delay == 2
    assert await slowmode.active_guards(db, GUILD) == []


async def test_restore_keeps_guard_when_forbidden(bot, db):
    # 2: 権限不足で戻せないときは記録を残し、次の周期で再試行する。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=4)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(9300 + index),
                channel=channel,
                message_id=1600 + index,
            )
        )
    channel.edit = AsyncMock(
        side_effect=discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "missing access")
    )
    bot.fetch_channel = AsyncMock(return_value=channel)  # type: ignore[method-assign]
    later = datetime.now(UTC) + timedelta(seconds=tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS + 1)
    assert await cog.restore_slowmodes(now=later) == 0
    assert len(await slowmode.active_guards(db, GUILD)) == 1


async def test_restore_does_not_undo_moderator_edit(bot, db):
    # 5: モデレーターが後から変えたスローモードは自動復元で上書きしない。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=0)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(9400 + index),
                channel=channel,
                message_id=1700 + index,
            )
        )
    channel.slowmode_delay = 30  # モデレーターが手で変更
    channel.edit.reset_mock()
    bot.fetch_channel = AsyncMock(return_value=channel)  # type: ignore[method-assign]
    later = datetime.now(UTC) + timedelta(seconds=tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS + 1)
    assert await cog.restore_slowmodes(now=later) == 0
    channel.edit.assert_not_awaited()
    assert await slowmode.active_guards(db, GUILD) == []


async def test_restore_uses_live_state_not_stale_cache(bot, db):
    # 9: キャッシュが古くても、API の最新値で「自分が設定した値のまま」と判断して復元する。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=0)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(9500 + index),
                channel=channel,
                message_id=1800 + index,
            )
        )
    stale = MagicMock(spec=discord.TextChannel)
    stale.id = CHANNEL
    stale.slowmode_delay = 0  # ゲートウェイのキャッシュが古いまま
    bot.get_channel = lambda channel_id: stale  # type: ignore[method-assign]
    bot.fetch_channel = AsyncMock(return_value=channel)  # type: ignore[method-assign]
    later = datetime.now(UTC) + timedelta(seconds=tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS + 1)
    assert await cog.restore_slowmodes(now=later) == 1
    assert channel.slowmode_delay == 0


async def test_restore_gives_up_after_max_age(bot, db):
    # 11: 24 時間たっても戻せないときは、記録を閉じて無限に再試行しない。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=1)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(9600 + index),
                channel=channel,
                message_id=1900 + index,
            )
        )
    bot.fetch_channel = AsyncMock(return_value=channel)  # type: ignore[method-assign]
    channel.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "server error"))
    later = datetime.now(UTC) + timedelta(
        seconds=tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS + tuning.SLOWMODE_RESTORE_MAX_AGE_SECONDS + 1
    )
    assert await cog.restore_slowmodes(now=later) == 0
    assert await slowmode.active_guards(db, GUILD) == []


async def test_cluster_heat_is_deferred_while_local_decision_is_pending(bot, db):
    # 1: 個人単位の判定が終わっていない投稿者には、クラスタの Heat を後回しにする。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)
    history = (
        antispam.ChannelPost(author_id=9800, content="参加しませんか a8F3kL9z", timestamp=100.0),
        antispam.ChannelPost(author_id=9801, content="参加しませんか x7K2pQ9", timestamp=100.4),
    )
    cog._pending_local[(GUILD, 9800)] = 1
    message = _message("参加しませんか m4N8vB2", author=_member(9802), channel=channel)
    detected = await cog._handle_cross_spam(message, settings, 101.0, set(), history=history, include_invites=True)
    assert detected is True
    # 個人判定中の人にはまだ加算しない（後回し）。
    assert await _get_heat(db, 9800) == 0.0
    assert (GUILD, 9800) in cog._deferred_cross
    # 判定が終わったら加算される。
    cog._pending_local.pop((GUILD, 9800))
    await cog._flush_deferred_cross(message, settings, (GUILD, 9800))
    assert await _get_heat(db, 9800) == pytest.approx(6.0, abs=0.1)
    assert (GUILD, 9800) not in cog._deferred_cross


async def test_restore_keeps_guard_on_transport_error(bot, db):
    # 8: 通信エラー（OSError）でも他のチャンネルの復元を止めず、記録は残して再試行する。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=3)
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(9900 + index),
                channel=channel,
                message_id=2000 + index,
            )
        )
    bot.fetch_channel = AsyncMock(side_effect=OSError("connection reset"))  # type: ignore[method-assign]
    later = datetime.now(UTC) + timedelta(seconds=tuning.CROSS_SPAM_SLOWMODE_RESTORE_SECONDS + 1)
    assert await cog.restore_slowmodes(now=later) == 0
    assert len(await slowmode.active_guards(db, GUILD)) == 1


async def test_prune_keeps_queued_cross_heat(bot, db):
    # 8: 復元タスクの掃除で、後回しにした加算が消えない。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)
    history = (
        antispam.ChannelPost(author_id=9810, content="参加しませんか a8F3kL9z", timestamp=100.0),
        antispam.ChannelPost(author_id=9811, content="参加しませんか x7K2pQ9", timestamp=100.4),
    )
    cog._pending_local[(GUILD, 9810)] = 1
    message = _message("参加しませんか m4N8vB2", author=_member(9812), channel=channel)
    await cog._handle_cross_spam(message, settings, 101.0, set(), history=history, include_invites=True)
    cog._prune_channel_history()
    assert (GUILD, 9810) in cog._deferred_cross
    cog._pending_local.pop((GUILD, 9810))
    await cog._flush_deferred_cross(message, settings, (GUILD, 9810))
    assert await _get_heat(db, 9810) == pytest.approx(6.0, abs=0.1)


async def test_alert_shows_queued_members(bot, db):
    # 9: 通知に「加算待ち」を出し、実際に加算した人数と区別する。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)
    history = (
        antispam.ChannelPost(author_id=9820, content="参加しませんか a8F3kL9z", timestamp=100.0),
        antispam.ChannelPost(author_id=9821, content="参加しませんか x7K2pQ9", timestamp=100.4),
    )
    cog._pending_local[(GUILD, 9820)] = 1
    message = _message("参加しませんか m4N8vB2", author=_member(9822), channel=channel)
    await cog._handle_cross_spam(message, settings, 101.0, set(), history=history, include_invites=True)
    embed = channel.guild.get_channel(LOG_CHANNEL).send.await_args.kwargs["embed"]
    values = " ".join(field.value for field in embed.fields)
    assert "加算待ち" in " ".join(f.name for f in embed.fields)
    assert "1 人は判定後に加算" in values


async def test_queued_members_respect_cooldown(bot, db, monkeypatch):
    # 5-2: クールダウン中の人は「加算待ち」に数えない（実際に加算されない人を見せない）。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)
    # クールダウンは「処理した時刻」で測るので、時計を固定して検証する。
    monkeypatch.setattr(_antispam_module(), "_monotonic", lambda: 101.0)
    cog._cross_heat[(GUILD, 9830)] = 100.9  # 直前に加算済み（クールダウン中）
    history = (
        antispam.ChannelPost(author_id=9830, content="参加しませんか a8F3kL9z", timestamp=100.0),
        antispam.ChannelPost(author_id=9831, content="参加しませんか x7K2pQ9", timestamp=100.4),
    )
    cog._pending_local[(GUILD, 9830)] = 1
    cog._pending_local[(GUILD, 9831)] = 1
    message = _message("参加しませんか m4N8vB2", author=_member(9832), channel=channel)
    await cog._handle_cross_spam(message, settings, 101.0, set(), history=history)
    assert (GUILD, 9830) not in cog._deferred_cross  # クールダウン中は積まない
    assert (GUILD, 9831) in cog._deferred_cross
    embed = channel.guild.get_channel(LOG_CHANNEL).send.await_args.kwargs["embed"]
    values = " ".join(field.value for field in embed.fields)
    assert "1 人は判定後に加算" in values


async def test_deferred_write_failure_does_not_skip_moderation(bot, db, monkeypatch):
    # 6-2: 後回し分の記録に失敗しても、現在の投稿のクラスタ判定・AI 判定は続く。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)
    cog._deferred_cross[(GUILD, 9840)] = (6.0, CHANNEL)

    async def boom(*args, **kwargs):
        raise RuntimeError("db error")

    monkeypatch.setattr(heat, "register_violation", boom)
    await cog._flush_deferred_cross(_message("x", author=_member(9840), channel=channel), settings, (GUILD, 9840))
    assert (GUILD, 9840) not in cog._deferred_cross


async def test_failed_heat_write_releases_cooldown(bot, db, monkeypatch):
    # 7-9: 加算の書き込みに失敗したらクールダウンを戻し、次の検知で加算できるようにする。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)

    async def boom(*args, **kwargs):
        raise RuntimeError("db error")

    monkeypatch.setattr(heat, "register_violation", boom)
    message = _message("x", author=_member(9850), channel=channel)
    with contextlib.suppress(RuntimeError):
        await cog._add_cross_heat(message, settings, 9850, 6.0, 100.0, channel_id=CHANNEL)
    assert (GUILD, 9850) not in cog._cross_heat


async def test_detection_record_failure_keeps_cooldown(bot, db, monkeypatch):
    # 8-9: Heat の加算が確定した後に検知記録が失敗しても、クールダウンは残す（二重加算しない）。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)

    async def boom(*args, **kwargs):
        raise RuntimeError("db error")

    monkeypatch.setattr(detections, "record", boom)
    message = _message("x", author=_member(9860), channel=channel)
    total = await cog._add_cross_heat(message, settings, 9860, 6.0, 100.0, channel_id=CHANNEL)
    assert total == pytest.approx(6.0, abs=0.1)
    assert cog._cross_heat[(GUILD, 9860)] == 100.0
    # クールダウン中の再検知では加算しない。
    assert await cog._add_cross_heat(message, settings, 9860, 6.0, 130.0, channel_id=CHANNEL) is None


async def test_slowmode_uses_live_value_before_applying(bot, db):
    # 適用前にも API の最新値を確認する（古い 0 秒を保存して、あとで 30 秒を戻さない）。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=0)  # ゲートウェイのキャッシュは 0 秒のまま
    live = _channel(slowmode_delay=30)  # API の最新値はすでに 30 秒
    bot.fetch_channel = AsyncMock(return_value=live)  # type: ignore[method-assign]
    for index, salt in enumerate(("a8F3kL9z", "x7K2pQ9", "m4N8vB2")):
        await cog.on_message(
            _message(
                f"無料配布中です。今すぐこちらへ {salt}",
                author=_member(8600 + index),
                channel=channel,
                message_id=2600 + index,
            )
        )

    live.edit.assert_not_awaited()
    channel.edit.assert_not_awaited()
    assert await slowmode.get(db, CHANNEL) is None
    log = channel.guild.get_channel(LOG_CHANNEL)
    values = " ".join(field.value for field in log.send.await_args.kwargs["embed"].fields)
    assert "すでにスローモード 30 秒のため変更なし" in values


async def test_cluster_cooldown_uses_processing_time(bot, db, monkeypatch):
    # 2: Heat のクールダウンは投稿の到着時刻ではなく、実際に処理した時刻で記録する。
    await _enable(db, dry_run=True)
    cog = _cog(bot)
    channel = _channel()
    settings = await guild_settings.get_settings(db, GUILD)
    monkeypatch.setattr(_antispam_module(), "_monotonic", lambda: 170.0)
    history = (
        antispam.ChannelPost(author_id=9700, content="参加しませんか a8F3kL9z", timestamp=99.0),
        antispam.ChannelPost(author_id=9701, content="参加しませんか x7K2pQ9", timestamp=99.4),
    )
    message = _message("参加しませんか m4N8vB2", author=_member(9702), channel=channel)
    assert await cog._handle_cross_spam(message, settings, 100.0, set(), history=history) is True
    # 到着時刻（100.0）ではなく、実際に処理した時刻（170.0）で記録する。
    assert cog._cross_heat[(GUILD, 9702)] == 170.0


async def test_one_heat_failure_does_not_skip_other_members(bot, db, monkeypatch):
    # 3: 1 人の Heat 書き込みが失敗しても、他の人の加算・スローモード・通知は続ける。
    await _enable(db)
    cog = _cog(bot)
    channel = _channel(slowmode_delay=5)
    original = heat.register_violation

    async def flaky(db_, guild_id, user_id, weight, *, preset=heat.tuning.DEFAULT_PRESET, overrides=None, now=None):
        if user_id == 8801:
            raise RuntimeError("db error")
        return await original(db_, guild_id, user_id, weight, preset=preset, overrides=overrides, now=now)

    monkeypatch.setattr(heat, "register_violation", flaky)
    contents = [
        "無料配布中です。今すぐこちらへ a8F3kL9z",
        "無料配布中です。今すぐこちらへ x7K2pQ9",
        "無料配布中です。今すぐこちらへ m4N8vB2",
    ]
    for index, content in enumerate(contents):
        await cog.on_message(_message(content, author=_member(8801 + index), channel=channel, message_id=2100 + index))

    # 失敗した人以外は加算され、スローモードと通知も実行される。
    assert await _get_heat(db, 8801) == 0.0
    assert await _get_heat(db, 8802) == pytest.approx(6.0, abs=0.1)
    assert await _get_heat(db, 8803) == pytest.approx(6.0, abs=0.1)
    channel.edit.assert_awaited_once()
    log = channel.guild.get_channel(LOG_CHANNEL)
    assert log.send.await_count == 1
    # 失敗した人だけ、次の検知で再試行できる（クールダウンを残さない）。
    assert (GUILD, 8801) not in cog._cross_heat
