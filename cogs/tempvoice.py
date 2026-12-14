"""自動ボイスチャンネル（`/tempvoice`）— ハブ VC に入ると自分の部屋を作る機能。

「➕ 部屋を作る」のようなハブ VC に入室した人へ、個人専用のボイスチャンネルを作って移動し、
部屋主が操作できる永続コントロールパネル（ロック／非表示・人数制限・部屋名の変更・
部屋主の譲渡・メンバーのキック）を投稿する。ギルドごとの明示 opt-in（既定 OFF）で、
`/tempvoice setup` または Web ダッシュボードで ON にする。

二重生成・二重削除・誤削除を避けるための要点:

- **同時入室**: `(ギルド, ユーザー)` 単位のロックの中で「すでに持っている部屋」を DB から
  読み直し、あれば移動するだけにする。DB 側も `(guild_id, owner_id)` の一意索引で
  1 人 1 部屋を守る（ロックをすり抜けても 2 つ目は登録できない）。
- **上限**: 1 人 1 部屋・ギルド全体の同時部屋数・カテゴリの 50 チャンネル上限・ギルドの
  500 チャンネル上限を、作成の直前にまとめて判定する（`services.tempvoice.creation_problem`）。
- **空室の自動削除**: チャンネル単位のロックを取り、削除の直前にメンバー数を取り直して
  0 人を確認し、DB の行を消せた 1 回だけがチャンネルを消す（二重削除しない）。
  入室の記録も同じロックの中で行い、削除と入室が混ざらないようにする（削除が先なら
  入室を記録しない・入室が先なら削除は人数の再確認で見送られる）。
  ハブ VC 自体は絶対に消さない。
- **存在の確認**: チャンネルを取り直して 404（NotFound）だったときだけ「もう無い」と決める。
  403（権限不足）や一時的な HTTP 障害では実在するかもしれないので、記録を消さずに残す。
- **作成の取り消し**: 作った直後に失敗したときは、Discord 側の削除が成功した
  （または NotFound だった）ことを確かめてから DB 行を消す。消せなかったときは
  掃除で拾えるように記録を残し、記録の無い孤児を作らない。
- **再起動後の孤児掃除**: `on_ready` で DB 上の部屋を点検し、存在しないチャンネルの記録を
  消し、0 人の部屋を削除する（設定で OFF にできる）。部屋主が不在なら残留メンバーへ譲る。
- **権限**: Bot の `チャンネルを管理` / `メンバーを移動` を確認して案内する。部屋主が
  危険な権限を得る上書きはせず、部屋名・案内のメンションは無効化する。
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import _clip, error_embed, field, info_embed, success_embed, warning_embed
from services import logging as audit_service
from services import tempvoice as tempvoice_service
from services import view_state

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 部屋を作るのに必要な Bot の権限（足りなければ作成せず案内する）。
BOT_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("manage_channels", "チャンネルを管理"),
    ("move_members", "メンバーを移動"),
)
# ハブ VC を自動作成するときの名前。
DEFAULT_HUB_NAME = "➕ 部屋を作る"
# 人数制限の Modal の見出し（Discord の上限は 45 文字）。
LIMIT_MODAL_TITLE = "人数制限を変更"
RENAME_MODAL_TITLE = "部屋名を変更"
# コントロールパネル・Modal の `custom_id` は、動的な値を入れずに固定の文字列で書く
# （`tempvoice:panel:*` / `tempvoice:modal:*` / `tempvoice:delete:*`。部屋はメッセージ ID から引く）。
MODAL_LIMIT = "tempvoice:modal:limit"
MODAL_LIMIT_INPUT = "tempvoice:modal:limit_value"
MODAL_RENAME = "tempvoice:modal:rename"
MODAL_RENAME_INPUT = "tempvoice:modal:name_value"


class ChannelLookup(enum.Enum):
    """チャンネルを取得した結果（「もう無い」と決めつけてよい範囲を分ける）。"""

    FOUND = "found"
    #: Discord が 404 を返した（もう無いと確認できた）。
    MISSING = "missing"
    #: 403・一時的な HTTP 障害で、存在するか確かめられなかった（記録は消さない）。
    UNKNOWN = "unknown"


def owner_label(guild: discord.Guild | None, owner_id: int) -> str:
    """部屋主の表示名（見つからなければ ID）。メンションは使わない（通知を飛ばさない）。"""
    member = guild.get_member(int(owner_id)) if guild is not None else None
    if member is not None:
        return member.display_name
    return f"ID `{owner_id}`"


def room_state_labels(room: tempvoice_service.TempRoom) -> str:
    """部屋の状態（ロック・非表示）を短い日本語にする。"""
    labels: list[str] = []
    if room.locked:
        labels.append("🔒 ロック中")
    if room.hidden:
        labels.append("🙈 非表示")
    return " / ".join(labels) if labels else "🟢 誰でも参加できます"


def panel_embed(
    room: tempvoice_service.TempRoom,
    *,
    guild: discord.Guild | None,
    member_count: int | None = None,
) -> discord.Embed:
    """部屋主用コントロールパネルの Embed。"""
    embed = info_embed(f"🔊 {room.name or '部屋'}", "この部屋の設定は、下のボタンから変更できます。")
    field(embed, "部屋主", owner_label(guild, room.owner_id), inline=True)
    field(
        embed,
        "人数制限",
        "無制限" if not room.user_limit else f"{room.user_limit} 人",
        inline=True,
    )
    field(embed, "状態", room_state_labels(room), inline=True)
    if member_count is not None:
        field(embed, "いまの人数", f"{member_count} 人", inline=True)
    field(
        embed,
        "ボタン",
        "🔒 ロック / 解除（部屋主以外の参加を止める）\n"
        "🙈 非表示 / 表示（一覧から隠す）\n"
        "👥 人数制限・✏️ 部屋名（入力フォーム）\n"
        "👑 譲渡・👢 キック（下のメニューから相手を選ぶ）\n"
        "🙋 部屋主がいないときに押すと、部屋主になれます",
        inline=False,
    )
    embed.set_footer(text="Moriq 自動ボイスチャンネル")
    return embed


class TempVoicePanelView(discord.ui.View):
    """部屋主用の永続コントロールパネル（再起動しても反応する）。"""

    def __init__(self, room: tempvoice_service.TempRoom | None = None) -> None:
        super().__init__(timeout=None)
        if room is not None:
            self.lock.label = "🔓 ロック解除" if room.locked else "🔒 ロック"
            self.hide.label = "👁 表示に戻す" if room.hidden else "🙈 非表示"

    async def _run(self, interaction: discord.Interaction, action: str) -> None:
        cog = interaction.client.get_cog("TempVoice")
        if not isinstance(cog, TempVoice):
            await interaction.response.send_message(
                embed=error_embed(
                    "操作できません",
                    "自動ボイスチャンネルの機能が読み込まれていません。時間をおいてもう一度お試しください。",
                ),
                ephemeral=True,
            )
            return
        await cog.handle_panel_action(interaction, action)

    @discord.ui.button(label="🔒 ロック", style=discord.ButtonStyle.secondary, custom_id="tempvoice:panel:lock", row=0)
    async def lock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "lock")

    @discord.ui.button(label="🙈 非表示", style=discord.ButtonStyle.secondary, custom_id="tempvoice:panel:hide", row=0)
    async def hide(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "hide")

    @discord.ui.button(label="👥 人数制限", style=discord.ButtonStyle.primary, custom_id="tempvoice:panel:limit", row=0)
    async def limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "limit")

    @discord.ui.button(label="✏️ 部屋名", style=discord.ButtonStyle.primary, custom_id="tempvoice:panel:rename", row=0)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "rename")

    @discord.ui.button(
        label="🙋 部屋主になる", style=discord.ButtonStyle.success, custom_id="tempvoice:panel:claim", row=0
    )
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "claim")

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="👑 部屋主を譲る相手を選ぶ",
        min_values=1,
        max_values=1,
        custom_id="tempvoice:panel:transfer",
        row=1,
    )
    async def transfer(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        await self._run(interaction, "transfer")

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="👢 部屋から出す人を選ぶ",
        min_values=1,
        max_values=1,
        custom_id="tempvoice:panel:kick",
        row=2,
    )
    async def kick(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        await self._run(interaction, "kick")


class TempVoiceDeleteConfirmView(discord.ui.View):
    """`/tempvoice delete` の確認（押した人とギルドの権限は都度検証する）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _run(self, interaction: discord.Interaction, *, confirm: bool) -> None:
        cog = interaction.client.get_cog("TempVoice")
        if not isinstance(cog, TempVoice):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "自動ボイスチャンネルの機能が読み込まれていません。"),
                ephemeral=True,
            )
            return
        await cog.handle_delete_confirmation(interaction, confirm=confirm)

    @discord.ui.button(label="削除する", style=discord.ButtonStyle.danger, custom_id="tempvoice:delete:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, confirm=True)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="tempvoice:delete:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, confirm=False)


class TempVoiceLimitModal(discord.ui.Modal):
    """人数制限の入力フォーム（提出は `on_interaction` で受ける）。"""

    def __init__(self, current: int = 0) -> None:
        super().__init__(title=LIMIT_MODAL_TITLE, timeout=None, custom_id="tempvoice:modal:limit")
        self.value_input = discord.ui.TextInput(
            label="人数制限（0 = 無制限・最大 99）",
            placeholder="例: 5",
            default=str(int(current)),
            max_length=2,
            required=True,
            custom_id="tempvoice:modal:limit_value",
        )
        self.add_item(self.value_input)


class TempVoiceRenameModal(discord.ui.Modal):
    """部屋名の入力フォーム（提出は `on_interaction` で受ける）。"""

    def __init__(self, current: str = "") -> None:
        super().__init__(title=RENAME_MODAL_TITLE, timeout=None, custom_id="tempvoice:modal:rename")
        self.value_input = discord.ui.TextInput(
            label="部屋名",
            default=current[:100],
            max_length=tempvoice_service.ROOM_NAME_LIMIT,
            required=True,
            custom_id="tempvoice:modal:name_value",
        )
        self.add_item(self.value_input)


def extract_modal_value(components: Any, custom_id: str) -> str | None:
    """Modal 提出の生ペイロードから、部品の値を取り出す（入れ子をたどる）。"""
    if isinstance(components, dict):
        if components.get("custom_id") == custom_id and isinstance(components.get("value"), str):
            return str(components["value"])
        for key in ("components", "component"):
            if key in components:
                found = extract_modal_value(components[key], custom_id)
                if found is not None:
                    return found
        return None
    if isinstance(components, (list, tuple)):
        for item in components:
            found = extract_modal_value(item, custom_id)
            if found is not None:
                return found
    return None


