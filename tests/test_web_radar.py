"""Web ダッシュボードのサーバー防衛レーダー画面（`/guilds/{id}/radar`）のテスト。

- 画面が開けること・権限のないギルドは 403・CSP のインライン禁止
- 保存（ON/OFF・シャドウ・プリセット・除外ロール・通知先・重み・バンド）と監査ログ
- しきい値の検証（`低 < 中 < 高`）・同時編集（`revision`）・CSRF
- シミュレーションプレビュー（保存済みの参加記録に設定を当てる）
- JSON API（閲覧・保存・権限）
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, guild_settings
from services import dashboard as dashboard_service
from services import defense_radar as radar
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
# Bot のスナップショット（有効化の保存は「処置を実行できるか」を確かめるため、Bot の権限と
# 隔離ロールの階層が要る）。
SNAPSHOT = {
    "ready": True,
    "guilds": [
        {
            "id": GUILD,
            "name": "管理サーバー",
            "bot_top_role_position": 50,
            "bot_permissions": 8,
            "channels": [{"id": 555, "name": "radar-log", "type": "text", "private": False}],
            "roles": [
                {"id": 44, "name": "隔離", "position": 1, "managed": False, "is_default": False},
                {"id": 12, "name": "除外", "position": 1, "managed": False, "is_default": False},
            ],
        },
        {
            "id": MANAGE_GUILD_ONLY,
            "name": "管理権限",
            "bot_top_role_position": 50,
            "bot_permissions": 8,
            "channels": [],
            "roles": [
                {"id": 44, "name": "隔離", "position": 1, "managed": False, "is_default": False},
            ],
        },
    ],
    "latency_ms": 5,
}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})


def _run(coro):
    return asyncio.run(coro)


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _error(response) -> str:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "error=" in location, location
    return unquote(location)


async def _settings(path: Path, *, guild_id: int = GUILD) -> radar.RadarSettings:
    database = Database(path)
    await database.connect()
    try:
        return await radar.get_settings(database, guild_id)
    finally:
        await database.close()


async def _seed_quarantine_role(path: Path, *, guild_id: int = GUILD) -> None:
    database = Database(path)
    await database.connect()
    try:
        await guild_settings.update_settings(database, guild_id, quarantine_role_id=44)
    finally:
        await database.close()


async def _seed_join(path: Path, guild_id: int, user_id: int, facts: radar.SignalFacts) -> None:
    database = Database(path)
    await database.connect()
    try:
        await radar.record_join(database, guild_id, user_id, joined_at=datetime.now(UTC), facts=facts)
    finally:
        await database.close()


async def _audit_actions(path: Path, *, guild_id: int = GUILD) -> list[str]:
    database = Database(path)
    await database.connect()
    try:
        rows = await dashboard_service.list_logs(database, guild_id, limit=20)
        return [row.action for row in rows]
    finally:
        await database.close()


async def _radar_audit(path: Path, *, guild_id: int = GUILD) -> list[str]:
    database = Database(path)
    await database.connect()
    try:
        return [entry.summary for entry in await radar.list_audit(database, guild_id)]
    finally:
        await database.close()


class _FormParser(HTMLParser):
    """フォームの入力欄・選択肢を集める（チェックボックスの初期状態を見る）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, dict[str, Any]] = {}
        self.options: list[dict[str, Any]] = []
        self._select: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "select" and values.get("name"):
            self._select = values["name"]
            self.fields[self._select] = {"tag": "select", "options": []}
        elif tag == "option" and self._select:
            option = {"value": values.get("value", ""), "selected": "selected" in values, "text": ""}
            self.options.append(option)
            self.fields[self._select]["options"].append(option)
        elif tag == "input" and values.get("name"):
            self.fields[values["name"]] = {
                "tag": values.get("type", "text"),
                "value": values.get("value", ""),
                "checked": "checked" in values,
            }

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._select = None


