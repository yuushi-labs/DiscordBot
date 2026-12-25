"""認証パネル（Verify Panel）の設定と、計算問題の出題・照合・Web 認証の待ち行列を扱う。

パネルの見た目・ボタン・ロールの付与は `cogs/verify.py`、ここでは「どのチャンネルに
どの方式（ワンクリック／計算問題／Web 認証）でパネルを出すか」「認証成功時に付ける／外すロール」
「計算問題の正解」「Web 認証の短命・1 回限りのトークンと待ち行列」を SQLite に保存する。
ロールを実際に付けるかどうかの判定も `cogs/ui.py` の共通ヘルパーで行い、この層は Discord に依存しない。
Web 認証のトークンには IP アドレスや端末情報を含めず、保存するのも Discord のユーザー ID・
ギルド ID・設定の世代・有効期限とトークンのハッシュだけにする（個人情報を増やさない）。

設定の投稿先（`channel_id`）と、実際にパネルがある場所（`message_id` /
`posted_channel_id`）は分けて持つ。投稿先を変えただけでは登録を動かさず、投稿し直した
時点で新しい場所へ付け替える（古いパネルの削除・移動を確実に行うため）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services import dashboard, role_conflicts
from services.database import Database

# 認証方式。`button` はワンクリック、`math` は簡単な計算問題、`web` は Web 認証ページ（Discord OAuth）。
MODES: tuple[str, ...] = ("button", "math", "web")
MODE_LABELS: dict[str, str] = {
    "button": "ワンクリック（✅ を押すだけ）",
    "math": "計算問題（正解で認証）",
    "web": "Web 認証（Discord ログイン＋確認ページ）",
}
DEFAULT_TITLE = "サーバー認証"
DEFAULT_DESCRIPTION_BUTTON = "下の「✅ 認証する」を押すと認証が完了します。"
DEFAULT_DESCRIPTION_MATH = "下の「✅ 認証する」を押すと計算問題が出ます。答えを入力すると認証が完了します。"
DEFAULT_DESCRIPTION_WEB = (
    "下の「✅ 認証する」を押すと、Web 認証ページのリンクが届きます。"
    "Discord でログインして「認証する」を押すと認証が完了します。"
)
# Web 認証リンクの有効時間（10 分）・1 ギルドに残す待ちリクエストの上限。
WEB_TOKEN_TTL_SECONDS = 600
MAX_WEB_REQUESTS_PER_GUILD = 500
# 待ちリクエストを残す期間（これを過ぎた古い行は新しい発行のときに掃除する）。
WEB_REQUEST_RETENTION_DAYS = 30
WEB_TOKEN_PREFIX = "v1"
WEB_TOKEN_KDF_PREFIX = b"moriq:verify-web:v1:"
MAX_TITLE = 256
MAX_DESCRIPTION = 2000
# 計算問題の有効時間（この間の挑戦回数の合計で制限する）と、挑戦回数の上限。
CHALLENGE_TTL_SECONDS = 600
MAX_ANSWER_ATTEMPTS = 3
# 計算問題の答えに許す桁数（入力欄の上限と揃える）。
MAX_ANSWER_LENGTH = 4
# 出題する式の範囲（小さすぎず、暗算で解ける程度）。
MAX_OPERAND = 12


@dataclass(slots=True)
class VerifySettings:
    """ギルドごとの認証パネル設定（1 サーバー 1 パネル）。"""

    guild_id: int
    enabled: bool = False
    mode: str = "button"
    # 設定上の投稿先（次に投稿するチャンネル）。
    channel_id: int | None = None
    # 実際にパネルがある場所（投稿し直した時点で更新する）。
    message_id: int | None = None
    posted_channel_id: int | None = None
    verified_role_id: int | None = None
    unverified_role_id: int | None = None
    title: str = ""
    description: str = ""
    created_at: str = ""
    updated_at: str = ""
    updated_by: int | None = None

    @property
    def posted(self) -> bool:
        """パネルを投稿済みか（メッセージ ID と実際の投稿先が揃っているか）。"""
        return self.message_id is not None and self.posted_channel_id is not None

    @property
    def configured(self) -> bool:
        """認証に必要な設定（付与するロール）が揃っているか。"""
        return self.verified_role_id is not None

    @property
    def version(self) -> str:
        """設定の世代（同時編集・古い出題の検知に使う）。未保存は空文字。"""
        return self.updated_at or ""


@dataclass(slots=True)
class Challenge:
    """計算問題 1 問（ユーザーごとに 1 件）。"""

    guild_id: int
    user_id: int
    question: str
    answer: str
    attempts: int = 0
    settings_version: str = ""
    created_at: str = ""
    expires_at: str = ""

    @property
    def remaining_attempts(self) -> int:
        return max(0, MAX_ANSWER_ATTEMPTS - self.attempts)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _safe_int(value: Any) -> int | None:
    """DB の値を安全に整数にする（壊れた値・bool は `None`）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_to_settings(row: Any) -> VerifySettings:
    return VerifySettings(
        guild_id=int(row["guild_id"]),
        enabled=bool(row["enabled"]),
        mode=str(row["mode"]),
        channel_id=_safe_int(row["channel_id"]),
        message_id=_safe_int(row["message_id"]),
        posted_channel_id=_safe_int(row["posted_channel_id"]),
        verified_role_id=_safe_int(row["verified_role_id"]),
        unverified_role_id=_safe_int(row["unverified_role_id"]),
        title=str(row["title"] or ""),
        description=str(row["description"] or ""),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        updated_by=_safe_int(row["updated_by"]),
    )


