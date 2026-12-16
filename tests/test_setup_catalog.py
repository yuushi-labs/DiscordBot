from __future__ import annotations

from services import setup_catalog, setup_preflight

BITS = setup_preflight.PERMISSION_BITS
ADMIN = BITS["administrator"]
LOG_CHANNEL = 10
BOT_TOP = 10


def _bits(*names: str) -> int:
    total = 0
    for name in names:
        total |= BITS[name]
    return total


CORE_BITS = _bits(*setup_preflight.CORE_BOT_PERMISSIONS)
ALL_BITS = CORE_BITS | _bits(*setup_catalog.tracked_permissions())


def _snapshot(**overrides):
    base: dict = {
        "guild_id": 1,
        "settings": {
            "exists": True,
            "preset": "standard",
            "dry_run": True,
            "log_channel_id": LOG_CHANNEL,
            "admin_role_ids": [2],
            "exempt_role_ids": [],
            "quarantine_role_id": None,
        },
        "features": {},
        "roles": [
            {"id": 2, "name": "管理者", "position": 20, "managed": False, "permissions": 0, "is_default": False},
        ],
        "channels": [
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True},
        ],
        "bot_permissions": ALL_BITS,
        "bot_top_role_position": BOT_TOP,
    }
    base.update(overrides)
    return setup_catalog.build_snapshot(**base)


def _status(snapshot, key: str):
    checklist = setup_catalog.build_checklist(snapshot)
    return next(item for item in checklist.items if item.key == key)


# --------------------------------------------------------------------------- #
# 完了の定義（未設定と意図的OFF を混ぜない）
# --------------------------------------------------------------------------- #
def test_never_configured_optional_feature_is_unset():
    snapshot = _snapshot(features={"logging": {"configured": False, "enabled": False, "log_channel_id": None}})
    item = _status(snapshot, "audit_log")
    assert item.status is setup_catalog.FeatureStatus.UNSET
    assert item.status is not setup_catalog.FeatureStatus.OFF


def test_configured_but_disabled_feature_is_intentionally_off():
    snapshot = _snapshot(features={"logging": {"configured": True, "enabled": False, "log_channel_id": LOG_CHANNEL}})
    item = _status(snapshot, "audit_log")
    assert item.status is setup_catalog.FeatureStatus.OFF
    assert "OFF" in item.detail


def test_unset_and_off_are_counted_separately():
    snapshot = _snapshot(
        features={
            "logging": {"configured": False, "enabled": False},
            "levels": {"configured": True, "enabled": False},
        }
    )
    checklist = setup_catalog.build_checklist(snapshot)
    counts = checklist.counts()
    assert counts[setup_catalog.FeatureStatus.UNSET] >= 5
    # 隔離ロール（Step 4 でスキップ）とレベル（設定済みで OFF）の 2 件。
    assert counts[setup_catalog.FeatureStatus.OFF] == 2
    # 「未設定」と「意図的OFF」は別の数として出る（混ざらない）。
    assert counts[setup_catalog.FeatureStatus.UNSET] != counts[setup_catalog.FeatureStatus.OFF]


def test_guild_flag_without_history_is_not_called_intentionally_off():
    """AI 監視はギルド設定のフラグだけを持ち、機能自身の保存履歴が無い。

    履歴が無いことを「OFF にした」と読み替えず、未設定のままにする（完了の定義）。
    """
    snapshot = _snapshot(settings={"exists": True, "preset": "standard", "ai_moderation_enabled": False})
    item = _status(snapshot, "ai_moderation")
    assert item.status is setup_catalog.FeatureStatus.UNSET


def test_quarantine_skipped_in_wizard_is_intentionally_off():
    skipped = _snapshot(settings={"exists": True, "preset": "standard", "quarantine_role_id": None})
    assert _status(skipped, "quarantine").status is setup_catalog.FeatureStatus.OFF
    never_ran = _snapshot(settings=None)
    assert _status(never_ran, "quarantine").status is setup_catalog.FeatureStatus.UNSET


# --------------------------------------------------------------------------- #
# 必須の完了
# --------------------------------------------------------------------------- #
def test_required_features_are_marked_and_summarised():
    snapshot = _snapshot()
    checklist = setup_catalog.build_checklist(snapshot)
    required = {item.key for item in checklist.required_items}
    assert required == {"antispam", "log_channel", "mod_roles"}
    assert all(item.required for item in checklist.required_items)
    assert checklist.required_remaining == ()
    assert checklist.summary().startswith("必須 3/3 完了")


def test_missing_required_features_are_reported_as_remaining():
    snapshot = _snapshot(settings={"exists": True, "preset": "standard", "log_channel_id": None, "admin_role_ids": []})
    checklist = setup_catalog.build_checklist(snapshot)
    remaining = {item.key for item in checklist.required_remaining}
    assert remaining == {"log_channel", "mod_roles"}
    assert "必須 1/3 完了" in checklist.summary()


def test_setup_not_run_yet_marks_required_items_unset():
    snapshot = _snapshot(settings=None, bot_permissions=ALL_BITS)
    checklist = setup_catalog.build_checklist(snapshot)
    assert {item.key for item in checklist.required_remaining} == {"antispam", "log_channel", "mod_roles"}
    assert all(item.status is setup_catalog.FeatureStatus.UNSET for item in checklist.required_remaining)


# --------------------------------------------------------------------------- #
# 権限不足と要手動対応（プリフライトとの突き合わせ）
# --------------------------------------------------------------------------- #
def test_missing_bot_permission_marks_the_feature():
    snapshot = _snapshot(bot_permissions=ALL_BITS & ~BITS["send_messages"])
    item = _status(snapshot, "log_channel")
    assert item.status is setup_catalog.FeatureStatus.MISSING_PERMISSION
    assert "「メッセージを送信」" in item.reason


