"""Cog 共通の Embed ビルダー・権限ヘルパー・ハイブリッドコマンドのデコレータ（Cog ではない）。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar, cast

import discord
from discord import app_commands
from discord.ext import commands

from services import role_validation, tuning
from services.database import Database
from services.guild_settings import GuildSettings, get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

COLOR_SUCCESS = discord.Color.green()
COLOR_WARNING = discord.Color.orange()
COLOR_ERROR = discord.Color.red()
COLOR_INFO = discord.Color.blurple()

REASON_MAX_LENGTH = 400
_ID_RE = re.compile(r"\d{5,25}")

# Discord の権限名（内部名）を、画面・エラーで出す日本語ラベルに対応させる。
# `main.py` のエラー Embed と `/help` の権限バッジで共有する（内部名を利用者に見せない）。
PERMISSION_LABELS: dict[str, str] = {
    "administrator": "管理者",
    "manage_guild": "サーバー管理",
    "kick_members": "メンバーをキック",
    "ban_members": "メンバーをBAN",
    "moderate_members": "メンバーをタイムアウト",
    "manage_roles": "ロールの管理",
    "manage_channels": "チャンネルの管理",
    "manage_messages": "メッセージの管理",
    "manage_webhooks": "Webhook の管理",
    "manage_nicknames": "ニックネームの管理",
    "manage_threads": "スレッドの管理",
    "manage_events": "イベントの管理",
    "manage_expressions": "絵文字・ステッカーの管理",
    "view_audit_log": "監査ログを見る",
    "view_channel": "チャンネルを見る",
    "view_guild_insights": "サーバーインサイトを見る",
    "send_messages": "メッセージを送信",
    "send_messages_in_threads": "スレッドでメッセージを送信",
    "create_public_threads": "公開スレッドを作成",
    "create_private_threads": "非公開スレッドを作成",
    "embed_links": "埋め込みリンク",
    "attach_files": "ファイルを添付",
    "read_message_history": "メッセージ履歴を読む",
    "add_reactions": "リアクションを追加",
    "external_emojis": "外部の絵文字を使う",
    "external_stickers": "外部のステッカーを使う",
    "mention_everyone": "@everyone にメンション",
    "create_instant_invite": "招待を作成",
    "change_nickname": "ニックネームを変更",
    "manage_guild_expressions": "絵文字・ステッカーの管理",
    "move_members": "メンバーを移動",
    "mute_members": "メンバーをミュート",
    "deafen_members": "メンバーのスピーカーをミュート",
    "priority_speaker": "優先スピーカー",
    "connect": "ボイスチャンネルに接続",
    "speak": "ボイスチャンネルで発言",
    "stream": "配信する",
    "use_voice_activation": "音声検知を使用",
    "request_to_speak": "発言をリクエスト",
    "use_application_commands": "アプリコマンドを使用",
    "use_embedded_activities": "アクティビティを使用",
    "use_slash_commands": "スラッシュコマンドを使用",
    "use_external_emojis": "外部の絵文字を使う",
    "use_external_stickers": "外部のステッカーを使う",
    "manage_permissions": "権限を管理",
}

# コマンド引数の内部名を、エラーで出す日本語ラベルに対応させる。
ARGUMENT_LABELS: dict[str, str] = {
    "member": "メンバー",
    "user": "ユーザー",
    "target": "対象",
    "reason": "理由",
    "duration": "期間",
    "channel": "チャンネル",
    "role": "ロール",
    "message": "メッセージ",
    "message_id": "メッセージ ID",
    "backup_id": "バックアップ ID",
    "number": "番号",
    "announcement_id": "アナウンス番号",
    "panel_id": "パネル ID",
    "name": "名前",
    "text": "本文",
    "title": "タイトル",
    "query": "検索語",
    "action": "操作",
    "state": "状態",
    "enabled": "有効/無効",
    "days": "日数",
    "limit": "件数",
    "amount": "数",
    "count": "回数",
    "time": "時刻",
    "content": "内容",
}


def permission_label(name: str) -> str:
    """権限の内部名を日本語ラベルにする（未知の名前はそのまま返す）。"""
    return PERMISSION_LABELS.get(str(name), str(name))


def argument_label(name: str) -> str:
    """引数の内部名を日本語ラベルにする（未知の名前はそのまま返す）。"""
    return ARGUMENT_LABELS.get(str(name), str(name))


# `toggle` の `state` 引数の選択肢（スラッシュ）。プレフィックスは on/off を手入力できる。
_ON_WORDS = frozenset({"on", "true", "1", "yes", "enable", "enabled", "オン", "有効"})
_OFF_WORDS = frozenset({"off", "false", "0", "no", "disable", "disabled", "オフ", "無効"})

# === ハイブリッドコマンドのデコレータ ===
# discord.py 2.7.1 の `commands.hybrid_command` / `HybridGroup.command` は
# `Callable[Concatenate[CogT, ContextT, P], Coro[T]]` の Union をコールバックに取る。
# mypy 2.5 は Cog のメソッドを渡すとこの型引数を `Never` に推論して `arg-type` にするため、
# コールバックの型（引数と戻り値が `None` のコルーチン）だけを正確に書いた薄いラッパーを挟む。
# 実行時は discord.py のデコレータへそのまま委譲する（登録・同期の挙動は変わらない）。
P = ParamSpec("P")
_Callback = Callable[P, Coroutine[Any, Any, None]]
_CommandCallback = TypeVar("_CommandCallback", bound=Callable[..., Coroutine[Any, Any, Any]])


def hybrid_command(**attrs: Any) -> Callable[[_CommandCallback], Any]:
    """`commands.hybrid_command` の型付け用ラッパー（実行時の挙動は同じ）。

    discord.py 2.7 の `hybrid_command` は `**kwargs: Unpack[...]` を使うため、
    mypy 2.x がコールバックの ParamSpec を解決できずにデコレータ適用を誤検知する。
    ここで戻り値を `Any` にして、その誤検知だけを避ける。
    """
    return cast(Callable[[_CommandCallback], Any], commands.hybrid_command(**attrs))


def hybrid_group(**attrs: Any) -> Callable[[_CommandCallback], Any]:
    """`commands.hybrid_group` の型付け用ラッパー（実行時の挙動は同じ）。"""
    return cast(Callable[[_CommandCallback], Any], commands.hybrid_group(**attrs))


def group_command(
    group: commands.HybridGroup[Any, ..., Any], name: str, *, description: str, **attrs: Any
) -> Callable[[_Callback[P]], commands.HybridCommand[Any, P, None]]:
    """`HybridGroup.command` の型付け用ラッパー（グループにサブコマンドを追加する）。"""
    return group.command(name=name, description=description, **attrs)  # type: ignore[return-value]


def bot_client(interaction: discord.Interaction) -> DiscordBot:
    """`interaction.client` を Bot 本体として返す（実行時は同じオブジェクト）。

    `Interaction.client` は `Client` 型なので、Bot 本体の属性（`db` / `get_cog`）が見えない。
    `on_submit` / `on_error` / `callback` のように discord.py のフックを上書きするメソッドは
    引数の型を狭められないため、そうした箇所だけこの関数を使う。
    """
    client: Any = interaction.client
    return client


def bot_db(interaction: discord.Interaction) -> Database:
    """`interaction.client`（Bot 本体）が持つ DB を返す（`bot_client` の DB 版）。"""
    return bot_client(interaction).db


def toggle_state_choices() -> list[app_commands.Choice[str]]:
    """`toggle` の `state` 引数の選択肢を返す（`app_commands.choices` 用に毎回新しいリスト）。"""
    return [
        app_commands.Choice(name="on（ON にする）", value="on"),
        app_commands.Choice(name="off（OFF にする）", value="off"),
    ]


def _split_role_tokens(text: str) -> list[str]:
    """ロール指定を分割する。引用符（"..." / '...'）で囲んだ名前は 1 つとして扱う。"""
    tokens: list[str] = []
    pattern = r'"([^"]*)"(?=[\s,、]|$)|\'([^\']*)\'(?=[\s,、]|$)|([^\s,、]+)'
    for double_quoted, single_quoted, bare in re.findall(pattern, text):
        value = double_quoted or single_quoted or bare
        if value and value.strip():
            tokens.append(value.strip())
    return tokens


def parse_role_ids(text: str, guild: discord.Guild) -> tuple[list[discord.Role], list[str]]:
    """メンション / ID / ロール名の入力からロールを解決する。

    戻り値は `(見つかったロール, 見つからなかった入力)`。重複は除く。
    """
    roles: list[discord.Role] = []
    missing: list[str] = []
    for token in _split_role_tokens(text or ""):
        if not token:
            continue
        match = _ID_RE.fullmatch(token.strip("<@&>"))
        if match:
            role = guild.get_role(int(match.group(0)))
        else:
            role = next((item for item in guild.roles if item.name == token), None)
        if role is None:
            missing.append(token)
        elif all(role.id != existing.id for existing in roles):
            roles.append(role)
    return roles, missing


def parse_toggle_state(value: str | None) -> bool | None:
    """`toggle` の `state` 引数を真偽値にする（省略時は `None` = 現在の逆へ切り替える）。

    スラッシュは `on` / `off` の選択肢だけだが、プレフィックス（`.!`）は手入力なので
    `true` / `オン` なども受け付ける。解釈できない値は `ValueError`。
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _ON_WORDS:
        return True
    if text in _OFF_WORDS:
        return False
    raise ValueError("state には `on`（ON にする）か `off`（OFF にする）を指定してください。")


