"""`cogs/setup/` のウィザード・ダッシュボードの権限ガードと行き来。

`/setup` のパネルは永続 View で、サーバーを見られる人なら誰でもボタンを押せる。
そのため各ハンドラは冒頭で `ensure_setup_operator()`（サーバー管理権限）を確認する。
ここでは偽の Interaction で各ボタンを直接押し、

- 権限の無い人はどの画面でも操作できず、セッションも作られない
- 権限のある人は、セッションが無ければ開き直しを案内される
- ダッシュボードの「◯◯変更」は対応する Step へ戻る（`_goto` の分岐）

を固定する。設定の保存そのもの（部分適用）は `tests/test_setup_orchestrator.py` が見る。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import setup as setup_cog_module
from cogs.setup import views_dashboard
from services import setup_sessions

# 拡張の読み込みはモジュールを再実行するため、View のクラスは Cog から取り出す。
SETUP = setup_cog_module

GUILD = 700
MESSAGE_ID = 900


def _member(*, manage_guild: bool = True, administrator: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = 5
    member.mention = "<@5>"
    member.display_name = "ゆうし"
    member.guild_permissions = discord.Permissions(
        manage_guild=manage_guild, administrator=administrator, view_channel=True
    )
    return member


def _guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "永山テストサーバー"
    guild.member_count = 12
    guild.members = []
    guild.text_channels = []
    guild.roles = []
    guild.categories = []
    guild.me = None
    guild.get_channel = MagicMock(return_value=None)
    guild.get_role = MagicMock(return_value=None)
    return guild


def _interaction(*, db, user=None, message_id: int = MESSAGE_ID, message=True) -> SimpleNamespace:
    return SimpleNamespace(
        user=user if user is not None else _member(),
        guild=_guild(),
        guild_id=GUILD,
        message=SimpleNamespace(id=message_id) if message else None,
        channel=SimpleNamespace(id=800, mention="<#800>"),
        client=SimpleNamespace(db=db, user=SimpleNamespace(id=999)),
        data={},
        response=SimpleNamespace(
            send_message=AsyncMock(),
            send_modal=AsyncMock(),
            edit_message=AsyncMock(),
            defer=AsyncMock(),
            is_done=lambda: False,
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


def _refusal(interaction: SimpleNamespace) -> discord.Embed:
    return interaction.response.send_message.await_args.kwargs["embed"]


def _views(bot) -> dict[str, object]:
    """ウィザード・ダッシュボードの View（永続）を組み立てる。"""
    return {
        "Step1View": SETUP.Step1View(bot),
        "Step2View": SETUP.Step2View(bot),
        "Step3View": SETUP.Step3View(bot),
        "Step4View": SETUP.Step4View(bot),
        "Step5View": SETUP.Step5View(bot),
        "DashboardView": SETUP.DashboardView(bot),
        "ChecklistView": SETUP.ChecklistView(bot),
        "WelcomeSetupView": SETUP.WelcomeSetupView(bot),
    }


BUTTON_CALLS = [
    ("Step1View", "setup:preset:relaxed"),
    ("Step1View", "setup:preset:standard"),
    ("Step1View", "setup:preset:strict"),
    ("Step1View", "setup:dryrun:toggle"),
    ("Step1View", "setup:preset:next"),
    ("Step2View", "setup:log:create"),
    ("Step2View", "setup:log:back"),
    ("Step2View", "setup:log:next"),
    ("Step3View", "setup:roles:back"),
    ("Step3View", "setup:roles:next"),
    ("Step4View", "setup:quarantine:create"),
    ("Step4View", "setup:quarantine:back"),
    ("Step4View", "setup:quarantine:skip"),
    ("Step4View", "setup:quarantine:finish"),
    ("Step5View", "setup:ai:toggle"),
    ("Step5View", "setup:ai:dryrun"),
    ("Step5View", "setup:ai:thresholds"),
    ("Step5View", "setup:ai:back"),
    ("Step5View", "setup:ai:finish"),
    ("DashboardView", "setup:dashboard:numbers"),
    ("DashboardView", "setup:dashboard:backup"),
    ("DashboardView", "setup:dashboard:preset"),
    ("DashboardView", "setup:dashboard:log"),
    ("DashboardView", "setup:dashboard:roles"),
    ("DashboardView", "setup:dashboard:quarantine"),
    ("DashboardView", "setup:dashboard:ai"),
    ("DashboardView", "setup:dashboard:ephemeral"),
    ("DashboardView", "setup:dashboard:levels"),
    ("DashboardView", "setup:dashboard:welcome"),
    ("DashboardView", "setup:dashboard:checklist"),
    ("DashboardView", "setup:dashboard:restart"),
    ("ChecklistView", "setup:checklist:preflight"),
    ("ChecklistView", "setup:checklist:refresh"),
    ("ChecklistView", "setup:checklist:dashboard"),
    ("WelcomeSetupView", "setup:welcome:toggle"),
    ("WelcomeSetupView", "setup:welcome:message"),
    ("WelcomeSetupView", "setup:welcome:back"),
]


def _button(view, custom_id: str):
    for child in view.children:
        if getattr(child, "custom_id", None) == custom_id:
            return child
    raise AssertionError(f"{custom_id} が見つかりません")


async def _press(view, custom_id: str, interaction) -> None:
    await _button(view, custom_id).callback(interaction)


@pytest.mark.parametrize(("view_name", "custom_id"), BUTTON_CALLS)
async def test_non_operators_cannot_use_any_setup_panel(bot, db, view_name, custom_id):
    view = _views(bot)[view_name]
    interaction = _interaction(db=db, user=_member(manage_guild=False))
    await _press(view, custom_id, interaction)
    embed = _refusal(interaction)
    assert "権限がありません" in (embed.title or "")
    # 何も操作していないので、セッションは作られない。
    assert await setup_sessions.get(db, MESSAGE_ID) is None
    interaction.response.edit_message.assert_not_awaited()


# セッション（`setup_sessions`）を必要とするボタン。ダッシュボードの編集系は
# セッションを作り直す（`_get_or_create_session`）ため、ここには入れない。
SESSION_BUTTON_CALLS = [
    ("Step1View", "setup:preset:relaxed"),
    ("Step1View", "setup:dryrun:toggle"),
    ("Step1View", "setup:preset:next"),
    ("Step2View", "setup:log:create"),
    ("Step2View", "setup:log:back"),
    ("Step2View", "setup:log:next"),
    ("Step3View", "setup:roles:back"),
    ("Step3View", "setup:roles:next"),
    ("Step4View", "setup:quarantine:create"),
    ("Step4View", "setup:quarantine:back"),
    ("Step4View", "setup:quarantine:skip"),
    ("Step4View", "setup:quarantine:finish"),
    ("Step5View", "setup:ai:toggle"),
    ("Step5View", "setup:ai:dryrun"),
    ("Step5View", "setup:ai:thresholds"),
    ("Step5View", "setup:ai:back"),
    ("Step5View", "setup:ai:finish"),
]


@pytest.mark.parametrize(("view_name", "custom_id"), SESSION_BUTTON_CALLS)
async def test_operators_without_a_session_are_asked_to_reopen(bot, db, view_name, custom_id):
    view = _views(bot)[view_name]
    interaction = _interaction(db=db)
    await _press(view, custom_id, interaction)
    embed = _refusal(interaction)
    assert embed.title == "セッションが見つかりません"


# --- Step 1 ---------------------------------------------------------------


async def test_step1_preset_is_saved_to_the_draft(bot, db):
    view = SETUP.Step1View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:preset:relaxed", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.draft.get("preset") == "relaxed"
    assert interaction.response.edit_message.await_args.kwargs["view"] is not None


async def test_step1_dry_run_toggle_flips_the_draft(bot, db):
    view = SETUP.Step1View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={"dry_run": True})
    interaction = _interaction(db=db)
    await _press(view, "setup:dryrun:toggle", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.draft.get("dry_run") is False


async def test_step1_next_requires_a_preset(bot, db):
    view = SETUP.Step1View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={"preset": None})
    interaction = _interaction(db=db)
    await _press(view, "setup:preset:next", interaction)
    embed = _refusal(interaction)
    assert embed.title == "プリセットを選んでください"


async def test_step1_next_moves_to_the_log_step(bot, db):
    view = SETUP.Step1View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={"preset": "standard"})
    interaction = _interaction(db=db)
    await _press(view, "setup:preset:next", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "log"


# --- Step 2〜4 の行き来 ---------------------------------------------------


async def test_step2_back_returns_to_the_preset_step(bot, db):
    view = SETUP.Step2View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="log", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:log:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "preset"


async def test_step2_next_requires_a_log_channel(bot, db):
    view = SETUP.Step2View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="log", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:log:next", interaction)
    assert _refusal(interaction).title == "ログチャンネルを選んでください"


async def test_step2_next_moves_to_the_roles_step(bot, db):
    view = SETUP.Step2View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="log", draft={"log_channel_id": 800})
    interaction = _interaction(db=db)
    await _press(view, "setup:log:next", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "roles"


async def test_step3_back_returns_to_the_log_step(bot, db):
    view = SETUP.Step3View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="roles", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:roles:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "log"


async def test_step3_next_requires_an_admin_role(bot, db):
    view = SETUP.Step3View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="roles", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:roles:next", interaction)
    assert _refusal(interaction).title == "管理者/Mod ロールを選んでください"


async def test_step3_next_moves_to_the_quarantine_step(bot, db):
    view = SETUP.Step3View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="roles", draft={"admin_role_ids": [11]})
    interaction = _interaction(db=db)
    await _press(view, "setup:roles:next", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "quarantine"


async def test_step4_back_returns_to_the_roles_step(bot, db):
    view = SETUP.Step4View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="quarantine", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:quarantine:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "roles"


async def test_step4_skip_clears_the_quarantine_role(bot, db):
    view = SETUP.Step4View(bot)
    await setup_sessions.create(
        db, message_id=MESSAGE_ID, guild_id=GUILD, step="quarantine", draft={"quarantine_role_id": 21}
    )
    interaction = _interaction(db=db)
    await _press(view, "setup:quarantine:skip", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "ai"
    assert session.draft.get("quarantine_role_id") is None


async def test_step4_finish_keeps_the_quarantine_role(bot, db):
    view = SETUP.Step4View(bot)
    await setup_sessions.create(
        db, message_id=MESSAGE_ID, guild_id=GUILD, step="quarantine", draft={"quarantine_role_id": 21}
    )
    interaction = _interaction(db=db)
    await _press(view, "setup:quarantine:finish", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "ai"
    assert session.draft.get("quarantine_role_id") == 21


async def test_step5_back_returns_to_the_quarantine_step(bot, db):
    view = SETUP.Step5View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="ai", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:ai:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "quarantine"


# --- ダッシュボード -------------------------------------------------------


@pytest.mark.parametrize(
    ("custom_id", "expected_step"),
    [
        ("setup:dashboard:preset", "preset"),
        ("setup:dashboard:log", "log"),
        ("setup:dashboard:roles", "roles"),
        ("setup:dashboard:quarantine", "quarantine"),
        ("setup:dashboard:ai", "ai"),
    ],
)
async def test_dashboard_edit_buttons_open_the_matching_step(bot, db, custom_id, expected_step):
    view = SETUP.DashboardView(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="done", draft={})
    interaction = _interaction(db=db)
    await _press(view, custom_id, interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == expected_step
    assert session.draft.get("edit_mode") is True
    assert interaction.response.edit_message.await_args.kwargs["view"] is not None


async def test_dashboard_numbers_opens_the_modal(bot, db):
    view = SETUP.DashboardView(bot)
    interaction = _interaction(db=db)
    await _press(view, "setup:dashboard:numbers", interaction)
    modal = interaction.response.send_modal.await_args.args[0]
    assert type(modal).__name__ == "NumbersModal"


async def test_dashboard_toggle_ephemeral_flips_the_setting(bot, db):
    from services.guild_settings import get_settings

    view = SETUP.DashboardView(bot)
    interaction = _interaction(db=db)
    await _press(view, "setup:dashboard:ephemeral", interaction)
    settings = await get_settings(db, GUILD)
    assert settings.ephemeral_public_commands is True
    interaction.edit_original_response.assert_awaited()


async def test_dashboard_levels_requires_administrator(bot, db):
    view = SETUP.DashboardView(bot)
    interaction = _interaction(db=db, user=_member(administrator=False))
    await _press(view, "setup:dashboard:levels", interaction)
    embed = _refusal(interaction)
    assert embed.title == "権限がありません"
    assert "管理者" in (embed.description or "")


async def test_dashboard_levels_explains_a_missing_cog(bot, db):
    view = SETUP.DashboardView(bot)
    bot.get_cog = MagicMock(return_value=None)
    interaction = _interaction(db=db, user=_member(administrator=True))
    await _press(view, "setup:dashboard:levels", interaction)
    embed = _refusal(interaction)
    assert embed.title == "操作できません"


async def test_dashboard_levels_toggles_through_the_levels_cog(bot, db):
    view = SETUP.DashboardView(bot)
    levels_cog = SimpleNamespace(
        apply_enabled_change=AsyncMock(return_value=(False, True)),
    )
    bot.get_cog = MagicMock(return_value=levels_cog)
    interaction = _interaction(db=db, user=_member(administrator=True))
    await _press(view, "setup:dashboard:levels", interaction)
    levels_cog.apply_enabled_change.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "OFF → ON" in (embed.description or "")


async def test_dashboard_welcome_opens_the_welcome_panel(bot, db):
    view = SETUP.DashboardView(bot)
    interaction = _interaction(db=db)
    await _press(view, "setup:dashboard:welcome", interaction)
    kwargs = interaction.response.edit_message.await_args.kwargs
    assert "ウェルカム設定" in (kwargs["embed"].title or "")
    assert type(kwargs["view"]).__name__ == "WelcomeSetupView"


async def test_dashboard_restart_resets_the_draft_to_step1(bot, db):
    view = SETUP.DashboardView(bot)
    await setup_sessions.create(
        db, message_id=MESSAGE_ID, guild_id=GUILD, step="done", draft={"preset": "strict", "edit_mode": True}
    )
    interaction = _interaction(db=db)
    await _press(view, "setup:dashboard:restart", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None
    assert session.step == "preset"
    assert session.draft.get("preset") is None
    assert session.draft.get("edit_mode") is False


async def test_dashboard_backup_reports_a_limit(bot, db):
    view = SETUP.DashboardView(bot)
    interaction = _interaction(db=db)
    original = views_dashboard.create_snapshot
    views_dashboard.create_snapshot = AsyncMock(side_effect=SETUP.BackupLimitReached("上限です"))
    try:
        await _press(view, "setup:dashboard:backup", interaction)
    finally:
        views_dashboard.create_snapshot = original
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "バックアップを作成できません"


async def test_dashboard_backup_reports_a_too_large_payload(bot, db):
    view = SETUP.DashboardView(bot)
    interaction = _interaction(db=db)
    original = views_dashboard.create_snapshot
    views_dashboard.create_snapshot = AsyncMock(side_effect=SETUP.PayloadTooLarge("大きすぎます"))
    try:
        await _press(view, "setup:dashboard:backup", interaction)
    finally:
        views_dashboard.create_snapshot = original
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "バックアップを作成できません"


async def test_dashboard_backup_reports_an_unexpected_error(bot, db):
    view = SETUP.DashboardView(bot)
    interaction = _interaction(db=db)
    original = views_dashboard.create_snapshot
    views_dashboard.create_snapshot = AsyncMock(side_effect=RuntimeError("boom"))
    try:
        await _press(view, "setup:dashboard:backup", interaction)
    finally:
        views_dashboard.create_snapshot = original
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "バックアップを作成できませんでした"
