from __future__ import annotations

from cogs.ui import display_reason, store_reason


def test_store_reason_normalizes_without_escaping():
    assert store_reason("  理由  ") == "理由"
    assert store_reason("1 行目\r\n2 行目") == "1 行目\n2 行目"
    # 保存時はエスケープしない（表示時にだけエスケープする）。
    assert store_reason("*重要*") == "*重要*"
    assert store_reason(None) == "理由なし"
    assert store_reason("   ", default=None) is None


def test_store_reason_clips_length():
    assert len(store_reason("あ" * 1000, limit=10)) == 10
    assert store_reason("あ" * 1000, limit=10).endswith("…")


def test_display_reason_escapes_markdown():
    assert display_reason("*bold*") == r"\*bold\*"
    assert display_reason(None) == "理由なし"


def test_parse_role_tokens_supports_quoted_names():
    from cogs.ui import _split_role_tokens

    assert _split_role_tokens('Event Staff "Event Staff", 123') == ["Event", "Staff", "Event Staff", "123"]
    assert _split_role_tokens("<@&123456789012345678> 'Event Staff'") == ["<@&123456789012345678>", "Event Staff"]