def _clip(text: str, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def info_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_INFO)


def success_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_SUCCESS)


def warning_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_WARNING)


def error_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=_clip(title, 256), description=_clip(description, 4096), color=COLOR_ERROR)


def field(embed: discord.Embed, name: str, value: str, *, inline: bool = True) -> discord.Embed:
    embed.add_field(name=_clip(name, 256), value=_clip(value, 1024) or "—", inline=inline)
    return embed


def store_reason(reason: str | None, *, default: str | None = "理由なし", limit: int = REASON_MAX_LENGTH) -> str | None:
    """DB・監査ログへ保存する理由を正規化する（エスケープは保存時に行わない）。"""
    if not reason or not reason.strip():
        return default
    text = reason.replace("\r\n", "\n").replace("\r", "\n").strip()
    return _clip(text, limit)


def display_reason(reason: str | None, *, default: str = "理由なし") -> str:
    """画面（Embed）に出すときだけマークダウンをエスケープする。"""
    text = store_reason(reason, default=None)
    if text is None:
        return default
    return _clip(discord.utils.escape_markdown(text), REASON_MAX_LENGTH)


def bot_can_post(channel: Any, me: Any) -> bool:
    """Bot がそのチャンネルに Embed を投稿できるか（見られない・権限不明なら False）。"""
    if me is None:
        return False
    try:
        permissions = channel.permissions_for(me)
    except Exception:  # noqa: BLE001 - 権限を計算できないチャンネルは使わない
        return False
    # 送信・埋め込みのビットが立っていても、`view_channel` を拒否されていれば投稿できない。
    return bool(
        getattr(permissions, "view_channel", False)
        and getattr(permissions, "send_messages", False)
        and getattr(permissions, "embed_links", False)
    )


