"""`/help`（ハイブリッド）— ジャンル別ページのヘルプ。

Button（前へ / 次へ / 目次）と Select（ジャンル直接選択）でページを切り替える。
表示内容はロード中のハイブリッドコマンドから毎回組み立てるので、Cog を増やしても自動で追従する。

- ジャンル内はコマンド件数と Embed の文字数の両方で動的にページ分割する（25 フィールド / 6000 文字対策）。
- スラッシュに同期されない `fallback` なしの `HybridGroup` 親は一覧・検索・件数から除外する。
- 実行者に権限がない管理者・オーナー向けコマンドは、目次・ジャンル・検索から隠す。
- DM ではサーバーの権限を判定できないため、コマンドリファレンスとして全コマンドを表示する
  （👑 オーナー専用だけは Bot オーナー本人に限る。サーバー専用コマンドはサーバー内で実行する旨を添える）。
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    ephemeral_public_enabled,
    error_embed,
    hybrid_command,
    info_embed,
    permission_label,
    personal_reply,
)
from services.guild_settings import get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

PREFIX = ".!"

# Discord の Embed 上限（実際の上限は 25 フィールド / 6000 文字。安全側の値で止める）。
MAX_EMBED_FIELDS = 25
MAX_FIELD_NAME = 256
MAX_FIELD_VALUE = 1024
MAX_EMBED_TOTAL = 5800
# 1 ページのフィールド（名前＋値）で使う文字数の目安。超えたら次のページへ送る。
PAGE_FIELD_BUDGET = 4800
# 1 ページに並べるコマンド数の上限（文字数が少なくても詰め込みすぎない）。
MAX_COMMANDS_PER_PAGE = 7

# ギルド設定の読み込みに使う上限（秒）。これを超えたら安全側（非表示・公開）に倒し、
# Discord の 3 秒の初回応答期限を設定読み込みで使い切らないようにする。
SETTINGS_READ_TIMEOUT = 1.0

# 管理者向けコマンドの表示判定に使う Discord 権限。
# 除外（exempt）ロールは「荒らし対策の処罰対象外」という意味だけなので含めない。
ADMIN_PERMISSIONS: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_messages",
    "moderate_members",
    "kick_members",
    "ban_members",
    "manage_roles",
    "manage_channels",
)


@dataclass(frozen=True, slots=True)
class Genre:
    key: str
    label: str
    emoji: str
    summary: str
    cog_names: tuple[str, ...]
    # 目次（ジャンル一覧）に載せる1行説明。ジャンルページ冒頭の `summary` とは別に短く保つ。
    toc_line: str = ""


GENRES: tuple[Genre, ...] = (
    Genre(
        key="overview",
        label="概要・目次",
        emoji="📖",
        summary="この Bot の使い方と、ジャンル別ヘルプの目次です。",
        cog_names=(),
    ),
    Genre(
        key="manage",
        label="モデレーション",
        emoji="🛡️",
        summary="警告・タイムアウト・BAN・キックなどの処罰、履歴と AI モデレーションです。",
        cog_names=("Admin",),
        toc_line="警告・タイムアウト・BANなどの処罰と履歴",
    ),
    Genre(
        key="audit",
        label="設定・監査",
        emoji="🔍",
        summary="初期設定（/setup）、詳細監査ログ、サーバーの権限監査スコアです。",
        cog_names=("Setup", "AuditLogging", "PermAudit"),
        toc_line="初期設定・詳細監査ログ・権限監査",
    ),
    Genre(
        key="backup",
        label="バックアップ・運用",
        emoji="💾",
        summary="サーバー構成のバックアップと復元、定期アナウンスの設定です。",
        cog_names=("Backup", "Announce"),
        toc_line="構成の保存・復元と定期アナウンス",
    ),
    Genre(
        key="antiraid",
        label="荒らし対策",
        emoji="🚨",
        summary=("連投・レイド・内部破壊（Anti-Nuke）の検知と緊急ロックダウンです。"),
        cog_names=("AntiRaid",),
        toc_line="連投・レイド・破壊検知と緊急ロックダウン",
    ),
    Genre(
        key="radar",
        label="レーダー",
        emoji="📡",
        summary="新規参加者のリスクを根拠付きで集約するサーバー防衛レーダー（/radar）です。",
        cog_names=("Radar",),
        toc_line="新規参加者のリスクを根拠付きで集約",
    ),
    Genre(
        key="roles",
        label="ロール管理",
        emoji="🎭",
        summary=(
            "リアクション不要のロールパネル（セレクト式・ボタン式）、期限付きロール、"
            "退出→再参加時にロールを戻すスティッキーロールです。"
        ),
        cog_names=("RolePanel", "TempRoles", "StickyRoles"),
        toc_line="パネル・期限付き・復帰時のロール付与",
    ),
    Genre(
        key="verify",
        label="認証・案内",
        emoji="👋",
        summary=(
            "認証パネル（ボタン／計算問題／Web 認証で認証ロールを付与、認証待ちの一括承認・却下）と"
            "入退室メッセージ・自動ロールです。"
        ),
        cog_names=("Verify", "Welcome"),
        toc_line="認証ロール付与と入退室メッセージ",
    ),
    Genre(
        key="voice",
        label="ボイス",
        emoji="🔊",
        summary="ハブの VC に入ると自分の部屋ができる自動ボイスチャンネル（Temp Voice）です。",
        cog_names=("TempVoice",),
        toc_line="ハブVCで自分の部屋が作れる自動ボイス",
    ),
    Genre(
        key="levels",
        label="レベル・ランキング",
        emoji="🏆",
        summary="メッセージで貯まる XP・レベルアップ・ランキングと、レベルに応じた報酬ロールです。",
        cog_names=("Levels",),
        toc_line="XP・レベルアップ・ランキングと報酬ロール",
    ),
    Genre(
        key="sticky",
        label="固定メッセージ",
        emoji="📌",
        summary="チャンネルの下部に残る固定メッセージ（スティッキー）の登録と貼り直しです。",
        cog_names=("Sticky",),
        toc_line="チャンネル下部の固定メッセージの登録と貼り直し",
    ),
    Genre(
        key="starboard",
        label="スターボード",
        emoji="⭐",
        summary="リアクションを集めたメッセージを、別のチャンネルへ自動で紹介します。",
        cog_names=("Starboard",),
        toc_line="リアクションを集めたメッセージの紹介",
    ),
    Genre(
        key="tickets",
        label="チケット",
        emoji="🎫",
        summary="問い合わせ用の専用チャンネルをボタン 1 つで作成・管理します。",
        cog_names=("Tickets",),
        toc_line="ボタン1つで作る問い合わせ用チャンネル",
    ),
    Genre(
        key="tools",
        label="日常の便利",
        emoji="🧰",
        summary="サイコロ・Embed 作成などの基本ツール、リマインダー、AFK、匿名意見箱（/suggest）です。",
        cog_names=("Tools", "Reminders", "Afk", "Suggestions"),
        toc_line="基本ツール・リマインダー・AFK・目安箱",
    ),
    Genre(
        key="events",
        label="投票・抽選・イベント",
        emoji="🎉",
        summary="投票（/poll）、抽選（/giveaway）、イベント募集（/event）の作成と管理です。",
        cog_names=("Polls", "Giveaway", "Event"),
        toc_line="投票・抽選・イベント募集",
    ),
    Genre(
        key="tags",
        label="タグ・自動応答",
        emoji="🏷️",
        summary="タグの登録・呼び出しと、キーワードへの自動応答です。",
        cog_names=("Tags", "Autoresponder"),
        toc_line="タグ登録とキーワード自動応答",
    ),
    Genre(
        key="info",
        label="情報・統計",
        emoji="📊",
        summary="ユーザー情報・サーバー統計・統計カウンター・招待トラッカー・アバター表示・応答速度の確認です。",
        cog_names=("Info", "Help", "Counters", "Invites"),
        toc_line="ユーザー情報・統計・招待トラッカー",
    ),
    Genre(
        key="owner",
        label="オーナー",
        emoji="👑",
        summary="Bot オーナー専用の Cog 管理とコマンド同期です。",
        cog_names=("Owner",),
        toc_line="Cog管理とコマンド同期（Botオーナー専用）",
    ),
    Genre(
        key="other",
        label="その他",
        emoji="📎",
        summary="上記のジャンルに分類されていないコマンドです。",
        cog_names=(),
        toc_line="分類されていないコマンド",
    ),
)

GENRE_BY_KEY = {genre.key: genre for genre in GENRES}
GENRE_BY_COG = {cog_name: genre for genre in GENRES for cog_name in genre.cog_names}

_PAGE_SUFFIX_RE = re.compile(r"\((\d+)\s*/\s*(\d+)\)")

# 以前のバージョンが付けたタイトル。宛先のジャンル名を変えても、既存のメッセージの
# 「前へ / 次へ」が正しく動くよう、旧タイトルを受け付ける。
LEGACY_GENRE_TITLES: tuple[tuple[str, str], ...] = (
    # ジャンル分割で改名した旧タイトル（キーは引き継いだジャンルへ寄せる）。
    ("🛡️ サーバー管理", "manage"),
    ("🎭 ロール・案内", "roles"),
    ("🧰 便利ツール", "tools"),
    # 以前「固定メッセージ」を「固定・スター」と表示していた時期のタイトル。
    ("📌 固定・スター", "sticky"),
)


@dataclass(frozen=True, slots=True)
class Viewer:
    """ヘルプを見ている人の権限（表示するコマンドの絞り込みにだけ使う）。

    コマンド自体の権限チェックは各コマンド側に残す。ここは UX 上の表示整理。
    """

    is_bot_owner: bool = False
    is_guild_owner: bool = False
    is_admin: bool = False
    # サーバー内での表示か（DM ではリファレンス表示として全コマンドを出し、案内文を変える）。
    in_guild: bool = True

    @property
    def sees_admin_commands(self) -> bool:
        """管理者向け（🛡️）コマンドを見てよいか。"""
        return self.is_bot_owner or self.is_guild_owner or self.is_admin


@dataclass(frozen=True, slots=True)
class HelpPage:
    """ページ列の 1 ページ（ジャンルと、そのジャンル内のサブページ番号）。"""

    genre_key: str
    sub_page: int = 1
    sub_pages: int = 1


def genre_for(command: commands.Command) -> Genre:
    """コマンドの Cog 名からジャンルを決める（未分類は「その他」）。"""
    cog_name = command.cog_name or ""
    return GENRE_BY_COG.get(cog_name, GENRE_BY_KEY["other"])


def hybrid_commands(bot: DiscordBot) -> list[commands.Command]:
    """ロード中のハイブリッドコマンド（グループ親も含む）。"""
    return [
        command
        for command in bot.walk_commands()
        if isinstance(command, (commands.HybridCommand, commands.HybridGroup))
    ]


def is_hidden_group(command: commands.Command) -> bool:
    """`fallback` のない `HybridGroup` 親か（サブコマンドを持つ場合だけ隠す）。

    これらはスラッシュに同期されず、`/antiraid` のような親は実行できない。
    一覧に親とサブコマンドの両方を出すと二重表示になるため、実行できる
    サブコマンドだけを表示する。
    """
    return (
        isinstance(command, commands.HybridGroup)
        and not command.fallback
        and any(True for _ in command.walk_commands())
    )


def is_prefix_only(command: commands.Command) -> bool:
    """スラッシュに同期されない（`.!` だけで使える）互換コマンドか。

    後方互換のために残した旧コマンド（`with_app_command=False`）はスラッシュでは
    実行できないため、一覧に `/levels enable` のように出すと存在しないコマンドを
    案内してしまう。プレフィックス専用のものは一覧から外す。
    """
    return (
        isinstance(command, commands.HybridCommand)
        and not isinstance(command, commands.HybridGroup)
        and command.app_command is None
    )


def display_commands(bot: DiscordBot) -> list[commands.Command]:
    """実際に実行・同期されるコマンド（隠すグループ親は除いたもの）。"""
    return [command for command in hybrid_commands(bot) if not is_hidden_group(command) and not is_prefix_only(command)]


def is_guild_only(command: commands.Command) -> bool:
    """サーバー内でのみ実行できるコマンドか（`@commands.guild_only()` の有無）。

    `commands.guild_only()` のチェック関数は `guild_only.<locals>.predicate` という名前で届く。
    """
    return any((getattr(check, "__qualname__", "") or "").startswith("guild_only.") for check in command.checks)


def prefix_only_groups(bot: DiscordBot, viewer: Viewer | None = None) -> list[commands.Command]:
    """`.!` だけで実行できるグループ親（一覧には行を出さず、目次で案内する）。

    `fallback` がなくても `invoke_without_command=True` のグループは、
    `.!backup` のようにプレフィックスで直接実行できる。行を出すとサブコマンドと
    二重表示になるため、目次にまとめて「プレフィックス専用」として案内する。
    DM でも一覧を全部見られるようにする方針なので、サーバー専用（`guild_only`）の
    ショートカットも含めて返し、DM での案内の分け方は `build_genre_embed` 側で行う。
    """
    groups = []
    for command in hybrid_commands(bot):
        if not is_hidden_group(command) or not getattr(command, "invoke_without_command", False):
            continue
        if viewer is not None and not command_visible(command, viewer):
            continue
        groups.append(command)
    groups.sort(key=lambda command: command.qualified_name)
    return groups


def shortcut_list(commands_in_group: list[commands.Command]) -> str:
    """プレフィックス専用ショートカットを `.!backup` 形式で列挙する。"""
    return "、".join(f"`{PREFIX}{command.qualified_name}`" for command in commands_in_group)


def commands_by_genre(bot: DiscordBot, viewer: Viewer | None = None) -> dict[str, list[commands.Command]]:
    """ジャンル別のコマンド一覧。`viewer` を渡すと見えないコマンドを除外する。"""
    grouped: dict[str, list[commands.Command]] = {genre.key: [] for genre in GENRES}
    for command in display_commands(bot):
        if viewer is not None and not command_visible(command, viewer):
            continue
        grouped[genre_for(command).key].append(command)
    for commands_in_genre in grouped.values():
        commands_in_genre.sort(key=lambda command: command.qualified_name)
    return grouped


def slash_name(command: commands.Command) -> str:
    """スラッシュで実行するときの名前を返す（`fallback` 付きグループは `embed create`）。"""
    if isinstance(command, commands.HybridGroup) and command.fallback:
        return f"{command.qualified_name} {command.fallback}"
    return command.qualified_name


def usage_lines(command: commands.Command) -> str:
    """実行できる形（スラッシュ / プレフィックス）の使い方を返す。

    `fallback` のある HybridGroup はスラッシュでは `/<group> <fallback>` で実行される。
    `fallback` のない HybridGroup はスラッシュで直接実行できないため、サブコマンドを列挙する
    （プレフィックスはグループ本体も実行できる）。
    """
    signature = f" {command.signature}" if command.signature else ""
    if isinstance(command, commands.HybridGroup):
        if command.fallback:
            return f"`/{command.qualified_name} {command.fallback}{signature}`"
        subcommands = [f"`/{sub.qualified_name}`" for sub in command.walk_commands() if not is_prefix_only(sub)]
        return " / ".join(subcommands) if subcommands else f"`/{command.qualified_name}{signature}`"
    return f"`/{command.qualified_name}{signature}`"


def permission_badge(command: commands.Command) -> str:
    """コマンドの権限目安を求める（👑 オーナー / 🛡️ 管理者 / 👤 全員）。

    `@commands.is_owner()` などのチェック関数の名前とクロージャから判定する。
    """
    for check in command.checks:
        qualname = getattr(check, "__qualname__", "") or ""
        if "is_owner" in qualname:
            return "👑 オーナー"
        if "guild_owner" in qualname:
            return "👑 サーバーオーナー"
        closure = getattr(check, "__closure__", None) or ()
        permission_sets = [
            cell.cell_contents for cell in closure if isinstance(getattr(cell, "cell_contents", None), dict)
        ]
        if permission_sets:
            names = sorted({permission_label(key) for values in permission_sets for key in values})
            return f"🛡️ 管理者（{', '.join(names)}）" if names else "🛡️ 管理者"
        if "moderator_only" in qualname:
            return "🛡️ 管理者/Mod"
    return "👤 全員"


def command_visible(command: commands.Command, viewer: Viewer) -> bool:
    """実行者に見せてよいコマンドか（バッジの権限目安で判定）。"""
    badge = permission_badge(command)
    if badge.startswith("👑 サーバーオーナー"):
        return viewer.is_bot_owner or viewer.is_guild_owner
    if badge.startswith("👑"):
        return viewer.is_bot_owner
    if badge.startswith("🛡️"):
        return viewer.sees_admin_commands
    return True


async def _is_bot_owner(bot: DiscordBot, user: discord.abc.User) -> bool:
    """Bot オーナーか（ネットワーク呼び出しをせずに判定する）。

    `Bot.is_owner()` と同じ優先順（`owner_id` → `owner_ids` → アプリ情報）で判定し、
    チーム所有の Bot では管理者 / 開発者のメンバーだけをオーナーとして扱う。
    """
    user_id = getattr(user, "id", None)
    if user_id is None:
        return False
    if (owner_id := getattr(bot, "owner_id", None)) is not None:
        return user_id == owner_id
    if owner_ids := getattr(bot, "owner_ids", None):
        return user_id in owner_ids
    application = getattr(bot, "application", None)
    if application is None:
        return False
    team = getattr(application, "team", None)
    if team is not None:
        # チーム所有では管理者 / 開発者だけがオーナー（discord.py の is_owner と同じ）。
        team_roles = {discord.TeamMemberRole.admin, discord.TeamMemberRole.developer}
        return any(
            getattr(member, "id", None) == user_id and getattr(member, "role", None) in team_roles
            for member in getattr(team, "members", None) or ()
        )
    owner = getattr(application, "owner", None)
    return owner is not None and getattr(owner, "id", None) == user_id


def _has_admin_permission(user: discord.abc.User) -> bool:
    permissions = getattr(user, "guild_permissions", None)
    if permissions is None:
        return False
    return any(bool(getattr(permissions, name, False)) for name in ADMIN_PERMISSIONS)


async def _has_admin_role(bot: DiscordBot, user: discord.abc.User, guild: discord.Guild) -> bool:
    """ギルド設定の管理者/Mod ロールを持っているか。

    除外（exempt）ロールは「荒らし対策の処罰対象外」という意味だけなので、
    管理者コマンドの表示根拠にはしない（過剰な開示を避ける）。
    """
    guild_id = getattr(guild, "id", None)
    db = getattr(bot, "db", None)
    if guild_id is None or db is None:
        return False
    roles = getattr(user, "roles", None) or ()
    role_ids = {getattr(role, "id", None) for role in roles} - {None, guild_id}
    if not role_ids:
        return False
    try:
        settings = await asyncio.wait_for(get_settings(db, guild_id), SETTINGS_READ_TIMEOUT)
    except TimeoutError:
        logger.warning("ヘルプの表示権限の判定がタイムアウトしました（guild=%s）", guild_id)
        return False
    except Exception:  # noqa: BLE001 - 設定を読めないときは安全側（非表示）に倒す
        logger.exception("ヘルプの表示権限を判定できませんでした（guild=%s）", guild_id)
        return False
    return bool(role_ids & settings.admin_role_set)


async def resolve_viewer(
    bot: DiscordBot,
    user: discord.abc.User | None,
    guild: discord.Guild | None,
) -> Viewer:
    """ヘルプを見ている人の表示権限を調べる。

    DM はサーバーの権限を判定できない。そのため DM ではコマンドリファレンスとして
    全コマンドを表示できるよう、管理者・サーバーオーナー相当として扱う
    （`👑 オーナー` だけは `is_bot_owner` に従うので、Bot オーナー本人以外には
    Bot オーナー専用コマンドは出ない）。サーバー専用コマンドは DM では実行できない旨を
    目次に添える（`build_genre_embed`）。
    """
    if user is None:
        return Viewer(in_guild=False)
    is_bot_owner = await _is_bot_owner(bot, user)
    if guild is None:
        # サーバー権限が分からないので、参照用に管理者向けも含めて表示する。
        return Viewer(is_bot_owner=is_bot_owner, is_guild_owner=True, is_admin=True, in_guild=False)
    is_guild_owner = getattr(user, "id", None) == getattr(guild, "owner_id", None)
    is_admin = _has_admin_permission(user) or await _has_admin_role(bot, user, guild)
    return Viewer(is_bot_owner=is_bot_owner, is_guild_owner=is_guild_owner, is_admin=is_admin, in_guild=True)


def command_field_name(command: commands.Command) -> str:
    return _clip(f"/{slash_name(command)}", MAX_FIELD_NAME)


# 主要コマンドの実行例（`/help` の各コマンド欄に 1 行添える）。
COMMAND_EXAMPLES: dict[str, str] = {
    "setup": "/setup",
    "help": "/help チケット",
    "dashboard": "/dashboard",
    "ban": "/ban @ユーザー 理由",
    "kick": "/kick @ユーザー 理由",
    "timeout": "/timeout @ユーザー 10 理由",
    "warn": "/warn @ユーザー 理由",
    "warnrule add": "/warnrule add 3 timeout 10m",
    "purge": "/purge 50",
    "remind": "/remind 10m 会議",
    "poll": "/poll お昼は？ ラーメン カレー",
    "giveaway start": "/giveaway start 1h 景品名",
    "giveaway end": "/giveaway end 123456789012345678",
    "event create": "/event create 映画の同時視聴 2026-12-26 21:00 4",
    "event close": "/event close 1",
    "announce add": "/announce add お知らせ #お知らせ 毎日 09:00 本文",
    "backup create": "/backup create",
    "backup restore": "/backup restore 1",
    "rolepanel create": "/rolepanel create",
    "role temp add": "/role temp add @ユーザー @ロール 1d",
    "ticket panel": "/ticket panel #サポート",
    "ticket autoclose": "/ticket autoclose on hours:24 grace_hours:12",
    "tag get": "/tag get よくある質問",
    "rank": "/rank",
    "levels config": "/levels config",
}


def command_example(command: commands.Command) -> str | None:
    """コマンドの実行例（無ければ None）。"""
    return COMMAND_EXAMPLES.get(command.qualified_name)


def _command_field_value(command: commands.Command, *, with_genre: bool) -> str:
    genre = genre_for(command)
    badge = permission_badge(command)
    header = f"{badge} ・ {genre.emoji} {genre.label}" if with_genre else badge
    description = _clip(command.description or "説明なし", 200)
    example = command_example(command)
    example_line = f"\n例: `{example}`" if example else ""
    return _clip(f"{header}\n{description}\n{usage_lines(command)}{example_line}", MAX_FIELD_VALUE)


def _enforce_embed_limits(embed: discord.Embed, *, max_total: int = MAX_EMBED_TOTAL) -> discord.Embed:
    """Embed を Discord の上限内に必ず収める（フィールド数・各値・合計文字数）。"""
    embed.title = _clip(embed.title or "", 256)
    embed.description = _clip(embed.description or "", 4096)
    while len(embed.fields) > MAX_EMBED_FIELDS:
        embed.remove_field(len(embed.fields) - 1)
    for index, embed_field in enumerate(list(embed.fields)):
        embed.set_field_at(
            index,
            name=_clip(embed_field.name or "", MAX_FIELD_NAME),
            value=_clip(embed_field.value or "—", MAX_FIELD_VALUE) or "—",
            inline=embed_field.inline,
        )
    # それでも合計が上限を超える場合は、最後のフィールドから詰める（空にするなら削除）。
    while len(embed) > max_total and embed.fields:
        last_index = len(embed.fields) - 1
        last = embed.fields[last_index]
        keep = len(last.value or "") - (len(embed) - max_total)
        if keep > 1:
            embed.set_field_at(
                last_index, name=last.name or "", value=_clip(last.value or "", keep), inline=last.inline
            )
        else:
            embed.remove_field(last_index)
    if len(embed) > max_total:
        # タイトル・説明・フッターだけで超える異常時も、説明とフッターを削って守る。
        embed.description = _clip(
            embed.description or "", max(0, len(embed.description or "") - (len(embed) - max_total))
        )
    if len(embed) > max_total and embed.footer and embed.footer.text:
        excess = len(embed) - max_total
        embed.set_footer(text=_clip(embed.footer.text, max(0, len(embed.footer.text) - excess)))
    return embed


def command_pages(commands_in_genre: list[commands.Command]) -> list[list[commands.Command]]:
    """ジャンル内のコマンドを、件数と文字数の両方でページに分ける。"""
    pages: list[list[commands.Command]] = []
    current: list[commands.Command] = []
    used = 0
    for command in commands_in_genre:
        cost = len(command_field_name(command)) + len(_command_field_value(command, with_genre=False)) + 1
        if current and (len(current) >= MAX_COMMANDS_PER_PAGE or used + cost > PAGE_FIELD_BUDGET):
            pages.append(current)
            current = []
            used = 0
        current.append(command)
        used += cost
    if current:
        pages.append(current)
    return pages


def help_pages(bot: DiscordBot, viewer: Viewer | None = None) -> list[HelpPage]:
    """「前へ / 次へ」でめくる全ページ（目次＋各ジャンルのサブページ）の並び。

    表示できるコマンドが 0 件のジャンルは、目次にもページ列にも出さない。
    """
    grouped = commands_by_genre(bot, viewer)
    pages = [HelpPage("overview", 1, 1)]
    for genre in GENRES:
        if genre.key == "overview":
            continue
        chunks = command_pages(grouped[genre.key])
        for index in range(1, len(chunks) + 1):
            pages.append(HelpPage(genre.key, index, len(chunks)))
    return pages


def _search_rank(command: commands.Command, needle: str) -> int:
    """検索結果の並び順（小さいほど上位）。

    名前完全一致（0）→ エイリアス完全一致（1）→ 名前の一部（2）→
    エイリアスの一部（3）→ ジャンル名・キー（4: 完全一致 / 5: 一部）→
    説明の一部（6）。`needle` は小文字化済みで渡す。
    """
    scored = needle[1:] if needle.startswith("/") else needle
    names = {command.qualified_name.lower(), slash_name(command).lower()}
    if scored in names:
        return 0
    aliases = [alias.lower() for alias in command.aliases]
    if scored in aliases:
        return 1
    if any(scored in name for name in names):
        return 2
    if any(scored in alias for alias in aliases):
        return 3
    genre = genre_for(command)
    if scored == genre.key or scored == genre.label.lower():
        return 4
    if scored in genre.key or scored in genre.label.lower():
        return 5
    return 6


def search_commands(bot: DiscordBot, query: str, viewer: Viewer | None = None) -> list[commands.Command]:
    """コマンド名・説明・エイリアス・ジャンル名からキーワード検索する。

    並びは一致度順（`_search_rank`）で、同じ一致度では名前順。
    ジャンル要約（`Genre.summary`）は一般語で大量にヒットするため検索対象にしない。
    複数語の場合は句全体の一致に加え、全ての語を含む場合も一致させる
    （「チケット 作成」は説明文の「チケット作成…」には句として当たらないため）。
    """
    needle = (query or "").strip().lower()
    if not needle:
        return []
    terms = needle.split()
    found: list[commands.Command] = []
    for command in display_commands(bot):
        if viewer is not None and not command_visible(command, viewer):
            continue
        genre = genre_for(command)
        haystacks = [
            command.qualified_name,
            slash_name(command),
            f"/{slash_name(command)}",
            command.description or "",
            genre.label,
            genre.key,
            *command.aliases,
        ]
        lowered = [text.lower() for text in haystacks]
        phrase_match = any(needle in text for text in lowered)
        all_terms_match = len(terms) > 1 and all(any(term in text for text in lowered) for term in terms)
        if phrase_match or all_terms_match:
            found.append(command)
    found.sort(key=lambda command: (_search_rank(command, needle), command.qualified_name))
    return found


def build_search_embed(bot: DiscordBot, query: str, viewer: Viewer | None = None) -> discord.Embed:
    matches = search_commands(bot, query, viewer)
    found_text = f"{len(matches)} 件見つかりました。"
    embed = info_embed(f"🔎 検索: {query}", found_text)
    if not matches:
        note = ""
        if viewer is not None and not viewer.sees_admin_commands:
            # 管理者・オーナー向けは権限で隠れているため、0 件でもその旨を添える
            # （目次の「使い方」と同じ案内。隠したまま「別のキーワードで」とは言わない）。
            note = "\n管理者・オーナー向けは権限のある人にだけ表示されます。"
        embed.description = _clip(
            f"「{query}」に一致するコマンドは見つかりませんでした。{note}\n"
            "`/help` でジャンル一覧を開くか、別のキーワードで試してください。",
            4096,
        )
        return embed
    # 実際に入ったフィールド数を数え、入りきらなかった件数と案内を最後に合わせる。
    # （Embed の文字数上限で `_enforce_embed_limits` が削る分も「省略」に含める）
    shown = 0
    while shown < len(matches) and len(embed.fields) < MAX_EMBED_FIELDS:
        embed.add_field(
            name=command_field_name(matches[shown]),
            value=_command_field_value(matches[shown], with_genre=True),
            inline=False,
        )
        shown += 1
    while True:
        omitted = len(matches) - shown
        if omitted:
            embed.description = _clip(
                f"{len(matches)} 件見つかりました（{omitted} 件は省略）。キーワードを絞ると見つけやすくなります。",
                4096,
            )
        else:
            embed.description = found_text
        if len(embed) <= MAX_EMBED_TOTAL or shown == 0:
            break
        embed.remove_field(len(embed.fields) - 1)
        shown -= 1
    embed.set_footer(text=f"プレフィックスは {PREFIX}（例: {PREFIX}help）")
    return _enforce_embed_limits(embed)


def build_genre_embed(
    bot: DiscordBot,
    genre: Genre,
    sub_page: int = 1,
    viewer: Viewer | None = None,
) -> discord.Embed:
    """ジャンル（または目次）の 1 ページ分の Embed を作る。

    タイトルに `(1/3)` のようなページ表記を入れ、再起動後の永続 View でも
    表示中のページを復元できるようにする。
    """
    grouped = commands_by_genre(bot, viewer)
    if genre.key == "overview":
        embed = info_embed(f"{genre.emoji} {genre.label}", genre.summary)
        lines = []
        for item in GENRES:
            if item.key == "overview":
                continue
            count = len(grouped[item.key])
            if not count:
                continue
            suffix = f"：{item.toc_line}" if item.toc_line else ""
            lines.append(f"{item.emoji} **{item.label}** — {count} コマンド{suffix}")
        embed.add_field(
            name="ジャンル一覧",
            value=_clip("\n".join(lines) or "表示できるコマンドがまだありません。", MAX_FIELD_VALUE),
            inline=False,
        )
        usage = (
            "はじめて使うときは、まずサーバー管理権限のある人が `/setup` を実行してください"
            "（全7ページ・基本設定は最後のページの保存ボタンで反映。お試し監視は初期ONです）。\n"
            f"下の **セレクトメニュー** でジャンルを選ぶか、**前へ / 次へ** でページを切り替えられます。\n"
            f"コマンドは `/コマンド名` と `{PREFIX}コマンド名` のどちらでも実行できます"
            f"（例: `/help` と `{PREFIX}help`）。\n"
            "結果を本人だけに返すか公開するかは、`/setup` の「👁️ 返信の表示」で切り替えられます。"
        )
        in_dm = viewer is not None and not viewer.in_guild
        if viewer is not None and not viewer.sees_admin_commands:
            usage += "\n管理者・オーナー向けのコマンドは、権限のある人にだけ表示しています。"
        if viewer is not None and in_dm and viewer.sees_admin_commands:
            # 実際に見える範囲に合わせる（実行者が分からないときは管理者向けを出さないので案内しない）。
            scope = "全コマンド" if viewer.is_bot_owner else "Bot オーナー専用を除く全コマンド"
            usage += (
                f"\nDM ではコマンドリファレンスとして{scope}を表示しています。"
                "サーバー専用のコマンドはサーバー内で実行してください。"
            )
        embed.add_field(name="使い方", value=_clip(usage, MAX_FIELD_VALUE), inline=False)
        # スラッシュにないプレフィックス専用のグループ（`.!backup` など）は、行を出さずに
        # ここでまとめて案内する（サブコマンドとの二重表示を避けつつ発見できるようにする）。
        shortcuts = prefix_only_groups(bot, viewer)
        if shortcuts and in_dm:
            # DM では実行できるものと、サーバー内でしか実行できないものを分けて案内する。
            server_only = [command for command in shortcuts if is_guild_only(command)]
            available = [command for command in shortcuts if not is_guild_only(command)]
            if available:
                embed.add_field(
                    name=f"`{PREFIX}` だけでも使えるショートカット",
                    value=_clip(shortcut_list(available), MAX_FIELD_VALUE),
                    inline=False,
                )
            if server_only:
                embed.add_field(
                    name=f"`{PREFIX}` だけで使えるショートカット（サーバー専用）",
                    value=_clip(f"{shortcut_list(server_only)}\nサーバー内でのみ実行できます。", MAX_FIELD_VALUE),
                    inline=False,
                )
        elif shortcuts:
            embed.add_field(
                name=f"`{PREFIX}` だけで使えるショートカット",
                value=_clip(shortcut_list(shortcuts), MAX_FIELD_VALUE),
                inline=False,
            )
        embed.add_field(
            name="用語集（Web との対応）",
            value=_clip(
                "Web の「管理設定」「機能設定」= `/setup`\n"
                "「荒らし対策」= `/radar`、「警告ルール」= `/warnrule`\n"
                "「お試し監視」= 実際の処置をせず記録だけ残すモード\n"
                "「Jev AI」= ローカル判定で決められない投稿だけを外部 AI で補助判定",
                MAX_FIELD_VALUE,
            ),
            inline=False,
        )
        embed.set_footer(text=f"全 {sum(len(values) for values in grouped.values())} コマンドを表示できます。")
        return _enforce_embed_limits(embed)

    chunks = command_pages(grouped[genre.key])
    total_pages = len(chunks)
    page = max(1, min(int(sub_page), total_pages)) if total_pages else 1
    title = f"{genre.emoji} {genre.label}"
    if total_pages > 1:
        title += f" ({page}/{total_pages})"
    embed = info_embed(title, genre.summary)
    commands_in_page = chunks[page - 1] if chunks else []
    if not commands_in_page:
        embed.add_field(name="コマンド", value="このジャンルには表示できるコマンドがありません。", inline=False)
    for command in commands_in_page:
        embed.add_field(
            name=command_field_name(command),
            value=_command_field_value(command, with_genre=False),
            inline=False,
        )
    total_commands = sum(len(values) for values in grouped.values())
    footer = f"全 {total_commands} コマンド ・ プレフィックスは {PREFIX}（例: {PREFIX}help）"
    if total_pages > 1:
        footer += f" ・ {genre.label} {page}/{total_pages} ページ"
    embed.set_footer(text=_clip(footer, 2048))
    return _enforce_embed_limits(embed)


class HelpRegistry:
    """ヘルプ View の登録簿。Cog のアンロード後（`closed`）は新しい View を受け付けない。

    設定の読み込みなどで待っている間に Cog がアンロードされても、停止できない
    View を作ってメッセージに付け直さないようにするためのもの。
    """

    def __init__(self) -> None:
        self.views: list[discord.ui.View] = []
        self.closed = False

    def add(self, view: discord.ui.View) -> bool:
        if self.closed:
            return False
        self.views.append(view)
        return True

    def discard(self, view: discord.ui.View) -> None:
        if view in self.views:
            self.views.remove(view)

    def close(self) -> None:
        self.closed = True
        for view in self.views:
            view.stop()
        self.views.clear()

    def __contains__(self, view: object) -> bool:
        return view in self.views

    def __iter__(self):
        return iter(self.views)

    def __len__(self) -> int:
        return len(self.views)


def build_help_view(
    bot: DiscordBot,
    page: int = 0,
    registry: HelpRegistry | None = None,
    *,
    persistent: bool = False,
    viewer: Viewer | None = None,
) -> HelpView:
    return HelpView(bot, page, registry, persistent=persistent, viewer=viewer)


class HelpView(discord.ui.View):
    """ヘルプのページ送り（永続 View。`cog_load()` で登録する）。

    `page` は「目次＋各ジャンルのサブページ」を並べたページ列の位置。
    `viewer` は表示を作ったときの権限で、押されたときは押した人で判定し直す。
    """

    def __init__(
        self,
        bot: DiscordBot,
        page: int = 0,
        registry: HelpRegistry | None = None,
        *,
        persistent: bool = False,
        viewer: Viewer | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.viewer = viewer
        self.pages = help_pages(bot, viewer)
        self.page = self._clamp(page)
        self._registry = registry
        # 再起動後も押下を処理する登録済み View は停止しない（それ以外は置き換えたら停止する）。
        self._persistent = persistent
        self._build_items()

    def _clamp(self, index: int) -> int:
        if not self.pages:
            return 0
        return max(0, min(int(index), len(self.pages) - 1))

    def _make_home_button(self, label: str) -> discord.ui.Button[discord.ui.View]:
        """目次へ戻るボタンを作る。通常の目次ボタンと検索結果の「目次へ」は同じ `custom_id` を使う。"""
        home: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.primary,
            emoji="📖",
            custom_id="help:page:home",
            row=0,
        )
        home.callback = self.home_page  # type: ignore[method-assign]
        return home

    @property
    def current(self) -> HelpPage:
        return self.pages[self.page] if self.pages else HelpPage("overview")

    def _build_items(self) -> None:
        previous: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="前へ",
            style=discord.ButtonStyle.secondary,
            custom_id="help:page:prev",
            row=0,
        )
        previous.callback = self.previous_page  # type: ignore[method-assign]
        previous.disabled = self.page <= 0
        self.add_item(previous)

        self.add_item(self._make_home_button("目次"))

        following: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="次へ",
            style=discord.ButtonStyle.secondary,
            custom_id="help:page:next",
            row=0,
        )
        following.callback = self.next_page  # type: ignore[method-assign]
        following.disabled = self.page >= len(self.pages) - 1
        self.add_item(following)

        # 見えないジャンル（0 件・権限なし）はセレクトにも出さない。
        visible_keys = {page.genre_key for page in self.pages}
        current_key = self.current.genre_key
        options = [
            discord.SelectOption(
                label=genre.label,
                value=genre.key,
                emoji=genre.emoji,
                default=genre.key == current_key,
            )
            for genre in GENRES
            if genre.key in visible_keys
        ]
        select: discord.ui.Select[discord.ui.View] = discord.ui.Select(
            placeholder="ジャンルを選択して移動",
            custom_id="help:genre:select",
            min_values=1,
            max_values=1,
            options=options or [discord.SelectOption(label="概要・目次", value="overview", emoji="📖", default=True)],
            row=1,
        )
        select.callback = self.select_genre  # type: ignore[method-assign]
        self.add_item(select)

    def _page_from_message(self, interaction: discord.Interaction) -> HelpPage | None:
        """いま表示されているページをメッセージの Embed から求める。

        再起動後は登録済みの永続 View（初期ページ 0）が押下を処理するため、
        View の属性ではなく表示中の Embed のタイトル（`🛡️ サーバー管理 (2/3)`）を見る。
        """
        message = getattr(interaction, "message", None)
        embeds = getattr(message, "embeds", None) or []
        if not embeds:
            return None
        title = getattr(embeds[0], "title", "") or ""
        for genre in GENRES:
            if title.startswith(f"{genre.emoji} {genre.label}"):
                return self._page_of(genre.key, title)
        for legacy_title, genre_key in LEGACY_GENRE_TITLES:
            if title.startswith(legacy_title):
                return self._page_of(genre_key, title)
        return None

    @staticmethod
    def _page_of(genre_key: str, title: str) -> HelpPage:
        match = _PAGE_SUFFIX_RE.search(title)
        if match:
            return HelpPage(genre_key, int(match.group(1)), int(match.group(2)))
        return HelpPage(genre_key, 1, 1)

    def _index_of(self, pages: list[HelpPage], target: HelpPage | None) -> int:
        if target is None or not pages:
            return self._clamp(self.page)
        for index, page in enumerate(pages):
            if page.genre_key == target.genre_key and page.sub_page == target.sub_page:
                return index
        for index, page in enumerate(pages):
            if page.genre_key == target.genre_key:
                return index
        # 表示中のページがその人には見えない（権限が変わった等）場合は目次へ戻す。
        return 0

    async def _acknowledge(self, interaction: discord.Interaction) -> None:
        """設定の読み込みより先に応答を確定させ、3 秒の期限切れを避ける。"""
        if not interaction.response.is_done():
            await interaction.response.defer()

    async def _show(
        self,
        interaction: discord.Interaction,
        index: int,
        *,
        viewer: Viewer | None = None,
        pages: list[HelpPage] | None = None,
    ) -> None:
        # Cog の解除後に利用者の権限を読み直すと、停止できない View を作ってしまう。
        if self._registry is not None and self._registry.closed:
            return
        # 押した人の権限で毎回作り直す（表示した人と押した人が違う場合もある）。
        # 呼び出し側で解決済みならそのスナップショットを使い、もう一度は読まない。
        if viewer is None:
            viewer = await resolve_viewer(self.bot, interaction.user, interaction.guild)
        if pages is None:
            pages = help_pages(self.bot, viewer)
        if not pages:
            return
        if self._registry is not None and self._registry.closed:
            return
        index = max(0, min(int(index), len(pages) - 1))
        page = pages[index]
        genre = GENRE_BY_KEY.get(page.genre_key, GENRE_BY_KEY["overview"])
        embed = build_genre_embed(self.bot, genre, page.sub_page, viewer)
        # 表示ページに合わせた View を作り、Cog の解除時にまとめて停止できるよう登録する。
        view = build_help_view(self.bot, index, self._registry, viewer=viewer)
        # 編集を待つ間（アンロード時）も新しい View を止められるよう、先に登録する。
        if self._registry is not None and not self._registry.add(view):
            view.stop()
            return
        try:
            await interaction.edit_original_response(embed=embed, view=view)
        except Exception:
            # 表示できなかった View は停止して登録から外す。
            if self._registry is not None:
                self._registry.discard(view)
            view.stop()
            raise
        # 置き換えられた旧 View は、同じ custom_id の新 View の受付まで解除しないよう
        # stop() せず、Cog の登録リストからだけ外す（永続処理用の View は残す）。
        if self._registry is not None and not self._persistent:
            self._registry.discard(self)

    async def _show_relative(self, interaction: discord.Interaction, delta: int) -> None:
        viewer = await resolve_viewer(self.bot, interaction.user, interaction.guild)
        pages = help_pages(self.bot, viewer)
        if not pages:
            return
        index = self._index_of(pages, self._page_from_message(interaction))
        await self._show(interaction, index + delta, viewer=viewer, pages=pages)

    async def previous_page(self, interaction: discord.Interaction) -> None:
        await self._acknowledge(interaction)
        await self._show_relative(interaction, -1)

    async def next_page(self, interaction: discord.Interaction) -> None:
        await self._acknowledge(interaction)
        await self._show_relative(interaction, 1)

    async def home_page(self, interaction: discord.Interaction) -> None:
        await self._acknowledge(interaction)
        await self._show(interaction, 0)

    async def select_genre(self, interaction: discord.Interaction) -> None:
        # セレクトの値（ジャンルキー）からページを決め直す。押した人の権限で確認する。
        await self._acknowledge(interaction)
        viewer = await resolve_viewer(self.bot, interaction.user, interaction.guild)
        pages = help_pages(self.bot, viewer)
        if not pages:
            return
        values = (getattr(interaction, "data", None) or {}).get("values") or []
        key = values[0] if values else "overview"
        index = next(
            (position for position, page in enumerate(pages) if page.genre_key == key and page.sub_page == 1),
            None,
        )
        if index is None:
            await self._respond_unavailable(interaction)
            return
        await self._show(interaction, index, viewer=viewer, pages=pages)

    async def _respond_unavailable(self, interaction: discord.Interaction) -> None:
        """見えないジャンルを選ばれたとき（権限がない / コマンドが 0 件）。"""
        embed = error_embed(
            "このジャンルは表示できません",
            "このジャンルには、あなたが表示できるコマンドがありません。\n目次から別のジャンルを選んでください。",
        )
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)


class SearchHelpView(HelpView):
    """検索結果に付ける「目次へ」だけの小さい View。

    前へ / 次へ / セレクトは付けない。検索結果のタイトルはページ列ではないため、
    通常の `HelpView` のようにタイトルからページを解析する経路と競合させない。
    ボタンの `custom_id` は通常の目次ボタンと同じ `help:page:home` にし、
    押下時は目次（ページ列の先頭）を表示する。再起動後は登録済みの永続
    `HelpView` が同じ `custom_id` を受けるが、行き先は同じ目次だけなので、
    検索結果のメッセージでも壊れない。
    """

    def _build_items(self) -> None:
        self.add_item(self._make_home_button("目次へ"))


def build_search_view(
    bot: DiscordBot,
    registry: HelpRegistry | None = None,
    *,
    viewer: Viewer | None = None,
) -> SearchHelpView:
    """検索結果用の「目次へ」だけの View を作る。"""
    return SearchHelpView(bot, 0, registry, viewer=viewer)


class Help(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views = HelpRegistry()
        self._view = build_help_view(bot, 0, self._views, persistent=True)

    async def cog_load(self) -> None:
        # 初期 View と Cog が同じ登録簿を共有する（cog_unload で追加分もまとめて止められる）。
        self._views.closed = False
        if self._view not in self._views:
            self._views.add(self._view)
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        # 先に closed にして、権限を読んでいる途中の押下が新しい View を作らないようにする。
        self._views.close()

    @hybrid_command(name="help", description="ジャンル別のコマンド一覧とキーワード検索を表示します。", aliases=["h"])
    @app_commands.describe(
        genre="最初に表示するジャンル（省略すると目次）",
        query="コマンド名や説明のキーワードで検索",
    )
    @app_commands.choices(
        genre=[app_commands.Choice(name=f"{genre.emoji} {genre.label}", value=genre.key) for genre in GENRES]
    )
    async def help_command(
        self,
        ctx: commands.Context,
        genre: str | None = None,
        *,
        query: str | None = None,
    ) -> None:
        if genre is not None and genre not in GENRE_BY_KEY:
            # プレフィックスで `.help チケット` / `.help チケット 作成` のように
            # ジャンル名でない最初の引数が来たら検索として扱う。検索語がある場合も
            # 最初の引数を捨てず検索語の先頭に含める（`.help チケット 作成` で
            # 「チケット」が落ちて「作成」だけを検索しないようにする）。
            query = genre if query is None else f"{genre} {query}"
            genre = None
        # スラッシュは設定と権限の読み込みより先に応答を確定させる（3 秒の期限回避）。
        # 設定の読み込みにも上限を付け、遅いときは公開（既定）に倒す。
        deferred = False
        if ctx.interaction is not None:
            try:
                ephemeral = await asyncio.wait_for(ephemeral_public_enabled(ctx), SETTINGS_READ_TIMEOUT)
            except TimeoutError:
                # 設定を読めないときは「実行者だけに表示」に倒し、非公開のはずの応答を公開しない。
                logger.warning("一般コマンドの表示設定の読み込みがタイムアウトしました")
                ephemeral = True
            await ctx.defer(ephemeral=ephemeral)
            deferred = True
        viewer = await resolve_viewer(self.bot, ctx.author, ctx.guild)
        if query:
            embed = build_search_embed(self.bot, query, viewer)
            search_view = build_search_view(self.bot, self._views, viewer=viewer)
            if not self._views.add(search_view):
                # Cog がアンロード済み（ジャンル表示と同じ扱い。検索結果だけを
                # 宙ぶらりんにしないよう案内文で完了させる）。
                search_view.stop()
                await self._reply(
                    ctx,
                    error_embed(
                        "ヘルプを表示できません",
                        "ヘルプを読み込み直しました。もう一度 `/help` を実行してください。",
                    ),
                    deferred=deferred,
                )
                return
            try:
                await self._reply(ctx, embed, view=search_view, deferred=deferred)
            except Exception:
                # 送信できなかった View は停止して登録から外す（`timeout=None` のまま保持しない）。
                self._views.discard(search_view)
                search_view.stop()
                raise
            return
        pages = help_pages(self.bot, viewer)
        genre_key = genre if genre in GENRE_BY_KEY else "overview"
        index = next(
            (position for position, page in enumerate(pages) if page.genre_key == genre_key and page.sub_page == 1),
            0,
        )
        page = pages[index] if pages else HelpPage("overview")
        embed = build_genre_embed(self.bot, GENRE_BY_KEY[page.genre_key], page.sub_page, viewer)
        view = build_help_view(self.bot, index, self._views, viewer=viewer)
        if not self._views.add(view):
            # Cog がアンロード済み。defer した応答を宙ぶらりんにしない（押しても動かない View も付けない）。
            view.stop()
            await self._reply(
                ctx,
                error_embed(
                    "ヘルプを表示できません",
                    "ヘルプを読み込み直しました。もう一度 `/help` を実行してください。",
                ),
                deferred=deferred,
            )
            return
        try:
            await self._reply(ctx, embed, view=view, deferred=deferred)
        except Exception:
            # 送信できなかった View は停止して登録から外す（検索結果と同じ扱い）。
            self._views.discard(view)
            view.stop()
            raise

    async def _reply(
        self,
        ctx: commands.Context,
        embed: discord.Embed,
        *,
        view: discord.ui.View | None = None,
        deferred: bool = False,
    ) -> None:
        """スラッシュ（defer 済み）はフォローアップ、プレフィックスは通常の返信で送る。"""
        if deferred:
            extra: dict[str, Any] = {"view": view} if view is not None else {}
            await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), **extra)
            return
        await personal_reply(ctx, embed=embed, view=view, mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Help(bot))
