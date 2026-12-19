from __future__ import annotations

import asyncio
from typing import Any

import discord

from cogs.ui import display_reason, ensure_action, store_reason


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


class _Response:
    def __init__(self) -> None:
        self.embed: discord.Embed | None = None

    def is_done(self) -> bool:
        return False

    async def send_message(self, **kwargs: Any) -> None:
        self.embed = kwargs["embed"]


class _Interaction:
    def __init__(self, member: discord.Member) -> None:
        self.guild = object()
        self.user = member
        self.response = _Response()


def _member_without(permission: str) -> discord.Member:
    member = object.__new__(discord.Member)
    member._permissions = discord.Permissions.none()
    return member


def test_ensure_action_uses_japanese_permission_label_and_next_step(monkeypatch):
    monkeypatch.setattr("cogs.ui.member_has_permission", lambda member, permission: False)
    interaction = _Interaction(_member_without("manage_messages"))

    allowed = asyncio.run(ensure_action(interaction, "manage_messages", action_label="一括削除"))

    assert allowed is False
    embed = interaction.response.embed
    assert embed is not None
    text = f"{embed.title}\n{embed.description}"
    assert "メッセージの管理" in text
    assert "manage_messages" not in text
    assert "サーバー設定 → ロール" in text
