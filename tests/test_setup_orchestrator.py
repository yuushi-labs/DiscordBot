"""`/setup` 司令塔 第 1 弾の Cog 側（部分適用・理由残留・ID 記録・画面）のテスト。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import setup as setup_cog
from cogs.setup import apply as setup_apply_adapter
from cogs.setup import catalog as setup_catalog_adapter
from cogs.setup import orchestrator as setup_orchestrator
from cogs.setup import validation as setup_validation
from cogs.setup import views_checklist, views_pages, views_wizard
from services import guild_settings, setup_apply, setup_catalog, setup_state, tuning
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


def test_changed_item_keys_detects_the_page1_ephemeral_switch():
    current = GuildSettings(guild_id=GUILD, ephemeral_public_commands=False)
    assert setup_cog._changed_item_keys({"ephemeral_public_commands": True}, current) == {"ephemeral_public_commands"}


async def test_apply_draft_saves_the_page1_ephemeral_switch(bot, db: Database):
    current = await guild_settings.get_settings(db, GUILD)
    saved = await setup_apply_adapter._apply_draft(bot, GUILD, {"ephemeral_public_commands": True}, current=current)
    assert saved.ephemeral_public_commands is True


# --------------------------------------------------------------------------- #
# 理由残留（ギルドに残してチェックリストに出す）
# --------------------------------------------------------------------------- #
async def test_finish_setup_reports_an_error_when_the_settings_read_fails(bot, db: Database, monkeypatch):
    """defer 直後の設定読み直しが失敗しても、押した人にエラーを返す（無反応にしない）。"""

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(setup_orchestrator, "get_settings", boom)
    # セッションはロック取得後に読み直されるため、DB にも置いておく。
    from services import setup_sessions

    await setup_sessions.create(db, message_id=42, guild_id=GUILD, step="dashboard", draft={"preset": "strict"})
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
    monkeypatch.setattr(setup_validation, "private_log_channel_problem", lambda *args, **kwargs: None)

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


def test_completion_page_has_the_checklist_button():
    view = setup_cog.Step7View(bot=None)  # type: ignore[arg-type]
    custom_ids = {child.custom_id for child in view.children if getattr(child, "custom_id", None)}
    assert "setup:finish:checklist" in custom_ids
    assert "setup:checklist:preflight" in {
        child.custom_id for child in setup_cog.ChecklistView(bot=None).children if getattr(child, "custom_id", None)
    }


def test_completion_embed_shows_the_checklist_summary():
    from cogs.setup import completion_embed

    embed = completion_embed(GuildSettings(guild_id=GUILD), checklist_summary="必須 3/3 完了・✅ 完了 3")
    summary = next(field for field in embed.fields if field.name == "📋 機能チェックリスト")
    assert "必須 3/3 完了" in summary.value


# --------------------------------------------------------------------------- #
# レビュー指摘（CodeRabbit 28 件）の回帰
# --------------------------------------------------------------------------- #
async def test_merge_blocked_replaces_only_the_items_it_touched(db: Database):
    """本番の `merge_blocked()` で、扱った項目の理由だけが消え、他の理由は残る。"""
    await setup_state.set_blocked(
        db,
        GUILD,
        {"log_channel_id": "公開チャンネルは使えません。", "quarantine_role_id": "ロールがありません。"},
    )

    # ログチャンネルだけを成功としてマージする（理由なし）。
    merged = await setup_state.merge_blocked(db, GUILD, attempted=["log_channel_id"], reasons={})

    assert "log_channel_id" not in merged
    assert merged["quarantine_role_id"] == "ロールがありません。"
    assert await setup_state.list_blocked(db, GUILD) == {"quarantine_role_id": "ロールがありません。"}


async def test_merge_blocked_keeps_reasons_for_untouched_items(db: Database):
    await setup_state.set_blocked(db, GUILD, {"quarantine_role_id": "ロールがありません。"})

    merged = await setup_state.merge_blocked(
        db, GUILD, attempted=["log_channel_id"], reasons={"log_channel_id": "公開です。"}
    )

    assert merged == {"log_channel_id": "公開です。", "quarantine_role_id": "ロールがありません。"}


async def test_partial_apply_keeps_the_earlier_group_when_a_later_read_fails(bot, db: Database, monkeypatch):
    """後続グループの読み直しが例外になっても、先に確定した保存結果を返す。"""
    await guild_settings.update_settings(db, GUILD, preset="standard")
    guild = _guild(_role(5, name="隔離", position=5))
    guild.get_channel = lambda channel_id: SimpleNamespace(id=channel_id, mention=f"<#{channel_id}>")
    monkeypatch.setattr(setup_validation, "private_log_channel_problem", lambda *args, **kwargs: None)

    real_get_settings = setup_cog.get_settings
    calls = {"count": 0}

    async def flaky_get_settings(*args, **kwargs):
        calls["count"] += 1
        # 1 回目はベースライン、2 回目はロール群。3 回目（ログ CH のまとまり）で失敗させる。
        if calls["count"] >= 3:
            raise RuntimeError("db down")
        return await real_get_settings(*args, **kwargs)

    monkeypatch.setattr(setup_apply_adapter, "get_settings", flaky_get_settings)

    applied, skipped = await setup_cog._save_draft_partially(
        bot, guild, {"quarantine_role_id": 5, "log_channel_id": 10}, actor=_member()
    )

    assert applied == ["quarantine_role_id"]
    assert "log_channel_id" in skipped
    assert "読み直せなかった" in skipped["log_channel_id"]
    assert (await guild_settings.get_settings(db, GUILD)).quarantine_role_id == 5


def test_dry_run_release_checks_the_setting_that_will_be_saved():
    """画面の下書きではなく、ロール群を適用した後の設定で解除を検証する。"""
    from cogs.setup import _item_problems

    # 保存済みの隔離ロールは 6（削除済み）。下書きには古い 5（実在）が残っている。
    current = GuildSettings(guild_id=GUILD, dry_run=True, quarantine_role_id=6)
    guild = _guild(_role(5, name="古い隔離", position=5))

    problems = _item_problems(
        guild, {"dry_run": False, "quarantine_role_id": 5}, _member(administrator=True), current, keys=["dry_run"]
    )

    assert "dry_run" in problems
    assert "隔離ロール" in problems["dry_run"]


def test_dry_run_release_allows_the_unchanged_live_role():
    from cogs.setup import _item_problems

    current = GuildSettings(guild_id=GUILD, dry_run=True, quarantine_role_id=5)
    guild = _guild(_role(5, name="隔離", position=5))
    # 下書きには削除済みの別ロールが残っていても、保存されるのは設定済みの 5。
    problems = _item_problems(
        guild, {"dry_run": False, "quarantine_role_id": 6}, _member(administrator=True), current, keys=["dry_run"]
    )

    assert problems == {}


async def test_record_asset_returns_the_stored_row(db: Database):
    """再記録では、DB に残っている作成時刻・作成者を返す（戻り値と一覧を一致させる）。"""
    first = await setup_state.record_asset(
        db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id=123, name="mod-log", created_by=7
    )
    second = await setup_state.record_asset(
        db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id=123, name="mod-log-2"
    )

    stored = (await setup_state.list_assets(db, GUILD))[0]
    assert second == stored
    assert second.created_at == first.created_at
    assert second.created_by == 7
    assert second.name == "mod-log-2"


async def test_asset_id_strings_must_be_decimal(db: Database):
    """`int("1_2")` を `12` として記録しない。"""
    with pytest.raises(ValueError):
        await setup_state.record_asset(db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id="1_2")
    assert await setup_state.list_assets(db, GUILD) == []
    stored = await setup_state.record_asset(db, GUILD, kind=setup_state.KIND_LOG_CHANNEL, asset_id="12")
    assert stored.asset_id == 12


async def test_session_draft_can_be_replaced(bot, db: Database):
    from services import setup_sessions

    await setup_sessions.create(db, message_id=42, guild_id=GUILD, step="preset", draft={"preset": "standard"})
    session = await setup_sessions.replace_draft(db, 42, step="dashboard", draft={"quarantine_role_id": 5})
    assert session is not None
    assert session.draft == {"quarantine_role_id": 5}
    assert (await setup_sessions.get(db, 42)).step == "dashboard"


def test_checklist_view_keeps_the_legacy_close_button():
    """旧ダッシュボード時代の `setup:checklist:dashboard` を閉じるボタンとして残す。"""
    custom_ids = {
        child.custom_id for child in setup_cog.ChecklistView(bot=None).children if getattr(child, "custom_id", None)
    }
    assert "setup:checklist:dashboard" in custom_ids


def test_feature_line_reserves_space_for_the_reason_and_hint():
    """長い詳細（ロール名など）でも、できなかった理由と始め方が残る。"""
    spec = setup_catalog.CATALOG[0]
    item = setup_catalog.FeatureItem(
        spec=spec,
        status=setup_catalog.FeatureStatus.MANUAL,
        detail="・".join(["長いロール名" * 8] * 5),
        reason="隔離ロールが見つかりません。",
    )
    line = setup_cog._feature_line(item)
    assert len(line) <= setup_cog.FEATURE_LINE_LIMIT
    assert "隔離ロールが見つかりません。" in line
    assert "始め方:" in line


async def test_finish_setup_keeps_only_the_failed_items_with_fresh_bases(bot, db: Database):
    """一部だけ保存できなかったときは、下書きを置き換えて失敗した項目だけを残す。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard", dry_run=True)
    guild = _guild()  # 999 は存在しないロール
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    await setup_sessions.create(
        db,
        message_id=42,
        guild_id=GUILD,
        step="dashboard",
        draft={
            "preset": "strict",
            "quarantine_role_id": 999,
            # 画面を開いた時点の古い基準（別の管理者が strict を保存した後でも残る）。
            "_settings_base": {
                "preset": "standard",
                "dry_run": True,
                "log_channel_id": None,
                "admin_role_ids": [],
                "exempt_role_ids": [],
                "quarantine_role_id": None,
            },
        },
    )

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 42))

    kept = await setup_sessions.get(db, 42)
    assert kept is not None
    # 保存できた項目は下書きに残さない（次の保存で古い値を書き戻さない）。
    assert "preset" not in kept.draft
    assert kept.draft["quarantine_role_id"] == 999
    # 基準は保存後の値で置き直す（タッチしていない項目を「変更」と読み違えない）。
    assert kept.draft["_settings_base"]["preset"] == "strict"
    assert (await guild_settings.get_settings(db, GUILD)).preset == "strict"


