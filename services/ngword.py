"""NGワードフィルタ（単語・フレーズ・正規表現）の判定・設定・保存。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。メッセージ本文を
「日本語の崩し書き」に対抗できるよう正規化してから、登録した単語・フレーズ
（部分一致）と正規表現に照合する。

**判定の考え方（誤爆防止・ReDoS 対策）**:
- **正規化（単語・フレーズ）**: NFKC（全角→半角・半角カナ→全角カナ）→ ゼロ幅文字・
  不可視文字の除去 → 小文字化 → カタカナ→ひらがな → 長音「ー」の除去 → 空白・記号・
  絵文字などの区切り文字を除去して連結する。これにより `d i s c o r d . g g`、
  `discord[.]gg`、`ばーか`、`ば・か` のような崩し書きも同じ形になる（`compact`）。
- **英語の単語境界**: 単語の先頭・末尾が ASCII 英数字のときだけ、正規化前の本文で
  直前・直後が ASCII 英数字なら「長い英単語の一部」とみなして一致にしない
  （`ass` が `class` に一致する等の誤爆を防ぐ。日本語・かなは部分一致のまま）。
- **正規表現**: 正規化した本文（NFKC・不可視文字除去・小文字化・空白の圧縮のみ）に
  照合する。後方参照・入れ子の繰り返し（例: `(a+)+`）・大きすぎる繰り返し回数は
  登録時に拒否する（Python の `re` にはタイムアウトが無いため、ReDoS を静的に防ぐ）。
- **誤爆防止**: コードブロック（```` ``` ````）・インラインコード（`` `…` ``）・
  カスタム絵文字・メンションは照合の対象から外す。長さ・本数に上限を設ける
  （単語 200 語・1 語 100 文字、正規表現 20 本・1 本 100 文字）。
- **生メッセージ本文は保存しない**: 検知は既存の `detections`（ルール `ngword`）と
  監査ログ（メタ情報のみ）に記録し、本文そのものは永続化しない。

この層は `discord` を import しない（Cog と Web ダッシュボードで共有する）。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from services import dashboard, tuning
from services.database import Database
from services.revision import RevisionConflict, current_revision, normalize_revision

logger = logging.getLogger(__name__)

KIND_WORD = "word"
KIND_REGEX = "regex"
KINDS: tuple[str, ...] = (KIND_WORD, KIND_REGEX)
KIND_LABELS: dict[str, str] = {
    KIND_WORD: "単語・フレーズ",
    KIND_REGEX: "正規表現",
}

ACTION_DELETE = "delete"
ACTION_HEAT = "heat"
ACTION_WARN = "warn"
ACTIONS: tuple[str, ...] = (ACTION_DELETE, ACTION_HEAT, ACTION_WARN)
ACTION_LABELS: dict[str, str] = {
    ACTION_DELETE: "削除のみ",
    ACTION_HEAT: "削除＋Heat加算（段階的処置）",
    ACTION_WARN: "削除＋警告",
}
ACTION_DESCRIPTIONS: dict[str, str] = {
    ACTION_DELETE: "一致した投稿を削除します（Heat は加算しません）。",
    ACTION_HEAT: "削除して Heat を加算し、Heat に応じた段階的処置を行います（初回の BAN はしません）。",
    ACTION_WARN: "削除して警告します（処罰履歴に警告を記録します）。",
}

# 登録数の上限（DB・照合処理の肥大化を防ぐ）。
MAX_WORDS = 200
MAX_REGEXES = 20
# 1 件の長さの上限。
MAX_WORD_LENGTH = 100
MAX_REGEX_LENGTH = 100
# 単語の最小長（正規化後）。1 文字の語は誤爆しやすいので拒否する。
MIN_WORD_LENGTH = 2
# 正規表現の `{m,n}` に書ける繰り返し回数の上限。
MAX_REGEX_REPEAT = 50
# 除外ロール・除外チャンネルの上限。
MAX_EXCLUDED_ROLES = 50
MAX_EXCLUDED_CHANNELS = 50
# 1 メッセージで照合する本文の長さの上限（Discord の本文上限は 2000 文字）。
MAX_SCAN_CHARS = 2000
# 前処理（コードブロック除去など）に渡す入力の上限（極端に長い入力で重くしない）。
MAX_INPUT_CHARS = 4000
# `/filter test` で受け付ける文章の上限。
MAX_TEST_CHARS = 1000
# 画面に出す正規化後の本文の長さ。
MAX_NORMALIZED_PREVIEW = 200


@dataclass(slots=True)
class NgwordSettings:
    """ギルド単位の NGワードフィルタ設定（既定は OFF・削除のみ）。"""

    guild_id: int
    enabled: bool = False
    action: str = ACTION_DELETE
    excluded_role_ids: list[int] = field(default_factory=list)
    excluded_channel_ids: list[int] = field(default_factory=list)
    updated_at: str | None = None
    updated_by: int | None = None

    @property
    def excluded_role_set(self) -> set[int]:
        """免除に使うロール（`@everyone` は除外）。"""
        return {role_id for role_id in self.excluded_role_ids if role_id != self.guild_id}

    @property
    def excluded_channel_set(self) -> set[int]:
        return set(self.excluded_channel_ids)


@dataclass(slots=True)
class NgwordEntry:
    """登録した 1 語（単語・フレーズ）または 1 本の正規表現。"""

    id: int
    guild_id: int
    kind: str
    pattern: str
    match_key: str
    created_at: str
    created_by: int | None


@dataclass(slots=True)
class WordAddResult:
    """一括追加の結果。"""

    added: list[NgwordEntry] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class NormalizedText:
    """照合用に正規化した本文。

    - `boundary`: 単語正規化の区切り文字を残した形（英単語の境界判定に使う）
    - `compact`: 区切り文字（空白・記号・絵文字など）を除いて連結した形（単語の照合に使う）
    - `index_map`: `compact[i]` が `boundary` の何文字目か
    - `regex_text`: 正規表現に渡す本文（NFKC・不可視文字除去・小文字化・空白圧縮のみ）
    """

    boundary: str
    compact: str
    index_map: tuple[int, ...]
    regex_text: str


_SETTABLE = {"enabled", "action", "excluded_role_ids", "excluded_channel_ids"}

# コードブロック・インラインコード・カスタム絵文字・Discord のメンション/タイムスタンプ。
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]{0,1000}`")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_~]{1,64}:\d{5,25}>")
_DISCORD_MARKUP_RE = re.compile(r"<@[!&]?\d{5,25}>|<#\d{5,25}>|<t:-?\d{1,13}(?::[A-Za-z])?>|<id:[A-Za-z_-]{1,32}>")
_WHITESPACE_RE = re.compile(r"\s+")
_BRACE_QUANT_RE = re.compile(r"\{\d+(?:,\d*)?\}")
_FLAG_GROUP_RE = re.compile(r"[aiLmsux-]+(?::|\))")

# ゼロ幅・制御用の不可視文字（カテゴリ Cf だけでは拾えないものも明示する）。
_INVISIBLE_CODE_POINTS = frozenset(
    {
        0x00AD,  # SOFT HYPHEN
        0x034F,  # COMBINING GRAPHEME JOINER
        0x061C,  # ARABIC LETTER MARK
        0x115F,  # HANGUL CHOSEONG FILLER
        0x1160,  # HANGUL JUNGSEONG FILLER
        0x17B4,  # KHMER VOWEL INHERENT AQ
        0x17B5,  # KHMER VOWEL INHERENT AA
        0x180E,  # MONGOLIAN VOWEL SEPARATOR
        0x3164,  # HANGUL FILLER
        0xFFA0,  # HALFWIDTH HANGUL FILLER
        0xFEFF,  # ZERO WIDTH NO-BREAK SPACE (BOM)
    }
)


def _is_invisible(ch: str) -> bool:
    """ゼロ幅文字・書字方向制御・異体字セレクタ・タグ文字などの不可視文字か。"""
    cp = ord(ch)
    if cp in _INVISIBLE_CODE_POINTS:
        return True
    if 0x200B <= cp <= 0x200F or 0x202A <= cp <= 0x202E or 0x2060 <= cp <= 0x206F:
        return True
    if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
        return True
    if 0xE0000 <= cp <= 0xE007F:
        return True
    return unicodedata.category(ch) == "Cf"


def _drop_invisible_and_controls(raw: str) -> str:
    """NFKC 正規化し、不可視文字を消し、制御文字を空白にする。"""
    text = unicodedata.normalize("NFKC", raw)
    out: list[str] = []
    for ch in text:
        if _is_invisible(ch):
            continue
        if unicodedata.category(ch) in {"Cc", "Cs"}:
            out.append(" ")
            continue
        out.append(ch)
    return "".join(out)


def _unify_kana_and_drop_long(text: str) -> str:
    """カタカナ→ひらがなに揃え、長音「ー」を取り除く（崩し書き対策）。"""
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        if 0x30A1 <= cp <= 0x30F6:
            ch = chr(cp - 0x60)
        elif ch == "\u30fc":  # 長音「ー」
            continue
        out.append(ch)
    return "".join(out)


def _normalize_word_text(raw: str) -> str:
    """単語・フレーズ照合用の正規化（区切り文字は残す）。"""
    text = _drop_invisible_and_controls(raw)
    text = _unify_kana_and_drop_long(text)
    text = text.casefold()
    return _WHITESPACE_RE.sub(" ", text).strip()


def _normalize_regex_text(raw: str) -> str:
    """正規表現に渡す本文の正規化（全角→半角・不可視文字除去・小文字化・空白圧縮）。"""
    text = _drop_invisible_and_controls(raw).casefold()
    return _WHITESPACE_RE.sub(" ", text).strip()


def _is_separator(ch: str) -> bool:
    """単語の照合で取り除く区切り文字（空白・句読点・記号・絵文字など）。"""
    if ch.isspace():
        return True
    return unicodedata.category(ch)[0] in {"P", "S", "Z", "C"}


def _compact(text: str) -> str:
    return "".join(ch for ch in text if not _is_separator(ch))


def normalize_text(raw: str) -> NormalizedText:
    """本文を照合用に正規化する。"""
    boundary = _normalize_word_text(raw)
    compact_chars: list[str] = []
    index_map: list[int] = []
    for index, ch in enumerate(boundary):
        if _is_separator(ch):
            continue
        compact_chars.append(ch)
        index_map.append(index)
    return NormalizedText(
        boundary=boundary,
        compact="".join(compact_chars),
        index_map=tuple(index_map),
        regex_text=_normalize_regex_text(raw),
    )


def normalize_word(raw: str) -> str:
    """単語・フレーズを照合キー（コンパクト形）にする。"""
    return _compact(_normalize_word_text(raw))


def strip_non_content(content: str) -> str:
    """判定の対象から外す部分（コードブロック・インラインコード・カスタム絵文字・メンション）を取り除く。"""
    text = str(content or "")[:MAX_INPUT_CHARS]
    text = _CODE_FENCE_RE.sub(" ", text)
    text = _INLINE_CODE_RE.sub(" ", text)
    text = _CUSTOM_EMOJI_RE.sub(" ", text)
    text = _DISCORD_MARKUP_RE.sub(" ", text)
    return text[:MAX_SCAN_CHARS].strip()


def _clip_preview(text: str) -> str:
    if len(text) <= MAX_NORMALIZED_PREVIEW:
        return text
    return text[: MAX_NORMALIZED_PREVIEW - 1] + "…"


def normalize_preview(content: str) -> tuple[str, str]:
    """画面・`/filter test` に出す「正規化後の本文」の (単語照合用, 正規表現用)。"""
    normalized = normalize_text(strip_non_content(content))
    return _clip_preview(normalized.compact), _clip_preview(normalized.regex_text)


# --------------------------------------------------------------------------- #
# 検証
# --------------------------------------------------------------------------- #
def _strict_bool(value: Any, *, field_name: str = "有効/無効") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name} は true / false で指定してください。")


def _safe_action(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in ACTIONS else ACTION_DELETE


def validate_action(value: Any) -> str:
    """処置（delete / heat / warn）を検証する。"""
    text = str(value or "").strip().lower()
    if text not in ACTIONS:
        raise ValueError(
            "action には `delete`（削除のみ）・`heat`（Heat加算）・`warn`（警告）のいずれかを指定してください。"
        )
    return text


def validate_word(raw: Any) -> tuple[str, str]:
    """単語・フレーズを検証して (表示用, 照合キー) を返す。"""
    if not isinstance(raw, str):
        raise ValueError("単語は文字列で指定してください。")
    text = raw.strip()
    if not text:
        raise ValueError("単語を入力してください。")
    if len(text) > MAX_WORD_LENGTH:
        raise ValueError(f"1 語は {MAX_WORD_LENGTH} 文字以内にしてください。")
    if any(unicodedata.category(ch) in {"Cc", "Cf", "Cs"} or _is_invisible(ch) for ch in text):
        raise ValueError("改行・制御文字・不可視文字は使えません。")
    key = normalize_word(text)
    if len(key) < MIN_WORD_LENGTH:
        raise ValueError(f"記号や空白を除いて {MIN_WORD_LENGTH} 文字以上の単語にしてください。")
    if len(key) > MAX_WORD_LENGTH:
        raise ValueError(f"正規化した単語は {MAX_WORD_LENGTH} 文字以内にしてください。")
    return text, key


def _brace_repeat_max(quantifier: str) -> int:
    """`{m}` / `{m,}` / `{m,n}` の最大繰り返し回数（上限なしは最大値扱い）。"""
    inner = quantifier[1:-1]
    if "," not in inner:
        return int(inner)
    upper = inner.split(",", 1)[1]
    return int(upper) if upper else MAX_REGEX_REPEAT + 1


def _regex_structure_problem(pattern: str) -> str | None:
    """ReDoS の危険がある構文（後方参照・入れ子の繰り返し・大きな繰り返し）を拒否する。"""
    stack: list[bool] = []  # 各グループが「量指定子または選択（|）を含むか」
    i = 0
    n = len(pattern)
    in_class = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = pattern[i + 1]
                if nxt in "123456789" or nxt == "g":
                    return "後方参照（\\1・\\g など）は使えません。"
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            # 文字クラスの先頭の `^`・`]`（リテラル）を読み飛ばす。
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            continue
        if ch == "(":
            if pattern.startswith("(?P=", i):
                return "後方参照（(?P=name)）は使えません。"
            stack.append(False)
            i += 1
            if i < n and pattern[i] == "?":
                rest = pattern[i + 1 :]
                if rest.startswith((":", "=", "!")):
                    i += 2
                elif pattern.startswith(("(?<=", "(?<!"), i - 1):
                    i += 3
                elif rest.startswith("P<"):
                    close = pattern.find(">", i + 2)
                    if close == -1:
                        return "正規表現の構文を確認してください（名前付きグループの `>` がありません）。"
                    i = close + 1
                else:
                    match = _FLAG_GROUP_RE.match(rest)
                    if match is None:
                        return "対応していない正規表現の構文（`(?…`）です。"
                    # フラグのみのグループ `(?i)` は `)` を次のループで処理させる。
                    i = i + 1 + match.end() - (1 if match.group(0).endswith(")") else 0)
            continue
        if ch in "*+?":
            if stack:
                stack[-1] = True
            # 遅延（`+?`）・占有（`++`）の修飾子もまとめて読み飛ばす。
            if i + 1 < n and pattern[i + 1] in "?+":
                i += 2
            else:
                i += 1
            continue
        if ch == "{":
            match = _BRACE_QUANT_RE.match(pattern, i)
            if match is not None:
                if _brace_repeat_max(match.group(0)) > MAX_REGEX_REPEAT:
                    return f"繰り返し回数（{{…}}）は {MAX_REGEX_REPEAT} 以下にしてください。"
                if stack:
                    stack[-1] = True
                i = match.end()
                continue
            i += 1
            continue
        if ch == "|":
            if stack:
                stack[-1] = True
            i += 1
            continue
        if ch == ")":
            inner = stack.pop() if stack else False
            i += 1
            quantified = False
            if i < n and pattern[i] in "*+?":
                quantified = True
                i += 1
                if i < n and pattern[i] in "?+":
                    i += 1
            elif i < n and pattern[i] == "{":
                match = _BRACE_QUANT_RE.match(pattern, i)
                if match is not None:
                    quantified = True
                    if _brace_repeat_max(match.group(0)) > MAX_REGEX_REPEAT:
                        return f"繰り返し回数（{{…}}）は {MAX_REGEX_REPEAT} 以下にしてください。"
                    i = match.end()
            if quantified and inner:
                return "入れ子の繰り返し（例: (a+)+・(a|ab)+）は ReDoS の危険があるため使えません。"
            continue
        i += 1
    return None


def regex_safety_problem(pattern: str) -> str | None:
    """正規表現として登録してよいか（構文・ReDoS の危険）を調べる（問題なしなら `None`）。"""
    if not pattern:
        return "正規表現を入力してください。"
    if len(pattern) > MAX_REGEX_LENGTH:
        return f"正規表現は {MAX_REGEX_LENGTH} 文字以内にしてください。"
    if problem := _regex_structure_problem(pattern):
        return problem
    try:
        re.compile(pattern, re.IGNORECASE)
    except re.error:
        return "正規表現の構文が正しくありません。"
    return None


def validate_regex(raw: Any) -> tuple[str, str]:
    """正規表現を検証して (表示用, 照合用に NFKC 正規化した文字列) を返す。"""
    if not isinstance(raw, str):
        raise ValueError("正規表現は文字列で指定してください。")
    text = raw.strip()
    if not text:
        raise ValueError("正規表現を入力してください。")
    if len(text) > MAX_REGEX_LENGTH:
        raise ValueError(f"正規表現は {MAX_REGEX_LENGTH} 文字以内にしてください。")
    if any(ch in "\r\n" for ch in text) or any(unicodedata.category(ch) == "Cc" for ch in text):
        raise ValueError("改行・制御文字は使えません。")
    if any(_is_invisible(ch) for ch in text):
        raise ValueError("不可視文字は使えません。")
    normalized = unicodedata.normalize("NFKC", text)
    if len(normalized) > MAX_REGEX_LENGTH:
        raise ValueError(f"正規表現は {MAX_REGEX_LENGTH} 文字以内にしてください。")
    if problem := regex_safety_problem(normalized):
        raise ValueError(problem)
    return text, normalized


@lru_cache(maxsize=512)
def _compiled_regex(pattern: str) -> re.Pattern[str] | None:
    """保存済みの正規表現をコンパイルする（壊れた値は無視して `None`）。"""
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        logger.warning("保存済みの NGワード正規表現をコンパイルできませんでした")
        return None


def _is_ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _boundary_ok(key: str, normalized: NormalizedText, start: int) -> bool:
    """ASCII 英数字の単語が長い英単語の一部に一致していないか確認する。"""
    end = start + len(key) - 1
    if end >= len(normalized.index_map):
        return False
    if _is_ascii_alnum(key[0]):
        source = normalized.index_map[start]
        if source > 0 and _is_ascii_alnum(normalized.boundary[source - 1]):
            return False
    if _is_ascii_alnum(key[-1]):
        source = normalized.index_map[end]
        if source + 1 < len(normalized.boundary) and _is_ascii_alnum(normalized.boundary[source + 1]):
            return False
    return True


def _word_matches(key: str, normalized: NormalizedText) -> bool:
    if len(key) < MIN_WORD_LENGTH or not normalized.compact:
        return False
    start = normalized.compact.find(key)
    while start != -1:
        if _boundary_ok(key, normalized, start):
            return True
        start = normalized.compact.find(key, start + 1)
    return False


def match_entries(entries: Sequence[NgwordEntry], content: str) -> NgwordEntry | None:
    """本文に一致する登録を返す（単語・フレーズを先に、次に正規表現を照合する）。"""
    if not entries:
        return None
    cleaned = strip_non_content(content)
    if not cleaned:
        return None
    normalized = normalize_text(cleaned)
    for entry in entries:
        if entry.kind != KIND_WORD:
            continue
        if _word_matches(entry.match_key, normalized):
            return entry
    if not normalized.regex_text:
        return None
    for entry in entries:
        if entry.kind != KIND_REGEX:
            continue
        compiled = _compiled_regex(entry.match_key)
        if compiled is not None and compiled.search(normalized.regex_text):
            return entry
    return None


def parse_word_input(raw: str) -> list[str]:
    """一括入力のテキストを 1 行 1 語の候補に分ける（空行は無視）。"""
    return [line.strip() for line in str(raw or "").splitlines() if line.strip()]


# --------------------------------------------------------------------------- #
# 設定の読み書き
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


def _parse_ids(raw: object, *, limit: int | None = None) -> list[int]:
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
        if limit is not None and len(result) >= limit:
            break
    return result


def _row_to_settings(row: Any) -> NgwordSettings:
    return NgwordSettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        action=_safe_action(row["action"]),
        excluded_role_ids=_parse_ids(row["excluded_role_ids"], limit=MAX_EXCLUDED_ROLES),
        excluded_channel_ids=_parse_ids(row["excluded_channel_ids"], limit=MAX_EXCLUDED_CHANNELS),
        updated_at=row["updated_at"],
        updated_by=int(row["updated_by"]) if row["updated_by"] is not None else None,
    )


def _row_to_entry(row: Any) -> NgwordEntry:
    return NgwordEntry(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        kind=str(row["kind"]),
        pattern=str(row["pattern"]),
        match_key=str(row["match_key"]),
        created_at=str(row["created_at"]),
        created_by=int(row["created_by"]) if row["created_by"] is not None else None,
    )


def normalize_id_list(value: Any, *, field_name: str, limit: int) -> list[int]:
    """ロール・チャンネル ID の配列を検証して重複を除く。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field_name}は ID の配列で指定してください。")
    result: list[int] = []
    for item in value:
        if isinstance(item, bool):
            raise ValueError(f"{field_name}は数値の ID で指定してください。")
        try:
            number = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name}は数値の ID で指定してください。") from exc
        if not 1 <= number <= tuning.MAX_SNOWFLAKE:
            raise ValueError(f"{field_name} の ID が範囲外です。")
        if number not in result:
            result.append(number)
    if len(result) > limit:
        raise ValueError(f"{field_name}は {limit} 件までです。")
    return result


