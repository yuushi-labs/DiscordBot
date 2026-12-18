"""認証パネル（`cogs/verify.py`）のコマンド・検証・エラー経路のテスト。

カバレッジ ratchet 第 4 弾。既存の `test_verify.py` が扱っていない
「失敗したときの振る舞いが変わる分岐」を固定する。

- `/verify setup` / `status` / `publish` / `delete` の入力検証・保存失敗・投稿失敗
- `setup_problem` の危険ロール・予約ロール・同じロール・隔離ロール・モード/文字数・重なり
- `setup_warnings` / `status_embed` の注意表示（非公開チャンネル・Bot のロール位置・削除済み）
- `publish_panel` の既存メッセージ取得/更新/移動と、保存失敗時のメッセージ回収
- `remove_panel` の削除失敗・チャンネル消失
- Web 用の操作（`web_publish` / `web_delete` / `web_actor` / 可視性確認）の失敗経路

Discord のオブジェクトは API を呼ばない偽物で置き換え、DB は実物を使う。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import verify as cog_module
from cogs.verify import GRANT_ERROR, Verify
from services import guild_settings
from services import verify as verify_service

GUILD = 800
MEMBER_ROLE = 500000000000000001
UNVERIFIED_ROLE = 500000000000000002
DANGEROUS_ROLE = 500000000000000003
ABOVE_BOT_ROLE = 500000000000000004
QUARANTINE_ROLE = 500000000000000005
ADMIN_ROLE = 500000000000000006
CHANNEL_ID = 555
OTHER_CHANNEL_ID = 556


# --------------------------------------------------------------------------- #
# 偽の Discord オブジェクト
# --------------------------------------------------------------------------- #
class FakeRole:
    """`role_assign_problem` などが必要とする属性だけを持つロール。"""

    def __init__(
        self,
        role_id: int,
        name: str,
        *,
        position: int = 1,
        permissions: discord.Permissions | None = None,
        managed: bool = False,
        default: bool = False,
    ) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.permissions = permissions or discord.Permissions.none()
        self.managed = managed
        self._default = default
        self.mention = f"<@&{role_id}>"

    def is_default(self) -> bool:
        return self._default

    def __lt__(self, other: FakeRole) -> bool:
        return self.position < other.position


class FakeMember(discord.Member):
    """`isinstance(user, discord.Member)` を通しつつ、API を呼ばずに付け外しを記録する偽メンバー。"""

    __slots__ = ("added", "removed", "guild_permissions_override")

    def __init__(
        self, guild: FakeGuild, *, member_id: int = 7, bot: bool = False, roles: list[FakeRole] | None = None
    ) -> None:
        self._user = SimpleNamespace(
            id=member_id,
            name="テスター",
            discriminator="0001",
            global_name=None,
            bot=bot,
            avatar=None,
            banner=None,
            accent_color=None,
        )
        self._roles = [role.id for role in (roles or [])]
        self.guild = guild
        self.nick = None
        self._state = None
        self.added: list[FakeRole] = []
        self.removed: list[FakeRole] = []
        self.guild_permissions_override = discord.Permissions(administrator=False, manage_roles=True)

    @property
    def bot(self) -> bool:  # type: ignore[override]
        return bool(self._user.bot)

    @property
    def guild_permissions(self) -> discord.Permissions:  # type: ignore[override]
        return self.guild_permissions_override

    def __str__(self) -> str:
        return f"テスター#{self._user.id}"

    async def add_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        for role in roles:
            self.added.append(role)
            if role.id not in self._roles:
                self._roles.append(role.id)

    async def remove_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        for role in roles:
            self.removed.append(role)
            self._roles = [held for held in self._roles if held != role.id]


class FakeGuild:
    def __init__(self, roles: list[FakeRole], *, bot_top: int = 50, members: list[FakeMember] | None = None) -> None:
        self.id = GUILD
        self.name = "テストサーバー"
        self.owner_id = 7
        self.roles = roles
        self.channels: list = []
        self._roles = {role.id: role for role in roles}
        self._members = {member.id: member for member in (members or [])}
        self.remote_roles: dict[int, list[FakeRole]] = {}
        self._channels: dict[int, object] = {}
        self.unavailable = False
        self.default_role = next(
            (role for role in roles if role.is_default()), FakeRole(GUILD, "@everyone", default=True)
        )
        self.me = MagicMock(spec=discord.Member)
        self.me.id = 999
        self.me.top_role = SimpleNamespace(position=bot_top, name="Moriq")
        self.me.guild_permissions = discord.Permissions(manage_roles=True, manage_messages=True, send_messages=True)

    def get_role(self, role_id: int) -> FakeRole | None:
        if role_id is None:
            return None
        return self._roles.get(int(role_id))

    def get_member(self, member_id: int) -> FakeMember | None:
        if member_id is None:
            return None
        return self._members.get(int(member_id))

    def get_channel(self, channel_id: int):
        if channel_id is None:
            return None
        return self._channels.get(int(channel_id))

    def add_channel(self, channel) -> None:
        channel.guild = self
        self.channels.append(channel)
        self._channels[channel.id] = channel

    async def fetch_member(self, member_id: int) -> FakeMember:
        if int(member_id) in self.remote_roles:
            return FakeMember(self, member_id=int(member_id), roles=self.remote_roles[int(member_id)])
        member = self._members.get(int(member_id))
        if member is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown member")
        return member


class FakeMessage:
    def __init__(self, message_id: int) -> None:
        self.id = message_id
        self.edits = 0
        self.deleted = False
        self.delete_calls = 0
        self.edit_error: Exception | None = None
        self.delete_error: Exception | None = None

    async def edit(self, **_kwargs) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        self.edits += 1

    async def delete(self) -> None:
        self.delete_calls += 1
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


class FakeTextChannel(discord.TextChannel):
    """`discord.TextChannel` を継承した偽チャンネル（送信・取得・編集を数える）。"""

    __slots__ = ("_test_overwrites", "sent", "messages", "send_error", "fetch_error")

    def __init__(self, channel_id: int = CHANNEL_ID, name: str = "verify") -> None:
        self.id = channel_id
        self.name = name
        self.guild = None
        self.category_id = None
        self.position = 0
        self.nsfw = False
        self.slowmode_delay = None
        self.topic = None
        self._overwrites = []
        self._test_overwrites: dict[object, discord.PermissionOverwrite] = {}
        self.sent = 0
        self.messages: dict[int, FakeMessage] = {}
        self.send_error: Exception | None = None
        self.fetch_error: Exception | None = None

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.text

    @property
    def overwrites(self) -> dict[object, discord.PermissionOverwrite]:  # type: ignore[override]
        return self._test_overwrites

    def permissions_for(self, _member) -> discord.Permissions:
        return discord.Permissions(view_channel=True, send_messages=True, manage_messages=True, embed_links=True)

    def overwrites_for(self, target) -> discord.PermissionOverwrite:
        return self._test_overwrites.get(target, discord.PermissionOverwrite())

    async def send(self, **_kwargs) -> FakeMessage:
        if self.send_error is not None:
            raise self.send_error
        self.sent += 1
        message = FakeMessage(1000 + self.sent)
        self.messages[message.id] = message
        return message

    async def fetch_message(self, message_id: int) -> FakeMessage:
        if self.fetch_error is not None:
            raise self.fetch_error
        message = self.messages.get(int(message_id))
        if message is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown message")
        return message


class PermTextChannel(FakeTextChannel):
    """メンバーごとに権限を変えられるチャンネル。"""

    __slots__ = ("hidden_for", "denied_send_for")

    def __init__(self, channel_id: int = CHANNEL_ID, name: str = "verify") -> None:
        super().__init__(channel_id, name)
        self.hidden_for: set[int] = set()
        self.denied_send_for: set[int] = set()

    def permissions_for(self, member) -> discord.Permissions:
        member_id = getattr(member, "id", None)
        if member_id in self.hidden_for:
            return discord.Permissions(view_channel=False)
        return discord.Permissions(
            view_channel=True,
            send_messages=member_id not in self.denied_send_for,
            manage_messages=True,
            embed_links=True,
        )


class _Ctx:
    def __init__(self, guild, author, *, channel=None) -> None:
        self.guild = guild
        self.author = author
        self.channel = channel
        self.replies: list[discord.Embed] = []
        self.sent: list[discord.Embed] = []
        self.interaction = None

    async def reply(self, content=None, *, embed=None, **kwargs) -> None:
        self.replies.append(embed)

    async def send(self, content=None, *, embed=None, **kwargs) -> None:
        self.sent.append(embed)


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _forbidden() -> discord.Forbidden:
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")


def _http_error() -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")


def build_guild(**kwargs) -> FakeGuild:
    roles = [
        FakeRole(GUILD, "@everyone", position=0, default=True),
        FakeRole(MEMBER_ROLE, "認証済み", position=10),
        FakeRole(UNVERIFIED_ROLE, "未認証", position=5),
        FakeRole(DANGEROUS_ROLE, "管理者", position=30, permissions=discord.Permissions(administrator=True)),
        FakeRole(ABOVE_BOT_ROLE, "Botより上", position=60),
        FakeRole(QUARANTINE_ROLE, "隔離", position=4),
        FakeRole(ADMIN_ROLE, "管理者ロール", position=20),
    ]
    return FakeGuild(roles, **kwargs)


def _verify_cog(bot) -> Verify:
    cog = bot.get_cog("Verify")
    assert cog is not None
    return cog


async def _save_settings(
    bot,
    guild,
    *,
    mode: str = "button",
    verified: int | None = MEMBER_ROLE,
    unverified: int | None = None,
    channel_id: int | None = CHANNEL_ID,
    enabled: bool = True,
) -> verify_service.VerifySettings:
    return await verify_service.save_settings(
        bot.db,
        guild.id,
        mode=mode,
        verified_role_id=verified,
        unverified_role_id=unverified,
        channel_id=channel_id,
        enabled=enabled,
        updated_by=7,
    )


async def _force_settings_row(bot, **columns) -> None:
    assignments = ", ".join(f"{key} = ?" for key in columns)
    values = [json.dumps(value) if isinstance(value, list) else value for value in columns.values()]
    await bot.db.write(f"UPDATE guild_settings SET {assignments} WHERE guild_id = ?", (*values, GUILD))


# --------------------------------------------------------------------------- #
# /verify setup
# --------------------------------------------------------------------------- #
async def test_setup_command_rejects_invalid_inputs_and_save_failures(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    author = FakeMember(guild, member_id=7)
    guild._members[author.id] = author

    # テキストチャンネル以外を指定
    voice_ctx = _Ctx(guild, author, channel=channel)
    await cog.setup.callback(cog, voice_ctx, verified_role=FakeRole(MEMBER_ROLE, "x"), channel=SimpleNamespace())
    assert "テキストチャンネル" in _text(voice_ctx.replies[-1])

    # 認証済みロール未指定
    ctx_none = _Ctx(guild, author, channel=channel)
    await cog.setup.callback(cog, ctx_none)
    assert "認証済みロールを指定してください" in _text(ctx_none.replies[-1])

    # setup_problem が理由を返す
    role = guild.get_role(MEMBER_ROLE)
    monkeypatch.setattr(cog, "setup_problem", AsyncMock(return_value="危険なロールです"))
    ctx_problem = _Ctx(guild, author, channel=channel)
    await cog.setup.callback(cog, ctx_problem, verified_role=role)
    assert "危険なロールです" in _text(ctx_problem.replies[-1])
    assert await verify_service.get_settings(bot.db, guild.id) is not None
    assert (await verify_service.get_settings(bot.db, guild.id)).configured is False

    # 保存時の ValueError
    monkeypatch.setattr(cog, "setup_problem", AsyncMock(return_value=None))

    async def broken_save(*_args, **_kwargs):
        raise ValueError("保存できません")

    monkeypatch.setattr(verify_service, "save_settings", broken_save)
    ctx_save = _Ctx(guild, author, channel=channel)
    await cog.setup.callback(cog, ctx_save, verified_role=role)
    assert "保存できません" in _text(ctx_save.replies[-1])


async def test_setup_command_publishes_and_reports_warnings(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = PermTextChannel()
    guild.add_channel(channel)
    author = FakeMember(guild, member_id=7)
    guild._members[author.id] = author

    # publish_panel が失敗したら理由をそのまま返して終了
    monkeypatch.setattr(cog, "publish_panel", AsyncMock(return_value="投稿に失敗しました"))
    ctx_problem = _Ctx(guild, author, channel=channel)
    await cog.setup.callback(cog, ctx_problem, verified_role=guild.get_role(MEMBER_ROLE))
    assert "投稿に失敗しました" in _text(ctx_problem.replies[-1])

    monkeypatch.setattr(cog, "publish_panel", Verify.publish_panel.__get__(cog))
    ctx_ok = _Ctx(guild, author, channel=channel)
    await cog.setup.callback(
        cog,
        ctx_ok,
        verified_role=guild.get_role(MEMBER_ROLE),
        unverified_role=guild.get_role(UNVERIFIED_ROLE),
        channel=channel,
        mode="math",
        title="タイトル",
        description="説明",
    )
    text = _text(ctx_ok.replies[-1])
    assert "認証パネルを設置しました" in text
    saved = await verify_service.get_settings(bot.db, guild.id)
    assert saved.configured is True and saved.posted is True
    assert saved.mode == "math" and saved.unverified_role_id == UNVERIFIED_ROLE
    assert saved.title == "タイトル" and saved.description == "説明"
    assert channel.sent == 1

    # ボタン方式 + 非公開チャンネルの注意 + Bot のロールが下にある注意
    private_role = discord.Role(
        guild=MagicMock(),
        state=MagicMock(),
        data={
            "id": MEMBER_ROLE,
            "name": "認証済み",
            "color": 0,
            "hoist": False,
            "position": 10,
            "permissions": "0",
            "managed": False,
            "mentionable": False,
        },
    )
    for index in range(6):
        private_channel = FakeTextChannel(700 + index, f"private-{index}")
        private_channel._test_overwrites = {
            private_role: discord.PermissionOverwrite(view_channel=True),
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
        }
        guild.add_channel(private_channel)
    guild._roles[MEMBER_ROLE] = private_role

    # 設置成功時の返信にも警告（ボタン方式の簡易ゲート・非公開チャンネルの閲覧）が載る
    ctx_warn = _Ctx(guild, author, channel=channel)
    await cog.setup.callback(cog, ctx_warn, verified_role=private_role, channel=channel, mode="button")
    warn_text = _text(ctx_warn.replies[-1])
    assert "認証パネルを設置しました" in warn_text
    assert "⚠️ 注意" in warn_text
    assert "簡易的なゲート" in warn_text
    assert "非公開チャンネル" in warn_text and "他1件" in warn_text
    assert channel.sent == 1
    assert next(iter(channel.messages.values())).edits == 1

    # Bot のロールが下にある注意は setup_warnings で確認する
    guild.me.top_role = SimpleNamespace(position=10, name="Moriq")
    warnings = await cog.setup_warnings(
        guild, verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, mode="button")
    )
    text = "\n".join(warnings)
    assert "簡易" in text
    assert "他1件" in text
    assert "Bot のロール" in text


async def test_setup_warnings_returns_missing_role_warning(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=9999)
    assert await cog.setup_warnings(guild, settings) == ["認証済みロールが見つかりません。設定し直してください。"]
    assert await cog.setup_warnings(guild, verify_service.VerifySettings(guild_id=GUILD)) == [
        "認証済みロールが見つかりません。設定し直してください。"
    ]


async def test_setup_problem_reports_every_invalid_condition(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = PermTextChannel()
    guild.add_channel(channel)
    author = FakeMember(guild, member_id=7)
    guild._members[author.id] = author
    role = guild.get_role(MEMBER_ROLE)
    unverified = guild.get_role(UNVERIFIED_ROLE)

    # Bot のメンバー情報が無い
    original_me = guild.me
    guild.me = None
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "Bot のメンバー情報" in (problem or "")
    guild.me = original_me

    # 実行者も Bot もチャンネルを見えない
    channel.hidden_for.add(author.id)
    channel.denied_send_for.add(guild.me.id)
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "見る権限がありません" in (problem or "")
    assert "Bot がこのチャンネルに投稿できません" in (problem or "")
    channel.hidden_for.clear()
    channel.denied_send_for.clear()

    # 危険な権限のロール
    problem = await cog.setup_problem(
        guild,
        verified_role=guild.get_role(DANGEROUS_ROLE),
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "危険な権限" in (problem or "")

    # Bot より上のロール
    problem = await cog.setup_problem(
        guild,
        verified_role=guild.get_role(ABOVE_BOT_ROLE),
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "Bot のロール" in (problem or "")

    # 未認証ロールに同じロール / 隔離ロール / 危険ロール
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=role,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "同じロールは指定できません" in (problem or "")

    await guild_settings.update_settings(bot.db, GUILD)
    await _force_settings_row(bot, quarantine_role_id=UNVERIFIED_ROLE)
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=unverified,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "隔離ロールは指定できません" in (problem or "")
    await _force_settings_row(bot, quarantine_role_id=None, admin_role_ids=[UNVERIFIED_ROLE])
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=unverified,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "未認証ロール" in (problem or "") and "管理者/Mod" in (problem or "")
    await _force_settings_row(bot, admin_role_ids=[])

    # 認証済みロールが予約ロール
    await _force_settings_row(bot, admin_role_ids=[MEMBER_ROLE])
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "認証済みロール" in (problem or "") and "管理者/Mod" in (problem or "")
    await _force_settings_row(bot, admin_role_ids=[])

    # 未認証ロールが危険な権限を持つ
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=guild.get_role(DANGEROUS_ROLE),
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=author,
    )
    assert "未認証ロール" in (problem or "") and "危険な権限" in (problem or "")

    # モード・タイトル・説明文の検証（最初に引っかかった 1 件だけを返す）
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=None,
        channel=channel,
        mode="unknown",
        title=None,
        description=None,
        actor=author,
    )
    assert "認証方式" in (problem or "")
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=None,
        channel=channel,
        mode="button",
        title="あ" * 300,
        description=None,
        actor=author,
    )
    assert "タイトル" in (problem or "")
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description="い" * 3000,
        actor=author,
    )
    assert "説明文" in (problem or "")

    # ロールの重なり（入れ替えは保存後の組み合わせで判定）
    async def fake_conflict(*_args, **_kwargs):
        return "ロールが重なっています"

    monkeypatch.setattr(cog_module.role_conflicts, "verify_pair_conflict_problem", fake_conflict)
    problem = await cog.setup_problem(
        guild,
        verified_role=role,
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=None,
    )
    assert problem == "ロールが重なっています"

    # 問題が無ければ None
    monkeypatch.setattr(cog_module.role_conflicts, "verify_pair_conflict_problem", AsyncMock(return_value=None))
    assert (
        await cog.setup_problem(
            guild,
            verified_role=role,
            unverified_role=None,
            channel=channel,
            mode="button",
            title=None,
            description=None,
            actor=author,
        )
        is None
    )


# --------------------------------------------------------------------------- #
# /verify status
# --------------------------------------------------------------------------- #
async def test_status_embed_handles_unconfigured_disabled_and_missing_channel(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)

    unconfigured = await cog.status_embed(guild, verify_service.VerifySettings(guild_id=GUILD))
    assert "まだ認証パネルが設置されていません" in _text(unconfigured)

    settings = verify_service.VerifySettings(
        guild_id=GUILD,
        enabled=False,
        verified_role_id=MEMBER_ROLE,
        unverified_role_id=UNVERIFIED_ROLE,
        channel_id=9999,
        message_id=123,
        posted_channel_id=9998,
        mode="button",
    )
    embed = await cog.status_embed(guild, settings, viewer=FakeMember(guild))
    text = _text(embed)
    assert "一時停止中" in text
    assert "未設定・削除済み" in text
    assert "チャンネルが見つかりません" in text
    assert "指定なし" not in text

    # 未認証ロールが削除済みなら「指定なし」、未投稿の案内
    settings.unverified_role_id = 9997
    settings.message_id = None
    settings.posted_channel_id = None
    settings.channel_id = CHANNEL_ID
    embed2 = await cog.status_embed(guild, settings)
    text2 = _text(embed2)
    assert "指定なし" in text2
    assert "未投稿です" in text2


async def test_status_embed_reports_problems_and_private_channel_count(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = PermTextChannel()
    guild.add_channel(channel)
    author = FakeMember(guild, member_id=7)
    guild._members[author.id] = author

    # 削除済みロール・投稿できないチャンネル
    settings = verify_service.VerifySettings(
        guild_id=GUILD,
        enabled=True,
        verified_role_id=9999,
        channel_id=CHANNEL_ID,
        message_id=1,
        posted_channel_id=CHANNEL_ID,
    )
    channel.denied_send_for.add(guild.me.id)
    embed = await cog.status_embed(guild, settings)
    text = _text(embed)
    assert "認証済みロールが削除されています" in text
    assert "Bot が投稿先のチャンネルに投稿できません" in text

    # 未認証ロールが予約ロール・認証済みロールが危険・非公開チャンネル閲覧あり
    await guild_settings.update_settings(bot.db, GUILD)
    await _force_settings_row(bot, quarantine_role_id=UNVERIFIED_ROLE)
    role = discord.Role(
        guild=MagicMock(),
        state=MagicMock(),
        data={
            "id": MEMBER_ROLE,
            "name": "認証済み",
            "color": 0,
            "hoist": False,
            "position": 10,
            "permissions": "0",
            "managed": False,
            "mentionable": False,
        },
    )
    private = FakeTextChannel(777, "staff")
    private._test_overwrites = {role: discord.PermissionOverwrite(view_channel=True)}
    guild.add_channel(private)
    guild._roles[MEMBER_ROLE] = role
    channel.denied_send_for.clear()
    settings2 = verify_service.VerifySettings(
        guild_id=GUILD,
        enabled=True,
        verified_role_id=MEMBER_ROLE,
        unverified_role_id=UNVERIFIED_ROLE,
        channel_id=CHANNEL_ID,
        message_id=1,
        posted_channel_id=CHANNEL_ID,
    )
    embed2 = await cog.status_embed(guild, settings2)
    text2 = _text(embed2)
    assert "未認証ロール: 認証時に外しません" in text2
    assert "非公開のチャンネル 1 件" in text2

    # 認証済みロールが危険な権限になった場合
    guild._roles[MEMBER_ROLE] = FakeRole(
        MEMBER_ROLE, "危険", position=10, permissions=discord.Permissions(administrator=True)
    )
    embed3 = await cog.status_embed(guild, settings2)
    assert "危険な権限" in _text(embed3)

    # 有効時は「有効」
    assert "有効" in _text(embed3).splitlines()[1]


async def test_status_command_replies_with_embed(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    author = FakeMember(guild, member_id=7)
    ctx = _Ctx(guild, author, channel=channel)
    await cog.status.callback(cog, ctx)
    assert "まだ認証パネルが設置されていません" in _text(ctx.replies[-1])


# --------------------------------------------------------------------------- #
# /verify publish
# --------------------------------------------------------------------------- #
async def test_publish_command_reports_unconfigured_and_bad_channel(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    author = FakeMember(guild, member_id=7)
    ctx = _Ctx(guild, author, channel=channel)
    await cog.publish.callback(cog, ctx)
    assert "先に `/verify setup`" in _text(ctx.replies[-1])

    await _save_settings(bot, guild)
    bad_ctx = _Ctx(guild, author, channel=channel)
    await cog.publish.callback(cog, bad_ctx, channel=SimpleNamespace())
    assert "テキストチャンネルを指定してください" in _text(bad_ctx.replies[-1])


async def test_publish_command_uses_saved_channel_and_reports_problem(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    saved_channel = FakeTextChannel(CHANNEL_ID, "saved")
    exec_channel = FakeTextChannel(OTHER_CHANNEL_ID, "exec")
    guild.add_channel(saved_channel)
    guild.add_channel(exec_channel)
    author = FakeMember(guild, member_id=7)
    await _save_settings(bot, guild, channel_id=CHANNEL_ID)

    # publish_panel が失敗: 実行チャンネルではなく保存先チャンネルが渡る
    publish_mock = AsyncMock(return_value="投稿できません")
    monkeypatch.setattr(cog, "publish_panel", publish_mock)
    ctx = _Ctx(guild, author, channel=exec_channel)
    await cog.publish.callback(cog, ctx)
    assert "投稿できません" in _text(ctx.replies[-1])
    assert publish_mock.await_args.args == (guild, saved_channel)
    assert publish_mock.await_args.kwargs == {"actor": author}

    # 成功時は保存先だけに投稿し、メッセージ ID を表示する
    monkeypatch.setattr(cog, "publish_panel", Verify.publish_panel.__get__(cog))
    ctx_ok = _Ctx(guild, author, channel=exec_channel)
    await cog.publish.callback(cog, ctx_ok)
    text = _text(ctx_ok.replies[-1])
    assert "認証パネルを投稿しました" in text
    assert "メッセージ ID" in text
    assert saved_channel.sent == 1 and exec_channel.sent == 0
    posted = await verify_service.get_settings(bot.db, GUILD)
    assert posted.posted_channel_id == CHANNEL_ID

    # 保存先チャンネルが無い場合は実行チャンネルに投稿し、その ID を保存する
    guild._channels.pop(CHANNEL_ID)
    posted_id = saved_channel.messages.copy()
    posted_id.clear()
    ctx_fallback = _Ctx(guild, author, channel=exec_channel)
    await cog.publish.callback(cog, ctx_fallback)
    assert "認証パネルを投稿しました" in _text(ctx_fallback.replies[-1])
    assert exec_channel.sent == 1 and saved_channel.sent == 1
    fallback = await verify_service.get_settings(bot.db, GUILD)
    assert fallback.posted_channel_id == OTHER_CHANNEL_ID
    assert fallback.message_id == next(iter(exec_channel.messages))


# --------------------------------------------------------------------------- #
# publish_panel
# --------------------------------------------------------------------------- #
async def test_publish_panel_rejects_hidden_actor_and_hidden_old_channel(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = PermTextChannel()
    old_channel = PermTextChannel(OTHER_CHANNEL_ID, "old")
    guild.add_channel(channel)
    guild.add_channel(old_channel)
    author = FakeMember(guild, member_id=7)
    guild._members[author.id] = author
    await _save_settings(bot, guild, channel_id=OTHER_CHANNEL_ID)
    await verify_service.set_panel_message(bot.db, GUILD, message_id=321, posted_channel_id=OTHER_CHANNEL_ID)

    channel.hidden_for.add(author.id)
    problem = await cog.publish_panel(guild, channel, actor=author)
    assert "見えないチャンネルです" in (problem or "")
    channel.hidden_for.clear()

    # 移動元のチャンネルが実行者に見えない
    old_channel.hidden_for.add(author.id)
    problem = await cog.publish_panel(guild, channel, actor=author)
    assert "見えないチャンネルです" in (problem or "")
    old_channel.hidden_for.clear()


async def test_publish_panel_reports_missing_settings_and_bad_role(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)

    assert "設定されていません" in (await cog.publish_panel(guild, channel) or "")

    await _save_settings(bot, guild, verified=9999)
    assert "認証済みロールが見つかりません" in (await cog.publish_panel(guild, channel) or "")

    await _save_settings(bot, guild, verified=DANGEROUS_ROLE)
    assert "危険な権限" in (await cog.publish_panel(guild, channel) or "")


async def test_publish_panel_fetch_errors_and_send_errors(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    await _save_settings(bot, guild)
    await verify_service.set_panel_message(bot.db, GUILD, message_id=900, posted_channel_id=CHANNEL_ID)

    channel.fetch_error = _forbidden()
    assert "確認する権限が Bot にありません" in (await cog.publish_panel(guild, channel) or "")
    channel.fetch_error = _http_error()
    assert "一時的なエラー" in (await cog.publish_panel(guild, channel) or "")
    # NotFound は「無くなった」とみなして新規投稿し、位置を更新する
    channel.fetch_error = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "gone")
    assert await cog.publish_panel(guild, channel) is None
    channel.fetch_error = None
    assert channel.sent == 1
    new_message_id = next(iter(channel.messages))
    updated = await verify_service.get_settings(bot.db, GUILD)
    assert updated.message_id == new_message_id
    assert updated.posted_channel_id == CHANNEL_ID

    channel.send_error = _forbidden()
    channel.messages.clear()
    assert "投稿する権限がありません" in (await cog.publish_panel(guild, channel) or "")
    channel.send_error = _http_error()
    assert "Discord 側のエラー" in (await cog.publish_panel(guild, channel) or "")


async def test_publish_panel_edits_existing_message_in_same_channel(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    await _save_settings(bot, guild)
    await verify_service.set_panel_message(bot.db, GUILD, message_id=901, posted_channel_id=CHANNEL_ID)
    message = FakeMessage(901)
    channel.messages[901] = message

    assert await cog.publish_panel(guild, channel) is None
    assert message.edits == 1
    assert channel.sent == 0


async def test_publish_panel_rolls_back_when_saving_position_fails(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    await _save_settings(bot, guild)

    async def broken_set(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(verify_service, "set_panel_message", broken_set)
    assert "位置を保存できませんでした" in (await cog.publish_panel(guild, channel) or "")
    assert len(channel.messages) == 1
    message = next(iter(channel.messages.values()))
    assert message.deleted is True

    # 回収の削除すら失敗しても例外にしない
    message2: list[FakeMessage] = []

    class FailingDeleteChannel(FakeTextChannel):
        async def send(self, **_kwargs) -> FakeMessage:
            sent_message = await super().send(**_kwargs)
            sent_message.delete_error = _http_error()
            message2.append(sent_message)
            return sent_message

    failing_channel = FailingDeleteChannel()
    guild.add_channel(failing_channel)
    assert "位置を保存できませんでした" in (await cog.publish_panel(guild, failing_channel) or "")
    assert message2[0].delete_calls == 1
    assert message2[0].deleted is False


async def test_publish_panel_moves_panel_and_deletes_old_message(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    old_channel = FakeTextChannel(OTHER_CHANNEL_ID, "old")
    new_channel = FakeTextChannel(CHANNEL_ID, "new")
    guild.add_channel(old_channel)
    guild.add_channel(new_channel)
    await _save_settings(bot, guild)
    await verify_service.set_panel_message(bot.db, GUILD, message_id=902, posted_channel_id=OTHER_CHANNEL_ID)
    old_message = FakeMessage(902)
    old_channel.messages[902] = old_message

    assert await cog.publish_panel(guild, new_channel) is None
    assert old_message.deleted is True
    saved = await verify_service.get_settings(bot.db, GUILD)
    assert saved.posted_channel_id == CHANNEL_ID
    assert new_channel.sent == 1
    new_id = next(iter(new_channel.messages))
    assert saved.message_id == new_id

    # 移動前の削除が失敗しても新しいパネルは成功として扱い、新しい位置を残す
    await verify_service.set_panel_message(bot.db, GUILD, message_id=903, posted_channel_id=OTHER_CHANNEL_ID)
    old_message2 = FakeMessage(903)
    old_message2.delete_error = _http_error()
    old_channel.messages[903] = old_message2
    assert await cog.publish_panel(guild, new_channel) is None
    assert old_message2.delete_calls == 1
    assert old_message2.deleted is False
    saved2 = await verify_service.get_settings(bot.db, GUILD)
    assert saved2.posted_channel_id == CHANNEL_ID
    assert saved2.message_id != 903
    assert saved2.message_id in new_channel.messages


# --------------------------------------------------------------------------- #
# remove_panel / /verify delete
# --------------------------------------------------------------------------- #
async def test_remove_panel_handles_missing_channel_and_discord_errors(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    await _save_settings(bot, guild)
    await verify_service.set_panel_message(bot.db, GUILD, message_id=910, posted_channel_id=CHANNEL_ID)
    channel.messages[910] = FakeMessage(910)

    # Forbidden: 登録を残す
    failing = FakeTextChannel()
    failing.fetch_error = _forbidden()
    guild._channels[CHANNEL_ID] = failing
    ok, problem = await cog.remove_panel(guild)
    assert ok is False and "メッセージの管理" in (problem or "")
    kept = await verify_service.get_settings(bot.db, GUILD)
    assert kept.posted is True and kept.message_id == 910 and kept.posted_channel_id == CHANNEL_ID
    assert kept.enabled is True

    # HTTPException: 登録を残す
    failing.fetch_error = _http_error()
    ok, problem = await cog.remove_panel(guild)
    assert ok is False and "Discord 側のエラー" in (problem or "")
    kept = await verify_service.get_settings(bot.db, GUILD)
    assert kept.posted is True and kept.message_id == 910 and kept.posted_channel_id == CHANNEL_ID
    assert kept.enabled is True

    # チャンネルが見つからない: 登録は解除し理由を返す
    guild._channels.pop(CHANNEL_ID)
    ok, problem = await cog.remove_panel(guild)
    assert ok is True and "チャンネルが見つかりません" in (problem or "")
    cleared = await verify_service.get_settings(bot.db, GUILD)
    assert cleared.posted is False and cleared.message_id is None and cleared.posted_channel_id is None
    assert cleared.enabled is False

    # NotFound は削除できたものとして扱う
    guild._channels[CHANNEL_ID] = FakeTextChannel()
    await verify_service.set_panel_message(bot.db, GUILD, message_id=911, posted_channel_id=CHANNEL_ID)
    ok, problem = await cog.remove_panel(guild)
    assert (ok, problem) == (True, None)
    cleared = await verify_service.get_settings(bot.db, GUILD)
    assert cleared.posted is False and cleared.enabled is False

    # 正常削除
    await verify_service.set_panel_message(bot.db, GUILD, message_id=912, posted_channel_id=CHANNEL_ID)
    message = FakeMessage(912)
    guild._channels[CHANNEL_ID].messages[912] = message
    ok, problem = await cog.remove_panel(guild)
    assert ok is True and problem is None and message.deleted is True
    cleared = await verify_service.get_settings(bot.db, GUILD)
    assert cleared.posted is False and cleared.message_id is None and cleared.posted_channel_id is None
    assert cleared.enabled is False


async def test_delete_command_reports_unset_and_failures(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    author = FakeMember(guild, member_id=7)
    ctx = _Ctx(guild, author, channel=channel)
    await cog.delete.callback(cog, ctx)
    assert "認証パネルが設置されていません" in _text(ctx.replies[-1])

    await _save_settings(bot, guild)
    await verify_service.set_panel_message(bot.db, GUILD, message_id=913, posted_channel_id=CHANNEL_ID)
    message = FakeMessage(913)
    message.delete_error = _forbidden()
    channel.messages[913] = message

    # 取得したメッセージの削除が Forbidden → 登録は残る
    ctx_fail = _Ctx(guild, author, channel=channel)
    await cog.delete.callback(cog, ctx_fail)
    assert "削除できません" in _text(ctx_fail.replies[-1])
    assert message.delete_calls == 1
    kept = await verify_service.get_settings(bot.db, GUILD)
    assert kept.posted is True and kept.message_id == 913 and kept.posted_channel_id == CHANNEL_ID

    # 登録は解除できたがメッセージを消せなかった → 警告
    message.delete_error = None  # チャンネルを消した後にメッセージが消えている状況を作る
    guild._channels.pop(CHANNEL_ID)
    ctx_warn = _Ctx(guild, author, channel=channel)
    await cog.delete.callback(cog, ctx_warn)
    assert "登録は削除しましたが" in _text(ctx_warn.replies[-1])
    cleared = await verify_service.get_settings(bot.db, GUILD)
    assert cleared.posted is False and cleared.enabled is False

    # 正常削除
    guild._channels[CHANNEL_ID] = channel
    await verify_service.set_panel_message(bot.db, GUILD, message_id=914, posted_channel_id=CHANNEL_ID)
    good = FakeMessage(914)
    channel.messages[914] = good
    ctx_ok = _Ctx(guild, author, channel=channel)
    await cog.delete.callback(cog, ctx_ok)
    assert "認証パネルを削除しました" in _text(ctx_ok.replies[-1])
    assert good.deleted is True
    cleared = await verify_service.get_settings(bot.db, GUILD)
    assert cleared.posted is False and cleared.enabled is False


# --------------------------------------------------------------------------- #
# ボタン押下・計算問題の残りの分岐
# --------------------------------------------------------------------------- #
async def test_handle_panel_press_reports_unconfigured_panel(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    response = SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock())
    interaction = SimpleNamespace(
        guild=guild, user=member, message=None, response=response, followup=SimpleNamespace(send=AsyncMock())
    )

    await cog.handle_panel_press(interaction)
    assert "現在使われていません" in _text(response.send_message.await_args.kwargs["embed"])

    # 設定はあるが未投稿（別の応答モックで独立に確認）
    await _save_settings(bot, guild)
    response2 = SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock())
    interaction2 = SimpleNamespace(
        guild=guild, user=member, message=None, response=response2, followup=SimpleNamespace(send=AsyncMock())
    )
    await cog.handle_panel_press(interaction2)
    assert response2.send_message.await_count == 1
    assert "現在使われていません" in _text(response2.send_message.await_args.kwargs["embed"])


async def test_handle_panel_press_math_limit_and_button_flow(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    await _save_settings(bot, guild, mode="math")
    await verify_service.set_panel_message(bot.db, GUILD, message_id=999, posted_channel_id=CHANNEL_ID)

    response = SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock())
    interaction = SimpleNamespace(
        guild=guild, user=member, message=None, response=response, followup=SimpleNamespace(send=AsyncMock())
    )

    # 挑戦上限に達している（start_challenge が None を返す）
    original_start = verify_service.start_challenge

    async def limited(*_args, **_kwargs):
        return None, 125

    verify_service.start_challenge = limited
    try:
        await cog.handle_panel_press(interaction)
    finally:
        verify_service.start_challenge = original_start
    text = _text(response.send_message.await_args.kwargs["embed"])
    assert "少し待ってください" in text and "2 分" in text

    # ボタン方式: defer して grant 結果を followup で返す
    await _save_settings(bot, guild, mode="button")
    await verify_service.set_panel_message(bot.db, GUILD, message_id=999, posted_channel_id=CHANNEL_ID)
    response2 = SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock())
    followup = SimpleNamespace(send=AsyncMock())
    interaction2 = SimpleNamespace(guild=guild, user=member, message=None, response=response2, followup=followup)
    await cog.handle_panel_press(interaction2)
    response2.defer.assert_awaited_once()
    followup.send.assert_awaited_once()


async def test_handle_math_submit_outside_guild_returns_error(bot):
    cog = _verify_cog(bot)
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), is_done=lambda: False)
    interaction = SimpleNamespace(guild=None, user=SimpleNamespace(id=1), response=response)
    await cog.handle_math_submit(interaction, "12")
    assert "サーバー内でのみ行えます" in _text(response.send_message.await_args.kwargs["embed"])


async def test_deny_and_record_handle_followup_and_failures(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    done_response = SimpleNamespace(send_message=AsyncMock(), is_done=lambda: True)
    followup = SimpleNamespace(send=AsyncMock())
    interaction = SimpleNamespace(guild=guild, user=member, response=done_response, followup=followup)
    await cog.deny(interaction, guild, "だめ", reason="disabled")
    followup.send.assert_awaited_once()

    # _record: 設定が読めなくても例外を外に出さない
    async def broken_get(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(cog_module.audit_service, "get_config", broken_get)
    await cog.record_denied(guild, member, None, reason="disabled", detail="詳細")
    await cog.record_verified(guild, member, verify_service.VerifySettings(guild_id=GUILD))


async def test_remove_unverified_edge_cases(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    settings = verify_service.VerifySettings(guild_id=GUILD, unverified_role_id=9999)
    row = await guild_settings.get_settings(bot.db, GUILD)
    # ロールが存在しない / 持っていない
    assert await cog._remove_unverified(guild, member, settings, row) is None

    settings.unverified_role_id = UNVERIFIED_ROLE
    assert await cog._remove_unverified(guild, member, settings, row) is None

    unverified = guild.get_role(UNVERIFIED_ROLE)

    class HttpFailMember(FakeMember):
        async def remove_roles(self, *roles, reason: str | None = None) -> None:
            raise _http_error()

    has_role_member = HttpFailMember(guild, member_id=21, roles=[unverified])
    reason = await cog._remove_unverified(guild, has_role_member, settings, row)
    assert "Discord 側のエラー" in (reason or "")

    # 危険な状態になったロールは外さない
    guild._roles[UNVERIFIED_ROLE] = FakeRole(
        UNVERIFIED_ROLE, "未認証", position=5, permissions=discord.Permissions(administrator=True)
    )
    reason = await cog._remove_unverified(guild, has_role_member, settings, row)
    assert "危険な権限" in (reason or "")
    assert unverified is not None


async def test_grant_partial_result_and_generic_embed(bot):
    cog = _verify_cog(bot)
    embed = cog.grant_embed(cog_module.GrantResult(GRANT_ERROR, None))
    assert "認証できませんでした" in _text(embed)
    partial = cog.grant_embed(cog_module.GrantResult("partial", "外せません"))
    assert "外せません" in _text(partial)


# --------------------------------------------------------------------------- #
# Web 用
# --------------------------------------------------------------------------- #
async def test_web_publish_reports_each_failure(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)

    assert (await cog.web_publish(999))["reason"] == "Bot がこのサーバーに参加していません。"
    assert "未設定" in (await cog.web_publish(GUILD))["reason"]

    await _save_settings(bot, guild, channel_id=9999)
    assert "見つかりません" in (await cog.web_publish(GUILD))["reason"]

    await _save_settings(bot, guild, channel_id=CHANNEL_ID)
    actor = FakeMember(guild, member_id=8)
    guild._members[actor.id] = actor
    # channel は FakeTextChannel で permissions_for は常に view=True なので、非公開確認は別チャンネルで
    hidden_channel = PermTextChannel()
    hidden_channel.hidden_for.add(actor.id)
    guild.add_channel(hidden_channel)
    guild._channels[CHANNEL_ID] = hidden_channel
    result = await cog.web_publish(GUILD, actor_id=actor.id)
    assert "非公開です" in result["reason"]

    # publish_panel の失敗理由を返す
    guild._channels[CHANNEL_ID] = channel
    monkeypatch.setattr(cog, "publish_panel", AsyncMock(return_value="投稿失敗"))
    result = await cog.web_publish(GUILD, actor_id=actor.id)
    assert result == {"ok": False, "reason": "投稿失敗"}

    # 成功時: 初回は新規作成、再投稿は既存パネルの更新で created=False・ID 同じ・送信増えず
    monkeypatch.setattr(cog, "publish_panel", Verify.publish_panel.__get__(cog))
    result = await cog.web_publish(GUILD, actor_id=actor.id, actor_name="管理者")
    assert result["ok"] is True and result["created"] is True
    assert channel.sent == 1
    first_message_id = next(iter(channel.messages))
    assert result["message_id"] == first_message_id
    assert result["channel_id"] == CHANNEL_ID
    first_message = channel.messages[first_message_id]
    assert first_message.edits == 0

    result2 = await cog.web_publish(GUILD, actor_id=None)
    assert result2["ok"] is True and result2["created"] is False
    assert result2["message_id"] == first_message_id
    assert channel.sent == 1
    assert first_message.edits == 1


async def test_web_delete_reports_each_failure_and_success(bot, monkeypatch):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.add_channel(channel)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)

    assert (await cog.web_delete(999))["reason"] == "Bot がこのサーバーに参加していません。"
    assert "設置されていません" in (await cog.web_delete(GUILD))["reason"]

    await _save_settings(bot, guild)
    await verify_service.set_panel_message(bot.db, GUILD, message_id=930, posted_channel_id=CHANNEL_ID)
    channel.messages[930] = FakeMessage(930)
    actor = FakeMember(guild, member_id=8)
    guild._members[actor.id] = actor
    hidden_channel = PermTextChannel()
    hidden_channel.hidden_for.add(actor.id)
    guild.add_channel(hidden_channel)
    guild._channels[CHANNEL_ID] = hidden_channel
    assert "非公開です" in (await cog.web_delete(GUILD, actor_id=actor.id))["reason"]

    # remove_panel が失敗したときは理由を返す
    guild._channels[CHANNEL_ID] = channel
    monkeypatch.setattr(cog, "remove_panel", AsyncMock(return_value=(False, None)))
    result = await cog.web_delete(GUILD)
    assert result == {"ok": False, "warning": None, "reason": "パネルを削除できませんでした。"}

    monkeypatch.setattr(cog, "remove_panel", Verify.remove_panel.__get__(cog))
    result2 = await cog.web_delete(GUILD)
    assert result2["ok"] is True and result2["warning"] is None


async def test_web_actor_and_channel_problem_variants(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    hidden = PermTextChannel()
    hidden.hidden_for.update({8, 50, 51, 60})
    guild.add_channel(hidden)

    assert await cog.web_actor(guild, None) is None
    cached = FakeMember(guild, member_id=8)
    guild._members[8] = cached
    assert await cog.web_actor(guild, 8) is cached

    # キャッシュに無いメンバーは fetch_member で取得する
    fetched = FakeMember(guild, member_id=9)
    guild.fetch_member = AsyncMock(return_value=fetched)
    assert await cog.web_actor(guild, 9) is fetched
    guild.fetch_member.assert_awaited_once_with(9)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "x"))
    assert await cog.web_actor(guild, 999) is None

    # actor_id 無しは判定しない
    assert await cog.web_actor_channel_problem(guild, hidden, None) is None

    # fetch に失敗（退出済み）は管理者以外を拒否
    assert "確認できません" in (await cog.web_actor_channel_problem(guild, hidden, 999) or "")

    # 管理者は非表示チャンネルでも通す・所有者も通す
    admin = FakeMember(guild, member_id=50)
    admin.guild_permissions_override = discord.Permissions(administrator=True)
    guild._members[50] = admin
    assert await cog.web_actor_channel_problem(guild, hidden, 50) is None
    guild.owner_id = 51
    owner = FakeMember(guild, member_id=51)
    guild._members[51] = owner
    assert await cog.web_actor_channel_problem(guild, hidden, 51) is None
    guild.owner_id = 7

    # 通常メンバーは非表示チャンネルを拒否される
    assert "非公開です" in (await cog.web_actor_channel_problem(guild, hidden, 8) or "")

    # 見えるチャンネルは通す
    visible = FakeTextChannel()
    assert await cog.web_actor_channel_problem(guild, visible, 8) is None

    # 権限を計算できないメンバーは管理者扱いしない
    broken = FakeMember(guild, member_id=60)
    guild._members[60] = broken

    class BrokenPermissions:
        @property
        def administrator(self):
            raise RuntimeError("broken")

    broken.guild_permissions_override = BrokenPermissions()  # type: ignore[assignment]
    assert "非公開です" in (await cog.web_actor_channel_problem(guild, hidden, 60) or "")

    assert cog.forget_config(GUILD) is None
    guide_ctx = _Ctx(guild, cached, channel=visible)
    await cog.verify.callback(cog, guide_ctx)
    assert "認証パネルの使い方" in _text(guide_ctx.replies[-1])
    await cog.send_guide(guide_ctx)