def test_stale_failure_reason_is_dropped_when_the_value_is_already_saved():
    """あとから成功した別の保存を、古い失敗理由で「要手動対応」に戻さない。"""
    saved = GuildSettings(guild_id=GUILD, ai_moderation_enabled=True, log_channel_id=None)
    skipped = {
        "ai_moderation_enabled": "AI モデルーションの設定変更は管理者だけが行えます。",
        "log_channel_id": "公開チャンネルは使えません。",
    }

    remaining = setup_cog._reasons_still_valid({"ai_moderation_enabled": True, "log_channel_id": 10}, saved, skipped)

    # AI は別の管理者が ON にできている（理由は古い）。ログ CH はまだ入っていない。
    assert remaining == {"log_channel_id": "公開チャンネルは使えません。"}


# --------------------------------------------------------------------------- #
# 2 回目のレビュー（CodeRabbit / Kilo）の回帰
# --------------------------------------------------------------------------- #
async def test_settings_update_returns_committed_values_without_a_later_read(db: Database, monkeypatch):
    """commit 後の読み直しに頼らず、トランザクション内で確定した値を返す。"""
    real_get_settings = guild_settings.get_settings
    calls = {"count": 0}

    async def flaky_get_settings(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] > 1:
            raise RuntimeError("db down")
        return await real_get_settings(*args, **kwargs)

    monkeypatch.setattr(guild_settings, "get_settings", flaky_get_settings)

    updated = await guild_settings.update_settings(db, GUILD, preset="strict")

    assert updated.preset == "strict"
    # 戻り値はトランザクション内で確定した値で、DB にも同じ値が入っている。
    stored = await real_get_settings(db, GUILD)
    assert stored.preset == "strict"
    # 読み取りの「回数」ではなく、**commit 後に読み直していない**ことを見る
    # （2 回目以降の読み取りは失敗するので、読み直す実装なら例外で落ちる）。
    assert calls["count"] == 1