def _row_to_challenge(row: Any) -> Challenge:
    return Challenge(
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        question=str(row["question"]),
        answer=str(row["answer"]),
        attempts=int(row["attempts"]),
        settings_version=str(row["settings_version"] or ""),
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
    )


# --------------------------------------------------------------------------- #
# 入力の検証
# --------------------------------------------------------------------------- #
def validate_mode(mode: str | None) -> str:
    """認証方式を検証する（`button` / `math` / `web` 以外は `ValueError`）。"""
    value = (mode or "").strip().lower()
    if value not in MODES:
        raise ValueError(
            "認証方式は `button`（ワンクリック）・`math`（計算問題）・`web`（Web 認証）のいずれかで指定してください。"
        )
    return value


def clean_title(title: str | None) -> str:
    """パネルのタイトルを検証する（空なら既定のタイトルを表示する）。"""
    value = (title or "").strip()
    if len(value) > MAX_TITLE:
        raise ValueError(f"パネルのタイトルは {MAX_TITLE} 文字以内にしてください。")
    return value


def clean_description(description: str | None) -> str:
    """パネルの説明文を検証する（空なら既定の案内文を表示する）。"""
    value = (description or "").strip()
    if len(value) > MAX_DESCRIPTION:
        raise ValueError(f"パネルの説明文は {MAX_DESCRIPTION} 文字以内にしてください。")
    return value


