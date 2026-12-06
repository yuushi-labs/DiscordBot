from __future__ import annotations

from services import antispam
from services.antispam import Signal


def test_detect_invite_link():
    signals = antispam.detect_signals("参加はこちら discord.gg/abc123 です")
    assert [signal.kind for signal in signals] == ["invite"]


def test_own_server_invite_is_not_flagged():
    content = "招待: https://discord.gg/ourcode"
    assert antispam.detect_signals(content, own_invite_codes={"ourcode"}) == []
    assert [s.kind for s in antispam.detect_signals(content, own_invite_codes={"other"})] == ["invite"]
    # 他サーバーの招待が混ざっていれば検知する。
    mixed = "https://discord.gg/ourcode https://discord.gg/evilcode"
    assert [s.kind for s in antispam.detect_signals(mixed, own_invite_codes={"ourcode"})] == ["invite"]


def test_detect_normal_link():
    signals = antispam.detect_signals("https://example.com/page")
    assert [signal.kind for signal in signals] == ["link"]


def test_everyone_and_mass_mention_are_exclusive():
    assert [s.kind for s in antispam.detect_signals("hi", everyone=True)] == ["everyone"]
    assert [s.kind for s in antispam.detect_signals("hi", mention_count=5)] == ["mass_mention"]
    assert [s.kind for s in antispam.detect_signals("hi", mention_count=2)] == []


def test_emoji_detection_counts_custom_and_unicode():
    assert antispam.count_emojis("😀😀") == 2
    assert antispam.count_emojis("<:party:123456789012345678>") == 1
    signals = antispam.detect_signals("test", emoji_count=8)
    assert [signal.kind for signal in signals] == ["emoji"]


def test_compound_emoji_count_as_one():
    # 家族（ZWJ 連結）・肌色修飾子・国旗・キーキャップは表示上 1 個。
    assert antispam.count_emojis("👨‍👩‍👧‍👦") == 1
    assert antispam.count_emojis("👍🏽") == 1
    assert antispam.count_emojis("🇯🇵") == 1
    assert antispam.count_emojis("1️⃣") == 1
    assert antispam.count_emojis("👨‍👩‍👧‍👦👨‍👩‍👧‍👦") == 2


def test_detect_rapid():
    now = 1000.0
    timestamps = [now - 1, now - 2, now - 3, now - 4, now - 5]
    assert antispam.detect_rapid(timestamps, now) is not None
    assert antispam.detect_rapid(timestamps[:4], now) is None


def test_detect_similar():
    assert antispam.detect_similar(["こんにちは世界"], "こんにちは世界！") is not None
    assert antispam.detect_similar(["まったく別の文章です"], "今日はいい天気ですね") is None
    assert antispam.is_similar("abc", "abc") is True


def test_total_weight_and_rule():
    signals = [Signal("invite"), Signal("emoji")]
    assert antispam.total_weight(signals) == 7.0
    assert antispam.total_weight(signals, {"invite": 1.0, "emoji": 1.0}) == 2.0
    assert antispam.combine_rule(signals) == "invite+emoji"
    assert antispam.combine_rule([]) == "none"


def test_own_invite_with_other_link_is_still_flagged():
    # 自サーバーの招待を添えても、別の URL があればリンクとして検知する。
    content = "https://discord.gg/ourcode https://example.org"
    assert [s.kind for s in antispam.detect_signals(content, own_invite_codes={"ourcode"})] == ["link"]
    # 自サーバーの招待だけの本文は引き続き除外する。
    only_own = "https://discord.gg/ourcode"
    assert antispam.detect_signals(only_own, own_invite_codes={"ourcode"}) == []
