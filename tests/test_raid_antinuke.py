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
