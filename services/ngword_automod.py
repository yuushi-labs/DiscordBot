"""NGワードを Discord 純正 AutoMod（KEYWORD ルール）へ同期するためのサービス。

`services/ngword.py` に登録された単語・フレーズのうち、Discord AutoMod の KEYWORD
ルールに安全に載せられるもの（リテラル/プレーン語句のみ）だけを 1 つの専用ルールへ
同期する。この層は `discord` を import しない（Cog と Web ダッシュボードで共有する）。

**安全側の原則**:
- **Bot が作成した専用ルールだけを扱う**: ルール名に管理タグ（`AUTOMOD_RULE_NAME`）を付け、
  作成したルールの ID を `ngword_automod.rule_id` に保存する。編集・削除の対象は
  「保存した ID のルール」かつ「名前が管理タグと一致し、作成者が Bot 自身」ものだけ。
  管理者が手動で作成した既存の AutoMod ルールには一切触れない（読むだけ）。
- **上限を厳守する**: KEYWORD ルールは 1 ギルド 6 個まで、キーワードは 1 ルールあたり
  1000 語まで（Discord の AutoMod FAQ: 「The number of terms you can enter in each
  Custom Keyword Rule is capped at 1,000」）・1 語 60 文字まで。収まらない分は切り詰めず、
  スキップ理由と件数を数えて返す。除外ロール 20 件・除外チャンネル 50 件の上限を
  超える場合は同期しない（`build_exempt_plan` の `dropped_*` を Cog 側で確認して失敗にする）。
- **正規表現は同期しない**: `services/ngword.py` の正規表現は Python の `re` 構文で、
  Discord の Rust 風正規表現とは意味が異なるため、同期の対象外として件数だけ数える。
- **失敗しても本体は壊さない**: 同期の成否は `ngword_automod` の状態だけに記録し、
  NGワードの登録・設定（`ngword_entries` / `ngword_settings`）は変更しない。

**キーワードの一致方法（重要）**:
Discord の KEYWORD は、ワイルドカード（`*`）が無い語だと「前後が空白で囲まれた単語・
フレーズ」にしか一致しない。Moriq の判定は日本語を部分一致で見るため、日本語や記号を
含む語は前後に `*` を付けて「どこかに含まれる」一致（部分一致）にする。
ASCII 英数字と半角スペースだけの語は、Moriq と同じく英単語の一部に一致させない
よう、ワイルドカードを付けず単語単位の一致にする。`*` や `\\` を含む語は意味が
変わる（別の語句になる）ため同期せずスキップする。

日本語を含む登録語は、Moriq 側の照合キー（`match_key`: NFKC・カナ統一・長音除去・
記号/空白除去をしたコンパクト形）をキーワードにする。例えば `ば・か` / `ばーか` /
`バカ` はすべて `*ばか*` として同期され、ばらけた変種も代表的な形で捕捉できる。
ただし Discord AutoMod 自身は崩し書きを正規化しないため、全角・スペース挟み・
長音などの変種はあくまで Moriq 側の判定が捕捉する（`NORMALIZATION_NOTE` として
同期結果に明記する）。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from services import dashboard
from services.database import Database
from services.ngword import KIND_REGEX, KIND_WORD, NgwordEntry
from services.revision import RevisionConflict, current_revision, normalize_revision

logger = logging.getLogger(__name__)

# Bot が作成した Manage 対象のルールに付ける管理タグ（ルール名）。既存の手動ルールと
# 区別するために必ずこの名前で作り、この名前以外のルールは編集・削除しない。
AUTOMOD_RULE_NAME = "Moriq NGワード（自動同期）"
RULE_NAME_MAX_LENGTH = 100
AUDIT_REASON = "Moriq: NGワードの AutoMod 同期"

# Discord AutoMod の上限（2026-12 時点の公式ドキュメントに合わせる）。
TRIGGER_KEYWORD = 1
EVENT_MESSAGE_SEND = 1
MAX_KEYWORD_RULES = 6
MAX_KEYWORDS_TOTAL = 1000
MAX_KEYWORD_LENGTH = 60
MAX_EXEMPT_ROLES = 20
MAX_EXEMPT_CHANNELS = 50
MAX_BLOCK_MESSAGE_LENGTH = 150
BLOCK_MESSAGE = "NGワードが含まれているため、このメッセージは送信できません。"

# スキップ理由（件数と例を集計して画面・コマンドに出す）。
SKIP_REGEX = "regex"
SKIP_TOO_LONG = "too_long"
SKIP_UNSUPPORTED = "unsupported"
SKIP_LIMIT = "limit"
SKIP_DUPLICATE = "duplicate"
# Discord AutoMod は崩し書きを正規化しないことの明記（同期結果の補足に出す）。
NORMALIZATION_NOTE = (
    "Discord AutoMod は崩し書き（全角・スペース/記号挟み・長音など）を正規化しません。"
    "そうした変種は Moriq 側の判定でのみ捕捉します（同期するキーワードは正規化後の語句です）。"
)
SKIP_REASON_LABELS: dict[str, str] = {
    SKIP_REGEX: "正規表現は同期の対象外（単語・フレーズのみ同期します）",
    SKIP_TOO_LONG: f"1 語 {MAX_KEYWORD_LENGTH} 文字を超えるため同期できない",
    SKIP_UNSUPPORTED: "Discord のキーワードに使えない文字（`*` や `\\` など）を含む",
    SKIP_LIMIT: f"Discord の上限（ギルド全体で {MAX_KEYWORDS_TOTAL} 語）に達した",
    SKIP_DUPLICATE: "同期するキーワードが重複した",
}
MAX_SKIP_EXAMPLES = 5
MAX_ERROR_LENGTH = 300

# ASCII 英数字と半角スペースだけの語（単語単位の一致にする）。
_WHOLE_WORD_RE = re.compile(r"^[A-Za-z0-9]+(?: [A-Za-z0-9]+)*$")

MANAGED_RULE_MISMATCH = (
    "保存されている AutoMod ルール ID のルールが Moriq の管理ルールと確認できないため操作しません"
    "（手動で作成されたルールには触れません）。"
)
MULTIPLE_MANAGED_RULES = (
    "Moriq の管理ルール（同じ名前・Bot 作成）が複数見つかったため、どのルールを更新するか決められません。"
    "Discord の AutoMod 設定を確認してください。"
)


# --------------------------------------------------------------------------- #
# データ構造
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class AutomodSyncSettings:
    """ギルド単位の AutoMod 同期設定と、最後に成功した同期の状態。"""

    guild_id: int
    enabled: bool = False
    rule_id: int | None = None
    last_synced_at: str | None = None
    last_attempt_at: str | None = None
    synced_count: int = 0
    skipped_count: int = 0
    skipped_detail: list[dict[str, Any]] = field(default_factory=list)
    last_error: str | None = None
    updated_at: str | None = None
    updated_by: int | None = None


@dataclass(frozen=True, slots=True)
class ExistingRule:
    """Discord の AutoMod ルールから、同期の判断に必要な情報だけを抜き出したもの。"""

    id: int
    name: str
    creator_id: int | None
    trigger_type: int
    keywords: tuple[str, ...] = ()

    @property
    def is_keyword_rule(self) -> bool:
        return self.trigger_type == TRIGGER_KEYWORD

    def is_managed_by(self, bot_user_id: int | None) -> bool:
        """Moriq（Bot 自身）が作成した専用ルールか（名前の管理タグと作成者の両方で確認）。"""
        if not self.is_keyword_rule or self.name != AUTOMOD_RULE_NAME:
            return False
        if self.creator_id is None or bot_user_id is None:
            return False
        return int(self.creator_id) == int(bot_user_id)


@dataclass(slots=True)
class KeywordPlan:
    """同期するキーワードと、同期しなかった理由の集計。"""

    items: list[tuple[str, NgwordEntry]] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[str]] = field(default_factory=dict)

    @property
    def keywords(self) -> list[str]:
        return [keyword for keyword, _entry in self.items]

    @property
    def skipped_count(self) -> int:
        return sum(self.skipped.values())

    def skipped_detail(self) -> list[dict[str, Any]]:
        """DB・画面・Embed に出す形（理由ごとの件数と例）にする。"""
        return [
            {"reason": reason, "count": count, "examples": list(self.examples.get(reason, []))}
            for reason, count in self.skipped.items()
        ]


@dataclass(slots=True)
class ExemptPlan:
    """Discord AutoMod の除外ロール・除外チャンネル（上限で切り詰めた件数つき）。"""

    role_ids: list[int] = field(default_factory=list)
    channel_ids: list[int] = field(default_factory=list)
    dropped_roles: int = 0
    dropped_channels: int = 0


@dataclass(slots=True)
class RulePayload:
    """Discord の KEYWORD ルールに送る内容（純粋な値だけ）。"""

    name: str
    keywords: list[str]
    enabled: bool
    exempt_role_ids: list[int]
    exempt_channel_ids: list[int]
    custom_message: str = BLOCK_MESSAGE
    alert_channel_id: int | None = None


@dataclass(slots=True)
class SyncReport:
    """1 回の同期（または削除）の結果。"""

    ok: bool
    action: str  # created / updated / deleted / unchanged / failed
    rule_id: int | None = None
    synced_count: int = 0
    skipped_detail: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def skipped_count(self) -> int:
        return sum(max(0, int(item.get("count") or 0)) for item in self.skipped_detail)

    def to_dict(self) -> dict[str, Any]:
        """Web（`main.web_action`）の戻り値にする。"""
        return {
            "ok": self.ok,
            "action": self.action,
            "rule_id": self.rule_id,
            "synced_count": self.synced_count,
            "skipped_count": self.skipped_count,
            "skipped_detail": self.skipped_detail,
            "reason": self.error,
            "notes": list(self.notes),
        }


# --------------------------------------------------------------------------- #
# キーワードへの変換と計画
# --------------------------------------------------------------------------- #
def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def keyword_for(pattern: str, match_key: str | None = None) -> tuple[str | None, str | None]:
    """登録語を Discord AutoMod のキーワードにする（できない場合は `(None, 理由)`）。

    - ASCII 英数字と半角スペースだけの語: そのまま（前後が空白の単語・フレーズ一致）。
    - ASCII の記号を含む語（`discord.gg` など）: 前後に `*` を付けて部分一致にする。
    - 日本語など非 ASCII を含む語: Moriq の照合キー（`match_key`。NFKC・カナ統一・長音除去・
      記号/空白除去のコンパクト形）を前後 `*` の部分一致にする（`ば・か`・`ばーか`・`バカ` は
      すべて `*ばか*` になる）。`match_key` が無ければ原文を使う。
    - 文字数超過・`*`/`\\`・制御/不可視文字を含む語はスキップする。
    """
    raw = str(pattern or "").strip()
    if not raw:
        return None, SKIP_UNSUPPORTED
    if raw.isascii():
        word = raw
        ascii_source = True
    else:
        word = str(match_key or "").strip() or raw
        ascii_source = False
    if len(word) > MAX_KEYWORD_LENGTH:
        return None, SKIP_TOO_LONG
    if "*" in word or "\\" in word:
        return None, SKIP_UNSUPPORTED
    if any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in word):
        return None, SKIP_UNSUPPORTED
    if ascii_source and _WHOLE_WORD_RE.fullmatch(word):
        return word, None
    if len(word) + 2 > MAX_KEYWORD_LENGTH:
        return None, SKIP_TOO_LONG
    return f"*{word}*", None


def build_keyword_plan(entries: Sequence[NgwordEntry], *, limit: int = MAX_KEYWORDS_TOTAL) -> KeywordPlan:
    """登録済みの NGワードから、同期するキーワードの一覧を作る。

    Discord の 1000 語の上限は 1 つの KEYWORD ルール（`keyword_filter`）ごとに適用される
    （他のルールが使っている語数とは独立）。Moriq の管理ルール 1 本に収まる範囲で、
    `limit`（既定 `MAX_KEYWORDS_TOTAL`）を超える語は勝手に切り詰めず `limit` として数える。
    """
    plan = KeywordPlan()
    available = max(0, int(limit))
    seen: set[str] = set()

    def skip(reason: str, entry: NgwordEntry) -> None:
        plan.skipped[reason] = plan.skipped.get(reason, 0) + 1
        examples = plan.examples.setdefault(reason, [])
        if len(examples) < MAX_SKIP_EXAMPLES:
            examples.append(_clip(entry.pattern, 40))

    for entry in entries:
        if entry.kind == KIND_REGEX:
            skip(SKIP_REGEX, entry)
            continue
        if entry.kind != KIND_WORD:
            skip(SKIP_UNSUPPORTED, entry)
            continue
        keyword, reason = keyword_for(entry.pattern, entry.match_key)
        if reason is not None or keyword is None:
            skip(reason or SKIP_UNSUPPORTED, entry)
            continue
        folded = keyword.casefold()
        if folded in seen:
            skip(SKIP_DUPLICATE, entry)
            continue
        if len(plan.items) >= available:
            skip(SKIP_LIMIT, entry)
            continue
        seen.add(folded)
        plan.items.append((keyword, entry))
    return plan


def build_exempt_plan(
    *,
    guild_id: int,
    excluded_role_ids: Sequence[int] = (),
    admin_role_ids: Sequence[int] = (),
    exempt_role_ids: Sequence[int] = (),
    excluded_channel_ids: Sequence[int] = (),
) -> ExemptPlan:
    """除外ロール・除外チャンネルをまとめる（`@everyone` は入れず、Discord の上限で切り詰める）。

    除外ロールは Moriq の判定と同じ顔ぶれ（フィルタの除外ロール・管理者/Mod ロール・
    荒らし対策の除外ロール）を Discord の `exempt_roles` に載せる。
    """
    role_ids: list[int] = []
    for raw in (*excluded_role_ids, *admin_role_ids, *exempt_role_ids):
        try:
            role_id = int(raw)
        except (TypeError, ValueError):
            continue
        if role_id == int(guild_id) or role_id in role_ids:
            continue
        role_ids.append(role_id)
    channel_ids: list[int] = []
    for raw in excluded_channel_ids:
        try:
            channel_id = int(raw)
        except (TypeError, ValueError):
            continue
        if channel_id not in channel_ids:
            channel_ids.append(channel_id)
    plan = ExemptPlan(
        role_ids=role_ids[:MAX_EXEMPT_ROLES],
        channel_ids=channel_ids[:MAX_EXEMPT_CHANNELS],
        dropped_roles=max(0, len(role_ids) - MAX_EXEMPT_ROLES),
        dropped_channels=max(0, len(channel_ids) - MAX_EXEMPT_CHANNELS),
    )
    return plan


def build_rule_payload(
    keywords: Sequence[str],
    *,
    enabled: bool,
    exempt: ExemptPlan | None = None,
    alert_channel_id: int | None = None,
) -> RulePayload:
    """Discord の KEYWORD ルールに送る内容を組み立てる（上限を超えない）。"""
    exempt = exempt or ExemptPlan()
    safe_keywords = [str(keyword)[:MAX_KEYWORD_LENGTH] for keyword in keywords][:MAX_KEYWORDS_TOTAL]
    return RulePayload(
        name=AUTOMOD_RULE_NAME[:RULE_NAME_MAX_LENGTH],
        keywords=safe_keywords,
        enabled=bool(enabled),
        exempt_role_ids=list(exempt.role_ids[:MAX_EXEMPT_ROLES]),
        exempt_channel_ids=list(exempt.channel_ids[:MAX_EXEMPT_CHANNELS]),
        custom_message=BLOCK_MESSAGE[:MAX_BLOCK_MESSAGE_LENGTH],
        alert_channel_id=int(alert_channel_id) if alert_channel_id else None,
    )


# --------------------------------------------------------------------------- #
# 既存ルールの確認（手動ルールを守る）
# --------------------------------------------------------------------------- #
def keyword_rule_count(rules: Sequence[ExistingRule]) -> int:
    """ギルドにある KEYWORD ルールの数。"""
    return sum(1 for rule in rules if rule.is_keyword_rule)


def rule_slot_problem(rules: Sequence[ExistingRule], *, creating: bool) -> str | None:
    """新しい KEYWORD ルールを作ってよいか（上限なら理由を返す）。"""
    if creating and keyword_rule_count(rules) >= MAX_KEYWORD_RULES:
        return (
            f"Discord の AutoMod の上限（KEYWORD ルール {MAX_KEYWORD_RULES} 個）に達しているため、"
            "新しい専用ルールを作成できません。既存の手動ルールには触れません。"
        )
    return None


def resolve_managed_rule(
    rules: Sequence[ExistingRule],
    *,
    stored_rule_id: int | None,
    bot_user_id: int | None,
) -> tuple[ExistingRule | None, str | None]:
    """編集・削除してよい専用ルールを返す（無ければ `(None, None)` = 新規作成）。

    - 保存した `rule_id` がある: その ID のルールが管理タグと Bot 作成者の両方に
      一致するときだけ対象にする。一致しなければエラーにして何も触らない。
      ルールが既に存在しない（管理者が削除した）場合は `(None, None)` を返して作り直す。
    - 保存した `rule_id` が無い: 管理タグと Bot 作成者に一致するルールがちょうど 1 つ
      あれば引き継ぐ（DB を作り直した場合など）。無ければ新規作成、複数ならエラー。
    """
    if stored_rule_id is not None:
        for rule in rules:
            if rule.id == int(stored_rule_id):
                if rule.is_managed_by(bot_user_id):
                    return rule, None
                return None, MANAGED_RULE_MISMATCH
        return None, None
    if bot_user_id is None:
        return None, None
    candidates = [rule for rule in rules if rule.is_managed_by(bot_user_id)]
    if len(candidates) == 1:
        return candidates[0], None
    if len(candidates) > 1:
        return None, MULTIPLE_MANAGED_RULES
    return None, None


# --------------------------------------------------------------------------- #
# 設定・同期状態の読み書き
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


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


def _snowflake_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 1 else None


def _parse_skipped_detail(raw: object) -> list[dict[str, Any]]:
    """保存済みのスキップ理由 JSON を読む（壊れた値は空にする）。"""
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    detail: list[dict[str, Any]] = []
    for item in values:
        if not isinstance(item, dict):
            continue
        reason = str(item.get("reason") or "")
        if reason not in SKIP_REASON_LABELS:
            continue
        try:
            count = max(0, int(item.get("count") or 0))
        except (TypeError, ValueError):
            count = 0
        examples_raw = item.get("examples")
        examples = (
            [str(example) for example in examples_raw if isinstance(example, str)][:MAX_SKIP_EXAMPLES]
            if isinstance(examples_raw, list)
            else []
        )
        detail.append({"reason": reason, "count": count, "examples": examples})
    return detail[: len(SKIP_REASON_LABELS)]


def _row_to_settings(row: Any) -> AutomodSyncSettings:
    return AutomodSyncSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        rule_id=_snowflake_or_none(row["rule_id"]),
        last_synced_at=row["last_synced_at"],
        last_attempt_at=row["last_attempt_at"],
        synced_count=max(0, int(row["synced_count"] or 0)),
        skipped_count=max(0, int(row["skipped_count"] or 0)),
        skipped_detail=_parse_skipped_detail(row["skipped_detail"]),
        last_error=row["last_error"],
        updated_at=row["updated_at"],
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


async def get_settings(db: Database, guild_id: int) -> AutomodSyncSettings:
    """AutoMod 同期の設定と状態を返す（行が無ければ既定値＝自動同期 OFF）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM ngword_automod WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return AutomodSyncSettings(guild_id=int(guild_id))
    return _row_to_settings(row)