async def test_retry_pending_assets_returns_the_remaining_entries(bot, db: Database):
    from services import setup_sessions

    await setup_sessions.create(db, message_id=42, guild_id=GUILD, step="dashboard", draft={})
    session = await setup_sessions.get(db, 42)
    await setup_cog._remember_pending_asset(
        bot, session, kind=setup_state.KIND_LOG_CHANNEL, asset_id=123, name="mod-log", created_by=7
    )
    session = await setup_sessions.get(db, 42)

    remaining = await setup_cog._retry_pending_assets(bot, _guild(), session)

    # 記録に成功した分は残らない（セッションの控えも空になる）。
    assert remaining == []
    assert (await setup_sessions.get(db, 42)).draft[setup_cog.PENDING_ASSET_KEY] == []
    assert [asset.asset_id for asset in await setup_state.list_assets(db, GUILD)] == [123]


async def test_pending_asset_is_kept_when_the_record_still_fails(bot, db: Database, monkeypatch):
    """設定は保存できても、作成物の記録待ちが残っていればセッションを消さない。"""
    from services import setup_sessions

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(setup_state, "record_asset", boom)

    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    await setup_sessions.create(
        db,
        message_id=42,
        guild_id=GUILD,
        step="dashboard",
        draft={"_pending_assets": [{"kind": setup_state.KIND_LOG_CHANNEL, "asset_id": 123, "name": "mod-log"}]},
    )

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 42))

    kept = await setup_sessions.get(db, 42)
    assert kept is not None
    # 記録できなかった作成物は控えたまま（次の保存でやり直す）。
    assert kept.draft[setup_cog.PENDING_ASSET_KEY] == [
        {"kind": setup_state.KIND_LOG_CHANNEL, "asset_id": 123, "name": "mod-log"}
    ]
    embed = interaction.followup.send.await_args.kwargs["embed"]
    body = "\n".join(field.value for field in embed.fields) if embed.fields else (embed.description or "")
    assert "記録が 1 件残っています" in body


async def test_preflight_does_not_wait_for_the_panel_posts(bot, monkeypatch):
    """一括プリフライトは投稿の実在を使わないので、浅い集計で作る（パネルが多いギルドを待たせない）。"""
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(),
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    monkeypatch.setattr(views_checklist, "ensure_setup_operator", AsyncMock(return_value=True))
    build = AsyncMock(return_value=_checklist())
    monkeypatch.setattr(views_checklist, "_build_checklist", build)
    view = setup_cog.ChecklistView(bot)
    button = next(child for child in view.children if getattr(child, "custom_id", "") == "setup:checklist:preflight")

    await button.callback(interaction)

    assert build.await_args.kwargs.get("deep") is False


async def test_dashboard_snapshot_does_not_fetch_the_verify_panel_post(bot, monkeypatch):
    """淺い集計では認証パネルの投稿も取りに行かない（表示のたびに Discord API を待たない）。"""
    calls: list[tuple[int, int]] = []

    async def fake_present(guild, channel_id, message_id):
        calls.append((channel_id, message_id))
        return True

    monkeypatch.setattr(setup_catalog_adapter, "_message_present", fake_present)
    monkeypatch.setattr(
        setup_cog.verify_service,
        "get_settings",
        AsyncMock(
            return_value=SimpleNamespace(
                created_at="2026-12-01",
                updated_at=None,
                enabled=True,
                posted=True,
                posted_channel_id=70,
                message_id=901,
                mode="button",
                verified_role_id=5,
                unverified_role_id=None,
            )
        ),
    )
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3

    shallow = await setup_cog._catalog_snapshot(bot, guild, deep=False)

    assert calls == []
    assert shallow["features"]["verify"]["posted_present"] is None

    deep = await setup_cog._catalog_snapshot(bot, guild, deep=True)

    assert calls == [(70, 901)]
    assert deep["features"]["verify"]["posted_present"] is True


async def test_open_checklist_opens_a_private_message(bot, monkeypatch):
    """共有の完了ページを診断結果で置き換えない（新しい非公開の応答として開く）。"""
    assert bot is not None
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(),
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    monkeypatch.setattr(views_pages, "ensure_setup_operator", AsyncMock(return_value=True))
    monkeypatch.setattr(views_pages, "_build_checklist", AsyncMock(return_value=_checklist()))
    view = setup_cog.Step7View(bot)
    button = next(child for child in view.children if getattr(child, "custom_id", "") == "setup:finish:checklist")

    await button.callback(interaction)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.edit_original_response.assert_awaited_once()


async def test_checklist_close_deletes_the_ephemeral_message(bot, monkeypatch):
    """チェックリストの「閉じる」は、元の `/setup` メッセージを残して ephemeral だけを消す。"""
    interaction = SimpleNamespace(
        guild=_guild(),
        user=_member(),
        message=SimpleNamespace(flags=SimpleNamespace(ephemeral=True)),
        response=SimpleNamespace(defer=AsyncMock()),
        delete_original_response=AsyncMock(),
        edit_original_response=AsyncMock(),
    )
    monkeypatch.setattr(views_checklist, "ensure_setup_operator", AsyncMock(return_value=True))
    view = setup_cog.ChecklistView(bot)
    button = next(child for child in view.children if getattr(child, "custom_id", "") == "setup:checklist:dashboard")

    await button.callback(interaction)

    interaction.response.defer.assert_awaited_once_with()
    interaction.delete_original_response.assert_awaited_once()
    interaction.edit_original_response.assert_not_awaited()


async def test_checklist_close_falls_back_to_an_announcement_when_deletion_fails(bot, monkeypatch):
    """削除に失敗しても、この人だけに見える案内へ切り替えて例外にしない。"""
    interaction = SimpleNamespace(
        guild=_guild(),
        user=_member(),
        message=SimpleNamespace(flags=SimpleNamespace(ephemeral=True)),
        response=SimpleNamespace(defer=AsyncMock()),
        delete_original_response=AsyncMock(side_effect=RuntimeError("interaction expired")),
        edit_original_response=AsyncMock(),
    )
    monkeypatch.setattr(views_checklist, "ensure_setup_operator", AsyncMock(return_value=True))
    view = setup_cog.ChecklistView(bot)
    button = next(child for child in view.children if getattr(child, "custom_id", "") == "setup:checklist:dashboard")

    await button.callback(interaction)  # 例外を外に出さない

    interaction.edit_original_response.assert_awaited_once()
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "閉じました" in embed.title


