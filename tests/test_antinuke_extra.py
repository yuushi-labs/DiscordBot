"""Anti-Nuke 追加トリガー（Step 2-⑩）の判定・検知のみ既定・正規管理者の除外・自動処罰 opt-in。

監査ログの追加トリガー（Webhook 作成・削除 / メンバー Prune / 危険なロール権限の付与 /
招待削除 / サーバー設定変更）について、次を固定する:
- 既定は「検知＋アラート通知のみ」で、ドライラン OFF でも自動処罰しない
- 自動処罰はギルド単位の明示 opt-in（`antinuke_extra_punish_enabled`）かつドライラン OFF のときだけ
- サーバー所有者・Bot 自身・除外ロール・正規の管理者（administrator・管理者/Mod ロール）は
  検知の対象にしない（誤爆防止）。manage_guild だけの実行者は検知するが自動処罰しない
- 従来のトリガー（チャンネル削除など）の扱いは変えない（回帰）
- ログ・監査イベントに実行者・種別・回数・しきい値・対象を残す
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services import antinuke, detections, guild_settings, moderation, tuning
from services import logging as audit_service

GUILD = 9100
OWNER = 9101
ACTOR = 9102
BOT_USER = 999
LOG_CHANNEL = 555
EXEMPT_ROLE = 777
ADMIN_ROLE = 778
DANGEROUS_ROLE = 301
SAFE_ROLE = 302
WEBHOOK_CHANNEL = 42


# --- サービス層（純粋関数） --------------------------------------------------


def test_extra_triggers_are_dangerous_and_have_thresholds():
    expected = {
        "webhook_create": tuning.ANTINUKE_WEBHOOK_CREATE_THRESHOLD,
        "webhook_delete": tuning.ANTINUKE_WEBHOOK_DELETE_THRESHOLD,
        "member_prune": tuning.ANTINUKE_PRUNE_THRESHOLD,
        "role_perm_grant": tuning.ANTINUKE_ROLE_PERM_GRANT_THRESHOLD,
        "invite_delete": tuning.ANTINUKE_INVITE_DELETE_THRESHOLD,
        "guild_update": tuning.ANTINUKE_GUILD_UPDATE_THRESHOLD,
    }
    assert set(antinuke.EXTRA_THRESHOLDS) == set(expected)
    for action, threshold in expected.items():
        assert antinuke.is_dangerous(action) is True
        assert antinuke.is_extra_trigger(action) is True
        assert antinuke.threshold_for(action) == threshold
        assert antinuke.describe_action(action) != action
    # 従来のトリガーは追加トリガーではない。
    assert antinuke.is_extra_trigger("channel_delete") is False
    assert antinuke.is_dangerous("message_delete") is False
    # 誤検知しやすい招待削除はしきい値を高めにする。
    assert antinuke.EXTRA_THRESHOLDS["invite_delete"] >= 5
    assert antinuke.describe_action_result("alert_only") == "検知のみ（アラート通知のみ・処罰なし）"


def test_trusted_actor_definition():
    assert (
        antinuke.is_trusted_actor(
            actor_id=OWNER,
            guild_owner_id=OWNER,
            has_administrator=False,
            role_ids=[],
            admin_role_ids=[ADMIN_ROLE],
            exempt_role_ids=[EXEMPT_ROLE],
        )
        is True
    )
    for kwargs in (
        {"has_administrator": True, "role_ids": []},
        {"role_ids": [ADMIN_ROLE]},
        {"role_ids": [EXEMPT_ROLE]},
    ):
        assert antinuke.is_trusted_actor(
            actor_id=ACTOR,
            guild_owner_id=OWNER,
            has_administrator=kwargs.get("has_administrator", False),
            role_ids=kwargs["role_ids"],
            admin_role_ids=[ADMIN_ROLE],
            exempt_role_ids=[EXEMPT_ROLE],
        )
    # 実行者を特定できない・権限のない一般メンバーは除外しない。
    assert (
        antinuke.is_trusted_actor(
            actor_id=None,
            guild_owner_id=OWNER,
            has_administrator=False,
            role_ids=[],
            admin_role_ids=[ADMIN_ROLE],
            exempt_role_ids=[EXEMPT_ROLE],
        )
        is False
    )
    assert (
        antinuke.is_trusted_actor(
            actor_id=ACTOR,
            guild_owner_id=OWNER,
            has_administrator=False,
            role_ids=[SAFE_ROLE],
            admin_role_ids=[ADMIN_ROLE],
            exempt_role_ids=[EXEMPT_ROLE],
        )
        is False
    )


def test_can_punish_extra_actor_never_punishes_managers():
    base = {
        "actor_id": ACTOR,
        "guild_owner_id": OWNER,
        "has_administrator": False,
        "has_manage_guild": False,
        "role_ids": [],
        "admin_role_ids": [ADMIN_ROLE],
        "exempt_role_ids": [EXEMPT_ROLE],
    }
    # 一般メンバーだけが自動処罰の対象。
    assert antinuke.can_punish_extra_actor(**base) is True
    # 正規の管理者（オーナー・administrator / manage_guild・管理者/Mod ロール・除外ロール）は処罰しない。
    for overrides in (
        {"actor_id": OWNER},
        {"has_administrator": True},
        {"has_manage_guild": True},
        {"role_ids": [ADMIN_ROLE]},
        {"role_ids": [EXEMPT_ROLE]},
        {"actor_id": None},
    ):
        assert antinuke.can_punish_extra_actor(**{**base, **overrides}) is False


async def test_migrate_from_v37_adds_antinuke_extra_columns(tmp_path):
    """v37 の DB を開いても既存の設定を保ったまま、追加トリガーの 2 列が既定値で増える。"""
    import aiosqlite

    from services import database as database_module

    path = tmp_path / "v37.db"
    conn = await aiosqlite.connect(path)
    try:
        for version, script in database_module.MIGRATIONS:
            if version > 37:
                break
            await conn.executescript(script)
        await conn.execute("INSERT INTO schema_version (version) VALUES (37)")
        await conn.execute(
            "INSERT INTO guild_settings (guild_id, preset, dry_run, updated_at) VALUES (9, 'strict', 0, 'x')"
        )
        await conn.commit()
    finally:
        await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        assert database_module.SCHEMA_VERSION >= 38
        settings = await guild_settings.get_settings(database, 9)
        assert settings.preset == "strict"
        assert settings.antinuke_extra_detection_enabled is True
        assert settings.antinuke_extra_punish_enabled is False
    finally:
        await database.close()


def test_changed_guild_fields_only_watches_renaming_and_icons():
    before = SimpleNamespace(name="旧サーバー", verification_level="低")
    after = SimpleNamespace(name="新サーバー", verification_level="高")
    assert antinuke.changed_guild_fields(before, after) == ["サーバー名"]
    assert antinuke.changed_guild_fields(SimpleNamespace(icon=None), SimpleNamespace(icon="hash")) == ["アイコン"]
    assert antinuke.changed_guild_fields(
        SimpleNamespace(vanity_url_code="old"), SimpleNamespace(vanity_url_code=None)
    ) == ["バニティ URL"]
    # 権限や通知設定など対象外の項目だけなら検知しない。
    assert (
        antinuke.changed_guild_fields(
            SimpleNamespace(verification_level="低"), SimpleNamespace(verification_level="高")
        )
        == []
    )


# --- 偽の Discord オブジェクト ------------------------------------------------


class FakeRole:
    def __init__(
        self,
        role_id: int,
        *,
        name: str = "role",
        permissions: discord.Permissions | None = None,
        position: int = 1,
        default: bool = False,
    ) -> None:
        self.id = role_id
        self.name = name
        self.permissions = permissions if permissions is not None else discord.Permissions.none()
        self.position = position
        self._default = default

    def is_default(self) -> bool:
        return self._default


class FakeMember:
    def __init__(
        self,
        member_id: int,
        guild: FakeGuild,
        *,
        roles: list[FakeRole] | None = None,
        permissions: discord.Permissions | None = None,
        name: str = "actor",
    ) -> None:
        self.id = member_id
        self.guild = guild
        self.name = name
        self.roles = roles or []
        self.guild_permissions = permissions if permissions is not None else discord.Permissions.none()
        self.edited_roles: list[FakeRole] | None = None
        self.timeouts: list[object] = []
        self.dms: list[discord.Embed] = []

    async def edit(self, *, roles: list[FakeRole], reason: str | None = None) -> None:
        self.edited_roles = roles
        self.roles = roles

    async def timeout(self, duration: object, *, reason: str | None = None) -> None:
        self.timeouts.append(duration)

    async def send(self, *, embed: discord.Embed | None = None, allowed_mentions: object = None) -> None:
        if embed is not None:
            self.dms.append(embed)


class FakeGuild:
    def __init__(self) -> None:
        self.id = GUILD
        self.owner_id = OWNER
        self.members: dict[int, FakeMember] = {}
        self.roles: dict[int, FakeRole] = {
            DANGEROUS_ROLE: FakeRole(
                DANGEROUS_ROLE, name="危険ロール", permissions=discord.Permissions(manage_roles=True)
            ),
            SAFE_ROLE: FakeRole(SAFE_ROLE, name="一般ロール"),
            ADMIN_ROLE: FakeRole(ADMIN_ROLE, name="管理者モデレーター"),
            EXEMPT_ROLE: FakeRole(EXEMPT_ROLE, name="免除"),
        }
        self.channels: dict[int, SimpleNamespace] = {
            WEBHOOK_CHANNEL: SimpleNamespace(id=WEBHOOK_CHANNEL, name="general")
        }
        self.me = object()

    def get_member(self, member_id: int) -> FakeMember | None:
        return self.members.get(member_id)

    def get_role(self, role_id: int) -> FakeRole | None:
        return self.roles.get(role_id)

    def get_channel(self, channel_id: int) -> SimpleNamespace | None:
        return self.channels.get(channel_id)


def _entry(
    guild: FakeGuild,
    *,
    action: discord.AuditLogAction,
    actor_id: int = ACTOR,
    target: object = None,
    before: object = None,
    after: object = None,
    extra: object = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        guild=guild,
        user_id=actor_id,
        action=action,
        target=target,
        before=before,
        after=after,
        extra=extra,
    )


def _webhook_entry(guild: FakeGuild, *, actor_id: int = ACTOR, name: str = "spam") -> SimpleNamespace:
    target = SimpleNamespace(id=9001, name=name, channel_id=WEBHOOK_CHANNEL)
    return _entry(guild, action=discord.AuditLogAction.webhook_create, actor_id=actor_id, target=target)


def _role_update_entry(
    guild: FakeGuild,
    *,
    actor_id: int = ACTOR,
    before: discord.Permissions,
    after: discord.Permissions,
    role_name: str = "危険化したロール",
    role_id: int = 401,
) -> SimpleNamespace:
    target = SimpleNamespace(id=role_id, name=role_name)
    return _entry(
        guild,
        action=discord.AuditLogAction.role_update,
        actor_id=actor_id,
        target=target,
        before=SimpleNamespace(permissions=before),
        after=SimpleNamespace(permissions=after),
    )


def _capture_owner(cog) -> list[discord.Embed]:
    sent: list[discord.Embed] = []

    async def capture(embed: discord.Embed) -> None:
        sent.append(embed)

    cog._notify_owner = capture
    return sent


def _cog(bot):
    return bot.get_cog("AntiRaid")


# --- 既定は検知＋通知のみ ----------------------------------------------------


async def test_webhook_spam_is_detected_but_not_punished_by_default(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    actor = FakeMember(
        ACTOR, guild=guild, roles=[FakeRole(DANGEROUS_ROLE, permissions=discord.Permissions(manage_webhooks=True))]
    )
    guild.members[ACTOR] = actor

    for _ in range(3):  # しきい値 3 回に達する
        await cog.on_audit_log_entry_create(_webhook_entry(guild))

    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:webhook_create"
    assert recent[0].action == "alert_only"
    assert recent[0].dry_run is False
    assert recent[0].heat == 3.0
    # 既定（自動処罰は opt-in OFF）ではロールを剥奪せず、タイムアウトも処罰履歴もない。
    assert actor.edited_roles is None
    assert actor.timeouts == []
    assert actor.dms == []
    assert await moderation.history_for_user(db, GUILD, ACTOR) == []

    assert len(owner_alerts) == 1
    description = owner_alerts[0].description or ""
    assert "Webhook の作成" in description
    assert "Webhook「spam」" in description
    assert "しきい値: 3 回" in description
    assert "検知のみ" in description
    assert "/antinuke punish_on" in description


async def test_manage_guild_actor_is_detected_but_never_punished(bot, db):
    # guild_update / member_prune / invite_delete は manage_guild を持つ実行者が行う操作。
    # manage_guild を信頼に数えると検知が動かないため検知は行い、opt-in でも処罰はしない。
    await guild_settings.update_settings(db, GUILD, dry_run=False, antinuke_extra_punish_enabled=True)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    dangerous = FakeRole(DANGEROUS_ROLE, name="危険ロール", permissions=discord.Permissions(manage_guild=True))
    actor = FakeMember(ACTOR, guild=guild, roles=[dangerous], permissions=discord.Permissions(manage_guild=True))
    guild.members[ACTOR] = actor

    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.guild_update,
            before=SimpleNamespace(name="旧名"),
            after=SimpleNamespace(name="新名"),
        )
    )

    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:guild_update"
    assert recent[0].action == "alert_only"
    assert actor.edited_roles is None and actor.timeouts == []
    assert "manage_guild" in (owner_alerts[0].description or "")


async def test_role_perm_grant_by_actor_holding_the_modified_role_is_still_detected(bot, db):
    # 実行者が変更対象のロールを所持している（ロールに manage_guild が付与され、
    # 実行者のキャッシュにも manage_guild が現れる）ケースでも検知する。
    await guild_settings.update_settings(db, GUILD, dry_run=False, antinuke_extra_punish_enabled=True)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    modified_role = FakeRole(401, name="持っているロール", permissions=discord.Permissions(manage_guild=True))
    guild.roles[401] = modified_role
    actor = FakeMember(
        ACTOR,
        guild=guild,
        roles=[modified_role],
        permissions=discord.Permissions(manage_guild=True, manage_roles=True),
    )
    guild.members[ACTOR] = actor

    await cog.on_audit_log_entry_create(
        _role_update_entry(
            guild,
            before=discord.Permissions.none(),
            after=discord.Permissions(manage_guild=True),
            role_name="持っているロール",
            role_id=401,
        )
    )

    recent = await detections.recent(db, guild_id=GUILD)
    assert [item.rule for item in recent] == ["antinuke:role_perm_grant"]
    assert recent[0].action == "alert_only"
    assert actor.edited_roles is None and actor.timeouts == []
    assert "manage_guild" in (owner_alerts[0].description or "")


async def test_role_perm_grant_reports_all_newly_granted_dangerous_permissions(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)

    await cog.on_audit_log_entry_create(
        _role_update_entry(
            guild,
            before=discord.Permissions.none(),
            after=discord.Permissions(manage_roles=True, ban_members=True, kick_members=True),
        )
    )

    description = owner_alerts[0].description or ""
    assert "ロールへの危険な権限の付与" in description
    assert "ロールの管理（manage_roles）" in description
    assert "メンバーをBAN（ban_members）" in description
    assert "メンバーをキック（kick_members）" in description


async def test_extra_trigger_dry_run_records_dry_run_even_when_opt_in(bot, db):
    # お試し監視（ドライラン）が ON のあいだは、opt-in しても処罰しない。
    await guild_settings.update_settings(db, GUILD, dry_run=True, antinuke_extra_punish_enabled=True)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    actor = FakeMember(
        ACTOR, guild=guild, roles=[FakeRole(DANGEROUS_ROLE, permissions=discord.Permissions(manage_roles=True))]
    )
    guild.members[ACTOR] = actor

    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.guild_update,
            target=guild,
            before=SimpleNamespace(name="旧名"),
            after=SimpleNamespace(name="新名"),
        )
    )

    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:guild_update"
    assert recent[0].action == "dry_run"
    assert recent[0].dry_run is True
    assert actor.edited_roles is None and actor.timeouts == []
    assert "処罰せずログのみ" in (owner_alerts[0].description or "")
    assert "変更点: サーバー名" in (owner_alerts[0].description or "")


async def test_opt_in_punishment_strips_dangerous_roles_and_times_out(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False, antinuke_extra_punish_enabled=True)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    dangerous = FakeRole(DANGEROUS_ROLE, name="危険ロール", permissions=discord.Permissions(manage_webhooks=True))
    safe = FakeRole(SAFE_ROLE, name="一般ロール")
    actor = FakeMember(ACTOR, guild=guild, roles=[dangerous, safe])
    guild.members[ACTOR] = actor

    await cog.on_audit_log_entry_create(
        _role_update_entry(
            guild,
            before=discord.Permissions.none(),
            after=discord.Permissions(manage_webhooks=True),
        )
    )

    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:role_perm_grant"
    assert recent[0].action == "role_strip"
    # 危険権限のロールだけを外し、安全なロールは残す。
    assert actor.edited_roles == [safe]
    assert len(actor.timeouts) == 1
    history = await moderation.history_for_user(db, GUILD, ACTOR)
    assert [item.action for item in history] == [moderation.ACTION_ANTINUKE]
    assert len(actor.dms) == 1

    description = owner_alerts[0].description or ""
    assert "ロールへの危険な権限の付与" in description
    assert "危険化したロール" in description
    assert "Webhook の管理（manage_webhooks）" in description
    assert "危険な権限を剥奪し、タイムアウトしました" in description


async def test_extra_punish_with_missing_actor_records_failed_without_crashing(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False, antinuke_extra_punish_enabled=True)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()  # 実行者はすでに退出している

    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.member_prune,
            target=None,
            extra=SimpleNamespace(members_removed=5, delete_member_days="7"),
        )
    )

    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:member_prune"
    assert recent[0].action == "failed"
    assert "5 人のメンバーを一括キック" in (owner_alerts[0].description or "")
    assert "7 日以上非アクティブ" in (owner_alerts[0].description or "")
    assert "しきい値: 1 回" in (owner_alerts[0].description or "")


# --- 正規の管理者・除外ロール・Bot 自身は誤爆させない --------------------------


@pytest.mark.parametrize(
    "case",
    ["owner", "administrator", "admin_role", "exempt_role", "bot"],
)
async def test_extra_triggers_skip_trusted_actors(bot, db, case):
    await guild_settings.update_settings(
        db,
        GUILD,
        dry_run=False,
        admin_role_ids=[ADMIN_ROLE],
        exempt_role_ids=[EXEMPT_ROLE],
    )
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()

    if case == "owner":
        actor_id = OWNER
        member = FakeMember(OWNER, guild=guild)
    elif case == "administrator":
        actor_id = ACTOR
        member = FakeMember(ACTOR, guild=guild, permissions=discord.Permissions(administrator=True))
    elif case == "admin_role":
        actor_id = ACTOR
        member = FakeMember(ACTOR, guild=guild, roles=[FakeRole(ADMIN_ROLE)])
    elif case == "exempt_role":
        actor_id = ACTOR
        member = FakeMember(ACTOR, guild=guild, roles=[FakeRole(EXEMPT_ROLE)])
    else:
        actor_id = BOT_USER
        member = FakeMember(BOT_USER, guild=guild, permissions=discord.Permissions(administrator=True))
        bot._connection.user = SimpleNamespace(id=BOT_USER)
    guild.members[actor_id] = member

    for _ in range(3):
        await cog.on_audit_log_entry_create(_webhook_entry(guild, actor_id=actor_id))
    await cog.on_audit_log_entry_create(
        _role_update_entry(
            guild,
            actor_id=actor_id,
            before=discord.Permissions.none(),
            after=discord.Permissions(manage_roles=True),
        )
    )

    assert await detections.recent(db, guild_id=GUILD) == []
    assert owner_alerts == []
    assert member.edited_roles is None and member.timeouts == []


async def test_legacy_triggers_still_detect_and_punish_even_for_administrators(bot, db):
    # 従来のトリガー（チャンネル削除など）の扱いは変えない（既存の保護を弱めない）。
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    dangerous = FakeRole(DANGEROUS_ROLE, name="危険ロール", permissions=discord.Permissions(administrator=True))
    actor = FakeMember(ACTOR, guild=guild, roles=[dangerous], permissions=discord.Permissions(administrator=True))
    guild.members[ACTOR] = actor
    target = SimpleNamespace(id=501, name="general")

    for _ in range(3):
        await cog.on_audit_log_entry_create(_entry(guild, action=discord.AuditLogAction.channel_delete, target=target))

    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:channel_delete"
    assert recent[0].action == "role_strip"
    assert actor.edited_roles == []
    assert len(actor.timeouts) == 1
    assert "#general" in (owner_alerts[0].description or "")


# --- 各追加トリガーの検知 ----------------------------------------------------


async def test_member_prune_triggers_on_first_event(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)

    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.member_prune,
            extra=SimpleNamespace(members_removed=12, delete_member_days="30"),
        )
    )

    recent = await detections.recent(db, guild_id=GUILD)
    assert [item.rule for item in recent] == ["antinuke:member_prune"]
    assert recent[0].action == "alert_only"
    assert "12 人のメンバーを一括キック" in (owner_alerts[0].description or "")


async def test_invite_delete_needs_five_events_in_the_window(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)
    target = SimpleNamespace(code="abc", channel=SimpleNamespace(id=WEBHOOK_CHANNEL))

    for _ in range(4):
        await cog.on_audit_log_entry_create(_entry(guild, action=discord.AuditLogAction.invite_delete, target=target))
    assert await detections.recent(db, guild_id=GUILD) == []

    await cog.on_audit_log_entry_create(_entry(guild, action=discord.AuditLogAction.invite_delete, target=target))
    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:invite_delete"
    assert recent[0].heat == 5.0
    assert "招待（#general）" in (owner_alerts[0].description or "")


async def test_guild_update_ignores_other_settings_and_detects_rename(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)

    # 名前・アイコン等以外（権限レベルなど）の変更は検知しない。
    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.guild_update,
            before=SimpleNamespace(verification_level="低"),
            after=SimpleNamespace(verification_level="高"),
        )
    )
    assert await detections.recent(db, guild_id=GUILD) == []

    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.guild_update,
            before=SimpleNamespace(name="旧名"),
            after=SimpleNamespace(name="新名"),
        )
    )
    recent = await detections.recent(db, guild_id=GUILD)
    assert len(recent) == 1
    assert recent[0].rule == "antinuke:guild_update"
    assert "変更点: サーバー名" in (owner_alerts[0].description or "")


async def test_role_update_without_permission_change_is_ignored_and_admin_grant_is_legacy(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    _capture_owner(cog)
    guild = FakeGuild()
    dangerous = FakeRole(DANGEROUS_ROLE, name="危険ロール", permissions=discord.Permissions(administrator=True))
    actor = FakeMember(ACTOR, guild=guild, roles=[dangerous])
    guild.members[ACTOR] = actor

    # ロール名だけの変更（permissions の差分なし）では検知しない。
    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.role_update,
            target=SimpleNamespace(id=401, name="改名したロール"),
            before=SimpleNamespace(name="旧名"),
            after=SimpleNamespace(name="改名したロール"),
        )
    )
    assert await detections.recent(db, guild_id=GUILD) == []

    # `administrator` の新規付与は従来どおり admin_grant（処罰対象）として検知する。
    await cog.on_audit_log_entry_create(
        _role_update_entry(
            guild,
            before=discord.Permissions.none(),
            after=discord.Permissions(administrator=True),
        )
    )
    recent = await detections.recent(db, guild_id=GUILD)
    assert [item.rule for item in recent] == ["antinuke:admin_grant"]
    assert recent[0].action == "role_strip"
    assert actor.edited_roles == []


async def test_extra_detection_can_be_disabled_per_guild(bot, db):
    await guild_settings.update_settings(db, GUILD, antinuke_extra_detection_enabled=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)

    for _ in range(3):
        await cog.on_audit_log_entry_create(_webhook_entry(guild))

    assert await detections.recent(db, guild_id=GUILD) == []
    assert owner_alerts == []


async def test_webhook_delete_is_detected_with_target_name(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)
    target = SimpleNamespace(id=9002, name="通知", channel_id=WEBHOOK_CHANNEL)

    for _ in range(3):
        await cog.on_audit_log_entry_create(_entry(guild, action=discord.AuditLogAction.webhook_delete, target=target))

    recent = await detections.recent(db, guild_id=GUILD)
    assert [item.rule for item in recent] == ["antinuke:webhook_delete"]
    assert "Webhook「通知」" in (owner_alerts[0].description or "")


async def test_legacy_member_role_update_admin_grant_and_targets(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    admin_role = FakeRole(910, name="新しい管理者", permissions=discord.Permissions(administrator=True))
    guild.roles[910] = admin_role
    dangerous = FakeRole(DANGEROUS_ROLE, name="危険ロール", permissions=discord.Permissions(administrator=True))
    actor = FakeMember(ACTOR, guild=guild, roles=[dangerous])
    guild.members[ACTOR] = actor
    target_member = FakeMember(920, guild=guild)
    guild.members[920] = target_member

    # メンバーへの administrator ロール付与（member_role_update）は従来どおり admin_grant。
    await cog.on_audit_log_entry_create(
        _entry(
            guild,
            action=discord.AuditLogAction.member_role_update,
            target=target_member,
            before=SimpleNamespace(roles=[]),
            after=SimpleNamespace(roles=[admin_role]),
        )
    )
    recent = await detections.recent(db, guild_id=GUILD)
    assert [item.rule for item in recent] == ["antinuke:admin_grant"]
    assert recent[0].action == "role_strip"
    assert actor.edited_roles == []
    assert "<@920>" in (owner_alerts[0].description or "")


async def test_legacy_target_descriptions_without_names(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False)
    cog = _cog(bot)
    owner_alerts = _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)

    # 名前を取得できない対象は ID で表示し、落ちない。
    for _ in range(3):
        await cog.on_audit_log_entry_create(
            _entry(guild, action=discord.AuditLogAction.role_delete, target=SimpleNamespace(id=601))
        )
    description = owner_alerts[0].description or ""
    assert "ロール削除" in description
    assert "ロール ID 601" in description

    # member_prune の extra が無くても検知する。
    await cog.on_audit_log_entry_create(_entry(guild, action=discord.AuditLogAction.member_prune, extra=None))
    assert any("メンバーの一括キック（Prune）" in (embed.description or "") for embed in owner_alerts)

    # 招待の対象チャンネルが取れない場合も検知する。
    guild.members[ACTOR + 5] = FakeMember(ACTOR + 5, guild=guild)
    for _ in range(5):
        await cog.on_audit_log_entry_create(
            _entry(
                guild,
                action=discord.AuditLogAction.invite_delete,
                actor_id=ACTOR + 5,
                target=SimpleNamespace(code="abc"),
            )
        )
    assert any("招待" in (embed.description or "") for embed in owner_alerts)

    # `_channel_label` は壊れた値を空にする。
    import importlib

    anti_nuke_module = importlib.import_module("cogs.antiraid.anti_nuke")
    assert anti_nuke_module._channel_label(guild, True) == ""
    assert anti_nuke_module._channel_label(guild, "abc") == ""
    assert anti_nuke_module._channel_label(guild, "42") == "#general"


# --- 監査イベント（詳細監査ログ） ---------------------------------------------


async def test_detection_is_recorded_in_detailed_audit_log_with_details(bot, db):
    await guild_settings.update_settings(db, GUILD, dry_run=False, antinuke_extra_punish_enabled=True)
    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    cog = _cog(bot)
    _capture_owner(cog)
    guild = FakeGuild()
    dangerous = FakeRole(DANGEROUS_ROLE, name="危険ロール", permissions=discord.Permissions(manage_roles=True))
    actor = FakeMember(ACTOR, guild=guild, roles=[dangerous], name="spammer")
    guild.members[ACTOR] = actor

    await cog.on_audit_log_entry_create(
        _role_update_entry(
            guild,
            before=discord.Permissions.none(),
            after=discord.Permissions(ban_members=True),
            role_name="脱出ロール",
        )
    )

    cursor = await db.conn.execute(
        "SELECT event_type, actor_id, actor_name, detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC",
        (GUILD,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert row["event_type"] == "antinuke_detection"
    assert row["actor_id"] == ACTOR
    assert row["actor_name"] == "spammer"
    detail = json.loads(row["detail"])
    assert "role_perm_grant" in detail["trigger"]
    assert detail["count"] == 1
    assert detail["threshold"] == antinuke.EXTRA_THRESHOLDS["role_perm_grant"]
    assert "脱出ロール" in detail["target"]
    assert "ban_members" in detail["permissions"]
    assert detail["result"] == antinuke.describe_action_result("role_strip")


# --- ログチャンネルへの送信（非公開チャンネルのみ） ----------------------------


async def test_detection_alert_is_sent_to_private_log_channel(bot, db, monkeypatch):
    await guild_settings.update_settings(db, GUILD, dry_run=False, log_channel_id=LOG_CHANNEL)
    cog = _cog(bot)
    _capture_owner(cog)
    guild = FakeGuild()
    guild.members[ACTOR] = FakeMember(ACTOR, guild=guild)
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    guild.channels[LOG_CHANNEL] = channel
    # `cogs.antiraid.__init__` はサービス層の `antinuke` を再輸出しているため、
    # 監聽ログの Cog モジュール（`cogs.antiraid.anti_nuke`）は importlib で直接取得する。
    import importlib

    anti_nuke_module = importlib.import_module("cogs.antiraid.anti_nuke")
    monkeypatch.setattr(anti_nuke_module, "private_log_channel_problem", lambda *args, **kwargs: None)

    for _ in range(3):
        await cog.on_audit_log_entry_create(_webhook_entry(guild))

    channel.send.assert_awaited_once()
    embed = channel.send.await_args.kwargs["embed"]
    assert embed.title == "🚨 Anti-Nuke 検知"


# --- `/antinuke` コマンド ----------------------------------------------------


def _ctx(db, *, administrator: bool = True) -> SimpleNamespace:
    member = MagicMock(spec=discord.Member)
    member.id = 1
    member.mention = "<@1>"
    member.display_name = "ゆうし"
    member.guild_permissions = discord.Permissions(
        administrator=administrator, manage_guild=administrator, view_channel=True
    )
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD, name="永山テストサーバー"),
        channel=SimpleNamespace(id=1, mention="<#1>"),
        author=member,
        bot=SimpleNamespace(db=db),
        interaction=None,
    )
    ctx.reply = AsyncMock()
    ctx.send = AsyncMock()
    ctx.defer = AsyncMock()
    return ctx


async def test_antinuke_status_shows_defaults_as_detection_only(bot, db):
    cog = _cog(bot)
    ctx = _ctx(db)
    await cog.antinuke_command.callback(cog, ctx, None)

    embed = ctx.reply.await_args.kwargs["embed"]
    fields = {item.name: item.value for item in embed.fields}
    assert fields["追加トリガーの検知"] == "ON"
    assert fields["追加トリガーの自動処罰"] == "OFF"
    assert "Webhook の作成" in fields["対象トリガーとしきい値"]
    assert "正規の管理者" in fields["対象外（誤爆防止）"]


async def test_antinuke_toggles_require_administrator_and_are_audited(bot, db):
    import asyncio

    await audit_service.save_config(db, GUILD, enabled=True, log_channel_id=999)
    cog = _cog(bot)

    # 管理者でなければ変更できない（案内だけ返す）。
    denied_ctx = _ctx(db, administrator=False)
    await cog.antinuke_command.callback(cog, denied_ctx, "punish_on")
    denied_ctx.send.assert_awaited_once()
    assert "権限がありません" in (denied_ctx.send.await_args.kwargs["embed"].title or "")
    assert (await guild_settings.get_settings(db, GUILD)).antinuke_extra_punish_enabled is False

    # 管理者なら変更でき、詳細監査ログに残す。
    ctx = _ctx(db)
    await cog.antinuke_command.callback(cog, ctx, "detect_off")
    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.antinuke_extra_detection_enabled is False
    embed = ctx.send.await_args.kwargs["embed"]
    assert "OFF" in (embed.description or "")

    await asyncio.sleep(0)  # 監査ログの書き込み（同一トランザクション完了）を待つ
    cursor = await db.conn.execute(
        "SELECT event_type, detail FROM audit_log_events WHERE guild_id = ? ORDER BY id DESC", (GUILD,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert row["event_type"] == "antiraid_antinuke_settings"
    assert "追加トリガーの検知: ON → OFF" in json.loads(row["detail"])["changes"][0]

    await cog.antinuke_command.callback(cog, ctx, "punish_on")
    assert (await guild_settings.get_settings(db, GUILD)).antinuke_extra_punish_enabled is True
    await cog.antinuke_command.callback(cog, ctx, "unknown_action")
    assert "使い方" in (ctx.send.await_args.kwargs["embed"].title or "")