class TempVoice(commands.Cog):
    """ハブ VC から個人部屋を作る・片付ける・部屋主の操作を扱う。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 同じ人の作成を直列化する（連続・同時の入室で 2 つ作らない）。
        self._user_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._user_lock_users: dict[tuple[int, int], int] = {}
        # 部屋の削除・譲渡を直列化する（空室の二重削除を防ぐ）。
        self._room_locks: dict[int, asyncio.Lock] = {}
        self._room_lock_users: dict[int, int] = {}
        # 作成（上限の判定 → チャンネル作成 → 記録）をギルド単位で直列化する
        # （残り 1 室のときに 2 人が同時に入っても、上限を超えて作らない）。
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._guild_lock_users: dict[int, int] = {}
        # 起動時の孤児掃除を二重に走らせない。
        self._startup_task: asyncio.Task[None] | None = None
        # 起動時の掃除を 1 回終えたか（再接続の `on_ready` で空室を消し直さない）。
        self._startup_done = False
        # 前回の起動時掃除で設定・部屋一覧を読めず、点検できなかったギルド（再接続でここだけやり直す）。
        self._cleanup_retry_guilds: set[int] = set()
        # 起動時掃除の基準時刻（これより後に作られた部屋は、起動時の空室削除の対象にしない）。
        # `on_ready` はギルドの読み込みが終わるまで来ないが、その間にも入室イベントは届くため、
        # 掃除が始まる時点ではなく Cog を読み込んだ時点を基準にする。
        self._startup_started_at: datetime | None = datetime.now(UTC)
        # 部屋ごとの「実際に入った順」（チャンネル ID → メンバー ID → 入った時刻）。
        # 再起動で消えるため、分からないときはサーバー参加時刻で代用する。
        self._arrivals: dict[int, dict[int, float]] = {}
        # Modal を開いた人と部屋の対応（Modal 提出に message が付かない環境のフォールバック）。
        self._modal_rooms: dict[tuple[int, int], int] = {}

    @asynccontextmanager
    async def _lock(self, locks: dict[Any, asyncio.Lock], users: dict[Any, int], key: Any) -> AsyncIterator[None]:
        """キー単位のロック（使い終わったら辞書から外す）。"""
        lock = locks.setdefault(key, asyncio.Lock())
        users[key] = users.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            users[key] -= 1
            if users[key] <= 0:
                users.pop(key, None)
                locks.pop(key, None)

    def _user_lock(self, guild_id: int, user_id: int) -> AsyncIterator[None]:
        return self._lock(self._user_locks, self._user_lock_users, (int(guild_id), int(user_id)))

    def _room_lock(self, channel_id: int) -> AsyncIterator[None]:
        return self._lock(self._room_locks, self._room_lock_users, int(channel_id))

    def _guild_lock(self, guild_id: int) -> AsyncIterator[None]:
        return self._lock(self._guild_locks, self._guild_lock_users, int(guild_id))

    async def cog_load(self) -> None:
        self.bot.add_view(TempVoicePanelView())
        self.bot.add_view(TempVoiceDeleteConfirmView())

    async def cog_unload(self) -> None:
        if self._startup_task is not None and not self._startup_task.done():
            self._startup_task.cancel()
        self._startup_task = None

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """起動時（再接続で複数回呼ばれても 1 回だけ）孤児の部屋を掃除する。

        掃除が終わったあとの `on_ready`（再接続）ではやり直さない。やり直すと、
        `delete_when_empty=False` で残している空室が、ただの再接続で消されてしまう。
        """
        if self._startup_done or (self._startup_task is not None and not self._startup_task.done()):
            return
        self._startup_task = asyncio.create_task(self.run_startup_cleanup())

    async def run_startup_cleanup(self) -> None:
        """起動時の掃除を走らせ、終わったことを覚えておく。

        設定の読み込みなどで点検できなかったギルドが残ったときは「終わった」ことにせず、
        次の `on_ready`（再接続）でそのギルドだけをやり直す（DB が一時的に使えないだけで
        掃除を諦めない。終わったギルドをやり直して、あとで空になった部屋を消さない）。
        """
        if self._startup_started_at is None:
            # 起動後に作られた部屋は、再試行の空室削除の対象にしない（作った時の設定を尊重する）。
            self._startup_started_at = datetime.now(UTC)
        # Bot から外れたギルドは、いつまでも再試行を待たずに諦める（掃除を「終わった」ことにする）。
        retrying = bool(self._cleanup_retry_guilds)
        self._cleanup_retry_guilds &= {guild.id for guild in self.bot.guilds}
        targets = None
        if retrying:
            # 再試行は、点検できなかったギルドだけ（すべて外れていたら何もせず終える。
            # 全ギルドの走査に戻すと、終わったギルドの空室まで消してしまう）。
            targets = [guild for guild in self.bot.guilds if guild.id in self._cleanup_retry_guilds]
        try:
            await self.sync_orphans(targets)
        except Exception:  # noqa: BLE001 - 掃除の失敗で Bot を止めない
            logger.exception("起動時の孤児掃除に失敗しました（次の再接続で再試行します）")
            return
        if self._cleanup_retry_guilds:
            return  # 点検できなかったギルドが残っている（次の再接続でやり直す）
        self._startup_done = True

    # ------------------------------------------------------------------ commands
    @commands.hybrid_group(
        name="tempvoice",
        description="自動ボイスチャンネル（ハブ VC に入ると自分の部屋ができる機能）を設定します。",
        invoke_without_command=True,
        fallback="guide",
    )
    @commands.guild_only()
    async def tempvoice(self, ctx: commands.Context) -> None:
        await self.send_guide(ctx)

    async def send_guide(self, ctx: commands.Context) -> None:
        """使い方の案内（`/tempvoice`・`/tempvoice guide`・`.!tempvoice` で共通）。"""
        await ctx.reply(
            embed=info_embed(
                "自動ボイスチャンネルの使い方",
                "`/tempvoice setup` でハブ VC（例: ➕ 部屋を作る）を決めると、その VC に入った人が"
                "自分の部屋を作れるようになります。\n"
                "`/tempvoice status` で状態、`/tempvoice enable` / `disable` で ON/OFF、"
                "`/tempvoice delete` で設定を削除できます。\n\n"
                "部屋主は投稿されたコントロールパネルから、ロック・非表示・人数制限・部屋名の変更・"
                "部屋主の譲渡・メンバーのキックができます。",
            ),
            mention_author=False,
        )

    @tempvoice.command(
        name="setup", description="自動ボイスチャンネルを設置します（ハブ VC に入ると自分の部屋ができます）。"
    )
    @app_commands.describe(
        hub_channel="入室すると部屋が作られるハブのボイスチャンネル（省略すると「➕ 部屋を作る」を作成）",
        category="部屋を作るカテゴリ（省略するとハブ VC と同じカテゴリ）",
        panel_channel="部屋主用のコントロールパネルを投稿するテキストチャンネル（省略すると実行したチャンネル）",
        name_template="部屋名のテンプレート（{user} は表示名・{username} はユーザー名。例: {user} の部屋）",
        user_limit="部屋の既定の人数制限（0 = 無制限・最大 99）",
        max_rooms="サーバー全体で同時に作れる部屋の上限（1〜100・既定 20）",
    )
    @commands.has_guild_permissions(manage_channels=True)
    async def setup(
        self,
        ctx: commands.Context,
        hub_channel: discord.VoiceChannel | None = None,
        category: discord.CategoryChannel | None = None,
        panel_channel: discord.TextChannel | None = None,
        name_template: str | None = None,
        user_limit: int = tempvoice_service.DEFAULT_USER_LIMIT,
        max_rooms: int = tempvoice_service.DEFAULT_MAX_ROOMS,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        problem = self.bot_permission_problem(guild)
        if problem:
            await ctx.reply(embed=error_embed("設置できません", problem), mention_author=False)
            return
        target_category = category or (hub_channel.category if hub_channel is not None else None)
        # 設定には「明示されたカテゴリ」だけを保存する（省略時はハブの現在のカテゴリに追従させる）。
        saved_category = int(category.id) if category is not None else None
        panel = panel_channel or ctx.channel
        if not isinstance(panel, discord.TextChannel):
            await ctx.reply(
                embed=error_embed(
                    "設置できません",
                    "コントロールパネルの投稿先にはテキストチャンネルを指定してください"
                    "（ボイスチャンネルのチャットには Bot から投稿できません）。",
                ),
                mention_author=False,
            )
            return
        panel_permissions = panel.permissions_for(guild.me)
        if not panel_permissions.send_messages or not panel_permissions.embed_links:
            missing = "メッセージを送る" if not panel_permissions.send_messages else "埋め込みリンクを貼る"
            await ctx.reply(
                embed=error_embed("設置できません", f"{panel.mention} に{missing}権限がありません。"),
                mention_author=False,
            )
            return
        try:
            template = tempvoice_service.clean_name_template(name_template)
            limit = tempvoice_service.validate_user_limit(user_limit)
            room_limit = tempvoice_service.validate_max_rooms(max_rooms)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        if hub_channel is not None:
            if await tempvoice_service.get_room(self.bot.db, hub_channel.id) is not None:
                await ctx.reply(
                    embed=error_embed(
                        "設置できません",
                        f"{hub_channel.mention} は自動で作られた部屋です。ハブには別のボイスチャンネルを選んでください。",
                    ),
                    mention_author=False,
                )
                return
            hub = hub_channel
            created_hub: discord.VoiceChannel | None = None
        else:
            try:
                hub = await guild.create_voice_channel(
                    tempvoice_service.sanitize_room_name(DEFAULT_HUB_NAME),
                    category=target_category,
                    reason=f"自動ボイスチャンネルのハブを作成（{ctx.author}）",
                )
            except discord.Forbidden:
                await ctx.reply(
                    embed=error_embed(
                        "設置できません", "ハブ VC を作る権限がありません。ボイスチャンネルを指定してください。"
                    ),
                    mention_author=False,
                )
                return
            except discord.HTTPException:
                logger.exception("ハブ VC を作成できませんでした guild=%s", guild.id)
                await ctx.reply(
                    embed=error_embed(
                        "設置できません", "ハブ VC を作成できませんでした。時間をおいてもう一度お試しください。"
                    ),
                    mention_author=False,
                )
                return
            created_hub = hub
        try:
            settings = await tempvoice_service.save_settings(
                self.bot.db,
                guild.id,
                hub_channel_id=hub.id,
                category_id=saved_category,
                panel_channel_id=panel.id,
                name_template=template,
                default_user_limit=limit,
                max_rooms=room_limit,
                delete_when_empty=True,
                cleanup_on_startup=True,
                enabled=True,
                updated_by=ctx.author.id,
            )
        except ValueError as error:
            await self.remove_unsaved_hub(guild, created_hub)
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        except Exception:  # noqa: BLE001 - 保存できなかったハブを残さない（設定の無い VC を置き去りにしない）
            logger.exception("自動ボイスチャンネルの設定を保存できませんでした guild=%s", guild.id)
            await self.remove_unsaved_hub(guild, created_hub)
            await ctx.reply(
                embed=error_embed(
                    "設置できません",
                    "設定を保存できませんでした。時間をおいてもう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        embed = success_embed("自動ボイスチャンネルを設置しました", f"{hub.mention} に入ると、自分の部屋ができます。")
        field(embed, "ハブ VC", hub.mention, inline=True)
        field(
            embed,
            "部屋のカテゴリ",
            target_category.name if target_category is not None else "指定なし（サーバーの最上位）",
            inline=True,
        )
        field(embed, "コントロールパネル", panel.mention, inline=True)
        field(embed, "部屋名", f"`{settings.name_template}`", inline=True)
        field(embed, "既定の人数制限", "無制限" if not limit else f"{limit} 人", inline=True)
        field(embed, "同時に作れる部屋", f"{room_limit} 室", inline=True)
        field(
            embed,
            "あとから変える",
            "`/tempvoice status` で状態、`/tempvoice disable` で停止、`/tempvoice delete` で削除できます。"
            "Web ダッシュボードの「🧩 機能設定 → 🔊 自動ボイス」からも変更できます。",
            inline=False,
        )
        if problem := self.overwrite_permission_problem(guild):
            # 部屋の作成自体はできるため、設置は止めずに「ロック・非表示が使えない」ことを伝える。
            field(embed, "⚠️ 注意", problem, inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    @tempvoice.command(name="status", description="自動ボイスチャンネルの設定と、動かない原因を表示します。")
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
        viewer = ctx.author if isinstance(ctx.author, discord.Member) else None
        can_manage = viewer is not None and viewer.guild_permissions.manage_channels
        embed = await self.status_embed(guild, settings, rooms, show_rooms=can_manage)
        await ctx.reply(embed=embed, mention_author=False)

    @tempvoice.command(
        name="enable", description="自動ボイスチャンネルを有効にします（ハブ VC への入室で部屋を作ります）。"
    )
    @commands.has_guild_permissions(manage_channels=True)
    async def enable(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        if not settings.configured:
            await ctx.reply(
                embed=error_embed("変更できません", "先に `/tempvoice setup` でハブ VC を設定してください。"),
                mention_author=False,
            )
            return
        problem = self.bot_permission_problem(guild) or self.hub_problem(guild, settings)
        if problem:
            await ctx.reply(embed=error_embed("有効にできません", problem), mention_author=False)
            return
        updated = await tempvoice_service.set_enabled(self.bot.db, guild.id, True, updated_by=ctx.author.id)
        if updated is None:
            await ctx.reply(
                embed=error_embed("変更できません", "先に `/tempvoice setup` で設定してください。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed(
                "自動ボイスチャンネルを有効にしました", f"{self.hub_label(guild, updated)} に入ると部屋ができます。"
            ),
            mention_author=False,
        )

    @tempvoice.command(name="disable", description="自動ボイスチャンネルを停止します（新しい部屋を作らなくします）。")
    @commands.has_guild_permissions(manage_channels=True)
    async def disable(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        if not settings.configured:
            await ctx.reply(
                embed=error_embed("変更できません", "自動ボイスチャンネルが設定されていません。"), mention_author=False
            )
            return
        await tempvoice_service.set_enabled(self.bot.db, guild.id, False, updated_by=ctx.author.id)
        embed = warning_embed(
            "自動ボイスチャンネルを停止しました",
            "ハブ VC に入っても新しい部屋は作りません。すでにある部屋はそのまま使え、"
            "全員が退出すると自動で片付けます。再開するときは `/tempvoice enable` を実行してください。",
        )
        await ctx.reply(embed=embed, mention_author=False)

    @tempvoice.command(
        name="delete", description="自動ボイスチャンネルの設定を削除します（作成した部屋も片付けます）。"
    )
    @commands.has_guild_permissions(manage_channels=True)
    async def delete(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
        if not settings.configured and not rooms:
            await ctx.reply(
                embed=error_embed("削除できません", "自動ボイスチャンネルが設定されていません。"), mention_author=False
            )
            return
        embed = warning_embed(
            "自動ボイスチャンネルを削除しますか？",
            f"設定と、いまある部屋 {len(rooms)} 室・コントロールパネルを削除します。"
            "ハブ VC 自体は残るので、必要なら Discord から手動で削除してください。",
        )
        message = await ctx.reply(embed=embed, view=TempVoiceDeleteConfirmView(), mention_author=False)
        # 確認は「実行した本人・そのときの設定」に結び付ける（古い確認で別の部屋を消さない）。
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind="tempvoice:delete",
            payload={"actor_id": ctx.author.id, "version": settings.version},
        )

    # ------------------------------------------------------------------ helpers（コマンド・イベント共通）
    def bot_permission_problem(self, guild: discord.Guild) -> str | None:
        """Bot に足りない権限を日本語で返す（足りていれば `None`）。"""
        me = guild.me
        if me is None:
            return "Bot の権限を確認できません。時間をおいてもう一度お試しください。"
        missing = [label for name, label in BOT_PERMISSIONS if not getattr(me.guild_permissions, name, False)]
        if missing:
            return (
                f"Bot に「{'」「'.join(missing)}」の権限がありません。"
                "サーバー設定 → ロール で Bot に権限を付けてから、もう一度お試しください。"
            )
        return None

    def overwrite_permission_problem(self, guild: discord.Guild) -> str | None:
        """ロック・非表示（チャンネルの権限の上書き）に必要な権限を確かめる。

        Discord でチャンネルの権限の上書きを変えるには「ロールの管理」が要る
        （部屋の作成・移動は「チャンネルを管理」「メンバーを移動」だけで足りる）。
        """
        me = guild.me
        if me is not None and me.guild_permissions.manage_roles:
            return None
        return (
            "ロック・非表示の切り替えには、Bot に「ロールの管理」の権限が必要です。"
            "サーバー設定 → ロール で Bot に権限を付けてから、もう一度お試しください。"
        )

    def hub_problem(self, guild: discord.Guild, settings: tempvoice_service.TempVoiceSettings) -> str | None:
        """ハブ VC が使える状態かを確かめる。"""
        if settings.hub_channel_id is None:
            return "ハブ VC が設定されていません。`/tempvoice setup` で設定してください。"
        hub = guild.get_channel(settings.hub_channel_id)
        if hub is None:
            return "設定されたハブ VC が見つかりません（削除された可能性があります）。`/tempvoice setup` で設定し直してください。"
        if not isinstance(hub, discord.VoiceChannel):
            return "設定されたハブ VC はボイスチャンネルではありません。`/tempvoice setup` で設定し直してください。"
        return None

    def hub_label(self, guild: discord.Guild, settings: tempvoice_service.TempVoiceSettings) -> str:
        hub = guild.get_channel(settings.hub_channel_id) if settings.hub_channel_id else None
        return hub.mention if hub is not None else "ハブ VC"

    async def status_embed(
        self,
        guild: discord.Guild,
        settings: tempvoice_service.TempVoiceSettings,
        rooms: list[tempvoice_service.TempRoom],
        *,
        show_rooms: bool = False,
    ) -> discord.Embed:
        """`/tempvoice status` の Embed（設定・部屋・動かない原因）。"""
        if not settings.configured:
            return warning_embed(
                "自動ボイスチャンネルは未設定です",
                "`/tempvoice setup` でハブ VC を決めると使えるようになります（ハブ VC を省略すると作成します）。",
            )
        embed = info_embed(
            "🔊 自動ボイスチャンネル",
            "有効です。ハブ VC に入ると自分の部屋ができます。"
            if settings.enabled
            else "停止中です（`/tempvoice enable` で再開）。",
        )
        field(embed, "ハブ VC", self.hub_label(guild, settings), inline=True)
        category = guild.get_channel(settings.category_id) if settings.category_id else None
        field(embed, "部屋のカテゴリ", category.name if category is not None else "指定なし", inline=True)
        panel = guild.get_channel(settings.panel_channel_id) if settings.panel_channel_id else None
        field(embed, "コントロールパネル", panel.mention if panel is not None else "未設定", inline=True)
        field(embed, "部屋名", f"`{settings.name_template}`", inline=True)
        field(
            embed,
            "既定の人数制限",
            "無制限" if not settings.default_user_limit else f"{settings.default_user_limit} 人",
            inline=True,
        )
        field(embed, "いまの部屋", f"{len(rooms)} / {settings.max_rooms} 室", inline=True)
        field(embed, "空室の自動削除", "ON" if settings.delete_when_empty else "OFF", inline=True)
        field(embed, "起動時の孤児掃除", "ON" if settings.cleanup_on_startup else "OFF", inline=True)
        if rooms and show_rooms:
            lines = [
                f"・{name}（部屋主: {owner_label(guild, room.owner_id)}）"
                for room in rooms[:10]
                for name in [self._room_display_name(guild, room)]
            ]
            if len(rooms) > 10:
                lines.append(f"…他 {len(rooms) - 10} 室")
            field(embed, "部屋の一覧", _clip("\n".join(lines), 1000), inline=False)
        problems = []
        if problem := self.bot_permission_problem(guild):
            problems.append(problem)
        if problem := self.overwrite_permission_problem(guild):
            problems.append(problem)
        if problem := self.hub_problem(guild, settings):
            problems.append(problem)
        if rooms and not show_rooms:
            field(
                embed,
                "部屋の一覧",
                "部屋名と部屋主は「チャンネルを管理」を持つ人だけに表示します。",
                inline=False,
            )
        if problems:
            field(embed, "⚠️ 対応が必要な点", _clip("\n".join(problems), 1000), inline=False)
        return embed

    def _room_display_name(self, guild: discord.Guild, room: tempvoice_service.TempRoom) -> str:
        channel = guild.get_channel(room.channel_id)
        name = getattr(channel, "name", None) or room.name or f"ID {room.channel_id}"
        return f"🔊 {name}"

    def member_join_key(self, channel_id: int, member: discord.Member) -> float | None:
        """残留メンバーから次の部屋主を選ぶときの並び順（その部屋に早く入った人が優先）。

        Bot は VC の入室順を Discord から取得できないため、入室のイベントで記録した
        時刻を使う。再起動後など記録が無いときはサーバー参加時刻で代用する。
        """
        arrived = self._arrivals.get(int(channel_id), {}).get(int(member.id))
        if arrived is not None:
            return arrived
        joined = getattr(member, "joined_at", None)
        return joined.timestamp() if joined is not None else None

    def note_arrival(self, channel_id: int, member: discord.Member) -> None:
        """部屋に入った時刻を記録する（同じ部屋に居続ける間は最初の時刻を保つ）。"""
        if member.bot:
            return
        arrivals = self._arrivals.setdefault(int(channel_id), {})
        arrivals.setdefault(int(member.id), asyncio.get_running_loop().time())

    def forget_arrival(self, channel_id: int, member_id: int) -> None:
        arrivals = self._arrivals.get(int(channel_id))
        if arrivals is None:
            return
        arrivals.pop(int(member_id), None)
        if not arrivals:
            self._arrivals.pop(int(channel_id), None)

    def forget_all_arrivals(self, channel_id: int) -> None:
        """部屋が消えたとき、その部屋の入室の記録をまとめて捨てる（記録だけ残さない）。"""
        self._arrivals.pop(int(channel_id), None)

    async def member_or_none(self, guild: discord.Guild, user_id: int | None) -> discord.Member | None:
        """その人のメンバーを返す（キャッシュに無ければ取り直す・見つからなければ `None`）。"""
        if user_id is None:
            return None
        member = guild.get_member(int(user_id))
        if isinstance(member, discord.Member):
            return member
        try:
            fetched = await guild.fetch_member(int(user_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
        return fetched if isinstance(fetched, discord.Member) else None

    def human_members(self, channel: Any) -> list[discord.Member]:
        """Bot を除いた、いまそのチャンネルにいるメンバー。"""
        return [member for member in getattr(channel, "members", []) or [] if not member.bot]

    # ------------------------------------------------------------------ 入室・退出
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """ハブ VC への入室で部屋を作り、部屋が空になったら片付ける。"""
        if member.bot or member.guild is None:
            return
        guild = member.guild
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        hub_id = settings.hub_channel_id
        after_channel = getattr(after, "channel", None)
        before_channel = getattr(before, "channel", None)
        if before_channel is not None and after_channel is not None and before_channel.id == after_channel.id:
            return  # ミュート・デフなど、同じチャンネル内の変化
        # 部屋への入室（入った順の記録）。停止中でも、記録がある部屋だけ扱う。
        if (
            after_channel is not None
            and after_channel.id != hub_id
            and getattr(before_channel, "id", None) != after_channel.id
        ):
            await self.handle_room_join(member, after_channel)
        # 部屋からの退出（空になったら片付ける・部屋主を譲る）。
        if before_channel is not None and before_channel.id != hub_id:
            if getattr(after_channel, "id", None) != before_channel.id:
                self.forget_arrival(int(before_channel.id), member.id)
            await self.handle_room_leave(member, before_channel)
        # ハブ VC への入室（部屋を作る）。
        if settings.enabled and after_channel is not None and hub_id is not None and after_channel.id == hub_id:
            await self.handle_hub_join(member, settings)

    async def handle_room_join(self, member: discord.Member, channel: Any) -> bool:
        """部屋への入室を、部屋のロックの中で記録する（空室の削除と競合させない）。

        入室と削除は同じ部屋のロックを取るため、必ずどちらかが先に終わる。

        - 入室が先: その人がいま部屋にいる状態で記録されるので、削除側が直前に
          取り直す人数で見つけ、部屋は消されない。
        - 削除が先: 入室は削除の完了を待ち、記録が無ければ何もしない（消えた部屋に
          対して「入室した」という記録だけを残さない）。この場合その人は Discord 側で
          部屋から外れるため、Bot が部屋を消したままにする状態にはならない。

        入室を記録できたら `True`。
        """
        channel_id = int(channel.id)
        async with self._room_lock(channel_id):
            room = await tempvoice_service.get_room(self.bot.db, channel_id)
            if room is None:
                self.forget_all_arrivals(channel_id)
                return False
            self.note_arrival(channel_id, member)
            return True

    async def handle_hub_join(
        self, member: discord.Member, settings: tempvoice_service.TempVoiceSettings | None = None
    ) -> None:
        """ハブ VC に入った人へ部屋を用意する（すでにあれば移動するだけ）。"""
        guild = member.guild
        if guild is None:
            return
        settings = settings or await tempvoice_service.get_settings(self.bot.db, guild.id)
        if not settings.enabled:
            return
        if problem := self.bot_permission_problem(guild):
            await self.notify_member(member, "部屋を作れません", problem)
            await self.record(
                guild, "tempvoice_denied", actor=member, detail={"reason": "bot_permissions", "problem": problem}
            )
            return
        if problem := self.hub_problem(guild, settings):
            logger.warning("ハブ VC が使えないため部屋を作りません guild=%s: %s", guild.id, problem)
            return
        async with self._user_lock(guild.id, member.id):
            existing = await tempvoice_service.get_room_by_owner(self.bot.db, guild.id, member.id)
            if existing is not None:
                state, channel = await self.lookup_voice_channel(guild, existing.channel_id)
                if state is ChannelLookup.FOUND:
                    if not existing.has_panel:
                        # パネルを置けなかった部屋（権限を直したあとの入り直し）は、ここで置き直す
                        # （パネルの無い部屋のまま移動させると、部屋主が何も操作できなくなる）。
                        refreshed = await self.post_panel(guild, existing, settings)
                        if refreshed is None or not refreshed.has_panel:
                            # 置き直せなかった（投稿先が無い・送信に失敗・記録に失敗）。部屋は残し
                            # （次の入り直しで再試行）、移動はしない。
                            await self.notify_member(
                                member,
                                "部屋を開けませんでした",
                                "コントロールパネルを登録できませんでした。少し待ってから入り直してください。",
                            )
                            return
                        existing = refreshed
                    await self.move_to_room(member, channel, existing)
                    return
                if state is ChannelLookup.MISSING:
                    # チャンネルが消えている記録は捨てて、作り直す。
                    await tempvoice_service.remove_room(self.bot.db, existing.channel_id)
                    self.forget_all_arrivals(existing.channel_id)
                    await self.delete_panel(guild, existing)
                else:
                    # 実在するかもしれない記録は消さない。確かめられないまま 2 つ目の部屋を作ると
                    # 1 人 1 部屋を壊すので、この入室は見送る（次の入室でやり直せる）。
                    logger.warning(
                        "既存の部屋の状態を確認できないため作成しません guild=%s channel=%s",
                        guild.id,
                        existing.channel_id,
                    )
                    await self.notify_member(
                        member,
                        "部屋を確認できませんでした",
                        "いまの部屋の状態を Discord から確認できませんでした。少し待ってから入り直してください。",
                    )
                    return
            async with self._guild_lock(guild.id):
                # 上限の判定から記録までをギルド単位で直列化する（残り 1 室の同時入室で超えない）。
                # 停止・削除と競合したときのために、ロックの中で設定を読み直す。
                live_settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
                if not live_settings.enabled or not live_settings.configured:
                    return
                settings = live_settings
                # カテゴリも、読み直したあとの設定で取り直す（別のカテゴリに変わっていても追従する）。
                # 未設定ならハブ VC のカテゴリを使う（設定の説明と同じ）。
                category = self.resolve_category(guild, settings)
                if settings.category_id is not None and category is None:
                    # 設定されたカテゴリが消えている。未分類のチャンネルとして作らずに中断する
                    # （あとで気づきにくい場所に部屋を作らない）。
                    logger.warning(
                        "部屋を作るカテゴリが見つからないため作成しません guild=%s category=%s",
                        guild.id,
                        settings.category_id,
                    )
                    await self.notify_member(
                        member,
                        "部屋を作れません",
                        "部屋を作るカテゴリが見つかりません（削除された可能性があります）。"
                        "サーバーの管理者に `/tempvoice setup` で設定し直してもらってください。",
                    )
                    await self.record(
                        guild,
                        "tempvoice_denied",
                        actor=member,
                        detail={"reason": "category_missing", "category_id": settings.category_id},
                    )
                    return
                problem = tempvoice_service.creation_problem(
                    owned_rooms=await tempvoice_service.count_owned(self.bot.db, guild.id, member.id),
                    guild_rooms=await tempvoice_service.count_rooms(self.bot.db, guild.id),
                    max_rooms=settings.max_rooms,
                    category_channels=len(category.channels) if category is not None else None,
                    has_category=category is not None,
                    guild_channels=len(guild.channels),
                )
                if problem:
                    await self.notify_member(member, "部屋を作れません", problem)
                    await self.record(
                        guild, "tempvoice_denied", actor=member, detail={"reason": "limit", "problem": problem}
                    )
                    return
                name = tempvoice_service.render_room_name(
                    settings.name_template,
                    user_name=getattr(member, "display_name", None) or str(member),
                    username=getattr(member, "name", None),
                )
                try:
                    channel = await guild.create_voice_channel(
                        name,
                        category=category,
                        user_limit=settings.default_user_limit,
                        reason=f"自動ボイスチャンネル: {member} の部屋",
                    )
                except discord.Forbidden:
                    await self.notify_member(
                        member,
                        "部屋を作れません",
                        "Bot に「チャンネルを管理」の権限がありません。サーバーの管理者に連絡してください。",
                    )
                    await self.record(guild, "tempvoice_denied", actor=member, detail={"reason": "forbidden"})
                    return
                except discord.HTTPException:
                    logger.exception("部屋を作成できませんでした guild=%s user=%s", guild.id, member.id)
                    await self.notify_member(
                        member, "部屋を作れません", "Discord 側で作成に失敗しました。少し待ってから入り直してください。"
                    )
                    await self.record(guild, "tempvoice_denied", actor=member, detail={"reason": "http_error"})
                    return
                try:
                    room = await tempvoice_service.add_room(
                        self.bot.db,
                        guild.id,
                        channel.id,
                        member.id,
                        hub_channel_id=settings.hub_channel_id,
                        name=channel.name,
                        user_limit=settings.default_user_limit,
                    )
                except ValueError:
                    # 同時に入室した別のイベントが先に部屋を作った（一意索引）。作ったばかりの部屋は消す。
                    await self.discard_channel(guild, channel, reason="自動ボイスチャンネル: 二重作成の取り消し")
                    return
                except Exception:  # noqa: BLE001 - DB の失敗で、記録の無い部屋を残さない
                    logger.exception("部屋を記録できませんでした guild=%s channel=%s", guild.id, channel.id)
                    # 記録できなかったことを確かめてから、作ったばかりの部屋を片付ける。
                    if await tempvoice_service.get_room(self.bot.db, channel.id) is None:
                        await self.discard_channel(
                            guild, channel, reason="自動ボイスチャンネル: 記録できなかったため取り消し"
                        )
                    return
            room = await self.post_panel(guild, room, settings)
            if room is None or not room.has_panel:
                # パネルを置けなかった部屋は、部屋主が何も操作できないので作らない
                # （移動してから「操作できない部屋」を残さない）。`post_panel` は投稿先が無い・
                # 送信に失敗したときも、記録の無い部屋を返す（`None` だけを見ると見落とす）。
                await self.notify_member(
                    member,
                    "部屋を作れませんでした",
                    "コントロールパネルを登録できませんでした。少し待ってから入り直してください。",
                )
                await self.discard_channel(
                    guild, channel, reason="自動ボイスチャンネル: パネルを登録できなかったため取り消し"
                )
                return
            if not await self.move_to_room(member, channel, room):
                # ハブから別の場所へ移っていた・移動できなかったときは、空の部屋を残さない。
                # Discord 側の削除が成功した（またはすでに無い）ことを確かめてから記録を消す
                # （消せなかったときに記録だけ失うと、起動時の掃除でも見つけられない孤児になる）。
                if not await self.delete_channel(channel, reason="自動ボイスチャンネル: 移動できなかったため取り消し"):
                    logger.warning(
                        "移動できなかった部屋を削除できませんでした（記録を残して次の掃除で再試行します）"
                        " guild=%s channel=%s",
                        guild.id,
                        channel.id,
                    )
                    return
                await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                self.forget_all_arrivals(room.channel_id)
                await self.delete_panel(guild, room)
                return
            await self.record(
                guild,
                "tempvoice_create",
                actor=member,
                detail={"channel_id": channel.id, "name": channel.name},
            )

    async def remove_unsaved_hub(self, guild: discord.Guild, hub: discord.VoiceChannel | None) -> None:
        """設定を保存できなかったときに、この呼び出しで作ったハブ VC だけを片付ける。

        `hub` が `None`（もともとあった VC をハブに選んだ）ときは絶対に消さない。
        保存されているかを確かめ、この VC がハブとして記録されていなければ消す。
        """
        if hub is None:
            return
        try:
            settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        except Exception:  # noqa: BLE001 - 確かめられないときは、保存済みかもしれないハブを消さない
            logger.exception("保存できたか確認できないため、ハブ VC を残します guild=%s channel=%s", guild.id, hub.id)
            return
        if settings.hub_channel_id == int(hub.id):
            return  # 保存されているハブは消さない
        if not await self.delete_channel(hub, reason="自動ボイスチャンネル: 設定を保存できなかったため取り消し"):
            logger.warning("保存できなかったハブ VC を削除できませんでした guild=%s channel=%s", guild.id, hub.id)

    def resolve_category(self, guild: discord.Guild, settings: tempvoice_service.TempVoiceSettings) -> Any:
        """部屋を作るカテゴリを解決する。

        設定されたカテゴリがあればそれ（見つからなければ `None`）。未設定のときは
        ハブ VC のいまのカテゴリを使う（`/tempvoice setup` の「省略するとハブ VC と同じ
        カテゴリ」・Web の空欄「ハブ VC と同じカテゴリ」と同じ扱い）。
        """
        if settings.category_id:
            channel = guild.get_channel(settings.category_id)
            return channel if isinstance(channel, discord.CategoryChannel) else None
        hub = guild.get_channel(settings.hub_channel_id) if settings.hub_channel_id else None
        hub_category = getattr(hub, "category", None)
        return hub_category if isinstance(hub_category, discord.CategoryChannel) else None

    async def move_to_room(
        self, member: discord.Member, channel: discord.VoiceChannel, room: tempvoice_service.TempRoom
    ) -> bool:
        """ハブ VC から自分の部屋へ移動する（移動できたら `True`）。

        作っている間に本人が別の場所へ移っていたら、その場から引き抜かない
        （古いイベントで新しい行動を邪魔しない）。移動できなかったときは `False` を返し、
        呼び出し側が空の部屋を片付ける。
        """
        current = getattr(member.voice, "channel", None)
        if current == channel:
            await self.refresh_panel(member.guild, room)
            return True
        settings = await tempvoice_service.get_settings(self.bot.db, member.guild.id)
        if current is None or current.id != settings.hub_channel_id:
            return False  # もうハブにいない
        try:
            await member.move_to(channel, reason="自動ボイスチャンネル: 自分の部屋へ移動")
        except discord.Forbidden:
            await self.notify_member(
                member,
                "部屋に入れませんでした",
                "Bot に「メンバーを移動」の権限がありません。サーバーの管理者に連絡してください。",
            )
            await self.record(member.guild, "tempvoice_denied", actor=member, detail={"reason": "move_forbidden"})
            return False
        except discord.HTTPException:
            logger.exception("部屋への移動に失敗しました guild=%s user=%s", member.guild.id, member.id)
            await self.notify_member(
                member, "部屋に入れませんでした", "Discord 側で移動に失敗しました。もう一度入り直してください。"
            )
            return False
        await self.refresh_panel(member.guild, room)
        return True

    async def handle_room_leave(self, member: discord.Member, channel: Any) -> None:
        """自動で作った部屋から退出したときの片付け（空室の削除・部屋主の譲渡）。"""
        room = await tempvoice_service.get_room(self.bot.db, int(channel.id))
        if room is None:
            return  # ハブ VC や、自動で作った部屋ではない
        guild = member.guild
        async with self._room_lock(room.channel_id):
            state, live = await self.lookup_voice_channel(guild, room.channel_id)
            if state is ChannelLookup.UNKNOWN:
                # 権限不足・一時的な障害では「もう無い」と決めつけない（記録を残して次の掃除で確かめる）。
                return
            if state is ChannelLookup.MISSING:
                await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                self.forget_all_arrivals(room.channel_id)
                await self.delete_panel(guild, room)
                return
            members = self.human_members(live)
            if members:
                # 譲渡したときは新しい部屋主の記録でパネルを更新する（古い部屋主を出さない）。
                room = await self.reassign_owner_if_needed(guild, room, members) or room
                await self.refresh_panel(guild, room, channel=live)
                return
            # 判断に時間のかかる読み取りは、削除の直前の確認より前に済ませる。
            settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
            if settings.configured and not settings.delete_when_empty:
                return  # 空でも部屋を残す設定（起動時の掃除・上限で管理する）
            if not await self.delete_empty_room(
                guild, room, reason="自動ボイスチャンネル: 全員が退出したため削除", actor=member
            ):
                return

    async def delete_empty_room(
        self,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        *,
        reason: str,
        actor: discord.abc.User | None = None,
    ) -> bool:
        """0 人になった部屋を消す（削除の直前に人数を取り直す・失敗したら記録を残して再試行）。

        チャンネルを消せてから記録を消す（消せなかったときに、記録だけ失って
        誰も掃除できない部屋を残さない）。呼び出し側は部屋のロックを持っている前提。
        """
        state, live = await self.lookup_voice_channel(guild, room.channel_id)
        if state is ChannelLookup.UNKNOWN:
            return False  # 実在するか確かめられない。記録を残して次の掃除に回す
        if state is ChannelLookup.MISSING:
            await tempvoice_service.remove_room(self.bot.db, room.channel_id)
            self.forget_all_arrivals(room.channel_id)
            await self.delete_panel(guild, room)
            return True
        if self.human_members(live):
            return False  # 直前に誰かが入った（消さない）
        # ここまで部屋のロックを持っているので、入室の記録（同じロックを取る）は割り込めない。
        # 人数は gateway のキャッシュ（イベントの発火前に更新される）から見るので、ここより前に
        # 入った人は確実に見つかる。これより後に入る人は、Discord が部屋を消すのと同時になる。
        if not await self.delete_channel(live, reason=reason):
            return False  # 権限不足・一時的な失敗。記録は残して次の掃除で再試行する
        await tempvoice_service.remove_room(self.bot.db, room.channel_id)
        self.forget_all_arrivals(room.channel_id)
        await self.delete_panel(guild, room)
        await self.record(
            guild, "tempvoice_delete", actor=actor, detail={"channel_id": room.channel_id, "reason": reason}
        )
        return True

    async def reassign_owner_if_needed(
        self, guild: discord.Guild, room: tempvoice_service.TempRoom, members: list[discord.Member]
    ) -> tempvoice_service.TempRoom | None:
        """部屋主がいなくなっていれば、残留メンバーのいちばん早い人へ譲る。

        譲ったときは更新後の部屋を返す（呼び出し側はその記録でパネルを更新する）。
        """
        ids = {member.id for member in members}
        if room.owner_id in ids:
            return None
        candidates = tempvoice_service.owner_candidates(
            room.owner_id,
            [(member.id, self.member_join_key(room.channel_id, member)) for member in members],
            owner_still_present=False,
        )
        new_owner: int | None = None
        for candidate_id in candidates:
            # すでに別の部屋の部屋主である人は飛ばす（1 人 1 部屋）。
            if await tempvoice_service.get_room_by_owner(self.bot.db, guild.id, candidate_id) is not None:
                continue
            try:
                claimed = await tempvoice_service.claim_owner(
                    self.bot.db, room.channel_id, candidate_id, expected_owner_id=room.owner_id
                )
            except ValueError:
                continue
            if claimed:
                new_owner = candidate_id
                break
        if new_owner is None:
            return None  # 同時に別の人が譲り受けた・譲れる人がいない
        updated = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        if updated is None:
            return None
        synced = await self.sync_owner_overwrites(
            guild, updated, previous_owner_id=room.owner_id, channel=guild.get_channel(room.channel_id)
        )
        if synced is None:
            logger.warning("部屋主の自動譲渡で権限を付け替えられませんでした channel=%s", room.channel_id)
            return updated
        await self.record(
            guild,
            "tempvoice_transfer",
            actor=guild.get_member(new_owner),
            detail={"channel_id": room.channel_id, "from": room.owner_id, "to": new_owner, "reason": "owner_left"},
        )
        return updated

    # ------------------------------------------------------------------ パネル
    async def post_panel(
        self,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        settings: tempvoice_service.TempVoiceSettings,
    ) -> tempvoice_service.TempRoom | None:
        """部屋主用のコントロールパネルを投稿し、位置を記録する（更新後の部屋を返す）。

        呼び出し側が、投稿したパネルの位置を持った部屋で続き（移動・失敗時の取り消し）を
        行えるようにする（投稿だけして位置を渡さないと、取り消しでパネルが残る）。
        送信したあとの DB 更新に失敗したときは、そのパネルを消してロールバックし、`None` を返す
        （位置を記録できていないのに、操作できない部屋へ移動させない）。
        """
        channel = guild.get_channel(settings.panel_channel_id) if settings.panel_channel_id else None
        owner = await self.member_or_none(guild, room.owner_id)
        if channel is not None and not self.panel_visible_to(channel, owner):
            logger.info(
                "投稿先が部屋主から見えないため、別の投稿先を探します guild=%s channel=%s",
                guild.id,
                getattr(channel, "id", None),
            )
            channel = None
        if channel is None:
            # 投稿先が消えている・部屋主から見えないなら、ハブ VC のカテゴリのテキストチャンネルを使う。
            channel = self.fallback_panel_channel(guild, settings, owner=owner)
        if not isinstance(channel, discord.TextChannel):
            logger.warning("コントロールパネルの投稿先が見つかりません guild=%s", guild.id)
            await self.notify_panel_problem(owner)
            return room
        embed = panel_embed(room, guild=guild)
        message = await self.send_panel(channel, embed, room)
        if message is None:
            fallback = self.fallback_panel_channel(guild, settings, owner=owner)
            if fallback is not None and fallback.id != channel.id:
                channel, message = fallback, await self.send_panel(fallback, embed, room)
        if message is None:
            logger.warning("コントロールパネルを送信できませんでした guild=%s channel=%s", guild.id, channel.id)
            # 投稿先が無い・部屋主から見えないと操作できないため、作った本人に知らせる。
            await self.notify_panel_problem(owner)
            return room
        try:
            updated = await tempvoice_service.update_room(
                self.bot.db,
                room.channel_id,
                control_channel_id=channel.id,
                control_message_id=message.id,
            )
        except Exception:  # noqa: BLE001 - DB の失敗で、DB に紐づかないパネルを残さない
            logger.exception(
                "パネルの位置を記録できませんでした（送ったパネルを片付けます） guild=%s channel=%s",
                guild.id,
                room.channel_id,
            )
            # 書き込みが実は通っていた場合に、記録済みのパネルを消さないよう読み直す。
            updated = await self.recorded_room(room, message)
            if updated is not None:
                return updated
            await self.discard_panel_message(channel, message)
            return None
        if updated is None:
            # 部屋の行が消えていた（`WHERE` が 1 行も更新しなかった）。送ったパネルは紐づけ先が無い。
            logger.warning(
                "パネルの位置を記録できませんでした（部屋の行がありません） guild=%s channel=%s",
                guild.id,
                room.channel_id,
            )
            await self.discard_panel_message(channel, message)
            return None
        return updated

    async def recorded_room(self, room: tempvoice_service.TempRoom, message: Any) -> tempvoice_service.TempRoom | None:
        """書き込みのあとに例外が出たとき、そのパネルが記録として残っているかを確かめる。"""
        try:
            recorded = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        except Exception:  # noqa: BLE001 - 読み直せないときは、孤児を残さない側に倒す
            logger.warning("パネルの記録を確かめられませんでした guild=%s channel=%s", room.guild_id, room.channel_id)
            return None
        if recorded is not None and recorded.has_panel and recorded.control_message_id == int(message.id):
            return recorded
        return None

    async def discard_panel_message(self, channel: Any, message: Any) -> None:
        """DB に紐づけられなかったパネルを消す（孤児を残さない）。

        消せないときは、後から手で片付けられるようにチャンネルとメッセージの ID をログに残す。
        """
        try:
            await message.delete()
        except discord.NotFound:
            return  # すでに消えている
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "紐づけられなかったパネルを削除できませんでした（手で削除してください） guild=%s channel=%s message=%s",
                getattr(getattr(channel, "guild", None), "id", None),
                getattr(channel, "id", None),
                getattr(message, "id", None),
            )

    async def notify_panel_problem(self, owner: discord.Member | None) -> None:
        """コントロールパネルを置けなかったことを部屋主に伝える（DM が閉じていても失敗にしない）。"""
        if owner is None:
            return
        await self.notify_member(
            owner,
            "コントロールパネルを置けませんでした",
            "投稿先の権限を確認してください（Bot に「メッセージを送信」「埋め込みリンク」の権限と、"
            "あなたが読めるチャンネルが必要です。管理者に相談してください）。",
        )

    async def send_panel(self, channel: Any, embed: discord.Embed, room: tempvoice_service.TempRoom) -> Any:
        """パネルを 1 枚送る（送れなければ `None`。呼び出し側が代替の投稿先を試す）。"""
        try:
            return await channel.send(
                embed=embed, view=TempVoicePanelView(room), allowed_mentions=discord.AllowedMentions.none()
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.info("パネルを送信できませんでした channel=%s", getattr(channel, "id", None))
            return None

    def panel_visible_to(self, channel: Any, member: discord.Member | None) -> bool:
        """部屋主がその投稿先を見られるか（見えないとパネルを開けず、部屋を操作できない）。"""
        if member is None:
            return False
        permissions = channel.permissions_for(member)
        return bool(getattr(permissions, "view_channel", False))

    def fallback_panel_channel(
        self,
        guild: discord.Guild,
        settings: tempvoice_service.TempVoiceSettings,
        *,
        owner: discord.Member | None = None,
    ) -> discord.TextChannel | None:
        """投稿先が無いときの代替（ハブ VC のカテゴリ内で、Bot も部屋主も使えるテキストチャンネル）。"""
        hub = guild.get_channel(settings.hub_channel_id) if settings.hub_channel_id else None
        category = getattr(hub, "category", None)
        if category is not None:
            for channel in category.text_channels:
                permissions = channel.permissions_for(guild.me)
                if permissions.send_messages and permissions.embed_links and self.panel_visible_to(channel, owner):
                    return channel
        return None

    async def refresh_panel(
        self,
        guild: discord.Guild | None,
        room: tempvoice_service.TempRoom,
        *,
        channel: Any = None,
    ) -> None:
        """パネルの表示を最新にする（失敗しても部屋の操作は成功のまま）。"""
        if guild is None or not room.has_panel:
            return
        panel_channel = guild.get_channel(room.control_channel_id)
        if panel_channel is None:
            return
        live = channel if channel is not None else guild.get_channel(room.channel_id)
        count = len(self.human_members(live)) if live is not None else None
        try:
            message = await panel_channel.fetch_message(room.control_message_id)
            await message.edit(embed=panel_embed(room, guild=guild, member_count=count), view=TempVoicePanelView(room))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("コントロールパネルを更新できませんでした guild=%s channel=%s", guild.id, room.channel_id)

    async def delete_panel(self, guild: discord.Guild, room: tempvoice_service.TempRoom) -> None:
        """部屋と一緒にコントロールパネルを消す（best effort）。"""
        if not room.has_panel:
            return
        channel = guild.get_channel(room.control_channel_id)
        if channel is None:
            return
        try:
            message = await channel.fetch_message(room.control_message_id)
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.info(
                "コントロールパネルを削除できませんでした guild=%s message=%s", guild.id, room.control_message_id
            )

    async def handle_panel_action(self, interaction: discord.Interaction, action: str) -> None:
        """コントロールパネルのボタン・セレクトを処理する（押すたびに権限を検証する）。"""
        guild = interaction.guild
        if guild is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        if interaction.user.bot:
            await self.respond(interaction, error_embed("操作できません", "Bot のアカウントは操作できません。"))
            return
        message = interaction.message
        if message is None:
            await self.respond(interaction, error_embed("操作できません", "このパネルは操作できません。"))
            return
        if action in {"lock", "hide", "claim", "transfer", "kick"}:
            # 権限の上書き・チャンネル編集は 3 秒を超えることがあるため、先に応答を保留する
            # （Modal を開く limit / rename は保留できないので、そのまま返す）。
            await self.defer(interaction)
        found = await tempvoice_service.get_room_by_panel(self.bot.db, message.id)
        if found is None or found.guild_id != guild.id:
            # 別のギルドのパネル（メッセージ ID の取り違え）では操作させない。
            await self.respond(
                interaction,
                warning_embed(
                    "この部屋は終了しました", "パネルの部屋はすでに削除されています。ハブ VC から入り直してください。"
                ),
            )
            return
        # 同じ部屋の操作（ロックと非表示の同時押し・譲渡など）を直列化し、判断に使う状態を
        # ロックの中で読み直す（古い状態から両方を上書きして片方が消えるのを防ぐ）。
        async with self._room_lock(found.channel_id):
            room = await tempvoice_service.get_room(self.bot.db, found.channel_id)
            if room is None:
                await self.respond(
                    interaction,
                    warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。"),
                )
                return
            channel = guild.get_channel(room.channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
                return
            actor = interaction.user
            is_owner = actor.id == room.owner_id
            can_manage = isinstance(actor, discord.Member) and actor.guild_permissions.manage_channels
            if action == "claim":
                await self.handle_claim(interaction, guild, room, channel)
                return
            if not (is_owner or can_manage):
                await self.respond(
                    interaction,
                    error_embed(
                        "操作できません", "この部屋の設定を変えられるのは部屋主と「チャンネルを管理」を持つ人だけです。"
                    ),
                )
                return
            if action == "lock":
                await self.toggle_flag(interaction, guild, room, channel, "locked")
            elif action == "hide":
                await self.toggle_flag(interaction, guild, room, channel, "hidden")
            elif action == "limit":
                await self.open_limit_modal(interaction, room)
            elif action == "rename":
                await self.open_rename_modal(interaction, room)
            elif action == "transfer":
                await self.handle_transfer(interaction, guild, room, channel)
            elif action == "kick":
                await self.handle_kick(interaction, guild, room, channel)
            else:  # pragma: no cover - 未知の操作
                await self.respond(interaction, error_embed("操作できません", "この操作には対応していません。"))

    async def handle_claim(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
    ) -> None:
        """部屋主がいない部屋で「部屋主になる」を押した人へ譲る。"""
        members = self.human_members(channel)
        ids = {member.id for member in members}
        actor = interaction.user
        if room.owner_id in ids:
            await self.respond(
                interaction,
                error_embed("操作できません", f"この部屋には部屋主（{owner_label(guild, room.owner_id)}）がいます。"),
            )
            return
        if actor.id not in ids:
            await self.respond(
                interaction,
                error_embed(
                    "操作できません",
                    "部屋主になれるのは、いまこの部屋にいる人だけです。先にボイスチャンネルへ入ってください。",
                ),
            )
            return
        try:
            claimed = await tempvoice_service.claim_owner(
                self.bot.db, room.channel_id, actor.id, expected_owner_id=room.owner_id
            )
        except ValueError as error:
            await self.respond(interaction, error_embed("部屋主になれません", str(error)))
            return
        if not claimed:
            await self.respond(interaction, warning_embed("譲れませんでした", "ほかの人が先に部屋主になりました。"))
            return
        updated = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        if updated is None:
            await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
            return
        synced = await self.sync_owner_overwrites(guild, updated, previous_owner_id=room.owner_id, channel=channel)
        if synced is None:
            await self.respond(
                interaction,
                warning_embed(
                    "部屋主は変わりましたが、権限を付け替えられませんでした",
                    "Bot に「ロールの管理」の権限があるか確認してください（部屋主は変わりました）。",
                ),
            )
            return
        updated = synced
        await self.edit_panel(interaction, guild, updated, channel, member_count=len(members))
        await self.respond(interaction, success_embed("部屋主になりました", "この部屋の設定を変更できます。"))
        await self.record(
            guild,
            "tempvoice_transfer",
            actor=actor,
            detail={"channel_id": room.channel_id, "from": room.owner_id, "to": actor.id, "reason": "claim"},
        )

    async def toggle_flag(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
        flag: str,
    ) -> None:
        """ロック・非表示を切り替え、@everyone の上書きを付け直す。"""
        if problem := self.overwrite_permission_problem(guild):
            await self.respond(interaction, error_embed("変更できません", problem))
            return
        current = bool(getattr(room, flag))
        updates = {"locked": room.locked, "hidden": room.hidden}
        updates[flag] = not current
        locked, hidden = updates["locked"], updates["hidden"]
        # 前の部屋主の許可を戻せなかった分があれば、ここで再試行する。
        saved_overwrites = await self.retry_pending_restore(guild, room, channel)
        try:
            saved = await self.apply_overwrites(
                guild,
                channel,
                owner_id=room.owner_id,
                locked=locked,
                hidden=hidden,
                saved=saved_overwrites,
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("部屋の権限を変更できませんでした guild=%s channel=%s", guild.id, room.channel_id)
            await self.respond(
                interaction,
                error_embed("変更できません", "Bot に「ロールの管理」と「チャンネルを管理」の権限が必要です。"),
            )
            return
        updated = await tempvoice_service.update_room(
            self.bot.db, room.channel_id, locked=locked, hidden=hidden, saved_overwrites=saved
        )
        if updated is None:
            await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
            return
        await self.edit_panel(interaction, guild, updated, channel)
        if flag == "locked":
            title = "🔒 ロックしました" if locked else "🔓 ロックを解除しました"
            if locked:
                body = (
                    "「@everyone」の接続を拒否しました（部屋主には個別に許可しています）。"
                    "ロールやカテゴリの設定で「接続」を許可されている人は、そのまま参加できます。"
                )
            elif hidden:
                body = "ロックを解除しました。非表示のままなので、まだ一覧に出ず、参加もできません（「表示に戻す」で公開されます）。"
            else:
                body = "誰でも参加できるようになりました（元の権限の設定に戻しました）。"
        else:
            title = "🙈 非表示にしました" if hidden else "👁 一覧に表示しました"
            body = (
                "チャンネル一覧から隠れます（部屋主だけが見られます）。" if hidden else "チャンネル一覧に表示されます。"
            )
        await self.respond(interaction, success_embed(title, body))
        await self.record(
            guild,
            "tempvoice_update",
            actor=interaction.user,
            detail={"channel_id": room.channel_id, flag: not current},
        )

    async def open_limit_modal(self, interaction: discord.Interaction, room: tempvoice_service.TempRoom) -> None:
        if interaction.guild is not None:
            self._modal_rooms[(interaction.guild.id, interaction.user.id)] = room.channel_id
        await interaction.response.send_modal(TempVoiceLimitModal(current=room.user_limit))

    async def open_rename_modal(self, interaction: discord.Interaction, room: tempvoice_service.TempRoom) -> None:
        if interaction.guild is not None:
            self._modal_rooms[(interaction.guild.id, interaction.user.id)] = room.channel_id
        await interaction.response.send_modal(TempVoiceRenameModal(current=room.name))

    async def handle_limit_submit(self, interaction: discord.Interaction, value: str) -> None:
        """人数制限の Modal 提出（`on_interaction` から受け取る）。"""
        guild = interaction.guild
        if guild is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        await self.defer(interaction)
        found = await self.room_for_modal(interaction)
        if found is None:
            await self.respond(
                interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
            )
            return
        # ボタン操作と同じ部屋ロックの中で、部屋と操作者を確かめ直す（提出を待つ間に
        # 譲渡が終わっていたら、もう部屋主ではないので拒否する）。
        async with self._room_lock(found.channel_id):
            room = await tempvoice_service.get_room(self.bot.db, found.channel_id)
            if room is None:
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            channel = guild.get_channel(room.channel_id)
            if not await self.verify_operator(interaction, guild, room):
                return
            try:
                limit = tempvoice_service.validate_user_limit(value)
            except ValueError as error:
                await self.respond(interaction, error_embed("変更できません", str(error)))
                return
            if not isinstance(channel, discord.VoiceChannel):
                await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
                return
            try:
                await channel.edit(user_limit=limit, reason=f"人数制限の変更（{interaction.user}）")
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("人数制限を変更できませんでした guild=%s channel=%s", guild.id, room.channel_id)
                await self.respond(
                    interaction,
                    error_embed("変更できません", "Discord 側で変更に失敗しました。時間をおいてお試しください。"),
                )
                return
            updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, user_limit=limit)
            if updated is None:
                # 編集の直後に一括削除が走った（行がもう無い）。成功を返さず、記録もしない。
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            await self.refresh_panel(guild, updated, channel=channel)
            await self.respond(
                interaction,
                success_embed("人数制限を変更しました", "無制限" if not limit else f"{limit} 人まで参加できます。"),
            )
            await self.record(
                guild,
                "tempvoice_update",
                actor=interaction.user,
                detail={"channel_id": room.channel_id, "user_limit": limit},
            )

    async def handle_rename_submit(self, interaction: discord.Interaction, value: str) -> None:
        """部屋名の Modal 提出（`on_interaction` から受け取る）。"""
        guild = interaction.guild
        if guild is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        await self.defer(interaction)
        found = await self.room_for_modal(interaction)
        if found is None:
            await self.respond(
                interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
            )
            return
        async with self._room_lock(found.channel_id):
            room = await tempvoice_service.get_room(self.bot.db, found.channel_id)
            if room is None:
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            channel = guild.get_channel(room.channel_id)
            if not await self.verify_operator(interaction, guild, room):
                return
            name = tempvoice_service.sanitize_room_name(value)
            if not isinstance(channel, discord.VoiceChannel):
                await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
                return
            try:
                await channel.edit(name=name, reason=f"部屋名の変更（{interaction.user}）")
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("部屋名を変更できませんでした guild=%s channel=%s", guild.id, room.channel_id)
                await self.respond(
                    interaction,
                    error_embed("変更できません", "Discord 側で変更に失敗しました。時間をおいてお試しください。"),
                )
                return
            updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, name=name)
            if updated is None:
                # 編集の直後に一括削除が走った（行がもう無い）。成功を返さず、記録もしない。
                await self.respond(
                    interaction, warning_embed("この部屋は終了しました", "パネルの部屋はすでに削除されています。")
                )
                return
            await self.refresh_panel(guild, updated, channel=channel)
            await self.respond(interaction, success_embed("部屋名を変更しました", f"新しい名前: **{name}**"))
            await self.record(
                guild, "tempvoice_update", actor=interaction.user, detail={"channel_id": room.channel_id, "name": name}
            )

    async def handle_transfer(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
    ) -> None:
        """セレクトで選んだ人へ部屋主を譲る。"""
        target_id = self.selected_user_id(interaction)
        members = self.human_members(channel)
        ids = {member.id for member in members}
        if target_id is None or target_id not in ids:
            await self.respond(interaction, error_embed("譲れません", "譲れるのは、いまこの部屋にいる人だけです。"))
            return
        if target_id == room.owner_id:
            await self.respond(interaction, info_embed("そのままです", "選んだ人はすでに部屋主です。"))
            return
        try:
            claimed = await tempvoice_service.claim_owner(
                self.bot.db, room.channel_id, target_id, expected_owner_id=room.owner_id
            )
        except ValueError as error:
            await self.respond(interaction, error_embed("譲れません", str(error)))
            return
        if not claimed:
            await self.respond(interaction, warning_embed("譲れませんでした", "ほかの人が先に部屋主を変えました。"))
            return
        updated = await tempvoice_service.get_room(self.bot.db, room.channel_id)
        if updated is None:
            await self.respond(interaction, warning_embed("部屋が見つかりません", "部屋はすでに削除されています。"))
            return
        synced = await self.sync_owner_overwrites(guild, updated, previous_owner_id=room.owner_id, channel=channel)
        if synced is None:
            await self.respond(
                interaction,
                warning_embed(
                    "部屋主は変わりましたが、権限を付け替えられませんでした",
                    "Bot に「ロールの管理」の権限があるか確認してください（部屋主は変わりました）。",
                ),
            )
            return
        updated = synced
        await self.edit_panel(interaction, guild, updated, channel)
        await self.respond(
            interaction,
            success_embed("部屋主を譲りました", f"新しい部屋主: {owner_label(guild, target_id)}"),
        )
        await self.record(
            guild,
            "tempvoice_transfer",
            actor=interaction.user,
            detail={"channel_id": room.channel_id, "from": room.owner_id, "to": target_id, "reason": "transfer"},
        )

    async def handle_kick(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: discord.VoiceChannel,
    ) -> None:
        """セレクトで選んだ人を部屋から出す（ボイスチャンネルから切断する）。"""
        target_id = self.selected_user_id(interaction)
        target = guild.get_member(target_id) if target_id is not None else None
        if target is None:
            await self.respond(interaction, error_embed("出せません", "選んだ人が見つかりません。"))
            return
        if target.id == room.owner_id:
            await self.respond(interaction, error_embed("出せません", "部屋主は部屋から出せません。"))
            return
        if target.bot:
            await self.respond(interaction, error_embed("出せません", "Bot は部屋から出せません。"))
            return
        if getattr(target.voice, "channel", None) != channel:
            await self.respond(interaction, error_embed("出せません", "選んだ人はこの部屋にいません。"))
            return
        try:
            await target.move_to(None, reason=f"自動ボイスチャンネル: 部屋主による退出（{interaction.user}）")
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("部屋から出せませんでした guild=%s user=%s", guild.id, target.id)
            await self.respond(
                interaction,
                error_embed("出せません", "Bot に「メンバーを移動」の権限がないか、Discord 側で失敗しました。"),
            )
            return
        await self.respond(
            interaction, success_embed("部屋から出しました", f"{target.display_name} を退出させました。")
        )
        await self.record(
            guild,
            "tempvoice_kick",
            actor=interaction.user,
            detail={"channel_id": room.channel_id, "target_id": target.id},
        )

    async def handle_delete_confirmation(self, interaction: discord.Interaction, *, confirm: bool) -> None:
        """`/tempvoice delete` の確認ボタン（実行者・設定の世代・1 回だけを検証する）。"""
        guild = interaction.guild
        message = interaction.message
        if guild is None or message is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        actor = interaction.user
        if actor.bot or not (isinstance(actor, discord.Member) and actor.guild_permissions.manage_channels):
            await self.respond(
                interaction, error_embed("削除できません", "この操作には「チャンネルを管理」の権限が必要です。")
            )
            return
        await self.defer(interaction)
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        state = await view_state.get(self.bot.db, message.id)
        valid = (
            state is not None
            and state.kind == "tempvoice:delete"
            and int(state.payload.get("actor_id") or 0) == actor.id
            and str(state.payload.get("version") or "") == settings.version
        )
        if not valid:
            await self.respond(
                interaction,
                warning_embed(
                    "この確認は使えません",
                    "確認を作った本人・そのときの設定のときだけ削除できます。"
                    "もう一度 `/tempvoice delete` を実行してください。",
                ),
            )
            return
        if not confirm:
            # キャンセルも同じ取得規則（二重押下で片方が削除へ進まない）。
            if await view_state.claim(self.bot.db, message.id, "tempvoice:delete", status="canceled") is None:
                await self.respond(
                    interaction,
                    warning_embed("この確認は使えません", "この確認はすでに処理が進んでいます。"),
                )
                return
            await view_state.delete(self.bot.db, message.id)
            await self.respond(interaction, info_embed("削除をやめました", "設定はそのまま残っています。"))
            await self.disable_confirmation(interaction)
            return
        # 同じ確認を続けて押されても、取得できた 1 回だけが削除を進める（状態を原子的に遷移させる）。
        claimed = await view_state.claim(self.bot.db, message.id, "tempvoice:delete")
        if claimed is None:
            await self.respond(
                interaction,
                warning_embed("この確認は使えません", "この確認はすでに実行中か、実行済みです。"),
            )
            return
        # 新しい部屋が作られないよう停止してから、作成と同じギルド単位のロックで片付ける。
        # 停止も、確認したときの世代のままのときだけ行う（確かめたあとに保存された設定を止めない）。
        stopped = await tempvoice_service.set_enabled(
            self.bot.db, guild.id, False, updated_by=actor.id, expected_version=settings.version
        )
        if stopped is None:
            latest = await tempvoice_service.get_settings(self.bot.db, guild.id)
            if latest.version != settings.version:
                # 確認のあとに別の人が設定を保存した。新しい設定は止めず、部屋も片付けない。
                await view_state.delete(self.bot.db, message.id)
                await self.respond(
                    interaction,
                    warning_embed(
                        "設定が変わったため削除しませんでした",
                        "確認したあとに別の人が設定を保存しました。画面を開き直して、"
                        "もう一度 `/tempvoice delete` を実行してください。",
                    ),
                )
                await self.disable_confirmation(interaction)
                return
        # 設定が無い（前回の削除で設定だけ消えた・ハブ未設定）再試行では `stopped` が None になる。
        stopped_version = stopped.version if stopped is not None else None
        failed: list[str] = []
        async with self._guild_lock(guild.id):
            rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
            for room in rooms:
                state, channel = await self.lookup_voice_channel(guild, room.channel_id)
                if state is ChannelLookup.UNKNOWN:
                    # 実在するか確かめられない。行を残して、次の掃除・削除で確かめる。
                    failed.append(room.name or str(room.channel_id))
                    continue
                if state is ChannelLookup.FOUND and not await self.delete_channel(
                    channel, reason=f"自動ボイスチャンネルの削除（{actor}）"
                ):
                    failed.append(room.name or str(room.channel_id))
                    continue
                await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                self.forget_all_arrivals(room.channel_id)
                await self.delete_panel(guild, room)
            # 削除を始めたあとに別の人が保存した設定は消さない（部屋だけ片付けて設定は残す）。
            live = await tempvoice_service.get_settings(self.bot.db, guild.id)
            if stopped_version is None:
                # 開始時に有効な設定が無かった（削除済み・ハブ未設定）。片付けの間に保存された設定は
                # 消さない。設定の削除も行わない（比較の基準が無いため、消さない側に倒す）。
                settings_changed = await tempvoice_service.has_settings(self.bot.db, guild.id)
            else:
                settings_changed = live.version != stopped_version
                if not settings_changed:
                    # 世代を確かめてから削除するあいだに保存されても消さない（世代を条件に消す）。
                    deleted = await tempvoice_service.delete_settings(
                        self.bot.db, guild.id, expected_version=stopped_version
                    )
                    settings_changed = not deleted
            if settings_changed:
                logger.warning("削除中に設定が更新されたため、設定は残します guild=%s", guild.id)
        cleaned = len(rooms) - len(failed)
        embed = success_embed(
            "自動ボイスチャンネルを削除しました",
            f"設定を削除し、部屋 {cleaned} 室を片付けました。"
            f"{self.hub_label(guild, settings)} は残っているので、必要なら Discord から削除してください。",
        )
        if settings_changed:
            # 設定を残したことと、削除できなかった部屋の両方を伝える（片方を隠さない）。
            description = (
                "削除の途中で設定が保存されたため、新しい設定は消さずに残しました。"
                "必要なら、もう一度 `/tempvoice delete` を実行してください。"
            )
            if failed:
                description += (
                    f"\n\n削除できなかった部屋: {'、'.join(failed[:10])}。権限を確認して Discord から削除してください。"
                )
            # 片付けられなかった部屋があるときに「片付けた」と言わない（部屋が無いだけなら別の見出し）。
            title = "部屋は片付けましたが、設定は残しました"
            if failed and not cleaned:
                title = "設定は残しましたが、部屋を片付けられませんでした"
            elif not rooms:
                title = "設定は残しました"
            embed = warning_embed(title, description)
        elif failed:
            embed = warning_embed(
                "設定は削除しましたが、一部の部屋を削除できませんでした",
                f"削除できなかった部屋: {'、'.join(failed[:10])}。権限を確認して Discord から削除してください。",
            )
        await view_state.delete(self.bot.db, message.id)
        await self.respond(interaction, embed)
        await self.disable_confirmation(interaction)
        await self.record(guild, "tempvoice_delete", actor=actor, detail={"rooms": len(rooms), "failed": len(failed)})

    async def disable_confirmation(self, interaction: discord.Interaction) -> None:
        """使い終わった確認メッセージのボタンを外す（押し直しても何も起きないように）。"""
        message = interaction.message
        if message is None:
            return
        try:
            await message.edit(view=None)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.info("確認メッセージのボタンを外せませんでした")

    # ------------------------------------------------------------------ 権限の上書き
    # ロック・非表示で Bot が管理する権限（これ以外の項目は触らない）。
    EVERYONE_FIELDS: tuple[str, ...] = ("view_channel", "connect")
    OWNER_FIELDS: tuple[str, ...] = ("view_channel", "connect", "speak")

    def _managed_values(
        self, overwrite: discord.PermissionOverwrite | None, fields: tuple[str, ...]
    ) -> dict[str, bool | None]:
        """上書きから、Bot が管理する項目の値だけを取り出す（未設定は `None`）。"""
        if overwrite is None:
            return dict.fromkeys(fields)
        return {name: getattr(overwrite, name) for name in fields}

    @staticmethod
    def _with_values(
        overwrite: discord.PermissionOverwrite | None, values: dict[str, bool | None]
    ) -> discord.PermissionOverwrite:
        """いまの上書きを複製し、指定した項目だけ差し替える（他の権限は保つ）。"""
        merged = (
            discord.PermissionOverwrite(**dict(overwrite)) if overwrite is not None else discord.PermissionOverwrite()
        )
        for name, value in values.items():
            setattr(merged, name, value)
        return merged

    @staticmethod
    def _overwrite_is_empty(overwrite: discord.PermissionOverwrite) -> bool:
        """許可も拒否も無い上書きか（空なら削除してカテゴリの設定に戻す）。"""
        allow, deny = overwrite.pair()
        return allow.value == 0 and deny.value == 0

    def capture_overwrites(
        self, guild: discord.Guild, channel: discord.VoiceChannel, owner_id: int | None
    ) -> dict[str, Any]:
        """ロック・非表示にする前の `@everyone` と部屋主の値を控える（解除で元に戻すため）。"""
        owner = guild.get_member(int(owner_id)) if owner_id is not None else None
        return {
            "everyone": self._managed_values(channel.overwrites_for(guild.default_role), self.EVERYONE_FIELDS),
            "owner": self._managed_values(
                channel.overwrites_for(owner) if owner is not None else None, self.OWNER_FIELDS
            ),
            "owner_id": owner_id,
        }

    def planned_overwrites(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        *,
        owner_id: int | None,
        locked: bool,
        hidden: bool,
        saved: dict[str, Any],
    ) -> list[tuple[Any, discord.PermissionOverwrite | None, str]]:
        """`(対象, 設定する上書き or None, 理由)` の一覧を作る（他サービスに依存しない純粋な組み立て）。

        - ロック = `@everyone` の「接続」を拒否、非表示 = 「チャンネルを見る」も拒否。
        - 解除したら、控えておいた元の値へ戻す（`None` は「未設定」＝カテゴリに従う）。
        - 部屋主には、ロック中・非表示中でも入れるよう個別の許可を付ける（危険な権限は付けない）。
        """
        restricted = locked or hidden
        base_everyone = saved.get("everyone") if isinstance(saved.get("everyone"), dict) else {}
        base_owner = saved.get("owner") if isinstance(saved.get("owner"), dict) else {}
        plan: list[tuple[Any, discord.PermissionOverwrite | None, str]] = []

        everyone_values = {
            "view_channel": (False if hidden else base_everyone.get("view_channel"))
            if restricted
            else base_everyone.get("view_channel"),
            "connect": (False if (locked or hidden) else base_everyone.get("connect"))
            if restricted
            else base_everyone.get("connect"),
        }
        everyone = self._with_values(channel.overwrites_for(guild.default_role), everyone_values)
        plan.append(
            (
                guild.default_role,
                None if self._overwrite_is_empty(everyone) else everyone,
                "部屋のロック・非表示" if restricted else "部屋の公開設定を戻す",
            )
        )

        owner = None
        if owner_id is not None:
            owner = guild.get_member(int(owner_id))
        if owner is None:
            return plan
        owner_values = (
            {"view_channel": True, "connect": True, "speak": True}
            if restricted
            else {name: base_owner.get(name) for name in self.OWNER_FIELDS}
        )
        merged_owner = self._with_values(channel.overwrites_for(owner), owner_values)
        plan.append(
            (
                owner,
                None if self._overwrite_is_empty(merged_owner) else merged_owner,
                "部屋主だけは入れるようにする" if restricted else "部屋主の個別許可を外す",
            )
        )
        return plan

    async def apply_overwrites(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        *,
        owner_id: int | None,
        locked: bool,
        hidden: bool,
        saved: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """ロック・非表示の権限を付け直し、次に保存する「元の値」を返す。

        `@everyone` と部屋主の、Bot が管理する項目だけを変える（メッセージの送信など
        ほかの権限はそのまま）。メンバー個別の上書きには `discord.Member` が必要なので、
        いまのメンバーを引き直して使う。
        """
        restricted = locked or hidden
        originals = dict(saved or {})
        if restricted and not originals:
            originals = self.capture_overwrites(guild, channel, owner_id)
        plan = self.planned_overwrites(guild, channel, owner_id=owner_id, locked=locked, hidden=hidden, saved=originals)
        applied: list[tuple[Any, discord.PermissionOverwrite | None]] = []
        try:
            for target, overwrite, reason in plan:
                previous = channel.overwrites_for(target)
                await channel.set_permissions(target, overwrite=overwrite, reason=reason)
                applied.append((target, None if self._overwrite_is_empty(previous) else previous))
        except (discord.Forbidden, discord.HTTPException):
            # 途中で失敗したら、変えた分を元に戻す（拒否だけ残ってパネルと食い違うのを防ぐ）。
            for target, previous in reversed(applied):
                try:
                    await channel.set_permissions(target, overwrite=previous, reason="権限の変更を元に戻す")
                except (discord.Forbidden, discord.HTTPException):
                    logger.warning("権限の変更を戻せませんでした channel=%s", getattr(channel, "id", None))
            raise
        return originals if restricted else {}

    async def retry_pending_restore(
        self, guild: discord.Guild, room: tempvoice_service.TempRoom, channel: Any
    ) -> dict[str, Any] | None:
        """前の部屋主の許可を戻せなかった分を、権限を触るついでに再試行する。

        戻せた項目だけ控えから外す（戻せたのに残すと、解除で古い値に戻してしまう）。
        戻せなかった（403・一時障害）項目は残し、次回また試す。更新後の控えを返す。
        """
        saved = dict(room.saved_overwrites or {})
        pending = saved.get("pending_restore")
        if not pending or not isinstance(pending, list) or not isinstance(channel, discord.VoiceChannel):
            return room.saved_overwrites
        remaining: list[dict[str, Any]] = []
        for item in pending:
            if not isinstance(item, dict) or item.get("user_id") is None:
                continue
            values = item.get("values") if isinstance(item.get("values"), dict) else {}
            member = await self.member_or_none(guild, int(item["user_id"]))
            if member is None:
                continue  # もうサーバーにいない（上書きは意味を持たない）
            restore = self._with_values(
                channel.overwrites_for(member), {name: values.get(name) for name in self.OWNER_FIELDS}
            )
            try:
                await channel.set_permissions(
                    member,
                    overwrite=None if self._overwrite_is_empty(restore) else restore,
                    reason="前の部屋主の許可を戻す（再試行）",
                )
            except (discord.Forbidden, discord.HTTPException):
                remaining.append(item)
                continue
            logger.info("前の部屋主の許可を戻しました channel=%s user=%s", room.channel_id, item.get("user_id"))
        if remaining:
            saved["pending_restore"] = remaining
        else:
            saved.pop("pending_restore", None)
        await tempvoice_service.update_room(self.bot.db, room.channel_id, saved_overwrites=saved)
        return saved

    async def sync_owner_overwrites(
        self,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        *,
        previous_owner_id: int | None,
        channel: Any,
    ) -> tempvoice_service.TempRoom | None:
        """部屋主が変わったとき、前の部屋主を元に戻し、新しい部屋主を許可する。

        権限の付け替えに失敗したときは `None` を返す（呼び出し側が警告を出す）。


        ロック・非表示中は「元の値」の控え（`saved_overwrites`）も部屋主に合わせて
        入れ替え、解除したときに新しい部屋主の元の状態へ戻るようにする。
        """
        if not isinstance(channel, discord.VoiceChannel):
            return room
        if not room.locked and not room.hidden:
            return room
        saved = dict(room.saved_overwrites or {})
        restore_failed = False
        pending_items = [item for item in saved.get("pending_restore") or [] if isinstance(item, dict)]
        pending_by_user: dict[int, dict[str, Any]] = {}
        for item in pending_items:
            if item.get("user_id") is not None:
                pending_by_user[int(item["user_id"])] = item

        def original_values_for(member_id: int) -> tuple[dict[str, Any], bool]:
            """その人の「制限される前の値」と、控えが見つかったか。

            過去に部屋主だった人の控え（`pending_restore`）を優先する。ロック中に付けた
            一時許可（`view_channel` 等）を「元の値」と取り違えて、解除時に付け直さないため。
            """
            item = pending_by_user.get(int(member_id))
            if item is not None:
                values = item.get("values") if isinstance(item.get("values"), dict) else {}
                return values, True
            if saved.get("owner_id") is not None and int(saved["owner_id"]) == int(member_id):
                base = saved.get("owner")
                return (base if isinstance(base, dict) else {}), True
            return {}, False

        previous_base: dict[str, Any] = {}
        if previous_owner_id is not None and previous_owner_id != room.owner_id:
            previous = await self.member_or_none(guild, previous_owner_id)
            if previous is not None:
                previous_base, _ = original_values_for(previous_owner_id)
                restore = self._with_values(
                    channel.overwrites_for(previous), {name: previous_base.get(name) for name in self.OWNER_FIELDS}
                )
                try:
                    await channel.set_permissions(
                        previous,
                        overwrite=None if self._overwrite_is_empty(restore) else restore,
                        reason="部屋主が変わったため許可を元に戻す",
                    )
                except (discord.Forbidden, discord.HTTPException):
                    # 前の部屋主（退出した人）にロック・非表示を無視して入れる許可が残るため、
                    # 成功扱いにせず、戻せなかったことを控えに残して次の権限操作で再試行する。
                    restore_failed = True
                    logger.warning(
                        "前の部屋主の許可を戻せませんでした channel=%s user=%s", room.channel_id, previous_owner_id
                    )
        owner = await self.member_or_none(guild, room.owner_id)
        if owner is None:
            logger.warning("新しい部屋主が見つかりません channel=%s owner=%s", room.channel_id, room.owner_id)
            return None
        # 控えは、付与の成否によらず新しい部屋主のものにしておく（DB の部屋主と控えを食い違わせない）。
        owner_base, owner_had_record = original_values_for(room.owner_id)
        if owner_had_record:
            # 過去の部屋主だった人を譲り先にしたときは、控えてある元の値を使う
            # （いま残っている一時許可を元の値として控えない）。
            saved["owner"] = {name: owner_base.get(name) for name in self.OWNER_FIELDS}
        else:
            saved["owner"] = self._managed_values(channel.overwrites_for(owner), self.OWNER_FIELDS)
        saved["owner_id"] = room.owner_id
        saved.setdefault("everyone", self._managed_values(None, self.EVERYONE_FIELDS))
        # 新しい部屋主自身の控えは `owner` に移したので、保留の一覧からは外す（二重に適用しない）。
        pending = [
            item
            for item in pending_items
            if item.get("user_id") is not None and int(item["user_id"]) != int(room.owner_id)
        ]
        if restore_failed:
            pending = [item for item in pending if int(item["user_id"]) != int(previous_owner_id)]
            pending.append(
                {
                    "user_id": int(previous_owner_id),
                    "values": {name: previous_base.get(name) for name in self.OWNER_FIELDS},
                }
            )
        if pending:
            saved["pending_restore"] = pending
        else:
            saved.pop("pending_restore", None)
        updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, saved_overwrites=saved)
        granted = self._with_values(
            channel.overwrites_for(owner), {"view_channel": True, "connect": True, "speak": True}
        )
        try:
            await channel.set_permissions(owner, overwrite=granted, reason="新しい部屋主を許可する")
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("新しい部屋主の許可を付けられませんでした channel=%s", room.channel_id)
            return None
        updated = await tempvoice_service.update_room(self.bot.db, room.channel_id, saved_overwrites=saved)
        if restore_failed:
            return None
        return updated or room

    # ------------------------------------------------------------------ 起動時の掃除
    async def sync_orphans(self, guilds: list[discord.Guild] | None = None) -> dict[str, int]:
        """起動時に DB の部屋を点検し、孤児を掃除する（戻り値は件数）。"""
        targets = guilds if guilds is not None else list(self.bot.guilds)
        removed = 0
        kept = 0
        for guild in targets:
            try:
                settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
                rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
            except Exception:  # noqa: BLE001 - 1 ギルドの失敗で残りの掃除を止めない
                # 読めなかったギルドは、次の再接続でこのギルドだけやり直す。
                logger.exception("孤児掃除の準備に失敗しました guild=%s（次の再接続で再試行します）", guild.id)
                self._cleanup_retry_guilds.add(guild.id)
                continue
            self._cleanup_retry_guilds.discard(guild.id)
            for room in rooms:
                try:
                    async with self._room_lock(room.channel_id):
                        state, live = await self.lookup_voice_channel(guild, room.channel_id)
                        if state is ChannelLookup.UNKNOWN:
                            # 取得できなかっただけで、実在するチャンネルかもしれない。記録は消さない。
                            logger.warning(
                                "孤児かどうか確認できないため記録を残します guild=%s channel=%s",
                                guild.id,
                                room.channel_id,
                            )
                            kept += 1
                            continue
                        if state is ChannelLookup.MISSING:
                            await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                            self.forget_all_arrivals(room.channel_id)
                            await self.delete_panel(guild, room)
                            removed += 1
                            continue
                        members = self.human_members(live)
                        if members:
                            if room.owner_id not in {member.id for member in members}:
                                updated = await self.reassign_owner_if_needed(guild, room, members)
                                if updated is not None:
                                    # 起動時に譲ったときも、パネルを新しい部屋主で更新する。
                                    await self.refresh_panel(guild, updated, channel=live)
                            kept += 1
                            continue
                        # 設定が無い（削除済み）なら、記録だけ残った 0 人の部屋は junk として消す。
                        if settings.configured and not settings.cleanup_on_startup:
                            kept += 1
                            continue
                        if self.created_after_startup(room):
                            # 起動後に作られた部屋は、退出時に残す設定（`delete_when_empty=False`）を尊重する。
                            kept += 1
                            continue
                        if await self.delete_empty_room(guild, room, reason="自動ボイスチャンネル: 起動時の孤児掃除"):
                            removed += 1
                        else:
                            kept += 1
                except Exception:  # noqa: BLE001 - 1 室の失敗で残りの掃除を止めない
                    logger.exception("孤児掃除に失敗しました guild=%s channel=%s", guild.id, room.channel_id)
                    kept += 1
        if removed:
            logger.info("自動ボイスチャンネルの孤児を掃除しました removed=%s kept=%s", removed, kept)
        return {"removed": removed, "kept": kept}

    def created_after_startup(self, room: tempvoice_service.TempRoom) -> bool:
        """起動時の掃除を始めたあとに作られた部屋か（再試行の空室削除から外す）。"""
        if self._startup_started_at is None:
            return False
        try:
            created = datetime.fromisoformat(room.created_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)  # 古い記録はタイムゾーン無し（UTC として扱う）
            return created > self._startup_started_at
        except (TypeError, ValueError):
            return False

    # ------------------------------------------------------------------ 共通処理
    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Modal の提出を、登録の寿命に依存せず受け付ける（検証と同じ方針）。"""
        if interaction.type is not discord.InteractionType.modal_submit:
            return
        data = interaction.data if isinstance(interaction.data, dict) else {}
        custom_id = data.get("custom_id")
        if custom_id == MODAL_LIMIT:
            value = extract_modal_value(data.get("components"), MODAL_LIMIT_INPUT)
            if value is not None:
                await self.handle_limit_submit(interaction, value)
        elif custom_id == MODAL_RENAME:
            value = extract_modal_value(data.get("components"), MODAL_RENAME_INPUT)
            if value is not None:
                await self.handle_rename_submit(interaction, value)

    async def room_for_modal(self, interaction: discord.Interaction) -> tempvoice_service.TempRoom | None:
        """Modal を開いたパネルの部屋を引く（`interaction.message` が無い環境も考慮）。"""
        guild = interaction.guild
        if guild is None:
            return None
        message = getattr(interaction, "message", None)
        if message is not None:
            room = await tempvoice_service.get_room_by_panel(self.bot.db, message.id)
            if room is not None and room.guild_id == guild.id:
                return room
        # Modal 提出に message が付かない環境では、開いたときの対応から引く（1 回で消す）。
        channel_id = self._modal_rooms.pop((guild.id, interaction.user.id), None)
        if channel_id is None:
            return None
        return await tempvoice_service.get_room(self.bot.db, channel_id)

    async def verify_operator(
        self, interaction: discord.Interaction, guild: discord.Guild, room: tempvoice_service.TempRoom
    ) -> bool:
        """Modal の操作者が部屋主か「チャンネルを管理」を持つかを確かめる（応答もここで返す）。"""
        actor = interaction.user
        if actor.bot:
            await self.respond(interaction, error_embed("操作できません", "Bot のアカウントは操作できません。"))
            return False
        is_owner = actor.id == room.owner_id
        can_manage = isinstance(actor, discord.Member) and actor.guild_permissions.manage_channels
        if not (is_owner or can_manage):
            await self.respond(
                interaction,
                error_embed(
                    "操作できません", "この部屋の設定を変えられるのは部屋主と「チャンネルを管理」を持つ人だけです。"
                ),
            )
            return False
        return True

    def selected_user_id(self, interaction: discord.Interaction) -> int | None:
        """セレクトで選ばれたユーザー ID を読む。"""
        data = interaction.data if isinstance(interaction.data, dict) else {}
        values = data.get("values") or []
        if not values:
            return None
        try:
            return int(values[0])
        except (TypeError, ValueError):
            return None

    async def edit_panel(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        room: tempvoice_service.TempRoom,
        channel: Any,
        *,
        member_count: int | None = None,
    ) -> None:
        """押されたパネルのメッセージを最新の表示にする。"""
        message = getattr(interaction, "message", None)
        count = member_count if member_count is not None else len(self.human_members(channel))
        embed = panel_embed(room, guild=guild, member_count=count)
        if message is not None:
            try:
                await message.edit(embed=embed, view=TempVoicePanelView(room))
                return
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.info("パネルを直接更新できなかったため、取り直して更新します channel=%s", room.channel_id)
        await self.refresh_panel(guild, room, channel=channel)

    async def defer(self, interaction: discord.Interaction) -> None:
        """応答を保留する（3 秒ルール対策。失敗しても処理は続ける）。"""
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
        except Exception:  # noqa: BLE001 - 応答済み・期限切れでも処理を止めない
            logger.debug("interaction の応答を保留できませんでした")

    async def respond(self, interaction: discord.Interaction, embed: discord.Embed, *, force: bool = False) -> None:
        """1 回目は `response`、2 回目以降は `followup` で返す（ephemeral）。"""
        if not force:
            try:
                answered = interaction.response.is_done()
            except Exception:  # noqa: BLE001 - 判定できない偽物・古い実装は未応答として扱う
                answered = False
            if not answered:
                try:
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return
                except Exception:  # noqa: BLE001 - すでに応答済みなら followup に回す
                    logger.debug("interaction.response で返せませんでした。followup を使います。")
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def notify_member(self, member: discord.Member, title: str, body: str) -> None:
        """作れなかった理由を本人へ DM で伝える（DM が閉じていても失敗にしない）。"""
        try:
            await member.send(embed=warning_embed(title, body))
        except (discord.Forbidden, discord.HTTPException):
            logger.info("部屋を作れなかった理由を DM で送れませんでした user=%s", getattr(member, "id", None))

    async def lookup_voice_channel(self, guild: discord.Guild, channel_id: int) -> tuple[ChannelLookup, Any]:
        """いまのボイスチャンネルを取り直す（見つかったか・確かめられなかったかを区別する）。

        Discord が 404 を返した（`MISSING`）ときだけ「もう無い」と決めてよい。権限不足（403）や
        一時的な HTTP 障害（`UNKNOWN`）は、実在するかもしれないチャンネルの記録を
        消してしまわないように区別して返す（呼び出し側は記録を残す）。
        同じ ID で別の種類のチャンネル（テキスト等）が返ったときも `UNKNOWN` にする。
        チャンネルの種類が変わっただけで実在するのに、記録（部屋主・パネルの位置）を
        消してしまうと、その部屋を誰も片付けられなくなるため。
        """
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await guild.fetch_channel(int(channel_id))
            except discord.NotFound:
                return ChannelLookup.MISSING, None
            except (discord.Forbidden, discord.HTTPException):
                logger.warning(
                    "部屋の状態を確認できませんでした（記録は残します） guild=%s channel=%s",
                    getattr(guild, "id", None),
                    channel_id,
                )
                return ChannelLookup.UNKNOWN, None
        if not isinstance(channel, discord.VoiceChannel):
            # 型違いは「もう無い」と決めつけない（記録を消すと、実在する部屋を誰も片付けられない）。
            logger.warning(
                "部屋のチャンネルがボイスチャンネルではありません（記録は残します） guild=%s channel=%s type=%s",
                getattr(guild, "id", None),
                channel_id,
                getattr(channel, "type", None),
            )
            return ChannelLookup.UNKNOWN, None
        return ChannelLookup.FOUND, channel

    async def delete_channel(self, channel: Any, *, reason: str) -> bool:
        """チャンネルを消す（消せた・すでに無いなら `True`、権限不足などは `False`）。"""
        try:
            await channel.delete(reason=reason)
        except discord.NotFound:
            return True
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("部屋を削除できませんでした channel=%s", getattr(channel, "id", None))
            return False
        return True

    async def discard_channel(self, guild: discord.Guild, channel: Any, *, reason: str) -> bool:
        """作ったばかりの部屋を片付ける（消せた・すでに無いなら `True`）。

        消せなかった（403・一時的な失敗）ときに何もしないと、記録の無いチャンネルが
        残り、起動時の掃除（DB 上の部屋を点検する）でも見つけられない孤児になる。
        そのときは掃除で拾えるように仮の記録を残す（`keep_cleanup_record`）。
        """
        if await self.delete_channel(channel, reason=reason):
            # 二重作成の取り消しなどで、消す前に別のイベントが記録した行があればそれも消す。
            await tempvoice_service.remove_room(self.bot.db, int(channel.id))
            self.forget_all_arrivals(int(channel.id))
            return True
        logger.warning(
            "作ったばかりの部屋を削除できませんでした（掃除用の記録を残します） guild=%s channel=%s reason=%s",
            guild.id,
            getattr(channel, "id", None),
            reason,
        )
        await self.keep_cleanup_record(guild, channel)
        return False

    async def keep_cleanup_record(self, guild: discord.Guild, channel: Any) -> None:
        """消せなかった部屋を、起動時の掃除で拾えるように記録しておく（best effort）。

        部屋主はそのチャンネル自身の ID にする（実在のメンバーを部屋主にせず、
        同じギルドで複数の孤児が一意索引 (`guild_id, owner_id`) で衝突しないようにする）。
        """
        channel_id = int(getattr(channel, "id", 0) or 0)
        if not channel_id or await tempvoice_service.get_room(self.bot.db, channel_id) is not None:
            return
        try:
            await tempvoice_service.add_room(
                self.bot.db,
                guild.id,
                channel_id,
                channel_id,
                name=str(getattr(channel, "name", "") or ""),
                user_limit=int(getattr(channel, "user_limit", 0) or 0),
            )
        except Exception:  # noqa: BLE001 - 記録できなくても、作った部屋の結果は変えない（ログには残す）
            logger.exception("消せなかった部屋を掃除用に記録できませんでした guild=%s channel=%s", guild.id, channel_id)
            return
        logger.warning("消せなかった部屋を掃除用に記録しました guild=%s channel=%s", guild.id, channel_id)

    async def record(
        self,
        guild: discord.Guild | None,
        event_type: str,
        *,
        actor: discord.abc.User | None,
        detail: dict[str, Any],
    ) -> None:
        """詳細監査ログに 1 件残す（設定が OFF・失敗しても処理の結果は変えない）。"""
        if guild is None:
            return
        try:
            config = await audit_service.get_config(self.bot.db, guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type=event_type,
                    actor_id=getattr(actor, "id", None),
                    actor_name=str(actor) if actor is not None else None,
                    target_id=detail.get("channel_id"),  # type: ignore[arg-type]
                    detail=detail,
                ),
            )
        except Exception:
            logger.exception("自動ボイスチャンネルの監査記録に失敗しました guild=%s event=%s", guild.id, event_type)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(TempVoice(bot))
