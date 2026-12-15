"""`analytics` の集計（ゼロ埋め・窓・担当者別）と `ai_moderation` の HTTP 失敗の扱い。

統計は Web ダッシュボードの数字そのものなので、行が無い日を 0 で埋めること・
窓の外の行を混ぜないこと・担当者別を要求されたときだけ集計することを固定する。
`ai_moderation` は外部 API の失敗を `JevError` に畳んでローカル判定へ戻せることも確かめる。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from services import ai_moderation, analytics


async def _insert_detection(conn, *, guild_id: int, rule: str, created_at: str, released: bool = False) -> None:
    await conn.execute(
        """
        INSERT INTO detections (guild_id, user_id, channel_id, message_id, rule, heat, action, dry_run, created_at, released_at)
        VALUES (?, 1, 2, 3, ?, 1.0, 'delete', 0, ?, ?)
        """,
        (guild_id, rule, created_at, created_at if released else None),
    )


async def test_detection_daily_zero_fills_every_day_in_the_window(db):
    now = datetime.now(UTC)
    today = now.date()
    async with db.transaction() as conn:
        await _insert_detection(conn, guild_id=1, rule="spam", created_at=f"{today.isoformat()}T00:00:01+00:00")
        await _insert_detection(
            conn, guild_id=1, rule="spam", created_at=f"{today.isoformat()}T05:00:00+00:00", released=True
        )
        # 窓の外（十分に古い）行は数えない。
        old = (today - timedelta(days=400)).isoformat()
        await _insert_detection(conn, guild_id=1, rule="spam", created_at=f"{old}T00:00:00+00:00")
        # 別ギルドの行も数えない。
        await _insert_detection(conn, guild_id=2, rule="spam", created_at=f"{today.isoformat()}T01:00:00+00:00")

    series = await analytics.detection_daily(db, 1, days=3)
    assert [point["day"] for point in series] == [
        (today - timedelta(days=2)).isoformat(),
        (today - timedelta(days=1)).isoformat(),
        today.isoformat(),
    ]
    assert series[-1] == {"day": today.isoformat(), "total": 2, "released": 1}
    assert series[0]["total"] == 0


async def test_punishment_breakdown_and_rules_sort_by_count(db):
    now = datetime.now(UTC).isoformat()
    async with db.transaction() as conn:
        for action in ("warn", "warn", "timeout"):
            await conn.execute(
                "INSERT INTO punishments (guild_id, user_id, moderator_id, action, created_at) VALUES (1, 2, 3, ?, ?)",
                (action, now),
            )
        await _insert_detection(conn, guild_id=1, rule="spam", created_at=now)
        await _insert_detection(conn, guild_id=1, rule="invite", created_at=now)
        await _insert_detection(conn, guild_id=1, rule="invite", created_at=now)

    assert await analytics.punishment_breakdown(db, 1) == [
        {"action": "warn", "total": 2},
        {"action": "timeout", "total": 1},
    ]
    assert await analytics.detection_rules(db, 1) == [
        {"rule": "invite", "total": 2},
        {"rule": "spam", "total": 1},
    ]


async def test_ticket_summary_counts_unclaimed_and_staff(db):
    now = datetime.now(UTC).isoformat()
    async with db.transaction() as conn:
        # claimed_by 列はマイグレーションで追加される（無ければ足してから入れる）。
        cursor = await conn.execute("PRAGMA table_info(tickets)")
        columns = {str(row["name"]) for row in await cursor.fetchall()}
        await cursor.close()
        if "claimed_by" not in columns:
            await conn.execute("ALTER TABLE tickets ADD COLUMN claimed_by INTEGER")
        for index, (status, claimed_by) in enumerate([("open", None), ("open", 77), ("closed", 77), ("closed", 88)]):
            await conn.execute(
                """
                INSERT INTO tickets (guild_id, channel_id, user_id, status, created_at, claimed_by)
                VALUES (1, ?, 9, ?, ?, ?)
                """,
                (100 + index, status, now, claimed_by),
            )

    summary = await analytics.ticket_summary(db, 1)
    assert summary["open"] == 2
    assert summary["closed"] == 2
    assert summary["total"] == 4
    assert summary["unclaimed"] == 1
    assert summary["by_staff"] == [{"user_id": 77, "total": 2}, {"user_id": 88, "total": 1}]

    # 担当者別を求められていないときは GROUP BY を走らせない。
    light = await analytics.ticket_summary(db, 1, include_staff=False)
    assert light["by_staff"] == []
    assert light["total"] == 4


# --- ai_moderation: 環境変数と HTTP 失敗 ---------------------------------


def test_env_helpers_fall_back_on_broken_values():
    env = {"FLOAT": "1.5", "BAD": "abc", "NEG": "-2", "INT": "7", "INT_BAD": "1.5", "BOOL": " YES "}
    assert ai_moderation._env_float(env, "FLOAT", 3.0) == 1.5  # noqa: SLF001
    assert ai_moderation._env_float(env, "BAD", 3.0) == 3.0  # noqa: SLF001
    assert ai_moderation._env_float(env, "NEG", 3.0) == 3.0  # noqa: SLF001
    assert ai_moderation._env_float({}, "MISSING", 3.0) == 3.0  # noqa: SLF001
    assert ai_moderation._env_int(env, "INT", 1, minimum=1) == 7  # noqa: SLF001
    assert ai_moderation._env_int(env, "INT_BAD", 1) == 1  # noqa: SLF001
    assert ai_moderation._env_int({"A": "0"}, "A", 5, minimum=1) == 5  # noqa: SLF001
    assert ai_moderation._env_bool(env, "BOOL") is True  # noqa: SLF001
    assert ai_moderation._env_bool({"B": "no"}, "B", default=True) is False  # noqa: SLF001
    assert ai_moderation._env_bool({}, "MISSING", default=True) is True  # noqa: SLF001


def _config() -> ai_moderation.AiConfig:
    return ai_moderation.AiConfig(
        api_key="key",
        model="model",
        timeout_seconds=1.0,
        monthly_budget_usd=1.0,
        max_input_chars=1000,
    )


def _client(handler) -> ai_moderation.JevClient:
    return ai_moderation.JevClient(_config(), transport=httpx.MockTransport(handler))


async def test_jev_client_maps_http_failures_to_jev_error():
    def _status(code: int):
        return lambda request: httpx.Response(code, json={})

    for code, prefix in ((429, "unavailable"), (402, "unavailable"), (500, "server"), (401, "client")):
        with pytest.raises(ai_moderation.JevError) as caught:
            await _client(_status(code)).send({"x": 1})
        assert str(caught.value).startswith(prefix)

    def _timeout(request):
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(ai_moderation.JevError) as caught:
        await _client(_timeout).send({"x": 1})
    assert str(caught.value) == "timeout"

    def _network(request):
        raise httpx.ConnectError("boom", request=request)

    with pytest.raises(ai_moderation.JevError) as caught:
        await _client(_network).send({"x": 1})
    assert str(caught.value) == "network"


async def test_jev_client_rejects_a_non_json_body_and_returns_json():
    def _html(request):
        return httpx.Response(200, text="<html>")

    with pytest.raises(ai_moderation.JevInvalidResponse):
        await _client(_html).send({"x": 1})

    def _ok(request):
        return httpx.Response(200, json={"ok": True})

    assert await _client(_ok).send({"x": 1}) == {"ok": True}


async def test_jev_client_can_be_injected_and_closed():
    async def _request(payload):
        return {"injected": True}

    client = ai_moderation.JevClient(_config(), request=_request)
    assert await client.send({}) == {"injected": True}
    await client.aclose()  # 生成していないクライアントの後始末でも落ちない
