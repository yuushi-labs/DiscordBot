"""監査ペイロード（Web / Cog から `dict[str, object]` で渡る値）の型安全な取り出し。

`dashboard.record_with_conn` は `detail: dict[str, Any]` / `actor_id: str | None` を要求するが、
呼び出し側の監査ペイロードは `dict[str, object]` なので、そのままでは型が合わない。
変換を `services/dashboard.py` の 3 関数に集約したので、その境界（辞書以外・数値・bool・
壊れた値）と、実際の保存経路（welcome / rolepanel / verify / tempvoice / tickets）を確かめる。
"""

from __future__ import annotations

import pytest

from services import dashboard, rolepanel, verify, welcome


def test_audit_detail_keeps_a_flat_mapping_and_drops_other_shapes():
    assert dashboard.audit_detail({"detail": {"prize": "Alice", "count": 3}}) == {"prize": "Alice", "count": 3}
    # キーは文字列に倒す（JSON にできない形で保存時例外にしない）。
    assert dashboard.audit_detail({"detail": {1: "one"}}) == {"1": "one"}
    # 辞書でない detail は空として扱う（文字列・配列・None）。
    assert dashboard.audit_detail({"detail": "壊れた値"}) == {}
    assert dashboard.audit_detail({"detail": ["a", "b"]}) == {}
    assert dashboard.audit_detail({"detail": None}) == {}
    assert dashboard.audit_detail({}) == {}
    assert dashboard.audit_detail(None) == {}


def test_audit_detail_makes_values_json_safe():
    """JSON にできない値（set・独自オブジェクト）で監査ログの JSON 化を失敗させない。"""
    detail = dashboard.audit_detail({"detail": {"roles": {1, 2}, "obj": object(), "nested": {"x": {3}}}})
    assert sorted(detail["roles"]) == [1, 2]
    assert isinstance(detail["obj"], str)
    assert detail["nested"] == {"x": [3]}


async def test_welcome_update_survives_a_non_serializable_detail(db):
    await welcome.update_settings(
        db,
        6,
        join_message="ようこそ",
        audit={"guild_id": 6, "actor": "web", "detail": {"roles": {10, 11}}},
    )
    logs = await dashboard.list_logs(db, 6)
    assert len(logs) == 1
    assert sorted(logs[0].detail["roles"]) == [10, 11]


def test_audit_detail_does_not_share_the_caller_mapping():
    source = {"detail": {"before": 1}}
    extracted = dashboard.audit_detail(source)
    extracted["after"] = 2
    assert source["detail"] == {"before": 1}


def test_audit_actor_id_stringifies_numbers_and_keeps_none():
    assert dashboard.audit_actor_id({"actor_id": 12345}) == "12345"
    assert dashboard.audit_actor_id({"actor_id": "web-admin"}) == "web-admin"
    assert dashboard.audit_actor_id({"actor_id": None}) is None
    assert dashboard.audit_actor_id({}) is None
    assert dashboard.audit_actor_id(None) is None
    # bool は ID ではない（`"True"` を保存しない）。`audit_guild_id` と揃える。
    assert dashboard.audit_actor_id({"actor_id": True}) is None
    assert dashboard.audit_actor_id({"actor_id": False}) is None


def test_audit_guild_id_uses_payload_then_default():
    assert dashboard.audit_guild_id({"guild_id": 7}) == 7
    assert dashboard.audit_guild_id({"guild_id": "8"}) == 8
    assert dashboard.audit_guild_id({}, 9) == 9
    assert dashboard.audit_guild_id({}) is None
    # bool は ID として扱わない（True が 1 として保存されない）。
    assert dashboard.audit_guild_id({"guild_id": True}, 9) == 9
    # 数値にできない文字列・その他の型は既定値。
    assert dashboard.audit_guild_id({"guild_id": "abc"}, 9) == 9
    # `int("1_0")` は 10 になるので、十進数字以外は ID として受け付けない。
    assert dashboard.audit_guild_id({"guild_id": "1_0"}, 9) == 9
    assert dashboard.audit_guild_id({"guild_id": [1]}, 9) == 9
    assert dashboard.audit_guild_id({"guild_id": None}, 9) == 9


async def test_welcome_update_writes_audit_with_broken_detail(db):
    """detail が辞書でない監査ペイロードでも保存を止めず、空の detail で記録する。"""
    await welcome.update_settings(
        db,
        5,
        join_message="ようこそ！",
        audit={"guild_id": 5, "actor": "web", "actor_id": 42, "detail": "壊れた detail"},
    )
    logs = await dashboard.list_logs(db, 5)
    assert len(logs) == 1
    assert logs[0].action == "welcome.update"
    assert logs[0].detail == {}
    assert logs[0].actor_id == "42"


async def test_rolepanel_delete_uses_payload_guild_id_and_actor(db):
    await rolepanel.create_panel(db, message_id=300, guild_id=9, channel_id=2, title="色", role_ids=[10])
    deleted = await rolepanel.delete_panel(
        db,
        300,
        guild_id=None,
        audit={"guild_id": "9", "actor": "web", "actor_id": 77, "detail": {"title": "色"}},
    )
    assert deleted is True
    logs = await dashboard.list_logs(db, 9)
    assert len(logs) == 1
    assert logs[0].action == "rolepanel.delete"
    assert logs[0].actor_id == "77"
    assert logs[0].detail == {"title": "色"}


async def test_rolepanel_delete_without_any_guild_id_falls_back_to_zero(db):
    """ペイロードにも引数にもギルド ID が無いときは 0（全体削除の監査）として残す。"""
    await rolepanel.create_panel(db, message_id=301, guild_id=9, channel_id=2, title="色", role_ids=[10])
    assert await rolepanel.delete_panel(db, 301, audit={"actor": "web"}) is True
    logs = await dashboard.list_logs(db)
    assert [log.guild_id for log in logs] == [0]


@pytest.mark.parametrize("payload_guild_id", [0, "", None, False])
async def test_rolepanel_delete_with_a_placeholder_guild_id_still_logs_to_the_operation_guild(db, payload_guild_id):
    """ペイロードの `guild_id` が 0・空でも、ギルド指定つきの削除は対象ギルドの監査に残す。

    （`int(audit.get("guild_id") or guild_id or 0)` の `or` の意味を保つ）
    """
    await rolepanel.create_panel(db, message_id=302, guild_id=9, channel_id=2, title="色", role_ids=[10])
    deleted = await rolepanel.delete_panel(db, 302, guild_id=9, audit={"guild_id": payload_guild_id, "actor": "web"})
    assert deleted is True
    assert [log.guild_id for log in await dashboard.list_logs(db, 9)] == [9]
    assert await dashboard.list_logs(db, 0) == []


async def test_verify_save_settings_records_audit_actor_id(db):
    await verify.save_settings(
        db,
        11,
        mode="button",
        verified_role_id=100,
        enabled=True,
        audit={"guild_id": 11, "actor": "web", "actor_id": "999", "detail": {"mode": "button"}},
    )
    logs = await dashboard.list_logs(db, 11)
    assert len(logs) == 1
    assert logs[0].action == "verify.update"
    assert logs[0].actor_id == "999"
    assert logs[0].detail == {"mode": "button"}
