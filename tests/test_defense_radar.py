"""サーバー防衛レーダー（第 1 弾）のサービス層テスト。

- 既定値（無効・シャドウ運用・30 / 60 / 85）と保存時の検証（`低 < 中 < 高`・列挙・上限）
- プリセットの切り替えと「画面をそのまま保存」でカスタムに変わらないこと
- 採点（カテゴリ上限・時間減衰・シグナルの ON/OFF）
- バンドの決定と動作の決定（シャドウ・優先順位・二重処罰防止）
- 同一ユーザー・同一時間窓のインシデント集約（冪等）とキュー・フィードバック・監査ログ
- シミュレーションプレビュー（保存した生の事実に新しい重みを当て直す）
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from services import defense_radar as radar
from services.database import Database


def _run(coro):
    return asyncio.run(coro)


def _incident_join(path, *, guild_id: int = 1, user_id: int = 100, facts: radar.SignalFacts | None = None):
    """インシデントを作る（サービス層だけを呼ぶ）。"""

    async def run():
        database = Database(path)
        await database.connect()
        try:
            return await radar.evaluate_join(
                database,
                guild_id,
                user_id,
                facts=facts
                or radar.SignalFacts(
                    account_age_hours=2,
                    has_avatar=False,
                    joins_10m=6,
                    verify_failures=3,
                    prior_actions_30d=1,
                ),
                joined_at=datetime.now(UTC),
            )
        finally:
            await database.close()

    return _run(run())


@pytest.fixture
def path(tmp_path):
    return tmp_path / "radar.db"


# --------------------------------------------------------------------------- #
# 既定値・保存時の検証
# --------------------------------------------------------------------------- #
async def test_defaults_are_safe(db: Database):
    settings = await radar.get_settings(db, 1)
    assert settings.stored is False
    assert settings.enabled is False, "明示 opt-in（既定 OFF）"
    assert settings.shadow_mode is True, "導入直後はシャドウ運用"
    assert settings.preset == radar.PRESET_STANDARD
    assert [band.threshold for band in settings.band_list] == [30, 60, 85]
    assert [band.action for band in settings.band_list] == [
        radar.ACTION_QUEUE,
        radar.ACTION_EXTRA_VERIFY,
        radar.ACTION_QUARANTINE,
    ]
    assert settings.grace_seconds == 600
    assert settings.signal_weights[radar.SIGNALS[0].key] == {"weight": 25, "enabled": True}
    assert radar.ACTION_TIMEOUT in radar.ACTIONS
    assert "kick" not in radar.ACTIONS and "ban" not in radar.ACTIONS, "第 1 弾は自動キック / BAN を提供しない"


async def test_get_settings_does_not_write(db: Database):
    await radar.get_settings(db, 1)
    assert await radar.has_settings(db, 1) is False


async def test_save_applies_and_records_revision(db: Database):
    saved, changes = await radar.update_settings(
        db, 1, enabled=True, shadow_mode=False, log_channel_id=555, updated_by=9
    )
    assert saved.enabled is True and saved.shadow_mode is False
    assert saved.revision == 1
    assert saved.log_channel_id == 555 and saved.updated_by == 9
    assert set(changes) == {"enabled", "shadow_mode", "log_channel_id"}
    lines = radar.describe_changes(changes)
    assert any("レーダー" in line and "OFF → ON" in line for line in lines)


async def test_thresholds_must_be_increasing(db: Database):
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, bands={"mid": {"threshold": 30}})
    # 1 つだけ下げても、ほかのバンドとの順序を壊すなら拒否する。
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, bands={"low": {"threshold": 70}})
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, bands={"high": {"threshold": 50}})
    assert await radar.has_settings(db, 1) is False


async def test_threshold_range_and_action_enum(db: Database):
    for value in (0, 101, "abc", None):
        with pytest.raises(radar.RadarError):
            await radar.update_settings(db, 1, bands={"low": {"threshold": value}})
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, bands={"low": {"action": "kick"}})
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, bands={"low": {"action": "ban"}})


async def test_duration_limits(db: Database):
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, bands={"high": {"action": radar.ACTION_TIMEOUT, "duration_seconds": 10}})
    with pytest.raises(radar.RadarError):
        await radar.update_settings(
            db, 1, bands={"high": {"action": radar.ACTION_TIMEOUT, "duration_seconds": 40 * 86400}}
        )
    saved, _ = await radar.update_settings(
        db, 1, bands={"high": {"action": radar.ACTION_TIMEOUT, "duration_seconds": 1800}}
    )
    assert saved.bands[radar.BAND_HIGH].duration_seconds == 1800
    # タイムアウト以外では時間を持たない。
    saved, _ = await radar.update_settings(db, 1, bands={"high": {"action": radar.ACTION_QUEUE}})
    assert saved.bands[radar.BAND_HIGH].duration_seconds == 1800, (
        "動作を変えても時間の値は保持する（使うのは隔離・タイムアウトだけ）"
    )
    saved, _ = await radar.update_settings(db, 1, bands={"high": {"duration_seconds": 0}})
    assert saved.bands[radar.BAND_HIGH].duration_seconds is None, "0 は「時間を設定しない」"


async def test_ids_and_signal_weights_validation(db: Database):
    saved, _ = await radar.update_settings(db, 1, exempt_role_ids=["3", 1, 3], notify_role_ids=[7])
    assert saved.exempt_role_ids == [3, 1]
    assert saved.notify_role_ids == [7]
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, exempt_role_ids=["abc"])
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, exempt_role_ids=[str(index) for index in range(51)])
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, signal_weights={"unknown": {"weight": 5}})
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, signal_weights={"new_account": {"weight": 101}})
    saved, _ = await radar.update_settings(db, 1, signal_weights={"new_account": {"weight": 0, "enabled": False}})
    assert saved.weight("new_account") == 0 and saved.signal_enabled("new_account") is False
    # 指定しなかったシグナルは既定値のまま残る。
    assert saved.weight("join_burst") == 25


async def test_grace_seconds_validation(db: Database):
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, grace_seconds=-1)
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, grace_seconds=radar.MAX_GRACE_SECONDS + 1)
    saved, _ = await radar.update_settings(db, 1, grace_seconds=0)
    assert saved.grace_seconds == 0


async def test_stale_revision_is_rejected(db: Database):
    await radar.update_settings(db, 1, enabled=True)
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, enabled=False, expected_revision=0)
    saved, _ = await radar.update_settings(db, 1, enabled=False, expected_revision=1)
    assert saved.enabled is False and saved.revision == 2


async def test_preset_switches_bands_and_weights(db: Database):
    saved, changes = await radar.update_settings(db, 1, preset=radar.PRESET_STRICT)
    assert saved.preset == radar.PRESET_STRICT
    assert [band.threshold for band in saved.band_list] == [20, 45, 75]
    assert any(key.startswith("bands.low.") for key in changes)
    saved, _ = await radar.update_settings(db, 1, preset=radar.PRESET_LOOSE)
    assert [band.threshold for band in saved.band_list] == [45, 70, 90]


async def test_individual_change_marks_custom_and_unchanged_save_keeps_preset(db: Database):
    await radar.update_settings(db, 1, preset=radar.PRESET_STANDARD)
    saved, _ = await radar.update_settings(db, 1, bands={"low": {"enabled": False}})
    assert saved.preset == radar.PRESET_CUSTOM
    # いまの値のまま保存し直しても、カスタムのまま（勝手に標準へ戻さない）。
    again, _ = await radar.update_settings(db, 1, bands={"low": {"enabled": False}})
    assert again.preset == radar.PRESET_CUSTOM
    # 標準の値に戻して保存すると標準へ戻る。
    back, _ = await radar.update_settings(db, 1, bands={"low": {"enabled": True}})
    assert back.preset == radar.PRESET_STANDARD


async def test_saving_the_whole_form_without_changes_keeps_the_preset(db: Database):
    current = await radar.get_settings(db, 1)
    bands = {
        band: {
            "enabled": value.enabled,
            "threshold": value.threshold,
            "action": value.action,
            "duration_seconds": value.duration_seconds,
            "auto_release": value.auto_release,
            "require_mod_approval": value.require_mod_approval,
            "notify_channel_id": value.notify_channel_id,
        }
        for band, value in current.bands.items()
    }
    saved, _ = await radar.update_settings(db, 1, bands=bands, signal_weights=current.signal_weights)
    assert saved.preset == radar.PRESET_STANDARD, "画面をそのまま保存しただけでカスタムに変わらない"


async def test_update_band_only_touches_one_band(db: Database):
    saved, changes = await radar.update_band(db, 1, "中", threshold=55, action=radar.ACTION_QUEUE)
    assert saved.bands[radar.BAND_MID].threshold == 55
    assert saved.bands[radar.BAND_LOW].threshold == 30
    assert set(changes) == {"bands.mid.threshold", "bands.mid.action", "preset"}


# --------------------------------------------------------------------------- #
# 採点
# --------------------------------------------------------------------------- #
def _settings(**kwargs) -> radar.RadarSettings:
    settings = radar.default_settings(1)
    settings.enabled = True
    settings.shadow_mode = False
    for key, value in kwargs.items():
        setattr(settings, key, value)
    return settings


def test_score_caps_categories():
    facts = radar.SignalFacts(
        account_age_hours=1,
        has_avatar=False,
        joins_10m=10,
        verify_failures=5,
        prior_actions_30d=2,
    )
    breakdown = radar.score_facts(facts, _settings())
    assert breakdown.total == 30 + 25 + 25 + 15
    account = [item for item in breakdown.items if item.category == "account"]
    assert sum(item.points for item in account) == radar.CATEGORY_CAPS["account"]
    assert breakdown.capped == {"account": radar.CATEGORY_CAPS["account"]}


def test_score_halves_partial_signals():
    facts = radar.SignalFacts(
        account_age_hours=48, has_avatar=True, joins_10m=3, verify_failures=1, prior_actions_90d=1
    )
    breakdown = radar.score_facts(facts, _settings())
    points = {item.key: item.points for item in breakdown.items}
    assert points["new_account"] == 12
    assert points["join_burst"] == 12
    assert points["verify_failure"] == 12
    assert points["prior_moderation"] == 7
    assert "no_avatar" not in points


def test_score_respects_disabled_signals_and_zero_weights():
    settings = _settings()
    settings.signal_weights["join_burst"] = {"weight": 25, "enabled": False}
    settings.signal_weights["verify_failure"] = {"weight": 0, "enabled": True}
    facts = radar.SignalFacts(account_age_hours=1, joins_10m=10, verify_failures=9)
    breakdown = radar.score_facts(facts, settings)
    keys = {item.key for item in breakdown.items}
    assert keys == {"new_account"}


def test_score_without_facts_is_zero():
    breakdown = radar.score_facts(radar.SignalFacts(), _settings())
    assert breakdown.total == 0 and breakdown.lines == []


def test_decay_reduces_points_over_time():
    created = datetime.now(UTC)
    assert radar.decayed_points(25, created.isoformat(), now=created) == 25
    half = created + timedelta(seconds=radar.DECAY_SECONDS // 2)
    assert radar.decayed_points(25, created.isoformat(), now=half) in {12, 13}
    end = created + timedelta(seconds=radar.DECAY_SECONDS + 1)
    assert radar.decayed_points(25, created.isoformat(), now=end) == 0


def test_band_for_score_skips_disabled_bands():
    settings = _settings()
    assert radar.band_for_score(settings, 10) == radar.BAND_NONE
    assert radar.band_for_score(settings, 30) == radar.BAND_LOW
    assert radar.band_for_score(settings, 60) == radar.BAND_MID
    assert radar.band_for_score(settings, 85) == radar.BAND_HIGH
    settings.bands[radar.BAND_HIGH].enabled = False
    assert radar.band_for_score(settings, 90) == radar.BAND_MID
    settings.bands[radar.BAND_MID].enabled = False
    assert radar.band_for_score(settings, 90) == radar.BAND_LOW


# --------------------------------------------------------------------------- #
# 動作の決定（シャドウ・優先順位・二重処罰防止）
# --------------------------------------------------------------------------- #
def test_action_plan_shadow_and_disabled():
    settings = _settings(shadow_mode=True)
    plan = radar.action_plan(settings, radar.BAND_HIGH)
    assert plan.execute is False and plan.queued is True
    assert "シャドウ" in plan.reason
    settings.shadow_mode = False
    plan = radar.action_plan(settings, radar.BAND_HIGH)
    assert plan.execute is False and plan.queued is True, "高バンドは既定で Mod 承認を待つ"
    settings.shadow_mode = False
    settings.bands[radar.BAND_HIGH].require_mod_approval = False
    plan = radar.action_plan(settings, radar.BAND_HIGH)
    assert plan.execute is True and plan.action == radar.ACTION_QUARANTINE
    assert radar.action_plan(_settings(enabled=False), radar.BAND_HIGH).execute is False


def test_action_plan_defers_to_lockdown_and_verify():
    settings = _settings(shadow_mode=False)
    settings.bands[radar.BAND_HIGH].require_mod_approval = False
    for state, label in (
        (radar.PriorityState(lockdown_active=True), "ロックダウン"),
        (radar.PriorityState(verify_pending=True), "認証"),
    ):
        plan = radar.action_plan(settings, radar.BAND_HIGH, priority=state)
        assert plan.execute is False and plan.evidence_only is True
        assert label in plan.reason
        assert radar.priority_holder(state) == (
            radar.PRIORITY_LOCKDOWN if state.lockdown_active else radar.PRIORITY_VERIFY
        )
    # 警告エスカレーションはレーダーより下なので、レーダーは譲らない。
    state = radar.PriorityState(warn_escalation_pending=True)
    assert radar.radar_defers(state) == (False, "")
    assert radar.action_plan(settings, radar.BAND_HIGH, priority=state).execute is True


def test_action_plan_never_stacks_quarantine_or_timeout():
    settings = _settings(shadow_mode=False)
    settings.bands[radar.BAND_HIGH].require_mod_approval = False
    plan = radar.action_plan(settings, radar.BAND_HIGH, already_isolated=True)
    assert plan.execute is False and plan.evidence_only is True
    assert "積み増さ" in plan.reason
    settings.bands[radar.BAND_HIGH].action = radar.ACTION_TIMEOUT
    settings.bands[radar.BAND_HIGH].duration_seconds = 600
    plan = radar.action_plan(settings, radar.BAND_HIGH, already_timed_out=True)
    assert plan.execute is False and plan.evidence_only is True


def test_action_plan_holds_automatic_actions_during_the_grace_window():
    settings = _settings(shadow_mode=False, grace_seconds=600)
    settings.bands[radar.BAND_HIGH].require_mod_approval = False
    plan = radar.action_plan(settings, radar.BAND_HIGH, within_grace=True)
    assert plan.execute is False and plan.queued is True
    assert "猶予時間" in plan.reason
    plan = radar.action_plan(settings, radar.BAND_HIGH, within_grace=False)
    assert plan.execute is True


def test_action_plan_band_off_is_log_only():
    settings = _settings(shadow_mode=False)
    settings.bands[radar.BAND_LOW].enabled = False
    plan = radar.action_plan(settings, radar.BAND_LOW)
    assert plan.action == radar.ACTION_LOG_ONLY and plan.execute is False and plan.queued is False


# --------------------------------------------------------------------------- #
# インシデントの集約・キュー・フィードバック
# --------------------------------------------------------------------------- #
async def test_disabled_radar_records_join_but_no_incident(db: Database):
    await radar.record_join(db, 1, 100, joined_at=datetime.now(UTC), facts=radar.SignalFacts(account_age_hours=1))
    decision = await radar.evaluate_join(
        db,
        1,
        100,
        facts=radar.SignalFacts(account_age_hours=1, joins_10m=9),
        joined_at=datetime.now(UTC),
    )
    assert decision.incident is None
    assert decision.plan.action == radar.ACTION_LOG_ONLY
    assert {row[0] for row in await radar.recent_joins(db, 1)} == {100}, "無効でも参加記録は残る"


async def test_evaluate_join_queues_within_the_grace_window(db: Database):
    await radar.update_settings(
        db,
        1,
        enabled=True,
        shadow_mode=False,
        grace_seconds=600,
        preset=radar.PRESET_STRICT,
        bands={"high": {"require_mod_approval": False, "action": radar.ACTION_QUARANTINE}},
    )
    now = datetime.now(UTC)
    decision = await radar.evaluate_join(
        db,
        1,
        100,
        facts=radar.SignalFacts(
            account_age_hours=1, has_avatar=False, joins_10m=9, verify_failures=5, prior_actions_30d=1
        ),
        joined_at=now,
        now=now,
    )
    assert decision.band == radar.BAND_HIGH
    assert decision.plan.execute is False and decision.plan.queued is True
    assert "猶予時間" in decision.plan.reason


async def test_incident_is_idempotent_per_window(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    facts = radar.SignalFacts(account_age_hours=2, has_avatar=False, joins_10m=6, prior_actions_30d=1)
    now = datetime.now(UTC)
    first = await radar.evaluate_join(db, 1, 100, facts=facts, joined_at=now)
    second = await radar.evaluate_join(db, 1, 100, facts=facts, joined_at=now)
    assert first.created is True and second.created is False
    assert first.incident is not None and second.incident is not None
    assert first.incident.id == second.incident.id
    assert len(second.incident.signals) == len(first.incident.signals), "同じシグナルは追記しない"
    assert len(await radar.recent_incidents(db, 1)) == 1
    assert len(await radar.list_queue(db, 1)) == 1
    assert await radar.count_queue(db, 1) == 1


async def test_incident_aggregates_new_evidence_in_the_same_window(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    now = datetime.now(UTC)
    first = await radar.evaluate_join(db, 1, 100, facts=radar.SignalFacts(account_age_hours=2), joined_at=now)
    assert first.incident is not None
    second = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, verify_failures=3), joined_at=now
    )
    assert second.incident is not None and second.incident.id == first.incident.id
    keys = {item["key"] for item in second.incident.signals}
    assert keys == {"new_account", "verify_failure"}
    assert second.incident.score > first.incident.score


async def test_new_window_creates_a_new_incident(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    facts = radar.SignalFacts(account_age_hours=2)
    now = datetime.now(UTC)
    first = await radar.evaluate_join(db, 1, 100, facts=facts, joined_at=now)
    later_at = now + timedelta(seconds=radar.INCIDENT_WINDOW_SECONDS + 1)
    later = await radar.evaluate_join(db, 1, 100, facts=facts, joined_at=later_at, now=later_at)
    assert first.incident is not None and later.incident is not None
    assert first.incident.id != later.incident.id


async def test_settle_records_feedback_once_and_audits(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    settled = await radar.settle(db, 1, decision.incident.id, status=radar.STATUS_DISMISSED, actor_id=5, note="誤検知")
    assert settled is not None
    assert settled.status == radar.STATUS_DISMISSED
    assert settled.feedback == radar.FEEDBACK_FALSE_POSITIVE
    assert await radar.settle(db, 1, decision.incident.id, status=radar.STATUS_APPROVED, actor_id=6) is None
    stored = await radar.get_incident(db, 1, decision.incident.id)
    assert stored is not None and stored.status == radar.STATUS_DISMISSED and stored.decided_by == 5
    assert await radar.count_queue(db, 1) == 0
    entries = await radar.list_audit(db, 1)
    assert entries and "問題なし" in entries[0].summary


async def test_settle_rejects_unknown_status(db: Database):
    with pytest.raises(radar.RadarError):
        await radar.settle(db, 1, 1, status="open")


async def test_queue_message_lookup_and_attach(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    assert await radar.incident_by_message(db, 999) is None
    assert await radar.attach_message(db, decision.incident.id, channel_id=55, message_id=999) is True
    found = await radar.incident_by_message(db, 999)
    assert found is not None and found.id == decision.incident.id and found.channel_id == 55


async def test_audit_log_is_listed_newest_first(db: Database):
    await radar.record_audit(db, 1, action="radar.settings.update", summary="1 件目", actor_id=1, changes=["a"])
    await radar.record_audit(db, 1, action="radar.settings.preset", summary="2 件目", actor_name="管理者")
    entries = await radar.list_audit(db, 1)
    assert [entry.summary for entry in entries] == ["2 件目", "1 件目"]
    assert entries[0].actor_name == "管理者"
    assert entries[1].changes == ["a"]


async def test_prior_actions_counts_punishments(db: Database):
    now = datetime.now(UTC)
    await db.write(
        "INSERT INTO punishments (guild_id, user_id, moderator_id, action, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (1, 100, 2, "warn", "テスト", (now - timedelta(days=5)).isoformat()),
    )
    await db.write(
        "INSERT INTO punishments (guild_id, user_id, moderator_id, action, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (1, 100, 2, "warn", "古い", (now - timedelta(days=60)).isoformat()),
    )
    assert await radar.prior_actions(db, 1, 100, now=now) == (1, 2)
    assert await radar.prior_actions(db, 1, 999, now=now) == (0, 0)


# --------------------------------------------------------------------------- #
# シミュレーション
# --------------------------------------------------------------------------- #
async def test_simulation_counts_bands_with_new_weights(db: Database):
    now = datetime.now(UTC)
    for user_id, facts in (
        (1, radar.SignalFacts(account_age_hours=2, has_avatar=False, joins_10m=6)),
        (2, radar.SignalFacts(account_age_hours=2)),
        (3, radar.SignalFacts(account_age_hours=500, has_avatar=True)),
    ):
        await radar.record_join(db, 1, user_id, joined_at=now, facts=facts, now=now)
    settings = await radar.get_settings(db, 1)
    simulation = await radar.simulate(db, 1, settings)
    assert simulation.total == 3
    # 1 人目は 55 点（低）、2 人目は 25 点（対象外）、3 人目は 0 点（対象外）。
    assert simulation.counts[radar.BAND_LOW] == 1
    assert simulation.counts[radar.BAND_NONE] == 2
    # 重みを上げると、同じ事実でもバンドが上がる（設定の当て直しができる）。
    settings.signal_weights["new_account"] = {"weight": 30, "enabled": True}
    settings.signal_weights["no_avatar"] = {"weight": 0, "enabled": True}
    settings.signal_weights["join_burst"] = {"weight": 30, "enabled": True}
    raised = await radar.simulate(db, 1, settings)
    # 30 + 30 = 60 点（中）。カテゴリ上限のせいで 60 点を超えないことも確かめる。
    assert raised.counts[radar.BAND_MID] == 1
    assert raised.counts[radar.BAND_HIGH] == 0
    assert raised.total == 3


async def test_simulation_is_empty_without_joins(db: Database):
    settings = await radar.get_settings(db, 1)
    simulation = await radar.simulate(db, 1, settings)
    assert simulation.total == 0
    assert simulation.band_counts[-1][:2] == (radar.BAND_NONE, radar.BAND_NONE_LABEL)


async def test_record_join_does_not_duplicate_the_same_join(db: Database):
    joined = datetime.now(UTC)
    await radar.record_join(db, 1, 100, joined_at=joined)
    await radar.record_join(db, 1, 100, joined_at=joined)
    assert len(await radar.recent_joins(db, 1)) == 1


def test_describe_changes_covers_every_field():
    lines = radar.describe_changes(
        {
            "enabled": {"old": False, "new": True},
            "shadow_mode": {"old": True, "new": False},
            "preset": {"old": "standard", "new": "strict"},
            "grace_seconds": {"old": 600, "new": 0},
            "log_channel_id": {"old": None, "new": 5},
            "exempt_role_ids": {"old": [], "new": [1]},
            "bands.low.threshold": {"old": 30, "new": 40},
            "bands.low.action": {"old": "queue", "new": "timeout"},
            "bands.low.duration_seconds": {"old": None, "new": 600},
            "bands.low.enabled": {"old": True, "new": False},
            "signal_weights.new_account": {
                "old": {"weight": 25, "enabled": True},
                "new": {"weight": 10, "enabled": False},
            },
        }
    )
    joined = "\n".join(lines)
    assert "レーダー: OFF → ON" in joined
    assert "シャドウ運用: ON → OFF" in joined
    assert "プリセット:" in joined
    assert "猶予時間: 10 分 → 0 秒" in joined
    assert "低バンドのしきい値: 30 → 40" in joined
    assert "アカウント年齢: 25 点（ON）" in joined


# --------------------------------------------------------------------------- #
# レビュー対応（カテゴリ上限・厳密な真偽値・ログチャンネルの解除・重複参加・
# 証拠の追記・判断の確保・時間付き隔離）
# --------------------------------------------------------------------------- #
async def test_category_caps_are_configurable_and_used(db: Database):
    saved, changes = await radar.update_settings(db, 1, category_caps={"velocity": 5})
    assert saved.category_caps["velocity"] == 5
    assert saved.category_caps["account"] == radar.CATEGORY_CAPS["account"]
    assert "category_caps" in changes
    facts = radar.SignalFacts(account_age_hours=1, has_avatar=False, joins_10m=9)
    breakdown = radar.score_facts(facts, saved)
    by_key = {item.key: item.points for item in breakdown.items}
    assert by_key["join_burst"] == 5, "設定したカテゴリ上限で打ち切る"
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, category_caps={"unknown": 5})
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, category_caps={"account": 101})
    assert "カテゴリ上限" in "\n".join(radar.describe_changes(changes))


async def test_strict_booleans_do_not_treat_false_strings_as_true(db: Database):
    # `"false"` は False（`bool("false")` の True にしない）。読めない値は拒否する。
    saved, _ = await radar.update_settings(db, 1, enabled="false")
    assert saved.enabled is False
    saved, _ = await radar.update_settings(
        db,
        1,
        bands={"low": {"enabled": "false", "auto_release": "no"}},
        signal_weights={"new_account": {"enabled": "off"}},
    )
    assert saved.bands[radar.BAND_LOW].enabled is False
    assert saved.bands[radar.BAND_LOW].auto_release is False
    assert saved.signal_enabled("new_account") is False
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, enabled="maybe")
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, bands={"low": {"enabled": "maybe"}})
    with pytest.raises(radar.RadarError):
        await radar.update_settings(db, 1, signal_weights={"new_account": {"enabled": 2}})


async def test_log_channel_can_be_cleared(db: Database):
    saved, _ = await radar.update_settings(db, 1, log_channel_id=555)
    assert saved.log_channel_id == 555
    # 引数を渡さないときは変えない。
    kept, _ = await radar.update_settings(db, 1, enabled=True)
    assert kept.log_channel_id == 555
    cleared, _ = await radar.update_settings(db, 1, log_channel_id=None)
    assert cleared.log_channel_id is None


async def test_record_join_does_not_inflate_the_burst_count(db: Database):
    now = datetime.now(UTC)
    joined = now - timedelta(seconds=10)
    first = await radar.record_join(db, 1, 100, joined_at=joined, now=now)
    again = await radar.record_join(db, 1, 100, joined_at=joined, now=now)
    assert first.joins_10m == 1
    assert again.joins_10m == 1, "同じ参加を数え直して急増を水増ししない"


async def test_live_join_burst_scores_with_recorded_joins(db: Database):
    now = datetime.now(UTC)
    for other in range(200, 205):
        await radar.record_join(db, 1, other, joined_at=now, now=now)
    decision = await radar.evaluate_join(
        db, 1, 300, facts=radar.SignalFacts(account_age_hours=500, has_avatar=True), joined_at=now, now=now
    )
    assert decision.breakdown.total >= 25, "直近 10 分の参加数が採点に使われる"
    assert any(item.key == "join_burst" for item in decision.breakdown.items)


async def test_evidence_respects_category_caps_and_keeps_settled_incidents(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    now = datetime.now(UTC)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, has_avatar=False), joined_at=now, now=now
    )
    assert decision.incident is not None
    # 同じカテゴリのシグナルを後から足しても、上限を超えない。
    updated = await radar.evaluate_join(
        db,
        1,
        100,
        facts=radar.SignalFacts(account_age_hours=2, has_avatar=False, verify_failures=3),
        joined_at=now,
        now=now,
    )
    assert updated.incident is not None
    account = [item for item in updated.incident.signals if item.get("category") == "account"]
    assert sum(int(item["points"]) for item in account) <= radar.CATEGORY_CAPS["account"]
    assert updated.incident.id == decision.incident.id
    # 判断済みのインシデントは、あとから参加し直しても内容を書き換えない。
    settled = await radar.settle(db, 1, decision.incident.id, status=radar.STATUS_DISMISSED, actor_id=1, note="誤検知")
    assert settled is not None
    again = await radar.evaluate_join(
        db,
        1,
        100,
        facts=radar.SignalFacts(account_age_hours=1, has_avatar=False, joins_10m=9, verify_failures=5),
        joined_at=now,
        now=now,
    )
    assert again.incident is not None
    assert again.incident.status == radar.STATUS_DISMISSED
    assert again.incident.score == settled.score
    assert again.plan.evidence_only is True, "判断済みは処置・キュー投稿をしない"


async def test_new_evidence_updates_the_open_incident_action(db: Database):
    await radar.update_settings(
        db,
        1,
        enabled=True,
        shadow_mode=False,
        grace_seconds=0,
        preset=radar.PRESET_STRICT,
        bands={"high": {"require_mod_approval": False, "action": radar.ACTION_QUARANTINE}},
    )
    now = datetime.now(UTC)
    first = await radar.evaluate_join(db, 1, 100, facts=radar.SignalFacts(account_age_hours=2), joined_at=now, now=now)
    assert first.incident is not None
    assert first.incident.action == radar.ACTION_QUEUE
    escalated = await radar.evaluate_join(
        db,
        1,
        100,
        facts=radar.SignalFacts(
            account_age_hours=1, has_avatar=False, joins_10m=9, verify_failures=5, prior_actions_30d=1
        ),
        joined_at=now,
        now=now,
    )
    assert escalated.incident is not None
    assert escalated.incident.band == radar.BAND_HIGH
    assert escalated.incident.action == radar.ACTION_QUARANTINE, "上がったバンドの動作へ更新する"


def test_extra_verify_is_queued_not_executed():
    settings = _settings(shadow_mode=False, grace_seconds=0)
    settings.bands[radar.BAND_MID].action = radar.ACTION_EXTRA_VERIFY
    settings.bands[radar.BAND_MID].require_mod_approval = False
    plan = radar.action_plan(settings, radar.BAND_MID)
    assert plan.execute is False and plan.queued is True and plan.needs_verify is True


async def test_claim_allows_only_one_moderator(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    first = await radar.claim(db, 1, decision.incident.id, actor_id=1)
    assert first is not None and first.status == radar.STATUS_APPROVING
    assert await radar.claim(db, 1, decision.incident.id, actor_id=2) is None
    # 処置できなければ未対応へ戻し、もう一度確保できる。
    assert await radar.release_claim(db, 1, decision.incident.id) is True
    assert await radar.claim(db, 1, decision.incident.id, actor_id=2) is not None


async def test_stale_approving_can_be_reclaimed(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=datetime.now(UTC)
    )
    assert decision.incident is not None
    old = datetime.now(UTC) - timedelta(seconds=radar.STALE_APPROVING_SECONDS + 60)
    assert await radar.claim(db, 1, decision.incident.id, actor_id=1, now=old) is not None
    later = datetime.now(UTC)
    assert await radar.claim(db, 1, decision.incident.id, actor_id=2, now=later) is not None


async def test_releases_are_scheduled_and_finished(db: Database):
    await radar.update_settings(db, 1, enabled=True, preset=radar.PRESET_STRICT)
    now = datetime.now(UTC)
    decision = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=2, joins_10m=6), joined_at=now, now=now
    )
    assert decision.incident is not None
    release_id = await radar.schedule_release(
        db,
        guild_id=1,
        incident_id=decision.incident.id,
        user_id=100,
        action=radar.ACTION_QUARANTINE,
        role_id=44,
        release_at=now + timedelta(minutes=10),
    )
    assert await radar.due_releases(db, now=now) == [], "まだ期限前"
    due = await radar.due_releases(db, now=now + timedelta(minutes=11))
    assert [item.id for item in due] == [release_id]
    assert await radar.finish_release(db, release_id, status="done") is True
    assert await radar.due_releases(db, now=now + timedelta(minutes=12)) == []
    with pytest.raises(radar.RadarError):
        await radar.finish_release(db, release_id, status="unknown")


async def test_scheduling_a_new_release_supersedes_the_old_one(db: Database):
    now = datetime.now(UTC)
    first = await radar.schedule_release(
        db,
        guild_id=1,
        incident_id=1,
        user_id=100,
        action=radar.ACTION_QUARANTINE,
        role_id=44,
        release_at=now + timedelta(minutes=10),
    )
    assert first
    await radar.schedule_release(
        db,
        guild_id=1,
        incident_id=1,
        user_id=100,
        action=radar.ACTION_QUARANTINE,
        role_id=44,
        release_at=now + timedelta(minutes=20),
    )
    due = await radar.due_releases(db, now=now + timedelta(minutes=15))
    assert due == [], "古い予定は解除し、新しい予定だけを残す"


def test_action_config_problem_checks_permissions_and_role_hierarchy():
    settings = _settings()
    assert (
        radar.action_config_problem(
            settings,
            bot_permissions=radar.PERMISSION_ADMINISTRATOR,
            bot_top_role_position=50,
            quarantine_role_id=44,
            quarantine_role_position=10,
        )
        is None
    )
    assert "ロールの管理" in (
        radar.action_config_problem(
            settings,
            bot_permissions=0,
            bot_top_role_position=50,
            quarantine_role_id=44,
            quarantine_role_position=10,
        )
        or ""
    )
    assert "隔離ロールが未設定" in (
        radar.action_config_problem(
            settings,
            bot_permissions=radar.PERMISSION_ADMINISTRATOR,
            bot_top_role_position=50,
            quarantine_role_id=None,
            quarantine_role_position=None,
        )
        or ""
    )
    assert "Bot の最上位ロール以上" in (
        radar.action_config_problem(
            settings,
            bot_permissions=radar.PERMISSION_ADMINISTRATOR,
            bot_top_role_position=5,
            quarantine_role_id=44,
            quarantine_role_position=10,
        )
        or ""
    )
    # 無効なら検証しない（有効化のときに確かめる）。
    assert (
        radar.action_config_problem(
            _settings(enabled=False),
            bot_permissions=0,
            bot_top_role_position=None,
            quarantine_role_id=None,
            quarantine_role_position=None,
        )
        is None
    )
    # タイムアウトだけの構成は「メンバーをタイムアウト」を求める。
    timeout_only = _settings()
    for band in timeout_only.band_list:
        band.action = radar.ACTION_TIMEOUT
        band.duration_seconds = 600
        band.require_mod_approval = False
    assert "タイムアウト" in (
        radar.action_config_problem(
            timeout_only,
            bot_permissions=radar.PERMISSION_MANAGE_ROLES,
            bot_top_role_position=50,
            quarantine_role_id=None,
            quarantine_role_position=None,
        )
        or ""
    )


async def test_update_settings_rejects_an_unusable_action_configuration(db: Database):
    with pytest.raises(radar.RadarError):
        await radar.update_settings(
            db,
            1,
            enabled=True,
            validate_actions=True,
            bot_permissions=0,
            bot_top_role_position=50,
            quarantine_role_id=44,
            quarantine_role_position=10,
        )
    assert await radar.has_settings(db, 1) is False
    saved, _ = await radar.update_settings(
        db,
        1,
        enabled=True,
        validate_actions=True,
        bot_permissions=radar.PERMISSION_ADMINISTRATOR,
        bot_top_role_position=50,
        quarantine_role_id=44,
        quarantine_role_position=10,
    )
    assert saved.enabled is True


async def test_plan_uses_the_aggregated_score_after_new_evidence(db: Database):
    """証拠を追記したときは、合計スコア（全証拠）のバンドで動作を選び直す。"""
    await radar.update_settings(
        db,
        1,
        enabled=True,
        shadow_mode=False,
        grace_seconds=0,
        preset=radar.PRESET_STRICT,
        bands={"high": {"require_mod_approval": False, "action": radar.ACTION_QUARANTINE}},
    )
    now = datetime.now(UTC)
    high_facts = radar.SignalFacts(
        account_age_hours=1, has_avatar=False, joins_10m=9, verify_failures=5, prior_actions_30d=1
    )
    first = await radar.evaluate_join(db, 1, 100, facts=high_facts, joined_at=now, now=now)
    assert first.incident is not None and first.incident.band == radar.BAND_HIGH
    assert first.plan.execute is True
    # 2 回目は「弱い」事実でも、既存の証拠が残っているので合計は高いまま。
    second = await radar.evaluate_join(
        db, 1, 100, facts=radar.SignalFacts(account_age_hours=500), joined_at=now, now=now
    )
    assert second.incident is not None
    assert second.incident.band == radar.BAND_HIGH
    assert second.plan.execute is True, "弱い事実だけで動作を決め直さない"
    assert second.incident.action == radar.ACTION_QUARANTINE
