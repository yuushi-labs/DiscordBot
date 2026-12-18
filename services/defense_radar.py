"""サーバー防衛レーダー（第 1 弾・自サーバー内シグナル集約と確信度バンド設定）。

新規参加者のリスクシグナルを**根拠付き**で集約・スコア化し（0〜100）、確信度バンド
（低 / 中 / 高）ごとの動作をサーバーごとに決める。設定の正本はこのサービスの API と
`radar_settings` / `radar_bands` で、Discord パネル（`cogs/radar.py`）と Web ダッシュボード
（`web/app.py` の `/guilds/{id}/radar`）は同じ設定を読み書きする。

安全側の原則（Issue #60）:

- 既定は `enabled = false`（明示 opt-in）・`shadow_mode = true`。シャドウ運用では
  記録・要確認キューの表示・フィードバック（「問題なし」/「正しかった」）だけを行い、
  自動処置は一切しない。
- 第 1 弾では**自動キック / 自動 BAN を提供しない**（処置はキューから Mod が手動で行う）。
- 根拠（どのシグナルで何点か・出典・有効期限）をインシデントとキューに必ず残す。
- 優先順位は `antiraid` ロックダウン ＞ `verify` ＞ 防衛レーダー ＞ 警告エスカレーション。
  上の 2 つが動いている間はレーダーは証拠を追記するだけ（処置しない）。
- 同一ユーザー・同一時間窓は 1 件のインシデントに集約し、冪等に処理する
  （`UNIQUE (guild_id, user_id, window_key)`）。すでに隔離 / タイムアウト中の対象には
  時間を積み増さず、シグナルを追記するだけ。

Discord のオブジェクトは扱わない（メンバーのロール付与・タイムアウト・キューへの投稿は
Cog が行う）。`services/` は Web からも使うため、`discord` を import しない。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from services.database import Database, clamp_limit

# ---------------------------------------------------------------------------
# 定数
# ---------------------------------------------------------------------------
BAND_LOW = "low"
BAND_MID = "mid"
BAND_HIGH = "high"
BANDS: tuple[str, ...] = (BAND_LOW, BAND_MID, BAND_HIGH)
BAND_LABELS: dict[str, str] = {BAND_LOW: "低", BAND_MID: "中", BAND_HIGH: "高"}
BAND_KEYS: dict[str, str] = {"低": BAND_LOW, "中": BAND_MID, "高": BAND_HIGH, **{band: band for band in BANDS}}
BAND_NONE = "none"
BAND_NONE_LABEL = "対象外"

ACTION_LOG_ONLY = "log_only"
ACTION_QUEUE = "queue"
ACTION_EXTRA_VERIFY = "extra_verify"
ACTION_QUARANTINE = "quarantine"
ACTION_TIMEOUT = "timeout"
ACTIONS: tuple[str, ...] = (
    ACTION_LOG_ONLY,
    ACTION_QUEUE,
    ACTION_EXTRA_VERIFY,
    ACTION_QUARANTINE,
    ACTION_TIMEOUT,
)
# 第 1 弾ではキック / BAN の自動処置を提供しない（必要なら Mod がキューから手動で行う）。
ACTION_LABELS: dict[str, str] = {
    ACTION_LOG_ONLY: "記録のみ",
    ACTION_QUEUE: "要確認キューに入れる",
    ACTION_EXTRA_VERIFY: "追加の認証を求める",
    ACTION_QUARANTINE: "隔離（ロールを付与）",
    ACTION_TIMEOUT: "タイムアウト",
}
# 処置に必要な Discord の権限（パネル / Web の表示と、Cog の実行前確認に使う）。
ACTION_PERMISSIONS: dict[str, str] = {
    ACTION_LOG_ONLY: "",
    ACTION_QUEUE: "",
    ACTION_EXTRA_VERIFY: "",
    ACTION_QUARANTINE: "manage_roles",
    ACTION_TIMEOUT: "moderate_members",
}
# Discord の権限ビット（`discord.Permissions` を使わず、Web 側の数値スナップショットと共有する）。
PERMISSION_ADMINISTRATOR = 1 << 3
PERMISSION_MANAGE_ROLES = 1 << 28
PERMISSION_MODERATE_MEMBERS = 1 << 40
ACTION_PERMISSION_LABELS: dict[str, str] = {
    ACTION_LOG_ONLY: "",
    ACTION_QUEUE: "",
    ACTION_EXTRA_VERIFY: "",
    ACTION_QUARANTINE: "ロールの管理",
    ACTION_TIMEOUT: "メンバーをタイムアウト",
}

PRESET_LOOSE = "loose"
PRESET_STANDARD = "standard"
PRESET_STRICT = "strict"
PRESET_CUSTOM = "custom"
PRESETS: tuple[str, ...] = (PRESET_LOOSE, PRESET_STANDARD, PRESET_STRICT, PRESET_CUSTOM)
PRESET_LABELS: dict[str, str] = {
    PRESET_LOOSE: "ゆるめ（誤検知を少なく）",
    PRESET_STANDARD: "標準",
    PRESET_STRICT: "きびしめ（見逃しを少なく）",
    PRESET_CUSTOM: "カスタム（個別に調整）",
}

STATUS_OPEN = "open"
STATUS_APPROVING = "approving"
STATUS_APPROVED = "approved"
STATUS_DISMISSED = "dismissed"
STATUS_LABELS: dict[str, str] = {
    STATUS_OPEN: "要確認",
    STATUS_APPROVING: "対応中",
    STATUS_APPROVED: "対応済み（正しかった）",
    STATUS_DISMISSED: "問題なし",
}
# 判断を確定できる状態（`approving` は確保した人が確定する）。
SETTLEABLE_STATUSES: tuple[str, ...] = (STATUS_OPEN, STATUS_APPROVING)
# `approving` のまま残った判断（処理の中断）を、やり直せるように戻すまでの時間。
STALE_APPROVING_SECONDS = 5 * 60
FEEDBACK_CORRECT = "correct"
FEEDBACK_FALSE_POSITIVE = "false_positive"
FEEDBACK_LABELS: dict[str, str] = {
    FEEDBACK_CORRECT: "正しかった",
    FEEDBACK_FALSE_POSITIVE: "問題なし",
}

PRIORITY_LOCKDOWN = "antiraid"
PRIORITY_VERIFY = "verify"
PRIORITY_RADAR = "radar"
PRIORITY_WARN = "warn_escalation"
PRIORITY_ORDER: tuple[str, ...] = (PRIORITY_LOCKDOWN, PRIORITY_VERIFY, PRIORITY_RADAR, PRIORITY_WARN)
PRIORITY_LABELS: dict[str, str] = {
    PRIORITY_LOCKDOWN: "荒らし対策の緊急ロックダウン",
    PRIORITY_VERIFY: "認証（Verify）",
    PRIORITY_RADAR: "サーバー防衛レーダー",
    PRIORITY_WARN: "警告の累積オート処置",
}

# 初期バンド閾値（Issue #60）。
MIN_THRESHOLD = 1
MAX_THRESHOLD = 100
DEFAULT_THRESHOLDS: dict[str, int] = {BAND_LOW: 30, BAND_MID: 60, BAND_HIGH: 85}
MIN_GRACE_SECONDS = 0
MAX_GRACE_SECONDS = 24 * 3600
DEFAULT_GRACE_SECONDS = 600
MIN_DURATION_SECONDS = 60
MAX_DURATION_SECONDS = 28 * 86400
MAX_EXEMPT_ROLES = 50
MAX_NOTIFY_ROLES = 10
MAX_SIGNAL_WEIGHT = 100

# スコアの時間減衰（加算した証拠は 24 時間で 0 点になる）。
DECAY_SECONDS = 24 * 3600
# 同じユーザーのイベントを 1 件のインシデントにまとめる時間窓。
INCIDENT_WINDOW_SECONDS = 30 * 60
# シミュレーションに使う直近の参加記録（件数・保持日数）。
SIMULATION_LIMIT = 200
JOIN_RETENTION_DAYS = 30
RECENT_JOIN_SECONDS = 10 * 60

_SIGNAL_JSON_DEFAULT = "[]"
_FACTS_JSON_DEFAULT = "{}"
# 「引数を渡していない」と「明示的な None（消す）」を区別するための印。
_UNSET: object = object()


@dataclass(frozen=True, slots=True)
class SignalSpec:
    """1 つのシグナルの定義（重みの既定値・カテゴリ・説明）。"""

    key: str
    label: str
    category: str
    default_weight: int
    description: str


# シグナルの並びは採点の順序（カテゴリ上限に達したあとの加点を決める）。
SIGNALS: tuple[SignalSpec, ...] = (
    SignalSpec(
        "new_account",
        "アカウント年齢",
        "account",
        25,
        "作成から 24 時間未満は満点、7 日未満は半分。作ったばかりのアカウントを見ます。",
    ),
    SignalSpec(
        "no_avatar",
        "プロフィール未設定",
        "account",
        8,
        "アイコン画像が未設定のアカウント。",
    ),
    SignalSpec(
        "join_burst",
        "同時参加・参加急増",
        "velocity",
        25,
        f"直近 {RECENT_JOIN_SECONDS // 60} 分の参加が 5 人以上は満点、3 人以上は半分。",
    ),
    SignalSpec(
        "verify_failure",
        "認証の失敗",
        "verification",
        25,
        "認証の計算問題に 3 回以上失敗は満点、1 回以上は半分。",
    ),
    SignalSpec(
        "prior_moderation",
        "このサーバーでの過去の処分",
        "history",
        15,
        "警告・処分が 30 日以内は満点、90 日以内は半分（自サーバーの履歴だけ）。",
    ),
)
SIGNAL_KEYS: tuple[str, ...] = tuple(spec.key for spec in SIGNALS)
SIGNAL_BY_KEY: dict[str, SignalSpec] = {spec.key: spec for spec in SIGNALS}
DEFAULT_SIGNAL_WEIGHTS: dict[str, int] = {spec.key: spec.default_weight for spec in SIGNALS}
# カテゴリごとの上限（根拠がいくつ重なっても、この点数より上にはならない）。
CATEGORY_CAPS: dict[str, int] = {
    "account": 30,
    "velocity": 30,
    "verification": 25,
    "history": 15,
}
MAX_SCORE = 100


class RadarError(ValueError):
    """設定・入力が不正（呼び出し側で Embed / 画面のエラーにする）。"""


@dataclass(slots=True)
class BandSettings:
    band: str
    enabled: bool = True
    threshold: int = 30
    action: str = ACTION_QUEUE
    duration_seconds: int | None = None
    auto_release: bool = True
    require_mod_approval: bool = False
    notify_channel_id: int | None = None

    @property
    def label(self) -> str:
        return BAND_LABELS.get(self.band, self.band)

    @property
    def action_label(self) -> str:
        return ACTION_LABELS.get(self.action, self.action)

    @property
    def duration_label(self) -> str:
        return format_duration(self.duration_seconds)

    @property
    def summary(self) -> str:
        state = "ON" if self.enabled else "OFF"
        text = f"{self.label} {state}（{self.threshold} 点以上 → {self.action_label}"
        duration = self.duration_label
        if duration:
            text += f" {duration}"
        text += "）"
        if self.require_mod_approval:
            text += "・要 Mod 承認"
        return text


@dataclass(slots=True)
class RadarSettings:
    guild_id: int
    enabled: bool = False
    shadow_mode: bool = True
    preset: str = PRESET_STANDARD
    exempt_role_ids: list[int] = field(default_factory=list)
    log_channel_id: int | None = None
    notify_role_ids: list[int] = field(default_factory=list)
    grace_seconds: int = DEFAULT_GRACE_SECONDS
    signal_weights: dict[str, dict[str, Any]] = field(default_factory=dict)
    category_caps: dict[str, int] = field(default_factory=dict)
    revision: int = 0
    created_at: str = ""
    updated_at: str = ""
    updated_by: int | None = None
    bands: dict[str, BandSettings] = field(default_factory=dict)

    @property
    def preset_label(self) -> str:
        return PRESET_LABELS.get(self.preset, self.preset)

    @property
    def stored(self) -> bool:
        return self.revision > 0

    def weight(self, key: str) -> int:
        entry = self.signal_weights.get(key) or {}
        try:
            return int(entry.get("weight", 0))
        except (TypeError, ValueError):
            return 0

    def signal_enabled(self, key: str) -> bool:
        entry = self.signal_weights.get(key) or {}
        return bool(entry.get("enabled", True))

    def cap(self, category: str) -> int:
        """カテゴリ上限（未設定なら既定値）。"""
        value = self.category_caps.get(category)
        if value is None:
            return CATEGORY_CAPS.get(category, MAX_SCORE)
        try:
            return max(0, min(MAX_SCORE, int(value)))
        except (TypeError, ValueError):
            return CATEGORY_CAPS.get(category, MAX_SCORE)

    @property
    def band_list(self) -> list[BandSettings]:
        return [self.bands[band] for band in BANDS if band in self.bands]


@dataclass(slots=True)
class SignalFacts:
    """採点に使う生の事実（保存しておき、シミュレーションで重みを当て直す）。"""

    account_age_hours: float | None = None
    has_avatar: bool | None = None
    joins_10m: int = 0
    verify_failures: int = 0
    prior_actions_30d: int = 0
    prior_actions_90d: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "account_age_hours": self.account_age_hours,
            "has_avatar": self.has_avatar,
            "joins_10m": self.joins_10m,
            "verify_failures": self.verify_failures,
            "prior_actions_30d": self.prior_actions_30d,
            "prior_actions_90d": self.prior_actions_90d,
        }

    @classmethod
    def from_json(cls, raw: object) -> SignalFacts:
        data = _json_dict(raw)
        return cls(
            account_age_hours=_number_or_none(data.get("account_age_hours")),
            has_avatar=_bool_or_none(data.get("has_avatar")),
            joins_10m=_int_or_zero(data.get("joins_10m")),
            verify_failures=_int_or_zero(data.get("verify_failures")),
            prior_actions_30d=_int_or_zero(data.get("prior_actions_30d")),
            prior_actions_90d=_int_or_zero(data.get("prior_actions_90d")),
        )


@dataclass(slots=True)
class ScoreItem:
    key: str
    label: str
    category: str
    points: int
    detail: str
    source: str = ""
    expires_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "category": self.category,
            "points": self.points,
            "detail": self.detail,
            "source": self.source,
            "expires_at": self.expires_at,
        }

    @property
    def line(self) -> str:
        if not self.detail:
            return f"• {self.label}: +{self.points}"
        return f"• {self.label}: +{self.points}（{self.detail}）"


@dataclass(slots=True)
class ScoreBreakdown:
    total: int
    items: list[ScoreItem] = field(default_factory=list)
    capped: dict[str, int] = field(default_factory=dict)

    @property
    def lines(self) -> list[str]:
        return [item.line for item in self.items if item.points]

    def items_json(self) -> list[dict[str, Any]]:
        return [item.to_json() for item in self.items]

    @property
    def cap_lines(self) -> list[str]:
        return [
            f"• {_category_label(category)}: 上限 {CAP} 点で打ち切り"
            for category, CAP in CATEGORY_CAPS.items()
            if self.capped.get(category)
        ]


@dataclass(slots=True)
class PriorityState:
    """いま動いているほかの防衛機能（レーダーの優先順位を決める）。"""

    lockdown_active: bool = False
    verify_pending: bool = False
    warn_escalation_pending: bool = False

    @property
    def holder(self) -> str:
        return priority_holder(self)


@dataclass(slots=True)
class ActionPlan:
    """スコアとバンドから決めた「どうするか」（Discord の実行はしない）。"""

    action: str = ACTION_LOG_ONLY
    duration_seconds: int | None = None
    execute: bool = False
    queued: bool = False
    evidence_only: bool = False
    needs_verify: bool = False
    reason: str = ""

    @property
    def action_label(self) -> str:
        return ACTION_LABELS.get(self.action, self.action)


@dataclass(slots=True)
class Evidence:
    id: int
    incident_id: int
    guild_id: int
    user_id: int
    signal: str
    points: int
    detail: str
    source: str
    expires_at: str | None
    created_at: str


@dataclass(slots=True)
class Incident:
    id: int
    guild_id: int
    user_id: int
    window_key: str
    score: int
    band: str
    status: str
    queued: bool
    shadow: bool
    action: str
    duration_seconds: int | None
    facts: dict[str, Any]
    signals: list[dict[str, Any]]
    feedback: str | None
    feedback_by: int | None
    decided_by: int | None
    decided_at: str | None
    channel_id: int | None
    message_id: int | None
    created_at: str
    updated_at: str

    @property
    def band_label(self) -> str:
        return BAND_LABELS.get(self.band, BAND_NONE_LABEL)

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def action_label(self) -> str:
        return ACTION_LABELS.get(self.action, self.action)

    @property
    def facts_model(self) -> SignalFacts:
        return SignalFacts.from_json(self.facts)

    @property
    def signal_lines(self) -> list[str]:
        lines: list[str] = []
        for item in self.signals:
            if not isinstance(item, dict):
                continue
            points = _int_or_zero(item.get("points"))
            label = str(item.get("label") or item.get("key") or "シグナル")
            detail = str(item.get("detail") or "")
            lines.append(f"• {label}: +{points}（{detail}）" if detail else f"• {label}: +{points}")
        return lines

    @property
    def feedback_label(self) -> str:
        return FEEDBACK_LABELS.get(self.feedback or "", "")


@dataclass(slots=True)
class RadarDecision:
    """`evaluate_join()` の結果（Cog がこれを見てキュー投稿・処置を行う）。"""

    incident: Incident | None
    breakdown: ScoreBreakdown
    band: str
    plan: ActionPlan
    created: bool
    settings: RadarSettings


@dataclass(slots=True)
class SimulatedJoin:
    user_id: int
    joined_at: str
    score: int
    band: str
    lines: list[str]


@dataclass(slots=True)
class Simulation:
    total: int
    counts: dict[str, int] = field(default_factory=dict)
    samples: list[SimulatedJoin] = field(default_factory=list)
    capped: bool = False

    @property
    def band_counts(self) -> list[tuple[str, str, int]]:
        rows = [(band, BAND_LABELS[band], self.counts.get(band, 0)) for band in BANDS]
        rows.append((BAND_NONE, BAND_NONE_LABEL, self.counts.get(BAND_NONE, 0)))
        return rows


# ---------------------------------------------------------------------------
# 小さな道具
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(UTC).isoformat()


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def parse_iso(text: object) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def format_duration(seconds: object) -> str:
    """秒を「1 時間 30 分」の表示にする（0・None は空文字）。"""
    total = _int_or_zero(seconds)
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


def _category_label(category: str) -> str:
    return {
        "account": "アカウント",
        "velocity": "参加速度",
        "verification": "認証",
        "history": "履歴",
    }.get(category, category)


def _int_or_zero(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError, OverflowError):
            return 0


def _number_or_none(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _bool_or_none(value: object) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _json_dict(raw: object) -> dict[str, Any]:
    """DB・フォームから来た JSON を辞書にする（壊れた値は空の辞書）。"""
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return {str(key): value for key, value in loaded.items()} if isinstance(loaded, dict) else {}


def _json_list(raw: object) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return loaded if isinstance(loaded, list) else []


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _clean_text(value: object, *, limit: int) -> str:
    """1 行の説明にする（制御文字と改行を落とし、長さを切る）。"""
    text = " ".join(str(value or "").split())
    return text[:limit]


# ---------------------------------------------------------------------------
# 既定値・検証
# ---------------------------------------------------------------------------
def default_bands(preset: str = PRESET_STANDARD) -> dict[str, BandSettings]:
    """プリセットごとのバンド初期値（閾値・動作・時間・承認）。"""
    if preset == PRESET_LOOSE:
        rows = {
            BAND_LOW: (45, ACTION_QUEUE, None, False),
            BAND_MID: (70, ACTION_EXTRA_VERIFY, 1800, False),
            BAND_HIGH: (90, ACTION_QUARANTINE, 1800, True),
        }
    elif preset == PRESET_STRICT:
        rows = {
            BAND_LOW: (20, ACTION_QUEUE, None, False),
            BAND_MID: (45, ACTION_EXTRA_VERIFY, 3600, False),
            BAND_HIGH: (75, ACTION_QUARANTINE, 7200, True),
        }
    else:
        rows = {
            BAND_LOW: (DEFAULT_THRESHOLDS[BAND_LOW], ACTION_QUEUE, None, False),
            BAND_MID: (DEFAULT_THRESHOLDS[BAND_MID], ACTION_EXTRA_VERIFY, 1800, False),
            BAND_HIGH: (DEFAULT_THRESHOLDS[BAND_HIGH], ACTION_QUARANTINE, 3600, True),
        }
    return {
        band: BandSettings(
            band=band,
            enabled=True,
            threshold=threshold,
            action=action,
            duration_seconds=duration,
            auto_release=True,
            require_mod_approval=approval,
            notify_channel_id=None,
        )
        for band, (threshold, action, duration, approval) in rows.items()
    }


def default_signal_weights() -> dict[str, dict[str, Any]]:
    return {spec.key: {"weight": spec.default_weight, "enabled": True} for spec in SIGNALS}


def default_settings(guild_id: int) -> RadarSettings:
    return RadarSettings(
        guild_id=int(guild_id),
        enabled=False,
        shadow_mode=True,
        preset=PRESET_STANDARD,
        exempt_role_ids=[],
        log_channel_id=None,
        notify_role_ids=[],
        grace_seconds=DEFAULT_GRACE_SECONDS,
        signal_weights=default_signal_weights(),
        category_caps=dict(CATEGORY_CAPS),
        revision=0,
        bands=default_bands(PRESET_STANDARD),
    )


_TRUE_WORDS = {"1", "true", "yes", "on", "はい"}
_FALSE_WORDS = {"0", "false", "no", "off", "いいえ"}


def coerce_bool(value: object, *, field_name: str) -> bool:
    """真偽値を厳密に読む（`"false"` を True にしない）。

    JSON の `true` / `false`、フォームの `1` / `0`、`yes` / `no` / `on` / `off` だけを受け付け、
    それ以外（`"false"` 以外の文字列・数値の 2 以上・None）は `RadarError` にする。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
        raise RadarError(f"{field_name}は true / false で指定してください。")
    text = str(value or "").strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    raise RadarError(f"{field_name}は true / false で指定してください。")


