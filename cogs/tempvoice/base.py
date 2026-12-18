"""TempVoice が共有する状態・ロック・共通ヘルパーの土台（各 mixin の基底クラス）。

機能ごとの処理は各 mixin（`commands.py` / `rooms.py` / `panel.py` / `actions.py` /
`overwrites.py` / `cleanup.py`）に分け、ここには Cog の状態（ロック・入室の記録・
Modal と部屋の対応）と、どこから呼ばれる共通処理（権限とハブ VC の確認・状態表示・
メンバーとチャンネルの取得・削除・interaction への応答・監査記録）を置く。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import discord
from discord.ext import commands

from cogs.ui import _clip, error_embed, field, info_embed, warning_embed
from services import logging as audit_service
from services import tempvoice as tempvoice_service

from .constants import BOT_PERMISSIONS, ChannelLookup
from .embeds import owner_label, panel_embed
from .views import TempVoicePanelView

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


class TempVoiceBase(commands.Cog):
    """Cog の状態と、各 mixin から共通で使うヘルパー。"""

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

    def _user_lock(self, guild_id: int, user_id: int) -> AbstractAsyncContextManager[None]:
        return self._lock(self._user_locks, self._user_lock_users, (int(guild_id), int(user_id)))

    def _room_lock(self, channel_id: int) -> AbstractAsyncContextManager[None]:
        return self._lock(self._room_locks, self._room_lock_users, int(channel_id))

    def _guild_lock(self, guild_id: int) -> AbstractAsyncContextManager[None]:
        return self._lock(self._guild_locks, self._guild_lock_users, int(guild_id))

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
        data = cast(dict[str, Any], interaction.data) if isinstance(interaction.data, dict) else {}
        values: list[Any] = data.get("values") or []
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
        channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(int(channel_id))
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
                    target_id=detail.get("channel_id"),
                    detail=detail,
                ),
            )
        except Exception:
            logger.exception("自動ボイスチャンネルの監査記録に失敗しました guild=%s event=%s", guild.id, event_type)

    if TYPE_CHECKING:
        # 各 mixin が実装するメソッド（型チェック用の宣言。実行時には定義されない）。
        async def post_panel(
            self,
            guild: discord.Guild,
            room: tempvoice_service.TempRoom,
            settings: tempvoice_service.TempVoiceSettings,
        ) -> tempvoice_service.TempRoom | None: ...

        async def refresh_panel(
            self,
            guild: discord.Guild | None,
            room: tempvoice_service.TempRoom,
            *,
            channel: Any = None,
        ) -> None: ...

        async def delete_panel(self, guild: discord.Guild, room: tempvoice_service.TempRoom) -> None: ...

        async def remove_unsaved_hub(self, guild: discord.Guild, hub: discord.VoiceChannel | None) -> None: ...

        async def reassign_owner_if_needed(
            self, guild: discord.Guild, room: tempvoice_service.TempRoom, members: list[discord.Member]
        ) -> tempvoice_service.TempRoom | None: ...

        async def delete_empty_room(
            self,
            guild: discord.Guild,
            room: tempvoice_service.TempRoom,
            *,
            reason: str,
            actor: discord.abc.User | None = None,
        ) -> bool: ...

        async def sync_owner_overwrites(
            self,
            guild: discord.Guild,
            room: tempvoice_service.TempRoom,
            *,
            previous_owner_id: int | None,
            channel: Any,
        ) -> tempvoice_service.TempRoom | None: ...

        async def retry_pending_restore(
            self, guild: discord.Guild, room: tempvoice_service.TempRoom, channel: Any
        ) -> dict[str, Any] | None: ...

        async def apply_overwrites(
            self,
            guild: discord.Guild,
            channel: discord.VoiceChannel,
            *,
            owner_id: int | None,
            locked: bool,
            hidden: bool,
            saved: dict[str, Any] | None = None,
        ) -> dict[str, Any]: ...
