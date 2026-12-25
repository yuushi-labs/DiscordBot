"""Web ダッシュボードからの設定変更を監査ログとして残す。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from services.database import Database
from services.search import like_pattern

# 監査ログの action（内部キー）を画面用の日本語ラベルにする。
# Discord 側の日本語表示と用語を揃え、`settings.update` などの内部キーを利用者に見せない。
ACTION_LABELS: dict[str, str] = {
    "settings.update": "管理設定の保存",
    "welcome.update": "ウェルカム設定の保存",
    "rolepanel.update": "ロールパネルの保存",
    "rolepanel.delete": "ロールパネルの削除",
    "detection.release": "誤検知として解除",
    "warn_rule.create": "警告ルールの追加",
    "warn_rule.update": "警告ルールの変更",
    "warn_rule.toggle": "警告ルールの ON/OFF",
    "warn_rule.delete": "警告ルールの削除",
    "auth.login": "ログイン",
    "auth.logout": "ログアウト",
    "auth.dev_login": "開発用ログイン",
    "logging.update": "詳細監査ログの設定",
    "levels.update": "レベル設定の保存",
    "levels.reward_add": "レベル報酬の追加",
    "levels.reward_remove": "レベル報酬の削除",
    "starboard.update": "スターボードの設定",
    "starboard.allow": "スターボードの許可",
    "starboard.disallow": "スターボードの禁止",
    "sticky.update": "スティッキーの設定",
    "sticky.delete": "スティッキーの削除",
    "sticky.admin": "スティッキーの管理操作",
    "stickyroles.update": "スティッキーロールの設定",
    "counters.update": "統計カウンターの設定",
    "counters.add": "統計カウンターの追加",
    "counters.edit": "統計カウンターの変更",
    "counters.toggle": "統計カウンターの ON/OFF",
    "counters.remove": "統計カウンターの削除",
    "invites.update": "招待トラッカーの設定",
    "invites.reset": "招待履歴のリセット",
    "filter.update": "NGワードフィルタの設定",
    "filter.words_add": "NGワードの追加",
    "filter.regex_add": "NGワード正規表現の追加",
    "filter.entry_remove": "NGワードの削除",
    "filter.automod_toggle": "Discord AutoMod 自動同期の設定",
    "filter.automod_sync": "Discord AutoMod 同期",
    "filter.automod_remove": "Discord AutoMod 管理ルールの削除",
    "autoresponder.update": "自動応答の設定",
    "autoresponder.rule_add": "自動応答ルールの追加",
    "autoresponder.rule_update": "自動応答ルールの変更",
    "autoresponder.rule_remove": "自動応答ルールの削除",
    "backup.create": "バックアップの作成",
    "backup.config": "バックアップの設定",
    "verify.update": "認証の設定",
    "verify.publish": "認証パネルの投稿",
    "verify.delete": "認証パネルの削除",
    "verify.bulk_approve": "認証待ちの一括承認",
    "verify.bulk_reject": "認証待ちの一括却下",
    "tempvoice.update": "Temp Voice の設定",
    "tag.update": "タグの保存",
    "tag.delete": "タグの削除",
    "giveaway.create": "抽選の作成",
    "giveaway.edit": "抽選の変更",
    "giveaway.end": "抽選の終了",
    "giveaway.reroll": "抽選の再抽選",
    "announce.create": "定期アナウンスの作成",
    "announce.update": "定期アナウンスの変更",
    "announce.delete": "定期アナウンスの削除",
    "announce.toggle": "定期アナウンスの ON/OFF",
    "announce.test": "定期アナウンスのテスト送信",
    "radar.update": "防衛レーダーの設定",
    "radar.release": "防衛レーダーの解除",
    "radar.action.failed": "防衛レーダーの処置失敗",
    "antiraid.panic": "緊急ロックダウンの開始",
    "antiraid.unpanic": "緊急ロックダウンの解除",
    "antiraid.incident_settings": "パニック時の追加アクション設定",
    "antiraid.incident_clear": "招待停止・DM 制限の解除",
    "radar.settings.update": "防衛レーダーの設定",
    "radar.settings.enabled": "防衛レーダーの ON/OFF",
    "radar.settings.preset": "防衛レーダーのプリセット",
    "radar.settings.shadow_mode": "防衛レーダーのシャドウモード",
    "radar.settings.log_channel": "防衛レーダーのログ送信先",
    "radar.settings.exempt_roles": "防衛レーダーの除外ロール",
    "radar.settings.band": "防衛レーダーのしきい値",
    "ticket.update": "チケットの設定",
    "ticket.log_channel": "チケットのログ送信先",
    "ticket.form": "チケット事前フォームの設定",
    "ticket.web_reply": "チケットへの Web 返信",
    "ticket.web_reply_settings": "チケット Web 返信の設定",
    "ticket.autoclose": "チケット自動クローズの設定",
    "ticket.autoclose.warned": "チケット自動クローズの事前通知",
    "ticket.autoclose.closed": "チケットの自動クローズ",
    "ticket.autoclose.skipped": "チケット自動クローズのスキップ",
    "suggestions.settings": "ご意見箱の設定",
    "suggestions.status": "ご意見のステータス変更",
    "approve": "承認",
    "dismiss": "却下",
    "log_only": "記録のみ",
    "kick": "キック",
    "ban": "BAN",
}


def action_label(action: str) -> str:
    """監査ログの action を日本語ラベルにする（未知のキーはそのまま返す）。"""
    return ACTION_LABELS.get(str(action), str(action))


@dataclass(slots=True)
class AuditLog:
    id: int
    guild_id: int | None
    actor: str
    action: str
    detail: dict[str, Any]
    created_at: str
    actor_id: str | None = None
    dev: bool = False


def _json_safe(value: Any) -> Any:
    """`json.dumps` できる形にする（できない値は文字列にする）。

    監査ログは設定の保存に同伴するだけなので、直せない値を理由に保存そのものを
    ロールバックさせない（`record_with_conn` の中の `json.dumps` で `TypeError` にしない）。
    """
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_json_safe(item) for item in value]
    return str(value)


def audit_detail(audit: Mapping[str, object] | None) -> dict[str, Any]:
    """呼び出し側が渡す監査ペイロードから `detail` を取り出す（辞書以外は空にする）。

    Web / Cog からは `dict[str, object]` で渡ってくるため、`record_with_conn` の
    `detail: dict[str, Any]` にそのまま渡すと型が合わない。変換をここに 1 か所だけ置く。
    """
    detail = (audit or {}).get("detail")
    if isinstance(detail, Mapping):
        return {str(key): _json_safe(value) for key, value in detail.items()}
    return {}


def audit_actor_id(audit: Mapping[str, object] | None) -> str | None:
    """監査ペイロードから `actor_id` を取り出す（数値なども文字列にする）。

    `bool` は ID ではないので `"True"` のような文字列を作らず `None` にする
    （`audit_guild_id` が `bool` を ID として扱わないのと揃える）。
    """
    value = (audit or {}).get("actor_id")
    if value is None or isinstance(value, bool):
        return None
    return str(value)


def audit_guild_id(audit: Mapping[str, object] | None, default: int | None = None) -> int | None:
    """監査ペイロードから `guild_id` を取り出す（無い・数値でないときは `default`）。"""
    value = (audit or {}).get("guild_id")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        # `int()` は `"1_0"` を 10 と読むため、十進数字だけを受け付ける
        # （`services/verify.clean_role_id` / `guild_settings._coerce_id` と同じ扱い）。
        text = value.strip()
        if not text.isdecimal():
            return default
        try:
            return int(text)
        except ValueError:  # 4300 桁を超える数字など
            return default
    return default


def _row(row) -> AuditLog:
    data = dict(row)
    try:
        detail = json.loads(row["detail"] or "{}")
    except (TypeError, ValueError):
        detail = {}
    return AuditLog(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]) if row["guild_id"] is not None else None,
        actor=str(row["actor"]),
        action=str(row["action"]),
        detail=detail if isinstance(detail, dict) else {},
        created_at=str(row["created_at"]),
        actor_id=data.get("actor_id"),
        dev=bool(data.get("dev", 0)),
    )


async def record_with_conn(
    conn: aiosqlite.Connection,
    *,
    guild_id: int | None,
    actor: str,
    action: str,
    detail: dict[str, Any] | None = None,
    actor_id: str | None = None,
    dev: bool = False,
) -> None:
    """既存のトランザクション内で監査ログを 1 件追加する（設定変更と同じ確定にする）。"""
    await conn.execute(
        "INSERT INTO dashboard_audit_logs (guild_id, actor, action, detail, created_at, actor_id, dev)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            int(guild_id) if guild_id is not None else None,
            (actor or "unknown")[:200],
            (action or "unknown")[:100],
            json.dumps(detail or {}, ensure_ascii=False),
            datetime.now(UTC).isoformat(),
            (str(actor_id)[:64] if actor_id is not None else None),
            int(bool(dev)),
        ),
    )


async def record(
    db: Database,
    *,
    guild_id: int | None,
    actor: str,
    action: str,
    detail: dict[str, Any] | None = None,
    actor_id: str | None = None,
    dev: bool = False,
) -> int:
    """監査ログを 1 件追加する。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "INSERT INTO dashboard_audit_logs (guild_id, actor, action, detail, created_at, actor_id, dev)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(guild_id) if guild_id is not None else None,
                (actor or "unknown")[:200],
                (action or "unknown")[:100],
                json.dumps(detail or {}, ensure_ascii=False),
                datetime.now(UTC).isoformat(),
                (str(actor_id)[:64] if actor_id is not None else None),
                int(bool(dev)),
            ),
        )
    return int(cursor.lastrowid or 0)


