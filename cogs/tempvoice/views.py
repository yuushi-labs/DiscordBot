"""コントロールパネル・設定削除の確認の永続 View と、人数制限・部屋名の Modal。

View は `interaction.client.get_cog("TempVoice")` で Cog を引き、実際の処理を任せる。
"""

from __future__ import annotations

from typing import Any

import discord
from discord.ext import commands

from cogs.ui import error_embed
from services import tempvoice as tempvoice_service

from .constants import LIMIT_MODAL_TITLE, RENAME_MODAL_TITLE


class TempVoicePanelView(discord.ui.View):
    """部屋主用の永続コントロールパネル（再起動しても反応する）。"""

    def __init__(self, room: tempvoice_service.TempRoom | None = None) -> None:
        super().__init__(timeout=None)
        if room is not None:
            self.lock.label = "🔓 ロック解除" if room.locked else "🔒 ロック"
            self.hide.label = "👁 表示に戻す" if room.hidden else "🙈 非表示"

    async def _run(self, interaction: discord.Interaction, action: str) -> None:
        # TempVoice（cog.py）と循環 import にならないよう、実行時に取り込む。
        from .cog import TempVoice

        client = interaction.client
        cog = client.get_cog("TempVoice") if isinstance(client, commands.Bot) else None
        if not isinstance(cog, TempVoice):
            await interaction.response.send_message(
                embed=error_embed(
                    "操作できません",
                    "自動ボイスチャンネルの機能が読み込まれていません。時間をおいてもう一度お試しください。",
                ),
                ephemeral=True,
            )
            return
        await cog.handle_panel_action(interaction, action)

    @discord.ui.button(label="🔒 ロック", style=discord.ButtonStyle.secondary, custom_id="tempvoice:panel:lock", row=0)
    async def lock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "lock")

    @discord.ui.button(label="🙈 非表示", style=discord.ButtonStyle.secondary, custom_id="tempvoice:panel:hide", row=0)
    async def hide(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "hide")

    @discord.ui.button(label="👥 人数制限", style=discord.ButtonStyle.primary, custom_id="tempvoice:panel:limit", row=0)
    async def limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "limit")

    @discord.ui.button(label="✏️ 部屋名", style=discord.ButtonStyle.primary, custom_id="tempvoice:panel:rename", row=0)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "rename")

    @discord.ui.button(
        label="🙋 部屋主になる", style=discord.ButtonStyle.success, custom_id="tempvoice:panel:claim", row=0
    )
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "claim")

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="👑 部屋主を譲る相手を選ぶ",
        min_values=1,
        max_values=1,
        custom_id="tempvoice:panel:transfer",
        row=1,
    )
    async def transfer(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        await self._run(interaction, "transfer")

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="👢 部屋から出す人を選ぶ",
        min_values=1,
        max_values=1,
        custom_id="tempvoice:panel:kick",
        row=2,
    )
    async def kick(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        await self._run(interaction, "kick")


class TempVoiceDeleteConfirmView(discord.ui.View):
    """`/tempvoice delete` の確認（押した人とギルドの権限は都度検証する）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _run(self, interaction: discord.Interaction, *, confirm: bool) -> None:
        # TempVoice（cog.py）と循環 import にならないよう、実行時に取り込む。
        from .cog import TempVoice

        client = interaction.client
        cog = client.get_cog("TempVoice") if isinstance(client, commands.Bot) else None
        if not isinstance(cog, TempVoice):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "自動ボイスチャンネルの機能が読み込まれていません。"),
                ephemeral=True,
            )
            return
        await cog.handle_delete_confirmation(interaction, confirm=confirm)

    @discord.ui.button(label="部屋を削除", style=discord.ButtonStyle.danger, custom_id="tempvoice:delete:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, confirm=True)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="tempvoice:delete:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, confirm=False)


class TempVoiceLimitModal(discord.ui.Modal):
    """人数制限の入力フォーム（提出は `on_interaction` で受ける）。"""

    def __init__(self, current: int = 0) -> None:
        super().__init__(title=LIMIT_MODAL_TITLE, timeout=None, custom_id="tempvoice:modal:limit")
        self.value_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="人数制限（0 = 無制限・最大 99）",
            placeholder="例: 5",
            default=str(int(current)),
            max_length=2,
            required=True,
            custom_id="tempvoice:modal:limit_value",
        )
        self.add_item(self.value_input)


class TempVoiceRenameModal(discord.ui.Modal):
    """部屋名の入力フォーム（提出は `on_interaction` で受ける）。"""

    def __init__(self, current: str = "") -> None:
        super().__init__(title=RENAME_MODAL_TITLE, timeout=None, custom_id="tempvoice:modal:rename")
        self.value_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="部屋名",
            default=current[:100],
            max_length=tempvoice_service.ROOM_NAME_LIMIT,
            required=True,
            custom_id="tempvoice:modal:name_value",
        )
        self.add_item(self.value_input)


def extract_modal_value(components: Any, custom_id: str) -> str | None:
    """Modal 提出の生ペイロードから、部品の値を取り出す（入れ子をたどる）。"""
    if isinstance(components, dict):
        if components.get("custom_id") == custom_id and isinstance(components.get("value"), str):
            return str(components["value"])
        for key in ("components", "component"):
            if key in components:
                found = extract_modal_value(components[key], custom_id)
                if found is not None:
                    return found
        return None
    if isinstance(components, (list, tuple)):
        for item in components:
            found = extract_modal_value(item, custom_id)
            if found is not None:
                return found
    return None
