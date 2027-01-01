from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from cogs.setup import (
    ChecklistView,
    LegacyDashboardView,
    Step1View,
    Step2View,
    Step3View,
    Step4View,
    Step5View,
    Step6View,
    Step7View,
    WelcomeSetupView,
    _get_or_create_session,
    _load_session,
    completion_embed,
    step1_embed,
)
from cogs.setup.paging import effective_settings
from services.guild_settings import GuildSettings


def _labels(embed) -> str:
    return "\n".join(f"{field.name or ''}: {field.value or ''}" for field in embed.fields)


def _custom_ids(view) -> set[str]:
    return {child.custom_id for child in view.children if getattr(child, "custom_id", None)}


def test_step1_embed_states_prerequisites_and_visibility():
    embed = step1_embed({"preset": None, "dry_run": True})
    text = f"{embed.description or ''}\n" + _labels(embed)
    assert "サーバーの管理権限" in text
    assert "7ページ" in text
    assert "保存ボタンで反映されます" in text
    assert "実行した人だけに表示されます" in text
    assert "全員に見えます" in text


def test_completion_embed_states_visibility():
    embed = completion_embed(GuildSettings(guild_id=1))
    labels = _labels(embed)
    assert "この画面の表示範囲" in labels
    assert "全員に見えます" in labels


def test_completion_embed_shows_ephemeral_state_off():
    embed = completion_embed(GuildSettings(guild_id=1))
    assert "OFF" in _labels(embed)
    assert "一般コマンド" in _labels(embed)


def test_completion_embed_shows_ephemeral_state_on():
    embed = completion_embed(GuildSettings(guild_id=1, ephemeral_public_commands=True))
    assert "実行した人だけに表示" in _labels(embed)


def test_completion_embed_shows_pending_changes():
    embed = completion_embed(GuildSettings(guild_id=1), pending_changes=["preset", "log_channel_id"])
    labels = _labels(embed)
    assert "未保存の変更" in labels
    assert "プリセット" in labels
    assert "ログチャンネル" in labels


def test_effective_settings_applies_only_changed_draft_fields():
    settings = GuildSettings(guild_id=1, preset="standard", log_channel_id=10, admin_role_ids=[20])
    draft = {
        "preset": "strict",
        "log_channel_id": 10,
        "_settings_base": {"preset": "standard", "log_channel_id": 10, "admin_role_ids": [20]},
    }
    effective, changed = effective_settings(settings, draft)
    assert effective.preset == "strict"
    assert effective.log_channel_id == 10
    assert changed == {"preset"}


def test_completion_embed_shows_web_url_when_available():
    embed = completion_embed(GuildSettings(guild_id=1), dashboard_url="https://example.com/dashboard")
    assert "https://example.com/dashboard" in _labels(embed)


def test_step1_has_ephemeral_toggle_and_next():
    view = Step1View(bot=None, preset=None)  # type: ignore[arg-type]
    ids = _custom_ids(view)
    assert "setup:preset:ephemeral" in ids
    assert "setup:preset:next" in ids


def test_step1_next_stays_enabled_without_preset():
    """プリセット未選択でも他のページへ移動できる（必須確認は Page 7）。"""
    view = Step1View(bot=None, preset=None)  # type: ignore[arg-type]
    next_button = next(child for child in view.children if getattr(child, "custom_id", "") == "setup:preset:next")
    assert next_button.disabled is False


def test_step6_has_all_convenience_actions_and_navigation():
    ids = _custom_ids(Step6View(bot=None))  # type: ignore[arg-type]
    assert {
        "setup:features:numbers",
        "setup:features:backup",
        "setup:features:levels",
        "setup:features:welcome",
        "setup:features:back",
        "setup:features:next",
    } <= ids


def test_step7_has_completion_checklist_restart_and_web_link():
    view = Step7View(bot=None)  # type: ignore[arg-type]
    ids = _custom_ids(view)
    assert {
        "setup:finish:save",
        "setup:finish:preflight",
        "setup:finish:checklist",
        "setup:finish:back",
        "setup:finish:restart",
    } <= ids
    links = [child for child in view.children if getattr(child, "url", None)]
    assert any(getattr(child, "label", "") == "🌐 Web で開く" for child in links)


def test_all_legacy_dashboard_buttons_are_handled():
    """既に投稿済みの旧ダッシュボードの 12 ボタンをすべて受け止める。"""
    expected = {
        "setup:dashboard:numbers",
        "setup:dashboard:backup",
        "setup:dashboard:preset",
        "setup:dashboard:log",
        "setup:dashboard:roles",
        "setup:dashboard:quarantine",
        "setup:dashboard:ai",
        "setup:dashboard:ephemeral",
        "setup:dashboard:levels",
        "setup:dashboard:welcome",
        "setup:dashboard:checklist",
        "setup:dashboard:restart",
    }
    assert expected <= _custom_ids(LegacyDashboardView(bot=None))  # type: ignore[arg-type]


def test_every_persistent_page_fits_discord_component_limits():
    """Discord の 5 行・1 行 5 コンポーネントにすべて収まる。"""
    views = [
        Step1View(bot=None),  # type: ignore[arg-type]
        Step2View(bot=None),  # type: ignore[arg-type]
        Step3View(bot=None),  # type: ignore[arg-type]
        Step4View(bot=None),  # type: ignore[arg-type]
        Step5View(bot=None),  # type: ignore[arg-type]
        Step6View(bot=None),  # type: ignore[arg-type]
        Step7View(bot=None),  # type: ignore[arg-type]
        LegacyDashboardView(bot=None),  # type: ignore[arg-type]
        ChecklistView(bot=None),  # type: ignore[arg-type]
        WelcomeSetupView(bot=None),  # type: ignore[arg-type]
    ]
    for view in views:
        rows: dict[int, int] = {}
        for child in view.children:
            row = getattr(child, "row", 0) or 0
            rows[row] = rows.get(row, 0) + 1
        assert max(rows) <= 4, type(view).__name__
        assert all(count <= 5 for count in rows.values()), (type(view).__name__, rows)
        assert len(view.children) <= 25, type(view).__name__


async def test_load_session_without_message_returns_none_instead_of_raising(bot):
    """`interaction.message` が無い Modal 送信経路でも例外にせず案内を返す。"""
    interaction = SimpleNamespace(
        message=None,
        guild=SimpleNamespace(id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    assert await _load_session(interaction, bot) is None
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "セッションが見つかりません" in embed.title
    assert await _get_or_create_session(interaction, bot) is None
