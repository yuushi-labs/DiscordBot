"""Web ダッシュボードの共通ヘルパー（定数・表示整形・チャンネル検証・設定ペイロード変換）。

`web/app.py` から切り出した、FastAPI のアプリやリクエストに依存しない純粋な処理を置く。
ルート定義は `web/routes/`、アプリ生成は `web/app.py` を参照。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException, Request

from services import (
    bot_bridge,
    guild_settings,
    role_validation,
    settings_validation,
)
from services import (
    counters as counters_service,
)
from services.database import Database
from services.settings_validation import (
    require_id_list as _require_int_list,
)
from web.log import logger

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
    "ngword": "NGワード（一致した投稿）",
}

# Bot 招待 URL で求める権限（管理・荒らし対策・チケット・抽選などに必要なもの）。
# 管理者（Administrator）は要求しない。
# 公式サイト（moriq.tkit.fyi）の招待リンクと同じ値（1409571876086・20 権限）に揃える。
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
        1 << 24,  # MOVE_MEMBERS
        1 << 28,  # MANAGE_ROLES
        1 << 29,  # MANAGE_WEBHOOKS
        1 << 35,  # CREATE_PUBLIC_THREADS
        1 << 38,  # SEND_MESSAGES_IN_THREADS
        1 << 40,  # MODERATE_MEMBERS
    )
)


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

    既定ロール（@everyone）は新しくは選べないが、保存済みなら画面から外さない
    （見えないまま保存され続けるのを防ぐ）。名前はスナップショットにあれば使う。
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
    "event_categories": "追加で記録する種別",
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
COUNTER_LABELS = {
    "enabled": "統計カウンター",
    "interval_seconds": "更新間隔",
    "kind": "種類",
    "template": "テンプレート",
}
INVITE_LABELS = {
    "enabled": "招待トラッカー",
    "log_channel_id": "ログ通知チャンネル",
    "fake_days": "Fake 判定日数",
    "new_account_days": "新規アカウント日数",
}
EVENT_LABELS = {
    "enabled": "イベント募集",
    "reminder_minutes": "既定のリマインド（分前）",
    "timezone": "タイムゾーン",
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


# 監視から除外できるチャンネルの種別（詳細監査ログ。ボイス・ステージ・フォーラムも除外できる）。
EXCLUDABLE_CHANNEL_TYPES = frozenset(
    set(role_validation.TEXT_CHANNEL_TYPES) | {"voice", "stage_voice", "forum", "media"}
)


def excludable_channels(guild_id: int) -> list[dict[str, Any]]:
    """監視から除外するチャンネルの候補（テキスト・ボイスなど。カテゴリは除く）。"""
    return [
        item
        for item in _snapshot_channels(guild_id)
        if channel_id_of(item) is not None and str(item.get("type")) in EXCLUDABLE_CHANNEL_TYPES
    ]


def require_excludable_channel(guild_id: int, channel_id: int, *, label: str) -> dict[str, Any]:
    """保存の直前に、そのチャンネルがこのサーバーの除外できる種別（テキスト・ボイスなど）か確かめる。"""
    entry = _snapshot_channel(guild_id, channel_id)
    if entry is None:
        raise ValueError(f"{label}は、このサーバーのチャンネルから選んでください（一覧に無い ID は指定できません）。")
    if str(entry.get("type")) not in EXCLUDABLE_CHANNEL_TYPES:
        raise ValueError(f"{label}にはテキストチャンネルまたはボイスチャンネルを指定してください。")
    return entry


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


def counter_channels(guild_id: int) -> list[dict[str, Any]]:
    """統計カウンターに使えるチャンネル（ボイスを先頭に、種別ラベル付きで返す）。"""
    order = {"voice": 0, "stage_voice": 1, "text": 2, "news": 3, "forum": 4}
    items = [
        item
        for item in _snapshot_channels(guild_id)
        if str(item.get("type")) in counters_service.SUPPORTED_CHANNEL_TYPES and channel_id_of(item) is not None
    ]
    items.sort(key=lambda item: (order.get(str(item.get("type")), 9), str(item.get("name") or "")))
    return [
        {
            "id": channel_id_of(item),
            "name": str(item.get("name") or ""),
            "type": str(item.get("type")),
            "type_label": counters_service.CHANNEL_TYPE_LABELS.get(str(item.get("type")), "チャンネル"),
        }
        for item in items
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


JST = timezone(timedelta(hours=9))


def format_datetime(value: Any) -> str:
    """DB の ISO 8601 日時（UTC）を、読みやすい日本時間（JST）表記にする。

    `2026-12-19T07:09:00+00:00` → `2026-12-19 16:09 JST`。解釈できない値は
    元の文字列を返す（画面を壊さない）。
    """
    if value in (None, ""):
        return "—"
    text = str(value)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


DETECTION_RULE_LABELS: dict[str, str] = {
    "invite": "招待リンク",
    "link": "リンク",
    "everyone": "@everyone / @here",
    "mass_mention": "大量メンション",
    "mention_spam": "大量メンション",
    "emoji": "絵文字",
    "rapid": "連投",
    "rapid_post": "連投",
    "similar": "類似文の連投",
    "cross_spam": "クロス投稿",
    "ngword": "NGワード",
    "join_raid": "参加急増",
    "join_gate": "参加ゲート",
    "antibot:bot_add": "不正な Bot 追加",
    "none": "なし",
}
DETECTION_ACTION_LABELS: dict[str, str] = {
    "warn": "警告",
    "delete": "削除",
    "timeout": "タイムアウト",
    "kick": "キック",
    "ban": "BAN",
    "quarantine": "隔離",
    "log_only": "記録のみ",
    "extra_verify": "追加認証",
    "queue": "保留",
}


def detection_rule_label(rule: str) -> str:
    """検知ルールの内部キーを日本語にする（`rapid+link` のような組み合わせも分解する）。"""
    parts = [part for part in str(rule).split("+") if part]
    labels = []
    for part in parts:
        if part.startswith("antinuke:"):
            action = DETECTION_ACTION_LABELS.get(part.split(":", 1)[1], part.split(":", 1)[1])
            labels.append(f"Anti-Nuke（{action}）")
        else:
            labels.append(DETECTION_RULE_LABELS.get(part, part))
    return "＋".join(labels) or "なし"


def detection_action_label(action: str) -> str:
    """検知時の処置キーを日本語にする。"""
    return DETECTION_ACTION_LABELS.get(str(action), str(action))


# 防衛レーダー第 2 弾（共有ネットワーク）のキーも英語で保存している。画面には日本語名を出す。
NETWORK_CATEGORY_LABELS: dict[str, str] = {
    "raid_join": "参加急増（レイド）",
    "spam_burst": "連投スパム",
    "phishing_link": "フィッシングリンク",
    "ban_evasion_suspected": "BAN 回避の疑い",
}
NETWORK_SIGNAL_STATUS_LABELS: dict[str, str] = {
    "active": "有効",
    "retracted": "撤回",
    "disputed": "異議申立て中",
    "expired": "期限切れ",
}
NETWORK_APPEAL_STATUS_LABELS: dict[str, str] = {
    "pending": "保留（審査中）",
    "accepted": "容認",
    "rejected": "却下",
}
NETWORK_SEVERITY_LABELS: dict[int, str] = {1: "低", 2: "中", 3: "高"}
NETWORK_AUDIT_ACTION_LABELS: dict[str, str] = {
    "settings_updated": "共有ネットワーク設定の変更",
    "signal_published": "シグナル発信",
    "signal_retracted": "シグナル撤回",
    "appeal_submitted": "異議申立て",
    "appeal_accepted": "異議容認",
    "appeal_rejected": "異議却下",
}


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


# `_require_int` / `_require_int_list` / `_require_float` / `normalize_preset_thresholds` は
# `services/settings_validation.py` に集約した純粋関数を使う（Cog・保存層と同じ基準。
# 既存の名前はこのモジュールの import で互換のまま残す）。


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


async def apply_guild_settings(
    db: Database,
    guild_id: int,
    payload: dict[str, Any],
    *,
    audit: dict[str, Any] | None = None,
    dry_run_disable_authorized: bool = False,
    ai_fields_authorized: set[str] | None = None,
    expected_revision: str | None = None,
) -> guild_settings.GuildSettings:
    """設定画面・API の入力から `guild_settings.update_settings` を呼ぶ（検証込み）。

    純粋な入力検証・正規化は `services/settings_validation.py` に任せ（Cog・保存層と同じ基準）、
    ここでは DB と Bot のスナップショットを使ってロール・チャンネルの実在を確かめる。
    数値の上書きは部分更新として既存値に重ね、監査行は同じトランザクションで記録する。
    `dry_run_disable_authorized` は実行者が管理者と確認済みかを伝える（保存トランザクション内で再確認）。
    """
    fields = settings_validation.parse_guild_settings_payload(payload)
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
        expected_revision=expected_revision,
        **fields,
    )


# サーバーが返したエラー文言から、画面で強調する入力欄（`name`）を推測する。
# 権限不足など「入力欄に紐づかない」エラーは None を返す（上部のアラートだけを出す）。
_FIELD_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    ("ログチャンネル", "log_channel_id"),
    ("通知チャンネル", "channel_id"),
    ("退室メッセージ", "leave_message"),
    ("入室メッセージ", "join_message"),
    ("隔離ロール", "quarantine_role_id"),
    ("管理者・モデレーターロール", "admin_role_ids"),
    ("除外ロール", "exempt_role_ids"),
    ("自動付与ロール", "auto_role_ids"),
    ("AI 除外チャンネル", "ai_excluded_channel_ids"),
    ("除外チャンネル", "ai_excluded_channel_ids"),
    ("しきい値", "thresholds"),
    ("配点", "weights"),
    ("メッセージ", "join_message"),
    ("色", "embed_color"),
    ("タイトル", "embed_title"),
)


def field_from_error(message: str) -> str | None:
    """エラー文言から該当しそうな入力欄の `name` を返す（分からなければ None）。"""
    text = str(message or "")
    for hint, field in _FIELD_ERROR_HINTS:
        if hint in text:
            return field
    return None
