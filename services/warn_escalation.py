"""警告の累積オート処置（Warn Escalation）。

`/warn` で警告を記録したあと、サーバーごとに決めた**しきい値**に達したら
タイムアウト・キック・BAN を自動で行う。Discord のオブジェクトは扱わない
（実際の処置は `cogs/admin.py` が行う）。

- ルールは「しきい値（警告回数）」「対象期間（全期間 / 直近 N 日）」「処置」
  「ON/OFF」を持つ。しきい値はサーバー内で一意（同じ段階を 2 つ作らない）。
- 発動は **警告 1 件につき最大 1 ルール**。条件を満たす未発動のルールのうち、
  **いちばん高いしきい値**（同点は重い処置）を選ぶ。
- 同じルールは同じユーザーに **1 回だけ**発動する（`warn_rule_firings` の
  `UNIQUE (guild_id, rule_id, user_id)`）。同時に警告が来ても、確保できた 1 件だけが
  処置を行う（二重処置しない）。
- 処置の可否（サーバー所有者・Bot・管理者/除外ロール・階層・Bot の権限）は
  呼び出し側が確かめ、実行しなかった理由も `finish()` で残す（fail-closed）。
- 結果は `applied`（実行済み）/ `skipped`（見送り・恒久）/ `failed`（処置が飛んでいない
  ことが確実な失敗。次の警告でやり直せる）/ `uncertain`（結果不明。自動ではやり直さない）
  として残す。Discord の処置が成功したあとの応答喪失・キャンセル・`claimed` の
  15 分超過は `uncertain` にし、二重処置を避けるために自動再試行しない（手動で確認する）。
- ルールの変更は `revision` で世代を持つ（画面の同時編集を検知する）。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from services import guild_settings, moderation
from services.database import Database, clamp_limit

ACTION_TIMEOUT = moderation.ACTION_TIMEOUT
ACTION_KICK = moderation.ACTION_KICK
ACTION_BAN = moderation.ACTION_BAN
ACTIONS: tuple[str, ...] = (ACTION_TIMEOUT, ACTION_KICK, ACTION_BAN)
ACTION_LABELS: dict[str, str] = {action: moderation.ACTION_LABELS[action] for action in ACTIONS}
# 同じしきい値のルールが複数ある場合の優先順位（重い処置を先に選ぶ）。
ACTION_WEIGHTS: dict[str, int] = {ACTION_TIMEOUT: 1, ACTION_KICK: 2, ACTION_BAN: 3}
# その処置を Discord で実行するのに必要な権限（Bot の権限で自動実行するため、ルールを
# 変える人にも同じ権限を求める。`cogs/admin.py` と `web/` で共有する）。
ACTION_PERMISSIONS: dict[str, str] = {
    ACTION_TIMEOUT: "moderate_members",
    ACTION_KICK: "kick_members",
    ACTION_BAN: "ban_members",
}
ACTION_PERMISSION_LABELS: dict[str, str] = {
    ACTION_TIMEOUT: "メンバーをタイムアウト",
    ACTION_KICK: "メンバーをキック",
    ACTION_BAN: "メンバーをBAN",
}

MAX_RULES_PER_GUILD = 20
MIN_THRESHOLD = 1
MAX_THRESHOLD = 50
# 0 は「全期間」。
MIN_WINDOW_DAYS = 0
MAX_WINDOW_DAYS = 365
MAX_REASON = 200
# 同じ段階を試す回数（初回 + やり直し 1 回）。2 回とも失敗したら、その段階は打ち切る
# （権限が直らないまま警告のたびに処置を試し続けない）。
MAX_ATTEMPTS = 2
# `claimed` のまま残った発動（処理中のプロセス停止・タスクの強制終了）を「結果不明」として
# 扱うまでの時間。これより古い `claimed` は次の警告でやり直せる。
STALE_CLAIM_SECONDS = 15 * 60
MIN_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = moderation.MAX_TIMEOUT_SECONDS  # Discord の上限（28 日）

WINDOW_ALL = 0
DURATION_UNITS = {"seconds": 1, "minutes": 60, "hours": 3600}
DURATION_UNIT_LABELS = {"seconds": "秒", "minutes": "分", "hours": "時間"}

STATUS_CLAIMED = "claimed"
STATUS_APPLIED = "applied"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
# 結果不明（Discord の処置が実行された可能性がある）。自動ではやり直さない
# （`status != 'failed'` の部分索引に入るので、同じ段階は二度確保できない）。
STATUS_UNCERTAIN = "uncertain"
STATUS_LABELS = {
    STATUS_CLAIMED: "実行中",
    STATUS_APPLIED: "実行済み",
    STATUS_SKIPPED: "見送り",
    STATUS_FAILED: "失敗",
    STATUS_UNCERTAIN: "結果不明（要確認）",
}
# 発動の結果として記録できる状態（`claimed` から遷移する先）。
FINAL_STATUSES: frozenset[str] = frozenset({STATUS_APPLIED, STATUS_SKIPPED, STATUS_FAILED, STATUS_UNCERTAIN})
# `claimed` のまま残った発動（プロセス停止・強制終了）に付ける理由。
STALE_CLAIM_REASON = "結果不明（処理が中断されました）。処置が実行されたかどうか Discord で確認してください。"

# 制御文字（C0・DEL・C1）。理由は 1 行にまとめる。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SHORT_DURATION_RE = re.compile(r"^(\d+)\s*(秒|分|時間|s|m|h)$")


class WarnRuleError(ValueError):
    """ルールの入力・設定が不正（呼び出し側で画面／Embed のエラーにする）。"""


@dataclass(slots=True)
class WarnRule:
    id: int
    guild_id: int
    threshold: int
    window_days: int
    action: str
    duration_seconds: int
    reason: str
    enabled: bool
    fire_count: int = 0
    last_fired_at: str | None = None
    revision: int = 1
    created_by: int | None = None
    created_at: str = ""
    updated_at: str = ""
    updated_by: int | None = None

    @property
    def action_label(self) -> str:
        return ACTION_LABELS.get(self.action, self.action)

    @property
    def window_label(self) -> str:
        return "全期間" if self.window_days <= 0 else f"直近 {self.window_days} 日"

    @property
    def duration_label(self) -> str:
        return format_duration(self.duration_seconds) if self.action == ACTION_TIMEOUT else ""

    @property
    def action_text(self) -> str:
        """画面向けの処置（タイムアウトなら長さも添える）。"""
        duration = self.duration_label
        return f"{self.action_label}（{duration}）" if duration else self.action_label

    @property
    def label(self) -> str:
        return f"警告 {self.threshold} 回（{self.window_label}）→ {self.action_text}"


@dataclass(slots=True)
class Escalation:
    """発動の候補（ルールと、そのとき数えた警告回数）。"""

    rule: WarnRule
    warn_count: int

    @property
    def text(self) -> str:
        return f"{self.rule.label}（現在 {self.warn_count} 回）"


@dataclass(slots=True)
class Firing:
    """発動の記録（`claim()` で確保し、`finish()` で結果を残す）。"""

    id: int
    guild_id: int
    rule_id: int
    user_id: int
    threshold: int
    warn_count: int
    action: str
    duration_seconds: int
    status: str
    reason: str
    created_at: str
    updated_at: str

    @property
    def action_text(self) -> str:
        duration = format_duration(self.duration_seconds) if self.action == ACTION_TIMEOUT else ""
        label = ACTION_LABELS.get(self.action, self.action)
        return f"{label}（{duration}）" if duration else label

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def format_duration(seconds: int) -> str:
    """秒を「1 時間 30 分」のような表示にする（0 以下は空文字）。"""
    total = int(seconds or 0)
    if total <= 0:
        return ""
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} 日")
    if hours:
        parts.append(f"{hours} 時間")
    if minutes:
        parts.append(f"{minutes} 分")
    if secs:
        parts.append(f"{secs} 秒")
    return " ".join(parts) or "0 秒"


def _to_int(value: object, *, field: str) -> int:
    if isinstance(value, bool):
        raise WarnRuleError(f"{field}は数字で指定してください。")
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise WarnRuleError(f"{field}は数字で指定してください。") from exc


def validate_threshold(value: object) -> int:
    number = _to_int(value, field="しきい値")
    if not (MIN_THRESHOLD <= number <= MAX_THRESHOLD):
        raise WarnRuleError(f"しきい値は {MIN_THRESHOLD}〜{MAX_THRESHOLD} 回で指定してください。")
    return number


def validate_window_days(value: object) -> int:
    number = _to_int(value, field="対象期間")
    if not (MIN_WINDOW_DAYS <= number <= MAX_WINDOW_DAYS):
        raise WarnRuleError(f"対象期間は 0（全期間）〜{MAX_WINDOW_DAYS} 日で指定してください。")
    return number


def validate_action(value: object) -> str:
    action = str(value or "").strip().lower()
    if action not in ACTIONS:
        raise WarnRuleError("処置は `timeout`（タイムアウト）・`kick`（キック）・`ban`（BAN）から選んでください。")
    return action


def validate_duration(seconds: object, action: str, *, given: bool = False) -> int:
    """タイムアウトの長さを検証する（タイムアウト以外は 0 にする）。

    `given` は呼び出し側が長さを明示したか。タイムアウト以外に明示された長さは、
    黙って無視せずエラーにする（`/warnrule edit` の取り違えを防ぐ）。
    """
    if action != ACTION_TIMEOUT:
        try:
            value = int(str(seconds).strip() or 0)
        except (TypeError, ValueError):
            value = 0
        if given and value > 0:
            raise WarnRuleError("タイムアウト以外の処置にタイムアウトの長さは指定できません。")
        return 0
    number = _to_int(seconds, field="タイムアウトの長さ")
    if number <= 0:
        raise WarnRuleError("タイムアウトの長さを指定してください。")
    if number < MIN_TIMEOUT_SECONDS:
        raise WarnRuleError(f"タイムアウトは {MIN_TIMEOUT_SECONDS} 秒以上で指定してください。")
    if number > MAX_TIMEOUT_SECONDS:
        raise WarnRuleError(f"タイムアウトは {MAX_TIMEOUT_SECONDS // 86400} 日以内で指定してください。")
    return number


def parse_duration(value: object, unit: object) -> int:
    """画面の「数値＋単位」から秒にする（`unit` は seconds / minutes / hours）。"""
    key = str(unit or "minutes").strip().lower()
    if key not in DURATION_UNITS:
        raise WarnRuleError("タイムアウトの単位は 秒・分・時間 から選んでください。")
    return _to_int(value, field="タイムアウトの長さ") * DURATION_UNITS[key]


def parse_duration_text(text: object) -> int:
    """`30秒` / `10分` / `1時間` / `1時間30分` / `10m` を秒にする（数字だけなら分）。"""
    raw = str(text or "").strip().lower().replace(" ", "")
    if not raw:
        raise WarnRuleError("タイムアウトの長さを指定してください（例: `10分`・`1時間`）。")
    if raw.isdecimal():
        # 桁数が大きすぎる数字は `int()` が英語の例外を出すため、日本語のエラーにそろえる。
        return _to_int(raw, field="タイムアウトの長さ") * 60
    if match := _SHORT_DURATION_RE.fullmatch(raw):
        number, unit = _to_int(match.group(1), field="タイムアウトの長さ"), match.group(2)
        factor = {"秒": 1, "分": 60, "時間": 3600, "s": 1, "m": 60, "h": 3600}[unit]
        return number * factor
    # `1時間30分` のような複合（同じ単位の重複は不可）。
    total = 0
    rest = raw
    seen: set[str] = set()
    pattern = re.compile(r"(\d+)(秒|分|時間)")
    while rest:
        match = pattern.match(rest)
        if match is None:
            break
        unit = match.group(2)
        if unit in seen:
            raise WarnRuleError("タイムアウトの長さの単位が重複しています（例: `1時間30分`）。")
        seen.add(unit)
        total += _to_int(match.group(1), field="タイムアウトの長さ") * {"秒": 1, "分": 60, "時間": 3600}[unit]
        rest = rest[match.end() :]
    if not total or rest:
        raise WarnRuleError("タイムアウトの長さは `10分`・`1時間`・`1時間30分` のように指定してください。")
    return total


def parse_window_text(text: object) -> int:
    """`全期間` / `all` / `7日` / `7d` / `7` を日数にする（数字だけなら日）。"""
    raw = str(text or "").strip().lower().replace(" ", "")
    if raw in {"", "all", "全期間", "すべて", "ずっと"}:
        return WINDOW_ALL
    if raw.isdecimal():
        return _to_int(raw, field="対象期間")
    for suffix in ("日間", "日", "days", "day", "d"):
        if raw.endswith(suffix) and raw[: -len(suffix)].isdecimal():
            return _to_int(raw[: -len(suffix)], field="対象期間")
    raise WarnRuleError("対象期間は `全期間` または `7日`・`30日` のように指定してください。")


def clean_reason(text: object, *, default: str = "") -> str:
    value = _CONTROL_RE.sub("", str(text or "")).strip()
    return value[:MAX_REASON] or default


def _row(row) -> WarnRule:
    return WarnRule(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        threshold=int(row["threshold"]),
        window_days=int(row["window_days"]),
        action=str(row["action"]),
        duration_seconds=int(row["duration_seconds"]),
        reason=str(row["reason"] or ""),
        enabled=bool(row["enabled"]),
        fire_count=int(row["fire_count"]),
        last_fired_at=str(row["last_fired_at"]) if row["last_fired_at"] else None,
        revision=int(row["revision"]),
        created_by=int(row["created_by"]) if row["created_by"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def _firing_row(row) -> Firing:
    return Firing(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        rule_id=int(row["rule_id"]),
        user_id=int(row["user_id"]),
        threshold=int(row["threshold"]),
        warn_count=int(row["warn_count"]),
        action=str(row["action"]),
        duration_seconds=int(row["duration_seconds"]),
        status=str(row["status"]),
        reason=str(row["reason"] or ""),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


async def get_rule(db: Database, guild_id: int, rule_id: int) -> WarnRule | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM warn_rules WHERE guild_id = ? AND id = ?", (int(guild_id), int(rule_id))
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row(row) if row else None


async def list_rules(db: Database, guild_id: int) -> list[WarnRule]:
    """しきい値の低い順に返す（表示・発動の判断に使う）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM warn_rules WHERE guild_id = ? ORDER BY threshold ASC, id ASC LIMIT ?",
            (int(guild_id), MAX_RULES_PER_GUILD),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row(row) for row in rows]


