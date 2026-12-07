from __future__ import annotations

from services import punishment_notice


def test_notice_has_server_action_rule_and_staff_hint():
    notice = punishment_notice.build_notice(
        guild_name="永山テスト",
        action="timeout",
        rule="連投・大量メンション",
        detail="3 秒以内に 5 件 / メンション 8 件",
        duration_text="10分間",
    )
    assert "永山テスト" in notice.title
    assert "タイムアウト（10分間）" in notice.description
    assert "連投・大量メンション" in notice.description
    assert "3 秒以内に 5 件" in notice.description
    assert "スタッフへ連絡" in notice.description


def test_notice_without_rule_still_has_action_and_hint():
    notice = punishment_notice.build_notice(guild_name="テスト", action="ban")
    assert "BAN" in notice.description
    assert "検知項目" not in notice.description
    assert "スタッフへ連絡" in notice.description


def test_notice_escapes_markdown_and_clips_long_text():
    notice = punishment_notice.build_notice(
        guild_name="A**B__C",
        action="kick",
        rule="あ" * 400,
        detail="1行目\n2行目",
    )
    assert "A\\*\\*B\\_\\_C" in notice.title
    assert "1行目 2行目" in notice.description
    assert "1行目\n2行目" not in notice.description
    # 長すぎる検知項目は切り詰めて Embed の上限を超えない。
    assert len(notice.description) < 4096


def test_unknown_action_label_is_kept():
    notice = punishment_notice.build_notice(guild_name="テスト", action="custom_action", rule="x")
    assert "custom_action" in notice.description
