from __future__ import annotations

from services import setup_catalog, setup_preflight

BITS = setup_preflight.PERMISSION_BITS
LOG_CHANNEL = 10
BOT_TOP = 10


def _bits(*names: str) -> int:
    total = 0
    for name in names:
        total |= BITS[name]
    return total


ALL_BITS = _bits(*setup_preflight.CORE_BOT_PERMISSIONS, *setup_catalog.tracked_permissions())


def _snapshot(**overrides):
    base: dict = {
        "guild_id": 1,
        "settings": {
            "exists": True,
            "preset": "standard",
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


def _check(result: setup_preflight.PreflightResult, key: str) -> setup_preflight.Check:
    return next(check for check in result.checks if check.key == key)


# --------------------------------------------------------------------------- #
# 権限
# --------------------------------------------------------------------------- #
def test_all_core_permissions_are_ok():
    result = setup_preflight.run(_snapshot())
    assert _check(result, "permissions").status == setup_preflight.OK
    assert result.missing_permissions == frozenset()
    assert result.ok


def test_administrator_is_treated_as_all_permissions():
    result = setup_preflight.run(_snapshot(bot_permissions=BITS["administrator"]))
    assert result.missing_permissions == frozenset()
    assert _check(result, "permissions").status == setup_preflight.OK


def test_missing_core_permission_fails_the_check():
    result = setup_preflight.run(_snapshot(bot_permissions=ALL_BITS & ~BITS["ban_members"]))
    check = _check(result, "permissions")
    assert check.status == setup_preflight.FAIL
    assert "「メンバーをBAN」" in check.detail
    assert "ban_members" in result.missing_permissions
    assert not result.ok


def test_missing_optional_permission_is_only_a_warning():
    """機能を ON にしたときだけ要る権限（ロールの管理など）は「注意」に留める。"""
    result = setup_preflight.run(
        _snapshot(bot_permissions=ALL_BITS & ~BITS["manage_roles"]),
        permissions=("manage_roles",),
    )
    check = _check(result, "permissions")
    assert check.status == setup_preflight.WARN
    assert "manage_roles" in result.missing_permissions
    assert result.ok  # 要対応（FAIL）ではない


# --------------------------------------------------------------------------- #
# ログチャンネルの非公開性
# --------------------------------------------------------------------------- #
def test_private_log_channel_is_ok():
    result = setup_preflight.run(_snapshot())
    assert _check(result, "log_channel").status == setup_preflight.OK
    assert result.channel_problems == {}


def test_public_log_channel_is_reported():
    result = setup_preflight.run(
        _snapshot(
            channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": False, "bot_can_send": True}]
        )
    )
    assert _check(result, "log_channel").status == setup_preflight.FAIL
    assert "公開チャンネル" in result.channel_problems[LOG_CHANNEL]


def test_unknown_privacy_fails_closed():
    result = setup_preflight.run(
        _snapshot(
            channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": None, "bot_can_send": True}]
        )
    )
    assert _check(result, "log_channel").status == setup_preflight.FAIL
    assert "確認できません" in result.channel_problems[LOG_CHANNEL]


def test_deleted_log_channel_is_reported():
    result = setup_preflight.run(_snapshot(channels=[]))
    assert _check(result, "log_channel").status == setup_preflight.FAIL
    assert "見つかりません" in result.channel_problems[LOG_CHANNEL]


def test_bot_cannot_post_reports_the_channel():
    result = setup_preflight.run(
        _snapshot(
            channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": False}]
        )
    )
    assert _check(result, "log_channel").status == setup_preflight.FAIL
    assert "投稿できません" in result.channel_problems[LOG_CHANNEL]


def test_audit_log_channel_is_checked_too():
    result = setup_preflight.run(
        _snapshot(
            features={"logging": {"configured": True, "enabled": True, "log_channel_id": 99}},
            channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": True}],
        )
    )
    assert 99 in result.channel_problems


# --------------------------------------------------------------------------- #
# ロール階層
# --------------------------------------------------------------------------- #
def test_quarantine_role_above_bot_is_reported():
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "quarantine_role_id": 5},
            roles=[
                {"id": 5, "name": "隔離", "position": BOT_TOP, "managed": False, "permissions": 0, "is_default": False},
            ],
        )
    )
    assert _check(result, "role_hierarchy").status == setup_preflight.FAIL
    assert "Bot の最上位ロール以上" in result.role_problems[5]