def clean_role_id(value: Any, *, field_name: str) -> int:
    """ロール ID を検証する（整数または十進数字の文字列だけを受け付ける）。

    `int()` は `10.5` を 10、`"1_0"` を 10 と読むため、受け取った値と違う ID を
    保存しないよう、型と十進数字（`isdecimal()`）を先に確かめる。
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name}のロールを指定してください。")
    if isinstance(value, int):
        role_id = value
    elif isinstance(value, str) and value.strip().isdecimal():
        try:
            role_id = int(value.strip())
        except ValueError:  # 十進数字なのに読めない（想定外）
            raise ValueError(f"{field_name}のロールを指定してください。") from None
    else:
        raise ValueError(f"{field_name}のロールを指定してください。")
    if role_id <= 0:
        raise ValueError(f"{field_name}のロールを指定してください。")
    return role_id


def validate_roles(verified_role_id: Any, unverified_role_id: Any) -> tuple[int, int | None]:
    """認証済みロール（必須）と未認証ロール（任意）を検証する。

    同じロールを「付ける」「外す」に同時指定すると、付けた直後に外れてしまうため拒否する。
    """
    verified = clean_role_id(verified_role_id, field_name="認証済み")
    if unverified_role_id in (None, ""):
        return verified, None
    unverified = clean_role_id(unverified_role_id, field_name="未認証")
    if unverified == verified:
        raise ValueError("認証済みロールと未認証ロールに同じロールは指定できません。")
    return verified, unverified


def panel_text(settings: VerifySettings | None) -> tuple[str, str]:
    """パネルに出すタイトルと説明文（未設定なら既定の文面）。"""
    mode = settings.mode if settings is not None else "button"
    title = (settings.title.strip() if settings is not None else "") or DEFAULT_TITLE
    description = (settings.description.strip() if settings is not None else "") or default_description(mode)
    return title, description


def default_description(mode: str) -> str:
    if mode == "math":
        return DEFAULT_DESCRIPTION_MATH
    if mode == "web":
        return DEFAULT_DESCRIPTION_WEB
    return DEFAULT_DESCRIPTION_BUTTON


def panel_payload(settings: VerifySettings) -> dict[str, Any]:
    """Web・Bot 間で受け渡すパネルの内容（`bot_bridge` 用の素の dict）。"""
    title, description = panel_text(settings)
    return {
        "guild_id": settings.guild_id,
        "mode": settings.mode,
        "channel_id": settings.channel_id,
        "verified_role_id": settings.verified_role_id,
        "unverified_role_id": settings.unverified_role_id,
        "title": title,
        "description": description,
    }


# --------------------------------------------------------------------------- #
# 設定の読み書き
# --------------------------------------------------------------------------- #
async def get_settings(db: Database, guild_id: int) -> VerifySettings:
    """ギルドの認証設定を返す（未保存なら既定値。書き込みはしない）。"""
    async with db.read() as conn:
        cursor = await conn.execute("SELECT * FROM verify_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_settings(row) if row is not None else VerifySettings(guild_id=int(guild_id))


async def has_settings(db: Database, guild_id: int) -> bool:
    async with db.read() as conn:
        cursor = await conn.execute("SELECT 1 FROM verify_settings WHERE guild_id = ?", (int(guild_id),))
        row = await cursor.fetchone()
        await cursor.close()
    return row is not None


async def save_settings(
    db: Database,
    guild_id: int,
    *,
    mode: str,
    verified_role_id: Any,
    unverified_role_id: Any = None,
    channel_id: int | None = None,
    title: str | None = None,
    description: str | None = None,
    enabled: bool,
    updated_by: int | None = None,
    expect_updated_at: str | None = None,
    audit: dict[str, object] | None = None,
) -> VerifySettings:
    """認証パネルの設定を保存する（投稿済みパネルの位置は動かさない）。

    `channel_id` は「次に投稿するチャンネル」で、いまパネルがある場所
    （`message_id` / `posted_channel_id`）とは別に持つ。投稿先を変えても登録は動かさず、
    投稿し直した時点で新しい場所へ付け替える（古いパネルの掃除を確実にする）。

    `expect_updated_at` を渡すと、画面を開いたときの世代と保存時の世代を比べ、違えば
    上書きせず `ValueError` にする（空文字は「まだ保存されていない」の意味）。
    """
    guild_id = int(guild_id)
    clean_mode = validate_mode(mode)
    verified, unverified = validate_roles(verified_role_id, unverified_role_id)
    clean_title_value = clean_title(title)
    clean_description_value = clean_description(description)
    now = _iso(_now())
    async with db.transaction() as conn:
        cursor = await conn.execute("SELECT * FROM verify_settings WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        await cursor.close()
        current = _row_to_settings(row) if row is not None else None
        current_version = current.version if current is not None else ""
        if expect_updated_at is not None and expect_updated_at != current_version:
            raise ValueError(
                "他の操作で認証の設定が変更されました。画面を再読み込みしてから、もう一度保存してください。"
            )
        # 予約ロール（管理者/Mod・除外・隔離）との重なりを、保存と同じトランザクションで
        # 最新の設定から確かめる（検証してから保存するまでの間に、別の操作で管理者ロールへ
        # 追加されても、特権と配布ロールが重なった状態を保存しない）。
        groups = await role_conflicts.groups_with_conn(conn, guild_id)
        # 保存後の組み合わせで判定する（認証済み→未認証の入れ替えを、旧未認証ロールとの
        # 重なりとして誤って拒否しないため）。
        groups["verify_role_ids"] = [verified] if verified is not None else []
        groups["verify_unverified_role_ids"] = [unverified] if unverified is not None else []
        if problem := role_conflicts.conflict_problem_with_groups(groups, "verify_role_ids", groups["verify_role_ids"]):
            raise ValueError(problem)
        if problem := role_conflicts.conflict_problem_with_groups(
            groups, "verify_unverified_role_ids", groups["verify_unverified_role_ids"]
        ):
            raise ValueError(problem)
        created_at = current.created_at if current is not None and current.created_at else now
        await conn.execute(
            """
            INSERT INTO verify_settings (
                guild_id, enabled, mode, channel_id, message_id, posted_channel_id, verified_role_id,
                unverified_role_id, title, description, created_at, updated_at, updated_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled = excluded.enabled,
                mode = excluded.mode,
                channel_id = excluded.channel_id,
                title = excluded.title,
                description = excluded.description,
                verified_role_id = excluded.verified_role_id,
                unverified_role_id = excluded.unverified_role_id,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (
                guild_id,
                1 if enabled else 0,
                clean_mode,
                _safe_int(channel_id) if channel_id is not None else (current.channel_id if current else None),
                current.message_id if current is not None else None,
                current.posted_channel_id if current is not None else None,
                verified,
                unverified,
                clean_title_value,
                clean_description_value,
                created_at,
                now,
                _safe_int(updated_by),
            ),
        )
        if audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "verify.update"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
        settings = await _read_settings_with_conn(conn, guild_id)
    if settings is None:
        raise ValueError("認証の設定を保存できませんでした。もう一度お試しください。")
    return settings


async def _read_settings_with_conn(conn: Any, guild_id: int) -> VerifySettings | None:
    cursor = await conn.execute("SELECT * FROM verify_settings WHERE guild_id = ?", (int(guild_id),))
    row = await cursor.fetchone()
    await cursor.close()
    return _row_to_settings(row) if row is not None else None