def test_result_embed_does_not_promise_a_checklist_entry_when_reasons_could_not_be_saved():
    embed = setup_cog.partial_result_embed(
        ["preset"], {"log_channel_id": "公開のため使えません。"}, reasons_saved=False
    )
    body = "\n".join(field.value for field in embed.fields) if embed.fields else (embed.description or "")
    assert "チェックリストに「要手動対応」として残ります" not in body
    assert "理由を記録できませんでした" in body


def test_result_embed_mentions_remaining_asset_records():
    embed = setup_cog.partial_result_embed(
        ["preset"], {}, pending_assets=[{"kind": setup_state.KIND_LOG_CHANNEL, "asset_id": 1}]
    )
    body = "\n".join(field.value for field in embed.fields) if embed.fields else (embed.description or "")
    assert "記録が 1 件残っています" in body


def test_feature_line_keeps_the_hint_even_with_a_300_character_reason():
    spec = setup_catalog.CATALOG[0]
    item = setup_catalog.FeatureItem(
        spec=spec,
        status=setup_catalog.FeatureStatus.MANUAL,
        detail="・".join(["長いロール名" * 8] * 5),
        reason="あ" * 300,
    )
    line = setup_cog._feature_line(item)
    assert len(line) <= setup_cog.FEATURE_LINE_LIMIT
    assert "始め方:" in line


# --------------------------------------------------------------------------- #
# 3 回目のレビュー（CodeRabbit 21 件）の回帰
# --------------------------------------------------------------------------- #
def _embed_body(embed: discord.Embed) -> str:
    if embed.fields:
        return "\n".join(field.value for field in embed.fields)
    return embed.description or ""


def test_result_embed_reports_a_reason_update_failure_even_when_everything_saved():
    """全項目を保存できても、チェックリストの理由を更新できなければ知らせる。"""
    embed = setup_cog.partial_result_embed(["preset"], {}, reasons_saved=False)

    body = _embed_body(embed)
    assert "要手動対応" in body and "更新できませんでした" in body
    # 保存そのものは成功しているので、失敗の見出しにはしない。
    assert "保存しました" in embed.title


def test_result_embed_only_points_at_reasons_that_were_actually_recorded():
    """理由が残らなかった項目を「チェックリストに残ります」と案内しない。"""
    embed = setup_cog.partial_result_embed(
        ["preset"], {"ai_moderation_enabled": "管理者だけが変更できます。"}, blocked_keys=set()
    )

    assert "チェックリストに「要手動対応」として残ります" not in _embed_body(embed)


def test_result_embed_warns_when_the_retry_draft_could_not_be_kept():
    embed = setup_cog.partial_result_embed(["preset"], {"log_channel_id": "公開です。"}, retry_draft_lost=True)

    body = _embed_body(embed)
    assert "再試行用の入力内容を残せませんでした" in body
    assert "次に設定を保存するときに、自動で記録し直します" not in body


async def test_retry_pending_assets_does_not_return_recorded_assets_when_the_session_update_fails(
    bot, db: Database, monkeypatch
):
    """記録に成功した作成物を、セッションの更新失敗で「未記録」に戻さない。"""
    from services import setup_sessions

    await setup_sessions.create(db, message_id=42, guild_id=GUILD, step="dashboard", draft={})
    session = await setup_sessions.get(db, 42)
    await setup_cog._remember_pending_asset(
        bot, session, kind=setup_state.KIND_LOG_CHANNEL, asset_id=321, name="mod-log", created_by=7
    )
    session = await setup_sessions.get(db, 42)

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(setup_sessions, "update", boom)

    remaining = await setup_cog._retry_pending_assets(bot, _guild(), session)

    assert remaining == []
    assert [asset.asset_id for asset in await setup_state.list_assets(db, GUILD)] == [321]


async def test_a_failed_retry_draft_drops_the_stale_session(bot, db: Database, monkeypatch):
    """再試行用の下書きを残せなかったら、古い下書きからの再開を残さない（別の管理者の変更を巻き戻さない）。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    await setup_sessions.create(
        db,
        message_id=77,
        guild_id=GUILD,
        step="dashboard",
        draft={
            "log_channel_id": 999,  # 公開チャンネル（保存できない）
            "_settings_base": {"preset": "standard", "log_channel_id": None},
            "_ai_base": {},
        },
    )
    interaction = SimpleNamespace(
        guild=_guild(),
        user=_member(),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(setup_sessions, "replace_draft", boom)

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 77))

    # 古い下書きは残さない（残すと、次の保存で保存済みの値を古い値へ戻し得る）。
    assert await setup_sessions.get(db, 77) is None
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "再試行用の入力内容を残せませんでした" in _embed_body(embed)


async def test_restart_keeps_the_assets_that_still_need_recording(bot, db: Database):
    """「最初からやり直す」で、記録できていない作成物の ID を失わない。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    settings = await guild_settings.get_settings(db, GUILD)
    draft = setup_cog._draft_from_settings(settings)
    draft[setup_cog.PENDING_ASSET_KEY] = [
        {"kind": setup_state.KIND_LOG_CHANNEL, "asset_id": 55, "name": "mod-log", "created_by": 7}
    ]
    await setup_sessions.create(db, message_id=99, guild_id=GUILD, step="dashboard", draft=draft)
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(),
        response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock()),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(views_pages, "ensure_setup_operator", AsyncMock(return_value=True))
    monkeypatch.setattr(views_pages, "_get_or_create_session", AsyncMock(return_value=await setup_sessions.get(db, 99)))
    try:
        view = setup_cog.Step7View(bot)
        button = next(child for child in view.children if getattr(child, "custom_id", "") == "setup:finish:restart")
        await button.callback(interaction)
    finally:
        monkeypatch.undo()

    kept = await setup_sessions.get(db, 99)
    assert kept is not None
    assert kept.draft[setup_cog.PENDING_ASSET_KEY] == [
        {"kind": setup_state.KIND_LOG_CHANNEL, "asset_id": 55, "name": "mod-log", "created_by": 7}
    ]