async def get_settings(db: Database, guild_id: int) -> NgwordSettings:
    """設定を返す（未保存なら既定値＝OFF）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM ngword_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return NgwordSettings(guild_id=int(guild_id))
    return _row_to_settings(row)


async def has_settings(db: Database, guild_id: int) -> bool:
    """設定の行があるか（「設定済み」判定用）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM ngword_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def update_settings(
    db: Database,
    guild_id: int,
    *,
    audit: dict[str, object] | None = None,
    expected_revision: str | None = None,
    changes: dict[str, tuple[object, object]] | None = None,
    **fields: object,
) -> NgwordSettings:
    """NGワードフィルタの設定を更新する。

    `changes` を渡すと、書き込みトランザクション内で実際に変わった項目
    （`{キー: (変更前, 変更後)}`）を埋める。`expected_revision` は画面・コマンドが
    読んだ状態のまま保存しようとしていないかを確かめる。
    """
    unknown = set(fields) - _SETTABLE
    if unknown:
        raise ValueError(f"変更できない設定です: {', '.join(sorted(unknown))}")
    async with db.transaction() as conn:
        current = await get_settings(db, guild_id)
        if expected_revision is not None and normalize_revision(expected_revision) != current_revision(
            current.updated_at
        ):
            raise RevisionConflict(
                "他の人が先に NGワードフィルタの設定を保存しました。最新の内容を確認して、もう一度保存してください。"
            )
        values: dict[str, Any] = {
            "enabled": current.enabled,
            "action": current.action,
            "excluded_role_ids": list(current.excluded_role_ids),
            "excluded_channel_ids": list(current.excluded_channel_ids),
        }
        for key, value in fields.items():
            if key == "enabled":
                values[key] = _strict_bool(value)
            elif key == "action":
                values[key] = validate_action(value)
            elif key == "excluded_role_ids":
                ids = normalize_id_list(value, field_name="除外ロール", limit=MAX_EXCLUDED_ROLES)
                if int(guild_id) in ids:
                    raise ValueError("@everyone は除外ロールに指定できません（全員が対象外になります）。")
                values[key] = ids
            elif key == "excluded_channel_ids":
                values[key] = normalize_id_list(value, field_name="除外チャンネル", limit=MAX_EXCLUDED_CHANNELS)
        if changes is not None:
            for key, value in values.items():
                before = getattr(current, key)
                if before != value:
                    changes[key] = (before, value)
        now = _iso(_now())
        actor_raw = audit.get("actor_id") if audit is not None else None
        updated_by: int | None = current.updated_by
        if isinstance(actor_raw, int) and not isinstance(actor_raw, bool):
            updated_by = actor_raw
        elif isinstance(actor_raw, str) and actor_raw.strip().isdecimal():
            updated_by = int(actor_raw.strip())
        await conn.execute(
            """
            INSERT INTO ngword_settings
                (guild_id, enabled, action, excluded_role_ids, excluded_channel_ids, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                action = excluded.action,
                excluded_role_ids = excluded.excluded_role_ids,
                excluded_channel_ids = excluded.excluded_channel_ids,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                int(guild_id),
                1 if values["enabled"] else 0,
                values["action"],
                json.dumps(values["excluded_role_ids"]),
                json.dumps(values["excluded_channel_ids"]),
                now,
                updated_by,
            ),
        )
        await _write_audit(conn, guild_id, audit, "filter.update")
    return NgwordSettings(
        guild_id=int(guild_id),
        enabled=bool(values["enabled"]),
        action=str(values["action"]),
        excluded_role_ids=list(values["excluded_role_ids"]),
        excluded_channel_ids=list(values["excluded_channel_ids"]),
        updated_at=now,
        updated_by=updated_by,
    )


# --------------------------------------------------------------------------- #
# 単語・正規表現の登録
# --------------------------------------------------------------------------- #
async def list_entries(db: Database, guild_id: int, *, kind: str | None = None) -> list[NgwordEntry]:
    """登録済みの単語・正規表現を登録順に返す。"""
    async with db.read() as conn:
        if kind is None:
            cursor = await conn.execute(
                "SELECT * FROM ngword_entries WHERE guild_id = ? ORDER BY id ASC", (int(guild_id),)
            )
        else:
            cursor = await conn.execute(
                "SELECT * FROM ngword_entries WHERE guild_id = ? AND kind = ? ORDER BY id ASC",
                (int(guild_id), kind),
            )
        rows = await cursor.fetchall()
        await cursor.close()
    return [_row_to_entry(row) for row in rows]


async def count_entries(db: Database, guild_id: int) -> dict[str, int]:
    """種類ごとの登録数（`word` / `regex` / `total`）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT kind, COUNT(*) AS n FROM ngword_entries WHERE guild_id = ? GROUP BY kind", (int(guild_id),)
        )
        rows = await cursor.fetchall()
        await cursor.close()
    counts = {KIND_WORD: 0, KIND_REGEX: 0}
    for row in rows:
        kind = str(row["kind"])
        if kind in counts:
            counts[kind] = int(row["n"])
    counts["total"] = counts[KIND_WORD] + counts[KIND_REGEX]
    return counts