def bot_can_manage_webhooks(channel: Any, me: Any) -> bool:
    """Bot がそのチャンネルの Webhook を管理できるか（実効権限。不明なら False）。

    Webhook の自動削除は、ギルドの権限に `manage_webhooks` があっても、監視対象の
    チャンネルの上書きで拒否されていれば実行できない（実行側は削除を見送る）。
    チャンネルごとの実効権限を渡し、チェックリストが誤って「完了」と言わないようにする。
    """
    if me is None:
        return False
    try:
        permissions = channel.permissions_for(me)
    except Exception:  # noqa: BLE001 - 権限を計算できないチャンネルは削除できない扱い
        return False
    return bool(getattr(permissions, "view_channel", False) and getattr(permissions, "manage_webhooks", False))


def bot_can_manage_channels(channel: Any, me: Any) -> bool:
    """Bot がそのチャンネルを管理（名前の変更を含む）できるか（実効権限。不明なら False）。"""
    if me is None:
        return False
    try:
        permissions = channel.permissions_for(me)
    except Exception:  # noqa: BLE001 - 権限を計算できないチャンネルは編集できない扱い
        return False
    return bool(getattr(permissions, "manage_channels", False) or getattr(permissions, "administrator", False))


def channel_has_view_deny(channel: Any) -> bool:
    """ロール・メンバー単位の上書きで「チャンネルを見る」を拒否している人がいるか。

    `@everyone` が見られても、その人だけは転載先などで本文を読めてしまうため、
    スターボードの転載元・Web の検証で使う。カテゴリの上書きは、そのチャンネルが
    カテゴリと同期している（`permissions_synced` が False でない）ときだけ効くため、
    同期していないチャンネルでは自分の上書きだけを見る（誤って転載元を禁止しない）。
    """
    sources = [getattr(channel, "overwrites", None) or {}]
    if getattr(channel, "permissions_synced", True) is not False:
        category = getattr(channel, "category", None)
        if category is not None:
            sources.append(getattr(category, "overwrites", None) or {})
    for overwrites in sources:
        for overwrite in overwrites.values():
            if getattr(overwrite, "view_channel", None) is False:
                return True
    return False


def channel_is_private_for_everyone(channel: Any, guild: discord.Guild) -> bool | None:
    """`@everyone` から閲覧できない（非公開の）チャンネルかを返す（判定できなければ `None`）。

    カテゴリ・チャンネル単位の上書きは `permissions_for()` が合成して判定する。
    戻り値が `None` のときは「確認不能」として、呼び出し側で公開と同じ厳しさに倒す。
    """
    try:
        return not bool(channel.permissions_for(guild.default_role).view_channel)
    except Exception:  # noqa: BLE001 - 判定できないときは確認不能として扱う
        return None


def _enum_text(value: Any) -> str | None:
    """discord.py の Enum（検証レベルなど）を小文字の識別子にする（未取得は `None`）。"""
    if value is None:
        return None
    name = getattr(value, "name", value)
    return str(name).strip().lower() or None


def guild_validation_snapshot(guild: discord.Guild) -> dict[str, Any]:
    """ロール・チャンネルの検証用にギルドのスナップショットを辞書で返す。

    Web ダッシュボード（`main.bridge_snapshot`）と、Bot 側の付与直前チェック
    （レベル報酬ロールなど）で同じ形を使う。`services/role_validation.py` は
    `discord` を import しないため、辞書にそろえて渡す。
    """
    me = guild.me
    role_overwrites = channel_overwrite_entries(guild)
    return {
        "id": guild.id,
        "name": guild.name,
        "member_count": guild.member_count,
        # Web 側で「Bot が付けられるロールか」を判定するために最上位ロールの位置を渡す。
        "bot_top_role_position": me.top_role.position if me is not None else None,
        "bot_permissions": me.guild_permissions.value if me is not None else 0,
        # 権限監査（`services/perm_audit`）が使うサーバーの基本設定（未取得は `None`＝判定しない）。
        "verification_level": _enum_text(getattr(guild, "verification_level", None)),
        "explicit_content_filter": _enum_text(getattr(guild, "explicit_content_filter", None)),
        "mfa_level": _enum_text(getattr(guild, "mfa_level", None)),
        "channels": [
            {
                "id": channel.id,
                "name": channel.name,
                "type": str(channel.type),
                # 所属するカテゴリ（自動ボイスチャンネルの投稿先の代替を探すのに使う）。
                "category_id": getattr(channel, "category_id", None),
                # スレッドの親チャンネル（監視除外は親も照合する。実行側と同じ判定にする）。
                "parent_id": getattr(channel, "parent_id", None),
                # `@everyone` が閲覧できない（非公開）か。ログ送信先の検証に使う（None は確認不能）。
                "private": channel_is_private_for_everyone(channel, guild),
                # スターボードの転載元の検証に使う（NSFW・「見る」を拒否された人がいるか）。
                "nsfw": bool(getattr(channel, "nsfw", False)),
                "restricted": channel_has_view_deny(channel),
                # 自動ボイスチャンネルの投稿先（代替）が使えるか。Bot がメッセージと埋め込みを
                # 送れるかを Web 側でも確かめるため（実行時の判定と同じ基準）。
                "bot_can_send": bot_can_post(channel, me),
                # Webhook の自動削除はチャンネルごとの実効権限で決まる（上書きで拒否され得る）。
                "bot_can_manage_webhooks": bot_can_manage_webhooks(channel, me),
                # 統計カウンターの Web 側の検証（Bot 未起動時の代用）で、Bot が名前を変えられるかを確かめる。
                "bot_can_manage_channels": bot_can_manage_channels(channel, me),
                # 自動ボイスチャンネルの画面で、いま部屋にいる人（部屋主の表示名）を出すために使う。
                # テキストチャンネルの `members` は「見られる人全員」を返して重いので、声のチャンネルだけ。
                "voice_members": voice_members_payload(channel),
            }
            for channel in guild.channels
        ],
        "roles": [
            {
                "id": role.id,
                "name": role.name,
                "position": role.position,
                "color": role.color.value,
                # 危険権限・外部連携・@everyone の判定に使う（値は公開情報）。
                "permissions": role.permissions.value,
                "managed": role.managed,
                "is_default": role.is_default(),
                # チャンネル単位の上書き（カテゴリ合成済み）。権限の昇格判定に使う。
                "channel_overwrites": {
                    str(channel_id): {"allow": allow, "private": private}
                    for channel_id, (allow, private) in role_overwrites.get(role.id, {}).items()
                },
            }
            for role in reversed(guild.roles)
        ],
    }