def _where(guild_id: int | None, query: str | None, since: str | None) -> tuple[str, list]:
    """監査ログの絞り込み条件を組み立てる。"""
    sql = "SELECT * FROM dashboard_audit_logs"
    params: list = []
    if guild_id is None:
        sql += " WHERE 1 = 1"
    else:
        sql += " WHERE guild_id = ?"
        params.append(int(guild_id))
    if since:
        sql += " AND created_at >= ?"
        params.append(since)
    text = (query or "").strip()
    if text:
        like = like_pattern(text)
        clauses = ["actor LIKE ? ESCAPE '\\'", "action LIKE ? ESCAPE '\\'", "detail LIKE ? ESCAPE '\\'"]
        params.extend([like, like, like])
        # 画面には日本語ラベルを出しているため、ラベルでも検索できるようにする。
        label_actions = [key for key, label in ACTION_LABELS.items() if text in label]
        if label_actions:
            clauses.append(f"action IN ({', '.join('?' for _ in label_actions)})")
            params.extend(label_actions)
        sql += " AND (" + " OR ".join(clauses) + ")"
    return sql, params


async def list_logs(
    db: Database,
    guild_id: int | None = None,
    *,
    limit: int = 50,
    query: str | None = None,
    since: str | None = None,
    offset: int = 0,
) -> list[AuditLog]:
    """新しい順に監査ログを返す（`guild_id` 省略で全ギルド）。

    `query` を渡すと操作した人・操作・内容で、`since`（ISO 8601）で期間を絞り込む。
    """
    where, params = _where(guild_id, query, since)
    sql = where + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
    cursor = await db.conn.execute(sql, tuple(params))
    rows = await cursor.fetchall()
    await cursor.close()
    return [_row(row) for row in rows]


async def count_logs(
    db: Database, guild_id: int | None = None, *, query: str | None = None, since: str | None = None
) -> int:
    """絞り込み条件に合う監査ログの総件数を返す。"""
    where, params = _where(guild_id, query, since)
    sql = where.replace("SELECT * FROM dashboard_audit_logs", "SELECT COUNT(*) FROM dashboard_audit_logs", 1)
    cursor = await db.conn.execute(sql, tuple(params))
    row = await cursor.fetchone()
    await cursor.close()
    return int(row[0]) if row else 0
