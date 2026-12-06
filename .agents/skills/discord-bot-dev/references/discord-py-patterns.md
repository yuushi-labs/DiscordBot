# discord.py 2.x 実装パターン（動作確認済み）

このファイルのコードは、**discord.py 2.7.1 / Python 3.12 / aiosqlite / pytest-asyncio** で Cog のロードと 20 件のテストが通ることを確認した最小構成を、このリポジトリ向けに整理したもの。コピーしてから SPEC・AGENTS に合わせて肉付けする。

> 数値（Heat の配点・しきい値など）は SPEC 第 11 章 #1 が未決定のため**暫定値**。1 か所にまとめ、PR で決定を求めること。

## 1. ディレクトリ構成（第 1 弾の目標）

```text
DiscordBot/
├── main.py                     # 起動・Cog 列挙・setup_hook のみ
├── config/
│   └── settings.py             # 環境変数の読み込み（import 時に読まない）
├── cogs/
│   ├── README.md               # カタログ（同一コミットで更新）
│   ├── ui.py                   # Embed ビルダー・権限ヘルパー（カタログに載せる）
│   ├── owner.py                # /cog load|unload|reload|list, /sync
│   ├── setup.py                # /setup ウィザード
│   ├── admin.py                # /warn /ban /unban /history ほか
│   └── antiraid.py             # Heat 検知・/panic
├── services/
│   ├── README.md               # サービスとテーブルの対応
│   ├── database.py             # 接続・PRAGMA・マイグレーション
│   ├── guild_settings.py       # ギルド設定
│   ├── heat.py                 # Heat 計算・プリセット
│   ├── antispam.py             # 検知シグナル（純粋関数）
│   ├── moderation.py           # 警告・処罰履歴
│   ├── detections.py           # 検知ログ・誤検知解除
│   ├── setup_sessions.py       # ウィザード進行状態
│   ├── view_state.py           # 永続 View の状態
│   └── backup.py               # 構成スナップショット
├── tests/
│   ├── conftest.py
│   └── test_*.py
├── data/                       # .gitignore 済み
├── .env.example
├── pyproject.toml
└── requirements.txt
```

## 2. 依存と設定

`requirements.txt`:

```text
discord.py>=2.4,<3
aiosqlite>=0.20
python-dotenv>=1.0
```

開発用（`requirements-dev.txt`）:

```text
pytest>=8
pytest-asyncio>=0.23
ruff>=0.6
```

`pyproject.toml`:

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
testpaths = ["tests"]

[tool.ruff]
line-length = 120
target-version = "py311"
```

`.env.example`（実値は書かない）:

```text
DISCORD_TOKEN=
DB_PATH=data/discordbot.db
LOG_LEVEL=INFO
DEV_GUILD_ID=
```

`config/settings.py`:

```python
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    db_path: Path
    log_level: str = "INFO"
    dev_guild_id: int | None = None


def load_settings() -> Settings:
    """エントリポイントからのみ呼ぶ（import 時に環境変数を読むとテストが壊れる）。"""
    load_dotenv()
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN が未設定です。.env か環境変数で渡してください。")
    guild_id = os.environ.get("DEV_GUILD_ID", "").strip()
    return Settings(
        token=token,
        db_path=Path(os.environ.get("DB_PATH", "data/discordbot.db")),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        dev_guild_id=int(guild_id) if guild_id.isdigit() else None,
    )
```

## 3. `main.py`

```python
from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed
from config.settings import Settings, load_settings
from services.database import Database

logger = logging.getLogger(__name__)

INITIAL_COGS: tuple[str, ...] = (
    "cogs.owner",
    "cogs.setup",
    "cogs.admin",
    "cogs.antiraid",
)


