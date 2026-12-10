"""ロールパネル（ボタン／セレクトでロールを付け外しできるパネル）の設定を扱う。

パネルの見た目と操作は `cogs/rolepanel.py`、ロールの付け外しは Discord API 側の責務。
ここでは「どのメッセージに・どのロールを・単一/複数どちらで出すか」を SQLite に保存する。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

from services import role_conflicts
from services.database import Database, clamp_limit

MODES: tuple[str, ...] = ("single", "multi")
MAX_ROLES = 25
MAX_TITLE = 256
MAX_DESCRIPTION = 2000


# パネルごとの読み取り→更新を直列化する。
@dataclass(slots=True)
class RolePanel:
    message_id: int
    guild_id: int
    channel_id: int
    title: str
    description: str = ""
    mode: str = "multi"
    role_ids: list[int] = field(default_factory=list)
    created_at: str = ""

    @property
    def multiple(self) -> bool:
        return self.mode == "multi"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _parse_ids(raw: str | None) -> list[int]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    result: list[int] = []
    for value in values if isinstance(values, list) else []:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            continue
    return result


def _row(row) -> RolePanel:
    return RolePanel(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        title=str(row["title"]),
        description=str(row["description"] or ""),
        mode=str(row["mode"]),
        role_ids=_parse_ids(row["role_ids"]),
        created_at=str(row["created_at"]),
    )


def validate_mode(mode: str) -> str:
    value = (mode or "").strip().lower()
    if value not in MODES:
        raise ValueError("モードは `single`（1 つだけ）か `multi`（複数可）で指定してください。")
    return value


def clean_title(title: str) -> str:
    value = (title or "").strip()
    if not value:
        raise ValueError("タイトルを入力してください。")
    if len(value) > MAX_TITLE:
        raise ValueError(f"タイトルは {MAX_TITLE} 文字以内にしてください。")
    return value


def clean_description(description: str | None) -> str:
    value = (description or "").strip()
    if len(value) > MAX_DESCRIPTION:
        raise ValueError(f"説明は {MAX_DESCRIPTION} 文字以内にしてください。")
    return value


def normalize_role_ids(role_ids: list[int]) -> list[int]:
    """重複を除き、上限（25 個）を超えたら `ValueError` にする。"""
    unique: list[int] = []
    for role_id in role_ids:
        value = int(role_id)
        if value not in unique:
            unique.append(value)
    if not unique:
        raise ValueError("対象ロールを 1 つ以上指定してください。")
    if len(unique) > MAX_ROLES:
        raise ValueError(f"1 つのパネルに設定できるロールは {MAX_ROLES} 個までです。")
    return unique


async def create_panel(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    channel_id: int,
    title: str,
    description: str = "",
    mode: str = "multi",
    role_ids: list[int],
) -> RolePanel:
    panel = RolePanel(
        message_id=int(message_id),
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        title=clean_title(title),
        description=clean_description(description),
        mode=validate_mode(mode),
        role_ids=normalize_role_ids(role_ids),
        created_at=_now(),
    )
    async with db.transaction() as conn:
        # 誰でも押せるパネルに、管理者/Mod・除外・隔離ロールを混ぜない。
        # 検査と保存の間に settings 側の保存が割り込まないよう、同じトランザクションで行う。
        if problem := await role_conflicts.conflict_problem(db, panel.guild_id, "panel_role_ids", panel.role_ids):
            raise ValueError(problem)
        await conn.execute(
            """
            INSERT INTO rolepanel_panels
                (message_id, guild_id, channel_id, title, description, mode, role_ids, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                title = excluded.title,
                description = excluded.description,
                mode = excluded.mode,
                role_ids = excluded.role_ids
            """,
            (
                panel.message_id,
                panel.guild_id,
                panel.channel_id,
                panel.title,
                panel.description,
                panel.mode,
                json.dumps(panel.role_ids),
                panel.created_at,
            ),
        )
    return panel


async def delete_panel(db: Database, message_id: int, *, guild_id: int | None = None) -> bool:
    """パネルを削除する（`guild_id` を渡すと、そのギルドのパネルだけを削除する）。"""
    if guild_id is None:
        deleted = await db.write("DELETE FROM rolepanel_panels WHERE message_id = ?", (int(message_id),))
    else:
        deleted = await db.write(
            "DELETE FROM rolepanel_panels WHERE message_id = ? AND guild_id = ?",
            (int(message_id), int(guild_id)),
        )
    return bool(deleted)


async def get_panel(db: Database, message_id: int) -> RolePanel | None:
    cursor = await db.conn.execute("SELECT * FROM rolepanel_panels WHERE message_id = ?", (int(message_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return _row(row) if row else None


async def list_panels(db: Database, guild_id: int, *, limit: int = 20) -> list[RolePanel]:
    cursor = await db.conn.execute(
        "SELECT * FROM rolepanel_panels WHERE guild_id = ? ORDER BY created_at DESC LIMIT ?",
        (int(guild_id), clamp_limit(limit, default=20, maximum=100)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def _save_role_ids(db: Database, panel: RolePanel) -> RolePanel:
    await db.write(
        "UPDATE rolepanel_panels SET role_ids = ? WHERE message_id = ?",
        (json.dumps(panel.role_ids), panel.message_id),
    )
    return panel


async def add_roles(
    db: Database, message_id: int, role_ids: list[int], *, guild_id: int | None = None
) -> RolePanel | None:
    """パネルへロールを追加する（上限超過は `ValueError`）。

    `guild_id` を渡すと、そのギルドのパネルだけを更新する（別ギルドの ID を指定させない）。
    """
    async with db.transaction() as conn:
        panel = await get_panel(db, message_id)
        if panel is None or (guild_id is not None and panel.guild_id != int(guild_id)):
            return None
        panel.role_ids = normalize_role_ids([*panel.role_ids, *role_ids])
        if problem := await role_conflicts.conflict_problem(db, panel.guild_id, "panel_role_ids", panel.role_ids):
            raise ValueError(problem)
        await conn.execute(
            "UPDATE rolepanel_panels SET role_ids = ? WHERE message_id = ?",
            (json.dumps(panel.role_ids), panel.message_id),
        )
    return panel


async def remove_roles(
    db: Database, message_id: int, role_ids: list[int], *, guild_id: int | None = None
) -> RolePanel | None:
    """パネルからロールを外す（最後の 1 個は外せない）。"""
    async with db.transaction() as conn:
        panel = await get_panel(db, message_id)
        if panel is None or (guild_id is not None and panel.guild_id != int(guild_id)):
            return None
        removing = {int(role_id) for role_id in role_ids}
        remaining = [role_id for role_id in panel.role_ids if role_id not in removing]
        if not remaining:
            raise ValueError("ロールをすべて外すことはできません。パネルを削除する場合はメッセージを削除してください。")
        panel.role_ids = remaining
        await conn.execute(
            "UPDATE rolepanel_panels SET role_ids = ? WHERE message_id = ?",
            (json.dumps(panel.role_ids), panel.message_id),
        )
    return panel


def toggle(role_ids: list[int], role_id: int) -> tuple[str, list[int]]:
    """押されたロールの付け外しを決める（純粋関数）。

    戻り値は `(action, new_role_ids)`。`action` は `added` / `removed`。
    """
    value = int(role_id)
    if value in role_ids:
        return "removed", [role_id for role_id in role_ids if role_id != value]
    return "added", [*role_ids, value]


@dataclass(slots=True)
class TogglePlan:
    """1 回のセレクト操作で行うロールの付け外し（複数選択対応）。"""

    add: list[int] = field(default_factory=list)
    remove: list[int] = field(default_factory=list)
    ignored: list[int] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        """付け外しが 1 件もないか。"""
        return not self.add and not self.remove


def plan_toggle(
    member_role_ids: list[int],
    panel_role_ids: list[int],
    selected: list[int],
    *,
    multiple: bool,
) -> TogglePlan:
    """セレクトで選ばれたロールすべてから付け外しを組み立てる（純粋関数）。

    - 複数選択（`multiple=True`）: 選ばれた各ロールを個別にトグルする。
    - 単一選択（`multiple=False`）: 最初の 1 つだけを対象にし、付与する場合は
      パネル内の他のロールを外す（Carl-bot の「unique」と同じ切り替え）。
    - パネルに無いロールは `ignored` に入れ、何もしない。
    """
    panel: list[int] = list(dict.fromkeys(int(role_id) for role_id in panel_role_ids))
    held = {int(role_id) for role_id in member_role_ids}
    original_held = set(held)
    plan = TogglePlan()

    valid: list[int] = []
    for role_id in selected:
        try:
            value = int(role_id)
        except (TypeError, ValueError):
            continue
        if value not in panel:
            if value not in plan.ignored:
                plan.ignored.append(value)
            continue
        if value not in valid:
            valid.append(value)
    if not multiple:
        valid = valid[:1]

    for role_id in valid:
        if role_id in held:
            plan.remove.append(role_id)
            held.discard(role_id)
        else:
            plan.add.append(role_id)
            held.add(role_id)

    if not multiple and plan.add:
        target = plan.add[0]
        plan.remove = [role_id for role_id in panel if role_id != target and role_id in original_held]
    return plan