async def has_settings(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM ngword_automod WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


def _strict_bool(value: Any, *, field_name: str = "有効/無効") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name} は true / false で指定してください。")


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    enabled: Any,
    audit: dict[str, object] | None = None,
    expected_revision: str | None = None,
    changes: dict[str, tuple[object, object]] | None = None,
) -> AutomodSyncSettings:
    """自動同期の ON/OFF を保存する（`expected_revision` は Web の同時編集の検知）。"""
    value = _strict_bool(enabled)
    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        if expected_revision is not None and normalize_revision(expected_revision) != current_revision(
            current.updated_at
        ):
            raise RevisionConflict(
                "他の人が先に Discord AutoMod 同期の設定を保存しました。最新の内容を確認して、もう一度保存してください。"
            )
        now = _iso(_now())
        actor_raw = audit.get("actor_id") if audit is not None else None
        updated_by: int | None = current.updated_by
        if isinstance(actor_raw, int) and not isinstance(actor_raw, bool):
            updated_by = actor_raw
        elif isinstance(actor_raw, str) and actor_raw.strip().isdecimal():
            updated_by = int(actor_raw.strip())
        if changes is not None and current.enabled != value:
            changes["enabled"] = (current.enabled, value)
        await conn.execute(
            """
            INSERT INTO ngword_automod (guild_id, enabled, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (int(guild_id), 1 if value else 0, now, updated_by),
        )
        await _write_audit(conn, guild_id, audit, "filter.automod_toggle")
    return AutomodSyncSettings(
        guild_id=int(guild_id),
        enabled=value,
        rule_id=current.rule_id,
        last_synced_at=current.last_synced_at,
        last_attempt_at=current.last_attempt_at,
        synced_count=current.synced_count,
        skipped_count=current.skipped_count,
        skipped_detail=list(current.skipped_detail),
        last_error=current.last_error,
        updated_at=now,
        updated_by=updated_by,
    )


async def record_sync_success(
    db: Database,
    guild_id: int,
    *,
    rule_id: int | None,
    synced_count: int,
    skipped_detail: Sequence[dict[str, Any]] = (),
) -> None:
    """同期に成功した結果を記録する（`enabled` と設定の世代 `updated_at` は変えない）。"""
    now = _iso(_now())
    detail = [dict(item) for item in skipped_detail][: len(SKIP_REASON_LABELS)]
    skipped_count = sum(max(0, int(item.get("count") or 0)) for item in detail)
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO ngword_automod
                (guild_id, rule_id, last_synced_at, last_attempt_at, synced_count, skipped_count,
                 skipped_detail, last_error)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(guild_id) DO UPDATE SET
                rule_id = excluded.rule_id,
                last_synced_at = excluded.last_synced_at,
                last_attempt_at = excluded.last_attempt_at,
                synced_count = excluded.synced_count,
                skipped_count = excluded.skipped_count,
                skipped_detail = excluded.skipped_detail,
                last_error = NULL
            """,
            (
                int(guild_id),
                _snowflake_or_none(rule_id),
                now,
                now,
                max(0, int(synced_count)),
                skipped_count,
                json.dumps(detail, ensure_ascii=False),
            ),
        )


