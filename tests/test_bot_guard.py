"""不正な Bot 追加・外部 Bot/Webhook 監視（`bot_guard`）の設定・判定・Cog 連携テスト。"""

from __future__ import annotations

import types
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import discord
import pytest

from services import bot_guard, detections, guild_settings, tuning

GUILD = 99
BOT_ID = 200000000000000001
ACTOR = 300000000000000001
OWNER = 300000000000000009
LOG_CHANNEL = 555
EXEMPT_ROLE = 777


# --- 偽の Discord オブジェクト（Discord へは接続しない） --------------------


class FakeRole:
    def __init__(
        self,
        role_id: int = 1,
        *,
        position: int = 1,
        permissions: discord.Permissions | None = None,
        default: bool = False,
        managed: bool = False,
    ) -> None:
        self.id = role_id
        self.position = position
        self.permissions = permissions or discord.Permissions.none()
        self.managed = managed
        self._default = default

    def is_default(self) -> bool:
        return self._default


class FakeMember:
    def __init__(
        self,
        *,
        member_id: int,
        guild: FakeGuild,
        bot: bool = False,
        top_position: int = 1,
        guild_permissions: discord.Permissions | None = None,
        roles: list[FakeRole] | None = None,
    ) -> None:
        self.id = member_id
        self.bot = bot
        self.guild = guild
        self.top_role = FakeRole(position=top_position)
        self.roles = roles or []
        self.guild_permissions = guild_permissions or discord.Permissions.none()
        self.name = f"user{member_id}"
        self.mention = f"<@{member_id}>"
        self.kicked = False
        self.banned = False
        self.timeouts: list[object] = []
        self.removed_roles: list[list[FakeRole]] = []
        self.dms: list[discord.Embed] = []
        self.joined_at: datetime | None = None
        self.timed_out_until: datetime | None = None
        self.remove_error_ids: set[int] = set()

    def __str__(self) -> str:
        return f"{self.name}#0001"

    async def kick(self, *, reason: str | None = None) -> None:
        self.kicked = True

    async def ban(self, *, reason: str | None = None, delete_message_days: int = 0) -> None:
        self.banned = True

    async def timeout(self, duration: object, *, reason: str | None = None) -> None:
        self.timeouts.append(duration)

    async def remove_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        for role in roles:
            if role.id in self.remove_error_ids:
                raise discord.HTTPException(
                    types.SimpleNamespace(status=500, reason="Server Error"), "cannot remove role"
                )
            self.removed_roles.append([role])

    async def send(self, *, embed: discord.Embed, allowed_mentions: object = None) -> None:
        self.dms.append(embed)


class FakePartialMessage:
    def __init__(self, channel: FakeChannel, message_id: int) -> None:
        self.channel = channel
        self.id = message_id

    async def delete(self) -> None:
        self.channel.deleted_ids.append(self.id)


class FakeChannel:
    def __init__(self, channel_id: int = 11) -> None:
        self.id = channel_id
        self.parent_id = None
        self.mention = f"<#{channel_id}>"
        self.fetch_result: object | None = None
        self.fetch_error: BaseException | None = None
        self.fetch_calls = 0
        self.deleted_ids: list[int] = []

    def permissions_for(self, member: object) -> discord.Permissions:
        return discord.Permissions(manage_messages=True, manage_webhooks=True)

    def get_partial_message(self, message_id: int) -> FakePartialMessage:
        return FakePartialMessage(self, message_id)

    async def fetch_message(self, message_id: int) -> object:
        self.fetch_calls += 1
        if self.fetch_error is not None:
            raise self.fetch_error
        if self.fetch_result is None:
            raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "unknown message")
        return self.fetch_result


class FakeAuditIterator:
    def __init__(self, entries: list[types.SimpleNamespace]) -> None:
        self._iterator = iter(entries)

    def __aiter__(self) -> FakeAuditIterator:
        return self

    async def __anext__(self) -> types.SimpleNamespace:
        try:
            return next(self._iterator)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class FakeGuild:
    def __init__(self, *, owner_id: int = OWNER) -> None:
        self.id = GUILD
        self.name = "永山テストサーバー"
        self.owner_id = owner_id
        self.vanity_url_code = None
        self.entries: list[types.SimpleNamespace] = []
        self.members: dict[int, FakeMember] = {}
        self.channels: dict[int, FakeChannel] = {}
        self.me = FakeMember(
            member_id=999,
            guild=self,
            bot=True,
            top_position=10,
            guild_permissions=discord.Permissions(administrator=True),
        )

    def get_member(self, member_id: int) -> FakeMember | None:
        return self.members.get(member_id)

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        if channel_id in self.channels:
            return self.channels[channel_id]
        return FakeChannel() if channel_id == LOG_CHANNEL else None

    def audit_logs(self, *, limit: int = 10, action: object = None) -> FakeAuditIterator:
        return FakeAuditIterator(self.entries)

    async def invites(self) -> list[object]:
        return []


