"""サーバー防衛レーダー（`cogs/radar.py`）の Cog テスト。

- コマンドがハイブリッド・ギルド限定・「サーバー管理」必須であること
- パネル / キュー / 根拠の Embed が安全側の原則（キック / BAN を出さない・根拠を必ず載せる）を守ること
- 自動処置の対象外（所有者・Bot・管理者・Bot 以上のロール・除外ロール）と、判断できないときの fail-closed
- 参加時の採点がサービス層へ委譲され、シャドウ運用ではキューに入るだけで処置しないこと
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from cogs import radar as radar_cog
from services import defense_radar as radar
from services import guild_settings

from .test_cogs_embed_and_mention_invariants import assert_embed_within_limits


def _incident(**overrides) -> radar.Incident:
    values = {
        "id": 7,
        "guild_id": 1,
        "user_id": 100,
        "window_key": "1",
        "score": 70,
        "band": radar.BAND_MID,
        "status": radar.STATUS_OPEN,
        "queued": True,
        "shadow": True,
        "action": radar.ACTION_EXTRA_VERIFY,
        "duration_seconds": 1800,
        "facts": {
            "account_age_hours": 2,
            "has_avatar": False,
            "joins_10m": 6,
            "verify_failures": 0,
            "prior_actions_30d": 1,
            "prior_actions_90d": 1,
        },
        "signals": [
            {
                "key": "new_account",
                "label": "アカウント年齢",
                "category": "account",
                "points": 25,
                "detail": "作成から 2 時間（24 時間未満）",
                "source": "radar",
                "expires_at": "2026-12-19T00:00:00+00:00",
            },
            {
                "key": "join_burst",
                "label": "同時参加・参加急増",
                "category": "velocity",
                "points": 25,
                "detail": "直近 10 分の参加 6 人（5 人以上）",
                "source": "radar",
                "expires_at": "2026-12-19T00:00:00+00:00",
            },
        ],
        "feedback": None,
        "feedback_by": None,
        "decided_by": None,
        "decided_at": None,
        "channel_id": 55,
        "message_id": 99,
        "created_at": "2026-12-18T00:00:00+00:00",
        "updated_at": "2026-12-18T00:00:00+00:00",
    }
    values.update(overrides)
    return radar.Incident(**values)


def _settings() -> radar.RadarSettings:
    settings = radar.default_settings(1)
    settings.enabled = True
    settings.shadow_mode = False
    return settings


def _member(**overrides):
    role = SimpleNamespace(id=11, position=1)
    guild = SimpleNamespace(
        id=1,
        name="テストサーバー",
        owner_id=999,
        me=SimpleNamespace(top_role=SimpleNamespace(position=50)),
        get_role=lambda role_id: None,
        get_channel=lambda channel_id: None,
    )
    member = SimpleNamespace(
        id=100,
        bot=False,
        guild=guild,
        guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
        top_role=SimpleNamespace(position=1, name="メンバー"),
        roles=[role],
    )
    for key, value in overrides.items():
        setattr(member, key, value)
    return member


# --------------------------------------------------------------------------- #
# Embed
# --------------------------------------------------------------------------- #
def test_queue_embed_shows_the_evidence_and_never_promises_kick_or_ban():
    embed = radar_cog.queue_embed(_incident(), guild_name="テストサーバー")
    assert_embed_within_limits(embed, label="radar queue")
    text = "\n".join(f"{field.name}: {field.value}" for field in embed.fields)
    assert "70 点" in text
    assert "アカウント年齢: +25" in text
    assert "同時参加・参加急増: +25" in text
    assert "キック・BAN はこのパネルからは行いません" in text
    assert "承認して処置" in text


def test_evidence_embed_shows_source_expiry_and_facts():
    embed = radar_cog.incident_evidence_embed(_incident())
    assert_embed_within_limits(embed, label="radar evidence")
    text = "\n".join(f"{field.name}: {field.value}" for field in embed.fields)
    assert "出典: radar" in text
    assert "有効期限: 2026-12-19T00:00:00" in text
    assert "アカウント年齢: 2" in text
    assert "直近 10 分の参加: 6 人" in text


def test_panel_embed_describes_the_safe_defaults():
    settings = radar.default_settings(1)
    embed = radar_cog.panel_embed(settings, queue_count=3)
    assert_embed_within_limits(embed, label="radar panel")
    text = "\n".join(f"{field.name}: {field.value}" for field in embed.fields)
    assert "OFF（記録のみ）" in text
    assert "シャドウ運用" in text
    assert "要確認キュー: 3 件" in text
    assert "キック / BAN の自動処置はありません" in embed.description
    assert "antiraid" in text and "verify" in text


# --------------------------------------------------------------------------- #
# 安全側の原則（対象外・fail-closed）
# --------------------------------------------------------------------------- #
def test_target_problem_blocks_protected_members():
    settings = _settings()
    base = guild_settings.GuildSettings(guild_id=1)
    owner = _member(id=999)
    assert "所有者" in (radar_cog._target_problem(owner, settings, base) or "")
    bot = _member(bot=True)
    assert "Bot" in (radar_cog._target_problem(bot, settings, base) or "")
    admin = _member(id=101, guild_permissions=SimpleNamespace(administrator=True, manage_guild=False))
    assert "管理者" in (radar_cog._target_problem(admin, settings, base) or "")
    above = _member(id=102, top_role=SimpleNamespace(position=50, name="上位"))
    assert "同じか上" in (radar_cog._target_problem(above, settings, base) or "")
    no_me = _member(id=103, guild=SimpleNamespace(id=1, owner_id=999, me=None, get_role=lambda _id: None))
    assert "取得できない" in (radar_cog._target_problem(no_me, settings, base) or "")
    exempt = _member(id=104)
    settings.exempt_role_ids = [11]
    assert "除外ロール" in (radar_cog._target_problem(exempt, settings, base) or "")
    settings.exempt_role_ids = []
    assert radar_cog._target_problem(_member(id=105), settings, base) is None


def test_parse_yes_no():
    for value in ("yes", "YES", "on", "はい", "する"):
        assert radar_cog._parse_yes_no(value, field_name="自動解除") is True
    for value in ("no", "off", "いいえ", "しない"):
        assert radar_cog._parse_yes_no(value, field_name="自動解除") is False
    with pytest.raises(radar.RadarError):
        radar_cog._parse_yes_no("maybe", field_name="自動解除")


def test_format_timeout_reads_timed_out_until():
    active = _member(timed_out_until=datetime.now(UTC) + timedelta(minutes=5))
    assert radar_cog._format_timeout(active) is True
    expired = _member(timed_out_until=datetime.now(UTC) - timedelta(minutes=5))
    assert radar_cog._format_timeout(expired) is False
    assert radar_cog._format_timeout(_member(timed_out_until=None)) is False


def test_no_kick_or_ban_actions_are_offered():
    assert set(radar.ACTIONS) == {
        radar.ACTION_LOG_ONLY,
        radar.ACTION_QUEUE,
        radar.ACTION_EXTRA_VERIFY,
        radar.ACTION_QUARANTINE,
        radar.ACTION_TIMEOUT,
    }
    for value in radar.ACTION_LABELS.values():
        assert "キック" not in value and "BAN" not in value


# --------------------------------------------------------------------------- #
# コマンド・View
# --------------------------------------------------------------------------- #
def test_commands_are_hybrid_guild_only_and_manager_only(bot):
    cog = bot.get_cog("Radar")
    assert cog is not None
    group = cog.radar_group
    assert isinstance(group, (discord.ext.commands.HybridGroup, discord.ext.commands.HybridCommand))
    all_commands = [group, *group.commands]
    for command in all_commands:
        assert command.app_command.guild_only is True, command.qualified_name
        assert command.checks, f"{command.qualified_name} に権限チェックがありません"
    names = {command.name for command in all_commands}
    assert {"radar", "panel", "status", "queue", "preset", "shadow", "band"} <= names


def test_persistent_views_have_fixed_custom_ids():
    panel = radar_cog.RadarPanelView()
    queue = radar_cog.RadarQueueView()
    for view in (panel, queue):
        assert view.timeout is None
    panel_ids = {child.custom_id for child in panel.children if getattr(child, "custom_id", None)}
    assert {"radar:panel:preset", "radar:panel:shadow", "radar:panel:low", "radar:panel:mid"} <= panel_ids
    queue_ids = {child.custom_id for child in queue.children if getattr(child, "custom_id", None)}
    assert queue_ids == {"radar:queue:approve", "radar:queue:dismiss", "radar:queue:evidence"}


def test_band_modals_have_fixed_ids():
    for band, modal in radar_cog.BAND_MODALS.items():
        assert band in radar.BANDS
        expected = f"radar:band:{band}"
        assert expected == modal.MODAL_ID


# --------------------------------------------------------------------------- #
# 参加時の採点（シャドウ運用では処置しない）
# --------------------------------------------------------------------------- #
async def test_member_join_in_shadow_mode_creates_a_queue_incident(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await radar.update_settings(
        db,
        1,
        enabled=True,
        shadow_mode=True,
        preset=radar.PRESET_STRICT,
        log_channel_id=55,
    )
    now = datetime.now(UTC)
    member = SimpleNamespace(
        id=100,
        bot=False,
        guild=SimpleNamespace(
            id=1,
            name="テストサーバー",
            owner_id=999,
            me=SimpleNamespace(top_role=SimpleNamespace(position=50)),
            get_channel=lambda channel_id: None,
            get_role=lambda role_id: None,
        ),
        guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
        top_role=SimpleNamespace(position=1, name="メンバー"),
        roles=[],
        created_at=now - timedelta(hours=2),
        joined_at=now,
        avatar=None,
        guild_avatar=None,
        timed_out_until=None,
    )
    await cog.on_member_join(member)
    queue = await radar.list_queue(db, 1)
    assert len(queue) == 1
    assert queue[0].shadow is True
    assert queue[0].status == radar.STATUS_OPEN
    assert queue[0].score >= 20
    assert await radar.recent_joins(db, 1)


async def test_member_join_with_disabled_radar_only_records(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    now = datetime.now(UTC)
    member = SimpleNamespace(
        id=200,
        bot=False,
        guild=SimpleNamespace(
            id=1,
            name="テストサーバー",
            owner_id=999,
            me=SimpleNamespace(top_role=SimpleNamespace(position=50)),
            get_channel=lambda channel_id: None,
            get_role=lambda role_id: None,
        ),
        guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
        top_role=SimpleNamespace(position=1, name="メンバー"),
        roles=[],
        created_at=now - timedelta(hours=1),
        joined_at=now,
        avatar=None,
        guild_avatar=None,
        timed_out_until=None,
    )
    await cog.on_member_join(member)
    assert await radar.recent_incidents(db, 1) == []
    assert [row[0] for row in await radar.recent_joins(db, 1)] == [200]


async def test_bot_join_is_ignored(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await cog.on_member_join(SimpleNamespace(bot=True, guild=SimpleNamespace(id=1)))
    assert await radar.recent_joins(db, 1) == []


# --------------------------------------------------------------------------- #
# ハンドラ（パネル・キュー・Modal・コマンド）
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.modals: list[Any] = []

    def is_done(self) -> bool:
        return False

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        self.messages.append(kwargs)

    async def edit_message(self, *args: Any, **kwargs: Any) -> None:
        self.edits.append(kwargs)

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


class _FakeMessage:
    def __init__(self, message_id: int = 99) -> None:
        self.id = message_id
        self.edits: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


def _guild(*, channel_ids: set[int] | None = None, members: dict[int, Any] | None = None, roles=None):
    channels = channel_ids or set()
    roster = members or {}
    role_map = {role.id: role for role in (roles or [])}
    role_list = list(roles or [])

    class _Guild:
        id = 1
        name = "テストサーバー"
        owner_id = 999
        me = SimpleNamespace(top_role=SimpleNamespace(position=50), guild_permissions=SimpleNamespace())
        roles: list[Any] = []

        def get_channel(self, channel_id: int):
            if channel_id not in channels:
                return None
            return _channel(channel_id)

        def get_role(self, role_id: int):
            return role_map.get(role_id)

        def get_member(self, user_id: int):
            return roster.get(user_id)

        async def fetch_member(self, user_id: int):
            member = roster.get(user_id)
            if member is None:
                raise discord.HTTPException(SimpleNamespace(status=404, reason="Not Found"), "not found")
            return member

    _Guild.roles = role_list
    return _Guild()


class _Channel:
    def __init__(self, channel_id: int) -> None:
        self.id = channel_id
        self.sent: list[dict[str, Any]] = []
        self._next_id = 1000

    async def send(self, **kwargs: Any):
        self.sent.append(kwargs)
        self._next_id += 1
        return SimpleNamespace(id=self._next_id)


def _channel(channel_id: int) -> _Channel:
    return _Channel(channel_id)


def _interaction(bot, guild, *, user=None, message=None, roles=()):
    interaction = SimpleNamespace(
        client=bot,
        guild=guild,
        user=user or SimpleNamespace(id=1, is_actor=True, guild_permissions=SimpleNamespace(administrator=True)),
        message=message,
        response=_FakeResponse(),
    )
    return interaction


@pytest.fixture
def manager(bot, monkeypatch):
    """`_manager_problem` を「権限あり」に差し替える（`discord.Member` の偽物で検証するため）。

    拡張のロードはモジュールを作り直すため、テスト側の import ではなく **Cog のメソッドが
    見ているモジュールのグローバル**を差し替える。
    """
    cog = bot.get_cog("Radar")
    globals_ = cog.handle_panel_shadow.__globals__
    monkeypatch.setitem(globals_, "_manager_problem", lambda interaction: None)
    monkeypatch.setitem(globals_, "member_is_moderator", lambda member, settings: getattr(member, "is_actor", False))


async def test_panel_shadow_and_preset_handlers_update_the_settings(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    guild = _guild()
    interaction = _interaction(bot, guild)
    await cog.handle_panel_shadow(interaction)
    assert (await radar.get_settings(db, 1)).shadow_mode is False
    assert interaction.response.edits, "パネルを描き直す"
    await cog.handle_panel_preset(interaction, radar.PRESET_STRICT)
    settings = await radar.get_settings(db, 1)
    assert settings.preset == radar.PRESET_STRICT
    assert [band.threshold for band in settings.band_list] == [20, 45, 75]
    entries = await radar.list_audit(db, 1)
    assert {entry.action for entry in entries} >= {"radar.settings.shadow_mode", "radar.settings.preset"}


async def test_panel_band_opens_the_modal_with_current_values(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    interaction = _interaction(bot, _guild())
    await cog.handle_panel_band(interaction, radar.BAND_MID)
    assert interaction.response.modals
    modal = interaction.response.modals[0]
    assert modal.custom_id == "radar:band:mid"
    assert str(modal.threshold.value) == "60"


async def test_band_modal_saves_and_rejects_invalid_values(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    interaction = _interaction(bot, _guild())
    await cog.handle_band_modal(
        interaction,
        band=radar.BAND_HIGH,
        threshold="80",
        action=radar.ACTION_TIMEOUT,
        duration_minutes="30",
        auto_release="no",
        require_mod_approval="yes",
    )
    settings = await radar.get_settings(db, 1)
    band = settings.bands[radar.BAND_HIGH]
    assert band.threshold == 80
    assert band.action == radar.ACTION_TIMEOUT
    assert band.duration_seconds == 1800
    assert band.auto_release is False and band.require_mod_approval is True
    assert interaction.response.messages, "保存後のパネルを返す"
    # 低 < 中 < 高 を壊す入力は拒否し、DB は変えない。
    before = (await radar.get_settings(db, 1)).bands[radar.BAND_LOW].threshold
    bad = _interaction(bot, _guild())
    await cog.handle_band_modal(
        bad,
        band=radar.BAND_LOW,
        threshold="90",
        action=radar.ACTION_QUEUE,
        duration_minutes="",
        auto_release="yes",
        require_mod_approval="no",
    )
    assert "低 < 中 < 高" in str(bad.response.messages[0]["embed"].description)
    assert (await radar.get_settings(db, 1)).bands[radar.BAND_LOW].threshold == before
    # 動作の綴りが違う入力も拒否する。
    bad_action = _interaction(bot, _guild())
    await cog.handle_band_modal(
        bad_action,
        band=radar.BAND_LOW,
        threshold="10",
        action="kick",
        duration_minutes="",
        auto_release="yes",
        require_mod_approval="no",
    )
    assert "動作" in str(bad_action.response.messages[0]["embed"].description)


async def test_panel_queue_lists_the_pending_incidents(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    empty = _interaction(bot, _guild())
    await cog.handle_panel_queue(empty)
    assert "ありません" in str(empty.response.messages[0]["embed"].description)
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    await radar.evaluate_join(
        db,
        1,
        100,
        facts=radar.SignalFacts(account_age_hours=2, joins_10m=6),
        joined_at=datetime.now(UTC),
    )
    interaction = _interaction(bot, _guild())
    await cog.handle_panel_queue(interaction)
    text = str(interaction.response.messages[0]["embed"].description)
    assert "#1" in text and "100" in text and "承認" in text


async def test_queue_dismiss_marks_the_incident_and_edits_the_message(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT, log_channel_id=55)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    message = _FakeMessage(321)
    await radar.attach_message(db, decision.incident.id, channel_id=55, message_id=message.id)
    interaction = _interaction(bot, _guild(), message=message)
    await cog.handle_queue_action(interaction, decision.incident, action="dismiss")
    assert interaction.response.messages, interaction.response.messages
    stored = await radar.get_incident(db, 1, decision.incident.id)
    assert stored is not None and stored.status == radar.STATUS_DISMISSED
    assert stored.feedback == radar.FEEDBACK_FALSE_POSITIVE
    assert message.edits, "キューのメッセージを最新にする"


async def test_queue_approve_in_shadow_mode_only_records_feedback(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await radar.update_settings(db, 1, enabled=True, shadow_mode=True, preset=radar.PRESET_STRICT)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    interaction = _interaction(bot, _guild(), message=_FakeMessage())
    await cog.handle_queue_action(interaction, decision.incident, action="approve")
    stored = await radar.get_incident(db, 1, decision.incident.id)
    assert stored is not None and stored.status == radar.STATUS_APPROVED
    assert "自動処置は行っていません" in str(interaction.response.messages[0]["embed"].description)


async def test_queue_action_is_rejected_when_already_settled(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    await radar.settle(db, 1, decision.incident.id, status=radar.STATUS_DISMISSED, actor_id=1)
    settled = await radar.get_incident(db, 1, decision.incident.id)
    assert settled is not None
    interaction = _interaction(bot, _guild())
    await cog.handle_queue_action(interaction, settled, action="dismiss")
    assert "すでに処理済み" in str(interaction.response.messages[0]["embed"].title)


async def test_queue_approve_executes_quarantine_with_the_configured_role(bot, db, manager, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    # ロールの階層・危険権限の検証は `cogs/ui.py` 側のテストで固定しているため、ここでは通す。
    monkeypatch.setitem(cog.apply_action.__globals__, "role_assign_problem", lambda *args, **kwargs: None)
    await guild_settings.update_settings(db, 1, quarantine_role_id=44)
    await radar.update_settings(
        db, 1, enabled=True, shadow_mode=False, grace_seconds=0, preset=radar.PRESET_STRICT, log_channel_id=55
    )
    await radar.update_settings(
        db, 1, bands={"high": {"require_mod_approval": False, "action": radar.ACTION_QUARANTINE}}
    )
    decision = await radar.evaluate_join(
        db,
        1,
        100,
        facts=radar.SignalFacts(
            account_age_hours=1,
            has_avatar=False,
            joins_10m=9,
            verify_failures=5,
            prior_actions_30d=1,
        ),
        joined_at=datetime.now(UTC),
    )
    assert decision.incident is not None and decision.plan.execute is True
    role = SimpleNamespace(id=44, position=1, name="隔離", mention="<@&44>", permissions=SimpleNamespace(value=0))
    added: list[Any] = []
    now = datetime.now(UTC)
    for other in range(200, 205):
        await radar.record_join(db, 1, other, joined_at=now)
    await db.write(
        "INSERT INTO punishments (guild_id, user_id, moderator_id, action, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (1, 100, 2, "warn", "テスト", now.isoformat()),
    )
    await db.write(
        "INSERT INTO verify_challenges (guild_id, user_id, question, answer, attempts, created_at, expires_at) "
        "VALUES (?, ?, '1+1', '2', 5, ?, ?)",
        (1, 100, now.isoformat(), now.isoformat()),
    )

    class _Target:
        id = 100
        bot = False
        guild = None
        guild_permissions = SimpleNamespace(administrator=False, manage_guild=False)
        top_role = SimpleNamespace(position=1, name="メンバー")
        roles: list[Any] = []

        async def add_roles(self, target_role, reason=""):
            added.append((target_role, reason))

    target = _Target()
    guild = _guild(roles=[role], members={100: target})
    target.guild = guild
    interaction = _interaction(bot, guild, message=_FakeMessage())
    await cog.handle_queue_action(interaction, decision.incident, action="approve")
    response = interaction.response.messages
    assert added, response[0]["embed"].title + " / " + response[0]["embed"].description if response else None
    assert added[0][0] is role
    stored = await radar.get_incident(db, 1, decision.incident.id)
    assert stored is not None and stored.status == radar.STATUS_APPROVED


async def test_apply_action_fails_closed_without_a_quarantine_routine(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    settings = await radar.get_settings(db, 1)
    base = guild_settings.GuildSettings(guild_id=1)
    incident = _incident(action=radar.ACTION_QUARANTINE)
    ok, message = await cog.apply_action(_member(id=120), incident, settings, base)
    assert ok is False and "隔離ロールが未設定" in message
    incident = _incident(action=radar.ACTION_TIMEOUT, duration_seconds=None)
    ok, message = await cog.apply_action(_member(id=121), incident, settings, base)
    assert ok is False and "時間が設定されていません" in message
    incident = _incident(action=radar.ACTION_LOG_ONLY)
    ok, message = await cog.apply_action(_member(id=122), incident, settings, base)
    assert ok is True


async def test_announce_queue_posts_and_links_the_message(bot, db, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    monkeypatch.setitem(cog.announce_queue.__globals__, "_is_text_channel", lambda channel: True)
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT, log_channel_id=55)
    channel = _channel(55)
    guild = SimpleNamespace(
        id=1,
        name="テストサーバー",
        get_channel=lambda channel_id: channel if channel_id == 55 else None,
        get_role=lambda role_id: None,
    )
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    await cog.announce_queue(guild, decision.incident)
    assert channel.sent, "キューを投稿する"
    assert "要確認" in str(channel.sent[0]["embed"].title)
    found = await radar.incident_by_message(db, 1001)
    assert found is not None and found.id == decision.incident.id


async def test_signal_facts_and_priority_state(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await db.write(
        "INSERT INTO punishments (guild_id, user_id, moderator_id, action, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (1, 100, 2, "warn", "テスト", datetime.now(UTC).isoformat()),
    )
    member = _member(id=100, created_at=datetime.now(UTC) - timedelta(hours=2), guild=_guild())
    facts = await cog.signal_facts(member)
    assert facts.account_age_hours is not None and facts.account_age_hours < 3
    assert facts.prior_actions_30d == 1
    assert await cog.priority_state(member.guild, member) == radar.PriorityState()
    await db.write(
        "INSERT INTO verify_settings (guild_id, enabled, mode, created_at, updated_at) VALUES (?, 1, 'button', ?, ?)",
        (1, datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()),
    )
    await db.write("UPDATE verify_settings SET verified_role_id = 77 WHERE guild_id = 1")
    state = await cog.priority_state(member.guild, member)
    assert state.verify_pending is True, "認証が有効で未認証なら、レーダーは譲る"


async def _fake_ctx(bot, guild, author_id: int = 1):
    replies: list[dict[str, Any]] = []

    async def reply(*args: Any, **kwargs: Any):
        replies.append(kwargs)
        return SimpleNamespace(id=1)

    ctx = SimpleNamespace(
        bot=bot,
        guild=guild,
        author=SimpleNamespace(id=author_id),
        interaction=None,
        reply=reply,
        replies=replies,
    )
    return ctx


async def test_commands_render_the_panel_status_and_queue(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    ctx = await _fake_ctx(bot, _guild())
    await cog.radar_group.callback(cog, ctx)
    assert ctx.replies and "サーバー防衛レーダー" in str(ctx.replies[0]["embed"].title)
    ctx = await _fake_ctx(bot, _guild())
    await cog.status.callback(cog, ctx)
    assert "最近のインシデント" in str(ctx.replies[0]["embed"].fields[-1].name)
    ctx = await _fake_ctx(bot, _guild())
    await cog.queue.callback(cog, ctx)
    assert "#1" in str(ctx.replies[0]["embed"].fields[0].name)
    ctx = await _fake_ctx(bot, _guild())
    await cog.panel.callback(cog, ctx)
    assert ctx.replies


async def test_queue_command_without_incidents(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    ctx = await _fake_ctx(bot, _guild())
    await cog.queue.callback(cog, ctx)
    assert "ありません" in str(ctx.replies[0]["embed"].description)


async def test_preset_and_shadow_commands(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    ctx = await _fake_ctx(bot, _guild())
    await cog.preset.callback(cog, ctx, radar.PRESET_LOOSE)
    assert (await radar.get_settings(db, 1)).preset == radar.PRESET_LOOSE
    assert "変更" in str(ctx.replies[0]["embed"].description)
    ctx = await _fake_ctx(bot, _guild())
    await cog.shadow.callback(cog, ctx, "off")
    assert (await radar.get_settings(db, 1)).shadow_mode is False
    ctx = await _fake_ctx(bot, _guild())
    with pytest.raises(ValueError):
        await cog.shadow.callback(cog, ctx, "たぶん")


async def test_band_command_changes_and_validates(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    ctx = await _fake_ctx(bot, _guild())
    await cog.band.callback(cog, ctx, "中", 55, radar.ACTION_QUEUE, None, None, None, None)
    settings = await radar.get_settings(db, 1)
    assert settings.bands[radar.BAND_MID].threshold == 55
    assert settings.bands[radar.BAND_MID].action == radar.ACTION_QUEUE
    ctx = await _fake_ctx(bot, _guild())
    await cog.band.callback(cog, ctx, "高")
    assert "変更する項目を指定してください" in str(ctx.replies[0]["embed"].description)
    ctx = await _fake_ctx(bot, _guild())
    await cog.band.callback(cog, ctx, "低", 1000, None, None, None, None, None)
    assert "しきい値" in str(ctx.replies[0]["embed"].description)
    ctx = await _fake_ctx(bot, _guild())
    await cog.band.callback(cog, ctx, "中", 60, radar.ACTION_TIMEOUT, 30, True, True, True)
    band = (await radar.get_settings(db, 1)).bands[radar.BAND_MID]
    assert band.action == radar.ACTION_TIMEOUT and band.duration_seconds == 1800


# --------------------------------------------------------------------------- #
# 永続 View のボタン（`custom_id` から呼ばれるハンドラ）
# --------------------------------------------------------------------------- #
async def _queued_incident(bot, db, **settings_overrides):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT, log_channel_id=55)
    if settings_overrides:
        await radar.update_settings(db, 1, **settings_overrides)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    await radar.attach_message(db, decision.incident.id, channel_id=55, message_id=77)
    return cog, decision.incident


def _registered_view(bot, name: str):
    """拡張が登録した永続 View（テスト側の import とは別モジュールのクラス）を取り出す。"""
    return next(view for view in bot.persistent_views if type(view).__name__ == name)


async def test_queue_view_buttons_settle_and_show_evidence(bot, db, manager):
    cog, incident = await _queued_incident(bot, db)
    view = _registered_view(bot, "RadarQueueView")
    message = _FakeMessage(77)
    interaction = _interaction(bot, _guild(), message=message)
    await view.evidence.callback(interaction)
    assert "根拠" in str(interaction.response.messages[0]["embed"].title)
    interaction = _interaction(bot, _guild(), message=message)
    await view.dismiss.callback(interaction)
    stored = await radar.get_incident(db, 1, incident.id)
    assert stored is not None and stored.status == radar.STATUS_DISMISSED


async def test_queue_view_reports_unknown_messages_and_missing_cog(bot, db, manager):
    view = _registered_view(bot, "RadarQueueView")
    interaction = _interaction(bot, _guild(), message=_FakeMessage(12345))
    await view.approve.callback(interaction)
    assert "見つかりません" in str(interaction.response.messages[0]["embed"].title)

    class _NoCog:
        def get_cog(self, name):
            return None

    interaction = _interaction(_NoCog(), _guild(), message=_FakeMessage(1))
    await view.dismiss.callback(interaction)
    assert "操作できません" in str(interaction.response.messages[0]["embed"].title)


async def test_panel_view_buttons_react(bot, db, manager):
    view = _registered_view(bot, "RadarPanelView")
    interaction = _interaction(bot, _guild())
    await view.shadow.callback(interaction)
    assert (await radar.get_settings(db, 1)).shadow_mode is False
    interaction = _interaction(bot, _guild())
    await view.refresh.callback(interaction)
    assert interaction.response.edits
    interaction = _interaction(bot, _guild())
    await view.queue.callback(interaction)
    assert interaction.response.messages
    for band_button in (view.low, view.mid, view.high):
        interaction = _interaction(bot, _guild())
        await band_button.callback(interaction)
        assert interaction.response.modals


async def test_panel_view_preset_select_applies_the_preset(bot, db, manager):
    view = _registered_view(bot, "RadarPanelView")
    select = next(child for child in view.children if isinstance(child, discord.ui.Select))
    interaction = _interaction(bot, _guild())
    select._values = [radar.PRESET_LOOSE]
    await select.callback(interaction)
    assert (await radar.get_settings(db, 1)).preset == radar.PRESET_LOOSE


async def test_panel_callbacks_refuse_without_permission(bot, db, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    globals_ = cog.handle_panel_shadow.__globals__
    monkeypatch.setitem(globals_, "_manager_problem", lambda interaction: "権限がありません")
    for call in (
        lambda interaction: cog.handle_panel_shadow(interaction),
        lambda interaction: cog.handle_panel_preset(interaction, radar.PRESET_STRICT),
        lambda interaction: cog.handle_panel_band(interaction, radar.BAND_LOW),
        lambda interaction: cog.handle_panel_queue(interaction),
    ):
        interaction = _interaction(bot, _guild())
        await call(interaction)
        assert "権限がありません" in str(interaction.response.messages[0]["embed"].title)
    await cog.handle_band_modal(
        _interaction(bot, _guild()),
        band=radar.BAND_LOW,
        threshold="10",
        action=radar.ACTION_QUEUE,
        duration_minutes="",
        auto_release="yes",
        require_mod_approval="no",
    )
    assert (await radar.get_settings(db, 1)).stored is False


async def test_queue_action_refuses_non_moderators(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    _, incident = await _queued_incident(bot, db)
    interaction = _interaction(bot, _guild())
    await cog.handle_queue_action(interaction, incident, action="dismiss")
    assert "権限がありません" in str(interaction.response.messages[0]["embed"].title)


async def test_queue_approve_reports_missing_members(bot, db, manager):
    cog, incident = await _queued_incident(bot, db, shadow_mode=False)
    interaction = _interaction(bot, _guild(members={}), message=_FakeMessage(77))
    await cog.handle_queue_action(interaction, incident, action="approve")
    assert "対象が見つかりません" in str(interaction.response.messages[0]["embed"].title)


async def test_queue_approve_reports_apply_failures(bot, db, manager):
    cog, incident = await _queued_incident(
        bot, db, shadow_mode=False, bands={"mid": {"action": radar.ACTION_QUARANTINE}}
    )
    member = _member(id=100)
    interaction = _interaction(bot, _guild(members={100: member}), message=_FakeMessage(77))
    await cog.handle_queue_action(interaction, incident, action="approve")
    # 隔離ロールが未設定 → allowlist で止まる（処置しない）。
    assert "処置できません" in str(interaction.response.messages[0]["embed"].title)
    stored = await radar.get_incident(db, 1, incident.id)
    assert stored is not None and stored.status == radar.STATUS_OPEN


async def test_member_join_executes_or_queues_when_shadow_is_off(bot, db, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    monkeypatch.setitem(cog.apply_action.__globals__, "role_assign_problem", lambda *args, **kwargs: None)
    monkeypatch.setitem(cog.announce_queue.__globals__, "_is_text_channel", lambda channel: True)
    await guild_settings.update_settings(db, 1, quarantine_role_id=44)
    await radar.update_settings(
        db, 1, enabled=True, shadow_mode=False, grace_seconds=0, preset=radar.PRESET_STRICT, log_channel_id=55
    )
    await radar.update_settings(
        db, 1, bands={"high": {"require_mod_approval": False, "action": radar.ACTION_QUARANTINE}}
    )
    role = SimpleNamespace(id=44, position=1, name="隔離", mention="<@&44>", permissions=SimpleNamespace(value=0))
    added: list[Any] = []
    now = datetime.now(UTC)
    for other in range(200, 205):
        await radar.record_join(db, 1, other, joined_at=now)
    await db.write(
        "INSERT INTO punishments (guild_id, user_id, moderator_id, action, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (1, 100, 2, "warn", "テスト", now.isoformat()),
    )
    await db.write(
        "INSERT INTO verify_challenges (guild_id, user_id, question, answer, attempts, created_at, expires_at) "
        "VALUES (?, ?, '1+1', '2', 5, ?, ?)",
        (1, 100, now.isoformat(), now.isoformat()),
    )

    class _Target:
        id = 100
        bot = False
        guild = None
        guild_permissions = SimpleNamespace(administrator=False, manage_guild=False)
        top_role = SimpleNamespace(position=1, name="メンバー")
        roles: list[Any] = []
        created_at = datetime.now(UTC) - timedelta(hours=1)
        joined_at = datetime.now(UTC)
        avatar = None
        guild_avatar = None
        timed_out_until = None

        async def add_roles(self, target_role, reason=""):
            added.append((target_role, reason))

    target = _Target()
    channel = _channel(55)
    guild = _guild(roles=[role], members={100: target}, channel_ids={55})
    guild.get_channel = lambda channel_id: channel if channel_id == 55 else None
    target.guild = guild
    await cog.on_member_join(target)
    assert added and added[0][0] is role
    incidents = await radar.recent_incidents(db, 1)
    assert incidents and incidents[0].status == radar.STATUS_APPROVED


# --------------------------------------------------------------------------- #
# レビュー対応（パネルの ON/OFF・除外ロール・ログチャンネル、根拠の権限、
# 現在の設定での承認、判断の確保、通知先、キューに載せる条件、自動解除）
# --------------------------------------------------------------------------- #
async def test_panel_handlers_toggle_enabled_exempt_roles_and_log_channel(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await guild_settings.update_settings(db, 1, quarantine_role_id=44)
    role = SimpleNamespace(id=44, position=1, name="隔離", mention="<@&44>")
    guild = _guild(roles=[role])
    guild.me = SimpleNamespace(top_role=SimpleNamespace(position=50), guild_permissions=SimpleNamespace(value=8))
    interaction = _interaction(bot, guild)
    await cog.handle_panel_enabled(interaction)
    assert (await radar.get_settings(db, 1)).enabled is True
    assert interaction.response.edits
    interaction = _interaction(bot, guild)
    await cog.handle_panel_exempt(interaction, [11, 12])
    assert (await radar.get_settings(db, 1)).exempt_role_ids == [11, 12]
    interaction = _interaction(bot, guild)
    await cog.handle_panel_exempt(interaction, [])
    assert (await radar.get_settings(db, 1)).exempt_role_ids == []
    interaction = _interaction(bot, guild)
    await cog.handle_panel_log(interaction, 55)
    assert (await radar.get_settings(db, 1)).log_channel_id == 55
    interaction = _interaction(bot, guild)
    await cog.handle_panel_log(interaction, None)
    assert (await radar.get_settings(db, 1)).log_channel_id is None
    actions = {entry.action for entry in await radar.list_audit(db, 1)}
    assert {"radar.settings.enabled", "radar.settings.exempt_roles", "radar.settings.log_channel"} <= actions


async def test_panel_handlers_save_with_the_current_revision(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    await radar.update_settings(db, 1, enabled=True)
    before = await radar.get_settings(db, 1)
    interaction = _interaction(bot, _guild())
    await cog.handle_panel_log(interaction, 55)
    after = await radar.get_settings(db, 1)
    assert after.log_channel_id == 55
    assert after.revision == before.revision + 1
    assert interaction.response.edits


async def test_queue_evidence_requires_a_moderator(bot, db):
    cog = bot.get_cog("Radar")
    assert cog is not None
    _, incident = await _queued_incident(bot, db)
    interaction = _interaction(bot, _guild())
    await cog.handle_queue_evidence(interaction, incident)
    assert "権限がありません" in str(interaction.response.messages[0]["embed"].title)


async def test_queue_approve_rechecks_the_current_settings(bot, db, manager):
    cog, incident = await _queued_incident(bot, db, shadow_mode=False)
    # キューを作ったあとにシャドウ運用へ切り替える（古いキューから処置できないこと）。
    await radar.update_settings(db, 1, shadow_mode=True)
    member = _member(id=100)
    interaction = _interaction(bot, _guild(members={100: member}), message=_FakeMessage(77))
    await cog.handle_queue_action(interaction, incident, action="approve")
    assert "自動処置は行っていません" in str(interaction.response.messages[0]["embed"].description)
    stored = await radar.get_incident(db, 1, incident.id)
    assert stored is not None and stored.status == radar.STATUS_APPROVED


async def test_second_approval_is_refused_while_the_first_is_in_progress(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    _, incident = await _queued_incident(bot, db, shadow_mode=False)
    claimed = await radar.claim(db, 1, incident.id, actor_id=1)
    assert claimed is not None
    interaction = _interaction(bot, _guild(members={100: _member(id=100)}), message=_FakeMessage(77))
    await cog.handle_queue_action(interaction, claimed, action="approve")
    assert "すでに処理中" in str(interaction.response.messages[0]["embed"].title)


async def test_announce_queue_uses_the_band_channel_and_does_not_duplicate(bot, db, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    monkeypatch.setitem(cog.announce_queue.__globals__, "_is_text_channel", lambda channel: True)
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT, log_channel_id=55)
    await radar.update_settings(db, 1, bands={"mid": {"notify_channel_id": 66}})
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None and decision.incident.band == radar.BAND_MID
    channels = {55: _channel(55), 66: _channel(66)}
    guild = SimpleNamespace(
        id=1,
        name="テストサーバー",
        get_channel=lambda channel_id: channels.get(channel_id),
        get_role=lambda role_id: None,
    )
    await cog.announce_queue(guild, decision.incident)
    assert channels[66].sent, "バンド別の通知先へ投稿する"
    assert not channels[55].sent
    refreshed = await radar.get_incident(db, 1, decision.incident.id)
    assert refreshed is not None and refreshed.message_id
    await cog.announce_queue(guild, refreshed)
    assert len(channels[66].sent) == 1, "同じインシデントを二重に投稿しない"


async def test_below_threshold_joins_do_not_post_to_the_queue(bot, db, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    monkeypatch.setitem(cog.announce_queue.__globals__, "_is_text_channel", lambda channel: True)
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT, log_channel_id=55)
    channel = _channel(55)
    now = datetime.now(UTC)
    member = SimpleNamespace(
        id=200,
        bot=False,
        guild=SimpleNamespace(
            id=1,
            name="テストサーバー",
            owner_id=999,
            me=SimpleNamespace(top_role=SimpleNamespace(position=50)),
            get_channel=lambda channel_id: channel if channel_id == 55 else None,
            get_role=lambda role_id: None,
        ),
        guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
        top_role=SimpleNamespace(position=1, name="メンバー"),
        roles=[],
        created_at=now - timedelta(days=400),
        joined_at=now,
        avatar="avatar",
        guild_avatar=None,
        timed_out_until=None,
    )
    await cog.on_member_join(member)
    assert await radar.recent_incidents(db, 1) != [], "記録はする"
    assert channel.sent == [], "しきい値に届いていない参加はキューに投稿しない"


async def test_failed_automatic_action_is_queued(bot, db, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    monkeypatch.setitem(cog.announce_queue.__globals__, "_is_text_channel", lambda channel: True)
    await radar.update_settings(
        db, 1, enabled=True, shadow_mode=False, grace_seconds=0, preset=radar.PRESET_STRICT, log_channel_id=55
    )
    await radar.update_settings(
        db, 1, bands={"high": {"require_mod_approval": False, "action": radar.ACTION_QUARANTINE}}
    )
    # 隔離ロールが未設定 → 自動処置は失敗し、要確認キューに載る。
    await guild_settings.update_settings(db, 1, quarantine_role_id=None)
    channel = _channel(55)
    now = datetime.now(UTC)
    member = SimpleNamespace(
        id=100,
        bot=False,
        guild=SimpleNamespace(
            id=1,
            name="テストサーバー",
            owner_id=999,
            me=SimpleNamespace(top_role=SimpleNamespace(position=50)),
            get_channel=lambda channel_id: channel if channel_id == 55 else None,
            get_role=lambda role_id: None,
        ),
        guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
        top_role=SimpleNamespace(position=1, name="メンバー"),
        roles=[],
        created_at=now - timedelta(hours=1),
        joined_at=now,
        avatar=None,
        guild_avatar=None,
        timed_out_until=None,
    )
    for other in range(200, 205):
        await radar.record_join(db, 1, other, joined_at=now, now=now)
    await db.write(
        "INSERT INTO punishments (guild_id, user_id, moderator_id, action, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 100, 2, "warn", "テスト", now.isoformat()),
    )
    await db.write(
        "INSERT INTO verify_challenges (guild_id, user_id, question, answer, attempts, created_at, expires_at) "
        "VALUES (?, ?, '1+1', '2', 5, ?, ?)",
        (1, 100, now.isoformat(), now.isoformat()),
    )
    await cog.on_member_join(member)
    incidents = await radar.recent_incidents(db, 1)
    assert incidents and incidents[0].queued == 1
    assert channel.sent, "処置できなかったことをキューで知らせる"
    actions = {entry.action for entry in await radar.list_audit(db, 1)}
    assert "radar.action.failed" in actions


async def test_release_due_removes_the_quarantine_role(bot, db, monkeypatch):
    cog = bot.get_cog("Radar")
    assert cog is not None
    _, incident = await _queued_incident(bot, db)
    now = datetime.now(UTC)
    release_id = await radar.schedule_release(
        db,
        guild_id=1,
        incident_id=incident.id,
        user_id=100,
        action=radar.ACTION_QUARANTINE,
        role_id=44,
        release_at=now - timedelta(seconds=1),
    )
    role = SimpleNamespace(id=44, position=1, name="隔離", mention="<@&44>", permissions=SimpleNamespace(value=0))
    removed: list[Any] = []

    class _Target:
        id = 100
        roles = [role]

        async def remove_roles(self, target_role, reason=""):
            removed.append((target_role, reason))

    target = _Target()
    guild = SimpleNamespace(id=1, get_member=lambda user_id: target, get_role=lambda role_id: role)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == 1 else None)
    processed = await cog.release_due()
    assert processed == 1
    assert removed and removed[0][0] is role
    assert await radar.due_releases(db, now=now) == []
    assert release_id
    actions = {entry.action for entry in await radar.list_audit(db, 1)}
    assert "radar.release" in actions


async def test_enabling_is_refused_when_the_bot_cannot_apply_the_actions(bot, db, manager):
    cog = bot.get_cog("Radar")
    assert cog is not None
    # Bot に「ロールの管理」が無く、隔離ロールも未設定 → 有効化（＝実処置の構成）を保存しない。
    guild = _guild()
    guild.me = SimpleNamespace(top_role=SimpleNamespace(position=50), guild_permissions=SimpleNamespace(value=0))
    interaction = _interaction(bot, guild)
    await cog.handle_panel_enabled(interaction)
    assert (await radar.get_settings(db, 1)).enabled is False
    message = interaction.response.messages[0]["embed"].description
    assert "ロールの管理" in message