def test_missing_permission_does_not_turn_off_feature_into_permission_error():
    """意図的に OFF の機能は、ON にするまで権限を要求しない（状態は OFF のまま）。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["manage_roles"],
        features={"levels": {"configured": True, "enabled": False, "reward_role_ids": [6]}},
        roles=[{"id": 6, "name": "報酬", "position": 4, "managed": False, "permissions": 0, "is_default": False}],
    )
    item = _status(snapshot, "levels")
    assert item.status is setup_catalog.FeatureStatus.OFF
    assert "ロールの管理" in item.reason


def test_missing_permission_keeps_unset_optional_feature_unset():
    """未設定の任意機能は「権限不足」にしない（必須の不足と混ざって見えるため）。理由だけ添える。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["manage_channels"],
        features={"tempvoice": {"configured": False, "enabled": False}},
    )
    item = _status(snapshot, "tempvoice")
    assert item.status is setup_catalog.FeatureStatus.UNSET
    assert "チャンネルの管理" in item.reason


def test_role_management_is_not_required_without_role_assignment():
    """ウェルカムのメッセージだけ・XP の記録だけのギルドに「ロールの管理」を要求しない。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["manage_roles"],
        features={
            "welcome": {"configured": True, "enabled": True, "channel_id": 11, "auto_role_ids": []},
            "levels": {"configured": True, "enabled": True, "reward_role_ids": []},
        },
        channels=[
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True},
            {"id": 11, "name": "welcome", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    checklist = setup_catalog.build_checklist(snapshot)
    by_key = {item.key: item for item in checklist.items}
    assert by_key["welcome"].status is setup_catalog.FeatureStatus.COMPLETE
    assert by_key["levels"].status is setup_catalog.FeatureStatus.COMPLETE
    assert "ロールの管理" not in by_key["welcome"].reason
    assert "ロールの管理" not in by_key["levels"].reason


def test_enabled_feature_with_missing_permission_is_a_permission_gap():
    """ON なのに権限が無い（＝いま動かない）機能は「権限不足」として出す。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["manage_roles"],
        features={
            "verify": {
                "configured": True,
                "enabled": True,
                "posted": True,
                "verified_role_id": 8,
            }
        },
        roles=[{"id": 8, "name": "認証済み", "position": 2, "managed": False, "permissions": 0, "is_default": False}],
    )
    item = _status(snapshot, "verify")
    assert item.status is setup_catalog.FeatureStatus.MISSING_PERMISSION
    assert "ロールの管理" in item.reason


def test_public_log_channel_is_a_manual_action():
    snapshot = _snapshot(
        channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": False, "bot_can_send": True}]
    )
    item = _status(snapshot, "log_channel")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "公開チャンネル" in item.reason


def test_quarantine_role_above_bot_is_a_manual_action():
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "quarantine_role_id": 5},
        roles=[
            {"id": 5, "name": "隔離", "position": BOT_TOP + 1, "managed": False, "permissions": 0, "is_default": False},
        ],
    )
    item = _status(snapshot, "quarantine")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "Bot の最上位ロール以上" in item.reason


def test_preflight_warnings_are_kept_on_the_checklist():
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "admin_role_ids": [2]},
        roles=[
            {
                "id": 2,
                "name": "管理者",
                "position": BOT_TOP + 1,
                "managed": False,
                "permissions": 0,
                "is_default": False,
            },
        ],
    )
    checklist = setup_catalog.build_checklist(snapshot)
    assert checklist.preflight.warnings
    assert "実行できません" in checklist.preflight.warnings[0]


def test_enabled_audit_log_without_channel_is_a_manual_action():
    snapshot = _snapshot(
        features={"logging": {"configured": True, "enabled": True, "log_channel_id": None, "retention_days": 14}}
    )
    item = _status(snapshot, "audit_log")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "送信先が未設定" in item.reason


def test_deleted_moderator_roles_are_a_manual_action():
    """実在しないロールだけを管理者/Mod に指定していても「完了」にしない。"""
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "admin_role_ids": [999]},
    )
    item = _status(snapshot, "mod_roles")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "見つかりません" in item.reason


def test_deleted_exempt_roles_are_a_manual_action():
    """除外ロールに削除済みのロールが残っていても「完了」にしない（詳細と状態を食い違わせない）。"""
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "admin_role_ids": [2], "exempt_role_ids": [777]},
    )
    item = _status(snapshot, "mod_roles")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "除外ロールのうち 1 件" in item.reason


def test_unreadable_tickets_and_announce_are_not_shown_as_unset():
    """チケット・定期アナウンスを読めなかったときは「未設定」ではなく「読み取れませんでした」にする。"""
    snapshot = _snapshot(features={"tickets": {"unknown": True}, "announce": {"unknown": True}})
    for key in ("tickets", "announce"):
        item = _status(snapshot, key)
        assert item.status is setup_catalog.FeatureStatus.MANUAL, key
        assert "読み取れませんでした" in item.detail, key


def test_blocked_reason_keeps_the_evaluator_reason():
    """残留理由（保存できなかった）を、評価器の理由を消さずに併記する。"""
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "admin_role_ids": []},
        blocked={"admin_role_ids": "権限が足りません。"},
    )
    item = _status(snapshot, "mod_roles")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "Step 3" in item.reason
    assert "前回の保存で適用できませんでした" in item.reason
    assert "権限が足りません" in item.reason


def test_deleted_welcome_channel_is_a_manual_action():
    snapshot = _snapshot(
        features={"welcome": {"configured": True, "enabled": True, "channel_id": 555, "auto_role_ids": []}},
        channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True}],
    )
    item = _status(snapshot, "welcome")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "見つかりません" in item.reason


