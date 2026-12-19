"""`/setup` の完了ダッシュボード・機能チェックリスト・数値詳細 Modal。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Protocol, cast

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
from config.settings import derive_dashboard_url
from services import levels as levels_service
from services import settings_validation, setup_sessions, tuning
from services import welcome as welcome_service
from services.backup import BackupLimitReached, PayloadTooLarge, create_snapshot, record_created
from services.guild_settings import GuildSettings, get_settings, update_settings

from .catalog import _build_checklist
from .constants import _AI_KEYS, _BASE_KEYS, _THRESHOLD_KEYS, _WEIGHT_KEYS, PENDING_ASSET_KEY
from .embeds import (
    checklist_embed,
    dashboard_embed,
    preflight_embed,
    step1_embed,
    step2_embed,
    step3_embed,
    step4_embed,
    step5_embed,
    welcome_panel_embed,
)
from .sessions import _draft_from_settings, _get_or_create_session, _pending_assets
from .views_ai import Step5View
from .views_welcome import WelcomeSetupView
from .views_wizard import Step1View, Step2View, Step3View, Step4View

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class _LevelsCog(Protocol):
    async def apply_enabled_change(
        self, guild_id: int, *, enabled: bool | None, actor_id: int, actor_name: str
    ) -> tuple[bool, bool]: ...


async def _dashboard_message(bot: DiscordBot, guild: discord.Guild) -> tuple[discord.Embed, DashboardView]:
    """ダッシュボードの Embed と View を作る（レベル・ウェルカムとチェックリストの集計も読む）。"""
    guild_id = guild.id
    settings = await get_settings(bot.db, guild_id)
    try:
        levels = await levels_service.get_config(bot.db, guild_id)
    except Exception:
        logger.exception("レベル設定を読めませんでした guild=%s", guild_id)
        levels = None
    try:
        welcome = await welcome_service.get_settings(bot.db, guild_id)
    except Exception:
        logger.exception("ウェルカム設定を読めませんでした guild=%s", guild_id)
        welcome = None
    try:
        summary: str | None = (await _build_checklist(bot, guild, deep=False)).summary()
    except Exception:
        # 集計に失敗してもダッシュボードは出す（チェックリストはボタンから開き直せる）。
        logger.exception("機能チェックリストを作れませんでした guild=%s", guild_id)
        summary = None
    return (
        dashboard_embed(
            settings,
            levels=levels,
            welcome=welcome,
            checklist_summary=summary,
            dashboard_url=dashboard_url(bot),
        ),
        DashboardView(bot),
    )


def dashboard_url(bot: DiscordBot | None) -> str:
    """`/setup` から開く Web ダッシュボードの URL（設定が無ければローカル既定）。"""
    configured = getattr(getattr(bot, "settings", None), "dashboard_url", None)
    if isinstance(configured, str) and configured:
        return configured
    return derive_dashboard_url()


# --------------------------------------------------------------------------- #
# 数値詳細 Modal
# --------------------------------------------------------------------------- #
class NumbersModal(discord.ui.Modal, title="数値詳細（暫定値の上書き）"):
    def __init__(self, bot: DiscordBot, settings: GuildSettings) -> None:
        super().__init__(timeout=None, custom_id="setup:numbers:modal")
        self.bot = bot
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
        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)


class ChecklistView(discord.ui.View):
    """`/setup` ダッシュボードから開く機能チェックリスト（永続 View・実行者だけに見える画面）。

    ロール名や非公開チャンネル名を出すため、この画面は ephemeral（実行者だけ）で開く。
    共有メッセージ（ダッシュボード）には集計の件数だけを出す。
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
        label="◀ ダッシュボードへ戻る",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:checklist:dashboard",
        row=1,
    )
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """ダッシュボードへ戻る（押下のたびに権限を再確認し、共有メッセージに診断結果を出さない）。"""
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        await interaction.response.defer()
        # 戻り先は**この操作を行った人だけに見える**メッセージ（ephemeral）のままにし、
        # ロール名・非公開チャンネル名を含む診断結果を公開チャンネルへ出さない。
        # defer() の後は応答が「保留」で確定しているため、ここで例外を外へ出すと
        # interaction の失敗になるだけで、画面は診断結果を出したまま何も起きない。
        # 読めなかったときは、この操作をした人だけに見える形で理由と再試行の導線を返す。
        try:
            embed, view = await _dashboard_message(self.bot, interaction.guild)
        except Exception:
            logger.exception("ダッシュボードを表示できませんでした guild=%s", interaction.guild.id)
            await self._show_back_failure(interaction)
            return
        await interaction.edit_original_response(embed=embed, view=view)

    async def _show_back_failure(self, interaction: discord.Interaction) -> None:
        """ダッシュボードへ戻れなかったことを、押した人にだけ見える形で知らせる。

        この View の `◀ ダッシュボードへ戻る` をそのまま残すので、もう一度押せばやり直せる
        ことを本文で案内する（ephemeral のままなので、診断結果は公開チャンネルに出ない）。
        案内自体を送れなかった場合も例外にしない（interaction の失敗を重ねない）。
        """
        try:
            await interaction.edit_original_response(
                embed=error_embed(
                    "ダッシュボードを表示できませんでした",
                    "設定の一部を読めませんでした。時間をおいて、もう一度「◀ ダッシュボードへ戻る」を押してください。",
                ),
                view=ChecklistView(self.bot),
            )
        except Exception:
            logger.exception(
                "ダッシュボードのエラー表示を更新できませんでした guild=%s", getattr(interaction.guild, "id", None)
            )