def test_managed_role_is_reported():
    result = setup_preflight.run(
        _snapshot(
            features={"welcome": {"configured": True, "enabled": True, "channel_id": 11, "auto_role_ids": [7]}},
            roles=[{"id": 7, "name": "連携", "position": 3, "managed": True, "permissions": 0, "is_default": False}],
        )
    )
    assert "外部連携" in result.role_problems[7]


def test_deleted_managed_role_is_reported():
    result = setup_preflight.run(
        _snapshot(features={"levels": {"configured": True, "enabled": True, "reward_role_ids": [44]}})
    )
    assert "見つかりません" in result.role_problems[44]


def test_roles_below_the_bot_are_ok():
    result = setup_preflight.run(
        _snapshot(
            features={
                "verify": {"configured": True, "enabled": True, "verified_role_id": 8},
                "levels": {"configured": True, "enabled": True, "reward_role_ids": [9]},
            },
            roles=[
                {"id": 8, "name": "認証済み", "position": 2, "managed": False, "permissions": 0, "is_default": False},
                {"id": 9, "name": "報酬", "position": 3, "managed": False, "permissions": 0, "is_default": False},
            ],
        )
    )
    assert _check(result, "role_hierarchy").status == setup_preflight.OK
    assert result.role_problems == {}


def test_protected_role_above_the_bot_is_only_a_warning():
    """管理者ロールは Bot より上にあるのが普通で、失敗にはしない（処罰できない旨を知らせる）。"""
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "admin_role_ids": [2]},
            roles=[
                {
                    "id": 2,
                    "name": "管理者",
                    "position": BOT_TOP + 5,
                    "managed": False,
                    "permissions": 0,
                    "is_default": False,
                },
            ],
        )
    )
    assert _check(result, "role_hierarchy").status == setup_preflight.OK
    assert result.ok
    assert any("実行できません" in warning for warning in result.warnings)


def test_unknown_bot_role_position_is_a_warning():
    result = setup_preflight.run(_snapshot(bot_top_role_position=None))
    assert result.ok
    assert any("取得できません" in warning for warning in result.warnings)


# --------------------------------------------------------------------------- #
# 作成したものの記録
# --------------------------------------------------------------------------- #
def test_recorded_assets_that_still_exist_are_ok():
    result = setup_preflight.run(
        _snapshot(
            assets=[
                {"kind": "log_channel", "asset_id": LOG_CHANNEL, "name": "mod-log"},
                {"kind": "quarantine_role", "asset_id": 5, "name": "隔離"},
            ],
            roles=[
                {"id": 5, "name": "隔離", "position": 3, "managed": False, "permissions": 0, "is_default": False},
            ],
        )
    )
    assert _check(result, "assets").status == setup_preflight.OK


def test_deleted_recorded_asset_is_a_warning_with_reason():
    """いまの設定が指している作成物が消えていれば、選び直しを促す。"""
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "log_channel_id": 777},
            assets=[{"kind": "log_channel", "asset_id": 777, "name": "mod-log"}],
            channels=[],
        )
    )
    check = _check(result, "assets")
    # 作成物の消失は「注意」（設定の選び直しで直せる）。ログチャンネル自体の検査は別項目で出る。
    assert check.status == setup_preflight.WARN
    assert "削除されています" in check.detail


def test_replaced_recorded_asset_is_only_history():
    """置き換え済みの作成物（設定は別のチャンネルを指す）は、直すよう促さない。"""
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "log_channel_id": LOG_CHANNEL},
            assets=[
                {"kind": "log_channel", "asset_id": 777, "name": "mod-log"},
                {"kind": "quarantine_role", "asset_id": 888, "name": "隔離"},
            ],
        )
    )
    check = _check(result, "assets")
    assert check.status == setup_preflight.OK
    assert "削除されています" not in check.detail


def test_no_assets_is_ok():
    result = setup_preflight.run(_snapshot())
    assert _check(result, "assets").status == setup_preflight.OK


def test_snapshot_is_normalized_from_strings():
    """BOT 側の値が文字列でも ID として読む（型の揺れで誤判定しない）。"""
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "log_channel_id": str(LOG_CHANNEL)},
            bot_permissions=str(ALL_BITS),
            bot_top_role_position=str(BOT_TOP),
        )
    )
    assert _check(result, "log_channel").status == setup_preflight.OK
    assert result.missing_permissions == frozenset()