def test_channel_problem_does_not_relabel_a_feature_that_is_off():
    """意図的に OFF の機能は、ログチャンネルの問題で「要手動対応」に変えない（理由だけ添える）。"""
    snapshot = _snapshot(
        features={"logging": {"configured": True, "enabled": False, "log_channel_id": LOG_CHANNEL}},
        channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "audit_log")
    assert item.status is setup_catalog.FeatureStatus.OFF
    assert "公開チャンネル" in item.reason


def test_reason_of_the_evaluator_is_kept_when_a_permission_is_missing():
    """権限不足の文面で、評価器が出した理由（通知先が未設定）を消さない。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["send_messages"],
        features={"welcome": {"configured": True, "enabled": True, "channel_id": None, "auto_role_ids": []}},
    )
    item = _status(snapshot, "welcome")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "通知先が未設定" in item.reason
    assert "メッセージを送信" in item.reason


def test_unreadable_config_is_not_shown_as_unset():
    """設定を読めなかった機能を「一度も設定していない」と混ぜない。"""
    snapshot = _snapshot(features={"backup": {"unknown": True}})
    item = _status(snapshot, "backup")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "読み取れませんでした" in item.detail


def test_backup_auto_enabled_without_a_snapshot_explains_the_wait():
    snapshot = _snapshot(features={"backup": {"configured": True, "auto_enabled": True, "count": 0}})
    item = _status(snapshot, "backup")
    assert item.status is setup_catalog.FeatureStatus.UNSET
    assert "最初の自動保存を待っています" in item.detail


# --------------------------------------------------------------------------- #
# 保存できなかった理由（部分適用の理由残留）
# --------------------------------------------------------------------------- #
def test_blocked_reason_is_shown_as_manual_action():
    snapshot = _snapshot(blocked={"log_channel_id": "このチャンネルは公開のため使えません。"})
    item = _status(snapshot, "log_channel")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "前回の保存で適用できませんでした" in item.reason
    assert "公開のため使えません" in item.reason


def test_blocked_reason_is_mapped_to_the_feature_of_each_item():
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "admin_role_ids": [2]},
        blocked={
            "admin_role_ids": "ロールが見つかりません。",
            "ai_out_threshold": "しきい値が不正です。",
        },
    )
    checklist = setup_catalog.build_checklist(snapshot)
    by_key = {item.key: item for item in checklist.items}
    assert "ロールが見つかりません" in by_key["mod_roles"].reason
    assert "しきい値が不正です" in by_key["ai_moderation"].reason


# --------------------------------------------------------------------------- #
# 各機能の完了判定
# --------------------------------------------------------------------------- #
def test_enabled_features_are_complete():
    snapshot = _snapshot(
        settings={
            "exists": True,
            "preset": "strict",
            "dry_run": False,
            "log_channel_id": LOG_CHANNEL,
            "admin_role_ids": [2],
            "quarantine_role_id": 5,
            "ai_moderation_enabled": True,
            "ai_dry_run": False,
            "anti_bot_add_enabled": True,
        },
        features={
            "logging": {"configured": True, "enabled": True, "log_channel_id": LOG_CHANNEL, "retention_days": 7},
            "levels": {"configured": True, "enabled": True, "reward_role_ids": [6]},
            "welcome": {"configured": True, "enabled": True, "channel_id": 11, "auto_role_ids": [7]},
            "verify": {
                "configured": True,
                "enabled": True,
                "posted": True,
                "mode": "math",
                "verified_role_id": 8,
            },
            "tempvoice": {"configured": True, "enabled": True, "hub_channel_id": 12},
            "starboard": {"configured": True, "enabled": True, "board_channel_id": 13, "allowed_channels": 1},
            "sticky": {"configured": True, "enabled": True, "count": 2},
            "backup": {"configured": True, "auto_enabled": True, "count": 3},
            "tickets": {"panels": 1},
            "announce": {"total": 2, "enabled": 1},
        },
        roles=[
            {"id": 2, "name": "管理者", "position": 20, "managed": False, "permissions": 0, "is_default": False},
            {"id": 5, "name": "隔離", "position": 5, "managed": False, "permissions": 0, "is_default": False},
            {"id": 6, "name": "報酬", "position": 4, "managed": False, "permissions": 0, "is_default": False},
            {"id": 7, "name": "自動", "position": 3, "managed": False, "permissions": 0, "is_default": False},
            {"id": 8, "name": "認証済み", "position": 2, "managed": False, "permissions": 0, "is_default": False},
        ],
        channels=[
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True},
            {"id": 11, "name": "welcome", "type": "text", "private": False, "bot_can_send": True},
            {"id": 12, "name": "hub", "type": "voice", "private": False, "bot_can_send": False},
            {"id": 13, "name": "starboard", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    checklist = setup_catalog.build_checklist(snapshot)
    not_complete = {
        item.key: item for item in checklist.items if item.status is not setup_catalog.FeatureStatus.COMPLETE
    }
    assert not_complete == {}
    assert "本番" in next(item for item in checklist.items if item.key == "antispam").detail


def test_enabled_but_unfinished_features_are_manual_actions():
    snapshot = _snapshot(
        features={
            "welcome": {"configured": True, "enabled": True, "channel_id": None, "auto_role_ids": []},
            "verify": {"configured": True, "enabled": True, "posted": False, "verified_role_id": 8},
            "tempvoice": {"configured": True, "enabled": True, "hub_channel_id": None},
            "starboard": {"configured": True, "enabled": True, "board_channel_id": None, "allowed_channels": 1},
            "sticky": {"configured": True, "enabled": True, "count": 0},
        },
        roles=[{"id": 8, "name": "認証済み", "position": 2, "managed": False, "permissions": 0, "is_default": False}],
    )
    checklist = setup_catalog.build_checklist(snapshot)
    by_key = {item.key: item for item in checklist.items}
    for key in ("welcome", "verify", "tempvoice", "starboard", "sticky"):
        assert by_key[key].status is setup_catalog.FeatureStatus.MANUAL, key
        assert by_key[key].reason


def test_sticky_off_with_registrations_is_intentionally_off():
    """OFF にした固定メッセージは、登録が残っていても「完了」にしない。"""
    snapshot = _snapshot(features={"sticky": {"configured": True, "enabled": False, "count": 3}})
    item = _status(snapshot, "sticky")
    assert item.status is setup_catalog.FeatureStatus.OFF
    assert "登録 3 件" in item.detail


def test_sticky_on_without_registrations_is_a_manual_action():
    snapshot = _snapshot(features={"sticky": {"configured": True, "enabled": True, "count": 0}})
    assert _status(snapshot, "sticky").status is setup_catalog.FeatureStatus.MANUAL


def test_starboard_on_without_sources_is_a_manual_action():
    """転載元が 1 つも許可されていないと、リアクションを集めても転載されない。"""
    snapshot = _snapshot(
        features={"starboard": {"configured": True, "enabled": True, "board_channel_id": 13, "allowed_channels": 0}},
        channels=[{"id": 13, "name": "starboard", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "starboard")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "転載元" in item.reason


def test_tempvoice_hub_must_still_exist_as_a_voice_channel():
    snapshot = _snapshot(
        features={"tempvoice": {"configured": True, "enabled": True, "hub_channel_id": 55}},
        channels=[{"id": 55, "name": "消えたハブ", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "tempvoice")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "ボイスチャンネル" in item.reason

    missing = _snapshot(features={"tempvoice": {"configured": True, "enabled": True, "hub_channel_id": 56}})
    assert _status(missing, "tempvoice").status is setup_catalog.FeatureStatus.MANUAL
    assert "見つかりません" in _status(missing, "tempvoice").reason


def test_tempvoice_deleted_configuration_is_unset():
    """`/tempvoice delete` で消した設定は「意図的OFF」ではなく「未設定」。"""
    snapshot = _snapshot(features={"tempvoice": {"configured": False, "enabled": False}})
    assert _status(snapshot, "tempvoice").status is setup_catalog.FeatureStatus.UNSET


def test_announcements_all_off_is_intentionally_off():
    snapshot = _snapshot(features={"announce": {"total": 2, "enabled": 0}})
    assert _status(snapshot, "announce").status is setup_catalog.FeatureStatus.OFF


def test_by_category_covers_every_item_exactly_once():
    checklist = setup_catalog.build_checklist(_snapshot())
    grouped = [item.key for items in checklist.by_category().values() for item in items]
    assert sorted(grouped) == sorted(item.key for item in setup_catalog.CATALOG)
    assert set(checklist.by_category()) <= set(setup_catalog.CATEGORY_ORDER)


def test_status_and_requirement_labels_are_japanese():
    checklist = setup_catalog.build_checklist(_snapshot())
    for item in checklist.items:
        assert item.status_label
        assert item.requirement_label in {"必須", "任意"}
        assert item.spec.setup_hint


# --------------------------------------------------------------------------- #
# レビュー指摘（CodeRabbit 28 件）の回帰: ON の機能は「いま動くか」まで見る
# --------------------------------------------------------------------------- #
def test_ai_enabled_without_a_key_is_a_manual_action():
    """ギルド設定が ON でも、実行環境に AI の鍵が無ければ完了にしない。"""
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "ai_moderation_enabled": True},
        features={"ai": {"available": False}},
    )
    item = _status(snapshot, "ai_moderation")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "API キー" in item.reason


def test_ai_enabled_with_a_key_is_complete():
    snapshot = _snapshot(
        settings={"exists": True, "preset": "standard", "ai_moderation_enabled": True},
        features={"ai": {"available": True}},
    )
    assert _status(snapshot, "ai_moderation").status is setup_catalog.FeatureStatus.COMPLETE


def test_verify_panel_in_a_deleted_channel_is_a_manual_action():
    snapshot = _snapshot(
        features={
            "verify": {
                "configured": True,
                "enabled": True,
                "posted": True,
                "posted_channel_id": 99,
                "verified_role_id": 8,
            }
        },
        roles=[{"id": 8, "name": "認証済み", "position": 2, "managed": False, "permissions": 0, "is_default": False}],
    )
    item = _status(snapshot, "verify")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "/verify publish" in item.reason


def test_verify_panel_whose_message_is_gone_is_a_manual_action():
    snapshot = _snapshot(
        features={
            "verify": {
                "configured": True,
                "enabled": True,
                "posted": True,
                "posted_channel_id": LOG_CHANNEL,
                "posted_present": False,
                "verified_role_id": 8,
            }
        },
        roles=[{"id": 8, "name": "認証済み", "position": 2, "managed": False, "permissions": 0, "is_default": False}],
    )
    item = _status(snapshot, "verify")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "投稿が見つかりません" in item.reason


def test_verify_panel_presence_is_unknown_when_it_cannot_be_checked():
    """確認できなかった（`None`）場合は削除と決めつけず、確認できなかったことを伝える。"""
    snapshot = _snapshot(
        features={
            "verify": {
                "configured": True,
                "enabled": True,
                "posted": True,
                "posted_channel_id": LOG_CHANNEL,
                "posted_present": None,
                "verified_role_id": 8,
            }
        },
        roles=[{"id": 8, "name": "認証済み", "position": 2, "managed": False, "permissions": 0, "is_default": False}],
    )
    item = _status(snapshot, "verify")
    assert item.status is setup_catalog.FeatureStatus.COMPLETE
    assert "確認できませんでした" in item.reason


def test_ticket_panels_in_a_deleted_channel_are_a_manual_action():
    snapshot = _snapshot(features={"tickets": {"panels": 1, "panel_channel_ids": [99]}})
    item = _status(snapshot, "tickets")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "/ticket panel" in item.reason


def test_ticket_panel_with_a_live_channel_is_complete():
    snapshot = _snapshot(features={"tickets": {"panels": 1, "panel_channel_ids": [LOG_CHANNEL]}})
    assert _status(snapshot, "tickets").status is setup_catalog.FeatureStatus.COMPLETE


def test_announce_without_a_usable_channel_is_a_manual_action():
    snapshot = _snapshot(features={"announce": {"total": 1, "enabled": 1, "enabled_channel_ids": [99]}})
    item = _status(snapshot, "announce")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "/announce edit" in item.reason


def test_announce_with_one_usable_channel_stays_complete_with_a_reason():
    snapshot = _snapshot(features={"announce": {"total": 2, "enabled": 2, "enabled_channel_ids": [99, LOG_CHANNEL]}})
    item = _status(snapshot, "announce")
    assert item.status is setup_catalog.FeatureStatus.COMPLETE
    assert "1 件の投稿先が使えない" in item.reason


def test_starboard_with_no_usable_source_is_a_manual_action():
    """許可した転載元が削除・非公開なら、許可行が残っていても完了にしない。"""
    snapshot = _snapshot(
        features={
            "starboard": {
                "configured": True,
                "enabled": True,
                "board_channel_id": 13,
                "allowed_channels": 1,
                "allowed_channel_ids": [99],
            }
        },
        channels=[
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True},
            {"id": 13, "name": "starboard", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    item = _status(snapshot, "starboard")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "転載元" in item.reason


def test_starboard_private_source_is_not_usable():
    snapshot = _snapshot(
        features={
            "starboard": {
                "configured": True,
                "enabled": True,
                "board_channel_id": 13,
                "allowed_channels": 1,
                "allowed_channel_ids": [LOG_CHANNEL],
            }
        },
        channels=[
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True},
            {"id": 13, "name": "starboard", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    assert _status(snapshot, "starboard").status is setup_catalog.FeatureStatus.MANUAL


def test_sticky_with_every_entry_paused_is_a_manual_action():
    snapshot = _snapshot(
        features={"sticky": {"configured": True, "enabled": True, "count": 1, "active": 0, "paused": 1}}
    )
    item = _status(snapshot, "sticky")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "/sticky resume" in item.reason


def test_sticky_with_an_active_entry_is_complete():
    snapshot = _snapshot(
        features={"sticky": {"configured": True, "enabled": True, "count": 2, "active": 1, "paused": 1}}
    )
    assert _status(snapshot, "sticky").status is setup_catalog.FeatureStatus.COMPLETE


def test_welcome_reports_both_missing_channel_and_missing_role():
    """権限不足で戻る前に、設定側の理由をすべて集める。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["manage_roles"],
        features={
            "welcome": {
                "configured": True,
                "enabled": True,
                "channel_id": 11,
                "auto_role_ids": [77],
            }
        },
        channels=[{"id": 11, "name": "welcome", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "welcome")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "自動付与ロールのうち 1 件" in item.reason
    assert "ロールの管理" in item.reason


def test_unreadable_settings_are_not_shown_as_unset():
    snapshot = _snapshot(settings_unknown=True)
    checklist = setup_catalog.build_checklist(snapshot)
    by_key = {item.key: item for item in checklist.items}
    assert by_key["antispam"].status is setup_catalog.FeatureStatus.MANUAL
    assert "ギルド設定を読めませんでした" in by_key["antispam"].detail
    assert any("ギルド設定" in problem for problem in checklist.read_problems)


def test_unreadable_blocked_reasons_are_reported():
    checklist = setup_catalog.build_checklist(_snapshot(blocked_unknown=True, assets_unknown=True))
    text = "／".join(checklist.read_problems)
    assert "保存できなかった理由" in text
    assert "作成したロール・チャンネル" in text


def test_non_decimal_string_ids_are_not_read_as_numbers():
    assert setup_catalog._int("1_2") is None
    assert setup_catalog._int("12") == 12


def test_ticket_panel_whose_message_is_gone_is_a_manual_action():
    snapshot = _snapshot(
        features={"tickets": {"panels": 1, "panel_channel_ids": [LOG_CHANNEL], "panel_present": False}}
    )
    item = _status(snapshot, "tickets")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "投稿が見つかりません" in item.reason


def test_ticket_panel_presence_unknown_keeps_complete_with_a_reason():
    snapshot = _snapshot(features={"tickets": {"panels": 1, "panel_channel_ids": [LOG_CHANNEL], "panel_present": None}})
    item = _status(snapshot, "tickets")
    assert item.status is setup_catalog.FeatureStatus.COMPLETE
    assert "確認できませんでした" in item.reason


def test_starboard_nsfw_source_is_not_usable():
    snapshot = _snapshot(
        features={
            "starboard": {
                "configured": True,
                "enabled": True,
                "board_channel_id": 13,
                "allowed_channels": 1,
                "allowed_channel_ids": [11],
            }
        },
        channels=[
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True},
            {"id": 11, "name": "nsfw", "type": "text", "private": False, "nsfw": True, "bot_can_send": True},
            {"id": 13, "name": "starboard", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    item = _status(snapshot, "starboard")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "転載元" in item.reason


def test_starboard_source_does_not_need_send_permission():
    """転載元は読めればよい（投稿は転載先へ行う）。送信不可で「要手動対応」にしない。"""
    snapshot = _snapshot(
        features={
            "starboard": {
                "configured": True,
                "enabled": True,
                "board_channel_id": 13,
                "allowed_channels": 1,
                "allowed_channel_ids": [11],
            }
        },
        channels=[
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True},
            {"id": 11, "name": "general", "type": "text", "private": False, "bot_can_send": False},
            {"id": 13, "name": "starboard", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    assert _status(snapshot, "starboard").status is setup_catalog.FeatureStatus.COMPLETE


def test_welcome_channel_without_send_permission_is_a_manual_action():
    snapshot = _snapshot(
        features={"welcome": {"configured": True, "enabled": True, "channel_id": 11, "auto_role_ids": []}},
        channels=[{"id": 11, "name": "welcome", "type": "text", "private": False, "bot_can_send": False}],
    )
    item = _status(snapshot, "welcome")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "Bot が通知先に投稿できません" in item.reason


# --------------------------------------------------------------------------- #
# 3 回目のレビュー（CodeRabbit 21 件）の回帰: 実行側が拒否する条件を診断に含める
# --------------------------------------------------------------------------- #
def test_webhook_auto_delete_without_the_permission_is_manual():
    """Webhook の自動削除が ON で「Webhook の管理」が無ければ、実行側は削除できない。"""
    snapshot = _snapshot(
        features={"bot_guard": {}},
        settings={
            "exists": True,
            "preset": "standard",
            "dry_run": True,
            "log_channel_id": LOG_CHANNEL,
            "bot_webhook_guard_enabled": True,
            "webhook_auto_delete_enabled": True,
        },
        bot_permissions=(ALL_BITS & ~BITS["manage_webhooks"]),
    )
    item = _status(snapshot, "bot_guard")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "Webhook の管理" in item.reason


def test_webhook_auto_delete_permission_is_not_required_when_auto_delete_is_off():
    snapshot = _snapshot(
        features={"bot_guard": {}},
        settings={
            "exists": True,
            "preset": "standard",
            "dry_run": True,
            "log_channel_id": LOG_CHANNEL,
            "bot_webhook_guard_enabled": True,
            "webhook_auto_delete_enabled": False,
        },
        bot_permissions=(ALL_BITS & ~BITS["manage_webhooks"]),
    )
    assert _status(snapshot, "bot_guard").status is setup_catalog.FeatureStatus.COMPLETE


def test_removed_tempvoice_category_is_manual_but_unset_category_follows_the_hub():
    feature = {"configured": True, "enabled": True, "hub_channel_id": 50, "panel_channel_id": 51}
    channels = [
        {"id": 50, "name": "ハブ", "type": "voice", "private": True, "bot_can_send": True},
        {"id": 51, "name": "panel", "type": "text", "private": True, "bot_can_send": True},
    ]
    removed = _snapshot(features={"tempvoice": {**feature, "category_id": 77}}, channels=channels)
    item = _status(removed, "tempvoice")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "カテゴリ" in item.reason

    follows_hub = _snapshot(features={"tempvoice": {**feature, "category_id": None}}, channels=channels)
    assert _status(follows_hub, "tempvoice").status is setup_catalog.FeatureStatus.COMPLETE

    wrong_type = _snapshot(
        features={"tempvoice": {**feature, "category_id": 51}},
        channels=[*channels, {"id": 51, "name": "panel", "type": "text", "private": True, "bot_can_send": True}],
    )
    assert _status(wrong_type, "tempvoice").status is setup_catalog.FeatureStatus.MANUAL


def test_starboard_destination_without_send_permission_is_manual():
    snapshot = _snapshot(
        features={
            "starboard": {
                "configured": True,
                "enabled": True,
                "board_channel_id": 60,
                "allowed_channels": 1,
                "allowed_channel_ids": [61],
            }
        },
        channels=[
            {"id": 60, "name": "starboard", "type": "text", "private": False, "bot_can_send": False},
            {"id": 61, "name": "general", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    item = _status(snapshot, "starboard")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "投稿できません" in item.reason


def test_ticket_panels_are_judged_per_panel_not_by_mixing_channels_and_posts():
    """投稿先が使えるパネルと、投稿が残っているパネルが別々なら「完了」にしない。"""
    snapshot = _snapshot(
        features={
            "tickets": {
                "panels": 2,
                "panels_detail": [
                    {"channel_id": 70, "present": False},  # 使えるが投稿が消えている
                    {"channel_id": 71, "present": True},  # 投稿は残っているがチャンネルが無い
                ],
            }
        },
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "tickets")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "投稿が見つかりません" in item.reason


def test_ticket_panel_with_a_usable_channel_and_a_live_post_is_complete():
    snapshot = _snapshot(
        features={"tickets": {"panels": 2, "panels_detail": [{"channel_id": 70, "present": True}]}},
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True}],
    )
    assert _status(snapshot, "tickets").status is setup_catalog.FeatureStatus.COMPLETE


def test_ticket_panel_that_could_not_be_checked_is_not_treated_as_deleted():
    snapshot = _snapshot(
        features={"tickets": {"panels": 1, "panels_detail": [{"channel_id": 70, "present": None}]}},
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "tickets")
    assert item.status is setup_catalog.FeatureStatus.COMPLETE
    assert "確認できませんでした" in item.reason


def test_a_known_ticket_problem_is_not_hidden_by_an_unconfirmed_panel():
    snapshot = _snapshot(
        features={
            "tickets": {
                "panels": 2,
                "panels_detail": [
                    {"channel_id": 70, "present": False},  # 投稿が削除済み（判明している問題）
                    {"channel_id": 71, "present": None},  # 確認できず
                ],
            }
        },
        channels=[
            {"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True},
            {"id": 71, "name": "support", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    item = _status(snapshot, "tickets")

    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "投稿が見つかりません" in item.reason
    assert "確認できませんでした" in item.reason


def test_a_broken_ticket_panel_followed_by_a_live_one_is_a_manual_action():
    """壊れたパネルの**後ろ**に正常なパネルがあっても、壊れた 1 件を見落とさない。"""
    snapshot = _snapshot(
        features={
            "tickets": {
                "panels": 2,
                "panels_detail": [
                    {"channel_id": 70, "present": False},  # 投稿が削除済み
                    {"channel_id": 71, "present": True},  # こちらは残っている
                ],
            }
        },
        channels=[
            {"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True},
            {"id": 71, "name": "support", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    item = _status(snapshot, "tickets")

    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "投稿が見つかりません" in item.reason


def test_a_live_ticket_panel_followed_by_a_broken_one_is_a_manual_action():
    """正常なパネルの**後ろ**に壊れたパネルがあっても、「完了」にしない（早期 return の回帰）。"""
    snapshot = _snapshot(
        features={
            "tickets": {
                "panels": 2,
                "panels_detail": [
                    {"channel_id": 70, "present": True},  # 先頭は正常
                    {"channel_id": 71, "present": False},  # 後ろの投稿が削除済み
                ],
            }
        },
        channels=[
            {"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True},
            {"id": 71, "name": "support", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    item = _status(snapshot, "tickets")

    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "投稿が見つかりません" in item.reason


def test_a_live_ticket_panel_followed_by_a_missing_channel_is_a_manual_action():
    """正常なパネルの後ろにチャンネルごと消えたパネルがあっても、「完了」にしない。"""
    snapshot = _snapshot(
        features={
            "tickets": {
                "panels": 2,
                "panels_detail": [
                    {"channel_id": 70, "present": True},
                    {"channel_id": 71, "present": True},  # 投稿は残っていてもチャンネルが無い
                ],
            }
        },
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "tickets")

    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "チャンネルが見つかりません" in item.reason


def test_a_missing_channel_ticket_panel_followed_by_a_live_one_is_a_manual_action():
    """チャンネルが消えたパネルが先頭でも、後ろの正常なパネルで上書きしない。"""
    snapshot = _snapshot(
        features={
            "tickets": {
                "panels": 2,
                "panels_detail": [
                    {"channel_id": 71, "present": True},  # チャンネルが無い
                    {"channel_id": 70, "present": True},
                ],
            }
        },
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "tickets")

    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "チャンネルが見つかりません" in item.reason


def test_a_ticket_panel_whose_channel_lost_send_permission_is_not_missing():
    """送信権限を外しただけのチャンネルを「見つかりません」と報せない（パネルは押せる）。"""
    snapshot = _snapshot(
        features={"tickets": {"panels": 1, "panels_detail": [{"channel_id": 70, "present": True}]}},
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": False}],
    )
    item = _status(snapshot, "tickets")

    # チケット作成の案内は新しく作ったチャンネルへ送るため、残っているパネルは使える。
    assert item.status is setup_catalog.FeatureStatus.COMPLETE
    assert "チャンネルが見つかりません" not in item.reason


def test_a_ticket_panel_whose_channel_is_gone_is_a_manual_action():
    snapshot = _snapshot(
        features={"tickets": {"panels": 1, "panels_detail": [{"channel_id": 71, "present": True}]}},
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "tickets")

    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "チャンネルが見つかりません" in item.reason


def test_all_ticket_panels_live_is_complete():
    """すべてのパネルが生きていれば（最後の 1 件まで確かめて）完了。"""
    snapshot = _snapshot(
        features={
            "tickets": {
                "panels": 2,
                "panels_detail": [
                    {"channel_id": 70, "present": True},
                    {"channel_id": 71, "present": True},
                ],
            }
        },
        channels=[
            {"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True},
            {"id": 71, "name": "support", "type": "text", "private": False, "bot_can_send": True},
        ],
    )
    assert _status(snapshot, "tickets").status is setup_catalog.FeatureStatus.COMPLETE


def test_webhook_auto_delete_checks_each_watched_channels_effective_permission():
    """ギルドの権限があっても、監視対象の上書きで拒否されていれば「完了」にしない。"""
    snapshot = _snapshot(
        features={},
        bot_permissions=ALL_BITS | BITS["manage_webhooks"],
        channels=[
            {
                "id": 11,
                "name": "general",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": False,
            },
            {
                "id": 12,
                "name": "chat",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": True,
            },
        ],
    )
    snapshot["settings"] = {
        **snapshot["settings"],
        "bot_webhook_guard_enabled": True,
        "webhook_auto_delete_enabled": True,
        "bot_guard_exempt_channel_ids": [],
    }
    item = _status(snapshot, "bot_guard")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "<#11>" in item.reason
    assert "<#12>" not in item.reason
    assert "Webhook の管理" in item.reason


def test_webhook_auto_delete_ignores_channels_the_bot_cannot_watch_or_exempt_ones():
    """監視除外のチャンネル・Webhook を作れない種別は、削除できなくても要対応にしない。"""
    snapshot = _snapshot(
        features={},
        bot_permissions=ALL_BITS | BITS["manage_webhooks"],
        channels=[
            {
                "id": 11,
                "name": "exempt",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": False,
            },
            {
                "id": 13,
                "name": "voice",
                "type": "voice",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": False,
            },
            {
                "id": 12,
                "name": "chat",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": True,
            },
        ],
    )
    snapshot["settings"] = {
        **snapshot["settings"],
        "bot_webhook_guard_enabled": True,
        "webhook_auto_delete_enabled": True,
        "bot_guard_exempt_channel_ids": [11],
    }
    assert _status(snapshot, "bot_guard").status is setup_catalog.FeatureStatus.COMPLETE


def test_webhook_auto_delete_without_channel_data_is_not_reported_as_broken():
    """`bot_can_manage_webhooks` が無い（古い形の）スナップショットでは判定しない。"""
    snapshot = _snapshot(
        features={},
        bot_permissions=ALL_BITS | BITS["manage_webhooks"],
        channels=[{"id": 11, "name": "general", "type": "text", "private": False, "bot_can_send": True}],
    )
    snapshot["settings"] = {
        **snapshot["settings"],
        "bot_webhook_guard_enabled": True,
        "webhook_auto_delete_enabled": True,
        "bot_guard_exempt_channel_ids": [],
    }
    assert _status(snapshot, "bot_guard").status is setup_catalog.FeatureStatus.COMPLETE


def test_a_panel_whose_channel_is_confirmed_gone_is_a_manual_action():
    """`_panel_states()` がチャンネル欠損を明示したときだけ、削除として要対応にする。"""
    snapshot = _snapshot(
        features={
            "tickets": {"panels": 1, "panels_detail": [{"channel_id": 71, "present": False, "channel_present": False}]}
        },
        channels=[{"id": 70, "name": "tickets", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "tickets")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "チャンネルが見つかりません" in item.reason


def test_a_panel_channel_that_could_not_be_checked_is_not_deleted():
    """未確認（`channel_present=None`）のチャンネルを、確認できた削除と同じにしない。"""
    snapshot = _snapshot(
        features={
            "tickets": {"panels": 1, "panels_detail": [{"channel_id": 71, "present": None, "channel_present": None}]}
        },
        channels=[],
    )
    item = _status(snapshot, "tickets")
    assert item.status is setup_catalog.FeatureStatus.COMPLETE
    assert "確認できませんでした" in item.reason
    assert "チャンネルが見つかりません" not in item.reason


def test_webhook_auto_delete_exempts_a_thread_whose_parent_is_exempt():
    """スレッドは親チャンネルで監視除外されていれば、削除できなくても要対応にしない（実行側と同じ）。"""
    snapshot = _snapshot(
        features={},
        bot_permissions=ALL_BITS | BITS["manage_webhooks"],
        channels=[
            {
                "id": 30,
                "name": "exempt-parent",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": False,
            },
            {
                "id": 31,
                "name": "thread",
                "type": "public_thread",
                "parent_id": 30,
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": False,
            },
            {
                "id": 12,
                "name": "chat",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": True,
            },
        ],
    )
    snapshot["settings"] = {
        **snapshot["settings"],
        "bot_webhook_guard_enabled": True,
        "webhook_auto_delete_enabled": True,
        "bot_guard_exempt_channel_ids": [30],
    }
    assert _status(snapshot, "bot_guard").status is setup_catalog.FeatureStatus.COMPLETE


def test_webhook_auto_delete_reports_a_thread_that_is_not_exempt():
    """親もスレッド自身も監視除外でなければ、削除できないスレッドを理由に出す。"""
    snapshot = _snapshot(
        features={},
        bot_permissions=ALL_BITS | BITS["manage_webhooks"],
        channels=[
            {
                "id": 30,
                "name": "parent",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": True,
            },
            {
                "id": 31,
                "name": "thread",
                "type": "public_thread",
                "parent_id": 30,
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": False,
            },
            {
                "id": 12,
                "name": "chat",
                "type": "text",
                "private": False,
                "bot_can_send": True,
                "bot_can_manage_webhooks": True,
            },
        ],
    )
    snapshot["settings"] = {
        **snapshot["settings"],
        "bot_webhook_guard_enabled": True,
        "webhook_auto_delete_enabled": True,
        "bot_guard_exempt_channel_ids": [12],
    }
    item = _status(snapshot, "bot_guard")
    assert item.status is setup_catalog.FeatureStatus.MANUAL
    assert "<#31>" in item.reason
    assert "<#30>" not in item.reason


def test_a_missing_permission_reason_also_carries_the_channel_problem():
    """権限不足で戻らず、同じ機能のチャンネルの問題も理由に集める（一度に直せるように）。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["send_messages"],
        features={"logging": {"configured": True, "enabled": True, "log_channel_id": LOG_CHANNEL}},
        channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": False, "bot_can_send": True}],
    )
    item = _status(snapshot, "audit_log")

    assert item.status is setup_catalog.FeatureStatus.MISSING_PERMISSION
    assert "権限がありません" in item.reason
    assert "非公開" in item.reason  # チャンネルの問題（公開チャンネル）も入る


def test_a_role_problem_is_not_hidden_by_a_missing_permission():
    """ロールの問題も、権限不足と同時に理由へ入る（状態は権限不足を優先）。"""
    snapshot = _snapshot(
        bot_permissions=ALL_BITS & ~BITS["send_messages"],
        features={
            "verify": {
                "configured": True,
                "enabled": True,
                "posted": True,
                "posted_channel_id": LOG_CHANNEL,
                "message_id": 5,
                "mode": "button",
                "verified_role_id": 77,
                "unverified_role_id": None,
                "posted_present": True,
            }
        },
    )
    item = _status(snapshot, "verify")

    assert item.status is setup_catalog.FeatureStatus.MISSING_PERMISSION
    assert "権限がありません" in item.reason
    assert "ロール `77` が見つかりません" in item.reason
