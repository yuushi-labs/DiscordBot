"""認証パネル（Verify）のテスト。

- `services/verify`: 設定の保存・同時編集の検出・計算問題の作成と照合
- `cogs/verify`: 危険な権限／Bot 階層／Bot ユーザー／ロール削除済みの拒否、fail-closed、
  二重付与の防止（冪等）、未認証ロールの剥奪、再起動（再ロード）後の永続 View・Modal、監査ログ
- Web: 画面・保存（危険な権限・階層・予約ロール・チャンネル上書きの拒否）・CSRF・権限・
  パネルの送信/削除（`bot_bridge`）・監査ログ
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import unquote

import discord
import pytest
from fastapi.testclient import TestClient

from cogs.verify import GRANT_ALREADY, GRANT_ERROR, GRANT_OK, panel_embed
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
    posted = await verify_service.set_panel_message(db, 1, message_id=999, channel_id=555)
    assert posted is not None and posted.posted is True
    cleared = await verify_service.set_panel_message(db, 1, message_id=None, channel_id=None)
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
    challenge = await verify_service.create_challenge(db, 1, 7)
    assert (await verify_service.submit_answer(db, 1, 7, "999999"))[0] == "wrong"
    assert (await verify_service.submit_answer(db, 1, 7, "999999"))[0] == "wrong"
    # 3 回目で上限に達し、出題は消える（押し直しが必要）。
    assert (await verify_service.submit_answer(db, 1, 7, "999999"))[0] == "locked"
    assert await verify_service.get_challenge(db, 1, 7) is None
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "missing"


async def test_submit_answer_accepts_a_correct_answer_once(db):
    challenge = await verify_service.create_challenge(db, 1, 7)
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "ok"
    assert await verify_service.get_challenge(db, 1, 7) is None
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "missing"


async def test_submit_answer_rejects_an_expired_question(db):
    from datetime import UTC, datetime, timedelta

    past = datetime.now(UTC) - timedelta(seconds=verify_service.CHALLENGE_TTL_SECONDS + 5)
    challenge = await verify_service.create_challenge(db, 1, 7, now=past)
    assert (await verify_service.submit_answer(db, 1, 7, challenge.answer))[0] == "expired"
    assert await verify_service.get_challenge(db, 1, 7) is None


async def test_challenges_are_separate_per_user_and_guild(db):
    first = await verify_service.create_challenge(db, 1, 7)
    second = await verify_service.create_challenge(db, 2, 7)
    assert (await verify_service.submit_answer(db, 1, 7, first.answer))[0] == "ok"
    # 別ギルドの出題は消えていない。
    assert await verify_service.get_challenge(db, 2, 7) is not None
    await verify_service.clear_guild_challenges(db, 2)
    assert await verify_service.get_challenge(db, 2, 7) is None
    assert second.guild_id == 2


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

    async def fetch_member(self, member_id: int) -> FakeMember:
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


async def _post_panel(bot, guild: FakeGuild, *, mode: str = "button", unverified: int | None = None):
    await verify_service.save_settings(
        bot.db,
        guild.id,
        mode=mode,
        verified_role_id=MEMBER_ROLE,
        unverified_role_id=unverified,
        channel_id=555,
        enabled=True,
    )
    return await verify_service.set_panel_message(bot.db, guild.id, message_id=999, channel_id=555)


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
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=DANGEROUS_ROLE, enabled=True)
    status, problem = await cog.grant(member, settings)
    assert status == GRANT_ERROR
    assert "危険な権限" in (problem or "")
    assert member.added == []


async def test_grant_refuses_a_role_above_the_bot(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=ABOVE_BOT_ROLE, enabled=True)
    status, problem = await cog.grant(member, settings)
    assert status == GRANT_ERROR
    assert "Bot のロール" in (problem or "") or "上にある" in (problem or "")
    assert member.added == []


async def test_grant_refuses_a_reserved_role(bot):
    """管理者/Mod ロールに指定されているロールは配らない（予約ロールとの重なり）。"""
    await guild_settings.update_settings(bot.db, GUILD, admin_role_ids=[MEMBER_ROLE])
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, enabled=True)
    status, problem = await cog.grant(member, settings)
    assert status == GRANT_ERROR
    assert "管理者/Mod" in (problem or "")
    assert member.added == []


async def test_grant_fails_closed_when_the_role_was_deleted(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=404, enabled=True)
    status, problem = await cog.grant(member, settings)
    assert status == GRANT_ERROR
    assert "見つかりません" in (problem or "")
    assert member.added == []


async def test_grant_fails_closed_when_the_member_cannot_be_loaded(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    # ギルドのメンバー一覧に居らず、fetch_member も失敗する（退出直後など）。
    member = FakeMember(guild)
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, enabled=True)
    status, problem = await cog.grant(member, settings)
    assert status == GRANT_ERROR
    assert "メンバー情報" in (problem or "")
    assert member.added == []


async def test_grant_is_idempotent_when_already_verified(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    already = guild.get_role(MEMBER_ROLE)
    assert already is not None
    member = FakeMember(guild, roles=[already])
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, enabled=True)
    status, problem = await cog.grant(member, settings)
    assert status == GRANT_ALREADY
    assert problem is None
    assert member.added == []


async def test_grant_refuses_bot_accounts(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, bot=True)
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, enabled=True)
    status, problem = await cog.grant(member, settings)
    assert status == GRANT_ERROR
    assert "Bot" in (problem or "")
    assert member.added == []


async def test_grant_adds_the_verified_role_and_removes_the_unverified_role(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    unverified = guild.get_role(UNVERIFIED_ROLE)
    assert unverified is not None
    member = FakeMember(guild, roles=[unverified])
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(
        guild_id=GUILD,
        verified_role_id=MEMBER_ROLE,
        unverified_role_id=UNVERIFIED_ROLE,
        enabled=True,
    )
    status, problem = await cog.grant(member, settings)
    assert (status, problem) == (GRANT_OK, None)
    assert [role.id for role in member.added] == [MEMBER_ROLE]
    assert [role.id for role in member.removed] == [UNVERIFIED_ROLE]


async def test_grant_never_removes_the_quarantine_role(bot):
    await guild_settings.update_settings(bot.db, GUILD, quarantine_role_id=UNVERIFIED_ROLE, dry_run=True)
    cog = _verify_cog(bot)
    guild = build_guild()
    unverified = guild.get_role(UNVERIFIED_ROLE)
    member = FakeMember(guild, roles=[unverified])
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(
        guild_id=GUILD,
        verified_role_id=MEMBER_ROLE,
        unverified_role_id=UNVERIFIED_ROLE,
        enabled=True,
    )
    status, _ = await cog.grant(member, settings)
    assert status == GRANT_OK
    assert member.removed == []


async def test_idempotent_press_does_not_add_the_role_twice(bot):
    """連打（同じ人が同時に 2 回押す）でも付与は 1 回だけ。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild)
    guild._members[member.id] = member
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, enabled=True)
    results = await asyncio.gather(cog.grant(member, settings), cog.grant(member, settings))
    assert sorted(status for status, _ in results) == [GRANT_ALREADY, GRANT_OK]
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
    assert "認証が完了しました" in submit.response.send_message.calls[0]["kwargs"]["embed"].title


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
    assert "答えが違います" in submit.response.send_message.calls[0]["kwargs"]["embed"].title


