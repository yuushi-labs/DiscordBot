"""FastAPI 製の Web ダッシュボード（`python main.py` で Bot と同時に起動する）。

- 認証: Discord OAuth2（既定）。`DASHBOARD_DEV_TOKEN` を設定したときだけ開発用ログイン。
- 認可: ログインユーザーが `ADMINISTRATOR` / `MANAGE_GUILD` を持つギルドだけ操作できる。
- データ: Bot と同じ SQLite（WAL）を `services/` 経由で読み書きする。秘密情報は出さない。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from services import (
    ai_moderation,
    analytics,
    bot_bridge,
    dashboard,
    duration,
    guild_settings,
    heat,
    moderation,
    role_conflicts,
    role_validation,
    sessions,
    tuning,
    welcome,
)
from services import announce as announce_service
from services import backup as backup_service
from services import defense_radar as radar_service
from services import detections as detection_service
from services import giveaway as giveaway_service
from services import levels as levels_service
from services import logging as audit_service
from services import rolepanel as rolepanel_service
from services import starboard as starboard_service
from services import sticky as sticky_service
from services import tags as tag_service
from services import tempvoice as tempvoice_service
from services import tickets as ticket_service
from services import verify as verify_service
from services import warn_escalation as warn_service
from services.database import Database
from services.moderation import ACTION_LABELS as PUNISHMENT_LABELS
from web.auth import (
    COOKIE_NAME,
    SESSION_TTL_SECONDS,
    STATE_COOKIE_NAME,
    STATE_TTL_SECONDS,
    DiscordOAuthClient,
    OAuthClient,
    Session,
    load_session_id,
    manageable_guilds,
    new_session_id,
    new_state,
    sign_session_id,
    state_is_valid,
    trimmed_guilds,
)
from web.config import WebSettings, load_web_settings

logger = logging.getLogger(__name__)

MANAGE_ROLES = 1 << 28
# リクエスト本体の上限（フォーム/JSON）。巨大な配列で DB を膨らませない。
MAX_BODY_BYTES = 1_000_000
# ロール系設定（実行者に「ロールの管理」相当を要求する項目）。
ROLE_SETTING_KEYS = frozenset({"admin_role_ids", "exempt_role_ids", "quarantine_role_id", "auto_role_ids"})
_ICON_HASH_RE = re.compile(r"^[0-9A-Za-z_]{1,64}$")

BASE_DIR = Path(__file__).resolve().parent
PRESETS = {
    "relaxed": "ゆるめ",
    "standard": "標準",
    "strict": "厳格",
}
STAGE_LABELS = {
    "delete": "削除",
    "warn": "警告",
    "timeout": "タイムアウト",
    "quarantine": "隔離",
    "kick": "Kick",
    "ban": "BAN",
}
# 検知の配点は英語キーで保存している（値・キーは変えない）。画面にはこの日本語名を出す。
WEIGHT_LABELS = {
    "invite": "招待リンク",
    "everyone": "@everyone・@here",
    "mass_mention": "大量メンション",
    "similar": "類似文の連投",
    "cross_spam": "複数人の分散スパム（クロスユーザー連投）",
    "rapid": "連投",
    "emoji": "絵文字の過多（スタンプは数えません）",
    "link": "通常リンク",
}

# Bot 招待 URL で求める権限（管理・荒らし対策・チケット・抽選などに必要なもの）。
# 管理者（Administrator）は要求しない。
INVITE_PERMISSIONS = sum(
    (
        1 << 1,  # KICK_MEMBERS
        1 << 2,  # BAN_MEMBERS
        1 << 4,  # MANAGE_CHANNELS
        1 << 5,  # MANAGE_GUILD
        1 << 6,  # ADD_REACTIONS
        1 << 7,  # VIEW_AUDIT_LOG
        1 << 10,  # VIEW_CHANNEL
        1 << 11,  # SEND_MESSAGES
        1 << 13,  # MANAGE_MESSAGES
        1 << 14,  # EMBED_LINKS
        1 << 15,  # ATTACH_FILES
        1 << 16,  # READ_MESSAGE_HISTORY
        1 << 17,  # MENTION_EVERYONE
        1 << 18,  # USE_EXTERNAL_EMOJIS
        1 << 28,  # MANAGE_ROLES
        1 << 29,  # MANAGE_WEBHOOKS
        1 << 40,  # MODERATE_MEMBERS
    )
)


class _BodyTooLarge(Exception):
    """受信中に上限を超えた本文（ASGI ミドルウェア内で 413 にする）。"""


class BodyLimitMiddleware:
    """Content-Length が無い（チャンク転送）場合も、受信した本文の累積サイズを制限する。"""

    def __init__(self, app, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        total = 0

        async def limited_receive():
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.max_bytes:
                    raise _BodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _BodyTooLarge:
            with suppress(Exception):
                response = JSONResponse({"detail": "リクエストが大きすぎます。"}, status_code=413)
                await response(scope, receive, send)


def asset_version(static_dir: Path | None = None) -> str:
    """CSS / JS の内容からキャッシュバスターの版を作る。

    静的ファイルは `max-age` 付きで配信されるため、内容を変えてもブラウザや CDN に
    古い CSS（ダークモード未対応のもの）が残ることがある。内容が変われば URL も
    変わるよう `?v=<hash>` を付ける。
    """
    directory = static_dir or (BASE_DIR / "static")
    digest = hashlib.sha256()
    for name in ("style.css", "app.js", "theme-init.js"):
        try:
            digest.update((directory / name).read_bytes())
        except OSError:
            digest.update(name.encode("utf-8"))
    return digest.hexdigest()[:12]


def guild_icon_url(guild_id: Any, icon: Any, *, size: int = 64) -> str | None:
    """ギルドアイコンの CDN URL を作る（アイコン未設定なら `None`）。

    Discord の `icon` はハッシュ文字列。アニメーションアイコン（`a_` で始まる）は
    `png` を要求すると 404 になるため、その場合だけ `gif` を使う。
    """
    value = str(icon or "").strip()
    guild_text = str(guild_id or "").strip()
    if not value or not guild_text.isdigit():
        return None
    if not _ICON_HASH_RE.fullmatch(value):
        # Discord 由来の値だが、URL に埋め込む前に形式を検証する。
        return None
    extension = "gif" if value.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/icons/{guild_text}/{value}.{extension}?size={int(size)}"


def avatar_url(user_id: Any, avatar: Any, *, size: int = 64) -> str | None:
    """ユーザーのアバター CDN URL を作る（未設定なら `None`）。"""
    value = str(avatar or "").strip()
    user_text = str(user_id or "").strip()
    if not value or not user_text.isdigit():
        return None
    if not _ICON_HASH_RE.fullmatch(value):
        return None
    extension = "gif" if value.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_text}/{value}.{extension}?size={int(size)}"


def build_invite_url(client_id: str, guild_id: int | None = None) -> str | None:
    """Bot の OAuth2 招待 URL を作る（`DISCORD_CLIENT_ID` 未設定なら `None`）。

    Client ID は公開値なので画面に出してよい。Client Secret・トークンは出さない。
    """
    value = (client_id or "").strip()
    if not value:
        return None
    params = {
        "client_id": value,
        "scope": "bot applications.commands",
        "permissions": str(INVITE_PERMISSIONS),
    }
    if guild_id is not None:
        params["guild_id"] = str(guild_id)
        params["disable_guild_select"] = "true"
    return "https://discord.com/oauth2/authorize?" + urlencode(params)


def _extra_role_options(ids: list[int], roles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """選択肢に出ない保存済みロール ID を、選択状態のまま残すための一覧を作る。

    既定ロール（@everyone）は新しい選択肢には出さないが、保存済みなら表示して残す
    （見えなくして、無関係な保存で黙って消さない）。名前はスナップショットにあれば使う。
    """
    selectable = {str(role.get("id")) for role in roles if not role.get("is_default")}
    names = {str(role.get("id")): role.get("name") for role in roles}
    return [{"id": role_id, "name": names.get(str(role_id))} for role_id in ids if str(role_id) not in selectable]


def _int_id(value: object) -> int | None:
    """JSON 由来の値を int にする（数値・数字文字列として読めない値は `None`）。

    `dict.get()` の戻りは `Any | None` で、`int()` が受け付ける型（`str` / `SupportsInt` など）として
    は型付けられないため、変換の入口だけ `# type: ignore[call-overload]` で受ける。実行時は従来どおり
    `int()` をそのまま呼び、読めない値は呼び出し側の `try` と同じくここで握る（`bytes` など
    `int()` が受け付ける別の型の扱いも変えない）。
    """
    try:
        return int(value)  # type: ignore[call-overload]  # JSON の値。int() で読めない値は下で None にする
    except (TypeError, ValueError):
        return None


def _snapshot_role_map(snapshot: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    """スナップショットのロール一覧を ID で引ける表にする（壊れた項目は無視する）。"""
    roles: dict[int, dict[str, Any]] = {}
    for role in (snapshot or {}).get("roles") or []:
        if not isinstance(role, dict):
            continue
        role_id = _int_id(role.get("id"))
        if role_id is None:
            continue
        roles[role_id] = role
    return roles


def _snapshot_channel_map(snapshot: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    """スナップショットのチャンネル一覧を ID で引ける表にする（壊れた項目は無視する）。"""
    channels: dict[int, dict[str, Any]] = {}
    for channel in (snapshot or {}).get("channels") or []:
        if not isinstance(channel, dict):
            continue
        channel_id = _int_id(channel.get("id"))
        if channel_id is None:
            continue
        channels[channel_id] = channel
    return channels


# 画面に出す設定項目の日本語名（監査記録の「変更内容」に使う）。
LOGGING_LABELS = {
    "enabled": "監査ログ",
    "log_channel_id": "送信先チャンネル",
    "excluded_channel_ids": "監視から除外するチャンネル",
    "record_content": "本文の記録",
    "retention_days": "保持日数",
}
LEVELS_LABELS = {
    "enabled": "レベル機能",
    "cooldown_seconds": "クールダウン",
    "excluded_channel_ids": "XP の対象から外すチャンネル",
    "notify_channel_id": "レベルアップ通知のチャンネル",
    "notify_enabled": "レベルアップ通知",
    "xp_min": "1 メッセージあたりの XP の下限",
    "xp_max": "1 メッセージあたりの XP の上限",
}
STARBOARD_LABELS = {
    "enabled": "スターボード",
    "board_channel_id": "転載先チャンネル",
    "emoji": "数える絵文字",
    "threshold": "必要なスター数",
}
STICKY_LABELS = {
    "enabled": "固定メッセージ",
    "debounce_seconds": "再投稿までの待ち時間",
    "min_interval_seconds": "再投稿の最短間隔",
}
BACKUP_LABELS = {"auto_enabled": "定期自動保存", "interval_hours": "自動保存の間隔"}
ANNOUNCE_LABELS = {
    "name": "名前",
    "channel_id": "投稿先",
    "schedule": "予定",
    "timezone": "タイムゾーン",
    "title": "見出し",
    "content": "本文",
    "enabled": "状態",
}
TEMP_VOICE_LABELS = {
    "enabled": "自動ボイスチャンネル",
    "hub_channel_id": "ハブ VC",
    "category_id": "部屋のカテゴリ",
    "panel_channel_id": "コントロールパネルの投稿先",
    "name_template": "部屋名のテンプレート",
    "default_user_limit": "既定の人数制限",
    "max_rooms": "同時に作れる部屋の上限",
    "delete_when_empty": "空室の自動削除",
    "cleanup_on_startup": "起動時の孤児掃除",
}


def _display_value(value: Any) -> str:
    """監査記録に載せる値を短い日本語にする（秘密情報は含まれない）。"""
    if value is None:
        return "未設定"
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    if isinstance(value, (list, tuple)):
        return "、".join(str(item) for item in value) if value else "なし"
    return str(value)


def _change_lines(
    labels: dict[str, str],
    changes: Mapping[str, dict[str, Any]],
    *,
    describe: Callable[[str, Any, Any], str | None] | None = None,
) -> list[str]:
    """`{キー: {"old", "new"}}` 形式の差分を、監査ログ用の 1 行ずつにする。"""
    lines: list[str] = []
    for key, values in changes.items():
        before, after = values.get("old", values.get("before")), values.get("new", values.get("after"))
        if describe is not None and (line := describe(key, before, after)):
            lines.append(line)
            continue
        lines.append(f"{labels.get(key, key)}: {_display_value(before)} → {_display_value(after)}")
    return lines


def _snapshot_channels(guild_id: int) -> list[dict[str, Any]]:
    """Bot のスナップショットにあるチャンネル（未接続なら空）。"""
    guild = bot_bridge.find_guild(guild_id) or {}
    return [item for item in guild.get("channels") or [] if isinstance(item, dict)]


def _snapshot_channel(guild_id: int, channel_id: int) -> dict[str, Any] | None:
    for item in _snapshot_channels(guild_id):
        if _int_id(item.get("id")) == channel_id:
            return item
    return None


def _channel_label(entry: Mapping[str, Any]) -> str:
    name = str(entry.get("name") or "").strip()
    return f"#{name}" if name else f"`{entry.get('id')}`"


def _is_text_entry(entry: Mapping[str, Any]) -> bool:
    return str(entry.get("type")) in role_validation.TEXT_CHANNEL_TYPES


def channel_id_of(entry: Mapping[str, Any]) -> int | None:
    """スナップショットのチャンネル ID を安全に読む（壊れた項目は `None`）。"""
    return _int_id(entry.get("id"))


def text_channels(guild_id: int) -> list[dict[str, Any]]:
    """投稿先に選べるテキストチャンネル（ID を読めない壊れた項目は除く）。"""
    return [item for item in _snapshot_channels(guild_id) if _is_text_entry(item) and channel_id_of(item) is not None]


def private_text_channels(guild_id: int) -> list[dict[str, Any]]:
    """`@everyone` が閲覧できないテキストチャンネル（ログ送信先の候補）。"""
    return [item for item in text_channels(guild_id) if item.get("private") is True]


def voice_channels(guild_id: int) -> list[dict[str, Any]]:
    """ハブ VC の候補になるボイスチャンネル（ステージは含めない）。"""
    return [
        item
        for item in _snapshot_channels(guild_id)
        if str(item.get("type")) == "voice" and channel_id_of(item) is not None
    ]


def category_channels(guild_id: int) -> list[dict[str, Any]]:
    """部屋の作成先に選べるカテゴリ。"""
    return [
        item
        for item in _snapshot_channels(guild_id)
        if str(item.get("type")) == "category" and channel_id_of(item) is not None
    ]


def starboard_source_channels(guild_id: int) -> list[dict[str, Any]]:
    """転載元にできるチャンネル（公開・非 NSFW・見られない人がいない）。"""
    return [
        item
        for item in text_channels(guild_id)
        if item.get("private") is False and item.get("nsfw") is False and item.get("restricted") is False
    ]


def require_text_channel(
    guild_id: int, channel_id: int, *, label: str, require_bot_post: bool = True
) -> dict[str, Any]:
    """保存の直前に、そのチャンネルがこのサーバーのテキストチャンネルで、Bot が投稿できるか確かめる。

    `require_bot_post=False` は、Bot が投稿しない宛先（監視・XP の除外、転載元など）用。
    そのときは種類だけを確かめる（読取専用のチャンネルでも指定できる）。
    投稿する宛先では、権限が分からない（`bot_can_send` が無い・`True` でない）ときも拒否する。
    """
    entry = _snapshot_channel(guild_id, channel_id)
    if entry is None:
        raise ValueError(
            f"{label}は、このサーバーのテキストチャンネルから選んでください（一覧に無い ID は指定できません）。"
        )
    if not _is_text_entry(entry):
        raise ValueError(f"{label}にはテキストチャンネルを指定してください。")
    if require_bot_post and entry.get("bot_can_send") is not True:
        raise ValueError(
            f"{label}に Bot が投稿できません（「メッセージを送信」と「埋め込みリンク」の権限が必要です）。"
        )
    return entry


def require_voice_channel(guild_id: int, channel_id: int, *, label: str) -> dict[str, Any]:
    """保存の直前に、そのチャンネルがこのサーバーのボイスチャンネルか確かめる。"""
    entry = _snapshot_channel(guild_id, channel_id)
    if entry is None:
        raise ValueError(f"{label}は、このサーバーのボイスチャンネルから選んでください。")
    if str(entry.get("type")) != "voice":
        raise ValueError(f"{label}にはボイスチャンネルを指定してください。")
    return entry


def require_category_channel(guild_id: int, channel_id: int, *, label: str) -> dict[str, Any]:
    """保存の直前に、そのチャンネルがこのサーバーのカテゴリか確かめる。"""
    entry = _snapshot_channel(guild_id, channel_id)
    if entry is None:
        raise ValueError(f"{label}は、このサーバーのカテゴリから選んでください。")
    if str(entry.get("type")) != "category":
        raise ValueError(f"{label}にはカテゴリを指定してください。")
    return entry


def require_private_channel(
    guild_id: int,
    channel_id: int,
    *,
    label: str,
    leak_note: str = "非公開の情報が含まれるため、",
) -> dict[str, Any]:
    """`@everyone` が閲覧できない非公開チャンネルかを、保存の直前に確かめる。

    確認できない（スナップショットが無い・非公開か不明）ときは拒否する（fail-closed）。
    """
    entry = require_text_channel(guild_id, channel_id, label=label)
    if entry.get("private") is None:
        raise ValueError(
            f"{_channel_label(entry)} が `@everyone` から見えないかを確認できませんでした。"
            f"{label}には、`@everyone` が閲覧できない非公開チャンネルを指定してください。"
        )
    if entry.get("private") is not True:
        raise ValueError(
            f"{_channel_label(entry)} は `@everyone` が閲覧できる公開チャンネルです。"
            f"{leak_note}{label}には、`@everyone` の「チャンネルを見る」を拒否した非公開チャンネルを指定してください。"
        )
    return entry


def require_starboard_source(guild_id: int, channel_id: int) -> dict[str, Any]:
    """スターボードの転載元にしてよいチャンネルか（公開・非 NSFW・見られない人がいない）。

    `/starboard allow` と同じ条件。判定に必要な情報が欠けているときは、公開・
    NSFW・閲覧制限のいずれも「問題なし」と読み替えずに拒否する（fail-closed）。
    """
    entry = require_text_channel(guild_id, channel_id, label="転載対象", require_bot_post=False)
    label = _channel_label(entry)
    if entry.get("private") is not False:
        raise ValueError(
            f"{label} は `@everyone` が閲覧できない非公開チャンネルです（または公開かを確認できませんでした）。"
            "転載元には、`@everyone` が閲覧できる公開チャンネルを指定してください。"
        )
    if entry.get("nsfw") is not False:
        raise ValueError(
            f"{label} は NSFW チャンネルです（または NSFW かを確認できませんでした）。"
            "NSFW を解除したチャンネルを転載元にしてください。"
        )
    if entry.get("restricted") is not False:
        raise ValueError(
            f"{label} は、ロール・メンバー単位で「チャンネルを見る」を拒否している人がいます"
            "（または確認できませんでした）。その人だけが転載先で本文を読めてしまうため、転載元にできません。"
            "Discord のチャンネル設定で上書きを外してから設定してください。"
        )
    return entry


def format_bytes(value: Any) -> str:
    """バイト数を読みやすくする（バックアップのサイズ表示）。"""
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} MB"


def _duration_split(seconds: Any) -> tuple[int, str]:
    """タイムアウトの秒数を画面の「数値＋単位」に分ける（割り切れる大きい単位を優先）。"""
    try:
        total = int(seconds or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        return 10, "minutes"
    for unit, factor in (("hours", 3600), ("minutes", 60)):
        if total % factor == 0:
            return total // factor, unit
    return total, "seconds"


def _duration_value(seconds: Any) -> int:
    return _duration_split(seconds)[0]


def _duration_unit(seconds: Any) -> str:
    return _duration_split(seconds)[1]


async def _json_body(request: Request) -> dict[str, Any]:
    """JSON 本体を読む（不正な JSON は 400 として返す）。"""
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="JSON の形式が正しくありません。") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON オブジェクトを送ってください。")
    return payload


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


AUDIT_DETAIL_PREVIEW_CHARS = 300


def format_audit_detail(detail: Any, *, limit: int = AUDIT_DETAIL_PREVIEW_CHARS) -> str:
    """監査ログの「内容」を画面用の 1 行にする。

    保存値は dict なので、そのまま出すと Python の表記（`{'actor_id': '1', ...}`）の
    長い 1 行になり、設定変更の履歴では `before` の全設定まで並んで読めない。
    JSON（日本語はそのまま）にし、長い場合は末尾を切って読める長さに収める。
    """
    if detail in (None, "", {}):
        return "—"
    if isinstance(detail, str):
        text = detail
    else:
        try:
            # `default=str` は使わない。保存値は JSON なので、直列化できない値が
            # 入っていた場合は中身（`__str__`）を画面に出さず、表示しない扱いにする。
            text = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            logger.warning("監査ログの内容を JSON にできませんでした type=%s", type(detail).__name__)
            return "（表示できません）"
    # CRLF / CR / LF をまとめて空白にする（Windows 由来の値でも 1 行にする）。
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def analytics_period(value: Any, *, default: int = 30, maximum: int = 90) -> int:
    """統計の表示期間（日数）を 1〜`maximum` に丸める。

    画面の URL は誰でも書き換えられる（古いブックマーク・手入力・空の `?days=`）ため、
    解釈できない値でページ全体を 422 にしない。読めない値は既定の期間で表示する。
    """
    number = _to_int(value)
    if number is None:
        return default
    return max(1, min(number, maximum))


def _require_int(value: Any, *, field_name: str) -> int | None:
    """ID 系の入力を厳密に検証する（空は None、非数値・範囲外は `ValueError`）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, (list, dict, tuple, bool)):
        raise ValueError(f"{field_name} は数値の ID で指定してください。")
    text = str(value).strip()
    # `isdigit()` は `²`・`①` のような「数字に見えるが `int()` で読めない文字」も True に
    # なり、Python の内部メッセージ（`invalid literal for int() ...`）が画面に出ていた。
    # 十進数字（`isdecimal()`）だけを通し、変換も念のため守る。
    if not text.isdecimal():
        raise ValueError(f"{field_name} は数値の ID で指定してください。")
    try:
        number = int(text)
    except ValueError as exc:  # 十進数字なのに読めない文字（想定外）も同じ案内にする
        raise ValueError(f"{field_name} は数値の ID で指定してください。") from exc
    if not 1 <= number <= tuning.MAX_SNOWFLAKE:
        raise ValueError(f"{field_name} の ID が範囲外です。")
    return number


