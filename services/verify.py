"""認証パネル（Verify Panel）の設定と、計算問題の出題・照合を扱う。

パネルの見た目・ボタン・ロールの付与は `cogs/verify.py`、ここでは「どのチャンネルに
どの方式（ワンクリック／計算問題）でパネルを出すか」「認証成功時に付ける／外すロール」
「計算問題の正解」を SQLite に保存する。ロールを実際に付けるかどうかの判定も
`cogs/ui.py` の共通ヘルパーで行い、この層は Discord に依存しない。
"""

from __future__ import annotations

import random
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services import dashboard
from services.database import Database

# 認証方式。`button` はワンクリック、`math` は簡単な計算問題。
MODES: tuple[str, ...] = ("button", "math")
MODE_LABELS: dict[str, str] = {
    "button": "ワンクリック（✅ を押すだけ）",
    "math": "計算問題（正解で認証）",
}
DEFAULT_TITLE = "サーバー認証"
DEFAULT_DESCRIPTION_BUTTON = "下の「✅ 認証する」を押すと認証が完了します。"
DEFAULT_DESCRIPTION_MATH = "下の「✅ 認証する」を押すと計算問題が出ます。答えを入力すると認証が完了します。"
MAX_TITLE = 256
MAX_DESCRIPTION = 2000
# 計算問題の有効時間と、1 問あたりの挑戦回数。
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
    channel_id: int | None = None
    message_id: int | None = None
    verified_role_id: int | None = None
    unverified_role_id: int | None = None
    title: str = ""
    description: str = ""
    created_at: str = ""
    updated_at: str = ""
    updated_by: int | None = None

    @property
    def posted(self) -> bool:
        """パネルを投稿済みか（メッセージ ID とチャンネルが揃っているか）。"""
        return self.message_id is not None and self.channel_id is not None

    @property
    def configured(self) -> bool:
        """認証に必要な設定（付与するロール）が揃っているか。"""
        return self.verified_role_id is not None


@dataclass(slots=True)
class Challenge:
    """計算問題 1 問（ユーザーごとに 1 件）。"""

    guild_id: int
    user_id: int
    question: str
    answer: str
    attempts: int = 0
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
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
    )


# --------------------------------------------------------------------------- #
# 入力の検証
# --------------------------------------------------------------------------- #
def validate_mode(mode: str | None) -> str:
    """認証方式を検証する（`button` / `math` 以外は `ValueError`）。"""
    value = (mode or "").strip().lower()
    if value not in MODES:
        raise ValueError("認証方式は `button`（ワンクリック）か `math`（計算問題）で指定してください。")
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
    """ロール ID を検証する（正の整数以外は `ValueError`）。"""
    if isinstance(value, bool):
        raise ValueError(f"{field_name}のロールを指定してください。")
    try:
        role_id = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name}のロールを指定してください。") from None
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
    return DEFAULT_DESCRIPTION_MATH if mode == "math" else DEFAULT_DESCRIPTION_BUTTON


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
    """認証パネルの設定を保存する（パネルの投稿位置は変えない）。

    `expect_updated_at` を渡すと、読み取ってから保存するまでの間に別の操作で設定が
    変わっていた場合（`updated_at` が違う）は上書きせず `ValueError` にする。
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
        if expect_updated_at is not None and current is not None and current.updated_at != expect_updated_at:
            raise ValueError(
                "他の操作で認証の設定が変更されました。画面を再読み込みしてから、もう一度保存してください。"
            )
        created_at = current.created_at if current is not None and current.created_at else now
        await conn.execute(
            """
            INSERT INTO verify_settings (
                guild_id, enabled, mode, channel_id, message_id, verified_role_id,
                unverified_role_id, title, description, created_at, updated_at, updated_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                # 指定が無ければ保存済みの投稿先を保つ（投稿し直すと実際の位置で上書きする）。
                _safe_int(channel_id) if channel_id is not None else (current.channel_id if current else None),
                current.message_id if current is not None else None,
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
                detail=dict(audit.get("detail") or {}),  # type: ignore[arg-type]
                actor_id=audit.get("actor_id"),  # type: ignore[arg-type]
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
                detail=dict(audit.get("detail") or {}),  # type: ignore[arg-type]
                actor_id=audit.get("actor_id"),  # type: ignore[arg-type]
                dev=bool(audit.get("dev")),
            )
        settings = await _read_settings_with_conn(conn, guild_id) if changed else None
    return settings


async def set_panel_message(
    db: Database,
    guild_id: int,
    *,
    message_id: int | None,
    channel_id: int | None,
) -> VerifySettings | None:
    """投稿したパネルの位置を記録する（`None` を渡すと登録を消す）。"""
    guild_id = int(guild_id)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE verify_settings SET message_id = ?, channel_id = ?, updated_at = ? WHERE guild_id = ?",
            (
                _safe_int(message_id),
                _safe_int(channel_id),
                _iso(_now()),
                guild_id,
            ),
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


def is_expired(challenge: Challenge, *, now: datetime | None = None) -> bool:
    """出題の有効期限が切れているか（壊れた日時は期限切れとして扱う）。"""
    try:
        expires = datetime.fromisoformat(challenge.expires_at)
    except (TypeError, ValueError):
        return True
    moment = now or _now()
    return moment >= expires


async def create_challenge(
    db: Database,
    guild_id: int,
    user_id: int,
    *,
    rng: random.Random | random.SystemRandom | None = None,
    now: datetime | None = None,
) -> Challenge:
    """計算問題を出題する（同じ人が押し直したら新しい問題で上書きする）。"""
    guild_id, user_id = int(guild_id), int(user_id)
    question, answer = make_problem(rng)
    moment = now or _now()
    challenge = Challenge(
        guild_id=guild_id,
        user_id=user_id,
        question=question,
        answer=answer,
        attempts=0,
        created_at=_iso(moment),
        expires_at=_iso(moment + timedelta(seconds=CHALLENGE_TTL_SECONDS)),
    )
    async with db.transaction() as conn:
        # 期限切れの出題は残さない（放置した人の行で DB を膨らませない）。
        await conn.execute("DELETE FROM verify_challenges WHERE expires_at < ?", (_iso(moment),))
        await conn.execute(
            """
            INSERT INTO verify_challenges (guild_id, user_id, question, answer, attempts, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                question = excluded.question,
                answer = excluded.answer,
                attempts = excluded.attempts,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
            """,
            (
                challenge.guild_id,
                challenge.user_id,
                challenge.question,
                challenge.answer,
                challenge.attempts,
                challenge.created_at,
                challenge.expires_at,
            ),
        )
    return challenge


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
    now: datetime | None = None,
) -> tuple[str, Challenge | None]:
    """計算問題の答えを照合する。

    戻り値は `(結果, 出題)`。結果は次のいずれか。

    - `ok`: 正解（出題は消す）
    - `wrong`: 不正解（残り回数があれば出題を残す）
    - `locked`: 不正解が上限に達した（出題を消す＝押し直しが必要）
    - `expired`: 期限切れ（出題を消す）
    - `missing`: 出題が無い（押し直しが必要）
    """
    guild_id, user_id = int(guild_id), int(user_id)
    moment = now or _now()
    async with db.transaction() as conn:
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
        if normalize_answer(answer) == normalize_answer(challenge.answer):
            await conn.execute(
                "DELETE FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            return "ok", challenge
        challenge.attempts += 1
        if challenge.attempts >= MAX_ANSWER_ATTEMPTS:
            await conn.execute(
                "DELETE FROM verify_challenges WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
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
