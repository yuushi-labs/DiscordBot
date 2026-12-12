"""メッセージ 1 件からスパムのシグナルを抽出する純粋関数群（Discord 非依存）。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from urllib.parse import SplitResult, urlsplit

from services import tuning

# ホスト名全体に境界を置く（`www.discord.gg` は許可、`evil-discord.gg` は除外）。
_INVITE_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:www\.)?discord(?:\.gg|(?:app)?\.com/invite|\.me)/([A-Za-z0-9-]+)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
# Markdown のリンク `[表示名](URL)`（表示名の長さに上限を置いて、長文で重くならないようにする）。
_MARKDOWN_LINK_RE = re.compile(r"\[[^\[\]\n]{1,200}\]\([^()\s]{1,2048}\)")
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


# ソルト（末尾に付くランダム文字列）の判定と切り離しに使う記号。
# 本文とソルトの区切りになる記号だけをここに入れる（英数字は入れない）。
_SALT_BOUNDARY_PUNCT = " \t\r\n、。,.!?！？…・:：;；-―—~〜\"'’”“「」『』()（）[]［］{}｛｝<>«»"
# ソルトとみなすトークンは ASCII の英数字・ハイフン・アンダースコアだけ。
# URL（`/` `.`）・メンション（`@`）・絵文字・日本語を含むものは対象外にする。
_SALT_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
# 区切りなしで本文に貼り付いた末尾のソルト（`本文a8F3kL9z`）を探す。
_GLUED_TAIL_RE = re.compile(r"[A-Za-z0-9_-]{6,40}\Z")
# 先頭に貼り付いたソルト（`a8F3kL9z本文です`）を探す。
_GLUED_HEAD_RE = re.compile(r"\A[A-Za-z0-9_-]{6,40}")
# スキームの無い招待（`discord.gg/abc`）を拾う。コードの後ろに別のパスが続くものは除く
# （`/` の直後が空白か末尾のときだけ「末尾スラッシュ付きの招待」とみなす）。
_SCHEMELESS_INVITE_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:www\.)?discord(?:\.gg|\.me|(?:app)?\.com/invite)/([A-Za-z0-9-]+)(?![A-Za-z0-9-])(?!/[^\s])",
    re.IGNORECASE,
)
# URL の末尾に付く句読点（リンク比較の前に落とす）。`]` は URL の一部（IPv6 ホスト・
# パス・クエリのリテラル）になりうるので含めない。貼り付け時の角括弧の囲みは、URL の
# 直前が `[` かどうかで判定する（`_unwrap_brackets`）。全角の閉じ括弧類は URL の
# 末尾文字として現実的でないため、句読点として落とす（`（URL）` の形で貼られた招待を拾うため）。
_URL_TRAIL = ".,;:!?、。！？)>」』）】｝》〉〕\"'"
# 角括弧の内側に残った「本文の句読点」（全角）。`[https://example.com/path。]` のように
# 囲みの内側に句点が入った貼り方でも、素の URL と同じリンクとして扱うために落とす。
# ASCII の `!` `?` `&` などはクエリの一部になり得るので残す（`?q=abc!` と `?q=abc` は別）。
_INNER_TRAIL = "。、，．！？）】｝》〉〕」』"


@dataclass(frozen=True, slots=True)
class Signal:
    kind: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class CrossSpamCluster:
    """同じチャンネルで別ユーザーが同じ文面・リンクを連投したクラスタ。"""

    author_ids: tuple[int, ...]
    kind: str
    detail: str


@dataclass(frozen=True, slots=True)
class ChannelPost:
    """チャンネルに届いた 1 投稿（クロスユーザー連投の判定材料）。"""

    author_id: int
    content: str
    timestamp: float


def count_emojis(content: str) -> int:
    """カスタム絵文字と Unicode 絵文字を、表示上の個数で数える。"""
    return len(_CUSTOM_EMOJI_RE.findall(content)) + len(_UNICODE_EMOJI_RE.findall(content))


def extract_invite_codes(content: str) -> list[str]:
    """メッセージ内の Discord 招待コードを返す。

    完全な URL はホストとパスで判定する（`_invite_code_of`）ため、
    `https://example.com/discord.gg/abc` のような別サイトの URL は招待にしない。
    スキームの無い招待（`discord.gg/abc`）は URL の外側の本文からだけ拾う
    （`_links_for` と同じ分類に揃える）。
    """
    codes: list[str] = []
    outside: list[str] = []
    last = 0
    for match in _URL_RE.finditer(content):
        outside.append(content[last : match.start()])
        last = match.end()
        before = content[match.start() - 1] if match.start() > 0 else ""
        url = _unwrap_brackets(_strip_url_trail(match.group(0)), before)
        code = _invite_code_of(url)
        if code is not None:
            codes.append(code)
    outside.append(content[last:])
    codes.extend(_SCHEMELESS_INVITE_RE.findall(" ".join(outside)))
    return codes


def has_foreign_invite(content: str, own_codes: set[str] | None = None) -> bool:
    """他サーバーへの招待が含まれるか（自サーバーの招待は対象外）。"""
    codes = extract_invite_codes(content)
    if not codes:
        return False
    own = {code.lower() for code in (own_codes or set())}
    return any(code.lower() not in own for code in codes)


# 招待リンクとして扱うホスト（`discord.gg/xxx` 等）。パスやクエリに招待の文字列が
# 入っているだけの別サイトを招待と誤認しないため、ホストで判定する。
_INVITE_SHORT_HOSTS = frozenset({"discord.gg", "discord.me", "www.discord.gg", "www.discord.me"})
_INVITE_PATH_HOSTS = frozenset({"discord.com", "discordapp.com", "www.discord.com", "www.discordapp.com"})
# 招待コードとして受け付ける文字（`_INVITE_RE` と同じ）。
_INVITE_CODE_RE = re.compile(r"[A-Za-z0-9-]+\Z")


def _strip_url_trail(url: str) -> str:
    """URL 末尾の句読点を落とす（`]` は URL の一部かもしれないので残す）。

    Discord のスポイラー囲み（`||URL||`）の閉じ側と句読点が絡む場合があるため、
    句読点除去とスポイラー除去を交互に繰り返す（`URL。||` / `URL||。` の両対応）。
    """
    cleaned = url
    while cleaned:
        stripped = cleaned.rstrip(_URL_TRAIL)
        if stripped.endswith("||"):
            stripped = stripped[:-2]
        if stripped == cleaned:
            break
        cleaned = stripped
    return cleaned or url


def _unwrap_brackets(url: str, before: str) -> str:
    """`[` で囲んで貼られた URL の閉じ括弧を落とす。

    直前に `[` があるときだけ囲みとみなす（本文中の URL の `]` はそのまま残す）。
    囲みを外したあとに残る本文の句読点（`[URL。]` の `。`）も落とすが、URL のクエリと
    して意味を持つ ASCII の記号（`[URL?q=abc!]` の `!`）は落とさない。
    """
    if before == "[" and url.endswith("]"):
        inner = url[:-1]
        return inner.rstrip(_INNER_TRAIL) or inner
    return url


def _url_parts(url: str) -> SplitResult | None:
    """比較用に分解した URL。ホストが無い・ポートが不正・壊れているものは `None`。

    末尾の句読点は、呼び出し側が URL の外側の文脈（角括弧の囲み・本文の句読点）を見て
    落としてから渡す。ここで再度落とすと `[https://example.com/?q=abc!]` の `!` のように
    明示された URL の一部まで消え、別のクエリを同じリンクとしてしまう。
    """
    try:
        parts = urlsplit(url)
        # 不正なポート（数値以外・範囲外）はここで ValueError になる。
        _ = parts.port
    except ValueError:
        return None
    if not parts.hostname or any(char.isspace() for char in parts.netloc):
        return None
    return parts


def _invite_code_of(url: str) -> str | None:
    """招待 URL なら招待コードを返す（ホストとパスで判定する）。

    受け付けるのは `discord.gg/<コード>`・`discord.me/<コード>`・
    `discord(app).com/invite/<コード>` だけ。余分なパスが続くものは招待とみなさない
    （別のパスを指す URL を同じ招待として数えないため）。
    """
    parts = _url_parts(url)
    if parts is None:
        return None
    host = (parts.hostname or "").lower()
    segments = [segment for segment in parts.path.split("/") if segment]
    if host in _INVITE_SHORT_HOSTS:
        if len(segments) != 1:
            return None
        code = segments[0]
    elif host in _INVITE_PATH_HOSTS:
        if len(segments) != 2 or segments[0].lower() != "invite":
            return None  # `/invite` で始まるだけの別ページ・余分なパスは招待ではない
        code = segments[1]
    else:
        return None
    return code.lower() if _INVITE_CODE_RE.fullmatch(code) else None


def _is_invite_url(url: str) -> bool:
    """Discord の招待 URL か（ホストとパスで判定する）。"""
    return _invite_code_of(url) is not None


def _normalize_url(url: str) -> str:
    """URL を比較用のキーにする（ホストだけ小文字化し、パス・クエリの大文字小文字は保つ）。

    ホストが無い・壊れている URL は外部の宛先を特定できないのでキーにしない（空文字）。
    """
    parts = _url_parts(url)
    if parts is None:
        return ""
    host = parts.netloc.lower()
    path = parts.path.rstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    # スキームは `http` / `https` の違いを同じリンクとして扱う（Web では実質同じ）。
    return f"https://{host}{path}{query}"


@lru_cache(maxsize=2048)
def _links_for(content: str) -> frozenset[str]:
    """本文に含まれる外部リンクの正規化セット（自サーバー判定は呼び出し側で行う）。

    完全な URL はホストとパスから「招待」か「通常の URL」のどちらか 1 つに分類し、
    スキームの無い招待（`discord.gg/xxx`）は URL の外側の本文からだけ拾う。
    別サイトのパス・クエリに招待の文字列があるだけの URL を招待扱いしないため。
    """
    links: set[str] = set()
    outside: list[str] = []
    last = 0
    for match in _URL_RE.finditer(content):
        outside.append(content[last : match.start()])
        last = match.end()
        before = content[match.start() - 1] if match.start() > 0 else ""
        # 末尾の句読点を先に落としてから、貼り付け時の角括弧の囲みを外す
        # （`[https://…]。` のように括弧の外に句読点が付くことがある）。
        url = _unwrap_brackets(_strip_url_trail(match.group(0)), before)
        code = _invite_code_of(url)
        if code is not None:
            links.add(f"invite:{code}")
            continue
        cleaned = _normalize_url(url)
        if cleaned:
            links.add(cleaned)
    outside.append(content[last:])
    for code in _SCHEMELESS_INVITE_RE.findall(" ".join(outside)):
        links.add(f"invite:{code.lower()}")
    return frozenset(links)


def extract_links(
    content: str,
    *,
    own_invite_codes: set[str] | None = None,
    include_invites: bool = True,
) -> set[str]:
    """本文に含まれる外部リンクの正規化セット（招待は `invite:<コード>`）。

    同じリンクを複数人が貼ったかを見るために使う。自サーバーの招待は除外し、
    `http` / `https` と末尾のスラッシュ・句読点の違いは同じリンクとして扱う。
    `include_invites=False` は招待一覧を取得できなかったときに使う（自サーバーの
    招待かどうかを確かめられないまま加点しないため）。
    """
    own = {code.lower() for code in (own_invite_codes or set())}
    links: set[str] = set()
    for link in _links_for(content):
        if link.startswith("invite:") and (not include_invites or link[len("invite:") :] in own):
            continue
        links.add(link)
    return links


@lru_cache(maxsize=2048)
def _text_without_links(content: str) -> str:
    """リンク部分を取り除いた本文（リンクの共有は別途、本文の類似は文章だけで見る）。

    `[表示名](URL)` は表示名まで消す。URL だけを消すと表示名が残り、別々の URL を
    貼っただけの複数人が「同じ文面」に見えてしまう。
    """
    text = _MARKDOWN_LINK_RE.sub(" ", content)
    text = _INVITE_RE.sub(" ", _URL_RE.sub(" ", text))
    return text.replace("<", " ").replace(">", " ")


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


@lru_cache(maxsize=4096)
def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text).strip().lower()


def looks_like_salt(token: str) -> bool:
    """末尾に付いたランダムな英数字・識別子らしいトークンか。

    短い数字（`おはよう 1`）・記号だけ（`ありがとう!!`）・自然な英単語（`server`）は
    ソルトとみなさない。英字を 1 文字以上含み、数字が 2 つ以上（または数字＋大文字
    小文字の混在／記号）あるものだけを対象にする。
    """
    token = token.strip(_SALT_BOUNDARY_PUNCT)
    if not (tuning.SALT_TOKEN_MIN_LENGTH <= len(token) <= tuning.SALT_TOKEN_MAX_LENGTH):
        return False
    if not _SALT_TOKEN_RE.fullmatch(token):
        return False
    if not any(char.isalpha() for char in token):
        return False  # 数字だけの並び（カウント遊び等）はソルト扱いしない
    digits = sum(char.isdigit() for char in token)
    letters = sum(char.isalpha() for char in token)
    mixed_case = any(char.isupper() for char in token) and any(char.islower() for char in token)
    has_symbol = "-" in token or "_" in token
    if digits >= 2:
        return True
    if digits == 1 and (mixed_case or has_symbol):
        return True
    return mixed_case and has_symbol and letters >= 4


def _core_long_enough(core: str) -> bool:
    """ソルトを除いたあとに、本文として残るだけの長さがあるか。"""
    return len(_normalize(core)) >= tuning.SALT_SHORT_CORE_MIN_LENGTH


def _glued_salt(text: str) -> tuple[str, str] | None:
    """区切りなしで末尾に貼り付いたソルトを切り離す（`本文a8F3kL9z`）。"""
    match = _GLUED_TAIL_RE.search(text)
    if match is None:
        return None
    tail = match.group(0)
    if not looks_like_salt(tail):
        return None
    head = text[: match.start()].rstrip(_SALT_BOUNDARY_PUNCT)
    if not _core_long_enough(head):
        return None
    # 区切りが無いぶん慎重に: 核が日本語などを含むか、記号で区切られているときだけ切り離す。
    boundary = text[match.start() - 1] if match.start() > 0 else ""
    if head.isascii() and boundary not in _SALT_BOUNDARY_PUNCT:
        return None
    return head, tail


def _glued_head_salt(text: str) -> tuple[str, str] | None:
    """区切りなしで先頭に貼り付いたソルトを切り離す（`a8F3kL9z本文です`）。"""
    match = _GLUED_HEAD_RE.match(text)
    if match is None:
        return None
    head = match.group(0)
    if not looks_like_salt(head):
        return None
    tail = text[match.end() :].lstrip(_SALT_BOUNDARY_PUNCT)
    if not _core_long_enough(tail):
        return None
    boundary = text[match.end()] if match.end() < len(text) else ""
    if tail.isascii() and boundary not in _SALT_BOUNDARY_PUNCT:
        return None
    return tail, head


@lru_cache(maxsize=2048)
def strip_salt(content: str) -> tuple[str, str]:
    """末尾（又は先頭）に付いたソルトを取り除き、(核, 取り除いた部分) を返す。

    ソルトは「本文として残る核がある程度長い」ときだけ取り除く。`おはよう 1` の
    ような短い挨拶や `ありがとう!!` のような自然な文はそのまま返す（誤爆防止）。
    末尾は最大 2 個、先頭は 1 個まで（`a8F3kL9z 本文 x7K2pQ9` のような付け方に対応）。
    """
    core = content.strip()
    removed: list[str] = []
    for _ in range(2):
        probe = core.rstrip()
        parts = probe.rsplit(maxsplit=1)
        if len(parts) == 2 and looks_like_salt(parts[1]):
            head = parts[0].rstrip(_SALT_BOUNDARY_PUNCT)
            if _core_long_enough(head):
                removed.append(parts[1])
                core = head
                continue
        glued = _glued_salt(probe)
        if glued is None:
            break
        core, tail = glued
        removed.append(tail)

    probe = core.lstrip()
    parts = probe.split(maxsplit=1)
    if len(parts) == 2 and looks_like_salt(parts[0]):
        tail = parts[1].lstrip(_SALT_BOUNDARY_PUNCT)
        if _core_long_enough(tail):
            removed.append(parts[0])
            core = tail
    else:
        glued_head = _glued_head_salt(probe)
        if glued_head is not None:
            core, head = glued_head
            removed.append(head)
    return core, " ".join(removed)


def core_of(content: str) -> str:
    """類似判定に使う「核」（末尾ソルトを除いて正規化した本文）。"""
    return _normalize(strip_salt(content)[0])


def _containment_ratio(shorter: str, longer: str) -> float:
    """短い方が長い方に含まれる割合（最長共通部分列ベース）。"""
    if not shorter:
        return 0.0
    matcher = SequenceMatcher(None, shorter, longer)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(shorter)


def _cores_similar(a: str, b: str) -> bool:
    """ソルトを除いた核同士で類似を判定する（短文は緩めない）。"""
    core_a, salt_a = strip_salt(a)
    core_b, salt_b = strip_salt(b)
    left, right = _normalize(core_a), _normalize(core_b)
    if not left or not right:
        return False
    if max(len(left), len(right)) > tuning.SIMILARITY_MAX_COMPARE_CHARS:
        # 長文のファジー比較は重いので、完全一致だけを類似とみなす（イベントループを止めない）。
        return left == right
    shortest = min(len(left), len(right))
    if left == right:
        if shortest >= tuning.SALT_CORE_MIN_LENGTH:
            return True
        # 短い核でも、両方からソルトを除けているなら同じ文の使い回しと判断する。
        return bool(salt_a) and bool(salt_b) and shortest >= tuning.SALT_SHORT_CORE_MIN_LENGTH
    if shortest < tuning.SALT_CORE_MIN_LENGTH:
        # 核が短いものは全体の厳しい閾値（0.9）だけで判定する（挨拶の誤爆防止）。
        return False
    if not salt_a and not salt_b:
        # ソルトが無い組は本文全体の厳しい閾値（0.9）だけで判定する
        # （普通の会話が長い引用を含むだけで類似扱いにならないように）。
        return False
    if SequenceMatcher(None, left, right).ratio() >= tuning.SALT_SIMILARITY_RATIO:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return _containment_ratio(shorter, longer) >= tuning.SALT_CONTAINMENT_RATIO


def is_similar_cross_user(a: str, b: str) -> bool:
    """別ユーザー同士の本文が「同じ文面のばらまき」と言えるほど似ているか。

    同一ユーザーの連投（`is_similar`）と違い、**短い同一文は対象外**にする。
    3 人が同じ「草」「おはよう」と返すのは会話であり、分散スパムではないため。
    短い核は「両方からソルトを除けた」ときだけ同一文とみなす。
    """
    core_a, salt_a = strip_salt(a)
    core_b, salt_b = strip_salt(b)
    left, right = _normalize(core_a), _normalize(core_b)
    if not left or not right:
        return False
    shortest = min(len(left), len(right))
    if shortest < tuning.SALT_CORE_MIN_LENGTH:
        if left != right:
            return False
        return bool(salt_a) and bool(salt_b) and shortest >= tuning.SALT_SHORT_CORE_MIN_LENGTH
    if max(len(left), len(right)) > tuning.SIMILARITY_MAX_COMPARE_CHARS:
        # 長文はファジー比較をしない（完全一致だけ。イベントループを止めない）。
        return left == right
    # ソルトが無い（又は短い）長文でも、本文全体が 0.9 以上似ていれば同じ文面のばらまき。
    if SequenceMatcher(None, left, right).ratio() >= tuning.SIMILARITY_RATIO:
        return True
    return _cores_similar(a, b)


def is_similar(a: str, b: str, *, ratio: float | None = None) -> bool:
    """2 つの本文が類似しているか。

    まず本文全体を厳しい閾値（既定 0.9）で比べ、足りない場合だけ末尾ソルトを
    除いた核で比べる。`ratio` を明示したときは従来どおり全体比較だけを行う。
    """
    left, right = _normalize(a), _normalize(b)
    if not left or not right:
        return False
    if left == right:
        return True
    if max(len(left), len(right)) > tuning.SIMILARITY_MAX_COMPARE_CHARS:
        # 全文のファジー比較だけを省略する（ソルトで長くなっただけの同一文をここで諦めると、
        # 同じ投稿者の類似シグナルが消えてしまう）。核も上限を超えるときは完全一致だけ。
        core_left, core_right = _normalize(strip_salt(a)[0]), _normalize(strip_salt(b)[0])
        if not core_left or not core_right:
            return False
        if max(len(core_left), len(core_right)) > tuning.SIMILARITY_MAX_COMPARE_CHARS:
            return core_left == core_right
        left, right = core_left, core_right
    if ratio is not None:
        return SequenceMatcher(None, left, right).ratio() >= ratio
    if SequenceMatcher(None, left, right).ratio() >= tuning.SIMILARITY_RATIO:
        return True
    return _cores_similar(a, b)


def detect_similar(recent_contents: list[str], content: str) -> Signal | None:
    if any(is_similar(previous, content) for previous in recent_contents):
        return Signal("similar", "類似文の連投")
    return None


def _lengths_comparable(left: str, right: str) -> bool:
    """長さが極端に違う組は類似判定にかけない（計算量の上限を作る）。"""
    if not left or not right:
        return False
    shorter, longer = sorted((len(left), len(right)))
    return shorter * 4 >= longer


def detect_cross_spam(
    history: Sequence[ChannelPost],
    *,
    author_id: int,
    content: str,
    now: float,
    window: int | None = None,
    min_users: int | None = None,
    link_min_users: int | None = None,
    own_invite_codes: set[str] | None = None,
    include_invites: bool = True,
) -> CrossSpamCluster | None:
    """チャンネル直近の投稿から、複数人による分散スパム（クロスユーザー連投）を検知する。

    件数だけでは発火させない。時間窓内の**別ユーザー**の投稿と、本文の核の類似または
    **同じ 1 つの外部リンク**の共有でつながったときだけ、その一致した投稿者のクラスタを
    返す。同じ時間帯に普通に会話していた人（一致しない人）はクラスタに含めない。

    - 類似文のクラスタは `min_users` 人以上。
    - 他サーバーの招待は `min_users` 人以上、通常の URL は `link_min_users` 人以上
      （イベント中に同じ YouTube 等のリンクを数人が貼るのは spam ではないため）。
    - 別々のリンクを足し合わせて人数を満たすことはしない（1 つのリンクごとに数える）。
    - `include_invites=False` は招待一覧を取得できなかったときに使う（自サーバーの
      招待かどうかを確かめられないまま加点しない）。
    """
    window = tuning.CHANNEL_HISTORY_WINDOW_SECONDS if window is None else window
    min_users = tuning.CROSS_SPAM_MIN_USERS if min_users is None else min_users
    link_min_users = tuning.CROSS_SPAM_LINK_MIN_USERS if link_min_users is None else link_min_users
    if min_users < 2 or link_min_users < 2:
        raise ValueError("min_users / link_min_users は 2 以上にしてください。")
    recent = [post for post in history if post.author_id != author_id and 0 <= now - post.timestamp <= window]
    if not recent:
        return None
    text = _text_without_links(content)
    core = core_of(text)
    links = extract_links(content, own_invite_codes=own_invite_codes, include_invites=include_invites)
    similar_users: set[int] = set()
    invite_authors: dict[str, set[int]] = {}
    url_authors: dict[str, set[int]] = {}
    for post in recent:
        other_text = _text_without_links(post.content)
        # 長さの前置フィルタはソルトを除いた核で見る（長いソルトのせいで取りこぼさない）。
        if (
            post.author_id not in similar_users
            and _lengths_comparable(core, core_of(other_text))
            and is_similar_cross_user(other_text, text)
        ):
            similar_users.add(post.author_id)
        if not links:
            continue
        for link in links & extract_links(
            post.content, own_invite_codes=own_invite_codes, include_invites=include_invites
        ):
            bucket = invite_authors if link.startswith("invite:") else url_authors
            bucket.setdefault(link, set()).add(post.author_id)

    # しきい値を満たした 1 つのリンクの投稿者だけを採用する（別々のリンクは足し合わせない）。
    link_users: set[int] = set()
    link_group_sizes: list[int] = []
    for authors in invite_authors.values():
        if len(authors) + 1 >= min_users:
            link_users |= authors
            link_group_sizes.append(len(authors) + 1)
    for authors in url_authors.values():
        if len(authors) + 1 >= link_min_users:
            link_users |= authors
            link_group_sizes.append(len(authors) + 1)
    similar_cluster = similar_users if len(similar_users) + 1 >= min_users else set()
    matched = similar_cluster | link_users
    if not matched:
        return None
    author_ids = tuple(sorted({author_id, *matched}))
    if similar_cluster and link_users:
        detail = f"{window} 秒間に {len(author_ids)} 人が同じ文面・同じリンクを連投"
    elif similar_cluster:
        detail = f"{window} 秒間に {len(author_ids)} 人が同じ（ほぼ同じ）文面を連投"
    elif len(link_group_sizes) == 1:
        detail = f"{window} 秒間に {link_group_sizes[0]} 人が同じリンクを連投"
    else:
        # 複数のリンクが別々に人数を満たした場合は、1 つのリンクの人数としてまとめない。
        detail = (
            f"{window} 秒間に {len(author_ids)} 人が複数のリンクを連投"
            f"（1 つのリンクあたり最大 {max(link_group_sizes)} 人）"
        )
    kinds = [kind for kind, users in (("similar", similar_cluster), ("link", link_users)) if users]
    return CrossSpamCluster(author_ids=author_ids, kind="+".join(kinds), detail=detail)


def total_weight(signals: list[Signal], weights: dict[str, float] | None = None) -> float:
    weights = tuning.HEAT_WEIGHTS if weights is None else weights
    return float(sum(weights.get(signal.kind, 0.0) for signal in signals))


def combine_rule(signals: list[Signal]) -> str:
    return "+".join(signal.kind for signal in signals) if signals else "none"
