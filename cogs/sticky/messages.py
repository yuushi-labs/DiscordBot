"""スティッキーの本文・Embed の組み立てと、投稿の照合。

送信する本文と `pending_content` の照合で同じ関数を使い、Embed 化前に貼った
プレーンテキストの 1 件も見失わないようにする。
"""

from __future__ import annotations

from typing import Any

import discord

from cogs.ui import _clip, info_embed
from services import sticky as sticky_service

from .constants import EMBED_DESCRIPTION_LIMIT, STICKY_EMBED_FOOTER, STICKY_EMBED_TITLE


def sticky_body_text(content: str) -> str:
    """実際に Embed の説明文へ入る本文（投稿と照合で同じ関数を使う）。

    本文の上限（`MAX_CONTENT_LENGTH`）が将来 Embed の説明文の上限を超えても、
    投稿する文と記録する `pending_content` がずれないよう `min()` で丸める（意図した挙動）。
    """
    return _clip(content, min(sticky_service.MAX_CONTENT_LENGTH, EMBED_DESCRIPTION_LIMIT))


def sticky_embed(content: str) -> discord.Embed:
    """スティッキーの本文を Embed に収める（プレーンテキストで流れて見失わないように）。"""
    embed = info_embed(STICKY_EMBED_TITLE, sticky_body_text(content))
    embed.set_footer(text=STICKY_EMBED_FOOTER)
    return embed


def is_sticky_embed(embed: Any) -> bool:
    """その Embed がスティッキーの投稿か（見出しかフッターの固定表示で見分ける）。

    `/embed` など同じ Bot の他の Embed 投稿と本文が一致しても、取り違えて削除しないため。
    """
    if ((getattr(embed, "title", None) or "").strip()) == STICKY_EMBED_TITLE:
        return True
    footer = getattr(embed, "footer", None)
    return ((getattr(footer, "text", None) or "").strip()) == STICKY_EMBED_FOOTER


def message_matches(message: Any, expected: str) -> bool:
    """その投稿が「照合したい本文」のスティッキーか（Embed 送信・旧プレーンテキストの両対応）。

    本文（`content`）はそのまま比較し、Embed は**見出しかフッターがスティッキーのもの**で、
    説明文が一致するときだけ引き継ぐ。Embed 化する前に貼った 1 件が残っているチャンネルでも、
    再起動後に「消すべき 1 件」を見失って二重投稿しないために必要。
    """
    if ((getattr(message, "content", "") or "").strip()) == expected:
        return True
    for embed in getattr(message, "embeds", None) or []:
        if not is_sticky_embed(embed):
            continue
        description = getattr(embed, "description", None) or ""
        if description.strip() == expected:
            return True
    return False


# 送信途中の投稿を照合できないときの例外（再読み込みでも同じ型になるよう `services` 側で定義）。
SendingUnresolved = sticky_service.SendingUnresolved
