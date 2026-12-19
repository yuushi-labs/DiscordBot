"""Web ダッシュボードの設定画面：厳しさ設定（プリセット）としきい値の整合のテスト。

設定画面の JS（`web/static/settings.js`）は、厳しさ設定を変えたとき手を入れていないしきい値を
新しいプリセットの値へ書き換える。ここでは、その JS が届かない・無効・画面を通さない
送信でもサーバー側（`web/app.py` の `normalize_preset_thresholds`）で同じ結果になること、
入力し直した値だけが上書きとして残ること、不正なプリセットや段階順に矛盾する値を
保存しないことを固定する。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from services import guild_settings, heat, tuning
from services.database import Database
from web.app import create_app

from .test_web import (  # noqa: F401
    GOOD_GUILD,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

STAGES = ("delete", "warn", "timeout", "quarantine", "kick", "ban")


def _defaults(preset: str) -> dict[str, float]:
    """プリセットの既定しきい値（上書きなし）。"""
    return {str(stage): value for stage, value in heat.thresholds_for(preset, None).items()}


def _threshold_fields(preset: str, **edited: float) -> dict[str, str]:
    """画面が出すしきい値（`preset` の既定値）を `threshold_*` のフォーム値にする。

    `edited` で指定した段階だけ、利用者が入力し直した値にする。
    """
    defaults = _defaults(preset)
    fields = {f"threshold_{stage}": f"{defaults[stage]:g}" for stage in STAGES}
    for stage, value in edited.items():
        fields[f"threshold_{stage}"] = f"{value:g}"
    return fields


def _effective(fetched: dict) -> dict[str, float]:
    """API が返した設定で実際に使われる段階しきい値。"""
    return {str(stage): value for stage, value in heat.thresholds_for(fetched["preset"], fetched["overrides"]).items()}


def _app(path: Path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _post_settings(client: TestClient, **fields: str):
    me = client.get("/api/me").json()
    data = {"csrf": me["csrf"], "dry_run": "1"}
    data.update(fields)
    return client.post(f"/guilds/{GOOD_GUILD}/settings", data=data, follow_redirects=False)


def _seed_override(path: Path, overrides: dict) -> None:
    """保存済みの数値上書きを作る（画面に出ていた値を再現する）。"""

    async def seed() -> None:
        database = Database(path)
        await database.connect()
        try:
            await guild_settings.update_settings(database, GOOD_GUILD, overrides=overrides)
        finally:
            await database.close()

    asyncio.run(seed())


def test_preset_change_applies_when_the_client_script_did_not_run(seeded):  # noqa: F811
    """JS なし送信（旧プリセットの値がそのまま届く）でも、選んだ厳しさ設定が効く。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        before = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
        assert before["preset"] == "standard"
        # 画面の値（標準のしきい値）をそのまま送り、厳しさ設定だけを厳格にする。
        response = _post_settings(client, preset="strict", **_threshold_fields("standard"))
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
    assert fetched["preset"] == "strict"
    # 旧標準の値が上書きとして固定されず、厳格の既定値になる。
    assert not fetched["overrides"].get("thresholds")
    assert _effective(fetched) == pytest.approx(_defaults("strict"))


def test_preset_change_does_not_pin_the_values_the_client_script_wrote(seeded):  # noqa: F811
    """JS が書き換えた後の値（新しいプリセットの既定値）も、上書きとして残さない。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        response = _post_settings(client, preset="relaxed", **_threshold_fields("relaxed"))
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
    assert fetched["preset"] == "relaxed"
    assert not fetched["overrides"].get("thresholds")
    assert _effective(fetched) == pytest.approx(_defaults("relaxed"))


def test_preset_change_keeps_a_threshold_the_user_edited(seeded):  # noqa: F811
    """入力し直した段階だけは上書きとして残し、ほかは新しいプリセットの値にする。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        response = _post_settings(client, preset="strict", **_threshold_fields("standard", delete=3.0))
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
    assert fetched["preset"] == "strict"
    assert fetched["overrides"]["thresholds"] == {"delete": 3.0}
    effective = _effective(fetched)
    assert effective["delete"] == pytest.approx(3.0)
    assert effective["warn"] == pytest.approx(_defaults("strict")["warn"])