class FakeWebhook:
    def __init__(self, *, guild_id: int, webhook_id: int) -> None:
        self.guild_id = guild_id
        self.id = webhook_id
        self.deleted = False

    async def delete(self, *, reason: str | None = None) -> None:
        self.deleted = True


def _entry(*, user: object, target_id: int, age_seconds: int = 5) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        action=discord.AuditLogAction.bot_add,
        user=user,
        target=types.SimpleNamespace(id=target_id),
        created_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
    )


def _edit_payload(before: object, after: object) -> types.SimpleNamespace:
    """`on_raw_message_edit` の payload（discord.py 2.4 相当。`message` 属性は持たない）。"""
    return types.SimpleNamespace(
        guild_id=GUILD,
        channel_id=after.channel.id,
        message_id=after.id,
        data={"author": {"bot": True}},
        cached_message=before,
    )


def _message(
    guild: FakeGuild,
    *,
    author: FakeMember,
    content: str = "",
    webhook_id: int | None = None,
    everyone: bool = False,
    message_id: int = 500,
    embeds: list[object] | None = None,
) -> object:
    message = types.SimpleNamespace(
        id=message_id,
        guild=guild,
        author=author,
        content=content,
        webhook_id=webhook_id,
        channel=FakeChannel(),
        mentions=[],
        role_mentions=[],
        mention_everyone=everyone,
        embeds=embeds or [],
        deleted=False,
    )

    async def delete() -> None:
        message.deleted = True

    message.delete = delete
    message.channel.fetch_result = message
    guild.channels[message.channel.id] = message.channel
    return message


async def _enable(db, **fields) -> None:
    base = {"anti_bot_add_enabled": True, "dry_run": False, "log_channel_id": LOG_CHANNEL}
    base.update(fields)
    await guild_settings.update_settings(db, GUILD, **base)


def _capture_logs(cog) -> list[discord.Embed]:
    logs: list[discord.Embed] = []

    async def capture(guild: object, settings: object, embed: discord.Embed) -> bool:
        logs.append(embed)
        return True

    cog._send_guard_log = capture
    return logs


# --- 正規の Bot 追加は止めない（①） ------------------------------------------


async def test_owner_admin_and_exempt_role_bot_adds_are_allowed(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db, exempt_role_ids=[EXEMPT_ROLE])
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)

    guild = FakeGuild()
    owner = FakeMember(member_id=OWNER, guild=guild)
    admin = FakeMember(member_id=ACTOR, guild=guild, guild_permissions=discord.Permissions(administrator=True))
    exempt = FakeMember(member_id=ACTOR + 1, guild=guild, roles=[FakeRole(EXEMPT_ROLE)])
    guild.members = {OWNER: owner, ACTOR: admin, ACTOR + 1: exempt}

    for index, actor in enumerate((owner, admin, exempt)):
        new_bot = FakeMember(member_id=BOT_ID + index, guild=guild, bot=True)
        guild.entries = [_entry(user=actor, target_id=new_bot.id)]
        await cog.on_member_join(new_bot)
        assert new_bot.kicked is False and new_bot.banned is False
        assert actor.timeouts == []

    assert logs == []
    assert await detections.recent(db, guild_id=GUILD) == []


async def test_allowed_bot_and_disabled_feature_are_ignored(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)

    # 既定（OFF）では何も起きない。
    guild = FakeGuild()
    actor = FakeMember(member_id=ACTOR, guild=guild)
    guild.members = {ACTOR: actor}
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = [_entry(user=actor, target_id=BOT_ID)]
    await cog.on_member_join(new_bot)
    assert new_bot.kicked is False

    # ON でも許可リスト入りの Bot は通す。
    await _enable(db, allowed_bot_ids=[BOT_ID])
    await cog.on_member_join(new_bot)
    assert new_bot.kicked is False
    assert actor.timeouts == []


# --- 許可外の Bot 追加は Bot を止めて実行者を処置する（②） --------------------