async def test_message_present_does_not_treat_a_cache_miss_as_a_deleted_channel():
    """キャッシュに無いだけのチャンネルを「削除済み」と決めつけない（REST で確かめる）。"""
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=object()))
    fetched: list[int] = []

    async def fetch_channel(channel_id):
        fetched.append(channel_id)
        return channel

    guild = SimpleNamespace(id=GUILD, get_channel=lambda channel_id: None, fetch_channel=fetch_channel)

    assert await setup_cog._message_present(guild, 70, 901) is True
    assert fetched == [70]


async def test_message_present_reports_a_channel_missing_on_discord_as_deleted():
    """REST で取りに行って `NotFound` のときだけ、チャンネル欠損として扱う。"""

    async def fetch_channel(channel_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")

    guild = SimpleNamespace(id=GUILD, get_channel=lambda channel_id: None, fetch_channel=fetch_channel)

    assert await setup_cog._message_present(guild, 70, 901) is False


@pytest.mark.parametrize(
    "error",
    [
        discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access"),
        discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom"),
        RuntimeError("network down"),
    ],
)
async def test_message_present_keeps_a_channel_it_could_not_fetch_unconfirmed(error):
    """取得できなかった（権限不足・一時エラー）ときは「確認できず」（状態を変えない）。"""

    async def fetch_channel(channel_id):
        raise error

    guild = SimpleNamespace(id=GUILD, get_channel=lambda channel_id: None, fetch_channel=fetch_channel)

    assert await setup_cog._message_present(guild, 70, 901) is None


async def test_message_present_checks_a_cached_channel_without_fetching_it():
    """キャッシュにあるチャンネルは取り直さず、投稿の実在だけを確かめる。"""
    missing = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
    channel = SimpleNamespace(fetch_message=AsyncMock(side_effect=missing))
    calls: list[int] = []

    async def fetch_channel(channel_id):
        calls.append(channel_id)
        return channel

    guild = SimpleNamespace(id=GUILD, get_channel=lambda channel_id: channel, fetch_channel=fetch_channel)

    assert await setup_cog._message_present(guild, 70, 901) is False
    assert calls == []


async def test_message_present_checks_the_message_of_a_cached_thread():
    """スレッドは `get_channel_or_thread()` で引き、投稿の実在を確かめる。"""
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=object()))
    guild = SimpleNamespace(
        id=GUILD,
        get_channel=lambda channel_id: None,
        get_channel_or_thread=lambda channel_id: channel,
        fetch_channel=AsyncMock(return_value=None),
    )

    assert await setup_cog._message_present(guild, 70, 901) is True
    guild.fetch_channel.assert_not_awaited()


async def test_panel_states_skips_live_checks_for_the_dashboard_summary(monkeypatch):
    """ダッシュボードの集計では投稿の実在を確かめず、チェックリストを開いたときだけ確かめる。"""
    calls: list[tuple[int, int]] = []

    async def fake_state(guild, channel_id, message_id):
        calls.append((channel_id, message_id))
        return True, True

    monkeypatch.setattr(setup_catalog_adapter, "_channel_and_post_present", fake_state)
    panels = [SimpleNamespace(channel_id=70, message_id=901), SimpleNamespace(channel_id=71, message_id=902)]

    shallow = await setup_cog._panel_states(_guild(), panels, deep=False)

    assert calls == []
    # 浅い集計では通信せず、キャッシュにも無いので「未確認」（削除とは区別する）。
    assert [(entry["present"], entry["channel_present"]) for entry in shallow] == [(None, None), (None, None)]

    deep = await setup_cog._panel_states(_guild(), panels, deep=True)

    # 正常なパネルが先に見つかっても打ち切らず、最後の 1 件まで確かめる
    # （後に控えている削除・破損を見落とさない）。
    assert calls == [(70, 901), (71, 902)]
    assert [(entry["present"], entry["channel_present"]) for entry in deep] == [(True, True), (True, True)]


async def test_panel_states_checks_every_panel_so_a_broken_one_is_not_missed(monkeypatch):
    """正常なパネルの後に壊れたパネルがあっても、その壊れたパネルを見落とさない。"""
    presence = {70: (True, True), 71: (True, False)}

    async def fake_state(guild, channel_id, message_id):
        return presence.get(channel_id, (None, None))

    monkeypatch.setattr(setup_catalog_adapter, "_channel_and_post_present", fake_state)
    panels = [
        SimpleNamespace(channel_id=70, message_id=901),
        SimpleNamespace(channel_id=71, message_id=902),
        SimpleNamespace(channel_id=72, message_id=903),
    ]

    deep = await setup_cog._panel_states(_guild(), panels, deep=True)

    assert [(entry["present"], entry["channel_present"]) for entry in deep] == [
        (True, True),
        (False, True),
        (None, None),
    ]


async def test_a_panel_channel_fetched_outside_the_cache_is_not_reported_as_deleted():
    """REST でチャンネルと投稿を確認できたパネルを、ギルドの一覧に無いだけで要対応にしない（Cue の指摘）。"""
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=object()))
    guild = SimpleNamespace(
        id=GUILD, get_channel=lambda channel_id: None, fetch_channel=AsyncMock(return_value=channel)
    )
    states = await setup_cog._panel_states(guild, [SimpleNamespace(channel_id=70, message_id=901)], deep=True)

    assert states == [{"channel_id": 70, "present": True, "channel_present": True}]

    snapshot = setup_catalog.build_snapshot(
        guild_id=GUILD,
        settings={
            "exists": True,
            "preset": "standard",
            "dry_run": True,
            "log_channel_id": 10,
            "admin_role_ids": [],
            "exempt_role_ids": [],
            "quarantine_role_id": None,
        },
        features={"tickets": {"panels": 1, "panels_detail": states}},
        channels=[],  # ギルドのチャンネル一覧（キャッシュ）には無い
        bot_permissions=(1 << 64) - 1,
        bot_top_role_position=50,
    )
    item = next(item for item in setup_catalog.build_checklist(snapshot).items if item.key == "tickets")

    assert item.status is setup_catalog.FeatureStatus.COMPLETE