# --------------------------------------------------------------------------- #
# レビュー指摘（CodeRabbit 28 件）の回帰
# --------------------------------------------------------------------------- #
def test_unconfirmed_post_permission_is_not_reported_as_ok():
    """`bot_can_send` が確認できていない（`None`）なら「投稿できます」と言わない。"""
    result = setup_preflight.run(
        _snapshot(
            channels=[{"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": True, "bot_can_send": None}]
        )
    )
    assert _check(result, "log_channel").status == setup_preflight.FAIL
    assert "確認できませんでした" in result.channel_problems[LOG_CHANNEL]


def test_permissions_iterator_gives_the_same_result_in_body_and_return_value():
    """公開シグネチャはイテレータも受け付ける（2 回の走査で同じ結果にする）。"""
    result = setup_preflight.run(
        _snapshot(bot_permissions=ALL_BITS & ~BITS["manage_roles"]),
        permissions=iter(("manage_roles",)),
    )
    assert "manage_roles" in result.missing_permissions
    assert "ロールの管理" in _check(result, "permissions").detail


def test_role_without_a_known_position_is_a_failure():
    """位置が分からないロールを、階層比較を飛ばして「操作できます」と判定しない。"""
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "quarantine_role_id": 5},
            roles=[{"id": 5, "name": "隔離", "managed": False, "permissions": 0, "is_default": False}],
        )
    )
    assert _check(result, "role_hierarchy").status == setup_preflight.FAIL
    assert "位置を確認できない" in result.role_problems[5]


def test_default_role_is_not_reported_as_assignable():
    """`@everyone` は実際の操作で拒否されるため、診断でも成功にしない。"""
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "quarantine_role_id": 1},
            roles=[
                {
                    "id": 1,
                    "name": "@everyone",
                    "position": 0,
                    "managed": False,
                    "permissions": 0,
                    "is_default": True,
                }
            ],
        )
    )
    assert _check(result, "role_hierarchy").status == setup_preflight.FAIL
    assert "既定ロール" in result.role_problems[1]


def test_unreadable_asset_records_are_not_reported_as_missing():
    """記録を読めなかったときに「記録はありません」と読み替えない。"""
    result = setup_preflight.run(_snapshot(assets=[], assets_unknown=True))
    check = _check(result, "assets")
    assert check.status == setup_preflight.WARN
    assert "読めませんでした" in check.detail


def test_replaced_only_assets_do_not_claim_they_remain():
    """記録はあるが、いまの設定がそれを指していない場合は「残っています」と言わない。"""
    result = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "log_channel_id": LOG_CHANNEL},
            assets=[{"kind": "log_channel", "asset_id": 777, "name": "mod-log"}],
        )
    )
    check = _check(result, "assets")
    assert check.status == setup_preflight.OK
    assert "残っています" not in check.detail


def test_non_decimal_string_ids_are_rejected():
    """`int("1_2")` を `12` と読み違えない。"""
    assert setup_preflight._int("1_2") is None
    snapshot = _snapshot(settings={"exists": True, "preset": "standard", "log_channel_id": "1_0"})
    result = setup_preflight.run(snapshot)
    # 文字列 `"1_0"` は ID ではないので「未設定」として扱う（チャンネル 10 と取り違えない）。
    assert result.channel_problems == {}
    assert _check(result, "log_channel").status == setup_preflight.OK


def test_string_ids_of_digits_are_still_accepted():
    assert setup_preflight._int("12") == 12
    assert setup_preflight._int(12) == 12


def test_quarantine_role_of_the_current_settings_is_checked_for_existence():
    """いまの設定が参照する隔離ロールは、作成物の記録として実在を確認する。"""
    assets = [{"kind": "quarantine_role", "asset_id": 5, "name": "隔離"}]
    alive = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "quarantine_role_id": 5},
            roles=[{"id": 5, "name": "隔離", "position": 3, "managed": False, "permissions": 0, "is_default": False}],
            assets=assets,
        )
    )
    assert _check(alive, "assets").status == setup_preflight.OK

    deleted = setup_preflight.run(
        _snapshot(
            settings={"exists": True, "preset": "standard", "quarantine_role_id": 5},
            roles=[
                {"id": 2, "name": "管理者", "position": 20, "managed": False, "permissions": 0, "is_default": False}
            ],
            assets=assets,
        )
    )
    check = _check(deleted, "assets")
    assert check.status == setup_preflight.WARN
    assert "削除されています" in check.detail
    assert deleted.role_problems[5]
