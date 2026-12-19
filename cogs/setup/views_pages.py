"""`/setup` の Page 6（便利機能）・Page 7（完了）と旧ダッシュボードの互換ハンドラ。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Protocol, cast

import discord

from cogs.ui import (
    ensure_setup_operator,
    error_embed,
    info_embed,
    member_has_permission,
    snapshot_payload,
    success_embed,
    tempvoice_room_ids,
    warning_embed,
)
from services import setup_sessions
from services import welcome as welcome_service
from services.backup import BackupLimitReached, PayloadTooLarge, create_snapshot, record_created
from services.guild_settings import get_settings, has_settings, update_settings

from . import paging
from .catalog import _build_checklist
from .constants import _AI_KEYS, _BASE_KEYS, PENDING_ASSET_KEY
from .embeds import checklist_embed, preflight_embed, welcome_panel_embed
from .orchestrator import _finish_setup
from .sessions import _draft_from_settings, _get_or_create_session, _pending_assets
from .urls import dashboard_url
from .views_checklist import ChecklistView, NumbersModal
from .views_welcome import WelcomeSetupView

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class _LevelsCog(Protocol):
    async def apply_enabled_change(
        self, guild_id: int, *, enabled: bool | None, actor_id: int, actor_name: str
    ) -> tuple[bool, bool]: ...


# --------------------------------------------------------------------------- #
# 共有アクション（Page 6/7 と旧ダッシュボードの両方から呼ぶ）
# --------------------------------------------------------------------------- #
async def open_numbers(interaction: discord.Interaction, bot: DiscordBot) -> None:
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    settings = await get_settings(bot.db, interaction.guild.id)
    message_id = interaction.message.id if interaction.message is not None else None
    await interaction.response.send_modal(NumbersModal(bot, settings, message_id=message_id))


async def create_backup(interaction: discord.Interaction, bot: DiscordBot) -> None:
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    # 保存と監査記録で 3 秒を超えても「失敗」に見えないよう、先に応答を保留する。
    await interaction.response.defer(ephemeral=True)
    try:
        snapshot = await create_snapshot(
            bot.db,
            guild_id=interaction.guild.id,
            payload=snapshot_payload(
                interaction.guild,
                exclude_channel_ids=await tempvoice_room_ids(bot.db, interaction.guild.id),
            ),
            created_by=interaction.user.id,
        )
    except BackupLimitReached as exc:
        await interaction.followup.send(embed=warning_embed("バックアップを作成できません", str(exc)), ephemeral=True)
        return
    except PayloadTooLarge as exc:
        await interaction.followup.send(embed=error_embed("バックアップを作成できません", str(exc)), ephemeral=True)
        return
    except Exception:
        logger.exception("構成バックアップを作成できませんでした guild=%s", interaction.guild.id)
        await interaction.followup.send(
            embed=error_embed("バックアップを作成できませんでした", "時間をおいて、もう一度やり直してください。"),
            ephemeral=True,
        )
        return
    # コマンドからの作成と同じ監査記録を残す（返信より先に。返信が失敗しても記録を失わない）。
    await record_created(
        bot.db,
        interaction.guild.id,
        snapshot,
        actor_id=interaction.user.id,
        actor_name=str(interaction.user),
    )
    await interaction.followup.send(
        embed=success_embed(
            "構成バックアップを保存しました",
            f"バックアップ ID: `{snapshot.id}`（{snapshot.kind_label}）\n"
            "一覧・詳細・削除は `/backup list` から行えます。",
        ),
        ephemeral=True,
    )


async def toggle_levels(interaction: discord.Interaction, bot: DiscordBot) -> None:
    """レベル機能の ON/OFF を切り替える（`/levels toggle` と同じ権限と安全条件）。"""
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    if not member_has_permission(interaction.user, "administrator"):
        await interaction.response.send_message(
            embed=error_embed(
                "権限がありません",
                "レベル機能の ON/OFF は `/levels toggle` と同じく管理者（Administrator）権限が必要です。",
            ),
            ephemeral=True,
        )
        return
    levels_cog = cast(_LevelsCog | None, bot.get_cog("Levels"))
    if levels_cog is None:
        await interaction.response.send_message(
            embed=error_embed(
                "操作できません",
                "レベル機能が読み込まれていません。少し待ってから、もう一度お試しください。",
            ),
            ephemeral=True,
        )
        return
    # 設定の読み書きとバッファの破棄をレベル Cog のロックに任せる（フラッシュと競合させない）。
    # 反転先はロック内の最新の設定から決める（同時操作で変更を失わない）。
    await interaction.response.defer()
    before, after = await levels_cog.apply_enabled_change(
        interaction.guild.id,
        enabled=None,
        actor_id=interaction.user.id,
        actor_name=str(interaction.user),
    )
    await paging.show_page(interaction, bot, 6, deferred=True)
    note = f"レベル機能: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}"
    await interaction.followup.send(
        embed=(
            success_embed("🏆 レベル機能を切り替えました", note)
            if before != after
            else info_embed("変更はありません", note)
        ),
        ephemeral=True,
    )


async def open_welcome(interaction: discord.Interaction, bot: DiscordBot) -> None:
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    settings = await welcome_service.get_settings(bot.db, interaction.guild.id)
    await interaction.response.edit_message(
        embed=welcome_panel_embed(settings, interaction.guild), view=WelcomeSetupView(bot)
    )


async def toggle_ephemeral(interaction: discord.Interaction, bot: DiscordBot) -> None:
    """一般向けコマンドの返信を「実行した人だけに表示」へ切り替える。"""
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    # 設定の保存と集計の前に応答を確定させる（3 秒の期限切れで「押し直し」を誘発しない）。
    await interaction.response.defer()
    settings = await get_settings(bot.db, interaction.guild.id)
    new_value = not settings.ephemeral_public_commands
    await update_settings(bot.db, interaction.guild.id, ephemeral_public_commands=new_value)
    await paging.show_page(
        interaction,
        bot,
        1,
        deferred=True,
        draft_updates={"ephemeral_public_commands": new_value},
    )


async def open_checklist(interaction: discord.Interaction, bot: DiscordBot) -> None:
    """機能ごとの状態を、実行者だけに見える形（ephemeral）で開く。"""
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    # `thinking=True` で新しい非公開の応答を作る（共有メッセージを診断結果で置き換えない）。
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        checklist = await _build_checklist(bot, interaction.guild)
    except Exception:
        logger.exception("機能チェックリストを作れませんでした guild=%s", interaction.guild.id)
        await interaction.edit_original_response(
            embed=error_embed(
                "チェックリストを作れませんでした",
                "設定の一部を読めませんでした。時間をおいて、もう一度お試しください。",
            ),
            view=ChecklistView(bot),
        )
        return
    await interaction.edit_original_response(embed=checklist_embed(checklist), view=ChecklistView(bot))


async def run_preflight(interaction: discord.Interaction, bot: DiscordBot) -> None:
    """一括プリフライトを実行する（読み取りのみ・実行者だけに見える画面）。"""
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        checklist = await _build_checklist(bot, interaction.guild, deep=False)
    except Exception:
        logger.exception("一括プリフライトに失敗しました guild=%s", interaction.guild.id)
        await interaction.edit_original_response(
            embed=error_embed(
                "プリフライトを実行できませんでした",
                "設定の一部を読めませんでした。時間をおいて、もう一度お試しください。",
            ),
            view=ChecklistView(bot),
        )
        return
    await interaction.edit_original_response(embed=preflight_embed(checklist.preflight), view=ChecklistView(bot))


async def restart_to_first_page(interaction: discord.Interaction, bot: DiscordBot) -> None:
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    settings = await get_settings(bot.db, interaction.guild.id)
    draft = _draft_from_settings(settings)
    draft["preset"] = None
    draft["edit_mode"] = False
    # 古い基準を引き継がない。この画面を開いた時点の値で置き直す。
    draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
    draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
    session = await _get_or_create_session(interaction, bot)
    if session is None:
        return
    # 記録できていない作成物（作ったのに ID を残せなかったもの）だけは引き継ぐ。
    pending = _pending_assets(session.draft)
    if pending:
        draft[PENDING_ASSET_KEY] = pending
    await interaction.response.defer()
    # 置き換える（マージすると、前回の下書きの古い値が残る）。
    saved = await setup_sessions.replace_draft(bot.db, session.message_id, step="preset", draft=draft)
    if saved is None:
        await interaction.followup.send(
            embed=error_embed(
                "最初からやり直せませんでした",
                "画面の状態を保存できませんでした。時間をおいて、`/setup` から開き直してください。",
            ),
            ephemeral=True,
        )
        return
    embed, view = await paging.render_page(bot, interaction.guild, 1, draft)
    await interaction.edit_original_response(embed=embed, view=view)


async def save_and_finish(interaction: discord.Interaction, bot: DiscordBot) -> None:
    """Page 7 の「保存して完了」。必須項目を確認してから部分適用で保存する。"""
    if not await ensure_setup_operator(interaction):
        return
    assert interaction.guild is not None
    session = await _get_or_create_session(interaction, bot)
    if session is None:
        return
    draft = session.draft
    # 部分保存の再試行では、下書きに残っているのは失敗した項目だけ。必須項目が下書きに
    # 無ければ、既に保存済みの現在の設定で満たしているかを確認する。
    settings = await get_settings(bot.db, interaction.guild.id)
    # 初回設定では既定値（プリセット標準など）を「設定済み」と見なさない。
    # 保存済みの行がある場合だけ、部分保存の再試行で既存値を使う。
    configured = await has_settings(bot.db, interaction.guild.id)

    def effective(key: str) -> object:
        if key in draft:
            return draft[key]
        return getattr(settings, key) if configured else None

    missing: list[str] = []
    if not effective("preset"):
        missing.append("プリセット（Page 1）")
    if not effective("log_channel_id"):
        missing.append("ログチャンネル（Page 2）")
    if not effective("admin_role_ids"):
        missing.append("管理者/Mod ロール（Page 3）")
    if missing:
        await interaction.response.send_message(
            embed=error_embed(
                "必須の設定が未完了です",
                "次の項目を設定してから、もう一度「✅ 設定を保存して完了」を押してください。\n"
                + "\n".join(f"・{name}" for name in missing),
            ),
            ephemeral=True,
        )
        return
    await _finish_setup(interaction, bot, session)


# --------------------------------------------------------------------------- #
# Page 6（便利機能）
# --------------------------------------------------------------------------- #
class Step6View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="⚙️ 数値詳細",
        style=discord.ButtonStyle.primary,
        custom_id="setup:features:numbers",
        row=0,
    )
    async def numbers(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_numbers(interaction, self.bot)

    @discord.ui.button(
        label="💾 今すぐ構成バックアップ",
        style=discord.ButtonStyle.success,
        custom_id="setup:features:backup",
        row=0,
    )
    async def backup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await create_backup(interaction, self.bot)

    @discord.ui.button(
        label="🏆 レベル ON/OFF",
        style=discord.ButtonStyle.primary,
        custom_id="setup:features:levels",
        row=1,
    )
    async def levels(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await toggle_levels(interaction, self.bot)

    @discord.ui.button(
        label="👋 ウェルカム設定",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:features:welcome",
        row=1,
    )
    async def welcome(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_welcome(interaction, self.bot)

    @discord.ui.button(label="◀ 前へ", style=discord.ButtonStyle.secondary, custom_id="setup:features:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        await paging.show_page(interaction, self.bot, 5)

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.primary, custom_id="setup:features:next", row=2)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        await paging.show_page(interaction, self.bot, 7)


# --------------------------------------------------------------------------- #
# Page 7（完了 & 機能チェックリスト）
# --------------------------------------------------------------------------- #
class Step7View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.add_item(
            discord.ui.Button(
                label="🌐 Web で開く",
                style=discord.ButtonStyle.link,
                url=dashboard_url(bot),
                row=4,
            )
        )

    @discord.ui.button(
        label="✅ 設定を保存して完了",
        style=discord.ButtonStyle.success,
        custom_id="setup:finish:save",
        row=0,
    )
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await save_and_finish(interaction, self.bot)

    @discord.ui.button(
        label="🩺 一括プリフライト",
        style=discord.ButtonStyle.primary,
        custom_id="setup:finish:preflight",
        row=1,
    )
    async def preflight(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await run_preflight(interaction, self.bot)

    @discord.ui.button(
        label="📋 機能チェックリスト",
        style=discord.ButtonStyle.primary,
        custom_id="setup:finish:checklist",
        row=1,
    )
    async def checklist(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_checklist(interaction, self.bot)

    @discord.ui.button(label="◀ 前へ", style=discord.ButtonStyle.secondary, custom_id="setup:finish:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        await paging.show_page(interaction, self.bot, 6)

    @discord.ui.button(
        label="🔁 最初からやり直す",
        style=discord.ButtonStyle.danger,
        custom_id="setup:finish:restart",
        row=3,
    )
    async def restart(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await restart_to_first_page(interaction, self.bot)


# --------------------------------------------------------------------------- #
# 旧ダッシュボードの互換ハンドラ
# --------------------------------------------------------------------------- #
class LegacyDashboardView(discord.ui.View):
    """既に投稿済みの旧ダッシュボードのボタンを、新しいページへ引き継ぐ。

    新しい `/setup` はこの View を使わない。古いメッセージの `custom_id` をそのまま登録し、
    押されたら対応するページ・操作へ案内する（再起動後も古いメッセージが無反応にならない）。
    """

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.add_item(
            discord.ui.Button(
                label="🌐 Web で開く",
                style=discord.ButtonStyle.link,
                url=dashboard_url(bot),
                row=4,
            )
        )

    async def _goto(self, interaction: discord.Interaction, page: int) -> None:
        if not await ensure_setup_operator(interaction):
            return
        await paging.show_page(interaction, self.bot, page)

    @discord.ui.button(
        label="⚙️ 数値詳細", style=discord.ButtonStyle.primary, custom_id="setup:dashboard:numbers", row=0
    )
    async def numbers(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_numbers(interaction, self.bot)

    @discord.ui.button(
        label="💾 バックアップ", style=discord.ButtonStyle.success, custom_id="setup:dashboard:backup", row=0
    )
    async def backup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await create_backup(interaction, self.bot)

    @discord.ui.button(
        label="プリセット変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:preset", row=1
    )
    async def preset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, 1)

    @discord.ui.button(label="ログCH変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:log", row=1)
    async def log(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, 2)

    @discord.ui.button(
        label="ロール変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:roles", row=2
    )
    async def roles(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, 3)

    @discord.ui.button(
        label="隔離ロール変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:quarantine", row=2
    )
    async def quarantine(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, 4)

    @discord.ui.button(
        label="🤖 AI 設定変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:ai", row=2
    )
    async def ai(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, 5)

    @discord.ui.button(
        label="👁️ 返信の表示", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:ephemeral", row=2
    )
    async def ephemeral(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await toggle_ephemeral(interaction, self.bot)

    @discord.ui.button(
        label="🏆 レベル ON/OFF", style=discord.ButtonStyle.primary, custom_id="setup:dashboard:levels", row=3
    )
    async def levels(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await toggle_levels(interaction, self.bot)

    @discord.ui.button(
        label="👋 ウェルカム設定", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:welcome", row=3
    )
    async def welcome(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_welcome(interaction, self.bot)

    @discord.ui.button(
        label="📋 機能チェックリスト", style=discord.ButtonStyle.primary, custom_id="setup:dashboard:checklist", row=4
    )
    async def checklist(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_checklist(interaction, self.bot)

    @discord.ui.button(
        label="🔁 最初からやり直す", style=discord.ButtonStyle.danger, custom_id="setup:dashboard:restart", row=4
    )
    async def restart(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await restart_to_first_page(interaction, self.bot)
