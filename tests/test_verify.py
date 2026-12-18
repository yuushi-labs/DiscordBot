"""認証パネル（Verify）のテスト。

- `services/verify`: 設定の保存・同時編集の検出・計算問題の作成と照合
- `cogs/verify`: 危険な権限／Bot 階層／Bot ユーザー／ロール削除済みの拒否、fail-closed、
  二重付与の防止（冪等）、未認証ロールの剥奪、再起動（再ロード）後の永続 View・Modal、監査ログ
- Web: 画面・保存（危険な権限・階層・予約ロール・チャンネル上書きの拒否）・CSRF・権限・
  パネルの送信/削除（`bot_bridge`）・監査ログ
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import unquote

import discord
import pytest
from fastapi.testclient import TestClient

from cogs.verify import (
    GRANT_ALREADY,
    GRANT_ERROR,
    GRANT_OK,
    GRANT_PARTIAL,
    GrantResult,
    Verify,
    VerifyPanelView,
    panel_embed,
)
from services import bot_bridge, guild_settings, role_conflicts, role_validation
from services import logging as audit_service
from services import verify as verify_service
from services.database import Database
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    MANAGE_GUILD_ONLY,
    NO_PERMISSION_GUILD,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

GUILD = GOOD_GUILD
MEMBER_ROLE = 10
UNVERIFIED_ROLE = 11
DANGEROUS_ROLE = 3
ABOVE_BOT_ROLE = 5
QUARANTINE_ROLE = 12


# --------------------------------------------------------------------------- #
# サービス層
# --------------------------------------------------------------------------- #
async def test_settings_default_to_off_without_a_row(db):
    settings = await verify_service.get_settings(db, 1)
    assert settings.enabled is False
    assert settings.mode == "button"
    assert settings.configured is False
    assert await verify_service.has_settings(db, 1) is False


async def test_save_settings_validates_and_stores(db):
    settings = await verify_service.save_settings(
        db,
        1,
        mode="math",
        verified_role_id=MEMBER_ROLE,
        unverified_role_id=UNVERIFIED_ROLE,
        channel_id=555,
        title="入ってください",
        description="計算してね",
        enabled=True,
        updated_by=42,
    )
    assert settings.enabled is True
    assert settings.mode == "math"
    assert settings.verified_role_id == MEMBER_ROLE
    assert settings.unverified_role_id == UNVERIFIED_ROLE
    assert settings.channel_id == 555
    assert settings.posted is False
    loaded = await verify_service.get_settings(db, 1)
    assert loaded.title == "入ってください"
    assert loaded.updated_by == 42


@pytest.mark.parametrize(
    ("mode", "verified", "unverified", "message"),
    [
        ("quiz", 10, None, "認証方式"),
        ("button", None, None, "認証済み"),
        ("button", 10, 10, "同じロール"),
        ("button", 10, None, "タイトルは"),
    ],
)
async def test_save_settings_rejects_invalid_values(db, mode, verified, unverified, message):
    title = "あ" * 300 if message.endswith("タイトルは") else ""
    with pytest.raises(ValueError) as error:
        await verify_service.save_settings(
            db, 1, mode=mode, verified_role_id=verified, unverified_role_id=unverified, enabled=True, title=title
        )
    assert message in str(error.value)


async def test_save_settings_detects_concurrent_edits(db):
    first = await verify_service.save_settings(db, 1, mode="button", verified_role_id=MEMBER_ROLE, enabled=True)
    with pytest.raises(ValueError) as error:
        await verify_service.save_settings(
            db,
            1,
            mode="button",
            verified_role_id=UNVERIFIED_ROLE,
            enabled=True,
            expect_updated_at="2000-01-01T00:00:00+00:00",
        )
    assert "他の操作" in str(error.value)
    # 検証済みの世代を渡せば保存できる。
    updated = await verify_service.save_settings(
        db, 1, mode="math", verified_role_id=UNVERIFIED_ROLE, enabled=False, expect_updated_at=first.updated_at
    )
    assert updated.mode == "math"
    assert updated.enabled is False


async def test_set_enabled_and_panel_message(db):
    assert await verify_service.set_enabled(db, 1, True) is None
    await verify_service.save_settings(db, 1, mode="button", verified_role_id=MEMBER_ROLE, enabled=False)
    assert (await verify_service.set_enabled(db, 1, True)).enabled is True
    posted = await verify_service.set_panel_message(db, 1, message_id=999, posted_channel_id=555)
    assert posted is not None and posted.posted is True
    cleared = await verify_service.set_panel_message(db, 1, message_id=None, posted_channel_id=None)
    assert cleared is not None and cleared.posted is False


def test_make_problem_is_a_small_non_negative_sum_or_difference():
    for _ in range(200):
        question, answer = verify_service.make_problem()
        left, symbol, right = question.replace(" = ?", "").split()
        assert symbol in {"+", "−"}
        expected = int(left) + int(right) if symbol == "+" else int(left) - int(right)
        assert int(answer) == expected
        assert expected >= 0


@pytest.mark.parametrize(("raw", "expected"), [("１２", "12"), (" 1 2 ", "12"), ("12", "12"), (12, "12")])
def test_normalize_answer_accepts_full_width_and_spaces(raw, expected):
    assert verify_service.normalize_answer(raw) == expected


async def test_submit_answer_accepts_only_the_right_answer_and_limits_tries(db):
    challenge, _ = await verify_service.start_challenge(db, 1, 7)
    assert challenge is not None
    assert (await verify_service.submit_answer(db, 1, 7, "999999"))[0] == "wrong"
    assert (await verify_service.submit_answer(db, 1, 7, "999999"))[0] == "wrong"
    # 3 回目で上限に達し、期限までは新しい問題を出さない（押し直しで回数は戻らない）。
    assert (await verify_service.submit_answer(db, 1, 7, "999999"))[0] == "locked"
    assert await verify_service.get_challenge(db, 1, 7) is not None
    again, wait_seconds = await verify_service.start_challenge(db, 1, 7)
    assert again is None
    assert wait_seconds > 0
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "locked"


async def test_pressing_again_keeps_the_attempt_budget(db):
    first, _ = await verify_service.start_challenge(db, 1, 7)
    assert first is not None
    assert (await verify_service.submit_answer(db, 1, 7, "999999"))[0] == "wrong"
    again, wait_seconds = await verify_service.start_challenge(db, 1, 7)
    assert again is not None
    assert again.attempts == 1
    assert wait_seconds == 0
    # 同じ 10 分の窓なので、期限は引き継がれる。
    assert again.expires_at == first.expires_at


async def test_submit_answer_accepts_a_correct_answer_once(db):
    challenge, _ = await verify_service.start_challenge(db, 1, 7)
    assert challenge is not None
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "ok"
    assert await verify_service.get_challenge(db, 1, 7) is None
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "missing"


async def test_submit_answer_rejects_an_expired_question(db):
    from datetime import UTC, datetime, timedelta

    past = datetime.now(UTC) - timedelta(seconds=verify_service.CHALLENGE_TTL_SECONDS + 5)
    challenge, _ = await verify_service.start_challenge(db, 1, 7, now=past)
    assert challenge is not None
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "expired"
    assert await verify_service.get_challenge(db, 1, 7) is None


async def test_submit_answer_rejects_a_question_from_an_older_configuration(db):
    """出題したあとに設定が変わっていたら、古い問題の正解で新しい設定のロールを配らない。

    ただし試行回数と期限は残す（押し直しで上限が戻らないように）。
    """
    challenge, _ = await verify_service.start_challenge(db, 1, 7, settings_version="v1")
    assert challenge is not None
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer, settings_version="v2"))[0] == "stale"
    kept = await verify_service.get_challenge(db, 1, 7)
    assert kept is not None
    assert kept.expires_at == challenge.expires_at
    # 押し直すと現行の世代で出し直し、同じ試行回数・期限を引き継ぐ。
    again, _ = await verify_service.start_challenge(db, 1, 7, settings_version="v2")
    assert again is not None
    assert again.settings_version == "v2"
    assert again.expires_at == challenge.expires_at


async def test_a_timezone_less_expiry_is_treated_as_expired(db):
    """タイムゾーンの無い期限は比較できないため、期限切れとして扱う（TypeError にしない）。"""
    challenge, _ = await verify_service.start_challenge(db, 1, 7)
    assert challenge is not None
    await db.write(
        "UPDATE verify_challenges SET expires_at = ? WHERE guild_id = ? AND user_id = ?",
        ("2026-12-14T12:00:00", 1, 7),
    )
    stored = await verify_service.get_challenge(db, 1, 7)
    assert stored is not None
    assert verify_service.is_expired(stored) is True
    assert verify_service.seconds_left(stored) == 0
    assert (await verify_service.submit_answer(db, 1, 7, stored.answer))[0] == "expired"


async def test_reissued_challenge_uses_the_current_settings_version(db):
    """押し直して出し直した問題は、現行の設定の世代で保存する（古い世代を引き継がない）。"""
    first, _ = await verify_service.start_challenge(db, 1, 7, settings_version="v1")
    assert first is not None
    second, _ = await verify_service.start_challenge(db, 1, 7, settings_version="v2")
    assert second is not None
    assert second.settings_version == "v2"
    assert second.attempts == first.attempts
    assert second.expires_at == first.expires_at
    assert (await verify_service.submit_answer(db, 1, 7, second.answer, settings_version="v2"))[0] == "ok"


async def test_challenges_are_separate_per_user_and_guild(db):
    first, _ = await verify_service.start_challenge(db, 1, 7)
    second, _ = await verify_service.start_challenge(db, 2, 7)
    assert first is not None and second is not None
    assert (await verify_service.submit_answer(db, 1, 7, first.answer))[0] == "ok"
    # 別ギルドの出題は消えていない。
    assert await verify_service.get_challenge(db, 2, 7) is not None
    await verify_service.clear_guild_challenges(db, 2)
    assert await verify_service.get_challenge(db, 2, 7) is None
    assert second.guild_id == 2


async def test_change_the_destination_without_moving_the_panel_until_publish(db):
    """投稿先を変えても、いまのパネルの位置は投稿し直すまで動かさない（古いパネルを掃除できる）。"""
    await verify_service.save_settings(db, 1, mode="button", verified_role_id=MEMBER_ROLE, channel_id=555, enabled=True)
    await verify_service.set_panel_message(db, 1, message_id=999, posted_channel_id=555)
    updated = await verify_service.save_settings(
        db, 1, mode="button", verified_role_id=MEMBER_ROLE, channel_id=666, enabled=True
    )
    assert updated.channel_id == 666
    assert updated.posted_channel_id == 555
    assert updated.message_id == 999
    assert updated.posted is True


# --------------------------------------------------------------------------- #
# Cog（Discord オブジェクトは最小限の偽物）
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

    def __gt__(self, other: FakeRole) -> bool:
        """本物の `discord.Role` と混ざっても並べ替えられるようにする（`Member.roles` が sort する）。"""
        return self.position > other.position


class FakeMember(discord.Member):
    """`isinstance(user, discord.Member)` を通しつつ、API を呼ばずに付け外しを記録する偽メンバー。"""

    __slots__ = ("added", "removed")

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

    @property
    def bot(self) -> bool:  # type: ignore[override]
        return bool(self._user.bot)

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
        self.roles = roles
        self.channels: list = []
        self._roles = {role.id: role for role in roles}
        self._members = {member.id: member for member in (members or [])}
        # `fetch_member` が返す「サーバー側の最新状態」（テストで付与後の状態を模す）。
        self.remote_roles: dict[int, list[FakeRole]] = {}
        self._channels: dict[int, object] = {}
        self.default_role = next(
            (role for role in roles if role.is_default()), FakeRole(GUILD, "@everyone", default=True)
        )
        self.me = MagicMock(spec=discord.Member)
        self.me.id = 999
        self.me.top_role = SimpleNamespace(position=bot_top, name="Moriq")
        self.me.guild_permissions = discord.Permissions(manage_roles=True, manage_messages=True, send_messages=True)

    def get_role(self, role_id: int) -> FakeRole | None:
        return self._roles.get(int(role_id))

    def get_member(self, member_id: int) -> FakeMember | None:
        return self._members.get(int(member_id))

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))

    async def fetch_member(self, member_id: int) -> FakeMember:
        if int(member_id) in self.remote_roles:
            return FakeMember(self, member_id=int(member_id), roles=self.remote_roles[int(member_id)])
        member = self._members.get(int(member_id))
        if member is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown member")
        return member


def _text_channel(channel_id: int = 555, name: str = "general") -> MagicMock:
    """`channel_usable_problem` が必要とするテキストチャンネルの偽物。"""
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = name
    channel.mention = f"#{name}"
    channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
    return channel


def build_guild(**kwargs) -> FakeGuild:
    roles = [
        FakeRole(GUILD, "@everyone", position=0, default=True),
        FakeRole(MEMBER_ROLE, "認証済み", position=10),
        FakeRole(UNVERIFIED_ROLE, "未認証", position=5),
        FakeRole(DANGEROUS_ROLE, "管理者", position=30, permissions=discord.Permissions(administrator=True)),
        FakeRole(ABOVE_BOT_ROLE, "Botより上", position=60),
    ]
    return FakeGuild(roles, **kwargs)


def _interaction(bot, guild: FakeGuild, member: FakeMember, *, message_id: int | None = None):
    response = SimpleNamespace(
        send_message=AsyncMockRecorder(),
        send_modal=AsyncMockRecorder(),
        defer=AsyncMockRecorder(),
        is_done=lambda: False,
    )
    followup = SimpleNamespace(send=AsyncMockRecorder())
    return SimpleNamespace(
        client=bot,
        guild=guild,
        user=member,
        message=SimpleNamespace(id=message_id) if message_id is not None else None,
        response=response,
        followup=followup,
    )


class AsyncMockRecorder:
    """`await` された呼び出しを記録するだけの偽物（unittest.mock より意図が読みやすい）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        return None