async def set_enabled(
    db: Database,
    guild_id: int,
    enabled: bool,
    *,
    updated_by: int | None = None,
    audit: dict[str, object] | None = None,
) -> VerifySettings | None:
    """認証の ON/OFF だけを切り替える（設定が無ければ `None`）。"""
    guild_id = int(guild_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE verify_settings SET enabled = ?, updated_at = ?, updated_by = ? WHERE guild_id = ?",
            (1 if enabled else 0, _iso(_now()), _safe_int(updated_by), guild_id),
        )
        changed = bool(cursor.rowcount)
        if changed and audit is not None:
            await dashboard.record_with_conn(
                conn,
                guild_id=guild_id,
                actor=str(audit.get("actor") or "unknown"),
                action=str(audit.get("action") or "verify.toggle"),
                detail=dashboard.audit_detail(audit),
                actor_id=dashboard.audit_actor_id(audit),
                dev=bool(audit.get("dev")),
            )
        settings = await _read_settings_with_conn(conn, guild_id) if changed else None
    return settings


async def set_panel_message(
    db: Database,
    guild_id: int,
    *,
    message_id: int | None,
    posted_channel_id: int | None,
) -> VerifySettings | None:
    """投稿したパネルの実際の位置を記録する（`None` を渡すと登録を消す）。"""
    guild_id = int(guild_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE verify_settings SET message_id = ?, posted_channel_id = ?, updated_at = ? WHERE guild_id = ?",
            (_safe_int(message_id), _safe_int(posted_channel_id), _iso(_now()), guild_id),
        )
        if not cursor.rowcount:
            return None
        return await _read_settings_with_conn(conn, guild_id)


