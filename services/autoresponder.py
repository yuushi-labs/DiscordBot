"""キーワード自動応答（Auto-Responder）の設定・ルール・照合。

メッセージに含まれるキーワード（完全一致 / 部分一致 / 前方一致 / 安全な正規表現）に
一致したら、定型文を自動で返信する。ギルドごとに明示的に ON にしたときだけ動く
（既定 OFF）。OFF の間は Cog 側のキャッシュが短時間の読み取り 1 回だけで抜ける。

**安全側の設計**:

- **ReDoS 対策**: 正規表現は既存の NGワードフィルタの静的検査（`services/ngword.py` の
  `validate_regex` / `regex_safety_problem`）を通した安全な構文だけを登録できる。
  照合時にも保存済みのパターンを静的に再確認し、危険なものは使わない。
- **暴走・無限ループ防止**: Bot・Webhook・他 Bot のメッセージは Cog 側で無視する。
  1 メッセージにつき最初に一致した 1 ルールだけ（1 メッセージ 1 回）。クールダウンは
  「同じルール × 同じチャンネル」「同じルール × 同じユーザー」の両方に効く。
- **除外・許可**: 除外ロール・除外チャンネル（スレッドは親チャンネルも照合）は対象外。
  許可ロールを設定すると、そのいずれかを持つメンバーだけが対象になる。
- **メンション**: 返信は Cog 側で `AllowedMentions.none()` を付ける（本文の `@everyone`
  やユーザーメンションで勝手に通知しない）。変数は既存のタグと同じ
  `{user}` `{mention}` `{server}` `{channel}`。
- **NGワードとの競合回避**: NGワードフィルタが有効なギルドでは、NGワードに一致する投稿に
  自動応答しない（Cog 側で判定）。
- **ドライラン**: 全体ドライラン（`guild_settings.dry_run`）が ON の間は返信を送らず、
  詳細監査ログが有効なら記録だけ残す。

この層は `discord` を import しない（Cog と Web ダッシュボードで共有する）。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from services import dashboard, ngword, tuning
from services.database import Database
from services.revision import RevisionConflict

logger = logging.getLogger(__name__)

TRIGGER_EXACT = "exact"
TRIGGER_CONTAINS = "contains"
TRIGGER_STARTSWITH = "startswith"
TRIGGER_REGEX = "regex"
TRIGGER_TYPES: tuple[str, ...] = (TRIGGER_EXACT, TRIGGER_CONTAINS, TRIGGER_STARTSWITH, TRIGGER_REGEX)
TRIGGER_LABELS: dict[str, str] = {
    TRIGGER_EXACT: "完全一致",
    TRIGGER_CONTAINS: "部分一致",
    TRIGGER_STARTSWITH: "前方一致",
    TRIGGER_REGEX: "正規表現",
}
TRIGGER_DESCRIPTIONS: dict[str, str] = {
    TRIGGER_EXACT: "メッセージ全体がトリガーと一致したときだけ返信します。",
    TRIGGER_CONTAINS: "メッセージのどこかにトリガーが含まれていれば返信します。",
    TRIGGER_STARTSWITH: "メッセージの先頭がトリガーと一致したときに返信します。",
    TRIGGER_REGEX: "安全な正規表現（危険な繰り返し等は登録不可）に一致したときに返信します。",
}

# 1 ギルドあたりの上限（DB・照合処理の肥大化を防ぐ）。
MAX_RULES_PER_GUILD = 50
# 1 件の長さの上限。
MAX_TRIGGER_LENGTH = 100
MIN_TRIGGER_LENGTH = 2
MAX_REPLY_LENGTH = 1800
# 変数展開後の返信本文の上限（Discord の 1 メッセージ 2000 文字）。超える分だけを切り詰める。
MAX_RENDERED_REPLY_LENGTH = 2000
_VARIABLE_RE = re.compile(r"\{(user|mention|server|channel)\}")
# クールダウンの既定値と範囲（範囲外はクランプする）。
DEFAULT_COOLDOWN_SECONDS = 10
MIN_COOLDOWN_SECONDS = 0
MAX_COOLDOWN_SECONDS = 3600
# 除外・許可の上限。
MAX_EXCLUDED_ROLES = 20
MAX_EXCLUDED_CHANNELS = 50
MAX_REQUIRED_ROLES = 20
# 判定テストの入力上限。
MAX_TEST_CHARS = 1000

_SETTABLE = {"enabled", "cooldown_seconds", "excluded_role_ids", "excluded_channel_ids", "required_role_ids"}
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(slots=True)
class AutoresponderSettings:
    """ギルドごとの自動応答の設定（未保存なら既定値＝OFF）。"""

    guild_id: int
    enabled: bool = False
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS
    excluded_role_ids: list[int] = field(default_factory=list)
    excluded_channel_ids: list[int] = field(default_factory=list)
    required_role_ids: list[int] = field(default_factory=list)
    revision: int = 0
    updated_at: str = ""
    updated_by: int | None = None

    @property
    def excluded_role_set(self) -> set[int]:
        return set(self.excluded_role_ids)

    @property
    def excluded_channel_set(self) -> set[int]:
        return set(self.excluded_channel_ids)

    @property
    def required_role_set(self) -> set[int]:
        return set(self.required_role_ids)


@dataclass(slots=True)
class AutoresponderRule:
    """自動応答の 1 ルール。"""

    id: int
    guild_id: int
    trigger_type: str
    trigger: str
    match_key: str
    reply: str
    enabled: bool = True
    hits: int = 0
    created_by: int | None = None
    created_at: str = ""
    updated_at: str = ""
    updated_by: int | None = None

    @property
    def type_label(self) -> str:
        return TRIGGER_LABELS.get(self.trigger_type, self.trigger_type)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _strict_bool(value: Any, *, field_name: str = "有効/無効") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name}は on / off で指定してください。")


def clamp_cooldown(value: Any) -> int:
    """クールダウン秒数を 0〜3600 の整数に検証・クランプする。"""
    if isinstance(value, bool):
        raise ValueError("クールダウンは 0〜3600 秒の整数で指定してください。")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("クールダウンは 0〜3600 秒の整数で指定してください。") from exc
    return max(MIN_COOLDOWN_SECONDS, min(MAX_COOLDOWN_SECONDS, number))


def validate_trigger_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text not in TRIGGER_TYPES:
        raise ValueError(
            "トリガー種別は exact（完全一致）/ contains（部分一致）/ startswith（前方一致）/ regex（正規表現）"
            "のいずれかで指定してください。"
        )
    return text


def _has_control_or_invisible(text: str, *, allow_newline: bool = False) -> bool:
    for ch in text:
        if allow_newline and ch in ("\n", "\t"):
            continue
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs"}:
            return True
    return False


def normalize_plain(text: str) -> str:
    """完全一致・部分一致・前方一致の照合用（NFKC・小文字化・空白圧縮）。"""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    normalized = "".join(ch for ch in normalized if unicodedata.category(ch) not in {"Cf", "Cs"})
    normalized = normalized.casefold()
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def validate_trigger(trigger_type: str, raw: Any) -> tuple[str, str]:
    """トリガーを検証して (表示用, 照合用の match_key) を返す。"""
    kind = validate_trigger_type(trigger_type)
    if not isinstance(raw, str):
        raise ValueError("トリガーは文字列で指定してください。")
    text = raw.strip()
    if not text:
        raise ValueError("トリガーを入力してください。")
    if kind == TRIGGER_REGEX:
        # 既存の NGワードの検証（長さ・制御/不可視文字・ReDoS の静的検査）をそのまま使う。
        return ngword.validate_regex(text)
    if _has_control_or_invisible(text):
        raise ValueError("改行・制御文字・不可視文字はトリガーに使えません。")
    if len(text) > MAX_TRIGGER_LENGTH:
        raise ValueError(f"トリガーは {MAX_TRIGGER_LENGTH} 文字以内にしてください。")
    display = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFKC", text)).strip()
    key = normalize_plain(display)
    if not key:
        raise ValueError("トリガーを入力してください。")
    if len(key) > MAX_TRIGGER_LENGTH:
        raise ValueError(f"トリガーは {MAX_TRIGGER_LENGTH} 文字以内にしてください。")
    minimum = 1 if kind == TRIGGER_EXACT else MIN_TRIGGER_LENGTH
    if len(key) < minimum:
        raise ValueError(f"{TRIGGER_LABELS[kind]}のトリガーは {minimum} 文字以上にしてください。")
    return display, key


def clean_reply(raw: Any) -> str:
    """返信本文を検証する（改行は可、制御/不可視文字は不可）。"""
    if not isinstance(raw, str):
        raise ValueError("返信本文は文字列で指定してください。")
    value = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value:
        raise ValueError("返信本文を入力してください。")
    if len(value) > MAX_REPLY_LENGTH:
        raise ValueError(f"返信本文は {MAX_REPLY_LENGTH} 文字以内にしてください。")
    if _has_control_or_invisible(value, allow_newline=True):
        raise ValueError("制御文字・不可視文字は返信本文に使えません。")
    return value


@lru_cache(maxsize=512)
def _compiled_regex(pattern: str) -> re.Pattern[str] | None:
    """保存済みの正規表現をコンパイルする（危険な構造・壊れた値は無視して `None`）。"""
    if ngword.regex_safety_problem(pattern) is not None:
        logger.warning("保存済みの自動応答の正規表現が安全チェックを通らないため使いません")
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        logger.warning("保存済みの自動応答の正規表現をコンパイルできませんでした")
        return None


def _matches_normalized(rule: AutoresponderRule, plain_key: str | None, regex_text: str | None) -> bool:
    """正規化済みの本文で 1 ルールの一致を判定する（本文は 1 メッセージにつき 1 回だけ正規化する）。"""
    if rule.trigger_type == TRIGGER_REGEX:
        if regex_text is None:
            return False
        pattern = _compiled_regex(rule.match_key)
        return pattern is not None and pattern.search(regex_text) is not None
    if not plain_key:
        return False
    if rule.trigger_type == TRIGGER_EXACT:
        return plain_key == rule.match_key
    if rule.trigger_type == TRIGGER_CONTAINS:
        return rule.match_key in plain_key
    if rule.trigger_type == TRIGGER_STARTSWITH:
        return plain_key.startswith(rule.match_key)
    return False


def _scan_text(content: str) -> str:
    """照合に使う本文（NGワードと同じ上限で切り詰める）。"""
    return str(content or "")[: ngword.MAX_SCAN_CHARS]


def matches_rule(rule: AutoresponderRule, content: str) -> bool:
    """1 ルールがメッセージ本文に一致するか判定する（有効/無効は問わない）。"""
    text = _scan_text(content)
    if not text:
        return False
    if rule.trigger_type == TRIGGER_REGEX:
        return _matches_normalized(rule, None, ngword.normalize_text(text).regex_text)
    return _matches_normalized(rule, normalize_plain(text), None)


def find_match(rules: list[AutoresponderRule], content: str) -> AutoresponderRule | None:
    """有効なルールを登録順に調べ、最初に一致した 1 件を返す（1 メッセージ 1 回）。

    本文の正規化は必要な種類（通常 / 正規表現）につきメッセージごとに 1 回だけ行う。
    """
    text = _scan_text(content)
    if not text:
        return None
    plain_key: str | None = None
    regex_text: str | None = None
    for rule in rules:
        if not rule.enabled:
            continue
        if rule.trigger_type == TRIGGER_REGEX:
            if regex_text is None:
                regex_text = ngword.normalize_text(text).regex_text
        elif plain_key is None:
            plain_key = normalize_plain(text)
        if _matches_normalized(rule, plain_key, regex_text):
            return rule
    return None


def render_reply(
    reply: str,
    *,
    user: str,
    mention: str,
    server: str,
    channel: str,
) -> str:
    """タグと同じ変数構文（`{user}` `{mention}` `{server}` `{channel}`）で 1 回だけ本文を展開する。

    展開後の本文は Discord の 1 メッセージ上限（2000 文字）に収める。未知の `{}` はそのまま残す。
    """
    replacements = {
        "user": user,
        "mention": mention,
        "server": server,
        "channel": channel,
    }
    rendered = _VARIABLE_RE.sub(lambda match: str(replacements.get(match.group(1), match.group(0))), reply or "")
    return rendered[:MAX_RENDERED_REPLY_LENGTH]


def channel_excluded(settings: AutoresponderSettings, *, channel_id: int | None, parent_id: int | None = None) -> bool:
    """除外チャンネルか（スレッドは親チャンネルも照合する）。"""
    excluded = settings.excluded_channel_set
    if channel_id is not None and channel_id in excluded:
        return True
    return parent_id is not None and parent_id in excluded


def author_blocked(settings: AutoresponderSettings, role_ids: set[int]) -> bool:
    """除外ロールを持つ・または許可ロールの条件を満たさない場合は `True`。"""
    if role_ids & settings.excluded_role_set:
        return True
    required = settings.required_role_set
    return bool(required and not (role_ids & required))


def _parse_ids(raw: object, *, limit: int) -> list[int]:
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    result: list[int] = []
    for value in values if isinstance(values, list) else []:
        if isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= tuning.MAX_SNOWFLAKE and number not in result:
            result.append(number)
        if len(result) >= limit:
            break
    return result


def _row_to_settings(row: Any) -> AutoresponderSettings:
    return AutoresponderSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        cooldown_seconds=clamp_cooldown(row["cooldown_seconds"]),
        excluded_role_ids=_parse_ids(row["excluded_role_ids"], limit=MAX_EXCLUDED_ROLES),
        excluded_channel_ids=_parse_ids(row["excluded_channel_ids"], limit=MAX_EXCLUDED_CHANNELS),
        required_role_ids=_parse_ids(row["required_role_ids"], limit=MAX_REQUIRED_ROLES),
        revision=int(row["revision"]),
        updated_at=str(row["updated_at"] or ""),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def _row_to_rule(row: Any) -> AutoresponderRule:
    return AutoresponderRule(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        trigger_type=str(row["trigger_type"]),
        trigger=str(row["trigger"]),
        match_key=str(row["match_key"]),
        reply=str(row["reply"]),
        enabled=bool(row["enabled"]),
        hits=int(row["hits"]),
        created_by=int(row["created_by"]) if row["created_by"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def _actor_id(audit: dict[str, object] | None) -> int | None:
    if audit is None:
        return None
    raw = audit.get("actor_id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdecimal():
        return int(raw.strip())
    return None


async def _write_audit(conn: Any, guild_id: int, audit: dict[str, object] | None, default_action: str) -> None:
    if audit is None:
        return
    await dashboard.record_with_conn(
        conn,
        guild_id=guild_id,
        actor=str(audit.get("actor") or "unknown"),
        action=str(audit.get("action") or default_action),
        detail=dashboard.audit_detail(audit),
        actor_id=dashboard.audit_actor_id(audit),
        dev=bool(audit.get("dev")),
    )


def _normalize_id_list(value: Any, *, field_name: str, limit: int) -> list[int]:
    return ngword.normalize_id_list(value, field_name=field_name, limit=limit)


async def get_settings(db: Database, guild_id: int) -> AutoresponderSettings:
    """設定を返す（未保存なら既定値＝OFF・revision 0）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM autoresponder_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return AutoresponderSettings(guild_id=int(guild_id))
    return _row_to_settings(row)