async def test_a_dashboard_summary_does_not_call_an_uncached_panel_channel_deleted():
    """浅い集計でキャッシュに無いだけのチャンネルを「削除済み」にしない（未確認として扱う）。"""

    async def refuse(channel_id):
        raise AssertionError("浅い集計で REST を呼んではいけません")

    guild = SimpleNamespace(id=GUILD, get_channel=lambda channel_id: None, fetch_channel=refuse)
    states = await setup_cog._panel_states(guild, [SimpleNamespace(channel_id=70, message_id=901)], deep=False)

    assert states == [{"channel_id": 70, "present": None, "channel_present": None}]

    snapshot = setup_catalog.build_snapshot(
        guild_id=GUILD,
        settings={
            "exists": True,
            "preset": "standard",
            "dry_run": True,
            "log_channel_id": 10,
            "admin_role_ids": [],
            "exempt_role_ids": [],
            "quarantine_role_id": None,
        },
        features={"tickets": {"panels": 1, "panels_detail": states}},
        channels=[],
        bot_permissions=(1 << 64) - 1,
        bot_top_role_position=50,
    )
    item = next(item for item in setup_catalog.build_checklist(snapshot).items if item.key == "tickets")

    assert item.status is setup_catalog.FeatureStatus.COMPLETE
    assert "確認できませんでした" in item.reason


def test_save_groups_commits_the_dry_run_before_the_roles_when_turning_it_on():
    """ドライランを ON にする保存は、ロール群より先に `dry_run` を確定させる。"""
    dirty = {"quarantine_role_id", "log_channel_id", "dry_run"}
    ordered = setup_apply.save_groups(dirty, dry_run_first=True)

    assert ordered[0] == ["dry_run"]
    assert ordered[1] == ["quarantine_role_id"]


async def test_turning_the_dry_run_on_saves_it_before_the_quarantine_role(bot, db: Database, monkeypatch):
    """ドライラン ON の保存に失敗したら、隔離ロールは変えない（実処置が動く状態を残さない）。"""
    await guild_settings.update_settings(db, GUILD, preset="standard", dry_run=False)
    calls: list[list[str]] = []
    real_apply = setup_cog._apply_draft

    async def flaky_apply(bot_, guild_id, subset, **kwargs):
        calls.append(sorted(subset))
        if "dry_run" in subset:
            raise ValueError("ドライランを保存できませんでした")
        return await real_apply(bot_, guild_id, subset, **kwargs)

    monkeypatch.setattr(setup_apply_adapter, "_apply_draft", flaky_apply)
    guild = _guild(_role(999, name="隔離"))
    draft = {"preset": "standard", "dry_run": True, "quarantine_role_id": 999}

    applied, skipped = await setup_cog._save_draft_partially(bot, guild, draft, actor=_member(administrator=True))

    assert calls[0] == ["dry_run"]
    assert "quarantine_role_id" not in applied
    assert "ドライラン" in skipped["quarantine_role_id"]
    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.quarantine_role_id is None
    assert settings.dry_run is False


async def test_a_non_admin_ai_change_is_not_kept_for_another_admin_to_apply(bot, db: Database):
    """権限のない人の AI の入力を再試行用に残さない（別の管理者の保存で有効にならない）。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    await setup_sessions.create(
        db,
        message_id=55,
        guild_id=GUILD,
        step="dashboard",
        draft={
            "ai_moderation_enabled": True,
            "_settings_base": {"preset": "standard"},
            "_ai_base": {"ai_moderation_enabled": False},
        },
    )
    interaction = SimpleNamespace(
        guild=_guild(),
        user=_member(administrator=False),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 55))

    kept = await setup_sessions.get(db, 55)
    assert kept is not None
    assert "ai_moderation_enabled" not in kept.draft
    # 理由（管理者だけが変更できる）は結果に残す。
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "管理者" in _embed_body(embed)
    # 保存そのものも行われていない。
    assert (await guild_settings.get_settings(db, GUILD)).ai_moderation_enabled is False


async def test_the_save_result_is_sent_before_the_completion_page_is_redrawn(bot, db: Database, monkeypatch):
    """保存の結果を、完了ページの集計（遅くなり得る）の完了待ちにしない。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    await setup_sessions.create(
        db,
        message_id=56,
        guild_id=GUILD,
        step="dashboard",
        draft={"preset": "strict", "_settings_base": {"preset": "standard"}},
    )
    events: list[str] = []

    async def send(**kwargs):
        events.append("result")

    async def redraw(**kwargs):
        events.append("completion")

    # 集計の**開始時点**で記録する（メッセージの編集順だけを見ると、先に集計を待ってから
    # 結果を送る実装でも通ってしまう）。
    from cogs.setup import paging

    real_render = paging.render_page

    async def render_start(bot_, guild_, page, draft):
        events.append("completion-start")
        return await real_render(bot_, guild_, page, draft)

    # 完了処理は循環 import を避けて実行時に paging を取り込む。bot フィクスチャは
    # 拡張を読み直すため、いまの sys.modules にあるモジュールへ差し替える。
    import importlib

    monkeypatch.setattr(importlib.import_module("cogs.setup.paging"), "render_page", render_start)
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=send),
        edit_original_response=redraw,
    )

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 56))

    assert events[0] == "result"
    assert events.index("completion-start") > events.index("result")
    assert events[:2] == ["result", "completion-start"]


async def test_a_held_quarantine_role_does_not_block_the_other_roles(bot, db: Database):
    """個別に保留にした隔離ロールの重なりで、保存できる他のロールまで止めない。"""
    await guild_settings.update_settings(db, GUILD, preset="standard", quarantine_role_id=100)
    above = _role(200, name="Bot以上", position=55)
    current_quarantine = _role(100, name="隔離")
    admin_role = _role(300, name="管理者")
    guild = _guild(above, current_quarantine, admin_role)
    base = {"quarantine_role_id": 100, "admin_role_ids": [], "exempt_role_ids": []}
    draft = {
        "quarantine_role_id": 200,  # Bot より上なので単独で保留になる
        "admin_role_ids": [300],
        "exempt_role_ids": [100],  # 現在のまま残る隔離ロールと重なる
        "_settings_base": base,
    }

    applied, skipped = await setup_cog._save_draft_partially(
        bot, guild, draft, actor=_member(administrator=True), base=base
    )

    # 隔離と除外は保留、管理者ロールだけは保存できる。
    assert "quarantine_role_id" in skipped
    assert "exempt_role_ids" in skipped
    assert applied == ["admin_role_ids"]
    assert (await guild_settings.get_settings(db, GUILD)).admin_role_ids == [300]