async def test_unauthorized_bot_add_kicks_bot_and_times_out_actor(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db)
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)

    guild = FakeGuild()
    actor = FakeMember(member_id=ACTOR, guild=guild)
    guild.members = {ACTOR: actor}
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = [_entry(user=actor, target_id=BOT_ID)]

    await cog.on_member_join(new_bot)

    assert new_bot.kicked is True
    assert new_bot.banned is False
    assert len(actor.timeouts) == 1
    assert actor.dms, "実行者へ処罰内容の DM を送る"
    assert logs and "不正な Bot 追加" in logs[0].title
    rows = await detections.recent(db, guild_id=GUILD)
    assert rows and rows[0].rule == "antibot:bot_add"
    assert "bot_kick" in rows[0].action and "actor_timeout" in rows[0].action


async def test_unauthorized_bot_add_without_audit_actor_stops_bot_only(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db)
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)

    guild = FakeGuild()
    actor = FakeMember(member_id=ACTOR, guild=guild)
    guild.members = {ACTOR: actor}
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = []  # 監査ログから実行者を特定できない

    await cog.on_member_join(new_bot)

    assert new_bot.kicked is True
    assert actor.timeouts == []  # 推測で誰かを処罰しない
    assert actor.dms == []
    assert logs and "不明" in str(logs[0].to_dict())


async def test_unauthorized_bot_readd_bans_bot_and_strips_only_dangerous_roles(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)

    guild = FakeGuild()
    dangerous = FakeRole(11, position=2, permissions=discord.Permissions(kick_members=True))
    managed = FakeRole(14, position=1, permissions=discord.Permissions(manage_roles=True), managed=True)
    harmless = FakeRole(12, position=1)
    above_bot = FakeRole(13, position=20, permissions=discord.Permissions(ban_members=True))
    actor = FakeMember(member_id=ACTOR, guild=guild, roles=[dangerous, managed, harmless, above_bot])
    guild.members = {ACTOR: actor}
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = [_entry(user=actor, target_id=BOT_ID)]

    # 1 回目はキック、同じ Bot の再追加は BAN。
    await cog.on_member_join(new_bot)
    assert new_bot.kicked is True
    second = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    await cog.on_member_join(second)

    assert second.banned is True
    assert len(actor.removed_roles) == 1
    removed = {role.id for role in actor.removed_roles[0]}
    assert removed == {11}  # 危険権限かつ Bot より下位だけを外す（一覧の丸ごと置き換えはしない）


async def test_dry_run_only_logs_without_kicking(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db, dry_run=True)
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)

    guild = FakeGuild()
    actor = FakeMember(member_id=ACTOR, guild=guild)
    guild.members = {ACTOR: actor}
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = [_entry(user=actor, target_id=BOT_ID)]

    await cog.on_member_join(new_bot)

    assert new_bot.kicked is False
    assert actor.timeouts == []
    assert logs and "お試し監視" in logs[0].title
    rows = await detections.recent(db, guild_id=GUILD)
    assert rows and rows[0].dry_run is True
    assert rows[0].action.startswith("dry_run:")
    assert "bot_kick" in rows[0].action


# --- 外部 Bot・Webhook の投稿監視（③） --------------------------------------


async def test_allowed_webhook_and_normal_bot_message_are_kept(bot, db):
    await _enable(db, bot_webhook_guard_enabled=True, allowed_webhook_ids=[900])
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    webhook_author = FakeMember(member_id=901, guild=guild, bot=True)
    bot_author = FakeMember(member_id=BOT_ID, guild=guild, bot=True)

    allowed = _message(guild, author=webhook_author, content="discord.gg/other", webhook_id=900, message_id=500)
    await cog.on_message(allowed)
    assert allowed.deleted is False

    # 許可リスト外の Webhook でも、強いシグナルが無い投稿は消さない。
    quiet = _message(guild, author=webhook_author, content="GitHub: 1 new commit", webhook_id=901, message_id=501)
    await cog.on_message(quiet)
    assert quiet.deleted is False

    allowed_bot = _message(guild, author=bot_author, content="discord.gg/other", message_id=502)
    await guild_settings.update_settings(db, GUILD, allowed_bot_ids=[BOT_ID])
    await cog.on_message(allowed_bot)
    assert allowed_bot.deleted is False


async def test_disallowed_webhook_invite_and_everyone_are_deleted(bot, db):
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)

    invite = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=500)
    await cog.on_message(invite)
    assert invite.deleted is True

    everyone = _message(guild, author=author, content="緊急のお知らせ", webhook_id=901, everyone=True, message_id=501)
    await cog.on_message(everyone)
    assert everyone.deleted is True

    assert len(logs) == 2
    rows = await detections.recent(db, guild_id=GUILD)
    assert {row.rule for row in rows} == {"botguard:invite", "botguard:everyone"}