def voice_members_payload(channel: Any) -> list[dict[str, Any]]:
    """ボイスチャンネルにいる人（ID と表示名）。声のチャンネル以外は空。"""
    if str(getattr(channel, "type", "")) != "voice":
        return []
    return [{"id": member.id, "name": member.display_name} for member in getattr(channel, "members", None) or []]


def counter_stats_snapshot(guild: Any) -> dict[str, int | None]:
    """Web の統計カウンターの現在値プレビュー用に、ギルドの値を辞書で返す。

    `guild_validation_snapshot()` とは別のキー（`bridge_snapshot` が `counter_stats` として同乗させる）に
    する。ここで読む値は表示専用で、権限判定には使わない。取れない値は `None`。
    """
    members = getattr(guild, "members", None)
    member_count = getattr(guild, "member_count", None)
    if member_count is None and isinstance(members, (list, tuple)):
        member_count = len(members)
    bots: int | None = None
    if isinstance(members, (list, tuple)):
        bots = sum(1 for member in members if getattr(member, "bot", False))
    online = getattr(guild, "approximate_presence_count", None)
    boosts = getattr(guild, "premium_subscription_count", None)
    channels = getattr(guild, "channels", None)
    roles = getattr(guild, "roles", None)
    total = int(member_count) if isinstance(member_count, int) and not isinstance(member_count, bool) else None
    humans = max(0, total - bots) if total is not None and bots is not None else None
    return {
        "members": total,
        "humans": humans,
        "bots": bots,
        "online": online if isinstance(online, int) and not isinstance(online, bool) else None,
        "boosts": boosts if isinstance(boosts, int) and not isinstance(boosts, bool) else 0,
        "channels": len(channels) if isinstance(channels, (list, tuple)) else None,
        "roles": len(roles) if isinstance(roles, (list, tuple)) else None,
    }


async def tempvoice_room_ids(db: Any, guild_id: int) -> set[int]:
    """構成スナップショットから外す、自動ボイスチャンネルの部屋 ID。"""
    from services import tempvoice as tempvoice_service

    return {room.channel_id for room in await tempvoice_service.list_rooms(db, guild_id)}


def snapshot_payload(guild: discord.Guild, *, exclude_channel_ids: set[int] | None = None) -> dict[str, Any]:
    """構成バックアップ用にチャンネル・ロール・権限を JSON 化する（保存は services/backup）。

    `exclude_channel_ids` は構成として保存しないチャンネル（自動ボイスチャンネルの部屋は
    一時的なので、復元で空の部屋を作り直さないように外す）。
    """
    excluded = {int(channel_id) for channel_id in exclude_channel_ids or set()}
    channels = []
    for channel in guild.channels:
        if int(channel.id) in excluded:
            continue
        overwrites = []
        for target, overwrite in getattr(channel, "overwrites", {}).items():
            allow, deny = overwrite.pair()
            overwrites.append(
                {
                    "target_id": target.id,
                    "target_type": "role" if isinstance(target, discord.Role) else "member",
                    "allow": allow.value,
                    "deny": deny.value,
                }
            )
        channels.append(
            {
                "id": channel.id,
                "name": channel.name,
                "type": str(channel.type),
                "position": channel.position,
                "category_id": getattr(channel, "category_id", None),
                "overwrites": overwrites,
                # 復元でそのまま戻せるよう、チャンネルの見た目・挙動も保存する（SPEC 9.15）。
                # テキスト系にしか無い項目は None になる。
                "topic": getattr(channel, "topic", None),
                "slowmode_delay": getattr(channel, "slowmode_delay", None),
                "nsfw": getattr(channel, "nsfw", None),
                "bitrate": getattr(channel, "bitrate", None),
                "user_limit": getattr(channel, "user_limit", None),
            }
        )
    return {
        "guild": {"id": guild.id, "name": guild.name},
        "channels": channels,
        "roles": [
            {
                "id": role.id,
                "name": role.name,
                "position": role.position,
                "permissions": role.permissions.value,
                "color": role.color.value,
                "hoist": role.hoist,
                "mentionable": role.mentionable,
                # 外部連携（Bot・連携ロール）は復元で作れない・触れないため、印を残す。
                "managed": role.managed,
            }
            for role in guild.roles
        ],
    }