def _modal_interaction(bot, guild: FakeGuild, member: FakeMember, answer: str):
    """Modal 提出の生イベントを模した interaction（`on_interaction` 用）。"""
    interaction = _interaction(bot, guild, member)
    interaction.type = discord.InteractionType.modal_submit
    interaction.data = {
        "custom_id": "verify:math:answer",
        "components": [
            {
                "type": 18,
                "label": "7 + 5 = ?",
                "component": {"type": 4, "custom_id": "verify:math:input", "value": answer},
            }
        ],
    }
    return interaction


async def _post_panel(
    bot,
    guild: FakeGuild,
    *,
    mode: str = "button",
    unverified: int | None = None,
    verified: int = MEMBER_ROLE,
    enabled: bool = True,
):
    await verify_service.save_settings(
        bot.db,
        guild.id,
        mode=mode,
        verified_role_id=verified,
        unverified_role_id=unverified,
        channel_id=555,
        enabled=enabled,
    )
    return await verify_service.set_panel_message(bot.db, guild.id, message_id=999, posted_channel_id=555)


class StaleCacheMember(FakeMember):
    """`add_roles()` でロールキャッシュを更新しない偽メンバー（discord.py 2.x の REST 後の挙動）。"""

    async def add_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        self.added.extend(roles)
        # `_roles` は更新しない（サーバー側だけが変わる）。


class FakeMessage:
    def __init__(self, message_id: int) -> None:
        self.id = message_id
        self.edits = 0
        self.deleted = False

    async def edit(self, **_kwargs) -> None:
        self.edits += 1

    async def delete(self) -> None:
        self.deleted = True


class FakeTextChannel(discord.TextChannel):
    """`discord.TextChannel` を継承した偽チャンネル（送信・取得・編集を数える）。

    `isinstance(channel, discord.TextChannel)` を通す必要があるため、API は呼ばずに
    属性だけを用意する（`FakeMember` と同じ作り）。
    """

    __slots__ = ("_test_overwrites", "sent", "messages")

    def __init__(self, channel_id: int = 555, name: str = "verify") -> None:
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

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.text

    @property
    def overwrites(self) -> dict[object, discord.PermissionOverwrite]:  # type: ignore[override]
        return self._test_overwrites

    def permissions_for(self, _member) -> discord.Permissions:
        return discord.Permissions(view_channel=True, send_messages=True, manage_messages=True)

    def overwrites_for(self, target) -> discord.PermissionOverwrite:
        return self._test_overwrites.get(target, discord.PermissionOverwrite())

    async def send(self, **_kwargs) -> FakeMessage:
        self.sent += 1
        message = FakeMessage(1000 + self.sent)
        self.messages[message.id] = message
        return message

    async def fetch_message(self, message_id: int) -> FakeMessage:
        message = self.messages.get(int(message_id))
        if message is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown message")
        return message


class HiddenTextChannel(FakeTextChannel):
    """実行者から見えない（「チャンネルを見る」が拒否された）チャンネル。"""

    def permissions_for(self, _member) -> discord.Permissions:
        return discord.Permissions(view_channel=False)


class UnreadableTextChannel(FakeTextChannel):
    """履歴を読む権限が無いチャンネル（既存パネルを取得できない）。"""

    async def fetch_message(self, message_id: int) -> FakeMessage:
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no permission")


async def _force_settings_row(bot, **columns) -> None:
    """検証を迂回して `guild_settings` の列を直接書く（後から設定が変わった状況を模す）。"""
    import json

    assignments = ", ".join(f"{key} = ?" for key in columns)
    values = [json.dumps(value) if isinstance(value, list) else value for value in columns.values()]
    await bot.db.write(f"UPDATE guild_settings SET {assignments} WHERE guild_id = ?", (*values, GUILD))


def _verify_cog(bot):
    """ロード済みの Cog を返す（`load_extension` は毎回モジュールを作り直すため型は名前で確かめる）。"""
    cog = bot.get_cog("Verify")
    assert cog is not None
    assert type(cog).__name__ == "Verify"
    return cog


async def test_grant_refuses_a_role_with_dangerous_permissions(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, verified=DANGEROUS_ROLE)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "危険な権限" in (result.message or "")
    assert member.added == []


async def test_grant_refuses_a_role_above_the_bot(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, verified=ABOVE_BOT_ROLE)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "Bot のロール" in (result.message or "") or "上にある" in (result.message or "")
    assert member.added == []


async def test_grant_refuses_a_reserved_role(bot):
    """保存後に管理者/Mod ロールへ指定されたロールは配らない（予約ロールとの重なり）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    await guild_settings.update_settings(bot.db, GUILD)
    await _force_settings_row(bot, admin_role_ids=[MEMBER_ROLE])
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "管理者/Mod" in (result.message or "")
    assert member.added == []


async def test_grant_fails_closed_when_the_role_was_deleted(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, verified=404)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "見つかりません" in (result.message or "")
    assert member.added == []


async def test_grant_fails_closed_when_the_member_cannot_be_loaded(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    # ギルドのメンバー一覧に居らず、fetch_member も失敗する（退出直後など）。
    member = FakeMember(guild)
    await _post_panel(bot, guild)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "メンバー情報" in (result.message or "")
    assert member.added == []


async def test_grant_is_idempotent_when_already_verified(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    already = guild.get_role(MEMBER_ROLE)
    assert already is not None
    member = FakeMember(guild, roles=[already])
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    result = await cog.grant(member)
    assert result.status == GRANT_ALREADY
    assert result.message is None
    assert member.added == []


async def test_grant_refuses_bot_accounts(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, bot=True)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "Bot" in (result.message or "")
    assert member.added == []


async def test_grant_adds_the_verified_role_and_removes_the_unverified_role(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    unverified = guild.get_role(UNVERIFIED_ROLE)
    assert unverified is not None
    member = FakeMember(guild, roles=[unverified])
    guild._members[member.id] = member
    await _post_panel(bot, guild, unverified=UNVERIFIED_ROLE)
    result = await cog.grant(member)
    assert (result.status, result.message) == (GRANT_OK, None)
    assert [role.id for role in member.added] == [MEMBER_ROLE]
    assert [role.id for role in member.removed] == [UNVERIFIED_ROLE]


async def test_grant_never_removes_an_unverified_role_that_became_dangerous(bot):
    """保存後に未認証ロールが危険な権限へ変わっていたら、剥奪せず部分成功として止める。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, unverified=DANGEROUS_ROLE)
    # 保存後に危険な権限へ変わる（設定画面では拒否するが、Discord 側で後から変わり得る）。
    member._roles.append(DANGEROUS_ROLE)
    result = await cog.grant(member)
    assert result.status == GRANT_PARTIAL
    assert "外しませんでした" in (result.message or "")
    assert "危険な権限" in (result.message or "")
    assert DANGEROUS_ROLE not in [role.id for role in member.removed]
    assert [role.id for role in member.added] == [MEMBER_ROLE]