async def test_webhook_is_deleted_only_after_repeat_violation(bot, db):
    await _enable(db, bot_webhook_guard_enabled=True, webhook_auto_delete_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    webhook = FakeWebhook(guild_id=GUILD, webhook_id=901)
    bot.fetch_webhook = AsyncMock(return_value=webhook)

    first = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=500)
    await cog.on_message(first)
    assert first.deleted is True
    assert webhook.deleted is False  # 1 回目は投稿の削除だけ

    second = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=501)
    await cog.on_message(second)
    assert second.deleted is True
    assert webhook.deleted is True


async def test_webhook_auto_delete_is_off_by_default(bot, db):
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    webhook = FakeWebhook(guild_id=GUILD, webhook_id=901)
    bot.fetch_webhook = AsyncMock(return_value=webhook)

    for index in range(2):
        await cog.on_message(
            _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=600 + index)
        )

    assert webhook.deleted is False


async def test_exempt_channel_and_dry_run_keep_messages(bot, db):
    await _enable(db, bot_webhook_guard_enabled=True, bot_guard_exempt_channel_ids=[11], dry_run=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)

    exempt = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=500)
    await cog.on_message(exempt)
    assert exempt.deleted is False

    await guild_settings.update_settings(db, GUILD, bot_guard_exempt_channel_ids=[])
    dry = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=501)
    await cog.on_message(dry)
    assert dry.deleted is False
    rows = await detections.recent(db, guild_id=GUILD)
    assert rows and rows[0].action.startswith("dry_run")
    assert "delete" in rows[0].action


# --- 設定・純粋関数 ---------------------------------------------------------


async def test_settings_default_off_and_store_lists(db):
    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.anti_bot_add_enabled is False
    assert settings.bot_webhook_guard_enabled is False
    assert settings.webhook_auto_delete_enabled is False
    assert settings.allowed_bot_ids == []
    assert settings.allowed_webhook_ids == []
    assert settings.bot_guard_exempt_channel_ids == []

    saved = await guild_settings.update_settings(
        db,
        GUILD,
        anti_bot_add_enabled=True,
        allowed_bot_ids=[BOT_ID],
        bot_guard_exempt_channel_ids=[11, 12],
    )
    assert saved.anti_bot_add_enabled is True
    assert saved.allowed_bot_id_set == {BOT_ID}
    assert saved.bot_guard_exempt_channel_set == {11, 12}

    with pytest.raises(ValueError):
        await guild_settings.update_settings(db, GUILD, allowed_bot_ids="1234")


def test_trusted_actor_requires_a_known_actor():
    assert (
        bot_guard.is_trusted_actor(
            actor_id=None,
            guild_owner_id=OWNER,
            has_manage_guild=True,
            has_administrator=True,
            role_ids=[],
            admin_role_ids=[],
            exempt_role_ids=[],
        )
        is False
    )
    assert (
        bot_guard.is_trusted_actor(
            actor_id=ACTOR,
            guild_owner_id=OWNER,
            has_manage_guild=True,
            has_administrator=False,
            role_ids=[],
            admin_role_ids=[],
            exempt_role_ids=[],
        )
        is True
    )
    assert (
        bot_guard.is_trusted_actor(
            actor_id=ACTOR,
            guild_owner_id=OWNER,
            has_manage_guild=False,
            has_administrator=False,
            role_ids=[EXEMPT_ROLE],
            admin_role_ids=[],
            exempt_role_ids=[EXEMPT_ROLE],
        )
        is True
    )
    assert (
        bot_guard.is_trusted_actor(
            actor_id=ACTOR,
            guild_owner_id=OWNER,
            has_manage_guild=False,
            has_administrator=False,
            role_ids=[1],
            admin_role_ids=[2],
            exempt_role_ids=[3],
        )
        is False
    )


def test_strong_signals_ignore_plain_messages_and_links():
    assert bot_guard.strong_signals("GitHub: 1 new commit") == []
    assert bot_guard.strong_signals("https://example.com") == []
    kinds = {signal.kind for signal in bot_guard.strong_signals("discord.gg/other")}
    assert kinds == {"invite"}
    kinds = {signal.kind for signal in bot_guard.strong_signals("hello", everyone=True)}
    assert kinds == {"everyone"}
    kinds = {signal.kind for signal in bot_guard.strong_signals("", own_invite_codes=set())}
    assert kinds == set()