def command_error_embed(error: commands.CommandError) -> discord.Embed:
    if isinstance(error, commands.NotOwner):
        return error_embed("オーナー専用です", "このコマンドは Bot オーナーだけが実行できます。")
    if isinstance(error, (commands.MissingPermissions, commands.CheckFailure)):
        return error_embed("権限がありません", "このコマンドを実行する権限がありません。")
    if isinstance(error, commands.BotMissingPermissions):
        return error_embed("Bot の権限が不足しています", f"必要な権限: `{', '.join(error.missing_permissions)}`")
    if isinstance(error, commands.MemberNotFound):
        return error_embed("メンバーが見つかりません", "対象のメンバーを指定し直してください。")
    if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
        return error_embed("引数が正しくありません", f"詳細: `{error}`")
    if isinstance(error, commands.CommandOnCooldown):
        return error_embed("少し待ってください", f"あと {error.retry_after:.1f} 秒で再実行できます。")
    if isinstance(error, commands.CommandInvokeError):
        if isinstance(error.original, discord.Forbidden):
            return error_embed("Discord に拒否されました", "Bot の権限やロールの位置を確認してください。")
        if isinstance(error.original, discord.NotFound):
            return error_embed("対象が見つかりません", "すでに削除・退出している可能性があります。")
    return error_embed("エラーが発生しました", "時間をおいて再試行してください。詳しくは Bot のログを確認してください。")


class DiscordBot(commands.Bot):
    def __init__(self, *, settings: Settings, db: Database) -> None:
        intents = discord.Intents.default()
        # 特権インテント。Developer Portal 側でも ON にしないと届かない。
        intents.members = True
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(".!"),
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            help_command=None,  # 既定 help はハイブリッドでないため無効化
        )
        self.settings = settings
        self.db = db

    async def setup_hook(self) -> None:
        self.tree.on_error = self.on_tree_error
        await self.db.connect()
        for extension in INITIAL_COGS:
            await self.load_extension(extension)
            logger.info("Cog をロードしました: %s", extension)
        if self.settings.dev_guild_id is not None:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info("開発ギルドへ即時同期しました: %s", self.settings.dev_guild_id)

    async def close(self) -> None:
        await self.db.close()
        await super().close()

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """スラッシュ実行のチェック失敗・引数エラーはここに来る。"""
        if isinstance(error, app_commands.CommandInvokeError):
            original = error.original
            if isinstance(original, commands.CommandError):
                embed = command_error_embed(original)
            elif isinstance(original, discord.Forbidden):
                embed = error_embed("Discord に拒否されました", "Bot の権限やロールの位置を確認してください。")
            else:
                logger.exception("スラッシュコマンドで例外が発生しました", exc_info=original)
                embed = error_embed("エラーが発生しました", "時間をおいて再試行してください。")
        elif isinstance(error, app_commands.CheckFailure):
            embed = error_embed("権限がありません", "このコマンドを実行する権限がありません。")
        elif isinstance(error, app_commands.CommandOnCooldown):
            embed = error_embed("少し待ってください", f"あと {error.retry_after:.1f} 秒で再実行できます。")
        else:
            logger.error("スラッシュコマンドのエラー: %r", error)
            embed = error_embed("エラーが発生しました", "時間をおいて再試行してください。")

        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        """プレフィックス実行と、ハイブリッドコマンドの実行時例外はここに来る。"""
        if isinstance(error, commands.CommandNotFound):
            return
        embed = command_error_embed(error)
        if isinstance(error, commands.CommandInvokeError):
            logger.exception("コマンド内で例外が発生しました", exc_info=error.original)
        else:
            logger.info("コマンドエラー: %r", error)
        try:
            if ctx.interaction is not None and ctx.interaction.response.is_done():
                await ctx.send(embed=embed)
            else:
                await ctx.reply(embed=embed, mention_author=False)
        except discord.HTTPException:
            logger.exception("エラー Embed の送信に失敗しました")


async def main() -> None:
    settings = load_settings()
    discord.utils.setup_logging(level=settings.log_level)
    bot = DiscordBot(settings=settings, db=Database(settings.db_path))
    async with bot:
        await bot.start(settings.token)


if __name__ == "__main__":
    asyncio.run(main())
```

## 4. `services/database.py`（WAL・マイグレーション）

```python
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

