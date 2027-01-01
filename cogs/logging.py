"""詳細監査ログ（`logging`）: サーバー内の出来事を非公開ログチャンネルへ記録する。

- ギルドごとの明示 opt-in（既定 OFF）。設定されるまで DB 記録も送信もしない。
- ログ送信先は `@everyone` が閲覧できない非公開のテキストチャンネルだけを許可し、
  送信の直前にもう一度確認する（公開に変わっていたら送らずに警告する）。
- 削除・編集されたメッセージ本文は「本文の記録」を ON にしたときだけ扱い、
  OFF では投稿者・チャンネル・時刻・メッセージ ID などのメタ情報だけを残す。
- 送信はすべて `discord.AllowedMentions.none()`（本文や表示名によるメンション誤爆を防ぐ）。
- Discord の監査ログから実行者を特定するときは、対象・時刻・条件が厳密に一致した
  1 件だけを採用し、取得できない・一致しない場合は「不明（未特定）」にする。

判定・DB 操作は `services/logging.py` にあり、この Cog は Discord 側の
イベント受信・Embed の組み立て・コマンドだけを持つ（SPEC 9.12）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_toggle_state,
    private_log_channel_problem,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import logging as audit_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

UNKNOWN_ACTOR = "不明（未特定）"
# メッセージ削除・編集を拾う監査ログの取得上限（超えたら実行者は未特定にする）。
AUDIT_MEMBER_LEAVE_LIMIT = 50


_TRUE_VALUES = {"record", "on", "true", "t", "1", "yes", "y", "enable", "enabled", "記録する"}
_FALSE_VALUES = {"metadata", "off", "false", "f", "0", "no", "n", "disable", "disabled", "記録しない"}


def _record_content_enabled(value: object) -> bool:
    """`/logging content` の入力を厳密に真偽へ変換する。

    未知の値は False に倒さず `ValueError` にする（タイプミスで本文記録が黙って OFF にならないように）。
    """
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise ValueError("本文の記録は「記録する」または「記録しない」で指定してください。")


EVENT_TITLES: dict[str, str] = {
    "message_delete": "🗑️ メッセージ削除",
    "message_bulk_delete": "🗑️ メッセージ一括削除",
    "message_edit": "✏️ メッセージ編集",
    "member_join": "📥 メンバー参加",
    "member_leave": "📤 メンバー退出",
    "member_kick": "👢 メンバーをキック",
    "member_ban": "🔨 BAN",
    "member_unban": "🔓 BAN 解除",
    "member_timeout": "⏳ タイムアウト",
    "member_timeout_release": "⏳ タイムアウト解除",
    "member_roles": "🎭 ロール変更",
    "channel_create": "📁 チャンネル作成",
    "channel_delete": "📁 チャンネル削除",
    "channel_update": "📁 チャンネル変更",
    "role_create": "🛡️ ロール作成",
    "role_delete": "🛡️ ロール削除",
    "role_update": "🛡️ ロール変更",
    "settings_update": "⚙️ Bot 設定変更",
    "verify_success": "✅ 認証成功",
    "verify_partial": "✅ 認証（未認証ロールを外せず）",
    "verify_denied": "✅ 認証拒否",
    "verify_bulk_approve": "✅ 認証待ちの一括承認",
    "verify_bulk_reject": "✅ 認証待ちの一括却下",
    "level_reward_skipped": "🏆 レベル報酬ロールの付与スキップ",
    "level_admin_action": "🏆 レベル管理操作",
    "sticky_admin_action": "📌 スティッキー管理操作",
    "sticky_role_admin_action": "🎭 スティッキーロール管理操作",
    "sticky_role_restore": "🎭 スティッキーロール復元",
    "temp_role_admin_action": "⏳ 期限付きロール管理操作",
    "temp_role_granted": "⏳ 期限付きロール付与",
    "temp_role_revoked": "⏳ 期限付きロール剥離",
    "temp_role_expire_failed": "⏳ 期限付きロールの剥離失敗",
    "starboard_admin_action": "⭐ スターボード管理操作",
    "tag_admin_action": "🏷️ タグ管理操作",
    "giveaway_admin_action": "🎁 抽選管理操作",
    "event_admin_action": "📅 イベント募集の管理操作",
    "announce_admin_action": "📢 定期アナウンス管理操作",
    "announce_sent": "📢 定期アナウンスの投稿",
    "counter_admin_action": "📊 統計カウンター管理操作",
    "counter_error": "📊 統計カウンターの失敗・自動停止",
    "invite_admin_action": "📨 招待トラッカー管理操作",
    "antiraid_panic": "🚨 緊急ロックダウン",
    "antiraid_incident_settings": "🚨 パニック時の追加アクション設定",
    "ngword_admin_action": "🚫 NGワード管理操作",
    "ngword_detection": "🚫 NGワード検知",
    "autoresponder_admin_action": "💬 自動応答の管理操作",
    "autoresponder_reply": "💬 自動応答の返信",
    "autoresponder_dry_run": "💬 自動応答（ドライラン）",
    "antiraid_antinuke_settings": "🛡️ Anti-Nuke 追加トリガー設定",
    "antinuke_detection": "🚨 Anti-Nuke 検知",
    "voice_join": "🔊 ボイスチャンネルに参加",
    "voice_leave": "🔇 ボイスチャンネルから退出",
    "voice_move": "🔁 ボイスチャンネルを移動",
    "voice_state": "🎤 ボイスの状態を変更",
    "thread_create": "🧵 スレッド作成",
    "thread_delete": "🧵 スレッド削除",
    "thread_update": "🧵 スレッド変更",
    "emoji_create": "😀 絵文字作成",
    "emoji_delete": "😀 絵文字削除",
    "emoji_update": "😀 絵文字変更",
    "sticker_create": "🏷️ スタンプ作成",
    "sticker_delete": "🏷️ スタンプ削除",
    "sticker_update": "🏷️ スタンプ変更",
    "invite_create": "📨 招待を作成",
    "invite_delete": "📨 招待を削除",
    "member_nickname": "🏷️ ニックネーム変更",
    "scheduled_event_create": "📅 予定イベント作成",
    "scheduled_event_update": "📅 予定イベント変更",
    "scheduled_event_delete": "📅 予定イベント削除",
}

EVENT_COLORS: dict[str, discord.Color] = {
    "message_delete": discord.Color.dark_red(),
    "message_bulk_delete": discord.Color.dark_red(),
    "message_edit": discord.Color.orange(),
    "member_join": discord.Color.green(),
    "member_leave": discord.Color.dark_grey(),
    "member_kick": discord.Color.red(),
    "member_ban": discord.Color.dark_red(),
    "member_unban": discord.Color.green(),
    "member_timeout": discord.Color.orange(),
    "member_timeout_release": discord.Color.green(),
    "member_roles": discord.Color.orange(),
    "channel_create": discord.Color.blue(),
    "channel_delete": discord.Color.dark_red(),
    "channel_update": discord.Color.blue(),
    "role_create": discord.Color.blue(),
    "role_delete": discord.Color.dark_red(),
    "role_update": discord.Color.blue(),
    "settings_update": discord.Color.blurple(),
    "verify_success": discord.Color.green(),
    "verify_partial": discord.Color.orange(),
    "verify_denied": discord.Color.orange(),
    "verify_bulk_approve": discord.Color.blurple(),
    "verify_bulk_reject": discord.Color.blurple(),
    "level_reward_skipped": discord.Color.orange(),
    "level_admin_action": discord.Color.blurple(),
    "sticky_admin_action": discord.Color.blurple(),
    "sticky_role_admin_action": discord.Color.blurple(),
    "sticky_role_restore": discord.Color.green(),
    "temp_role_admin_action": discord.Color.blurple(),
    "temp_role_granted": discord.Color.green(),
    "temp_role_revoked": discord.Color.orange(),
    "temp_role_expire_failed": discord.Color.red(),
    "starboard_admin_action": discord.Color.gold(),
    "tag_admin_action": discord.Color.blurple(),
    "giveaway_admin_action": discord.Color.gold(),
    "event_admin_action": discord.Color.blurple(),
    "announce_admin_action": discord.Color.blurple(),
    "announce_sent": discord.Color.green(),
    "counter_admin_action": discord.Color.blurple(),
    "counter_error": discord.Color.orange(),
    "invite_admin_action": discord.Color.blurple(),
    "antiraid_panic": discord.Color.red(),
    "antiraid_incident_settings": discord.Color.blurple(),
    "ngword_admin_action": discord.Color.blurple(),
    "ngword_detection": discord.Color.orange(),
    "autoresponder_admin_action": discord.Color.blurple(),
    "autoresponder_reply": discord.Color.green(),
    "autoresponder_dry_run": discord.Color.greyple(),
    "antiraid_antinuke_settings": discord.Color.blurple(),
    "antinuke_detection": discord.Color.red(),
    "voice_join": discord.Color.green(),
    "voice_leave": discord.Color.dark_grey(),
    "voice_move": discord.Color.blurple(),
    "voice_state": discord.Color.blurple(),
    "thread_create": discord.Color.blue(),
    "thread_delete": discord.Color.dark_red(),
    "thread_update": discord.Color.blue(),
    "emoji_create": discord.Color.blue(),
    "emoji_delete": discord.Color.dark_red(),
    "emoji_update": discord.Color.blue(),
    "sticker_create": discord.Color.blue(),
    "sticker_delete": discord.Color.dark_red(),
    "sticker_update": discord.Color.blue(),
    "invite_create": discord.Color.blue(),
    "invite_delete": discord.Color.dark_red(),
    "member_nickname": discord.Color.orange(),
    "scheduled_event_create": discord.Color.blue(),
    "scheduled_event_update": discord.Color.blue(),
    "scheduled_event_delete": discord.Color.dark_red(),
}

DETAIL_LABELS: dict[str, str] = {
    "summary": "内容",
    "changes": "変更",
    "author": "投稿者",
    "attachments": "添付ファイル",
    "message_created_at": "メッセージ作成",
    "account_created_at": "アカウント作成",
    "member_count": "メンバー数",
    "roles_added": "付与したロール",
    "roles_removed": "外したロール",
    "skipped_roles": "スキップしたロール",
    "failed_roles": "付与に失敗したロール",
    "mode": "対象モード",
    "duration": "期間",
    "count": "件数",
    "trigger": "種別",
    "threshold": "しきい値（回）",
    "target": "対象",
    "permissions": "付与された権限",
    "before_content": "変更前の本文",
    "notice": "補足",
    "level": "レベル",
    "role": "ロール",
    "reason": "理由",
    "xp_before": "変更前の XP",
    "xp_after": "変更後の XP",
    "deleted": "削除件数",
    "channels": "対象チャンネル",
    "result": "結果",
    "error": "失敗理由",
    "matched": "一致したワード",
    "kind": "種類",
    "action": "処置",
    "dry_run": "お試し監視",
    "heat": "Heat",
    "rule_id": "ルール番号",
    "trigger_type": "トリガー種別",
    "code": "招待コード",
    "starts_at": "開始",
    "ends_at": "終了",
    "location": "場所",
    "status": "状態",
}

CONFIG_LABELS: dict[str, str] = {
    "enabled": "監査ログ",
    "log_channel_id": "ログ送信先",
    "excluded_channel_ids": "監視から除外するチャンネル",
    "record_content": "本文の記録",
    "event_categories": "追加で記録する種別",
    "retention_days": "保持日数",
}


def _mention_channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "未設定"


def _safe_text(value: Any) -> str:
    """ユーザー由来の文字列を Embed に出す前に無害化する（メンション・マークダウン）。"""
    text = discord.utils.escape_mentions(str(value))
    return discord.utils.escape_markdown(text)


def _format_config_value(key: str, value: Any) -> str:
    if key == "enabled":
        return "ON" if value else "OFF"
    if key == "record_content":
        return "ON" if value else "OFF"
    if key == "log_channel_id":
        return _mention_channel(value)
    if key == "retention_days":
        return f"{value} 日"
    if key == "excluded_channel_ids":
        return f"{len(value or [])} 件"
    if key == "event_categories":
        return audit_service.describe_event_categories(value or [])
    return _safe_text(value)


def _describe_change(key: str, values: dict[str, Any]) -> str:
    """設定変更 1 項目を監査ログ用の日本語にする（除外チャンネルは ID まで残す）。"""
    old, new = values.get("old"), values.get("new")
    if key == "excluded_channel_ids":
        old_ids = [int(item) for item in old or []]
        new_ids = [int(item) for item in new or []]
        added = [channel_id for channel_id in new_ids if channel_id not in old_ids]
        removed = [channel_id for channel_id in old_ids if channel_id not in new_ids]
        parts: list[str] = []
        if added:
            parts.append("追加 " + " ".join(f"<#{channel_id}>" for channel_id in added))
        if removed:
            parts.append("解除 " + " ".join(f"<#{channel_id}>" for channel_id in removed))
        return f"{' / '.join(parts) or '変更なし'}（{len(new_ids)} 件）"
    if key == "event_categories":
        old_cats = [str(item) for item in old or []]
        new_cats = [str(item) for item in new or []]
        added_cats = [item for item in new_cats if item not in old_cats]
        removed_cats = [item for item in old_cats if item not in new_cats]
        parts = []
        if added_cats:
            parts.append("記録を開始 " + audit_service.describe_event_categories(added_cats))
        if removed_cats:
            parts.append("記録を停止 " + audit_service.describe_event_categories(removed_cats))
        return f"{' / '.join(parts) or '変更なし'}（{len(new_cats)} 件）"
    return f"{CONFIG_LABELS.get(key, key)}: {_format_config_value(key, old)} → {_format_config_value(key, new)}"


def _actor_text(event: audit_service.LogEvent) -> str:
    if event.actor_id is not None:
        name = event.actor_name or "名前不明"
        return f"{_safe_text(name)} (`{event.actor_id}`)"
    note = event.detail.get("actor_note")
    if note:
        return f"{UNKNOWN_ACTOR}（{_safe_text(note)}）"
    return f"{UNKNOWN_ACTOR}（監査ログで特定できませんでした）"


def _summary_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "\n".join(_safe_text(item) for item in value) or "—"
    return _safe_text(value)


def event_embed(event: audit_service.LogEvent) -> discord.Embed:
    """監査イベント 1 件の Embed を組み立てる（メンションは常に無効化して送る）。"""
    embed = discord.Embed(
        title=EVENT_TITLES.get(event.event_type, "📝 監査イベント"),
        color=EVENT_COLORS.get(event.event_type, discord.Color.blurple()),
        timestamp=datetime.now(UTC),
    )
    field(embed, "実行者", _actor_text(event), inline=False)
    if event.target_name or event.target_id:
        target = _safe_text(event.target_name or "名前不明")
        if event.target_id:
            target = f"{target} (`{event.target_id}`)"
        field(embed, "対象", target, inline=True)
    if event.channel_id:
        field(embed, "チャンネル", _mention_channel(event.channel_id), inline=True)
    if event.message_id:
        field(embed, "メッセージ ID", str(event.message_id), inline=True)
    for key, value in event.detail.items():
        label = DETAIL_LABELS.get(key)
        if label is None or value in (None, "", []):
            continue
        field(embed, label, _summary_text(value), inline=key not in {"changes", "roles_added", "roles_removed"})
    if event.content is not None:
        field(embed, "本文", _safe_text(event.content), inline=False)
    return embed


def log_channel_problem(
    channel: Any,
    guild: discord.Guild,
    me: discord.Member | None = None,
) -> str | None:
    """ログ送信先として使えるチャンネルかを検証する（公開なら拒否）。

    `@everyone` が閲覧できるチャンネル（`view_channel` が許可されている）は、
    削除されたメッセージ本文などが漏れるため設定を拒否する。カテゴリの権限や
    チャンネル単位の上書きは `permissions_for()` が合成して判定する。
    判定の本体は `cogs.ui.private_log_channel_problem`（チケット・`/setup` と共通）。
    """
    return private_log_channel_problem(
        channel,
        guild,
        me,
        label="ログ送信先",
        leak_note="監査ログには削除・編集されたメッセージの情報が含まれるため、",
    )


# ボイス状態のうち変更を記録する項目（属性名, 表示ラベル）。
VOICE_STATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("self_mute", "マイクミュート"),
    ("self_deaf", "スピーカーミュート"),
    ("mute", "サーバーミュート"),
    ("deaf", "サーバー側スピーカーミュート"),
    ("self_stream", "画面共有"),
    ("self_video", "カメラ"),
)


def _on_off(value: object) -> str:
    return "ON" if value else "OFF"


def _voice_state_changes(before: Any, after: Any) -> list[str]:
    """ボイス状態の変化（マイク・スピーカー・画面共有など）を日本語の差分にする。"""
    changes: list[str] = []
    for attribute, label in VOICE_STATE_FIELDS:
        previous = bool(getattr(before, attribute, False))
        current = bool(getattr(after, attribute, False))
        if previous != current:
            changes.append(f"{label}: {_on_off(previous)} → {_on_off(current)}")
    return changes


def _role_entries(value: Any) -> list[tuple[str, str]]:
    """使用ロールを比較できるよう、安定したキー（ID）と表示名の並びにそろえる。

    同じ名前の別ロールに入れ替わった場合も取りこぼさないため、比較は名前ではなく ID で行う。
    """
    entries: list[tuple[str, str]] = []
    for role in value or []:
        name = str(getattr(role, "name", role))
        role_id = getattr(role, "id", None)
        entries.append((str(role_id) if role_id is not None else name, name))
    return sorted(entries)


def _role_display(entries: list[tuple[str, str]]) -> str:
    if not entries:
        return "全員"
    return "、".join(f"{name} (`{key}`)" if key != name else name for key, name in entries)


def _emoji_changes(before: Any, after: Any) -> list[str]:
    changes: list[str] = []
    if getattr(before, "name", None) != getattr(after, "name", None):
        changes.append(f"名前: {getattr(before, 'name', None)} → {getattr(after, 'name', None)}")
    before_roles = _role_entries(getattr(before, "roles", None))
    after_roles = _role_entries(getattr(after, "roles", None))
    if before_roles != after_roles:
        changes.append(f"使用できるロール: {_role_display(before_roles)} → {_role_display(after_roles)}")
    return changes


def _sticker_changes(before: Any, after: Any) -> list[str]:
    changes: list[str] = []
    if getattr(before, "name", None) != getattr(after, "name", None):
        changes.append(f"名前: {getattr(before, 'name', None)} → {getattr(after, 'name', None)}")
    if getattr(before, "emoji", None) != getattr(after, "emoji", None):
        changes.append(f"絵文字: {getattr(before, 'emoji', None)} → {getattr(after, 'emoji', None)}")
    if getattr(before, "description", None) != getattr(after, "description", None):
        # 説明文そのものは残さない（自由記述のため）。
        changes.append("説明を変更")
    return changes


def _discord_time(value: Any) -> str | None:
    """日時を Discord のタイムスタンプ表記にする（解釈できない値は None）。"""
    if value is None:
        return None
    timestamp = getattr(value, "timestamp", None)
    if not callable(timestamp):
        return None
    try:
        return f"<t:{int(timestamp())}:f>"
    except (TypeError, ValueError, OverflowError):
        return None


def _scheduled_event_detail(event: Any) -> dict[str, Any]:
    detail: dict[str, Any] = {}
    if starts_at := _discord_time(getattr(event, "start_time", None)):
        detail["starts_at"] = starts_at
    if ends_at := _discord_time(getattr(event, "end_time", None)):
        detail["ends_at"] = ends_at
    status = getattr(event, "status", None)
    if status is not None:
        detail["status"] = str(getattr(status, "name", status))
    location = getattr(event, "location", None)
    if location:
        detail["location"] = str(location)
    return detail


def _scheduled_event_changes(before: Any, after: Any) -> list[str]:
    changes: list[str] = []
    if getattr(before, "name", None) != getattr(after, "name", None):
        changes.append(f"名前: {getattr(before, 'name', None)} → {getattr(after, 'name', None)}")
    for attribute, label in (("start_time", "開始"), ("end_time", "終了")):
        previous = _discord_time(getattr(before, attribute, None))
        current = _discord_time(getattr(after, attribute, None))
        if previous != current:
            changes.append(f"{label}: {previous or 'なし'} → {current or 'なし'}")
    before_status, after_status = getattr(before, "status", None), getattr(after, "status", None)
    if before_status != after_status:
        changes.append(
            f"状態: {getattr(before_status, 'name', before_status)} → {getattr(after_status, 'name', after_status)}"
        )
    if getattr(before, "location", None) != getattr(after, "location", None):
        changes.append(
            f"場所: {getattr(before, 'location', None) or 'なし'} → {getattr(after, 'location', None) or 'なし'}"
        )
    if getattr(before, "description", None) != getattr(after, "description", None):
        changes.append("説明を変更")
    return changes


def _thread_kind_from_parent(parent: Any) -> str:
    parent_type = getattr(parent, "type", None)
    if str(getattr(parent_type, "name", parent_type)) in {"forum", "media"}:
        return "フォーラム投稿"
    return "スレッド"


def _raw_thread_snapshot(data: Any) -> tuple[str | None, list[str]]:
    """キャッシュに無いスレッドの raw 更新データから、分かる現在値だけを取り出す。"""
    if not isinstance(data, dict):
        return None, []
    raw_name = data.get("name")
    name = str(raw_name) if raw_name else None
    metadata = data.get("thread_metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    snapshot: list[str] = []
    if name:
        snapshot.append(f"名前: {name}")
    snapshot.append(f"アーカイブ: {_on_off(bool(metadata.get('archived', False)))}")
    if metadata.get("locked"):
        snapshot.append("ロック: ON")
    return name, snapshot


def _thread_changes(before: Any, after: Any) -> list[str]:
    changes: list[str] = []
    for attribute, label in (
        ("name", "名前"),
        ("archived", "アーカイブ"),
        ("locked", "ロック"),
        ("slowmode_delay", "低速モード"),
        ("auto_archive_duration", "自動アーカイブ期間"),
        ("pinned", "ピン留め"),
    ):
        previous = getattr(before, attribute, None)
        current = getattr(after, attribute, None)
        if previous != current:
            if isinstance(previous, bool) or isinstance(current, bool):
                changes.append(f"{label}: {_on_off(previous)} → {_on_off(current)}")
            else:
                changes.append(f"{label}: {previous} → {current}")
    return changes


class AuditLogging(commands.Cog):
    """詳細監査ログの記録と設定。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 送信（HTTP）と設定変更（とくに OFF）をギルドごとに直列化する。
        # 送信直前に設定を読み直しても、読み取りと送信の間に OFF が確定すると
        # 古い ON で送ってしまうため、同じロックで排他する。
        self._locks: dict[int, asyncio.Lock] = {}

    def _guild_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[guild_id] = lock
        return lock

    async def cog_load(self) -> None:
        # Cog の再ロード（READY が再発火しない）でもクリーンアップを開始できるようにする。
        # 未接続のときは on_ready から開始する（テストでは動かさない）。
        if self.bot.is_ready() and not self.cleanup_loop.is_running():
            self.cleanup_loop.start()

    async def cog_unload(self) -> None:
        if self.cleanup_loop.is_running():
            self.cleanup_loop.cancel()

    # -- 定期クリーンアップ ---------------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.cleanup_loop.is_running():
            self.cleanup_loop.start()

    @tasks.loop(hours=1)
    async def cleanup_loop(self) -> None:
        try:
            deleted = await audit_service.cleanup_expired(self.bot.db)
        except Exception:
            logger.exception("監査ログの期限切れ削除に失敗しました")
            return
        if deleted:
            logger.info("保持期限を過ぎた監査ログを %s 件削除しました", deleted)

    @cleanup_loop.before_loop
    async def before_cleanup_loop(self) -> None:
        await self.bot.wait_until_ready()

    # -- 記録と送信 -----------------------------------------------------------
    async def _active_config(self, guild: discord.Guild | None) -> audit_service.LoggingConfig | None:
        if guild is None or guild.unavailable:
            return None
        config = await audit_service.get_config(self.bot.db, guild.id)
        if not config.enabled or config.log_channel_id is None:
            return None
        return config

    async def _emit(
        self,
        guild: discord.Guild,
        config: audit_service.LoggingConfig,
        event: audit_service.LogEvent,
        *,
        deliver: bool = True,
        allow_disabled: bool = False,
    ) -> None:
        """イベントを保存し、設定が ON ならログチャンネルへ送る。

        保存可否と本文の扱いは `record_event()` が書き込みトランザクション内の最新設定で
        判断し、送信も直前に読み直した設定で行う（取得後に OFF にされても送らない）。
        """
        try:
            await audit_service.record_event(self.bot.db, config, event, allow_disabled=allow_disabled)
        except Exception:
            logger.exception("監査ログの保存に失敗しました guild=%s type=%s", guild.id, event.event_type)
        if not deliver:
            return
        async with self._guild_lock(guild.id):
            try:
                live = await audit_service.get_config(self.bot.db, guild.id)
            except Exception:
                logger.exception("監査ログの設定を読み直せませんでした guild=%s", guild.id)
                return
            if not live.enabled or live.log_channel_id is None:
                return
            category = audit_service.event_category(event.event_type)
            if category is not None and not live.category_enabled(category):
                # 実行者照合の待ち中に種別が OFF にされていたら送信しない。
                return
            channel = guild.get_channel(live.log_channel_id)
            if channel is None:
                await self._warn(
                    guild,
                    live,
                    f"ログ送信先 <#{live.log_channel_id}> が見つかりません（削除された可能性があります）。"
                    "監査ログの送信を停止しました。",
                )
                return
            # 注意: ここでの公開判定は Bot が保持している権限情報で行う。Discord 側で
            # 公開に変更してから Gateway が権限変更を届けるまでの短い間は、古い状態を見る。
            problem = log_channel_problem(channel, guild, guild.me)
            if problem is not None or not isinstance(channel, discord.TextChannel):
                await self._warn(guild, live, problem or "ログ送信先がテキストチャンネルではありません。")
                return
            safe_event = audit_service.redact_event(event, record_content=live.record_content)
            try:
                await channel.send(
                    embed=event_embed(safe_event),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                logger.warning("監査ログの送信に失敗しました guild=%s channel=%s", guild.id, channel.id)

    async def _warn(
        self,
        guild: discord.Guild,
        config: audit_service.LoggingConfig,
        reason: str,
    ) -> None:
        """公開チャンネル等で送信を止めたことを記録し、必要なときだけオーナーへ知らせる。"""
        logger.warning("監査ログの送信を停止しました guild=%s: %s", guild.id, reason)
        try:
            notify = await audit_service.set_warning(self.bot.db, guild.id, reason)
        except Exception:
            logger.exception("監査ログの警告を保存できませんでした guild=%s", guild.id)
            return
        if not notify:
            return
        owner: discord.User | discord.Member | None = guild.owner
        if owner is None:
            if guild.owner_id is None:
                return
            try:
                owner = await self.bot.fetch_user(guild.owner_id)
            except (discord.HTTPException, discord.NotFound):
                return
        embed = warning_embed(
            "⚠️ 詳細監査ログの送信を停止しました",
            f"サーバー「{_safe_text(guild.name)}」で、監査ログの送信先を安全に使えません。\n\n"
            f"{reason}\n\n"
            "`/logging channel` で `@everyone` が閲覧できない非公開チャンネルを設定し直してください。",
        )
        try:
            await owner.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            logger.info("監査ログの警告 DM を送れませんでした guild=%s", guild.id)

    # -- 監査ログ（実行者） ---------------------------------------------------
    async def _audit_candidates(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction | None = None,
        *,
        limit: int = 10,
        require_change: str | None = None,
        happened_at: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """`guild.audit_logs()` を読み、判定用の辞書にそろえる。

        照合に使う時間窓（`happened_at` ±許容差）より古い項目に達したら読み取りを止める。
        戻り値の 2 つ目は「窓内を読み切れたか」。取得上限に先に達した場合は `False` で、
        見えていない候補が同じ条件で一致し得るため実行者は未特定にする。
        """
        moment = happened_at or datetime.now(UTC)
        cutoff = moment - timedelta(seconds=audit_service.AUDIT_ACTOR_TOLERANCE_SECONDS)
        candidates: list[dict[str, Any]] = []
        seen = 0
        complete = True
        try:
            params: dict[str, Any] = {"limit": limit}
            if action is not None:
                params["action"] = action
            async for entry in guild.audit_logs(**params):
                seen += 1
                if entry.created_at < cutoff:
                    # これより古い項目は照合の窓外。窓内はここまでで読み切れている。
                    break
                if require_change is not None:
                    # `entry.changes`（AuditLogChanges）は反復できない。差分の項目名は
                    # `entry.before` / `entry.after`（AuditLogDiff）から集める。
                    names = {name for name, _ in entry.before} | {name for name, _ in entry.after}
                    if require_change not in names:
                        continue
                target = entry.target
                code: str | None = None
                if entry.action in (
                    discord.AuditLogAction.invite_create,
                    discord.AuditLogAction.invite_update,
                    discord.AuditLogAction.invite_delete,
                ):
                    # 招待は対象 ID を持たないため、招待コードで照合する。
                    raw_code = getattr(target, "code", None) or getattr(entry.extra, "code", None)
                    if raw_code is not None:
                        code = str(raw_code)
                candidates.append(
                    {
                        "action": entry.action.name,
                        "target_id": getattr(target, "id", None),
                        "code": code,
                        "created_at": entry.created_at.isoformat(),
                        "user_id": entry.user_id,
                        "user_name": str(entry.user) if entry.user else None,
                        "count": getattr(entry.extra, "count", None),
                    }
                )
                if seen >= limit:
                    # 窓内にまだ候補があり得る（取得上限に達した）。
                    complete = False
                    break
        except (discord.Forbidden, discord.HTTPException):
            logger.info("監査ログを取得できませんでした guild=%s action=%s", guild.id, action)
            return [], False
        except Exception:
            # 想定外の形の監査ログでイベント自体を落とさない（実行者だけ未特定にする）。
            logger.exception("監査ログの解析に失敗しました guild=%s action=%s", guild.id, action)
            return [], False
        return candidates, complete

    async def _resolve_actor(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int | None,
        *,
        code: str | None = None,
        require_change: str | None = None,
        count: int | None = None,
        happened_at: datetime | None = None,
    ) -> audit_service.ActorResolution:
        """監査ログから実行者を 1 人に絞る（絞れない理由があれば `note` に残す）。"""
        moment = happened_at or datetime.now(UTC)
        candidates, complete = await self._audit_candidates(
            guild, action, require_change=require_change, happened_at=moment
        )
        return audit_service.resolve_audit_actor(
            candidates,
            action=action.name,
            target_id=target_id,
            code=code,
            happened_at=moment,
            count=count,
            complete=complete,
        )

    async def _audit_actor(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int | None,
        *,
        code: str | None = None,
        require_change: str | None = None,
        count: int | None = None,
        happened_at: datetime | None = None,
    ) -> tuple[int | None, str | None]:
        """厳密に一致した 1 件だけを実行者として返す（推測しない）。"""
        resolution = await self._resolve_actor(
            guild,
            action,
            target_id,
            code=code,
            require_change=require_change,
            count=count,
            happened_at=happened_at,
        )
        return resolution.actor_id, resolution.actor_name

    async def _category_config(self, guild: discord.Guild | None, category: str) -> audit_service.LoggingConfig | None:
        """本体が ON で、追加イベントの種別も ON のときだけ設定を返す。"""
        config = await self._active_config(guild)
        if config is None or not config.category_enabled(category):
            return None
        return config

    async def _overwrite_actor(
        self,
        guild: discord.Guild,
        channel_id: int,
        happened_at: datetime,
    ) -> tuple[int | None, str | None]:
        """チャンネルの権限上書き変更の実行者（追加・変更・削除の監査種別をまとめる）。"""
        found: list[tuple[int | None, str | None]] = []
        for action in (
            discord.AuditLogAction.overwrite_create,
            discord.AuditLogAction.overwrite_update,
            discord.AuditLogAction.overwrite_delete,
        ):
            actor = await self._audit_actor(guild, action, channel_id, happened_at=happened_at)
            if actor[0] is not None:
                found.append(actor)
        actors = {actor[0] for actor in found}
        if len(actors) == 1:
            return found[0]
        return None, None

    # -- メッセージ -----------------------------------------------------------
    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """削除を監視する（キャッシュ外＝再起動前の投稿も記録する）。"""
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        config = await self._active_config(guild)
        if guild is None or config is None or not config.monitors_channel(payload.channel_id):
            return
        cached = payload.cached_message
        if cached is not None and cached.author.bot:
            return
        detail: dict[str, Any] = {}
        content: str | None = None
        if cached is not None:
            author = cached.author
            detail["author"] = f"{author} (`{author.id}`)"
            detail["message_created_at"] = cached.created_at.isoformat()
            if cached.attachments:
                detail["attachments"] = f"{len(cached.attachments)} 件"
            content = cached.content or None
        else:
            detail["notice"] = "Bot の再起動前の投稿でキャッシュに無いため、投稿者と本文は取得できませんでした。"
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="message_delete",
                channel_id=payload.channel_id,
                message_id=payload.message_id,
                content=content,
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        moment = datetime.now(UTC)
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        config = await self._active_config(guild)
        if guild is None or config is None or not config.monitors_channel(payload.channel_id):
            return
        message_ids = payload.message_ids
        if not message_ids:
            return
        cached = payload.cached_messages
        # キャッシュにある全件が Bot の投稿なら記録しない（一部でも人なら記録する）。
        if cached and len(cached) == len(message_ids) and all(message.author.bot for message in cached):
            return
        actor_id, actor_name = await self._audit_actor(
            guild,
            discord.AuditLogAction.message_bulk_delete,
            payload.channel_id,
            count=len(message_ids),
            happened_at=moment,
        )
        detail: dict[str, Any] = {"count": f"{len(message_ids)} 件"}
        missing = len(message_ids) - len(cached)
        if missing > 0:
            detail["notice"] = f"{missing} 件は Bot のキャッシュに無いため、投稿者は確認できませんでした。"
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="message_bulk_delete",
                actor_id=actor_id,
                actor_name=actor_name,
                channel_id=payload.channel_id,
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        data = payload.data
        if "content" not in data:
            # 埋め込み・ピン留めなどの更新はメッセージ編集として扱わない。
            return
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        config = await self._active_config(guild)
        if guild is None or config is None or not config.monitors_channel(payload.channel_id):
            return
        cached = payload.cached_message
        new_content = data.get("content") or None
        detail: dict[str, Any] = {}
        actor_id: int | None = None
        actor_name: str | None = None
        if cached is not None:
            if cached.author.bot:
                return
            if (cached.content or None) == new_content:
                return
            actor_id, actor_name = cached.author.id, str(cached.author)
            if cached.content:
                detail["before_content"] = cached.content
        else:
            detail["notice"] = (
                "Bot の再起動前の投稿でキャッシュに無いため、変更前の本文と投稿者は取得できませんでした。"
            )
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="message_edit",
                actor_id=actor_id,
                actor_name=actor_name,
                channel_id=payload.channel_id,
                message_id=payload.message_id,
                content=new_content,
                detail=detail,
            ),
        )

    # -- メンバー -------------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        config = await self._active_config(member.guild)
        if config is None or member.bot:
            return
        await self._emit(
            member.guild,
            config,
            audit_service.LogEvent(
                event_type="member_join",
                actor_id=member.id,
                actor_name=str(member),
                target_id=member.id,
                target_name=str(member),
                detail={
                    "account_created_at": member.created_at.isoformat(),
                    "member_count": member.guild.member_count,
                },
            ),
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        moment = datetime.now(UTC)
        guild = member.guild
        config = await self._active_config(guild)
        if config is None or member.bot:
            return
        # キック・BAN かどうかは監査ログの一致で判断する（分類は services 側）。
        candidates, complete = await self._audit_candidates(guild, limit=AUDIT_MEMBER_LEAVE_LIMIT, happened_at=moment)
        decision = audit_service.classify_member_leave(
            candidates, target_id=member.id, happened_at=moment, complete=complete
        )
        if decision.kind == "ban":
            # on_member_ban が記録するので重複させない。
            return
        if decision.kind == "kick":
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="member_kick",
                    actor_id=decision.actor_id,
                    actor_name=decision.actor_name,
                    target_id=member.id,
                    target_name=str(member),
                ),
            )
            return
        detail: dict[str, Any] = {}
        if not decision.verified:
            detail["notice"] = "監査ログを確認できなかったため、キックかどうかは分かりません。"
        # 退出そのものは本人の操作とは限らない（キックの可能性がある）ため実行者は未特定にする。
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="member_leave",
                target_id=member.id,
                target_name=str(member),
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(guild, discord.AuditLogAction.ban, user.id, happened_at=moment)
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="member_ban",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=user.id,
                target_name=str(user),
            ),
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(guild, discord.AuditLogAction.unban, user.id, happened_at=moment)
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="member_unban",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=user.id,
                target_name=str(user),
            ),
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(after.guild)
        if config is None or after.bot:
            return
        guild = after.guild
        if before.timed_out_until != after.timed_out_until:
            # `timed_out_until` は discord.py が `communication_disabled_until` を変換した名前。
            actor_id, actor_name = await self._audit_actor(
                guild,
                discord.AuditLogAction.member_update,
                after.id,
                require_change="timed_out_until",
                happened_at=moment,
            )
            until = after.timed_out_until
            if until is not None:
                await self._emit(
                    guild,
                    config,
                    audit_service.LogEvent(
                        event_type="member_timeout",
                        actor_id=actor_id,
                        actor_name=actor_name,
                        target_id=after.id,
                        target_name=str(after),
                        detail={"duration": f"<t:{int(until.timestamp())}:f> まで"},
                    ),
                )
            else:
                await self._emit(
                    guild,
                    config,
                    audit_service.LogEvent(
                        event_type="member_timeout_release",
                        actor_id=actor_id,
                        actor_name=actor_name,
                        target_id=after.id,
                        target_name=str(after),
                    ),
                )
        if set(after.roles) != set(before.roles):
            added = [role for role in after.roles if role not in before.roles]
            removed = [role for role in before.roles if role not in after.roles]
            # ロールの増減は `member_role_update` の `roles` 差分として現れる。
            actor_id, actor_name = await self._audit_actor(
                guild,
                discord.AuditLogAction.member_role_update,
                after.id,
                require_change="roles",
                happened_at=moment,
            )
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="member_roles",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=after.id,
                    target_name=str(after),
                    detail={
                        "roles_added": [role.name for role in added] or None,
                        "roles_removed": [role.name for role in removed] or None,
                    },
                ),
            )
        if getattr(before, "nick", None) != getattr(after, "nick", None) and config.category_enabled("nickname"):
            resolution = await self._resolve_actor(
                guild,
                discord.AuditLogAction.member_update,
                after.id,
                require_change="nick",
                happened_at=moment,
            )
            detail: dict[str, Any] = {
                "changes": [
                    f"ニックネーム: {getattr(before, 'nick', None) or '（なし）'} → "
                    f"{getattr(after, 'nick', None) or '（なし）'}"
                ]
            }
            if resolution.note:
                detail["actor_note"] = resolution.note
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="member_nickname",
                    actor_id=resolution.actor_id,
                    actor_name=resolution.actor_name,
                    target_id=after.id,
                    target_name=str(after),
                    detail=detail,
                ),
            )

    # -- チャンネル・ロール ---------------------------------------------------
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(channel.guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(
            channel.guild, discord.AuditLogAction.channel_create, channel.id, happened_at=moment
        )
        await self._emit(
            channel.guild,
            config,
            audit_service.LogEvent(
                event_type="channel_create",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=channel.id,
                target_name=channel.name,
                channel_id=channel.id,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(channel.guild)
        if config is None or not config.monitors_channel(channel.id):
            return
        actor_id, actor_name = await self._audit_actor(
            channel.guild, discord.AuditLogAction.channel_delete, channel.id, happened_at=moment
        )
        await self._emit(
            channel.guild,
            config,
            audit_service.LogEvent(
                event_type="channel_delete",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=channel.id,
                target_name=channel.name,
                channel_id=channel.id,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(after.guild)
        if config is None or not config.monitors_channel(after.id):
            return
        changes: list[str] = []
        for attribute, label in (
            ("name", "名前"),
            ("topic", "トピック"),
            ("nsfw", "NSFW"),
            ("slowmode_delay", "低速モード"),
            ("bitrate", "ビットレート"),
            ("user_limit", "人数上限"),
        ):
            previous = getattr(before, attribute, None)
            current = getattr(after, attribute, None)
            if previous != current:
                changes.append(f"{label}: {previous} → {current}")
        basic_changed = bool(changes)
        overwrites_changed = getattr(before, "overwrites", None) != getattr(after, "overwrites", None)
        if overwrites_changed:
            changes.append("権限の上書きを変更")
        if not changes:
            return
        # 権限上書きの変更は `channel_update` ではなく `overwrite_*` に記録される。
        # 両方が同時に変わった場合は、実行者が一致したときだけ記載する（別操作を取り違えない）。
        actor_id: int | None = None
        actor_name: str | None = None
        if basic_changed:
            actor_id, actor_name = await self._audit_actor(
                after.guild, discord.AuditLogAction.channel_update, after.id, happened_at=moment
            )
        if overwrites_changed:
            overwrite_actor = await self._overwrite_actor(after.guild, after.id, moment)
            if not basic_changed:
                actor_id, actor_name = overwrite_actor
            elif overwrite_actor[0] is None or overwrite_actor[0] != actor_id:
                actor_id, actor_name = None, None
        await self._emit(
            after.guild,
            config,
            audit_service.LogEvent(
                event_type="channel_update",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=after.id,
                target_name=after.name,
                channel_id=after.id,
                detail={"changes": changes},
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(role.guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(
            role.guild, discord.AuditLogAction.role_create, role.id, happened_at=moment
        )
        await self._emit(
            role.guild,
            config,
            audit_service.LogEvent(
                event_type="role_create",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=role.id,
                target_name=role.name,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(role.guild)
        if config is None:
            return
        actor_id, actor_name = await self._audit_actor(
            role.guild, discord.AuditLogAction.role_delete, role.id, happened_at=moment
        )
        await self._emit(
            role.guild,
            config,
            audit_service.LogEvent(
                event_type="role_delete",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=role.id,
                target_name=role.name,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        moment = datetime.now(UTC)
        config = await self._active_config(after.guild)
        if config is None:
            return
        changes: list[str] = []
        if before.name != after.name:
            changes.append(f"名前: {before.name} → {after.name}")
        if before.colour != after.colour:
            changes.append(f"色: {before.colour} → {after.colour}")
        if before.permissions.value != after.permissions.value:
            changes.append("権限を変更")
        if before.hoist != after.hoist:
            changes.append(f"メンバー一覧での表示: {before.hoist} → {after.hoist}")
        if before.mentionable != after.mentionable:
            changes.append(f"メンション可否: {before.mentionable} → {after.mentionable}")
        if not changes:
            return
        actor_id, actor_name = await self._audit_actor(
            after.guild, discord.AuditLogAction.role_update, after.id, happened_at=moment
        )
        await self._emit(
            after.guild,
            config,
            audit_service.LogEvent(
                event_type="role_update",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=after.id,
                target_name=after.name,
                detail={"changes": changes},
            ),
        )

    # -- ボイス ---------------------------------------------------------------
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """VC の入退室・移動・マイク／スピーカー／画面共有の変化を記録する（追加種別 `voice`）。"""
        if member.bot:
            return
        guild = member.guild
        config = await self._category_config(guild, "voice")
        if config is None:
            return
        before_channel = getattr(before, "channel", None)
        after_channel = getattr(after, "channel", None)
        involved = [channel.id for channel in (before_channel, after_channel) if channel is not None]
        # 両方とも除外・ログ送信先なら記録しない（片方でも監視対象なら記録する）。
        if not any(config.monitors_channel(channel_id) for channel_id in involved):
            return
        moment = datetime.now(UTC)
        if before_channel is None and after_channel is not None:
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="voice_join",
                    actor_id=member.id,
                    actor_name=str(member),
                    target_id=member.id,
                    target_name=str(member),
                    channel_id=after_channel.id,
                ),
            )
            return
        if before_channel is not None and after_channel is None:
            # 本人の退出とモデレーターによる強制切断（member_disconnect）は同じ形で届き、
            # member_disconnect の監査ログは対象メンバーの ID を持たないため、推測しない。
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="voice_leave",
                    target_id=member.id,
                    target_name=str(member),
                    channel_id=before_channel.id,
                    detail={
                        "actor_note": "本人の退出かモデレーターによる強制切断かを区別できないため、実行者は特定していません。"
                    },
                ),
            )
            return
        if before_channel is None and after_channel is None:
            return
        assert before_channel is not None and after_channel is not None
        changes = _voice_state_changes(before, after)
        moved = before_channel.id != after_channel.id
        if not moved and not changes:
            return
        event_changes: list[str] = []
        if moved:
            event_changes.append(f"移動: {before_channel.name} → {after_channel.name}")
        event_changes.extend(changes)
        detail: dict[str, Any] = {"changes": event_changes}
        # マイク・画面共有などの本人の状態変更は本人の操作。移動はモデレーターの操作のことがあり、
        # `member_move` の監査ログは対象メンバーの ID を持たない集約エントリで本人の移動と区別できない
        # ため、移動の実行者は推測せず未特定にする。サーバー側ミュート等は監査ログの一致を確認する。
        actor_id: int | None = member.id
        actor_name: str | None = str(member)
        if moved:
            actor_id, actor_name = None, None
            detail["actor_note"] = "本人の移動かモデレーターによる移動かを区別できないため、実行者は特定していません。"
        server_mute_changed = bool(getattr(before, "mute", False)) != bool(getattr(after, "mute", False))
        server_deaf_changed = bool(getattr(before, "deaf", False)) != bool(getattr(after, "deaf", False))
        if server_mute_changed or server_deaf_changed:
            resolution = await self._resolve_actor(
                guild,
                discord.AuditLogAction.member_update,
                member.id,
                require_change="mute" if server_mute_changed else "deaf",
                happened_at=moment,
            )
            if resolution.actor_id is not None:
                actor_id, actor_name = resolution.actor_id, resolution.actor_name
                # サーバー側ミュートの実行者が特定できたので、移動の不明の注記は残さない。
                detail.pop("actor_note", None)
            else:
                actor_id, actor_name = None, None
                if resolution.note:
                    detail["actor_note"] = resolution.note
                elif not moved:
                    detail["actor_note"] = (
                        "サーバー側のミュート操作を記録した監査ログと一致しなかったため、実行者を特定できませんでした。"
                    )
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="voice_move" if moved else "voice_state",
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=member.id,
                target_name=str(member),
                channel_id=after_channel.id,
                detail=detail,
            ),
        )

    # -- スレッド・フォーラム -------------------------------------------------
    def _thread_monitored_ids(
        self, config: audit_service.LoggingConfig, thread_id: int | None, parent_id: int | None
    ) -> bool:
        """スレッドの親チャンネルとスレッド自体が両方とも監視対象かを確かめる。"""
        if parent_id is not None and not config.monitors_channel(parent_id):
            return False
        return thread_id is not None and config.monitors_channel(thread_id)

    def _thread_monitored(self, config: audit_service.LoggingConfig, thread: Any) -> bool:
        return self._thread_monitored_ids(config, getattr(thread, "id", None), getattr(thread, "parent_id", None))

    def _thread_kind(self, thread: Any) -> str:
        return _thread_kind_from_parent(getattr(thread, "parent", None))

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        guild = thread.guild
        config = await self._category_config(guild, "thread")
        if config is None or not self._thread_monitored(config, thread):
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.thread_create, thread.id, happened_at=moment
        )
        detail: dict[str, Any] = {"kind": self._thread_kind(thread)}
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="thread_create",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=thread.id,
                target_name=thread.name,
                channel_id=getattr(thread, "parent_id", None),
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread) -> None:
        guild = thread.guild
        config = await self._category_config(guild, "thread")
        if config is None or not self._thread_monitored(config, thread):
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.thread_delete, thread.id, happened_at=moment
        )
        detail: dict[str, Any] = {"kind": self._thread_kind(thread)}
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="thread_delete",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=thread.id,
                target_name=thread.name,
                channel_id=getattr(thread, "parent_id", None),
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        guild = after.guild
        config = await self._category_config(guild, "thread")
        if config is None or not self._thread_monitored(config, after):
            return
        changes = _thread_changes(before, after)
        if not changes:
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.thread_update, after.id, happened_at=moment
        )
        detail: dict[str, Any] = {"changes": changes}
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="thread_update",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=after.id,
                target_name=after.name,
                channel_id=getattr(after, "parent_id", None),
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_raw_thread_update(self, payload: discord.RawThreadUpdateEvent) -> None:
        """キャッシュに無い（アーカイブ済みなど）スレッドの更新を拾う。

        キャッシュにあるスレッドは `on_thread_update` が記録する（raw は先に届くので重複させない）。
        """
        if payload.thread is not None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        config = await self._category_config(guild, "thread")
        if config is None or not self._thread_monitored_ids(config, payload.thread_id, payload.parent_id):
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.thread_update, payload.thread_id, happened_at=moment
        )
        name, snapshot = _raw_thread_snapshot(getattr(payload, "data", None))
        detail: dict[str, Any] = {
            "notice": "Bot のキャッシュに無い（アーカイブ済みなど）スレッドの更新です。変更前の値は取得できませんでした。",
            "changes": snapshot,
        }
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="thread_update",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=payload.thread_id,
                target_name=name,
                channel_id=payload.parent_id,
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """キャッシュに無い（アーカイブ済みなど）スレッドの削除を拾う（重複させない）。"""
        if payload.thread is not None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        config = await self._category_config(guild, "thread")
        if config is None or not self._thread_monitored_ids(config, payload.thread_id, payload.parent_id):
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.thread_delete, payload.thread_id, happened_at=moment
        )
        get_channel = getattr(guild, "get_channel", None)
        parent = get_channel(payload.parent_id) if callable(get_channel) else None
        detail: dict[str, Any] = {
            "kind": _thread_kind_from_parent(parent),
            "notice": "Bot のキャッシュに無い（アーカイブ済みなど）スレッドの削除です。名前は取得できませんでした。",
        }
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="thread_delete",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=payload.thread_id,
                channel_id=payload.parent_id,
                detail=detail,
            ),
        )

    # -- 絵文字・スタンプ -----------------------------------------------------
    @commands.Cog.listener()
    async def on_guild_emojis_update(
        self, guild: discord.Guild, before: list[discord.Emoji], after: list[discord.Emoji]
    ) -> None:
        config = await self._category_config(guild, "emoji")
        if config is None:
            return
        moment = datetime.now(UTC)
        before_map = {getattr(emoji, "id", None): emoji for emoji in before}
        after_map = {getattr(emoji, "id", None): emoji for emoji in after}
        for emoji_id, emoji in after_map.items():
            if emoji_id is None:
                continue
            if emoji_id not in before_map:
                resolution = await self._resolve_actor(
                    guild, discord.AuditLogAction.emoji_create, emoji_id, happened_at=moment
                )
                detail: dict[str, Any] = {}
                if resolution.note:
                    detail["actor_note"] = resolution.note
                await self._emit(
                    guild,
                    config,
                    audit_service.LogEvent(
                        event_type="emoji_create",
                        actor_id=resolution.actor_id,
                        actor_name=resolution.actor_name,
                        target_id=emoji_id,
                        target_name=str(getattr(emoji, "name", "")),
                        detail=detail,
                    ),
                )
                continue
            changes = _emoji_changes(before_map[emoji_id], emoji)
            if not changes:
                continue
            resolution = await self._resolve_actor(
                guild, discord.AuditLogAction.emoji_update, emoji_id, happened_at=moment
            )
            detail = {"changes": changes}
            if resolution.note:
                detail["actor_note"] = resolution.note
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="emoji_update",
                    actor_id=resolution.actor_id,
                    actor_name=resolution.actor_name,
                    target_id=emoji_id,
                    target_name=str(getattr(emoji, "name", "")),
                    detail=detail,
                ),
            )
        for emoji_id, emoji in before_map.items():
            if emoji_id is None or emoji_id in after_map:
                continue
            resolution = await self._resolve_actor(
                guild, discord.AuditLogAction.emoji_delete, emoji_id, happened_at=moment
            )
            detail = {}
            if resolution.note:
                detail["actor_note"] = resolution.note
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="emoji_delete",
                    actor_id=resolution.actor_id,
                    actor_name=resolution.actor_name,
                    target_id=emoji_id,
                    target_name=str(getattr(emoji, "name", "")),
                    detail=detail,
                ),
            )

    @commands.Cog.listener()
    async def on_guild_stickers_update(
        self, guild: discord.Guild, before: list[discord.GuildSticker], after: list[discord.GuildSticker]
    ) -> None:
        config = await self._category_config(guild, "emoji")
        if config is None:
            return
        moment = datetime.now(UTC)
        before_map = {getattr(sticker, "id", None): sticker for sticker in before}
        after_map = {getattr(sticker, "id", None): sticker for sticker in after}
        for sticker_id, sticker in after_map.items():
            if sticker_id is None:
                continue
            if sticker_id not in before_map:
                resolution = await self._resolve_actor(
                    guild, discord.AuditLogAction.sticker_create, sticker_id, happened_at=moment
                )
                detail: dict[str, Any] = {}
                if resolution.note:
                    detail["actor_note"] = resolution.note
                await self._emit(
                    guild,
                    config,
                    audit_service.LogEvent(
                        event_type="sticker_create",
                        actor_id=resolution.actor_id,
                        actor_name=resolution.actor_name,
                        target_id=sticker_id,
                        target_name=str(getattr(sticker, "name", "")),
                        detail=detail,
                    ),
                )
                continue
            changes = _sticker_changes(before_map[sticker_id], sticker)
            if not changes:
                continue
            resolution = await self._resolve_actor(
                guild, discord.AuditLogAction.sticker_update, sticker_id, happened_at=moment
            )
            detail = {"changes": changes}
            if resolution.note:
                detail["actor_note"] = resolution.note
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="sticker_update",
                    actor_id=resolution.actor_id,
                    actor_name=resolution.actor_name,
                    target_id=sticker_id,
                    target_name=str(getattr(sticker, "name", "")),
                    detail=detail,
                ),
            )
        for sticker_id, sticker in before_map.items():
            if sticker_id is None or sticker_id in after_map:
                continue
            resolution = await self._resolve_actor(
                guild, discord.AuditLogAction.sticker_delete, sticker_id, happened_at=moment
            )
            detail = {}
            if resolution.note:
                detail["actor_note"] = resolution.note
            await self._emit(
                guild,
                config,
                audit_service.LogEvent(
                    event_type="sticker_delete",
                    actor_id=resolution.actor_id,
                    actor_name=resolution.actor_name,
                    target_id=sticker_id,
                    target_name=str(getattr(sticker, "name", "")),
                    detail=detail,
                ),
            )

    # -- 招待 ---------------------------------------------------------------
    async def _record_invite(self, invite: discord.Invite, *, created: bool) -> None:
        raw_guild = invite.guild
        # 招待のギルドはキャッシュ外だと PartialInviteGuild のことがある（`unavailable` を持たない）。
        if raw_guild is None or not hasattr(raw_guild, "unavailable") or bool(raw_guild.unavailable):
            return
        guild = cast("discord.Guild", raw_guild)
        config = await self._category_config(guild, "invite")
        if config is None:
            return
        channel_id = getattr(getattr(invite, "channel", None), "id", None)
        if channel_id is not None and not config.monitors_channel(channel_id):
            return
        code = getattr(invite, "code", None)
        if not code:
            return
        moment = datetime.now(UTC)
        action = discord.AuditLogAction.invite_create if created else discord.AuditLogAction.invite_delete
        resolution = await self._resolve_actor(guild, action, None, code=str(code), happened_at=moment)
        detail: dict[str, Any] = {"code": str(code)}
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="invite_create" if created else "invite_delete",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                channel_id=channel_id,
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        await self._record_invite(invite, created=True)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        await self._record_invite(invite, created=False)

    # -- 予定イベント ---------------------------------------------------------
    @commands.Cog.listener()
    async def on_scheduled_event_create(self, event: discord.ScheduledEvent) -> None:
        guild = event.guild
        if guild is None:
            return
        config = await self._category_config(guild, "scheduled_event")
        if config is None:
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.scheduled_event_create, event.id, happened_at=moment
        )
        detail = _scheduled_event_detail(event)
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="scheduled_event_create",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=event.id,
                target_name=event.name,
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_scheduled_event_update(self, before: discord.ScheduledEvent, after: discord.ScheduledEvent) -> None:
        guild = after.guild
        if guild is None:
            return
        config = await self._category_config(guild, "scheduled_event")
        if config is None:
            return
        changes = _scheduled_event_changes(before, after)
        if not changes:
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.scheduled_event_update, after.id, happened_at=moment
        )
        detail: dict[str, Any] = {"changes": changes}
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="scheduled_event_update",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=after.id,
                target_name=after.name,
                detail=detail,
            ),
        )

    @commands.Cog.listener()
    async def on_scheduled_event_delete(self, event: discord.ScheduledEvent) -> None:
        guild = event.guild
        if guild is None:
            return
        config = await self._category_config(guild, "scheduled_event")
        if config is None:
            return
        moment = datetime.now(UTC)
        resolution = await self._resolve_actor(
            guild, discord.AuditLogAction.scheduled_event_delete, event.id, happened_at=moment
        )
        detail = _scheduled_event_detail(event)
        if resolution.note:
            detail["actor_note"] = resolution.note
        await self._emit(
            guild,
            config,
            audit_service.LogEvent(
                event_type="scheduled_event_delete",
                actor_id=resolution.actor_id,
                actor_name=resolution.actor_name,
                target_id=event.id,
                target_name=event.name,
                detail=detail,
            ),
        )

    # -- 設定コマンド ---------------------------------------------------------
    async def _defer(self, ctx: commands.Context) -> None:
        """スラッシュ実行は 3 秒ルールに間に合わせるため、DB・送信の前に応答を保留する。

        `ephemeral=True` で保留する（管理向けの設定コマンドなので、チャンネルに流さず実行者だけに見せる）。
        """
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        """管理向けの返信（スラッシュでは実行者だけに表示する）。

        interaction が期限切れになると `ctx.send()` は通常の公開送信へ落ちるため、
        スラッシュでは followup を直接使い、送れないときは何も投稿しない。
        """
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("監査ログ設定の返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    def _status_embed(
        self,
        guild: discord.Guild,
        config: audit_service.LoggingConfig,
        stored: int | None,
        *,
        change_note: str | None = None,
    ) -> discord.Embed:
        embed = info_embed(
            "🛡️ 詳細監査ログ（logging）",
            "サーバー内の削除・編集・参加・処罰・構成変更を、非公開のログチャンネルへ記録します。"
            "ギルドごとの明示 opt-in で、既定は OFF です。",
        )
        if change_note:
            # `toggle` は冪等ではないため、何から何に変わったかを必ず応答に残す。
            field(embed, "変更", change_note, inline=False)
        field(embed, "状態", "ON" if config.enabled else "OFF（既定）", inline=True)
        field(embed, "ログ送信先", _mention_channel(config.log_channel_id), inline=True)
        field(
            embed,
            "保存中の記録",
            f"{stored} 件" if stored is not None else "取得できませんでした（DB を確認してください）",
            inline=True,
        )
        excluded = config.excluded_channel_ids
        field(
            embed,
            "監視から除外しているチャンネル",
            "\n".join(f"<#{channel_id}>" for channel_id in excluded) if excluded else "なし（ログ送信先は自動で除外）",
            inline=False,
        )
        field(
            embed,
            "本文の記録",
            "ON（以後の削除・編集の本文も保存・送信）"
            if config.record_content
            else "OFF（以後のイベントはメタ情報のみ。本文は保存も送信もしない）",
            inline=True,
        )
        field(
            embed,
            "追加で記録する種別",
            audit_service.describe_event_categories(config.event_categories)
            if config.event_categories
            else "なし（既定）",
            inline=False,
        )
        field(embed, "保持期間", f"{config.retention_days} 日（1〜30 日）", inline=True)
        if config.updated_at:
            who = f"<@{config.updated_by}>" if config.updated_by else "不明"
            field(embed, "最終変更", f"{config.updated_at}\n{who}", inline=False)
        if config.last_warning:
            field(embed, "⚠️ 直近の警告", config.last_warning, inline=False)
        return embed

    async def _show_status(self, ctx: commands.Context, *, change_note: str | None = None) -> None:
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        try:
            stored: int | None = await audit_service.count_events(self.bot.db, ctx.guild.id)
        except Exception:
            logger.exception("監査ログの件数を取得できませんでした guild=%s", ctx.guild.id)
            stored = None
        await self._reply(ctx, embed=self._status_embed(ctx.guild, config, stored, change_note=change_note))

    async def _save_locked(
        self, ctx: commands.Context, **fields: Any
    ) -> tuple[audit_service.LoggingConfig, audit_service.LoggingConfig, dict[str, dict[str, Any]]] | None:
        """ロックを取った状態で設定を保存する（応答と監査記録は呼び出し側）。"""
        assert ctx.guild is not None
        old = await audit_service.get_config(self.bot.db, ctx.guild.id)
        try:
            new, changes = await audit_service.save_config(
                self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
            )
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("設定を保存できませんでした", str(exc)))
            return None
        return old, new, changes

    async def _finish_save(
        self,
        ctx: commands.Context,
        old: audit_service.LoggingConfig,
        new: audit_service.LoggingConfig,
        changes: dict[str, dict[str, Any]],
        *,
        change_note: str | None,
    ) -> None:
        """設定変更の監査記録と状態表示（ロックの外で行う）。"""
        assert ctx.guild is not None
        if changes:
            event = audit_service.LogEvent(
                event_type="settings_update",
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                detail={"changes": [_describe_change(key, values) for key, values in changes.items()]},
            )
            # 設定変更自体も監査記録に残す（OFF にする操作は、直前まで ON だった設定で記録）。
            if old.enabled or new.enabled:
                await self._emit(
                    ctx.guild,
                    new if new.enabled else old,
                    event,
                    deliver=new.enabled,
                    allow_disabled=not new.enabled,
                )
        await self._show_status(ctx, change_note=change_note)

    async def _save(self, ctx: commands.Context, *, change_note: str | None = None, **fields: Any) -> None:
        if ctx.guild is None:
            return
        # 送信（`_emit`）と同じロックで排他する。送信の「設定読み直し→送信」の間に
        # OFF が確定して、古い ON のまま送ってしまうのを防ぐ。
        async with self._guild_lock(ctx.guild.id):
            result = await self._save_locked(ctx, **fields)
        if result is None:
            return
        old, new, changes = result
        # ON/OFF の変更は「変更前 → 変更後」を必ず応答に出す。
        if change_note is None and "enabled" in changes:
            change_note = _describe_change("enabled", changes["enabled"])
        await self._finish_save(ctx, old, new, changes, change_note=change_note)

    def _enable_problem(self, guild: discord.Guild, config: audit_service.LoggingConfig) -> str | None:
        """監査ログを ON にしてよい送信先か（未設定・削除済み・公開・権限不足を拒否）。"""
        if config.log_channel_id is None:
            return (
                "先に `/logging channel` で、`@everyone` が閲覧できない非公開のテキストチャンネルを指定してください。"
            )
        channel = guild.get_channel(config.log_channel_id)
        if channel is None:
            return (
                "ログ送信先のチャンネルが見つかりません（削除された可能性があります）。"
                "`/logging channel` で設定し直してください。"
            )
        return log_channel_problem(channel, guild, guild.me)

    @hybrid_group(
        name="logging",
        description="詳細監査ログ（削除・編集・参加・処罰・設定変更）の設定を管理者向けに管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def logging_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @group_command(logging_group, name="status", description="詳細監査ログの現在の設定と保存件数を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    async def _apply_enabled(self, ctx: commands.Context, *, enabled: bool | None) -> None:
        """監査ログの ON/OFF を確定する（`toggle` と互換コマンドの共通処理）。

        `enabled=None` は現在の逆へ反転で、反転先はロック内の最新の設定から決める
        （同時操作で片方の変更が失われるため）。ON にするときは、送信先が設定済みで
        使える非公開チャンネルかを必ず確認する（従来の `/logging enable` と同じ事前条件を
        toggle でも省略しない）。応答には「変更前 → 変更後」を必ず出す。
        """
        if ctx.guild is None:
            return
        async with self._guild_lock(ctx.guild.id):
            config = await audit_service.get_config(self.bot.db, ctx.guild.id)
            target = (not config.enabled) if enabled is None else enabled
            problem = self._enable_problem(ctx.guild, config) if target and config.enabled != target else None
            result = None
            if config.enabled != target and problem is None:
                result = await self._save_locked(ctx, enabled=target)
        if config.enabled == target:
            await self._reply(
                ctx,
                embed=info_embed(
                    "変更はありません",
                    f"詳細監査ログは **{'ON' if target else 'OFF'}** のままです。"
                    "状態を反転させるには `state` を省略して `/logging toggle` を実行してください。",
                ),
            )
            return
        if problem is not None:
            title = "ログ送信先が未設定です" if config.log_channel_id is None else "監査ログを有効にできません"
            await self._reply(ctx, embed=error_embed(title, problem))
            return
        if result is None:
            return
        old, new, changes = result
        note = _describe_change("enabled", changes["enabled"]) if "enabled" in changes else None
        await self._finish_save(ctx, old, new, changes, change_note=note)

    @group_command(
        logging_group,
        name="toggle",
        description="詳細監査ログの ON/OFF を切り替えます（state を省略すると現在の逆へ切り替えます）。",
    )
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def toggle_command(self, ctx: commands.Context, state: str | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            target = parse_toggle_state(state)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("切り替えできません", str(exc)))
            return
        await self._apply_enabled(ctx, enabled=target)

    @group_command(
        logging_group,
        name="enable",
        description="詳細監査ログを ON にします（互換用。スラッシュは /logging toggle state:on）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def enable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=True)

    @group_command(
        logging_group,
        name="disable",
        description="詳細監査ログを OFF にします（互換用。スラッシュは /logging toggle state:off）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=False)

    @group_command(logging_group, name="channel", description="ログの送信先チャンネルを設定します（非公開のみ）。")
    @app_commands.describe(channel="ログの送信先にする非公開のテキストチャンネル")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def channel_command(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        problem = log_channel_problem(channel, ctx.guild, ctx.guild.me)
        if problem is not None:
            await self._reply(ctx, embed=error_embed("ログ送信先に設定できません", problem))
            return
        await self._save(ctx, log_channel_id=channel.id)

    @group_command(
        logging_group, name="content", description="削除・編集されたメッセージ本文を記録するかを切り替えます。"
    )
    @app_commands.describe(enabled="本文も記録するか（記録する / 記録しない）。以後のイベントに適用されます")
    @app_commands.choices(
        enabled=[
            app_commands.Choice(name="記録する", value="record"),
            app_commands.Choice(name="記録しない（メタ情報だけ）", value="metadata"),
        ]
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def content_command(self, ctx: commands.Context, enabled: str) -> None:
        await self._defer(ctx)
        try:
            record_content = _record_content_enabled(enabled)
        except ValueError as error:
            await self._reply(ctx, embed=error_embed("本文の記録を変更できません", str(error)))
            return
        await self._save(ctx, record_content=record_content)

    @group_command(logging_group, name="retention", description="監査ログの保持日数を変更します（1〜30 日）。")
    @app_commands.describe(days="保持する日数（1〜30）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def retention_command(self, ctx: commands.Context, days: int) -> None:
        await self._defer(ctx)
        try:
            audit_service.validate_retention(days)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("保持日数を変更できません", str(exc)))
            return
        await self._save(ctx, retention_days=days)

    @group_command(
        logging_group,
        name="exclude",
        description="監視から除外するチャンネルを追加します（テキスト・ボイス。ボイスは追加種別 voice に適用）。",
    )
    @app_commands.describe(channel="監査ログの監視対象から外すチャンネル（テキスト・ボイス）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def exclude_command(self, ctx: commands.Context, channel: discord.abc.GuildChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        if isinstance(channel, discord.CategoryChannel):
            await self._reply(
                ctx,
                embed=error_embed(
                    "除外できません",
                    "カテゴリは除外に指定できません。テキストチャンネルまたはボイスチャンネルを指定してください。",
                ),
            )
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        if channel.id == config.log_channel_id:
            await self._reply(
                ctx,
                embed=error_embed(
                    "除外できません",
                    "ログ送信先のチャンネルは、無限ループを防ぐため自動で監視対象から外れています。",
                ),
            )
            return
        if channel.id in config.excluded_channel_set:
            await self._reply(ctx, embed=info_embed("すでに除外されています", f"{channel.mention} は監視対象外です。"))
            return
        await self._save(ctx, exclude_add=channel.id)

    @group_command(
        logging_group, name="include", description="監視から除外しているチャンネルを戻します（テキスト・ボイス）。"
    )
    @app_commands.describe(channel="監査ログの監視対象に戻すチャンネル（テキスト・ボイス）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def include_command(self, ctx: commands.Context, channel: discord.abc.GuildChannel) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        if isinstance(channel, discord.CategoryChannel):
            await self._reply(
                ctx,
                embed=error_embed(
                    "戻せません",
                    "カテゴリは指定できません。テキストチャンネルまたはボイスチャンネルを指定してください。",
                ),
            )
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        if channel.id not in config.excluded_channel_set:
            await self._reply(ctx, embed=info_embed("除外されていません", f"{channel.mention} は監視対象です。"))
            return
        await self._save(ctx, exclude_remove=channel.id)

    @group_command(
        logging_group,
        name="categories",
        description="追加で記録するイベント種別（ボイス・スレッド・絵文字・招待など）の ON/OFF を表示します。",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def categories_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        await self._reply(ctx, embed=self._categories_embed(config))

    def _categories_embed(self, config: audit_service.LoggingConfig) -> discord.Embed:
        embed = info_embed(
            "🗂️ 追加で記録するイベント種別",
            "削除・編集・参加・処罰・構成変更に加えて記録する種別です。既定はすべて OFF で、"
            "ON にした種別だけを記録します（本体が ON のときのみ）。",
        )
        for category in audit_service.EVENT_CATEGORIES:
            field(
                embed,
                audit_service.EVENT_CATEGORY_LABELS[category],
                "ON" if config.category_enabled(category) else "OFF",
                inline=True,
            )
        return embed

    @group_command(
        logging_group,
        name="category",
        description="追加で記録するイベント種別（ボイス・スレッド・絵文字・招待など）を ON/OFF にします。",
    )
    @app_commands.describe(
        category="切り替えるイベント種別",
        state="on で ON、off で OFF（省略すると現在と逆）",
    )
    @app_commands.choices(
        category=[
            app_commands.Choice(name=label, value=category)
            for category, label in audit_service.EVENT_CATEGORY_LABELS.items()
        ],
        state=toggle_state_choices(),
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def category_command(self, ctx: commands.Context, category: str, state: str | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        key = str(category).strip().lower()
        if key not in audit_service.EVENT_CATEGORY_LABELS:
            await self._reply(
                ctx,
                embed=error_embed(
                    "種別が不正です",
                    "指定できる種別は "
                    + "、".join(f"`{name}`（{label}）" for name, label in audit_service.EVENT_CATEGORY_LABELS.items())
                    + " です。",
                ),
            )
            return
        try:
            target = parse_toggle_state(state)
        except ValueError as exc:
            await self._reply(ctx, embed=error_embed("切り替えできません", str(exc)))
            return
        async with self._guild_lock(ctx.guild.id):
            current = await audit_service.get_config(self.bot.db, ctx.guild.id)
            enabled_now = current.category_enabled(key)
            new_value = (not enabled_now) if target is None else target
            result = None
            if new_value != enabled_now:
                categories = [name for name in current.event_categories if name != key]
                if new_value:
                    categories.append(key)
                result = await self._save_locked(ctx, event_categories=categories)
        label = audit_service.EVENT_CATEGORY_LABELS[key]
        if new_value == enabled_now:
            await self._reply(
                ctx,
                embed=info_embed("変更はありません", f"{label} は **{'ON' if enabled_now else 'OFF'}** のままです。"),
            )
            return
        if result is None:
            return
        old, new, changes = result
        # 保存した一覧に実際に反映されたかを確かめ、応答の文言を保存結果に合わせる。
        applied = new.category_enabled(key)
        note = f"{label}: {'OFF → ON' if applied else 'ON → OFF'}"
        await self._finish_save(ctx, old, new, changes, change_note=note)

    @group_command(logging_group, name="test", description="ログ送信先へテスト用の記録を 1 件送ります。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def test_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await audit_service.get_config(self.bot.db, ctx.guild.id)
        if config.log_channel_id is None:
            await self._reply(
                ctx,
                embed=error_embed(
                    "ログ送信先が未設定です",
                    "先に `/logging channel` で非公開のテキストチャンネルを指定してください。",
                ),
            )
            return
        channel = ctx.guild.get_channel(config.log_channel_id)
        problem = (
            "ログ送信先のチャンネルが見つかりません。"
            if channel is None
            else log_channel_problem(channel, ctx.guild, ctx.guild.me)
        )
        if problem is not None or not isinstance(channel, discord.TextChannel):
            await self._reply(
                ctx, embed=error_embed("テスト送信を中止しました", problem or "テキストチャンネルを指定してください。")
            )
            return
        try:
            await channel.send(
                embed=success_embed(
                    "🧪 詳細監査ログのテスト送信",
                    f"このチャンネルをログ送信先として利用できます。設定した実行者: {ctx.author.mention}",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            await self._reply(
                ctx,
                embed=error_embed(
                    "テスト送信に失敗しました",
                    f"{channel.mention} へ送信できませんでした。Bot の権限を確認してください。",
                ),
            )
            return
        await self._reply(ctx, embed=success_embed("テスト送信しました", f"{channel.mention} を確認してください。"))


__all__ = ["AuditLogging", "event_embed", "log_channel_problem"]


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(AuditLogging(bot))
