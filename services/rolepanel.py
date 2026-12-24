"""ロールパネル（ボタン／セレクトでロールを付け外しできるパネル）の設定を扱う。

パネルの見た目と操作は `cogs/rolepanel/`、ロールの付け外しは Discord API 側の責務。
ここでは「どのメッセージに・どのロールを・単一/複数どちらで出すか」と、パネルごとの
専用短縮 ID（ギルド内で一意）を SQLite に保存する。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

from services import dashboard, role_conflicts, search
from services.database import Database, clamp_limit
from services.revision import RevisionConflict, current_revision, normalize_revision

MODES: tuple[str, ...] = ("single", "multi")
# 操作方式: `select`（1 つのセレクトにロールをまとめる）と `button`（ロールごとに 1 ボタン）。
# 既存のパネルは `select` で移行する。
STYLES: tuple[str, ...] = ("select", "button")
STYLE_LABELS: dict[str, str] = {"select": "セレクト式", "button": "ボタン式"}
MAX_ROLES = 25
# ボタン式は 1 行 5 個・最大 4 行（20 個）。5 行目は「表示を更新」「所持ロール確認」に使う。
MAX_BUTTON_ROLES = 20
MAX_TITLE = 256
MAX_DESCRIPTION = 2000
# 専用 ID は 6 桁まで（スラッシュのオートコンプリートで入力しやすい長さに留める）。
MAX_SHORT_ID = 999_999
# メッセージ ID（スノーフレーク）と専用 ID を桁数で見分ける境界。
MESSAGE_ID_MIN_DIGITS = 17
# SQLite の INTEGER（符号付き 64 ビット）に収まる最大値。これを超える値を SQL に渡すと OverflowError になる。
MAX_SQLITE_INT = 2**63 - 1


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
    style: str = "select"
    # 設定を変更するたびに +1 する楽観ロックの世代（`revision` 列）。
    revision: int = 0
    created_at: str = ""
    updated_at: str = ""
    # ギルド内で一意な短縮 ID（Embed 左下に表示し、コマンドの `panel_id` に使う）。
    short_id: int = 0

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
        style=_safe_style(row["style"]),
        revision=_safe_revision(row["revision"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"] or row["created_at"]),
        short_id=int(row["short_id"]),
    )


def parse_panel_ref(value: object) -> str:
    """`panel_id` 引数を検証する（数字のみ・SQLite に収まる範囲）。

    専用 ID（例: `3`）と従来のメッセージ ID（17〜20 桁）の両方を受け付ける。
    不正な値は日本語の `ValueError` にする（コマンド側で Embed にして返す）。
    SQLite の INTEGER を超える値は、パラメータ結合時の `OverflowError` になる前にここで拒否する。
    """
    text = str(value or "").strip().lstrip("#").strip()
    # `isdigit()` は `²` のように `int()` で変換できない文字も通すため、十進数字だけを受け付ける。
    if not text.isdecimal() or not 1 <= len(text) <= 20:
        raise ValueError("パネルIDは Embed 左下の専用ID（例: 3）か、メッセージ ID（数字）で指定してください。")
    if int(text) > MAX_SQLITE_INT:
        raise ValueError("パネルIDが大きすぎます。Embed 左下の専用ID（例: 3）で指定してください。")
    return text


def _looks_like_message_id(text: str) -> bool:
    return len(text) >= MESSAGE_ID_MIN_DIGITS


def _short_id_value(text: str) -> int | None:
    if not text.isdecimal() or len(text) > len(str(MAX_SHORT_ID)):
        return None
    value = int(text)
    return value if 1 <= value <= MAX_SHORT_ID else None


def _safe_style(value: object) -> str:
    """保存済みの操作方式を `select` / `button` に倒す（壊れた値は既定の `select`）。"""
    text = str(value or "").strip().lower()
    return text if text in STYLES else "select"


def _safe_revision(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return 0
    return number if number >= 0 else 0


def validate_mode(mode: str) -> str:
    value = (mode or "").strip().lower()
    if value not in MODES:
        raise ValueError("モードは `single`（1 つだけ）か `multi`（複数可）で指定してください。")
    return value


def validate_style(style: str | None) -> str:
    value = (style or "select").strip().lower()
    if value not in STYLES:
        raise ValueError("表示形式は `select`（セレクト式）か `button`（ボタン式）で指定してください。")
    return value


def check_style_capacity(style: str, role_ids: list[int]) -> None:
    """操作方式に対してロールが多すぎないか検証する（ボタン式は 20 個まで）。"""
    if style == "button" and len(role_ids) > MAX_BUTTON_ROLES:
        raise ValueError(
            f"ボタン式のパネルに設定できるロールは {MAX_BUTTON_ROLES} 個までです（いま {len(role_ids)} 個）。"
        )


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


async def _next_short_id(conn, guild_id: int) -> int:
    """そのギルドで次の専用 ID を採番する（`transaction()` の中から呼ぶ）。"""
    cursor = await conn.execute(
        "SELECT COALESCE(MAX(short_id), 0) + 1 AS next_id FROM rolepanel_panels WHERE guild_id = ?",
        (int(guild_id),),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["next_id"]) if row else 1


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
    style: str = "select",
) -> RolePanel:
    now = _now()
    validated_style = validate_style(style)
    normalized_roles = normalize_role_ids(role_ids)
    check_style_capacity(validated_style, normalized_roles)
    panel = RolePanel(
        message_id=int(message_id),
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        title=clean_title(title),
        description=clean_description(description),
        mode=validate_mode(mode),
        role_ids=normalized_roles,
        style=validated_style,
        created_at=now,
        updated_at=now,
    )
    async with db.transaction() as conn:
        # 誰でも押せるパネルに、管理者/Mod・除外・隔離ロールを混ぜない。
        # 検査と保存の間に settings 側の保存が割り込まないよう、同じトランザクションで行う。
        if problem := await role_conflicts.conflict_problem(db, panel.guild_id, "panel_role_ids", panel.role_ids):
            raise ValueError(problem)
        # 同じメッセージ ID の再登録（upsert）では既存の専用 ID を保つ。
        cursor = await conn.execute("SELECT short_id FROM rolepanel_panels WHERE message_id = ?", (panel.message_id,))
        existing = await cursor.fetchone()
        await cursor.close()
        panel.short_id = int(existing["short_id"]) if existing else await _next_short_id(conn, panel.guild_id)
        await conn.execute(
            """
            INSERT INTO rolepanel_panels
                (message_id, guild_id, channel_id, short_id, title, description, mode, role_ids, style,
                 revision, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                short_id = excluded.short_id,
                title = excluded.title,
                description = excluded.description,
                mode = excluded.mode,
                role_ids = excluded.role_ids,
                style = excluded.style,
                revision = rolepanel_panels.revision + 1,
                updated_at = excluded.updated_at
            """,
            (
                panel.message_id,
                panel.guild_id,
                panel.channel_id,
                panel.short_id,
                panel.title,
                panel.description,
                panel.mode,
                json.dumps(panel.role_ids),
                panel.style,
                panel.created_at,
                panel.updated_at,
            ),
        )
    return panel


async def restore_panel_location(
    db: Database,
    *,
    guild_id: int,
    expected_message_id: int,
    message_id: int,
    channel_id: int,
) -> bool:
    """再投稿が失敗したとき、登録を元のメッセージへ戻す（条件付き）。

    登録が `expected_message_id` のままのときだけ戻す（別の操作で既に動いていれば触らない）。
    戻せたら `True`。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE rolepanel_panels SET message_id = ?, channel_id = ? WHERE message_id = ? AND guild_id = ?",
            (int(message_id), int(channel_id), int(expected_message_id), int(guild_id)),
        )
        return bool(cursor.rowcount)