SCHEMA_VERSION = 1

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id           INTEGER PRIMARY KEY,
    preset             TEXT    NOT NULL DEFAULT 'standard',
    dry_run            INTEGER NOT NULL DEFAULT 1,
    log_channel_id     INTEGER,
    admin_role_ids     TEXT    NOT NULL DEFAULT '[]',
    exempt_role_ids    TEXT    NOT NULL DEFAULT '[]',
    quarantine_role_id INTEGER,
    updated_at         TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS heat_state (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    heat       REAL    NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS punishments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    moderator_id INTEGER,
    action       TEXT    NOT NULL,
    reason       TEXT,
    expires_at   TEXT,
    created_at   TEXT    NOT NULL,
    message_id   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_punishments_guild_user
    ON punishments (guild_id, user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS detections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    channel_id  INTEGER,
    message_id  INTEGER,
    rule        TEXT    NOT NULL,
    heat        REAL    NOT NULL,
    action      TEXT    NOT NULL,
    dry_run     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    released_at TEXT,
    released_by INTEGER
);

CREATE TABLE IF NOT EXISTS setup_sessions (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    step       TEXT    NOT NULL,
    draft      TEXT    NOT NULL DEFAULT '{}',
    updated_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS view_states (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    payload    TEXT    NOT NULL DEFAULT '{}',
    updated_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS backups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    created_at TEXT    NOT NULL,
    payload    TEXT    NOT NULL
);
"""


class Database:
    """SQLite（WAL）への非同期アクセスをまとめる唯一の入口。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() を先に呼んでください。")
        return self._conn

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA busy_timeout=5000;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        await conn.commit()
        self._conn = conn
        await self.migrate()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def migrate(self) -> None:
        await self.conn.executescript(SCHEMA_V1)
        await self.conn.execute(
            "INSERT INTO schema_version (version) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM schema_version)",
            (SCHEMA_VERSION,),
        )
        await self.conn.commit()

    async def schema_version(self) -> int:
        cursor = await self.conn.execute("SELECT version FROM schema_version LIMIT 1")
        row = await cursor.fetchone()
        return int(row["version"]) if row else 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = self.conn
        try:
            yield conn
        except BaseException:
            await conn.rollback()
            raise
        else:
            await conn.commit()
```

- スキーマを変えるときは `SCHEMA_VERSION` を上げ、`MIGRATIONS` に `(version, sql)` を追記して現在版から順に適用する（`IF NOT EXISTS` だけに頼らず、既存 DB の移行手順を PR に書く）。
- WAL では `-wal` / `-shm` ができる。バックアップは 3 ファイルを揃えるか `VACUUM INTO` を使う（SPEC 第 11 章 #5）。

## 5. `cogs/ui.py`（Embed・権限ヘルパー）

```python
from __future__ import annotations

import discord
from discord.ext import commands

from services.guild_settings import GuildSettings, get_settings

COLOR_SUCCESS = discord.Color.green()
COLOR_WARNING = discord.Color.orange()
COLOR_ERROR = discord.Color.red()
COLOR_INFO = discord.Color.blurple()


def _clip(text: str, limit: int) -> str:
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


def member_is_moderator(member: discord.abc.User | discord.Member, settings: GuildSettings) -> bool:
    """Discord 権限を優先し、無ければ Step 3 の管理者/Mod ロールで判定する。"""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
        return True
    return any(role.id in set(settings.admin_role_ids) for role in member.roles)


def moderator_only():
    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return False
        settings = await get_settings(ctx.bot.db, ctx.guild.id)  # type: ignore[attr-defined]
        return member_is_moderator(ctx.author, settings)

    return commands.check(predicate)


async def ensure_moderator(interaction: discord.Interaction) -> bool:
    """永続 View のハンドラ冒頭で毎回呼ぶ。False のときは応答済み。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            embed=error_embed("操作できません", "サーバー内でのみ操作できます。"), ephemeral=True
        )
        return False
    settings = await get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
    if not member_is_moderator(interaction.user, settings):
        await interaction.response.send_message(
            embed=error_embed("権限がありません", "管理者/Mod ロールか「サーバー管理」権限が必要です。"),
            ephemeral=True,
        )
        return False
    return True
```

## 6. `cogs/owner.py`（オーナー専用）

以下は抜粋（import・`load` / `unload` / `sync` の一部は省略）。メソッド名は `cog_*` / `bot_*` にできない点だけ注意。

```python
class Owner(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    @commands.hybrid_group(name="cog", description="Cog の管理（Bot オーナー専用）", invoke_without_command=True)
    @commands.is_owner()
    async def manage(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed("Cog 管理", "`.!cog list` / `.!cog reload <name>` のように実行してください。"),
                mention_author=False,
            )

    @manage.command(name="list", description="現在ロード中の Cog 一覧を表示します。")
    @commands.is_owner()
    async def list_cogs(self, ctx: commands.Context) -> None:
        names = sorted(self.bot.extensions)
        await ctx.reply(embed=info_embed("ロード中の Cog", "\n".join(f"• `{n}`" for n in names) or "なし"), mention_author=False)

    @manage.command(name="reload", description="指定した Cog をリロードします。")
    @app_commands.describe(name="Cog 名（例: admin → cogs/admin.py）")
    @commands.is_owner()
    async def reload_cog(self, ctx: commands.Context, name: str) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
            await ctx.reply(embed=error_embed("Cog 名が不正です", "英小文字・数字・アンダースコアのみ使えます。"), mention_author=False)
            return
        await ctx.defer()
        try:
            await self.bot.reload_extension(f"cogs.{name}")
        except commands.ExtensionError as exc:
            logger.exception("Cog のリロードに失敗しました: cogs.%s", name)
            await ctx.send(embed=error_embed("リロードに失敗しました", f"理由: {exc}"))
            return
        await ctx.send(embed=success_embed("リロード完了", f"`cogs.{name}` を再読み込みしました。"))
```

`load` / `unload` も同じ形。`/sync` は `await ctx.defer()` → `await self.bot.tree.sync()` → 件数を Embed。`DEV_GUILD_ID` があれば `copy_global_to` ＋ ギルド同期も行う。

## 7. 永続 View と `/setup`（`cogs/setup.py`）

```python
def dashboard_embed(settings: GuildSettings) -> discord.Embed:
    embed = info_embed("⚙️ DiscordBot セットアップ", "下のボタンで設定を選び、「完了する」を押してください。")
    field(embed, "プリセット", settings.preset)
    field(embed, "お試し監視（ドライラン）", "ON（処罰せずログのみ）" if settings.dry_run else "OFF（本番）")
    field(embed, "ログチャンネル", f"<#{settings.log_channel_id}>" if settings.log_channel_id else "未設定", inline=False)
    field(embed, "管理者/Mod ロール", f"{len(settings.admin_role_ids)} 件")
    return embed


class SetupWizardView(discord.ui.View):
    """timeout=None ＋ 固定 custom_id。状態は message.id をキーに SQLite から引く。"""

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="🟡 標準", style=discord.ButtonStyle.primary, custom_id="setup:preset:standard", row=0)
    async def preset_standard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._apply_preset(interaction, "standard")

    @discord.ui.button(label="🧪 お試し監視を切り替え", style=discord.ButtonStyle.secondary, custom_id="setup:dryrun:toggle", row=1)
    async def toggle_dry_run(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        settings = await get_settings(self.bot.db, interaction.guild.id)
        settings = await update_settings(self.bot.db, interaction.guild.id, dry_run=not settings.dry_run)
        await interaction.response.edit_message(embed=dashboard_embed(settings), view=self)

    @discord.ui.button(label="完了する", style=discord.ButtonStyle.success, custom_id="setup:wizard:finish", row=1)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        session = await setup_sessions.get(self.bot.db, interaction.message.id)
        if session is None:
            await interaction.response.send_message(
                embed=error_embed("セッションが見つかりません", "もう一度 `/setup` を実行してください。"), ephemeral=True
            )
            return
        preset = session.draft.get("preset")
        if preset in PRESET_LABELS:
            settings = await update_settings(self.bot.db, interaction.guild.id, preset=preset)
        else:
            settings = await get_settings(self.bot.db, interaction.guild.id)
        await setup_sessions.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(embed=dashboard_embed(settings), view=self)

    async def _apply_preset(self, interaction: discord.Interaction, preset: str) -> None:
        if not await ensure_moderator(interaction):
            return
        session = await setup_sessions.get(self.bot.db, interaction.message.id)
        if session is None:
            await interaction.response.send_message(
                embed=error_embed("セッションが見つかりません", "もう一度 `/setup` を実行してください。"), ephemeral=True
            )
            return
        await setup_sessions.update(self.bot.db, interaction.message.id, draft={**session.draft, "preset": preset})
        settings = await update_settings(self.bot.db, interaction.guild.id, preset=preset)
        await interaction.response.edit_message(embed=dashboard_embed(settings), view=self)


class Setup(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(SetupWizardView(self.bot))

    @commands.hybrid_command(name="setup", description="日本語ウィザードで Bot を初期設定します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def setup_command(self, ctx: commands.Context) -> None:
        await ctx.defer()
        settings = await get_settings(self.bot.db, ctx.guild.id)
        message = await ctx.send(embed=dashboard_embed(settings), view=SetupWizardView(self.bot))
        await setup_sessions.create(self.bot.db, message_id=message.id, guild_id=ctx.guild.id, step="preset")
```

- プリセットボタンは「ゆるめ / 標準 / 厳格」の 3 つを同じ形で並べる（`PRESET_LABELS` で表示名を管理）。
- 2 回目以降の `/setup` は、SPEC 9.5 に従い設定の有無で「ウィザードを開く / ダッシュボードを直接出す」を分岐する。
- `discord.ui.ChannelSelect` / `RoleSelect` も `custom_id` を付ければ永続化できる。`channel_types=[discord.ChannelType.text]`、`min_values` / `max_values` を明示する。
- メッセージを 1 枚だけ編集して進める（`interaction.response.edit_message`）。ステップごとに新しいメッセージを増やさない。

## 8. 破壊的操作の確認（`cogs/admin.py`）

```python
class BanConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="BAN を実行", style=discord.ButtonStyle.danger, custom_id="admin:ban:execute")
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await view_state.get(self.bot.db, interaction.message.id)
        if state is None or state.kind != "ban_confirm":
            await interaction.response.send_message(
                embed=error_embed("この確認は無効です", "もう一度 `/ban` を実行してください。"), ephemeral=True
            )
            return
        user_id = int(state.payload["user_id"])
        reason = state.payload.get("reason") or "理由なし"
        member = interaction.guild.get_member(user_id)
        try:
            if member is not None:
                await member.ban(reason=reason)
            else:
                await interaction.guild.ban(discord.Object(id=user_id), reason=reason)
        except discord.Forbidden:
            await interaction.response.send_message(
                embed=error_embed("BAN できませんでした", "Bot の権限不足か、対象のロールが Bot より上位です。"),
                ephemeral=True,
            )
            return
        await moderation.record(
            self.bot.db,
            guild_id=interaction.guild.id,
            user_id=user_id,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_BAN,
            reason=reason,
            message_id=interaction.message.id,
        )
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(embed=success_embed("BAN を実行しました", f"対象: <@{user_id}>"), view=None)
```

コマンド側は、実行前に `member.top_role >= ctx.guild.me.top_role` を確認し、`view_state.save(...)` に `{"user_id": ..., "reason": ...}` を保存してから確認 Embed を送る。

## 9. 検知ログと誤検知解除（`cogs/antiraid.py`）

以下は抜粋（`channel` の取得・ログ用 Embed の組み立ては省略）。

```python
@commands.Cog.listener()
async def on_message(self, message: discord.Message) -> None:
    if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member):
        return
    settings = await get_settings(self.bot.db, message.guild.id)
    if settings.exempt_role_ids and any(r.id in set(settings.exempt_role_ids) for r in message.author.roles):
        return

    signals = antispam.detect_signals(message.content, mention_count=len(message.mentions))
    if not signals:
        return
    rule = "+".join(s.kind for s in signals)
    total_heat, stage = await heat.register_violation(
        self.bot.db,
        guild_id=message.guild.id,
        user_id=message.author.id,
        rule=rule,
        weight=antispam.total_weight(signals),
        decay_per_minute=1.0,
        preset=settings.preset,
    )
    if stage is heat.Stage.NONE:
        return

    action = "none"
    if not settings.dry_run:  # ドライラン中は処罰しない（SPEC 9.1-3）
        try:
            await message.delete()
            action = "delete"
        except discord.HTTPException:
            logger.warning("メッセージを削除できませんでした message=%s", message.id)

    detection_id = await detections.record(...)
    log_message = await channel.send(embed=alert_embed, view=DetectionReleaseView(self.bot))
    await view_state.save(
        self.bot.db,
        message_id=log_message.id,
        guild_id=message.guild.id,
        kind="detection_alert",
        payload={"detection_id": detection_id, "user_id": message.author.id, "stage": str(stage)},
    )
```

`DetectionReleaseView` の本体は次の形。押されたら権限検証 → `view_states` から対象を取得 → タイムアウト解除（`member.timeout(None)`）→ `detections.mark_released` → ログを編集して View を外す。

```python
class DetectionReleaseView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="誤検知として解除", style=discord.ButtonStyle.secondary, custom_id="antiraid:alert:release")
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        state = await view_state.get(self.bot.db, interaction.message.id)
        if state is None or state.kind != "detection_alert":
            await interaction.response.send_message(
                embed=error_embed("解除できません", "この検知ログの情報が見つかりません。"), ephemeral=True
            )
            return
        user_id = int(state.payload["user_id"])
        member = interaction.guild.get_member(user_id)
        if member is not None:
            await member.timeout(None, reason=f"誤検知のため解除（{interaction.user.id}）")
        await detections.mark_released(self.bot.db, int(state.payload["detection_id"]), interaction.user.id)
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=success_embed("誤検知として解除しました", f"対象: <@{user_id}> の処置を解除しました。"), view=None
        )
```

## 10. テスト

`tests/conftest.py`:

```python
import discord
import pytest
from discord.ext import commands

from services.database import Database


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
async def bot(db):
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    bot = commands.Bot(
        command_prefix=commands.when_mentioned_or(".!"),
        intents=intents,
        help_command=None,
    )
    bot.db = db
    bot.settings = type("Settings", (), {"dev_guild_id": None})()
    for extension in ("cogs.owner", "cogs.setup", "cogs.admin", "cogs.antiraid"):
        await bot.load_extension(extension)
    yield bot
    await bot.close()
```

`tests/test_structure.py`（規約のガードレール）:

```python
from __future__ import annotations

import ast
import re
from pathlib import Path

from discord.ext import commands

ROOT = Path(__file__).resolve().parents[1]
CUSTOM_ID_RE = re.compile(r'custom_id="([^"]+)"')
JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


def test_all_commands_are_hybrid(bot):
    for command in bot.walk_commands():
        assert isinstance(command, (commands.HybridCommand, commands.HybridGroup)), command.qualified_name


def test_command_descriptions_are_japanese(bot):
    for command in bot.walk_commands():
        assert command.description, f"{command.qualified_name} の description が空です"
        assert JAPANESE_RE.search(command.description), command.qualified_name


def test_hybrid_arguments_have_descriptions(bot):
    for command in bot.walk_commands():
        parameters = getattr(getattr(command, "app_command", None), "parameters", None)
        for parameter in parameters or []:
            assert parameter.description, f"{command.qualified_name} の引数 {parameter.name}"


def test_custom_ids_are_static_and_unique():
    found: dict[str, str] = {}
    for path in sorted((ROOT / "cogs").glob("*.py")):
        for custom_id in CUSTOM_ID_RE.findall(path.read_text(encoding="utf-8")):
            assert custom_id not in found, f"custom_id 重複: {custom_id}"
            assert re.fullmatch(r"[a-z]+(?::[a-z_]+)+", custom_id), custom_id
            assert not re.search(r"\d{3,}", custom_id), f"動的な値らしき数字: {custom_id}"
            found[custom_id] = path.name
    assert found


def test_persistent_views_are_registered_and_never_timeout(bot):
    views = bot.persistent_views
    assert len(views) >= 3
    for view in views:
        assert view.timeout is None, type(view).__name__


def test_services_layer_has_no_discord_import():
    for path in sorted((ROOT / "services").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] != "discord" for a in node.names), path.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "discord", path.name


def test_no_hardcoded_token():
    token_re = re.compile(r"[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{25,}")
    for path in sorted(ROOT.rglob("*.py")):
        if ".venv" in path.parts:
            continue
        assert not token_re.search(path.read_text(encoding="utf-8")), path
```

`services/` のテストは、純粋関数の境界値（Heat の減衰・しきい値・28 日クランプ）と DB の CRUD（設定の部分更新、履歴の並び順、`released_at` の一度きり更新）を書く。WAL の確認は `PRAGMA journal_mode;` が `wal` を返すこと、`PRAGMA busy_timeout;` が `5000` を返すことで行う。