def test_preset_change_replaces_an_old_override_that_was_left_alone(seeded):  # noqa: F811
    """保存済みの上書きも、手を入れずにプリセットを変えたら新しい設定の値に戻る。"""
    _seed_override(seeded, {"thresholds": {"ban": 40.0}})
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        assert 'value="40"' in page.text  # 画面には上書きした値が出ている
        response = _post_settings(client, preset="strict", **_threshold_fields("standard", ban=40.0))
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
    assert fetched["preset"] == "strict"
    assert not fetched["overrides"].get("thresholds")
    assert _effective(fetched)["ban"] == pytest.approx(_defaults("strict")["ban"])


def test_preset_change_handles_an_override_rounded_by_the_settings_page(seeded):  # noqa: F811
    """画面が `%g` で丸めて出した値を送り返しても、未編集として扱う（Qodo 指摘）。"""
    _seed_override(seeded, {"thresholds": {"ban": 40.123456789}})
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
        # 画面の入力欄は有効数字 6 桁で丸めた値を出す（40.123456789 → 40.1235）。
        assert 'value="40.1235"' in page.text
        response = _post_settings(client, preset="strict", **_threshold_fields("standard", ban=40.1235))
        assert response.status_code == 302
        assert "saved=1" in response.headers["location"]
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
    assert fetched["preset"] == "strict"
    assert not fetched["overrides"].get("thresholds")
    assert _effective(fetched)["ban"] == pytest.approx(_defaults("strict")["ban"])


def test_settings_reject_an_unknown_preset(seeded):  # noqa: F811
    """画面を通さない送信でも、知らない厳しさ設定は保存しない。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        response = _post_settings(client, preset="chaos", **_threshold_fields("standard"))
        assert response.status_code == 302
        location = unquote(response.headers["location"])
        assert "saved=1" not in location
        assert "厳しさ設定" in location
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
    assert fetched["preset"] == "standard"


def test_settings_reject_thresholds_out_of_stage_order(seeded):  # noqa: F811
    """段階順（削除 → … → BAN）に反するしきい値は、フォームからでも保存しない。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        response = _post_settings(client, preset="strict", **_threshold_fields("standard", delete=20.0))
        assert response.status_code == 302
        location = unquote(response.headers["location"])
        assert "saved=1" not in location
        assert "しきい値" in location
        fetched = client.get(f"/api/guilds/{GOOD_GUILD}/settings").json()
    assert fetched["preset"] == "standard"
    assert not fetched["overrides"].get("thresholds")


def test_api_preset_change_with_the_old_thresholds_still_applies_the_preset(seeded):  # noqa: F811
    """API でも、旧プリセットの値のまま送られたしきい値で新しい設定を潰さない。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={
                "preset": "strict",
                "thresholds": _defaults("standard"),
                "csrf": me["csrf"],
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
    assert data["preset"] == "strict"
    assert not data["overrides"].get("thresholds")
    assert _effective(data) == pytest.approx(_defaults("strict"))


def test_api_ignores_a_threshold_for_a_stage_without_a_threshold(seeded):  # noqa: F811
    """`none`（段階なし）のようなしきい値を持たない段階で 500 にしない（CodeRabbit 指摘）。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"preset": "strict", "thresholds": {"none": 1}, "csrf": me["csrf"]},
        )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["preset"] == "strict"
    # しきい値を持たない段階は上書きに入らない（変更前の `_clean_overrides()` と同じ振る舞い）。
    assert not (data["overrides"].get("thresholds") or {}).get("none")


def test_api_null_threshold_clears_the_override(seeded):  # noqa: F811
    """API の `thresholds` に `null` を渡すと、その段階の上書きを外してプリセットの値に戻す。"""
    _seed_override(seeded, {"thresholds": {"ban": 40.0}})
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.put(
            f"/api/guilds/{GOOD_GUILD}/settings",
            json={"thresholds": {"ban": None}, "csrf": me["csrf"]},
        )
        assert response.status_code == 200, response.text
        data = response.json()
    assert not data["overrides"].get("thresholds")
    assert _effective(data)["ban"] == pytest.approx(tuning.STANDARD_THRESHOLDS["ban"])


def test_settings_page_exposes_the_preset_baseline_for_the_client_script(seeded):  # noqa: F811
    """しきい値の自動計算に使う基準値・倍率は、テンプレートがサーバーの定義から渡す。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GOOD_GUILD}/settings")
    assert page.status_code == 200
    for stage in STAGES:
        assert f'data-base="{tuning.STANDARD_THRESHOLDS[stage]:g}"' in page.text
    for multiplier in tuning.PRESET_MULTIPLIERS.values():
        assert f'data-multiplier="{multiplier}"' in page.text