async def test_grant_never_removes_an_unverified_role_with_a_channel_overwrite(bot):
    """保存後にチャンネル上書きで危険な権限を持つ未認証ロールも剥奪しない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    overwritten = discord.Role(
        guild=MagicMock(),
        state=MagicMock(),
        data={
            "id": 33,
            "name": "上書きで管理",
            "color": 0,
            "hoist": False,
            "position": 5,
            "permissions": "0",
            "managed": False,
            "mentionable": False,
        },
    )
    channel = FakeTextChannel(556, "staff")
    channel._test_overwrites = {overwritten: discord.PermissionOverwrite(manage_messages=True)}
    guild.channels = [channel]
    guild._roles[33] = overwritten
    member = FakeMember(guild, roles=[overwritten])
    guild._members[member.id] = member
    await _post_panel(bot, guild, unverified=33)
    result = await cog.grant(member)
    assert result.status == GRANT_PARTIAL
    assert "外しませんでした" in (result.message or "")
    assert "チャンネル権限の上書き" in (result.message or "")
    assert member.removed == []


async def test_grant_rejects_an_answer_scored_under_an_older_settings_version(bot):
    """正解を確認したあとに設定が変わっていたら、その正解では付与しない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    before = (await verify_service.get_settings(bot.db, GUILD)).version
    await verify_service.save_settings(
        bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=555, enabled=True, title="変更後"
    )
    result = await cog.grant(member, expected_version=before)
    assert result.status == GRANT_ERROR
    assert "設定が変わりました" in (result.message or "")
    assert member.added == []


async def test_button_press_retries_removing_the_unverified_role_when_already_verified(bot):
    """既に認証済みでも、前回外せなかった未認証ロールの解除をやり直す。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    verified = guild.get_role(MEMBER_ROLE)
    unverified = guild.get_role(UNVERIFIED_ROLE)
    member = FakeMember(guild, roles=[verified, unverified])
    guild._members[member.id] = member
    await _post_panel(bot, guild, unverified=UNVERIFIED_ROLE)
    interaction = _interaction(bot, guild, member, message_id=999)
    await cog.handle_panel_press(interaction)
    assert [role.id for role in member.removed] == [UNVERIFIED_ROLE]
    embed = interaction.followup.send.calls[0]["kwargs"]["embed"]
    assert "認証済み" in embed.title
    assert member.added == []


async def test_publish_refuses_to_move_a_panel_the_actor_cannot_see(bot):
    """移動元の非公開チャンネルを見られない実行者は、公開チャンネルへの移動で旧パネルを消せない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    hidden = HiddenTextChannel(555, "secret")
    visible = FakeTextChannel(556, "public")
    guild.channels = [hidden, visible]
    guild._channels = {hidden.id: hidden, visible.id: visible}
    await verify_service.save_settings(
        bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=hidden.id, enabled=True
    )
    await verify_service.set_panel_message(bot.db, GUILD, message_id=999, posted_channel_id=hidden.id)
    member = FakeMember(guild, member_id=7)
    guild._members[member.id] = member
    problem = await cog.publish_panel(guild, visible, actor=member)
    assert problem and "見えないチャンネル" in problem
    assert visible.sent == 0


async def test_publish_deletes_a_new_panel_when_the_position_cannot_be_saved(bot, monkeypatch):
    """投稿位置を保存できなかったら、誰も辿れないパネルを残さない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.channels = [channel]
    guild._channels[channel.id] = channel
    await verify_service.save_settings(
        bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=channel.id, enabled=True
    )

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(verify_service, "set_panel_message", broken)
    problem = await cog.publish_panel(guild, channel)
    assert problem and "位置を保存できませんでした" in problem
    assert [message.deleted for message in channel.messages.values()] == [True]


async def test_grant_confirms_with_a_fresh_member_not_the_cache(bot):
    """`add_roles()` がキャッシュを更新しなくても、取り直したメンバーで確認して成功にする。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = StaleCacheMember(guild)
    guild._members[member.id] = member
    # サーバー側では付与されている（fetch_member が返す最新状態）。
    guild.remote_roles[member.id] = [guild.get_role(MEMBER_ROLE)]
    await _post_panel(bot, guild)
    result = await cog.grant(member)
    assert result.status == GRANT_OK
    assert [role.id for role in member.added] == [MEMBER_ROLE]


async def test_grant_fails_closed_when_the_server_has_no_role(bot):
    """付与の応答が成功でも、サーバー側にロールが無ければ成功として扱わない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = StaleCacheMember(guild)
    guild._members[member.id] = member
    guild.remote_roles[member.id] = [guild.get_role(UNVERIFIED_ROLE)]  # 認証済みロールは無い
    await _post_panel(bot, guild)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "確認できませんでした" in (result.message or "")


async def test_grant_accepts_a_successful_add_when_the_check_cannot_be_fetched(bot):
    """付与後の確認が取れない（HTTP エラー）ときは、付与の REST 成功を信じて完了にする。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = StaleCacheMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)

    async def failing_fetch(_member_id: int):
        raise discord.HTTPException(SimpleNamespace(status=500, reason="error"), "boom")

    guild.fetch_member = failing_fetch  # type: ignore[method-assign]
    result = await cog.grant(member)
    assert result.status == GRANT_OK


async def test_grant_refuses_a_role_with_a_dangerous_channel_overwrite(bot):
    """危険な権限をチャンネル上書きで持つ認証済みロールは、付与の直前に拒否する。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    overwritten = discord.Role(
        guild=MagicMock(),
        state=MagicMock(),
        data={
            "id": 31,
            "name": "上書きで管理",
            "color": 0,
            "hoist": False,
            "position": 5,
            "permissions": "0",
            "managed": False,
            "mentionable": False,
        },
    )
    channel = FakeTextChannel(556, "staff")
    channel._test_overwrites = {overwritten: discord.PermissionOverwrite(manage_messages=True)}
    guild.channels = [channel]
    guild._roles[31] = overwritten
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, verified=31)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "チャンネル権限の上書き" in (result.message or "")
    assert member.added == []


async def test_web_publish_rechecks_the_actor_visibility_on_the_bot_side(bot):
    """Web の認可後にチャンネルが非公開になっても、管理者以外は投稿できない（Bot 側で再確認）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = HiddenTextChannel(555, "verify")
    guild.channels = [channel]
    guild._channels[channel.id] = channel
    await verify_service.save_settings(
        bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=channel.id, enabled=True
    )
    member = FakeMember(guild, member_id=7)
    guild._members[member.id] = member
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    result = await cog.web_publish(GUILD, actor_id=member.id)
    assert result["ok"] is False
    assert "非公開" in result["reason"]
    assert channel.sent == 0