# --------------------------------------------------------------------------- #
# 計算問題
# --------------------------------------------------------------------------- #
def normalize_answer(value: Any) -> str:
    """答えの入力を比べられる形にする（全角数字・空白・符号の揺れを吸収する）。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    return "".join(text.split())


def make_problem(rng: random.Random | random.SystemRandom | None = None) -> tuple[str, str]:
    """簡単な計算問題を 1 問作る（戻り値は `(問題文, 正解)`）。純粋関数。

    足し算と引き算だけを出し、引き算の答えは負にしない。答えは 4 桁以内に収まる。
    """
    generator = rng or random.SystemRandom()
    left = generator.randint(2, MAX_OPERAND)
    right = generator.randint(2, 9)
    if generator.random() < 0.5:
        return f"{left} + {right} = ?", str(left + right)
    big, small = (left, right) if left >= right else (right, left)
    return f"{big} − {small} = ?", str(big - small)


def _parsed_expiry(challenge: Challenge) -> datetime | None:
    """保存済みの期限を読む（壊れた値・タイムゾーンの無い値は `None`＝判定不能）。"""
    try:
        expires = datetime.fromisoformat(str(challenge.expires_at))
    except (TypeError, ValueError):
        return None
    if expires.tzinfo is None:
        # タイムゾーンの無い値は UTC と比較できず `TypeError` になるため、判定不能として扱う。
        return None
    return expires


def is_expired(challenge: Challenge, *, now: datetime | None = None) -> bool:
    """出題の有効期限が切れているか（壊れた・タイムゾーンの無い値は期限切れとして扱う）。"""
    expires = _parsed_expiry(challenge)
    if expires is None:
        return True
    return (now or _now()) >= expires


def seconds_left(challenge: Challenge, *, now: datetime | None = None) -> int:
    """出題の残り時間（秒）。期限切れ・壊れた・タイムゾーンの無い値は 0。"""
    expires = _parsed_expiry(challenge)
    if expires is None:
        return 0
    remaining = (expires - (now or _now())).total_seconds()
    return max(0, int(remaining))


async def start_challenge(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    settings_version: str = "",
    rng: random.Random | random.SystemRandom | None = None,
    now: datetime | None = None,
) -> tuple[Challenge | None, int]:
    """計算問題を出題する。戻り値は `(出題, 待ち時間の秒数)`。

    - 押し直すと問題は新しくなるが、**挑戦回数と期限は引き継ぐ**（同じ 10 分の間に
      3 回まで挑戦できる、という上限を押し直しでリセットさせない）。
    - 上限に達している・期限切れの窓が残っている場合は出題せず、待ち時間を返す。
    - `settings_version` は出題した時点の設定の世代。押し直しでは挑戦回数と期限だけを
      引き継ぎ、世代は現行のものに更新する（設定変更後に押し直せば、新しい設定で認証できる）。
    """
    guild_id, user_id = int(guild_id), int(user_id)
    async with db.transaction() as conn:
        # 書き込みロックの待ち時間で期限を過ぎても「まだ待ってください」と返さないよう、
        # 時刻は行を読んでから取る（明示的な `now` はテスト用にそのまま使う）。
        moment = now or _now()
        # 期限切れの出題は残さない（放置した人の行で DB を膨らませない）。
        await conn.execute("DELETE FROM verify_challenges WHERE expires_at < ?", (_iso(moment),))
        cursor = await conn.execute(
            "SELECT * FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        existing = _row_to_challenge(row) if row is not None else None
        if existing is not None and is_expired(existing, now=moment):
            await conn.execute("DELETE FROM verify_challenges WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
            existing = None
        if existing is not None and existing.attempts >= MAX_ANSWER_ATTEMPTS:
            return None, seconds_left(existing, now=moment)
        question, answer = make_problem(rng)
        if existing is not None:
            challenge = Challenge(
                guild_id=guild_id,
                user_id=user_id,
                question=question,
                answer=answer,
                attempts=existing.attempts,
                # 問題は現行の設定で出し直すため、世代も現行のものにする（古い世代を引き継ぐと、
                # 設定を変えた後の正解が常に `stale` になり、認証できなくなる）。
                settings_version=settings_version,
                created_at=existing.created_at,
                expires_at=existing.expires_at,
            )
        else:
            challenge = Challenge(
                guild_id=guild_id,
                user_id=user_id,
                question=question,
                answer=answer,
                attempts=0,
                settings_version=settings_version,
                created_at=_iso(moment),
                expires_at=_iso(moment + timedelta(seconds=CHALLENGE_TTL_SECONDS)),
            )
        await conn.execute(
            """
            INSERT INTO verify_challenges
                (guild_id, user_id, question, answer, attempts, settings_version, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                question = excluded.question,
                answer = excluded.answer,
                attempts = excluded.attempts,
                settings_version = excluded.settings_version,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
            """,
            (
                challenge.guild_id,
                challenge.user_id,
                challenge.question,
                challenge.answer,
                challenge.attempts,
                challenge.settings_version,
                challenge.created_at,
                challenge.expires_at,
            ),
        )
    return challenge, 0


async def get_challenge(db: Database, guild_id: int, user_id: int) -> Challenge | None:
    """その人に出題中の計算問題を返す（無ければ `None`）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
            (int(guild_id), int(user_id)),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return _row_to_challenge(row) if row is not None else None


async def submit_answer(
    db: Database,
    guild_id: int,
    user_id: int,
    answer: Any,
    *,
    settings_version: str | None = None,
    now: datetime | None = None,
) -> tuple[str, Challenge | None]:
    """計算問題の答えを照合する。

    戻り値は `(結果, 出題)`。結果は次のいずれか。

    - `ok`: 正解（出題は消す）
    - `wrong`: 不正解（残り回数があれば出題を残す）
    - `locked`: 不正解が上限に達した（出題は残し、期限まで次の出題を止める）
    - `stale`: 出題したあとに設定が変わった（押し直すと現行の設定で出し直す。試行回数・期限は残す）
    - `expired`: 期限切れ（出題を消す）
    - `missing`: 出題が無い（押し直しが必要）

    `settings_version` を渡すと、出題時と設定の世代を比べる（認証方式やロールを変えた
    あとに、古い問題の正解で新しい設定のロールを配らないため）。
    """
    guild_id, user_id = int(guild_id), int(user_id)
    async with db.transaction() as conn:
        # 書き込みロックの待ち時間で期限を過ぎても受け付けないよう、行を読んだ後に時刻を取る。
        moment = now or _now()
        cursor = await conn.execute(
            "SELECT * FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return "missing", None
        challenge = _row_to_challenge(row)
        if is_expired(challenge, now=moment):
            await conn.execute(
                "DELETE FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            return "expired", challenge
        if settings_version is not None and challenge.settings_version != settings_version:
            # 出題後に設定が変わった。ただし試行回数と期限は残す（押し直しで上限が戻らないように）。
            return "stale", challenge
        if challenge.attempts >= MAX_ANSWER_ATTEMPTS:
            # 上限に達している（古い Modal からの提出など）。期限までは受け付けない。
            return "locked", challenge
        if normalize_answer(answer) == normalize_answer(challenge.answer):
            await conn.execute(
                "DELETE FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            return "ok", challenge
        challenge.attempts += 1
        if challenge.attempts >= MAX_ANSWER_ATTEMPTS:
            await conn.execute(
                "UPDATE verify_challenges SET attempts = ? WHERE guild_id = ? AND user_id = ?",
                (challenge.attempts, guild_id, user_id),
            )
            return "locked", challenge
        await conn.execute(
            "UPDATE verify_challenges SET attempts = ? WHERE guild_id = ? AND user_id = ?",
            (challenge.attempts, guild_id, user_id),
        )
        return "wrong", challenge


async def clear_challenge(db: Database, guild_id: int, user_id: int) -> None:
    """出題を取り消す（認証成功後・パネル停止時など）。"""
    await db.write(
        "DELETE FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
        (int(guild_id), int(user_id)),
    )


async def clear_guild_challenges(db: Database, guild_id: int) -> int:
    """そのギルドの出題をすべて消す（パネルを停止・削除したとき）。"""
    return await db.write("DELETE FROM verify_challenges WHERE guild_id = ?", (int(guild_id),))


# --------------------------------------------------------------------------- #
# Web 認証（短命・1 回限りのトークンと待ち行列）
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class WebVerifyRequest:
    """Web 認証の待ちリクエスト 1 件（ギルド＋ユーザーが主キー）。

    トークンの生の値は保存せず、SHA-256 のハッシュだけを持つ（DB が読まれてもリンクを
    復元できない）。IP アドレス・端末情報・User-Agent などは一切保存しない。
    """

    guild_id: int
    user_id: int
    token_hash: str
    settings_version: str
    requested_at: str
    expires_at: str
    claimed_at: str | None = None


@dataclass(slots=True)
class WebTokenClaims:
    """検証済みの Web 認証トークンの中身（署名と有効期限を確認済み）。"""

    guild_id: int
    user_id: int
    settings_version: str
    expires_at: str
    nonce: str = ""
    token_hash: str = ""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes | None:
    if not text or not text.isascii():
        return None
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, UnicodeEncodeError):
        return None


def _web_signature(secret: str, payload_b64: str) -> str:
    """トークンのペイロード部分に対する HMAC-SHA256 署名（base64url）。"""
    digest = hmac.new(
        secret.encode("utf-8"), WEB_TOKEN_KDF_PREFIX + payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    return _b64encode(digest)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _parse_iso(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def make_web_token(
    secret: str,
    *,
    guild_id: int,
    user_id: int,
    settings_version: str,
    nonce: str,
    expires_epoch: int,
) -> str:
    """Web 認証トークン（`v1.<payload>.<HMAC 署名>`）を作る。

    中身はギルド ID・ユーザー ID・設定の世代・推測できない nonce・有効期限（UNIX 秒）だけ。
    秘密が空のときは平文にフォールバックせず `ValueError` にする（fail-closed）。
    """
    if not secret:
        raise ValueError("セッション秘密が空のため、Web 認証トークンを発行できません。")
    payload = {
        "g": int(guild_id),
        "u": int(user_id),
        "v": str(settings_version),
        "n": str(nonce),
        "e": int(expires_epoch),
    }
    payload_b64 = _b64encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
    return f"{WEB_TOKEN_PREFIX}.{payload_b64}.{_web_signature(secret, payload_b64)}"


def parse_web_token(token: Any, secret: str, *, now: datetime | None = None) -> WebTokenClaims | None:
    """トークンの署名・形式・有効期限を検証する（DB は見ない純粋関数）。

    改ざん・別の秘密・形式違い・期限切れはすべて `None`。
    """
    if not secret or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != WEB_TOKEN_PREFIX:
        return None
    _, payload_b64, signature = parts
    if not payload_b64 or not signature:
        return None
    expected = _web_signature(secret, payload_b64)
    if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
        return None
    raw = _b64decode(payload_b64)
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    guild_id = payload.get("g")
    user_id = payload.get("u")
    expires_epoch = payload.get("e")
    version = payload.get("v")
    nonce = payload.get("n")
    if (
        isinstance(guild_id, bool)
        or isinstance(user_id, bool)
        or isinstance(expires_epoch, bool)
        or not isinstance(guild_id, int)
        or not isinstance(user_id, int)
        or not isinstance(expires_epoch, int)
        or guild_id <= 0
        or user_id <= 0
        or not isinstance(version, str)
        or not isinstance(nonce, str)
        or len(nonce) < 8
    ):
        return None
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    if int(moment.timestamp()) >= expires_epoch:
        return None
    expires_at = _iso(datetime.fromtimestamp(expires_epoch, UTC))
    return WebTokenClaims(
        guild_id=guild_id,
        user_id=user_id,
        settings_version=version,
        expires_at=expires_at,
        nonce=nonce,
        token_hash=_token_hash(str(token)),
    )


async def web_token_secret(db: Database, configured: str = "") -> str:
    """Web 認証トークンの署名鍵を返す（Web ダッシュボードのセッション鍵と同じもの）。

    `SESSION_SECRET` が設定されていればそれを使い、未設定なら `services.sessions` と
    同じ方法（DB と同じディレクトリの `.session_secret`）で解決する。Bot と Web が
    同じ鍵を使うため、どちらのプロセスから発行・検証しても一致する。
    """
    from services import sessions

    return await sessions.resolve_secret(db, configured)


def request_is_active(request: WebVerifyRequest, *, now: datetime | None = None) -> bool:
    """待ちリクエストのリンクがまだ有効（期限内）か。"""
    expires = _parse_iso(request.expires_at)
    if expires is None:
        return False
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment < expires


async def issue_web_request(
    db: Database,
    guild_id: int,
    user_id: int,
    settings_version: str,
    secret: str,
    *,
    now: datetime | None = None,
    ttl_seconds: int = WEB_TOKEN_TTL_SECONDS,
) -> tuple[str, WebVerifyRequest]:
    """Web 認証のトークンを発行し、待ちリクエストを保存する（同じ人は新しいリンクで置き換え）。

    戻り値は `(生のトークン, 保存した待ちリクエスト)`。生のトークンは呼び出し側で
    一度だけ案内に使い、DB にはハッシュだけを保存する。
    """
    guild_id, user_id = int(guild_id), int(user_id)
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    ttl = max(60, min(int(ttl_seconds), 3600))
    expires = moment + timedelta(seconds=ttl)
    nonce = secrets.token_urlsafe(18)
    token = make_web_token(
        secret,
        guild_id=guild_id,
        user_id=user_id,
        settings_version=str(settings_version or ""),
        nonce=nonce,
        expires_epoch=int(expires.timestamp()),
    )
    token_hash = _token_hash(token)
    requested_at = _iso(moment)
    expires_at = _iso(expires)
    cutoff = _iso(moment - timedelta(days=WEB_REQUEST_RETENTION_DAYS))
    async with db.transaction() as conn:
        # 古い待ちリクエストを掃除し、上限を超えたら古いものから消す（DB を膨らませない）。
        await conn.execute(
            "DELETE FROM verify_web_requests WHERE guild_id = ? AND requested_at < ?", (guild_id, cutoff)
        )
        await conn.execute(
            """
            DELETE FROM verify_web_requests
            WHERE guild_id = ? AND rowid NOT IN (
                SELECT rowid FROM verify_web_requests WHERE guild_id = ?
                ORDER BY requested_at DESC, rowid DESC LIMIT ?
            )
            """,
            (guild_id, guild_id, MAX_WEB_REQUESTS_PER_GUILD),
        )
        await conn.execute(
            """
            INSERT INTO verify_web_requests
                (guild_id, user_id, token_hash, settings_version, requested_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                token_hash = excluded.token_hash,
                settings_version = excluded.settings_version,
                requested_at = excluded.requested_at,
                expires_at = excluded.expires_at
            """,
            (guild_id, user_id, token_hash, str(settings_version or ""), requested_at, expires_at),
        )
    return token, WebVerifyRequest(
        guild_id=guild_id,
        user_id=user_id,
        token_hash=token_hash,
        settings_version=str(settings_version or ""),
        requested_at=requested_at,
        expires_at=expires_at,
    )


async def validate_web_token(
    db: Database, token: Any, secret: str, *, now: datetime | None = None
) -> WebTokenClaims | None:
    """トークンを検証する（消費はしない）。署名・期限に加えて、宛先の待ちリクエストと照合する。

    管理側でリンクが再発行されていたり、設定の世代が変わっていたり、期限切れなら `None`。
    """
    claims = parse_web_token(token, secret, now=now)
    if claims is None:
        return None
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT guild_id, user_id, settings_version, expires_at FROM verify_web_requests WHERE token_hash = ?",
            (_token_hash(str(token)),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return None
    if int(row["guild_id"]) != claims.guild_id or int(row["user_id"]) != claims.user_id:
        return None
    if str(row["settings_version"] or "") != claims.settings_version:
        return None
    expires = _parse_iso(row["expires_at"])
    if expires is None or moment >= expires:
        return None
    return claims


async def consume_web_token(
    db: Database, token: Any, secret: str, *, now: datetime | None = None
) -> WebTokenClaims | None:
    """トークンを 1 回だけ消費する（署名・期限・保存行が一致したときだけ行を消す）。

    条件付き DELETE の削除件数で判定するため、同時に 2 回送られても成功するのは 1 回だけ。
    Web 認証ページでは、失敗時に同じリンクで再試行できるよう `reserve_web_token` →
    成功後に `finalize_web_token` / 失敗時に `release_web_token` を使う。
    """
    claims = parse_web_token(token, secret, now=now)
    if claims is None:
        return None
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    token_hash = _token_hash(str(token))
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT guild_id, user_id, settings_version, expires_at FROM verify_web_requests WHERE token_hash = ?",
            (token_hash,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        if (
            int(row["guild_id"]) != claims.guild_id
            or int(row["user_id"]) != claims.user_id
            or str(row["settings_version"] or "") != claims.settings_version
        ):
            return None
        expires = _parse_iso(row["expires_at"])
        if expires is None or moment >= expires:
            return None
        cursor = await conn.execute("DELETE FROM verify_web_requests WHERE token_hash = ?", (token_hash,))
        removed = bool(cursor.rowcount)
    return claims if removed else None


async def reserve_web_token(
    db: Database,
    token: Any,
    secret: str,
    *,
    now: datetime | None = None,
    claim_ttl_seconds: int = 60,
) -> WebTokenClaims | None:
    """Web 認証の送信を 1 件だけ予約する（まだ行は消さない）。

    同じトークンで同時に送られても予約できるのは 1 件だけ（`claimed_at` を条件付きで立てる）。
    予約が古い（`claim_ttl_seconds` を過ぎた。処理中にプロセスが落ちた場合など）は取り直せる。
    トークンが無効・期限切れ・再発行済み・設定の世代が違う・他の送信を処理中なら `None`。
    """
    claims = parse_web_token(token, secret, now=now)
    if claims is None:
        return None
    moment = now or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    token_hash = _token_hash(str(token))
    stale_before = moment - timedelta(seconds=max(1, int(claim_ttl_seconds)))
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT guild_id, user_id, settings_version, expires_at, claimed_at "
            "FROM verify_web_requests WHERE token_hash = ?",
            (token_hash,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        if int(row["guild_id"]) != claims.guild_id or int(row["user_id"]) != claims.user_id:
            return None
        if str(row["settings_version"] or "") != claims.settings_version:
            return None
        expires = _parse_iso(row["expires_at"])
        if expires is None or moment >= expires:
            return None
        claimed = _parse_iso(row["claimed_at"]) if row["claimed_at"] else None
        if claimed is not None and claimed > stale_before:
            # 他の送信が処理中（同時に 2 回認証させない）。
            return None
        await conn.execute(
            "UPDATE verify_web_requests SET claimed_at = ? WHERE token_hash = ?",
            (_iso(moment), token_hash),
        )
    return claims


async def release_web_token(db: Database, token: Any) -> bool:
    """予約したトークンを解放する（認証に失敗したとき、同じ未期限のリンクで再試行できるように）。

    トークンが再発行で置き換わっていれば行は消えているため、何もせず `False` を返す。
    """
    if not isinstance(token, str) or not token:
        return False
    changed = await db.write(
        "UPDATE verify_web_requests SET claimed_at = NULL WHERE token_hash = ?",
        (_token_hash(token),),
    )
    return bool(changed)


async def finalize_web_token(db: Database, token: Any) -> bool:
    """認証が完了したトークンの待ちリクエストを消す（予約した本人のトークンだけ）。"""
    if not isinstance(token, str) or not token:
        return False
    removed = await db.write("DELETE FROM verify_web_requests WHERE token_hash = ?", (_token_hash(token),))
    return bool(removed)


async def list_web_requests(
    db: Database, guild_id: int, *, limit: int = 50, before: str | None = None
) -> list[WebVerifyRequest]:
    """Web 認証の待ちリクエストを古い順に返す（最大 200 件）。`before` は発行時刻の上限。"""
    safe_limit = max(1, min(int(limit), 200))
    params: list[Any] = [int(guild_id)]
    where = "guild_id = ?"
    if before:
        where += " AND requested_at <= ?"
        params.append(str(before))
    params.append(safe_limit)
    async with db.read() as conn:
        cursor = await conn.execute(
            f"""
            SELECT guild_id, user_id, token_hash, settings_version, requested_at, expires_at, claimed_at
            FROM verify_web_requests WHERE {where} ORDER BY requested_at ASC, user_id ASC LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [
        WebVerifyRequest(
            guild_id=int(row["guild_id"]),
            user_id=int(row["user_id"]),
            token_hash=str(row["token_hash"]),
            settings_version=str(row["settings_version"] or ""),
            requested_at=str(row["requested_at"]),
            expires_at=str(row["expires_at"]),
            claimed_at=row["claimed_at"],
        )
        for row in rows
    ]


async def count_web_requests(db: Database, guild_id: int, *, before: str | None = None) -> int:
    """Web 認証の待ち人数を返す（`before` を渡すとその発行時刻までの件数）。"""
    params: list[Any] = [int(guild_id)]
    where = "guild_id = ?"
    if before:
        where += " AND requested_at <= ?"
        params.append(str(before))
    async with db.read() as conn:
        cursor = await conn.execute(f"SELECT COUNT(*) FROM verify_web_requests WHERE {where}", params)
        row = await cursor.fetchone()
        await cursor.close()
    return int(row[0]) if row is not None else 0


async def latest_requested_at(db: Database, guild_id: int) -> str | None:
    """いまの待ちリクエストでいちばん新しい発行時刻（確認画面の区切りに使う）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT MAX(requested_at) FROM verify_web_requests WHERE guild_id = ?", (int(guild_id),)
        )
        row = await cursor.fetchone()
        await cursor.close()
    if row is None or row[0] is None:
        return None
    return str(row[0])


async def delete_web_request(db: Database, guild_id: int, user_id: int, *, token_hash: str | None = None) -> bool:
    """待ちリクエストを 1 件消す（認証完了・承認・退出のとき）。

    `token_hash` を渡すと、そのトークンの行だけを消す（処理中に新しいリンクへ
    再発行されていた場合に、新しいほうを消してしまわないため）。
    """
    params: list[Any] = [int(guild_id), int(user_id)]
    sql = "DELETE FROM verify_web_requests WHERE guild_id = ? AND user_id = ?"
    if token_hash is not None:
        sql += " AND token_hash = ?"
        params.append(str(token_hash))
    removed = await db.write(sql, params)
    return bool(removed)


async def clear_web_requests(db: Database, guild_id: int, *, before: str | None = None) -> int:
    """ギルドの待ちリクエストを消す（一時停止・削除・一括却下のとき）。

    `before` を渡すと、その発行時刻までのリクエストだけを消す（確認後に新しく発行された分は残す）。
    """
    params: list[Any] = [int(guild_id)]
    sql = "DELETE FROM verify_web_requests WHERE guild_id = ?"
    if before:
        sql += " AND requested_at <= ?"
        params.append(str(before))
    return await db.write(sql, params)