async def has_settings(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM autoresponder_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


def _check_revision(expected: int | None, current: AutoresponderSettings) -> None:
    if expected is None:
        return
    if int(expected) != int(current.revision):
        raise RevisionConflict(
            "他の人が先に自動応答の設定を変更しました。最新の内容を確認して、もう一度保存してください。"
        )


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    audit: dict[str, object] | None = None,
    expected_revision: int | None = None,
    changes: dict[str, tuple[object, object]] | None = None,
    **fields: object,
) -> AutoresponderSettings:
    """自動応答の設定を更新し、revision を +1 する。"""
    unknown = set(fields) - _SETTABLE
    if unknown:
        raise ValueError(f"変更できない設定です: {', '.join(sorted(unknown))}")
    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        _check_revision(expected_revision, current)
        values: dict[str, Any] = {
            "enabled": current.enabled,
            "cooldown_seconds": current.cooldown_seconds,
            "excluded_role_ids": list(current.excluded_role_ids),
            "excluded_channel_ids": list(current.excluded_channel_ids),
            "required_role_ids": list(current.required_role_ids),
        }
        for key, value in fields.items():
            if key == "enabled":
                values[key] = _strict_bool(value)
            elif key == "cooldown_seconds":
                values[key] = clamp_cooldown(value)
            elif key == "excluded_role_ids":
                ids = _normalize_id_list(value, field_name="除外ロール", limit=MAX_EXCLUDED_ROLES)
                if int(guild_id) in ids:
                    raise ValueError("@everyone は除外ロールに指定できません（全員が対象外になります）。")
                values[key] = ids
            elif key == "excluded_channel_ids":
                values[key] = _normalize_id_list(value, field_name="除外チャンネル", limit=MAX_EXCLUDED_CHANNELS)
            elif key == "required_role_ids":
                ids = _normalize_id_list(value, field_name="許可ロール", limit=MAX_REQUIRED_ROLES)
                if int(guild_id) in ids:
                    raise ValueError("@everyone は許可ロールに指定できません（役割を絞れません）。")
                values[key] = ids
        diff: dict[str, tuple[object, object]] = {}
        for key, value in values.items():
            before = getattr(current, key)
            if before != value:
                diff[key] = (before, value)
        if not diff:
            # 何も変わらない保存では revision も監査ログも進めない（他の管理者の編集中フォームを無意味に競合させない）。
            if changes is not None:
                changes.clear()
            return current
        if changes is not None:
            changes.update(diff)
        now = _now()
        actor = _actor_id(audit)
        updated_by = actor if actor is not None else current.updated_by
        revision = current.revision + 1
        await conn.execute(
            """
            INSERT INTO autoresponder_settings
                (guild_id, enabled, cooldown_seconds, excluded_role_ids, excluded_channel_ids,
                 required_role_ids, revision, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                cooldown_seconds = excluded.cooldown_seconds,
                excluded_role_ids = excluded.excluded_role_ids,
                excluded_channel_ids = excluded.excluded_channel_ids,
                required_role_ids = excluded.required_role_ids,
                revision = excluded.revision,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                int(guild_id),
                1 if values["enabled"] else 0,
                int(values["cooldown_seconds"]),
                json.dumps(values["excluded_role_ids"]),
                json.dumps(values["excluded_channel_ids"]),
                json.dumps(values["required_role_ids"]),
                revision,
                now,
                updated_by,
            ),
        )
        # 監査記録の変更内容には、実際に変化した項目だけを入れる（送信されただけの未変更項目は含めない）。
        audit_for_write = audit
        raw_detail = audit.get("detail") if audit is not None else None
        if audit is not None and isinstance(raw_detail, dict):
            detail: dict[str, object] = dict(raw_detail)
            detail["changes"] = {key: after for key, (_, after) in diff.items()}
            audit_for_write = {**audit, "detail": detail}
        await _write_audit(conn, guild_id, audit_for_write, "autoresponder.update")
    return AutoresponderSettings(
        guild_id=int(guild_id),
        enabled=bool(values["enabled"]),
        cooldown_seconds=int(values["cooldown_seconds"]),
        excluded_role_ids=list(values["excluded_role_ids"]),
        excluded_channel_ids=list(values["excluded_channel_ids"]),
        required_role_ids=list(values["required_role_ids"]),
        revision=revision,
        updated_at=now,
        updated_by=updated_by,
    )


async def _bump_revision(conn: Any, guild_id: int, now: str, updated_by: int | None) -> None:
    """ルールの変更に合わせて設定の revision を +1 する（行が無ければ既定値で作る）。"""
    await conn.execute(
        """
        INSERT INTO autoresponder_settings (guild_id, revision, updated_at, updated_by)
        VALUES (?, 1, ?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
            revision = autoresponder_settings.revision + 1,
            updated_at = excluded.updated_at,
            updated_by = excluded.updated_by
        """,
        (int(guild_id), now, updated_by),
    )


async def list_rules(db: Database, guild_id: int, *, limit: int = MAX_RULES_PER_GUILD) -> list[AutoresponderRule]:
    """登録済みのルールを登録順に返す。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM autoresponder_rules WHERE guild_id = ? ORDER BY id ASC LIMIT ?",
            (int(guild_id), max(1, min(int(limit), MAX_RULES_PER_GUILD * 2))),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_rule(row) for row in rows]


async def get_rule(db: Database, guild_id: int, rule_id: int) -> AutoresponderRule | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM autoresponder_rules WHERE guild_id = ? AND id = ?",
            (int(guild_id), int(rule_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_rule(row) if row is not None else None


async def add_rule(
    db: Database,
    guild_id: int,
    *,
    trigger_type: str,
    trigger: str,
    reply: str,
    enabled: bool = True,
    created_by: int | None = None,
    expected_revision: int | None = None,
    audit: dict[str, object] | None = None,
) -> AutoresponderRule:
    """ルールを追加する（検証・本数上限・重複を確認し、設定の revision を +1）。"""
    kind = validate_trigger_type(trigger_type)
    display, key = validate_trigger(kind, trigger)
    body = clean_reply(reply)
    is_enabled = _strict_bool(enabled)
    now = _now()
    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        _check_revision(expected_revision, current)
        cursor = await conn.execute(
            "SELECT COUNT(*) AS n FROM autoresponder_rules WHERE guild_id = ?", (int(guild_id),)
        )
        count_row = await cursor.fetchone()
        await cursor.close()
        if count_row is not None and int(count_row["n"]) >= MAX_RULES_PER_GUILD:
            raise ValueError(
                f"自動応答のルールはサーバーごとに {MAX_RULES_PER_GUILD} 件までです。不要なルールを削除してから追加してください。"
            )
        cursor = await conn.execute(
            "SELECT 1 FROM autoresponder_rules WHERE guild_id = ? AND trigger_type = ? AND match_key = ?",
            (int(guild_id), kind, key),
        )
        duplicate = await cursor.fetchone()
        await cursor.close()
        if duplicate is not None:
            raise ValueError("同じトリガー（種別と内容が同じもの）がすでに登録されています。")
        cursor = await conn.execute(
            """
            INSERT INTO autoresponder_rules
                (guild_id, trigger_type, trigger, match_key, reply, enabled, hits, created_by,
                 created_at, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
            """,
            (int(guild_id), kind, display, key, body, 1 if is_enabled else 0, created_by, now, now, created_by),
        )
        rule_id = int(cursor.lastrowid or 0)
        await _bump_revision(conn, guild_id, now, created_by)
        await _write_audit(conn, guild_id, audit, "autoresponder.rule_add")
    return AutoresponderRule(
        id=rule_id,
        guild_id=int(guild_id),
        trigger_type=kind,
        trigger=display,
        match_key=key,
        reply=body,
        enabled=is_enabled,
        hits=0,
        created_by=created_by,
        created_at=now,
        updated_at=now,
        updated_by=created_by,
    )


async def update_rule(
    db: Database,
    guild_id: int,
    rule_id: int,
    *,
    trigger_type: str | None = None,
    trigger: str | None = None,
    reply: str | None = None,
    enabled: bool | None = None,
    updated_by: int | None = None,
    expected_revision: int | None = None,
    audit: dict[str, object] | None = None,
) -> AutoresponderRule | None:
    """ルールを変更する（見つからなければ `None`。変更があれば設定の revision を +1）。"""
    now = _now()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM autoresponder_rules WHERE guild_id = ? AND id = ?",
            (int(guild_id), int(rule_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        existing = _row_to_rule(row)
        current = await get_settings(db, guild_id)
        _check_revision(expected_revision, current)
        new_type = validate_trigger_type(trigger_type) if trigger_type is not None else existing.trigger_type
        if trigger is not None or new_type != existing.trigger_type:
            display, key = validate_trigger(new_type, trigger if trigger is not None else existing.trigger)
        else:
            display, key = existing.trigger, existing.match_key
        new_reply = clean_reply(reply) if reply is not None else existing.reply
        new_enabled = _strict_bool(enabled) if enabled is not None else existing.enabled
        unchanged = (
            new_type == existing.trigger_type
            and display == existing.trigger
            and key == existing.match_key
            and new_reply == existing.reply
            and new_enabled == existing.enabled
        )
        if unchanged:
            # 内容が同じ保存では revision も監査ログも進めない。
            return existing
        if new_type != existing.trigger_type or key != existing.match_key:
            cursor = await conn.execute(
                "SELECT 1 FROM autoresponder_rules WHERE guild_id = ? AND trigger_type = ? AND match_key = ? AND id != ?",
                (int(guild_id), new_type, key, existing.id),
            )
            duplicate = await cursor.fetchone()
            await cursor.close()
            if duplicate is not None:
                raise ValueError("同じトリガー（種別と内容が同じもの）がすでに登録されています。")
        await conn.execute(
            """
            UPDATE autoresponder_rules
            SET trigger_type = ?, trigger = ?, match_key = ?, reply = ?, enabled = ?, updated_at = ?, updated_by = ?
            WHERE guild_id = ? AND id = ?
            """,
            (new_type, display, key, new_reply, 1 if new_enabled else 0, now, updated_by, int(guild_id), existing.id),
        )
        await _bump_revision(conn, guild_id, now, updated_by)
        await _write_audit(conn, guild_id, audit, "autoresponder.rule_update")
    return AutoresponderRule(
        id=existing.id,
        guild_id=existing.guild_id,
        trigger_type=new_type,
        trigger=display,
        match_key=key,
        reply=new_reply,
        enabled=new_enabled,
        hits=existing.hits,
        created_by=existing.created_by,
        created_at=existing.created_at,
        updated_at=now,
        updated_by=updated_by,
    )


async def remove_rule(
    db: Database,
    guild_id: int,
    rule_id: int,
    *,
    updated_by: int | None = None,
    expected_revision: int | None = None,
    audit: dict[str, object] | None = None,
) -> AutoresponderRule | None:
    """ID を指定して 1 件削除する（別ギルドのルールは削除できない）。"""
    now = _now()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM autoresponder_rules WHERE guild_id = ? AND id = ?",
            (int(guild_id), int(rule_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        existing = _row_to_rule(row)
        current = await get_settings(db, guild_id)
        _check_revision(expected_revision, current)
        await conn.execute(
            "DELETE FROM autoresponder_rules WHERE guild_id = ? AND id = ?", (int(guild_id), existing.id)
        )
        await _bump_revision(conn, guild_id, now, updated_by)
        await _write_audit(conn, guild_id, audit, "autoresponder.rule_remove")
    return existing


async def increment_hits(db: Database, guild_id: int, rule_id: int) -> None:
    """実際に返信した回数を +1 する。"""
    await db.write(
        "UPDATE autoresponder_rules SET hits = hits + 1 WHERE guild_id = ? AND id = ?",
        (int(guild_id), int(rule_id)),
    )


def preview(
    settings: AutoresponderSettings,
    rules: list[AutoresponderRule],
    content: str,
    *,
    channel_id: int | None = None,
    parent_id: int | None = None,
) -> dict[str, Any]:
    """判定テスト用: 現在の設定で一致するか調べる（実行者やドライランの状態は呼び出し側で表示する）。

    有効なルールが一致しなかった場合は、無効（OFF）のルールで最初に一致するものも
    `disabled_rule` として返す（「無効になっているルールがある」ことを画面に出せるようにする）。
    """
    rule = find_match(rules, content)
    text = _scan_text(content)
    disabled_rule = None
    if rule is None:
        for candidate in rules:
            if candidate.enabled:
                continue
            if matches_rule(candidate, text):
                disabled_rule = candidate
                break
    return {
        "matched": rule is not None,
        "rule": rule,
        "disabled_rule": disabled_rule,
        "channel_excluded": channel_excluded(settings, channel_id=channel_id, parent_id=parent_id),
        "normalized": normalize_plain(text),
        "regex_normalized": ngword.normalize_text(text).regex_text,
    }
