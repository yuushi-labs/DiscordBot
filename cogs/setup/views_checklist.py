"""`/setup` の機能チェックリスト・数値詳細 Modal（Page 6/7 から開く）。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import ensure_setup_operator, error_embed, info_embed, success_embed
from services import settings_validation, tuning
from services.guild_settings import GuildSettings, update_settings

from . import paging
from .catalog import _build_checklist
from .constants import _THRESHOLD_KEYS, _WEIGHT_KEYS
from .embeds import checklist_embed, preflight_embed

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 数値詳細 Modal
# --------------------------------------------------------------------------- #
class NumbersModal(discord.ui.Modal, title="数値詳細（暫定値の上書き）"):
    def __init__(self, bot: DiscordBot, settings: GuildSettings, *, message_id: int | None = None) -> None:
        super().__init__(timeout=None, custom_id="setup:numbers:modal")
        self.bot = bot
        self.message_id = message_id
        overrides = settings.overrides or {}
        weights = {**tuning.HEAT_WEIGHTS, **(overrides.get("weights") or {})}
        thresholds = {
            **{
                stage: value * tuning.PRESET_MULTIPLIERS.get(settings.preset, 1.0)
                for stage, value in tuning.STANDARD_THRESHOLDS.items()
            },
            **(overrides.get("thresholds") or {}),
        }
        self.decay: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="減衰量（Heat / 分）",
            default=str(overrides.get("decay_per_minute", tuning.HEAT_DECAY_PER_MINUTE)),
            required=True,
        )
        self.weight_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="配点（招待,@everyone,大量メンション,絵文字,リンク）",
            default=",".join(str(weights.get(key, 0)) for key in _WEIGHT_KEYS),
            required=True,
        )
        self.threshold_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="しきい値（削除,警告,タイムアウト,隔離,Kick,BAN）",
            default=",".join(str(round(thresholds.get(key, 0), 2)) for key in _THRESHOLD_KEYS),
            required=True,
        )
        self.add_item(self.decay)
        self.add_item(self.weight_input)
        self.add_item(self.threshold_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        try:
            # 数値の形式・個数・有限性・上限の基準は Web と同じ（`services/settings_validation.py`）。
            overrides = settings_validation.parse_heat_inputs(
                self.decay.value,
                self.weight_input.value,
                self.threshold_input.value,
                weight_keys=_WEIGHT_KEYS,
                threshold_keys=_THRESHOLD_KEYS,
            )
        except ValueError:
            # Python の例外文や入力値をそのまま Embed に出さない（固定の案内を返す）。
            await interaction.response.send_message(
                embed=error_embed(
                    "数値の形式が正しくありません",
                    "減衰量・配点・しきい値は、0 以上の数値をカンマ区切りで入力してください（個数も決められた数に合わせてください）。",
                ),
                ephemeral=True,
            )
            return
        # 保存と集計の前に応答を確定させる（3 秒の期限切れで「保存できたのに失敗に見える」のを避ける）。
        await interaction.response.defer()
        try:
            await update_settings(self.bot.db, interaction.guild.id, overrides=overrides)
        except ValueError:
            # 不正値（しきい値の順序など）は保存せず、既存設定を維持する。
            await interaction.followup.send(
                embed=error_embed(
                    "数値を保存できませんでした",
                    "しきい値は 削除 → 警告 → タイムアウト → 隔離 → Kick → BAN の順に、同じか大きい数値にしてください。\n"
                    "既存の設定は変更していません。",
                ),
                ephemeral=True,
            )
            return
        refreshed = (
            await paging.refresh_message(interaction, self.bot, 6, self.message_id)
            if self.message_id is not None
            else False
        )
        await interaction.followup.send(
            embed=(
                success_embed("数値を保存しました", "Page 6 の表示を最新の設定に更新しました。")
                if refreshed
                else info_embed(
                    "数値を保存しました",
                    "設定は保存されています。Page 6 を開き直すと、最新の値が表示されます。",
                )
            ),
            ephemeral=True,
        )


class ChecklistView(discord.ui.View):
    """機能チェックリスト（永続 View・実行者だけに見える画面）。

    ロール名や非公開チャンネル名を出すため、この画面は ephemeral（実行者だけ）で開く。
    完了ページ（Page 7）の共有メッセージには集計の件数だけを出す。
    """

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="🩺 一括診断",
        style=discord.ButtonStyle.primary,
        custom_id="setup:checklist:preflight",
        row=0,
    )
    async def preflight(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        # 既存の設定をまとめて読むため、先に応答を確定させる（3 秒の期限切れ対策）。
        await interaction.response.defer()
        try:
            # プリフライトは権限・ロール階層・ログチャンネル・作成物の診断だけで、投稿の
            # 実在（`fetch_message()`）を使わない。パネルが多いギルドでも Discord API の
            # 応答待ちにしないよう、浅い集計で作る（実在確認は「読み直す」で行う）。
            checklist = await _build_checklist(self.bot, interaction.guild, deep=False)
        except Exception:
            logger.exception("一括プリフライトに失敗しました guild=%s", interaction.guild.id)
            await interaction.edit_original_response(
                embed=error_embed(
                    "プリフライトを実行できませんでした",
                    "設定の一部を読めませんでした。時間をおいて、もう一度お試しください。",
                ),
                view=ChecklistView(self.bot),
            )
            return
        await interaction.edit_original_response(
            embed=preflight_embed(checklist.preflight), view=ChecklistView(self.bot)
        )

    @discord.ui.button(
        label="📋 再読み込み",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:checklist:refresh",
        row=0,
    )
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        await interaction.response.defer()
        try:
            checklist = await _build_checklist(self.bot, interaction.guild)
        except Exception:
            logger.exception("機能チェックリストを作れませんでした guild=%s", interaction.guild.id)
            await interaction.edit_original_response(
                embed=error_embed(
                    "チェックリストを作れませんでした",
                    "設定の一部を読めませんでした。時間をおいて、もう一度お試しください。",
                ),
                view=ChecklistView(self.bot),
            )
            return
        await interaction.edit_original_response(embed=checklist_embed(checklist), view=ChecklistView(self.bot))

    @discord.ui.button(
        label="✖ 閉じる",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:checklist:dashboard",
        row=1,
    )
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """チェックリストを閉じる（元の `/setup` メッセージはそのまま残す）。

        旧ダッシュボード時代の `custom_id` をそのまま使う（古いメッセージのボタンも動かす）。
        この画面は常に ephemeral で開くため、閉じるときは元のメッセージを消すだけにする。
        """
        if not await ensure_setup_operator(interaction):
            return
        await interaction.response.defer()
        message = interaction.message
        if message is not None and getattr(getattr(message, "flags", None), "ephemeral", False):
            try:
                await interaction.delete_original_response()
                return
            except Exception:
                logger.exception(
                    "機能チェックリストを閉じられませんでした guild=%s", getattr(interaction.guild, "id", None)
                )
        try:
            await interaction.edit_original_response(
                embed=info_embed("チェックリストを閉じました", "元の `/setup` 画面はそのまま残っています。"),
                view=None,
            )
        except Exception:
            logger.exception(
                "機能チェックリストの案内を更新できませんでした guild=%s", getattr(interaction.guild, "id", None)
            )