def _validate_rule(
    *, threshold: object, window_days: object, action: object, duration_seconds: object, duration_given: bool = False
) -> tuple[int, int, str, int]:
    clean_action = validate_action(action)
    return (
        validate_threshold(threshold),
        validate_window_days(window_days),
        clean_action,
        validate_duration(duration_seconds, clean_action, given=duration_given),
    )


async def create_rule(
    db: Database,
    *,
    guild_id: int,
    threshold: object,
    window_days: object = WINDOW_ALL,
    action: object,
    duration_seconds: object = 0,
    reason: object = "",
    enabled: bool = False,
    created_by: int | None = None,
) -> WarnRule:
    """ルールを作る（作成しただけでは OFF。明示的に ON にしたものだけ発動する）。"""
    new_threshold, window, clean_action, duration = _validate_rule(
        threshold=threshold,
        window_days=window_days,
        action=action,
        duration_seconds=duration_seconds,
        duration_given=bool(duration_seconds),
    )
    now = _now()
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT COUNT(*) AS total FROM warn_rules WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and int(row["total"]) >= MAX_RULES_PER_GUILD:
            raise WarnRuleError(f"警告ルールはサーバーごとに {MAX_RULES_PER_GUILD} 件までです。")
        cursor = await conn.execute(
            "SELECT 1 FROM warn_rules WHERE guild_id = ? AND threshold = ?", (int(guild_id), new_threshold)
        )
        duplicate = await cursor.fetchone()
        await cursor.close()
        if duplicate is not None:
            raise WarnRuleError(
                f"警告 {new_threshold} 回のルールはすでにあります。しきい値を変えるか、そのルールを編集してください。"
            )
        try:
            cursor = await conn.execute(
                """
                INSERT INTO warn_rules
                    (guild_id, threshold, window_days, action, duration_seconds, reason, enabled,
                     fire_count, created_by, created_at, updated_at, updated_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    int(guild_id),
                    new_threshold,
                    window,
                    clean_action,
                    duration,
                    clean_reason(reason),
                    1 if enabled else 0,
                    created_by,
                    now,
                    now,
                    created_by,
                ),
            )
            new_id = cursor.lastrowid
            await cursor.close()
        except sqlite3.IntegrityError as exc:
            # 同じしきい値を同時に作ろうとした（一意索引）。事前の確認をすり抜けた分もここで断る。
            raise WarnRuleError(
                f"警告 {new_threshold} 回のルールはすでにあります。しきい値を変えるか、そのルールを編集してください。"
            ) from exc
    stored = await get_rule(db, int(guild_id), int(new_id or 0))
    if stored is None:
        raise WarnRuleError("ルールを保存できませんでした。もう一度お試しください。")
    return stored


async def update_rule(
    db: Database,
    guild_id: int,
    rule_id: int,
    *,
    threshold: object | None = None,
    window_days: object | None = None,
    action: object | None = None,
    duration_seconds: object | None = None,
    reason: object | None = None,
    enabled: bool | None = None,
    updated_by: int | None = None,
    expected_revision: int | None = None,
) -> tuple[WarnRule, dict[str, dict[str, object]]]:
    """ルールを更新する（変更点を `{項目: {"old", "new"}}` で返す）。

    `expected_revision` を渡すと、読んだときの世代のままのときだけ保存する
    （別の管理者が先に保存していたら、古い画面の内容で上書きしない）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM warn_rules WHERE guild_id = ? AND id = ?", (int(guild_id), int(rule_id))
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            raise WarnRuleError("ルールが見つかりません（削除された可能性があります）。")
        current = _row(row)
        if expected_revision is not None and current.revision != int(expected_revision):
            raise WarnRuleError(
                "ほかの操作でこのルールが変更されました。画面を読み込み直してから、もう一度お試しください。"
            )
        # 処置は正規化してから比べる（`TIMEOUT` のような大文字も受ける）。
        requested_action = validate_action(current.action if action is None else action)
        if action is not None and requested_action != current.action:
            # 処置を変えたときに、前のタイムアウトの長さを引き継がない（明示があれば検証へ渡す）。
            effective_duration = duration_seconds if duration_seconds is not None else 0
        else:
            effective_duration = current.duration_seconds if duration_seconds is None else duration_seconds
        new_threshold, new_window, new_action, new_duration = _validate_rule(
            threshold=current.threshold if threshold is None else threshold,
            window_days=current.window_days if window_days is None else window_days,
            action=requested_action,
            duration_seconds=effective_duration,
            duration_given=duration_seconds is not None,
        )
        new_reason = current.reason if reason is None else clean_reason(reason)
        new_enabled = current.enabled if enabled is None else bool(enabled)
        if new_threshold != current.threshold:
            cursor = await conn.execute(
                "SELECT 1 FROM warn_rules WHERE guild_id = ? AND threshold = ? AND id != ?",
                (int(guild_id), new_threshold, int(rule_id)),
            )
            duplicate = await cursor.fetchone()
            await cursor.close()
            if duplicate is not None:
                raise WarnRuleError(f"警告 {new_threshold} 回のルールはすでにあります。")
        changes: dict[str, dict[str, object]] = {}
        for key, before, after in (
            ("threshold", current.threshold, new_threshold),
            ("window_days", current.window_days, new_window),
            ("action", current.action, new_action),
            ("duration_seconds", current.duration_seconds, new_duration),
            ("reason", current.reason, new_reason),
            ("enabled", current.enabled, new_enabled),
        ):
            if before != after:
                changes[key] = {"old": before, "new": after}
        if not changes:
            # 何も変わらない保存では行を触らない（世代が同じなら内容も同じ、という前提を保つ）。
            return current, changes
        now = _now()
        sql = """
            UPDATE warn_rules
            SET threshold = ?, window_days = ?, action = ?, duration_seconds = ?, reason = ?,
                enabled = ?, updated_at = ?, updated_by = ?
        """
        params: list[object] = [
            new_threshold,
            new_window,
            new_action,
            new_duration,
            new_reason,
            1 if new_enabled else 0,
            now,
            updated_by,
        ]
        sql += ", revision = revision + 1 WHERE guild_id = ? AND id = ?"
        params.extend((int(guild_id), int(rule_id)))
        await conn.execute(sql, tuple(params))
        cursor = await conn.execute(
            "SELECT * FROM warn_rules WHERE guild_id = ? AND id = ?", (int(guild_id), int(rule_id))
        )
        saved = await cursor.fetchone()
        await cursor.close()
    if saved is None:
        raise WarnRuleError("ルールを保存できませんでした。もう一度お試しください。")
    return _row(saved), changes


async def delete_rule(db: Database, guild_id: int, rule_id: int, *, expected_revision: int | None = None) -> bool:
    """ルールを削除する（`expected_revision` を渡すと、その世代のままのときだけ消す）。"""
    sql = "DELETE FROM warn_rules WHERE guild_id = ? AND id = ?"
    params: list[object] = [int(guild_id), int(rule_id)]
    if expected_revision is not None:
        sql += " AND revision = ?"
        params.append(int(expected_revision))
    return bool(await db.write(sql, tuple(params)))


async def count_warnings(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    window_days: int = WINDOW_ALL,
    now: datetime | None = None,
) -> int:
    """対象期間内の警告の回数を返す（0 なら全期間）。"""
    sql = "SELECT COUNT(*) AS total FROM punishments WHERE guild_id = ? AND user_id = ? AND action = ?"
    params: list[object] = [int(guild_id), int(user_id), moderation.ACTION_WARN]
    days = int(window_days or 0)
    if days > 0:
        cutoff = ((now or datetime.now(UTC)) - timedelta(days=days)).astimezone(UTC).isoformat()
        sql += " AND created_at >= ?"
        params.append(cutoff)
    async with db.read() as conn:
        cursor = await conn.execute(sql, tuple(params))
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["total"]) if row is not None else 0


