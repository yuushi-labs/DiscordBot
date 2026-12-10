"""メッセージ 1 件からスパムのシグナルを抽出する純粋関数群（Discord 非依存）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from services import tuning

# ホスト名全体に境界を置く（`www.discord.gg` は許可、`evil-discord.gg` は除外）。
_INVITE_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:www\.)?discord(?:\.gg|(?:app)?\.com/invite|\.me)/([A-Za-z0-9-]+)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>")

# 表示上の 1 個として数える絵文字の単位。
# 単一コードポイントだけでなく、異体字セレクター（VS16）・肌色修飾子・ZWJ でつながる
# 複合絵文字（👨‍👩‍👧‍👦 など）・国旗（地域指標のペア）・キーキャップ（1️⃣）を 1 個とみなす。
_EMOJI_BASE = (
    r"(?:[\U0001f300-\U0001faff\u2600-\u27bf\u2b00-\u2bff]"
    r"|[0-9#*]\ufe0f?\u20e3"
    r"|[\U0001f1e6-\U0001f1ff]{2})"
)
_UNICODE_EMOJI_RE = re.compile(
    rf"{_EMOJI_BASE}(?:\ufe0f)?(?:[\U0001f3fb-\U0001f3ff])?"
    rf"(?:\u200d{_EMOJI_BASE}(?:\ufe0f)?(?:[\U0001f3fb-\U0001f3ff])?)*"
)


@dataclass(frozen=True, slots=True)
class Signal:
    kind: str
    detail: str = ""


def count_emojis(content: str) -> int:
    """カスタム絵文字と Unicode 絵文字を、表示上の個数で数える。"""
    return len(_CUSTOM_EMOJI_RE.findall(content)) + len(_UNICODE_EMOJI_RE.findall(content))


def extract_invite_codes(content: str) -> list[str]:
    """メッセージ内の Discord 招待コードを返す。"""
    return _INVITE_RE.findall(content)


def has_foreign_invite(content: str, own_codes: set[str] | None = None) -> bool:
    """他サーバーへの招待が含まれるか（自サーバーの招待は対象外）。"""
    codes = extract_invite_codes(content)
    if not codes:
        return False
    own = {code.lower() for code in (own_codes or set())}
    return any(code.lower() not in own for code in codes)


def _strip_own_invites(content: str, own_codes: set[str]) -> str:
    """自サーバーの招待リンクを取り除いた本文を返す（残りの URL を判定するため）。"""
    if not own_codes:
        return content

    def _replace(match: re.Match[str]) -> str:
        return " " if match.group(1).lower() in own_codes else match.group(0)

    return _INVITE_RE.sub(_replace, content)


def detect_signals(
    content: str,
    *,
    mention_count: int = 0,
    everyone: bool = False,
    emoji_count: int | None = None,
    own_invite_codes: set[str] | None = None,
) -> list[Signal]:
    """1 メッセージ分のシグナル（連投・類似は履歴が必要なのでここでは扱わない）。"""
    signals: list[Signal] = []
    own = {code.lower() for code in (own_invite_codes or set())}
    if has_foreign_invite(content, own):
        signals.append(Signal("invite", "招待リンク"))
    # 招待リンクとは別に通常の URL があれば、招待の検知と同時にリンクとしても数える
    # （`elif` で片方しか数えないと過小評価になる）。
    without_invites = _INVITE_RE.sub(" ", _strip_own_invites(content, own))
    if _URL_RE.search(without_invites):
        signals.append(Signal("link", "リンク"))

    if everyone:
        signals.append(Signal("everyone", "@everyone / @here"))
    elif mention_count >= tuning.MASS_MENTION_THRESHOLD:
        signals.append(Signal("mass_mention", f"{mention_count} 件のメンション"))

    emojis = count_emojis(content) if emoji_count is None else emoji_count
    if emojis >= tuning.EMOJI_THRESHOLD:
        signals.append(Signal("emoji", f"{emojis} 個の絵文字"))
    return signals


def detect_rapid(
    timestamps: list[float], now: float, *, window: int | None = None, threshold: int | None = None
) -> Signal | None:
    """同一ユーザーの直近投稿時刻から連投を判定する。"""
    window = tuning.RAPID_WINDOW_SECONDS if window is None else window
    threshold = tuning.RAPID_COUNT_THRESHOLD if threshold is None else threshold
    recent = [t for t in timestamps if 0 <= now - t <= window]
    if len(recent) >= threshold:
        return Signal("rapid", f"{window} 秒間に {len(recent)} 件")
    return None


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text).strip().lower()


def is_similar(a: str, b: str, *, ratio: float | None = None) -> bool:
    ratio = tuning.SIMILARITY_RATIO if ratio is None else ratio
    left, right = _normalize(a), _normalize(b)
    if not left or not right:
        return False
    if left == right:
        return True
    return SequenceMatcher(None, left, right).ratio() >= ratio


def detect_similar(recent_contents: list[str], content: str) -> Signal | None:
    if any(is_similar(previous, content) for previous in recent_contents):
        return Signal("similar", "類似文の連投")
    return None


def total_weight(signals: list[Signal], weights: dict[str, float] | None = None) -> float:
    weights = tuning.HEAT_WEIGHTS if weights is None else weights
    return float(sum(weights.get(signal.kind, 0.0) for signal in signals))


def combine_rule(signals: list[Signal]) -> str:
    return "+".join(signal.kind for signal in signals) if signals else "none"
