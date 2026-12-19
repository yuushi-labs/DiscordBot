"""ウェルカムメッセージ（入室・退室）と自動ロールの設定を扱う。

メッセージ本文の組み立ては純粋関数、保存は SQLite。Discord への送信は `cogs/welcome.py`。
"""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from services import dashboard, role_conflicts, role_validation, tuning
from services.database import Database
from services.revision import RevisionConflict, current_revision, normalize_revision

DEFAULT_JOIN_MESSAGE = "**{user}** さん、{server} へようこそ！現在のメンバー数は {count} 人です。"
DEFAULT_LEAVE_MESSAGE = "**{user}** さんが退出しました。"
DEFAULT_EMBED_TITLE = "{server} へようこそ！"
DEFAULT_EMBED_COLOR = 0x57F287
PLACEHOLDERS: tuple[str, ...] = ("{user}", "{mention}", "{server}", "{count}")
MAX_MESSAGE = 1000
MAX_TITLE = 256
MAX_AUTO_ROLES = 10


@dataclass(slots=True)
class WelcomeSettings:
    guild_id: int
    channel_id: int | None = None
    join_message: str = DEFAULT_JOIN_MESSAGE
    leave_message: str = DEFAULT_LEAVE_MESSAGE
    auto_role_ids: list[int] = field(default_factory=list)
    enabled: bool = False
    embed_title: str = DEFAULT_EMBED_TITLE
    embed_color: int = DEFAULT_EMBED_COLOR
    updated_at: str | None = None


_SETTABLE = {
    "channel_id",
    "join_message",
    "leave_message",
    "auto_role_ids",
    "enabled",
    "embed_title",
    "embed_color",
}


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


def _row(row) -> WelcomeSettings:
    return WelcomeSettings(
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]) if row["channel_id"] is not None else None,
        join_message=str(row["join_message"]),
        leave_message=str(row["leave_message"]),
        auto_role_ids=_parse_ids(row["auto_role_ids"]),
        enabled=bool(row["enabled"]),
        embed_title=str(row["embed_title"] or DEFAULT_EMBED_TITLE),
        embed_color=int(row["embed_color"]) if row["embed_color"] is not None else DEFAULT_EMBED_COLOR,
        updated_at=row["updated_at"],
    )


def validate_message(text: str, *, field_name: str = "メッセージ") -> str:
    if not isinstance(text, str):
        raise ValueError(f"{field_name}は文字列で指定してください。")
    value = text.strip()
    if not value:
        raise ValueError(f"{field_name}を入力してください。")
    if len(value) > MAX_MESSAGE:
        raise ValueError(f"{field_name}は {MAX_MESSAGE} 文字以内にしてください。")
    return value


def strict_bool(value: object, *, field_name: str = "設定") -> bool:
    """真偽値を厳密に解釈する（文字列 "false" を truthy と誤解しない）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name} は true / false で指定してください。")


def strict_optional_id(value: object, *, field_name: str = "ID") -> int | None:
    """ID を厳密に検証する（負数・非数値・巨大値を拒否）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{field_name} は数値の ID で指定してください。")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} は数値の ID で指定してください。") from exc
    if not 1 <= number <= 2**63 - 1:
        raise ValueError(f"{field_name} の ID が範囲外です。")
    return number


def clean_embed_title(title: str) -> str:
    value = (title or "").strip()
    if not value:
        raise ValueError("Embed のタイトルを入力してください（空にはできません）。")
    if len(value) > MAX_TITLE:
        raise ValueError(f"タイトルは {MAX_TITLE} 文字以内にしてください。")
    return value


def parse_color(text: str | int | None) -> int | None:
    """`#57F287` / `57F287` / `0x57F287` / 整数を色の整数へ変換する（空なら既定色）。"""
    if text is None or (isinstance(text, str) and not text.strip()):
        return DEFAULT_EMBED_COLOR
    if isinstance(text, int):
        value = text
    else:
        raw = str(text).strip().lower()
        if raw.startswith("0x"):
            raw = raw[2:]
        raw = raw.lstrip("#")
        if len(raw) != 6 or any(char not in "0123456789abcdef" for char in raw):
            raise ValueError("色は `#57F287` のような 16 進数 6 桁で指定してください。")
        value = int(raw, 16)
    if not 0 <= value <= 0xFFFFFF:
        raise ValueError("色は 0〜16777215 の範囲で指定してください。")
    return value


