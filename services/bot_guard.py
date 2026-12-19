"""不正な Bot 追加と外部 Bot・Webhook 投稿の監視（判定と履歴）。

- Bot 追加の可否は「実行者がサーバー所有者・管理者・管理者/Mod ロール・除外ロールか」で判定する。
- 外部 Bot・Webhook の投稿は、招待リンク・`@everyone` / `@here`・大量メンションという
  **強いシグナル**だけで対象にする（通常のシステム通知や GitHub 連携の投稿は消さない）。
- 実際の処置（キック・タイムアウト・ロール剥離・Webhook 削除）は `cogs/` 側で行う。
  ここでは `discord` を import しない（Web ダッシュボードと共有するため）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services import antispam
from services.database import Database

# メッセージ監視で対象にするシグナル（これ以外の「リンク」「連投」などでは消さない）。
STRONG_SIGNAL_KINDS: tuple[str, ...] = ("invite", "everyone", "mass_mention")

# 同じ Webhook が何回目の違反で自動削除の対象になるか（2 回以上）。
WEBHOOK_REPEAT_THRESHOLD: int = 2

# Bot 追加の履歴種別（`bot_guard_events.kind`）。
KIND_BOT_ADD: str = "bot_add"
KIND_WEBHOOK: str = "webhook"
KIND_BOT_MESSAGE: str = "bot_message"


@dataclass(frozen=True, slots=True)
class GuardSignal:
    """外部 Bot・Webhook の投稿から検出した強いシグナル。"""

    kind: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class RoleInfo:
    """ロール剥離の判定に使う最小限のロール情報（Discord の型を持ち込まない）。"""

    role_id: int
    position: int
    is_default: bool = False
    managed: bool = False
    dangerous: bool = False
    protected: bool = False


def strong_signals(
    content: str,
    *,
    mention_count: int = 0,
    everyone: bool = False,
    own_invite_codes: set[str] | None = None,
    include_invites: bool = True,
) -> list[GuardSignal]:
    """外部 Bot・Webhook の投稿から、削除の対象になる強いシグナルだけを返す。

    `include_invites=False` は招待一覧を取得できなかったときに使う（自サーバーの招待か
    どうかを確かめられないまま、正規の招待を含む投稿を削除しないため）。
    """
    detected = antispam.detect_signals(
        content,
        mention_count=mention_count,
        everyone=everyone,
        own_invite_codes=own_invite_codes,
    )
    return [
        GuardSignal(signal.kind, signal.detail)
        for signal in detected
        if signal.kind in STRONG_SIGNAL_KINDS and (include_invites or signal.kind != "invite")
    ]


def signal_rule(signals: Sequence[GuardSignal]) -> str:
    """検知項目を履歴・ログ用の 1 つの文字列にする。"""
    return "+".join(signal.kind for signal in signals) if signals else "none"


def is_trusted_actor(
    *,
    actor_id: int | None,
    guild_owner_id: int | None,
    has_manage_guild: bool,
    has_administrator: bool,
    role_ids: Iterable[int],
    admin_role_ids: Iterable[int],
    exempt_role_ids: Iterable[int],
) -> bool:
    """Bot を追加した実行者を「正規の追加」とみなせるか。

    実行者が特定できない（`actor_id is None`）場合は常に `False`（推測で許可しない）。
    除外ロール・管理者/Mod ロールは `@everyone`（ギルド ID）を除いた集合を渡す前提。
    """
    if actor_id is None:
        return False
    if guild_owner_id is not None and actor_id == guild_owner_id:
        return True
    if has_administrator or has_manage_guild:
        return True
    roles = set(role_ids)
    if not roles:
        return False
    return bool(roles & (set(admin_role_ids) | set(exempt_role_ids)))


def role_is_below_target(*, position: int, role_id: int, other_position: int, other_role_id: int) -> bool:
    """Discord の並び順で「下位」か。

    discord.py の `Role.__lt__` と同じ順序を使う（position が小さいほど下位、同じ position なら
    **ID が大きいほど下位**）。`@everyone` は呼び出し側で別扱いにする（`RoleInfo.is_default`）。
    """
    if int(position) != int(other_position):
        return int(position) < int(other_position)
    return int(role_id) > int(other_role_id)


def dangerous_role_ids_to_strip(
    roles: Iterable[RoleInfo],
    *,
    bot_position: int,
    bot_role_id: int,
) -> list[int]:
    """実行者から剥離してよい危険権限ロールの ID を返す。

    オーナー・管理者・除外ロール（`protected`）・`@everyone`・外部連携（`managed`）・
    Bot 以上に位置するロール（剥離できない）には触れない。危険権限を持たないロールも残す。
    """
    stripped: list[int] = []
    for role in roles:
        if role.is_default or role.managed or role.protected or not role.dangerous:
            continue
        if not role_is_below_target(
            position=role.position,
            role_id=role.role_id,
            other_position=bot_position,
            other_role_id=bot_role_id,
        ):
            continue
        stripped.append(role.role_id)
    return stripped


def should_delete_webhook(
    *,
    allowed: bool,
    hits: int,
    auto_delete_enabled: bool,
    dry_run: bool,
) -> bool:
    """Webhook 本体を自動削除するか。

    ① 許可リスト外 ② 同じ Webhook の繰り返し違反（`WEBHOOK_REPEAT_THRESHOLD` 回以上）
    ③ `webhook_auto_delete_enabled` が ON の 3 条件がすべて揃ったときだけ `True`。
    ドライラン中は削除しない。
    """
    if allowed or dry_run or not auto_delete_enabled:
        return False
    return hits >= WEBHOOK_REPEAT_THRESHOLD


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _since(hours: int) -> str:
    return (datetime.now(UTC) - timedelta(hours=max(0, int(hours)))).isoformat()


async def record_event(
    db: Database,
    *,
    guild_id: int,
    kind: str,
    target_id: int,
    actor_id: int | None = None,
    channel_id: int | None = None,
    message_id: int | None = None,
    detail: str = "",
    dry_run: bool = False,
) -> int:
    """Bot 追加・外部 Bot/Webhook の違反を 1 件記録し、その ID を返す。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO bot_guard_events
                (guild_id, kind, actor_id, target_id, channel_id, message_id, detail, dry_run, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(guild_id),
                str(kind),
                int(actor_id) if actor_id is not None else None,
                int(target_id),
                int(channel_id) if channel_id is not None else None,
                int(message_id) if message_id is not None else None,
                str(detail)[:1000],
                int(bool(dry_run)),
                _now(),
            ),
        )
    return int(cursor.lastrowid or 0)


