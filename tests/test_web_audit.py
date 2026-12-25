"""権限監査（`/guilds/{id}/audit`）の Web ダッシュボードのテスト。

- スコア・ランク・検出した問題・設定のヒントの表示（読み取り専用で書き込みフォームが無いこと）
- Bot のスナップショットが無いときの理由表示、古いスナップショットの警告
- 管理者権限の実人数（`perm_audit.member_counts` の操作ランナー）と失敗時のフォールバック
- 権限（権限のないギルドは 403・`MANAGE_GUILD` は閲覧可・未ログインはリダイレクト）
- 機能設定の索引・タブからの導線、GET のみ（POST は 405）
- 詳細監査ログが ON のときの公開チャンネルの検出
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, role_validation, setup_preflight
from services import logging as audit_logging
from services.database import Database
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    MANAGE_GUILD_ONLY,
    NO_PERMISSION_GUILD,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

GUILD = GOOD_GUILD
BITS = role_validation.PERMISSION_BITS
CORE = sum(setup_preflight.PERMISSION_BITS[name] for name in setup_preflight.CORE_BOT_PERMISSIONS)
BOT_PERMS = CORE | BITS["manage_roles"]
ADMIN = role_validation.ADMINISTRATOR


def _role(
    role_id: int,
    name: str,
    *,
    permissions: int = 0,
    position: int = 1,
    is_default: bool = False,
    overwrites: dict[str, dict[str, int]] | None = None,
) -> dict:
    return {
        "id": role_id,
        "name": name,
        "position": position,
        "permissions": permissions,
        "managed": False,
        "is_default": is_default,
        "channel_overwrites": overwrites or {},
    }


def _channel(channel_id: int, name: str, *, private: bool | None = False) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": "text",
        "private": private,
        "nsfw": False,
        "restricted": False,
        "bot_can_send": True,
        "bot_can_manage_channels": True,
    }


def _guild_entry() -> dict:
    """問題のあるスナップショット（重大 1・注意 1・軽微 3 になる構成）。"""
    return {
        "id": GUILD,
        "name": "管理サーバー",
        "member_count": 12,
        "bot_top_role_position": 50,
        "bot_permissions": BOT_PERMS,
        "verification_level": "none",
        "explicit_content_filter": "disabled",
        "mfa_level": "disabled",
        "channels": [
            _channel(555, "mod-log", private=False),  # 管理ログチャンネルなのに公開
            _channel(556, "general", private=False),
            _channel(778, "公開監査ログ", private=False),
        ],
        "roles": [
            _role(
                1,
                "@everyone",
                permissions=0,
                position=0,
                is_default=True,
                overwrites={"556": {"allow": BITS["manage_webhooks"], "private": False}},
            ),
            _role(2, "管理者", permissions=ADMIN, position=40),
            _role(3, "メンバー", permissions=0, position=1),
        ],
    }


def _clean_entry() -> dict:
    return {
        "id": GUILD,
        "name": "管理サーバー",
        "member_count": 12,
        "bot_top_role_position": 50,
        "bot_permissions": BOT_PERMS,
        "verification_level": "medium",
        "explicit_content_filter": "all_members",
        "mfa_level": "require_2fa",
        "channels": [
            _channel(555, "mod-log", private=True),
            _channel(556, "general", private=False),
        ],
        "roles": [
            _role(1, "@everyone", permissions=0, position=0, is_default=True),
            _role(2, "管理者", permissions=ADMIN, position=40),
            _role(3, "メンバー", permissions=0, position=1),
        ],
    }


def _snapshot(entry: dict | None = None, **extra) -> dict:
    return {
        "ready": True,
        "guilds": [entry if entry is not None else _guild_entry()],
        "latency_ms": 5,
        **extra,
    }


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(_snapshot())
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def test_audit_page_shows_score_findings_and_hints(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200, page.text
        text = page.text
        # スコア: 100 - 15（@everyone の上書き）- 20（ログチャンネル公開）- 5 - 3 - 2 = 55 → ランク D。
        assert "55 / 100" in text
        assert "ランク D" in text
        assert "要改善" in text
        assert "検出した問題（5 件）" in text
        assert "「@everyone」にチャンネル管理の権限が許可されています" in text
        assert "ログチャンネルが「@everyone」に公開されています" in text
        assert "#general" in text
        assert "Discord の チャンネル設定 → 権限 → @everyone" in text
        assert "検証レベルが「なし」です" in text
        # 設定のヒント（減点対象ではない）も表示する。
        assert "設定のヒント（減点対象ではありません）" in text
        assert "お試し監視（ドライラン）が ON です" in text
        assert "隔離ロールが未設定です" in text
        # 機能設定のサブタブと、コマンドの案内。
        assert "feature-tabs" in text
        assert "/audit permissions" in text
        assert "読み取り専用" in text
        # 書き込みフォームは無い（読み取り専用）。
        assert f'action="/guilds/{GUILD}/audit' not in text
        assert f'href="/guilds/{GUILD}/audit" method' not in text


def test_audit_page_shows_clean_server_rank_a(seeded, snapshot):  # noqa: F811
    bot_bridge.set_snapshot(_snapshot(_clean_entry()))
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200
        assert "100 / 100" in page.text
        assert "ランク A" in page.text
        assert "検出した問題（0 件）" in page.text
        assert "問題は見つかりませんでした" in page.text


def test_audit_page_without_bot_snapshot_shows_reason(seeded, snapshot):  # noqa: F811
    bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200
        assert "監査できませんでした" in page.text
        assert "権限監査を実行できません" in page.text
        assert "安全度スコア" not in page.text
        # 「Bot 未起動」という禁止の言い回しは使わない。
        assert "Bot 未起動" not in page.text


def test_audit_page_uses_member_counts_action_when_bot_is_running(seeded, snapshot):  # noqa: F811
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"ok": True, "admin_members": 6, "admin_bots": 2}

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200
        assert "「管理者」権限を持つメンバー（人間）が 6 人います" in page.text
        assert "管理者権限のメンバー（人間）" in page.text
        assert "6" in page.text and "2" in page.text
    assert calls == [("perm_audit.member_counts", {"guild_id": GUILD})]


def test_audit_page_tolerates_failed_member_counts(seeded, snapshot):  # noqa: F811
    async def runner(name: str, payload: dict) -> dict:
        raise RuntimeError("Bot 側で集計できませんでした")

    bot_bridge.set_action_runner(runner)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200
        assert "管理者権限のメンバー数は Bot の接続状態では確認できませんでした" in page.text
        assert "—" in page.text


def test_audit_page_warns_when_snapshot_is_stale(seeded):  # noqa: F811
    calls: list[str] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append(name)
        return {"ok": True, "admin_members": 1, "admin_bots": 0}

    bot_bridge.set_snapshot(
        _snapshot(),
        now=datetime.now(UTC) - timedelta(seconds=200),
    )
    bot_bridge.set_action_runner(runner)
    try:
        with TestClient(_app(seeded)) as client:
            login(client)
            page = client.get(f"/guilds/{GUILD}/audit")
            assert page.status_code == 200
            assert "秒前に取得したもの" in page.text
            assert "90 秒を過ぎると古い可能性があります" in page.text
        # 古いスナップショットでは実人数を取りにいかない。
        assert calls == []
    finally:
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_audit_page_warns_when_the_gateway_is_disconnected(seeded):  # noqa: F811
    """切断中は、新しく見えるスナップショットでも切断前の状態であると警告し、実人数を取りにいかない。"""
    calls: list[str] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append(name)
        return {"ok": True, "admin_members": 4, "admin_bots": 0}

    bot_bridge.set_snapshot(_snapshot())
    bot_bridge.set_action_runner(runner)
    bot_bridge.set_gateway_connected(False)
    try:
        with TestClient(_app(seeded)) as client:
            login(client)
            page = client.get(f"/guilds/{GUILD}/audit")
            assert page.status_code == 200
            assert "Bot が Discord から切断中のため" in page.text
            assert "切断前の状態" in page.text
        assert calls == []
    finally:
        bot_bridge.set_gateway_connected(None)
        bot_bridge.set_action_runner(None)
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def test_audit_page_flags_enabled_logging_channel(seeded, snapshot):  # noqa: F811
    async def enable() -> None:
        database = Database(seeded)
        await database.connect()
        try:
            await audit_logging.save_config(database, GUILD, enabled=True, log_channel_id=778)
        finally:
            await database.close()

    asyncio.run(enable())
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200
        assert "詳細監査ログの送信先" in page.text
        assert "#公開監査ログ" in page.text


def test_audit_page_permissions_and_login(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        # 未ログインはログインへリダイレクト。
        response = client.get(f"/guilds/{GUILD}/audit", follow_redirects=False)
        assert response.status_code == 302
        login(client)
        # 権限のないギルドは 403。
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/audit").status_code == 403
        # MANAGE_GUILD だけでも閲覧できる（スナップショットが無いギルドは理由を表示）。
        allowed = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/audit")
        assert allowed.status_code == 200
        assert "監査できませんでした" in allowed.text


def test_audit_page_is_get_only(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/audit",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 405


def test_features_index_and_tabs_link_to_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        index = client.get(f"/guilds/{GUILD}/features")
        assert index.status_code == 200
        assert f'href="/guilds/{GUILD}/audit"' in index.text
        assert "権限監査" in index.text
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200
        assert f'href="/guilds/{GUILD}/audit"' in page.text
        assert "🔐 権限監査" in page.text
        # 親タブ（機能設定）が選ばれている。
        assert "機能設定" in page.text


def test_other_guilds_snapshot_is_not_mixed_into_the_audit(seeded, snapshot):  # noqa: F811
    """スナップショットに別ギルドの状態しか無いときは、その状態で監査しない。"""
    other = {**_guild_entry(), "id": MANAGE_GUILD_ONLY, "name": "管理権限"}
    bot_bridge.set_snapshot(_snapshot(other))
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/audit")
        assert page.status_code == 200
        assert "監査できませんでした" in page.text
        assert "55 / 100" not in page.text