def test_role_strip_never_touches_protected_or_default_roles():
    roles = [
        bot_guard.RoleInfo(role_id=1, position=1, is_default=True, dangerous=True),
        bot_guard.RoleInfo(role_id=2, position=1, dangerous=True, protected=True),
        bot_guard.RoleInfo(role_id=3, position=1, dangerous=True),
        bot_guard.RoleInfo(role_id=4, position=11, dangerous=True),
        bot_guard.RoleInfo(role_id=5, position=1, dangerous=False),
    ]
    assert bot_guard.dangerous_role_ids_to_strip(roles, bot_position=10, bot_role_id=1) == [3]
    assert bot_guard.dangerous_role_ids_to_strip(roles, bot_position=0, bot_role_id=1) == []


def test_webhook_delete_needs_all_three_conditions():
    assert bot_guard.should_delete_webhook(allowed=False, hits=2, auto_delete_enabled=True, dry_run=False) is True
    assert bot_guard.should_delete_webhook(allowed=True, hits=5, auto_delete_enabled=True, dry_run=False) is False
    assert bot_guard.should_delete_webhook(allowed=False, hits=1, auto_delete_enabled=True, dry_run=False) is False
    assert bot_guard.should_delete_webhook(allowed=False, hits=5, auto_delete_enabled=False, dry_run=False) is False
    assert bot_guard.should_delete_webhook(allowed=False, hits=5, auto_delete_enabled=True, dry_run=True) is False


async def test_count_events_skips_dry_run_rows(db):
    await bot_guard.record_event(db, guild_id=GUILD, kind=bot_guard.KIND_WEBHOOK, target_id=901, dry_run=True)
    await bot_guard.record_event(db, guild_id=GUILD, kind=bot_guard.KIND_WEBHOOK, target_id=901, dry_run=False)
    assert (
        await bot_guard.count_events(db, guild_id=GUILD, kind=bot_guard.KIND_WEBHOOK, target_id=901, window_hours=1)
        == 1
    )
    assert (
        await bot_guard.count_events(db, guild_id=GUILD, kind=bot_guard.KIND_WEBHOOK, target_id=902, window_hours=1)
        == 0
    )


def test_antibot_id_parser_and_status_embed():
    from cogs.antiraid import _antibot_status_embed, _parse_snowflake

    assert _parse_snowflake("<#123456789012345678>") == 123456789012345678
    assert _parse_snowflake("<@&123456789012345678>") == 123456789012345678
    assert _parse_snowflake(" abc ") is None
    assert _parse_snowflake(None) is None
    assert _parse_snowflake("0") is None

    text = str(_antibot_status_embed(guild_settings.GuildSettings(guild_id=GUILD)).to_dict())
    assert "OFF（既定）" in text
    assert "antibot" in text


# --- レビュー指摘の回帰テスト -------------------------------------------------


async def test_older_audit_entry_from_a_previous_install_is_not_used(bot, db, monkeypatch):
    """今回の参加より前の bot_add 記録では、前の実行者を処罰しない（Bot のみ停止）。"""
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db)
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)

    guild = FakeGuild()
    actor = FakeMember(member_id=ACTOR, guild=guild)
    guild.members = {ACTOR: actor}
    joined_at = datetime.now(UTC)
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    new_bot.joined_at = joined_at
    # 30 秒前の記録は「前のメンバーシップ」の追加（今回の参加より前）。
    guild.entries = [_entry(user=actor, target_id=BOT_ID, age_seconds=30)]

    await cog.on_member_join(new_bot)

    assert new_bot.kicked is True
    assert actor.timeouts == []
    assert logs and "実行者を特定できませんでした" in str(logs[0].to_dict())


async def test_existing_longer_timeout_is_not_shortened(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db)
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)

    guild = FakeGuild()
    actor = FakeMember(member_id=ACTOR, guild=guild)
    actor.timed_out_until = datetime.now(UTC) + timedelta(hours=3)
    guild.members = {ACTOR: actor}
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = [_entry(user=actor, target_id=BOT_ID)]

    await cog.on_member_join(new_bot)

    assert new_bot.kicked is True
    assert actor.timeouts == []  # 60 分で上書きして短くしない
    assert logs and "タイムアウト" in str(logs[0].to_dict())


async def test_bot_removal_is_recorded_in_punishment_history(bot, db, monkeypatch):
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)

    guild = FakeGuild()
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = []  # 実行者不明でも Bot の処置は履歴に残す

    await cog.on_member_join(new_bot)

    from services import moderation

    history = await moderation.history_for_user(db, GUILD, BOT_ID)
    assert history and history[0].action == moderation.ACTION_KICK