async def add_words(
    db: Database,
    guild_id: int,
    raw: str,
    *,
    created_by: int | None = None,
    audit: dict[str, object] | None = None,
) -> WordAddResult:
    """単語・フレーズを一括追加する（1 行 1 語）。

    1 語ごとに検証し、追加できたもの・重複・拒否（理由つき）を分けて返す。
    上限（200 語）を超える分は拒否する。
    """
    candidates = parse_word_input(raw)
    if not candidates:
        raise ValueError("追加する単語がありません。1 行に 1 語で入力してください。")
    result = WordAddResult()
    now = _iso(_now())
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM ngword_entries WHERE guild_id = ? AND kind = ? ORDER BY id ASC",
            (int(guild_id), KIND_WORD),
        )
        existing_rows = await cursor.fetchall()
        await cursor.close()
        existing = {str(row["match_key"]): _row_to_entry(row) for row in existing_rows}
        total = len(existing)
        for candidate in candidates:
            try:
                pattern, key = validate_word(candidate)
            except ValueError as error:
                result.rejected.append((candidate[:MAX_WORD_LENGTH], str(error)))
                continue
            if key in existing:
                result.duplicates.append(pattern)
                continue
            if total >= MAX_WORDS:
                result.rejected.append(
                    (pattern, f"登録できる単語は {MAX_WORDS} 語までです。不要な単語を削除してから追加してください。")
                )
                continue
            cursor = await conn.execute(
                """
                INSERT INTO ngword_entries (guild_id, kind, pattern, match_key, created_at, created_by)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (int(guild_id), KIND_WORD, pattern, key, now, created_by),
            )
            entry = NgwordEntry(
                id=int(cursor.lastrowid or 0),
                guild_id=int(guild_id),
                kind=KIND_WORD,
                pattern=pattern,
                match_key=key,
                created_at=now,
                created_by=created_by,
            )
            existing[key] = entry
            result.added.append(entry)
            total += 1
        await _write_audit(conn, guild_id, audit, "filter.words_add")
    return result


async def add_regex(
    db: Database,
    guild_id: int,
    raw: str,
    *,
    created_by: int | None = None,
    audit: dict[str, object] | None = None,
) -> NgwordEntry:
    """正規表現を 1 本追加する（検証・本数上限・重複を確認する）。"""
    pattern, normalized = validate_regex(raw)
    now = _iso(_now())
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM ngword_entries WHERE guild_id = ? AND kind = ? AND match_key = ?",
            (int(guild_id), KIND_REGEX, normalized),
        )
        duplicate = await cursor.fetchone()
        await cursor.close()
        if duplicate is not None:
            raise ValueError("同じ正規表現がすでに登録されています。")
        cursor = await conn.execute(
            "SELECT COUNT(*) AS n FROM ngword_entries WHERE guild_id = ? AND kind = ?",
            (int(guild_id), KIND_REGEX),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None and int(row["n"]) >= MAX_REGEXES:
            raise ValueError(
                f"登録できる正規表現は {MAX_REGEXES} 本までです。不要なものを削除してから追加してください。"
            )
        cursor = await conn.execute(
            """
            INSERT INTO ngword_entries (guild_id, kind, pattern, match_key, created_at, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (int(guild_id), KIND_REGEX, pattern, normalized, now, created_by),
        )
        entry = NgwordEntry(
            id=int(cursor.lastrowid or 0),
            guild_id=int(guild_id),
            kind=KIND_REGEX,
            pattern=pattern,
            match_key=normalized,
            created_at=now,
            created_by=created_by,
        )
        await _write_audit(conn, guild_id, audit, "filter.regex_add")
    return entry


async def remove_entry(
    db: Database,
    guild_id: int,
    entry_id: int,
    *,
    audit: dict[str, object] | None = None,
) -> NgwordEntry | None:
    """ID を指定して 1 件削除する（別ギルドの登録は削除できない）。"""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT * FROM ngword_entries WHERE guild_id = ? AND id = ?", (int(guild_id), int(entry_id))
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        await conn.execute("DELETE FROM ngword_entries WHERE guild_id = ? AND id = ?", (int(guild_id), int(entry_id)))
        entry = _row_to_entry(row)
        await _write_audit(conn, guild_id, audit, "filter.entry_remove")
    return entry


async def remove_by_value(
    db: Database,
    guild_id: int,
    raw: str,
    *,
    audit: dict[str, object] | None = None,
) -> NgwordEntry | None:
    """単語・フレーズ（崩し書きも同じ扱い）または正規表現の文字列で 1 件削除する。"""
    text = str(raw or "").strip()
    if not text:
        return None
    candidates: list[tuple[str, str]] = []
    key = normalize_word(text)
    if key:
        candidates.append((KIND_WORD, key))
    normalized_regex = unicodedata.normalize("NFKC", text)
    if normalized_regex:
        candidates.append((KIND_REGEX, normalized_regex))
    async with db.transaction() as conn:
        for kind, match_key in candidates:
            cursor = await conn.execute(
                "SELECT * FROM ngword_entries WHERE guild_id = ? AND kind = ? AND match_key = ?",
                (int(guild_id), kind, match_key),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                continue
            await conn.execute("DELETE FROM ngword_entries WHERE id = ?", (int(row["id"]),))
            entry = _row_to_entry(row)
            await _write_audit(conn, guild_id, audit, "filter.entry_remove")
            return entry
    return None
