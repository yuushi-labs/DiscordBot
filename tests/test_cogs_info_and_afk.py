"""情報系（`/userinfo` `/serverinfo` `/avatar` `/ping`）と AFK の表示・検証。

- 他人が自由に付けられる表示名・サーバー名・説明は、Embed に入れる前に無害化する
  （メンション・マークダウンを崩す）。見た目は変わらないが、Bot の案内を装う表示は作れない。
- 参加日時が無い・アイコンが無い・レイテンシが未計測などの欠けた値でも落ちない。
- `/afk` は理由の長さを検証し、解除時は元の理由をエスケープして出す。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import afk as afk_cog
from cogs import info as info_cog
from services import afk as afk_service

GUILD = 700
CHANNEL_ID = 800


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _role(role_id: int, name: str, *, default: bool = False) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.mention = f"<@&{role_id}>"
    role.is_default = lambda: default
    return role


def _member(
    *,
    member_id: int = 1,
    name: str = "ゆうし",
    display_name: str = "ゆうし",
    joined_at: datetime | None = None,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.name = name
    member.display_name = display_name
    member.bot = False
    member.mention = f"<@{member_id}>"
    member.created_at = datetime(2020, 1, 1, tzinfo=UTC)
    member.joined_at = joined_at
    member.display_avatar = SimpleNamespace(url="https://example.com/avatar.png")
    member.roles = [_role(1, "@everyone", default=True), _role(2, "科学部")]
    member.guild_permissions = discord.Permissions.none()
    return member


def _guild(**kwargs) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "テストサーバー"
    guild.description = None
    guild.icon = None
    guild.owner_id = 5
    guild.members = [SimpleNamespace(bot=False), SimpleNamespace(bot=True)]
    guild.text_channels = [object(), object()]
    guild.voice_channels = [object()]
    guild.categories = []
    guild.roles = [_role(1, "@everyone", default=True)]
    guild.premium_tier = 1
    guild.premium_subscription_count = 2
    guild.emojis = []
    guild.stickers = []
    guild.created_at = datetime(2020, 1, 1, tzinfo=UTC)
    for key, value in kwargs.items():
        setattr(guild, key, value)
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
    )


# --------------------------------------------------------------------------- #
# /userinfo
# --------------------------------------------------------------------------- #
async def test_userinfo_escapes_other_members_display_name(bot, db):
    cog: info_cog.Info = bot.get_cog("Info")
    target = _member(name="bad**name**", display_name="@everyone **偽の案内**")
    ctx = _ctx()

    await cog.userinfo.callback(cog, ctx, target)

    embed = ctx.reply.await_args.kwargs["embed"]
    text = _text(embed)
    assert "@everyone" not in text
    assert "**偽の案内**" not in text
    # 名前は見える形で残る（エスケープのみで欠落しない）
    assert "偽の案内" in text
    assert "bad" in text
    # ロールは @everyone を除いてメンションで出る
    assert "<@&2>" in text
    assert "<@&1>" not in text
    assert embed.footer.text == "ユーザー ID: 1"


async def test_userinfo_handles_missing_joined_at_and_shows_punishment_summary(bot, db):
    cog: info_cog.Info = bot.get_cog("Info")
    target = _member(joined_at=None)
    ctx = _ctx()

    await cog.userinfo.callback(cog, ctx, target)

    embed = ctx.reply.await_args.kwargs["embed"]
    values = {field.name: field.value for field in embed.fields}
    assert values["サーバー参加"] == "不明"
    assert values["処罰履歴"].startswith("合計 0 件")
    assert values["最終処罰"] == "なし"


async def test_userinfo_lists_at_most_thirty_roles(bot, db):
    cog: info_cog.Info = bot.get_cog("Info")
    target = _member()
    target.roles = [_role(1, "@everyone", default=True)] + [_role(1000 + index, f"role{index}") for index in range(40)]
    ctx = _ctx()

    await cog.userinfo.callback(cog, ctx, target)

    embed = ctx.reply.await_args.kwargs["embed"]
    role_field = next(field for field in embed.fields if field.name.startswith("ロール（"))
    assert role_field.name == "ロール（40）"
    assert role_field.value.count("<@&") == 30


# --------------------------------------------------------------------------- #
# /serverinfo
# --------------------------------------------------------------------------- #
async def test_serverinfo_escapes_description_and_counts_members(bot, db):
    cog: info_cog.Info = bot.get_cog("Info")
    guild = _guild(name="@here のサーバー", description="**太字** の説明")
    ctx = _ctx(guild=guild)

    await cog.serverinfo.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    text = _text(embed)
    assert "@here" not in text
    assert "**太字**" not in text
    values = {field.name: field.value for field in embed.fields}
    assert values["メンバー"] == "合計 2 人（人間 1 / Bot 1）"
    assert values["チャンネル"] == "テキスト 2 / ボイス 1 / カテゴリ 0"


async def test_serverinfo_without_description_uses_default_text(bot, db):
    cog: info_cog.Info = bot.get_cog("Info")
    ctx = _ctx(guild=_guild(description=None))

    await cog.serverinfo.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.description == "説明は設定されていません。"


# --------------------------------------------------------------------------- #
# /avatar・/ping
# --------------------------------------------------------------------------- #
async def test_avatar_shows_image_and_link(bot, db):
    cog: info_cog.Info = bot.get_cog("Info")
    ctx = _ctx()

    await cog.avatar.callback(cog, ctx, _member(display_name="**名前**"))

    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.image.url == "https://example.com/avatar.png"
    assert "**名前**" not in (embed.title or "")
    assert embed.fields[0].value.startswith("[元の画像を開く]")


async def test_ping_reports_unmeasured_latency_without_crashing(bot, db, monkeypatch):
    cog: info_cog.Info = bot.get_cog("Info")
    # `Client.latency` は読み取り専用なので、未計測（NaN）の状態をクラス側で作る
    monkeypatch.setattr(type(bot), "latency", property(lambda _self: float("nan")))
    ctx = _ctx()

    await cog.ping.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    values = {field.name: field.value for field in embed.fields}
    assert values["Gateway レイテンシ"] == "計測中"
    assert "ms" in values["DB 応答"]


# --------------------------------------------------------------------------- #
# AFK
# --------------------------------------------------------------------------- #
async def test_afk_escapes_reason_and_limits_length(bot, db):
    cog: afk_cog.Afk = bot.get_cog("Afk")
    ctx = _ctx()

    await cog.afk.callback(cog, ctx, reason="@everyone **集合**")

    embed = ctx.reply.await_args.kwargs["embed"]
    text = _text(embed)
    assert "@everyone" not in text
    assert "**集合**" not in text
    state = await afk_service.get_afk(db, GUILD, 1)
    assert state is not None and state.reason == "@everyone **集合**"

    ctx.reply.reset_mock()
    await cog.afk.callback(cog, ctx, reason="あ" * 5_000)
    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.color == discord.Color.red()
    assert "文字以内" in _text(embed)


async def test_afk_clear_on_message_reports_the_previous_reason(bot, db):
    cog: afk_cog.Afk = bot.get_cog("Afk")
    await afk_service.set_afk(db, GUILD, 1, "ごはん @everyone")
    channel = MagicMock()
    channel.send = AsyncMock()
    message = MagicMock()
    message.author = _member()
    message.guild = SimpleNamespace(id=GUILD)
    message.channel = channel
    message.content = "ただいま"
    message.mentions = []
    message.reply = AsyncMock()

    await cog.on_message(message)

    assert channel.send.await_args is not None
    kwargs = channel.send.await_args.kwargs
    embed = kwargs["embed"]
    assert "おかえりなさい" in _text(embed)
    assert "@everyone" not in _text(embed)
    # 本文のメンション（`<@id>`）は許可しない（Embed は ping しないが、許可は最小にする）
    assert kwargs["allowed_mentions"].users is False
    assert await afk_service.get_afk(db, GUILD, 1) is None


async def test_afk_mention_reply_only_mentions_the_afk_member(bot, db):
    cog: afk_cog.Afk = bot.get_cog("Afk")
    await afk_service.set_afk(db, GUILD, 3, "部活")
    author = _member(member_id=1, name="話しかけた人")
    afk_member = _member(member_id=3, name="離席中の人")
    message = MagicMock()
    message.author = author
    message.guild = SimpleNamespace(id=GUILD)
    message.channel = MagicMock()
    message.content = "<@3> これ見て"
    message.mentions = [afk_member]
    message.reply = AsyncMock()

    await cog.on_message(message)

    kwargs = message.reply.await_args.kwargs
    assert "離席中です" in _text(kwargs["embed"])
    allowed = kwargs["allowed_mentions"]
    assert allowed.everyone is False and allowed.users is False and allowed.roles is False
    # メンション回数が記録される
    state = await afk_service.get_afk(db, GUILD, 3)
    assert state is not None and state.mention_count == 1
