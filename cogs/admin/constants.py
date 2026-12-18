"""`cogs/admin` の定数（確認の種類・削除ログの色・終了処理の待ち時間）。"""

from __future__ import annotations

import discord

FINALIZE_DRAIN_TIMEOUT = 5.0

COLOR_DELETE = discord.Color.dark_red()

# 確認の種類 → (見出し, 必要な Discord 権限)
CONFIRM_KINDS: dict[str, tuple[str, str]] = {
    "ban_confirm": ("BAN", "ban_members"),
    "kick_confirm": ("キック", "kick_members"),
    "purge_confirm": ("一括削除", "manage_messages"),
    "lock_confirm": ("ロック", "manage_channels"),
}