def validate_category_caps(value: object) -> dict[str, int]:
    """カテゴリ上限を検証する（0〜100・知らないカテゴリは拒否・未指定は既定値）。"""
    caps = dict(CATEGORY_CAPS)
    if value is None:
        return caps
    if not isinstance(value, Mapping):
        raise RadarError("カテゴリ上限の指定が正しくありません。")
    for raw_key, raw_value in value.items():
        key = str(raw_key).strip()
        if key not in CATEGORY_CAPS:
            raise RadarError(f"知らないカテゴリです: {key}")
        if isinstance(raw_value, bool) or raw_value is None:
            raise RadarError(f"{_category_label(key)}の上限は 0〜{MAX_SCORE} の整数で指定してください。")
        number = _int_or_zero(raw_value)
        if str(raw_value).strip() == "" or not (0 <= number <= MAX_SCORE):
            raise RadarError(f"{_category_label(key)}の上限は 0〜{MAX_SCORE} の整数で指定してください。")
        caps[key] = number
    return caps


def validate_preset(value: object) -> str:
    preset = str(value or "").strip().lower()
    if preset not in PRESETS:
        raise RadarError("プリセットは loose / standard / strict / custom から選んでください。")
    return preset


def validate_band(value: object) -> str:
    key = str(value or "").strip().lower()
    key = BAND_KEYS.get(key, key)
    if key not in BANDS:
        raise RadarError("バンドは 低 / 中 / 高（low / mid / high）から選んでください。")
    return key