async def test_web_delete_rechecks_the_actor_visibility_on_the_bot_side(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = HiddenTextChannel(555, "verify")
    guild.channels = [channel]
    guild._channels[channel.id] = channel
    await verify_service.save_settings(
        bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=channel.id, enabled=True
    )
    await verify_service.set_panel_message(bot.db, GUILD, message_id=999, posted_channel_id=channel.id)
    member = FakeMember(guild, member_id=7)
    guild._members[member.id] = member
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    result = await cog.web_delete(GUILD, actor_id=member.id)
    assert result["ok"] is False
    assert "非公開" in result["reason"]
    assert (await verify_service.get_settings(bot.db, GUILD)).posted is True


async def test_web_operations_allow_an_administrator_or_a_visible_channel(bot):
    """管理者、または見えるチャンネルなら、Bot 側の再確認は通す。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel(555, "verify")
    guild.channels = [channel]
    guild._channels[channel.id] = channel
    member = FakeMember(guild, member_id=7)
    guild._members[member.id] = member
    assert await cog.web_actor_channel_problem(guild, channel, member.id) is None
    guild.owner_id = member.id  # type: ignore[attr-defined]
    hidden = HiddenTextChannel(556, "secret")
    assert await cog.web_actor_channel_problem(guild, hidden, member.id) is None
    # 実行者が分からないときは Web 側の判定に任せる。
    assert await cog.web_actor_channel_problem(guild, hidden, None) is None


async def test_parallel_publishes_do_not_create_two_panels(bot):
    """初回の公開が並行しても、パネルは 1 枚だけ投稿する（ロック内で設定を読み直す）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = FakeTextChannel()
    guild.channels = [channel]
    guild._channels[channel.id] = channel
    await verify_service.save_settings(
        bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=channel.id, enabled=True
    )
    results = await asyncio.gather(cog.publish_panel(guild, channel), cog.publish_panel(guild, channel))
    assert results == [None, None]
    assert channel.sent == 1
    # 2 回目は同じメッセージを更新する（増やさない）。
    assert [message.edits for message in channel.messages.values()] == [1]


async def test_publish_fails_without_creating_a_second_panel_when_the_old_one_cannot_be_read(bot):
    """既存パネルを取得できない（権限）ときは、消えたと決めつけず登録を残して理由を返す。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = UnreadableTextChannel()
    guild.channels = [channel]
    guild._channels[channel.id] = channel
    await verify_service.save_settings(
        bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=channel.id, enabled=True
    )
    await verify_service.set_panel_message(bot.db, GUILD, message_id=999, posted_channel_id=channel.id)
    problem = await cog.publish_panel(guild, channel)
    assert problem and "確認する権限" in problem
    assert channel.sent == 0
    settings = await verify_service.get_settings(bot.db, GUILD)
    assert settings.message_id == 999


async def test_quarantined_members_cannot_verify(bot):
    """隔離中の人は認証させない（認証ロールの上書きで隔離の制限が破られないように）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    unverified = guild.get_role(UNVERIFIED_ROLE)
    member = FakeMember(guild, roles=[unverified])
    guild._members[member.id] = member
    await _post_panel(bot, guild, unverified=UNVERIFIED_ROLE)
    # 保存後に隔離ロールへ指定される（設定画面では重なりを拒否するが、後から変わり得る）。
    await guild_settings.update_settings(bot.db, GUILD, dry_run=True)
    await _force_settings_row(bot, quarantine_role_id=UNVERIFIED_ROLE)
    result = await cog.grant(member)
    assert result.status == GRANT_ERROR
    assert "隔離" in (result.message or "")
    assert member.added == []
    assert member.removed == []


async def test_grant_never_removes_a_reserved_role_as_unverified(bot):
    """未認証ロールが管理者/Mod ロールと重なる場合は外さず、部分成功として案内する。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    unverified = guild.get_role(UNVERIFIED_ROLE)
    member = FakeMember(guild, roles=[unverified])
    guild._members[member.id] = member
    await _post_panel(bot, guild, unverified=UNVERIFIED_ROLE)
    await guild_settings.update_settings(bot.db, GUILD)
    await _force_settings_row(bot, admin_role_ids=[UNVERIFIED_ROLE])
    result = await cog.grant(member)
    assert result.status == GRANT_PARTIAL
    assert "外しませんでした" in (result.message or "")
    assert member.removed == []
    assert [role.id for role in member.added] == [MEMBER_ROLE]


async def test_idempotent_press_does_not_add_the_role_twice(bot):
    """連打（同じ人が同時に 2 回押す）でも付与は 1 回だけ。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    results = await asyncio.gather(cog.grant(member), cog.grant(member))
    assert sorted(result.status for result in results) == [GRANT_ALREADY, GRANT_OK]
    assert [role.id for role in member.added] == [MEMBER_ROLE]


async def test_button_press_grants_and_replies_ephemerally(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    interaction = _interaction(bot, guild, member, message_id=999)
    await cog.handle_panel_press(interaction)
    assert [role.id for role in member.added] == [MEMBER_ROLE]
    assert interaction.followup.send.calls
    embed = interaction.followup.send.calls[0]["kwargs"]["embed"]
    assert "認証が完了しました" in embed.title


async def test_button_press_refuses_bots_and_disabled_panels(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)

    bot_member = FakeMember(guild, member_id=8, bot=True)
    guild._members[bot_member.id] = bot_member
    interaction = _interaction(bot, guild, bot_member, message_id=999)
    await cog.handle_panel_press(interaction)
    assert bot_member.added == []
    assert "受け付けられません" in interaction.response.send_message.calls[0]["kwargs"]["embed"].title

    await verify_service.set_enabled(bot.db, GUILD, False)
    interaction = _interaction(bot, guild, member, message_id=999)
    await cog.handle_panel_press(interaction)
    assert member.added == []
    assert "受け付けていません" in interaction.response.send_message.calls[0]["kwargs"]["embed"].description


async def test_button_press_ignores_stale_panels(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    interaction = _interaction(bot, guild, member, message_id=111)
    await cog.handle_panel_press(interaction)
    assert member.added == []
    assert "古いパネル" in interaction.response.send_message.calls[0]["kwargs"]["embed"].title


async def test_math_mode_opens_a_modal_and_award_the_role_on_the_right_answer(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    interaction = _interaction(bot, guild, member, message_id=999)
    await cog.handle_panel_press(interaction)
    modal = interaction.response.send_modal.calls[0]["args"][0]
    assert type(modal).__name__ == "MathVerifyModal"
    assert modal.custom_id == "verify:math:answer"
    challenge = await verify_service.get_challenge(bot.db, GUILD, member.id)
    assert challenge is not None

    submit = _interaction(bot, guild, member)
    await cog.handle_math_submit(submit, challenge.answer)
    assert [role.id for role in member.added] == [MEMBER_ROLE]
    # 3 秒の期限を守るため、Modal の提出は defer → followup で返す。
    assert submit.response.defer.calls
    assert "認証が完了しました" in submit.followup.send.calls[0]["kwargs"]["embed"].title
    # Modal は add_view 登録しない（登録の寿命に依存せず、何度でも受け付ける）。
    assert "verify:math:answer" not in bot._connection._view_store._modals


async def test_math_mode_does_not_grant_on_a_wrong_answer(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    await cog.handle_panel_press(_interaction(bot, guild, member, message_id=999))
    submit = _interaction(bot, guild, member)
    await cog.handle_math_submit(submit, "999999")
    assert member.added == []
    assert "答えが違います" in submit.followup.send.calls[0]["kwargs"]["embed"].title


async def test_two_members_can_submit_math_answers_in_a_row(bot):
    """1 人目が提出して Modal の登録が外れても、2 人目の提出が届く（登録し直し）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    first = FakeMember(guild, member_id=7)
    second = FakeMember(guild, member_id=8)
    guild._members[first.id] = first
    guild._members[second.id] = second
    await _post_panel(bot, guild, mode="math")

    await cog.handle_panel_press(_interaction(bot, guild, first, message_id=999))
    await cog.handle_panel_press(_interaction(bot, guild, second, message_id=999))
    first_challenge = await verify_service.get_challenge(bot.db, GUILD, first.id)
    second_challenge = await verify_service.get_challenge(bot.db, GUILD, second.id)
    assert first_challenge is not None and second_challenge is not None

    # Modal は add_view 登録しない（登録の寿命に依存しない）。提出は生イベントで受ける。
    assert "verify:math:answer" not in bot._connection._view_store._modals
    await cog.on_interaction(_modal_interaction(bot, guild, first, first_challenge.answer))
    await cog.on_interaction(_modal_interaction(bot, guild, second, second_challenge.answer))
    assert [role.id for role in first.added] == [MEMBER_ROLE]
    assert [role.id for role in second.added] == [MEMBER_ROLE]


async def test_math_press_is_refused_after_three_wrong_answers(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    for _ in range(verify_service.MAX_ANSWER_ATTEMPTS):
        interaction = _interaction(bot, guild, member, message_id=999)
        await cog.handle_panel_press(interaction)
        submit = _interaction(bot, guild, member)
        await cog.handle_math_submit(submit, "999999")
    # 上限に達したら、押し直しても新しい問題を出さない（窓が終わるまで待たせる）。
    interaction = _interaction(bot, guild, member, message_id=999)
    await cog.handle_panel_press(interaction)
    assert interaction.response.send_modal.calls == []
    embed = interaction.response.send_message.calls[0]["kwargs"]["embed"]
    assert "少し待ってください" in embed.title


async def test_math_answer_after_a_settings_change_is_rejected(bot):
    """出題したあとに設定が変わっていたら、古い正解で新しい設定のロールを配らない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    interaction = _interaction(bot, guild, member, message_id=999)
    await cog.handle_panel_press(interaction)
    challenge = await verify_service.get_challenge(bot.db, GUILD, member.id)
    assert challenge is not None
    # 出題後に管理者が設定を保存し直す（世代が変わる）。
    await verify_service.save_settings(
        bot.db, GUILD, mode="math", verified_role_id=UNVERIFIED_ROLE, channel_id=555, enabled=True
    )
    submit = _interaction(bot, guild, member)
    await cog.handle_math_submit(submit, challenge.answer)
    assert member.added == []
    assert "設定が変わった" in submit.followup.send.calls[0]["kwargs"]["embed"].title


async def test_math_answers_keep_working_after_a_restart(bot):
    """Modal は登録しない（登録の寿命に依存しない）ため、再ロード後も提出を受け付ける。"""
    assert "verify:math:answer" not in bot._connection._view_store._modals
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    await bot.reload_extension("cogs.verify")
    cog = _verify_cog(bot)
    assert "verify:math:answer" not in bot._connection._view_store._modals
    assert {view.__class__.__name__ for view in bot.persistent_views} >= {"VerifyPanelView"}
    # 再ロード後も 2 回続けて提出できる（1 回目で受付が消えない）。
    for _ in range(2):
        await cog.handle_panel_press(_interaction(bot, guild, member, message_id=999))
        challenge = await verify_service.get_challenge(bot.db, GUILD, member.id)
        assert challenge is not None
        await cog.on_interaction(_modal_interaction(bot, guild, member, challenge.answer))
    assert [role.id for role in member.added] == [MEMBER_ROLE]


async def test_panel_view_is_persistent_and_named_as_documented(bot):
    views = {view.__class__.__name__: view for view in bot.persistent_views}
    view = views["VerifyPanelView"]
    assert type(view).__name__ == "VerifyPanelView"
    assert view.timeout is None
    assert {child.custom_id for child in view.children} == {"verify:panel:start"}


def test_panel_embed_states_the_mode_and_the_simple_gate(bot):
    embed = panel_embed(verify_service.VerifySettings(guild_id=GUILD, mode="button"))
    assert embed.title == verify_service.DEFAULT_TITLE
    assert "ワンクリック" in embed.to_dict()["fields"][0]["value"]


async def test_status_shows_private_channels_only_to_viewers_who_can_see_them(bot):
    """`/verify status` は非公開チャンネルの閲覧を注意表示するが、見えない人には名前を出さない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    overwritten = discord.Role(
        guild=MagicMock(),
        state=MagicMock(),
        data={
            "id": 32,
            "name": "認証済み（隔離）",
            "color": 0,
            "hoist": False,
            "position": 5,
            "permissions": "0",
            "managed": False,
            "mentionable": False,
        },
    )
    channel = HiddenTextChannel(556, "staff")
    channel._test_overwrites = {overwritten: discord.PermissionOverwrite(view_channel=True)}
    guild.channels = [channel]
    guild._roles[32] = overwritten
    settings = verify_service.VerifySettings(
        guild_id=GUILD, verified_role_id=32, channel_id=555, message_id=999, posted_channel_id=555
    )
    outsider = FakeMember(guild)
    embed = await cog.status_embed(guild, settings, viewer=outsider)
    text = " ".join(f.get("value", "") for f in embed.to_dict().get("fields", []))
    assert "非公開のチャンネル 1 件" in text
    # 実行チャンネルは公開のことがあるため、名前は返信に出さない。
    assert "staff" not in text


async def test_setup_warns_that_button_mode_is_a_simple_gate(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, mode="button")
    warnings = await cog.setup_warnings(guild, settings)
    assert any("簡易" in warning and "計算問題" in warning for warning in warnings)
    math = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, mode="math")
    assert not any("簡易" in warning for warning in await cog.setup_warnings(guild, math))


async def test_verified_and_failed_attempts_are_written_to_the_audit_log(bot):
    await audit_service.save_config(bot.db, GUILD, enabled=True, log_channel_id=555)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    await cog.grant(member)
    await _post_panel(bot, guild, verified=DANGEROUS_ROLE)
    await cog.grant(member)
    config = await audit_service.get_config(bot.db, GUILD)
    events = []
    cursor = await bot.db.conn.execute("SELECT event_type, detail FROM audit_log_events ORDER BY id")
    for row in await cursor.fetchall():
        events.append((row["event_type"], row["detail"]))
    await cursor.close()
    assert config.enabled is True
    assert [event[0] for event in events] == ["verify_success", "verify_denied"]
    assert "危険な権限" in events[1][1]


def test_slash_verify_guide_is_registered_as_the_fallback(bot):
    """スラッシュでは `/verify guide` で案内が出る（`fallback="guide"`）。プレフィックスは `.!verify` だけでも動く。"""
    group = bot.tree.get_command("verify")
    assert group is not None
    children = {child.name for child in group.commands}
    # `fallback="guide"` がスラッシュの subcommand `guide` を作る（＝`/verify guide` で案内が出る）。
    assert "guide" in children
    guide = group.get_command("guide")
    assert guide is not None
    cog = _verify_cog(bot)
    assert cog.verify._fallback_command is guide


async def test_setup_allows_swapping_the_verified_and_unverified_roles(bot):
    """認証済み→未認証の入れ替えを、旧い未認証ロールとの重なりとして誤って拒否しない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = _text_channel()
    await verify_service.save_settings(
        bot.db,
        GUILD,
        mode="button",
        verified_role_id=MEMBER_ROLE,
        unverified_role_id=UNVERIFIED_ROLE,
        channel_id=555,
        enabled=True,
    )
    problem = await cog.setup_problem(
        guild,
        verified_role=guild.get_role(UNVERIFIED_ROLE),
        unverified_role=guild.get_role(MEMBER_ROLE),
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=None,
    )
    assert problem is None


async def test_setup_rejects_a_dangerous_role(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = _text_channel()
    dangerous = guild.get_role(DANGEROUS_ROLE)
    problem = await cog.setup_problem(
        guild,
        verified_role=dangerous,
        unverified_role=None,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=None,
    )
    assert problem and "危険な権限" in problem


async def test_setup_rejects_an_unverified_role_with_dangerous_permissions(bot):
    """外す側の未認証ロールも、危険な権限・階層・予約ロールで検証する（非公開閲覧の例外は付けない）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    channel = _text_channel()
    verified = guild.get_role(MEMBER_ROLE)
    dangerous = guild.get_role(DANGEROUS_ROLE)
    problem = await cog.setup_problem(
        guild,
        verified_role=verified,
        unverified_role=dangerous,
        channel=channel,
        mode="button",
        title=None,
        description=None,
        actor=None,
    )
    assert problem and "未認証ロール" in problem and "危険な権限" in problem


async def test_saving_settings_rejects_a_reserved_role_overlap(bot):
    """保存と同じトランザクションで予約ロールとの重なりを再検証する。"""
    await guild_settings.update_settings(bot.db, GUILD, administerdummy=0) if False else None
    await guild_settings.update_settings(bot.db, GUILD, admin_role_ids=[MEMBER_ROLE])
    with pytest.raises(ValueError) as error:
        await verify_service.save_settings(bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, enabled=True)
    assert "管理者/Mod" in str(error.value)


# --------------------------------------------------------------------------- #
# Cog: パネルの押下・計算問題の拒否系・付与の失敗経路
# --------------------------------------------------------------------------- #
class ForbiddenAddMember(FakeMember):
    """`add_roles()` が権限不足で拒否されるメンバー（Bot のロール階層・権限の不足）。"""

    async def add_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing permissions")


class BrokenAddMember(FakeMember):
    """`add_roles()` が Discord 側のエラーで失敗するメンバー。"""

    async def add_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        raise discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")


class ForbiddenRemoveMember(FakeMember):
    """認証済みロールは付いたが、未認証ロールを外せないメンバー。"""

    async def remove_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing permissions")


async def _audit_denied_reasons(bot) -> list[str]:
    """詳細監査ログに残った拒否理由（`verify_denied`）を古い順に返す。"""
    cursor = await bot.db.conn.execute(
        "SELECT detail FROM audit_log_events WHERE event_type = 'verify_denied' ORDER BY id"
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [json.loads(row["detail"])["reason"] for row in rows]


async def _enable_audit(bot) -> None:
    await audit_service.save_config(bot.db, GUILD, enabled=True, log_channel_id=555)


def _panel_button() -> discord.ui.Button:
    """認証パネルの「✅ 認証する」ボタン（`custom_id` で探す）。"""
    view = VerifyPanelView()
    button = next((child for child in view.children if child.custom_id == "verify:panel:start"), None)
    assert button is not None, "認証パネルに `verify:panel:start` のボタンがありません"
    return button


def _view_verify_cog(bot) -> Verify:
    """パネルのボタンから呼ばれる Cog を、本番と同じクラスで用意する。

    実行時に読み込まれる Cog はテストの import とは別のモジュール実体（discord.py は
    `load_extension` のたびにモジュールを作り直す）になるため、`isinstance` を通すには
    ここで直接作る。`cog_load` は View の常駐登録だけで、押下の処理には要らない。
    """
    return Verify(bot)


async def test_panel_button_without_the_cog_explains_the_problem(bot):
    """Cog が読み込まれていない（再読み込み中など）ときは、押しても何も起きないことを伝える。"""
    guild = build_guild()
    interaction = _interaction(SimpleNamespace(get_cog=lambda _name: None), guild, FakeMember(guild))
    button = _panel_button()

    await button.callback(interaction)

    embed = interaction.response.send_message.calls[0]["kwargs"]["embed"]
    assert "認証できません" in embed.title
    assert "認証の機能が読み込まれていません" in (embed.description or "")
    assert interaction.response.send_message.calls[0]["kwargs"]["ephemeral"] is True


async def test_panel_button_delegates_to_the_cog(bot):
    """パネルのボタンは Cog の `handle_panel_press` に渡す（方式ごとの分岐はそちら）。"""
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    cog = _view_verify_cog(bot)
    interaction = _interaction(SimpleNamespace(get_cog=lambda _name: cog), guild, member, message_id=999)
    button = _panel_button()

    await button.callback(interaction)

    assert [role.id for role in member.added] == [MEMBER_ROLE]
    assert "認証が完了しました" in interaction.followup.send.calls[0]["kwargs"]["embed"].title


async def test_math_submit_outside_a_guild_is_refused(bot):
    """DM などサーバー外から届いた提出は、DB も見ずに断る。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    interaction = _interaction(bot, guild, member)
    interaction.guild = None

    await cog.handle_math_submit(interaction, "12")

    embed = interaction.response.send_message.calls[0]["kwargs"]["embed"]
    assert "サーバー内でのみ" in (embed.description or "")


async def test_math_submit_does_not_defer_an_already_acknowledged_interaction(bot):
    """3 秒の応答を過ぎている（`is_done`）提出では、defer をやり直さない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    interaction = _interaction(bot, guild, member)
    interaction.response.is_done = lambda: True

    await cog.handle_math_submit(interaction, "12")

    assert interaction.response.defer.calls == []
    embed = interaction.followup.send.calls[0]["kwargs"]["embed"]
    assert "問題が見つかりません" in embed.title


async def test_math_submit_refuses_a_bot_account_without_judging_the_answer(bot):
    """Bot アカウントの提出は、答えを照合する前に拒否する（正解でも配らない）。"""
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=8, bot=True)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    challenge, _ = await verify_service.start_challenge(bot.db, GUILD, member.id, settings_version="x")
    assert challenge is not None

    interaction = _interaction(bot, guild, member)
    await cog._handle_math_submit(interaction, guild, member, challenge.answer)

    embed = interaction.response.send_message.calls[0]["kwargs"]["embed"]
    assert "受け付けられません" in embed.title
    assert "Bot" in (embed.description or "")
    assert member.added == []
    # 照合していないので出題は残したまま（次の人・次の押下に影響させない）。
    assert await verify_service.get_challenge(bot.db, GUILD, member.id) is not None
    assert await _audit_denied_reasons(bot) == ["bot_user"]


@pytest.mark.parametrize("state", ["disabled", "button", "unposted"])
async def test_math_submit_refuses_when_the_panel_changed_under_the_open_form(bot, state):
    """フォームを開いたまま停止・方式変更・パネル削除された提出は、答えを判定せず断る。"""
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    challenge, _ = await verify_service.start_challenge(bot.db, GUILD, member.id, settings_version="x")
    assert challenge is not None
    if state == "disabled":
        await verify_service.set_enabled(bot.db, GUILD, False)
    elif state == "button":
        await verify_service.save_settings(
            bot.db, GUILD, mode="button", verified_role_id=MEMBER_ROLE, channel_id=555, enabled=True
        )
    else:
        await verify_service.set_panel_message(bot.db, GUILD, message_id=None, posted_channel_id=None)

    interaction = _interaction(bot, guild, member)
    await cog._handle_math_submit(interaction, guild, member, challenge.answer)

    embed = interaction.response.send_message.calls[0]["kwargs"]["embed"]
    assert "受け付けられません" in embed.title
    assert "認証方式が変わりました" in (embed.description or "")
    assert member.added == []
    assert await _audit_denied_reasons(bot) == ["disabled"]
    # 正解を持っていても照合していない（出題はそのまま）。
    assert await verify_service.get_challenge(bot.db, GUILD, member.id) is not None


async def test_math_submit_reports_an_expired_question(bot):
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    from datetime import UTC, datetime, timedelta

    past = datetime.now(UTC) - timedelta(seconds=verify_service.CHALLENGE_TTL_SECONDS + 60)
    challenge, _ = await verify_service.start_challenge(bot.db, GUILD, member.id, settings_version="old", now=past)
    assert challenge is not None

    interaction = _interaction(bot, guild, member)
    await cog._handle_math_submit(interaction, guild, member, challenge.answer)

    embed = interaction.followup.send.calls[0]["kwargs"]["embed"]
    assert "有効期限" in embed.title
    assert member.added == []
    assert await _audit_denied_reasons(bot) == ["math_expired"]
    assert await verify_service.get_challenge(bot.db, GUILD, member.id) is None


async def test_math_submit_reports_a_missing_question(bot):
    """出題が無い（再起動・押し直し）提出は、やり直しを案内するだけで付与しない。"""
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="math")
    assert await verify_service.get_challenge(bot.db, GUILD, member.id) is None

    interaction = _interaction(bot, guild, member)
    await cog._handle_math_submit(interaction, guild, member, "12")

    embed = interaction.followup.send.calls[0]["kwargs"]["embed"]
    assert "問題が見つかりません" in embed.title
    assert member.added == []
    assert await _audit_denied_reasons(bot) == ["math_missing"]


async def test_grant_refuses_while_the_panel_is_disabled(bot):
    """停止中に届いた古い押下では、ロールを配らず拒否を残す。"""
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild, enabled=False)

    result = await cog.grant(member)

    assert result.status == GRANT_ERROR
    assert "受け付けていません" in (result.message or "")
    assert result.granted is False
    assert member.added == []
    assert await _audit_denied_reasons(bot) == ["disabled"]


async def test_grant_denies_and_audits_a_role_add_rejected_by_discord(bot):
    """Bot のロールが下にある・権限が無いときは、成功として扱わず理由ごと残す。"""
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = ForbiddenAddMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)

    result = await cog.grant(member)

    assert result.status == GRANT_ERROR
    assert "「ロールの管理」権限" in (result.message or "")
    assert await _audit_denied_reasons(bot) == ["forbidden"]


async def test_grant_denies_and_audits_a_role_add_that_fails_on_the_discord_side(bot):
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = BrokenAddMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)

    result = await cog.grant(member)

    assert result.status == GRANT_ERROR
    assert "Discord 側のエラー" in (result.message or "")
    assert await _audit_denied_reasons(bot) == ["http_error"]


async def test_grant_fails_closed_when_the_settings_cannot_be_read(bot, monkeypatch):
    """想定外の例外でも付与せず、エラーを返して「想定外」として残す（fail-closed）。"""

    async def broken(*_args, **_kwargs):
        raise RuntimeError("db is gone")

    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    await _post_panel(bot, guild)
    await _enable_audit(bot)
    monkeypatch.setattr(verify_service, "get_settings", broken)

    result = await cog.grant(member)

    assert result.status == GRANT_ERROR
    assert "問題が発生しました" in (result.message or "")
    assert member.added == []
    assert await _audit_denied_reasons(bot) == ["unexpected_error"]


async def test_grant_reports_a_partial_when_the_unverified_role_cannot_be_removed(bot):
    """認証済みロールは付いたが未認証ロールを外せないときは、部分成功として監査に残す。"""
    await _enable_audit(bot)
    cog = _verify_cog(bot)
    guild = build_guild()
    member = ForbiddenRemoveMember(guild, roles=[guild.get_role(UNVERIFIED_ROLE)])
    guild._members[member.id] = member
    await _post_panel(bot, guild, unverified=UNVERIFIED_ROLE)

    result = await cog.grant(member)

    assert result.status == GRANT_PARTIAL
    assert result.granted is True
    assert "外せませんでした" in (result.message or "")
    assert "もう一度押すと" in (result.message or "")
    assert [role.id for role in member.added] == [MEMBER_ROLE]
    cursor = await bot.db.conn.execute("SELECT event_type FROM audit_log_events ORDER BY id")
    rows = await cursor.fetchall()
    await cursor.close()
    assert [row["event_type"] for row in rows] == ["verify_partial"]


def test_grant_embed_explains_a_partial_and_a_generic_error(bot):
    """部分成功は警告、理由の無い失敗は既定の文面で返す（成功と同じ見た目にしない）。"""
    cog = _verify_cog(bot)
    partial = cog.grant_embed(GrantResult(GRANT_PARTIAL, "未認証ロール `未認証` を外せませんでした（Bot の権限）。"))
    assert "未認証ロールを外せませんでした" in (partial.title or "")
    assert partial.description == "未認証ロール `未認証` を外せませんでした（Bot の権限）。"
    assert partial.color == discord.Color.orange()

    minimal = cog.grant_embed(GrantResult(GRANT_PARTIAL))
    assert minimal.description == "サーバーの管理者に連絡してください。"

    error = cog.grant_embed(GrantResult(GRANT_ERROR))
    assert error.title == "認証できませんでした"
    assert error.description == "ロールを付与できませんでした。"
    assert error.color == discord.Color.red()


class BrokenTextChannel(FakeTextChannel):
    """既存パネルの取得で Discord 側のエラーになるチャンネル（一時的な 5xx）。"""

    async def fetch_message(self, message_id: int) -> FakeMessage:
        raise discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")


async def test_panel_press_outside_a_guild_is_refused(bot):
    """DM などサーバー外から押されたパネルは、設定を読む前に断る。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    interaction = _interaction(bot, guild, member)
    interaction.guild = None

    await cog.handle_panel_press(interaction)

    embed = interaction.response.send_message.calls[0]["kwargs"]["embed"]
    assert "サーバー内でのみ" in (embed.description or "")


async def test_on_interaction_ignores_events_other_than_the_math_modal(bot):
    """担当リスナーは計算問題の Modal 提出だけを扱う（ほかの操作に反応しない）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)

    component = _interaction(bot, guild, member)
    component.type = discord.InteractionType.component
    component.data = {"custom_id": "verify:math:answer", "components": []}
    await cog.on_interaction(component)

    other_modal = _modal_interaction(bot, guild, member, "12")
    other_modal.data["custom_id"] = "tickets:panel:text"
    await cog.on_interaction(other_modal)

    missing_input = _modal_interaction(bot, guild, member, "12")
    missing_input.data["components"] = [{"type": 1, "components": []}]
    await cog.on_interaction(missing_input)

    for interaction in (component, other_modal, missing_input):
        assert interaction.response.defer.calls == []
        assert interaction.followup.send.calls == []


async def test_remove_panel_clears_the_registration_when_the_message_is_gone(bot):
    """Discord 側で既に消えているパネルは「消せた」として登録を解除する。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    await _post_panel(bot, guild)
    guild._channels[555] = FakeTextChannel(555)  # メッセージ 999 は無い（NotFound）

    deregistered, problem = await cog.remove_panel(guild)

    assert (deregistered, problem) == (True, None)
    settings = await verify_service.get_settings(bot.db, GUILD)
    assert settings.posted is False
    assert settings.enabled is False


async def test_remove_panel_keeps_the_registration_when_deletion_is_forbidden(bot):
    """消せなかった（権限）ときは登録を残し、権限を直して再実行できるようにする（fail-closed）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    await _post_panel(bot, guild)
    guild._channels[555] = UnreadableTextChannel(555)

    deregistered, problem = await cog.remove_panel(guild)

    assert deregistered is False
    assert "「メッセージの管理」権限" in (problem or "")
    settings = await verify_service.get_settings(bot.db, GUILD)
    assert settings.posted is True
    assert settings.enabled is True


async def test_remove_panel_keeps_the_registration_on_a_discord_error(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    await _post_panel(bot, guild)
    guild._channels[555] = BrokenTextChannel(555)

    deregistered, problem = await cog.remove_panel(guild)

    assert deregistered is False
    assert "Discord 側のエラー" in (problem or "")
    settings = await verify_service.get_settings(bot.db, GUILD)
    assert settings.posted is True


async def test_remove_panel_clears_the_registration_when_the_channel_is_gone(bot):
    """チャンネルごと消えたパネルも、登録は解除して設定し直せるようにする。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    await _post_panel(bot, guild)  # 555 は guild に入れない

    deregistered, problem = await cog.remove_panel(guild)

    assert deregistered is True
    assert "チャンネルが見つかりません" in (problem or "")
    settings = await verify_service.get_settings(bot.db, GUILD)
    assert settings.posted is False


async def test_remove_panel_refuses_a_channel_the_actor_cannot_see(bot):
    """実行者が見えないチャンネルのパネルは消さない（非公開チャンネルの操作を許さない）。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    actor = FakeMember(guild)
    guild._members[actor.id] = actor
    await _post_panel(bot, guild)
    guild._channels[555] = HiddenTextChannel(555)

    deregistered, problem = await cog.remove_panel(guild, actor=actor)

    assert deregistered is False
    assert "見えないチャンネル" in (problem or "")
    settings = await verify_service.get_settings(bot.db, GUILD)
    assert settings.posted is True


# --------------------------------------------------------------------------- #
# Web
# --------------------------------------------------------------------------- #
def _channel(channel_id: int, name: str, *, private: bool = False):
    # Bot が投稿できるか（投稿先の検証は、このキーが True のときだけ通す）。
    return {
        "id": channel_id,
        "name": name,
        "type": "text",
        "private": private,
        "nsfw": False,
        "restricted": False,
        "bot_can_send": True,
    }


# 管理者（ADMINISTRATOR）ではないが「サーバー管理」＋「ロールの管理」を持つギルド。
MANAGER_GUILD = 500
MANAGER_PERMISSIONS = str((1 << 5) | (1 << 28))

SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "channels": [_channel(555, "general"), _channel(556, "mod-log", private=True)],
            "roles": [
                {
                    "id": MEMBER_ROLE,
                    "name": "認証済み",
                    "position": 10,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": UNVERIFIED_ROLE,
                    "name": "未認証",
                    "position": 5,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": DANGEROUS_ROLE,
                    "name": "管理者",
                    "position": 30,
                    "permissions": 8,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": ABOVE_BOT_ROLE,
                    "name": "Botより上",
                    "position": 60,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": QUARANTINE_ROLE,
                    "name": "隔離",
                    "position": 4,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": 13,
                    "name": "認証済み（隔離）",
                    "position": 3,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    # 非公開チャンネルの閲覧が上書きで許可されているロール（未認証の隔離で使う形）。
                    "channel_overwrites": {"556": {"allow": 1024, "private": True}},
                },
                {
                    "id": 14,
                    "name": "上書きで管理",
                    "position": 2,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    # チャンネル権限の上書きで「メッセージの管理」を持つロール（拒否対象）。
                    "channel_overwrites": {"555": {"allow": 8192, "private": False}},
                },
                {
                    "id": 77,
                    "name": "@everyone",
                    "position": 0,
                    "permissions": 0,
                    "managed": False,
                    "is_default": True,
                    "channel_overwrites": {},
                },
            ],
        },
        {
            "id": MANAGER_GUILD,
            "name": "管理とロール",
            "bot_top_role_position": 50,
            "channels": [_channel(555, "general"), _channel(556, "mod-log", private=True)],
            "roles": [
                {
                    "id": MEMBER_ROLE,
                    "name": "認証済み",
                    "position": 10,
                    "permissions": 0,
                    "managed": False,
                    "is_default": False,
                    "channel_overwrites": {},
                },
                {
                    "id": 77,
                    "name": "@everyone",
                    "position": 0,
                    "permissions": 0,
                    "managed": False,
                    "is_default": True,
                    "channel_overwrites": {},
                },
            ],
        },
    ],
    "latency_ms": 5,
}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


class FakeOAuthWithManager(FakeOAuth):
    """管理者ではない「サーバー管理＋ロールの管理」だけを持つギルドを返す。"""

    async def fetch_guilds(self, access_token: str):  # type: ignore[override]
        guilds = await super().fetch_guilds(access_token)
        return [
            *guilds,
            {"id": str(MANAGER_GUILD), "name": "管理とロール", "permissions": MANAGER_PERMISSIONS, "icon": None},
        ]


def _app(path, *, manager: bool = False):
    oauth = FakeOAuthWithManager() if manager else FakeOAuth()
    return create_app(settings=web_settings(path.parent), oauth_client=oauth)


def _redirect_error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


def _form(csrf: str, **overrides) -> dict:
    values = {
        "csrf": csrf,
        "enabled": "1",
        "channel_id": "555",
        "mode": "button",
        "verified_role_id": str(MEMBER_ROLE),
        "unverified_role_id": "",
        "title": "",
        "description": "",
    }
    values.update(overrides)
    return values


async def _settings(path) -> verify_service.VerifySettings:
    database = Database(path)
    await database.connect()
    try:
        return await verify_service.get_settings(database, GUILD)
    finally:
        await database.close()


def test_verify_page_renders_and_explains_the_simple_gate(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.get(f"/guilds/{GUILD}/verify")
        assert response.status_code == 200
        assert "認証パネル（Verify）" in response.text
        assert "簡易ゲート" in response.text
        assert "feature-tabs" in response.text
        # 危険な権限・Bot より上のロールは候補に出さない。
        assert ">@管理者<" not in response.text
        assert ">@Botより上<" not in response.text


def test_verify_page_renders_without_the_bot(seeded):  # noqa: F811
    """Bot 未接続でも画面は開ける（候補が無い・保存は fail-closed で拒否される）。"""
    bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
    try:
        with TestClient(_app(seeded)) as client:
            me = login(client)
            response = client.get(f"/guilds/{GUILD}/verify")
            assert response.status_code == 200
            assert "Bot がこのサーバーに参加していない" in response.text
            save = client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
            assert "Bot がこのサーバーに参加していない" in _redirect_error(save)
            assert asyncio.run(_settings(seeded)).verified_role_id is None
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_verify_page_requires_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/verify").status_code == 403


def test_verify_saves_settings_and_records_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], mode="math", title="認証してください", description="計算問題に答えてね"),
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        settings = asyncio.run(_settings(seeded))
        assert settings.enabled is True
        assert settings.mode == "math"
        assert settings.verified_role_id == MEMBER_ROLE
        assert settings.channel_id == 555
        logs = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert logs and logs[0]["action"] == "verify.update"


def test_verify_rejects_a_dangerous_role(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], verified_role_id=str(DANGEROUS_ROLE)),
            follow_redirects=False,
        )
        assert "危険な権限" in _redirect_error(response)
        assert asyncio.run(_settings(seeded)).verified_role_id is None


def test_verify_rejects_a_role_above_the_bot(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], verified_role_id=str(ABOVE_BOT_ROLE)),
            follow_redirects=False,
        )
        assert "Bot の最上位ロール以上" in _redirect_error(response)


def test_verify_accepts_an_isolation_role_and_warns_about_private_channels(seeded, snapshot):  # noqa: F811
    """未認証の隔離（`@everyone` 拒否＋認証済みロール許可）の構成を保存でき、注意を表示する。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify", data=_form(me["csrf"], verified_role_id="13"), follow_redirects=False
        )
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        assert asyncio.run(_settings(seeded)).verified_role_id == 13
        page = client.get(f"/guilds/{GUILD}/verify").text
        assert "非公開チャンネル（#mod-log）" in page


def test_verify_rejects_a_dangerous_permission_granted_by_a_channel_overwrite(seeded, snapshot):  # noqa: F811
    """危険な権限は、ロール全体ではなくチャンネル権限の上書きで持っていても拒否する。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify", data=_form(me["csrf"], verified_role_id="14"), follow_redirects=False
        )
        assert "危険な権限" in _redirect_error(response)
        assert asyncio.run(_settings(seeded)).verified_role_id is None


def test_grant_role_problem_allows_private_channels_only_when_asked():
    """認証済みロールだけが「非公開チャンネルの閲覧」を許可される（ロールパネル等は従来どおり拒否）。"""
    problem = role_validation.grant_role_problem(SNAPSHOT["guilds"][0], 13, label="認証済みロール")
    assert problem and "非公開チャンネル" in problem
    assert (
        role_validation.grant_role_problem(
            SNAPSHOT["guilds"][0], 13, label="認証済みロール", allow_private_channels=True
        )
        is None
    )
    # 上書きの危険な権限は、許可しても拒否する。
    assert role_validation.grant_role_problem(
        SNAPSHOT["guilds"][0], 14, label="認証済みロール", allow_private_channels=True
    )


def test_verify_rejects_the_quarantine_role_as_unverified(seeded, snapshot):  # noqa: F811
    asyncio.run(_set_quarantine(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], unverified_role_id=str(QUARANTINE_ROLE)),
            follow_redirects=False,
        )
        assert "隔離" in _redirect_error(response)


async def _set_quarantine(path):
    database = Database(path)
    await database.connect()
    try:
        await guild_settings.update_settings(database, GUILD, quarantine_role_id=QUARANTINE_ROLE, dry_run=True)
    finally:
        await database.close()


def test_verify_rejects_a_channel_outside_the_server(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify", data=_form(me["csrf"], channel_id="999999"), follow_redirects=False
        )
        assert "テキストチャンネル" in _redirect_error(response)


def test_verify_rejects_a_guild_without_manage_roles(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        # `MANAGE_GUILD` だけ（`MANAGE_ROLES` なし）の人は画面は開けるが保存は拒否される。
        assert client.get(f"/guilds/{MANAGE_GUILD_ONLY}/verify").status_code == 200
        response = client.post(f"/guilds/{MANAGE_GUILD_ONLY}/verify", data=_form(me["csrf"]), follow_redirects=False)
        assert "ロールの管理" in _redirect_error(response)


def test_verify_rejects_a_stale_form_by_version(seeded, snapshot):  # noqa: F811
    """画面を開いたあとに別の管理者が保存していたら、古い画面の内容で上書きしない。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        stale = asyncio.run(_settings(seeded)).version
        # 別の管理者が先に保存する（世代が変わる）。
        client.post(
            f"/guilds/{GUILD}/verify", data=_form(me["csrf"], version=stale, mode="math"), follow_redirects=False
        )
        # 古い画面（変更前の世代）からの保存は拒否される。
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], version=stale, mode="button", title="古い画面"),
            follow_redirects=False,
        )
        assert "他の操作" in _redirect_error(response)
        settings = asyncio.run(_settings(seeded))
        assert settings.mode == "math"
        assert settings.title == ""


def test_verify_rejects_an_unverified_role_with_private_channel_access(seeded, snapshot):  # noqa: F811
    """外す側の未認証ロールは、非公開チャンネル閲覧の上書きも含めて厳格に扱う。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], unverified_role_id="13"),
            follow_redirects=False,
        )
        assert "非公開チャンネル" in _redirect_error(response)


def test_verify_rejects_an_admin_role_as_unverified(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], unverified_role_id=str(DANGEROUS_ROLE)),
            follow_redirects=False,
        )
        assert "危険な権限" in _redirect_error(response)


def test_verify_rejects_a_reserved_role_as_unverified(seeded, snapshot):  # noqa: F811
    asyncio.run(_set_exempt(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], unverified_role_id=str(UNVERIFIED_ROLE)),
            follow_redirects=False,
        )
        assert "除外ロール" in _redirect_error(response) or "重なって" in _redirect_error(response)


async def _set_exempt(path):
    database = Database(path)
    await database.connect()
    try:
        await guild_settings.update_settings(database, GUILD, exempt_role_ids=[UNVERIFIED_ROLE])
    finally:
        await database.close()


def test_verify_stopping_from_the_web_clears_open_challenges(seeded, snapshot):  # noqa: F811
    """Web で停止したら、停止前に出題した計算問題を無効にする。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"], mode="math"), follow_redirects=False)
        asyncio.run(_start_challenge(seeded))
        assert asyncio.run(_challenge_exists(seeded)) is True
        version = asyncio.run(_settings(seeded)).version
        stop = client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], mode="math", enabled="", version=version),
            follow_redirects=False,
        )
        assert "saved=1" in stop.headers.get("location", "")
        assert asyncio.run(_challenge_exists(seeded)) is False