def _form_fields(page: str) -> dict[str, dict[str, Any]]:
    parser = _FormParser()
    parser.feed(page)
    return parser.fields


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_radar_page_renders(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.get(f"/guilds/{GUILD}/radar")
    assert response.status_code == 200, response.text
    assert "サーバー防衛レーダー" in response.text
    assert "feature-tabs" in response.text
    assert "🛡️ 防衛レーダー" in response.text
    assert "安全側の原則" in response.text
    assert "シミュレーションプレビュー" in response.text
    assert "要確認キュー" in response.text
    assert "監査ログ" in response.text


def test_radar_page_is_403_without_permission(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/radar").status_code == 403


def test_radar_page_follows_the_csp_without_inline_code(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.get(f"/guilds/{GUILD}/radar")
    csp = response.headers["Content-Security-Policy"]
    assert "script-src 'self';" in csp
    assert "'unsafe-inline'" not in csp
    assert "<script>" not in response.text
    assert " style=" not in response.text


def test_radar_page_shows_safe_defaults(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/radar").text
    fields = _form_fields(page)
    assert fields["enabled"]["checked"] is False, "既定は無効（明示 opt-in）"
    assert fields["shadow_mode"]["checked"] is True, "既定はシャドウ運用"
    assert fields["band_low_threshold"]["value"] == "30"
    assert fields["band_mid_threshold"]["value"] == "60"
    assert fields["band_high_threshold"]["value"] == "85"
    assert fields["grace_seconds"]["value"] == "600"
    assert "自動キック / 自動 BAN は提供しません" in page


# --------------------------------------------------------------------------- #
# 保存
# --------------------------------------------------------------------------- #
def _payload(**overrides) -> dict[str, Any]:
    values: dict[str, Any] = {
        "revision": "0",
        "preset": radar.PRESET_STANDARD,
        "grace_seconds": "900",
        "log_channel_id": "",
        "exempt_role_ids": "",
        "notify_role_ids": "",
        "band_low_enabled": "1",
        "band_low_threshold": "30",
        "band_low_action": radar.ACTION_QUEUE,
        "band_low_duration_seconds": "0",
        "band_low_auto_release": "1",
        "band_low_require_mod_approval": "",
        "band_low_notify_channel_id": "",
        "band_mid_enabled": "1",
        "band_mid_threshold": "60",
        "band_mid_action": radar.ACTION_EXTRA_VERIFY,
        "band_mid_duration_seconds": "1800",
        "band_mid_auto_release": "1",
        "band_mid_require_mod_approval": "",
        "band_mid_notify_channel_id": "",
        "band_high_enabled": "1",
        "band_high_threshold": "85",
        "band_high_action": radar.ACTION_QUARANTINE,
        "band_high_duration_seconds": "3600",
        "band_high_auto_release": "1",
        "band_high_require_mod_approval": "1",
        "band_high_notify_channel_id": "",
    }
    for spec in radar.SIGNALS:
        values[f"signal_{spec.key}_weight"] = str(spec.default_weight)
        values[f"signal_{spec.key}_enabled"] = "1"
    values.update(overrides)
    return values


def test_save_updates_settings_and_records_audit(seeded, snapshot):  # noqa: F811
    _run(_seed_quarantine_role(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={
                "csrf": me["csrf"],
                **_payload(enabled="1", shadow_mode="1", exempt_role_ids="12", log_channel_id="555"),
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers
    settings = _run(_settings(seeded))
    assert settings.enabled is True
    assert settings.shadow_mode is True
    assert settings.grace_seconds == 900
    assert settings.exempt_role_ids == [12]
    assert settings.log_channel_id == 555
    assert settings.revision == 1
    assert "radar.update" in _run(_audit_actions(seeded))
    assert any("防衛レーダーの設定を変更" in summary for summary in _run(_radar_audit(seeded)))


def test_save_unchecks_turn_settings_off(seeded, snapshot):  # noqa: F811
    _run(_seed_quarantine_role(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(enabled="1", shadow_mode="1")},
            follow_redirects=False,
        )
        page = client.get(f"/guilds/{GUILD}/radar").text
        fields = _form_fields(page)
        revision = fields["revision"]["value"]
        assert fields["enabled"]["checked"] is True
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(revision=revision, band_low_enabled="1")},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    settings = _run(_settings(seeded))
    assert settings.enabled is False, "チェックを外した保存で OFF になる"
    assert settings.shadow_mode is False, "シャドウ運用もチェックを外せば OFF"


def test_save_weights_and_band_edits(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={
                "csrf": me["csrf"],
                **_payload(
                    band_mid_threshold="55",
                    band_high_require_mod_approval="",
                    signal_new_account_weight="10",
                    signal_no_avatar_enabled="",
                ),
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    settings = _run(_settings(seeded))
    assert settings.bands[radar.BAND_MID].threshold == 55
    assert settings.bands[radar.BAND_HIGH].require_mod_approval is False
    assert settings.weight("new_account") == 10
    assert settings.signal_enabled("no_avatar") is False
    assert settings.preset == radar.PRESET_CUSTOM


def test_save_preset_resets_bands(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(preset=radar.PRESET_STRICT)},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    settings = _run(_settings(seeded))
    assert settings.preset == radar.PRESET_STRICT
    assert [band.threshold for band in settings.band_list] == [20, 45, 75]


def test_save_rejects_invalid_thresholds(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(band_mid_threshold="20")},
            follow_redirects=False,
        )
        assert "低 < 中 < 高" in _error(response)
    settings = _run(_settings(seeded))
    assert settings.stored is False, "拒否された保存は書き込まない"


def test_save_rejects_invalid_action_and_grace(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        bad_action = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(band_low_action="kick")},
            follow_redirects=False,
        )
        assert "動作" in _error(bad_action)
        bad_grace = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(grace_seconds="999999")},
            follow_redirects=False,
        )
        assert "猶予時間" in _error(bad_grace)
    assert _run(_settings(seeded)).stored is False


def test_save_rejects_a_stale_revision(seeded, snapshot):  # noqa: F811
    _run(_seed_quarantine_role(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(enabled="1", shadow_mode="1")},
            follow_redirects=False,
        )
        stale = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(enabled="")},
            follow_redirects=False,
        )
        assert "変更されました" in _error(stale)
    assert _run(_settings(seeded)).enabled is True


def test_save_requires_csrf(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(f"/guilds/{GUILD}/radar", data=_payload(enabled="1"), follow_redirects=False)
        assert response.status_code == 403
    assert _run(_settings(seeded)).stored is False


def test_save_requires_manage_guild(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        forbidden = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/radar",
            data={"csrf": me["csrf"], **_payload()},
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
    assert _run(_settings(seeded, guild_id=NO_PERMISSION_GUILD)).stored is False


def test_manage_guild_only_can_save(seeded, snapshot):  # noqa: F811
    _run(_seed_quarantine_role(seeded, guild_id=MANAGE_GUILD_ONLY))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/radar",
            data={"csrf": me["csrf"], **_payload(enabled="1", shadow_mode="1")},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert _run(_settings(seeded, guild_id=MANAGE_GUILD_ONLY)).enabled is True


# --------------------------------------------------------------------------- #
# シミュレーション
# --------------------------------------------------------------------------- #
def test_simulate_shows_counts(seeded):  # noqa: F811
    _run(
        _seed_join(
            seeded,
            GUILD,
            1,
            radar.SignalFacts(account_age_hours=2, has_avatar=False, joins_10m=6),
        )
    )
    _run(_seed_join(seeded, GUILD, 2, radar.SignalFacts(account_age_hours=500, has_avatar=True)))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(f"/guilds/{GUILD}/radar/simulate", data={"csrf": me["csrf"]})
    assert response.status_code == 200, response.text
    assert "対象: 2 件の参加記録" in response.text
    assert "シミュレーションを実行しました" in response.text
    assert "低" in response.text and "中" in response.text


def test_simulate_requires_csrf(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(f"/guilds/{GUILD}/radar/simulate", data={})
    assert response.status_code == 403


# --------------------------------------------------------------------------- #
# JSON API
# --------------------------------------------------------------------------- #
def test_api_reads_the_settings(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.get(f"/api/guilds/{GUILD}/radar")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["enabled"] is False and data["shadow_mode"] is True
    assert data["bands"]["low"]["threshold"] == 30
    assert {signal["key"] for signal in data["signals"]} == set(radar.SIGNAL_KEYS)
    assert data["queue"] == [] and data["audit"] == []


def test_api_updates_the_settings(seeded, snapshot):  # noqa: F811
    _run(_seed_quarantine_role(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        payload = {
            "csrf": me["csrf"],
            "enabled": True,
            "shadow_mode": False,
            "preset": radar.PRESET_STRICT,
            "grace_seconds": 0,
            "bands": {"low": {"threshold": 25}},
            "signal_weights": {"new_account": {"weight": 5, "enabled": False}},
        }
        response = client.put(f"/api/guilds/{GUILD}/radar", json=payload)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["enabled"] is True and data["shadow_mode"] is False
        assert data["grace_seconds"] == 0
        assert data["bands"]["low"]["threshold"] == 25
        assert data["signal_weights"]["new_account"] == {"weight": 5, "enabled": False}
        assert data["changes"]
    assert "radar.update" in _run(_audit_actions(seeded))


def test_api_rejects_invalid_values_and_stale_revision(seeded, snapshot):  # noqa: F811
    _run(_seed_quarantine_role(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        bad = client.put(
            f"/api/guilds/{GUILD}/radar",
            json={"csrf": me["csrf"], "bands": {"mid": {"threshold": 1}}},
        )
        assert bad.status_code == 400
        assert "低 < 中 < 高" in bad.json()["detail"]
        client.put(f"/api/guilds/{GUILD}/radar", json={"csrf": me["csrf"], "enabled": True})
        stale = client.put(
            f"/api/guilds/{GUILD}/radar",
            json={"csrf": me["csrf"], "revision": 0, "enabled": False},
        )
        assert stale.status_code == 400
        assert "変更されました" in stale.json()["detail"]
    assert _run(_settings(seeded)).enabled is True


def test_api_requires_csrf_and_permission(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        no_csrf = client.put(f"/api/guilds/{GUILD}/radar", json={"enabled": True})
        assert no_csrf.status_code == 403
        no_permission = client.put(
            f"/api/guilds/{NO_PERMISSION_GUILD}/radar",
            json={"csrf": me["csrf"], "enabled": True},
        )
        assert no_permission.status_code == 403
    assert _run(_settings(seeded)).stored is False


def test_api_read_is_403_without_permission(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/api/guilds/{NO_PERMISSION_GUILD}/radar").status_code == 403


# --------------------------------------------------------------------------- #
# レビュー対応（フォームの選択肢・カテゴリ上限・シミュレーションの権限・真偽値）
# --------------------------------------------------------------------------- #
def test_page_options_use_the_radar_presets_and_actions(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/radar").text
    assert '<option value="loose"' in page
    assert '<option value="custom"' in page
    assert '<option value="quarantine"' in page
    assert '<option value="extra_verify"' in page
    assert 'value="relaxed"' not in page


def test_save_category_caps_changes_scoring(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(cap_account="5", cap_velocity="7")},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers
    settings = _run(_settings(seeded))
    assert settings.category_caps["account"] == 5
    assert settings.category_caps["velocity"] == 7
    assert settings.category_caps["verification"] == radar.CATEGORY_CAPS["verification"]
    # 実際の採点にも反映される。
    facts = radar.SignalFacts(account_age_hours=1, has_avatar=False, joins_10m=9)
    breakdown = radar.score_facts(facts, settings)
    by_key = {item.key: item.points for item in breakdown.items}
    assert by_key["new_account"] == 5


def test_save_clears_the_log_channel(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(log_channel_id="555")},
            follow_redirects=False,
        )
        assert _run(_settings(seeded)).log_channel_id == 555
        revision = _run(_settings(seeded)).revision
        cleared = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(revision=str(revision), log_channel_id="")},
            follow_redirects=False,
        )
        assert "saved=1" in cleared.headers["location"], cleared.headers
    assert _run(_settings(seeded)).log_channel_id is None


def test_simulate_requires_manage_guild(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{NO_PERMISSION_GUILD}/radar/simulate",
            data={"csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 403
        allowed = client.post(f"/guilds/{MANAGE_GUILD_ONLY}/radar/simulate", data={"csrf": me["csrf"]})
        assert allowed.status_code == 200


def test_api_treats_false_strings_as_false(seeded, snapshot):  # noqa: F811
    _run(_seed_quarantine_role(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        client.put(f"/api/guilds/{GUILD}/radar", json={"csrf": me["csrf"], "enabled": True})
        revision = _run(_settings(seeded)).revision
        response = client.put(
            f"/api/guilds/{GUILD}/radar",
            json={"csrf": me["csrf"], "revision": revision, "enabled": "false", "shadow_mode": "false"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["enabled"] is False
        assert response.json()["shadow_mode"] is False
        bad = client.put(
            f"/api/guilds/{GUILD}/radar",
            json={"csrf": me["csrf"], "revision": response.json()["revision"], "enabled": "maybe"},
        )
        assert bad.status_code == 400


def test_api_accepts_category_caps(seeded):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GUILD}/radar",
            json={"csrf": me["csrf"], "category_caps": {"history": 3}},
        )
        assert response.status_code == 200, response.text
        assert response.json()["category_caps"]["history"] == 3
        bad = client.put(
            f"/api/guilds/{GUILD}/radar",
            json={"csrf": me["csrf"], "category_caps": {"unknown": 3}},
        )
        assert bad.status_code == 400


def test_enable_is_refused_when_the_bot_is_offline(seeded):  # noqa: F811
    """Bot が動いていないと処置を実行できるか確かめられないので、有効化の保存はしない（fail-closed）。"""
    # 他のテストが残したスナップショットに依存しない（並列実行の順序で落ちないように）。
    bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(enabled="1")},
            follow_redirects=False,
        )
        assert "Bot が起動していない" in _error(response)
    assert _run(_settings(seeded)).stored is False
    # 有効にしない保存（記録だけ）はできる。
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/radar",
            data={"csrf": me["csrf"], **_payload(grace_seconds="300")},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"], response.headers
    assert _run(_settings(seeded)).enabled is False