async def test_reverting_a_held_item_to_the_current_value_clears_its_reason(bot, db: Database):
    """保留になった項目を選び直して現在の値に戻したら、その古い理由だけを消す。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard", log_channel_id=10)
    await setup_state.set_blocked(db, GUILD, {"log_channel_id": "公開チャンネルは使えません。"})
    await setup_sessions.create(
        db,
        message_id=58,
        guild_id=GUILD,
        step="dashboard",
        draft={
            "log_channel_id": 10,  # 現在の値に選び直した
            "_settings_base": {"preset": "standard", "log_channel_id": 10},
            setup_cog.RETRY_KEYS_KEY: ["log_channel_id"],
            # 「選び直した」印（画面のセレクトが入れる）。
            setup_cog.EDITED_KEYS_KEY: ["log_channel_id"],
        },
    )
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 58))

    assert await setup_state.list_blocked(db, GUILD) == {}


async def test_a_held_ai_reason_is_not_cleared_by_an_untouched_dashboard_save(bot, db: Database):
    """触っていない AI の保留理由を、プリセット編集を開いて保存しただけで消さない（Cue/CodeRabbit の指摘）。

    非管理者の AI 変更は入力値を捨てるが、保留の印は残る。`_goto()` は下書きに現在値を
    補うため、「現在と同じ」だけを根拠にすると、AI に触れていない保存で理由が消えてしまう。
    """
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard", log_channel_id=10)
    await setup_state.set_blocked(
        db, GUILD, {"ai_moderation_enabled": "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。"}
    )
    settings = await guild_settings.get_settings(db, GUILD)
    base = {key: getattr(settings, key) for key in setup_cog._BASE_KEYS}
    await setup_sessions.create(
        db,
        message_id=61,
        guild_id=GUILD,
        step="dashboard",
        draft={
            # `_goto()` が補った状態（現在値のまま）で、AI の項目は触っていない。
            "preset": "standard",
            "log_channel_id": 10,
            "ai_moderation_enabled": False,
            "_settings_base": base,
            setup_cog.RETRY_KEYS_KEY: ["ai_moderation_enabled"],
        },
    )
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 61))

    # 押していない AI の保留理由は残る。
    assert "ai_moderation_enabled" in await setup_state.list_blocked(db, GUILD)


async def test_reselecting_an_ai_item_on_its_screen_clears_the_reason(bot, db: Database):
    """AI の画面で明示的に選んだ項目は、現在の値に戻せばその保留理由を消す。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    await setup_state.set_blocked(
        db, GUILD, {"ai_dry_run": "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。"}
    )
    settings = await guild_settings.get_settings(db, GUILD)
    base = {key: getattr(settings, key) for key in setup_cog._BASE_KEYS}
    await setup_sessions.create(
        db,
        message_id=62,
        guild_id=GUILD,
        step="dashboard",
        draft={
            "preset": "standard",
            "ai_dry_run": settings.ai_dry_run,  # 現在の値に選び直した
            "_settings_base": base,
            setup_cog.RETRY_KEYS_KEY: ["ai_dry_run"],
            setup_cog.EDITED_KEYS_KEY: ["ai_dry_run"],
        },
    )
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, await setup_sessions.get(db, 62))

    assert "ai_dry_run" not in await setup_state.list_blocked(db, GUILD)


async def test_the_wizard_records_the_items_the_operator_selected(monkeypatch):
    """画面のセレクトは、選んだ項目を「選び直した」として下書きに控える。"""
    captured: dict[str, object] = {}

    async def fake_update(db, message_id, *, step=None, draft=None):
        captured["draft"] = draft
        return SimpleNamespace(message_id=message_id, draft={**(draft or {})}, step=step)

    monkeypatch.setattr(views_wizard, "ensure_setup_operator", AsyncMock(return_value=True))
    monkeypatch.setattr(setup_cog.setup_sessions, "update", fake_update)
    monkeypatch.setattr(
        views_wizard,
        "_load_session",
        AsyncMock(return_value=SimpleNamespace(message_id=1, draft={"preset": "standard"})),
    )
    view = setup_cog.Step1View(bot=MagicMock(), preset="standard")
    interaction = SimpleNamespace(
        guild=_guild(),
        user=_member(administrator=True),
        response=SimpleNamespace(edit_message=AsyncMock()),
    )

    await view._apply_preset(interaction, "strict")

    draft = captured["draft"]
    assert draft["preset"] == "strict"
    assert draft[setup_cog.EDITED_KEYS_KEY] == ["preset"]