# --------------------------------------------------------------------------- #
# 権限昇格の防止（ロールの階層・危険権限・付与先の検証）
# --------------------------------------------------------------------------- #
def dangerous_role_permissions(role: discord.Role) -> list[str]:
    """そのロールが持つ「付与させない」権限名の並びを返す。"""
    permissions = getattr(role, "permissions", None)
    if permissions is None:
        return []
    return [name for name in tuning.DANGEROUS_ROLE_PERMISSIONS if getattr(permissions, name, False)]


def role_is_dangerous(role: discord.Role) -> bool:
    return bool(dangerous_role_permissions(role))


def _overwrite_values(overwrite: discord.PermissionOverwrite) -> tuple[int, int]:
    """`PermissionOverwrite.pair()` の `Permissions` をビット列の整数に直す。"""
    allow, deny = overwrite.pair()
    return int(allow.value), int(deny.value)


def channel_overwrite_entries(guild: discord.Guild) -> dict[int, dict[int, tuple[int, bool]]]:
    """ロールごとの「チャンネル権限の上書き」を返す（カテゴリの上書きを合成済み）。

    返す形は `{ロール ID: {チャンネル ID: (実際に許可されるビット, @everyone に非公開か)}}`。
    ロール全体の `permissions` では見えない、非公開チャンネルの閲覧やチャンネル内の
    危険な権限（`manage_messages` など）を検出するために使う。
    `main.py` のスナップショット（Web ダッシュボード用）と、Bot 側の付与直前チェックで
    同じ判定を使うため、ここに 1 つだけ実装する。
    """
    default_role = guild.default_role
    base_view = getattr(default_role.permissions, "view_channel", True)
    base_view = base_view if isinstance(base_view, bool) else True
    entries: dict[int, dict[int, tuple[int, bool]]] = {}
    for channel in guild.channels:
        # カテゴリ自体は投稿先ではない（子チャンネルへ合成して渡す）。
        if isinstance(channel, discord.CategoryChannel):
            continue
        category = getattr(channel, "category", None)
        # @everyone が見られるか。discord.py と同じく、まずギルド既定とチャンネル自身の
        # 上書きで判定し、カテゴリが明示的に拒否していれば（同期していない子チャンネルでも）
        # 非公開として扱う。権限の合成で「見える」と誤判定しない。
        channel_view = channel.overwrites_for(default_role).view_channel
        category_view = category.overwrites_for(default_role).view_channel if category is not None else None
        view = channel_view if isinstance(channel_view, bool) else base_view
        private = not view or (channel_view is None and category_view is False)
        # カテゴリと同期していない子チャンネルには、カテゴリの上書きは効かない（Discord の仕様）。
        # 同期している（`permissions_synced` が False でない）ときだけ、カテゴリの許可を合成する。
        synced = getattr(channel, "permissions_synced", True) is not False
        sources = (category, channel) if synced else (channel,)
        roles = {
            target.id: target
            for source in sources
            if source is not None
            for target in source.overwrites
            if isinstance(target, discord.Role)
        }
        for role_id, role in roles.items():
            category_pair = (
                _overwrite_values(category.overwrites_for(role)) if synced and category is not None else None
            )
            allow = role_validation.merge_channel_allow(category_pair, _overwrite_values(channel.overwrites_for(role)))
            if allow:
                entries.setdefault(role_id, {})[channel.id] = (allow, private)
    return entries


def role_channel_overwrite_problem(
    guild: discord.Guild,
    role: discord.Role,
    *,
    allow_private_channels: bool = False,
    entries: dict[int, dict[int, tuple[int, bool]]] | None = None,
) -> str | None:
    """チャンネル権限の上書きで危険な権限・非公開チャンネルの閲覧が付いていないか。

    ロールパネル・welcome の自動付与・隔離ロールは、ロール全体の危険権限に加えて
    チャンネル単位の上書きでも権限を上げられるため、付与の直前にあわせて確認する。
    `allow_private_channels=True` は認証パネルの認証済みロール専用（非公開チャンネルを
    見せることが目的のため）。危険な権限の上書きはこの指定でも拒否する。
    `entries` に `channel_overwrite_entries(guild)` の計算結果を渡すと、複数ロールを
    続けて調べるときに計算をやり直さない。
    """
    role_entries = (entries if entries is not None else channel_overwrite_entries(guild)).get(role.id)
    if not role_entries:
        return None
    channel_names = {channel.id: channel.name for channel in guild.channels if hasattr(channel, "name")}
    return role_validation.channel_access_problem(
        role.name, role_entries, channel_names=channel_names, allow_private_channels=allow_private_channels
    )


def reserved_role_problem(role: discord.Role, settings: GuildSettings) -> str | None:
    """管理者/Mod・除外・隔離ロールを、パネル・自動付与から配らないための最終防衛。

    設定保存時にも重なりを拒否しているが、保存済みの旧データや、後から
    ロールを設定し直した場合に備えて付与の直前に必ず確認する。
    """
    if role.id in settings.admin_role_set:
        return "管理者/Mod ロールに指定されているため、この設定では付与できません。"
    if role.id in settings.exempt_role_set:
        return "荒らし対策の除外ロールに指定されているため、この設定では付与できません。"
    if settings.quarantine_role_id == role.id:
        return "隔離ロールに指定されているため、この設定では付与できません。"
    return None


def role_hierarchy_problem(guild: discord.Guild, role: discord.Role) -> str | None:
    """Bot がそのロールを付与・剥奪できるか（できない理由を返す）。"""
    me = guild.me
    if me is None:
        return "Bot のメンバー情報を取得できませんでした。"
    if role.is_default():
        return "`@everyone` は変更できません。"
    if role.managed:
        return f"`{role.name}` は外部連携（Bot・連携ロール）で管理されているため操作できません。"
    if role.position >= me.top_role.position:
        return (
            f"Bot のロール（`{me.top_role.name}`）が `{role.name}` より下にあるため操作できません。\n"
            "サーバー設定 → ロール で Bot のロールを該当ロールより上へ移動してください。"
        )
    if not me.guild_permissions.manage_roles:
        return "Bot に「ロールの管理」権限がありません。"
    return None


