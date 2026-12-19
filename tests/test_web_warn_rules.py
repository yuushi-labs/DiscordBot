"""Web ダッシュボードの警告ルール（警告の累積オート処置）画面のテスト。

- 画面が開けること・権限のないギルドは 403
- Discord の `/warnrule` と同じ権限（`manage_guild`）・入力の検証
- 作成は既定 OFF・CSRF なしの拒否・同時編集（`revision`）の検出
- ON/OFF・削除と監査ログ
"""

from __future__ import annotations

import asyncio
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import discord
import pytest
from fastapi.testclient import TestClient

from services import bot_bridge, warn_escalation
from services import dashboard as dashboard_service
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
SNAPSHOT = {
    "ready": True,
    "guilds": [
        {"id": GUILD, "name": "管理サーバー", "bot_top_role_position": 50, "channels": [], "roles": []},
    ],
    "latency_ms": 5,
}


@pytest.fixture
def snapshot():
    bot_bridge.set_snapshot(SNAPSHOT)
    try:
        yield
    finally:
        bot_bridge.set_action_runner(None)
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


async def _rules(path: Path, *, guild_id: int = GUILD):
    database = Database(path)
    await database.connect()
    try:
        return await warn_escalation.list_rules(database, guild_id)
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


async def _create_rule_for(path: Path, guild_id: int, *, threshold: int = 3, **kwargs):
    database = Database(path)
    await database.connect()
    try:
        return await warn_escalation.create_rule(database, guild_id=guild_id, threshold=threshold, **kwargs)
    finally:
        await database.close()


async def _seed_rule(path: Path, *, threshold: int = 3, **kwargs) -> int:
    database = Database(path)
    await database.connect()
    try:
        rule = await warn_escalation.create_rule(
            database, guild_id=GUILD, threshold=threshold, action="timeout", duration_seconds=600, **kwargs
        )
        return rule.id
    finally:
        await database.close()


