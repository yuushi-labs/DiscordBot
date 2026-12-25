"""チケット（サポート問い合わせ）のパネルとチケット状態を扱う。

Discord のチャンネル作成・権限設定は `cogs/tickets/`。ここでは
「パネルの設定」「誰がどのチャンネルで開いているか」「連番」を SQLite に保存する。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice

from services import dashboard, timeutil
from services.database import Database
from services.revision import RevisionConflict

logger = logging.getLogger(__name__)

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

# 自動クローズ（無反応）の設定範囲。既定は OFF（ギルド単位の opt-in）。
# 無反応とみなす時間・事前通知から閉じるまでの猶予は、どちらも 1〜720 時間に丸める。
AUTOCLOSE_MIN_HOURS = 1
AUTOCLOSE_MAX_HOURS = 720
DEFAULT_AUTOCLOSE_INACTIVITY_HOURS = 48
DEFAULT_AUTOCLOSE_GRACE_HOURS = 24
# 1 回の定期処理で扱う対象の上限（起動直後などにまとめて処理しない）。
AUTOCLOSE_BATCH_LIMIT = 50
# スキップしたチケットを次の確認まで待たせる時間（同じチケットが毎周期で枠を埋めない）。
AUTOCLOSE_SKIP_RETRY_MINUTES = 30
# 自動クローズの終了処理（closing）を予約したまま放置されたときの期限。
AUTOCLOSE_CLAIM_TTL_MINUTES = 10

# チケット事前フォーム（作成前の質問）。Discord の Modal は TextInput を最大 5 個まで持てる。
MAX_FORM_QUESTIONS = 5
MAX_FORM_LABEL = 45
MAX_FORM_PLACEHOLDER = 100
FORM_STYLES: tuple[str, ...] = ("short", "paragraph")
# TextInput の文字数上限は形式ごとに違う（短文 = 単一行・長文 = 複数行）。
FORM_MAX_LENGTH_LIMIT: dict[str, int] = {"short": 256, "paragraph": 4000}
FORM_MAX_LENGTH_DEFAULT: dict[str, int] = {"short": 200, "paragraph": 1000}
MIN_FORM_MAX_LENGTH = 1
# Embed 1 つに並べる回答の合計文字数の目安（Discord の Embed 合計 6000 文字を超えないようにする）。
FORM_ANSWER_VALUE_LIMIT = 1024
FORM_ANSWER_TOTAL_LIMIT = 5200

# Web ダッシュボードからの返信（Staff 代理送信）。
WEB_REPLY_MAX_LENGTH = 1800
WEB_REPLY_STAFF_NAME_LIMIT = 50
# 同じ人の連続投稿を止める（Bot 側・Web 側の両方で同じ値を使う）。
WEB_REPLY_MIN_INTERVAL_SECONDS = 3.0
WEB_REPLY_MAX_PER_WINDOW = 5
WEB_REPLY_WINDOW_SECONDS = 60.0
# Web のチケット一覧に一度に並べる対応中チケットの数。
MAX_LISTED_OPEN_TICKETS = 50


@dataclass(slots=True)
class TicketFormQuestion:
    """チケットを作成する前に Modal で尋ねる 1 問。"""

    label: str
    style: str = "short"
    required: bool = True
    max_length: int = FORM_MAX_LENGTH_DEFAULT["short"]
    placeholder: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "style": self.style,
            "required": self.required,
            "max_length": self.max_length,
            "placeholder": self.placeholder,
        }


@dataclass(slots=True)
class TicketFormAnswer:
    """事前フォームの回答 1 件（チケットの初回 Embed と Transcript にだけ出す）。"""

    label: str
    answer: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"label": self.label, "answer": self.answer}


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
    # チケットを作成する前の質問（空なら質問なし＝従来どおりすぐ作成）。
    form_questions: list[TicketFormQuestion] = field(default_factory=list)
    # 設定を変更するたびに +1 する楽観ロックの世代。
    revision: int = 0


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
    # 最後に誰か（作成者・スタッフ）がメッセージを送った時刻。
    last_activity_at: str | None = None
    # 自動クローズの事前通知を送った時刻（活動があればリセットする）。
    autoclose_warned_at: str | None = None
    # 自動クローズの進行状態（'' / closing / pending_delete）と終了処理の予約時刻。
    autoclose_state: str = ""
    autoclose_claimed_at: str | None = None
    # スキップ後の再試行時刻。
    autoclose_retry_at: str | None = None
    # 事前フォームの回答（作成時に回答が無ければ空）。
    form_answers: list[TicketFormAnswer] = field(default_factory=list)


@dataclass(slots=True)
class TicketAutocloseSettings:
    """ギルドごとのチケット自動クローズ設定（既定は OFF）。"""

    guild_id: int
    enabled: bool = False
    inactivity_hours: int = DEFAULT_AUTOCLOSE_INACTIVITY_HOURS
    grace_hours: int = DEFAULT_AUTOCLOSE_GRACE_HOURS
    revision: int = 0
    updated_at: str = ""
    updated_by: int | None = None


@dataclass(slots=True)
class AutocloseCandidate:
    """自動クローズの対象（`warn` = 事前通知、`close` = 閉じる）。"""

    ticket: Ticket
    settings: TicketAutocloseSettings
    action: str


@dataclass(slots=True)
class TicketWebReplySettings:
    """ギルドごとの Web 返信設定（既定は OFF の opt-in）。"""

    guild_id: int
    enabled: bool = False
    revision: int = 0
    updated_at: str = ""
    updated_by: int | None = None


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
    keys = set(row.keys()) if hasattr(row, "keys") else set()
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
        form_questions=_parse_form_questions(row["form_questions"] if "form_questions" in keys else "[]"),
        revision=int(row["revision"] or 0) if "revision" in keys else 0,
    )


def _ticket_row(row) -> Ticket:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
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
        last_activity_at=row["last_activity_at"],
        autoclose_warned_at=row["autoclose_warned_at"],
        autoclose_state=str(row["autoclose_state"] or ""),
        autoclose_claimed_at=row["autoclose_claimed_at"],
        autoclose_retry_at=row["autoclose_retry_at"],
        form_answers=_parse_form_answers(row["form_answers"] if "form_answers" in keys else "[]"),
    )


def _autoclose_range_message(label: str) -> str:
    return f"{label}は {AUTOCLOSE_MIN_HOURS}〜{AUTOCLOSE_MAX_HOURS} 時間の数字で指定してください。"


def parse_autoclose_hours(value: object, *, default: int, label: str = "時間") -> int:
    """入力（1〜720 時間）を検証して範囲内に丸める。空・`None` は `default`。

    数値でない値は `ValueError` にして、既定値へ黙って読み替えない（設定が別の値に化けないように）。
    範囲外の数値（0・9999 など）は最小〜最大へクランプする。
    """
    if value is None:
        return default
    if isinstance(value, str) and not value.strip():
        return default
    if isinstance(value, bool):
        raise ValueError(_autoclose_range_message(label))
    try:
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError
            hours = int(value)
        elif isinstance(value, int):
            hours = value
        else:
            hours = int(str(value).strip())
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(_autoclose_range_message(label)) from error
    return max(AUTOCLOSE_MIN_HOURS, min(hours, AUTOCLOSE_MAX_HOURS))


def clamp_autoclose_hours(value: object, *, default: int) -> int:
    """保存値・外からの値用のクランプ（解釈できない壊れた値は `default` に戻す）。"""
    try:
        return parse_autoclose_hours(value, default=default)
    except ValueError:
        return default


def _autoclose_row(row) -> TicketAutocloseSettings:
    return TicketAutocloseSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(int(row["enabled"] or 0)),
        inactivity_hours=clamp_autoclose_hours(row["inactivity_hours"], default=DEFAULT_AUTOCLOSE_INACTIVITY_HOURS),
        grace_hours=clamp_autoclose_hours(row["grace_hours"], default=DEFAULT_AUTOCLOSE_GRACE_HOURS),
        revision=int(row["revision"] or 0),
        updated_at=str(row["updated_at"] or ""),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


async def get_autoclose_settings(db: Database, guild_id: int) -> TicketAutocloseSettings:
    """ギルドの自動クローズ設定（未保存なら既定 = OFF の設定を返す）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM ticket_autoclose_settings WHERE guild_id = ?",
            (int(guild_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _autoclose_row(row) if row else TicketAutocloseSettings(guild_id=int(guild_id))


async def update_autoclose_settings(
    db: Database,
    guild_id: int,
    *,
    enabled: bool | None = None,
    inactivity_hours: int | str | float | None = None,
    grace_hours: int | str | float | None = None,
    expect_revision: int | None = None,
    updated_by: int | None = None,
    audit: dict[str, object] | None = None,
) -> TicketAutocloseSettings:
    """自動クローズ設定を保存する（渡した項目だけ変更・時間は 1〜720 に丸める）。

    `expect_revision` を渡すと、読み込んだ時点の revision と違うときは `RevisionConflict` にして
    上書きしない（Web の同時編集対策）。`audit` を渡すと同じトランザクションで監査ログに 1 件残す。
    """
    async with db.transaction() as conn:
        current = await get_autoclose_settings(db, guild_id)
        if expect_revision is not None and int(expect_revision) != current.revision:
            raise RevisionConflict(
                "他の操作で自動クローズの設定が変更されました。最新の内容を確認して、もう一度保存してください。"
            )
        new_enabled = current.enabled if enabled is None else bool(enabled)
        new_inactivity = parse_autoclose_hours(
            inactivity_hours, default=current.inactivity_hours, label="無反応とみなす時間"
        )
        new_grace = parse_autoclose_hours(grace_hours, default=current.grace_hours, label="猶予時間")
        before = {
            "enabled": current.enabled,
            "inactivity_hours": current.inactivity_hours,
            "grace_hours": current.grace_hours,
        }
        after = {"enabled": new_enabled, "inactivity_hours": new_inactivity, "grace_hours": new_grace}
        new = TicketAutocloseSettings(
            guild_id=int(guild_id),
            enabled=new_enabled,
            inactivity_hours=new_inactivity,
            grace_hours=new_grace,
            revision=current.revision + 1,
            updated_at=_now(),
            updated_by=updated_by if updated_by is not None else current.updated_by,
        )
        await conn.execute(
            """
            INSERT INTO ticket_autoclose_settings
                (guild_id, enabled, inactivity_hours, grace_hours, revision, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                inactivity_hours = excluded.inactivity_hours,
                grace_hours = excluded.grace_hours,
                revision = excluded.revision,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                new.guild_id,
                int(new.enabled),
                new.inactivity_hours,
                new.grace_hours,
                new.revision,
                new.updated_at,
                new.updated_by,
            ),
        )
        if audit is not None:
            # before / changes はトランザクション内で確かめた値から作る（同時編集で古い値を書かない）。
            detail = dict(dashboard.audit_detail(audit))
            detail["before"] = before
            detail["changes"] = {key: value for key, value in after.items() if before[key] != value}
            await dashboard.record_with_conn(
                conn,
                guild_id=int(guild_id),
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "ticket.autoclose"),
                detail=detail,
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return new


def _web_reply_row(row) -> TicketWebReplySettings:
    return TicketWebReplySettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(int(row["enabled"] or 0)),
        revision=int(row["revision"] or 0),
        updated_at=str(row["updated_at"] or ""),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


async def get_web_reply_settings(db: Database, guild_id: int) -> TicketWebReplySettings:
    """ギルドの Web 返信設定（未保存なら既定 = OFF の設定を返す）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM ticket_web_reply_settings WHERE guild_id = ?",
            (int(guild_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _web_reply_row(row) if row else TicketWebReplySettings(guild_id=int(guild_id))


async def update_web_reply_settings(
    db: Database,
    guild_id: int,
    *,
    enabled: bool | None = None,
    expect_revision: int | None = None,
    updated_by: int | None = None,
    audit: dict[str, object] | None = None,
) -> TicketWebReplySettings:
    """Web 返信の ON/OFF を保存する（`expect_revision` 不一致は `RevisionConflict`）。

    `audit` を渡すと同じトランザクションで監査ログに 1 件残す（before / changes はトランザクション内の確定値）。
    """
    async with db.transaction() as conn:
        current = await get_web_reply_settings(db, guild_id)
        if expect_revision is not None and int(expect_revision) != current.revision:
            raise RevisionConflict(
                "他の操作で Web 返信の設定が変更されました。最新の内容を確認して、もう一度保存してください。"
            )
        new_enabled = current.enabled if enabled is None else bool(enabled)
        before = {"enabled": current.enabled}
        new = TicketWebReplySettings(
            guild_id=int(guild_id),
            enabled=new_enabled,
            revision=current.revision + 1,
            updated_at=_now(),
            updated_by=updated_by if updated_by is not None else current.updated_by,
        )
        await conn.execute(
            """
            INSERT INTO ticket_web_reply_settings (guild_id, enabled, revision, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                revision = excluded.revision,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (new.guild_id, int(new.enabled), new.revision, new.updated_at, new.updated_by),
        )
        if audit is not None:
            detail = dict(dashboard.audit_detail(audit))
            detail["before"] = before
            detail["changes"] = {"enabled": new_enabled} if new_enabled != current.enabled else {}
            await dashboard.record_with_conn(
                conn,
                guild_id=int(guild_id),
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "ticket.web_reply_settings"),
                detail=detail,
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return new


def clean_web_reply_body(body: object) -> str:
    """Web からの返信本文を整える（空は `ValueError`、改行をそろえ、制御文字を除き、1,800 文字にクランプ）。"""
    value = _normalize_answer_text(body)
    if not value:
        raise ValueError("返信内容を入力してください。")
    if len(value) > WEB_REPLY_MAX_LENGTH:
        value = value[:WEB_REPLY_MAX_LENGTH]
    return value


def clean_staff_name(name: object) -> str:
    """Web 返信に添えるスタッフ表示名を整える（空なら「スタッフ」、50 文字まで）。"""
    value = " ".join(str(name or "").split())
    return value[:WEB_REPLY_STAFF_NAME_LIMIT] or "スタッフ"


def web_reply_content(actor_name: object, body: str) -> str:
    """チケットチャンネルに送る Web 返信の本文（送信者の表示名を明示し、Discord の 2,000 文字制限に収める）。"""
    name = _escape_markdown(clean_staff_name(actor_name))
    text = clean_web_reply_body(body)
    return f"💬 **{name}**（Web ダッシュボード）\n{text}"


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


def _clip_text(text: object, limit: int) -> str:
    """Embed の 1 項目に収まるよう切り詰める（制限が 1 未満なら空にする）。"""
    value = str(text or "")
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    if limit == 1:
        return "…"
    return value[: limit - 1] + "…"


def clamp_form_max_length(value: object, style: str = "short") -> int:
    """事前フォームの 1 問の文字数上限を、形式ごとの範囲（1〜256 / 1〜4000）に丸める。

    空・数値にならない値は形式ごとの既定値に戻す（設定が別の値に化けないように）。
    範囲外の数値は上限・下限へクランプする。
    """
    cap = FORM_MAX_LENGTH_LIMIT.get(style, FORM_MAX_LENGTH_LIMIT["short"])
    default = FORM_MAX_LENGTH_DEFAULT.get(style, FORM_MAX_LENGTH_DEFAULT["short"])
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        return default
    try:
        if isinstance(value, float):
            if not value.is_integer():
                return default
            number = int(value)
        elif isinstance(value, int):
            number = value
        else:
            number = int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return default
    return max(MIN_FORM_MAX_LENGTH, min(number, cap))


def clean_form_style(style: object) -> str:
    """質問の形式（`short` / `paragraph`）を検証する。"""
    value = str(style or "short").strip().lower()
    if value not in FORM_STYLES:
        raise ValueError("質問の形式は short（短文）か paragraph（長文）を指定してください。")
    return value


def clean_form_question(raw: Mapping[str, object]) -> TicketFormQuestion:
    """事前フォームの質問 1 問を検証・クランプする（Discord の TextInput 制約に合わせる）。"""
    label = " ".join(str(raw.get("label") or "").split())
    if not label:
        raise ValueError("質問文を入力してください。")
    if len(label) > MAX_FORM_LABEL:
        raise ValueError(f"質問文は {MAX_FORM_LABEL} 文字以内にしてください。")
    style = clean_form_style(raw.get("style"))
    required_raw = raw.get("required", True)
    if isinstance(required_raw, str):
        required = required_raw.strip().lower() not in {"", "0", "false", "off", "no"}
    else:
        required = bool(required_raw)
    max_length = clamp_form_max_length(raw.get("max_length"), style)
    placeholder = " ".join(str(raw.get("placeholder") or "").split())
    if len(placeholder) > MAX_FORM_PLACEHOLDER:
        placeholder = placeholder[:MAX_FORM_PLACEHOLDER]
    return TicketFormQuestion(
        label=label,
        style=style,
        required=required,
        max_length=max_length,
        placeholder=placeholder,
    )


def clean_form_questions(items: Iterable[Mapping[str, object] | TicketFormQuestion] | None) -> list[TicketFormQuestion]:
    """事前フォームの質問一覧を検証する（最大 5 問・各問の制約は `clean_form_question` と同じ）。"""
    result: list[TicketFormQuestion] = []
    for item in items or []:
        if isinstance(item, TicketFormQuestion):
            result.append(clean_form_question(item.to_dict()))
        else:
            result.append(clean_form_question(item))
        if len(result) > MAX_FORM_QUESTIONS:
            raise ValueError(f"事前フォームの質問は {MAX_FORM_QUESTIONS} 問までです。")
    return result


def form_questions_json(questions: Iterable[TicketFormQuestion]) -> str:
    """質問一覧を DB に保存する JSON 文字列にする。"""
    return json.dumps([question.to_dict() for question in questions], ensure_ascii=False)


def _parse_form_questions(raw: object) -> list[TicketFormQuestion]:
    """DB に保存された質問 JSON を読む（壊れた項目は読み飛ばし、例外を投げない）。"""
    try:
        values = json.loads(str(raw or "[]"))
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    questions: list[TicketFormQuestion] = []
    for value in values[:MAX_FORM_QUESTIONS]:
        if not isinstance(value, Mapping):
            continue
        try:
            questions.append(clean_form_question(value))
        except ValueError:
            continue
    return questions


def form_question_lines(questions: Iterable[TicketFormQuestion], *, limit: int = 1000) -> str:
    """プレビュー・一覧に出す質問の箇条書き（`1. 質問文（長文・任意・上限 1000 文字）`）。"""
    lines: list[str] = []
    for index, question in enumerate(questions, start=1):
        style = "長文" if question.style == "paragraph" else "短文"
        required = "必須" if question.required else "任意"
        lines.append(f"{index}. {question.label}（{style}・{required}・上限 {question.max_length} 文字）")
    return _clip_text("\n".join(lines), limit)


def _normalize_answer_text(value: object) -> str:
    """回答の改行をそろえ、制御文字を除く（NUL や端末制御文字を保存・表示しない）。"""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text.strip()


def clean_form_answers(questions: Iterable[TicketFormQuestion], values: Iterable[object]) -> list[TicketFormAnswer]:
    """事前フォームの回答を検証する（必須の空回答は `ValueError`、長さは質問の上限にクランプ）。

    Discord の Modal は `required` と `max_length` を強制するが、サーバー側でも必ず再検証する。
    """
    answer_values = list(values)
    answers: list[TicketFormAnswer] = []
    for index, question in enumerate(questions):
        raw = answer_values[index] if index < len(answer_values) else ""
        text = _normalize_answer_text(raw)
        if len(text) > question.max_length:
            text = text[: question.max_length]
        if question.required and not text:
            raise ValueError(f"「{question.label}」は必須です。入力してください。")
        answers.append(TicketFormAnswer(label=question.label, answer=text))
    return answers


def form_answers_json(answers: Iterable[TicketFormAnswer]) -> str:
    """回答一覧を DB に保存する JSON 文字列にする。"""
    return json.dumps([answer.to_dict() for answer in answers], ensure_ascii=False)


def _parse_form_answers(raw: object) -> list[TicketFormAnswer]:
    """DB に保存された回答 JSON を読む（壊れた項目は読み飛ばす）。"""
    try:
        values = json.loads(str(raw or "[]"))
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    answers: list[TicketFormAnswer] = []
    for value in values[:MAX_FORM_QUESTIONS]:
        if not isinstance(value, Mapping):
            continue
        label = " ".join(str(value.get("label") or "").split())[:MAX_FORM_LABEL]
        if not label:
            continue
        answer = _normalize_answer_text(value.get("answer"))
        if len(answer) > FORM_MAX_LENGTH_LIMIT["paragraph"]:
            answer = answer[: FORM_MAX_LENGTH_LIMIT["paragraph"]]
        answers.append(TicketFormAnswer(label=label, answer=answer))
    return answers


def form_answer_fields(
    answers: Iterable[TicketFormAnswer],
    *,
    value_limit: int = FORM_ANSWER_VALUE_LIMIT,
    total_limit: int = FORM_ANSWER_TOTAL_LIMIT,
) -> list[tuple[str, str]]:
    """回答を Embed のフィールド `(名前, 値)` に組み立てる（合計文字数を超えないよう切り詰める）。

    Embed のフィールドは名前 256 文字・値 1024 文字、Embed 全体で 6000 文字まで。
    5 問すべてが長文でも上限を超えないよう、残りの文字数から 1 問ずつ切り詰める。
    """
    collected = list(answers)
    fields: list[tuple[str, str]] = []
    budget = max(0, int(total_limit))
    for index, answer in enumerate(collected):
        name = _clip_text(answer.label or "質問", 256) or "質問"
        if budget - len(name) < 80:
            remaining = len(collected) - index
            fields.append(("ほか", f"残り {remaining} 問は文字数の上限のため省略しました。"))
            break
        value = answer.answer.strip() or "（未回答）"
        allow = max(10, min(value_limit, budget - len(name) - 16))
        value = _clip_text(value, allow)
        fields.append((name, value))
        budget -= len(name) + len(value) + 8
    return fields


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
    form_questions: Iterable[Mapping[str, object] | TicketFormQuestion] | None = None,
) -> TicketPanel:
    panel = TicketPanel(
        message_id=int(message_id),
        guild_id=int(guild_id),
        channel_id=int(channel_id),
        category_id=int(category_id) if category_id is not None else None,
        support_role_ids=normalize_support_roles(support_role_ids or []),
        title=clean_title(title),
        description=clean_description(description),
        form_questions=clean_form_questions(form_questions),
        created_at=_now(),
    )
    await db.write(
        """
        INSERT INTO ticket_panels
            (message_id, guild_id, channel_id, category_id, support_role_ids, title, description, counter,
             created_at, form_questions, revision)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0)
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
            form_questions_json(panel.form_questions),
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
    form_questions: Iterable[Mapping[str, object] | TicketFormQuestion] | None = None,
    expect_revision: int | None = None,
    audit: dict[str, object] | None = None,
) -> TicketPanel | None:
    """パネルのタイトル・説明文・サポートロール・事前フォームの質問を編集する（渡した項目だけ変える）。

    `guild_id` のギルドのパネルだけを対象にし、存在しない・別ギルドなら `None`（何も書かない）。
    `expect_support_role_ids` は**ロールを変えるときも**渡せる（検証に使った一覧＝読み取った
    時点の値）。`expect_revision` はパネルの世代で、トランザクション内の最新値と違っていたら
    `RevisionConflict` にする（Web とコマンドの同時編集を検知する）。
    `audit` を渡すと、同じトランザクションで監査ログ（`dashboard_audit_logs`）に 1 件残す。
    """
    async with db.transaction() as conn:
        panel = await get_panel(db, message_id)
        if panel is None or panel.guild_id != int(guild_id):
            return None
        if expect_revision is not None and int(expect_revision) != panel.revision:
            raise RevisionConflict(
                "他の操作でチケットパネルが変更されました。画面を再読み込みしてから、もう一度保存してください。"
            )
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
        if form_questions is not None:
            panel.form_questions = clean_form_questions(form_questions)
        panel.revision += 1
        await conn.execute(
            "UPDATE ticket_panels SET title = ?, description = ?, support_role_ids = ?, "
            "form_questions = ?, revision = ? WHERE message_id = ? AND guild_id = ?",
            (
                panel.title,
                panel.description,
                json.dumps(panel.support_role_ids),
                form_questions_json(panel.form_questions),
                panel.revision,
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


async def open_ticket(
    db: Database,
    *,
    guild_id: int,
    channel_id: int,
    user_id: int,
    form_answers: Iterable[TicketFormAnswer] | None = None,
) -> Ticket | None:
    """チケットを開く。同じサーバーで既に開いているチケットがあれば `None`。

    `form_answers` は事前フォームの回答（無ければ空）。回答はチケット（非公開チャンネル）の
    中だけで使う前提で DB に保存する。
    """
    answers = list(form_answers or [])
    async with db.transaction() as conn:
        existing = await get_open_by_user(db, guild_id, user_id)
        if existing is not None:
            return None
        created = _now()
        try:
            cursor = await conn.execute(
                """
                INSERT INTO tickets (guild_id, channel_id, user_id, status, created_at, last_activity_at, form_answers)
                VALUES (?, ?, ?, 'open', ?, ?, ?)
                """,
                (
                    int(guild_id),
                    int(channel_id),
                    int(user_id),
                    created,
                    created,
                    form_answers_json(answers),
                ),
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
        last_activity_at=created,
        form_answers=answers,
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


async def get_ticket_by_id(db: Database, ticket_id: int) -> Ticket | None:
    """チケット ID で 1 件引く（Web の返信・表示用。別ギルドの判定は呼び出し側で行う）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM tickets WHERE id = ?", (int(ticket_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _ticket_row(row) if row else None


async def list_open_tickets(db: Database, guild_id: int, *, limit: int = MAX_LISTED_OPEN_TICKETS) -> list[Ticket]:
    """ギルドで対応中のチケットを、最近活動した順に返す（Web の返信一覧用）。"""
    safe_limit = max(1, min(int(limit), MAX_LISTED_OPEN_TICKETS))
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM tickets WHERE guild_id = ? AND status = 'open' "
            "ORDER BY COALESCE(last_activity_at, created_at) DESC, id DESC LIMIT ?",
            (int(guild_id), safe_limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_ticket_row(row) for row in rows]


async def close_ticket(
    db: Database,
    channel_id: int,
    closed_by: int | None,
    *,
    audit: dict[str, object] | None = None,
) -> Ticket | None:
    """開いているチケットを閉じる。すでに閉じている・自動クローズで終了処理中なら `None`。

    `closed_by=None` は自動クローズ（実行者なし）として記録する。`audit` を渡すと
    同じトランザクションで監査ログに 1 件残す。
    """
    async with db.transaction() as conn:
        ticket = await get_by_channel(db, channel_id)
        if ticket is None or ticket.status != "open" or ticket.autoclose_state == "closing":
            return None
        closed_at = _now()
        closer = int(closed_by) if closed_by is not None else None
        cursor = await conn.execute(
            "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = ?, "
            "autoclose_state = '', autoclose_claimed_at = NULL, autoclose_retry_at = NULL "
            "WHERE id = ? AND status = 'open' AND autoclose_state = ''",
            (closed_at, closer, ticket.id),
        )
        updated = cursor.rowcount > 0
        await cursor.close()
        if not updated:
            return None
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=ticket.guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "ticket.autoclose.closed"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return Ticket(
        id=ticket.id,
        guild_id=ticket.guild_id,
        channel_id=ticket.channel_id,
        user_id=ticket.user_id,
        status="closed",
        created_at=ticket.created_at,
        closed_at=closed_at,
        closed_by=closer,
        claimed_by=ticket.claimed_by,
        claimed_at=ticket.claimed_at,
        last_activity_at=ticket.last_activity_at,
        autoclose_warned_at=ticket.autoclose_warned_at,
    )


async def close_missing_channel(db: Database, channel_id: int) -> bool:
    """Discord 側で削除されたチケットの行を閉じる（作成者が新しいチケットを開けるようにする）。"""
    updated = await db.write(
        "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = NULL, "
        "autoclose_state = '', autoclose_claimed_at = NULL, autoclose_retry_at = NULL "
        "WHERE channel_id = ? AND status = 'open'",
        (_now(), int(channel_id)),
    )
    return bool(updated)


async def open_ticket_channels(db: Database) -> list[int]:
    """開いているチケットのチャンネル ID 一覧（活動監視のキャッシュ復元用）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT channel_id FROM tickets WHERE status = 'open' ORDER BY id ASC")
        rows = await cursor.fetchall()
        await cursor.close()
    return [int(row["channel_id"]) for row in rows]


async def touch_activity(db: Database, channel_id: int, *, at: str | None = None) -> bool:
    """チケットチャンネルにメッセージが送られたので最終活動時刻を更新し、事前通知を解除する。

    自動クローズの終了処理（closing）中なら予約も解除する（収集中の返信で閉じない）。
    """
    updated = await db.write(
        "UPDATE tickets SET last_activity_at = ?, autoclose_warned_at = NULL, "
        "autoclose_state = '', autoclose_claimed_at = NULL, autoclose_retry_at = NULL "
        "WHERE channel_id = ? AND status = 'open'",
        (at or _now(), int(channel_id)),
    )
    return bool(updated)


async def mark_autoclose_warned(
    db: Database,
    channel_id: int,
    *,
    at: str | None = None,
    expected_activity: str | None = None,
    audit: dict[str, object] | None = None,
) -> bool:
    """事前通知を送った印を付ける（通知中に活動があった場合は付けない）。

    `expected_activity` を渡すと、最後の活動時刻（`COALESCE(last_activity_at, created_at)`）が
    一致するときだけ書く。通知を送っている間にメッセージが来たときに、通知済みの印だけで
    猶予後のクローズへ進んでしまうのを防ぐ。
    """
    sql = (
        "UPDATE tickets SET autoclose_warned_at = ?, autoclose_retry_at = NULL "
        "WHERE channel_id = ? AND status = 'open' AND autoclose_warned_at IS NULL AND autoclose_state = ''"
    )
    params: list[object] = [at or _now(), int(channel_id)]
    if expected_activity is not None:
        sql += " AND COALESCE(last_activity_at, created_at) = ?"
        params.append(expected_activity)
    sql += " RETURNING guild_id"
    async with db.transaction() as conn:
        cursor = await conn.execute(sql, tuple(params))
        row = await cursor.fetchone()
        await cursor.close()
        updated = row is not None
        if row is not None and audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=int(row[0]),
                actor=str(audit.get("actor") or "Moriq（自動クローズ）"),
                action=str(audit.get("action") or "ticket.autoclose.warned"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return updated


async def claim_autoclose_close(
    db: Database,
    channel_id: int,
    *,
    claim_token: str,
    expected_warned_at: str | None,
    expected_activity: str | None,
) -> bool:
    """自動クローズの終了処理を 1 回だけ予約する（活動・無効化・手動終了があれば失敗）。

    手動の「チケットを閉じる」（`close_ticket`）は `autoclose_state = 'closing'` の行を閉じられない
    ため、手動と自動で会話ログを二重に送らない。
    """
    if not expected_warned_at or not expected_activity:
        return False
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE tickets SET autoclose_state = 'closing', autoclose_claimed_at = ?
            WHERE channel_id = ? AND status = 'open' AND autoclose_state = ''
              AND autoclose_warned_at = ?
              AND COALESCE(last_activity_at, created_at) = ?
              AND EXISTS (
                  SELECT 1 FROM ticket_autoclose_settings s
                  WHERE s.guild_id = tickets.guild_id AND s.enabled = 1
              )
            RETURNING id
            """,
            (claim_token, int(channel_id), expected_warned_at, expected_activity),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def release_autoclose_claim(db: Database, channel_id: int, *, claim_token: str) -> bool:
    """自分が取った終了処理の予約を解除する（会話ログの保存に失敗したとき等）。"""
    updated = await db.write(
        "UPDATE tickets SET autoclose_state = '', autoclose_claimed_at = NULL "
        "WHERE channel_id = ? AND status = 'open' AND autoclose_state = 'closing' "
        "AND autoclose_claimed_at = ?",
        (int(channel_id), claim_token),
    )
    return bool(updated)


async def finish_autoclose_close(
    db: Database,
    channel_id: int,
    *,
    claim_token: str,
    closed_by: int | None,
    audit: dict[str, object] | None = None,
) -> Ticket | None:
    """予約した自動クローズを確定する（予約後に活動・無効化があれば閉じない）。

    成功すると状態は `pending_delete`（チャンネル削除待ち）になり、削除に失敗しても次の周期で
    会話ログを再送せずに削除だけ再試行できる。
    """
    async with db.transaction() as conn:
        ticket = await get_by_channel(db, channel_id)
        if ticket is None:
            return None
        if ticket.status != "open" or ticket.autoclose_state != "closing" or ticket.autoclose_claimed_at != claim_token:
            return None
        cursor = await conn.execute(
            "SELECT enabled FROM ticket_autoclose_settings WHERE guild_id = ?", (ticket.guild_id,)
        )
        settings_row = await cursor.fetchone()
        await cursor.close()
        if settings_row is None or not int(settings_row["enabled"]):
            await conn.execute(
                "UPDATE tickets SET autoclose_state = '', autoclose_claimed_at = NULL WHERE id = ?",
                (ticket.id,),
            )
            return None
        closed_at = _now()
        closer = int(closed_by) if closed_by is not None else None
        cursor = await conn.execute(
            "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = ?, "
            "autoclose_state = 'pending_delete', autoclose_claimed_at = NULL, autoclose_retry_at = NULL "
            "WHERE id = ? AND status = 'open' AND autoclose_state = 'closing' AND autoclose_claimed_at = ?",
            (closed_at, closer, ticket.id, claim_token),
        )
        updated = cursor.rowcount > 0
        await cursor.close()
        if not updated:
            return None
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=ticket.guild_id,
                actor=str(audit.get("actor") or "Moriq（自動クローズ）"),
                action=str(audit.get("action") or "ticket.autoclose.closed"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
    return Ticket(
        id=ticket.id,
        guild_id=ticket.guild_id,
        channel_id=ticket.channel_id,
        user_id=ticket.user_id,
        status="closed",
        created_at=ticket.created_at,
        closed_at=closed_at,
        closed_by=closer,
        claimed_by=ticket.claimed_by,
        claimed_at=ticket.claimed_at,
        last_activity_at=ticket.last_activity_at,
        autoclose_warned_at=ticket.autoclose_warned_at,
        autoclose_state="pending_delete",
    )


async def finish_autoclose_delete(db: Database, channel_id: int) -> bool:
    """チャンネル削除待ち（`pending_delete`）の印を消す（削除できた・もう無いとき）。"""
    updated = await db.write(
        "UPDATE tickets SET autoclose_state = '', autoclose_claimed_at = NULL "
        "WHERE channel_id = ? AND autoclose_state = 'pending_delete'",
        (int(channel_id),),
    )
    return bool(updated)


async def defer_autoclose(db: Database, channel_id: int, *, until: str) -> bool:
    """スキップしたチケットの次の確認まで待たせる（同じチケットが毎周期で枠を埋めない）。"""
    updated = await db.write(
        "UPDATE tickets SET autoclose_retry_at = ? "
        "WHERE channel_id = ? AND (status = 'open' OR autoclose_state = 'pending_delete')",
        (until, int(channel_id)),
    )
    return bool(updated)


async def autoclose_due(
    db: Database,
    *,
    now: datetime | str | None = None,
    limit: int = AUTOCLOSE_BATCH_LIMIT,
) -> list[AutocloseCandidate]:
    """自動クローズの対象（事前通知・猶予後のクローズ・削除待ちの再試行）を返す。

    ギルド単位の設定が ON の開いているチケットだけが対象。時刻は UTC の aware datetime に
    直して比較し、壊れた時刻のチケットは勝手に閉じず・再通知もしない（安全側）。
    対象は SQL で期限を絞り込んで上限件数だけ読む（全件を Python に読み込まない）。
    """
    current = timeutil.parse_datetime(now) if now is not None else datetime.now(UTC)
    if current is None:
        current = datetime.now(UTC)
    now_iso = current.isoformat()
    safe_limit = max(1, min(int(limit), 200))
    async with db.transaction() as conn:
        # 終了処理（closing）のまま放置された予約を戻す（プロセスが落ちた場合の復帰）。
        cursor = await conn.execute(
            "SELECT id, autoclose_claimed_at FROM tickets WHERE status = 'open' AND autoclose_state = 'closing'"
        )
        claims = await cursor.fetchall()
        await cursor.close()
        stale_cutoff = current - timedelta(minutes=AUTOCLOSE_CLAIM_TTL_MINUTES)
        for row in claims:
            claimed = timeutil.parse_datetime(row["autoclose_claimed_at"])
            if claimed is None or claimed <= stale_cutoff:
                await conn.execute(
                    "UPDATE tickets SET autoclose_state = '', autoclose_claimed_at = NULL WHERE id = ?",
                    (int(row["id"]),),
                )
        cursor = await conn.execute(
            """
            SELECT t.*, s.inactivity_hours AS autoclose_inactivity_hours,
                   s.grace_hours AS autoclose_grace_hours
            FROM tickets t
            LEFT JOIN ticket_autoclose_settings s ON s.guild_id = t.guild_id
            WHERE (
                t.autoclose_state = 'pending_delete'
                AND (
                    t.autoclose_retry_at IS NULL
                    OR julianday(t.autoclose_retry_at) IS NULL
                    OR julianday(t.autoclose_retry_at) <= julianday(?) + 0.000000001
                )
            ) OR (
                t.status = 'open'
                AND t.autoclose_state = ''
                AND s.enabled = 1
                AND (
                    t.autoclose_retry_at IS NULL
                    OR julianday(t.autoclose_retry_at) IS NULL
                    OR julianday(t.autoclose_retry_at) <= julianday(?) + 0.000000001
                )
                AND (
                    (
                        t.autoclose_warned_at IS NULL
                        AND julianday(COALESCE(t.last_activity_at, t.created_at)) IS NOT NULL
                        AND julianday(COALESCE(t.last_activity_at, t.created_at))
                            + (s.inactivity_hours / 24.0) <= julianday(?) + 0.000000001
                    )
                    OR (
                        t.autoclose_warned_at IS NOT NULL
                        AND julianday(t.autoclose_warned_at) IS NOT NULL
                        AND julianday(t.autoclose_warned_at) + (s.grace_hours / 24.0) <= julianday(?) + 0.000000001
                    )
                )
            )
            ORDER BY CASE WHEN t.autoclose_state = 'pending_delete' THEN 0 ELSE 1 END, t.id ASC
            LIMIT ?
            """,
            (now_iso, now_iso, now_iso, now_iso, safe_limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    candidates: list[AutocloseCandidate] = []
    for row in rows:
        ticket = _ticket_row(row)
        settings = TicketAutocloseSettings(
            guild_id=ticket.guild_id,
            enabled=True,
            inactivity_hours=clamp_autoclose_hours(
                row["autoclose_inactivity_hours"], default=DEFAULT_AUTOCLOSE_INACTIVITY_HOURS
            ),
            grace_hours=clamp_autoclose_hours(row["autoclose_grace_hours"], default=DEFAULT_AUTOCLOSE_GRACE_HOURS),
        )
        if ticket.autoclose_state == "pending_delete":
            candidates.append(AutocloseCandidate(ticket=ticket, settings=settings, action="delete"))
            continue
        warned_raw = ticket.autoclose_warned_at
        if warned_raw is not None and warned_raw != "":
            warned = timeutil.parse_datetime(warned_raw)
            if warned is None:
                # 壊れた時刻は勝手に閉じず・再通知もしない（安全側でスキップ）。
                continue
            if current - warned >= timedelta(hours=settings.grace_hours):
                candidates.append(AutocloseCandidate(ticket=ticket, settings=settings, action="close"))
            continue
        last = timeutil.parse_datetime(ticket.last_activity_at or ticket.created_at)
        if last is None:
            continue
        if current - last >= timedelta(hours=settings.inactivity_hours):
            candidates.append(AutocloseCandidate(ticket=ticket, settings=settings, action="warn"))
    return candidates[:safe_limit]


async def record_autoclose_skip(
    db: Database,
    ticket: Ticket,
    *,
    stage: str,
    reason: str,
    message: str | None = None,
) -> None:
    """自動クローズを見送った理由を監査ログへ残す（連投の抑制は呼び出し側で行う）。"""
    await dashboard.record(
        db,
        guild_id=ticket.guild_id,
        actor="Moriq（自動クローズ）",
        action="ticket.autoclose.skipped",
        detail={
            "ticket_id": ticket.id,
            "channel_id": ticket.channel_id,
            "user_id": ticket.user_id,
            "stage": stage,
            "reason": reason,
            "message": message or "",
        },
    )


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
    if ticket.form_answers:
        lines.extend(["## 事前フォームの回答", ""])
        for answer in ticket.form_answers:
            lines.append(f"### {_escape_markdown(answer.label)}")
            lines.append("")
            text = (answer.answer or "").strip() or "（未回答）"
            lines.extend(f"> {line}" if line else ">" for line in text.splitlines())
            lines.append("")
        lines.extend(["---", ""])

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