def actor_role_problem(actor: discord.abc.User | discord.Member, role: discord.Role) -> str | None:
    """実行者がそのロールを扱える階層か（サーバー所有者は例外）。

    実行者の最上位ロール以上（同じ位置を含む）のロールは操作できない。
    `manage_roles` だけを持つ低位のメンバーが、自分より上の管理者ロールを
    取得・付与できないようにするための必須チェック。
    """
    if not isinstance(actor, discord.Member):
        return "この操作はサーバー内でのみ行えます。"
    if actor.id == actor.guild.owner_id:
        return None
    if role.position >= actor.top_role.position:
        return f"`{role.name}` はあなたの最上位ロール（`{actor.top_role.name}`）以上にあるため操作できません。"
    return None


def role_assign_problem(
    guild: discord.Guild,
    role: discord.Role,
    *,
    actor: discord.abc.User | discord.Member | None,
    allow_dangerous: bool = False,
    allow_private_channels: bool = False,
    channel_entries: dict[int, dict[int, tuple[int, bool]]] | None = None,
) -> str | None:
    """「Bot が付与できるか」「実行者より下か」「危険権限を持たないか」をまとめて検証する。"""
    problems: list[str] = []
    for reason in (role_hierarchy_problem(guild, role), actor_role_problem(actor, role) if actor else None):
        if reason:
            problems.append(reason)
    if not allow_dangerous and role_is_dangerous(role):
        names = ", ".join(f"`{name}`" for name in dangerous_role_permissions(role))
        problems.append(
            f"`{role.name}` は危険な権限（{names}）を持つため、この設定では付与できません。"
            "必要な場合は Discord のサーバー設定から直接付与してください。"
        )
    if not allow_dangerous and (
        reason := role_channel_overwrite_problem(
            guild, role, allow_private_channels=allow_private_channels, entries=channel_entries
        )
    ):
        problems.append(reason)
    return "\n".join(problems) if problems else None


def welcome_resume_problem(
    guild: discord.Guild,
    role_ids: list[int],
    actor: discord.abc.User | discord.Member,
) -> str | None:
    """保存済みの自動付与ロールを再開してよいか（実行者が付与できる範囲か）。

    ウェルカムを ON に戻すと、参加者へ保存済みのロールを配る。`manage_roles` だけでは
    自分の最上位ロール以上のロールを配れない（Discord の階層）ため、設定時の
    `/welcome setup` と同じ `role_assign_problem()` で実行者の階層・危険権限・
    チャンネル上書きを確認する。削除済みのロールは付与時にスキップされるので無視する。
    """
    if not member_has_permission(actor, "manage_roles"):
        return "自動付与ロールが設定されています。有効にするには「ロールの管理」権限が必要です。"
    for role_id in role_ids:
        role = guild.get_role(role_id)
        if role is None:
            continue
        if role_assign_problem(guild, role, actor=actor, allow_dangerous=False):
            # 詳細（`role_assign_problem`）には、実行者が見られない非公開チャンネルの名前が
            # 含まれることがある。ここでは理由の種類だけを伝え、名前は出さない。
            return (
                f"自動付与ロールを再開できません。{role.mention} はあなたでは付与できない設定です"
                "（危険な権限・非公開チャンネルの閲覧・ロールの位置を確認してください）。"
            )
    return None


def member_outranks(actor: discord.abc.User | discord.Member, target: discord.Member) -> str | None:
    """実行者が対象より上位か（処罰の可否）。できない理由を返す。"""
    if not isinstance(actor, discord.Member):
        return "この操作はサーバー内でのみ行えます。"
    if target.id == actor.id:
        return "自分自身は対象にできません。"
    if actor.id == actor.guild.owner_id:
        return None
    if target.id == target.guild.owner_id:
        return "サーバー所有者は対象にできません。"
    if target.top_role.position >= actor.top_role.position:
        return f"{target.mention} はあなたの最上位ロール（`{actor.top_role.name}`）以上にいるため操作できません。"
    return None


def parse_message_id(value: object) -> int:
    """メッセージ ID を検証して返す（桁数外・非数値は `ValueError`）。"""
    text = str(value or "").strip()
    # `isdigit()` は `²` のような `int()` で変換できない文字も通すため、十進数字だけを受け付ける。
    if not text.isdecimal() or not (tuning.MIN_SNOWFLAKE_DIGITS <= len(text) <= tuning.MAX_SNOWFLAKE_DIGITS):
        raise ValueError("メッセージ ID は 17〜20 桁程度の数字で指定してください。")
    return int(text)


def channel_usable_problem(
    channel: discord.abc.GuildChannel,
    member: discord.abc.User | discord.Member,
    *,
    permission: str = "send_messages",
) -> str | None:
    """実行者がそのチャンネルを見られるか・必要な操作権限を持つか。できない理由を返す。

    `permission` には対象チャンネルで本当に必要な権限を渡す（投稿なら `send_messages`、
    チャンネル設定の変更なら `manage_channels`、メッセージ管理なら `manage_messages`）。
    `manage_messages` を `manage_channels` の代用にしない。
    """
    if not isinstance(member, discord.Member) or not isinstance(channel, discord.TextChannel):
        return "この操作はサーバー内のテキストチャンネルでのみ行えます。"
    permissions = channel.permissions_for(member)
    if not permissions.view_channel:
        return f"{channel.mention} を見る権限がありません。"
    if not getattr(permissions, permission, False):
        labels = {
            "send_messages": "投稿する",
            "manage_messages": "メッセージを管理する",
            "manage_channels": "チャンネルを管理する",
        }
        return f"{channel.mention} で「{labels.get(permission, permission_label(permission))}」権限がありません。"
    return None


