"""`cogs/setup/` の 7 ページ設定の権限ガードと行き来。

`/setup` のパネルは永続 View で、サーバーを見られる人なら誰でもボタンを押せる。
そのため各ハンドラは冒頭で `ensure_setup_operator()`（サーバー管理権限）を確認する。
ここでは偽の Interaction で各ボタンを直接押し、

- 権限の無い人はどの画面でも操作できず、セッションも作られない
- 権限のある人は、セッションが無ければ開き直しを案内される
- 「◀ 前へ / 次へ ▶」で Page 1〜7 を往復できる
- 旧ダッシュボードのボタンは対応するページへ案内される

を固定する。設定の保存そのもの（部分適用）は `tests/test_setup_orchestrator.py` が見る。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import setup as setup_cog_module
from cogs.setup import views_pages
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
        "Step6View": SETUP.Step6View(bot),
        "Step7View": SETUP.Step7View(bot),
        "LegacyDashboardView": SETUP.LegacyDashboardView(bot),
        "ChecklistView": SETUP.ChecklistView(bot),
        "WelcomeSetupView": SETUP.WelcomeSetupView(bot),
    }


BUTTON_CALLS = [
    ("Step1View", "setup:preset:relaxed"),
    ("Step1View", "setup:preset:standard"),
    ("Step1View", "setup:preset:strict"),
    ("Step1View", "setup:dryrun:toggle"),
    ("Step1View", "setup:preset:ephemeral"),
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
    ("Step6View", "setup:features:numbers"),
    ("Step6View", "setup:features:backup"),
    ("Step6View", "setup:features:levels"),
    ("Step6View", "setup:features:welcome"),
    ("Step6View", "setup:features:back"),
    ("Step6View", "setup:features:next"),
    ("Step7View", "setup:finish:save"),
    ("Step7View", "setup:finish:preflight"),
    ("Step7View", "setup:finish:checklist"),
    ("Step7View", "setup:finish:back"),
    ("Step7View", "setup:finish:restart"),
    ("LegacyDashboardView", "setup:dashboard:numbers"),
    ("LegacyDashboardView", "setup:dashboard:backup"),
    ("LegacyDashboardView", "setup:dashboard:preset"),
    ("LegacyDashboardView", "setup:dashboard:log"),
    ("LegacyDashboardView", "setup:dashboard:roles"),
    ("LegacyDashboardView", "setup:dashboard:quarantine"),
    ("LegacyDashboardView", "setup:dashboard:ai"),
    ("LegacyDashboardView", "setup:dashboard:ephemeral"),
    ("LegacyDashboardView", "setup:dashboard:levels"),
    ("LegacyDashboardView", "setup:dashboard:welcome"),
    ("LegacyDashboardView", "setup:dashboard:checklist"),
    ("LegacyDashboardView", "setup:dashboard:restart"),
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
    ("Step2View", "setup:log:create"),
    ("Step4View", "setup:quarantine:create"),
    ("Step5View", "setup:ai:toggle"),
    ("Step5View", "setup:ai:dryrun"),
    ("Step5View", "setup:ai:thresholds"),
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


async def test_step1_next_moves_to_page2_even_without_a_preset(bot, db):
    """ページは自由に往復できる（必須項目の確認は Page 7 で行う）。"""
    view = SETUP.Step1View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={"preset": None})
    interaction = _interaction(db=db)
    await _press(view, "setup:preset:next", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "log"


async def test_step1_toggle_ephemeral_updates_the_draft_only(bot, db):
    from services.guild_settings import get_settings

    view = SETUP.Step1View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:preset:ephemeral", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None
    assert session.draft["ephemeral_public_commands"] is True
    assert "ephemeral_public_commands" in session.draft["_edited_keys"]
    # Page 1 では保存せず、Page 7 の「設定を保存して完了」で確定する。
    settings = await get_settings(db, GUILD)
    assert settings.ephemeral_public_commands is False
    interaction.response.edit_message.assert_awaited()


# --- Page 2〜5 の行き来 ---------------------------------------------------


async def test_step2_back_returns_to_page1(bot, db):
    view = SETUP.Step2View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="log", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:log:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "preset"


async def test_step2_next_moves_to_page3_even_without_a_log_channel(bot, db):
    view = SETUP.Step2View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="log", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:log:next", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "roles"


async def test_step3_back_returns_to_page2(bot, db):
    view = SETUP.Step3View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="roles", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:roles:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "log"


async def test_step3_next_moves_to_page4_even_without_an_admin_role(bot, db):
    view = SETUP.Step3View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="roles", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:roles:next", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "quarantine"


async def test_step4_back_returns_to_page3(bot, db):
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
    assert "quarantine_role_id" in session.draft["_edited_keys"]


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


async def test_step5_back_returns_to_page4(bot, db):
    view = SETUP.Step5View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="ai", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:ai:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "quarantine"


async def test_step5_next_moves_to_page6(bot, db):
    view = SETUP.Step5View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="ai", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:ai:finish", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "features"


# --- Page 6/7 -------------------------------------------------------------


async def test_step6_back_and_next_move_between_pages(bot, db):
    view = SETUP.Step6View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="features", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:features:back", interaction)
    assert (await setup_sessions.get(db, MESSAGE_ID)).step == "ai"
    await _press(view, "setup:features:next", interaction)
    assert (await setup_sessions.get(db, MESSAGE_ID)).step == "finish"


async def test_step7_back_returns_to_page6(bot, db):
    view = SETUP.Step7View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="finish", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:finish:back", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == "features"


async def test_step7_save_reports_missing_required_settings(bot, db):
    view = SETUP.Step7View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="finish", draft={})
    interaction = _interaction(db=db)
    await _press(view, "setup:finish:save", interaction)
    embed = _refusal(interaction)
    assert embed.title == "必須の設定が未完了です"
    assert "プリセット" in (embed.description or "")


async def test_step6_numbers_opens_the_modal(bot, db):
    view = SETUP.Step6View(bot)
    interaction = _interaction(db=db)
    await _press(view, "setup:features:numbers", interaction)
    modal = interaction.response.send_modal.await_args.args[0]
    assert type(modal).__name__ == "NumbersModal"
    assert modal.message_id == MESSAGE_ID


async def test_numbers_modal_refreshes_the_originating_message_without_interaction_message(bot, db):
    from services.guild_settings import get_settings

    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="features", draft={})
    settings = await get_settings(db, GUILD)
    modal = SETUP.NumbersModal(bot, settings, message_id=MESSAGE_ID)
    modal.decay._value = "1"
    modal.weight_input._value = "1,1,1,1,1"
    modal.threshold_input._value = "10,20,30,40,50,60"
    posted = SimpleNamespace(edit=AsyncMock())
    interaction = _interaction(db=db, user=_member(administrator=True), message=False)
    interaction.channel = SimpleNamespace(id=800, fetch_message=AsyncMock(return_value=posted))
    await modal.on_submit(interaction)
    interaction.channel.fetch_message.assert_awaited_once_with(MESSAGE_ID)
    posted.edit.assert_awaited_once()
    interaction.response.send_message.assert_not_awaited()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "数値を保存しました"


async def test_numbers_modal_falls_back_when_refreshing_the_message_fails(bot, db, monkeypatch):
    from services.guild_settings import get_settings

    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="features", draft={})
    settings = await get_settings(db, GUILD)
    modal = SETUP.NumbersModal(bot, settings, message_id=MESSAGE_ID)
    modal.decay._value = "1"
    modal.weight_input._value = "1,1,1,1,1"
    modal.threshold_input._value = "10,20,30,40,50,60"
    # View のクラスが参照している paging モジュールを直接差し替える（再読み込みの影響を受けない）。
    modal_paging = SETUP.NumbersModal.on_submit.__globals__["paging"]
    monkeypatch.setattr(modal_paging, "refresh_message", AsyncMock(return_value=False))
    interaction = _interaction(db=db, user=_member(administrator=True), message=False)
    interaction.channel = SimpleNamespace(id=800, fetch_message=AsyncMock())
    await modal.on_submit(interaction)
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "開き直す" in (embed.description or "")


async def test_refresh_message_returns_false_when_render_fails(bot, db, monkeypatch):
    from cogs.setup import paging

    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="features", draft={})
    monkeypatch.setattr(paging, "render_page", AsyncMock(side_effect=RuntimeError("boom")))
    interaction = _interaction(db=db)
    interaction.channel = SimpleNamespace(id=800, fetch_message=AsyncMock())
    assert await paging.refresh_message(interaction, bot, 6, MESSAGE_ID) is False


async def test_show_page_reports_render_failure_after_defer(bot, db, monkeypatch):
    from cogs.setup import paging

    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="finish", draft={})
    monkeypatch.setattr(paging, "render_page", AsyncMock(side_effect=RuntimeError("boom")))
    interaction = _interaction(db=db)
    interaction.response.is_done = lambda: True
    assert await paging.show_page(interaction, bot, 7, deferred=True) is False
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "ページを表示できませんでした"


async def test_step1_ephemeral_reports_a_state_save_failure(bot, db, monkeypatch):
    from cogs.setup import paging

    view = SETUP.Step1View(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={})
    monkeypatch.setattr(paging.setup_sessions, "update", AsyncMock(side_effect=RuntimeError("boom")))
    interaction = _interaction(db=db)
    await _press(view, "setup:preset:ephemeral", interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "ページを移動できませんでした"
    interaction.response.edit_message.assert_not_awaited()


async def test_show_page_saves_only_the_navigation_changes(bot, db, monkeypatch):
    from cogs.setup import paging

    await setup_sessions.create(
        db,
        message_id=MESSAGE_ID,
        guild_id=GUILD,
        step="preset",
        draft={"preset": "strict", "log_channel_id": 1},
    )
    update = AsyncMock(wraps=setup_sessions.update)
    monkeypatch.setattr(paging.setup_sessions, "update", update)
    interaction = _interaction(db=db)
    assert await paging.show_page(interaction, bot, 2, draft_updates={"log_channel_id": 800}) is True
    assert update.await_args.kwargs["draft"] == {"log_channel_id": 800}
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None
    assert session.draft["preset"] == "strict"
    assert session.draft["log_channel_id"] == 800


async def test_show_page_does_not_advance_when_state_save_fails(bot, db, monkeypatch):
    from cogs.setup import paging

    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="preset", draft={})
    monkeypatch.setattr(paging.setup_sessions, "update", AsyncMock(return_value=None))
    interaction = _interaction(db=db)
    assert await paging.show_page(interaction, bot, 2) is False
    interaction.response.edit_message.assert_not_awaited()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "ページを移動できませんでした"


async def test_show_page_defers_before_rendering_page7(bot, db, monkeypatch):
    from cogs.setup import paging

    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="finish", draft={})
    monkeypatch.setattr(
        paging,
        "render_page",
        AsyncMock(return_value=(discord.Embed(title="Page 7"), discord.ui.View())),
    )
    interaction = _interaction(db=db)
    assert await paging.show_page(interaction, bot, 7) is True
    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_awaited_once()


async def test_step7_save_uses_saved_required_values_on_retry(bot, db, monkeypatch):
    from services.guild_settings import update_settings

    await update_settings(
        db,
        GUILD,
        preset="standard",
        log_channel_id=800,
        admin_role_ids=[5],
    )
    await setup_sessions.create(
        db,
        message_id=MESSAGE_ID,
        guild_id=GUILD,
        step="finish",
        draft={"quarantine_role_id": None},
    )
    finish = AsyncMock()
    monkeypatch.setattr(views_pages, "_finish_setup", finish)
    view = SETUP.Step7View(bot)
    interaction = _interaction(db=db)
    await _press(view, "setup:finish:save", interaction)
    finish.assert_awaited_once()
    interaction.response.send_message.assert_not_awaited()


async def test_step6_levels_requires_administrator(bot, db):
    view = SETUP.Step6View(bot)
    interaction = _interaction(db=db, user=_member(administrator=False))
    await _press(view, "setup:features:levels", interaction)
    embed = _refusal(interaction)
    assert embed.title == "権限がありません"
    assert "管理者" in (embed.description or "")


async def test_step6_levels_explains_a_missing_cog(bot, db):
    view = SETUP.Step6View(bot)
    bot.get_cog = MagicMock(return_value=None)
    interaction = _interaction(db=db, user=_member(administrator=True))
    await _press(view, "setup:features:levels", interaction)
    embed = _refusal(interaction)
    assert embed.title == "操作できません"


async def test_step6_levels_toggles_through_the_levels_cog(bot, db):
    view = SETUP.Step6View(bot)
    levels_cog = SimpleNamespace(
        apply_enabled_change=AsyncMock(return_value=(False, True)),
    )
    bot.get_cog = MagicMock(return_value=levels_cog)
    interaction = _interaction(db=db, user=_member(administrator=True))
    await _press(view, "setup:features:levels", interaction)
    levels_cog.apply_enabled_change.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "OFF → ON" in (embed.description or "")


async def test_step6_welcome_opens_the_welcome_panel(bot, db):
    view = SETUP.Step6View(bot)
    interaction = _interaction(db=db)
    await _press(view, "setup:features:welcome", interaction)
    kwargs = interaction.response.edit_message.await_args.kwargs
    assert "ウェルカム設定" in (kwargs["embed"].title or "")
    assert type(kwargs["view"]).__name__ == "WelcomeSetupView"


async def test_step7_restart_resets_the_draft_to_page1(bot, db):
    view = SETUP.Step7View(bot)
    await setup_sessions.create(
        db, message_id=MESSAGE_ID, guild_id=GUILD, step="finish", draft={"preset": "strict", "edit_mode": True}
    )
    interaction = _interaction(db=db)
    await _press(view, "setup:finish:restart", interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None
    assert session.step == "preset"
    assert session.draft.get("preset") is None
    assert session.draft.get("edit_mode") is False


async def test_step6_backup_reports_a_limit(bot, db):
    view = SETUP.Step6View(bot)
    interaction = _interaction(db=db)
    original = views_pages.create_snapshot
    views_pages.create_snapshot = AsyncMock(side_effect=SETUP.BackupLimitReached("上限です"))
    try:
        await _press(view, "setup:features:backup", interaction)
    finally:
        views_pages.create_snapshot = original
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "バックアップを作成できません"


async def test_step6_backup_reports_a_too_large_payload(bot, db):
    view = SETUP.Step6View(bot)
    interaction = _interaction(db=db)
    original = views_pages.create_snapshot
    views_pages.create_snapshot = AsyncMock(side_effect=SETUP.PayloadTooLarge("大きすぎます"))
    try:
        await _press(view, "setup:features:backup", interaction)
    finally:
        views_pages.create_snapshot = original
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "バックアップを作成できません"


async def test_step6_backup_reports_an_unexpected_error(bot, db):
    view = SETUP.Step6View(bot)
    interaction = _interaction(db=db)
    original = views_pages.create_snapshot
    views_pages.create_snapshot = AsyncMock(side_effect=RuntimeError("boom"))
    try:
        await _press(view, "setup:features:backup", interaction)
    finally:
        views_pages.create_snapshot = original
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.title == "バックアップを作成できませんでした"


# --- 旧ダッシュボードの互換 -----------------------------------------------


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
async def test_legacy_dashboard_buttons_open_the_matching_page(bot, db, custom_id, expected_step):
    view = SETUP.LegacyDashboardView(bot)
    await setup_sessions.create(db, message_id=MESSAGE_ID, guild_id=GUILD, step="finish", draft={})
    interaction = _interaction(db=db)
    await _press(view, custom_id, interaction)
    session = await setup_sessions.get(db, MESSAGE_ID)
    assert session is not None and session.step == expected_step
    assert interaction.response.edit_message.await_args.kwargs["view"] is not None


async def test_legacy_dashboard_ephemeral_toggle_flips_the_setting(bot, db):
    from services.guild_settings import get_settings

    view = SETUP.LegacyDashboardView(bot)
    interaction = _interaction(db=db)
    await _press(view, "setup:dashboard:ephemeral", interaction)
    settings = await get_settings(db, GUILD)
    assert settings.ephemeral_public_commands is True
    interaction.edit_original_response.assert_awaited()
