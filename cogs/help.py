"""`/help`（ハイブリッド）— ジャンル別ページのヘルプ。

Button（前へ / 次へ / 目次）と Select（ジャンル直接選択）でページを切り替える。
表示内容はロード中のハイブリッドコマンドから毎回組み立てるので、Cog を増やしても自動で追従する。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import _clip, info_embed, personal_reply

if TYPE_CHECKING:
    from main import DiscordBot

PREFIX = ".!"


@dataclass(frozen=True, slots=True)
class Genre:
    key: str
    label: str
    emoji: str
    summary: str
    cog_names: tuple[str, ...]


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
        label="サーバー管理",
        emoji="🛡️",
        summary="警告・タイムアウト・BAN などのモデレーション、`/setup` の初期設定、詳細監査ログとサーバー構成バックアップの設定です。",
        cog_names=("Admin", "Setup", "AuditLogging", "Backup"),
    ),
    Genre(
        key="antiraid",
        label="荒らし対策",
        emoji="🚨",
        summary="連投・レイド・内部破壊（Anti-Nuke）の検知と、緊急ロックダウンです。",
        cog_names=("AntiRaid",),
    ),
    Genre(
        key="roles",
        label="ロール・案内",
        emoji="🎭",
        summary="リアクション不要のロールパネルと、入退室メッセージ・自動ロールです。",
        cog_names=("RolePanel", "Welcome"),
    ),
    Genre(
        key="levels",
        label="レベル・ランキング",
        emoji="🏆",
        summary="メッセージで貯まる XP・レベルアップ・ランキングと、レベルに応じた報酬ロールです。",
        cog_names=("Levels",),
    ),
    Genre(
        key="sticky",
        label="固定メッセージ",
        emoji="📌",
        summary="チャンネルの下部に残る固定メッセージ（スティッキー）の登録と貼り直しです。",
        cog_names=("Sticky",),
    ),
    Genre(
        key="starboard",
        label="スターボード",
        emoji="⭐",
        summary="リアクションを集めたメッセージを、別のチャンネルへ自動で紹介します。",
        cog_names=("Starboard",),
    ),
    Genre(
        key="tickets",
        label="チケット",
        emoji="🎫",
        summary="問い合わせ用の専用チャンネルをボタン 1 つで作成・管理します。",
        cog_names=("Tickets",),
    ),
    Genre(
        key="tools",
        label="便利ツール",
        emoji="🧰",
        summary="投票・リマインダー・タグ・AFK・抽選・サイコロ・Embed 作成など日常の便利機能です。",
        cog_names=("Polls", "Reminders", "Tags", "Afk", "Giveaway", "Tools"),
    ),
    Genre(
        key="info",
        label="情報・統計",
        emoji="📊",
        summary="ユーザー情報・サーバー統計・アバター表示・応答速度の確認です。",
        cog_names=("Info", "Help"),
    ),
    Genre(
        key="owner",
        label="オーナー",
        emoji="👑",
        summary="Bot オーナー専用の Cog 管理とコマンド同期です。",
        cog_names=("Owner",),
    ),
    Genre(
        key="other",
        label="その他",
        emoji="📎",
        summary="上記のジャンルに分類されていないコマンドです。",
        cog_names=(),
    ),
)

GENRE_BY_KEY = {genre.key: genre for genre in GENRES}
GENRE_BY_COG = {cog_name: genre for genre in GENRES for cog_name in genre.cog_names}


def genre_for(command: commands.Command) -> Genre:
    """コマンドの Cog 名からジャンルを決める（未分類は「その他」）。"""
    cog_name = command.cog_name or ""
    return GENRE_BY_COG.get(cog_name, GENRE_BY_KEY["other"])


def hybrid_commands(bot: DiscordBot) -> list[commands.Command]:
    return [
        command
        for command in bot.walk_commands()
        if isinstance(command, (commands.HybridCommand, commands.HybridGroup))
    ]


def commands_by_genre(bot: DiscordBot) -> dict[str, list[commands.Command]]:
    grouped: dict[str, list[commands.Command]] = {genre.key: [] for genre in GENRES}
    for command in hybrid_commands(bot):
        grouped[genre_for(command).key].append(command)
    for commands_in_genre in grouped.values():
        commands_in_genre.sort(key=lambda command: command.qualified_name)
    return grouped


def usage_lines(command: commands.Command) -> str:
    """実行できる形（スラッシュ / プレフィックス）の使い方を返す。

    `fallback` のない HybridGroup はスラッシュで直接実行できないため、
    サブコマンドを列挙する（プレフィックスはグループ本体も実行できる）。
    """
    signature = f" {command.signature}" if command.signature else ""
    if isinstance(command, commands.HybridGroup) and not command.fallback:
        subcommands = [f"`/{sub.qualified_name}`" for sub in command.walk_commands()]
        slash = " / ".join(subcommands) if subcommands else f"`/{command.qualified_name}`"
        return f"{slash}\n`{PREFIX}{command.qualified_name}{signature}`"
    return f"`/{command.qualified_name}{signature}`\n`{PREFIX}{command.qualified_name}{signature}`"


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
            names = sorted({key for values in permission_sets for key in values})
            return f"🛡️ 管理者（{', '.join(names)}）" if names else "🛡️ 管理者"
        if "moderator_only" in qualname:
            return "🛡️ 管理者/Mod"
    return "👤 全員"


def search_commands(bot: DiscordBot, query: str) -> list[commands.Command]:
    """コマンド名・説明・エイリアスからキーワード検索する。"""
    needle = (query or "").strip().lower()
    if not needle:
        return []
    found: list[commands.Command] = []
    for command in hybrid_commands(bot):
        haystacks = [command.qualified_name, command.description or "", *command.aliases]
        if any(needle in text.lower() for text in haystacks):
            found.append(command)
    found.sort(key=lambda command: command.qualified_name)
    return found


def build_search_embed(bot: DiscordBot, query: str) -> discord.Embed:
    matches = search_commands(bot, query)
    embed = info_embed(f"🔎 検索: {query}", f"{len(matches)} 件見つかりました。")
    if not matches:
        embed.description = _clip(
            f"「{query}」に一致するコマンドは見つかりませんでした。\n"
            "`/help` でジャンル一覧を開くか、別のキーワードで試してください。",
            4096,
        )
        return embed
    for command in matches[:20]:
        genre = genre_for(command)
        embed.add_field(
            name=_clip(f"/{command.qualified_name}", 256),
            value=(
                f"{permission_badge(command)} ・ {genre.emoji} {genre.label}\n"
                f"{_clip(command.description or '説明なし', 180)}\n{usage_lines(command)}"
            ),
            inline=False,
        )
    return embed


def build_genre_embed(bot: DiscordBot, genre: Genre) -> discord.Embed:
    grouped = commands_by_genre(bot)
    embed = info_embed(f"{genre.emoji} {genre.label}", genre.summary)
    if genre.key == "overview":
        lines = []
        for item in GENRES:
            if item.key == "overview":
                continue
            count = len(grouped[item.key])
            lines.append(f"{item.emoji} **{item.label}** — {count} コマンド")
        embed.add_field(
            name="ジャンル一覧",
            value="\n".join(lines) or "コマンドがまだありません。",
            inline=False,
        )
        embed.add_field(
            name="使い方",
            value=(
                f"下の **セレクトメニュー** でジャンルを選ぶか、**前へ / 次へ** でページを切り替えられます。\n"
                f"コマンドは `/コマンド名` と `{PREFIX}コマンド名` のどちらでも実行できます"
                f"（例: `/help` と `{PREFIX}help`）。"
            ),
            inline=False,
        )
        return embed

    commands_in_genre = grouped[genre.key]
    if not commands_in_genre:
        embed.add_field(name="コマンド", value="このジャンルには現在コマンドがありません。", inline=False)
        return embed
    for command in commands_in_genre:
        description = _clip(command.description or "説明なし", 200)
        embed.add_field(
            name=_clip(f"/{command.qualified_name}", 256),
            value=f"{permission_badge(command)}\n{description}\n{usage_lines(command)}",
            inline=False,
        )
    embed.set_footer(
        text=f"全 {sum(len(values) for values in grouped.values())} コマンドをジャンル別に表示しています。"
    )
    return embed


def build_help_view(
    bot: DiscordBot, page: int = 0, registry: list[discord.ui.View] | None = None, *, persistent: bool = False
) -> HelpView:
    return HelpView(bot, page, registry, persistent=persistent)


class HelpView(discord.ui.View):
    """ヘルプのページ送り（永続 View。`cog_load()` で登録する）。"""

    def __init__(
        self,
        bot: DiscordBot,
        page: int = 0,
        registry: list[discord.ui.View] | None = None,
        *,
        persistent: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.page = max(0, min(int(page), len(GENRES) - 1))
        self._registry = registry
        # 再起動後も押下を処理する登録済み View は停止しない（それ以外は置き換えたら停止する）。
        self._persistent = persistent
        self._build_items()

    def _build_items(self) -> None:
        previous = discord.ui.Button(
            label="前へ",
            style=discord.ButtonStyle.secondary,
            custom_id="help:page:prev",
            row=0,
        )
        previous.callback = self.previous_page  # type: ignore[method-assign]
        previous.disabled = self.page <= 0
        self.add_item(previous)

        home = discord.ui.Button(
            label="目次",
            style=discord.ButtonStyle.primary,
            emoji="📖",
            custom_id="help:page:home",
            row=0,
        )
        home.callback = self.home_page  # type: ignore[method-assign]
        self.add_item(home)

        following = discord.ui.Button(
            label="次へ",
            style=discord.ButtonStyle.secondary,
            custom_id="help:page:next",
            row=0,
        )
        following.callback = self.next_page  # type: ignore[method-assign]
        following.disabled = self.page >= len(GENRES) - 1
        self.add_item(following)

        select = discord.ui.Select(
            placeholder="ジャンルを選択して移動",
            custom_id="help:genre:select",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=genre.label, value=genre.key, emoji=genre.emoji, default=index == self.page)
                for index, genre in enumerate(GENRES)
            ],
            row=1,
        )
        select.callback = self.select_genre  # type: ignore[method-assign]
        self.add_item(select)

    async def _show(self, interaction: discord.Interaction, page: int) -> None:
        # 表示ページに合わせた View を作り、Cog の解除時にまとめて停止できるよう登録する。
        self.page = max(0, min(int(page), len(GENRES) - 1))
        genre = GENRES[self.page]
        view = build_help_view(self.bot, self.page, self._registry)
        # 編集を待つ間（アンロード時）も新しい View を止められるよう、先に登録する。
        if self._registry is not None:
            self._registry.append(view)
        try:
            await interaction.response.edit_message(
                embed=build_genre_embed(self.bot, genre),
                view=view,
            )
        except Exception:
            # 表示できなかった View は停止して登録から外す。
            if self._registry is not None and view in self._registry:
                self._registry.remove(view)
            view.stop()
            raise
        # 置き換えられた旧 View は、同じ custom_id の新 View の受付まで解除しないよう
        # stop() せず、Cog の登録リストからだけ外す（永続処理用の View は残す）。
        if self._registry is not None and not self._persistent and self in self._registry:
            self._registry.remove(self)

    def _page_from_message(self, interaction: discord.Interaction) -> int:
        """いま表示されているページをメッセージの Embed から求める。

        再起動後は登録済みの永続 View（初期ページ 0）が押下を処理するため、
        View の属性ではなく表示中の Embed を見て前後ページを決める。
        """
        message = getattr(interaction, "message", None)
        embeds = getattr(message, "embeds", None) or []
        if embeds:
            title = getattr(embeds[0], "title", "") or ""
            for index, genre in enumerate(GENRES):
                if genre.label in title:
                    return index
        return self.page

    async def previous_page(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, self._page_from_message(interaction) - 1)

    async def next_page(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, self._page_from_message(interaction) + 1)

    async def home_page(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, 0)

    async def select_genre(self, interaction: discord.Interaction) -> None:
        # セレクトの値（ジャンルキー）からページを決め直す。
        values = getattr(interaction, "data", {}).get("values") or []
        key = values[0] if values else "overview"
        page = next((index for index, genre in enumerate(GENRES) if genre.key == key), 0)
        await self._show(interaction, page)


class Help(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []
        self._view = build_help_view(bot, 0, self._views, persistent=True)

    async def cog_load(self) -> None:
        # 初期 View と Cog が同じリストを共有する（cog_unload で追加分もまとめて止められる）。
        if self._view not in self._views:
            self._views.append(self._view)
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        for view in self._views:
            view.stop()
        self._views.clear()

    @commands.hybrid_command(name="help", description="ジャンル別のコマンド一覧とキーワード検索を表示します。")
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
        if genre is not None and genre not in GENRE_BY_KEY and query is None:
            # プレフィックスで `.help チケット` のように打たれたら検索として扱う。
            query, genre = genre, None
        if query:
            await personal_reply(ctx, embed=build_search_embed(self.bot, query), mention_author=False)
            return
        page = next((index for index, item in enumerate(GENRES) if item.key == genre), 0)
        embed = build_genre_embed(self.bot, GENRES[page])
        view = build_help_view(self.bot, page, self._views)
        self._views.append(view)
        await personal_reply(ctx, embed=embed, view=view, mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Help(bot))