async def test_math_modal_survives_a_restart(bot):
    """固定 custom_id の Modal が登録済みで、再ロードしても受け付ける（再起動相当）。"""
    store = bot._connection._view_store
    registered = store._modals.get("verify:math:answer")
    assert type(registered).__name__ == "MathVerifyModal"
    assert registered.timeout is None
    await bot.reload_extension("cogs.verify")
    reloaded = bot._connection._view_store._modals.get("verify:math:answer")
    assert type(reloaded).__name__ == "MathVerifyModal"
    assert reloaded.custom_id == "verify:math:answer"
    assert {view.__class__.__name__ for view in bot.persistent_views} >= {"VerifyPanelView"}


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
    settings = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=MEMBER_ROLE, enabled=True)
    await cog.grant(member, settings)
    dangerous = verify_service.VerifySettings(guild_id=GUILD, verified_role_id=DANGEROUS_ROLE, enabled=True)
    await cog.grant(member, dangerous)
    config = await audit_service.get_config(bot.db, GUILD)
    events = []
    cursor = await bot.db.conn.execute("SELECT event_type, detail FROM audit_log_events ORDER BY id")
    for row in await cursor.fetchall():
        events.append((row["event_type"], row["detail"]))
    await cursor.close()
    assert config.enabled is True
    assert [event[0] for event in events] == ["verify_success", "verify_denied"]
    assert "危険な権限" in events[1][1]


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


# --------------------------------------------------------------------------- #
# Web
# --------------------------------------------------------------------------- #
def _channel(channel_id: int, name: str, *, private: bool = False):
    return {"id": channel_id, "name": name, "type": "text", "private": private, "nsfw": False, "restricted": False}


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
        }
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


def _app(path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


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


def test_verify_panel_delete_works_without_the_bot(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(f"/guilds/{GUILD}/verify", data=_form(me["csrf"]), follow_redirects=False)
        response = client.post(f"/guilds/{GUILD}/verify/delete", data={"csrf": me["csrf"]}, follow_redirects=False)
        assert response.status_code == 302
        assert "deleted=1" in response.headers["location"]
    settings = asyncio.run(_settings(seeded))
    assert settings.posted is False
    assert settings.enabled is False


# --------------------------------------------------------------------------- #
# 役割の重なり（予約ロール × 認証パネル）
# --------------------------------------------------------------------------- #
async def test_verify_role_cannot_overlap_with_a_reserved_role(db):
    await guild_settings.update_settings(db, GUILD, admin_role_ids=[MEMBER_ROLE])
    problem = await role_conflicts.conflict_problem(db, GUILD, "verify_role_ids", [MEMBER_ROLE])
    assert problem and "管理者/Mod" in problem
    # 認証パネルのロールとロールパネルのロール（どちらも配布ロール）の重なりは許可する。
    assert role_validation.overlap_problem({"panel_role_ids": [5], "verify_role_ids": [5]}) is None
