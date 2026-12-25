"""権限監査スコア（`services/perm_audit.py`・`cogs/perm_audit.py`）のテスト。

- 0〜100 点・ランク（A〜D）・配点の計算と、検出項目の並び順
- 各検査項目（@everyone の危険権限 / 管理者ロール・メンバー / Bot の権限・階層 /
  チャンネル上書き / ログチャンネルの公開 / 検証レベル・2FA 等）と誤検知の回避
- Moriq の防御設定のヒントはスコアを下げないこと
- スナップショットが無い・欠けているときに推測で判定しないこと
- Cog の実人数集計・Embed・ハイブリッドコマンド・Web アクション（`perm_audit.member_counts`）
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from cogs import perm_audit as perm_audit_cog
from services import perm_audit, role_validation, setup_preflight, tuning

CORE_PERMISSIONS = sum(setup_preflight.PERMISSION_BITS[name] for name in setup_preflight.CORE_BOT_PERMISSIONS)
BOT_PERMISSIONS = CORE_PERMISSIONS | role_validation.PERMISSION_BITS["manage_roles"]
ADMIN = role_validation.ADMINISTRATOR


def _role(
    role_id: int,
    name: str,
    *,
    permissions: int = 0,
    position: int = 1,
    managed: bool = False,
    is_default: bool = False,
    overwrites: dict[str, dict[str, int]] | None = None,
) -> dict:
    return {
        "id": role_id,
        "name": name,
        "position": position,
        "permissions": permissions,
        "managed": managed,
        "is_default": is_default,
        "channel_overwrites": overwrites or {},
    }


def _channel(channel_id: int, name: str, *, private: bool | None = True) -> dict:
    return {"id": channel_id, "name": name, "type": "text", "private": private}


def _snapshot(
    *,
    everyone_permissions: int = 0,
    extra_roles: list[dict] | None = None,
    everyone_overwrites: dict[str, dict[str, int]] | None = None,
    public_log_channel: bool = False,
    bot_permissions: int = BOT_PERMISSIONS,
    bot_top: int = 40,
    verification: str | None = "medium",
    explicit: str | None = "all_members",
    mfa: str | None = "require_2fa",
) -> dict:
    """テスト用のスナップショット（既定は問題の無いきれいなサーバー）。"""
    roles = [
        _role(
            100,
            "@everyone",
            permissions=everyone_permissions,
            position=0,
            is_default=True,
            overwrites=everyone_overwrites,
        ),
        _role(5, "隔離", position=1),
        _role(6, "メンバー", position=2),
        _role(9, "Bot", permissions=CORE_PERMISSIONS, position=10),
        _role(50, "管理者", permissions=ADMIN, position=30),
        *[role for role in (extra_roles or [])],
    ]
    snapshot: dict = {
        "id": 1,
        "name": "テストサーバー",
        "member_count": 10,
        "bot_top_role_position": bot_top,
        "bot_permissions": bot_permissions,
        "channels": [
            _channel(555, "mod-log", private=not public_log_channel),
            _channel(556, "general", private=False),
            _channel(557, "chat", private=False),
        ],
        "roles": roles,
    }
    if verification is not None:
        snapshot["verification_level"] = verification
    if explicit is not None:
        snapshot["explicit_content_filter"] = explicit
    if mfa is not None:
        snapshot["mfa_level"] = mfa
    return snapshot


SETTINGS = {
    "dry_run": False,
    "log_channel_id": 555,
    "quarantine_role_id": 5,
    "admin_role_ids": [50],
    "exempt_role_ids": [],
}


def _keys(result: perm_audit.AuditResult) -> list[str]:
    return [finding.key for finding in result.findings]


def _finding(result: perm_audit.AuditResult, key: str) -> perm_audit.Finding:
    return next(finding for finding in result.findings if finding.key == key)


# --------------------------------------------------------------------------- #
# 基本（スコア・ランク・並び）
# --------------------------------------------------------------------------- #
def test_clean_server_scores_100_rank_a_without_findings_or_hints():
    result = perm_audit.analyze(_snapshot(), SETTINGS, admin_members=1, admin_bots=1)

    assert result.available is True
    assert result.score == 100
    assert (result.rank, result.rank_label) == ("A", "安全")
    assert result.findings == ()
    assert result.hints == ()
    assert result.role_count == 5
    assert result.channel_count == 3
    assert result.admin_role_count == 1
    assert result.admin_member_count == 1
    assert result.admin_bot_count == 1
    assert result.summary() == "重大 0 件・注意 0 件・軽微 0 件（100 点・ランク A 安全）"


def test_rank_thresholds():
    assert perm_audit._rank_for(100) == ("A", "安全")
    assert perm_audit._rank_for(90) == ("A", "安全")
    assert perm_audit._rank_for(89) == ("B", "良好")
    assert perm_audit._rank_for(75) == ("B", "良好")
    assert perm_audit._rank_for(74) == ("C", "要確認")
    assert perm_audit._rank_for(60) == ("C", "要確認")
    assert perm_audit._rank_for(59) == ("D", "要改善")
    assert perm_audit._rank_for(0) == ("D", "要改善")


def test_score_never_goes_below_zero_and_findings_are_sorted_high_to_low():
    snapshot = _snapshot(
        everyone_permissions=ADMIN | role_validation.PERMISSION_BITS["ban_members"],
        everyone_overwrites={
            "556": {"allow": role_validation.PERMISSION_BITS["manage_webhooks"], "private": False},
            "557": {"allow": role_validation.PERMISSION_BITS["manage_messages"], "private": False},
        },
        public_log_channel=True,
        bot_permissions=0,
        extra_roles=[_role(70, f"管理者{i}", permissions=ADMIN, position=60) for i in range(5)],
    )
    result = perm_audit.analyze(snapshot, SETTINGS, admin_members=8)

    assert result.score == 0
    assert result.rank == "D"
    severities = [findings.severity for findings in result.findings]
    assert severities == sorted(severities, key=lambda value: perm_audit._SEVERITY_ORDER[value])
    # 同程度の重大度では配点の大きい順。
    high_deductions = [finding.deduction for finding in result.high]
    assert high_deductions == sorted(high_deductions, reverse=True)
    assert {"everyone_critical", "everyone_channel_critical", "log_channel_public", "bot_missing_permissions"} <= set(
        _keys(result)
    )


# --------------------------------------------------------------------------- #
# @everyone の危険権限
# --------------------------------------------------------------------------- #
def test_everyone_critical_permission_is_high_and_minus_40():
    result = perm_audit.analyze(_snapshot(everyone_permissions=ADMIN), SETTINGS, admin_members=1)

    finding = _finding(result, "everyone_critical")
    assert finding.severity == "high"
    assert finding.deduction == 40
    assert "管理者" in finding.detail
    assert "サーバー設定 → ロール → @everyone" in finding.suggestion
    assert result.score == 60
    assert (result.rank, result.rank_label) == ("C", "要確認")


def test_everyone_moderate_is_reported_only_when_no_critical():
    moderate = perm_audit.analyze(
        _snapshot(everyone_permissions=role_validation.PERMISSION_BITS["manage_messages"]), SETTINGS, admin_members=1
    )
    assert _keys(moderate) == ["everyone_moderate"]
    finding = _finding(moderate, "everyone_moderate")
    assert finding.severity == "medium"
    assert finding.deduction == 12
    assert "メッセージの管理" in finding.detail

    both = perm_audit.analyze(
        _snapshot(
            everyone_permissions=role_validation.PERMISSION_BITS["manage_messages"]
            | role_validation.PERMISSION_BITS["manage_guild"]
        ),
        SETTINGS,
        admin_members=1,
    )
    assert _keys(both) == ["everyone_critical"]
    assert "サーバーの管理" in _finding(both, "everyone_critical").detail


def test_everyone_without_permissions_is_not_flagged():
    result = perm_audit.analyze(_snapshot(everyone_permissions=0), SETTINGS, admin_members=1)
    assert result.findings == ()
    assert result.score == 100


# --------------------------------------------------------------------------- #
# 管理者権限の過剰付与
# --------------------------------------------------------------------------- #
def test_admin_role_count_thresholds():
    some = perm_audit.analyze(
        _snapshot(
            extra_roles=[
                _role(60, "副管理者1", permissions=ADMIN, position=20),
                _role(61, "副管理者2", permissions=ADMIN, position=21),
            ]
        ),
        SETTINGS,
        admin_members=1,
    )
    # 既存の「管理者」と合わせて 3 個 → 軽微。
    assert _keys(some) == ["admin_roles_some"]
    assert _finding(some, "admin_roles_some").severity == "low"
    assert _finding(some, "admin_roles_some").deduction == 3
    assert "副管理者1" in _finding(some, "admin_roles_some").detail

    many = perm_audit.analyze(
        _snapshot(
            extra_roles=[
                _role(60, "副管理者1", permissions=ADMIN, position=20),
                _role(61, "副管理者2", permissions=ADMIN, position=21),
                _role(62, "副管理者3", permissions=ADMIN, position=22),
                _role(63, "副管理者4", permissions=ADMIN, position=23),
            ]
        ),
        SETTINGS,
        admin_members=1,
    )
    assert _keys(many) == ["admin_roles_many"]
    assert _finding(many, "admin_roles_many").severity == "medium"
    assert _finding(many, "admin_roles_many").deduction == 8


def test_two_admin_roles_are_not_flagged():
    result = perm_audit.analyze(
        _snapshot(extra_roles=[_role(60, "副管理者", permissions=ADMIN, position=20)]),
        SETTINGS,
        admin_members=2,
    )
    assert result.findings == ()


def test_admin_member_count_thresholds_and_unknown_counts():
    some = perm_audit.analyze(_snapshot(), SETTINGS, admin_members=4)
    assert _keys(some) == ["admin_members_some"]
    assert _finding(some, "admin_members_some").deduction == 3

    many = perm_audit.analyze(_snapshot(), SETTINGS, admin_members=6)
    assert _keys(many) == ["admin_members_many"]
    assert _finding(many, "admin_members_many").severity == "medium"
    assert _finding(many, "admin_members_many").deduction == 8

    unknown = perm_audit.analyze(_snapshot(), SETTINGS, admin_members=None)
    assert unknown.findings == ()
    assert unknown.score == 100
    assert unknown.admin_member_count is None
    assert "admin_members_unavailable" in [hint.key for hint in unknown.hints]


def test_managed_roles_with_administrator_are_flagged_as_low():
    result = perm_audit.analyze(
        _snapshot(extra_roles=[_role(80, "連携Bot", permissions=ADMIN, managed=True, position=20)]),
        SETTINGS,
        admin_members=1,
    )
    assert _keys(result) == ["managed_admin_roles"]
    finding = _finding(result, "managed_admin_roles")
    assert finding.severity == "low"
    assert finding.deduction == 3
    assert "連携Bot" in finding.detail


# --------------------------------------------------------------------------- #
# Bot の権限・階層
# --------------------------------------------------------------------------- #
def test_bot_missing_core_permissions_is_high_and_administrator_bypasses_it():
    without_ban = BOT_PERMISSIONS & ~role_validation.PERMISSION_BITS["ban_members"]
    result = perm_audit.analyze(_snapshot(bot_permissions=without_ban), SETTINGS, admin_members=1)

    finding = _finding(result, "bot_missing_permissions")
    assert finding.severity == "high"
    assert finding.deduction == 15
    assert "メンバーをBAN" in finding.detail

    admin_bot = perm_audit.analyze(_snapshot(bot_permissions=ADMIN), SETTINGS, admin_members=1)
    assert "bot_missing_permissions" not in _keys(admin_bot)


def test_quarantine_role_above_bot_and_missing_manage_roles():
    # 隔離ロールの位置 = Bot の最上位と同じ（40）→ 付与できない。
    snapshot = _snapshot(bot_permissions=CORE_PERMISSIONS)
    for role in snapshot["roles"]:
        if role["id"] == 5:
            role["position"] = 40
    result = perm_audit.analyze(snapshot, SETTINGS, admin_members=1)

    assert "quarantine_role_no_manage_roles" in _keys(result)
    assert "quarantine_role_above_bot" in _keys(result)
    above = _finding(result, "quarantine_role_above_bot")
    assert above.severity == "medium"
    assert above.deduction == 8
    assert "隔離" in above.detail


def test_dangerous_roles_above_bot_needs_three_roles_but_protected_role_is_a_hint():
    two = perm_audit.analyze(
        _snapshot(
            extra_roles=[
                _role(60, "上位1", permissions=role_validation.PERMISSION_BITS["manage_roles"], position=50),
                _role(61, "上位2", permissions=role_validation.PERMISSION_BITS["ban_members"], position=51),
            ]
        ),
        SETTINGS,
        admin_members=1,
    )
    assert "dangerous_roles_above_bot" not in _keys(two)
    assert two.score == 100

    three = perm_audit.analyze(
        _snapshot(
            extra_roles=[
                _role(60, "上位1", permissions=role_validation.PERMISSION_BITS["manage_roles"], position=50),
                _role(61, "上位2", permissions=role_validation.PERMISSION_BITS["ban_members"], position=51),
                _role(62, "上位3", permissions=role_validation.PERMISSION_BITS["manage_guild"], position=52),
            ]
        ),
        SETTINGS,
        admin_members=1,
    )
    finding = _finding(three, "dangerous_roles_above_bot")
    assert finding.severity == "low"
    assert finding.deduction == 3
    assert "上位1" in finding.detail
    # 危険な権限を持たないロールは数えない。
    harmless = perm_audit.analyze(
        _snapshot(
            extra_roles=[
                _role(60, "上位1", permissions=setup_preflight.PERMISSION_BITS["send_messages"], position=50),
                _role(61, "上位2", permissions=setup_preflight.PERMISSION_BITS["send_messages"], position=51),
                _role(62, "上位3", permissions=setup_preflight.PERMISSION_BITS["send_messages"], position=52),
            ]
        ),
        SETTINGS,
        admin_members=1,
    )
    assert "dangerous_roles_above_bot" not in _keys(harmless)

    # 設定した管理者/Mod ロールが Bot より上位 → 減点せずヒントで案内する。
    snapshot = _snapshot()
    for role in snapshot["roles"]:
        if role["id"] == 50:
            role["position"] = 45
    hinted = perm_audit.analyze(snapshot, SETTINGS, admin_members=1)
    assert hinted.findings == ()
    hint = next(hint for hint in hinted.hints if hint.key == "protected_roles_above_bot")
    assert "管理者" in hint.detail


# --------------------------------------------------------------------------- #
# チャンネル権限の上書き・ログチャンネル
# --------------------------------------------------------------------------- #
def test_everyone_channel_overwrite_flags_only_management_permissions():
    bits = role_validation.PERMISSION_BITS
    result = perm_audit.analyze(
        _snapshot(
            everyone_overwrites={
                "556": {"allow": bits["manage_webhooks"], "private": False},
                "557": {
                    "allow": bits["manage_messages"] | setup_preflight.PERMISSION_BITS["send_messages"],
                    "private": False,
                },
                "600": {"allow": setup_preflight.PERMISSION_BITS["send_messages"], "private": False},
            }
        ),
        SETTINGS,
        admin_members=1,
    )
    assert set(_keys(result)) == {"everyone_channel_critical", "everyone_channel_moderate"}
    critical = _finding(result, "everyone_channel_critical")
    assert critical.severity == "high"
    assert critical.deduction == 15
    assert "#general" in critical.detail
    assert "Webhook の管理" in critical.detail
    moderate = _finding(result, "everyone_channel_moderate")
    assert moderate.severity == "medium"
    assert moderate.deduction == 8
    assert "#chat" in moderate.detail
    # 通常の送信・閲覧だけの上書きは問題にしない（誤検知を避ける）。
    assert "600" not in critical.detail and "600" not in moderate.detail


def test_log_channel_public_is_high_and_unknown_privacy_is_not_flagged():
    result = perm_audit.analyze(_snapshot(public_log_channel=True), SETTINGS, admin_members=1)
    finding = _finding(result, "log_channel_public")
    assert finding.severity == "high"
    assert finding.deduction == 20
    assert "#mod-log" in finding.detail

    unknown = perm_audit.analyze(
        _snapshot(public_log_channel=True) | {"channels": [_channel(555, "mod-log", private=None)]},
        SETTINGS,
        admin_members=1,
    )
    assert "log_channel_public" not in _keys(unknown)

    logging_public = perm_audit.analyze(
        _snapshot() | {"channels": [_channel(555, "mod-log"), _channel(777, "監査ログ", private=False)]},
        SETTINGS,
        admin_members=1,
        logging_log_channel_id=777,
    )
    assert "log_channel_public" in _keys(logging_public)
    assert "#監査ログ" in _finding(logging_public, "log_channel_public").detail


# --------------------------------------------------------------------------- #
# サーバーの基本設定（検証レベル・露骨なコンテンツ・2FA）
# --------------------------------------------------------------------------- #
def test_server_moderation_settings_findings():
    result = perm_audit.analyze(
        _snapshot(verification="none", explicit="disabled", mfa="none"), SETTINGS, admin_members=1
    )
    assert _keys(result) == ["verification_none", "mfa_none", "explicit_filter_disabled"]
    assert _finding(result, "verification_none").deduction == 5
    assert _finding(result, "mfa_none").deduction == 3
    assert _finding(result, "explicit_filter_disabled").deduction == 2
    assert result.score == 90
    assert result.rank == "A"


def test_stricter_server_settings_are_not_flagged_and_missing_keys_are_skipped():
    stricter = perm_audit.analyze(
        _snapshot(verification="high", explicit="all_members", mfa="require_2fa"), SETTINGS, admin_members=1
    )
    assert stricter.findings == ()

    missing = perm_audit.analyze(_snapshot(verification=None, explicit=None, mfa=None), SETTINGS, admin_members=1)
    assert missing.findings == ()
    assert missing.score == 100


# --------------------------------------------------------------------------- #
# Moriq の防御設定のヒント（減点しない）
# --------------------------------------------------------------------------- #
def test_moriq_hints_do_not_change_the_score():
    snapshot = _snapshot()
    # 隔離ロールを未設定にする（ヒントだけが出る）。
    settings = {"dry_run": True, "log_channel_id": None, "quarantine_role_id": None, "admin_role_ids": []}
    result = perm_audit.analyze(snapshot, settings, admin_members=1)

    keys = [hint.key for hint in result.hints]
    assert keys == [
        "dry_run",
        "log_channel_missing",
        "quarantine_missing",
        "admin_roles_missing",
    ]
    assert result.findings == ()
    assert result.score == 100
    assert result.rank == "A"


def test_hints_are_not_added_when_settings_is_missing_but_keep_unknown_data_notes():
    result = perm_audit.analyze(_snapshot(), None, admin_members=1)
    assert [hint.key for hint in result.hints] == []
    assert result.findings == ()


# --------------------------------------------------------------------------- #
# スナップショットが無い・壊れているとき
# --------------------------------------------------------------------------- #
def test_unavailable_without_snapshot_or_roles():
    for snapshot in (None, {}, {"guilds": []}, {"roles": "broken"}):
        result = perm_audit.analyze(snapshot, SETTINGS)  # type: ignore[arg-type]
        assert result.available is False
        assert result.score == 0
        assert result.rank == ""
        assert result.reason
        assert result.reason in result.summary()


def test_missing_default_role_is_not_guessed_and_adds_hint():
    snapshot = _snapshot()
    for role in snapshot["roles"]:
        role["is_default"] = False
    snapshot["roles"][0]["name"] = "@everyone"  # 名前だけでは判定しない
    result = perm_audit.analyze(snapshot, SETTINGS, admin_members=1)
    assert result.available is True
    assert result.findings == ()
    assert "everyone_unknown" in [hint.key for hint in result.hints]


def test_broken_role_permissions_are_not_counted_as_dangerous():
    snapshot = _snapshot()
    snapshot["roles"][0].pop("permissions")
    result = perm_audit.analyze(snapshot, SETTINGS, admin_members=1)
    assert "everyone_critical" not in _keys(result)
    hints = [hint.key for hint in result.hints]
    assert "everyone_permissions_unknown" in hints
    assert "role_permissions_unknown" in hints


def test_repository_snapshot_includes_server_moderation_fields():
    """`guild_validation_snapshot()` が権限監査に使う 3 項目を小文字の識別子で渡す。"""
    from cogs.ui import guild_validation_snapshot

    guild = SimpleNamespace(
        id=1,
        name="テスト",
        member_count=1,
        me=None,
        channels=[],
        roles=[],
        default_role=SimpleNamespace(permissions=SimpleNamespace(view_channel=True)),
        verification_level=SimpleNamespace(name="MEDIUM"),
        explicit_content_filter=SimpleNamespace(name="ALL_MEMBERS"),
        mfa_level=SimpleNamespace(name="REQUIRE_2FA"),
    )
    snapshot = guild_validation_snapshot(guild)  # type: ignore[arg-type]
    assert snapshot["verification_level"] == "medium"
    assert snapshot["explicit_content_filter"] == "all_members"
    assert snapshot["mfa_level"] == "require_2fa"


# --------------------------------------------------------------------------- #
# 定数・配点の整合
# --------------------------------------------------------------------------- #
def test_permission_lists_come_from_the_shared_dangerous_permissions():
    assert set(perm_audit.PERMISSION_LABELS) == set(role_validation.PERMISSION_BITS)
    for names in (
        perm_audit.EVERYONE_CRITICAL_PERMISSIONS,
        perm_audit.EVERYONE_MODERATE_PERMISSIONS,
        perm_audit.CHANNEL_CRITICAL_PERMISSIONS,
        perm_audit.CHANNEL_MODERATE_PERMISSIONS,
    ):
        assert names
        assert set(names) <= set(tuning.DANGEROUS_ROLE_PERMISSIONS)
        assert set(names) <= set(role_validation.PERMISSION_BITS)
    assert not set(perm_audit.EVERYONE_CRITICAL_PERMISSIONS) & set(perm_audit.EVERYONE_MODERATE_PERMISSIONS)


# --------------------------------------------------------------------------- #
# Cog（実人数の集計・Embed・コマンド）
# --------------------------------------------------------------------------- #
def _fake_role(role_id: int, name: str, *, admin: bool = False, default: bool = False) -> SimpleNamespace:
    permissions = discord.Permissions(administrator=admin)
    return SimpleNamespace(
        id=role_id,
        name=name,
        permissions=permissions,
        is_default=lambda: default,
    )


def test_count_admin_members_counts_humans_and_bots_without_duplicates():
    admin_role = _fake_role(10, "管理者", admin=True)
    other_admin = _fake_role(11, "副管理者", admin=True)
    member_role = _fake_role(12, "メンバー")
    default = _fake_role(1, "@everyone", default=True)

    def member(member_id: int, *, roles: list, bot: bool = False) -> SimpleNamespace:
        return SimpleNamespace(id=member_id, roles=roles, bot=bot)

    guild = SimpleNamespace(
        roles=[default, admin_role, other_admin, member_role],
        members=[
            member(1, roles=[admin_role, other_admin]),  # 2 つの管理者ロールを持つ人間は 1 人
            member(2, roles=[admin_role]),
            member(3, roles=[member_role]),
            member(4, roles=[admin_role], bot=True),
            member(5, roles=[other_admin], bot=True),
        ],
    )
    assert perm_audit_cog.count_admin_members(guild) == (2, 2)  # type: ignore[arg-type]

    empty = SimpleNamespace(roles=[default, member_role], members=[member(1, roles=[member_role])])
    assert perm_audit_cog.count_admin_members(empty) == (0, 0)  # type: ignore[arg-type]


def test_build_audit_embed_summary_shows_top_findings_and_detail_shows_all():
    snapshot = _snapshot(
        everyone_permissions=ADMIN,
        everyone_overwrites={
            "556": {"allow": role_validation.PERMISSION_BITS["manage_webhooks"], "private": False},
            "557": {"allow": role_validation.PERMISSION_BITS["manage_messages"], "private": False},
        },
        public_log_channel=True,
        bot_permissions=0,
        verification="none",
        explicit="disabled",
        mfa="none",
        extra_roles=[_role(70, f"管理者{i}", permissions=ADMIN, position=60) for i in range(4)],
    )
    result = perm_audit.analyze(
        snapshot,
        {"dry_run": True, "log_channel_id": None, "quarantine_role_id": None, "admin_role_ids": []},
        admin_members=6,
        admin_bots=2,
    )
    assert len(result.findings) > 5

    summary = perm_audit_cog.build_audit_embed(result)
    assert "権限監査スコア" in summary.title
    assert f"{result.score} / 100" in summary.title
    assert any("ほかの項目" in (field.name or "") for field in summary.fields)
    assert len(summary.fields) <= 10

    full = perm_audit_cog.build_audit_embed(result, detail=True)
    names = [field.name or "" for field in full.fields]
    assert not any("ほかの項目" in name for name in names)
    for finding in result.findings:
        assert any(finding.title in name for name in names), finding.key
    assert any("設定のヒント" in name for name in names)
    # 利用者由来の文字列（ロール名）がマークダウンとして解釈されないようエスケープされる。
    escaped = perm_audit.analyze(
        _snapshot(extra_roles=[_role(80, "**悪意** [リンク](https://example.com)", permissions=ADMIN, position=20)]),
        SETTINGS,
        admin_members=1,
    )
    embed = perm_audit_cog.build_audit_embed(escaped, detail=True)
    assert all("**悪意**" not in (field.value or "") for field in embed.fields)


def test_build_audit_embed_unavailable_shows_reason():
    result = perm_audit.analyze(None, SETTINGS)
    embed = perm_audit_cog.build_audit_embed(result)
    assert "権限監査" in embed.title
    assert "起動していない" in (embed.description or "")


async def test_audit_commands_are_hybrid_and_manage_guild_only(bot, monkeypatch):
    cog: perm_audit_cog.PermAudit | None = bot.get_cog("PermAudit")  # type: ignore[assignment]
    assert cog is not None
    group = bot.get_command("audit")
    command = bot.get_command("audit permissions")
    assert group is not None and command is not None
    assert group.checks and command.checks, "サーバー管理権限のチェックが必要です"

    snapshot = _snapshot()
    module = importlib.import_module("cogs.perm_audit")
    monkeypatch.setattr(module, "guild_validation_snapshot", lambda guild: snapshot)
    monkeypatch.setattr(module, "count_admin_members", lambda guild: (1, 1))
    guild = SimpleNamespace(id=1, name="テスト")
    interaction = SimpleNamespace(
        response=SimpleNamespace(is_done=lambda: False),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    ctx = SimpleNamespace(guild=guild, interaction=interaction, defer=AsyncMock(), send=AsyncMock())

    await command.callback(cog, ctx, detail=True)

    ctx.defer.assert_awaited_once_with(ephemeral=True)
    interaction.followup.send.assert_awaited_once()
    kwargs = interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert "権限監査スコア" in kwargs["embed"].title
    ctx.send.assert_not_awaited()


async def test_audit_command_prefix_reply_is_sent_to_the_channel(bot, monkeypatch):
    cog: perm_audit_cog.PermAudit | None = bot.get_cog("PermAudit")  # type: ignore[assignment]
    assert cog is not None
    group = bot.get_command("audit")
    assert group is not None
    module = importlib.import_module("cogs.perm_audit")
    monkeypatch.setattr(module, "guild_validation_snapshot", lambda guild: _snapshot())
    monkeypatch.setattr(module, "count_admin_members", lambda guild: (1, 1))
    guild = SimpleNamespace(id=1, name="テスト")
    ctx = SimpleNamespace(guild=guild, interaction=None, defer=AsyncMock(), send=AsyncMock())

    await group.callback(cog, ctx)

    ctx.send.assert_awaited_once()
    embed = ctx.send.await_args.kwargs["embed"]
    assert "権限監査スコア" in embed.title
    mentions = ctx.send.await_args.kwargs["allowed_mentions"]
    assert (mentions.everyone, mentions.users, mentions.roles, mentions.replied_user) == (False, False, False, False)


# --------------------------------------------------------------------------- #
# Web アクション（`main.web_action` の `perm_audit.member_counts`）
# --------------------------------------------------------------------------- #
async def test_web_action_member_counts_returns_counts_or_reason():
    from main import web_action

    admin_role = _fake_role(10, "管理者", admin=True)
    guild = SimpleNamespace(
        roles=[admin_role],
        members=[SimpleNamespace(id=1, roles=[admin_role], bot=False)],
    )
    bot = SimpleNamespace(get_guild=lambda guild_id: guild if guild_id == 1 else None)

    result = await web_action(bot, "perm_audit.member_counts", {"guild_id": 1})  # type: ignore[arg-type]
    assert result == {"ok": True, "admin_members": 1, "admin_bots": 0}

    missing = await web_action(bot, "perm_audit.member_counts", {"guild_id": 999})  # type: ignore[arg-type]
    assert missing["ok"] is False
    assert "参加していません" in missing["reason"]


def test_audit_service_has_no_discord_import_and_no_writes():
    """サービスは Discord に依存せず、DB にも書き込まない（読み取り専用）。"""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "services" / "perm_audit.py").read_text(encoding="utf-8")
    assert "import discord" not in source
    assert "discord." not in source
    assert "sqlite" not in source
    assert "INSERT" not in source and "UPDATE" not in source and "DELETE" not in source
    # 呼び出し側で時刻に依存する判定を入れない（同じ入力で同じ結果）。
    first = perm_audit.analyze(_snapshot(), SETTINGS, admin_members=1)
    second = perm_audit.analyze(_snapshot(), SETTINGS, admin_members=1)
    assert first == second