# --------------------------------------------------------------------------- #
# 完了ダッシュボード
# --------------------------------------------------------------------------- #
class DashboardView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        # Web ダッシュボードへの導線（リンクボタンは custom_id を持たない）。
        self.add_item(
            discord.ui.Button(
                label="🌐 Web で開く",
                style=discord.ButtonStyle.link,
                url=dashboard_url(bot),
                row=4,
            )
        )

    @discord.ui.button(
        label="⚙️ 数値詳細", style=discord.ButtonStyle.primary, custom_id="setup:dashboard:numbers", row=0
    )
    async def numbers(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        settings = await get_settings(self.bot.db, interaction.guild.id)
        await interaction.response.send_modal(NumbersModal(self.bot, settings))

    @discord.ui.button(
        label="💾 バックアップ",
        style=discord.ButtonStyle.success,
        custom_id="setup:dashboard:backup",
        row=0,
    )
    async def backup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        # 保存と監査記録で 3 秒を超えても「失敗」に見えないよう、先に応答を保留する。
        await interaction.response.defer(ephemeral=True)
        try:
            snapshot = await create_snapshot(
                self.bot.db,
                guild_id=interaction.guild.id,
                payload=snapshot_payload(
                    interaction.guild,
                    exclude_channel_ids=await tempvoice_room_ids(self.bot.db, interaction.guild.id),
                ),
                created_by=interaction.user.id,
            )
        except BackupLimitReached as exc:
            await interaction.followup.send(
                embed=warning_embed("バックアップを作成できません", str(exc)), ephemeral=True
            )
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
            self.bot.db,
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

    @discord.ui.button(
        label="プリセット変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:preset", row=1
    )
    async def edit_preset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "preset")

    @discord.ui.button(label="ログCH変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:log", row=1)
    async def edit_log(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "log")

    @discord.ui.button(
        label="ロール変更", style=discord.ButtonStyle.secondary, custom_id="setup:dashboard:roles", row=2
    )
    async def edit_roles(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "roles")

    @discord.ui.button(
        label="隔離ロール変更",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:quarantine",
        row=2,
    )
    async def edit_quarantine(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "quarantine")

    @discord.ui.button(
        label="🤖 AI 設定変更",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:ai",
        row=2,
    )
    async def edit_ai(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._goto(interaction, "ai")

    @discord.ui.button(
        label="👁️ 返信の表示",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:ephemeral",
        row=2,
    )
    async def toggle_ephemeral(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """一般向けコマンドの返信を「実行した人だけに表示」へ切り替える。

        `.!` プレフィックス実行は Discord の仕様上 ephemeral にできないため、
        その旨も Embed に明記する（切り替えはスラッシュコマンドだけに効く）。
        """
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        # 設定の保存と集計の前に応答を確定させる（3 秒の期限切れで「押し直し」を誘発しない）。
        await interaction.response.defer()
        settings = await get_settings(self.bot.db, interaction.guild.id)
        await update_settings(
            self.bot.db,
            interaction.guild.id,
            ephemeral_public_commands=not settings.ephemeral_public_commands,
        )
        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)

    @discord.ui.button(
        label="🏆 レベル ON/OFF",
        style=discord.ButtonStyle.primary,
        custom_id="setup:dashboard:levels",
        row=3,
    )
    async def toggle_levels(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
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
        levels_cog = cast(_LevelsCog | None, self.bot.get_cog("Levels"))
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
        embed, view = await _dashboard_message(self.bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)
        note = f"レベル機能: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}"
        await interaction.followup.send(
            embed=(
                success_embed("🏆 レベル機能を切り替えました", note)
                if before != after
                else info_embed("変更はありません", note)
            ),
            ephemeral=True,
        )

    @discord.ui.button(
        label="👋 ウェルカム設定",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dashboard:welcome",
        row=3,
    )
    async def open_welcome(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        settings = await welcome_service.get_settings(self.bot.db, interaction.guild.id)
        await interaction.response.edit_message(
            embed=welcome_panel_embed(settings, interaction.guild), view=WelcomeSetupView(self.bot)
        )

    @discord.ui.button(
        label="📋 機能チェックリスト",
        style=discord.ButtonStyle.primary,
        custom_id="setup:dashboard:checklist",
        row=4,
    )
    async def open_checklist(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """機能ごとの状態（完了・未設定・意図的OFF・権限不足・要手動対応）とプリフライトを開く。

        ロール名・チャンネル名（非公開の送信先を含む）を含むため、**実行した人だけに見える**
        （ephemeral）画面で開く。ダッシュボードの共有メッセージは件数の集計だけを出す。
        """
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        # `thinking=True` を付けて**新しい非公開の応答**を作る。付けないと discord.py は既存メッセージの
        # 更新として扱い、共有ダッシュボードの Embed を診断結果（ロール名・非公開チャンネル名）で
        # 置き換えてしまう（`ephemeral` が効かない）。
        await interaction.response.defer(ephemeral=True, thinking=True)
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
        label="🔁 最初からやり直す", style=discord.ButtonStyle.danger, custom_id="setup:dashboard:restart", row=4
    )
    async def restart(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        settings = await get_settings(self.bot.db, interaction.guild.id)
        draft = _draft_from_settings(settings)
        draft["preset"] = None
        draft["edit_mode"] = False
        # 古い基準（`_settings_base` / `_ai_base`）を引き継がない。この画面を開いた時点の値で置き直す。
        draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
        draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
        session = await _get_or_create_session(interaction, self.bot)
        if session is None:
            return
        # 記録できていない作成物（作ったのに ID を残せなかったもの）だけは引き継ぐ。
        # 新しく作ったものを記録し直す機会を、やり直しで失わない。
        pending = _pending_assets(session.draft)
        if pending:
            draft[PENDING_ASSET_KEY] = pending
        # 置き換える（マージすると、前回の下書きの古い値が残る）。
        saved = await setup_sessions.replace_draft(self.bot.db, session.message_id, step="preset", draft=draft)
        if saved is None:
            # セッションを置き換えられなかった（完了処理と同時に押されたなど）。Step 1 を
            # 描いても次のボタンでセッションが見つからないため、開き直しを案内する。
            await interaction.response.send_message(
                embed=error_embed(
                    "最初からやり直せませんでした",
                    "画面の状態を保存できませんでした。時間をおいて、`/setup` から開き直してください。",
                ),
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(embed=step1_embed(draft), view=Step1View(self.bot, preset=None))

    async def _goto(self, interaction: discord.Interaction, step: str) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        settings = await get_settings(self.bot.db, interaction.guild.id)
        session = await _get_or_create_session(interaction, self.bot)
        if session is None:
            return
        draft = {**_draft_from_settings(settings), **session.draft, "edit_mode": True}
        draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
        draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
        session = await setup_sessions.update(self.bot.db, session.message_id, step=step, draft=draft)
        draft = session.draft if session else draft
        embed: discord.Embed
        view: discord.ui.View
        if step == "preset":
            embed, view = step1_embed(draft), Step1View(self.bot, preset=draft.get("preset"))
        elif step == "log":
            embed, view = step2_embed(draft), Step2View(self.bot)
        elif step == "roles":
            embed, view = step3_embed(draft), Step3View(self.bot)
        elif step == "ai":
            embed, view = step5_embed(draft), Step5View(self.bot)
        else:
            embed, view = step4_embed(draft), Step4View(self.bot)
        await interaction.response.edit_message(embed=embed, view=view)