async def test_edited_message_does_not_add_a_second_strike(bot, db, monkeypatch):
    await _enable(db, bot_webhook_guard_enabled=True, webhook_auto_delete_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    webhook = FakeWebhook(guild_id=GUILD, webhook_id=901)
    bot.fetch_webhook = AsyncMock(return_value=webhook)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    original = _message(guild, author=author, content="普通のお知らせ", webhook_id=901, message_id=700)
    await cog.on_message(original)
    assert await bot_guard.count_events(db, guild_id=GUILD, kind="webhook", target_id=901, window_hours=1) == 0

    edited = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=700)
    await cog.on_raw_message_edit(_edit_payload(original, edited))
    assert edited.deleted is True
    assert await bot_guard.count_events(db, guild_id=GUILD, kind="webhook", target_id=901, window_hours=1) == 1
    assert webhook.deleted is False

    # 同じメッセージをもう一度編集しても違反は増えない。
    again = _message(guild, author=author, content="discord.gg/evil2", webhook_id=901, message_id=700)
    await cog.on_raw_message_edit(_edit_payload(edited, again))
    assert await bot_guard.count_events(db, guild_id=GUILD, kind="webhook", target_id=901, window_hours=1) == 1

    # 別の投稿なら 2 回目の違反として Webhook 本体を削除する。
    other = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=701)
    await cog.on_message(other)
    assert webhook.deleted is True


async def test_embed_only_invite_is_detected_but_normal_embed_link_is_kept(bot, db):
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    invite_embed = types.SimpleNamespace(
        title=None,
        description="今すぐ参加: discord.gg/evil",
        fields=[],
        footer=None,
        author=None,
    )
    normal_embed = types.SimpleNamespace(
        title="GitHub",
        description="https://github.com/yuushi-labs/DiscordBot",
        fields=[],
        footer=None,
        author=None,
    )

    invite = _message(guild, author=author, content="", webhook_id=901, message_id=710, embeds=[invite_embed])
    await cog.on_message(invite)
    assert invite.deleted is True

    normal = _message(guild, author=author, content="", webhook_id=901, message_id=711, embeds=[normal_embed])
    await cog.on_message(normal)
    assert normal.deleted is False


async def test_allowed_bot_interaction_response_is_kept(bot, db):
    """Bot のインタラクション応答には webhook_id が付くが、許可リストの Bot なら消さない。"""
    await _enable(db, bot_webhook_guard_enabled=True, allowed_bot_ids=[BOT_ID])
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    bot_author = FakeMember(member_id=BOT_ID, guild=guild, bot=True)

    response = _message(
        guild,
        author=bot_author,
        content="discord.gg/evil",
        webhook_id=BOT_ID,  # アプリ ID が webhook_id として付く
        message_id=720,
    )
    await cog.on_message(response)
    assert response.deleted is False


def test_role_order_uses_id_tie_break():
    # Discord（discord.py の Role.__lt__）は、同じ position なら ID が大きいほど下位。
    assert bot_guard.role_is_below_target(position=9, role_id=1, other_position=10, other_role_id=1) is True
    assert bot_guard.role_is_below_target(position=10, role_id=7, other_position=10, other_role_id=5) is True
    assert bot_guard.role_is_below_target(position=10, role_id=2, other_position=10, other_role_id=5) is False
    assert bot_guard.role_is_below_target(position=11, role_id=2, other_position=10, other_role_id=5) is False


async def test_id_list_updates_apply_to_the_latest_row(db):
    settings, changed = await guild_settings.update_id_list(db, GUILD, field="allowed_bot_ids", target_id=1, add=True)
    assert changed is True and settings.allowed_bot_ids == [1]
    settings, changed = await guild_settings.update_id_list(db, GUILD, field="allowed_bot_ids", target_id=1, add=True)
    assert changed is False and settings.allowed_bot_ids == [1]
    settings, changed = await guild_settings.update_id_list(db, GUILD, field="allowed_bot_ids", target_id=1, add=False)
    assert changed is True and settings.allowed_bot_ids == []

    for index in range(guild_settings.ID_LIST_MAX):
        await guild_settings.update_id_list(db, GUILD, field="allowed_webhook_ids", target_id=1000 + index, add=True)
    with pytest.raises(ValueError):
        await guild_settings.update_id_list(db, GUILD, field="allowed_webhook_ids", target_id=9999, add=True)
    with pytest.raises(ValueError):
        await guild_settings.update_id_list(db, GUILD, field="admin_role_ids", target_id=1, add=True)