class _WarnFormParser(HTMLParser):
    """画面のフォームごとに、送信ボタン・入力欄・選択肢の `disabled` を集める。

    サーバーが描画した HTML をそのまま見る（押すとサーバーに拒否されるボタンが有効になっていないかを確かめる）。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict[str, Any]] = []
        self._form: dict[str, Any] | None = None
        self._item: dict[str, Any] | None = None
        self._select: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form":
            self._form = {"action": values.get("action", ""), "buttons": [], "fields": [], "options": []}
            return
        if self._form is None:
            return
        if tag == "button":
            if self._item is not None:
                self._flush("button")
            self._item = {"disabled": "disabled" in values, "text": ""}
        elif tag == "option":
            if self._item is not None:
                self._flush("option")
            self._item = {
                "value": values.get("value", ""),
                "select": self._select,
                "allowed": values.get("data-allowed"),
                "disabled": "disabled" in values,
                "selected": "selected" in values,
                "text": "",
            }
        elif tag in {"input", "select"} and values.get("name"):
            self._form["fields"].append({"name": values["name"], "disabled": "disabled" in values})
            self._select = values["name"] if tag == "select" else self._select

    def handle_data(self, data: str) -> None:
        if self._item is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._form is not None:
            self.forms.append(self._form)
            self._form = None
            self._select = None
        elif tag == "select":
            self._select = None
        elif tag in {"button", "option"} and self._item is not None:
            self._flush(tag)

    def _flush(self, tag: str) -> None:
        assert self._item is not None and self._form is not None
        self._item["text"] = " ".join("".join(self._text).split())
        self._form["buttons" if tag == "button" else "options"].append(self._item)
        self._item = None
        self._text = []


def _forms(page: str) -> dict[str, dict[str, Any]]:
    parser = _WarnFormParser()
    parser.feed(page)
    return {form["action"]: form for form in parser.forms}


def _action_options(form: dict[str, Any]) -> list[dict[str, Any]]:
    """フォームの「処置」セレクトの選択肢（タイムアウトの長さの選択肢を除く）。"""
    return [option for option in form["options"] if option["select"] == "action"]


def _seed_every_action(path: Path, guild_id: int) -> list[warn_escalation.WarnRule]:
    """タイムアウト・キック・BAN のルールを 1 件ずつ作る（しきい値は重ならないように）。"""
    rules = []
    for threshold, action in ((3, "timeout"), (4, "kick"), (5, "ban")):
        extra = {"duration_seconds": 600} if action == "timeout" else {}
        rules.append(_run(_create_rule_for(path, guild_id, threshold=threshold, action=action, **extra)))
    return rules


# 追加のサーバー: 「サーバー管理」と「メンバーをタイムアウト」だけを持つ（処置ごとの権限の違いを見る）。
MODERATOR_GUILD = 500
MODERATOR_PERMISSIONS = discord.Permissions(manage_guild=True, moderate_members=True).value


class ModeratorOAuth(FakeOAuth):
    """「サーバー管理」と「メンバーをタイムアウト」だけを持つサーバーを足す。"""

    async def fetch_guilds(self, token: str) -> list[dict]:
        guilds = await super().fetch_guilds(token)
        return [
            *guilds,
            {
                "id": str(MODERATOR_GUILD),
                "name": "モデレート",
                "permissions": str(MODERATOR_PERMISSIONS),
                "icon": None,
                "owner": False,
            },
        ]


# --------------------------------------------------------------------------- #
# 画面
# --------------------------------------------------------------------------- #
def test_warn_page_renders_with_the_feature_tabs(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.get(f"/guilds/{GUILD}/warn")
    assert response.status_code == 200, response.text
    assert "警告ルール" in response.text
    assert "feature-tabs" in response.text
    assert "機能設定" in response.text
    assert "まだルールがありません" in response.text


def test_warn_page_is_403_without_permission(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        assert client.get(f"/guilds/{NO_PERMISSION_GUILD}/warn").status_code == 403


def test_warn_page_shows_the_per_action_permissions(seeded, snapshot):  # noqa: F811
    """ルールの変更に必要な権限を、「サーバー管理」だけでなく処置ごとの権限も分かる形で出す。"""
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/warn").text
    assert "MANAGE_GUILD" in page and "サーバー管理" in page
    # タイムアウト・キック・BAN のそれぞれの Discord 権限も示す（ルールの変更に必要）。
    for label in ("メンバーをタイムアウト", "メンバーをキック", "メンバーをBAN"):
        assert label in page, label
    for permission in ("MODERATE_MEMBERS", "KICK_MEMBERS", "BAN_MEMBERS"):
        assert permission in page, permission
    assert "ON/OFF" in page, "ON/OFF の切り替えにも同じ権限が要ることを伝える"
    # 結果不明は画面から状態を書き換えず、Discord と `/history` で確かめる運用を案内する。
    assert "別の状態に書き換える機能はありません" in page
    assert "/history" in page


def _rule_forms(forms: dict[str, dict[str, Any]], guild_id: int, rule_id: int) -> dict[str, dict[str, Any]]:
    base = f"/guilds/{guild_id}/warn/{rule_id}"
    return {
        "save": forms[base],
        "toggle": forms[f"{base}/toggle"],
        "delete": forms[f"{base}/delete"],
    }


RULE_FIELDS = {"threshold", "window_days", "action", "duration_value", "duration_unit", "reason"}


def test_rule_buttons_are_disabled_when_the_action_permission_is_missing(seeded, snapshot):  # noqa: F811
    """`MANAGE_GUILD` だけの利用者には、処置の権限が無いルールの変更・ON/OFF・削除を押させない。

    今までは `MANAGE_GUILD` だけでボタンが有効になり、押すとサーバーに拒否されていた（表示と認可の不整合）。
    """
    rules = _seed_every_action(seeded, MANAGE_GUILD_ONLY)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/warn")
    assert page.status_code == 200, page.text
    forms = _forms(page.text)
    for rule in rules:
        forms_of_rule = _rule_forms(forms, MANAGE_GUILD_ONLY, rule.id)
        for name, form in forms_of_rule.items():
            assert form["buttons"][0]["disabled"] is True, (rule.action, name, form["buttons"])
        disabled_fields = {field["name"] for field in forms_of_rule["save"]["fields"] if field["disabled"]}
        assert disabled_fields >= RULE_FIELDS, (rule.action, disabled_fields)
        # 編集フォームの処置の選択肢も、選ぶと拒否される処置を選べないようにする。
        assert all(option["allowed"] == "0" and option["disabled"] for option in _action_options(forms_of_rule["save"]))
    # 追加フォームも、どの処置も権限が無いので押せない（セレクト本体も選択肢も無効）。
    add = forms[f"/guilds/{MANAGE_GUILD_ONLY}/warn"]
    options = _action_options(add)
    assert [option["value"] for option in options] == ["timeout", "kick", "ban"]
    assert all(option["allowed"] == "0" and option["disabled"] for option in options)
    assert {field["name"]: field["disabled"] for field in add["fields"]}["action"] is True, (
        "全処置の権限が無いときは、追加フォームの処置のセレクト本体も無効"
    )
    assert add["buttons"][0]["disabled"] is True
    for label in ("メンバーをタイムアウト", "メンバーをキック", "メンバーをBAN"):
        assert label in page.text, label
    assert "権限なし" in page.text


def test_rule_buttons_are_enabled_for_an_administrator(seeded, snapshot):  # noqa: F811
    """管理者（全権限）には、どの処置のルールも変更・ON/OFF・削除を許し、追加も選べる。"""
    rules = _seed_every_action(seeded, GUILD)
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/warn")
    assert page.status_code == 200, page.text
    forms = _forms(page.text)
    for rule in rules:
        forms_of_rule = _rule_forms(forms, GUILD, rule.id)
        for name, form in forms_of_rule.items():
            assert form["buttons"][0]["disabled"] is False, (rule.action, name)
        disabled_fields = {field["name"] for field in forms_of_rule["save"]["fields"] if field["disabled"]}
        assert disabled_fields == set(), (rule.action, disabled_fields)
        options = _action_options(forms_of_rule["save"])
        assert all(option["allowed"] == "1" and option["disabled"] is False for option in options)
        assert [option["value"] for option in options if option["selected"]] == [rule.action]
    add = forms[f"/guilds/{GUILD}/warn"]
    options = _action_options(add)
    assert all(option["allowed"] == "1" and option["disabled"] is False for option in options)
    assert options[0]["selected"] is True, "追加の初期選択はタイムアウト（最初の処置）"
    assert {field["name"]: field["disabled"] for field in add["fields"]}["action"] is False
    assert add["buttons"][0]["disabled"] is False
    assert all("権限なし" not in option["text"] for option in options)


def test_rule_buttons_follow_the_permission_of_each_action(seeded, snapshot):  # noqa: F811
    """処置ごとの権限で切り替わる（「サーバー管理」＋タイムアウトだけなら、キック・BAN のルールの保存・ON/OFF・削除だけ無効）。

    入力欄と処置のセレクトは、今の処置が未許可でも権限のある処置へ変更できるよう有効のまま
    （BAN・キックの権限を失った管理者が、既存のルールをタイムアウトへ下げられなくなる行き止まりを作らない）。
    """
    rules = _seed_every_action(seeded, MODERATOR_GUILD)
    with TestClient(create_app(settings=web_settings(seeded.parent), oauth_client=ModeratorOAuth())) as client:
        login(client)
        page = client.get(f"/guilds/{MODERATOR_GUILD}/warn")
    assert page.status_code == 200, page.text
    forms = _forms(page.text)
    allowed = {"timeout": True, "kick": False, "ban": False}
    for rule in rules:
        forms_of_rule = _rule_forms(forms, MODERATOR_GUILD, rule.id)
        # 入力欄とセレクト自体は有効（未許可の処置は `<option>` 側で無効）。
        fields = {field["name"]: field["disabled"] for field in forms_of_rule["save"]["fields"]}
        assert {name for name in RULE_FIELDS if fields[name]} == set(), (rule.action, fields)
        # 保存ボタンの初期状態は「今の処置」の権限で決まる（未許可のままでは押せない）。
        assert forms_of_rule["save"]["buttons"][0]["disabled"] is (not allowed[rule.action]), rule.action
        # ON/OFF・削除は今の処置に権限があるときだけ有効（許可された処置へ保存し直せば有効になる）。
        assert forms_of_rule["toggle"]["buttons"][0]["disabled"] is (not allowed[rule.action]), rule.action
        assert forms_of_rule["delete"]["buttons"][0]["disabled"] is (not allowed[rule.action]), rule.action
        # 権限のある処置だけを選べ、今の処置は（未許可でも）選択状態として残る。
        options = _action_options(forms_of_rule["save"])
        assert {option["value"]: option["disabled"] for option in options} == {
            "timeout": False,
            "kick": True,
            "ban": True,
        }
        assert [option["value"] for option in options if option["selected"]] == [rule.action]
    add = forms[f"/guilds/{MODERATOR_GUILD}/warn"]
    options = _action_options(add)
    assert {option["value"]: option["allowed"] for option in options} == {"timeout": "1", "kick": "0", "ban": "0"}
    assert options[0]["selected"] is True, "作れる処置（タイムアウト）が最初から選ばれている"
    assert {field["name"]: field["disabled"] for field in add["fields"]}["action"] is False, (
        "1 つでも扱える処置があれば、追加フォームのセレクトは操作できる"
    )
    assert add["buttons"][0]["disabled"] is False
    # 押せないルールには、必要な権限を注記する（押せるタイムアウトのルールには出さない）。
    assert "「メンバーをキック」" in page.text and "「メンバーをBAN」" in page.text
    assert "「メンバーをタイムアウト」の権限" not in page.text


def test_a_rule_without_the_action_permission_can_be_changed_to_an_allowed_action(seeded, snapshot):  # noqa: F811
    """処置の権限を失った既存ルールを、権限のある処置へ変更（ダウングレード）できる。

    `manage_guild`＋`moderate_members` の管理者は、既存の BAN / キックのルールをタイムアウトへ変更できる
    （サーバー側の POST は**変更後の**処置の権限を見るため、今の処置に権限が無くても通る）。画面が
    「今の処置に権限が無い」だけでフォーム全体を無効にすると、この変更ができず行き止まりになる。
    """
    rules = _seed_every_action(seeded, MODERATOR_GUILD)
    ban_rule = next(rule for rule in rules if rule.action == "ban")
    with TestClient(create_app(settings=web_settings(seeded.parent), oauth_client=ModeratorOAuth())) as client:
        me = login(client)
        page = client.get(f"/guilds/{MODERATOR_GUILD}/warn")
        assert page.status_code == 200, page.text
        forms_of_rule = _rule_forms(_forms(page.text), MODERATOR_GUILD, ban_rule.id)
        save = forms_of_rule["save"]
        # (1) 初期描画: 入力欄とセレクトは有効、未許可の `<option>`（キック・BAN）だけ無効。
        assert {field["name"]: field["disabled"] for field in save["fields"]}["action"] is False
        assert {name for name in RULE_FIELDS if {f["name"]: f["disabled"] for f in save["fields"]}[name]} == set()
        options = _action_options(save)
        assert {option["value"]: option["disabled"] for option in options} == {
            "timeout": False,
            "kick": True,
            "ban": True,
        }
        assert [option["value"] for option in options if option["selected"]] == ["ban"]
        # 保存（今の処置＝BAN のまま）・ON/OFF・削除は押せない。
        assert save["buttons"][0]["disabled"] is True
        assert forms_of_rule["toggle"]["buttons"][0]["disabled"] is True
        assert forms_of_rule["delete"]["buttons"][0]["disabled"] is True
        # (2) 未変更のまま BAN で保存すると拒否される（サーバー側の認可はそのまま）。
        unchanged = client.post(
            f"/guilds/{MODERATOR_GUILD}/warn/{ban_rule.id}",
            data={
                "csrf": me["csrf"],
                "revision": str(ban_rule.revision),
                "threshold": str(ban_rule.threshold),
                "window_days": str(ban_rule.window_days),
                "action": "ban",
                "duration_value": "10",
                "duration_unit": "minutes",
            },
            follow_redirects=False,
        )
        assert "「メンバーをBAN」の権限がない" in _error(unchanged)
        # 未許可の `<option>` が選択されたまま送信すると、ブラウザは `action` を送らない（マークアップでも
        # それで拒否されることを確かめる）。
        missing_action = client.post(
            f"/guilds/{MODERATOR_GUILD}/warn/{ban_rule.id}",
            data={
                "csrf": me["csrf"],
                "revision": str(ban_rule.revision),
                "threshold": str(ban_rule.threshold),
                "window_days": str(ban_rule.window_days),
                "duration_value": "10",
                "duration_unit": "minutes",
            },
            follow_redirects=False,
        )
        assert "処置" in _error(missing_action)
        stored = _run(_rules(seeded, guild_id=MODERATOR_GUILD))
        assert [(rule.action, rule.threshold, rule.revision) for rule in stored if rule.id == ban_rule.id] == [
            ("ban", ban_rule.threshold, ban_rule.revision)
        ], "拒否された保存でルールは変わらない"
        # (3) タイムアウトへ変更して保存すると成功し、再描画後は ON/OFF・削除も押せる。
        changed = client.post(
            f"/guilds/{MODERATOR_GUILD}/warn/{ban_rule.id}",
            data={
                "csrf": me["csrf"],
                "revision": str(ban_rule.revision),
                "threshold": str(ban_rule.threshold),
                "window_days": str(ban_rule.window_days),
                "action": "timeout",
                "duration_value": "60",
                "duration_unit": "minutes",
                "reason": "段階を下げる",
            },
            follow_redirects=False,
        )
        assert "saved=1" in changed.headers["location"], _error(changed)
        page = client.get(f"/guilds/{MODERATOR_GUILD}/warn")
        assert page.status_code == 200, page.text
        after = _rule_forms(_forms(page.text), MODERATOR_GUILD, ban_rule.id)
        assert after["save"]["buttons"][0]["disabled"] is False
        assert after["toggle"]["buttons"][0]["disabled"] is False
        assert after["delete"]["buttons"][0]["disabled"] is False
        assert {
            name for name in RULE_FIELDS if {f["name"]: f["disabled"] for f in after["save"]["fields"]}[name]
        } == set()
        after_options = _action_options(after["save"])
        assert [option["value"] for option in after_options if option["selected"]] == ["timeout"]
        assert {option["value"]: option["disabled"] for option in after_options} == {
            "timeout": False,
            "kick": True,
            "ban": True,
        }
    stored = {rule.id: rule for rule in _run(_rules(seeded, guild_id=MODERATOR_GUILD))}
    assert stored[ban_rule.id].action == "timeout"
    assert stored[ban_rule.id].duration_seconds == 3600
    assert stored[ban_rule.id].reason == "段階を下げる"
    assert stored[ban_rule.id].revision == ban_rule.revision + 1
    assert "warn_rule.update" in _run(_audit_actions(seeded, guild_id=MODERATOR_GUILD))


# --------------------------------------------------------------------------- #
# 追加
# --------------------------------------------------------------------------- #
def test_create_is_off_and_records_audit(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn",
            data={
                "csrf": me["csrf"],
                "threshold": "3",
                "window_days": "30",
                "action": "timeout",
                "duration_value": "10",
                "duration_unit": "minutes",
                "reason": "荒らし行為",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    rules = _run(_rules(seeded))
    assert len(rules) == 1
    rule = rules[0]
    assert (rule.threshold, rule.window_days, rule.action, rule.duration_seconds) == (3, 30, "timeout", 600)
    assert rule.enabled is False, "作成しただけでは OFF"
    assert rule.reason == "荒らし行為"
    assert "warn_rule.create" in _run(_audit_actions(seeded))


def test_create_validates_the_duration_and_threshold(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        me = login(client)
        short = client.post(
            f"/guilds/{GUILD}/warn",
            data={
                "csrf": me["csrf"],
                "threshold": "3",
                "window_days": "0",
                "action": "timeout",
                "duration_value": "19",
                "duration_unit": "seconds",
            },
            follow_redirects=False,
        )
        error = _error(short)
        assert "タイムアウト" in error
        # 入力し直さなくて済むよう、送信値はエラー時の戻り先に残す。
        assert "threshold=3" in error and "window_days=0" in error
        assert "duration_value=19" in error and "duration_unit=seconds" in error
        zero = client.post(
            f"/guilds/{GUILD}/warn",
            data={"csrf": me["csrf"], "threshold": "0", "window_days": "0", "action": "kick"},
            follow_redirects=False,
        )
        assert "しきい値" in _error(zero)
        unknown = client.post(
            f"/guilds/{GUILD}/warn",
            data={"csrf": me["csrf"], "threshold": "4", "window_days": "0", "action": "mute"},
            follow_redirects=False,
        )
        assert "処置" in _error(unknown)
    assert _run(_rules(seeded)) == []


def test_create_requires_csrf(seeded, snapshot):  # noqa: F811
    with TestClient(_app(seeded)) as client:
        login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn",
            data={"threshold": "3", "window_days": "0", "action": "kick"},
            follow_redirects=False,
        )
        assert response.status_code == 403
        assert "入力内容を保持したまま保存し直す" in response.text
        assert 'name="threshold" value="3"' in response.text
        assert 'name="window_days" value="0"' in response.text
        assert 'name="action" value="kick"' in response.text
    assert _run(_rules(seeded)) == []


def test_manage_guild_without_the_action_permission_is_refused(seeded, snapshot):  # noqa: F811
    """ "サーバー管理" だけでは BAN / キック / タイムアウトのルールを作れない（Bot の権限で実行するため）。"""
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/warn",
            data={"csrf": me["csrf"], "threshold": "5", "window_days": "0", "action": "kick"},
            follow_redirects=False,
        )
        assert "「メンバーをキック」の権限がない" in _error(response)
    assert _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY)) == []


# --------------------------------------------------------------------------- #
# 変更・ON/OFF・削除
# --------------------------------------------------------------------------- #
def test_save_updates_the_rule_and_rejects_a_stale_form(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "threshold": "5",
                "window_days": "7",
                "action": "ban",
                "duration_value": "10",
                "duration_unit": "minutes",
            },
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
        # 送信済みの revision（1）で、もう一度送ると拒否される。
        stale = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}",
            data={
                "csrf": me["csrf"],
                "revision": "1",
                "threshold": "2",
                "window_days": "0",
                "action": "kick",
            },
            follow_redirects=False,
        )
        assert "変更されました" in _error(stale)
    rules = _run(_rules(seeded))
    assert [(rule.threshold, rule.window_days, rule.action, rule.duration_seconds) for rule in rules] == [
        (5, 7, "ban", 0)
    ]


def test_toggle_uses_the_state_on_the_form(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        on = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": "1"},
            follow_redirects=False,
        )
        assert "saved=1" in on.headers["location"]
        assert _run(_rules(seeded))[0].enabled is True
        # 画面が古い（すでに ON）ときは、押し間違いで OFF にしない。
        stale = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": "1"},
            follow_redirects=False,
        )
        assert "すでに ON" in _error(stale)
        assert _run(_rules(seeded))[0].enabled is True
        off = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "off", "revision": "2"},
            follow_redirects=False,
        )
        assert "saved=1" in off.headers["location"]
    assert _run(_rules(seeded))[0].enabled is False
    assert "warn_rule.toggle" in _run(_audit_actions(seeded))


def test_delete_removes_the_rule_and_records_audit(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/delete",
            data={"csrf": me["csrf"], "revision": "1"},
            follow_redirects=False,
        )
        assert "saved=1" in response.headers["location"]
    assert _run(_rules(seeded)) == []
    assert "warn_rule.delete" in _run(_audit_actions(seeded))


def test_actions_require_manage_guild(seeded, snapshot):  # noqa: F811
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        for path, payload in (
            (f"/guilds/{NO_PERMISSION_GUILD}/warn", {"threshold": "3", "action": "kick"}),
            (f"/guilds/{NO_PERMISSION_GUILD}/warn/{rule_id}", {"threshold": "4", "action": "kick"}),
            (f"/guilds/{NO_PERMISSION_GUILD}/warn/{rule_id}/toggle", {"state": "on"}),
            (f"/guilds/{NO_PERMISSION_GUILD}/warn/{rule_id}/delete", {}),
        ):
            response = client.post(path, data={"csrf": me["csrf"], **payload}, follow_redirects=False)
            assert response.status_code == 403, path


def test_missing_or_stale_revision_is_rejected(seeded, snapshot):  # noqa: F811
    """世代が無い・古いリクエストでは、保存・ON/OFF・削除をしない（同時編集をすり抜けさせない）。"""
    rule_id = _run(_seed_rule(seeded))
    with TestClient(_app(seeded)) as client:
        me = login(client)
        base = {
            "csrf": me["csrf"],
            "threshold": "3",
            "window_days": "0",
            "action": "timeout",
            "duration_value": "10",
            "duration_unit": "minutes",
        }
        missing = client.post(f"/guilds/{GUILD}/warn/{rule_id}", data=base, follow_redirects=False)
        assert "読み込み直して" in _error(missing)
        stale = client.post(f"/guilds/{GUILD}/warn/{rule_id}", data={**base, "revision": "9"}, follow_redirects=False)
        assert "変更されました" in _error(stale)

        no_revision_toggle = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle", data={"csrf": me["csrf"], "state": "on"}, follow_redirects=False
        )
        assert "読み込み直して" in _error(no_revision_toggle)
        stale_toggle = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": "9"},
            follow_redirects=False,
        )
        assert "変更されました" in _error(stale_toggle)

        no_revision_delete = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/delete", data={"csrf": me["csrf"]}, follow_redirects=False
        )
        assert "読み込み直して" in _error(no_revision_delete)
        stale_delete = client.post(
            f"/guilds/{GUILD}/warn/{rule_id}/delete",
            data={"csrf": me["csrf"], "revision": "9"},
            follow_redirects=False,
        )
        assert "変更されました" in _error(stale_delete)

    rules = _run(_rules(seeded))
    assert len(rules) == 1 and rules[0].enabled is False and rules[0].revision == 1


def test_toggle_requires_the_permission_of_the_rule_action(seeded, snapshot):  # noqa: F811
    """BAN の権限が無い `MANAGE_GUILD` 保持者は、BAN のルールを ON にできない。"""
    _run(_create_rule_for(seeded, MANAGE_GUILD_ONLY, action="ban"))
    rules = _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))
    rule_id = rules[0].id
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/warn/{rule_id}/toggle",
            data={"csrf": me["csrf"], "state": "on", "revision": rules[0].revision},
            follow_redirects=False,
        )
        assert "「メンバーをBAN」の権限がない" in _error(response)
    stored = _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))[0]
    assert stored.enabled is False


async def _seed_firing(path: Path, *, status: str, reason: str, user_id: int = 777) -> None:
    database = Database(path)
    await database.connect()
    try:
        now = "2026-12-15T00:00:00+00:00"
        await database.write(
            "INSERT INTO warn_rule_firings (guild_id, rule_id, user_id, threshold, warn_count, action,"
            " duration_seconds, status, reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (GUILD, 1, user_id, 3, 3, "kick", 0, status, reason, now, now),
        )
    finally:
        await database.close()


def test_delete_requires_the_permission_of_the_rule_action(seeded, snapshot):  # noqa: F811
    """BAN の権限が無い `MANAGE_GUILD` 保持者は、BAN のルールを削除できない。"""
    _run(_create_rule_for(seeded, MANAGE_GUILD_ONLY, action="ban"))
    rules = _run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))
    rule_id = rules[0].id
    with TestClient(_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{MANAGE_GUILD_ONLY}/warn/{rule_id}/delete",
            data={"csrf": me["csrf"], "revision": rules[0].revision},
            follow_redirects=False,
        )
        assert "「メンバーをBAN」の権限がない" in _error(response)
    assert len(_run(_rules(seeded, guild_id=MANAGE_GUILD_ONLY))) == 1, "権限が無いと削除できない"


def test_recent_firings_show_the_uncertain_result_and_how_to_check(seeded, snapshot):  # noqa: F811
    """結果不明（要確認）の発動は、状態・対象・処置・理由・確認方法が画面で読める。"""
    _run(
        _seed_firing(
            seeded,
            status="uncertain",
            reason="Discord への処置の応答を確認できませんでした（実行された可能性があります）。",
        )
    )
    with TestClient(_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{GUILD}/warn")
    assert page.status_code == 200, page.text
    assert "結果不明（要確認）" in page.text
    assert "777" in page.text and "キック" in page.text
    assert "応答を確認できませんでした" in page.text
    assert "タイムアウト・退出・BAN の有無をサーバーで確認してください" in page.text
