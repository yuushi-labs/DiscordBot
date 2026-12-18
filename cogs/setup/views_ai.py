"""`/setup` ウィザードの Step 5（AI モデレーション）の View としきい値 Modal。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import discord

from cogs.ui import ensure_setup_operator, error_embed
from services import setup_sessions
from services.settings_validation import (
    check_ai_confidence,
    check_ai_heat,
    check_ai_threshold,
    validate_ai_thresholds,
)

from .embeds import step4_embed, step5_embed
from .orchestrator import _finish_setup
from .sessions import _edited_marks, _load_session
from .views_wizard import Step4View

if TYPE_CHECKING:
    from main import DiscordBot


# --------------------------------------------------------------------------- #
# Step 5（AI モデレーション）
# --------------------------------------------------------------------------- #
class AiThresholdsModal(discord.ui.Modal, title="AI モデレーションのしきい値"):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None, custom_id="setup:ai:modal")
        self.bot = bot
        self.gray: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="グレー帯のしきい値（1〜99）", max_length=2, required=True
        )
        self.out: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="アウト帯のしきい値（1〜99）", max_length=2, required=True
        )
        self.gray_heat: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="グレー帯の Heat 加算", max_length=6, required=True
        )
        self.out_heat: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="アウト帯の Heat 加算", max_length=6, required=True
        )
        self.min_confidence: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="確信度の下限（0〜1）", max_length=4, required=True
        )
        for item in (self.gray, self.out, self.gray_heat, self.out_heat, self.min_confidence):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return

        try:
            # 数値の規則は保存層（`services/guild_settings.py`）と同じものを使う。
            gray = check_ai_threshold(self.gray.value, field_name="グレー帯のしきい値")
            out = check_ai_threshold(self.out.value, field_name="アウト帯のしきい値")
            validate_ai_thresholds(gray, out)
            gray_heat = check_ai_heat(self.gray_heat.value, field_name="グレー帯の Heat")
            out_heat = check_ai_heat(self.out_heat.value, field_name="アウト帯の Heat")
            min_confidence = check_ai_confidence(self.min_confidence.value, field_name="確信度の下限")
        except ValueError as error:
            await interaction.response.send_message(
                embed=error_embed("入力が正しくありません", str(error)), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={
                "ai_gray_threshold": gray,
                "ai_out_threshold": out,
                "ai_gray_heat": gray_heat,
                "ai_out_heat": out_heat,
                "ai_min_confidence": min_confidence,
                **_edited_marks(
                    session.draft,
                    "ai_gray_threshold",
                    "ai_out_threshold",
                    "ai_gray_heat",
                    "ai_out_heat",
                    "ai_min_confidence",
                ),
            },
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step5_embed(draft), view=Step5View(self.bot))


class Step5View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.action_select: discord.ui.Select[Any] = discord.ui.Select(
            custom_id="setup:ai:action",
            placeholder="アウト帯の処置を選ぶ",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="削除のみ", value="delete"),
                discord.SelectOption(label="削除＋警告", value="warn"),
                discord.SelectOption(label="削除＋タイムアウト", value="timeout"),
            ],
            row=2,
        )
        cast(Any, self.action_select).callback = self._on_action
        self.add_item(self.action_select)
        self.channel_select: discord.ui.ChannelSelect[Any] = discord.ui.ChannelSelect(
            custom_id="setup:ai:channels",
            placeholder="AI の対象外にするチャンネル（任意）",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=10,
            row=3,
        )
        cast(Any, self.channel_select).callback = self._on_channels
        self.add_item(self.channel_select)

    async def _draft(self, interaction: discord.Interaction):
        session = await _load_session(interaction, self.bot)
        return session

    @discord.ui.button(
        label="AI 監視を ON/OFF",
        style=discord.ButtonStyle.primary,
        custom_id="setup:ai:toggle",
        row=0,
    )
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await self._draft(interaction)
        if session is None:
            return
        enabled = not bool(session.draft.get("ai_moderation_enabled", False))
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"ai_moderation_enabled": enabled, **_edited_marks(session.draft, "ai_moderation_enabled")},
        )
        assert session is not None
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    @discord.ui.button(
        label="AI ドライランを ON/OFF",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:ai:dryrun",
        row=0,
    )
    async def toggle_dry_run(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await self._draft(interaction)
        if session is None:
            return
        dry_run = not bool(session.draft.get("ai_dry_run", True))
        session = await setup_sessions.update(
            self.bot.db, session.message_id, draft={"ai_dry_run": dry_run, **_edited_marks(session.draft, "ai_dry_run")}
        )
        assert session is not None
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    @discord.ui.button(
        label="しきい値を変更",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:ai:thresholds",
        row=1,
    )
    async def thresholds(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await self._draft(interaction)
        if session is None:
            return
        draft = session.draft
        modal = AiThresholdsModal(self.bot)
        modal.gray.default = str(draft.get("ai_gray_threshold", 40))
        modal.out.default = str(draft.get("ai_out_threshold", 70))
        modal.gray_heat.default = str(draft.get("ai_gray_heat", 3.0))
        modal.out_heat.default = str(draft.get("ai_out_heat", 8.0))
        modal.min_confidence.default = str(draft.get("ai_min_confidence", 0.6))
        await interaction.response.send_modal(modal)

    async def _on_action(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await self._draft(interaction)
        if session is None:
            return
        value = self.action_select.values[0]
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"ai_out_action": value, **_edited_marks(session.draft, "ai_out_action")},
        )
        assert session is not None
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    async def _on_channels(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await self._draft(interaction)
        if session is None:
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={
                "ai_excluded_channel_ids": [channel.id for channel in self.channel_select.values],
                **_edited_marks(session.draft, "ai_excluded_channel_ids"),
            },
        )
        assert session is not None
        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:ai:back", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await self._draft(interaction)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="quarantine")
        assert session is not None
        await interaction.response.edit_message(embed=step4_embed(session.draft), view=Step4View(self.bot))

    @discord.ui.button(label="完了する ✅", style=discord.ButtonStyle.success, custom_id="setup:ai:finish", row=1)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """下書きを部分適用で保存してダッシュボードへ戻る（できなかった項目は理由を残す）。"""
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await self._draft(interaction)
        if session is None:
            return
        await _finish_setup(interaction, self.bot, session)