async def count_events(
    db: Database,
    *,
    guild_id: int,
    kind: str,
    target_id: int,
    window_hours: int,
) -> int:
    """直近 `window_hours` 時間の同じ対象の違反件数を返す（ドライランの記録は数えない）。"""
    cursor = await db.conn.execute(
        """
        SELECT COUNT(*) AS total FROM bot_guard_events
        WHERE guild_id = ? AND kind = ? AND target_id = ? AND dry_run = 0 AND created_at >= ?
        """,
        (int(guild_id), str(kind), int(target_id), _since(window_hours)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row is not None else 0


async def has_message_event(db: Database, *, guild_id: int, message_id: int) -> bool:
    """このメッセージがすでに違反として記録されているか（編集で二重に数えない）。"""
    cursor = await db.conn.execute(
        "SELECT 1 FROM bot_guard_events WHERE guild_id = ? AND message_id = ? LIMIT 1",
        (int(guild_id), int(message_id)),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None


async def record_violation(
    db: Database,
    *,
    guild_id: int,
    kind: str,
    target_id: int,
    actor_id: int | None = None,
    channel_id: int | None = None,
    message_id: int | None = None,
    window_hours: int,
) -> tuple[int, int, bool]:
    """違反を 1 件記録し、その時点の違反件数を同じトランザクションで数えて返す。

    件数の確認と記録を分けると、同じ Webhook の連続投稿が同時に「初回」と判定されて
    エスカレーションを取りこぼすため、1 つの書き込みで確定させる。同じメッセージ
    （`guild_id` + `message_id`）は一意なので、投稿とその編集が同時に届いても 1 回だけ数える。

    戻り値は（イベント ID, その対象の違反件数, 新しく記録したか）。すでに記録済みの
    メッセージでは `新しく記録したか` が `False` になり、件数も増えない。
    """
    now = _now()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            INSERT OR IGNORE INTO bot_guard_events
                (guild_id, kind, actor_id, target_id, channel_id, message_id, detail, dry_run, created_at)
            VALUES (?, ?, ?, ?, ?, ?, '', 0, ?)
            """,
            (
                int(guild_id),
                str(kind),
                int(actor_id) if actor_id is not None else None,
                int(target_id),
                int(channel_id) if channel_id is not None else None,
                int(message_id) if message_id is not None else None,
                now,
            ),
        )
        recorded = cursor.rowcount > 0
        event_id = int(cursor.lastrowid or 0)
        if not recorded and message_id is not None:
            existing = await conn.execute(
                "SELECT id FROM bot_guard_events WHERE guild_id = ? AND message_id = ? LIMIT 1",
                (int(guild_id), int(message_id)),
            )
            existing_row = await existing.fetchone()
            await existing.close()
            if existing_row is not None:
                event_id = int(existing_row["id"])
        count_cursor = await conn.execute(
            """
            SELECT COUNT(*) AS total FROM bot_guard_events
            WHERE guild_id = ? AND kind = ? AND target_id = ? AND dry_run = 0 AND created_at >= ?
            """,
            (int(guild_id), str(kind), int(target_id), _since(window_hours)),
        )
        row = await count_cursor.fetchone()
        await count_cursor.close()
    return event_id, int(row["total"]) if row is not None else 1, recorded


async def set_event_detail(db: Database, event_id: int, detail: str) -> None:
    """記録した違反の結果（実際に行った処置）を後から書き込む。"""
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE bot_guard_events SET detail = ? WHERE id = ?",
            (str(detail)[:1000], int(event_id)),
        )


async def recent_events(db: Database, *, guild_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """ダッシュボード表示用に、直近の監視イベントを新しい順で返す（読み取りのみ）。"""
    limit = max(1, min(int(limit), 100))
    cursor = await db.conn.execute(
        """
        SELECT id, kind, actor_id, target_id, channel_id, message_id, detail, dry_run, created_at
        FROM bot_guard_events
        WHERE guild_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (int(guild_id), limit),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        {
            "id": int(row["id"]),
            "kind": str(row["kind"]),
            "actor_id": row["actor_id"],
            "target_id": int(row["target_id"]),
            "channel_id": row["channel_id"],
            "message_id": row["message_id"],
            "detail": str(row["detail"] or ""),
            "dry_run": bool(row["dry_run"]),
            "created_at": str(row["created_at"]),
        }
        for row in rows
    ]