async def delete_panel(
    db: Database,
    message_id: int,
    *,
    guild_id: int | None = None,
    audit: dict[str, object] | None = None,
) -> bool:
    """パネルを削除する（`guild_id` を渡すと、そのギルドのパネルだけを削除する）。

    `audit` を渡すと、削除と同じトランザクションで監査ログ（`dashboard_audit_logs`）に 1 件残す。
    """
    async with db.transaction() as conn:
        if guild_id is None:
            cursor = await conn.execute("DELETE FROM rolepanel_panels WHERE message_id = ?", (int(message_id),))
        else:
            cursor = await conn.execute(
                "DELETE FROM rolepanel_panels WHERE message_id = ? AND guild_id = ?",
                (int(message_id), int(guild_id)),
            )
        deleted = bool(cursor.rowcount)
        if deleted and audit is not None:
            # ペイロードの `guild_id` が 0・空なら、操作対象のギルド（無ければ 0）で記録する。
            audit_guild_id = dashboard.audit_guild_id(audit) or guild_id or 0
            await dashboard.record_with_conn(
                conn,
                guild_id=int(audit_guild_id),
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "rolepanel.delete"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return deleted


async def get_panel(db: Database, message_id: int) -> RolePanel | None:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM rolepanel_panels WHERE message_id = ?", (int(message_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def get_panel_by_short_id(db: Database, guild_id: int, short_id: int) -> RolePanel | None:
    """専用 ID からパネルを引く。検索は必ず `(guild_id, short_id)` の複合条件で行う。"""
    value = int(short_id)
    if value <= 0:
        return None
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM rolepanel_panels WHERE guild_id = ? AND short_id = ?",
            (int(guild_id), value),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def resolve_panel(db: Database, guild_id: int, value: object) -> RolePanel | None:
    """`panel_id` 引数をパネルに解決する（専用 ID 優先・従来のメッセージ ID も可）。

    どちらも `guild_id` を必ず照合するため、別ギルドのパネルは取得できない。
    数字以外・桁外れの入力は `ValueError`。
    """
    text = parse_panel_ref(value)
    prefer_message_id = _looks_like_message_id(text)

    if not prefer_message_id:
        short_id = _short_id_value(text)
        if short_id is not None:
            panel = await get_panel_by_short_id(db, guild_id, short_id)
            if panel is not None:
                return panel

    panel = await get_panel(db, int(text))
    if panel is not None and panel.guild_id == int(guild_id):
        return panel
    return None


async def list_panels(db: Database, guild_id: int, *, limit: int = 20) -> list[RolePanel]:
    cursor = await db.conn.execute(
        "SELECT * FROM rolepanel_panels WHERE guild_id = ? ORDER BY created_at DESC LIMIT ?",
        (int(guild_id), clamp_limit(limit, default=20, maximum=100)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def search_panels(
    db: Database,
    guild_id: int,
    query: str = "",
    *,
    limit: int = 25,
    after_short_id: int = 0,
) -> list[RolePanel]:
    """専用 ID とタイトルでパネルを探す（ギルド内・件数で先に切らない）。

    オートコンプリート用。`limit` は**一致した結果**に適用する（新しい順に 100 件読んでから
    探すと、古いパネルが候補に出ないため）。呼び出し側は `after_short_id` に前ページの最後の
    専用 ID を渡して、閲覧できないパネルが混ざっても次のページへ進める。
    `LIKE` のワイルドカードはエスケープする。
    """
    text = str(query or "").strip().lstrip("#").strip()
    sql = "SELECT * FROM rolepanel_panels WHERE guild_id = ? AND short_id > ?"
    params: list[int | str] = [int(guild_id), int(after_short_id)]
    if text:
        pattern = search.like_pattern(text)
        clauses = ["title LIKE ? ESCAPE ?", "CAST(short_id AS TEXT) LIKE ? ESCAPE ?"]
        params.extend([pattern, search.LIKE_ESCAPE, pattern, search.LIKE_ESCAPE])
        if text.isdecimal():
            clauses.append("CAST(message_id AS TEXT) LIKE ? ESCAPE ?")
            params.extend([pattern, search.LIKE_ESCAPE])
        sql += " AND (" + " OR ".join(clauses) + ")"
    sql += " ORDER BY short_id ASC LIMIT ?"
    params.append(clamp_limit(limit, default=25, maximum=100))
    cursor = await db.conn.execute(sql, tuple(params))
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def iter_panels(db: Database, guild_id: int, *, batch_size: int = 500) -> AsyncIterator[list[RolePanel]]:
    """ギルドの全パネルを 1 回のクエリで先頭から順に返す（件数を数える一覧用）。

    1 つのカーソルを分割して読むので、ページごとに SELECT し直す場合のように
    途中の削除・作成で件数がずれない。呼び出し側は返ってきた分だけ数えればよく、
    全件をメモリに持たなくてよい。
    """
    # 同じ接続を共有しているため、書き込みと排他した読み取り（db.read()）の中でカーソルを開く。
    # 途中で別のコルーチンが commit / rollback しても、未確定の行を数えない。
    # Discord の API 呼び出しは、この読み取りの外（呼び出し側）で行うこと。
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM rolepanel_panels WHERE guild_id = ? ORDER BY short_id ASC",
            (int(guild_id),),
        )
        try:
            while True:
                rows = await cursor.fetchmany(max(1, int(batch_size)))
                if not rows:
                    break
                yield [_row(row) for row in rows]
        finally:
            await cursor.close()


async def _save_role_ids(db: Database, panel: RolePanel) -> RolePanel:
    panel.updated_at = _now()
    await db.write(
        "UPDATE rolepanel_panels SET role_ids = ?, updated_at = ? WHERE message_id = ?",
        (json.dumps(panel.role_ids), panel.updated_at, panel.message_id),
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
        check_style_capacity(panel.style, panel.role_ids)
        if problem := await role_conflicts.conflict_problem(db, panel.guild_id, "panel_role_ids", panel.role_ids):
            raise ValueError(problem)
        panel.updated_at = _now()
        panel.revision += 1
        await conn.execute(
            "UPDATE rolepanel_panels SET role_ids = ?, revision = revision + 1, updated_at = ? WHERE message_id = ?",
            (json.dumps(panel.role_ids), panel.updated_at, panel.message_id),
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
        panel.updated_at = _now()
        panel.revision += 1
        await conn.execute(
            "UPDATE rolepanel_panels SET role_ids = ?, revision = revision + 1, updated_at = ? WHERE message_id = ?",
            (json.dumps(panel.role_ids), panel.updated_at, panel.message_id),
        )
    return panel


def revision_matches(panel: RolePanel, expect_revision: object, expect_updated_at: str | None) -> bool:
    """楽観ロックの期待値が今のパネルと一致するか。

    `expect_revision` は整数の世代（`panel.revision`）を基本とする。旧クライアントが
    `updated_at` の ISO 文字列を送ってくる場合も受け付け、`expect_updated_at` も引き続き照合する。
    """
    if expect_revision is not None:
        text = str(expect_revision).strip()
        if text.isdecimal():
            if int(text) != int(panel.revision):
                return False
        elif normalize_revision(expect_revision) != current_revision(panel.updated_at):
            return False
    return expect_updated_at is None or normalize_revision(expect_updated_at) == current_revision(panel.updated_at)


async def update_panel(
    db: Database,
    message_id: int,
    *,
    guild_id: int,
    title: str | None = None,
    description: str | None = None,
    mode: str | None = None,
    role_ids: list[int] | None = None,
    style: str | None = None,
    expect_role_ids: list[int] | None = None,
    expect_updated_at: str | None = None,
    expect_revision: object = None,
    audit: dict[str, object] | None = None,
) -> RolePanel | None:
    """パネルの設定を編集する（渡した項目だけ変える。専用 ID は変わらない）。

    `guild_id` を渡したギルドのパネルだけを対象にする。ロールの入れ替えは保存時に
    予約ロール（管理者/Mod・除外・隔離）との重なりを再検証し、不適合は `ValueError`。

    `expect_role_ids`（検証に使ったロール一覧）は、**ロールを変えるときも**渡せる。トランザクション内の
    最新値と違っていたら（他のモデレーターが同時にロールを変えた）、古い一覧で上書きせず
    `ValueError` にする（読み取ってから保存するまでの間に、別の操作のロール変更を消さない）。
    """
    async with db.transaction() as conn:
        panel = await get_panel(db, message_id)
        if panel is None or panel.guild_id != int(guild_id):
            return None
        if expect_role_ids is not None and [int(role_id) for role_id in expect_role_ids] != panel.role_ids:
            raise ValueError(
                "他の操作でパネルのロールが変更されました。最新の内容を読み直してから、もう一度保存してください"
                "（Bot は `/rolepanel edit` を開き直してください）。"
            )
        if not revision_matches(panel, expect_revision, expect_updated_at):
            raise RevisionConflict("他の人が先にパネルを保存しました。最新の内容を確認して、もう一度保存してください。")
        if style is not None:
            panel.style = validate_style(style)
        if role_ids is not None:
            panel.role_ids = normalize_role_ids(role_ids)
            check_style_capacity(panel.style, panel.role_ids)
            if problem := await role_conflicts.conflict_problem(db, panel.guild_id, "panel_role_ids", panel.role_ids):
                raise ValueError(problem)
        check_style_capacity(panel.style, panel.role_ids)
        if title is not None:
            panel.title = clean_title(title)
        if description is not None:
            panel.description = clean_description(description)
        if mode is not None:
            panel.mode = validate_mode(mode)
        panel.updated_at = _now()
        panel.revision += 1
        await conn.execute(
            "UPDATE rolepanel_panels SET title = ?, description = ?, mode = ?, role_ids = ?, style = ?,"
            " revision = revision + 1, updated_at = ? WHERE message_id = ?",
            (
                panel.title,
                panel.description,
                panel.mode,
                json.dumps(panel.role_ids),
                panel.style,
                panel.updated_at,
                panel.message_id,
            ),
        )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=int(guild_id),
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "rolepanel.update"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return panel


async def move_panel(
    db: Database,
    message_id: int,
    *,
    guild_id: int,
    new_message_id: int,
    new_channel_id: int,
) -> RolePanel | None:
    """再投稿したパネルに、設定と専用 ID を引き継ぐ（新しいメッセージ ID / チャンネルへ付け替え）。"""
    async with db.transaction() as conn:
        panel = await get_panel(db, message_id)
        if panel is None or panel.guild_id != int(guild_id):
            return None
        await conn.execute(
            "UPDATE rolepanel_panels SET message_id = ?, channel_id = ?, updated_at = ?"
            " WHERE message_id = ? AND guild_id = ?",
            (int(new_message_id), int(new_channel_id), _now(), int(message_id), int(guild_id)),
        )
    panel.message_id = int(new_message_id)
    panel.channel_id = int(new_channel_id)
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