def normalize_auto_roles(role_ids: list[int]) -> list[int]:
    if not isinstance(role_ids, (list, tuple)):
        raise ValueError("自動付与ロールの指定は配列で送ってください。")
    unique: list[int] = []
    for role_id in role_ids:
        if isinstance(role_id, bool) or not isinstance(role_id, (int, str)):
            raise ValueError("自動付与ロールの ID は数値で指定してください。")
        try:
            value = int(role_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("自動付与ロールの ID は数値で指定してください。") from exc
        if not 1 <= value <= tuning.MAX_SNOWFLAKE:
            raise ValueError("自動付与ロールの ID が範囲外です。")
        if value not in unique:
            unique.append(value)
    if len(unique) > MAX_AUTO_ROLES:
        raise ValueError(f"自動付与ロールは {MAX_AUTO_ROLES} 個までです。")
    return unique


_PLACEHOLDER_RE = re.compile(r"\{(user|mention|server|count)\}")


def render(template: str, *, user: str, mention: str, server: str, count: int) -> str:
    """プレースホルダーを置換する（未知の `{}` はそのまま残す）。

    `str.format` を使わないのは、ユーザー名などに含まれる `{}` で例外にならないようにするため。
    逐次 `replace` ではなく 1 回だけ置換する（ユーザー名やサーバー名に `{server}` のような
    文字列が含まれても二重に展開されないようにする。`services/tags.py` と同じ方式）。
    """
    text = template or ""
    replacements = {
        "user": user,
        "mention": mention,
        "server": server,
        "count": str(count),
    }
    rendered = _PLACEHOLDER_RE.sub(lambda match: str(replacements.get(match.group(1), match.group(0))), text)
    return rendered[:MAX_MESSAGE]


async def toggle_enabled(
    db: Database,
    guild_id: int,
    *,
    allow_role_resume: bool = True,
    approved_auto_role_ids: list[int] | None = None,
) -> tuple[WelcomeSettings, bool]:
    """ウェルカム通知の ON/OFF を、保存時点の値を 1 回だけ反転して保存する。

    Cog 側で読んでから反転すると、同時操作で片方の変更が失われるため、
    読み取りと保存を 1 つのトランザクションで行う。
    戻り値は（保存した設定, 変更前の ON/OFF）。保存後の設定はトランザクション内で
    読み取った行から組み立てる（commit 後に読み直すと、別の操作が挟まった後の値を
    「自分の変更」として応答・監査記録に使ってしまうため）。

    `allow_role_resume=False` のときは、**書き込みトランザクション内の最新状態**で
    OFF→ON になる場合に自動付与ロールが残っていれば `ValueError` にする（呼び出し側が
    OFF を読んでから反転するまでの間に別の操作で OFF になっても、ロール付与を再開できない）。
    `approved_auto_role_ids` を渡すと、その範囲のロールだけを確認済みとして扱う
    （確認後に別の操作でロールが追加・差し替えられていたら `ValueError`）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM welcome_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
        current = _row(row) if row is not None else WelcomeSettings(guild_id=int(guild_id))
        if not current.enabled and current.auto_role_ids:
            # 呼び出し側が「このロールなら再開してよい」と確認した範囲だけを信じる。
            # 確認した後に別の操作でロールが追加・差し替えられていたら、再開しない。
            approved = allow_role_resume and (
                approved_auto_role_ids is None or set(current.auto_role_ids) <= set(approved_auto_role_ids)
            )
            if not approved:
                raise ValueError(
                    "自動付与ロールが設定されています。有効にするには「ロールの管理」権限と、"
                    "対象ロールより上のロールが必要です。"
                )
        now = _now()
        await conn.execute(
            """
            INSERT INTO welcome_settings
                (guild_id, channel_id, join_message, leave_message, auto_role_ids, enabled,
                 embed_title, embed_color, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (
                int(guild_id),
                current.channel_id,
                current.join_message,
                current.leave_message,
                json.dumps(list(current.auto_role_ids)),
                0 if current.enabled else 1,
                current.embed_title,
                current.embed_color,
                now,
            ),
        )
    updated = dataclasses.replace(current, enabled=not current.enabled, updated_at=now)
    return updated, current.enabled


async def get_settings(db: Database, guild_id: int) -> WelcomeSettings:
    """設定を返す（未保存なら既定値）。自動付与の判断に使うため `db.read()` で読む。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM welcome_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return WelcomeSettings(guild_id=int(guild_id))
    return _row(row)


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    audit: dict[str, object] | None = None,
    expect_auto_role_ids: list[int] | None = None,
    expect_enabled: bool | None = None,
    expected_revision: str | None = None,
    changes: dict[str, tuple[object, object]] | None = None,
    **fields: object,
) -> WelcomeSettings:
    """ウェルカム設定を更新する。

    `changes` を渡すと、**書き込みトランザクション内で**実際に変わった項目
    （`{キー: (変更前, 変更後)}`）を埋める（画面が保存前に読んだ値と比べるのではなく、
    正規化・同時更新後の確定した差分を監査記録に使うため）。
    `expect_auto_role_ids` / `expect_enabled` を渡すと、書き込みトランザクションの中で
    読み直した自動付与ロール・有効状態がその値と一致するときだけ保存する
    （**このリクエストの認可に使った状態**から変わっていたら `ValueError`）。
    認可はリクエストの先頭で読んだ状態で判断しているため、認可から書き込みまでの間に
    別の管理者がロールを足したり自動付与を止めたりした場合に、権限のない保存が
    それを上書きしてしまう経路を塞ぐ（ページを開いてから保存するまでの変化ではなく、
    同じリクエスト内の読み直しとの比較であることに注意）。
    """
    unknown = set(fields) - _SETTABLE
    if unknown:
        raise ValueError(f"変更できない設定です: {', '.join(sorted(unknown))}")
    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        # 事前チェックではなく、書き込みトランザクション内の最新世代で競合を判定する。
        if expected_revision is not None and normalize_revision(expected_revision) != current_revision(
            current.updated_at
        ):
            raise RevisionConflict(
                "他の人が先にウェルカム設定を保存しました。最新の内容を確認して、もう一度保存してください。"
            )
        if expect_auto_role_ids is not None and not role_validation.ids_equal(
            current.auto_role_ids, list(expect_auto_role_ids)
        ):
            # 並び順の違いは同じ設定として扱う（追加・削除だけを「変わった」とみなす）。
            raise ValueError("自動付与ロールがほかの操作で変わりました。画面を読み直して、もう一度保存してください。")
        if expect_enabled is not None and "enabled" in fields and bool(current.enabled) != bool(expect_enabled):
            raise ValueError(
                "ウェルカムの有効・無効がほかの操作で変わりました。画面を読み直して、もう一度保存してください。"
            )
        values = {
            "channel_id": current.channel_id,
            "join_message": current.join_message,
            "leave_message": current.leave_message,
            "auto_role_ids": list(current.auto_role_ids),
            "enabled": current.enabled,
            "embed_title": current.embed_title,
            "embed_color": current.embed_color,
        }
        for key, value in fields.items():
            if key in {"join_message", "leave_message"}:
                label = "入室メッセージ" if key == "join_message" else "退室メッセージ"
                values[key] = validate_message(value, field_name=label)  # type: ignore[arg-type]
            elif key == "auto_role_ids":
                role_ids = normalize_auto_roles(value)  # type: ignore[arg-type]
                values[key] = role_ids
                # 管理者/Mod・除外・隔離ロールを参加者全員に配らない（誰でも特権を取れる経路を塞ぐ）。
                if role_ids and (
                    problem := await role_conflicts.conflict_problem(db, guild_id, "auto_role_ids", role_ids)
                ):
                    raise ValueError(problem)
            elif key == "channel_id":
                values[key] = strict_optional_id(value, field_name="通知チャンネル")
            elif key == "enabled":
                values[key] = strict_bool(value, field_name="有効/無効")
            elif key == "embed_title":
                if not isinstance(value, str):
                    raise ValueError("Embed のタイトルは文字列で指定してください。")
                values[key] = clean_embed_title(value)
            elif key == "embed_color":
                values[key] = parse_color(value)  # type: ignore[arg-type]
        if changes is not None:
            for key, value in values.items():
                before = getattr(current, key)
                if before != value:
                    changes[key] = (before, value)
        now = _now()
        await conn.execute(
            """
            INSERT INTO welcome_settings
                (guild_id, channel_id, join_message, leave_message, auto_role_ids, enabled,
                 embed_title, embed_color, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                channel_id = excluded.channel_id,
                join_message = excluded.join_message,
                leave_message = excluded.leave_message,
                auto_role_ids = excluded.auto_role_ids,
                enabled = excluded.enabled,
                embed_title = excluded.embed_title,
                embed_color = excluded.embed_color,
                updated_at = excluded.updated_at
            """,
            (
                int(guild_id),
                values["channel_id"],
                values["join_message"],
                values["leave_message"],
                json.dumps(values["auto_role_ids"]),
                1 if values["enabled"] else 0,
                values["embed_title"],
                values["embed_color"],
                now,
            ),
        )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "welcome.update"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return await get_settings(db, guild_id)
