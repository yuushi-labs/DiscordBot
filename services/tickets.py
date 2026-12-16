"""チケット（サポート問い合わせ）のパネルとチケット状態を扱う。

Discord のチャンネル作成・権限設定は `cogs/tickets.py`。ここでは
「パネルの設定」「誰がどのチャンネルで開いているか」「連番」を SQLite に保存する。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import islice

from services import dashboard
from services.database import Database

MAX_SUPPORT_ROLES = 10
MAX_TRANSCRIPT_MESSAGES = 500
MAX_TRANSCRIPT_CHARS = 180_000
# パネルのタイトル・説明文（Embed に収まる範囲）。空にしたときは既定の文面を使う。
MAX_TITLE = 100
MAX_DESCRIPTION = 1000
DEFAULT_PANEL_TITLE = "サポートチケット"
DEFAULT_PANEL_DESCRIPTION = (
    "お問い合わせ・ご相談がある場合は下の **チケットを作成** ボタンを押してください。\n"
    "専用のチャンネルが作成され、スタッフが対応します。"
)
# `/ticket list` やオートコンプリートで一度に返すパネル数。
MAX_LISTED_PANELS = 50


@dataclass(slots=True)
class TicketPanel:
    message_id: int
    guild_id: int
    channel_id: int
    category_id: int | None = None
    support_role_ids: list[int] = field(default_factory=list)
    # パネル Embed のタイトル・説明文（空なら既定の文面）。
    title: str = ""
    description: str = ""
    counter: int = 0
    created_at: str = ""


@dataclass(slots=True)
class Ticket:
    id: int
    guild_id: int
    channel_id: int
    user_id: int
    status: str = "open"
    created_at: str = ""
    closed_at: str | None = None
    closed_by: int | None = None
    claimed_by: int | None = None
    claimed_at: str | None = None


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


def _panel_row(row) -> TicketPanel:
    return TicketPanel(
        message_id=int(row["message_id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        category_id=int(row["category_id"]) if row["category_id"] is not None else None,
        support_role_ids=_parse_ids(row["support_role_ids"]),
        title=str(row["title"] or ""),
        description=str(row["description"] or ""),
        counter=int(row["counter"]),
        created_at=str(row["created_at"]),
    )


def _ticket_row(row) -> Ticket:
    return Ticket(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        user_id=int(row["user_id"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        closed_at=row["closed_at"],
        closed_by=int(row["closed_by"]) if row["closed_by"] is not None else None,
        claimed_by=int(row["claimed_by"]) if row["claimed_by"] is not None else None,
        claimed_at=row["claimed_at"],
    )


def normalize_support_roles(role_ids: list[int]) -> list[int]:
    unique: list[int] = []
    for role_id in role_ids:
        value = int(role_id)
        if value not in unique:
            unique.append(value)
    if len(unique) > MAX_SUPPORT_ROLES:
        raise ValueError(f"サポートロールは {MAX_SUPPORT_ROLES} 個までです。")
    return unique


def clean_title(title: str | None) -> str:
    """パネルのタイトルを整える。空・空白だけなら既定のタイトルを使う。"""
    value = " ".join((title or "").split())
    if not value:
        return DEFAULT_PANEL_TITLE
    if len(value) > MAX_TITLE:
        raise ValueError(f"タイトルは {MAX_TITLE} 文字以内にしてください。")
    return value


def clean_description(description: str | None) -> str:
    """パネルの説明文を整える（空なら既定の文面を使うので空文字を返す）。"""
    value = (description or "").strip()
    if len(value) > MAX_DESCRIPTION:
        raise ValueError(f"説明文は {MAX_DESCRIPTION} 文字以内にしてください。")
    return value


def panel_text(panel: TicketPanel | None) -> tuple[str, str]:
    """パネルに表示する `(タイトル, 説明文)` を返す（未設定・壊れた値は既定の文面）。

    保存済みの値を描画に使うため、長さ超過などで例外を投げずに既定へ落とす。
    """
    raw_title = panel.title if panel is not None else ""
    raw_description = panel.description if panel is not None else ""
    try:
        title = clean_title(raw_title)
    except ValueError:
        title = DEFAULT_PANEL_TITLE
    description = raw_description.strip() or DEFAULT_PANEL_DESCRIPTION
    if len(description) > MAX_DESCRIPTION:
        description = description[:MAX_DESCRIPTION]
    return title, description


# サポートロールの「保存しない」権限（他の強い権限は警告だけにする）。
#
# サポートロールは「付与」ではなく、チケットチャンネルの閲覧・送信を許可する**参照ロール**。
# ロールパネルのように危険権限を一律で拒否すると、管理・モデレーション用のスタッフ
# ロール（`manage_messages` など）が使えず、チケットの主要用途が成立しない。全チャンネルを
# 閲覧できる `administrator` だけは指定する意味がなく対象がぼやけるため拒否する。
SUPPORT_ROLE_BLOCKED_PERMISSIONS: tuple[str, ...] = ("administrator",)


def evaluate_support_roles(
    roles: Iterable[Mapping[str, object]],
    *,
    bot_top_position: int | None = None,
    bot_top_name: str | None = None,
    actor_top_position: int | None = None,
    actor_top_name: str | None = None,
    actor_is_owner: bool = False,
) -> tuple[list[tuple[str, dict[str, object]]], list[tuple[str, dict[str, object]]]]:
    """サポートロールの拒否条件と警告を判定する（Discord 非依存の純粋関数）。

    `roles` の各要素は `id` / `exists`（既定 `True`）/ `name` / `mention` /
    `is_default` / `managed` / `permissions`（危険権限の**名前のリスト**。それ以外の型は
    空として扱う）/ `position` を持つ辞書。
    戻り値は `(拒否, 警告)` の並びで、各要素は `(コード, 表示に使う値)`。
    Discord オブジェクトの取得・実行者権限の確認・文面の組み立ては Cog に残す。
    """
    problems: list[tuple[str, dict[str, object]]] = []
    warnings: list[tuple[str, dict[str, object]]] = []
    for role in roles:
        role_id = role.get("id")
        if not role.get("exists", True):
            problems.append(("missing", {"id": role_id}))
            continue
        name = str(role.get("name") or role_id)
        mention = str(role.get("mention") or name)
        if role.get("is_default"):
            problems.append(("everyone", {"mention": mention}))
            continue
        if role.get("managed"):
            problems.append(("managed", {"mention": mention}))
            continue
        raw_permissions = role.get("permissions")
        # 想定は権限名（文字列）の並び。型が違うものは「危険権限なし」として扱わず空にする。
        permissions = (
            [str(value) for value in raw_permissions]
            if isinstance(raw_permissions, (list, tuple, set, frozenset))
            else []
        )
        blocked = [value for value in permissions if value in SUPPORT_ROLE_BLOCKED_PERMISSIONS]
        if blocked:
            problems.append(("blocked_permission", {"mention": mention, "permissions": blocked}))
            continue
        if permissions:
            warnings.append(("dangerous", {"mention": mention, "permissions": permissions}))
        position = role.get("position")
        if bot_top_position is not None and isinstance(position, int) and position >= bot_top_position:
            warnings.append(("above_bot", {"mention": mention, "bot": bot_top_name or "Bot"}))
        if (
            actor_top_position is not None
            and isinstance(position, int)
            and not actor_is_owner
            and position >= actor_top_position
        ):
            warnings.append(("above_actor", {"mention": mention, "actor": actor_top_name or "実行者"}))
    return problems, warnings


def channel_name(username: str, number: int) -> str:
    """チケットチャンネル名（`ticket-0001-username`）を作る。Discord の 100 文字制限に収める。"""
    safe = re.sub(r"[^a-z0-9_-]+", "-", (username or "user").lower()).strip("-")
    safe = safe[:60] or "user"
    return f"ticket-{number:04d}-{safe}"[:100]


def describe_support_role(code: str, data: Mapping[str, object]) -> str:
    """`evaluate_support_roles()` の判定 `(コード, 値)` を、利用者向けの日本語にする。

    Bot（ロール選択・設置）と Web ダッシュボードで同じ文面を出すために、文面を
    サービス層に 1 つだけ置く（Discord に依存しない）。
    """
    mention = str(data.get("mention") or "@everyone")
    if code == "missing":
        return f"`{data.get('id')}`: ロールが見つかりません（削除された可能性があります）。"
    if code == "everyone":
        return "`@everyone` はサポートロールに指定できません（チケットが全員に公開されます）。"
    if code == "managed":
        return (
            f"{mention} は Bot・連携が管理するロール（managed）のため指定できません。"
            "スタッフ用のロールを指定してください。"
        )
    if code == "blocked_permission":
        return (
            f"{mention} は全権限（`administrator`）を持つため指定できません。\n"
            "管理者はもともと全チャンネルを閲覧できるので、スタッフ用のロールを指定してください。"
        )
    if code == "dangerous":
        raw_permissions = data.get("permissions")
        permissions = [str(name) for name in raw_permissions] if isinstance(raw_permissions, list | tuple) else []
        names = ", ".join(f"`{name}`" for name in permissions)
        return f"{mention} は強い権限（{names}）を持っています。チケットの閲覧はこのロールを持つ人だけに限られます。"
    if code == "above_bot":
        return (
            f"{mention} は Bot（`{data.get('bot')}`）より上位のロールです。チケットの閲覧権限の付与には影響しません。"
        )
    if code == "above_actor":
        return f"{mention} はあなたの最上位ロール（`{data.get('actor')}`）以上です。"
    if code == "unreadable":
        return f"`{data.get('id')}`: ロールの権限を確認できないため検証できません（Bot を再起動してください）。"
    return mention


def support_role_states_from_snapshot(
    snapshot: Mapping[str, object] | None,
    role_ids: list[int],
) -> list[dict[str, object]] | None:
    """`bot_bridge` のスナップショットから、`evaluate_support_roles()` 用のロール状態を作る。

    スナップショットが無い・ロール一覧が無いなど判定できないときは `None`（呼び出し側で
    fail-closed）。危険権限の名前は `services/role_validation.permission_names()` で作る。
    """
    from services import role_validation  # 循環 import を避けるため関数内で読む

    if snapshot is None:
        return None
    snapshot_roles = snapshot.get("roles")
    if not isinstance(snapshot_roles, list):
        return None
    roles: dict[int, Mapping[str, object]] = {}
    for role in snapshot_roles:
        if not isinstance(role, Mapping):
            continue
        try:
            roles[int(role.get("id"))] = role  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    states: list[dict[str, object]] = []
    for role_id in role_ids:
        role = roles.get(int(role_id))
        if role is None:
            states.append({"id": int(role_id), "exists": False})
            continue
        permissions = role.get("permissions")
        is_default = role.get("is_default")
        managed = role.get("managed")
        if not isinstance(permissions, int) or isinstance(permissions, bool) or permissions < 0:
            # 壊れたスナップショットで「危険権限なし」と読み替えない。
            states.append({"id": int(role_id), "exists": True, "unreadable": True})
            continue
        if not isinstance(is_default, bool) or not isinstance(managed, bool):
            states.append({"id": int(role_id), "exists": True, "unreadable": True})
            continue
        states.append(
            {
                "id": int(role_id),
                "exists": True,
                "name": role.get("name") or str(role_id),
                "mention": f"`{role.get('name') or role_id}`",
                "is_default": is_default,
                "managed": managed,
                "permissions": role_validation.permission_names(permissions),
            }
        )
    return states


def support_role_problems_from_snapshot(
    snapshot: Mapping[str, object] | None,
    role_ids: list[int],
    *,
    bot_top_name: str | None = None,
) -> tuple[list[str], list[str]]:
    """Web ダッシュボード用のサポートロール検証（`(保存できない問題, 警告)`）。

    Bot 側の `cogs/tickets.support_role_problems()` と同じ基準・同じ文面を使う。
    実行者自身のロール階層は OAuth のギルド一覧からは分からないため、`above_actor` は見ない。
    """
    if len(role_ids) > MAX_SUPPORT_ROLES:
        return [f"サポートロールは {MAX_SUPPORT_ROLES} 個までです。"], []
    states = support_role_states_from_snapshot(snapshot, role_ids)
    if states is None:
        return (
            ["Bot がこのサーバーに参加していないため、サポートロールを検証できません。"],
            [],
        )
    unreadable = [state for state in states if state.get("unreadable")]
    readable = [state for state in states if not state.get("unreadable")]
    top = snapshot.get("bot_top_role_position") if snapshot is not None else None
    problems, warnings = evaluate_support_roles(
        readable,
        bot_top_position=int(top) if isinstance(top, int) and not isinstance(top, bool) else None,
        bot_top_name=bot_top_name,
    )
    messages = [describe_support_role(code, data) for code, data in problems]
    messages.extend(describe_support_role("unreadable", state) for state in unreadable)
    return messages, [describe_support_role(code, data) for code, data in warnings]


async def create_panel(
    db: Database,
    *,
    message_id: int,
    guild_id: int,
    channel_id: int,
    category_id: int | None = None,
    support_role_ids: list[int] | None = None,
    title: str | None = None,
    description: str | None = None,
) -> TicketPanel:
    panel = TicketPanel(
        message_id=int(message_id),
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        category_id=int(category_id) if category_id is not None else None,
        support_role_ids=normalize_support_roles(support_role_ids or []),
        title=clean_title(title),
        description=clean_description(description),
        created_at=_now(),
    )
    await db.write(
        """
        INSERT INTO ticket_panels
            (message_id, guild_id, channel_id, category_id, support_role_ids, title, description, counter, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
        ON CONFLICT(message_id) DO NOTHING
        """,
        (
            panel.message_id,
            panel.guild_id,
            panel.channel_id,
            panel.category_id,
            json.dumps(panel.support_role_ids),
            panel.title,
            panel.description,
            panel.created_at,
        ),
    )
    # 再作成では連番（counter）を戻さない。DB の値（既存の連番）を正とする。
    stored = await get_panel(db, panel.message_id)
    return stored or panel


async def get_panel(db: Database, message_id: int) -> TicketPanel | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM ticket_panels WHERE message_id = ?", (int(message_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _panel_row(row) if row else None


async def get_panel_by_channel(db: Database, guild_id: int, channel_id: int) -> TicketPanel | None:
    """そのチャンネルに設置された最新のパネルを返す（`/ticket edit` の引数省略用）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM ticket_panels WHERE guild_id = ? AND channel_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (int(guild_id), int(channel_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _panel_row(row) if row else None


async def list_all_panels(db: Database, guild_id: int) -> list[TicketPanel]:
    """ギルドのパネルを**すべて**返す（診断用。一覧・オートコンプリートの上限を掛けない）。

    `list_panels()` は表示用に新しい順の最大 `MAX_LISTED_PANELS` 件だけを返すため、それを
    診断に使うと 51 件目以降のパネルを見落とす（投稿が残っているのに「投稿がありません」と
    表示し得る）。チェックリストのような「設定の実在を確かめる」用途だけがこれを使う。
    """
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM ticket_panels WHERE guild_id = ? ORDER BY created_at DESC, rowid DESC",
            (int(guild_id),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_panel_row(row) for row in rows]


async def list_panels(db: Database, guild_id: int, *, limit: int = MAX_LISTED_PANELS) -> list[TicketPanel]:
    """ギルドのパネルを新しい順に返す（オートコンプリート・一覧用）。"""
    safe_limit = max(1, min(int(limit), MAX_LISTED_PANELS))
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM ticket_panels WHERE guild_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (int(guild_id), safe_limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_panel_row(row) for row in rows]


async def update_panel(
    db: Database,
    message_id: int,
    *,
    guild_id: int,
    title: str | None = None,
    description: str | None = None,
    support_role_ids: list[int] | None = None,
    expect_support_role_ids: list[int] | None = None,
    audit: dict[str, object] | None = None,
) -> TicketPanel | None:
    """パネルのタイトル・説明文・サポートロールを編集する（渡した項目だけ変える）。

    `guild_id` のギルドのパネルだけを対象にし、存在しない・別ギルドなら `None`（何も書かない）。
    `expect_support_role_ids` は**ロールを変えるときも**渡せる（検証に使った一覧＝読み取った
    時点の値）。トランザクション内の最新値と違っていたら（他の人が同時に変えた）、
    最後の書き込みで黙って上書きせず `ValueError` にする。
    `audit` を渡すと、同じトランザクションで監査ログ（`dashboard_audit_logs`）に 1 件残す。
    """
    async with db.transaction() as conn:
        panel = await get_panel(db, message_id)
        if panel is None or panel.guild_id != int(guild_id):
            return None
        if (
            expect_support_role_ids is not None
            and [int(role_id) for role_id in expect_support_role_ids] != panel.support_role_ids
        ):
            raise ValueError("他の操作でサポートロールが変更されました。もう一度 `/ticket edit` を開いてください。")
        if support_role_ids is not None:
            panel.support_role_ids = normalize_support_roles(support_role_ids)
        if title is not None:
            panel.title = clean_title(title)
        if description is not None:
            panel.description = clean_description(description)
        await conn.execute(
            "UPDATE ticket_panels SET title = ?, description = ?, support_role_ids = ? "
            "WHERE message_id = ? AND guild_id = ?",
            (
                panel.title,
                panel.description,
                json.dumps(panel.support_role_ids),
                panel.message_id,
                panel.guild_id,
            ),
        )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=int(guild_id),
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "ticket.update"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return panel


async def next_number(db: Database, message_id: int) -> int:
    """パネルごとのチケット連番を 1 つ進めて返す（同時押しでも重複しない）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE ticket_panels SET counter = counter + 1 WHERE message_id = ? RETURNING counter",
            (int(message_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return 0
    return int(row[0])


async def open_ticket(db: Database, *, guild_id: int, channel_id: int, user_id: int) -> Ticket | None:
    """チケットを開く。同じサーバーで既に開いているチケットがあれば `None`。"""
    async with db.transaction() as conn:
        existing = await get_open_by_user(db, guild_id, user_id)
        if existing is not None:
            return None
        created = _now()
        try:
            cursor = await conn.execute(
                """
                INSERT INTO tickets (guild_id, channel_id, user_id, status, created_at)
                VALUES (?, ?, ?, 'open', ?)
                """,
                (int(guild_id), int(channel_id), int(user_id), created),
            )
        except sqlite3.IntegrityError:
            # 同じ channel_id が既に別のチケットとして登録されている（競合・再試行）。
            return None
        ticket_id = int(cursor.lastrowid or 0)
        await cursor.close()
    return Ticket(
        id=ticket_id,
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        user_id=int(user_id),
        created_at=created,
    )


async def get_open_by_user(db: Database, guild_id: int, user_id: int) -> Ticket | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM tickets WHERE guild_id = ? AND user_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
            (int(guild_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _ticket_row(row) if row else None


async def get_latest_by_user(db: Database, guild_id: int, user_id: int) -> Ticket | None:
    """その利用者の最新チケット（状態を問わない）。終了処理中の重複作成を防ぐために使う。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM tickets WHERE guild_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
            (int(guild_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _ticket_row(row) if row else None


async def get_by_channel(db: Database, channel_id: int) -> Ticket | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM tickets WHERE channel_id = ? ORDER BY id DESC LIMIT 1",
            (int(channel_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _ticket_row(row) if row else None


async def close_ticket(db: Database, channel_id: int, closed_by: int) -> Ticket | None:
    """開いているチケットを閉じる。すでに閉じていれば `None`。"""
    async with db.transaction() as conn:
        ticket = await get_by_channel(db, channel_id)
        if ticket is None or ticket.status != "open":
            return None
        closed_at = _now()
        await conn.execute(
            "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = ? WHERE id = ?",
            (closed_at, int(closed_by), ticket.id),
        )
    return Ticket(
        id=ticket.id,
        guild_id=ticket.guild_id,
        channel_id=ticket.channel_id,
        user_id=ticket.user_id,
        status="closed",
        created_at=ticket.created_at,
        closed_at=closed_at,
        closed_by=int(closed_by),
        claimed_by=ticket.claimed_by,
        claimed_at=ticket.claimed_at,
    )


async def close_missing_channel(db: Database, channel_id: int) -> bool:
    """Discord 側で削除されたチケットの行を閉じる（作成者が新しいチケットを開けるようにする）。"""
    updated = await db.write(
        "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = NULL "
        "WHERE channel_id = ? AND status = 'open'",
        (_now(), int(channel_id)),
    )
    return bool(updated)


async def claim(db: Database, channel_id: int, staff_id: int) -> tuple[str, Ticket | None]:
    """チケットの担当者を立てる。

    戻り値は `(結果, 最新のチケット)`。結果は `claimed` / `already`（別の人が担当中） /
    `mine`（すでに自分が担当） / `missing` / `closed`。
    """
    async with db.transaction() as conn:
        ticket = await get_by_channel(db, channel_id)
        if ticket is None:
            return "missing", None
        if ticket.status != "open":
            return "closed", ticket
        if ticket.claimed_by is not None:
            return ("mine" if ticket.claimed_by == int(staff_id) else "already"), ticket
        claimed_at = _now()
        await conn.execute(
            "UPDATE tickets SET claimed_by = ?, claimed_at = ? WHERE id = ? AND claimed_by IS NULL",
            (int(staff_id), claimed_at, ticket.id),
        )
        ticket.claimed_by = int(staff_id)
        ticket.claimed_at = claimed_at
    return "claimed", ticket


async def unclaim(
    db: Database,
    channel_id: int,
    user_id: int,
    *,
    force: bool = False,
) -> tuple[str, Ticket | None]:
    """チケットの担当を外す。

    戻り値は `(結果, 最新のチケット)`。結果は `unclaimed` / `not_claimed`（担当者なし） /
    `other`（別の人が担当中。`force=True` の管理者だけ解除できる） / `missing` / `closed`。
    """
    async with db.transaction() as conn:
        ticket = await get_by_channel(db, channel_id)
        if ticket is None:
            return "missing", None
        if ticket.status != "open":
            return "closed", ticket
        if ticket.claimed_by is None:
            return "not_claimed", ticket
        if ticket.claimed_by != int(user_id) and not force:
            return "other", ticket
        await conn.execute(
            "UPDATE tickets SET claimed_by = NULL, claimed_at = NULL WHERE id = ?",
            (ticket.id,),
        )
        ticket.claimed_by = None
        ticket.claimed_at = None
    return "unclaimed", ticket


def transcript_filename(ticket: Ticket, channel_name: str | None = None) -> str:
    """Transcript のファイル名（`ticket-0001-username.md`）。"""
    base = channel_name or f"ticket-{ticket.id:04d}"
    safe = re.sub(r"[^a-z0-9_-]+", "-", base.lower()).strip("-") or f"ticket-{ticket.id:04d}"
    return f"{safe[:90]}.md"


def _escape_markdown(text: str) -> str:
    """見出し・名前の Markdown 偽装を防ぐ（Discord に依存しない最小限のエスケープ）。"""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|>~])", r"\\\1", str(text))


def build_transcript(
    ticket: Ticket,
    messages: Iterable[Mapping[str, object]],
    *,
    channel_name: str | None = None,
    closed_by: int | None = None,
) -> str:
    """チケットの会話ログを Markdown で組み立てる（純粋関数）。

    `messages` の各要素は `author` / `author_id` / `created_at` / `content` /
    `attachments`（URL の並び）を持つ Mapping。Discord の型に依存しない。
    """
    title = f"# チケット #{ticket.id:04d} の会話ログ"
    if channel_name:
        title = f"# チケット #{ticket.id:04d}（{_escape_markdown(channel_name)}）の会話ログ"
    lines = [
        title,
        "",
        f"- 作成者: <@{ticket.user_id}>（`{ticket.user_id}`）",
        f"- チャンネル ID: `{ticket.channel_id}`",
        f"- 開設: {ticket.created_at}",
    ]
    if closed_by is not None:
        lines.append(f"- 閉じた日時: {_now()}")
        lines.append(f"- 閉じた人: <@{closed_by}>（`{closed_by}`）")
    if ticket.claimed_by is not None:
        lines.append(f"- 担当者: <@{ticket.claimed_by}>（`{ticket.claimed_by}`）")
    lines.extend(["", "---", ""])

    collected = list(islice(messages, MAX_TRANSCRIPT_MESSAGES))
    if not collected:
        lines.append("（メッセージはありませんでした）")
    for message in collected:
        author = _escape_markdown(str(message.get("author") or "不明なユーザー"))
        author_id = message.get("author_id")
        created_at = str(message.get("created_at") or "")
        header = f"**{author}**"
        if author_id is not None:
            header += f"（`{author_id}`）"
        if created_at:
            header += f" — {created_at}"
        content = str(message.get("content") or "").strip() or "（本文なし）"
        lines.append(header)
        lines.append("")
        lines.extend(f"> {line}" if line else ">" for line in content.splitlines())
        raw_attachments = message.get("attachments")
        attachments = [str(url) for url in raw_attachments] if isinstance(raw_attachments, list | tuple) else []
        if attachments:
            lines.append("")
            lines.append("添付ファイル:")
            for url in attachments:
                lines.append(f"- {url}")
        lines.append("")

    text = "\n".join(lines)
    if len(text) > MAX_TRANSCRIPT_CHARS:
        text = text[:MAX_TRANSCRIPT_CHARS] + "\n\n…（長すぎるため以下省略）"
    return text


async def open_count(db: Database, guild_id: int) -> int:
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS total FROM tickets WHERE guild_id = ? AND status = 'open'",
        (int(guild_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row else 0


async def claimed_count(db: Database, guild_id: int) -> int:
    """対応中のうち、担当者が決まっているチケットの数。"""
    cursor = await db.conn.execute(
        "SELECT COUNT(*) AS total FROM tickets WHERE guild_id = ? AND status = 'open' AND claimed_by IS NOT NULL",
        (int(guild_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row else 0