def test_antibot_id_parser_rejects_unicode_digits_and_help_shows_moderator_badge(bot, db):
    from cogs.antiraid import _parse_snowflake
    from cogs.help import permission_badge

    assert _parse_snowflake("²") is None
    assert _parse_snowflake("123456789012345678") == 123456789012345678
    command = bot.get_command("antibot")
    assert command is not None
    assert "管理者/Mod" in permission_badge(command)


async def test_raw_edit_of_an_uncached_message_is_checked(bot, db, monkeypatch):
    """キャッシュに無い（再起動前の）投稿でも、編集で招待が入れば削除する。"""
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    edited = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=730)
    payload = types.SimpleNamespace(
        guild_id=GUILD,
        channel_id=edited.channel.id,
        message_id=edited.id,
        data={"author": {"bot": True}},
        cached_message=None,
    )
    await cog.on_raw_message_edit(payload)
    assert edited.deleted is True


async def test_same_message_is_recorded_once_even_if_delivered_twice(db):
    """投稿と編集が同時に届いても、同じメッセージは 1 回だけ数える（Webhook を早く消さない）。"""
    first, hits, recorded = await bot_guard.record_violation(
        db,
        guild_id=GUILD,
        kind=bot_guard.KIND_WEBHOOK,
        target_id=901,
        message_id=740,
        window_hours=24,
    )
    assert recorded is True and hits == 1 and first > 0

    second, hits, recorded = await bot_guard.record_violation(
        db,
        guild_id=GUILD,
        kind=bot_guard.KIND_WEBHOOK,
        target_id=901,
        message_id=740,
        window_hours=24,
    )
    assert recorded is False and hits == 1
    assert second == first


async def test_mention_only_edit_is_checked(bot, db, monkeypatch):
    """本文が同じでも、メンションの変化（@everyone 化）は監視対象にする。"""
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    before = _message(guild, author=author, content="hello", webhook_id=901, message_id=750)
    after = _message(guild, author=author, content="hello", webhook_id=901, message_id=750, everyone=True, embeds=[])
    await cog.on_raw_message_edit(_edit_payload(before, after))
    assert after.deleted is True