async def attempted_rule_ids(db: Database, guild_id: int, user_id: int) -> set[int]:
    """これ以上発動しないルールの ID（同じ段階を繰り返さない）。

    - 発動済み・見送り・結果不明（`applied` / `skipped` / `uncertain`）のルールはもう選ばない。
    - `claimed` のまま残った回（処理の中断）も、処置が実行された可能性があるので選ばない
      （`settle_stale_claims()` が `uncertain` に確定させる）。
    - `failed`（処置が飛んでいないことが確実な失敗）だけを **`MAX_ATTEMPTS` 回まで**やり直す。
      上限に達したら、権限が直るまで試し続けないよう選ばない。
    """
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT rule_id, status FROM warn_rule_firings WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    attempts: dict[int, int] = {}
    blocked: set[int] = set()
    for row in rows:
        rule_id = int(row["rule_id"])
        attempts[rule_id] = attempts.get(rule_id, 0) + 1
        if str(row["status"]) != STATUS_FAILED:
            blocked.add(rule_id)
    for rule_id, count in attempts.items():
        if count >= MAX_ATTEMPTS:
            blocked.add(rule_id)
    return blocked


async def settle_stale_claims(db: Database, guild_id: int, user_id: int, *, now: datetime | None = None) -> int:
    """`claimed` のまま残った発動（処理の中断）を「結果不明」に確定させる。

    処置が Discord 側で成功したあとにプロセスが落ちた可能性があるため、`failed`（やり直し対象）
    ではなく `uncertain` にする（同じ段階を自動で二度処置しない）。戻り値は確定した件数。
    """
    cutoff = _stale_claim_cutoff(now=now)
    return await db.write(
        "UPDATE warn_rule_firings SET status = ?, reason = ?, updated_at = ? "
        "WHERE guild_id = ? AND user_id = ? AND status = ? AND created_at < ?",
        (STATUS_UNCERTAIN, STALE_CLAIM_REASON, _now(), int(guild_id), int(user_id), STATUS_CLAIMED, cutoff),
    )