def _require_int_list(value: Any, *, field_name: str) -> list[int]:
    """ID の並びを厳密に検証する（文字列のカンマ区切りはフォーム専用）。"""
    if value is None:
        return []
    if isinstance(value, str):
        if not value.strip():
            return []
        items: list[Any] = [part for part in value.replace("、", ",").split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError(f"{field_name} は ID の配列で指定してください。")
    result: list[int] = []
    for item in items:
        number = _require_int(item, field_name=field_name)
        if number is not None and number not in result:
            result.append(number)
    if len(result) > 50:
        raise ValueError(f"{field_name} は 50 個までです。")
    return result


def _require_float(value: Any, *, field_name: str) -> float:
    """数値入力を検証する（空・非数値・無限は `ValueError`）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"{field_name} は数値を指定してください。")
    if isinstance(value, (list, dict, tuple, bool)):
        raise ValueError(f"{field_name} は数値を指定してください。")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} は数値を指定してください。") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field_name} は有限の数値を指定してください。")
    return number


def _form_id_list(form: Any, name: str, *, field_name: str) -> list[int]:
    """フォームの ID の並びを検証する（複数選択・カンマ区切りテキストの両方を受ける）。

    ロール一覧を取得できないときの入力欄は 1 本のテキスト（`123, 456`）になるため、
    複数選択の配列と同じように解釈する（区切りのカンマ・読点は `_require_int_list` が扱う）。
    未選択（空文字のみ）は空の一覧にする。
    """
    values = [value for value in form.getlist(name) if str(value).strip()]
    if len(values) == 1:
        # テキスト入力（カンマ区切り）はまとめて 1 つの文字列として渡す。
        return _require_int_list(values[0], field_name=field_name)
    return _require_int_list(values, field_name=field_name)


def _clean_overrides(payload: dict[str, Any]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    decay = payload.get("decay_per_minute")
    if decay not in (None, ""):
        if isinstance(decay, (list, dict, bool)):
            raise ValueError("減衰量は数値で指定してください。")
        try:
            overrides["decay_per_minute"] = float(decay)
        except (TypeError, ValueError) as exc:
            raise ValueError("減衰量は数値で指定してください。") from exc
    weights = payload.get("weights") or {}
    if not isinstance(weights, dict):
        raise ValueError("配点はオブジェクトで指定してください。")
    cleaned_weights: dict[str, float] = {}
    for key in tuning.HEAT_WEIGHTS:
        value = weights.get(key)
        if value in (None, ""):
            continue
        try:
            cleaned_weights[key] = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"配点 `{key}` は数値で指定してください。") from exc
    if cleaned_weights:
        overrides["weights"] = cleaned_weights
    thresholds = payload.get("thresholds") or {}
    if not isinstance(thresholds, dict):
        raise ValueError("しきい値はオブジェクトで指定してください。")
    cleaned_thresholds: dict[str, float | None] = {}
    for key in STAGE_LABELS:
        value = thresholds.get(key)
        if value is None and key in thresholds:
            # 明示的な `None` は「この段階のしきい値の上書きを外す」（プリセットの値に戻す）。
            # `guild_settings.merge_overrides()` の `None`（解除）と同じ意味にそろえる。
            cleaned_thresholds[key] = None
            continue
        if value in (None, ""):
            continue
        try:
            cleaned_thresholds[key] = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"しきい値 `{key}` は数値で指定してください。") from exc
    if cleaned_thresholds:
        overrides["thresholds"] = cleaned_thresholds
    return overrides


def _as_rendered(number: float) -> str:
    """画面（`web/templates/settings.html`）が `'%g' | format(...)` で出すのと同じ文字列にする。

    しきい値の入力欄は `%g`（有効数字 6 桁）で丸めた値を出すため、保存済みの上書きが
    小数以下を持つと画面の値も丸められる（例: `40.123456789` → `40.1235`）。
    画面をそのまま送り返しただけの値を「未編集」と判定するには、保存値ではなく
    画面に出ていた値で比べる必要がある。
    """
    return f"{number:g}"


def normalize_preset_thresholds(current: guild_settings.GuildSettings, payload: dict[str, Any]) -> list[str]:
    """厳しさ設定を変える送信で、未編集のしきい値をサーバー側でも新しい設定にそろえる。

    設定画面の JS（`web/static/app.js`）は厳しさ設定を変えたとき、利用者が手を入れて
    いないしきい値を新しいプリセットの値に書き換える。しかし JS が配信されない・無効・
    実行前の送信や、画面を通さないリクエストでは、画面に出ていた旧プリセットの値が
    そのまま `threshold_*` として届く。それを上書きとして保存すると、**全段階が旧設定の
    値で固定されて選んだ厳しさ設定が効かなくなる**。

    そこでプリセットが変わる送信では、しきい値が次のどちらかに一致する段階を「未編集」と
    みなし、`None`（上書きの解除）に置き換えて新しいプリセットの値を効かせる。比較は
    画面と同じ `%g` で丸めた値で行う（画面に出ていた値をそのまま送り返しただけの値を
    未編集と判定するため。`_as_rendered()`）。

    - 旧プリセットで実際に使われていた値（`thresholds_for(current.preset, current.overrides)`
      ＝画面に出ていた値。既存の上書きを含む）
    - 新しいプリセットの既定値（JS が書き換えたはずの値）

    どちらの場合も「利用者がその段階を編集していない」と読める値なので、上書きを外して
    新しいプリセットの値を適用する（＝その段階の判定値は新しいプリセットの値に変わる。
    画面の「手を入れていないしきい値はその設定の値に切り替わります」と同じ振る舞い）。
    別の値に入力し直した段階だけは上書きとして残す（段階順の検証は呼び出し側の保存で行う）。

    `payload["thresholds"]` は**その場で書き換える**（該当段階を `None` にする。呼び出し側は
    そのまま `apply_guild_settings()` に渡し、`_clean_overrides()` → `merge_overrides()` が
    上書きの解除として扱う）。戻り値は未編集として外した段階の一覧（画面の保存・API の
    保存の両方から呼ぶ）。
    """
    preset = payload.get("preset")
    thresholds = payload.get("thresholds")
    if preset is None or not isinstance(thresholds, dict) or not thresholds:
        return []
    preset = str(preset)
    if preset == current.preset:
        return []
    if preset not in tuning.PRESET_MULTIPLIERS:
        # 知らないプリセットは保存時に拒否する（ここで基準値を作らない）。
        return []
    old_effective = heat.thresholds_for(current.preset, current.overrides)
    new_default = heat.thresholds_for(preset, None)
    dropped: list[str] = []
    for stage in list(thresholds):
        try:
            stage_key = heat.Stage(str(stage))
        except ValueError:
            continue
        if stage_key not in old_effective:
            # `Stage` には `none`（段階なし）もあるが、しきい値を持つ段階ではない。
            # 実効しきい値に無い段階は触らず（保存側の `_clean_overrides()` が無視する）。
            continue
        raw = thresholds[stage]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            # 数値でない値は保存時の検証で拒否する（ここでは触らない）。
            continue
        if not math.isfinite(value):
            continue
        rendered = _as_rendered(value)
        unchanged = rendered == _as_rendered(old_effective[stage_key]) or rendered == _as_rendered(
            new_default[stage_key]
        )
        if not unchanged:
            continue
        thresholds[stage] = None
        dropped.append(str(stage_key))
    if dropped:
        logger.info(
            "厳しさ設定を %s → %s に変えたため、未編集のしきい値をプリセットの値に切り替えます: %s",
            current.preset,
            preset,
            ", ".join(dropped),
        )
    return dropped


async def apply_guild_settings(
    db: Database,
    guild_id: int,
    payload: dict[str, Any],
    *,
    audit: dict[str, Any] | None = None,
    dry_run_disable_authorized: bool = False,
    ai_fields_authorized: set[str] | None = None,
) -> guild_settings.GuildSettings:
    """設定画面・API の入力から `guild_settings.update_settings` を呼ぶ（検証込み）。

    数値の上書きは部分更新として既存値に重ね、監査行は同じトランザクションで記録する。
    `dry_run_disable_authorized` は実行者が管理者と確認済みかを伝える（保存トランザクション内で再確認）。
    """
    fields: dict[str, Any] = {}
    if "preset" in payload:
        preset = str(payload.get("preset") or "standard")
        if preset not in tuning.PRESET_MULTIPLIERS:
            raise ValueError("厳しさ設定は relaxed / standard / strict のいずれかを指定してください。")
        fields["preset"] = preset
    if "dry_run" in payload:
        # 認可判定と同じ正規化を使う（`"TRUE"` を認可側だけ ON と読ませない）。
        fields["dry_run"] = role_validation.flag_enabled(payload.get("dry_run"))
    if "log_channel_id" in payload:
        fields["log_channel_id"] = _require_int(payload.get("log_channel_id"), field_name="ログチャンネル")
    if "ephemeral_public_commands" in payload:
        fields["ephemeral_public_commands"] = role_validation.flag_enabled(payload.get("ephemeral_public_commands"))
    if "quarantine_role_id" in payload:
        fields["quarantine_role_id"] = _require_int(payload.get("quarantine_role_id"), field_name="隔離ロール")
    # --- Jev AI モデレーション -------------------------------------------------
    if "ai_moderation_enabled" in payload:
        fields["ai_moderation_enabled"] = role_validation.flag_enabled(payload.get("ai_moderation_enabled"))
    if "ai_dry_run" in payload:
        fields["ai_dry_run"] = role_validation.flag_enabled(payload.get("ai_dry_run"))
    if "ai_excluded_channel_ids" in payload:
        fields["ai_excluded_channel_ids"] = _require_int_list(
            payload.get("ai_excluded_channel_ids"), field_name="AI 除外チャンネル"
        )
    if "ai_gray_threshold" in payload:
        fields["ai_gray_threshold"] = _require_int(
            payload.get("ai_gray_threshold"), field_name="AI 注意レベルのしきい値"
        )
    if "ai_out_threshold" in payload:
        fields["ai_out_threshold"] = _require_int(payload.get("ai_out_threshold"), field_name="AI 違反レベルのしきい値")
    if "ai_gray_heat" in payload:
        fields["ai_gray_heat"] = _require_float(payload.get("ai_gray_heat"), field_name="AI 注意レベルの加点")
    if "ai_out_heat" in payload:
        fields["ai_out_heat"] = _require_float(payload.get("ai_out_heat"), field_name="AI 違反レベルの加点")
    if "ai_out_action" in payload:
        action = str(payload.get("ai_out_action") or "").strip()
        if action not in ai_moderation.OUT_ACTIONS:
            raise ValueError("AI 違反レベルの処置は delete / warn / timeout のいずれかを指定してください。")
        fields["ai_out_action"] = action
    if "ai_min_confidence" in payload:
        fields["ai_min_confidence"] = _require_float(payload.get("ai_min_confidence"), field_name="AI の自信度しきい値")
    if "admin_role_ids" in payload:
        fields["admin_role_ids"] = _require_int_list(
            payload.get("admin_role_ids"), field_name="管理者・モデレーターロール"
        )
    if "exempt_role_ids" in payload:
        fields["exempt_role_ids"] = _require_int_list(payload.get("exempt_role_ids"), field_name="除外ロール")
    if any(key in payload for key in ("decay_per_minute", "weights", "thresholds")):
        fields["overrides"] = _clean_overrides(payload)
    if not fields:
        raise ValueError("変更する項目を指定してください。")
    current = await guild_settings.get_settings(db, guild_id)
    role_validation.validate_role_and_channel_fields(bot_bridge.find_guild(guild_id), fields, current=current)
    return await guild_settings.update_settings(
        db,
        guild_id,
        merge_overrides_flag=True,
        audit=audit,
        dry_run_disable_authorized=dry_run_disable_authorized,
        ai_fields_authorized=ai_fields_authorized,
        # 検証した基準のログチャンネルを渡す（書き込みトランザクション内で最新値と照合し、
        # 検証後に別の保存が直していれば上書きしない）。
        log_channel_checked_against=current.log_channel_id,
        **fields,
    )


def create_app(
    *,
    settings: WebSettings | None = None,
    oauth_client: OAuthClient | None = None,
    ready_event: asyncio.Event | None = None,
) -> FastAPI:
    """ダッシュボードの FastAPI アプリを組み立てる（DB 接続は lifespan で行う）。

    `ready_event` を渡すと、Bot 側の DB 準備（マイグレーション完了）を待ってから
    接続する。Bot と Web が同時に起動してマイグレーションが競合するのを防ぐ。
    """
    web_settings = settings or load_web_settings()
    oauth = oauth_client or DiscordOAuthClient(
        client_id=web_settings.client_id,
        client_secret=web_settings.client_secret,
        redirect_uri=web_settings.redirect_uri,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if ready_event is not None and not ready_event.is_set():
            logger.info("Bot の DB 準備（マイグレーション）を待っています…")
            await ready_event.wait()
        db = Database(web_settings.db_path)
        await db.connect()
        app.state.db = db

        async def cleanup_loop() -> None:
            """期限切れセッションを定期的に削除する（起動時・ログイン時だけでは溜まる）。"""
            while True:
                await asyncio.sleep(3600)
                try:
                    removed = await sessions.cleanup(db)
                    if removed:
                        logger.info("期限切れのダッシュボードセッションを %d 件削除しました", removed)
                except Exception:  # noqa: BLE001 - 掃除の失敗で Web を止めない
                    logger.exception("期限切れセッションの掃除に失敗しました")

        cleanup_task = asyncio.create_task(cleanup_loop(), name="session-cleanup")
        try:
            # `SESSION_SECRET` 未設定でも再起動でセッションが全部壊れないよう、
            # 一度だけ生成した鍵を DB に保存して使う。
            app.state.session_secret = await sessions.resolve_secret(db, web_settings.session_secret)
            removed = await sessions.cleanup(db)
            if removed:
                logger.info("期限切れのダッシュボードセッションを %d 件削除しました", removed)
            yield
        finally:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup_task
            await db.close()

    app = FastAPI(title="Moriq ダッシュボード", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.add_middleware(BodyLimitMiddleware)
    app.state.web_settings = web_settings
    # 明示設定があれば起動前から使える。未設定なら lifespan で DB から解決する。
    app.state.session_secret = web_settings.session_secret or ""
    app.state.oauth = oauth
    app.state.db = None

    static_dir = BASE_DIR / "static"
    version = asset_version(static_dir)
    app.state.asset_version = version
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

    # ------------------------------------------------------------------ helpers
    async def current_session(request: Request) -> Session | None:
        """署名付き Cookie の `session_id` から DB のセッションを読む。

        Discord のアクセストークンが無い（OAuth 前の壊れた行・復号失敗）セッションは
        無効として扱う。復号できないときに保存済みギルド一覧で認可すると、
        権限を剥奪された人・鍵を失った運用でも 12 時間操作できてしまう（fail-open）。
        """
        database = request.app.state.db
        if database is None:
            return None
        session_id = load_session_id(request.cookies.get(COOKIE_NAME), app.state.session_secret)
        if not session_id:
            return None
        stored = await sessions.get(database, session_id, token_key=app.state.session_secret)
        if stored is None:
            return None
        if not stored.dev and not stored.access_token:
            # 開発ログイン（dev）以外は Discord の権限確認ができないため、再ログインを求める。
            logger.warning("アクセストークンが無いセッションを無効化しました user=%s", stored.user_id)
            try:
                await sessions.delete(database, session_id)
            except Exception:  # noqa: BLE001 - 削除できなくても認可はしない
                logger.exception("無効なセッションを削除できませんでした")
            return None
        return Session(
            user_id=stored.user_id,
            name=stored.name,
            avatar=stored.avatar,
            guilds=stored.guilds,
            dev=stored.dev,
            access_token=stored.access_token,
            issued_at=stored.created_at,
            csrf=stored.csrf,
            session_id=stored.session_id,
        )

    async def store_session(request: Request, session: Session, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
        """セッションを DB に保存し、Cookie に入れる短い `session_id` を返す。

        アクセストークンの暗号化にはセッション秘密が必要。`lifespan` が走っていない
        （`resolve_secret` 未実行で `app.state.session_secret` が空）ままここへ来ると
        平文保存か 500 の繰り返しになるため、明示的に失敗させて再試行を促す。
        """
        database = db(request)
        if not app.state.session_secret:
            logger.error("セッション秘密が未解決のため、セッションを保存できません（lifespan 未実行）")
            raise HTTPException(
                status_code=503, detail="サーバーの準備ができていません。少し待って再試行してください。"
            )
        session_id = new_session_id()
        await sessions.create(
            database,
            session_id,
            user_id=session.user_id,
            name=session.name,
            avatar=session.avatar,
            guilds=session.guilds,
            access_token=session.access_token,
            csrf=session.csrf,
            dev=session.dev,
            ttl_seconds=ttl_seconds,
            token_key=app.state.session_secret,
        )
        session.issued_at = int(time.time())
        return session_id

    def cookie_secure(request: Request) -> bool:
        """Cookie に `Secure` を付けるか。

        リバースプロキシ（Cloudflare Tunnel など）配下では `request.url.scheme` が
        `http` になることがあるため、公開 URL（`WEB_PUBLIC_URL` / `DISCORD_REDIRECT_URI`）が
        https ならそれに従う。これで「ブラウザから見たスキーム」と Cookie 属性が食い違わない。
        """
        return web_settings.public_is_https() or request.url.scheme == "https"

    def state_cookie_kwargs(request: Request) -> dict[str, Any]:
        """OAuth2 の `state` Cookie 属性。

        Discord から戻るリクエストは「別サイトからのトップレベル遷移」なので、
        `SameSite=Lax` でも Cookie は送られる。ただ環境によっては送られない場合があるため、
        https では `SameSite=None; Secure`（クロスサイトでも送る）にして確実にする。
        """
        secure = cookie_secure(request)
        return {
            "max_age": STATE_TTL_SECONDS,
            "httponly": True,
            "samesite": "none" if secure else "lax",
            "secure": secure,
            "path": "/",
        }

    def session_cookie_kwargs(request: Request, *, max_age: int = SESSION_TTL_SECONDS) -> dict[str, Any]:
        return {
            "max_age": max_age,
            "httponly": True,
            "samesite": "lax",
            "secure": cookie_secure(request),
            "path": "/",
        }

    def auth_log_context(request: Request) -> str:
        """ログイン失敗の原因を追える情報（秘密情報は含めない）。"""
        return (
            f"host={request.headers.get('host', '-')} scheme={request.url.scheme}"
            f" x-forwarded-proto={request.headers.get('x-forwarded-proto', '-')}"
            f" state_cookie={'yes' if request.cookies.get(STATE_COOKIE_NAME) else 'no'}"
        )

    async def page_session(request: Request) -> Session:
        session = await current_session(request)
        if session is None:
            raise HTTPException(status_code=302, headers={"Location": "/login"})
        return session

    async def api_session(request: Request) -> Session:
        session = await current_session(request)
        if session is None:
            raise HTTPException(status_code=401, detail="ログインが必要です。")
        return session

    permission_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    # 読み取り（画面表示）は最大 60 秒古い一覧を使えるが、状態を変える操作（POST/PUT/PATCH/DELETE）は
    # `fresh=True` で毎回 Discord へ問い合わせる（権限を剥奪された直後に設定を変えられないようにする）。
    permission_cache_ttl_seconds = 60

    def permission_cache_key(session: Session) -> str:
        """同じ人の別セッション（別ブラウザ・別端末）で権限結果を共有しない。"""
        return session.session_id or f"user:{session.user_id}"

    async def current_guilds(session: Session, *, fresh: bool = False) -> list[dict[str, Any]]:
        """現在の Discord 権限で操作可能なギルドを返す（Cookie は本人の識別だけに使う）。

        `fresh=True` はキャッシュを使わず、Discord へ問い合わせ直す。権限を剥奪された
        直後に、キャッシュ済みの古い権限で状態を変える操作を許さないために使う。
        """
        if session.dev:
            # 開発ログインでは Discord へ問い合わせない（Bot のギルド一覧を使う）。
            return session.guilds
        if not session.access_token:
            # 復号できなかった・OAuth 前のセッションでは保存済み一覧で認可しない。
            raise HTTPException(
                status_code=403, detail="ログイン情報の有効期限が切れました。もう一度ログインしてください。"
            )
        key = permission_cache_key(session)
        cached = None if fresh else permission_cache.get(key)
        now = time.monotonic()
        if cached is not None and now - cached[0] < permission_cache_ttl_seconds:
            return cached[1]
        try:
            guilds = await oauth.fetch_guilds(session.access_token)
        except Exception:
            # 問い合わせに失敗したら、古い権限のキャッシュは捨てる（次の操作で再確認する）。
            permission_cache.pop(key, None)
            logger.exception("Discord の権限確認に失敗しました")
            raise HTTPException(
                status_code=403, detail="Discord の権限を確認できませんでした。時間をおいて再ログインしてください。"
            ) from None
        manageable = trimmed_guilds(manageable_guilds(guilds), limit=200, max_bytes=64_000)
        if len(permission_cache) >= 512:
            # 長く動かしてもユーザーごとのギルド一覧でメモリが増え続けないようにする。
            permission_cache.clear()
        permission_cache[key] = (now, manageable)
        # ログイン後に参加サーバーが増減したら、セッションの一覧も更新する
        # （再ログインしなくても新しいサーバーがダッシュボードに出る）。
        if manageable != session.guilds:
            session.guilds = manageable
            database = app.state.db
            if session.session_id and database is not None:
                try:
                    await sessions.update_guilds(database, session.session_id, manageable)
                except Exception:  # noqa: BLE001 - 表示を止めない
                    logger.exception("セッションのギルド一覧を更新できませんでした")
        return manageable

    async def guild_access(session: Session, guild_id: int, *, fresh: bool = False) -> dict[str, Any]:
        # 現在の Discord 権限で判定する（ログイン後に権限を失ったサーバーは拒否する）。
        live = await current_guilds(session, fresh=fresh)
        guild = next((item for item in live if str(item.get("id")) == str(guild_id)), None)
        if guild is None:
            # 権限を失った（剥奪された）ので、古い一覧を残さない。
            permission_cache.pop(permission_cache_key(session), None)
            raise HTTPException(status_code=403, detail="このサーバーを操作する権限がありません。")
        snapshot = bot_bridge.find_guild(guild_id)
        merged = dict(guild)
        if snapshot:
            merged["bot_present"] = True
            merged["member_count"] = snapshot.get("member_count")
            merged["name"] = snapshot.get("name") or merged.get("name")
        else:
            merged["bot_present"] = False
        return merged

    async def write_guild_access(session: Session, guild_id: int) -> dict[str, Any]:
        """状態を変える操作の前の認可（キャッシュを使わず、毎回 Discord に問い合わせる）。

        権限剥奪の反映が最大 60 秒遅れると、その間に設定を変えられてしまうため。
        """
        return await guild_access(session, guild_id, fresh=True)

    def check_csrf(request: Request, session: Session, payload: dict[str, Any] | None = None) -> None:
        token = request.headers.get("x-csrf-token") or (payload or {}).get("csrf")
        if not token or not hmac.compare_digest(str(token).encode("utf-8"), str(session.csrf).encode("utf-8")):
            raise HTTPException(
                status_code=403, detail="CSRF トークンが正しくありません。画面を再読み込みしてください。"
            )

    def db(request: Request) -> Database:
        database = request.app.state.db
        assert database is not None
        return database

    # ------------------------------------------------------------- レート制限・ヘッダー
    rate_buckets: dict[tuple[str, str], list[float]] = defaultdict(list)

    auth_paths = frozenset({"/auth/login", "/auth/callback", "/auth/dev", "/auth/logout"})

    def rate_limited(bucket: str, key: str, *, limit: int, window: int) -> bool:
        """短時間の試行を制限する（成功・失敗を問わず記録する）。

        期限切れのバケットは削除し、総数にも上限を置く（任意のパス名で保持量を
        増やされないようにする）。
        """
        now = time.monotonic()
        if len(rate_buckets) > 1024:
            for old_key in [k for k, v in rate_buckets.items() if not v or now - v[-1] >= window]:
                rate_buckets.pop(old_key, None)
        entries = rate_buckets[(bucket, key)]
        entries[:] = [stamp for stamp in entries if now - stamp < window]
        entries.append(now)
        return len(entries) > limit

    def client_ip(request: Request) -> str:
        # X-Forwarded-For は送信者が自由に付けられるため使わない。
        # リバースプロキシ配下では uvicorn の proxy_headers が client.host を変換する。
        return request.client.host if request.client else "unknown"

    @app.middleware("http")
    async def harden(request: Request, call_next):
        ip = client_ip(request)
        if rate_limited("global", ip, limit=600, window=60):
            return JSONResponse({"detail": "リクエストが多すぎます。時間をおいてください。"}, status_code=429)
        if request.url.path in auth_paths and rate_limited(f"auth:{request.url.path}", ip, limit=20, window=60):
            logger.warning("認証エンドポイントへの試行が多すぎます path=%s ip=%s", request.url.path, ip)
            return JSONResponse({"detail": "試行回数が多すぎます。1 分ほど待ってください。"}, status_code=429)
        # 本体サイズの上限（Content-Length があれば先に見る）。
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > MAX_BODY_BYTES:
            return JSONResponse({"detail": "リクエストが大きすぎます。"}, status_code=413)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' https://cdn.discordapp.com data:; "
            "style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        if request.url.path.startswith(("/login", "/auth")):
            # 認証画面・コールバックはキャッシュさせない（戻るボタンでの再送・情報残りを防ぐ）。
            response.headers.setdefault("Cache-Control", "no-store")
        if cookie_secure(request):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    def render(
        request: Request,
        template: str,
        *,
        session: Session,
        guild: dict[str, Any] | None = None,
        **context: Any,
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name=template,
            context={
                "session": session,
                "guild": guild,
                "guilds": session.guilds,
                "csrf": session.csrf,
                "presets": PRESETS,
                "stage_labels": STAGE_LABELS,
                # 厳しさ設定の倍率と標準のしきい値（設定画面のしきい値自動計算と、
                # サーバー側の正規化が同じ定義を使う。数値を JS 側にも二重に持たない）。
                "preset_multipliers": tuning.PRESET_MULTIPLIERS,
                "standard_thresholds": tuning.STANDARD_THRESHOLDS,
                "bot_status": bot_bridge.get_snapshot(),
                "uptime": bot_bridge.uptime_seconds(),
                "invite_url": build_invite_url(web_settings.client_id),
                "asset_version": version,
                "guild_icon_url": guild_icon_url,
                "avatar_url": avatar_url(session.user_id, session.avatar),
                **context,
            },
        )

    # -------------------------------------------------------------------- auth
    def redirect_login_error(request: Request, code: str) -> RedirectResponse:
        """ログイン失敗の戻り先。`state` Cookie は成否にかかわらず消す（再利用させない）。"""
        response = RedirectResponse(f"/login?error={code}", status_code=302)
        response.delete_cookie(STATE_COOKIE_NAME, path="/", secure=cookie_secure(request))
        return response

    # ログイン済みなら 302 の `RedirectResponse` も返す。FastAPI は `Response` の派生を戻り値の型に
    # すると応答モデルを作らないため、`HTMLResponse | RedirectResponse` ではなく `Response` にする。
    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, error: str | None = None) -> Response:
        session = await current_session(request)
        if session is not None:
            return RedirectResponse("/", status_code=302)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "oauth_configured": web_settings.oauth_configured,
                "dev_enabled": web_settings.dev_enabled,
                "error": error,
                "asset_version": version,
                "guild_icon_url": guild_icon_url,
            },
        )

    @app.get("/auth/login")
    async def auth_login(request: Request) -> RedirectResponse:
        if not web_settings.oauth_configured:
            return RedirectResponse("/login?error=not_configured", status_code=302)
        state = new_state()
        response = RedirectResponse(oauth.authorize_url(state), status_code=302)
        response.set_cookie(STATE_COOKIE_NAME, state, **state_cookie_kwargs(request))
        logger.info("Discord の認可画面へリダイレクトします（%s）", auth_log_context(request))
        return response

    @app.get("/auth/callback")
    async def auth_callback(request: Request, code: str | None = None, state: str | None = None) -> RedirectResponse:
        """Discord から戻る入口。失敗した理由が分かるよう、段階ごとに別のエラーコードで返す。"""
        context = auth_log_context(request)
        if not app.state.session_secret:
            # `lifespan` 未実行などで鍵が未解決のうちに code を使い捨てると、
            # 既存セッションの削除だけが確定して再ログインもできなくなる。
            # code の交換・セッションの削除より先に、何も変えずに戻す。
            logger.error("セッション秘密が未解決のため、ログインを受け付けません（lifespan 未実行）")
            return redirect_login_error(request, "session_secret")
        if not code:
            logger.warning("OAuth2 コールバックに code がありません（%s）", context)
            return redirect_login_error(request, "missing_code")
        cookie_state = request.cookies.get(STATE_COOKIE_NAME)
        if not cookie_state:
            # Cookie が届いていない（ブラウザが保存していない / SameSite で送られていない）。
            logger.warning("OAuth2 の state Cookie が届きませんでした（%s）", context)
            return redirect_login_error(request, "state_missing")
        if not state_is_valid(cookie_state, state):
            logger.warning("OAuth2 の state が一致しません（%s）", context)
            return redirect_login_error(request, "state_mismatch")
        try:
            token = await oauth.exchange_code(code)
        except Exception:
            # 主な原因: DISCORD_REDIRECT_URI が Developer Portal の登録値と一致しない / Secret 違い / 期限切れ code。
            logger.exception("Discord のトークン交換に失敗しました（%s）", context)
            return redirect_login_error(request, "token_exchange")
        try:
            user = await oauth.fetch_user(token)
            guilds = await oauth.fetch_guilds(token)
        except Exception:
            logger.exception("Discord のユーザー情報・ギルド一覧を取得できませんでした（%s）", context)
            return redirect_login_error(request, "discord_profile")
        session = Session(
            user_id=str(user.get("id", "")),
            name=str(user.get("global_name") or user.get("username") or "Discord ユーザー"),
            avatar=str(user["avatar"]) if user.get("avatar") else None,
            # セッションは DB に保存するので、Cookie の 4KB を気にせず管理サーバーを全部持てる。
            guilds=trimmed_guilds(manageable_guilds(guilds), limit=200, max_bytes=64_000),
            access_token=token,
        )
        await sessions.cleanup(db(request))
        # 再ログイン時に同じ人の古いセッションを失効させる（盗まれた旧 Cookie を 12 時間使わせない）。
        await sessions.delete_user_sessions(db(request), session.user_id)
        session_id = await store_session(request, session)
        cookie_value = sign_session_id(session_id, app.state.session_secret)
        response = RedirectResponse("/", status_code=302)
        response.delete_cookie(STATE_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.set_cookie(COOKIE_NAME, cookie_value, **session_cookie_kwargs(request))
        logger.info(
            "ログインしました: user=%s guilds=%d cookie_bytes=%d secure=%s（%s）",
            session.user_id,
            len(session.guilds),
            len(cookie_value),
            session_cookie_kwargs(request)["secure"],
            context,
        )
        with suppress(Exception):
            await dashboard.record(
                db(request),
                guild_id=None,
                actor=session.name,
                action="auth.login",
                detail={"guilds": len(session.guilds), "ip": client_ip(request)},
                actor_id=session.user_id,
                dev=session.dev,
            )
        return response

    @app.post("/auth/dev")
    async def auth_dev(request: Request) -> RedirectResponse:
        if not web_settings.dev_enabled:
            # 弱い/未設定のトークンは「無効」として扱う（理由は起動ログに残す）。
            if web_settings.dev_token:
                logger.warning(
                    "DASHBOARD_DEV_TOKEN を無効化しました（16 文字未満、または非ループバック公開時に "
                    "DASHBOARD_DEV_TOKEN_ALLOW_REMOTE 未設定）。"
                )
            raise HTTPException(status_code=403, detail="開発用ログインは無効です。")
        if not app.state.session_secret:
            # 既存セッションを削除した後に保存で失敗するより先に、何も変えずに戻す。
            logger.error("セッション秘密が未解決のため、開発用ログインを受け付けません（lifespan 未実行）")
            return redirect_login_error(request, "session_secret")
        ip = client_ip(request)
        if rate_limited("dev-login", ip, limit=5, window=60):
            logger.warning("開発用ログインの試行が多すぎます ip=%s", ip)
            raise HTTPException(status_code=429, detail="試行回数が多すぎます。1 分ほど待ってください。")
        form = await request.form()
        token = str(form.get("token", ""))
        if not hmac.compare_digest(token.encode("utf-8"), web_settings.dev_token.encode("utf-8")):
            logger.warning("開発用ログインに失敗しました ip=%s", ip)
            return RedirectResponse("/login?error=dev_token", status_code=302)
        known = {int(guild_id) for guild_id in bot_bridge.guild_ids()}
        guilds = [
            {"id": str(guild["id"]), "name": str(guild.get("name", "")), "icon": None}
            for guild in (bot_bridge.get_snapshot().get("guilds") or [])
            if int(guild.get("id", 0)) in known
        ]
        session = Session(
            user_id="dev",
            name="開発モード",
            guilds=trimmed_guilds(guilds) or [{"id": "0", "name": "開発用サーバー", "icon": None}],
            dev=True,
        )
        await sessions.delete_user_sessions(db(request), session.user_id)
        session_id = await store_session(request, session)
        audit_db = db(request)
        for guild in session.guilds:
            guild_id = _to_int(guild.get("id"))
            if guild_id:
                await dashboard.record(
                    audit_db,
                    guild_id=guild_id,
                    actor="開発モード",
                    action="auth.dev_login",
                    detail={"ip": ip},
                    actor_id="dev",
                    dev=True,
                )
        response = RedirectResponse("/", status_code=302)
        response.set_cookie(
            COOKIE_NAME,
            sign_session_id(session_id, app.state.session_secret),
            **session_cookie_kwargs(request),
        )
        return response

    @app.get("/auth/logout", response_class=HTMLResponse)
    async def auth_logout_confirm(request: Request) -> HTMLResponse:
        """GET ではログアウトしない（リンク経由のログアウト CSRF を防ぐ）。

        POST フォーム（CSRF トークン付き）を出すだけにする。
        """
        session = await current_session(request)
        csrf = session.csrf if session is not None else ""
        return templates.TemplateResponse(
            request=request,
            name="logout.html",
            context={"csrf": csrf, "asset_version": version},
        )

    @app.post("/auth/logout")
    async def auth_logout(request: Request) -> RedirectResponse:
        """Cookie を消すだけでなく、DB のセッションも削除する（POST + CSRF）。"""
        session = await current_session(request)
        form = await request.form()
        if session is not None:
            check_csrf(request, session, dict(form))
            await dashboard.record(
                db(request),
                guild_id=None,
                actor=session.name,
                action="auth.logout",
                detail={},
                actor_id=session.user_id,
                dev=session.dev,
            )
        session_id = load_session_id(request.cookies.get(COOKIE_NAME), app.state.session_secret)
        if session_id and request.app.state.db is not None:
            await sessions.delete(request.app.state.db, session_id)
        response = RedirectResponse("/login", status_code=302)
        response.delete_cookie(COOKIE_NAME, path="/", secure=cookie_secure(request))
        return response

    # -------------------------------------------------------------------- pages
    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request, session: Session = Depends(page_session)) -> HTMLResponse:
        database = db(request)
        cards: list[dict[str, Any]] = []
        # 概要も fail-closed にする。Discord の権限を再確認できないときは、
        # 保存済み一覧から集計を出さない（権限剥奪後・失効後も見えてしまうため）。
        permission_error = False
        try:
            guilds = await current_guilds(session)
        except HTTPException as error:
            guilds = []
            permission_error = True
            logger.warning(
                "権限を確認できないため、概要の集計を表示しません user=%s detail=%s", session.user_id, error.detail
            )
        for guild in guilds:
            guild_id = _to_int(guild.get("id"))
            if guild_id is None:
                continue
            # 概要は要約だけを出すので、統計画面の全項目は集計しない（サーバーごとに重い）。
            counts = await analytics.overview_counts(database, guild_id, days=7)
            snapshot = bot_bridge.find_guild(guild_id) or {}
            name = snapshot.get("name") or guild.get("name") or "名称不明のサーバー"
            cards.append(
                {
                    "id": guild_id,
                    "name": name,
                    "icon_url": guild_icon_url(guild_id, guild.get("icon")),
                    "initial": str(name)[:1],
                    "bot_present": bool(snapshot),
                    "detections": counts["detections"],
                    "punishments": counts["punishments"],
                    "tickets_open": counts["tickets_open"],
                    "members": snapshot.get("member_count"),
                    "invite_url": None if snapshot else build_invite_url(web_settings.client_id, guild_id),
                }
            )
        present = sum(1 for card in cards if card["bot_present"])
        return render(
            request,
            "overview.html",
            session=session,
            active="overview",
            cards=cards,
            guild_total=len(cards),
            present_total=present,
            absent_total=len(cards) - present,
            permission_error=permission_error,
        )

    def settings_snapshot(settings: guild_settings.GuildSettings) -> dict[str, Any]:
        """監査ログに残す設定値（秘密情報は含まない）。"""
        return {
            "preset": settings.preset,
            "dry_run": settings.dry_run,
            "log_channel_id": settings.log_channel_id,
            "admin_role_ids": settings.admin_role_ids,
            "exempt_role_ids": settings.exempt_role_ids,
            "quarantine_role_id": settings.quarantine_role_id,
            "overrides": settings.overrides,
            "ephemeral_public_commands": settings.ephemeral_public_commands,
            "ai_moderation_enabled": settings.ai_moderation_enabled,
            "ai_dry_run": settings.ai_dry_run,
            "ai_excluded_channel_ids": settings.ai_excluded_channel_ids,
            "ai_gray_threshold": settings.ai_gray_threshold,
            "ai_out_threshold": settings.ai_out_threshold,
            "ai_gray_heat": settings.ai_gray_heat,
            "ai_out_heat": settings.ai_out_heat,
            "ai_out_action": settings.ai_out_action,
            "ai_min_confidence": settings.ai_min_confidence,
        }

    AI_FORM_KEYS = (
        "ai_moderation_enabled",
        "ai_dry_run",
        "ai_excluded_channel_ids",
        "ai_gray_threshold",
        "ai_out_threshold",
        "ai_gray_heat",
        "ai_out_heat",
        "ai_out_action",
        "ai_min_confidence",
    )

    def ai_settings_changed(current: guild_settings.GuildSettings, payload: dict[str, Any]) -> bool:
        """AI 設定（外部送信・自動処置）が実際に変わるか（変わらない送信で権限を要求しない）。"""
        for key in AI_FORM_KEYS:
            if key not in payload:
                continue
            incoming = payload.get(key)
            if key in {"ai_moderation_enabled", "ai_dry_run"}:
                if role_validation.flag_enabled(incoming) != getattr(current, key):
                    return True
                continue
            if key == "ai_excluded_channel_ids":
                if _require_int_list(incoming, field_name="AI 除外チャンネル") != list(current.ai_excluded_channel_ids):
                    return True
                continue
            if key == "ai_out_action":
                # 空文字は「変更」として扱う（不正値は保存時に 400。認可判定を飛ばさない）。
                if str(incoming).strip() != current.ai_out_action:
                    return True
                continue
            if str(incoming).strip() == "":
                continue
            if key in {"ai_gray_threshold", "ai_out_threshold"}:
                if _require_int(incoming, field_name="AI しきい値") != getattr(current, key):
                    return True
                continue
            if _require_float(incoming, field_name="AI の数値") != getattr(current, key):
                return True
        return False

    def ai_changes_from_base(form: Any, payload: dict[str, Any]) -> set[str]:
        """フォームに埋めた表示時の値（`ai_base_*`）と比べ、利用者が実際に変えた AI 項目を返す。

        表示後に別の管理者が `/ai` で変えた値を、未編集のフォーム送信で戻さないため。
        """
        changed: set[str] = set()
        for key in AI_FORM_KEYS:
            base = form.get(f"ai_base_{key}")
            if base is None:
                changed.add(key)
                continue
            incoming = payload.get(key)
            if key in {"ai_moderation_enabled", "ai_dry_run"}:
                if role_validation.flag_enabled(incoming) != role_validation.flag_enabled(base):
                    changed.add(key)
            elif key == "ai_excluded_channel_ids":
                if sorted(_require_int_list(incoming, field_name="AI 除外チャンネル")) != sorted(
                    _require_int_list(base, field_name="AI 除外チャンネル")
                ):
                    changed.add(key)
            elif key in {"ai_gray_threshold", "ai_out_threshold", "ai_out_action"}:
                if str(incoming).strip() != str(base).strip():
                    changed.add(key)
            else:
                try:
                    # フォームの値は `Any | None`。数値にできない値は下の `except` で「変更あり」にする。
                    if float(incoming) != float(base):  # type: ignore[arg-type]
                        changed.add(key)
                except (TypeError, ValueError, OverflowError):
                    changed.add(key)
        return changed

    def role_settings_changed(current: guild_settings.GuildSettings, payload: dict[str, Any]) -> bool:
        """ロール系の値が実際に変わるか（変わらないフォーム送信で権限を要求しない）。"""
        for key in ("admin_role_ids", "exempt_role_ids"):
            # 複数選択は画面の並び順で送られるため、順序だけの違いは変更とみなさない。
            if key in payload and not role_validation.ids_equal(
                _require_int_list(payload.get(key), field_name="ロール"), getattr(current, key)
            ):
                return True
        return bool(
            "quarantine_role_id" in payload
            and _require_int(payload.get("quarantine_role_id"), field_name="隔離ロール") != current.quarantine_role_id
        )

    def quarantine_changed(current: guild_settings.GuildSettings, payload: dict[str, Any]) -> bool:
        """隔離ロール（実際に対象者へ付与する）が変わるか。"""
        return (
            "quarantine_role_id" in payload
            and _require_int(payload.get("quarantine_role_id"), field_name="隔離ロール") != current.quarantine_role_id
        )

    def audit_context(session: Session, ip: str | None = None) -> dict[str, Any]:
        detail: dict[str, Any] = {"actor_id": session.user_id, "dev": session.dev}
        if ip:
            detail["ip"] = ip
        return detail

    @app.get("/guilds/{guild_id}/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        thresholds = heat.thresholds_for(current.preset, current.overrides)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        ai_config = ai_moderation.AiConfig.from_env()
        ai_usage = await ai_moderation.get_usage(
            database, cycle=ai_moderation.cycle_key(reset_day=ai_config.cycle_reset_day), config=ai_config
        )
        roles = snapshot.get("roles") or []
        # 保存済みなのに一覧に無いロール（既定ロール・削除済み・未取得）も、選んだまま残す。
        extra_admin_roles = _extra_role_options(current.admin_role_ids, roles)
        extra_exempt_roles = _extra_role_options(current.exempt_role_ids, roles)
        return render(
            request,
            "settings.html",
            session=session,
            guild=guild,
            active="settings",
            settings=current,
            # 画面の入力可否の案内に使う（保存時の認可と同じ基準。Discord のコマンドと同じ権限）。
            can_change_roles=role_validation.can_change_role_settings(guild, dev=session.dev),
            can_assign_roles=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            thresholds=thresholds,
            weights=heat.weights_for(current.overrides),
            weight_labels=WEIGHT_LABELS,
            channels=snapshot.get("channels") or [],
            roles=roles,
            extra_admin_roles=extra_admin_roles,
            extra_exempt_roles=extra_exempt_roles,
            ai_usage=ai_usage,
            ai_available=ai_config.enabled,
            extra_excluded_ids=[
                channel_id
                for channel_id in current.ai_excluded_channel_ids
                if str(channel_id)
                not in {
                    str(channel.get("id"))
                    for channel in (snapshot.get("channels") or [])
                    if channel.get("type") != "voice"
                }
            ],
            ai_base_values={
                "ai_moderation_enabled": "1" if current.ai_moderation_enabled else "0",
                "ai_dry_run": "1" if current.ai_dry_run else "0",
                "ai_excluded_channel_ids": ",".join(str(item) for item in current.ai_excluded_channel_ids),
                "ai_gray_threshold": str(current.ai_gray_threshold),
                "ai_out_threshold": str(current.ai_out_threshold),
                "ai_gray_heat": str(current.ai_gray_heat),
                "ai_out_heat": str(current.ai_out_heat),
                "ai_out_action": current.ai_out_action,
                "ai_min_confidence": str(current.ai_min_confidence),
            },
            ai_cycle_label=ai_moderation.cycle_label(ai_usage.cycle_key, reset_day=ai_config.cycle_reset_day),
            ai_usd=ai_moderation.format_usd,
            ai_out_actions=(
                ("delete", "削除のみ"),
                ("warn", "削除＋警告"),
                ("timeout", "削除＋タイムアウト"),
            ),
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/settings")
    async def settings_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        # しきい値・重みは辞書、ロール・チャンネルは配列として入れ直すため、値は何でも入る型にする。
        payload: dict[str, Any] = dict(form)
        # チェックボックスは未チェックだと送信されないため、明示的に真偽を入れる。
        payload["dry_run"] = "1" if form.get("dry_run") else "0"
        payload["ephemeral_public_commands"] = "1" if form.get("ephemeral_public_commands") else "0"
        # AI 設定はチェックボックスの未送信を明示的な真偽にする（OFF に戻せるように）。
        payload["ai_moderation_enabled"] = "1" if form.get("ai_moderation_enabled") else "0"
        payload["ai_dry_run"] = "1" if form.get("ai_dry_run") else "0"
        # ロールは複数選択（select multiple）とカンマ区切りテキストの両方を受ける。
        # 複数選択では空の hidden 値を先頭に送るため、1 件だけなら文字列として扱う。
        for key in ("admin_role_ids", "exempt_role_ids"):
            raw_role_ids = form.getlist(key)
            if raw_role_ids:
                payload[key] = raw_role_ids[0] if len(raw_role_ids) == 1 else raw_role_ids
        # 除外チャンネルは複数選択（select multiple）とカンマ区切りテキストの両方を受ける。
        raw_channels = form.getlist("ai_excluded_channel_ids")
        payload["ai_excluded_channel_ids"] = raw_channels[0] if len(raw_channels) == 1 else raw_channels
        # 表示時から変わっていない AI 項目は保存対象から外す（編集中の `/ai` 変更を守る）。
        try:
            ai_changed_fields = ai_changes_from_base(form, payload)
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/settings?error={quote(str(error))}", status_code=302)
        payload = {key: value for key, value in payload.items() if key not in AI_FORM_KEYS or key in ai_changed_fields}
        payload["thresholds"] = {
            key: form.get(f"threshold_{key}") for key in STAGE_LABELS if form.get(f"threshold_{key}") not in (None, "")
        }
        payload["weights"] = {
            key: form.get(f"weight_{key}") for key in tuning.HEAT_WEIGHTS if form.get(f"weight_{key}") not in (None, "")
        }
        check_csrf(request, session, payload)
        # 本文を受け切って CSRF を確認したあとに、Discord の権限を問い合わせ直す
        # （受信中の剥奪を、古い認可のまま保存させない）。
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        # 厳しさ設定を変える送信では、クライアント JS が書き換えるはずのしきい値を
        # サーバー側でもそろえる（JS が届かない送信で選んだプリセットが効かなくなるのを防ぐ）。
        normalize_preset_thresholds(current, payload)
        # 並び順だけが違うロール送信は「変更なし」として捨てる（書き込みもしない）。
        # 権限のない利用者が、同時に入った管理者の変更を古い並びで上書きしないようにする。
        # ID の解釈は既存の保存経路と同じエラー扱いにする（不正な ID で 500 にしない）。
        try:
            for key in ("admin_role_ids", "exempt_role_ids"):
                if key in payload and role_validation.ids_equal(
                    _require_int_list(payload.get(key), field_name="ロール"), getattr(current, key)
                ):
                    payload.pop(key)
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/settings?error={quote(str(error))}", status_code=302)
        # ドライラン OFF（隔離の実発動）を含め、付与系の設定はここで認可する。
        # 保存トランザクション内でも同じ状態で再確認する（下の dry_run_disable_authorized）。
        can_assign = role_validation.can_assign_role_hierarchy(guild, dev=session.dev)
        if role_settings_changed(current, payload) and not role_validation.can_change_role_settings(
            guild, dev=session.dev
        ):
            return RedirectResponse(
                f"/guilds/{guild_id}/settings?error={quote('ロールの設定変更には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}",
                status_code=302,
            )
        if quarantine_changed(current, payload) and not can_assign:
            # 隔離ロールは実際に対象者へ付与する。低位の権限保持者が指定すると
            # 自分より上のロール・非公開チャンネル閲覧ロールを隔離という形で配れてしまう。
            return RedirectResponse(
                f"/guilds/{guild_id}/settings?error={quote('隔離ロールの変更は管理者（Administrator）だけが行えます。')}",
                status_code=302,
            )
        if role_validation.dry_run_disable_needs_admin(current, payload) and not can_assign:
            # 隔離ロールは未変更でも、お試し監視を OFF にすると隔離が実際に動き出す。
            return RedirectResponse(
                f"/guilds/{guild_id}/settings?error={quote('お試し監視を OFF にするには管理者（Administrator）だけが行えます。')}",
                status_code=302,
            )
        try:
            ai_changed = ai_settings_changed(current, payload)
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/settings?error={quote(str(error))}", status_code=302)
        if ai_changed and not can_assign:
            # AI 監視は外部への本文送信と自動処置を伴うため、管理者だけが切り替えられる。
            return RedirectResponse(
                f"/guilds/{guild_id}/settings?error={quote('AI モデレーションの設定変更は管理者（Administrator）だけが行えます。')}",
                status_code=302,
            )
        try:
            await apply_guild_settings(
                database,
                guild_id,
                payload,
                dry_run_disable_authorized=can_assign,
                # 非管理者の保存は AI 項目を一切書き換えない（認可後に別の管理者が変えた値を守る）。
                ai_fields_authorized=ai_changed_fields if can_assign else set(),
                audit={
                    "actor": session.name,
                    "action": "settings.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": settings_snapshot(current),
                        "changes": {
                            key: payload.get(key)
                            for key in (
                                "preset",
                                "dry_run",
                                "log_channel_id",
                                "admin_role_ids",
                                "exempt_role_ids",
                                "quarantine_role_id",
                                *AI_FORM_KEYS,
                            )
                        },
                    },
                },
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/settings?error={quote(str(error))}", status_code=302)
        return RedirectResponse(f"/guilds/{guild_id}/settings?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/welcome", response_class=HTMLResponse)
    async def welcome_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await welcome.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        roles = snapshot.get("roles") or []
        # 保存済みなのに一覧に無いロール（既定ロール・削除済み・未取得）も、選んだまま残す。
        extra_auto_roles = _extra_role_options(current.auto_role_ids, roles)
        return render(
            request,
            "welcome.html",
            session=session,
            guild=guild,
            active="welcome",
            settings=current,
            # 自動付与ロールは参加者全員に付くため、変更と「ON にする」は管理者だけ（保存時の認可と同じ基準）。
            can_assign_roles=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            channels=snapshot.get("channels") or [],
            roles=roles,
            extra_auto_roles=extra_auto_roles,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/welcome")
    async def welcome_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        # 自動付与ロールは配列として入れ直すため、値は何でも入る型にする。
        payload: dict[str, Any] = dict(form)
        # 自動付与ロールは複数選択（select multiple）とカンマ区切りテキストの両方を受ける。
        raw_auto_role_ids = form.getlist("auto_role_ids")
        if raw_auto_role_ids:
            payload["auto_role_ids"] = raw_auto_role_ids[0] if len(raw_auto_role_ids) == 1 else raw_auto_role_ids
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        try:
            fields: dict[str, Any] = {}
            if form.get("channel_id") is not None:
                # 空文字は「未設定」として保存する（既存のチャンネルを残さない）。
                fields["channel_id"] = _require_int(form.get("channel_id"), field_name="通知チャンネル")
            for key in ("join_message", "leave_message", "embed_title"):
                if form.get(key) is not None:
                    value = form.get(key)
                    if not isinstance(value, str):
                        raise ValueError("メッセージは文字列で入力してください。")
                    # 空欄も渡して検証エラーにする（黙って既存値を残さない）。
                    fields[key] = value
            if form.get("embed_color") not in (None, ""):
                fields["embed_color"] = form.get("embed_color")
            if "auto_role_ids" in payload:
                fields["auto_role_ids"] = _require_int_list(payload.get("auto_role_ids"), field_name="自動付与ロール")
            fields["enabled"] = form.get("enabled") in ("1", "true", "on", "yes")
            current = await welcome.get_settings(database, guild_id)
            # 並び順だけが違う送信は「変更なし」として捨てる（同時に入った変更を上書きしない）。
            if "auto_role_ids" in fields and role_validation.ids_equal(fields["auto_role_ids"], current.auto_role_ids):
                fields.pop("auto_role_ids")
            role_validation.validate_welcome_fields(bot_bridge.find_guild(guild_id), fields, current=current)
            auto_roles = fields.get("auto_role_ids", current.auto_role_ids)
            auto_roles_changed = not role_validation.ids_equal(auto_roles, current.auto_role_ids)
            enabling = bool(fields["enabled"]) and not current.enabled
            if (auto_roles_changed or (enabling and auto_roles)) and not role_validation.can_assign_role_hierarchy(
                guild, dev=session.dev
            ):
                # 自動付与ロールは参加者全員に付く。Web からは実行者の階層を検証できないため、
                # 変更と「自動付与を有効にする」操作は管理者（ADMINISTRATOR）だけに限る。
                raise ValueError(
                    "自動付与ロールの変更と、自動付与を有効にすることは管理者（Administrator）だけが行えます。"
                )
            if enabling and auto_roles:
                # 有効化するときは、送信された（変更後の）ロールで付与可能か検証し直す。
                # 未指定なら既存ロールの再検証になる。
                role_validation.validate_welcome_fields(
                    bot_bridge.find_guild(guild_id), {"auto_role_ids": list(auto_roles)}
                )
            await welcome.update_settings(
                database,
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "welcome.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {
                            "channel_id": current.channel_id,
                            "auto_role_ids": current.auto_role_ids,
                            "enabled": current.enabled,
                        },
                        "changes": {key: fields.get(key) for key in ("channel_id", "auto_role_ids", "enabled")},
                    },
                },
                # 表示・認可に使った自動付与ロールが、書き込みまでに変わっていないか確認する。
                expect_auto_role_ids=list(current.auto_role_ids),
                expect_enabled=current.enabled,
                **fields,
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/welcome?error={quote(str(error))}", status_code=302)
        return RedirectResponse(f"/guilds/{guild_id}/welcome?saved=1", status_code=302)

    # --------------------------------------------------------- ロールパネル（Web）
    ROLE_PANEL_MODE_LABELS = {"single": "1 つだけ選べる", "multi": "複数選べる"}
    ROLE_PANEL_LIST_LIMIT = 100
    TICKET_LIST_LIMIT = ticket_service.MAX_LISTED_PANELS

    def rolepanel_rows(
        snapshot: dict[str, Any] | None, panels: list[rolepanel_service.RolePanel]
    ) -> list[dict[str, Any]]:
        """一覧に出すパネルの表示用データ（ロール名・問題点を含む）を作る。"""
        role_map = _snapshot_role_map(snapshot)
        channel_map = _snapshot_channel_map(snapshot)
        rows: list[dict[str, Any]] = []
        for panel in panels:
            channel = channel_map.get(int(panel.channel_id))
            role_views: list[dict[str, Any]] = []
            problems: list[str] = []
            for role_id in panel.role_ids:
                role = role_map.get(int(role_id))
                # Bot のスナップショットが無いときは、ロール 1 つずつに同じ理由を並べない。
                problem = role_validation.grant_role_problem(snapshot, role_id) if snapshot else None
                role_views.append({"id": int(role_id), "name": role.get("name") if role else None, "problem": problem})
                if problem:
                    problems.append(problem)
            if snapshot is not None and channel is None:
                problems.append(
                    f"投稿先のチャンネル `{panel.channel_id}` が見つかりません（削除された可能性があります）。"
                    "投稿し直すには Bot の `/rolepanel repost` を使ってください。"
                )
            rows.append(
                {
                    "short_id": panel.short_id,
                    "message_id": panel.message_id,
                    "channel_id": panel.channel_id,
                    "channel_name": str(channel.get("name")) if channel else None,
                    "title": panel.title,
                    "description": panel.description,
                    "mode": panel.mode,
                    "mode_label": ROLE_PANEL_MODE_LABELS.get(panel.mode, panel.mode),
                    "role_ids": list(panel.role_ids),
                    "roles": role_views,
                    "role_count": len(panel.role_ids),
                    "problems": problems,
                    "extra_roles": _extra_role_options(panel.role_ids, list(role_map.values())),
                }
            )
        return rows

    @app.get("/guilds/{guild_id}/rolepanel", response_class=HTMLResponse)
    async def rolepanel_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        panels = await rolepanel_service.list_panels(db(request), guild_id, limit=ROLE_PANEL_LIST_LIMIT)
        return render(
            request,
            "rolepanel.html",
            session=session,
            guild=guild,
            active="rolepanel",
            panels=rolepanel_rows(snapshot, panels),
            panel_count=len(panels),
            list_limit=ROLE_PANEL_LIST_LIMIT,
            roles=(snapshot or {}).get("roles") or [],
            bot_online=snapshot is not None,
            can_manage=role_validation.can_change_role_settings(guild, dev=session.dev),
            can_distribute=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            mode_labels=ROLE_PANEL_MODE_LABELS,
            saved=request.query_params.get("saved"),
            deleted=request.query_params.get("deleted"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/rolepanel/{panel_id}")
    async def rolepanel_save(
        request: Request,
        guild_id: int,
        panel_id: int,
        session: Session = Depends(page_session),
    ):
        """パネルのタイトル・説明文・モード・配布ロールを Web から変更する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        # 本文を受け切って CSRF を確認したあとに、Discord の権限を問い合わせ直す。
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/rolepanel"
        not_found = f"{back}?error={quote('パネルが見つかりません（削除された可能性があります）。')}"
        panel = await rolepanel_service.get_panel_by_short_id(database, guild_id, panel_id)
        if panel is None:
            return RedirectResponse(not_found, status_code=302)
        try:
            title = rolepanel_service.clean_title(str(form.get("title") or ""))
            description = rolepanel_service.clean_description(str(form.get("description") or ""))
            mode = rolepanel_service.validate_mode(str(form.get("mode") or panel.mode))
            roles_submitted = form.get("roles_present") not in (None, "")
            new_role_ids = _form_id_list(form, "role_ids", field_name="ロール")
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if roles_submitted and not new_role_ids:
            return RedirectResponse(
                f"{back}?error={quote('ロールを 1 つ以上選んでください。パネル自体を消すには「パネルを削除」を使ってください。')}",
                status_code=302,
            )
        roles_changed = roles_submitted and not role_validation.ids_equal(new_role_ids, panel.role_ids)
        text_changed = (title, description, mode) != (panel.title, panel.description, panel.mode)
        if not roles_changed and not text_changed:
            return RedirectResponse(f"{back}?saved=unchanged", status_code=302)
        if text_changed and not role_validation.can_change_role_settings(guild, dev=session.dev):
            return RedirectResponse(
                f"{back}?error={quote('パネルの編集には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}",
                status_code=302,
            )
        if roles_changed:
            if not role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
                return RedirectResponse(
                    f"{back}?error={quote('配布するロールの変更は管理者（Administrator）だけが行えます。')}",
                    status_code=302,
                )
            problems = role_validation.grant_role_problems(bot_bridge.find_guild(guild_id), new_role_ids)
            if problems:
                return RedirectResponse(
                    f"{back}?error={quote('ロールを変更できません: ' + ' / '.join(problems))}", status_code=302
                )
        try:
            updated = await rolepanel_service.update_panel(
                database,
                panel.message_id,
                guild_id=guild_id,
                title=title,
                description=description,
                mode=mode,
                role_ids=new_role_ids if roles_changed else None,
                # 検証に使った一覧を渡し、読み取りから書き込みまでの同時編集（ロール変更を含む）を検知する。
                expect_role_ids=list(panel.role_ids),
                audit={
                    "actor": session.name,
                    "action": "rolepanel.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "short_id": panel.short_id,
                        "message_id": panel.message_id,
                        "channel_id": panel.channel_id,
                        "before": {
                            "title": panel.title,
                            "description": panel.description,
                            "mode": panel.mode,
                            "role_ids": list(panel.role_ids),
                        },
                        "changes": {
                            "title": title,
                            "description": description,
                            "mode": mode,
                            "role_ids": new_role_ids if roles_changed else list(panel.role_ids),
                        },
                    },
                },
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if updated is None:
            return RedirectResponse(not_found, status_code=302)
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/rolepanel/{panel_id}/delete")
    async def rolepanel_delete(
        request: Request,
        guild_id: int,
        panel_id: int,
        session: Session = Depends(page_session),
    ):
        """パネルの登録を削除する（Discord 上のメッセージは消さない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/rolepanel"
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return RedirectResponse(
                f"{back}?error={quote('パネルの削除には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}",
                status_code=302,
            )
        database = db(request)
        panel = await rolepanel_service.get_panel_by_short_id(database, guild_id, panel_id)
        if panel is None:
            return RedirectResponse(
                f"{back}?error={quote('すでに削除されています（別の操作で消えた可能性があります）。')}",
                status_code=302,
            )
        deleted = await rolepanel_service.delete_panel(
            database,
            panel.message_id,
            guild_id=guild_id,
            audit={
                "guild_id": guild_id,
                "actor": session.name,
                "action": "rolepanel.delete",
                "actor_id": session.user_id,
                "dev": session.dev,
                "detail": {
                    **audit_context(session, client_ip(request)),
                    "short_id": panel.short_id,
                    "message_id": panel.message_id,
                    "channel_id": panel.channel_id,
                    "title": panel.title,
                    "role_ids": list(panel.role_ids),
                },
            },
        )
        if not deleted:
            return RedirectResponse(
                f"{back}?error={quote('すでに削除されています（別の操作で消えた可能性があります）。')}",
                status_code=302,
            )
        return RedirectResponse(f"{back}?deleted=1", status_code=302)

    # ------------------------------------------------------------ チケット（Web）
    def ticket_rows(snapshot: dict[str, Any] | None, panels: list[ticket_service.TicketPanel]) -> list[dict[str, Any]]:
        """一覧に出すチケットパネルの表示用データ（サポートロールの検証結果を含む）。"""
        role_map = _snapshot_role_map(snapshot)
        channel_map = _snapshot_channel_map(snapshot)
        rows: list[dict[str, Any]] = []
        for panel in panels:
            channel = channel_map.get(int(panel.channel_id))
            display_title, display_description = ticket_service.panel_text(panel)
            problems, warnings = ticket_service.support_role_problems_from_snapshot(snapshot, panel.support_role_ids)
            rows.append(
                {
                    "message_id": panel.message_id,
                    "channel_id": panel.channel_id,
                    "channel_name": str(channel.get("name")) if channel else None,
                    "channel_missing": snapshot is not None and channel is None,
                    "title": panel.title,
                    "description": panel.description,
                    "display_title": display_title,
                    "display_description": display_description,
                    "support_role_ids": list(panel.support_role_ids),
                    "support_roles": [
                        {
                            "id": int(role_id),
                            "name": role_map[int(role_id)].get("name") if int(role_id) in role_map else None,
                        }
                        for role_id in panel.support_role_ids
                    ],
                    "problems": problems,
                    "warnings": warnings,
                    "counter": panel.counter,
                    "extra_roles": _extra_role_options(panel.support_role_ids, list(role_map.values())),
                }
            )
        return rows

    @app.get("/guilds/{guild_id}/tickets", response_class=HTMLResponse)
    async def tickets_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id)
        current = await guild_settings.get_settings(database, guild_id)
        panels = await ticket_service.list_panels(database, guild_id, limit=TICKET_LIST_LIMIT)
        channel_map = _snapshot_channel_map(snapshot)
        channels = (snapshot or {}).get("channels") or []
        current_channel = channel_map.get(int(current.log_channel_id)) if current.log_channel_id else None
        # 候補は「@everyone が閲覧できない」と確認できたチャンネルだけ。保存済みの値が
        # 候補に無い（公開に変わった・削除済み・確認できない）ときは、画面で選び直しを促す。
        log_channels = [
            channel
            for channel in channels
            if isinstance(channel, dict)
            and str(channel.get("type")) in role_validation.TEXT_CHANNEL_TYPES
            and channel.get("private") is True
        ]
        log_channel_selectable = bool(current.log_channel_id) and any(
            str(channel.get("id")) == str(current.log_channel_id) for channel in log_channels
        )
        return render(
            request,
            "tickets.html",
            session=session,
            guild=guild,
            active="tickets",
            panels=ticket_rows(snapshot, panels),
            panel_count=len(panels),
            list_limit=TICKET_LIST_LIMIT,
            roles=(snapshot or {}).get("roles") or [],
            bot_online=snapshot is not None,
            can_manage=role_validation.can_manage_tickets(guild, dev=session.dev),
            log_channel_id=current.log_channel_id,
            log_channel_name=str(current_channel.get("name")) if current_channel else None,
            log_channels=log_channels,
            log_channel_selectable=log_channel_selectable,
            open_count=await ticket_service.open_count(database, guild_id),
            claimed_count=await ticket_service.claimed_count(database, guild_id),
            support_role_limit=ticket_service.MAX_SUPPORT_ROLES,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/tickets/log-channel")
    async def tickets_log_channel_save(
        request: Request,
        guild_id: int,
        session: Session = Depends(page_session),
    ):
        """チケットの会話ログの送信先（ギルド設定のログチャンネル）を変える。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/tickets"
        database = db(request)
        try:
            log_channel_id = _require_int(form.get("log_channel_id"), field_name="ログチャンネル")
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        current = await guild_settings.get_settings(database, guild_id)
        if log_channel_id is not None:
            # Bot の `private_log_channel_problem()` と同じ規則（公開・確認不能は拒否）。
            problem = role_validation.private_log_channel_problem(bot_bridge.find_guild(guild_id), log_channel_id)
            if problem:
                return RedirectResponse(f"{back}?error={quote(problem)}", status_code=302)
        try:
            await guild_settings.update_settings(
                database,
                guild_id,
                log_channel_id=log_channel_id,
                # 検証した基準の値を渡し、書き込みまでに別の保存が直していたら書かない。
                log_channel_checked_against=current.log_channel_id,
                audit={
                    "actor": session.name,
                    "action": "ticket.log_channel",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {"log_channel_id": current.log_channel_id},
                        "changes": {"log_channel_id": log_channel_id},
                    },
                },
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        return RedirectResponse(f"{back}?saved=log_channel", status_code=302)

    @app.post("/guilds/{guild_id}/tickets/{message_id}")
    async def tickets_panel_save(
        request: Request,
        guild_id: int,
        message_id: int,
        session: Session = Depends(page_session),
    ):
        """チケットパネルのタイトル・説明文・サポートロールを Web から変更する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tickets"
        if not role_validation.can_manage_tickets(guild, dev=session.dev):
            return RedirectResponse(
                f"{back}?error={quote('チケットパネルの編集には管理者（Administrator）または「チャンネルを管理」権限が必要です。')}",
                status_code=302,
            )
        panel = await ticket_service.get_panel(database, message_id)
        if panel is None or panel.guild_id != int(guild_id):
            return RedirectResponse(
                f"{back}?error={quote('チケットパネルが見つかりません（削除された可能性があります）。')}",
                status_code=302,
            )
        try:
            original_title = ticket_service.clean_title(panel.title)
            original_description = ticket_service.clean_description(panel.description)
            title = ticket_service.clean_title(str(form.get("title") or ""))
            description = ticket_service.clean_description(str(form.get("description") or ""))
            roles_submitted = form.get("roles_present") not in (None, "")
            new_role_ids = _form_id_list(form, "support_role_ids", field_name="サポートロール")
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        support_changed = roles_submitted and not role_validation.ids_equal(new_role_ids, panel.support_role_ids)
        if support_changed:
            problems, _warnings = ticket_service.support_role_problems_from_snapshot(
                bot_bridge.find_guild(guild_id), new_role_ids
            )
            if problems:
                return RedirectResponse(
                    f"{back}?error={quote('サポートロールを変更できません: ' + ' / '.join(problems))}", status_code=302
                )
        title_value = None if title == original_title else title
        description_value = None if description == original_description else description
        if title_value is None and description_value is None and not support_changed:
            return RedirectResponse(f"{back}?saved=unchanged", status_code=302)
        try:
            updated = await ticket_service.update_panel(
                database,
                panel.message_id,
                guild_id=guild_id,
                title=title_value,
                description=description_value,
                support_role_ids=new_role_ids if support_changed else None,
                # 検証に使った一覧を渡し、書き込みまでの同時編集を検知する。
                expect_support_role_ids=list(panel.support_role_ids),
                audit={
                    "actor": session.name,
                    "action": "ticket.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "message_id": panel.message_id,
                        "channel_id": panel.channel_id,
                        "before": {
                            "title": panel.title,
                            "description": panel.description,
                            "support_role_ids": list(panel.support_role_ids),
                        },
                        "changes": {
                            key: value
                            for key, value in (
                                ("title", title_value),
                                ("description", description_value),
                                ("support_role_ids", new_role_ids if support_changed else None),
                            )
                            if value is not None
                        },
                    },
                },
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if updated is None:
            return RedirectResponse(
                f"{back}?error={quote('チケットパネルが見つかりません（削除された可能性があります）。')}",
                status_code=302,
            )
        return RedirectResponse(f"{back}?saved=panel", status_code=302)

    @app.get("/guilds/{guild_id}/analytics", response_class=HTMLResponse)
    async def analytics_page(
        request: Request,
        guild_id: int,
        days: str | None = None,
        session: Session = Depends(page_session),
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        # `?days=abc` や空の `?days=` でもページを出す（既定の 30 日で表示する）。
        period = analytics_period(days)
        data = await analytics.summary(db(request), guild_id, days=period)
        data["status"] = {
            "ready": bool(bot_bridge.get_snapshot().get("ready")),
            "latency_ms": bot_bridge.get_snapshot().get("latency_ms"),
        }
        peak = max((item["total"] for item in data["detections"]), default=0) or 1
        punishment_total = sum(item["total"] for item in data["punishments"]) or 1
        return render(
            request,
            "analytics.html",
            session=session,
            guild=guild,
            active="analytics",
            data=data,
            days=period,
            peak=peak,
            punishment_total=punishment_total,
        )

    LOG_KINDS = {"all": "すべて", "detections": "検知", "punishments": "処罰", "audit": "設定変更"}

    @app.get("/guilds/{guild_id}/logs", response_class=HTMLResponse)
    async def logs_page(
        request: Request,
        guild_id: int,
        q: str = "",
        kind: str = "all",
        session: Session = Depends(page_session),
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        search = q.strip()[:100]
        active_kind = kind if kind in LOG_KINDS else "all"
        # 種別を絞ったときは、その種別だけ DB から読む（重い画面を軽くする）。
        detections = (
            await detection_service.recent(database, guild_id, limit=50, query=search)
            if active_kind in ("all", "detections")
            else []
        )
        punishments = (
            await moderation.recent(database, guild_id, limit=30, query=search)
            if active_kind in ("all", "punishments")
            else []
        )
        audit = (
            await dashboard.list_logs(database, guild_id, limit=30, query=search)
            if active_kind in ("all", "audit")
            else []
        )
        return render(
            request,
            "logs.html",
            session=session,
            guild=guild,
            active="logs",
            detections=detections,
            punishments=punishments,
            tickets=await analytics.ticket_summary(database, guild_id, include_staff=False),
            usage=await analytics.usage_summary(database, guild_id),
            audit=audit,
            audit_details={log.id: format_audit_detail(log.detail) for log in audit},
            channels=snapshot.get("channels") or [],
            punishment_labels=PUNISHMENT_LABELS,
            log_kinds=LOG_KINDS,
            active_kind=active_kind,
            search=search,
            released=request.query_params.get("released"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/detections/{detection_id}/release")
    async def release_detection(
        request: Request,
        guild_id: int,
        detection_id: int,
        session: Session = Depends(page_session),
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        await write_guild_access(session, guild_id)
        detection = await detection_service.get(db(request), detection_id)
        if detection is None or detection.guild_id != guild_id:
            return RedirectResponse(f"/guilds/{guild_id}/logs?error=not_found", status_code=302)
        # 検知の解除・危険度のリセット・監査ログを 1 つのトランザクションで行う。
        released_by = _to_int(session.user_id) or 0
        released = await detection_service.release_and_reset_heat(
            db(request),
            detection_id,
            guild_id=guild_id,
            user_id=detection.user_id,
            released_by=released_by,
            audit={
                "actor": session.name,
                "action": "detection.release",
                "detail": {"detection_id": detection_id, "user_id": detection.user_id, **audit_context(session)},
                "actor_id": session.user_id,
                "dev": session.dev,
            },
        )
        if not released:
            return RedirectResponse(f"/guilds/{guild_id}/logs?error=already_released", status_code=302)
        # Web からは Discord 側のタイムアウト・隔離ロールを解除できないため、その旨を明示する。
        return RedirectResponse(f"/guilds/{guild_id}/logs?released=web", status_code=302)

    # 機能設定の変更は、Discord 側のコマンドと同じ権限に合わせる（`/logging` `/levels`
    # `/starboard` `/sticky` はすべて `administrator=True`）。MANAGE_GUILD だけの保持者に
    # 監査ログの OFF・報酬ロールの追加・XP の付与条件変更を許すと、証跡を消す・自分にロールを
    # 配るといった権限昇格につながるため。
    ADMIN_ONLY_ERROR = "この設定の変更は管理者（Administrator）だけが行えます（Discord のコマンドと同じ権限です）。"

    def can_edit_feature(guild: dict[str, Any], session: Session) -> bool:
        return role_validation.can_assign_role_hierarchy(guild, dev=session.dev)

    def admin_only_redirect(guild_id: int, page: str) -> RedirectResponse:
        return RedirectResponse(f"/guilds/{guild_id}/{page}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)

    def can_manage_server(guild: dict[str, Any], session: Session) -> bool:
        """サーバー全体の設定（抽選・定期アナウンス）を変えてよいか（`manage_guild` か管理者）。"""
        return role_validation.can_manage_guild(guild, dev=session.dev)

    def can_moderate_tags(guild: dict[str, Any], session: Session) -> bool:
        """他人のタグの上書き・削除をしてよいか（Bot の `/tag` と同じ「メッセージの管理」）。"""
        return role_validation.can_manage_messages(guild, dev=session.dev)

    async def run_bot_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Bot 側の操作を呼ぶ（Bot 未起動・想定外の失敗も画面用の理由にする）。"""
        try:
            return await bot_bridge.run_action(action, payload)
        except bot_bridge.BotUnavailable:
            return {
                "ok": False,
                "reason": "Bot が起動していないため実行できません（`python main.py` で起動してください）。",
            }
        except Exception:  # noqa: BLE001 - 予期しない失敗は画面に定型文で返す
            logger.exception("Web から Bot の操作を実行できませんでした action=%s", action)
            return {"ok": False, "reason": "実行できませんでした。時間をおいて、もう一度やり直してください。"}

    def announce_when_from_form(form: Any) -> str:
        """画面の「毎日／毎週・曜日・時刻」から `when` 文字列を組み立てる。

        `when` を直接入力できる欄（テスト・上級者向け）があればそれを優先する。
        """
        raw = str(form.get("when") or "").strip()
        if raw:
            return raw
        kind = str(form.get("schedule_kind") or "daily").strip()
        clock = str(form.get("time") or "").strip()
        if kind == "weekly":
            return f"weekly {str(form.get('weekday') or 'mon').strip()} {clock}"
        return f"daily {clock}"

    async def check_channel_live(action: str, guild_id: int, channel_id: int) -> tuple[bool, str | None]:
        """Bot が動いていれば Discord から取り直してチャンネルを検証する。

        戻り値は `(確認できたか, 使えない理由)`。Bot 未起動・Cog 無しのときは
        `(False, None)` を返し、呼び出し側がスナップショットでの検証に切り替える。
        スナップショットは最大 20 秒古いため、保存の直前に現在の状態で確かめる。
        """
        if not bot_bridge.has_action_runner():
            return False, None
        try:
            result = await bot_bridge.run_action(action, {"guild_id": guild_id, "channel_id": channel_id})
        except Exception:  # noqa: BLE001 - 確認できなければスナップショットで検証する
            logger.exception("Bot にチャンネルの確認を依頼できませんでした action=%s guild=%s", action, guild_id)
            return False, None
        if not result.get("checked"):
            return False, None
        problem = result.get("problem")
        return True, str(problem) if problem else None

    async def sync_sticky(guild_id: int, *, channel_id: int | None = None) -> str | None:
        """Web で変えた固定メッセージを Bot 側で貼り直す（理由があれば返す）。"""
        if not bot_bridge.has_action_runner():
            return None
        try:
            result = await bot_bridge.run_action("sticky.sync", {"guild_id": guild_id, "channel_id": channel_id})
        except Exception:  # noqa: BLE001 - 貼り直しの失敗で保存結果を変えない
            logger.exception("固定メッセージの貼り直しを依頼できませんでした guild=%s", guild_id)
            return None
        if result.get("ok"):
            return None
        return str(result.get("reason") or "貼り直しを予約できませんでした。")

    async def touch_config(database: Database, module: str, guild_id: int, session: Session) -> None:
        """設定以外の管理操作（報酬・許可・登録）の更新者を残す（失敗しても保存は成功扱い）。"""
        try:
            if module == "levels":
                await levels_service.touch_config(database, guild_id, updated_by=_to_int(session.user_id))
            elif module == "starboard":
                await starboard_service.touch_config(database, guild_id, updated_by=_to_int(session.user_id))
            elif module == "sticky":
                await sticky_service.touch_config(database, guild_id, updated_by=_to_int(session.user_id))
        except Exception:  # noqa: BLE001 - 更新者の記録失敗で保存結果を変えない
            logger.exception("設定の更新者を記録できませんでした module=%s guild=%s", module, guild_id)

    async def record_module_change(
        database: Database,
        guild_id: int,
        session: Session,
        *,
        action: str,
        changes: list[str],
        event_type: str = "settings_update",
        summary: str | None = None,
        target_id: int | None = None,
        audit_event: bool = True,
        audit_changes: list[str] | None = None,
        dashboard_log: bool = True,
    ) -> None:
        """設定変更を Web の監査ログと詳細監査ログ（コマンドと同じ event_type）の両方に残す。

        詳細監査ログはギルドが ON にしているときだけ書かれる（`/logging` と同じ条件）。
        記録の失敗で保存結果を変えない（保存はすでに確定している）。
        """
        detail: dict[str, Any] = {**audit_context(session), "changes": changes}
        if summary:
            detail["summary"] = summary
        if dashboard_log:
            try:
                await dashboard.record(
                    database,
                    guild_id=guild_id,
                    actor=session.name,
                    action=action,
                    detail=detail,
                    actor_id=session.user_id,
                    dev=session.dev,
                )
            except Exception:  # noqa: BLE001 - 監査記録の失敗で保存を失敗にしない
                logger.exception("Web の監査ログを記録できませんでした action=%s guild=%s", action, guild_id)
        if not audit_event or audit_changes == []:
            return
        try:
            config = await audit_service.get_config(database, guild_id)
            if not config.enabled:
                return
            event_detail: dict[str, Any] = {"changes": audit_changes if audit_changes is not None else changes}
            if summary:
                event_detail["summary"] = summary
            await audit_service.record_event(
                database,
                config,
                audit_service.LogEvent(
                    event_type=event_type,
                    actor_id=_to_int(session.user_id),
                    actor_name=session.name,
                    target_id=target_id,
                    detail=event_detail,
                ),
            )
        except Exception:  # noqa: BLE001 - 監査記録の失敗で保存を失敗にしない
            logger.exception("詳細監査ログを記録できませんでした action=%s guild=%s", action, guild_id)

    # ------------------------------------------------------- 機能設定（各モジュール）
    @app.get("/guilds/{guild_id}/logging", response_class=HTMLResponse)
    async def logging_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """詳細監査ログ（`logging`）の設定画面（`/logging` と同じ項目）。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await audit_service.get_config(database, guild_id)
        # 保存済みの除外チャンネルが一覧に無い（削除済み・未取得）ものだけを別枠で表示する。
        known = {channel_id_of(item) for item in text_channels(guild_id)}
        return render(
            request,
            "logging.html",
            session=session,
            guild=guild,
            active="logging",
            settings=current,
            can_edit=can_edit_feature(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            events=await audit_service.count_events(database, guild_id),
            private_channels=private_text_channels(guild_id),
            text_channels=text_channels(guild_id),
            extra_excluded=[channel_id for channel_id in current.excluded_channel_ids if channel_id not in known],
            retention_min=audit_service.MIN_RETENTION_DAYS,
            retention_max=audit_service.MAX_RETENTION_DAYS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/logging")
    async def logging_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "logging")
        database = db(request)
        current = await audit_service.get_config(database, guild_id)
        try:
            enabled = role_validation.flag_enabled(form.get("enabled"))
            channel_id = _require_int(form.get("log_channel_id"), field_name="ログ送信先チャンネル")
            if enabled and channel_id is None:
                if current.enabled and current.log_channel_id is not None:
                    raise ValueError(
                        "送信先を未設定にするには、先に監査ログを OFF にしてください。"
                        "ON のまま送信先を外すと、記録したイベントの送信先が無くなります。"
                    )
                raise ValueError(
                    "監査ログを ON にするには、先に非公開の送信先チャンネルを選んでください。"
                    "`@everyone` が閲覧できないテキストチャンネルだけを指定できます。"
                )
            # ON のまま保存するときも、送信先が公開に変わっていないかを毎回確かめる（fail-closed）。
            # 新しい送信先は OFF のままでも検証する（不適格な宛先を保存しない）。
            # 既存の送信先を変えずに OFF にする操作は許す（ログを止めるために詰まらせない）。
            if channel_id is not None and (enabled or channel_id != current.log_channel_id):
                checked, problem = await check_channel_live("channel.check_private", guild_id, channel_id)
                if checked:
                    if problem is not None:
                        raise ValueError(problem)
                else:
                    require_private_channel(
                        guild_id,
                        channel_id,
                        label="ログ送信先",
                        leak_note="チケットの会話ログや処罰の記録には非公開の情報が含まれるため、",
                    )
            fields: dict[str, Any] = {"enabled": enabled, "log_channel_id": channel_id}
            fields["record_content"] = role_validation.flag_enabled(form.get("record_content"))
            if form.get("retention_days") not in (None, ""):
                fields["retention_days"] = audit_service.validate_retention(form.get("retention_days"))
            raw_excluded = form.getlist("excluded_channel_ids")
            excluded = _require_int_list(
                raw_excluded[0] if len(raw_excluded) == 1 else raw_excluded,
                field_name="監視から除外するチャンネル",
            )
            if sorted(excluded) != sorted(current.excluded_channel_ids):
                if channel_id is not None and channel_id in excluded:
                    raise ValueError("ログ送信先のチャンネルは監視対象から自動で外れます（除外には指定できません）。")
                # 保存済みの ID はそのまま残せる（削除済み・未取得のチャンネルで保存を詰まらせない）。
                already_saved = set(current.excluded_channel_ids)
                for excluded_id in excluded:
                    if excluded_id in already_saved:
                        continue
                    require_text_channel(
                        guild_id, excluded_id, label="監視から除外するチャンネル", require_bot_post=False
                    )
                fields["excluded_channel_ids"] = excluded
            config, changes = await audit_service.save_config(
                database, guild_id, updated_by=_to_int(session.user_id), **fields
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/logging?error={quote(str(error))}", status_code=302)
        if changes:
            change_lines = _change_lines(
                LOGGING_LABELS,
                changes,
                describe=lambda key, before, after: (
                    f"保持日数: {_display_value(before)} 日 → {_display_value(after)} 日"
                    if key == "retention_days"
                    else None
                ),
            )
            await record_module_change(database, guild_id, session, action="logging.update", changes=change_lines)
            if current.enabled and not config.enabled:
                # OFF にした操作自体は、OFF 前の設定（記録が有効）で 1 件だけ残す
                # （コマンドの `/logging toggle state:off` と同じ。`allow_disabled` はこの経路専用）。
                try:
                    await audit_service.record_event(
                        database,
                        current,
                        audit_service.LogEvent(
                            event_type="settings_update",
                            actor_id=_to_int(session.user_id),
                            actor_name=session.name,
                            detail={"changes": change_lines},
                        ),
                        allow_disabled=True,
                    )
                except Exception:  # noqa: BLE001 - 記録の失敗で保存結果を変えない
                    logger.exception("監査ログを OFF にした操作を記録できませんでした guild=%s", guild_id)
        return RedirectResponse(f"/guilds/{guild_id}/logging?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/levels", response_class=HTMLResponse)
    async def levels_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """レベル（`levels`）の設定と報酬ロールの管理画面。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await levels_service.get_config(database, guild_id)
        rewards = await levels_service.rewards(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        roles = snapshot.get("roles") or []
        role_names: dict[int, str] = {}
        for role in roles:
            try:
                role_names[int(role.get("id"))] = str(role.get("name") or role.get("id"))
            except (TypeError, ValueError):
                continue
        settings = await guild_settings.get_settings(database, guild_id)
        reserved: dict[int, str] = {}
        for role_id in settings.admin_role_set:
            reserved.setdefault(role_id, "管理者/Mod ロール")
        for role_id in settings.exempt_role_set:
            reserved.setdefault(role_id, "荒らし対策の除外ロール")
        if settings.quarantine_role_id:
            reserved.setdefault(settings.quarantine_role_id, "隔離ロール")
        channels = text_channels(guild_id)
        known_channels = {channel_id_of(item) for item in channels}
        return render(
            request,
            "levels.html",
            session=session,
            guild=guild,
            active="levels",
            can_edit=can_edit_feature(guild, session),
            settings=current,
            bot_running=bot_bridge.has_action_runner(),
            rewards=[
                {
                    "level": reward.level,
                    "role_id": reward.role_id,
                    "name": role_names.get(reward.role_id),
                    "reserved": reserved.get(reward.role_id),
                }
                for reward in rewards
            ],
            channels=channels,
            roles=[role for role in roles if not role.get("is_default")],
            reserved_roles=reserved,
            extra_excluded=[
                channel_id for channel_id in current.excluded_channel_ids if channel_id not in known_channels
            ],
            cooldown_min=levels_service.MIN_COOLDOWN_SECONDS,
            cooldown_max=levels_service.MAX_COOLDOWN_SECONDS,
            xp_min_limit=levels_service.MIN_XP_PER_MESSAGE,
            xp_max_limit=levels_service.MAX_XP_PER_MESSAGE,
            max_level=levels_service.MAX_LEVEL,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/levels")
    async def levels_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "levels")
        database = db(request)
        current = await levels_service.get_config(database, guild_id)
        toggled_by_bot = False
        try:
            enabled = role_validation.flag_enabled(form.get("enabled"))
            fields: dict[str, Any] = {
                "notify_enabled": role_validation.flag_enabled(form.get("notify_enabled")),
            }
            notify_id = _require_int(form.get("notify_channel_id"), field_name="通知チャンネル")
            fields["notify_channel_id"] = notify_id
            # 既存の通知先（削除済み・未取得を含む）は、ほかの項目の保存で検証し直さない。
            # 新しく指定する通知先は、テキストチャンネルかつ Bot が送信できることを確かめる。
            if notify_id is not None and notify_id != current.notify_channel_id:
                require_text_channel(guild_id, notify_id, label="レベルアップ通知のチャンネル")
                checked, problem = await check_channel_live("channel.check_send", guild_id, notify_id)
                if checked and problem is not None:
                    raise ValueError(problem)
            # 空の入力は「変更しない」（ほかのルートと同じ扱い。空文字を検証に渡さない）。
            cooldown_raw = form.get("cooldown_seconds")
            fields["cooldown_seconds"] = (
                levels_service.validate_cooldown(cooldown_raw)
                if cooldown_raw not in (None, "")
                else current.cooldown_seconds
            )
            xp_min_raw = form.get("xp_min")
            xp_max_raw = form.get("xp_max")
            fields["xp_min"], fields["xp_max"] = levels_service.validate_xp_range(
                xp_min_raw if xp_min_raw not in (None, "") else current.xp_min,
                xp_max_raw if xp_max_raw not in (None, "") else current.xp_max,
            )
            raw_excluded = form.getlist("excluded_channel_ids")
            excluded = _require_int_list(
                raw_excluded[0] if len(raw_excluded) == 1 else raw_excluded,
                field_name="XP の対象から外すチャンネル",
            )
            if sorted(excluded) != sorted(current.excluded_channel_ids):
                # 保存済みの ID はそのまま残せる（削除済み・未取得のチャンネルで保存を詰まらせない）。
                already_saved = set(current.excluded_channel_ids)
                for excluded_id in excluded:
                    if excluded_id in already_saved:
                        continue
                    require_text_channel(
                        guild_id, excluded_id, label="XP の対象から外すチャンネル", require_bot_post=False
                    )
                fields["excluded_channel_ids"] = excluded
            changes: dict[str, dict[str, Any]] = {}
            if enabled != current.enabled:
                # ON/OFF は Bot 側のロック・キャッシュ・バッファ破棄を通す（コマンドと同じ）。
                # OFF にしたときに未確定の XP を残すと、次のフラッシュで加算されてしまう。
                if bot_bridge.has_action_runner():
                    try:
                        result = await bot_bridge.run_action(
                            "levels.set_enabled",
                            {
                                "guild_id": guild_id,
                                "enabled": enabled,
                                "actor_id": _to_int(session.user_id),
                                "actor_name": session.name,
                            },
                        )
                        changes["enabled"] = {"old": result.get("before"), "new": result.get("after")}
                        toggled_by_bot = True
                    except Exception:  # noqa: BLE001 - Bot 側で失敗したら直接保存に切り替える
                        logger.exception("レベルの ON/OFF を Bot に依頼できませんでした guild=%s", guild_id)
                if not toggled_by_bot:
                    _config, enabled_changes = await levels_service.save_config(
                        database, guild_id, updated_by=_to_int(session.user_id), enabled=enabled
                    )
                    changes.update(enabled_changes)
            _config, field_changes = await levels_service.save_config(
                database, guild_id, updated_by=_to_int(session.user_id), **fields
            )
            changes.update(field_changes)
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/levels?error={quote(str(error))}", status_code=302)
        if changes:
            change_lines = _change_lines(LEVELS_LABELS, changes)
            # ON/OFF を Cog に委譲できたときは、Cog も同じ設定変更を監査記録するためイベントでは
            # enabled を除く（同じ保存で変わった他の項目はコマンドと同じように残す）。
            # 直接保存に切り替えたときは Cog が記録しないので、enabled も詳細監査に含める。
            other_lines = _change_lines(
                LEVELS_LABELS,
                {k: v for k, v in changes.items() if not (toggled_by_bot and k == "enabled")},
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="levels.update",
                changes=change_lines,
                # Cog が enabled を記録したときは重ねない（[]) 。直接保存なら全項目を残す。
                audit_changes=other_lines,
            )
        # Bot 側の設定キャッシュ（30 秒）を捨てて、保存した値をすぐ使わせる。
        await bot_bridge.notify_config_changed("levels", guild_id)
        return RedirectResponse(f"/guilds/{guild_id}/levels?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/levels/rewards")
    async def levels_reward_add(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """報酬ロールの追加・置き換え（`/levels reward type:add` と同じ検証）。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "levels")
        database = db(request)
        try:
            level = levels_service.validate_level(form.get("level"))
            role_id = _require_int(form.get("role_id"), field_name="報酬ロール")
            if role_id is None:
                raise ValueError("報酬ロールを選んでください。")
            settings = await guild_settings.get_settings(database, guild_id)
            reserved: dict[int, str] = {}
            for item in settings.admin_role_set:
                reserved.setdefault(item, "管理者/Mod ロール")
            for item in settings.exempt_role_set:
                reserved.setdefault(item, "荒らし対策の除外ロール")
            if settings.quarantine_role_id:
                reserved.setdefault(settings.quarantine_role_id, "隔離ロール")
            problem = role_validation.reward_role_problem(
                bot_bridge.find_guild(guild_id), role_id, reserved_role_ids=reserved
            )
            if problem is not None:
                raise ValueError(problem)
            reward, previous = await levels_service.set_reward(
                database, guild_id, level, role_id, created_by=_to_int(session.user_id)
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/levels?error={quote(str(error))}", status_code=302)
        await touch_config(database, "levels", guild_id, session)
        summary = f"Lv{reward.level} の報酬ロールを設定: <@&{reward.role_id}>"
        await record_module_change(
            database,
            guild_id,
            session,
            action="levels.reward_add",
            event_type="level_admin_action",
            summary=summary,
            target_id=role_id,
            changes=[f"{'置き換え' if previous else '追加'}: Lv{reward.level} → ロール {reward.role_id}"],
        )
        return RedirectResponse(f"/guilds/{guild_id}/levels?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/levels/rewards/{level}/delete")
    async def levels_reward_delete(
        request: Request, guild_id: int, level: int, session: Session = Depends(page_session)
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "levels")
        database = db(request)
        try:
            removed = await levels_service.remove_reward(database, guild_id, level)
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/levels?error={quote(str(error))}", status_code=302)
        if not removed:
            return RedirectResponse(
                f"/guilds/{guild_id}/levels?error={quote('そのレベルの報酬ロールは設定されていません。')}",
                status_code=302,
            )
        await touch_config(database, "levels", guild_id, session)
        await record_module_change(
            database,
            guild_id,
            session,
            action="levels.reward_remove",
            event_type="level_admin_action",
            summary=f"Lv{level} の報酬ロールを解除",
            changes=[f"解除: Lv{level}"],
        )
        return RedirectResponse(f"/guilds/{guild_id}/levels?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/starboard", response_class=HTMLResponse)
    async def starboard_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """スターボード（`starboard`）の設定と転載対象の許可リスト。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await starboard_service.get_config(database, guild_id)
        allowed = await starboard_service.list_allowed(database, guild_id)
        channels = text_channels(guild_id)
        names = {channel_id_of(item): _channel_label(item) for item in channels}
        return render(
            request,
            "starboard.html",
            session=session,
            guild=guild,
            active="starboard",
            can_edit=can_edit_feature(guild, session),
            settings=current,
            bot_running=bot_bridge.has_action_runner(),
            allowed=[
                {"id": channel_id, "label": names.get(channel_id, f"`{channel_id}`（一覧にない）")}
                for channel_id in allowed
            ],
            source_channels=starboard_source_channels(guild_id),
            board_channels=channels,
            entry_count=await starboard_service.count_entries(database, guild_id),
            threshold_min=starboard_service.MIN_THRESHOLD,
            threshold_max=starboard_service.MAX_THRESHOLD,
            max_allowed=starboard_service.MAX_ALLOWED_CHANNELS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/starboard")
    async def starboard_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "starboard")
        database = db(request)
        current = await starboard_service.get_config(database, guild_id)
        try:
            enabled = role_validation.flag_enabled(form.get("enabled"))
            board_id = _require_int(form.get("board_channel_id"), field_name="転載先チャンネル")
            # 新しい転載先・ON のまま使う転載先だけ検証する（削除済みの宛先を残したまま OFF にできる）。
            if board_id is not None and (enabled or board_id != current.board_channel_id):
                require_text_channel(guild_id, board_id, label="転載先")
            fields: dict[str, Any] = {"enabled": enabled, "board_channel_id": board_id}
            if form.get("emoji") not in (None, ""):
                fields["emoji"] = starboard_service.normalize_emoji(form.get("emoji"))
            if form.get("threshold") not in (None, ""):
                fields["threshold"] = starboard_service.validate_threshold(form.get("threshold"))
            if enabled and board_id is None:
                if current.enabled and current.board_channel_id is not None:
                    raise ValueError(
                        "転載先を未設定にするには、先にスターボードを OFF にしてください。"
                        "ON のまま転載先を外すことはできません。"
                    )
                raise ValueError("スターボードを ON にするには、先に転載先チャンネルを選んでください。")
            config, changes = await starboard_service.save_config(
                database, guild_id, updated_by=_to_int(session.user_id), **fields
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/starboard?error={quote(str(error))}", status_code=302)
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="starboard.update",
                changes=_change_lines(STARBOARD_LABELS, changes),
            )
        return RedirectResponse(f"/guilds/{guild_id}/starboard?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/starboard/channels")
    async def starboard_allow(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """転載対象チャンネルの許可（`/starboard allow` と同じ条件）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "starboard")
        database = db(request)
        try:
            channel_id = _require_int(form.get("channel_id"), field_name="転載対象のチャンネル")
            if channel_id is None:
                raise ValueError("転載対象にするチャンネルを選んでください。")
            checked, problem = await check_channel_live("starboard.check_source", guild_id, channel_id)
            if checked:
                if problem is not None:
                    raise ValueError(problem)
            else:
                require_starboard_source(guild_id, channel_id)
            config = await starboard_service.get_config(database, guild_id)
            if config.board_channel_id == channel_id:
                raise ValueError("転載先のチャンネル自身は転載対象にできません（先に別の転載先を指定してください）。")
            created = await starboard_service.allow_channel(
                database, guild_id, channel_id, actor_id=_to_int(session.user_id)
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/starboard?error={quote(str(error))}", status_code=302)
        if not created:
            return RedirectResponse(
                f"/guilds/{guild_id}/starboard?error={quote('そのチャンネルはすでに転載対象に許可されています。')}",
                status_code=302,
            )
        if created:
            await touch_config(database, "starboard", guild_id, session)
            await record_module_change(
                database,
                guild_id,
                session,
                action="starboard.allow",
                event_type="starboard_admin_action",
                summary=f"転載対象を許可: <#{channel_id}>",
                target_id=channel_id,
                changes=[f"転載対象に追加: {channel_id}"],
            )
        return RedirectResponse(f"/guilds/{guild_id}/starboard?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/starboard/channels/{channel_id}/delete")
    async def starboard_disallow(
        request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "starboard")
        database = db(request)
        if not 1 <= channel_id <= tuning.MAX_SNOWFLAKE:
            return RedirectResponse(
                f"/guilds/{guild_id}/starboard?error={quote('チャンネルの ID が正しくありません。')}",
                status_code=302,
            )
        removed = await starboard_service.disallow_channel(database, guild_id, channel_id)
        if not removed:
            return RedirectResponse(
                f"/guilds/{guild_id}/starboard?error={quote('そのチャンネルは転載対象に許可されていません。')}",
                status_code=302,
            )
        await touch_config(database, "starboard", guild_id, session)
        await record_module_change(
            database,
            guild_id,
            session,
            action="starboard.disallow",
            event_type="starboard_admin_action",
            summary=f"転載対象の許可を解除: <#{channel_id}>",
            target_id=channel_id,
            changes=[f"転載対象から削除: {channel_id}"],
        )
        return RedirectResponse(f"/guilds/{guild_id}/starboard?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/sticky", response_class=HTMLResponse)
    async def sticky_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """固定メッセージ（`sticky`）の一覧と管理。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await sticky_service.get_config(database, guild_id)
        stickies = await sticky_service.list_stickies(database, guild_id)
        channels = text_channels(guild_id)
        names = {channel_id_of(item): _channel_label(item) for item in channels}
        return render(
            request,
            "sticky.html",
            session=session,
            guild=guild,
            active="sticky",
            can_edit=can_edit_feature(guild, session),
            settings=current,
            bot_running=bot_bridge.has_action_runner(),
            # 本文は非公開チャンネルの内容を含み得るため、管理者（変更できる人）にだけ渡す。
            show_content=can_edit_feature(guild, session),
            stickies=[
                {
                    "channel_id": sticky.channel_id,
                    "label": names.get(sticky.channel_id, f"`{sticky.channel_id}`（一覧にない）"),
                    "content": sticky.content,
                    "paused": sticky.paused,
                    "paused_reason": sticky.paused_reason,
                    "post_count": sticky.post_count,
                    "last_posted_at": sticky.last_posted_at,
                    "created_at": sticky.created_at,
                }
                for sticky in stickies
            ],
            channels=channels,
            max_content=sticky_service.MAX_CONTENT_LENGTH,
            max_stickies=sticky_service.MAX_STICKIES_PER_GUILD,
            debounce_min=sticky_service.MIN_DEBOUNCE_SECONDS,
            debounce_max=sticky_service.MAX_DEBOUNCE_SECONDS,
            interval_min=sticky_service.MIN_REPOST_INTERVAL_SECONDS,
            interval_max=sticky_service.MAX_REPOST_INTERVAL_SECONDS,
            saved=request.query_params.get("saved"),
            warning=request.query_params.get("warning"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/sticky")
    async def sticky_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "sticky")
        database = db(request)
        try:
            fields: dict[str, Any] = {"enabled": role_validation.flag_enabled(form.get("enabled"))}
            if form.get("debounce_seconds") not in (None, ""):
                fields["debounce_seconds"] = sticky_service.validate_debounce(form.get("debounce_seconds"))
            if form.get("min_interval_seconds") not in (None, ""):
                fields["min_interval_seconds"] = sticky_service.validate_interval(form.get("min_interval_seconds"))
            config, changes = await sticky_service.save_config(
                database, guild_id, updated_by=_to_int(session.user_id), **fields
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/sticky?error={quote(str(error))}", status_code=302)
        if changes:
            await record_module_change(
                database, guild_id, session, action="sticky.update", changes=_change_lines(STICKY_LABELS, changes)
            )
        # ON/OFF が変わったときだけ、全登録の貼り直し・予約の取消を行う（コマンドと同じ）。
        # 間隔などの変更で毎回貼り直すと、消して貼り直す回数が増えるだけで意味がない。
        problem = await sync_sticky(guild_id) if "enabled" in changes else None
        await bot_bridge.notify_config_changed("sticky", guild_id)
        if problem is not None:
            # 設定は保存済み。貼り直しだけができなかったことを警告として伝える。
            return RedirectResponse(f"/guilds/{guild_id}/sticky?saved=1&warning={quote(problem)}", status_code=302)
        return RedirectResponse(f"/guilds/{guild_id}/sticky?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/sticky/{channel_id}")
    async def sticky_save_one(
        request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)
    ):
        """1 チャンネルの固定メッセージを保存・一時停止・再開する。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "sticky")
        database = db(request)
        action = str(form.get("action") or "save")
        if action not in {"save", "pause", "resume"}:
            return RedirectResponse(
                f"/guilds/{guild_id}/sticky?error={quote('操作が正しくありません。画面を再読み込みしてください。')}",
                status_code=302,
            )
        try:
            # 新規登録はフォームのチャンネル選択を使う（`/sticky/0` で送られてくる）。
            if not channel_id:
                channel_id = _require_int(form.get("channel_id"), field_name="チャンネル") or 0
            if not channel_id:
                raise ValueError("固定メッセージを登録するチャンネルを選んでください。")
            config = await sticky_service.get_config(database, guild_id)
            # 投稿権限の確認は「再開」と「ON のままの登録・本文変更」だけに必要。
            # 一時停止や OFF 中の登録は、権限を失ったチャンネルでも行えるようにする。
            if action == "resume" or (action == "save" and config.enabled):
                checked, problem = await check_channel_live("sticky.check_channel", guild_id, channel_id)
                if checked:
                    if problem is not None:
                        raise ValueError(problem)
                else:
                    require_text_channel(guild_id, channel_id, label="固定メッセージのチャンネル")
            else:
                # 一時停止・OFF 中の登録は投稿しないので、種類だけを確かめる。
                require_text_channel(guild_id, channel_id, label="固定メッセージのチャンネル", require_bot_post=False)
            if action == "pause":
                changed = await sticky_service.set_paused(
                    database, guild_id, channel_id, paused=True, actor_id=_to_int(session.user_id)
                )
                summary = "固定メッセージを一時停止" if changed else None
            elif action == "resume":
                changed = await sticky_service.set_paused(
                    database, guild_id, channel_id, paused=False, actor_id=_to_int(session.user_id)
                )
                summary = "固定メッセージを再開" if changed else None
            else:
                _saved, created, _changes = await sticky_service.upsert_sticky(
                    database,
                    guild_id,
                    channel_id,
                    str(form.get("content") or ""),
                    actor_id=_to_int(session.user_id),
                )
                summary = "固定メッセージを登録" if created else ("固定メッセージの本文を変更" if _changes else None)
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/sticky?error={quote(str(error))}", status_code=302)
        if action in {"pause", "resume"} and summary is None:
            # すでにその状態、または他の管理者が先に削除した（何も変えていないのに成功にしない）。
            return RedirectResponse(
                f"/guilds/{guild_id}/sticky?error={quote('このチャンネルの固定メッセージは見つからないか、すでに同じ状態です。')}",
                status_code=302,
            )
        if summary is not None:
            await touch_config(database, "sticky", guild_id, session)
            await record_module_change(
                database,
                guild_id,
                session,
                action="sticky.admin",
                event_type="sticky_admin_action",
                summary=f"{summary}: <#{channel_id}>",
                target_id=channel_id,
                changes=[f"{summary}: {channel_id}"],
            )
        problem = None
        if action in {"save", "resume"}:
            # 貼り直しをすぐ予約する（次に誰かが書き込むのを待たない）。
            problem = await sync_sticky(guild_id, channel_id=channel_id)
        await bot_bridge.notify_config_changed("sticky", guild_id)
        if problem is not None:
            return RedirectResponse(f"/guilds/{guild_id}/sticky?saved=1&warning={quote(problem)}", status_code=302)
        return RedirectResponse(f"/guilds/{guild_id}/sticky?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/sticky/{channel_id}/delete")
    async def sticky_delete(request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "sticky")
        database = db(request)
        if bot_bridge.has_action_runner():
            # Discord に貼ってある投稿も消す（`/sticky remove` と同じ処理。失敗したら登録は残す）。
            try:
                result = await bot_bridge.run_action(
                    "sticky.delete",
                    {
                        "guild_id": guild_id,
                        "channel_id": channel_id,
                        "actor_id": _to_int(session.user_id),
                        "actor_name": session.name,
                        "expected_created_at": str(form.get("expected_created_at") or "") or None,
                    },
                )
            except Exception:  # noqa: BLE001 - 予期しない失敗は画面に定型文で返す
                logger.exception("Web から固定メッセージを解除できませんでした guild=%s", guild_id)
                result = {"ok": False, "reason": "解除できませんでした。時間をおいて、もう一度やり直してください。"}
            if not result.get("ok"):
                reason = str(result.get("reason") or "解除できませんでした。")
                return RedirectResponse(f"/guilds/{guild_id}/sticky?error={quote(reason)}", status_code=302)
            # Bot 側が登録削除と監査記録まで済ませている。Web の監査行だけ残す。
            await record_module_change(
                database,
                guild_id,
                session,
                action="sticky.delete",
                event_type="sticky_admin_action",
                summary=f"固定メッセージの設定を解除: <#{channel_id}>",
                target_id=channel_id,
                changes=[f"固定メッセージを解除: {channel_id}"],
                audit_event=False,
            )
            return RedirectResponse(f"/guilds/{guild_id}/sticky?saved=1", status_code=302)
        try:
            removed = await sticky_service.remove_sticky(
                database,
                guild_id,
                channel_id,
                expected_created_at=str(form.get("expected_created_at") or "") or None,
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/sticky?error={quote(str(error))}", status_code=302)
        if removed is None:
            return RedirectResponse(
                f"/guilds/{guild_id}/sticky?error={quote('そのチャンネルの固定メッセージは登録されていません（作り直された可能性があります）。')}",
                status_code=302,
            )
        await touch_config(database, "sticky", guild_id, session)
        await record_module_change(
            database,
            guild_id,
            session,
            action="sticky.delete",
            event_type="sticky_admin_action",
            summary=f"固定メッセージの設定を解除: <#{channel_id}>",
            target_id=channel_id,
            changes=[f"固定メッセージを解除: {channel_id}"],
        )
        await bot_bridge.notify_config_changed("sticky", guild_id)
        return RedirectResponse(f"/guilds/{guild_id}/sticky?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/backup", response_class=HTMLResponse)
    async def backup_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """サーバー構成バックアップの一覧と定期自動保存の設定。

        復元（`/backup restore`）は破壊的でオーナー限定・二段階確認が必要なため、
        この画面には置かずコマンド案内だけを出す。
        """
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await backup_service.get_config(database, guild_id)
        snapshots = await backup_service.list_snapshots(database, guild_id, limit=backup_service.MAX_SLOTS)
        manual, auto = await backup_service.slot_counts(database, guild_id)
        return render(
            request,
            "backup.html",
            session=session,
            guild=guild,
            active="backup",
            settings=current,
            snapshots=[
                {
                    "id": snapshot.id,
                    "kind": snapshot.kind_label,
                    "created_at": snapshot.created_at,
                    "roles": snapshot.role_count,
                    "channels": snapshot.channel_count,
                    "size": format_bytes(snapshot.size_bytes),
                    "created_by": snapshot.created_by,
                }
                for snapshot in snapshots
            ],
            manual_slots=manual,
            auto_slots=auto,
            max_slots=backup_service.MAX_SLOTS,
            interval_min=backup_service.MIN_INTERVAL_HOURS,
            interval_max=backup_service.MAX_INTERVAL_HOURS,
            can_create=bot_bridge.has_action_runner() and bot_bridge.find_guild(guild_id) is not None,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/backup")
    async def backup_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """手動バックアップの作成（`/backup create` と同じく Bot のライブ状態から作る）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        await write_guild_access(session, guild_id)
        database = db(request)
        try:
            result = await bot_bridge.run_action(
                "backup.create",
                {
                    "guild_id": guild_id,
                    "actor_id": _to_int(session.user_id),
                    "actor_name": session.name,
                },
            )
        except bot_bridge.BotUnavailable as error:
            return RedirectResponse(f"/guilds/{guild_id}/backup?error={quote(str(error))}", status_code=302)
        except backup_service.BackupLimitReached as error:
            return RedirectResponse(f"/guilds/{guild_id}/backup?error={quote(str(error))}", status_code=302)
        except backup_service.PayloadTooLarge as error:
            return RedirectResponse(f"/guilds/{guild_id}/backup?error={quote(str(error))}", status_code=302)
        except Exception:  # noqa: BLE001 - 予期しない失敗は画面に定型文で返す
            logger.exception("Web からバックアップを作成できませんでした guild=%s", guild_id)
            return RedirectResponse(
                f"/guilds/{guild_id}/backup?error={quote('バックアップを作成できませんでした。時間をおいて、もう一度やり直してください。')}",
                status_code=302,
            )
        try:
            await dashboard.record(
                database,
                guild_id=guild_id,
                actor=session.name,
                action="backup.create",
                detail={**audit_context(session), "backup": result},
                actor_id=session.user_id,
                dev=session.dev,
            )
        except Exception:  # noqa: BLE001 - 監査記録の失敗で作成結果を変えない
            logger.exception("Web からのバックアップ作成を監査記録に残せませんでした guild=%s", guild_id)
        return RedirectResponse(f"/guilds/{guild_id}/backup?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/backup/config")
    async def backup_config_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """定期自動保存の ON/OFF と間隔（`/backup auto` と同じ項目）。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        await write_guild_access(session, guild_id)
        database = db(request)
        try:
            auto_enabled = role_validation.flag_enabled(form.get("auto_enabled"))
            interval: int | None = None
            if form.get("interval_hours") not in (None, ""):
                interval = backup_service.validate_interval(form.get("interval_hours"))
            config, changes = await backup_service.save_config(
                database,
                guild_id,
                auto_enabled=auto_enabled,
                interval_hours=interval,
                updated_by=_to_int(session.user_id),
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/backup?error={quote(str(error))}", status_code=302)
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="backup.config",
                event_type="backup_settings_update",
                changes=_change_lines(
                    BACKUP_LABELS,
                    changes,
                    describe=lambda key, before, after: (
                        f"自動保存の間隔: {_display_value(before)} 時間 → {_display_value(after)} 時間"
                        if key == "interval_hours"
                        else None
                    ),
                ),
            )
        return RedirectResponse(f"/guilds/{guild_id}/backup?saved=1", status_code=302)

    # ---------------------------------------------------------- 認証パネル（Web）
    VERIFY_LABELS = {
        "enabled": "認証の受け付け",
        "mode": "認証方式",
        "channel_id": "投稿チャンネル",
        "verified_role_id": "認証済みロール",
        "unverified_role_id": "未認証ロール",
        "title": "パネルのタイトル",
        "description": "パネルの説明文",
    }

    def verify_role_label(roles: list[dict[str, Any]], role_id: int | None) -> str:
        """監査ログ用にロール名（無ければ ID）を返す。"""
        if not role_id:
            return "未設定"
        for role in roles:
            if str(role.get("id")) == str(role_id):
                return f"@{role.get('name')}"
        return f"`{role_id}`"

    def _verify_channel_access_problem(
        session: Session, guild: dict[str, Any], guild_id: int, channel_id: int | None, *, label: str
    ) -> str | None:
        """実行者が見られないチャンネルでパネルを操作させない（Web の認可に合わせる）。

        Web は実行者ごとのチャンネル権限を取得できないため、`@everyone` に非公開の
        チャンネル（`private`）は管理者（`ADMINISTRATOR`＝全チャンネルを見られる）だけに許す。
        公開チャンネルは、操作できるギルド権限を持つ人なら誰でも見られる前提で扱う。
        """
        if channel_id is None:
            return None
        entry = _snapshot_channel(int(guild_id), int(channel_id))
        if entry is None:
            # チャンネルを確認できない（Bot 未接続・一覧に無い）ときは、非公開かを判定できず、
            # 非管理者に見えないチャンネルのパネルを操作させてしまう可能性がある（fail-closed）。
            if role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
                return None
            return (
                f"{label}のチャンネルを確認できません（Bot が接続していない可能性があります）。"
                "この状態で操作するには管理者（Administrator）権限が必要です。"
            )
        if entry.get("private") is not True:
            return None
        if role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
            return None
        return f"{label}のチャンネルは「@everyone」に非公開です。この操作は管理者（Administrator）だけが行えます。"

    def verify_problems(snapshot: dict[str, Any] | None, current: verify_service.VerifySettings) -> list[str]:
        """画面に出す「このままだと動かない」理由（Bot の判定と同じ基準）。"""
        problems: list[str] = []
        if current.verified_role_id is not None:
            problem = role_validation.grant_role_problem(
                snapshot, current.verified_role_id, label="認証済みロール", allow_private_channels=True
            )
            if problem:
                problems.append(problem)
        if current.posted and current.channel_id is not None and snapshot is not None:
            channel = _snapshot_channel_map(snapshot).get(int(current.channel_id))
            if channel is None:
                problems.append(
                    f"投稿先のチャンネル `{current.channel_id}` が見つかりません（削除された可能性があります）。"
                    "設定で選び直してから、送信し直してください。"
                )
        elif not current.posted and current.configured:
            problems.append("パネルがまだ投稿されていません。「パネルを送信 / 更新」を押してください。")
        return problems

    @app.get("/guilds/{guild_id}/verify", response_class=HTMLResponse)
    async def verify_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """認証パネル（`verify`）の設定画面（`/verify setup` と同じ項目）。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await verify_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        settings_row = await guild_settings.get_settings(database, guild_id)
        roles = (snapshot or {}).get("roles") or []
        # 画面の候補からは、危険な権限・外部連携・Bot より上のロールを外す（保存時にも拒否する）。
        assignable_roles = (
            [
                role
                for role in roles
                if role_validation.grant_role_problem(
                    snapshot, role.get("id"), label="認証ロール", allow_private_channels=True
                )
                is None
            ]
            if snapshot is not None
            else []
        )
        # 未認証ロール（外す側）は、非公開チャンネル閲覧の例外も含めて厳格に扱う。
        removable_roles = (
            [
                role
                for role in roles
                if role_validation.grant_role_problem(snapshot, role.get("id"), label="未認証ロール") is None
            ]
            if snapshot is not None
            else []
        )
        channel_map = _snapshot_channel_map(snapshot)
        channel = channel_map.get(int(current.channel_id)) if current.channel_id else None
        posted_channel = channel_map.get(int(current.posted_channel_id)) if current.posted_channel_id else None
        return render(
            request,
            "verify.html",
            session=session,
            guild=guild,
            active="verify",
            settings=current,
            mode_labels=verify_service.MODE_LABELS,
            channels=text_channels(guild_id),
            roles=roles,
            assignable_roles=assignable_roles,
            removable_roles=removable_roles,
            version=current.version,
            channel_name=str(channel.get("name")) if channel else None,
            posted=current.posted,
            posted_channel_name=str(posted_channel.get("name")) if posted_channel else None,
            posted_channel_id=current.posted_channel_id,
            message_id=current.message_id,
            verified_role_label=verify_role_label(roles, current.verified_role_id),
            unverified_role_label=verify_role_label(roles, current.unverified_role_id),
            current_unverified_id=current.unverified_role_id,
            unverified_in_candidates=any(
                int(role.get("id") or 0) == int(current.unverified_role_id or 0) for role in removable_roles
            ),
            quarantine_role_id=settings_row.quarantine_role_id,
            bot_online=snapshot is not None,
            bot_running=bot_bridge.has_action_runner(),
            can_manage=role_validation.can_change_role_settings(guild, dev=session.dev),
            can_assign_roles=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            problems=verify_problems(snapshot, current),
            private_channel_grants=role_validation.private_channel_grants(snapshot, current.verified_role_id),
            saved=request.query_params.get("saved"),
            deleted=request.query_params.get("deleted"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/verify")
    async def verify_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """認証パネルの設定（方式・ロール・投稿先・文面・ON/OFF）を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/verify"
        current = await verify_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        roles = (snapshot or {}).get("roles") or []
        try:
            mode = verify_service.validate_mode(str(form.get("mode") or current.mode))
            title = verify_service.clean_title(str(form.get("title") or ""))
            description = verify_service.clean_description(str(form.get("description") or ""))
            verified_role_id = _require_int(form.get("verified_role_id"), field_name="認証済みロール")
            raw_unverified = str(form.get("unverified_role_id") or "")
            if raw_unverified == "none":
                unverified_role_id = None
            elif raw_unverified == "":
                # 欄が空＝「変更しない」（候補から外れた保存済みロールを勝手に消さない）。
                unverified_role_id = current.unverified_role_id
            else:
                unverified_role_id = _require_int(raw_unverified, field_name="未認証ロール")
            channel_id = _require_int(form.get("channel_id"), field_name="投稿チャンネル")
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if verified_role_id is None:
            return RedirectResponse(f"{back}?error={quote('認証済みロールを選んでください。')}", status_code=302)
        if channel_id is None:
            return RedirectResponse(
                f"{back}?error={quote('パネルを投稿するテキストチャンネルを選んでください。')}", status_code=302
            )
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return RedirectResponse(
                f"{back}?error={quote('認証パネルの設定には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}",
                status_code=302,
            )
        # 危険な権限・Bot の階層・予約ロールとの重なりは、保存時にも必ず検証する（保存が漏れても付与時に再検証）。
        problems = role_validation.grant_role_problems(
            snapshot, [verified_role_id], label="認証済みロール", allow_private_channels=True
        )
        if unverified_role_id is not None:
            # 外す側は「危険な権限を持つロール」「非公開チャンネル閲覧の上書き」も拒否する（厳格側）。
            problems += role_validation.grant_role_problems(snapshot, [unverified_role_id], label="未認証ロール")
        if problems:
            return RedirectResponse(f"{back}?error={quote(' / '.join(problems))}", status_code=302)
        if unverified_role_id is not None and unverified_role_id == verified_role_id:
            return RedirectResponse(
                f"{back}?error={quote('認証済みロールと未認証ロールに同じロールは指定できません。')}", status_code=302
            )
        settings_row = await guild_settings.get_settings(database, guild_id)
        if unverified_role_id is not None and unverified_role_id == settings_row.quarantine_role_id:
            return RedirectResponse(
                f"{back}?error={quote('未認証ロールに隔離ロールは指定できません（認証で隔離が解除されてしまうため）。')}",
                status_code=302,
            )
        try:
            require_text_channel(guild_id, channel_id, label="投稿チャンネル")
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if (verified_role_id, unverified_role_id) != (
            current.verified_role_id,
            current.unverified_role_id,
        ) and not role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
            # 実行者が対象ロールより上位かを Web からは確認できないため、ロールの変更は管理者（Administrator）だけ。
            return RedirectResponse(
                f"{back}?error={quote('認証ロールの変更は管理者（Administrator）だけが行えます。')}",
                status_code=302,
            )
        # 認証済み⇔未認証の入れ替えを誤って拒否しないよう、保存後の組み合わせで判定する。
        if await role_conflicts.verify_pair_conflict_problem(database, guild_id, verified_role_id, unverified_role_id):
            return RedirectResponse(
                f"{back}?error={quote('認証パネルのロールが管理者/Mod・除外・隔離ロールと重なっています。設定を見直してください。')}",
                status_code=302,
            )
        enabled = role_validation.flag_enabled(form.get("enabled"))
        try:
            settings = await verify_service.save_settings(
                database,
                guild_id,
                mode=mode,
                verified_role_id=verified_role_id,
                unverified_role_id=unverified_role_id,
                channel_id=channel_id,
                title=title,
                description=description,
                enabled=enabled,
                updated_by=_to_int(session.user_id),
                # 画面を開いたときの世代（hidden の version）と保存時の世代を比べる。
                # 別の管理者が後から保存していれば、古い画面の内容で上書きしない。
                expect_updated_at=str(form.get("version") or ""),
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        changes = _change_lines(
            VERIFY_LABELS,
            {
                key: {"old": before, "new": after}
                for key, before, after in (
                    ("enabled", current.enabled, settings.enabled),
                    ("mode", current.mode, settings.mode),
                    ("channel_id", current.channel_id, settings.channel_id),
                    ("verified_role_id", current.verified_role_id, settings.verified_role_id),
                    ("unverified_role_id", current.unverified_role_id, settings.unverified_role_id),
                    ("title", current.title, settings.title),
                    ("description", current.description, settings.description),
                )
                if before != after
            },
            describe=lambda key, before, after: (
                f"{VERIFY_LABELS[key]}: {verify_role_label(roles, before)} → {verify_role_label(roles, after)}"
                if key in {"verified_role_id", "unverified_role_id"}
                else None
            ),
        )
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="verify.update",
                event_type="verify_settings_update",
                changes=changes,
            )
        if not settings.enabled:
            # 停止したら、停止前に出題した計算問題も無効にする（再開後に古い正解で通さない）。
            await verify_service.clear_guild_challenges(database, guild_id)
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/verify/panel")
    async def verify_panel_publish(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """保存済みの設定でパネルを送信（同じチャンネルなら同じメッセージを更新）する。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return RedirectResponse(
                f"/guilds/{guild_id}/verify?error={quote('パネルの送信には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}",
                status_code=302,
            )
        database = db(request)
        current = await verify_service.get_settings(database, guild_id)
        if not current.configured:
            return RedirectResponse(
                f"/guilds/{guild_id}/verify?error={quote('先に認証済みロールを選んで保存してください。')}",
                status_code=302,
            )
        if problem := _verify_channel_access_problem(session, guild, guild_id, current.channel_id, label="投稿先"):
            return RedirectResponse(f"/guilds/{guild_id}/verify?error={quote(problem)}", status_code=302)
        # 移動すると旧パネルを削除するため、移動元も見られることを確かめる。
        if (
            current.posted
            and current.posted_channel_id
            and int(current.posted_channel_id) != int(current.channel_id or 0)
            and (
                problem := _verify_channel_access_problem(
                    session, guild, guild_id, current.posted_channel_id, label="いまのパネル"
                )
            )
        ):
            return RedirectResponse(f"/guilds/{guild_id}/verify?error={quote(problem)}", status_code=302)
        if not bot_bridge.has_action_runner():
            return RedirectResponse(
                f"/guilds/{guild_id}/verify?error={quote('Bot が起動していないため、パネルを送信できません。Bot を起動してからもう一度お試しください。')}",
                status_code=302,
            )
        try:
            result = await bot_bridge.run_action(
                "verify.publish",
                {"guild_id": guild_id, "actor_id": session.user_id, "actor_name": session.name},
            )
        except Exception as error:  # noqa: BLE001 - Bot 側の失敗は画面に理由を出す
            logger.exception("Web から認証パネルを送信できませんでした guild=%s", guild_id)
            return RedirectResponse(
                f"/guilds/{guild_id}/verify?error={quote(f'パネルを送信できませんでした: {error}')}",
                status_code=302,
            )
        if not result.get("ok"):
            reason = str(result.get("reason") or "パネルを送信できませんでした。")
            return RedirectResponse(f"/guilds/{guild_id}/verify?error={quote(reason)}", status_code=302)
        await record_module_change(
            database,
            guild_id,
            session,
            action="verify.publish",
            event_type="verify_panel_publish",
            changes=[f"パネルを投稿しました（メッセージ ID `{result.get('message_id')}`）"],
            target_id=_to_int(result.get("message_id")),
            summary="パネルを送信 / 更新",
        )
        return RedirectResponse(f"/guilds/{guild_id}/verify?saved=panel", status_code=302)

    @app.post("/guilds/{guild_id}/verify/delete")
    async def verify_panel_delete(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """投稿したパネルを削除する（Bot がメッセージも消す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return RedirectResponse(
                f"/guilds/{guild_id}/verify?error={quote('パネルの削除には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}",
                status_code=302,
            )
        database = db(request)
        current = await verify_service.get_settings(database, guild_id)
        if not current.posted and not current.configured:
            return RedirectResponse(
                f"/guilds/{guild_id}/verify?error={quote('認証パネルが設置されていません。')}", status_code=302
            )
        if problem := _verify_channel_access_problem(
            session, guild, guild_id, current.posted_channel_id, label="いまのパネル"
        ):
            return RedirectResponse(f"/guilds/{guild_id}/verify?error={quote(problem)}", status_code=302)
        if bot_bridge.has_action_runner():
            try:
                result = await bot_bridge.run_action(
                    "verify.delete", {"guild_id": guild_id, "actor_id": session.user_id}
                )
            except Exception as error:  # noqa: BLE001 - Bot 側の失敗は画面に理由を出す
                logger.exception("Web から認証パネルを削除できませんでした guild=%s", guild_id)
                return RedirectResponse(
                    f"/guilds/{guild_id}/verify?error={quote(f'パネルを削除できませんでした: {error}')}",
                    status_code=302,
                )
            if not result.get("ok"):
                reason = str(result.get("reason") or "パネルを削除できませんでした。")
                return RedirectResponse(f"/guilds/{guild_id}/verify?error={quote(reason)}", status_code=302)
            warning = str(result.get("warning") or "")
            bot_deleted = True
        else:
            bot_deleted = False
            # Bot が動いていなくても登録は解除できる（Discord 上のメッセージは残る）。
            await verify_service.set_panel_message(database, guild_id, message_id=None, posted_channel_id=None)
            await verify_service.set_enabled(database, guild_id, False)
            await verify_service.clear_guild_challenges(database, guild_id)
        changes = [
            "認証パネルを削除しました"
            if bot_deleted
            else "認証パネルの登録を解除しました（Bot が停止中のため Discord 上のメッセージは残っています）"
        ]
        if bot_deleted and warning:
            changes.append(f"Discord 上のメッセージは削除できませんでした: {warning}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="verify.delete",
            event_type="verify_panel_delete",
            changes=changes,
            summary="パネルの削除",
        )
        if not bot_deleted:
            return RedirectResponse(f"/guilds/{guild_id}/verify?deleted=offline", status_code=302)
        url = f"/guilds/{guild_id}/verify?deleted=1"
        if warning:
            url += f"&warning={quote(warning)}"
        return RedirectResponse(url, status_code=302)

    # ---------------------------------------------------------- 自動ボイスチャンネル（Web）
    @app.get("/guilds/{guild_id}/tempvoice", response_class=HTMLResponse)
    async def tempvoice_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """自動ボイスチャンネル（`tempvoice`）の設定画面（`/tempvoice setup` と同じ項目）。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await tempvoice_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        channel_map = _snapshot_channel_map(snapshot)
        hub = channel_map.get(int(current.hub_channel_id)) if current.hub_channel_id else None
        category = channel_map.get(int(current.category_id)) if current.category_id else None
        panel = channel_map.get(int(current.panel_channel_id)) if current.panel_channel_id else None
        # 部屋の一覧（部屋名・部屋主・人数・非表示かどうか）は「チャンネルを管理」を持つ人だけに
        # 見せる（Discord の `/tempvoice status` と同じ。非表示の部屋のプライバシーを守る）。
        # ハブの候補から除く ID は、一覧を隠す場合でも必要なので別に持つ。
        tracked_rooms = await tempvoice_service.list_rooms(database, guild_id)
        show_rooms = role_validation.can_manage_channels(guild, dev=session.dev)
        rooms = tracked_rooms if show_rooms else []
        room_rows: list[dict[str, Any]] = []
        for room in rooms:
            entry = channel_map.get(int(room.channel_id)) or {}
            members = [item for item in entry.get("voice_members") or [] if isinstance(item, dict)]
            owner_name = next(
                (str(member.get("name")) for member in members if str(member.get("id")) == str(room.owner_id)),
                None,
            )
            room_rows.append(
                {
                    "channel_id": room.channel_id,
                    "name": str(entry.get("name") or room.name or f"ID {room.channel_id}"),
                    "owner_id": room.owner_id,
                    "owner_name": owner_name,
                    "member_count": len(members),
                    "user_limit": room.user_limit,
                    "locked": room.locked,
                    "hidden": room.hidden,
                    "exists": bool(entry),
                }
            )
        bot_permissions = int((snapshot or {}).get("bot_permissions") or 0)
        missing = [
            label
            for key, label in (
                ("manage_channels", "チャンネルを管理"),
                ("move_members", "メンバーを移動"),
                ("manage_roles", "ロールの管理（ロック・非表示に必要）"),
            )
            if snapshot is not None and not (bot_permissions & role_validation.PERMISSION_BITS.get(key, 0))
        ]
        problems: list[str] = []
        if current.configured and snapshot is not None:
            if hub is None:
                problems.append(
                    "設定されたハブ VC が見つかりません（削除された可能性があります）。選び直してください。"
                )
            if current.category_id is not None and category is None:
                problems.append("設定されたカテゴリが見つかりません。選び直してください。")
            if current.panel_channel_id is not None and panel is None:
                problems.append("コントロールパネルの投稿先が見つかりません。選び直してください。")
        if missing:
            problems.append(
                f"Bot に「{'」「'.join(missing)}」の権限がありません。Discord のサーバー設定で付与してください。"
            )
        return render(
            request,
            "tempvoice.html",
            session=session,
            guild=guild,
            active="tempvoice",
            settings=current,
            version=current.version,
            voice_channels=[
                channel
                for channel in voice_channels(guild_id)
                if str(channel.get("id")) not in {str(room.channel_id) for room in tracked_rooms}
            ],
            categories=category_channels(guild_id),
            # 投稿先には、Bot が実際に投稿できる（権限を確認できた）テキストチャンネルだけを出す。
            text_channels=[channel for channel in text_channels(guild_id) if channel.get("bot_can_send") is True],
            hub_name=str(hub.get("name")) if hub else None,
            category_name=str(category.get("name")) if category else None,
            panel_name=str(panel.get("name")) if panel else None,
            rooms=room_rows,
            bot_online=snapshot is not None,
            can_manage=role_validation.can_manage_channels(guild, dev=session.dev),
            problems=[problem for problem in problems if problem],
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/tempvoice")
    async def tempvoice_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """自動ボイスチャンネルの設定（ON/OFF・ハブ VC・カテゴリ・文面・上限）を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not role_validation.can_manage_channels(guild, dev=session.dev):
            return RedirectResponse(
                f"/guilds/{guild_id}/tempvoice?error={quote('この設定の変更には管理者、または「チャンネルを管理」の権限が必要です。')}",
                status_code=302,
            )
        database = db(request)
        back = f"/guilds/{guild_id}/tempvoice"
        current = await tempvoice_service.get_settings(database, guild_id)
        try:
            hub_channel_id = _require_int(form.get("hub_channel_id"), field_name="ハブ VC")
            raw_category = str(form.get("category_id") or "")
            category_id = _require_int(raw_category, field_name="部屋のカテゴリ") if raw_category else None
            raw_panel = str(form.get("panel_channel_id") or "")
            panel_channel_id = _require_int(raw_panel, field_name="コントロールパネルの投稿先") if raw_panel else None
            user_limit = tempvoice_service.validate_user_limit(str(form.get("default_user_limit") or "0"))
            max_rooms = tempvoice_service.validate_max_rooms(str(form.get("max_rooms") or ""))
            name_template = tempvoice_service.clean_name_template(str(form.get("name_template") or ""))
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if hub_channel_id is None:
            return RedirectResponse(f"{back}?error={quote('ハブ VC を選んでください。')}", status_code=302)
        want_enabled = role_validation.flag_enabled(form.get("enabled"))
        hub_unchanged = current.hub_channel_id is not None and int(current.hub_channel_id) == int(hub_channel_id)
        hub_entry: dict[str, Any] | None = None
        if want_enabled or not hub_unchanged:
            # 新しく指定する・ON にするときは、ハブが実在するかを確かめる。
            try:
                hub_entry = require_voice_channel(guild_id, hub_channel_id, label="ハブ VC")
            except ValueError as error:
                return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if category_id is not None or panel_channel_id is not None:
            # 保存済みのハブを消したあとでも「OFF にする」だけで保存できるように、
            # カテゴリ・投稿先を変えるときだけ実在を確かめる。ただし ON にするときは、
            # 画面を開いたあとに消えた ID でも入室時に失敗しないよう、未変更でも確かめる。
            try:
                if category_id is not None and (want_enabled or str(current.category_id or "") != str(category_id)):
                    require_category_channel(guild_id, category_id, label="部屋のカテゴリ")
                if panel_channel_id is not None and (
                    want_enabled or str(current.panel_channel_id or "") != str(panel_channel_id)
                ):
                    require_text_channel(guild_id, panel_channel_id, label="コントロールパネルの投稿先")
            except ValueError as error:
                return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        # 自動で作った部屋はハブにできない（片付けたときにハブごと消えるため）。
        if await tempvoice_service.get_room(database, hub_channel_id) is not None:
            return RedirectResponse(
                f"{back}?error={quote('自動で作られた部屋はハブ VC に指定できません。別のボイスチャンネルを選んでください。')}",
                status_code=302,
            )
        # 投稿先が空なら、ハブのカテゴリに投稿できるテキストチャンネルがあるか確かめる
        # （ハブを確認できない＝停止だけの保存のときは、そのまま保存する）。
        if panel_channel_id is None and hub_entry is not None:
            category_of_hub = hub_entry.get("category_id")
            fallback = any(
                str(channel.get("category_id")) == str(category_of_hub) and channel.get("bot_can_send") is True
                for channel in _snapshot_channels(guild_id)
                if _is_text_entry(channel)
            )
            if category_of_hub is None or not fallback:
                return RedirectResponse(
                    f"{back}?error={quote('コントロールパネルの投稿先を選んでください（ハブ VC のカテゴリにテキストチャンネルがありません）。')}",
                    status_code=302,
                )
        enabled = role_validation.flag_enabled(form.get("enabled"))
        delete_when_empty = role_validation.flag_enabled(form.get("delete_when_empty"))
        cleanup_on_startup = role_validation.flag_enabled(form.get("cleanup_on_startup"))
        channel_map = _snapshot_channel_map(bot_bridge.find_guild(guild_id))

        def channel_label(channel_id: Any) -> str:
            entry = channel_map.get(int(channel_id)) if channel_id else None
            return f"#{entry.get('name')}" if entry else (f"`{channel_id}`" if channel_id else "未設定")

        # 変更点は保存の前に求める（監査ログを設定と同じトランザクションで書くため）。
        changes = _change_lines(
            TEMP_VOICE_LABELS,
            {
                key: {"old": before, "new": after}
                for key, before, after in (
                    ("enabled", current.enabled, enabled),
                    ("hub_channel_id", current.hub_channel_id, hub_channel_id),
                    ("category_id", current.category_id, category_id),
                    ("panel_channel_id", current.panel_channel_id, panel_channel_id),
                    ("name_template", current.name_template, name_template),
                    ("default_user_limit", current.default_user_limit, user_limit),
                    ("max_rooms", current.max_rooms, max_rooms),
                    ("delete_when_empty", current.delete_when_empty, delete_when_empty),
                    ("cleanup_on_startup", current.cleanup_on_startup, cleanup_on_startup),
                )
                if before != after
            },
            describe=lambda key, before, after: (
                f"{TEMP_VOICE_LABELS[key]}: {channel_label(before)} → {channel_label(after)}"
                if key in {"hub_channel_id", "category_id", "panel_channel_id"}
                else None
            ),
        )
        try:
            await tempvoice_service.save_settings(
                database,
                guild_id,
                hub_channel_id=hub_channel_id,
                category_id=category_id,
                panel_channel_id=panel_channel_id,
                name_template=name_template,
                default_user_limit=user_limit,
                max_rooms=max_rooms,
                delete_when_empty=delete_when_empty,
                cleanup_on_startup=cleanup_on_startup,
                enabled=enabled,
                updated_by=_to_int(session.user_id),
                expect_updated_at=str(form.get("version") or ""),
                # Web の監査ログも同じトランザクションで確定する（設定だけ変わって記録が
                # 残らない状態を作らない）。
                audit={
                    "actor": session.name,
                    "action": "tempvoice.update",
                    "detail": {**audit_context(session), "changes": changes},
                    "actor_id": session.user_id,
                    "dev": session.dev,
                },
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if changes:
            # Web の監査ログは `save_settings` が同じトランザクションで書くので、
            # ここでは詳細監査ログ（Discord 側）だけを残す。
            await record_module_change(
                database,
                guild_id,
                session,
                action="tempvoice.update",
                event_type="tempvoice_settings_update",
                changes=changes,
                dashboard_log=False,
            )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    # ------------------------------------------------- 機能設定（タグ・抽選・定期アナウンス）
    @app.get("/guilds/{guild_id}/tags", response_class=HTMLResponse)
    async def tags_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """カスタムタグ（`/tag`）の一覧と管理。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        tags = await tag_service.list_tags(database, guild_id)
        can_moderate = can_moderate_tags(guild, session)
        viewer_id = _to_int(session.user_id)
        return render(
            request,
            "tags.html",
            session=session,
            guild=guild,
            active="tags",
            tags=[
                {
                    "name": tag.name,
                    "content": tag.content,
                    "author_id": tag.author_id,
                    "uses": tag.uses,
                    "updated_at": tag.updated_at,
                    "created_at": tag.created_at,
                    "editable": can_moderate or tag.author_id == viewer_id,
                }
                for tag in tags
            ],
            can_moderate=can_moderate,
            max_tags=tag_service.MAX_TAGS_PER_GUILD,
            max_name=tag_service.MAX_NAME,
            max_content=tag_service.MAX_CONTENT,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/tags")
    async def tags_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """タグの作成・上書き（Bot の `/tag set` と同じ規則）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tags"
        try:
            name = tag_service.clean_name(str(form.get("name") or ""))
            content = tag_service.clean_content(str(form.get("content") or ""))
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        author_id = _to_int(session.user_id) or 0
        existing = await tag_service.get_tag(database, guild_id, name)
        if existing is not None and existing.author_id != author_id and not can_moderate_tags(guild, session):
            return RedirectResponse(
                f"{back}?error={quote('`' + name + '` は別の人が登録したタグです。上書きできるのは登録者本人か「メッセージの管理」権限を持つ人だけです。')}",
                status_code=302,
            )
        try:
            await tag_service.set_tag(
                database,
                guild_id=guild_id,
                name=name,
                content=content,
                author_id=author_id,
                # 事前の確認をすり抜けた同時作成も、サービス側のトランザクション内で断る。
                overwrite_allowed=can_moderate_tags(guild, session),
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        summary = "タグの本文を変更" if existing is not None else "タグを作成"
        await record_module_change(
            database,
            guild_id,
            session,
            action="tag.update",
            event_type="tag_admin_action",
            summary=f"{summary}: {name}",
            changes=[f"{summary}: {name}"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/tags/{name}/delete")
    async def tags_delete(request: Request, guild_id: int, name: str, session: Session = Depends(page_session)):
        """タグの削除（登録者本人か「メッセージの管理」だけ）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tags"
        try:
            clean = tag_service.clean_name(name)
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        tag = await tag_service.get_tag(database, guild_id, clean)
        if tag is None:
            return RedirectResponse(
                f"{back}?error={quote('そのタグは登録されていません（削除された可能性があります）。')}",
                status_code=302,
            )
        if tag.author_id != (_to_int(session.user_id) or 0) and not can_moderate_tags(guild, session):
            return RedirectResponse(
                f"{back}?error={quote('削除できるのは登録した本人か「メッセージの管理」権限を持つ人だけです。')}",
                status_code=302,
            )
        expected_author = None if can_moderate_tags(guild, session) else tag.author_id
        removed = await tag_service.delete_tag(database, guild_id, clean, expected_author_id=expected_author)
        if not removed:
            return RedirectResponse(
                f"{back}?error={quote('削除できませんでした（ほかの人がタグを上書きした可能性があります）。画面を再読み込みしてください。')}",
                status_code=302,
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="tag.delete",
            event_type="tag_admin_action",
            summary=f"タグを削除: {clean}",
            changes=[f"タグを削除: {clean}"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/giveaway", response_class=HTMLResponse)
    async def giveaway_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """抽選（`/giveaway`）の一覧・開始・締切・再抽選。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id)
        channel_map = _snapshot_channel_map(snapshot)
        rows = await giveaway_service.list_recent(database, guild_id, limit=25)
        items: list[dict[str, Any]] = []
        role_map = _snapshot_role_map(snapshot)
        for giveaway in rows:
            entry = channel_map.get(int(giveaway.channel_id)) or {}
            role = role_map.get(giveaway.required_role_id or 0)
            items.append(
                {
                    "message_id": giveaway.message_id,
                    "channel_id": giveaway.channel_id,
                    "channel_label": _channel_label(entry) if entry else f"`{giveaway.channel_id}`",
                    "prize": giveaway.prize,
                    "winners": giveaway.winners,
                    "entries": await giveaway_service.entry_count(database, giveaway.message_id),
                    "ended": giveaway.ended,
                    "ends_at": giveaway.ends_at,
                    "winner_ids": giveaway.winner_ids,
                    "required_role_id": giveaway.required_role_id,
                    "required_role_name": str(role.get("name")) if role else None,
                }
            )
        roles = [
            role
            for role in (snapshot or {}).get("roles") or []
            if not role.get("is_default") and not role.get("managed")
        ]
        return render(
            request,
            "giveaway.html",
            session=session,
            guild=guild,
            active="giveaway",
            can_manage=can_manage_server(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            giveaways=items,
            channels=[channel for channel in text_channels(guild_id) if channel.get("bot_can_send") is True],
            roles=roles,
            max_winners=giveaway_service.MAX_WINNERS,
            saved=request.query_params.get("saved"),
            warning=request.query_params.get("warning"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/giveaway")
    async def giveaway_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """抽選を開始する（`/giveaway start` と同じ検証・投稿を Bot 側で行う）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        try:
            prize = giveaway_service.clean_prize(str(form.get("prize") or ""))
            winner_input = _require_int(form.get("winners"), field_name="当選人数")
            winners = giveaway_service.clean_winners(winner_input if winner_input is not None else 1)
            seconds = duration.parse_duration(str(form.get("when") or ""))
            channel_id = _require_int(form.get("channel_id"), field_name="投稿先")
            required_role_id = _require_int(form.get("required_role_id"), field_name="参加条件のロール")
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if channel_id is None:
            return RedirectResponse(f"{back}?error={quote('投稿先のチャンネルを選んでください。')}", status_code=302)
        result = await run_bot_action(
            "giveaway.create",
            {
                "guild_id": guild_id,
                "channel_id": channel_id,
                "prize": prize,
                "winners": winners,
                "seconds": seconds,
                "required_role_id": required_role_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return RedirectResponse(
                f"{back}?error={quote(str(result.get('reason') or '抽選を開始できませんでした。'))}", status_code=302
            )
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.create",
            event_type="giveaway_admin_action",
            summary=f"抽選を開始: {prize}",
            target_id=result.get("message_id"),
            changes=[f"抽選を開始: {prize} / 当選 {winners} 人"],
            audit_event=False,
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/giveaway/{message_id}/edit")
    async def giveaway_edit(request: Request, guild_id: int, message_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        try:
            prize = str(form.get("prize") or "").strip() or None
            winner_value = str(form.get("winners") or "").strip()
            winners = _require_int(winner_value, field_name="当選人数") if winner_value else None
            extend_value = str(form.get("extend") or "").strip()
            extend_minutes = _require_int(extend_value, field_name="延長する分数") if extend_value else None
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if prize is None and winners is None and extend_minutes is None:
            return RedirectResponse(
                f"{back}?error={quote('景品・当選人数・延長分数のどれかを指定してください。')}", status_code=302
            )
        result = await run_bot_action(
            "giveaway.edit",
            {
                "guild_id": guild_id,
                "message_id": message_id,
                "prize": prize,
                "winners": winners,
                "extend_seconds": extend_minutes * 60 if extend_minutes is not None else None,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return RedirectResponse(
                f"{back}?error={quote(str(result.get('reason') or '抽選を変更できませんでした。'))}", status_code=302
            )
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.edit",
            event_type="giveaway_admin_action",
            summary=f"抽選を変更: {result.get('prize')}",
            target_id=message_id,
            changes=[f"抽選を変更: {result.get('prize')} / 当選 {result.get('winners')} 人"],
            audit_event=False,
        )
        if result.get("applied") is False:
            return RedirectResponse(
                f"{back}?warning={quote('設定は保存しましたが、Discord の抽選メッセージを更新できませんでした。Bot の権限とチャンネルを確認してください。')}",
                status_code=302,
            )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/giveaway/{message_id}/end")
    async def giveaway_end(request: Request, guild_id: int, message_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        result = await run_bot_action(
            "giveaway.end",
            {
                "guild_id": guild_id,
                "message_id": message_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return RedirectResponse(
                f"{back}?error={quote(str(result.get('reason') or '抽選を締め切れませんでした。'))}", status_code=302
            )
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.end",
            event_type="giveaway_admin_action",
            summary=f"抽選を締め切り: 当選 {result.get('won', 0)} 人",
            target_id=message_id,
            changes=[f"抽選を締め切り: 当選 {result.get('won', 0)} 人"],
            audit_event=False,
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/giveaway/{message_id}/reroll")
    async def giveaway_reroll(
        request: Request, guild_id: int, message_id: int, session: Session = Depends(page_session)
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        result = await run_bot_action(
            "giveaway.reroll",
            {
                "guild_id": guild_id,
                "message_id": message_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return RedirectResponse(
                f"{back}?error={quote(str(result.get('reason') or '再抽選できませんでした。'))}", status_code=302
            )
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.reroll",
            event_type="giveaway_admin_action",
            summary=f"抽選を再抽選: 当選 {result.get('won', 0)} 人",
            target_id=message_id,
            changes=[f"抽選を再抽選: 当選 {result.get('won', 0)} 人"],
            audit_event=False,
        )
        if result.get("notified") is False:
            return RedirectResponse(
                f"{back}?warning={quote('再抽選は保存しましたが、結果をチャンネルへ投稿できませんでした（当選者への DM は試行済みです）。')}",
                status_code=302,
            )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/announce", response_class=HTMLResponse)
    async def announce_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """定期アナウンス（`/announce`）の一覧・作成・編集・ON/OFF・削除・テスト送信。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id)
        channel_map = _snapshot_channel_map(snapshot)
        items = await announce_service.list_all(database, guild_id)
        zones = list(announce_service.COMMON_TIMEZONES)
        for item in items:
            if item.timezone not in zones:
                zones.append(item.timezone)
        return render(
            request,
            "announce.html",
            session=session,
            guild=guild,
            active="announce",
            can_manage=can_manage_server(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            announcements=[
                {
                    "id": item.id,
                    "name": item.name,
                    "channel_id": item.channel_id,
                    "channel_label": _channel_label(channel_map[item.channel_id])
                    if item.channel_id in channel_map
                    else f"`{item.channel_id}`",
                    "schedule": item.schedule,
                    "schedule_label": item.parsed_schedule.label,
                    "kind": item.parsed_schedule.kind,
                    "weekday": item.parsed_schedule.weekday if item.parsed_schedule.weekday is not None else "",
                    "time": f"{item.parsed_schedule.hour:02d}:{item.parsed_schedule.minute:02d}",
                    "timezone": item.timezone,
                    "title": item.title,
                    "content": item.content,
                    "enabled": item.enabled,
                    "revision": item.revision,
                    "next_run_at": item.next_run_at,
                    "last_sent_at": item.last_sent_at,
                    "sent_count": item.sent_count,
                    "last_error": item.last_error,
                }
                for item in items
            ],
            channels=[channel for channel in text_channels(guild_id) if channel.get("bot_can_send") is True],
            timezones=zones,
            weekdays=announce_service.WEEKDAYS,
            weekday_labels=announce_service.WEEKDAY_LABELS,
            max_name=announce_service.MAX_NAME,
            max_title=announce_service.MAX_TITLE,
            max_content=announce_service.MAX_CONTENT,
            max_announcements=announce_service.MAX_ANNOUNCEMENTS_PER_GUILD,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/announce")
    async def announce_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """定期アナウンスを作成する（作成しただけでは OFF。`/announce add` と同じ）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        try:
            channel_id = _require_int(form.get("channel_id"), field_name="投稿先")
            if channel_id is None:
                raise ValueError("投稿先のチャンネルを選んでください。")
            require_text_channel(guild_id, channel_id, label="投稿先")
            item = await announce_service.create(
                database,
                guild_id=guild_id,
                name=str(form.get("name") or ""),
                channel_id=channel_id,
                when=announce_when_from_form(form),
                content=str(form.get("content") or ""),
                title=str(form.get("title") or ""),
                timezone=str(form.get("timezone") or announce_service.DEFAULT_TIMEZONE),
                enabled=False,
                created_by=_to_int(session.user_id),
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        await record_module_change(
            database,
            guild_id,
            session,
            action="announce.create",
            event_type="announce_admin_action",
            summary=f"定期アナウンスを作成: {item.name}",
            target_id=item.id,
            changes=[f"作成: {item.name} / {item.parsed_schedule.label}（{item.timezone}）"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/announce/{announcement_id}")
    async def announce_save(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスの内容を保存する（`/announce edit` と同じ検証）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        current = await announce_service.get(database, guild_id, announcement_id)
        if current is None:
            return RedirectResponse(
                f"{back}?error={quote('アナウンスが見つかりません（削除された可能性があります）。')}", status_code=302
            )
        try:
            channel_id = _require_int(form.get("channel_id"), field_name="投稿先")
            if channel_id is None:
                raise ValueError("投稿先のチャンネルを選んでください。")
            if channel_id != current.channel_id or current.enabled:
                # ON のまま投稿先を消さないよう、保存の直前に現在の状態でも確かめる。
                checked, problem = await check_channel_live("channel.check_send", guild_id, channel_id)
                if checked:
                    if problem is not None:
                        raise ValueError(problem)
                else:
                    require_text_channel(guild_id, channel_id, label="投稿先")
            item, changes = await announce_service.update(
                database,
                guild_id,
                announcement_id,
                name=str(form.get("name") or ""),
                channel_id=channel_id,
                when=announce_when_from_form(form),
                content=str(form.get("content") or ""),
                title=str(form.get("title") or ""),
                timezone=str(form.get("timezone") or announce_service.DEFAULT_TIMEZONE),
                updated_by=_to_int(session.user_id),
                # 画面を開いたときの設定の世代。別の管理者が先に保存していたら上書きしない。
                expected_revision=_to_int(form.get("revision")),
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="announce.update",
                event_type="announce_admin_action",
                summary=f"定期アナウンスを変更: {item.name}",
                target_id=item.id,
                changes=_change_lines(
                    ANNOUNCE_LABELS,
                    changes,
                    describe=lambda key, before, after: (
                        f"投稿先: <#{before}> → <#{after}>"
                        if key == "channel_id"
                        else (
                            f"本文を変更（{len(str(before or ''))} → {len(str(after or ''))} 文字）"
                            if key == "content"
                            else None
                        )
                    ),
                ),
            )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/announce/{announcement_id}/toggle")
    async def announce_toggle(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスの ON/OFF（`/announce toggle` と同じ。ON の前に投稿先を再確認）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        current = await announce_service.get(database, guild_id, announcement_id)
        if current is None:
            return RedirectResponse(
                f"{back}?error={quote('アナウンスが見つかりません（削除された可能性があります）。')}", status_code=302
            )
        requested = str(form.get("state") or "").strip().lower()
        if requested not in {"on", "off"}:
            return RedirectResponse(
                f"{back}?error={quote('画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。')}",
                status_code=302,
            )
        target = requested == "on"
        if target == current.enabled:
            return RedirectResponse(
                f"{back}?error={quote('すでに ' + ('ON' if current.enabled else 'OFF') + ' です（ほかの操作で変更された可能性があります）。画面を再読み込みしてください。')}",
                status_code=302,
            )
        if target:
            checked, problem = await check_channel_live("channel.check_send", guild_id, current.channel_id)
            if checked:
                if problem is not None:
                    return RedirectResponse(f"{back}?error={quote(problem)}", status_code=302)
            else:
                try:
                    require_text_channel(guild_id, current.channel_id, label="投稿先")
                except ValueError as error:
                    return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        try:
            item, _changes = await announce_service.update(
                database,
                guild_id,
                announcement_id,
                enabled=target,
                updated_by=_to_int(session.user_id),
                # 画面の世代（無ければ、いま読んだ世代）。ON にする投稿先を確かめてから
                # 保存するまでの間に変更されていたら保存しない。
                expected_revision=_to_int(form.get("revision")) or current.revision,
            )
        except ValueError as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        await record_module_change(
            database,
            guild_id,
            session,
            action="announce.toggle",
            event_type="announce_admin_action",
            summary=f"定期アナウンスを {'ON' if item.enabled else 'OFF'}: {item.name}",
            target_id=item.id,
            changes=[f"状態: {'ON' if current.enabled else 'OFF'} → {'ON' if item.enabled else 'OFF'}"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/announce/{announcement_id}/delete")
    async def announce_delete(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスを削除する（投稿済みのメッセージは残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        current = await announce_service.get(database, guild_id, announcement_id)
        if current is None:
            return RedirectResponse(
                f"{back}?error={quote('アナウンスが見つかりません（削除された可能性があります）。')}", status_code=302
            )
        removed = await announce_service.delete(database, guild_id, announcement_id)
        if not removed:
            return RedirectResponse(
                f"{back}?error={quote('削除できませんでした（ほかの操作で削除された可能性があります）。')}",
                status_code=302,
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="announce.delete",
            event_type="announce_admin_action",
            summary=f"定期アナウンスを削除: {current.name}",
            target_id=announcement_id,
            changes=[f"削除: {current.name}"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/announce/{announcement_id}/test")
    async def announce_test(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスを今すぐ 1 回投稿する（予定の回は消費しない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        result = await run_bot_action(
            "announce.test",
            {
                "guild_id": guild_id,
                "announcement_id": announcement_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return RedirectResponse(
                f"{back}?error={quote(str(result.get('reason') or '送信できませんでした。'))}", status_code=302
            )
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="announce.test",
            event_type="announce_admin_action",
            summary="定期アナウンスを今すぐ送信",
            target_id=announcement_id,
            changes=["テスト送信"],
            audit_event=False,
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    # ------------------------------------------------------- 警告ルール（Warn）
    def warn_rule_form_values(form: Any) -> dict[str, Any]:
        """画面の入力から処置とタイムアウトの長さを取り出す（`action` が timeout のときだけ使う）。"""
        action = str(form.get("action") or "").strip().lower()
        duration = 0
        if action == warn_service.ACTION_TIMEOUT:
            duration = warn_service.parse_duration(form.get("duration_value"), form.get("duration_unit"))
        return {
            "threshold": form.get("threshold"),
            "window_days": form.get("window_days"),
            "action": action,
            "duration_seconds": duration,
            "reason": str(form.get("reason") or ""),
        }

    def warn_rule_error(back: str, error: Exception) -> RedirectResponse:
        return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)

    WARN_REVISION_ERROR = "画面の状態を確認できませんでした。画面を読み込み直してから、もう一度お試しください。"

    def warn_form_revision(form: Any) -> int:
        """画面が送ってきた設定の世代（欠落・不正は受け付けない）。

        世代が無いリクエストを通すと、古い画面からの保存が同時編集の検知をすり抜ける。
        """
        revision = _to_int(form.get("revision"))
        if revision is None or revision < 1:
            raise ValueError(WARN_REVISION_ERROR)
        return revision

    def warn_action_problem(guild: dict[str, Any], session: Session, action: str) -> str | None:
        """その処置のルールを変えてよいか（Discord の権限を実行者にも求める）。"""
        permission = warn_service.ACTION_PERMISSIONS.get(action)
        if permission is None:
            return None
        if role_validation.can_use_permission(guild, permission, dev=session.dev):
            return None
        label = warn_service.ACTION_PERMISSION_LABELS.get(action, action)
        return f"「{label}」の権限がないため、この処置のルールは変更できません（自動処置は Bot の権限で実行されます）。"

    def warn_action_permissions(
        guild: dict[str, Any], session: Session, *, can_manage: bool
    ) -> dict[str, dict[str, Any]]:
        """処置ごとに「この利用者がそのルールを変更できるか」を返す（画面の `disabled` 判定用）。

        サーバー側の判定（`can_manage_server()` と `warn_action_problem()`）と**同じ基準**を使い、
        押すとサーバーに拒否されるボタンを有効にしない。「サーバー管理」は処置によらず共通に必要。
        """
        allowed = {}
        for action, permission in warn_service.ACTION_PERMISSIONS.items():
            allowed[action] = {
                "permission": permission,
                "label": warn_service.ACTION_PERMISSION_LABELS.get(action, permission),
                "allowed": bool(can_manage) and role_validation.can_use_permission(guild, permission, dev=session.dev),
            }
        return allowed

    @app.get("/guilds/{guild_id}/warn", response_class=HTMLResponse)
    async def warn_rules_page(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> HTMLResponse:
        """警告の累積オート処置（`/warnrule`）の一覧・追加・編集・ON/OFF・削除。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        rules = await warn_service.list_rules(database, guild_id)
        firings = await warn_service.recent_firings(database, guild_id, limit=10)
        can_manage = can_manage_server(guild, session)
        # 処置ごとの権限。押すとサーバーに拒否されるボタンは `disabled` にする（表示と認可を揃える）。
        action_permissions = warn_action_permissions(guild, session, can_manage=can_manage)
        # 1 つでも扱える処置があれば、編集フォームの入力欄と処置のセレクトは有効にする。今の処置が未許可でも
        # 「権限のある処置へ変更（例: BAN → タイムアウト）」はサーバー側で許されるため、選べないと行き止まりになる。
        # どの処置も扱えない（`manage_guild` だけ等）ときは、選び直しても全て拒否されるので編集不可のままにする。
        can_edit_rules = any(entry["allowed"] for entry in action_permissions.values())
        # 追加フォームの初期選択は、その処置を作れるもののうち最初の処置（すべて不可なら先頭のまま）。
        add_action = next(
            (action for action in warn_service.ACTIONS if action_permissions[action]["allowed"]),
            warn_service.ACTIONS[0],
        )

        def rule_view(rule: warn_service.WarnRule) -> dict[str, Any]:
            """テンプレートに渡す 1 ルール分の値（処置ごとの権限も添える）。

            知らない処置（手で DB を書き換えた等）は「変更できない」として扱い、画面を壊さない。
            """
            permission = action_permissions.get(rule.action) or {
                "allowed": False,
                "permission": "",
                "label": warn_service.ACTION_LABELS.get(rule.action, rule.action),
            }
            # `allowed` は「**今の**処置の権限があるか」。ON/OFF・削除と、編集フォームの保存ボタンの初期状態
            # （未許可の処置のままでは保存できない）に使う。入力欄・セレクト自体は `can_edit_rules` で出す。
            return {
                "id": rule.id,
                "threshold": rule.threshold,
                "window_days": rule.window_days,
                "window_label": rule.window_label,
                "action": rule.action,
                "action_label": rule.action_label,
                "action_text": rule.action_text,
                "duration_seconds": rule.duration_seconds,
                "duration_value": _duration_value(rule.duration_seconds),
                "duration_unit": _duration_unit(rule.duration_seconds),
                "duration_label": rule.duration_label,
                "reason": rule.reason,
                "enabled": rule.enabled,
                "fire_count": rule.fire_count,
                "last_fired_at": rule.last_fired_at,
                "revision": rule.revision,
                "label": rule.label,
                "allowed": permission["allowed"],
                "permission": permission["permission"],
                "permission_label": permission["label"],
            }

        return render(
            request,
            "warn.html",
            session=session,
            guild=guild,
            active="warn",
            can_manage=can_manage,
            can_edit_rules=can_edit_rules,
            action_permissions=action_permissions,
            add_action=add_action,
            add_allowed=action_permissions[add_action]["allowed"],
            some_actions_missing=any(not entry["allowed"] for entry in action_permissions.values()),
            settings=await guild_settings.get_settings(database, guild_id),
            rules=[rule_view(rule) for rule in rules],
            firings=[
                {
                    "id": firing.id,
                    "rule_id": firing.rule_id,
                    "user_id": firing.user_id,
                    "warn_count": firing.warn_count,
                    "threshold": firing.threshold,
                    "action_text": firing.action_text,
                    "status": firing.status,
                    "status_label": firing.status_label,
                    "reason": firing.reason,
                    "created_at": firing.created_at,
                }
                for firing in firings
            ],
            actions=[{"value": action, "label": warn_service.ACTION_LABELS[action]} for action in warn_service.ACTIONS],
            duration_units=warn_service.DURATION_UNIT_LABELS,
            min_threshold=warn_service.MIN_THRESHOLD,
            max_threshold=warn_service.MAX_THRESHOLD,
            max_window_days=warn_service.MAX_WINDOW_DAYS,
            max_rules=warn_service.MAX_RULES_PER_GUILD,
            min_timeout_seconds=warn_service.MIN_TIMEOUT_SECONDS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/warn")
    async def warn_rule_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """警告ルールを追加する（作成しただけでは OFF。`/warnrule add` と同じ）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        try:
            values = warn_rule_form_values(form)
            if problem := warn_action_problem(guild, session, str(values["action"])):
                raise ValueError(problem)
            rule = await warn_service.create_rule(
                database,
                guild_id=guild_id,
                threshold=values["threshold"],
                window_days=values["window_days"],
                action=values["action"],
                duration_seconds=values["duration_seconds"],
                reason=values["reason"],
                enabled=False,
                created_by=_to_int(session.user_id),
            )
        except (ValueError, TypeError) as error:
            return warn_rule_error(back, error)
        await record_module_change(
            database,
            guild_id,
            session,
            action="warn_rule.create",
            event_type="warn_rule_admin_action",
            summary=f"警告ルールを追加: {rule.label}",
            target_id=rule.id,
            changes=[f"作成: {rule.label}（OFF）"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/warn/{rule_id}")
    async def warn_rule_save(request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)):
        """警告ルールを保存する（`/warnrule edit` と同じ検証）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        try:
            revision = warn_form_revision(form)
            values = warn_rule_form_values(form)
            if problem := warn_action_problem(guild, session, str(values["action"])):
                raise ValueError(problem)
            rule, changes = await warn_service.update_rule(
                database,
                guild_id,
                rule_id,
                threshold=values["threshold"],
                window_days=values["window_days"],
                action=values["action"],
                duration_seconds=values["duration_seconds"],
                reason=values["reason"],
                updated_by=_to_int(session.user_id),
                # 画面を開いたときの設定の世代（別の管理者が先に保存していたら上書きしない）。
                expected_revision=revision,
            )
        except (ValueError, TypeError) as error:
            return warn_rule_error(back, error)
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="warn_rule.update",
                event_type="warn_rule_admin_action",
                summary=f"警告ルールを変更: #{rule.id}",
                target_id=rule.id,
                changes=warn_service.describe_changes(rule, changes),
            )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/warn/{rule_id}/toggle")
    async def warn_rule_toggle(request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)):
        """警告ルールの ON/OFF（`/warnrule toggle` と同じ。画面の状態を送ってもらう）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        current = await warn_service.get_rule(database, guild_id, rule_id)
        if current is None:
            return RedirectResponse(
                f"{back}?error={quote('ルールが見つかりません（削除された可能性があります）。')}", status_code=302
            )
        requested = str(form.get("state") or "").strip().lower()
        if requested not in {"on", "off"}:
            return RedirectResponse(
                f"{back}?error={quote('画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。')}",
                status_code=302,
            )
        if problem := warn_action_problem(guild, session, current.action):
            return RedirectResponse(f"{back}?error={quote(problem)}", status_code=302)
        try:
            # 認可に使った `current` の世代と、送信された世代を一致させる（読み取ったあとに
            # 別の管理者が処置を変えていたら、認可した処置と実際に ON になる処置が食い違う）。
            revision = warn_form_revision(form)
        except ValueError as error:
            return warn_rule_error(back, error)
        target = requested == "on"
        if target == current.enabled:
            return RedirectResponse(
                f"{back}?error={quote('すでに ' + ('ON' if current.enabled else 'OFF') + ' です（ほかの操作で変更された可能性があります）。画面を再読み込みしてください。')}",
                status_code=302,
            )
        if revision != current.revision:
            return RedirectResponse(
                f"{back}?error={quote('ほかの操作でこのルールが変更されました。画面を読み込み直してから、もう一度お試しください。')}",
                status_code=302,
            )
        try:
            rule, _changes = await warn_service.update_rule(
                database,
                guild_id,
                rule_id,
                enabled=target,
                updated_by=_to_int(session.user_id),
                expected_revision=current.revision,
            )
        except (ValueError, TypeError) as error:
            return warn_rule_error(back, error)
        await record_module_change(
            database,
            guild_id,
            session,
            action="warn_rule.toggle",
            event_type="warn_rule_admin_action",
            summary=f"警告ルールを {'ON' if rule.enabled else 'OFF'}: #{rule.id}",
            target_id=rule.id,
            changes=[f"状態: {'ON' if current.enabled else 'OFF'} → {'ON' if rule.enabled else 'OFF'}"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/warn/{rule_id}/delete")
    async def warn_rule_delete(request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)):
        """警告ルールを削除する（発動の記録は残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        current = await warn_service.get_rule(database, guild_id, rule_id)
        if current is None:
            return RedirectResponse(
                f"{back}?error={quote('ルールが見つかりません（削除された可能性があります）。')}", status_code=302
            )
        # 削除も、追加・編集・ON/OFF と同じくその処置の Discord 権限を求める
        # （`manage_guild` だけの人が、自分では実行できない処置のルールを消せないように）。
        if problem := warn_action_problem(guild, session, current.action):
            return warn_rule_error(back, ValueError(problem))
        try:
            revision = warn_form_revision(form)
        except ValueError as error:
            return warn_rule_error(back, error)
        if revision != current.revision:
            # 削除も、認可に使った `current` の世代と送信された世代を一致させる（読み取った
            # あとに処置が変わっていたら、認可していない処置のルールを消さない）。
            return RedirectResponse(
                f"{back}?error={quote('ほかの操作でこのルールが変更されました。画面を読み込み直してから、もう一度お試しください。')}",
                status_code=302,
            )
        removed = await warn_service.delete_rule(database, guild_id, rule_id, expected_revision=current.revision)
        if not removed:
            latest = await warn_service.get_rule(database, guild_id, rule_id)
            if latest is not None:
                return RedirectResponse(
                    f"{back}?error={quote('ほかの操作でこのルールが変更されました。画面を読み込み直してから、もう一度お試しください。')}",
                    status_code=302,
                )
            return RedirectResponse(
                f"{back}?error={quote('削除できませんでした（ほかの操作で削除された可能性があります）。')}",
                status_code=302,
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="warn_rule.delete",
            event_type="warn_rule_admin_action",
            summary=f"警告ルールを削除: #{current.id}",
            target_id=rule_id,
            changes=[f"削除: {current.label}"],
        )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    # ------------------------------------------------------- サーバー防衛レーダー（Radar）
    def radar_signal_rows(current: radar_service.RadarSettings) -> list[dict[str, Any]]:
        """画面の「シグナル別の重み・ON/OFF」の行（サービス層の定義から作る）。"""
        return [
            {
                "key": spec.key,
                "label": spec.label,
                "category": spec.category,
                "weight": current.weight(spec.key),
                "enabled": current.signal_enabled(spec.key),
                "description": spec.description,
            }
            for spec in radar_service.SIGNALS
        ]

    async def radar_page_data(database: Database, guild_id: int) -> dict[str, Any]:
        """防衛レーダー画面の共通の値（設定・バンド・キュー・監査ログ・候補）。"""
        current = await radar_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        roles = (snapshot or {}).get("roles") or []
        return {
            "settings": current,
            "radar_presets": radar_service.PRESETS,
            "preset_labels": radar_service.PRESET_LABELS,
            "radar_actions": [
                {"value": action, "label": radar_service.ACTION_LABELS[action]} for action in radar_service.ACTIONS
            ],
            "signals": radar_signal_rows(current),
            "bands": current.band_list,
            "channels": text_channels(guild_id),
            "roles": roles,
            "extra_exempt_roles": _extra_role_options(current.exempt_role_ids, roles),
            "extra_notify_roles": _extra_role_options(current.notify_role_ids, roles),
            "queue": await radar_service.list_queue(database, guild_id, limit=20),
            "audit": await radar_service.list_audit(database, guild_id, limit=15),
            "max_grace_seconds": radar_service.MAX_GRACE_SECONDS,
            "max_signal_weight": radar_service.MAX_SIGNAL_WEIGHT,
            "max_duration_seconds": radar_service.MAX_DURATION_SECONDS,
            "category_caps": current.category_caps,
            "cap_labels": {
                "account": "アカウント",
                "velocity": "参加速度",
                "verification": "認証",
                "history": "履歴",
            },
        }

    def radar_band_payload(form: Any) -> dict[str, dict[str, Any]]:
        """画面のバンド欄をサービスの `bands=` へ渡す形にする。"""
        payload: dict[str, dict[str, Any]] = {}
        for band in radar_service.BANDS:
            payload[band] = {
                "enabled": form.get(f"band_{band}_enabled") == "1",
                "threshold": form.get(f"band_{band}_threshold"),
                "action": form.get(f"band_{band}_action"),
                "duration_seconds": form.get(f"band_{band}_duration_seconds") or None,
                "auto_release": form.get(f"band_{band}_auto_release") == "1",
                "require_mod_approval": form.get(f"band_{band}_require_mod_approval") == "1",
                "notify_channel_id": form.get(f"band_{band}_notify_channel_id") or None,
            }
        return payload

    def radar_weight_payload(form: Any) -> dict[str, dict[str, Any]]:
        """画面のシグナル欄をサービスの `signal_weights=` へ渡す形にする。"""
        return {
            spec.key: {
                "weight": form.get(f"signal_{spec.key}_weight"),
                "enabled": form.get(f"signal_{spec.key}_enabled") == "1",
            }
            for spec in radar_service.SIGNALS
        }

    @app.get("/guilds/{guild_id}/radar", response_class=HTMLResponse)
    async def radar_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """サーバー防衛レーダーの設定画面（`/radar` パネルの全項目＋重み・猶予・通知先・監査ログ）。"""
        guild = await guild_access(session, guild_id)
        return render(
            request,
            "radar.html",
            session=session,
            guild=guild,
            active="radar",
            can_manage=can_manage_server(guild, session),
            **await radar_page_data(db(request), guild_id),
            saved=request.query_params.get("saved"),
            simulated=request.query_params.get("simulated"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/radar")
    async def radar_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """防衛レーダーの設定を保存する（`/radar` コマンドと同じサービス層の検証を使う）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/radar"
        if not can_manage_server(guild, session):
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        try:
            try:
                revision = int(str(form.get("revision") or "").strip())
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。"
                ) from error
            preset_value = str(form.get("preset") or current.preset).strip().lower()
            changing_preset = (
                preset_value in {radar_service.PRESET_LOOSE, radar_service.PRESET_STANDARD, radar_service.PRESET_STRICT}
                and preset_value != current.preset
            )
            fields: dict[str, Any] = {
                "enabled": form.get("enabled") == "1",
                "shadow_mode": form.get("shadow_mode") == "1",
                "exempt_role_ids": _form_id_list(form, "exempt_role_ids", field_name="除外ロール"),
                "log_channel_id": form.get("log_channel_id") or None,
                "notify_role_ids": _form_id_list(form, "notify_role_ids", field_name="通知先メンター"),
                "grace_seconds": form.get("grace_seconds"),
                "updated_by": _to_int(session.user_id),
                "expected_revision": revision,
            }
            snapshot = bot_bridge.find_guild(guild_id)
            settings_row = await guild_settings.get_settings(database, guild_id)
            if snapshot is None and form.get("enabled") == "1":
                # Bot が動いていないと、処置を実行できる構成か確かめられない。有効化は fail-closed。
                raise ValueError(
                    "Bot が起動していないため、処置を実行できるか確認できません。"
                    "Bot を起動してからレーダーを有効にしてください（記録のみの設定変更なら保存できます）。"
                )
            if snapshot is not None:
                # 有効なバンドの処置を Bot が実行できる構成か、保存の前に確かめる（fail-closed）。
                roles = snapshot.get("roles") or []
                quarantine_role = next(
                    (role for role in roles if _int_id(role.get("id")) == settings_row.quarantine_role_id), None
                )
                fields.update(
                    {
                        "validate_actions": True,
                        "bot_permissions": snapshot.get("bot_permissions"),
                        "bot_top_role_position": snapshot.get("bot_top_role_position"),
                        "quarantine_role_id": settings_row.quarantine_role_id,
                        "quarantine_role_position": (
                            _int_id(quarantine_role.get("position")) if quarantine_role else None
                        ),
                    }
                )
            if changing_preset:
                # プリセットを変えるときは、そのプリセットのバンド・重みに戻す（画面の古い値を混ぜない）。
                fields["preset"] = preset_value
            else:
                fields["preset"] = (
                    radar_service.PRESET_CUSTOM if preset_value == radar_service.PRESET_CUSTOM else current.preset
                )
                fields["bands"] = radar_band_payload(form)
                fields["signal_weights"] = radar_weight_payload(form)
                # 送られてきた上限だけを変える（欄が無い・空欄のカテゴリは今の値を保つ）。
                fields["category_caps"] = {
                    category: form.get(f"cap_{category}")
                    for category in radar_service.CATEGORY_CAPS
                    if str(form.get(f"cap_{category}") or "").strip()
                }
            saved, changes = await radar_service.update_settings(database, guild_id, **fields)
        except (ValueError, TypeError) as error:
            return RedirectResponse(f"{back}?error={quote(str(error))}", status_code=302)
        if changes:
            await radar_service.record_audit(
                database,
                guild_id,
                action="radar.settings.update",
                summary="防衛レーダーの設定を変更",
                actor_id=_to_int(session.user_id),
                actor_name=session.name,
                changes=radar_service.describe_changes(changes),
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="radar.update",
                event_type="radar_admin_action",
                summary="防衛レーダーの設定を変更",
                changes=radar_service.describe_changes(changes),
            )
        return RedirectResponse(f"{back}?saved=1", status_code=302)

    @app.post("/guilds/{guild_id}/radar/simulate")
    async def radar_simulate(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """保存済みの設定を直近の参加記録へ当てたプレビュー（Discord には何も送らない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        # 状態は変えないが、POST は権限を問い合わせ直す（古い一覧で実行させない）。
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/radar"
        if not can_manage_server(guild, session):
            # 直近の参加記録とスコアは管理者 / Mod 向けの情報なので、設定と同じ権限を求める。
            return RedirectResponse(f"{back}?error={quote(ADMIN_ONLY_ERROR)}", status_code=302)
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        simulation = await radar_service.simulate(database, guild_id, current)
        return render(
            request,
            "radar.html",
            session=session,
            guild=guild,
            active="radar",
            can_manage=can_manage_server(guild, session),
            **await radar_page_data(database, guild_id),
            simulation=simulation,
            saved=request.query_params.get("saved"),
            simulated="1",
            error=request.query_params.get("error"),
        )

    @app.get("/api/guilds/{guild_id}/radar")
    async def api_radar(guild_id: int, request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        """防衛レーダーの設定・シグナル・キュー・監査ログ（閲覧）。"""
        await guild_access(session, guild_id)
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        return {
            **radar_service.settings_snapshot(current),
            "signals": radar_signal_rows(current),
            "queue": [
                {
                    "id": item.id,
                    "user_id": item.user_id,
                    "score": item.score,
                    "band": item.band,
                    "status": item.status,
                    "action": item.action,
                    "signals": item.signals,
                    "created_at": item.created_at,
                }
                for item in await radar_service.list_queue(database, guild_id, limit=20)
            ],
            "audit": [
                {
                    "id": entry.id,
                    "action": entry.action,
                    "actor_id": entry.actor_id,
                    "actor_name": entry.actor_name,
                    "summary": entry.summary,
                    "changes": entry.changes,
                    "created_at": entry.created_at,
                }
                for entry in await radar_service.list_audit(database, guild_id, limit=15)
            ],
        }

    @app.put("/api/guilds/{guild_id}/radar")
    async def api_radar_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        """防衛レーダーの設定を JSON で保存する（画面と同じ検証・同じ監査ログ）。"""
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        fields: dict[str, Any] = {}
        try:
            for key in ("enabled", "shadow_mode"):
                if key in payload:
                    # 真偽値の解釈はサービス層（`coerce_bool`）に任せる（`"false"` を True にしない）。
                    fields[key] = payload[key]
            if "preset" in payload:
                fields["preset"] = radar_service.validate_preset(payload.get("preset"))
            for key in ("exempt_role_ids", "notify_role_ids"):
                if key in payload:
                    fields[key] = _require_int_list(payload.get(key), field_name=key)
            if "log_channel_id" in payload:
                fields["log_channel_id"] = payload.get("log_channel_id")
            if "grace_seconds" in payload:
                fields["grace_seconds"] = payload.get("grace_seconds")
            if "signal_weights" in payload:
                if not isinstance(payload["signal_weights"], dict):
                    raise ValueError("signal_weights はオブジェクトで指定してください。")
                fields["signal_weights"] = payload["signal_weights"]
            if "bands" in payload:
                if not isinstance(payload["bands"], dict):
                    raise ValueError("bands はオブジェクトで指定してください。")
                fields["bands"] = payload["bands"]
            if "category_caps" in payload:
                if not isinstance(payload["category_caps"], dict):
                    raise ValueError("category_caps はオブジェクトで指定してください。")
                fields["category_caps"] = payload["category_caps"]
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        revision = payload.get("revision")
        expected_revision: int | None = None
        if revision is not None:
            try:
                expected_revision = int(str(revision).strip())
            except (TypeError, ValueError) as error:
                raise HTTPException(status_code=400, detail="revision は整数で指定してください。") from error
        fields["updated_by"] = _to_int(session.user_id)
        fields["expected_revision"] = expected_revision if expected_revision is not None else current.revision
        try:
            saved, changes = await radar_service.update_settings(database, guild_id, **fields)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if changes:
            await radar_service.record_audit(
                database,
                guild_id,
                action="radar.settings.update",
                summary="防衛レーダーの設定を変更（API）",
                actor_id=_to_int(session.user_id),
                actor_name=session.name,
                changes=radar_service.describe_changes(changes),
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="radar.update",
                event_type="radar_admin_action",
                summary="防衛レーダーの設定を変更（API）",
                changes=radar_service.describe_changes(changes),
            )
        return {
            **radar_service.settings_snapshot(saved),
            "changes": radar_service.describe_changes(changes),
        }

    # ---------------------------------------------------------------------- api
    @app.get("/api/me")
    async def api_me(request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        # 保存済みの一覧ではなく、現在の権限で確認したギルドを返す。
        guilds = await current_guilds(session)
        return {
            "user_id": session.user_id,
            "name": session.name,
            "dev": session.dev,
            "csrf": session.csrf,
            "guilds": guilds,
        }

    @app.get("/api/status")
    async def api_status(session: Session = Depends(api_session)) -> dict[str, Any]:
        snapshot = bot_bridge.get_snapshot()
        return {
            "ready": bool(snapshot.get("ready")),
            "latency_ms": snapshot.get("latency_ms"),
            "uptime_seconds": bot_bridge.uptime_seconds(),
            "guild_count": len(snapshot.get("guilds") or []),
            "updated_at": snapshot.get("updated_at"),
        }

    @app.get("/api/guilds")
    async def api_guilds(request: Request, session: Session = Depends(api_session)) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for guild in await current_guilds(session):
            guild_id = _to_int(guild.get("id"))
            snapshot = bot_bridge.find_guild(guild_id) if guild_id is not None else None
            result.append(
                {
                    "id": guild.get("id"),
                    "name": (snapshot or {}).get("name") or guild.get("name"),
                    "icon": guild.get("icon"),
                    "bot_present": snapshot is not None,
                }
            )
        return result

    @app.get("/api/guilds/{guild_id}/settings")
    async def api_settings(guild_id: int, request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        await guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        ai_config = ai_moderation.AiConfig.from_env()
        ai_usage = await ai_moderation.get_usage(
            database, cycle=ai_moderation.cycle_key(reset_day=ai_config.cycle_reset_day), config=ai_config
        )
        return {
            "guild_id": current.guild_id,
            "preset": current.preset,
            "dry_run": current.dry_run,
            "log_channel_id": current.log_channel_id,
            "admin_role_ids": current.admin_role_ids,
            "exempt_role_ids": current.exempt_role_ids,
            "quarantine_role_id": current.quarantine_role_id,
            "overrides": current.overrides,
            "ephemeral_public_commands": current.ephemeral_public_commands,
            "ai_moderation_enabled": current.ai_moderation_enabled,
            "ai_dry_run": current.ai_dry_run,
            "ai_excluded_channel_ids": current.ai_excluded_channel_ids,
            "ai_gray_threshold": current.ai_gray_threshold,
            "ai_out_threshold": current.ai_out_threshold,
            "ai_gray_heat": current.ai_gray_heat,
            "ai_out_heat": current.ai_out_heat,
            "ai_out_action": current.ai_out_action,
            "ai_min_confidence": current.ai_min_confidence,
            "ai_usage": {
                "cycle": ai_usage.cycle_key,
                "estimated_usd": round(ai_usage.estimated_usd, 6),
                "reserved_usd": round(ai_usage.reserved_usd, 6),
                "budget_usd": ai_usage.budget_usd,
                "stopped": ai_usage.stopped,
                "ai_available": ai_config.enabled,
            },
            "updated_at": current.updated_at,
        }

    def settings_api_view(settings: guild_settings.GuildSettings) -> dict[str, Any]:
        """API の応答形（保存後の設定）。"""
        return {
            "guild_id": settings.guild_id,
            "preset": settings.preset,
            "dry_run": settings.dry_run,
            "log_channel_id": settings.log_channel_id,
            "admin_role_ids": settings.admin_role_ids,
            "exempt_role_ids": settings.exempt_role_ids,
            "quarantine_role_id": settings.quarantine_role_id,
            "overrides": settings.overrides,
            "ephemeral_public_commands": settings.ephemeral_public_commands,
            "ai_moderation_enabled": settings.ai_moderation_enabled,
            "ai_dry_run": settings.ai_dry_run,
            "ai_excluded_channel_ids": settings.ai_excluded_channel_ids,
            "ai_gray_threshold": settings.ai_gray_threshold,
            "ai_out_threshold": settings.ai_out_threshold,
            "ai_gray_heat": settings.ai_gray_heat,
            "ai_out_heat": settings.ai_out_heat,
            "ai_out_action": settings.ai_out_action,
            "ai_min_confidence": settings.ai_min_confidence,
        }

    @app.put("/api/guilds/{guild_id}/settings")
    async def api_settings_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        # JSON API では配列以外を受け付けない（文字列を 1 文字ずつ分解して保存しない）。
        for key in ("admin_role_ids", "exempt_role_ids", "ai_excluded_channel_ids"):
            if key in payload and not isinstance(payload[key], list | None):
                raise HTTPException(status_code=400, detail=f"{key} は配列で指定してください。")
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        # 厳しさ設定を変える送信では、画面の保存と同じく、旧プリセットの値のままで届いた
        # しきい値を上書きとして固定しない（設定を GET して PUT し直す使い方でプリセットが
        # 効かなくなるのを防ぐ）。入力し直した値だけを上書きとして残す。
        normalize_preset_thresholds(current, payload)
        # 並び順だけが違うロール指定は「変更なし」として捨てる（HTML の保存と同じ扱い）。
        # 認可（role_settings_changed）は数値に直した ID で比べるので、ここでも先に数値へ直す。
        # 直さずに比べると `["01"]` のような表記の違いで「変更」と読まれ、
        # 権限のない利用者が書き込みまで通ってしまう。
        dropped_unchanged_roles = False
        for key in ("admin_role_ids", "exempt_role_ids"):
            if key in payload:
                try:
                    # null も「空のリスト」として扱う（認可・保存の解釈にそろえる）。
                    parsed_role_ids = _require_int_list(payload[key], field_name="ロール")
                except ValueError as error:
                    raise HTTPException(status_code=400, detail=str(error)) from error
                payload[key] = parsed_role_ids
                if role_validation.ids_equal(parsed_role_ids, getattr(current, key)):
                    payload.pop(key)
                    dropped_unchanged_roles = True
        if dropped_unchanged_roles and not {key for key in payload if key != "csrf"}:
            # 並び順だけのロール指定で、ほかに変更がない。書き込まずに現在の設定を返す。
            return settings_api_view(current)
        # ドライラン OFF（隔離の実発動）を含め、付与系の設定はここで認可する。
        # 保存トランザクション内でも同じ状態で再確認する（下の dry_run_disable_authorized）。
        can_assign = role_validation.can_assign_role_hierarchy(guild, dev=session.dev)
        if role_settings_changed(current, payload) and not role_validation.can_change_role_settings(
            guild, dev=session.dev
        ):
            raise HTTPException(
                status_code=403,
                detail="ロールの設定変更には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。",
            )
        if quarantine_changed(current, payload) and not can_assign:
            raise HTTPException(
                status_code=403,
                detail="隔離ロールの変更は管理者（Administrator）だけが行えます。",
            )
        if role_validation.dry_run_disable_needs_admin(current, payload) and not can_assign:
            raise HTTPException(
                status_code=403,
                detail="お試し監視を OFF にするには管理者（Administrator）だけが行えます。",
            )
        try:
            ai_changed = ai_settings_changed(current, payload)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if ai_changed and not can_assign:
            raise HTTPException(
                status_code=403,
                detail="AI モデレーションの設定変更は管理者（Administrator）だけが行えます。",
            )
        try:
            updated = await apply_guild_settings(
                database,
                guild_id,
                payload,
                dry_run_disable_authorized=can_assign,
                ai_fields_authorized=set(AI_FORM_KEYS) if can_assign else set(),
                audit={
                    "actor": session.name,
                    "action": "settings.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": settings_snapshot(current),
                        "changes": {key: value for key, value in payload.items() if key != "csrf"},
                    },
                },
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return settings_api_view(updated)

    @app.get("/api/guilds/{guild_id}/welcome")
    async def api_welcome(guild_id: int, request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        await guild_access(session, guild_id)
        current = await welcome.get_settings(db(request), guild_id)
        return {
            "guild_id": current.guild_id,
            "channel_id": current.channel_id,
            "join_message": current.join_message,
            "leave_message": current.leave_message,
            "embed_title": current.embed_title,
            "embed_color": current.embed_color,
            "auto_role_ids": current.auto_role_ids,
            "enabled": current.enabled,
        }

    @app.put("/api/guilds/{guild_id}/welcome")
    async def api_welcome_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        current = await welcome.get_settings(database, guild_id)
        try:
            fields: dict[str, Any] = {}
            if "channel_id" in payload:
                fields["channel_id"] = _require_int(payload.get("channel_id"), field_name="通知チャンネル")
            for key in ("join_message", "leave_message", "embed_title"):
                if key in payload:
                    if not isinstance(payload[key], str):
                        raise ValueError(f"{key} は文字列で指定してください。")
                    fields[key] = payload[key]
            if "embed_color" in payload:
                fields["embed_color"] = payload["embed_color"]
            if "auto_role_ids" in payload:
                if not isinstance(payload["auto_role_ids"], list):
                    raise ValueError("auto_role_ids は配列で指定してください。")
                fields["auto_role_ids"] = _require_int_list(payload.get("auto_role_ids"), field_name="自動付与ロール")
            if "enabled" in payload:
                fields["enabled"] = welcome.strict_bool(payload["enabled"], field_name="enabled")
            # 並び順だけが違う送信は「変更なし」として捨てる（同時に入った変更を上書きしない）。
            if "auto_role_ids" in fields and role_validation.ids_equal(fields["auto_role_ids"], current.auto_role_ids):
                fields.pop("auto_role_ids")
            auto_roles = fields.get("auto_role_ids", current.auto_role_ids)
            auto_roles_changed = not role_validation.ids_equal(auto_roles, current.auto_role_ids)
            enabling = bool(fields.get("enabled", current.enabled)) and not current.enabled
            if (auto_roles_changed or (enabling and auto_roles)) and not role_validation.can_assign_role_hierarchy(
                guild, dev=session.dev
            ):
                raise HTTPException(
                    status_code=403,
                    detail="自動付与ロールの変更と、自動付与を有効にすることは管理者（Administrator）だけが行えます。",
                )
            if enabling and auto_roles:
                # 有効化するときは、送信された（変更後の）ロールで付与可能か検証し直す。
                # 未指定なら既存ロールの再検証になる。
                role_validation.validate_welcome_fields(
                    bot_bridge.find_guild(guild_id), {"auto_role_ids": list(auto_roles)}
                )
            role_validation.validate_welcome_fields(bot_bridge.find_guild(guild_id), fields, current=current)
            updated = await welcome.update_settings(
                database,
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "welcome.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {
                            "channel_id": current.channel_id,
                            "auto_role_ids": current.auto_role_ids,
                            "enabled": current.enabled,
                        },
                        "changes": {key: fields.get(key) for key in ("channel_id", "auto_role_ids", "enabled")},
                    },
                },
                # 表示・認可に使った自動付与ロールが、書き込みまでに変わっていないか確認する。
                expect_auto_role_ids=list(current.auto_role_ids),
                expect_enabled=current.enabled,
                **fields,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "guild_id": updated.guild_id,
            "join_message": updated.join_message,
            "leave_message": updated.leave_message,
            "embed_title": updated.embed_title,
            "embed_color": updated.embed_color,
            "enabled": updated.enabled,
        }

    @app.post("/api/guilds/{guild_id}/welcome/preview")
    async def api_welcome_preview(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        # プレビューは保存しない（本文を受け切ってから、表示用の権限確認だけ行う）。
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await guild_access(session, guild_id)
        message = str(payload.get("join_message") or payload.get("message") or "")
        if not message.strip():
            raise HTTPException(status_code=400, detail="プレビューするメッセージを入力してください。")
        try:
            welcome.validate_message(message)
            title = welcome.clean_embed_title(str(payload.get("embed_title") or welcome.DEFAULT_EMBED_TITLE))
            color = welcome.parse_color(payload.get("embed_color"))
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        values = {
            "user": str(payload.get("user") or "サンプルユーザー"),
            "mention": "@サンプルユーザー",
            "server": str(guild.get("name") or "サンプルサーバー"),
        }
        # 参加人数は `render()` の型（`int`）に合わせる。画面には `str(count)` で出る。
        return {
            "title": welcome.render(title, count=128, **values),
            "description": welcome.render(message, count=128, **values),
            "color": f"#{color:06X}" if color is not None else None,
        }

    @app.get("/api/guilds/{guild_id}/analytics")
    async def api_analytics(
        guild_id: int,
        request: Request,
        days: int = 30,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        await guild_access(session, guild_id)
        period = max(1, min(int(days or 30), 90))
        data = await analytics.summary(db(request), guild_id, days=period)
        data["status"] = {
            "ready": bool(bot_bridge.get_snapshot().get("ready")),
            "latency_ms": bot_bridge.get_snapshot().get("latency_ms"),
            "uptime_seconds": bot_bridge.uptime_seconds(),
        }
        return data

    @app.post("/api/guilds/{guild_id}/detections/{detection_id}/release")
    async def api_release(
        guild_id: int,
        detection_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        await write_guild_access(session, guild_id)
        detection = await detection_service.get(db(request), detection_id)
        if detection is None or detection.guild_id != guild_id:
            raise HTTPException(status_code=404, detail="検知ログが見つかりません。")
        released = await detection_service.release_and_reset_heat(
            db(request),
            detection_id,
            guild_id=guild_id,
            user_id=detection.user_id,
            released_by=_to_int(session.user_id) or 0,
            audit={
                "actor": session.name,
                "action": "detection.release",
                "detail": {"detection_id": detection_id, "user_id": detection.user_id, **audit_context(session)},
                "actor_id": session.user_id,
                "dev": session.dev,
            },
        )
        if not released:
            raise HTTPException(status_code=409, detail="この検知はすでに解除済みです。")
        # Web からは Discord のタイムアウト・隔離ロールを解除しない（Bot のボタンで解除する）。
        return {
            "detection_id": detection_id,
            "released": True,
            "discord_punishment_released": False,
            "note": "検知の解除と危険度のリセットのみ行いました。Discord 上のタイムアウト・隔離は、検知ログの「誤検知として解除」ボタンで解除できます（同じ人にもっと新しい検知があるときは自動では解除しません）。",
        }

    @app.get("/api/guilds/{guild_id}/audit-logs")
    async def api_audit(
        guild_id: int, request: Request, session: Session = Depends(api_session)
    ) -> list[dict[str, Any]]:
        await guild_access(session, guild_id)
        logs = await dashboard.list_logs(db(request), guild_id, limit=50)
        return [
            {
                "id": log.id,
                "guild_id": log.guild_id,
                "actor": log.actor,
                "actor_id": log.actor_id,
                "dev": log.dev,
                "action": log.action,
                "detail": log.detail,
                "created_at": log.created_at,
            }
            for log in logs
        ]

    # 画面のページを開いたときのエラーは、JSON をそのまま見せずに読める案内にする
    # （サーバー一覧が古い・権限を剥がされたあとにブックマークから開いた、などで起きる）。
    # `/api/...` は従来どおり JSON を返す（呼び出し側が `detail` を読むため）。
    ERROR_HEADINGS = {
        400: "入力内容を確認してください",
        403: "この操作をする権限がありません",
        404: "ページが見つかりません",
        409: "ほかの操作と重なりました",
        429: "リクエストが多すぎます",
    }

    def accepts_html(request: Request) -> bool:
        """ブラウザの画面として開かれたか（API の呼び出しかを分ける）。"""
        if request.url.path.startswith(("/api/", "/static/")):
            return False
        # fetch/axios の既定は `*/*` なので、それも画面として扱う（JSON を期待するのは `/api/`）。
        accept = request.headers.get("accept", "")
        return "application/json" not in accept or "text/html" in accept

    async def error_page(
        request: Request, *, status_code: int, detail: str, heading: str | None = None
    ) -> HTMLResponse:
        """エラーを、ブラウザで読める案内ページにする（JSON をそのまま見せない）。"""
        session = None
        try:
            session = await current_session(request)
        except HTTPException:
            # 未ログイン（＝セッションが無い）は想定内。トレースバックをログに出さない。
            session = None
        except Exception:  # noqa: BLE001 - 案内の表示をセッションの読み取りに依存させない
            logger.exception("エラー画面用のセッションを読めませんでした")
        context: dict[str, Any] = {
            "status_code": status_code,
            "heading": heading or ERROR_HEADINGS.get(status_code, "このページは表示できません"),
            "detail": detail,
            "session": session,
            "guild": None,
            "guilds": [],
            "csrf": session.csrf if session is not None else "",
            "presets": PRESETS,
            "stage_labels": STAGE_LABELS,
            "bot_status": bot_bridge.get_snapshot(),
            "uptime": bot_bridge.uptime_seconds(),
            "invite_url": build_invite_url(web_settings.client_id),
            "asset_version": version,
            "guild_icon_url": guild_icon_url,
            "avatar_url": avatar_url(session.user_id, session.avatar) if session is not None else None,
        }
        return templates.TemplateResponse(request=request, name="error.html", context=context, status_code=status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        """パスの ID が数字でない、など型の検証に失敗したときの応答。

        画面のページは読める案内（HTML）にし、`/api/...` は従来どおり 422 の JSON を返す。
        """
        if accepts_html(request):
            return await error_page(
                request,
                status_code=400,
                detail="URL の指定（サーバー ID など）を確認してください。ダッシュボードの一覧から開き直すと確実です。",
            )
        # `errors()` の `ctx` には `ValueError` などのオブジェクトが入るため、
        # そのまま JSON にすると 500 になる（FastAPI 既定と同じ `jsonable_encoder` を通す）。
        return JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)

    # `StarletteHTTPException` で登録する（FastAPI の `HTTPException` はその派生なので、
    # 存在しない URL の 404 も同じ案内になる）。
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 302:
            location = (exc.headers or {}).get("Location", "/login")
            return RedirectResponse(location, status_code=302)
        if exc.status_code >= 400 and accepts_html(request):
            return await error_page(
                request, status_code=exc.status_code, detail=str(exc.detail or "このページは表示できません。")
            )
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    return app