async def test_quarantine_select_explains_when_the_settings_cannot_be_read(monkeypatch):
    """設定を読めないときに、隔離ロールの選択が無言の失敗にならない。"""
    view = setup_cog.Step4View(bot=MagicMock())
    view.quarantine_select._values = [SimpleNamespace(id=100)]
    guild = _guild(_role(100, name="隔離"))
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )
    monkeypatch.setattr(views_wizard, "ensure_setup_operator", AsyncMock(return_value=True))
    monkeypatch.setattr(
        views_wizard,
        "_load_session",
        AsyncMock(return_value=SimpleNamespace(message_id=1, draft={})),
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(setup_validation, "get_settings", boom)

    await view._on_select(interaction)

    interaction.response.send_message.assert_awaited_once()
    assert "読み込めませんでした" in interaction.response.send_message.await_args.kwargs["embed"].description


def test_result_embed_does_not_promise_a_retry_that_cannot_happen():
    """再試行用の下書きを失ったら「次に保存すれば自動で直る」と言わない。"""
    embed = setup_cog.partial_result_embed(
        ["preset"],
        {"quarantine_role_id": "ロールがありません。"},
        pending_assets=[{"kind": setup_state.KIND_LOG_CHANNEL, "asset_id": 1}],
        retry_draft_lost=True,
    )

    body = _embed_body(embed)
    assert "次に設定を保存するときに、自動で記録し直します" not in body
    assert "記録待ちが 1 件あり" in body


async def test_a_second_finish_does_not_save_the_stale_draft_over_a_newer_change(bot, db: Database):
    """完了操作の二重押下で、古い下書きがその間の別の管理者の変更を巻き戻さない。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    await setup_sessions.create(
        db,
        message_id=63,
        guild_id=GUILD,
        step="dashboard",
        draft={"preset": "strict", "_settings_base": {"preset": "standard"}},
    )
    stale = await setup_sessions.get(db, 63)
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3

    def _interaction() -> SimpleNamespace:
        return SimpleNamespace(
            guild=guild,
            user=_member(administrator=True),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

    first = _interaction()
    await setup_cog._finish_setup(first, bot, stale)
    assert (await guild_settings.get_settings(db, GUILD)).preset == "strict"
    assert await setup_sessions.get(db, 63) is None  # 1 回目で完了している

    # その間に、別の管理者が別の値へ変える。
    await guild_settings.update_settings(db, GUILD, preset="relaxed")

    second = _interaction()
    await setup_cog._finish_setup(second, bot, stale)  # 押し直し（古い下書き）

    # 古い下書き（strict）で巻き戻さない。押した人には保存していないことを伝える。
    assert (await guild_settings.get_settings(db, GUILD)).preset == "relaxed"
    embed = second.followup.send.await_args.kwargs["embed"]
    assert "すでに保存が終わっています" in embed.title
    second.edit_original_response.assert_not_awaited()


async def test_a_finish_with_a_draft_someone_else_changed_is_not_saved(bot, db: Database):
    """ロック待ちの間に別の操作が下書きを書き換えていたら、押したときの内容は保存しない。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    await setup_sessions.create(
        db,
        message_id=64,
        guild_id=GUILD,
        step="dashboard",
        draft={"preset": "strict", "_settings_base": {"preset": "standard"}},
    )
    stale = await setup_sessions.get(db, 64)
    # 別の操作（別の管理者の編集中）が下書きだけ書き換える（まだ完了は押していない）。
    await setup_sessions.update(db, 64, draft={"preset": "relaxed"})
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, stale)

    # 押したときに見えていた内容でも、書き換わった下書きでも保存しない。
    assert (await guild_settings.get_settings(db, GUILD)).preset == "standard"
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "ほかの操作でこの画面の設定が変わりました" in embed.title
    interaction.edit_original_response.assert_not_awaited()


async def test_a_finish_that_cannot_reread_the_session_reports_it(bot, db: Database, monkeypatch):
    """セッションの読み直しが失敗しても、defer 済みの無反応にしない。"""
    from services import setup_sessions

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    await setup_sessions.create(db, message_id=65, guild_id=GUILD, step="dashboard", draft={"preset": "strict"})
    session = await setup_sessions.get(db, 65)
    monkeypatch.setattr(setup_sessions, "get", boom)
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, session)

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "保存できませんでした" in embed.title
    interaction.edit_original_response.assert_not_awaited()


async def test_a_draft_changed_during_the_save_is_kept_not_deleted(bot, db: Database, monkeypatch):
    """保存の途中でほかの操作が下書きを書き換えたら、その入力を消さない（Kilo の指摘）。"""
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard")
    await setup_sessions.create(
        db,
        message_id=66,
        guild_id=GUILD,
        step="dashboard",
        draft={"preset": "strict", "_settings_base": {"preset": "standard"}},
    )
    session = await setup_sessions.get(db, 66)
    real_apply = setup_cog._apply_draft

    async def apply_then_other_admin_writes(bot_, guild_id, subset, **kwargs):
        # 保存の途中（await の間）に、別の管理者が同じ画面の下書きを書き換える。
        await setup_sessions.update(db, 66, draft={"preset": "relaxed"})
        return await real_apply(bot_, guild_id, subset, **kwargs)

    monkeypatch.setattr(setup_apply_adapter, "_apply_draft", apply_then_other_admin_writes)
    guild = _guild()
    guild.name = "テスト"
    guild.member_count = 3
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, session)

    # 保存自体は済んでいる。
    assert (await guild_settings.get_settings(db, GUILD)).preset == "strict"
    # 書き換えた人の下書きは残す（消さない）。
    kept = await setup_sessions.get(db, 66)
    assert kept is not None and kept.draft["preset"] == "relaxed"
    embed = interaction.followup.send.await_args.kwargs["embed"]
    body = "\n".join(field.value for field in embed.fields) if embed.fields else (embed.description or "")
    assert "その入力は消さずに残しています" in body


async def test_a_failed_retry_draft_keeps_another_admins_newer_draft(bot, db: Database, monkeypatch):
    """再試行用の下書きの置き換えが失敗しても、その間に別の管理者が書いた下書きは消さない。

    （例外経路で消すのは、こちらが読み込んだままの下書きだけ。比較は同じトランザクションで行う。）
    """
    from services import setup_sessions

    await guild_settings.update_settings(db, GUILD, preset="standard", quarantine_role_id=100)
    guild = _guild(_role(200, name="Bot以上", position=55), _role(100, name="隔離"))
    await setup_sessions.create(
        db,
        message_id=67,
        guild_id=GUILD,
        step="dashboard",
        draft={
            "quarantine_role_id": 200,  # Bot より上なので保留になる
            "_settings_base": {"preset": "standard", "quarantine_role_id": 100},
        },
    )
    session = await setup_sessions.get(db, 67)
    real_replace = setup_sessions.replace_draft

    async def replace_after_other_admin_writes(db_, message_id, **kwargs):
        # 置き換えの直前に別の管理者が下書きを書き換える。
        await setup_sessions.update(db_, message_id, draft={"preset": "relaxed"})
        return await real_replace(db_, message_id, **kwargs)

    monkeypatch.setattr(setup_sessions, "replace_draft", replace_after_other_admin_writes)
    interaction = SimpleNamespace(
        guild=guild,
        user=_member(administrator=True),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    await setup_cog._finish_setup(interaction, bot, session)

    kept = await setup_sessions.get(db, 67)
    assert kept is not None and kept.draft.get("preset") == "relaxed"
