"""外部（DB の payload・Discord のオブジェクト）から値を安全に読む小さな関数。"""

from __future__ import annotations

from typing import Any


def _to_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _payload_int(value: Any) -> int:
    """`view_states` の payload から整数を読む（壊れた値は 0 として扱う＝一致しない）。

    `int()` は `True` を 1・`12.9` を 12 にし、`Infinity`（JSON に書ける）では
    `OverflowError` を投げるため、bool・小数・読めない値はすべて 0 として扱う。
    """
    if isinstance(value, (bool, float)):
        return 0
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        # `isdigit()` は上付き数字（`²`）も真になり `--5` も通るため、変換自体を捕まえる。
        try:
            return int(value.strip())
        except (TypeError, ValueError, OverflowError):
            return 0
    return 0


def _actor_top_position_for(author: Any, guild: Any) -> int | None:
    """実行者（メンバー）の最上位ロールの位置。オーナー・管理者は階層の制限なしで `None`。"""
    if getattr(author, "id", None) == getattr(guild, "owner_id", None):
        return None
    permissions = getattr(author, "guild_permissions", None)
    if permissions is not None and getattr(permissions, "administrator", False):
        return None
    top_role = getattr(author, "top_role", None)
    return _to_int_or_none(getattr(top_role, "position", None))