def embed_usable_problem(
    channel: discord.abc.GuildChannel,
    member: discord.abc.User | discord.Member,
    *,
    who: str = "実行者",
) -> str | None:
    """Embed を必ず送る操作で、閲覧・投稿・埋め込みリンクの権限を確認する。

    `channel_usable_problem` と違い、Embed（埋め込みリンク）の権限も確かめ、
    **誰の・どの権限**が足りないかを文面に入れる（実行者と Bot の両方を確かめるときに使う）。
    戻り値は使えない理由。使えるときは `None`。
    """
    if not isinstance(member, discord.Member) or not isinstance(channel, discord.TextChannel):
        return f"{who}の権限を確認できませんでした。サーバー内のテキストチャンネルで実行してください。"
    permissions = channel.permissions_for(member)
    if not permissions.view_channel:
        return f"{who}は {channel.mention} を見る権限がありません。"
    if not permissions.send_messages:
        return f"{who}は {channel.mention} に投稿する権限がありません。"
    if not permissions.embed_links:
        return (
            f"{who}に {channel.mention} の「埋め込みリンク」権限がありません。"
            "この機能は Embed で投稿するため、権限を付けてから、もう一度お試しください。"
        )
    return None


def private_log_channel_problem(
    channel: Any,
    guild: discord.Guild,
    me: discord.Member | None = None,
    *,
    label: str = "ログチャンネル",
    leak_note: str = "チケットの会話ログや処罰の記録には、非公開の情報が含まれるため、",
) -> str | None:
    """非公開ログの送信先として使えるチャンネルかを検証する（公開なら拒否）。

    `@everyone` が閲覧できるチャンネル（`view_channel` が許可されている）は、
    チケットの会話ログ・処罰の記録・削除されたメッセージの本文が閲覧者全員に漏れるため、
    送信先にしない。カテゴリの権限やチャンネル単位の上書きは `permissions_for()` が
    合成して判定する。権限を取得できない（サーバー未参加・種別違いなど）場合も、
    公開として扱って拒否する（fail-closed）。

    戻り値は「使えない理由」。使えるときは `None`。
    """
    if not isinstance(channel, discord.TextChannel):
        return f"{label}には、サーバー内のテキストチャンネルを指定してください。"
    if channel.guild.id != guild.id:
        return f"このサーバーのチャンネルを{label}に指定してください。"
    try:
        everyone_can_view = bool(channel.permissions_for(guild.default_role).view_channel)
    except Exception:  # noqa: BLE001 - 判定できないときは安全側（公開扱い）に倒す
        logger.warning("チャンネルの閲覧権限を確認できませんでした channel=%s", getattr(channel, "id", None))
        return (
            f"{channel.mention} の閲覧権限を確認できませんでした。"
            f"{label}には、`@everyone` が閲覧できない非公開チャンネルを指定してください。"
        )
    if everyone_can_view:
        return (
            f"{channel.mention} は `@everyone` が閲覧できる公開チャンネルです。"
            f"{leak_note}"
            "`@everyone` の「チャンネルを見る」を拒否した非公開チャンネルを指定してください。"
        )
    if me is not None:
        permissions = channel.permissions_for(me)
        missing = [
            label_text
            for name, label_text in (("send_messages", "メッセージを送信"), ("embed_links", "埋め込みリンク"))
            if not getattr(permissions, name, False)
        ]
        if missing:
            return (
                f"Bot に {channel.mention} の「{'」「'.join(missing)}」権限がありません。"
                "チャンネルの権限を修正してから、もう一度設定してください。"
            )
    return None


async def fetch_private_log_channel(
    guild: discord.Guild,
    channel_id: int,
    *,
    leak_note: str = "非公開の情報が含まれるため、",
) -> tuple[discord.TextChannel | None, str | None]:
    """ログ送信先を Discord から取り直して検証する（送信の直前にだけ使う）。

    `guild.get_channel()` はキャッシュなので、Discord 側で公開に変えた直後の短い間は
    古い権限を見る。非公開の内容を送る直前だけは REST で取り直し、取得できない・
    種別違い・公開（または判定不能）なら `(None, 理由)` を返す（fail-closed）。
    戻り値の 2 番目が `None` のときだけ、そのチャンネルへ送ってよい。
    メッセージごとのイベント（監査・検知の連続通知）では API 呼び出しが増えるため使わず、
    頻度の低い送信（チケットの終了・処罰ログ）で使う。
    """
    try:
        channel = await guild.fetch_channel(channel_id)
    except discord.NotFound:
        return None, f"ログチャンネル `{channel_id}` が見つかりません（削除された可能性があります）。"
    except (discord.Forbidden, discord.HTTPException):
        return None, f"ログチャンネル `{channel_id}` の権限を確認できませんでした（Discord へ問い合わせできません）。"
    if not isinstance(channel, discord.TextChannel):
        return None, f"ログチャンネル `{channel_id}` はテキストチャンネルではありません。"
    if problem := private_log_channel_problem(channel, guild, guild.me, leak_note=leak_note):
        return None, problem
    return channel, None