def validate_action(value: object) -> str:
    action = str(value or "").strip().lower()
    if action not in ACTIONS:
        raise RadarError(
            "動作は log_only（記録のみ）・queue（要確認キュー）・extra_verify（追加の認証）・"
            "quarantine（隔離）・timeout（タイムアウト）から選んでください。"
        )
    return action


def validate_threshold(value: object, *, band: str | None = None) -> int:
    number = _int_or_zero(value)
    if isinstance(value, bool) or str(value).strip() == "" or not (MIN_THRESHOLD <= number <= MAX_THRESHOLD):
        label = f"{BAND_LABELS.get(band or '', '')}バンドの" if band else ""
        raise RadarError(f"{label}しきい値は {MIN_THRESHOLD}〜{MAX_THRESHOLD} の整数で指定してください。")
    return number


def validate_grace_seconds(value: object) -> int:
    number = _int_or_zero(value)
    if isinstance(value, bool) or not (MIN_GRACE_SECONDS <= number <= MAX_GRACE_SECONDS):
        raise RadarError(
            f"猶予時間は {MIN_GRACE_SECONDS}〜{MAX_GRACE_SECONDS} 秒（0〜{MAX_GRACE_SECONDS // 3600} 時間）で指定してください。"
        )
    return number


def validate_duration(value: object, *, action: str) -> int | None:
    """隔離・タイムアウトの継続時間を検証する（空・0 は「時間を設定しない」）。

    時間を使うのは隔離とタイムアウトだけだが、値そのものは動作を変えても保持する
    （タイムアウト → キュー → タイムアウトと戻したときに、前の長さを入れ直さずに済む）。
    """
    if value is None or str(value).strip() == "":
        return None
    number = _int_or_zero(value)
    if number <= 0:
        return None
    if number < MIN_DURATION_SECONDS:
        raise RadarError(f"隔離・タイムアウトの時間は {MIN_DURATION_SECONDS} 秒以上で指定してください。")
    if number > MAX_DURATION_SECONDS:
        raise RadarError(f"隔離・タイムアウトの時間は {MAX_DURATION_SECONDS // 86400} 日以内で指定してください。")
    return number


