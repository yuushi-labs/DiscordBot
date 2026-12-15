"""`/setup` 司令塔 第 1 弾の Cog 側（部分適用・理由残留・ID 記録・画面）のテスト。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import setup as setup_cog
from services import guild_settings, setup_catalog, setup_state, tuning
from services.database import Database
from services.guild_settings import GuildSettings

GUILD = 1


# --------------------------------------------------------------------------- #
# フェイク（discord.py のオブジェクトを最小限だけ真似る）
# --------------------------------------------------------------------------- #
def _member(*, administrator: bool = False) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = 7
    member.guild = SimpleNamespace(owner_id=999)
    member.top_role = SimpleNamespace(position=45, name="実行者")
    member.roles = []
    member.guild_permissions = SimpleNamespace(administrator=administrator, manage_guild=True)
    return member


def _role(role_id: int, *, name: str = "ロール", position: int = 5, permissions: int = 0) -> discord.Role:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.mention = f"<@&{role_id}>"
    role.position = position
    # 危険権限はすべて False（`role_is_dangerous()` は属性の真偽を見る。
    # MagicMock のままだと全部 True になるため、明示的に作る）。
    role.permissions = SimpleNamespace(value=permissions, **dict.fromkeys(tuning.DANGEROUS_ROLE_PERMISSIONS, False))
    role.managed = False
    role.is_default.return_value = False
    return role


def _guild(*roles: discord.Role) -> SimpleNamespace:
    return SimpleNamespace(
        id=GUILD,
        owner_id=999,
        me=SimpleNamespace(
            top_role=SimpleNamespace(position=50, name="Bot"),
            guild_permissions=SimpleNamespace(manage_roles=True, value=8),
        ),
        default_role=SimpleNamespace(id=GUILD, permissions=SimpleNamespace(view_channel=True)),
        roles=list(roles),
        channels=[],
        text_channels=[],
        get_role=lambda role_id: next((role for role in roles if role.id == role_id), None),
    )


# --------------------------------------------------------------------------- #
# 部分適用（適用できる分だけ保存し、理由を返す）
# --------------------------------------------------------------------------- #
async def test_partial_apply_saves_valid_items_and_reports_the_rest(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard")
    guild = _guild()  # 999 は存在しないロール
    draft = {"preset": "strict", "quarantine_role_id": 999}

    applied, skipped = await setup_cog._save_draft_partially(bot, guild, draft, actor=_member())

    assert applied == ["preset"]
    assert set(skipped) == {"quarantine_role_id"}
    assert "見つかりません" in skipped["quarantine_role_id"]
    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.preset == "strict"
    assert settings.quarantine_role_id is None


async def test_partial_apply_saves_a_valid_role_change(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard")
    guild = _guild(_role(5, name="隔離", position=5))
    applied, skipped = await setup_cog._save_draft_partially(
        bot, guild, {"preset": "relaxed", "quarantine_role_id": 5}, actor=_member()
    )

    assert skipped == {}
    assert set(applied) == {"preset", "quarantine_role_id"}
    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.preset == "relaxed"
    assert settings.quarantine_role_id == 5


async def test_partial_apply_keeps_untouched_settings(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard", admin_role_ids=[2], dry_run=True)
    guild = _guild(_role(2, name="管理者", position=20))
    draft = setup_cog._draft_from_settings(await guild_settings.get_settings(db, GUILD))
    draft["preset"] = "strict"

    await setup_cog._save_draft_partially(bot, guild, draft, actor=_member())

    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.preset == "strict"
    assert settings.admin_role_ids == [2]
    assert settings.dry_run is True


async def test_partial_apply_does_not_touch_ai_settings_for_non_admin(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard")
    guild = _guild()
    draft = {"preset": "strict", "ai_moderation_enabled": True}

    applied, skipped = await setup_cog._save_draft_partially(bot, guild, draft, actor=_member())

    assert applied == ["preset"]
    assert "ai_moderation_enabled" in skipped
    assert "Administrator" in skipped["ai_moderation_enabled"]
    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.ai_moderation_enabled is False


async def test_partial_apply_allows_ai_settings_for_admin(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard")
    guild = _guild()
    applied, skipped = await setup_cog._save_draft_partially(
        bot, guild, {"ai_moderation_enabled": True}, actor=_member(administrator=True)
    )

    assert skipped == {}
    assert applied == ["ai_moderation_enabled"]
    assert (await guild_settings.get_settings(db, GUILD)).ai_moderation_enabled is True


async def test_partial_apply_blocks_dry_run_release_when_the_role_is_gone(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard", quarantine_role_id=5)
    guild = _guild()  # 隔離ロール 5 が見つからない

    applied, skipped = await setup_cog._save_draft_partially(
        bot, guild, {"dry_run": False}, actor=_member(administrator=True)
    )

    assert applied == []
    assert "dry_run" in skipped
    assert "隔離ロール" in skipped["dry_run"]
    assert (await guild_settings.get_settings(db, GUILD)).dry_run is True


async def test_partial_apply_blocks_dry_run_release_for_non_admin(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard", quarantine_role_id=5)
    guild = _guild(_role(5, name="隔離", position=5))

    applied, skipped = await setup_cog._save_draft_partially(bot, guild, {"dry_run": False}, actor=_member())

    assert applied == []
    assert "Administrator" in skipped["dry_run"]
    assert (await guild_settings.get_settings(db, GUILD)).dry_run is True


async def test_dry_run_can_be_turned_on_by_a_non_admin(bot, db: Database):
    """ドライランを ON に戻すのは安全側なので、管理者限定の検証で止めない。"""
    await guild_settings.update_settings(db, GUILD, preset="standard", quarantine_role_id=5)
    await guild_settings.update_settings(
        db, GUILD, dry_run=False, dry_run_disable_authorized=True, dry_run_disable_role_validated=True
    )
    guild = _guild(_role(5, name="隔離", position=5))

    applied, skipped = await setup_cog._save_draft_partially(bot, guild, {"dry_run": True}, actor=_member())

    assert skipped == {}
    assert applied == ["dry_run"]
    assert (await guild_settings.get_settings(db, GUILD)).dry_run is True


async def test_partial_apply_with_no_changes_saves_nothing(bot, db: Database):
    await guild_settings.update_settings(db, GUILD, preset="standard")
    guild = _guild()
    draft = setup_cog._draft_from_settings(await guild_settings.get_settings(db, GUILD))

    applied, skipped = await setup_cog._save_draft_partially(bot, guild, draft, actor=_member())

    assert applied == []
    assert skipped == {}


def test_changed_item_keys_compares_role_lists_not_order_only():
    current = GuildSettings(guild_id=GUILD, preset="standard", admin_role_ids=[2, 3], exempt_role_ids=[])
    assert setup_cog._changed_item_keys({"admin_role_ids": [3, 2]}, current) == set()
    assert setup_cog._changed_item_keys({"admin_role_ids": [2]}, current) == {"admin_role_ids"}


def test_changed_item_keys_uses_the_base_captured_when_the_screen_opened():
    """画面を開いた時点の値を基準にすれば、開いている間の別の変更を「触った項目」と取り違えない。"""
    current = GuildSettings(guild_id=GUILD, preset="strict", log_channel_id=99)
    draft = {"preset": "standard", "log_channel_id": 10}
    base = {"preset": "standard", "log_channel_id": 10}
    # 基準がない（＝保存直前の設定と比べる）と、両方とも「触った項目」になる。
    assert setup_cog._changed_item_keys(draft, current) == {"preset", "log_channel_id"}
    # 開いた時点の基準と同じなら、触っていないので保存対象にしない（別の人の変更を巻き戻さない）。
    assert setup_cog._changed_item_keys(draft, current, base=base) == set()
    draft = {**draft, "log_channel_id": 20}
    assert setup_cog._changed_item_keys(draft, current, base=base) == {"log_channel_id"}


# --------------------------------------------------------------------------- #
# 理由残留（ギルドに残してチェックリストに出す）
# --------------------------------------------------------------------------- #
async def test_finish_setup_reports_an_error_when_the_settings_read_fails(bot, db: Database, monkeypatch):
    """defer 直後の設定読み直しが失敗しても、押した人にエラーを返す（無反応にしない）。"""

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(setup_cog, "get_settings", boom)
    session = SimpleNamespace(message_id=42, draft={"preset": "strict"})
    interaction = SimpleNamespace(
        guild=_guild(),
        user=_member(),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, session)

    interaction.response.defer.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "保存できませんでした" in embed.title
    interaction.edit_original_response.assert_not_awaited()


def test_value_saved_detects_a_write_the_service_skipped():
    """同時更新で書き込みを見送られた場合を「保存した」と数えない。"""
    assert setup_cog._value_saved(GuildSettings(guild_id=GUILD, log_channel_id=None), "log_channel_id", 10) is False
    assert setup_cog._value_saved(GuildSettings(guild_id=GUILD, log_channel_id=10), "log_channel_id", 10) is True
    assert (
        setup_cog._value_saved(GuildSettings(guild_id=GUILD, admin_role_ids=[3, 2]), "admin_role_ids", [2, 3]) is True
    )
    assert setup_cog._value_saved(GuildSettings(guild_id=GUILD, dry_run=True), "dry_run", False) is False


async def test_saved_log_channel_is_reported_as_applied(bot, db: Database, monkeypatch):
    await guild_settings.update_settings(db, GUILD, preset="standard")
    guild = _guild()
    guild.get_channel = lambda channel_id: SimpleNamespace(id=channel_id, mention=f"<#{channel_id}>")
    # 非公開判定は別のテストで確認済みのため、ここでは保存と報告だけを見る。
    monkeypatch.setattr(setup_cog, "private_log_channel_problem", lambda *args, **kwargs: None)

    applied, skipped = await setup_cog._save_draft_partially(bot, guild, {"log_channel_id": 10}, actor=_member())

    assert skipped == {}
    assert applied == ["log_channel_id"]
    assert (await guild_settings.get_settings(db, GUILD)).log_channel_id == 10


async def test_blocked_reasons_are_replaced_each_save(db: Database):
    await setup_state.set_blocked(db, GUILD, {"log_channel_id": "公開のため使えません。"})
    assert await setup_state.list_blocked(db, GUILD) == {"log_channel_id": "公開のため使えません。"}

    await setup_state.set_blocked(db, GUILD, {"quarantine_role_id": "ロールがありません。"})
    assert await setup_state.list_blocked(db, GUILD) == {"quarantine_role_id": "ロールがありません。"}

    await setup_state.clear_blocked(db, GUILD)
    assert await setup_state.list_blocked(db, GUILD) == {}


async def test_blocked_reason_survives_and_shows_in_the_checklist(db: Database):
    await setup_state.set_blocked(db, GUILD, {"log_channel_id": "公開チャンネルは使えません。"})
    blocked = await setup_state.list_blocked(db, GUILD)
    snapshot = setup_catalog.build_snapshot(
        guild_id=GUILD,
        settings={"exists": True, "preset": "standard", "log_channel_id": 10},
        channels=[{"id": 10, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True}],
        blocked=blocked,
    )
    item = next(item for item in setup_catalog.build_checklist(snapshot).items if item.key == "log_channel")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "前回の保存で適用できませんでした" in item.reason


# --------------------------------------------------------------------------- #
# 作成したロール・チャンネルの ID 記録
# --------------------------------------------------------------------------- #
async def test_assets_are_recorded_by_id_and_can_be_forgotten(db: Database):
    await setup_state.record_asset(
        db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id=123, name="mod-log", created_by=7
    )
    await setup_state.record_asset(
        db, GUILD, kind=setup_state.KIND_QUARANTINE_ROLE, asset_id=456, name="隔離", created_by=7
    )
    assets = await setup_state.list_assets(db, GUILD)
    assert {(asset.kind, asset.asset_id) for asset in assets} == {
        (setup_state.KIND_LOG_CHANNEL, 123),
        (setup_state.KIND_QUARANTINE_ROLE, 456),
    }
    assert setup_state.assets_payload(assets)[0]["asset_id"] == 123

    await setup_state.forget_asset(db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id=123)
    remaining = await setup_state.list_assets(db, GUILD)
    assert [asset.asset_id for asset in remaining] == [456]


async def test_asset_kind_and_id_are_validated(db: Database):
    with pytest.raises(ValueError):
        await setup_state.record_asset(db, GUILD, kind="unknown", asset_id=1)
    with pytest.raises(ValueError):
        await setup_state.record_asset(db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id=0)


async def test_asset_names_are_clipped(db: Database):
    await setup_state.record_asset(db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id=1, name="x" * 500)
    asset = (await setup_state.list_assets(db, GUILD))[0]
    assert 0 < len(asset.name) <= setup_state.MAX_NAME_LENGTH


# --------------------------------------------------------------------------- #
# 画面（Embed とボタン）
# --------------------------------------------------------------------------- #
def _checklist():
    snapshot = setup_catalog.build_snapshot(
        guild_id=GUILD,
        settings={
            "exists": True,
            "preset": "standard",
            "dry_run": True,
            "log_channel_id": 10,
            "admin_role_ids": [2],
            "exempt_role_ids": [],
            "quarantine_role_id": None,
        },
        features={"levels": {"configured": True, "enabled": False, "reward_role_ids": []}},
        roles=[{"id": 2, "name": "管理者", "position": 20, "managed": False, "permissions": 0, "is_default": False}],
        channels=[{"id": 10, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True}],
        bot_permissions=0,
        bot_top_role_position=50,
    )
    return setup_catalog.build_checklist(snapshot)


def test_checklist_embed_shows_counts_and_every_item():
    checklist = _checklist()
    embed = setup_cog.checklist_embed(checklist)
    names = [field.name for field in embed.fields]
    assert "集計" in names
    for category in checklist.by_category():
        label = setup_catalog.CATEGORY_LABELS[category]
        # 長い分類は `(1/2)` のように分割される（どの項目も切り捨てない）。
        assert any(name == label or name.startswith(f"{label} (") for name in names), label
    body = "\n".join(field.value for field in embed.fields)
    assert "意図的OFF" in body
    assert "未設定" in body
    assert all(item.label in body for item in checklist.items)
    assert "既定 OFF" in (embed.description or "")


def test_category_field_is_split_before_discords_limit():
    """1 項目が長くても、フィールドの上限で後ろの項目が消えないよう分割する。"""
    spec = setup_catalog.CATALOG[0]
    items = [
        setup_catalog.FeatureItem(
            spec=spec,
            status=setup_catalog.FeatureStatus.UNSET,
            detail="あ" * 250,
            reason="い" * 200,
        )
        for _ in range(6)
    ]
    embed = discord.Embed()
    setup_cog._add_feature_fields(embed, "テスト", items)

    assert len(embed.fields) >= 2
    assert embed.fields[0].name.startswith("テスト (1/")
    assert all(len(field.value) <= 1024 for field in embed.fields)
    # 行は上限で切るが、分割しても 6 項目すべてが載る。
    assert sum(field.value.count("⬜ 未設定") for field in embed.fields) == 6


def test_checklist_embed_guides_required_items_that_are_missing():
    snapshot = setup_catalog.build_snapshot(
        guild_id=GUILD, settings=None, channels=[], roles=[], bot_permissions=0, bot_top_role_position=None
    )
    embed = setup_cog.checklist_embed(setup_catalog.build_checklist(snapshot))
    next_steps = next(field for field in embed.fields if field.name == "次にやること")
    assert "荒らし対策の土台" in next_steps.value


def test_feature_line_only_shows_the_hint_when_action_is_needed():
    checklist = _checklist()
    complete = next(item for item in checklist.items if item.status is setup_catalog.FeatureStatus.COMPLETE)
    unset = next(item for item in checklist.items if item.status is setup_catalog.FeatureStatus.UNSET)
    assert "始め方:" not in setup_cog._feature_line(complete)
    assert "始め方:" in setup_cog._feature_line(unset)


def test_preflight_embed_lists_each_check():
    from services import setup_preflight

    result = setup_preflight.run(
        setup_catalog.build_snapshot(
            guild_id=GUILD,
            settings={"exists": True, "preset": "standard", "log_channel_id": 10},
            channels=[{"id": 10, "name": "mod-log", "type": "text", "private": False, "bot_can_send": True}],
            bot_permissions=0,
        )
    )
    embed = setup_cog.preflight_embed(result)
    names = {field.name for field in embed.fields}
    assert any("ログチャンネル" in name for name in names)
    assert any("Bot の権限" in name for name in names)
    assert "読み取りのみ" in (embed.description or "")


def test_partial_result_embed_distinguishes_success_partial_and_failure():
    success = setup_cog.partial_result_embed(["preset"], {})
    assert "保存しました" in success.title
    partial = setup_cog.partial_result_embed(["preset"], {"quarantine_role_id": "ロールがありません。"})
    assert "一部だけ保存しました" in partial.title
    assert "隔離ロール" in partial.fields[0].value if partial.fields else "隔離ロール" in (partial.description or "")
    failure = setup_cog.partial_result_embed([], {"preset": "保存できません。"})
    assert "保存できませんでした" in failure.title


def test_dashboard_has_the_checklist_button():
    view = setup_cog.DashboardView(bot=None)  # type: ignore[arg-type]
    custom_ids = {child.custom_id for child in view.children if getattr(child, "custom_id", None)}
    assert "setup:dashboard:checklist" in custom_ids
    assert "setup:checklist:preflight" in {
        child.custom_id for child in setup_cog.ChecklistView(bot=None).children if getattr(child, "custom_id", None)
    }


def test_dashboard_embed_shows_the_checklist_summary():
    from cogs.setup import dashboard_embed

    embed = dashboard_embed(GuildSettings(guild_id=GUILD), checklist_summary="必須 3/3 完了・✅ 完了 3")
    summary = next(field for field in embed.fields if field.name == "📋 機能チェックリスト")
    assert "必須 3/3 完了" in summary.value