async def _start_challenge(path):
    database = Database(path)
    await database.connect()
    try:
        await verify_service.start_challenge(database, GUILD, 7)
    finally:
        await database.close()


async def _challenge_exists(path) -> bool:
    database = Database(path)
    await database.connect()
    try:
        return await verify_service.get_challenge(database, GUILD, 7) is not None
    finally:
        await database.close()


def test_verify_keeps_a_stored_unverified_role_that_is_not_a_candidate(seeded, snapshot):  # noqa: F811
    """保存済みの未認証ロールが候補から外れても、欄を空のまま保存しただけで解除しない。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], unverified_role_id=str(UNVERIFIED_ROLE)),
            follow_redirects=False,
        )
        assert asyncio.run(_settings(seeded)).unverified_role_id == UNVERIFIED_ROLE
        version = asyncio.run(_settings(seeded)).version
        # 保存済みロールを候補外（危険な権限へ変更）にする。
        asyncio.run(_make_dangerous(seeded))
        page = client.get(f"/guilds/{GUILD}/verify").text
        assert "候補外" in page
        client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(me["csrf"], verified_role_id=str(MEMBER_ROLE), unverified_role_id="", version=version),
            follow_redirects=False,
        )
        # 欄を空のまま保存しても、いまの設定（候補外のロール）は残る。
        assert asyncio.run(_settings(seeded)).unverified_role_id == DANGEROUS_ROLE
        # 「未認証ロールを使わない」を選んだときだけ解除する。
        client.post(
            f"/guilds/{GUILD}/verify",
            data=_form(
                me["csrf"],
                verified_role_id=str(MEMBER_ROLE),
                unverified_role_id="none",
                version=asyncio.run(_settings(seeded)).version,
            ),
            follow_redirects=False,
        )
        assert asyncio.run(_settings(seeded)).unverified_role_id is None


async def _make_dangerous(path):
    """保存済みの未認証ロールを、候補から外れるロール（危険な権限）へ変える。"""
    database = Database(path)
    await database.connect()
    try:
        await database.write(
            "UPDATE verify_settings SET unverified_role_id = ? WHERE guild_id = ?", (DANGEROUS_ROLE, GUILD)
        )
    finally:
        await database.close()


def test_verify_requires_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(f"/guilds/{GUILD}/verify", data=_form("wrong"), follow_redirects=False)
        assert response.status_code == 403


def test_verify_panel_publish_requires_the_bot(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        response = client.post(f"/guilds/{GUILD}/verify/panel", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "Bot が起動していない" in _redirect_error(response)


def test_verify_panel_publish_uses_the_bot_action_runner(seeded, snapshot):  # noqa: F811
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"ok": True, "message_id": 4242, "channel_id": 555, "created": True}

    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        bot_bridge.set_action_runner(runner)
        response = client.post(f"/guilds/{GUILD}/verify/panel", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert response.status_code == 302
        assert "saved=panel" in response.headers["location"]
        actions = [entry["action"] for entry in client.get(f"/api/guilds/{GUILD}/audit-logs").json()]
        assert "verify.publish" in actions
    assert [name for name, _ in calls] == ["verify.publish"]
    assert calls[0][1]["guild_id"] == GUILD


def test_verify_panel_publish_reports_bot_failures(seeded, snapshot):  # noqa: F811
    async def runner(name: str, payload: dict) -> dict:
        return {"ok": False, "reason": "Bot のロールが対象より下にあります。"}

    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        bot_bridge.set_action_runner(runner)
        response = client.post(f"/guilds/{GUILD}/verify/panel", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "Bot のロールが対象より下" in _redirect_error(response)


def test_verify_panel_delete_uses_the_bot_and_clears_the_registration(seeded, snapshot):  # noqa: F811
    calls: list[str] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append(name)
        return {"ok": True}

    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        bot_bridge.set_action_runner(runner)
        response = client.post(f"/guilds/{GUILD}/verify/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert response.status_code == 302
        assert "deleted=1" in response.headers["location"]
    assert calls == ["verify.delete"]


def test_verify_panel_delete_reports_a_message_failure_separately(seeded, snapshot):  # noqa: F811
    async def runner(name: str, payload: dict) -> dict:
        return {"ok": True, "warning": "Bot に「メッセージの管理」権限がないため、パネルを削除できませんでした。"}

    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        bot_bridge.set_action_runner(runner)
        response = client.post(f"/guilds/{GUILD}/verify/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert response.status_code == 302
        location = unquote(response.headers["location"])
        assert "deleted=1" in location
        assert "メッセージの管理" in location
        actions = [entry["action"] for entry in client.get(f"/api/guilds/{GUILD}/audit-logs").json()]
        assert "verify.delete" in actions


async def _settings_for(path, guild_id: int) -> verify_service.VerifySettings:
    database = Database(path)
    await database.connect()
    try:
        return await verify_service.get_settings(database, guild_id)
    finally:
        await database.close()


async def _seed_manager_settings(path):
    database = Database(path)
    await database.connect()
    try:
        await verify_service.save_settings(
            database,
            MANAGER_GUILD,
            mode="button",
            verified_role_id=MEMBER_ROLE,
            channel_id=555,
            enabled=True,
        )
        await verify_service.set_panel_message(database, MANAGER_GUILD, message_id=777, posted_channel_id=556)
    finally:
        await database.close()


def test_verify_private_channel_operations_need_an_administrator(seeded, snapshot):  # noqa: F811
    """非公開チャンネルのパネルは、Web からは管理者（全チャンネルを見られる人）だけが操作できる。"""
    asyncio.run(_seed_manager_settings(seeded))
    with TestClient(_app(seeded, manager=True)) as client:
        me = login(client)
        version = asyncio.run(_settings_for(seeded, MANAGER_GUILD)).version
        # 保存自体は「サーバー管理＋ロールの管理」でもできる（ロールは変えない）。
        bot_bridge.set_action_runner(_never_called)
        response = client.post(
            f"/guilds/{MANAGER_GUILD}/verify",
            data=_form(me["csrf"], channel_id="556", verified_role_id=str(MEMBER_ROLE), version=version),
            follow_redirects=False,
        )
        assert "saved=1" in response.headers.get("location", "")
        publish = client.post(
            f"/guilds/{MANAGER_GUILD}/verify/panel", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "管理者（Administrator）" in _redirect_error(publish)
        delete = client.post(
            f"/guilds/{MANAGER_GUILD}/verify/delete", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "管理者（Administrator）" in _redirect_error(delete)
        bot_bridge.set_action_runner(None)


async def _never_called(name: str, payload: dict) -> dict:  # pragma: no cover - 呼ばれたら失敗
    raise AssertionError("非公開チャンネルへの操作で Bot を呼んではいけません")


def test_verify_refuses_to_move_a_panel_out_of_a_private_channel_as_a_manager(seeded, snapshot):  # noqa: F811
    """移動すると旧パネルを消すため、移動元（非公開）も確認する。管理者以外は拒否。"""
    asyncio.run(_seed_manager_settings(seeded))
    with TestClient(_app(seeded, manager=True)) as client:
        me = login(client)
        version = asyncio.run(_settings_for(seeded, MANAGER_GUILD)).version
        # 投稿先を公開チャンネルへ移す（移動元は非公開の 556）。
        client.post(
            f"/guilds/{MANAGER_GUILD}/verify",
            data=_form(me["csrf"], channel_id="555", verified_role_id=str(MEMBER_ROLE), version=version),
            follow_redirects=False,
        )
        response = client.post(
            f"/guilds/{MANAGER_GUILD}/verify/panel", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "いまのパネル" in _redirect_error(response) or "管理者（Administrator）" in _redirect_error(response)


def test_verify_refuses_a_delete_when_the_channel_cannot_be_verified(seeded, snapshot):  # noqa: F811
    """チャンネルを確認できない（スナップショット外）ときは、非管理者の削除を拒否する。"""
    asyncio.run(_seed_manager_settings(seeded))

    async def runner(name: str, payload: dict) -> dict:  # pragma: no cover - 呼ばれたら失敗
        raise AssertionError("確認できないチャンネルの削除で Bot を呼んではいけません")

    with TestClient(_app(seeded, manager=True)) as client:
        me = login(client)
        bot_bridge.set_action_runner(runner)
        bot_bridge.set_snapshot({"ready": True, "guilds": [], "latency_ms": 5})
        response = client.post(
            f"/guilds/{MANAGER_GUILD}/verify/delete", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "確認できません" in _redirect_error(response)
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot(SNAPSHOT)


def test_verify_panel_delete_works_without_the_bot(seeded, snapshot):  # noqa: F811
    """Bot が止まっていても登録は解除でき、Discord の投稿が残ることを画面・監査で区別する。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        asyncio.run(_mark_posted(seeded))
        response = client.post(f"/guilds/{GUILD}/verify/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert response.status_code == 302
        assert "deleted=offline" in response.headers["location"]
        page = client.get(f"/guilds/{GUILD}/verify?deleted=offline").text
        assert "登録を解除" in page
        actions = client.get(f"/api/guilds/{GUILD}/audit-logs").json()
        assert actions and actions[0]["action"] == "verify.delete"
        assert "登録を解除" in " ".join(actions[0]["detail"]["changes"])
    settings = asyncio.run(_settings(seeded))
    assert settings.posted is False
    assert settings.enabled is False


async def _mark_posted(path):
    database = Database(path)
    await database.connect()
    try:
        await verify_service.set_panel_message(database, GUILD, message_id=999, posted_channel_id=555)
    finally:
        await database.close()


def test_verify_panel_delete_keeps_the_registration_when_the_message_cannot_be_deleted(seeded, snapshot):  # noqa: F811
    """削除の権限が無いときは登録を残し、もう一度実行できるようにする。"""

    async def runner(name: str, payload: dict) -> dict:
        return {"ok": False, "reason": "Bot に「メッセージの管理」権限がないため、パネルを削除できませんでした。"}

    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        asyncio.run(_mark_posted(seeded))
        bot_bridge.set_action_runner(runner)
        response = client.post(f"/guilds/{GUILD}/verify/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert "メッセージの管理" in _redirect_error(response)
    assert asyncio.run(_settings(seeded)).posted is True


# --------------------------------------------------------------------------- #
# 役割の重なり（予約ロール × 認証パネル）
# --------------------------------------------------------------------------- #
async def test_verify_role_cannot_overlap_with_a_reserved_role(db):
    await guild_settings.update_settings(db, GUILD, admin_role_ids=[MEMBER_ROLE])
    problem = await role_conflicts.conflict_problem(db, GUILD, "verify_role_ids", [MEMBER_ROLE])
    assert problem and "管理者/Mod" in problem
    # 認証パネルのロールとロールパネルのロール（どちらも配布ロール）の重なりは許可する。
    assert role_validation.overlap_problem({"panel_role_ids": [5], "verify_role_ids": [5]}) is None