async def record_sync_failure(db: Database, guild_id: int, *, error: str) -> None:
    """同期に失敗した理由を記録する（最後に成功した同期の状態は残す）。"""
    now = _iso(_now())
    message = _clip(str(error or "不明なエラー"), MAX_ERROR_LENGTH)
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO ngword_automod (guild_id, last_attempt_at, last_error)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                last_attempt_at = excluded.last_attempt_at,
                last_error = excluded.last_error
            """,
            (int(guild_id), now, message),
        )


async def record_rule_removed(db: Database, guild_id: int, *, skipped_detail: Sequence[dict[str, Any]] = ()) -> None:
    """専用ルールを削除したことを記録する（同期済み件数は 0 に戻す）。"""
    now = _iso(_now())
    detail = [dict(item) for item in skipped_detail][: len(SKIP_REASON_LABELS)]
    skipped_count = sum(max(0, int(item.get("count") or 0)) for item in detail)
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO ngword_automod
                (guild_id, rule_id, last_synced_at, last_attempt_at, synced_count, skipped_count,
                 skipped_detail, last_error)
            VALUES (?, NULL, ?, ?, 0, ?, ?, NULL)
            ON CONFLICT(guild_id) DO UPDATE SET
                rule_id = NULL,
                last_synced_at = excluded.last_synced_at,
                last_attempt_at = excluded.last_attempt_at,
                synced_count = 0,
                skipped_count = excluded.skipped_count,
                skipped_detail = excluded.skipped_detail,
                last_error = NULL
            """,
            (int(guild_id), now, now, skipped_count, json.dumps(detail, ensure_ascii=False)),
        )


async def clear_missing_rule(db: Database, guild_id: int) -> None:
    """Discord 側に既に無い管理ルールの保存状態（ルール ID・件数）を片付ける。

    最終同期時刻は成功時のものなので変えない（同期できたことにしない）。
    """
    now = _iso(_now())
    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE ngword_automod
            SET rule_id = NULL, synced_count = 0, skipped_count = 0, skipped_detail = '[]',
                last_attempt_at = ?
            WHERE guild_id = ?
            """,
            (now, int(guild_id)),
        )