async def plan(db: Database, guild_id: int, user_id: int, *, now: datetime | None = None) -> Escalation | None:
    """次に発動するルールを選ぶ（発動はしない。確保は `claim()`）。

    選ぶ前に、中断したまま `STALE_CLAIM_SECONDS` を過ぎた `claimed` を「結果不明」に確定させる
    （結果が分からない段階は自動でやり直さない）。
    """
    await settle_stale_claims(db, guild_id, user_id, now=now)
    rules = [rule for rule in await list_rules(db, guild_id) if rule.enabled]
    if not rules:
        return None
    blocked = await attempted_rule_ids(db, guild_id, user_id)
    best: tuple[tuple[int, int, int], Escalation] | None = None
    for rule in rules:
        if rule.id in blocked:
            continue
        count = await count_warnings(db, guild_id, user_id, window_days=rule.window_days, now=now)
        if count < rule.threshold:
            continue
        key = (rule.threshold, ACTION_WEIGHTS.get(rule.action, 0), rule.id)
        if best is None or key > best[0]:
            best = (key, Escalation(rule=rule, warn_count=count))
    return best[1] if best else None


def _stale_claim_cutoff(*, now: datetime | None = None) -> str:
    return ((now or datetime.now(UTC)) - timedelta(seconds=STALE_CLAIM_SECONDS)).astimezone(UTC).isoformat()


