"""ギルド内で「役割の違うロール」が同じロールを指していないかを調べる。

`admin_role_ids`（管理者/Mod）・`exempt_role_ids`（荒らし対策の免除）・
`quarantine_role_id`（隔離）は Bot 内の特権に関わる。これらが
`auto_role_ids`（入室時の自動付与）・ロールパネル（誰でも押せる）と重なると、
利用者が自分で Bot 内モデレーター／免除者になれてしまう。

保存は `services/guild_settings.py` / `services/welcome.py` / `services/rolepanel.py`、
付与直前の再検証は各 Cog が行う。ここでは現在保存されている値を 1 か所で読み、
`role_validation.overlap_problem` で判定できる形にする。
"""

from __future__ import annotations

import json
from typing import Any

from services.database import Database
from services.role_validation import overlap_problem

__all__ = [
    "current_role_groups",
    "groups_with_conn",
    "conflict_problem",
    "conflict_problem_with_groups",
    "verify_pair_conflict_problem",
]


def _parse_ids(raw: object) -> list[int]:
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    result: list[int] = []
    for value in values if isinstance(values, list) else []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number not in result:
            result.append(number)
    return result


async def groups_with_conn(conn: Any, guild_id: int) -> dict[str, list[int]]:
    """書き込みトランザクション内の `conn` で、役割別ロール ID をまとめて読む。

    `save_settings()` のように検証と保存を同じトランザクションで行いたい呼び出し側が使う
    （`db.read()` をトランザクション内から呼ぶとロックの再取得で止まるため）。
    """
    groups: dict[str, list[int]] = {
        "admin_role_ids": [],
        "exempt_role_ids": [],
        "quarantine_role_id": [],
        "auto_role_ids": [],
        "panel_role_ids": [],
        "verify_role_ids": [],
        "verify_unverified_role_ids": [],
    }
    cursor = await conn.execute(
        "SELECT admin_role_ids, exempt_role_ids, quarantine_role_id FROM guild_settings WHERE guild_id = ?",
        (int(guild_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is not None:
        groups["admin_role_ids"] = _parse_ids(row["admin_role_ids"])
        groups["exempt_role_ids"] = _parse_ids(row["exempt_role_ids"])
        try:
            quarantine = row["quarantine_role_id"]
        except (IndexError, KeyError):
            quarantine = None
        if quarantine is not None:
            try:
                groups["quarantine_role_id"] = [int(quarantine)]
            except (TypeError, ValueError):
                groups["quarantine_role_id"] = []

    cursor = await conn.execute("SELECT auto_role_ids FROM welcome_settings WHERE guild_id = ?", (int(guild_id),))
    row = await cursor.fetchone()
    await cursor.close()
    if row is not None:
        groups["auto_role_ids"] = _parse_ids(row["auto_role_ids"])

    cursor = await conn.execute("SELECT role_ids FROM rolepanel_panels WHERE guild_id = ?", (int(guild_id),))
    rows = await cursor.fetchall()
    await cursor.close()
    panel_roles: list[int] = []
    for panel in rows:
        for role_id in _parse_ids(panel["role_ids"]):
            if role_id not in panel_roles:
                panel_roles.append(role_id)
    groups["panel_role_ids"] = panel_roles

    cursor = await conn.execute(
        "SELECT verified_role_id, unverified_role_id FROM verify_settings WHERE guild_id = ?", (int(guild_id),)
    )
    verify_row = await cursor.fetchone()
    await cursor.close()
    if verify_row is not None and verify_row["verified_role_id"] is not None:
        try:
            groups["verify_role_ids"] = [int(verify_row["verified_role_id"])]
        except (TypeError, ValueError):
            groups["verify_role_ids"] = []
    if verify_row is not None and verify_row["unverified_role_id"] is not None:
        try:
            groups["verify_unverified_role_ids"] = [int(verify_row["unverified_role_id"])]
        except (TypeError, ValueError):
            groups["verify_unverified_role_ids"] = []
    return groups


async def current_role_groups(db: Database, guild_id: int) -> dict[str, list[int]]:
    """保存済みの役割別ロール ID（設定・welcome・ロールパネル・認証）を返す。"""
    async with db.read() as conn:
        return await groups_with_conn(conn, guild_id)


def conflict_problem_with_groups(groups: dict[str, list[int]], group: str, role_ids: list[int]) -> str | None:
    """読み取った役割別ロール ID に `role_ids` を重ねたときの重なり（純粋関数）。"""
    if group not in {
        "admin_role_ids",
        "exempt_role_ids",
        "quarantine_role_id",
        "auto_role_ids",
        "panel_role_ids",
        "verify_role_ids",
        "verify_unverified_role_ids",
    }:
        return None
    if not role_ids:
        return None
    merged = dict(groups)
    merged[group] = list(role_ids)
    return overlap_problem(merged, changed={group})


async def verify_pair_conflict_problem(
    db: Database, guild_id: int, verified_role_id: int | None, unverified_role_id: int | None
) -> str | None:
    """認証パネルの 2 ロールを「保存後の組み合わせ」で判定する。

    片方だけを差し替えて判定すると、入れ替え（認証済み→未認証）を旧い値との重なりとして
    誤って拒否するため、両方を候補値にしてから重なりを見る。
    """
    async with db.read() as conn:
        groups = await groups_with_conn(conn, guild_id)
    groups["verify_role_ids"] = [verified_role_id] if verified_role_id is not None else []
    groups["verify_unverified_role_ids"] = [unverified_role_id] if unverified_role_id is not None else []
    if verified_role_id is not None and (
        problem := conflict_problem_with_groups(groups, "verify_role_ids", groups["verify_role_ids"])
    ):
        return problem
    if unverified_role_id is not None and (
        problem := conflict_problem_with_groups(
            groups, "verify_unverified_role_ids", groups["verify_unverified_role_ids"]
        )
    ):
        return problem
    return None


async def conflict_problem(db: Database, guild_id: int, group: str, role_ids: list[int]) -> str | None:
    """`group` に `role_ids` を保存すると重なる場合に理由を返す。

    変更する項目だけを差し替え、他の項目は保存済みの値で判定する。
    """
    groups = await current_role_groups(db, guild_id)
    return conflict_problem_with_groups(groups, group, role_ids)