def member_is_moderator(member: discord.abc.User | discord.Member, settings: GuildSettings) -> bool:
    """Discord 権限を優先し、無ければ Step 3 の管理者/Mod ロールで判定する。"""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
        return True
    # `@everyone` が管理者ロールに入っていても全員をモデレーターにしない（fail-closed）。
    return any(role.id in settings.admin_role_set for role in member.roles)


def member_has_permission(member: discord.abc.User | discord.Member, permission: str) -> bool:
    """操作別の Discord 権限を持っているか（管理者は全権限を持つものとして扱う）。"""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    return bool(getattr(member.guild_permissions, permission, False))


EPHEMERAL_SETTING_LABEL = "一般コマンドの返信を実行した人だけに表示"


async def ephemeral_public_enabled(ctx: commands.Context) -> bool:
    """ギルド設定 `ephemeral_public_commands` が ON かどうか。

    スラッシュコマンド（interaction）だけを対象にする。`.!` プレフィックス実行は
    Discord の仕様上 ephemeral にできないため、常に `False`（通常の返信）。
    """
    if ctx.interaction is None or ctx.guild is None:
        return False
    db: Database | None = getattr(ctx.bot, "db", None)
    if db is None:
        return False
    try:
        settings = await get_settings(db, ctx.guild.id)
    except Exception:  # noqa: BLE001 - 返信自体を止めない
        logger.exception("一般コマンドの表示設定を読めませんでした（guild=%s）", ctx.guild.id)
        return False
    return settings.ephemeral_public_commands


async def personal_reply(
    ctx: commands.Context,
    content: str | None = None,
    *,
    mention_author: bool = False,
    force_ephemeral: bool = False,
    **kwargs: Any,
) -> discord.Message:
    """一般向けコマンドの返信（共通ヘルパー）。

    `/setup` や Web ダッシュボードで「一般コマンドの返信を実行した人だけに表示」を
    ON にしたギルドでは、スラッシュ実行の返信を `ephemeral=True`（実行者にだけ表示）
    にする。`.!` プレフィックス実行では `Context.send` が `ephemeral` を無視するため、
    従来どおりチャンネルへの通常返信になる。
    `force_ephemeral=True` は、ギルドの設定に関係なく**スラッシュ実行だけ**実行者に
    見せる（対象者のメンションや処置の理由を含む管理者向けの一覧に使う）。
    """
    ephemeral = await ephemeral_public_enabled(ctx)
    if not ephemeral and force_ephemeral:
        # スラッシュ実行（`interaction` あり）だけ実行者に出す。プレフィックス実行では
        # `ephemeral` を使えない（Discord の仕様）ので、通常返信のままにする。
        ephemeral = ctx.interaction is not None
    return await ctx.reply(content, mention_author=mention_author, ephemeral=ephemeral, **kwargs)


def moderator_only():
    """モデレーションコマンド用のチェック。"""

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return False
        db: Database = ctx.bot.db
        settings = await get_settings(db, ctx.guild.id)
        return member_is_moderator(ctx.author, settings)

    return commands.check(predicate)


async def _respond(interaction: discord.Interaction, embed: discord.Embed) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(
            embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


async def ensure_moderator(interaction: discord.Interaction) -> bool:
    """永続 View のハンドラ冒頭で毎回呼ぶ。False のときは応答済み。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await _respond(interaction, error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"))
        return False
    db: Database = interaction.client.db  # type: ignore[attr-defined]
    settings = await get_settings(db, interaction.guild.id)
    if not member_is_moderator(interaction.user, settings):
        await _respond(
            interaction,
            error_embed("権限がありません", "この操作には管理者権限、または管理者/Mod ロールが必要です。"),
        )
        return False
    return True


async def ensure_action(interaction: discord.Interaction, permission: str, *, action_label: str) -> bool:
    """確認 Button 用。コマンドと同じ操作別の Discord 権限を毎回検証する。

    `ban_members` / `kick_members` / `manage_messages` / `manage_channels` のいずれかを要求する。
    False のときは応答済み。
    """
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await _respond(interaction, error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"))
        return False
    if not member_has_permission(interaction.user, permission):
        label = permission_label(permission)
        await _respond(
            interaction,
            error_embed(
                f"{action_label}の権限がありません",
                f"この操作には「{label}」権限が必要です。サーバー設定 → ロール で権限を付けるか、"
                "権限を持つ人に実行を依頼してから、もう一度お試しください。",
            ),
        )
        return False
    return True


async def ensure_setup_operator(interaction: discord.Interaction) -> bool:
    """`/setup` のウィザード・ダッシュボード用。

    全体設定（ロール・ログチャンネル・しきい値・バックアップ）を変えるため、
    コマンドと同じ「サーバー管理」権限（または管理者）だけに限定する。
    設定済みの Mod ロールでは操作できない（ログの向き先や免除ロールを
    モデレーターが書き換えられると、検知・処罰の回避に使えてしまうため）。
    """
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await _respond(interaction, error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"))
        return False
    if not member_has_permission(interaction.user, "manage_guild"):
        await _respond(
            interaction,
            error_embed(
                "権限がありません",
                "`/setup` はサーバー管理権限（または管理者）を持つ人だけが操作できます。",
            ),
        )
        return False
    return True


def autocomplete_allowed(interaction: discord.Interaction, *, owner_only: bool = False) -> bool:
    """候補を返してよいか（コマンド本体と同じ権限を autocomplete でも確認する）。"""
    if interaction.guild is None:
        return False
    if owner_only and interaction.user.id != interaction.guild.owner_id:
        return False
    permissions = getattr(interaction, "permissions", None)
    return bool(permissions and (permissions.administrator or permissions.manage_guild))