async def test_duplicate_delivery_does_not_overwrite_recorded_action(bot, db, monkeypatch):
    """再配信で削除に失敗しても、先に成功した処置の記録と検知件数を壊さない。"""
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)

    message = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=760)
    await cog.on_message(message)

    async def not_found() -> None:
        raise discord.HTTPException(types.SimpleNamespace(status=404, reason="Not Found"), "gone")

    message.delete = not_found  # 2 回目は Discord 側ですでに消えている
    await cog.on_message(message)

    cursor = await db.conn.execute(
        "SELECT detail FROM bot_guard_events WHERE guild_id = ? AND message_id = ?",
        (GUILD, 760),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None and row["detail"] == "delete"
    assert len(await detections.recent(db, guild_id=GUILD)) == 1


async def test_disabled_guild_does_not_spend_rest_calls_on_edits(bot, db, monkeypatch):
    """監視していないギルドでは、編集でチャンネル・メッセージの取得をしない。"""
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    before = _message(guild, author=author, content="hello", webhook_id=901, message_id=770)
    after = _message(guild, author=author, content="discord.gg/evil", webhook_id=901, message_id=770)
    await cog.on_raw_message_edit(_edit_payload(before, after))

    assert after.channel.fetch_calls == 0
    assert after.deleted is False


async def test_edit_is_deleted_without_message_history_permission(bot, db, monkeypatch):
    """履歴を読めないチャンネルでも、payload が完全なら投稿を削除して違反を記録する。"""
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    edited = _message(guild, author=author, content="お知らせ", webhook_id=901, message_id=780)
    edited.channel.fetch_error = discord.Forbidden(
        types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Read Message History"
    )
    payload = types.SimpleNamespace(
        guild_id=GUILD,
        channel_id=edited.channel.id,
        message_id=edited.id,
        data={
            "author": {"id": 901, "bot": True, "username": "webhook"},
            "content": "discord.gg/evil",
            "embeds": [],
            "mentions": [],
            "mention_roles": [],
            "mention_everyone": False,
            "webhook_id": 901,
        },
        cached_message=None,
    )
    await cog.on_raw_message_edit(payload)

    assert edited.channel.fetch_calls == 1
    assert edited.channel.deleted_ids == [edited.id]
    rows = await detections.recent(db, guild_id=GUILD)
    assert rows and rows[0].rule == "botguard:invite"


async def test_edit_without_webhook_identity_is_not_deleted(bot, db, monkeypatch):
    """payload に webhook_id が無く、履歴も読めないときは、許可済み Webhook かもしれないので消さない。"""
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    message = _message(guild, author=author, content="お知らせ", webhook_id=901, message_id=790)
    message.channel.fetch_error = discord.Forbidden(
        types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Read Message History"
    )
    payload = types.SimpleNamespace(
        guild_id=GUILD,
        channel_id=message.channel.id,
        message_id=message.id,
        data={
            "author": {"id": 901, "bot": True, "username": "webhook"},
            "content": "discord.gg/evil",
            "embeds": [],
        },
        cached_message=None,
    )
    await cog.on_raw_message_edit(payload)

    assert message.channel.deleted_ids == []


async def test_edit_uses_cached_webhook_identity_for_the_allowlist(bot, db, monkeypatch):
    """payload に webhook_id が無くても、キャッシュから送信元が分かれば許可リストを守る。"""
    await _enable(db, bot_webhook_guard_enabled=True, allowed_webhook_ids=[901])
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    before = _message(guild, author=author, content="お知らせ", webhook_id=901, message_id=791)
    message = _message(guild, author=author, content="お知らせ", webhook_id=901, message_id=791)
    message.channel.fetch_error = discord.Forbidden(
        types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Read Message History"
    )
    payload = types.SimpleNamespace(
        guild_id=GUILD,
        channel_id=message.channel.id,
        message_id=message.id,
        data={
            "author": {"id": 901, "bot": True, "username": "webhook"},
            "content": "discord.gg/evil",
            "embeds": [],
        },
        cached_message=before,
    )
    await cog.on_raw_message_edit(payload)

    assert message.channel.deleted_ids == []


async def test_uncached_regular_bot_edit_is_deleted_without_history(bot, db, monkeypatch):
    """`member` を持つ通常の Bot の編集は、履歴を読めなくても部分メッセージで削除する。"""
    await _enable(db, bot_webhook_guard_enabled=True)
    cog = bot.get_cog("AntiRaid")
    _capture_logs(cog)
    guild = FakeGuild()
    author = FakeMember(member_id=901, guild=guild, bot=True)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)

    message = _message(guild, author=author, content="お知らせ", message_id=795)
    message.channel.fetch_error = discord.Forbidden(
        types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Read Message History"
    )
    payload = types.SimpleNamespace(
        guild_id=GUILD,
        channel_id=message.channel.id,
        message_id=message.id,
        data={
            "author": {"id": 901, "bot": True, "username": "helper-bot"},
            "member": {"roles": []},
            "content": "discord.gg/evil",
            "embeds": [],
        },
        cached_message=None,
    )
    await cog.on_raw_message_edit(payload)

    assert message.channel.deleted_ids == [message.id]
    rows = await detections.recent(db, guild_id=GUILD)
    assert rows and rows[0].rule == "botguard:invite"


async def test_partial_role_removal_is_reported(bot, db, monkeypatch):
    """危険権限ロールの剥離が途中で失敗しても、外せた分を履歴と通知に残す。"""
    monkeypatch.setattr(tuning, "ANTIBOT_AUDIT_DELAY_SECONDS", 0)
    await _enable(db)
    cog = bot.get_cog("AntiRaid")
    logs = _capture_logs(cog)

    guild = FakeGuild()
    first = FakeRole(11, position=2, permissions=discord.Permissions(kick_members=True))
    second = FakeRole(12, position=2, permissions=discord.Permissions(ban_members=True))
    actor = FakeMember(member_id=ACTOR, guild=guild, roles=[first, second])
    actor.remove_error_ids = {12}
    guild.members = {ACTOR: actor}
    new_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    guild.entries = [_entry(user=actor, target_id=BOT_ID)]

    await cog.on_member_join(new_bot)  # 1 回目（キック・記録）
    second_bot = FakeMember(member_id=BOT_ID, guild=guild, bot=True)
    await cog.on_member_join(second_bot)  # 再追加（BAN・ロール剥離）

    removed = [role.id for call in actor.removed_roles for role in call]
    assert removed == [11]
    assert logs and "一部" in str(logs[-1].to_dict())


def test_strong_signals_can_skip_unverified_invites():
    """招待一覧を取得できなかったときは、招待を理由に削除しない（include_invites=False）。"""
    from services import bot_guard

    content = "招待 https://discord.gg/somecode"
    assert [s.kind for s in bot_guard.strong_signals(content)] == ["invite"]
    assert bot_guard.strong_signals(content, include_invites=False) == []
    # 招待以外の強いシグナルは残る。
    signs = bot_guard.strong_signals("https://discord.gg/somecode @everyone", everyone=True, include_invites=False)
    assert [s.kind for s in signs] == ["everyone"]
