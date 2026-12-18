"""`/setup` ウィザードの Step 1〜4 の永続 View（プリセット・ログ・ロール・隔離ロール）。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import discord

from cogs.ui import (
    ensure_setup_operator,
    error_embed,
    field,
    private_log_channel_problem,
    role_assign_problem,
)
from services import setup_sessions, setup_state, tuning
from services.role_validation import overlap_problem

from .embeds import step1_embed, step2_embed, step3_embed, step4_embed, step5_embed
from .orchestrator import _show_dashboard
from .sessions import _edited_marks, _load_session, _remember_pending_asset
from .validation import _draft_role_groups, _reference_role_problem

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Step 1
# --------------------------------------------------------------------------- #
class Step1View(discord.ui.View):
    def __init__(self, bot: DiscordBot, *, preset: str | None = None) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        for child in self.children:
            if not isinstance(child, discord.ui.Button):
                continue
            if child.custom_id == "setup:preset:relaxed":
                child.style = discord.ButtonStyle.success if preset == "relaxed" else discord.ButtonStyle.secondary
            elif child.custom_id == "setup:preset:standard":
                child.style = discord.ButtonStyle.primary if preset == "standard" else discord.ButtonStyle.secondary
            elif child.custom_id == "setup:preset:strict":
                child.style = discord.ButtonStyle.danger if preset == "strict" else discord.ButtonStyle.secondary
            elif child.custom_id == "setup:preset:next":
                child.disabled = preset is None

    async def _apply_preset(self, interaction: discord.Interaction, preset: str) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(
            self.bot.db, session.message_id, draft={"preset": preset, **_edited_marks(session.draft, "preset")}
        )
        draft = session.draft if session else {"preset": preset}
        await interaction.response.edit_message(embed=step1_embed(draft), view=Step1View(self.bot, preset=preset))

    @discord.ui.button(label="🟢 ゆるめ", style=discord.ButtonStyle.secondary, custom_id="setup:preset:relaxed", row=0)
    async def preset_relaxed(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._apply_preset(interaction, "relaxed")

    @discord.ui.button(label="🟡 標準", style=discord.ButtonStyle.secondary, custom_id="setup:preset:standard", row=0)
    async def preset_standard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._apply_preset(interaction, "standard")

    @discord.ui.button(label="🔴 厳格", style=discord.ButtonStyle.secondary, custom_id="setup:preset:strict", row=0)
    async def preset_strict(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._apply_preset(interaction, "strict")

    @discord.ui.button(
        label="🧪 お試し監視を切り替え",
        style=discord.ButtonStyle.secondary,
        custom_id="setup:dryrun:toggle",
        row=1,
    )
    async def toggle_dry_run(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        new_value = not bool(session.draft.get("dry_run", tuning.DEFAULT_DRY_RUN))
        # トグル時の早すぎる拒否はしない（同じ操作で隔離ロールを外す場合もあるため）。
        # 管理者限定と隔離ロールの再検証は、保存時の `_dry_run_disable_problem` と
        # `update_settings` のトランザクション内で行う。
        session = await setup_sessions.update(
            self.bot.db, session.message_id, draft={"dry_run": new_value, **_edited_marks(session.draft, "dry_run")}
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(
            embed=step1_embed(draft), view=Step1View(self.bot, preset=draft.get("preset"))
        )

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.primary, custom_id="setup:preset:next", row=1)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        if not session.draft.get("preset"):
            await interaction.response.send_message(
                embed=error_embed("プリセットを選んでください", "3 つのプリセットから 1 つ選ぶと次へ進めます。"),
                ephemeral=True,
            )
            return
        if session.draft.get("edit_mode"):
            await _show_dashboard(interaction, self.bot, session)
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="log")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step2_embed(draft), view=Step2View(self.bot))


# --------------------------------------------------------------------------- #
# Step 2
# --------------------------------------------------------------------------- #
class Step2View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.log_select: discord.ui.ChannelSelect[Any] = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text],
            custom_id="setup:log:select",
            placeholder="ログチャンネルを選択",
            min_values=1,
            max_values=1,
            row=0,
        )
        cast(Any, self.log_select).callback = self._on_select
        self.add_item(self.log_select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        channel_id = self.log_select.values[0].id
        channel = interaction.guild.get_channel(channel_id)
        if channel is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "ログチャンネルを設定できません", "チャンネルが見つかりません。もう一度選び直してください。"
                ),
                ephemeral=True,
            )
            return
        # 公開チャンネルを送信先にすると、チケットの会話ログや処罰の記録が全員に見える。
        if problem := private_log_channel_problem(channel, interaction.guild, interaction.guild.me):
            await interaction.response.send_message(
                embed=error_embed("このチャンネルはログ送信先に使えません", problem), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"log_channel_id": channel_id, **_edited_marks(session.draft, "log_channel_id")},
        )
        draft = session.draft if session else {}
        embed = step2_embed(draft)
        field(
            embed, "🔒 非公開チェック", "✅ 非公開（`@everyone` は閲覧できません）。Bot も投稿できます。", inline=False
        )
        await interaction.response.edit_message(embed=embed, view=Step2View(self.bot))

    @discord.ui.button(
        label="✨ #mod-log を自動作成",
        style=discord.ButtonStyle.success,
        custom_id="setup:log:create",
        row=1,
    )
    async def create_log(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        # Discord API の作成処理の前に応答を defer する（3 秒タイムアウト対策）。
        await interaction.response.defer()
        guild = interaction.guild
        record_retry = False
        record_retry_failed = False
        existing = discord.utils.get(guild.text_channels, name=tuning.MOD_LOG_CHANNEL_NAME)
        if existing is not None:
            # 既存の `#mod-log` が公開のままなら再利用しない（会話ログが全員に見えるため）。
            if problem := private_log_channel_problem(existing, guild, guild.me):
                await interaction.edit_original_response(
                    embed=error_embed(
                        "既存の #mod-log は再利用できません",
                        f"{problem}\n\n"
                        "既存のチャンネルの権限を直すか、上のセレクトから別の非公開チャンネルを選んでください。",
                    )
                )
                return
            channel = existing
        else:
            overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
            }
            if guild.me is not None:
                overwrites[guild.me] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, embed_links=True
                )
            try:
                channel = await guild.create_text_channel(tuning.MOD_LOG_CHANNEL_NAME, overwrites=overwrites)
            except discord.Forbidden:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "ログチャンネルを作成できません",
                        "Bot に「チャンネルの管理」権限がありません。セレクトから既存のチャンネルを選んでください。",
                    )
                )
                return
            except discord.HTTPException:
                logger.exception("ログチャンネルの作成に失敗しました")
                await interaction.edit_original_response(
                    embed=error_embed("ログチャンネルを作成できません", "時間をおいて、もう一度お試しください。")
                )
                return
            # 作ったものは名前ではなく ID で記録する（後から名前を変えても同じものとして扱う）。
            try:
                await setup_state.record_asset(
                    self.bot.db,
                    guild.id,
                    kind=setup_state.KIND_LOG_CHANNEL,
                    asset_id=channel.id,
                    name=channel.name,
                    created_by=interaction.user.id,
                )
            except Exception:
                logger.exception("作成したログチャンネルを記録できませんでした guild=%s", guild.id)
                # 記録だけ失敗したときは、次に保存するときに記録し直せるよう控えておく。
                # 控えられたかを確かめ、控えられていないのに「自動で直る」と案内しない。
                record_retry = await _remember_pending_asset(
                    self.bot,
                    session,
                    kind=setup_state.KIND_LOG_CHANNEL,
                    asset_id=channel.id,
                    name=channel.name,
                    created_by=interaction.user.id,
                )
                record_retry_failed = not record_retry
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"log_channel_id": channel.id, **_edited_marks(session.draft, "log_channel_id")},
        )
        draft = session.draft if session else {}
        embed = step2_embed(draft)
        if record_retry_failed:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "チャンネルは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "自動での記録し直しもできませんでした（記録が無くても、この設定はそのまま使えます）。",
                inline=False,
            )
        elif record_retry:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "チャンネルは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "次に保存するときに自動で記録し直します（記録できなくても、この設定はそのまま使えます）。",
                inline=False,
            )
        await interaction.edit_original_response(embed=embed, view=Step2View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:log:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="preset")
        draft = session.draft if session else {}
        await interaction.response.edit_message(
            embed=step1_embed(draft), view=Step1View(self.bot, preset=draft.get("preset"))
        )

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.primary, custom_id="setup:log:next", row=2)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        if not session.draft.get("log_channel_id"):
            await interaction.response.send_message(
                embed=error_embed("ログチャンネルを選んでください", "セレクトか自動作成ボタンで設定してください。"),
                ephemeral=True,
            )
            return
        if session.draft.get("edit_mode"):
            await _show_dashboard(interaction, self.bot, session)
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="roles")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))


# --------------------------------------------------------------------------- #
# Step 3
# --------------------------------------------------------------------------- #
class Step3View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.admin_select: discord.ui.RoleSelect[Any] = discord.ui.RoleSelect(
            custom_id="setup:role:admin",
            placeholder="管理者/Mod ロールを選択（複数可）",
            min_values=1,
            max_values=5,
            row=0,
        )
        cast(Any, self.admin_select).callback = self._on_admin
        self.add_item(self.admin_select)
        self.exempt_select: discord.ui.RoleSelect[Any] = discord.ui.RoleSelect(
            custom_id="setup:role:exempt",
            placeholder="除外ロールを選択（空でも可）",
            min_values=0,
            max_values=10,
            row=1,
        )
        cast(Any, self.exempt_select).callback = self._on_exempt
        self.add_item(self.exempt_select)

    async def _on_admin(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        role_ids = [role.id for role in self.admin_select.values]
        problem = [
            f"{role.name}: {reason}"
            for role in self.admin_select.values
            if (reason := _reference_role_problem(interaction.guild, role, interaction.user))
        ]
        if problem:
            await interaction.response.send_message(
                embed=error_embed("ロールを設定できません", "\n".join(problem)), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"admin_role_ids": role_ids, **_edited_marks(session.draft, "admin_role_ids")},
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))

    async def _on_exempt(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        role_ids = [role.id for role in self.exempt_select.values]
        problem = [
            f"{role.name}: {reason}"
            for role in self.exempt_select.values
            if (reason := _reference_role_problem(interaction.guild, role, interaction.user))
        ]
        if problem:
            await interaction.response.send_message(
                embed=error_embed("ロールを設定できません", "\n".join(problem)), ephemeral=True
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"exempt_role_ids": role_ids, **_edited_marks(session.draft, "exempt_role_ids")},
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:roles:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="log")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step2_embed(draft), view=Step2View(self.bot))

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.primary, custom_id="setup:roles:next", row=2)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        if not session.draft.get("admin_role_ids"):
            await interaction.response.send_message(
                embed=error_embed("管理者/Mod ロールを選んでください", "少なくとも 1 つ選択してください。"),
                ephemeral=True,
            )
            return
        if session.draft.get("edit_mode"):
            await _show_dashboard(interaction, self.bot, session)
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="quarantine")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step4_embed(draft), view=Step4View(self.bot))


# --------------------------------------------------------------------------- #
# Step 4
# --------------------------------------------------------------------------- #
class Step4View(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.quarantine_select: discord.ui.RoleSelect[Any] = discord.ui.RoleSelect(
            custom_id="setup:role:quarantine",
            placeholder="隔離ロールを選択（任意）",
            min_values=1,
            max_values=1,
            row=0,
        )
        cast(Any, self.quarantine_select).callback = self._on_select
        self.add_item(self.quarantine_select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        role_id = self.quarantine_select.values[0].id
        role = interaction.guild.get_role(role_id)
        if role is not None and (
            reason := role_assign_problem(interaction.guild, role, actor=interaction.user, allow_dangerous=False)
        ):
            await interaction.response.send_message(embed=error_embed("隔離ロールに使えません", reason), ephemeral=True)
            return
        groups = await _draft_role_groups(self.bot, interaction.guild.id, session.draft, quarantine=role_id)
        if groups is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "隔離ロールを選べませんでした",
                    "設定を読み込めませんでした。時間をおいて、もう一度選んでください。",
                ),
                ephemeral=True,
            )
            return
        if role is not None and (overlap_problem(groups)):
            await interaction.response.send_message(
                embed=error_embed(
                    "隔離ロールに使えません",
                    "このロールは管理者/Mod または除外ロールに指定されています。別のロールを選んでください。",
                ),
                ephemeral=True,
            )
            return
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"quarantine_role_id": role_id, **_edited_marks(session.draft, "quarantine_role_id")},
        )
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step4_embed(draft), view=Step4View(self.bot))

    @discord.ui.button(
        label="🛡️ 隔離ロールを自動作成",
        style=discord.ButtonStyle.success,
        custom_id="setup:quarantine:create",
        row=1,
    )
    async def create_role(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        # Discord API の作成処理の前に応答を defer する。
        await interaction.response.defer()
        guild = interaction.guild
        record_retry = False
        record_retry_failed = False
        existing = discord.utils.get(guild.roles, name=tuning.QUARANTINE_ROLE_NAME)
        created = False
        if existing is not None:
            # 同名のロールは中身を確かめてから再利用する（危険な権限・非公開チャンネルの閲覧・
            # Bot の階層・実行者より上のロール・管理者/除外ロールとの重なり）。
            groups = await _draft_role_groups(self.bot, interaction.guild.id, session.draft, quarantine=existing.id)
            if groups is None:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "隔離ロールを作成できませんでした",
                        "設定を読み込めませんでした。時間をおいて、もう一度お試しください。",
                    )
                )
                return
            problems = [
                f"{existing.mention}: {reason}"
                for reason in (
                    role_assign_problem(guild, existing, actor=interaction.user, allow_dangerous=False),
                    overlap_problem(groups),
                )
                if reason
            ]
            if problems:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "既存の同名ロールは隔離ロールに使えません",
                        "\n".join(problems)
                        + "\n\n権限を直すか、上のセレクトから別のロールを選ぶか、スキップしてください。",
                    )
                )
                return
            role = existing
        else:
            try:
                role = await guild.create_role(
                    name=tuning.QUARANTINE_ROLE_NAME,
                    permissions=discord.Permissions(send_messages=False, send_messages_in_threads=False),
                    reason="Moriq の /setup による隔離ロール作成",
                )
            except discord.Forbidden:
                await interaction.edit_original_response(
                    embed=error_embed(
                        "隔離ロールを作成できません",
                        "Bot に「ロールの管理」権限がありません。セレクトから既存のロールを選ぶか、スキップしてください。",
                    )
                )
                return
            except discord.HTTPException:
                logger.exception("隔離ロールの作成に失敗しました")
                await interaction.edit_original_response(
                    embed=error_embed("隔離ロールを作成できません", "時間をおいて、もう一度お試しください。")
                )
                return
            created = True
        if created:
            # 作ったものは名前ではなく ID で記録する（後から名前を変えても同じものとして扱う）。
            try:
                await setup_state.record_asset(
                    self.bot.db,
                    guild.id,
                    kind=setup_state.KIND_QUARANTINE_ROLE,
                    asset_id=role.id,
                    name=role.name,
                    created_by=interaction.user.id,
                )
            except Exception:
                logger.exception("作成した隔離ロールを記録できませんでした guild=%s", guild.id)
                # 記録だけ失敗したときは、次に保存するときに記録し直せるよう控えておく。
                # 控えられたかを確かめ、控えられていないのに「自動で直る」と案内しない。
                record_retry = await _remember_pending_asset(
                    self.bot,
                    session,
                    kind=setup_state.KIND_QUARANTINE_ROLE,
                    asset_id=role.id,
                    name=role.name,
                    created_by=interaction.user.id,
                )
                record_retry_failed = not record_retry
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            draft={"quarantine_role_id": role.id, **_edited_marks(session.draft, "quarantine_role_id")},
        )
        draft = session.draft if session else {}
        embed = step4_embed(draft)
        if record_retry_failed:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "隔離ロールは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "自動での記録し直しもできませんでした（記録が無くても、この設定はそのまま使えます）。",
                inline=False,
            )
        elif record_retry:
            field(
                embed,
                "⚠️ 作成物の記録に失敗しました",
                "隔離ロールは作成できましたが、「`/setup` が作ったもの」として記録できませんでした。"
                "次に保存するときに自動で記録し直します（記録できなくても、この設定はそのまま使えます）。",
                inline=False,
            )
        await interaction.edit_original_response(embed=embed, view=Step4View(self.bot))

    @discord.ui.button(label="◀ 戻る", style=discord.ButtonStyle.secondary, custom_id="setup:quarantine:back", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        session = await setup_sessions.update(self.bot.db, session.message_id, step="roles")
        draft = session.draft if session else {}
        await interaction.response.edit_message(embed=step3_embed(draft), view=Step3View(self.bot))

    @discord.ui.button(label="スキップ", style=discord.ButtonStyle.secondary, custom_id="setup:quarantine:skip", row=2)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._next(interaction, clear_quarantine=True)

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.success, custom_id="setup:quarantine:finish", row=2)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._next(interaction, clear_quarantine=False)

    async def _next(self, interaction: discord.Interaction, *, clear_quarantine: bool) -> None:
        """隔離ロールの選択を下書きに残したまま、Step 5（AI モデレーション）へ進む。"""
        if not await ensure_setup_operator(interaction):
            return
        assert interaction.guild is not None
        session = await _load_session(interaction, self.bot)
        if session is None:
            return
        draft = dict(session.draft)
        if clear_quarantine:
            draft["quarantine_role_id"] = None
        session = await setup_sessions.update(
            self.bot.db,
            session.message_id,
            step="ai",
            draft={
                "quarantine_role_id": draft.get("quarantine_role_id"),
                # 隔離ロールを「外す」を選んだときだけ、この画面での選択として控える
                # （「次へ」だけ進んだときに、触っていない項目の保留理由を消さない）。
                **(_edited_marks(session.draft, "quarantine_role_id") if clear_quarantine else {}),
            },
        )
        if session is None:
            return
        if session.draft.get("edit_mode"):
            # ダッシュボードから開いた項目は、これまでどおり保存してダッシュボードへ戻る。
            await _show_dashboard(interaction, self.bot, session)
            return
        # Step 5 の View は Step 4 を参照するため、循環 import を避けて進むときだけ取り込む。
        from .views_ai import Step5View

        await interaction.response.edit_message(embed=step5_embed(session.draft), view=Step5View(self.bot))
