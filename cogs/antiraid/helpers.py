"""荒らし対策 Cog 共通の小さなヘルパー（単調時計・payload の読み取り・メッセージ判定・ID 解析）。"""

from __future__ import annotations

import time
from typing import Any

import discord

from services import antinuke, tuning


def _monotonic() -> float:
    """クールダウン用の単調時計（テストで差し替えられるよう 1 か所にまとめる）。"""
    return time.monotonic()


def _permission_map(permissions: discord.Permissions) -> dict[str, bool]:
    return {name: bool(getattr(permissions, name, False)) for name in antinuke.DANGEROUS_PERMISSION_NAMES}


def _diff_map(diff: Any) -> dict[str, bool]:
    return {name: bool(getattr(diff, name, False)) for name in antinuke.DANGEROUS_PERMISSION_NAMES}


def _payload_id(value: object) -> int | None:
    """`view_states` の payload から ID を厳密に読む（読めなければ `None`）。

    `int()` は `True` を 1・`12.9` を 12 にしてしまうため、壊れた行・手で書き換えられた行で
    **別の検知や別のメンバー**を操作してしまう。bool・小数・`Infinity`（JSON に書ける）・
    正でない値・数字でない文字列はすべて「読めない」として扱う。
    """
    if isinstance(value, (bool, float)):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        # `str.isdigit()` は上付き数字（`²`）も真になり、`int()` が失敗する。長すぎる数字列も
        # `ValueError` になるため、事前判定ではなく変換自体を捕まえる。
        try:
            number = int(value.strip())
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number > 0 else None
    return None


def _message_webhook_id(message: discord.Message) -> int | None:
    """Webhook から投稿されたメッセージの Webhook ID（通常の投稿は `None`）。"""
    webhook_id = getattr(message, "webhook_id", None)
    return int(webhook_id) if isinstance(webhook_id, int) else None


def _message_changed(before: discord.Message, after: discord.Message) -> bool:
    """編集で、ガードの判定に使う項目（本文・Embed・メンション）が変わったか。"""
    if (before.content or "") != (after.content or ""):
        return True
    if list(getattr(before, "embeds", None) or []) != list(getattr(after, "embeds", None) or []):
        return True
    if bool(before.mention_everyone) != bool(after.mention_everyone):
        return True
    if {mention.id for mention in getattr(before, "mentions", None) or []} != {
        mention.id for mention in getattr(after, "mentions", None) or []
    }:
        return True
    return {role.id for role in getattr(before, "role_mentions", None) or []} != {
        role.id for role in getattr(after, "role_mentions", None) or []
    }


def _value(obj: Any, key: str) -> Any:
    """Embed などのオブジェクトと、gateway の payload（dict）の両方から値を取り出す。"""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _message_scan_text(message: Any) -> str:
    """本文と Embed の表示テキストを 1 つにまとめる（Embed だけの招待投稿を見逃さない）。

    `discord.Embed` だけでなく、gateway の payload（dict）で渡される Embed にも対応する。
    """
    parts: list[str] = [str(getattr(message, "content", "") or "")]
    for embed in getattr(message, "embeds", None) or []:
        parts.append(str(_value(embed, "title") or ""))
        parts.append(str(_value(embed, "description") or ""))
        for embed_field in _value(embed, "fields") or []:
            parts.append(str(_value(embed_field, "name") or ""))
            parts.append(str(_value(embed_field, "value") or ""))
        parts.append(str(_value(_value(embed, "footer"), "text") or ""))
        parts.append(str(_value(_value(embed, "author"), "name") or ""))
    return "\n".join(part for part in parts if part)


class _PayloadAuthor:
    """gateway の payload から作る、最小限の送信者情報。"""

    def __init__(self, data: dict[str, Any]) -> None:
        self.id = int(data.get("id") or 0)
        self.bot = bool(data.get("bot"))
        self.name = str(data.get("username") or "")

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    def __str__(self) -> str:
        return self.name or str(self.id)


class _PayloadMessage:
    """`fetch_message` できない（履歴閲覧権限が無い）編集を、gateway の payload から扱う入れ物。

    削除は部分メッセージ（`channel.get_partial_message`）で行うため、履歴閲覧権限は要らない。
    """

    def __init__(
        self,
        *,
        guild: Any,
        channel: Any,
        message_id: int,
        data: dict[str, Any],
        webhook_id: int | None = None,
    ) -> None:
        self.id = int(message_id)
        self.guild = guild
        self.channel = channel
        self.author = _PayloadAuthor(dict(data.get("author") or {}))
        self.content = str(data.get("content") or "")
        self.embeds = list(data.get("embeds") or [])
        self.mentions = list(data.get("mentions") or [])
        self.role_mentions = [{"id": role_id} for role_id in data.get("mention_roles") or []]
        self.mention_everyone = bool(data.get("mention_everyone"))
        if webhook_id is not None:
            self.webhook_id: int | None = int(webhook_id)
        else:
            raw_webhook_id = data.get("webhook_id")
            self.webhook_id = int(raw_webhook_id) if raw_webhook_id is not None else None

    async def delete(self) -> None:
        await self.channel.get_partial_message(self.id).delete()


def _parse_snowflake(value: str | None) -> int | None:
    """`123456789012345678` / `<#123...>` / `<@&123...>` から ID を取り出す（ASCII の数字だけ）。"""
    if not value:
        return None
    text = value.strip().strip("<>").lstrip("#&@").strip()
    if not text.isascii() or not text.isdigit():
        return None
    number = int(text)
    if not 1 <= number <= tuning.MAX_SNOWFLAKE:
        return None
    return number
