from __future__ import annotations

import types

import discord

from services import heat, moderation
from services.guild_settings import GuildSettings


class FakeMember:
    """DM とタイムアウトだけを差し替えたメンバー（Discord へは接続しない）。"""

    def __init__(self, *, block_dm: bool = False) -> None:
        self.id = 1234
        self.guild = types.SimpleNamespace(id=99, name="永山テストサーバー")
        self.block_dm = block_dm
        self.dms: list[discord.Embed] = []
        self.timeouts: list[object] = []

    async def send(self, *, embed: discord.Embed, allowed_mentions: object = None) -> None:
        if self.block_dm:
            raise discord.Forbidden(
                types.SimpleNamespace(status=403, reason="Forbidden"),
                "Cannot send messages to this user",
            )
        self.dms.append(embed)

    async def timeout(self, duration: object, *, reason: str | None = None) -> None:
        self.timeouts.append(duration)


class FakeChannel:
    def __init__(self) -> None:
        self.sent: list[object] = []

    async def send(self, **kwargs: object) -> None:
        self.sent.append(kwargs)


class FakeMessage:
    def __init__(self) -> None:
        self.id = 500
        self.guild = types.SimpleNamespace(id=99, name="永山テストサーバー")
        self.channel = FakeChannel()
        self.deleted = False

    async def delete(self) -> None:
        self.deleted = True


async def test_notify_punishment_sends_server_action_and_reason(bot):
    cog = bot.get_cog("AntiRaid")
    assert cog is not None
    member = FakeMember()
    assert await cog._notify_punishment(member, action="timeout", rule="連投", detail="3 秒以内に 5 件") is True
    assert member.dms
    embed = member.dms[0]
    assert "永山テストサーバー" in embed.title
    assert "タイムアウト" in embed.description
    assert "連投" in embed.description


async def test_notify_punishment_swallows_blocked_dm(bot):
    cog = bot.get_cog("AntiRaid")
    assert cog is not None
    member = FakeMember(block_dm=True)
    # DM 拒否（discord.Forbidden）は握りつぶし、例外を投げない。
    assert await cog._notify_punishment(member, action="ban", rule="招待スパム") is False
    assert member.dms == []


async def test_timeout_continues_even_when_dm_is_blocked(bot, db):
    """DM が送れなくてもタイムアウトと処罰履歴は実行される。"""
    cog = bot.get_cog("AntiRaid")
    assert cog is not None
    message = FakeMessage()
    member = FakeMember(block_dm=True)
    settings = GuildSettings(guild_id=99)

    applied = await cog._apply_action(
        message,
        member,  # type: ignore[arg-type]
        settings,
        heat.Stage.TIMEOUT,
        rule="連投",
        detail="3 秒以内に 5 件",
    )

    # 成功した実際の処置名（`timeout`）を返す。
    assert applied == "timeout"
    assert message.deleted is True
    assert len(member.timeouts) == 1
    history = await moderation.history_for_user(db, 99, member.id)
    assert history and history[0].action == moderation.ACTION_TIMEOUT
    assert history[0].message_id == message.id
