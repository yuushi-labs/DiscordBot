from __future__ import annotations

from services import antinuke, raid


def test_is_raid_window_and_threshold():
    now = 1000.0
    joins = [now - 1, now - 2, now - 3, now - 4, now - 5, now - 6, now - 7, now - 8]
    assert raid.is_raid(joins, now) is True
    assert raid.is_raid(joins[:7], now) is False
    # 窓の外は数えない
    assert raid.is_raid([now - 100] * 8, now) is False


def test_join_gate_reasons():
    reasons = raid.join_gate_reasons(1.0, False, "discord.gg/evil")
    assert len(reasons) == 3
    assert any("新規" in reason for reason in reasons)
    assert any("アイコン" in reason for reason in reasons)
    assert any("リンク" in reason for reason in reasons)
    assert raid.should_quarantine(reasons) is True


def test_join_gate_clean_account():
    reasons = raid.join_gate_reasons(30.0, True, "normal_user")
    assert reasons == []
    assert raid.should_quarantine(reasons) is False


def test_antinuke_classification():
    assert antinuke.is_dangerous("channel_delete") is True
    assert antinuke.is_dangerous("message_delete") is False
    assert antinuke.is_over_threshold("channel_delete", 3) is True
    assert antinuke.is_over_threshold("channel_delete", 2) is False
    assert antinuke.threshold_for("unknown") is None
    assert antinuke.is_admin_grant(False, True) is True
    assert antinuke.is_admin_grant(True, True) is False


def test_antinuke_create_thresholds_and_role_update():
    assert antinuke.is_dangerous("channel_create") is True
    assert antinuke.is_dangerous("role_create") is True
    assert antinuke.is_over_threshold("channel_create", 3) is True
    assert antinuke.is_over_threshold("role_create", 3) is True
    assert antinuke.recent_count([100.0, 95.0, 80.0], 100.0, 10) == 2
    assert antinuke.should_trigger("channel_delete", [100.0, 99.0, 98.0], 100.0, 10) == (True, 3)

    before = {"administrator": False, "manage_roles": False}
    after = {"administrator": True, "manage_roles": True}
    assert antinuke.role_update_adds_dangerous_permission(before, after) == "administrator"
    assert antinuke.role_update_adds_dangerous_permission(after, after) is None


def test_antinuke_action_result_and_safe_role():
    assert antinuke.action_result(role_stripped=True, timed_out=True) == "role_strip"
    assert antinuke.action_result(role_stripped=True, timed_out=False) == "role_strip_partial"
    assert antinuke.action_result(role_stripped=False, timed_out=False) == "failed"
    assert antinuke.is_safe_role({"administrator": False, "kick_members": False}) is True
    assert antinuke.is_safe_role({"administrator": False, "kick_members": True}) is False


def test_role_update_detects_administrator_only():
    # 管理者の付与だけを「管理者付与」として検知する（通常の権限変更では発動しない）。
    assert antinuke.role_update_adds_administrator({"administrator": False}, {"administrator": True}) is True
    assert antinuke.role_update_adds_administrator({"administrator": True}, {"administrator": True}) is False
    assert (
        antinuke.role_update_adds_administrator(
            {"administrator": False, "manage_channels": False},
            {"administrator": False, "manage_channels": True},
        )
        is False
    )