async def claim(
    db: Database,
    escalation: Escalation,
    *,
    user_id: int,
    expected_revision: int | None = None,
) -> int | None:
    """発動の権利を確保する（確保できた 1 件だけが処置を行う）。

    `plan()` から時間が経っている可能性があるため、**同じトランザクションの中でルールを
    読み直し**、存在・ON・処置・長さ・（渡されていれば）世代が選んだときと一致するときだけ
    確保する（読み直しの間に OFF・変更・削除されたルールで処置しない）。

    同じルールを同じユーザーに二度確保できない（一意索引）。同時に警告が来ても
    処置が二重に走らない。`failed` は `MAX_ATTEMPTS` 回までやり直せる。
    処理中のプロセス停止などで `claimed` のまま残った行は、`STALE_CLAIM_SECONDS` を
    過ぎたら「結果不明」（`uncertain`）にし、自動ではやり直さない（二重処置を避ける）。
    """
    rule = escalation.rule
    now = _now()
    cutoff = _stale_claim_cutoff()
    try:
        async with db.transaction() as conn:
            cursor = await conn.execute(
                "SELECT * FROM warn_rules WHERE guild_id = ? AND id = ?", (rule.guild_id, rule.id)
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            latest = _row(row)
            if not latest.enabled:
                return None
            if expected_revision is not None and latest.revision != int(expected_revision):
                return None
            if (latest.threshold, latest.action, latest.duration_seconds) != (
                rule.threshold,
                rule.action,
                rule.duration_seconds,
            ):
                return None
            # 期間付きのルールでは、`plan()` から確保までの間に警告が期間外になり得る。同じ
            # トランザクションの中で同じ期間の警告数を SQL で数え直し、しきい値に届いて
            # いなければ確保しない（届いていれば数え直した件数を発動記録に残す）。
            count_sql = "SELECT COUNT(*) AS total FROM punishments WHERE guild_id = ? AND user_id = ? AND action = ?"
            count_params: list[object] = [rule.guild_id, int(user_id), moderation.ACTION_WARN]
            window = int(latest.window_days or 0)
            if window > 0:
                count_sql += " AND created_at >= ?"
                count_params.append(((datetime.now(UTC) - timedelta(days=window)).astimezone(UTC)).isoformat())
            cursor = await conn.execute(count_sql, tuple(count_params))
            counted = await cursor.fetchone()
            await cursor.close()
            warn_count = int(counted["total"]) if counted is not None else 0
            if warn_count < latest.threshold:
                return None
            # 古い `claimed`（処理が中断された回）は結果不明として確定させる（やり直さない）。
            await conn.execute(
                "UPDATE warn_rule_firings SET status = ?, reason = ?, updated_at = ? "
                "WHERE guild_id = ? AND rule_id = ? AND user_id = ? AND status = ? AND created_at < ?",
                (
                    STATUS_UNCERTAIN,
                    STALE_CLAIM_REASON,
                    now,
                    rule.guild_id,
                    rule.id,
                    int(user_id),
                    STATUS_CLAIMED,
                    cutoff,
                ),
            )
            cursor = await conn.execute(
                "SELECT status FROM warn_rule_firings WHERE guild_id = ? AND rule_id = ? AND user_id = ?",
                (rule.guild_id, rule.id, int(user_id)),
            )
            statuses = [str(item["status"]) for item in await cursor.fetchall()]
            await cursor.close()
            if any(status != STATUS_FAILED for status in statuses):
                return None
            if len(statuses) >= MAX_ATTEMPTS:
                return None
            cursor = await conn.execute(
                """
                INSERT INTO warn_rule_firings
                    (guild_id, rule_id, user_id, threshold, warn_count, action, duration_seconds,
                     status, reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    rule.guild_id,
                    rule.id,
                    int(user_id),
                    rule.threshold,
                    warn_count,
                    rule.action,
                    rule.duration_seconds,
                    STATUS_CLAIMED,
                    now,
                    now,
                ),
            )
            firing_id = int(cursor.lastrowid or 0)
            await cursor.close()
            return firing_id or None
    except sqlite3.IntegrityError:
        # 一意索引に阻まれた（同時に確保した）。処置はしない。
        return None


async def finish(db: Database, firing_id: int, *, status: str, reason: str = "", rule_id: int | None = None) -> bool:
    """確保した発動の結果を残す（`claimed` のままの行だけを更新する）。

    実行できたときは**その発動行の `rule_id`** のルールの発動回数と最終発動を進める
    （集計の対象は引数ではなく、確保した発動行から導出する）。`rule_id` を明示した場合は
    発動行の `rule_id` と一致するときだけ記録し、食い違えば `WarnRuleError` にして
    発動行の更新も集計の更新も行わない（別のルールへ誤って加算しない）。
    実行しなかった理由も残す（fail-closed の記録。次に同じ段階をやり直さない）。
    """
    if status not in FINAL_STATUSES:
        raise WarnRuleError("発動の結果は applied / skipped / failed / uncertain のいずれかです。")
    now = _now()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT rule_id FROM warn_rule_firings WHERE id = ? AND status = ?",
            (int(firing_id), STATUS_CLAIMED),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            # すでに結果が入っている・取消済み・存在しない（何度呼ばれても二重に数えない）。
            return False
        firing_rule_id = int(row["rule_id"])
        if rule_id is not None and int(rule_id) != firing_rule_id:
            # 確保した発動と別のルールを集計しようとしている。どちらも変えない。
            raise WarnRuleError("発動の記録とルールが一致しないため、結果を保存できません。")
        cursor = await conn.execute(
            "UPDATE warn_rule_firings SET status = ?, reason = ?, updated_at = ? WHERE id = ? AND status = ?",
            (status, clean_reason(reason), now, int(firing_id), STATUS_CLAIMED),
        )
        updated = bool(cursor.rowcount)
        await cursor.close()
        if updated and status == STATUS_APPLIED:
            await conn.execute(
                "UPDATE warn_rules SET fire_count = fire_count + 1, last_fired_at = ?, updated_at = ? WHERE id = ?",
                (now, now, firing_rule_id),
            )
    return updated


async def abandon(db: Database, firing_id: int) -> bool:
    """処置を行わないと決めた確保を取り消す（`claimed` の行だけを消す）。

    ドライランへの切替・ルールの OFF/変更のように、Discord に何も要求していない中断に使う。
    発動の記録を残さないので、次の警告で同じ段階をやり直せる（試行枠も消費しない）。

    すでに結果が入っている行・存在しない行は消さない（戻り値 `False`。記録を壊さない）。
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "DELETE FROM warn_rule_firings WHERE id = ? AND status = ?", (int(firing_id), STATUS_CLAIMED)
        )
        removed = bool(cursor.rowcount)
        await cursor.close()
    return removed


async def attempts_used(db: Database, guild_id: int, rule_id: int, user_id: int) -> int:
    """その段階を試した回数（`failed` を含む発動の行数）。

    「次の警告でやり直せるか」を応答で断定する前に使う（`MAX_ATTEMPTS` に達したら
    `claim()` はその段階を選ばないので、やり直すとは言えない）。
    """
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total FROM warn_rule_firings WHERE guild_id = ? AND rule_id = ? AND user_id = ?",
            (int(guild_id), int(rule_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["total"]) if row is not None else 0


async def recheck(db: Database, guild_id: int, rule: WarnRule) -> tuple[str | None, str, guild_settings.GuildSettings]:
    """処置 API を呼ぶ直前に、ドライランとルールを**同じ読み取り**で確かめる。

    戻り値は `(中止の種類, 理由, 設定のスナップショット)`。種類は `None`（続行）/ `"dry_run"`
    （ドライランへ切替）/ `"rule"`（ルールが OFF・削除・変更された）。

    設定とルールを別々に読むと、その間の変更（OFF を読んだ直後にドライランが ON に
    なった等）を見落とすので、`db.read()` 1 回の中で両方を読む（書き込みの commit と
    排他されるため、2 つの問い合わせが同じ状態を見る）。同じ読み取りで**管理者/除外ロールも
    読んで返す**ので、呼び出し側は取得済みのメンバーをその設定と突き合わせ直せる（設定を
    読んでから処置するまでの間に、Web で除外ロールが追加された場合を見落とさない）。

    成功（`(None, "", settings)`）は**その 1 件の処置開始を確定する**確定点（境界仕様）。確定のあとに
    設定が変わっても開始済みの 1 件は実行され得るが、次の `/warn` からは新しい設定が適用される。
    ここは読み取りだけで Discord API の I/O を伴わないため、ロックを保持したまま待つことはない。
    """
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM warn_rules WHERE guild_id = ? AND id = ?", (int(guild_id), int(rule.id))
        )
        rule_row = await cursor.fetchone()
        await cursor.close()
        # 保護判定（管理者/Mod ロール・除外ロール）に使う設定も、同じ読み取りの中で読む。
        settings = await guild_settings.get_settings(db, guild_id)
    if settings.dry_run:
        return "dry_run", "処置の直前にドライランへ切り替わったため、処置を行いませんでした。", settings
    if rule_row is None:
        return "rule", "処置の直前にルールが削除されたため、処置を行いませんでした。", settings
    latest = _row(rule_row)
    if not latest.enabled:
        return "rule", "処置の直前にルールが OFF になったため、処置を行いませんでした。", settings
    if latest.revision != rule.revision or (latest.threshold, latest.action, latest.duration_seconds) != (
        rule.threshold,
        rule.action,
        rule.duration_seconds,
    ):
        return "rule", "処置の直前にルールが変更されたため、処置を行いませんでした。", settings
    return None, "", settings


async def recent_firings(db: Database, guild_id: int, *, limit: int = 10) -> list[Firing]:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM warn_rule_firings WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
            (int(guild_id), clamp_limit(limit, default=10, maximum=50)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_firing_row(row) for row in rows]


async def firings_for_user(db: Database, guild_id: int, user_id: int, *, limit: int = 10) -> list[Firing]:
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT * FROM warn_rule_firings
            WHERE guild_id = ? AND user_id = ?
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (int(guild_id), int(user_id), clamp_limit(limit, default=10, maximum=50)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_firing_row(row) for row in rows]


def _change_int(value: object) -> int:
    """変更前後の値を、表示用に整数として読む（読めない値・真偽値は 0）。

    DB や Web から来た値は整数だが、`3600.0` のような小数や数字の文字列が混ざっても
    表示・監査の文面を壊さないようにする（`int("3600.0")` は失敗するので、整数として
    読めないときは `float` を経由する）。
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return 0
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return int(float(text))
    except (TypeError, ValueError, OverflowError):
        # `"inf"` / `"1e400"` は `float` になっても `int` にできない（`OverflowError`）。
        return 0


def describe_changes(rule: WarnRule, changes: dict[str, dict[str, object]]) -> list[str]:
    """画面・監査ログ用の変更点（日本語）。"""
    labels = {
        "threshold": "しきい値",
        "window_days": "対象期間",
        "action": "処置",
        "duration_seconds": "タイムアウトの長さ",
        "reason": "理由",
        "enabled": "状態",
    }
    lines: list[str] = []
    for key, change in changes.items():
        before, after = change.get("old"), change.get("new")
        if key == "enabled":
            lines.append(f"{labels[key]}: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}")
        elif key == "action":
            lines.append(
                f"{labels[key]}: {ACTION_LABELS.get(str(before), before)} → {ACTION_LABELS.get(str(after), after)}"
            )
        elif key == "duration_seconds":
            lines.append(
                f"{labels[key]}: {format_duration(_change_int(before)) or 'なし'}"
                f" → {format_duration(_change_int(after)) or 'なし'}"
            )
        elif key == "window_days":
            lines.append(
                f"{labels[key]}: {'全期間' if _change_int(before) == 0 else f'直近 {before} 日'}"
                f" → {'全期間' if _change_int(after) == 0 else f'直近 {after} 日'}"
            )
        elif key == "threshold":
            lines.append(f"{labels[key]}: {before} 回 → {after} 回")
        else:
            lines.append(f"{labels[key]}: 変更")
    return lines