def validate_channel_id(value: object, *, field_name: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    number = _int_or_zero(value)
    if number <= 0:
        raise RadarError(f"{field_name}はチャンネルを選ぶか、空欄にしてください。")
    return number


def validate_ids(value: object, *, field_name: str, maximum: int) -> list[int]:
    """ID の並びを検証する（数値だけ・重複なし・件数の上限）。"""
    if value is None:
        return []
    if isinstance(value, str):
        parts = [part for part in value.replace(" ", "").split(",") if part]
        items: Iterable[object] = parts
    elif isinstance(value, Iterable) and not isinstance(value, Mapping):
        items = value
    else:
        raise RadarError(f"{field_name}の指定が正しくありません。")
    seen: list[int] = []
    for item in items:
        if isinstance(item, bool):
            raise RadarError(f"{field_name}は ID（数字）で指定してください。")
        try:
            number = int(str(item).strip())
        except (TypeError, ValueError) as error:
            raise RadarError(f"{field_name}は ID（数字）で指定してください。") from error
        if number <= 0:
            raise RadarError(f"{field_name}は ID（数字）で指定してください。")
        if number not in seen:
            seen.append(number)
    if len(seen) > maximum:
        raise RadarError(f"{field_name}は {maximum} 件までです。")
    return seen


def validate_signal_weights(value: object) -> dict[str, dict[str, Any]]:
    """シグナルの重みを検証する（知らないキーは拒否・0〜100・ON/OFF）。"""
    if value is None:
        return default_signal_weights()
    if not isinstance(value, Mapping):
        raise RadarError("シグナルの重みの指定が正しくありません。")
    weights: dict[str, dict[str, Any]] = {}
    for key, raw in value.items():
        name = str(key).strip()
        if name not in SIGNAL_BY_KEY:
            raise RadarError(f"知らないシグナルです: {name}")
        if isinstance(raw, Mapping):
            weight_raw = raw.get("weight", SIGNAL_BY_KEY[name].default_weight)
            enabled = (
                True
                if "enabled" not in raw
                else coerce_bool(raw.get("enabled"), field_name=f"「{SIGNAL_BY_KEY[name].label}」を使うか")
            )
        else:
            weight_raw, enabled = raw, True
        number = _int_or_zero(weight_raw)
        if isinstance(weight_raw, bool) or not (0 <= number <= MAX_SIGNAL_WEIGHT):
            raise RadarError(f"「{SIGNAL_BY_KEY[name].label}」の重みは 0〜{MAX_SIGNAL_WEIGHT} で指定してください。")
        weights[name] = {"weight": number, "enabled": enabled}
    for key, entry in default_signal_weights().items():
        weights.setdefault(key, entry)
    return {key: weights[key] for key in SIGNAL_KEYS}


def validate_bands(value: object, *, base: Mapping[str, BandSettings]) -> dict[str, BandSettings]:
    """バンド設定の部分更新を検証する（渡された項目だけ変える）。"""
    if value is None:
        return {band: base[band] for band in BANDS}
    if not isinstance(value, Mapping):
        raise RadarError("バンド設定の指定が正しくありません。")
    result = {band: base[band] for band in BANDS}
    for raw_band, fields in value.items():
        band = validate_band(raw_band)
        if not isinstance(fields, Mapping):
            raise RadarError("バンド設定の指定が正しくありません。")
        current = result[band]
        action = validate_action(fields.get("action", current.action))
        threshold = (
            current.threshold if "threshold" not in fields else validate_threshold(fields.get("threshold"), band=band)
        )
        duration = (
            current.duration_seconds
            if "duration_seconds" not in fields
            else validate_duration(fields.get("duration_seconds"), action=action)
        )
        result[band] = BandSettings(
            band=band,
            enabled=(
                current.enabled
                if "enabled" not in fields
                else coerce_bool(fields.get("enabled"), field_name=f"{BAND_LABELS[band]}バンドの有効")
            ),
            threshold=threshold,
            action=action,
            duration_seconds=duration,
            auto_release=(
                current.auto_release
                if "auto_release" not in fields
                else coerce_bool(fields.get("auto_release"), field_name="自動解除")
            ),
            require_mod_approval=(
                current.require_mod_approval
                if "require_mod_approval" not in fields
                else coerce_bool(fields.get("require_mod_approval"), field_name="Mod 承認")
            ),
            notify_channel_id=(
                current.notify_channel_id
                if "notify_channel_id" not in fields
                else validate_channel_id(fields.get("notify_channel_id"), field_name="バンドの通知先")
            ),
        )
    ordered = [result[band] for band in BANDS]
    for lower, upper in ((ordered[0], ordered[1]), (ordered[1], ordered[2])):
        if lower.threshold >= upper.threshold:
            raise RadarError(
                f"しきい値は 低 < 中 < 高 の順にしてください（今: 低 {ordered[0].threshold} / "
                f"中 {ordered[1].threshold} / 高 {ordered[2].threshold}）。"
            )
    return result


_BAND_FIELDS: tuple[str, ...] = (
    "enabled",
    "threshold",
    "action",
    "duration_seconds",
    "auto_release",
    "require_mod_approval",
    "notify_channel_id",
)


def bands_equal(left: Mapping[str, BandSettings], right: Mapping[str, BandSettings]) -> bool:
    """バンド設定が同じ内容か（プリセットの値に戻ったかを判定する）。"""
    return all(
        getattr(left[band], field_name) == getattr(right[band], field_name)
        for band in BANDS
        for field_name in _BAND_FIELDS
    )


def weights_equal(left: Mapping[str, Mapping[str, Any]], right: Mapping[str, Mapping[str, Any]]) -> bool:
    """シグナルの重みが同じ内容か（プリセットの値に戻ったかを判定する）。"""
    return all(
        int((left.get(key) or {}).get("weight", 0)) == int((right.get(key) or {}).get("weight", 0))
        and bool((left.get(key) or {}).get("enabled", True)) == bool((right.get(key) or {}).get("enabled", True))
        for key in SIGNAL_KEYS
    )


def _row_band(row: Any, band: str) -> BandSettings:
    return BandSettings(
        band=band,
        enabled=bool(row["enabled"]),
        threshold=int(row["threshold"]),
        action=str(row["action"]),
        duration_seconds=int(row["duration_seconds"]) if row["duration_seconds"] is not None else None,
        auto_release=bool(row["auto_release"]),
        require_mod_approval=bool(row["require_mod_approval"]),
        notify_channel_id=int(row["notify_channel_id"]) if row["notify_channel_id"] is not None else None,
    )


async def _read_settings(conn: Any, guild_id: int) -> RadarSettings:
    """接続（トランザクション内を含む）から設定を読む（未保存なら既定値）。"""
    cursor = await conn.execute("SELECT * FROM radar_settings WHERE guild_id = ?", (int(guild_id),))
    row = await cursor.fetchone()
    await cursor.close()
    bands = default_bands(PRESET_STANDARD)
    cursor = await conn.execute("SELECT * FROM radar_bands WHERE guild_id = ?", (int(guild_id),))
    for band_row in await cursor.fetchall():
        band = str(band_row["band"])
        if band in BANDS:
            bands[band] = _row_band(band_row, band)
    await cursor.close()
    if row is None:
        settings = default_settings(guild_id)
        settings.bands = bands
        return settings
    weights = default_signal_weights()
    weights.update(validate_signal_weights(_json_dict(row["signal_weights"])))
    return RadarSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        shadow_mode=bool(row["shadow_mode"]),
        preset=str(row["preset"]),
        exempt_role_ids=[int(item) for item in _json_list(row["exempt_role_ids"]) if _int_or_zero(item) > 0],
        log_channel_id=int(row["log_channel_id"]) if row["log_channel_id"] is not None else None,
        notify_role_ids=[int(item) for item in _json_list(row["notify_role_ids"]) if _int_or_zero(item) > 0],
        grace_seconds=int(row["grace_seconds"]),
        signal_weights=weights,
        category_caps=validate_category_caps(_json_dict(row["category_caps"])),
        revision=int(row["revision"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
        bands=bands,
    )


async def get_settings(db: Database, guild_id: int) -> RadarSettings:
    async with db.read() as conn:
        return await _read_settings(conn, guild_id)


async def has_settings(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM radar_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


def settings_snapshot(settings: RadarSettings) -> dict[str, Any]:
    """API・監査用の設定の写し（バンドと重みを含む）。"""
    return {
        "guild_id": settings.guild_id,
        "enabled": settings.enabled,
        "shadow_mode": settings.shadow_mode,
        "preset": settings.preset,
        "exempt_role_ids": list(settings.exempt_role_ids),
        "log_channel_id": settings.log_channel_id,
        "notify_role_ids": list(settings.notify_role_ids),
        "grace_seconds": settings.grace_seconds,
        "signal_weights": {key: dict(value) for key, value in settings.signal_weights.items()},
        "category_caps": dict(settings.category_caps),
        "bands": {
            band: {
                "enabled": value.enabled,
                "threshold": value.threshold,
                "action": value.action,
                "duration_seconds": value.duration_seconds,
                "auto_release": value.auto_release,
                "require_mod_approval": value.require_mod_approval,
                "notify_channel_id": value.notify_channel_id,
            }
            for band, value in settings.bands.items()
        },
        "revision": settings.revision,
        "updated_at": settings.updated_at,
        "updated_by": settings.updated_by,
    }


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    enabled: object | None = None,
    shadow_mode: object | None = None,
    preset: object | None = None,
    exempt_role_ids: object | None = None,
    log_channel_id: object = _UNSET,
    notify_role_ids: object | None = None,
    grace_seconds: object | None = None,
    signal_weights: object | None = None,
    category_caps: object | None = None,
    bands: object | None = None,
    updated_by: int | None = None,
    expected_revision: int | None = None,
    validate_actions: bool = False,
    bot_permissions: int | None = None,
    bot_top_role_position: int | None = None,
    quarantine_role_id: int | None = None,
    quarantine_role_position: int | None = None,
) -> tuple[RadarSettings, dict[str, dict[str, Any]]]:
    """サーバー防衛レーダーの設定を保存する（変更点を `{項目: {"old", "new"}}` で返す）。

    - プリセット（loose / standard / strict）を渡すと、そのプリセットのバンド・重みに戻す。
    - バンドや重みを個別に渡したときは `preset = custom` にする（次にプリセットを選ぶまで）。
    - `expected_revision` を渡すと、読んだときと同じ世代のときだけ保存する（同時編集の検出）。
    """
    now = _now()
    async with db.transaction() as conn:
        current = await _read_settings(conn, guild_id)
        if expected_revision is not None and current.stored and current.revision != int(expected_revision):
            raise RadarError(
                "ほかの操作でこのサーバーのレーダー設定が変更されました。画面を読み込み直してから、もう一度お試しください。"
            )
        new_enabled = current.enabled if enabled is None else coerce_bool(enabled, field_name="レーダーの有効")
        new_shadow = current.shadow_mode if shadow_mode is None else coerce_bool(shadow_mode, field_name="シャドウ運用")
        new_exempt = (
            current.exempt_role_ids
            if exempt_role_ids is None
            else validate_ids(exempt_role_ids, field_name="除外ロール", maximum=MAX_EXEMPT_ROLES)
        )
        new_notify = (
            current.notify_role_ids
            if notify_role_ids is None
            else validate_ids(notify_role_ids, field_name="通知先メンター", maximum=MAX_NOTIFY_ROLES)
        )
        new_log = (
            current.log_channel_id
            if log_channel_id is _UNSET
            else validate_channel_id(log_channel_id, field_name="ログチャンネル")
        )
        new_grace = current.grace_seconds if grace_seconds is None else validate_grace_seconds(grace_seconds)
        new_preset = current.preset
        new_bands = {band: current.bands[band] for band in BANDS}
        new_weights = {key: dict(value) for key, value in current.signal_weights.items()}
        new_caps = dict(current.category_caps)
        if preset is not None:
            chosen = validate_preset(preset)
            if chosen in {PRESET_LOOSE, PRESET_STANDARD, PRESET_STRICT}:
                new_bands = default_bands(chosen)
                new_weights = default_signal_weights()
            new_preset = chosen
        if bands is not None:
            new_bands = validate_bands(bands, base=new_bands)
            if new_preset != PRESET_CUSTOM:
                new_preset = PRESET_CUSTOM
        if signal_weights is not None:
            new_weights = validate_signal_weights(signal_weights)
            if new_preset != PRESET_CUSTOM:
                new_preset = PRESET_CUSTOM
        if category_caps is not None:
            new_caps = validate_category_caps(category_caps)
        # 個別変更を渡されても、値がそのプリセットの初期値と同じなら、プリセットを保つ
        # （画面をそのまま保存し直しただけで「カスタム」に変わらないように）。
        if new_preset == PRESET_CUSTOM and weights_equal(new_weights, default_signal_weights()):
            # 値がプリセットの初期値と完全に同じなら、そのプリセットとして扱う
            # （画面を読み込んでそのまま保存しただけで「カスタム」に変わらないように）。
            candidates: list[str] = []
            if preset is not None and validate_preset(preset) in {PRESET_LOOSE, PRESET_STANDARD, PRESET_STRICT}:
                candidates.append(validate_preset(preset))
            elif current.preset in {PRESET_LOOSE, PRESET_STANDARD, PRESET_STRICT}:
                candidates.append(current.preset)
            candidates.extend(item for item in (PRESET_STANDARD, PRESET_LOOSE, PRESET_STRICT) if item not in candidates)
            for candidate in candidates:
                if bands_equal(new_bands, default_bands(candidate)):
                    new_preset = candidate
                    break
        if validate_actions:
            # 有効なバンドの処置を Bot が実行できる構成か、保存の前に確かめる（fail-closed）。
            prospective = RadarSettings(
                guild_id=int(guild_id),
                enabled=new_enabled,
                shadow_mode=new_shadow,
                preset=new_preset,
                bands=new_bands,
                signal_weights=new_weights,
                category_caps=new_caps,
            )
            problem = action_config_problem(
                prospective,
                bot_permissions=bot_permissions,
                bot_top_role_position=bot_top_role_position,
                quarantine_role_id=quarantine_role_id,
                quarantine_role_position=quarantine_role_position,
            )
            if problem:
                raise RadarError(problem)
        changes: dict[str, dict[str, Any]] = {}
        for key, before, after in (
            ("enabled", current.enabled, new_enabled),
            ("shadow_mode", current.shadow_mode, new_shadow),
            ("preset", current.preset, new_preset),
            ("exempt_role_ids", current.exempt_role_ids, new_exempt),
            ("log_channel_id", current.log_channel_id, new_log),
            ("notify_role_ids", current.notify_role_ids, new_notify),
            ("grace_seconds", current.grace_seconds, new_grace),
            ("category_caps", current.category_caps, new_caps),
        ):
            if before != after:
                changes[key] = {"old": before, "new": after}
        for band in BANDS:
            before_band, after_band = current.bands[band], new_bands[band]
            for field_name in (
                "enabled",
                "threshold",
                "action",
                "duration_seconds",
                "auto_release",
                "require_mod_approval",
                "notify_channel_id",
            ):
                before = getattr(before_band, field_name)
                after = getattr(after_band, field_name)
                if before != after:
                    changes[f"bands.{band}.{field_name}"] = {"old": before, "new": after}
        for key in SIGNAL_KEYS:
            before_weight = dict(current.signal_weights.get(key) or {})
            after_weight = dict(new_weights.get(key) or {})
            if before_weight != after_weight:
                changes[f"signal_weights.{key}"] = {"old": before_weight, "new": after_weight}
        await conn.execute(
            """
            INSERT INTO radar_settings
                (guild_id, enabled, shadow_mode, preset, exempt_role_ids, log_channel_id,
                 notify_role_ids, grace_seconds, signal_weights, category_caps, revision, created_at,
                 updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                shadow_mode = excluded.shadow_mode,
                preset = excluded.preset,
                exempt_role_ids = excluded.exempt_role_ids,
                log_channel_id = excluded.log_channel_id,
                notify_role_ids = excluded.notify_role_ids,
                grace_seconds = excluded.grace_seconds,
                signal_weights = excluded.signal_weights,
                category_caps = excluded.category_caps,
                revision = radar_settings.revision + 1,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                int(guild_id),
                1 if new_enabled else 0,
                1 if new_shadow else 0,
                new_preset,
                _dump(new_exempt),
                new_log,
                _dump(new_notify),
                new_grace,
                _dump(new_weights),
                _dump(new_caps),
                now,
                now,
                updated_by,
            ),
        )
        for band in BANDS:
            value = new_bands[band]
            await conn.execute(
                """
                INSERT INTO radar_bands
                    (guild_id, band, enabled, threshold, action, duration_seconds, auto_release,
                     require_mod_approval, notify_channel_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, band) DO UPDATE SET
                    enabled = excluded.enabled,
                    threshold = excluded.threshold,
                    action = excluded.action,
                    duration_seconds = excluded.duration_seconds,
                    auto_release = excluded.auto_release,
                    require_mod_approval = excluded.require_mod_approval,
                    notify_channel_id = excluded.notify_channel_id
                """,
                (
                    int(guild_id),
                    band,
                    1 if value.enabled else 0,
                    value.threshold,
                    value.action,
                    value.duration_seconds,
                    1 if value.auto_release else 0,
                    1 if value.require_mod_approval else 0,
                    value.notify_channel_id,
                ),
            )
        saved = await _read_settings(conn, int(guild_id))
    return saved, changes


async def update_band(
    db: Database,
    guild_id: int,
    band: object,
    *,
    updated_by: int | None = None,
    **fields: object,
) -> tuple[RadarSettings, dict[str, dict[str, Any]]]:
    """1 つのバンドだけを変える（パネルの Modal 用。`preset` は custom になる）。"""
    key = validate_band(band)
    return await update_settings(
        db,
        guild_id,
        bands={key: dict(fields)},
        updated_by=updated_by,
    )


def describe_changes(changes: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """監査ログ・応答用の変更点（日本語）。"""
    labels = {
        "enabled": "レーダー",
        "shadow_mode": "シャドウ運用",
        "preset": "プリセット",
        "exempt_role_ids": "除外ロール",
        "log_channel_id": "ログチャンネル",
        "notify_role_ids": "通知先メンター",
        "grace_seconds": "猶予時間",
    }
    lines: list[str] = []
    for key, change in changes.items():
        before, after = change.get("old"), change.get("new")
        if key == "enabled":
            lines.append(f"レーダー: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}")
        elif key == "shadow_mode":
            lines.append(f"シャドウ運用: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}")
        elif key == "preset":
            lines.append(
                f"プリセット: {PRESET_LABELS.get(str(before), before)} → {PRESET_LABELS.get(str(after), after)}"
            )
        elif key == "grace_seconds":
            lines.append(f"猶予時間: {format_duration(before) or '0 秒'} → {format_duration(after) or '0 秒'}")
        elif key == "category_caps":
            before_caps = _json_dict(_dump(before))
            after_caps = _json_dict(_dump(after))
            parts = [
                f"{_category_label(category)} {before_caps.get(category, CATEGORY_CAPS[category])}"
                f"→{after_caps.get(category, CATEGORY_CAPS[category])}"
                for category in CATEGORY_CAPS
                if before_caps.get(category, CATEGORY_CAPS[category])
                != after_caps.get(category, CATEGORY_CAPS[category])
            ]
            if parts:
                lines.append("カテゴリ上限: " + " / ".join(parts))
        elif key == "log_channel_id":
            lines.append(f"ログチャンネル: {before or '未設定'} → {after or '未設定'}")
        elif key in {"exempt_role_ids", "notify_role_ids"}:
            lines.append(f"{labels[key]}: {len(_json_list(before))} 件 → {len(_json_list(after))} 件")
        elif key.startswith("bands."):
            _, band, field_name = key.split(".", 2)
            field_labels = {
                "enabled": "有効",
                "threshold": "しきい値",
                "action": "動作",
                "duration_seconds": "継続時間",
                "auto_release": "自動解除",
                "require_mod_approval": "Mod 承認",
                "notify_channel_id": "通知先",
            }
            name = f"{BAND_LABELS.get(band, band)}バンドの{field_labels.get(field_name, field_name)}"
            if field_name in {"enabled", "auto_release", "require_mod_approval"}:
                lines.append(f"{name}: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}")
            elif field_name == "action":
                lines.append(
                    f"{name}: {ACTION_LABELS.get(str(before), before)} → {ACTION_LABELS.get(str(after), after)}"
                )
            elif field_name == "duration_seconds":
                lines.append(f"{name}: {format_duration(before) or 'なし'} → {format_duration(after) or 'なし'}")
            else:
                lines.append(f"{name}: {before} → {after}")
        elif key.startswith("signal_weights."):
            signal = key.split(".", 1)[1]
            spec = SIGNAL_BY_KEY.get(signal)
            name = spec.label if spec else signal
            before_weight = _int_or_zero(_json_dict(_dump(before)).get("weight"))
            after_weight = _int_or_zero(_json_dict(_dump(after)).get("weight"))
            before_on = bool(_json_dict(_dump(before)).get("enabled", True))
            after_on = bool(_json_dict(_dump(after)).get("enabled", True))
            text = f"{name}: {before_weight} 点（{'ON' if before_on else 'OFF'}）"
            if (before_weight, before_on) != (after_weight, after_on):
                text += f" → {after_weight} 点（{'ON' if after_on else 'OFF'}）"
            lines.append(text)
        else:
            lines.append(f"{labels.get(key, key)}: 変更")
    return lines


# ---------------------------------------------------------------------------
# 監査ログ（パネルと Web の共通）
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class AuditEntry:
    id: int
    guild_id: int
    action: str
    actor_id: int | None
    actor_name: str
    summary: str
    changes: list[str]
    created_at: str


async def record_audit(
    db: Database,
    guild_id: int,
    *,
    action: str,
    summary: str,
    actor_id: int | None = None,
    actor_name: str = "",
    changes: Iterable[str] = (),
) -> None:
    """設定変更の監査ログを残す（Discord パネル・Web の両方から呼ぶ）。"""
    async with db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO radar_audit_logs (guild_id, action, actor_id, actor_name, summary, changes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(guild_id),
                _clean_text(action, limit=60),
                actor_id,
                _clean_text(actor_name, limit=80),
                _clean_text(summary, limit=200),
                _dump([str(line)[:200] for line in changes]),
                _now(),
            ),
        )


def _audit_row(row: Any) -> AuditEntry:
    return AuditEntry(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        action=str(row["action"]),
        actor_id=int(row["actor_id"]) if row["actor_id"] is not None else None,
        actor_name=str(row["actor_name"] or ""),
        summary=str(row["summary"] or ""),
        changes=[str(item) for item in _json_list(row["changes"])],
        created_at=str(row["created_at"]),
    )


async def list_audit(db: Database, guild_id: int, *, limit: int = 20) -> list[AuditEntry]:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM radar_audit_logs WHERE guild_id = ? ORDER BY id DESC LIMIT ?",
            (int(guild_id), clamp_limit(limit, default=20, maximum=100)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_audit_row(row) for row in rows]


# ---------------------------------------------------------------------------
# 採点・バンド・優先順位
# ---------------------------------------------------------------------------
def signal_points(
    spec: SignalSpec,
    facts: SignalFacts,
    *,
    weight: int,
    now: datetime | None = None,
) -> tuple[int, str]:
    """1 つのシグナルの点数と根拠（0 点なら根拠なし）。"""
    if weight <= 0:
        return 0, ""
    if spec.key == "new_account":
        hours = facts.account_age_hours
        if hours is None:
            return 0, ""
        if hours < 24:
            return weight, f"作成から {hours:.0f} 時間（24 時間未満）"
        if hours < 24 * 7:
            return weight // 2, f"作成から {hours / 24:.1f} 日（7 日未満）"
        return 0, ""
    if spec.key == "no_avatar":
        if facts.has_avatar is False:
            return weight, "アイコン画像が未設定"
        return 0, ""
    if spec.key == "join_burst":
        if facts.joins_10m >= 5:
            return weight, f"直近 10 分の参加 {facts.joins_10m} 人（5 人以上）"
        if facts.joins_10m >= 3:
            return weight // 2, f"直近 10 分の参加 {facts.joins_10m} 人（3 人以上）"
        return 0, ""
    if spec.key == "verify_failure":
        if facts.verify_failures >= 3:
            return weight, f"認証の失敗 {facts.verify_failures} 回（3 回以上）"
        if facts.verify_failures >= 1:
            return weight // 2, f"認証の失敗 {facts.verify_failures} 回"
        return 0, ""
    if spec.key == "prior_moderation":
        if facts.prior_actions_30d >= 1:
            return weight, f"直近 30 日の処分 {facts.prior_actions_30d} 件"
        if facts.prior_actions_90d >= 1:
            return weight // 2, f"直近 90 日の処分 {facts.prior_actions_90d} 件"
        return 0, ""
    return 0, ""


def score_facts(
    facts: SignalFacts,
    settings: RadarSettings,
    *,
    now: datetime | None = None,
) -> ScoreBreakdown:
    """事実から 0〜100 のスコアと根拠の内訳を作る（カテゴリ上限つき）。"""
    moment = now or datetime.now(UTC)
    expires = _iso(moment + timedelta(seconds=DECAY_SECONDS))
    items: list[ScoreItem] = []
    category_points: dict[str, int] = {}
    capped: dict[str, int] = {}
    for spec in SIGNALS:
        if not settings.signal_enabled(spec.key):
            continue
        points, detail = signal_points(spec, facts, weight=settings.weight(spec.key), now=moment)
        if points <= 0:
            continue
        limit = settings.cap(spec.category)
        used = category_points.get(spec.category, 0)
        remaining = max(0, limit - used)
        applied = min(points, remaining)
        if applied < points:
            capped[spec.category] = limit
        if applied <= 0:
            continue
        category_points[spec.category] = used + applied
        items.append(
            ScoreItem(
                key=spec.key,
                label=spec.label,
                category=spec.category,
                points=applied,
                detail=detail,
                source="radar",
                expires_at=expires,
            )
        )
    total = max(0, min(MAX_SCORE, sum(item.points for item in items)))
    return ScoreBreakdown(total=total, items=items, capped=capped)


def decayed_points(points: int, created_at: str, *, now: datetime | None = None) -> int:
    """証拠の点数を時間経過で減衰させる（`DECAY_SECONDS` で 0 点）。"""
    if points <= 0:
        return 0
    start = parse_iso(created_at)
    if start is None:
        return points
    moment = now or datetime.now(UTC)
    age = (moment - start).total_seconds()
    if age <= 0:
        return points
    if age >= DECAY_SECONDS:
        return 0
    # 四捨五入する（切り捨てだと、作った直後の再計算で 25 点が 24 点に減って見える）。
    return max(1, round(points * (1 - age / DECAY_SECONDS)))


def band_for_score(settings: RadarSettings, score: int) -> str:
    """スコアが入るバンド（有効なバンドのうち、いちばん高いしきい値）。"""
    band = BAND_NONE
    for key in BANDS:
        value = settings.bands.get(key)
        if value is None or not value.enabled:
            continue
        if score >= value.threshold:
            band = key
    return band


def priority_holder(state: PriorityState) -> str:
    """いま優先される機能（上のものが動いている間はレーダーは処置しない）。"""
    if state.lockdown_active:
        return PRIORITY_LOCKDOWN
    if state.verify_pending:
        return PRIORITY_VERIFY
    return PRIORITY_RADAR


def radar_defers(state: PriorityState) -> tuple[bool, str]:
    """レーダーがほかの機能へ譲るべきか（理由つき）。"""
    holder = priority_holder(state)
    if holder == PRIORITY_RADAR:
        return False, ""
    return True, f"{PRIORITY_LABELS.get(holder, holder)}が動いているため、レーダーは記録だけ行います。"


def action_config_problem(
    settings: RadarSettings,
    *,
    bot_permissions: int | None,
    bot_top_role_position: int | None,
    quarantine_role_id: int | None,
    quarantine_role_position: int | None,
) -> str | None:
    """有効なバンドの処置を実行できる構成か（保存時の fail-closed 検証）。

    `bot_permissions` は Discord の権限ビット（`administrator` は全権限として扱う）。`None` は
    「確認できない」で、そのときは保存しない（`validate_actions=True` の呼び出しだけ）。
    """
    if not settings.enabled:
        return None
    if bot_permissions is None:
        return "Bot の権限を確認できないため、この設定は保存できません（Bot を起動してから保存してください）。"
    administrator = bool(bot_permissions & PERMISSION_ADMINISTRATOR)
    bands = settings.band_list
    if any(band.enabled and band.action == ACTION_QUARANTINE for band in bands):
        if not (administrator or bot_permissions & PERMISSION_MANAGE_ROLES):
            return "「隔離」を使うバンドが有効ですが、Bot に「ロールの管理」権限がありません。"
        if quarantine_role_id is None:
            return "「隔離」を使うバンドが有効ですが、隔離ロールが未設定です（管理設定で隔離ロールを選んでください）。"
        if quarantine_role_position is None or bot_top_role_position is None:
            return "隔離ロールの位置を確認できないため、この設定は保存できません。"
        if quarantine_role_position >= bot_top_role_position:
            return "隔離ロールが Bot の最上位ロール以上にあります。Bot のロールを上へ移動してください。"
    if any(band.enabled and band.action == ACTION_TIMEOUT for band in bands) and not (
        administrator or bot_permissions & PERMISSION_MODERATE_MEMBERS
    ):
        return "「タイムアウト」を使うバンドが有効ですが、Bot に「メンバーをタイムアウト」権限がありません。"
    return None


def action_plan(
    settings: RadarSettings,
    band: str,
    *,
    priority: PriorityState | None = None,
    already_isolated: bool = False,
    already_timed_out: bool = False,
    within_grace: bool = False,
) -> ActionPlan:
    """スコアのバンドから「どうするか」を決める（Discord は実行しない）。

    - `enabled` が OFF・バンドが OFF・対象外（`none`）は記録のみ。
    - `antiraid` ロックダウン / `verify` が動いている間は証拠の追記だけ。
    - `shadow_mode` はキュー表示だけで自動処置なし。
    - 隔離中・タイムアウト中は時間を積み増さず証拠の追記だけ。
    - `require_mod_approval` はキューに入れて Mod の承認を待つ。キック / BAN は無い。
    - `within_grace`（入室から `grace_seconds` の猶予時間内）は、自動処置をせずキューへ回す
      （入ってすぐの誤検知で処置しないための観察時間）。
    """
    state = priority or PriorityState()
    if not settings.enabled:
        return ActionPlan(action=ACTION_LOG_ONLY, reason="レーダーが無効のため記録だけ行います。")
    if band == BAND_NONE:
        return ActionPlan(action=ACTION_LOG_ONLY, reason="しきい値に届いていないため記録だけ行います。")
    band_settings = settings.bands.get(band)
    if band_settings is None or not band_settings.enabled:
        return ActionPlan(
            action=ACTION_LOG_ONLY, reason=f"{BAND_LABELS.get(band, band)}バンドが無効のため記録だけ行います。"
        )
    defers, reason = radar_defers(state)
    if defers:
        return ActionPlan(action=ACTION_LOG_ONLY, evidence_only=True, reason=reason)
    action = band_settings.action
    if settings.shadow_mode:
        return ActionPlan(
            action=action,
            duration_seconds=band_settings.duration_seconds,
            queued=action != ACTION_LOG_ONLY,
            reason="シャドウ運用中のため、自動処置は行いません（キューと記録のみ）。",
        )
    if action == ACTION_LOG_ONLY:
        return ActionPlan(action=action, reason="記録のみの設定です。")
    if action == ACTION_QUARANTINE and already_isolated:
        return ActionPlan(
            action=action,
            duration_seconds=band_settings.duration_seconds,
            evidence_only=True,
            reason="すでに隔離中のため、時間を積み増さず証拠だけ追記します。",
        )
    if action == ACTION_TIMEOUT and already_timed_out:
        return ActionPlan(
            action=action,
            duration_seconds=band_settings.duration_seconds,
            evidence_only=True,
            reason="すでにタイムアウト中のため、時間を積み増さず証拠だけ追記します。",
        )
    if action == ACTION_EXTRA_VERIFY:
        return ActionPlan(
            action=action,
            queued=True,
            needs_verify=True,
            reason="追加の認証はキューから案内します（認証パネルで本人に認証を求めます）。",
        )
    if within_grace and action != ACTION_LOG_ONLY:
        return ActionPlan(
            action=action,
            duration_seconds=band_settings.duration_seconds,
            queued=True,
            reason=f"入室から猶予時間（{format_duration(settings.grace_seconds)}）内のため、自動処置はせずキューに入れます。",
        )
    if band_settings.require_mod_approval or action == ACTION_QUEUE:
        return ActionPlan(
            action=action,
            duration_seconds=band_settings.duration_seconds,
            queued=True,
            reason="Mod の承認を待つため、要確認キューに入れます。",
        )
    return ActionPlan(
        action=action,
        duration_seconds=band_settings.duration_seconds,
        execute=True,
        queued=False,
        needs_verify=action == ACTION_EXTRA_VERIFY,
    )


# ---------------------------------------------------------------------------
# 参加記録とインシデント
# ---------------------------------------------------------------------------
async def prior_actions(db: Database, guild_id: int, user_id: int, *, now: datetime | None = None) -> tuple[int, int]:
    """このサーバーでの過去の警告・処分の件数（直近 30 日 / 90 日）。"""
    moment = now or datetime.now(UTC)
    windows: list[int] = []
    for days in (30, 90):
        cutoff = _iso(moment - timedelta(days=days))
        async with db.read() as conn:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS total FROM punishments WHERE guild_id = ? AND user_id = ? AND created_at >= ?",
                (int(guild_id), int(user_id), cutoff),
            )
            row = await cursor.fetchone()
            await cursor.close()
        windows.append(int(row["total"]) if row is not None else 0)
    return windows[0], windows[1]


async def _count_joins(conn: Any, guild_id: int, *, now: datetime) -> int:
    cutoff = _iso(now - timedelta(seconds=RECENT_JOIN_SECONDS))
    cursor = await conn.execute(
        "SELECT COUNT(*) AS total FROM radar_join_events WHERE guild_id = ? AND created_at >= ?",
        (int(guild_id), cutoff),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row is not None else 0


async def record_join(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    joined_at: datetime,
    facts: SignalFacts | None = None,
    now: datetime | None = None,
) -> SignalFacts:
    """参加を記録し、直近の参加人数を数え直した事実を返す（シミュレーションの元データ）。

    同じ参加（ギルド・ユーザー・時刻）は一度だけ記録する（`UNIQUE`）。古い記録は
    `JOIN_RETENTION_DAYS` を過ぎたら掃除する。
    """
    moment = now or datetime.now(UTC)
    values = facts or SignalFacts()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM radar_join_events WHERE guild_id = ? AND user_id = ? AND joined_at = ?",
            (int(guild_id), int(user_id), _iso(joined_at)),
        )
        existing = await cursor.fetchone()
        await cursor.close()
        # 同じ参加（イベントの再送）は数え直さない（急増シグナルを水増ししない）。
        joins = await _count_joins(conn, guild_id, now=moment) + (0 if existing is not None else 1)
        values.joins_10m = max(values.joins_10m, joins)
        await conn.execute(
            """
            INSERT INTO radar_join_events (guild_id, user_id, joined_at, facts, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id, joined_at) DO UPDATE SET facts = excluded.facts
            """,
            (int(guild_id), int(user_id), _iso(joined_at), _dump(values.to_json()), _iso(moment)),
        )
        cutoff = _iso(moment - timedelta(days=JOIN_RETENTION_DAYS))
        await conn.execute(
            "DELETE FROM radar_join_events WHERE guild_id = ? AND created_at < ?", (int(guild_id), cutoff)
        )
    return values


def _row_incident(row: Any) -> Incident:
    return Incident(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        window_key=str(row["window_key"]),
        score=int(row["score"]),
        band=str(row["band"]),
        status=str(row["status"]),
        queued=bool(row["queued"]),
        shadow=bool(row["shadow"]),
        action=str(row["action"]),
        duration_seconds=int(row["duration_seconds"]) if row["duration_seconds"] is not None else None,
        facts=_json_dict(row["facts"]),
        signals=_json_list(row["signals"]),
        feedback=str(row["feedback"]) if row["feedback"] else None,
        feedback_by=int(row["feedback_by"]) if row["feedback_by"] is not None else None,
        decided_by=int(row["decided_by"]) if row["decided_by"] is not None else None,
        decided_at=str(row["decided_at"]) if row["decided_at"] else None,
        channel_id=int(row["channel_id"]) if row["channel_id"] is not None else None,
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def window_key(moment: datetime) -> str:
    """同じ時間窓（`INCIDENT_WINDOW_SECONDS`）を表すキー（冪等な集約に使う）。"""
    return str(int(moment.timestamp()) // INCIDENT_WINDOW_SECONDS)


async def get_incident(db: Database, guild_id: int, incident_id: int) -> Incident | None:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM radar_incidents WHERE guild_id = ? AND id = ?", (int(guild_id), int(incident_id))
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_incident(row) if row else None


async def incident_by_message(db: Database, message_id: int) -> Incident | None:
    """キューのメッセージからインシデントを引く（`custom_id` に動的な値を埋めない）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM radar_incidents WHERE message_id = ?", (int(message_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row_incident(row) if row else None


async def attach_message(db: Database, incident_id: int, *, channel_id: int, message_id: int) -> bool:
    """キューに投稿したメッセージをインシデントに紐づける（再投稿で上書き）。"""
    return bool(
        await db.write(
            "UPDATE radar_incidents SET channel_id = ?, message_id = ?, updated_at = ? WHERE id = ?",
            (int(channel_id), int(message_id), _now(), int(incident_id)),
        )
    )


async def add_evidence(db: Database, incident_id: int, items: Iterable[ScoreItem]) -> Incident | None:
    """インシデントに証拠を追記する（未対応のインシデントだけスコアとバンドを更新する）。

    - 同じシグナルの証拠は二度追記しない。
    - 時間減衰を反映した点数を **カテゴリ上限つきで** 合計し直す（初回の採点と同じ規則）。
    - すでに「問題なし」「対応済み」になったインシデントは、判断を後から書き換えない
      （証拠の行だけ残し、スコア・バンド・状態は変えない）。
    """
    new_items = [item for item in items if item.points > 0]
    if not new_items:
        return None
    now = datetime.now(UTC)
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM radar_incidents WHERE id = ?", (int(incident_id),))
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        settings = await _read_settings(conn, int(row["guild_id"]))
        existing = [str(_json_dict(item).get("key") or "") for item in _json_list(row["signals"])]
        for item in new_items:
            if item.key in existing:
                continue
            await conn.execute(
                """
                INSERT INTO radar_evidence
                    (incident_id, guild_id, user_id, signal, points, detail, source, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(incident_id),
                    int(row["guild_id"]),
                    int(row["user_id"]),
                    item.key,
                    item.points,
                    item.detail,
                    item.source,
                    item.expires_at,
                    _iso(now),
                ),
            )
        if str(row["status"]) != STATUS_OPEN:
            # 判断済みのインシデントは、監査のために証拠の行だけ残して内容（スコア・バンド・
            # シグナル・状態）を変えない。戻り値は**追記前の記録**（新しい証拠は `radar_evidence`
            # に残り、表示はそちらから引ける）。
            return _row_incident(row)
        cursor = await conn.execute("SELECT * FROM radar_evidence WHERE incident_id = ?", (int(incident_id),))
        evidence_rows = await cursor.fetchall()
        await cursor.close()
        signals: list[dict[str, Any]] = []
        category_points: dict[str, int] = {}
        for evidence_row in evidence_rows:
            spec = SIGNAL_BY_KEY.get(str(evidence_row["signal"]))
            if spec is None:
                continue
            points = decayed_points(int(evidence_row["points"]), str(evidence_row["created_at"]), now=now)
            if points <= 0:
                continue
            limit = settings.cap(spec.category)
            used = category_points.get(spec.category, 0)
            applied = max(0, min(points, limit - used))
            if applied <= 0:
                continue
            category_points[spec.category] = used + applied
            signals.append(
                {
                    "key": spec.key,
                    "label": spec.label,
                    "category": spec.category,
                    "points": applied,
                    "detail": str(evidence_row["detail"] or ""),
                    "source": str(evidence_row["source"] or ""),
                    "expires_at": str(evidence_row["expires_at"]) if evidence_row["expires_at"] else None,
                }
            )
        score = max(0, min(MAX_SCORE, sum(_int_or_zero(item.get("points")) for item in signals)))
        band = band_for_score(settings, score)
        await conn.execute(
            "UPDATE radar_incidents SET score = ?, band = ?, signals = ?, updated_at = ? WHERE id = ?",
            (score, band, _dump(signals), _iso(now), int(incident_id)),
        )
        cursor = await conn.execute("SELECT * FROM radar_incidents WHERE id = ?", (int(incident_id),))
        saved = await cursor.fetchone()
        await cursor.close()
    return _row_incident(saved) if saved else None


async def mark_queued(db: Database, incident_id: int) -> bool:
    """未対応のインシデントを要確認キューに載せる（自動処置に失敗したときなど）。"""
    return bool(
        await db.write(
            "UPDATE radar_incidents SET queued = 1, updated_at = ? WHERE id = ? AND status = ?",
            (_now(), int(incident_id), STATUS_OPEN),
        )
    )


async def _sync_open_incident(db: Database, incident: Incident, plan: ActionPlan, settings: RadarSettings) -> Incident:
    """未対応インシデントの動作・キュー状態を、最新の判断に合わせる（判断済みは触らない）。"""
    async with db.transaction() as conn:
        await conn.execute(
            """
            UPDATE radar_incidents
            SET action = ?, duration_seconds = ?, queued = ?, shadow = ?, updated_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                plan.action,
                plan.duration_seconds,
                1 if plan.queued else 0,
                1 if settings.shadow_mode else 0,
                _now(),
                incident.id,
                STATUS_OPEN,
            ),
        )
        cursor = await conn.execute("SELECT * FROM radar_incidents WHERE id = ?", (incident.id,))
        row = await cursor.fetchone()
        await cursor.close()
    return _row_incident(row) if row else incident


async def evaluate_join(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    facts: SignalFacts,
    joined_at: datetime,
    priority: PriorityState | None = None,
    already_isolated: bool = False,
    already_timed_out: bool = False,
    now: datetime | None = None,
) -> RadarDecision:
    """参加 1 件を採点し、インシデントを作る / 集約する（Discord は触らない）。

    - レーダーが無効なら参加記録だけ残して終わる（シミュレーション用）。
    - 同一ユーザー・同一時間窓は 1 件のインシデントに集約する（冪等）。既にある
      インシデントには、まだ無いシグナルの証拠だけを追記する。
    """
    moment = now or datetime.now(UTC)
    await record_join(db, guild_id, user_id, joined_at=joined_at, facts=facts, now=moment)
    settings = await get_settings(db, guild_id)
    breakdown = score_facts(facts, settings, now=moment)
    band = band_for_score(settings, breakdown.total)
    joined = joined_at if joined_at.tzinfo is not None else joined_at.replace(tzinfo=UTC)
    within_grace = (
        settings.grace_seconds > 0 and (moment - joined.astimezone(UTC)).total_seconds() < settings.grace_seconds
    )
    plan = action_plan(
        settings,
        band,
        priority=priority,
        already_isolated=already_isolated,
        already_timed_out=already_timed_out,
        within_grace=within_grace,
    )
    if not settings.enabled:
        return RadarDecision(incident=None, breakdown=breakdown, band=band, plan=plan, created=False, settings=settings)
    key = window_key(moment)
    now_text = _iso(moment)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM radar_incidents WHERE guild_id = ? AND user_id = ? AND window_key = ?",
            (int(guild_id), int(user_id), key),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None:
            incident = _row_incident(row)
            created = False
        else:
            cursor = await conn.execute(
                """
                INSERT INTO radar_incidents
                    (guild_id, user_id, window_key, score, band, status, queued, shadow, action,
                     duration_seconds, facts, signals, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id, window_key) DO NOTHING
                """,
                (
                    int(guild_id),
                    int(user_id),
                    key,
                    breakdown.total,
                    band,
                    STATUS_OPEN,
                    1 if plan.queued else 0,
                    1 if settings.shadow_mode else 0,
                    plan.action,
                    plan.duration_seconds,
                    _dump(facts.to_json()),
                    _dump(breakdown.items_json()),
                    now_text,
                    now_text,
                ),
            )
            incident_id = int(cursor.lastrowid or 0)
            await cursor.close()
            if not incident_id:
                # 同時に同じ窓のインシデントを作った（一意索引）。既存の 1 件に集約する。
                cursor = await conn.execute(
                    "SELECT * FROM radar_incidents WHERE guild_id = ? AND user_id = ? AND window_key = ?",
                    (int(guild_id), int(user_id), key),
                )
                row = await cursor.fetchone()
                await cursor.close()
                if row is None:
                    raise RadarError("インシデントを保存できませんでした。もう一度お試しください。")
                incident = _row_incident(row)
                created = False
            else:
                for item in breakdown.items:
                    await conn.execute(
                        """
                        INSERT INTO radar_evidence
                            (incident_id, guild_id, user_id, signal, points, detail, source, expires_at, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            incident_id,
                            int(guild_id),
                            int(user_id),
                            item.key,
                            item.points,
                            item.detail,
                            item.source,
                            item.expires_at,
                            now_text,
                        ),
                    )
                cursor = await conn.execute("SELECT * FROM radar_incidents WHERE id = ?", (incident_id,))
                saved = await cursor.fetchone()
                await cursor.close()
                if saved is None:
                    raise RadarError("インシデントを保存できませんでした。もう一度お試しください。")
                incident = _row_incident(saved)
                created = True
    if not created:
        settled_plan = ActionPlan(
            action=ACTION_LOG_ONLY,
            evidence_only=True,
            reason="すでに判断済みのインシデントのため、証拠だけを追記します（処置・キューの投稿はしません）。",
        )
        if incident.status != STATUS_OPEN:
            plan = settled_plan
        updated = await add_evidence(db, incident.id, breakdown.items)
        if updated is not None:
            incident = updated
        if incident.status == STATUS_OPEN:
            # `add_evidence()` は保存済みの全証拠（減衰・カテゴリ上限つき）でスコアを計算し直すため、
            # 動作もその時点のバンドから選び直す（新しい参加の事実だけで選ばない）。
            plan = action_plan(
                settings,
                band_for_score(settings, incident.score),
                priority=priority,
                already_isolated=already_isolated,
                already_timed_out=already_timed_out,
                within_grace=within_grace,
            )
            incident = await _sync_open_incident(db, incident, plan, settings)
        elif not plan.evidence_only:
            plan = settled_plan
    return RadarDecision(
        incident=incident, breakdown=breakdown, band=incident.band, plan=plan, created=created, settings=settings
    )


async def list_queue(db: Database, guild_id: int, *, limit: int = 10) -> list[Incident]:
    """要確認キュー（未対応のインシデント）を新しい順に返す。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT * FROM radar_incidents
            WHERE guild_id = ? AND status = ? AND queued = 1
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (int(guild_id), STATUS_OPEN, clamp_limit(limit, default=10, maximum=50)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_incident(row) for row in rows]


async def count_queue(db: Database, guild_id: int) -> int:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total FROM radar_incidents WHERE guild_id = ? AND status = ? AND queued = 1",
            (int(guild_id), STATUS_OPEN),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return int(row["total"]) if row is not None else 0


async def recent_incidents(db: Database, guild_id: int, *, limit: int = 10) -> list[Incident]:
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM radar_incidents WHERE guild_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
            (int(guild_id), clamp_limit(limit, default=10, maximum=50)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_incident(row) for row in rows]


async def claim(
    db: Database,
    guild_id: int,
    incident_id: int,
    *,
    actor_id: int | None = None,
    now: datetime | None = None,
) -> Incident | None:
    """要確認インシデントの判断を確保する（確保できた 1 人だけが Discord の処置を行う）。

    `open`（未対応）または `STALE_APPROVING_SECONDS` を過ぎた `approving`（処理が中断された回）
    だけを確保できる。同時に 2 人が承認しても、処置が二重に走らない。
    """
    moment = now or datetime.now(UTC)
    cutoff = _iso(moment - timedelta(seconds=STALE_APPROVING_SECONDS))
    text = _iso(moment)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            """
            UPDATE radar_incidents
            SET status = ?, decided_by = ?, decided_at = ?, updated_at = ?
            WHERE guild_id = ? AND id = ?
              AND (status = ? OR (status = ? AND (decided_at IS NULL OR decided_at < ?)))
            """,
            (
                STATUS_APPROVING,
                actor_id,
                text,
                text,
                int(guild_id),
                int(incident_id),
                STATUS_OPEN,
                STATUS_APPROVING,
                cutoff,
            ),
        )
        claimed = bool(cursor.rowcount)
        await cursor.close()
        if not claimed:
            return None
        cursor = await conn.execute(
            "SELECT * FROM radar_incidents WHERE guild_id = ? AND id = ?", (int(guild_id), int(incident_id))
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_incident(row) if row else None


async def release_claim(db: Database, guild_id: int, incident_id: int) -> bool:
    """確保したが処置できなかったとき、インシデントを未対応へ戻す（やり直せるようにする）。"""
    return bool(
        await db.write(
            "UPDATE radar_incidents SET status = ?, updated_at = ? WHERE guild_id = ? AND id = ? AND status = ?",
            (STATUS_OPEN, _now(), int(guild_id), int(incident_id), STATUS_APPROVING),
        )
    )


async def settle(
    db: Database,
    guild_id: int,
    incident_id: int,
    *,
    status: str,
    actor_id: int | None = None,
    feedback: str | None = None,
    note: str = "",
) -> Incident | None:
    """要確認のインシデントを「対応済み」「問題なし」にする（未対応・対応中の 1 回だけ）。

    同じインシデントを二度処理しない（条件付き UPDATE）。間違って押した場合も、
    記録は書き換えず、スタッフが Discord 側で手動対応する運用にする。
    """
    if status not in {STATUS_APPROVED, STATUS_DISMISSED}:
        raise RadarError("インシデントの状態は approved / dismissed だけにできます。")
    chosen_feedback = feedback or (FEEDBACK_CORRECT if status == STATUS_APPROVED else FEEDBACK_FALSE_POSITIVE)
    if chosen_feedback not in FEEDBACK_LABELS:
        raise RadarError("フィードバックは correct / false_positive から選んでください。")
    now = _now()
    placeholders = ", ".join("?" for _ in SETTLEABLE_STATUSES)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            f"SELECT * FROM radar_incidents WHERE guild_id = ? AND id = ? AND status IN ({placeholders})",
            (int(guild_id), int(incident_id), *SETTLEABLE_STATUSES),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        await conn.execute(
            f"""
            UPDATE radar_incidents
            SET status = ?, feedback = ?, feedback_by = ?, decided_by = ?, decided_at = ?, updated_at = ?
            WHERE guild_id = ? AND id = ? AND status IN ({placeholders})
            """,
            (
                status,
                chosen_feedback,
                actor_id,
                actor_id,
                now,
                now,
                int(guild_id),
                int(incident_id),
                *SETTLEABLE_STATUSES,
            ),
        )
        cursor = await conn.execute(
            "SELECT * FROM radar_incidents WHERE guild_id = ? AND id = ?", (int(guild_id), int(incident_id))
        )
        saved = await cursor.fetchone()
        await cursor.close()
    if saved is None:
        return None
    await record_audit(
        db,
        guild_id,
        action=f"radar.incident.{'approve' if status == STATUS_APPROVED else 'dismiss'}",
        summary=f"インシデント #{incident_id} を {STATUS_LABELS[status]} にしました{('（' + note + '）') if note else ''}",
        actor_id=actor_id,
        changes=[f"状態: {STATUS_LABELS[status]}", f"フィードバック: {FEEDBACK_LABELS[chosen_feedback]}"],
    )
    return _row_incident(saved)


# --------------------------------------------------------------------------- #
# 時間付きの隔離（auto_release）
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Release:
    id: int
    guild_id: int
    incident_id: int
    user_id: int
    action: str
    role_id: int | None
    release_at: str
    status: str
    created_at: str
    updated_at: str


def _release_row(row: Any) -> Release:
    return Release(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        incident_id=int(row["incident_id"]),
        user_id=int(row["user_id"]),
        action=str(row["action"]),
        role_id=int(row["role_id"]) if row["role_id"] is not None else None,
        release_at=str(row["release_at"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


async def schedule_release(
    db: Database,
    *,
    guild_id: int,
    incident_id: int,
    user_id: int,
    action: str,
    role_id: int | None,
    release_at: datetime,
) -> int:
    """隔離の解除予定を残す（再起動しても `due_releases()` で拾える）。"""
    now = _now()
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE radar_releases SET status = 'superseded', updated_at = ? "
            "WHERE incident_id = ? AND status = 'pending'",
            (now, int(incident_id)),
        )
        cursor = await conn.execute(
            """
            INSERT INTO radar_releases
                (guild_id, incident_id, user_id, action, role_id, release_at, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (int(guild_id), int(incident_id), int(user_id), action, role_id, _iso(release_at), now, now),
        )
        release_id = int(cursor.lastrowid or 0)
        await cursor.close()
    return release_id


async def due_releases(db: Database, *, now: datetime | None = None, limit: int = 20) -> list[Release]:
    """解除予定の時刻を過ぎた `pending` の一覧（全ギルド）。"""
    moment = now or datetime.now(UTC)
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM radar_releases WHERE status = 'pending' AND release_at <= ? "
            "ORDER BY release_at ASC, id ASC LIMIT ?",
            (_iso(moment), clamp_limit(limit, default=20, maximum=100)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_release_row(row) for row in rows]


async def finish_release(db: Database, release_id: int, *, status: str = "done") -> bool:
    """解除予定の結果を残す（`pending` の行だけを更新する）。"""
    if status not in {"done", "skipped", "failed"}:
        raise RadarError("解除の結果は done / skipped / failed から選んでください。")
    return bool(
        await db.write(
            "UPDATE radar_releases SET status = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
            (status, _now(), int(release_id)),
        )
    )


# ---------------------------------------------------------------------------
# シミュレーションプレビュー
# ---------------------------------------------------------------------------
async def simulate(
    db: Database,
    guild_id: int,
    settings: RadarSettings,
    *,
    limit: int = SIMULATION_LIMIT,
    now: datetime | None = None,
) -> Simulation:
    """直近の参加記録に現在の設定を当てて、各バンドに何人入るかを計算する。

    保存済みの**生の事実**（アカウント年齢・同時参加数など）に、渡された設定の重みを
    当て直す。Discord は触らず、DB にも書き込まない。
    """
    moment = now or datetime.now(UTC)
    bound = clamp_limit(limit, default=SIMULATION_LIMIT, maximum=1000)
    async with db.read() as conn:
        cursor = await conn.execute(
            """
            SELECT * FROM radar_join_events WHERE guild_id = ?
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (int(guild_id), bound + 1),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
    capped = len(rows) > bound
    counts: dict[str, int] = {band: 0 for band in BANDS}
    counts[BAND_NONE] = 0
    samples: list[SimulatedJoin] = []
    for row in rows[:bound]:
        facts = SignalFacts.from_json(row["facts"])
        breakdown = score_facts(facts, settings, now=moment)
        band = band_for_score(settings, breakdown.total)
        counts[band] = counts.get(band, 0) + 1
        samples.append(
            SimulatedJoin(
                user_id=int(row["user_id"]),
                joined_at=str(row["joined_at"]),
                score=breakdown.total,
                band=band,
                lines=breakdown.lines,
            )
        )
    return Simulation(total=len(samples), counts=counts, samples=samples, capped=capped)


async def recent_joins(db: Database, guild_id: int, *, limit: int = SIMULATION_LIMIT) -> list[tuple[int, str, str]]:
    """直近の参加記録（ユーザー・参加時刻・記録時刻）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT user_id, joined_at, created_at FROM radar_join_events WHERE guild_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (int(guild_id), clamp_limit(limit, default=SIMULATION_LIMIT, maximum=1000)),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [(int(row["user_id"]), str(row["joined_at"]), str(row["created_at"])) for row in rows]


__all__ = [
    "ACTION_EXTRA_VERIFY",
    "ACTION_LABELS",
    "ACTION_LOG_ONLY",
    "ACTION_QUARANTINE",
    "ACTION_QUEUE",
    "ACTION_TIMEOUT",
    "ACTIONS",
    "BANDS",
    "BAND_HIGH",
    "BAND_LABELS",
    "BAND_LOW",
    "BAND_MID",
    "BAND_NONE",
    "BAND_NONE_LABEL",
    "CATEGORY_CAPS",
    "DEFAULT_GRACE_SECONDS",
    "DEFAULT_SIGNAL_WEIGHTS",
    "MAX_GRACE_SECONDS",
    "MAX_SIGNAL_WEIGHT",
    "PRESETS",
    "PRESET_CUSTOM",
    "PRESET_LABELS",
    "PRESET_LOOSE",
    "PRESET_STANDARD",
    "PRESET_STRICT",
    "PRIORITY_LABELS",
    "PriorityState",
    "RadarError",
    "RadarSettings",
    "SIGNALS",
    "SIGNAL_KEYS",
    "SignalFacts",
    "Simulation",
    "STATUS_APPROVED",
    "STATUS_DISMISSED",
    "STATUS_LABELS",
    "STATUS_OPEN",
    "action_plan",
    "add_evidence",
    "attach_message",
    "band_for_score",
    "count_queue",
    "decayed_points",
    "default_settings",
    "describe_changes",
    "evaluate_join",
    "format_duration",
    "get_incident",
    "get_settings",
    "has_settings",
    "incident_by_message",
    "list_audit",
    "list_queue",
    "prior_actions",
    "radar_defers",
    "record_audit",
    "record_join",
    "recent_incidents",
    "recent_joins",
    "score_facts",
    "settings_snapshot",
    "settle",
    "simulate",
    "update_band",
    "update_settings",
    "validate_band",
    "validate_preset",
    "validate_signal_weights",
    "window_key",
]
