"""`/setup` ダッシュボードから開くウェルカム設定の Modal と永続 View。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import discord

from cogs.ui import channel_usable_problem, ensure_setup_operator, error_embed, info_embed, success_embed
from services import welcome as welcome_service

from .constants import WELCOME_MODAL_TIMEOUT_SECONDS
from .embeds import welcome_panel_embed
from .sessions import _record_setup_change
from .validation import welcome_enable_problem

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# ウェルカム設定（ダッシュボードから開く）
# --------------------------------------------------------------------------- #
class WelcomeMessagesModal(discord.ui.Modal, title="ウェルカムメッセージの文面"):
    def __init__(self, bot: DiscordBot, settings: welcome_service.WelcomeSettings) -> None:
        # `custom_id` は固定しない。discord.py は同じ `custom_id` の View/Modal を 1 つだけ保持するため、
        # 同時に開いた別の編集が後のインスタンスに置き換わり、送信内容が別のインスタンスへ届く。
        # インスタンスごとに一意な ID を自動生成させ、有限の寿命（`timeout`）を持たせる。
        super().__init__(timeout=WELCOME_MODAL_TIMEOUT_SECONDS)
        self.bot = bot
        # 開いた時点の値を控え、送信時に **変更された項目だけ** を保存する
        # （触っていない項目で、開いている間に別の管理者が変えた文面を古い値へ戻さない）。
        self._original_join = settings.join_message
        self._original_leave = settings.leave_message
        self.join_message: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="入室メッセージ",
            default=settings.join_message,
            style=discord.TextStyle.paragraph,
            max_length=welcome_service.MAX_MESSAGE,
            required=True,
        )
        self.leave_message: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="退室メッセージ",
            default=settings.leave_message,
            style=discord.TextStyle.paragraph,
            max_length=welcome_service.MAX_MESSAGE,
            required=True,
        )
        self.add_item(self.join_message)
        self.add_item(self.leave_message)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        if interaction.guild is None:
            return
        join_message = str(self.join_message.value)
        leave_message = str(self.leave_message.value)
        fields: dict[str, Any] = {}
        if join_message != self._original_join:
            fields["join_message"] = join_message
        if leave_message != self._original_leave:
            fields["leave_message"] = leave_message
        # DB と監査記録の前に応答を保留する（3 秒の期限切れで「失敗」に見せない）。
        await interaction.response.defer()
        # 監査記録には「送信内容」ではなく、サービスがトランザクション内で確定した差分を使う
        # （正規化で同じ文面になった・別の管理者が先に同じ変更をした場合を「変更」と数えない）。
        committed: dict[str, tuple[object, object]] = {}
        try:
            if fields:
                # 文字数・空文字の検証はサービス層（`/welcome` と同じ規則）に任せる。
                updated = await welcome_service.update_settings(
                    self.bot.db, interaction.guild.id, changes=committed, **fields
                )
            else:
                updated = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        except ValueError as error:
            await interaction.followup.send(embed=error_embed("保存できません", str(error)), ephemeral=True)
            return
        labels = {"join_message": "入室メッセージ", "leave_message": "退室メッセージ"}
        changed = [labels[key] for key in committed if key in labels]
        if not changed:
            await self._edit_panel(interaction, updated)
            await interaction.followup.send(
                embed=info_embed("変更はありません", "文面は変わっていません。"), ephemeral=True
            )
            return
        await _record_setup_change(
            self.bot,
            interaction.guild,
            actor=interaction.user,
            changes=[f"ウェルカムの{'・'.join(changed)}の文面を変更"],
        )
        await self._edit_panel(interaction, updated)
        await interaction.followup.send(
            embed=success_embed("文面を保存しました", f"{'・'.join(changed)}を更新しました。"),
            ephemeral=True,
        )

    async def _edit_panel(self, interaction: discord.Interaction, settings: welcome_service.WelcomeSettings) -> None:
        """モーダルを開いた元のメッセージ（パネル）を更新する（defer 後はこちらを使う）。"""
        if interaction.guild is None or interaction.message is None:
            return
        try:
            await interaction.message.edit(
                embed=welcome_panel_embed(settings, interaction.guild), view=WelcomeSetupView(self.bot)
            )
        except discord.HTTPException:
            logger.warning("ウェルカム設定パネルを更新できませんでした guild=%s", interaction.guild.id)


class WelcomeSetupView(discord.ui.View):
    """`/setup` ダッシュボードから開くウェルカム設定（永続 View）。"""

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.channel_select: discord.ui.ChannelSelect[Any] = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text],
            custom_id="setup:welcome:channel",
            placeholder="通知チャンネルを選択",
            min_values=1,
            max_values=1,
            row=0,
        )
        cast(Any, self.channel_select).callback = self._on_channel
        self.add_item(self.channel_select)

    @discord.ui.button(
        label="ON / OFF",
        style=discord.ButtonStyle.primary,
        custom_id="setup:welcome:toggle",
        row=1,
    )
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        if interaction.guild is None:
            return
        current = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        problem = welcome_enable_problem(interaction, current)
        if problem:
            await interaction.response.send_message(embed=error_embed("有効にできません", problem), ephemeral=True)
            return
        # 「このロールなら再開してよい」と確認した範囲。反転トランザクション内でロールが
        # 増えていたら再開しない（確認していないロールを配らない）。
        approved = list(current.auto_role_ids) if not current.enabled and current.auto_role_ids else []
        # 設定の保存の前に応答を保留する（3 秒の期限切れで「失敗」に見せない）。
        await interaction.response.defer()
        # 反転はサービス側の 1 トランザクションで行う（読んでから反転すると同時操作で失われる）。
        # 変更前後の値もサービスが返す（commit 後の読み直しで別の操作の結果を混ぜない）。
        try:
            updated, was_enabled = await welcome_service.toggle_enabled(
                self.bot.db,
                interaction.guild.id,
                allow_role_resume=problem is None,
                approved_auto_role_ids=approved,
            )
        except ValueError as error:
            await interaction.followup.send(embed=error_embed("有効にできません", str(error)), ephemeral=True)
            return
        note = f"ウェルカム: {'ON' if was_enabled else 'OFF'} → {'ON' if updated.enabled else 'OFF'}"
        await _record_setup_change(self.bot, interaction.guild, actor=interaction.user, changes=[note])
        await interaction.edit_original_response(
            embed=welcome_panel_embed(updated, interaction.guild), view=WelcomeSetupView(self.bot)
        )
        body = note
        if updated.auto_role_ids:
            body += (
                "\n自動付与ロールが設定されているため、参加時のロール付与も再開します。"
                if updated.enabled
                else "\n自動付与ロールが設定されているため、その付与も停止します。"
            )
        if updated.enabled and updated.channel_id is None:
            body += "\n通知チャンネルが未設定のため、メッセージは送られません。上のセレクトで選んでください。"
        await interaction.followup.send(embed=success_embed("👋 ウェルカムを切り替えました", body), ephemeral=True)

    @discord.ui.button(
        label="✏️ 文面を編集",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:welcome:message",
        row=1,
    )
    async def edit_messages(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        settings = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        await interaction.response.send_modal(WelcomeMessagesModal(self.bot, settings))

    @discord.ui.button(
        label="◀ ダッシュボードへ戻る",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:welcome:back",
        row=2,
    )
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        # ダッシュボードの集計を読む前に応答を確定させる（3 秒の期限切れ対策）。
        await interaction.response.defer()
        # ダッシュボード View はこのモジュールの View を参照するため、循環 import を避けて
        # 戻るときだけ取り込む。
        from .views_dashboard import _dashboard_message

        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)

    async def _on_channel(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        if interaction.guild is None:
            return
        target = interaction.guild.get_channel(self.channel_select.values[0].id)
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("設定できません", "テキストチャンネルを選んでください。"), ephemeral=True
            )
            return
        if problem := channel_usable_problem(target, interaction.user):
            await interaction.response.send_message(embed=error_embed("設定できません", problem), ephemeral=True)
            return
        me = interaction.guild.me
        if me is not None:
            permissions = target.permissions_for(me)
            if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                await interaction.response.send_message(
                    embed=error_embed(
                        "設定できません",
                        f"Bot が {target.mention} に Embed を投稿できません"
                        "（閲覧・送信・埋め込みリンクの権限を確認してください）。",
                    ),
                    ephemeral=True,
                )
                return
        # 設定の保存の前に応答を保留する（3 秒の期限切れで「失敗」に見せない）。
        await interaction.response.defer()
        # 監査記録には、サービスがトランザクション内で確定した変更前後を使う。
        committed: dict[str, tuple[object, object]] = {}
        updated = await welcome_service.update_settings(
            self.bot.db, interaction.guild.id, changes=committed, channel_id=target.id
        )
        change = committed.get("channel_id")
        if change is None:
            await interaction.edit_original_response(
                embed=welcome_panel_embed(updated, interaction.guild), view=WelcomeSetupView(self.bot)
            )
            await interaction.followup.send(
                embed=info_embed("変更はありません", f"通知先はすでに {target.mention} です。"), ephemeral=True
            )
            return
        old_label = f"<#{change[0]}>" if change[0] else "未設定"
        await _record_setup_change(
            self.bot,
            interaction.guild,
            actor=interaction.user,
            changes=[f"ウェルカムの通知先: {old_label} → <#{target.id}>"],
        )
        await interaction.edit_original_response(
            embed=welcome_panel_embed(updated, interaction.guild), view=WelcomeSetupView(self.bot)
        )
        body = f"{target.mention} に送ります。"
        if not updated.enabled:
            body += "\n現在は OFF です。ON にするには「ON / OFF」を押してください。"
        await interaction.followup.send(embed=success_embed("通知チャンネルを設定しました", body), ephemeral=True)
