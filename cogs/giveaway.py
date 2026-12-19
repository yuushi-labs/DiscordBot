"""抽選（`/giveaway`）— 参加ボタン付きのプレゼント企画を投稿し、期限で自動抽選する。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, TypeGuard

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    autocomplete_allowed,
    embed_usable_problem,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_message_id,
    personal_reply,
    success_embed,
    warning_embed,
)
from services import duration, view_state
from services import giveaway as giveaway_service
from services import logging as audit_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 同じ抽選メッセージの表示更新（参加受付中の再描画と終了表示）を直列化する。
_DISPLAY_LOCKS: dict[int, asyncio.Lock] = {}


def _can_fetch_message(channel: object) -> TypeGuard[discord.abc.Messageable]:
    """メッセージを取得できるチャンネルか（テストの差し替えでも動くよう `hasattr` で見る）。"""
    return hasattr(channel, "fetch_message")


def _display_lock(message_id: int) -> asyncio.Lock:
    lock = _DISPLAY_LOCKS.get(message_id)
    if lock is None:
        lock = asyncio.Lock()
        _DISPLAY_LOCKS[message_id] = lock
    return lock


def _timestamp(iso: str) -> str:
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    return f"<t:{int(moment.timestamp())}:R>"


def giveaway_embed(
    giveaway: giveaway_service.Giveaway,
    *,
    entries: int,
    winners: list[int] | None = None,
    guild: discord.Guild | None = None,
) -> discord.Embed:
    state = "🔒 終了" if giveaway.ended else "🟢 参加受付中"
    embed = info_embed(f"🎁 {giveaway.prize}", f"{state} ・ 主催: <@{giveaway.host_id}>")
    field(embed, "当選人数", f"{giveaway.winners} 人", inline=True)
    field(embed, "参加者", f"{entries} 人", inline=True)
    chance = giveaway_service.probability(entries, giveaway.winners)
    field(embed, "当選確率", f"約 {chance:.1f}%" if entries else "—（まだ参加者なし）", inline=True)
    field(
        embed,
        "締切",
        _timestamp(giveaway.ends_at) + ("（終了）" if giveaway.ended else ""),
        inline=True,
    )
    if giveaway.required_role_id is not None:
        role = guild.get_role(giveaway.required_role_id) if guild is not None else None
        field(embed, "参加条件", role.mention if role else f"ロール `{giveaway.required_role_id}`", inline=True)
    if winners:
        embed.add_field(name="🎉 当選者", value="\n".join(f"<@{user_id}>" for user_id in winners), inline=False)
    elif giveaway.ended:
        embed.add_field(name="当選者", value="参加者がいませんでした。", inline=False)
    else:
        embed.add_field(name="参加方法", value="下の **参加する** ボタンを押してください。", inline=False)
    return embed


async def refresh_giveaway_message(
    client: discord.Client,
    giveaway: giveaway_service.Giveaway,
    *,
    entries: int,
) -> bool:
    """元の抽選メッセージの Embed（参加者数・当選確率）を最新にする。

    終了処理と同時に走っても終了表示を上書きしないよう、同じメッセージの表示更新を
    直列化し、ロックの中で最新の状態を読み直してから描画する。
    """
    db = getattr(client, "db", None)
    async with _display_lock(giveaway.message_id):
        if db is not None:
            latest = await giveaway_service.get(db, giveaway.message_id)
            if latest is not None:
                giveaway = latest
        channel = client.get_channel(giveaway.channel_id)
        if channel is None:
            try:
                channel = await client.fetch_channel(giveaway.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.warning("抽選チャンネルを取得できませんでした: %s", giveaway.channel_id)
                return False
        if channel is None or not _can_fetch_message(channel):
            return False
        try:
            message = await channel.fetch_message(giveaway.message_id)
            await message.edit(
                embed=giveaway_embed(
                    giveaway,
                    entries=entries,
                    winners=giveaway.winner_ids or None,
                    guild=message.guild,
                ),
                view=None if giveaway.ended else GiveawayView(),
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("抽選メッセージを更新できませんでした: %s", giveaway.message_id)
            return False
    return True


class GiveawayView(discord.ui.View):
    """抽選の参加ボタン（永続 View）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        join: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="参加する",
            style=discord.ButtonStyle.success,
            emoji="🎉",
            custom_id="giveaway:join",
        )
        join.callback = self.join_giveaway  # type: ignore[method-assign]
        self.add_item(join)

    async def join_giveaway(self, interaction: discord.Interaction) -> None:
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("参加できません"), ephemeral=True)
            return
        giveaway = await giveaway_service.get(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined]
        if giveaway is not None and giveaway.required_role_id is not None:
            if not isinstance(interaction.user, discord.Member):
                await interaction.response.send_message(
                    embed=error_embed("参加できません", "この抽選はサーバー内でのみ参加できます。"), ephemeral=True
                )
                return
            if not giveaway_service.has_required_role([role.id for role in interaction.user.roles], giveaway):
                role = interaction.guild.get_role(giveaway.required_role_id) if interaction.guild else None
                await interaction.response.send_message(
                    embed=error_embed(
                        "参加条件を満たしていません",
                        f"この抽選には {role.mention if role else '指定のロール'} が必要です。",
                    ),
                    ephemeral=True,
                )
                return
        result = await giveaway_service.join(interaction.client.db, interaction.message.id, interaction.user.id)  # type: ignore[attr-defined]
        if result == "missing":
            await interaction.response.send_message(
                embed=error_embed("抽選が見つかりません", "この抽選は登録されていません。"), ephemeral=True
            )
            return
        if result == "ended":
            await interaction.response.send_message(
                embed=warning_embed("終了しました", "この抽選はすでに締め切られています。"), ephemeral=True
            )
            return
        count = await giveaway_service.entry_count(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined]
        if result == "joined":
            message = (
                "参加しました！当選をお待ちください。\n間違えて参加した場合は下の **参加を取り消す** を押してください。"
            )
        else:
            message = "すでに参加しています。\n参加を取り消す場合は下の **参加を取り消す** を押してください。"
        chance = giveaway_service.probability(count, giveaway.winners) if giveaway else 0.0
        await interaction.response.send_message(
            embed=success_embed(
                "抽選に参加しました",
                f"{message}\n現在の参加者: **{count}** 人（当選確率: 約 {chance:.1f}%）",
            ),
            view=GiveawayLeaveView(),
            ephemeral=True,
        )
        # 参加を取り消すボタンが対象の抽選を引けるよう、エフェメラルメッセージ ID に紐づけて保存する。
        try:
            ephemeral = await interaction.original_response()
            await view_state.save(
                interaction.client.db,  # type: ignore[attr-defined]
                message_id=ephemeral.id,
                guild_id=interaction.guild_id or 0,
                kind="giveaway_leave",
                payload={"giveaway_message_id": interaction.message.id, "user_id": interaction.user.id},
            )
        except (discord.HTTPException, AttributeError):
            logger.warning("参加取り消しボタンの状態を保存できませんでした: %s", interaction.message.id)
        if giveaway is not None:
            await refresh_giveaway_message(interaction.client, giveaway, entries=count)


class GiveawayLeaveView(discord.ui.View):
    """「参加する」を押したあとのエフェメラルメッセージに出す参加取り消しボタン（永続）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        leave: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="参加を取り消す",
            style=discord.ButtonStyle.secondary,
            emoji="🚪",
            custom_id="giveaway:leave",
        )
        leave.callback = self.leave_giveaway  # type: ignore[method-assign]
        self.add_item(leave)

    async def leave_giveaway(self, interaction: discord.Interaction) -> None:
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("取り消せません"), ephemeral=True)
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.get(db, interaction.message.id)
        target_id = 0
        owner_id = 0
        if state is not None:
            try:
                target_id = int(state.payload.get("giveaway_message_id") or 0)
                owner_id = int(state.payload.get("user_id") or 0)
            except (TypeError, ValueError):
                target_id = 0
        if not target_id:
            await interaction.response.send_message(
                embed=error_embed("参加を取り消せません", "抽選メッセージからもう一度「参加する」を押してください。"),
                ephemeral=True,
            )
            return
        if owner_id and owner_id != interaction.user.id:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このボタンは参加した本人だけが使えます。"), ephemeral=True
            )
            return
        result = await giveaway_service.leave(db, target_id, interaction.user.id)
        if result == "missing":
            await interaction.response.edit_message(
                embed=error_embed("抽選が見つかりません", "この抽選は登録されていません。"), view=None
            )
            return
        if result == "ended":
            await interaction.response.edit_message(
                embed=warning_embed("終了しています", "締め切られた抽選からは取り消せません。"), view=None
            )
            return
        if result == "not_joined":
            await interaction.response.edit_message(
                embed=warning_embed("参加していません", "この抽選にはまだ参加していません。"), view=None
            )
            return
        giveaway = await giveaway_service.get(db, target_id)
        count = await giveaway_service.entry_count(db, target_id)
        chance = giveaway_service.probability(count, giveaway.winners) if giveaway else 0.0
        await interaction.response.edit_message(
            embed=success_embed(
                "参加を取り消しました",
                f"抽選から抜けました。\n現在の参加者: **{count}** 人（当選確率: 約 {chance:.1f}%）\n"
                "また参加する場合は元のメッセージの「参加する」を押してください。",
            ),
            view=None,
        )
        await view_state.delete(db, interaction.message.id)
        if giveaway is not None:
            await refresh_giveaway_message(interaction.client, giveaway, entries=count)


class Giveaway(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_unload(self) -> None:
        if self.giveaway_loop.is_running():
            self.giveaway_loop.cancel()
        for view in self._views:
            view.stop()
        self._views.clear()

    async def cog_load(self) -> None:
        self._views = [GiveawayView(), GiveawayLeaveView()]
        for view in self._views:
            self.bot.add_view(view)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.giveaway_loop.is_running():
            self.giveaway_loop.start()

    @tasks.loop(seconds=20)
    async def giveaway_loop(self) -> None:
        try:
            due = await giveaway_service.due(self.bot.db)
        except Exception:
            logger.exception("抽選の期限確認に失敗しました")
            return
        for giveaway in due:
            try:
                await self._finish(giveaway.message_id, announce=True, expected_ends_at=giveaway.ends_at)
            except Exception:
                # 1 件の失敗で期限ループ全体を止めない（次回の周期で再試行される）。
                logger.exception("抽選の自動締切に失敗しました: %s", giveaway.message_id)

    @giveaway_loop.before_loop
    async def before_giveaway_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _finish(
        self,
        message_id: int,
        *,
        announce: bool,
        expected_ends_at: str | None = None,
    ) -> tuple[list[int], int] | None:
        """抽選を締め切って当選者を決め、メッセージを更新する。

        締切と当選者の確定は 1 つのトランザクション（`finish_and_pick`）で行い、
        締切権を取得できなかった場合は表示を上書きしない。
        """
        finished, winners, entries_count = await giveaway_service.finish_and_pick(
            self.bot.db, message_id, expected_ends_at=expected_ends_at
        )
        async with _display_lock(message_id):
            giveaway = await giveaway_service.get(self.bot.db, message_id)
            if giveaway is None:
                return None
            if not finished:
                return None
            giveaway.winner_ids = winners
            channel = self.bot.get_channel(giveaway.channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(giveaway.channel_id)
                except (discord.NotFound, discord.Forbidden):
                    return winners, entries_count
                except discord.HTTPException:
                    logger.exception("抽選チャンネルの取得に失敗しました")
                    return winners, entries_count
            if not isinstance(channel, discord.abc.Messageable):
                return winners, entries_count
            try:
                message = await channel.fetch_message(message_id)
                await message.edit(
                    embed=giveaway_embed(giveaway, entries=entries_count, winners=winners or None, guild=message.guild),
                    view=None,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.warning("抽選メッセージを更新できませんでした: %s", message_id)
        if winners and announce:
            if isinstance(channel, discord.abc.Messageable):
                try:
                    await channel.send(
                        content="🎉 抽選の結果発表！\n"
                        + "\n".join(f"当選: <@{user_id}>" for user_id in winners)
                        + f"\n景品: **{giveaway.prize}**",
                        allowed_mentions=discord.AllowedMentions(
                            users=[discord.Object(id=user_id) for user_id in winners], roles=False, everyone=False
                        ),
                    )
                except discord.HTTPException:
                    logger.warning("抽選結果を送信できませんでした: %s", message_id)
            else:
                logger.warning("抽選チャンネルを取得できないため、結果は DM のみ通知します: %s", message_id)
            # チャンネル告知の成否にかかわらず、当選者への DM は試みる。
            await self._notify_winners(giveaway, winners)
        return winners, entries_count

    async def _notify_winners(self, giveaway: giveaway_service.Giveaway, winners: list[int]) -> None:
        """当選者へ DM で通知する（送れない人は黙ってスキップ）。"""
        for user_id in winners:
            try:
                user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
                await user.send(
                    embed=info_embed(
                        "🎉 抽選に当選しました！",
                        f"景品: **{giveaway.prize}**\nサーバー: `{giveaway.guild_id}`\n"
                        "主催者からの連絡をお待ちください。",
                    )
                )
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                logger.info("当選者へ DM を送れませんでした: %s", user_id)

    async def _publish(
        self,
        message: discord.Message,
        channel: discord.TextChannel,
        *,
        guild_id: int,
        host_id: int,
        prize: str,
        seconds: int,
        winners: int,
        required_role_id: int | None,
    ) -> giveaway_service.Giveaway | None:
        """準備中の投稿を登録→描画→有効化する（失敗したら投稿と登録を取り消す）。

        登録は最初から「準備中（`ended = 1`）」で行い、描画に成功したときだけ開催中に
        する。DB の削除に失敗しても準備中のままなので、あとから「当選者 0 人の締切」が
        流れる有効な孤児は残らない。
        """
        try:
            giveaway = await giveaway_service.create(
                self.bot.db,
                message_id=message.id,
                guild_id=guild_id,
                channel_id=channel.id,
                host_id=host_id,
                prize=prize,
                seconds=seconds,
                winners=winners,
                required_role_id=required_role_id,
                ended=True,
            )
        except Exception:
            logger.exception("抽選の登録に失敗しました: %s", message.id)
            await self._discard(message)
            return None
        # 準備中の行は `ended = 1` なので、表示は開催中として組み立てる。
        display = replace(giveaway, ended=False)
        try:
            await message.edit(embed=giveaway_embed(display, entries=0, guild=channel.guild), view=GiveawayView())
        except discord.HTTPException:
            logger.exception("抽選メッセージを更新できませんでした: %s", message.id)
            await self._discard(message)
            return None
        try:
            activated = await giveaway_service.activate(self.bot.db, message.id)
        except Exception:
            # 開催中にできなかった（DB エラーなど）。開催中表示のまま使えない抽選を
            # 残さず、投稿と登録を取り消してやり直せる状態に戻す。
            logger.exception("準備中の抽選を開催中にできませんでした: %s", message.id)
            activated = False
        if not activated:
            # 登録が行方不明（別の処理が取り消した）か、開催中にできなかった。
            logger.warning("準備中の抽選を開催中にできませんでした: %s", message.id)
            await self._discard(message)
            return None
        return display

    async def _discard(self, message: discord.Message) -> None:
        """準備中の投稿と登録を取り消す（有効な孤児を残さない）。"""
        with contextlib.suppress(Exception):
            await giveaway_service.remove(self.bot.db, message.id)
        with contextlib.suppress(Exception):
            # 削除できなくても、締切処理の対象（`ended = 0`）にはしない。
            await giveaway_service.finish(self.bot.db, message.id)
        with contextlib.suppress(discord.HTTPException):
            await message.delete()

    @hybrid_group(
        name="giveaway",
        description="参加ボタン付きの抽選（プレゼント企画）を行います。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def giveaway(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "抽選の使い方",
                "`/giveaway start 1h 景品名 3` で開始します（時間・景品・当選人数）。\n"
                "`/giveaway list` で開催中の一覧、`/giveaway end <メッセージID>` で即時終了できます。",
            ),
            mention_author=False,
        )

    @group_command(giveaway, name="start", description="抽選を開始します。")
    @app_commands.describe(
        when="締切までの時間（例: 30m、1h、2d）",
        prize="景品の名前",
        winners="当選人数",
        channel="投稿先のチャンネル（省略すると実行したチャンネル）",
        required_role="参加に必要なロール（任意）",
    )
    @commands.has_guild_permissions(manage_guild=True)
    async def start(
        self,
        ctx: commands.Context,
        when: str,
        prize: str,
        winners: int = 1,
        channel: discord.TextChannel | None = None,
        required_role: discord.Role | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            seconds = duration.parse_duration(when)
            giveaway_service.clean_prize(prize)
            giveaway_service.clean_winners(winners)
        except ValueError as error:
            await ctx.reply(embed=error_embed("開始できません", str(error)), mention_author=False)
            return
        # 投稿・DB 登録・再描画で 3 秒を超えることがあるため、先に応答を保留する。
        await ctx.defer()
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("開始できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := embed_usable_problem(target, ctx.author, who="あなた"):
            await ctx.reply(embed=error_embed("開始できません", problem), mention_author=False)
            return
        if problem := embed_usable_problem(target, guild.me, who="Bot"):
            await ctx.reply(embed=error_embed("開始できません", problem), mention_author=False)
            return
        message = await target.send(embed=info_embed(f"🎁 {prize}", "抽選を準備しています…"), view=GiveawayView())
        giveaway = await self._publish(
            message,
            target,
            guild_id=guild.id,
            host_id=ctx.author.id,
            prize=prize,
            seconds=seconds,
            winners=winners,
            required_role_id=required_role.id if required_role else None,
        )
        if giveaway is None:
            await ctx.reply(
                embed=error_embed("開始できません", "抽選の投稿に失敗しました。もう一度お試しください。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed(
                "抽選を開始しました",
                f"{target.mention} に投稿しました。{_timestamp(giveaway.ends_at)} に自動抽選します。",
            ),
            mention_author=False,
        )

    @group_command(giveaway, name="list", description="開催中・終了済みの抽選一覧を表示します。")
    @commands.guild_only()
    async def list_giveaways(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        rows = await giveaway_service.list_recent(self.bot.db, ctx.guild.id)
        embed = info_embed("抽選一覧", f"表示: {len(rows)} 件")
        if not rows:
            embed.add_field(name="抽選なし", value="`/giveaway start 1h 景品名` で開始できます。", inline=False)
        for row in rows:
            embed.add_field(
                name=f"🎁 {row.prize}",
                value=(
                    f"メッセージ ID: `{row.message_id}`\n"
                    f"状態: {'終了' if row.ended else '開催中'}\n"
                    f"締切: {_timestamp(row.ends_at)}"
                ),
                inline=False,
            )
        await personal_reply(ctx, embed=embed)

    async def message_id_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """開催中・終了済みの抽選メッセージ ID を補完する。"""
        if interaction.guild is None or not autocomplete_allowed(interaction):
            return []
        rows = await giveaway_service.list_recent(self.bot.db, interaction.guild.id, limit=25)
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for row in rows:
            state = "終了" if row.ended else "開催中"
            name = f"{row.prize}（{state}・ID {row.message_id}）"
            if needle and needle not in name.lower() and needle not in str(row.message_id):
                continue
            choices.append(app_commands.Choice(name=name[:100], value=str(row.message_id)))
        return choices

    @group_command(giveaway, name="end", description="開催中の抽選をすぐに締め切って抽選します。")
    @app_commands.describe(message_id="抽選メッセージの ID")
    @app_commands.autocomplete(message_id=message_id_autocomplete)
    @commands.has_guild_permissions(manage_guild=True)
    async def end(self, ctx: commands.Context, message_id: str) -> None:
        try:
            target_id = parse_message_id(message_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません", str(error)), mention_author=False)
            return
        giveaway = await giveaway_service.get(self.bot.db, target_id)
        if giveaway is None:
            await ctx.reply(
                embed=error_embed("抽選が見つかりません", f"`{target_id}` は登録されていません。"), mention_author=False
            )
            return
        if ctx.guild is None or giveaway.guild_id != ctx.guild.id:
            await ctx.reply(
                embed=error_embed("操作できません", "このサーバーの抽選ではありません。"), mention_author=False
            )
            return
        if giveaway.ended:
            await ctx.reply(embed=warning_embed("すでに終了しています"), mention_author=False)
            return
        # 締切・メッセージ更新・当選者 DM で 3 秒を超えるため、先に応答を保留する。
        await ctx.defer()
        result = await self._finish(target_id, announce=True)
        if result is None:
            # 締切権を取れなかった場合。自動締切や Web から先に終わっていることがあるので、
            # 「終了しました（当選者 0 人）」と偽らず、いまの状態を確かめて伝える。
            current = await giveaway_service.get(self.bot.db, target_id)
            if current is None:
                await ctx.reply(
                    embed=error_embed("終了できません", "抽選が見つかりません（削除された可能性があります）。"),
                    mention_author=False,
                )
            elif current.ended:
                await ctx.reply(
                    embed=warning_embed(
                        "すでに終了しています",
                        f"当選者は {len(current.winner_ids)} 人です。選び直すときは `/giveaway reroll {target_id}` を使います。",
                    ),
                    mention_author=False,
                )
            else:
                await ctx.reply(
                    embed=error_embed(
                        "終了できませんでした",
                        "時間をおいて、もう一度お試しください（延長された直後などは締切が変わって見送られます）。",
                    ),
                    mention_author=False,
                )
            return
        winners = result[0]
        await ctx.reply(
            embed=success_embed("抽選を終了しました", f"当選者: {len(winners)} 人"),
            mention_author=False,
        )

    @group_command(giveaway, name="edit", description="開催中の抽選の景品・当選人数・締切を変更します。")
    @app_commands.describe(
        message_id="抽選メッセージの ID",
        prize="新しい景品名（変更しないなら省略）",
        winners="新しい当選人数（変更しないなら省略）",
        extend="締切を何分延長するか（変更しないなら省略）",
    )
    @app_commands.autocomplete(message_id=message_id_autocomplete)
    @commands.has_guild_permissions(manage_guild=True)
    async def edit(
        self,
        ctx: commands.Context,
        message_id: str,
        prize: str | None = None,
        winners: int | None = None,
        extend: int | None = None,
    ) -> None:
        try:
            target_id = parse_message_id(message_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません", str(error)), mention_author=False)
            return
        if prize is None and winners is None and extend is None:
            await ctx.reply(
                embed=error_embed(
                    "変更内容がありません", "景品・当選人数・延長分数のうち 1 つ以上を指定してください。"
                ),
                mention_author=False,
            )
            return
        target = await giveaway_service.get(self.bot.db, target_id)
        if target is not None and (ctx.guild is None or target.guild_id != ctx.guild.id):
            await ctx.reply(
                embed=error_embed("操作できません", "このサーバーの抽選ではありません。"), mention_author=False
            )
            return
        await ctx.defer()
        try:
            updated = await giveaway_service.update(
                self.bot.db,
                target_id,
                prize=prize,
                winners=winners,
                extend_seconds=extend * 60 if extend is not None else None,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        if updated is None:
            await ctx.reply(
                embed=warning_embed("変更できません", "開催中の抽選が見つかりません（終了済みかもしれません）。"),
                mention_author=False,
            )
            return
        entries = await giveaway_service.entry_count(self.bot.db, target_id)
        channel = self.bot.get_channel(updated.channel_id)
        if isinstance(channel, discord.abc.Messageable):
            try:
                message = await channel.fetch_message(target_id)
                await message.edit(
                    embed=giveaway_embed(updated, entries=entries, guild=message.guild),
                    view=GiveawayView(),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.warning("抽選メッセージの更新に失敗しました: %s", target_id)
        await ctx.reply(
            embed=success_embed(
                "抽選を更新しました",
                f"景品: **{updated.prize}** / 当選人数: {updated.winners} 人 / 締切: {_timestamp(updated.ends_at)}",
            ),
            mention_author=False,
        )

    @group_command(giveaway, name="reroll", description="終了した抽選の当選者を選び直します（既当選者は除外）。")
    @app_commands.describe(message_id="抽選メッセージの ID")
    @app_commands.autocomplete(message_id=message_id_autocomplete)
    @commands.has_guild_permissions(manage_guild=True)
    async def reroll(self, ctx: commands.Context, message_id: str) -> None:
        try:
            target_id = parse_message_id(message_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません", str(error)), mention_author=False)
            return
        giveaway = await giveaway_service.get(self.bot.db, target_id)
        if giveaway is None:
            await ctx.reply(embed=error_embed("抽選が見つかりません"), mention_author=False)
            return
        if ctx.guild is None or giveaway.guild_id != ctx.guild.id:
            await ctx.reply(
                embed=error_embed("操作できません", "このサーバーの抽選ではありません。"), mention_author=False
            )
            return
        if not giveaway.ended:
            await ctx.reply(
                embed=warning_embed("まだ開催中です", "先に `/giveaway end` で締め切ってください。"),
                mention_author=False,
            )
            return
        await ctx.defer()
        winners = await giveaway_service.reroll(self.bot.db, target_id)
        if not winners:
            await ctx.reply(
                embed=warning_embed(
                    "再抽選できません",
                    "未当選の参加者がいません（全員がすでに当選済みです）。",
                ),
                mention_author=False,
            )
            return
        channel = self.bot.get_channel(giveaway.channel_id)
        if isinstance(channel, discord.abc.Messageable):
            try:
                await channel.send(
                    content="🎉 再抽選の結果！\n" + "\n".join(f"当選: <@{user_id}>" for user_id in winners),
                    allowed_mentions=discord.AllowedMentions(
                        users=[discord.Object(id=user_id) for user_id in winners], roles=False, everyone=False
                    ),
                )
            except discord.HTTPException:
                logger.warning("再抽選の結果を送信できませんでした")
        await self._notify_winners(giveaway, winners)
        await ctx.reply(embed=success_embed("再抽選しました", f"当選者: {len(winners)} 人"), mention_author=False)

    # ------------------------------------------------------- Web ダッシュボード用
    async def record_event(
        self,
        guild_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None,
        target_id: int | None,
        summary: str,
        changes: list[str] | None = None,
    ) -> None:
        """詳細監査ログが ON のギルドだけ記録する（記録の失敗で結果を変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="giveaway_admin_action",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=target_id,
                    detail={"summary": summary, "changes": changes or [summary]},
                ),
            )
        except Exception:
            logger.exception("抽選の監査記録に失敗しました guild=%s", guild_id)

    async def _web_target(self, guild_id: int, message_id: int) -> tuple[giveaway_service.Giveaway | None, dict | None]:
        """Web から操作する抽選を、このギルドのものだけに限定して返す。"""
        giveaway = await giveaway_service.get(self.bot.db, message_id)
        if giveaway is None:
            return None, {"ok": False, "reason": "抽選が見つかりません（削除された可能性があります）。"}
        if int(giveaway.guild_id) != int(guild_id):
            return None, {"ok": False, "reason": "このサーバーの抽選ではありません。"}
        return giveaway, None

    async def web_create(
        self,
        guild_id: int,
        *,
        channel_id: int,
        prize: str,
        winners: int,
        seconds: int,
        required_role_id: int | None = None,
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> dict:
        """Web から抽選を開始する（`/giveaway start` と同じ検証・投稿）。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        try:
            giveaway_service.clean_prize(prize)
            giveaway_service.clean_winners(int(winners))
        except ValueError as error:
            return {"ok": False, "reason": str(error)}
        if int(seconds) <= 0:
            return {"ok": False, "reason": "締切は 1 分以上後にしてください。"}
        channel = self.bot.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(channel_id))
            except (discord.NotFound, discord.Forbidden):
                return {"ok": False, "reason": "投稿先のチャンネルが見つかりません。"}
            except discord.HTTPException:
                logger.exception("抽選の投稿先を取得できませんでした channel=%s", channel_id)
                return {"ok": False, "reason": "投稿先のチャンネルを確認できませんでした。"}
        if not isinstance(channel, discord.TextChannel):
            return {"ok": False, "reason": "投稿先にはテキストチャンネルを指定してください。"}
        if getattr(channel.guild, "id", None) != guild.id:
            # ID はほかのサーバーのチャンネルとも一致し得る（このギルドのものだけを許す）。
            return {"ok": False, "reason": "投稿先は、このサーバーのテキストチャンネルから選んでください。"}
        if actor_id:
            member = guild.get_member(int(actor_id))
            if member is None:
                return {"ok": False, "reason": "実行者をこのサーバーで確認できません。画面を再読み込みしてください。"}
            if problem := embed_usable_problem(channel, member, who="実行者"):
                return {"ok": False, "reason": problem}
        if problem := embed_usable_problem(channel, guild.me, who="Bot"):
            return {"ok": False, "reason": problem}
        role = guild.get_role(int(required_role_id)) if required_role_id else None
        if required_role_id and role is None:
            return {"ok": False, "reason": "参加条件のロールが見つかりません。選び直してください。"}
        message = await channel.send(embed=info_embed(f"🎁 {prize}", "抽選を準備しています…"), view=GiveawayView())
        giveaway = await self._publish(
            message,
            channel,
            guild_id=guild.id,
            host_id=int(actor_id or 0),
            prize=prize,
            seconds=int(seconds),
            winners=int(winners),
            required_role_id=role.id if role is not None else None,
        )
        if giveaway is None:
            return {"ok": False, "reason": "抽選の投稿に失敗しました。もう一度お試しください。"}
        await self.record_event(
            guild.id,
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=message.id,
            summary=f"抽選を開始: {prize}",
        )
        return {"ok": True, "message_id": message.id, "channel_id": channel.id, "ends_at": giveaway.ends_at}

    async def web_edit(
        self,
        guild_id: int,
        message_id: int,
        *,
        prize: str | None = None,
        winners: int | None = None,
        extend_seconds: int | None = None,
        actor_id: int | None = None,
        actor_name: str | None = None,
    ) -> dict:
        """Web から開催中の抽選を変更する（`/giveaway edit` と同じ検証・再描画）。"""
        current, problem = await self._web_target(guild_id, message_id)
        if problem is not None:
            return problem
        assert current is not None
        if current.ended:
            return {"ok": False, "reason": "終了した抽選は変更できません。"}
        if prize is None and winners is None and extend_seconds is None:
            return {"ok": False, "reason": "景品・当選人数・延長のどれかを指定してください。"}
        try:
            updated = await giveaway_service.update(
                self.bot.db,
                message_id,
                prize=prize,
                winners=winners,
                extend_seconds=extend_seconds,
            )
        except ValueError as error:
            return {"ok": False, "reason": str(error)}
        if updated is None:
            return {"ok": False, "reason": "開催中の抽選が見つかりません（終了済みかもしれません）。"}
        channel = self.bot.get_channel(updated.channel_id)
        applied = False
        if isinstance(channel, discord.abc.Messageable):
            # 自動締切・手動締切と同じ表示ロックを使い、最新の状態を読み直してから描く
            # （編集の途中で締め切られた結果を、受付中の表示で上書きしない）。
            async with _display_lock(message_id):
                latest = await giveaway_service.get(self.bot.db, message_id) or updated
                entries = await giveaway_service.entry_count(self.bot.db, message_id)
                try:
                    message = await channel.fetch_message(message_id)
                    await message.edit(
                        embed=giveaway_embed(
                            latest,
                            entries=entries,
                            winners=latest.winner_ids or None,
                            guild=message.guild,
                        ),
                        view=None if latest.ended else GiveawayView(),
                    )
                    applied = True
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.warning("抽選メッセージの更新に失敗しました: %s", message_id)
        await self.record_event(
            int(guild_id),
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=message_id,
            summary=f"抽選を変更: {updated.prize}",
        )
        return {
            "ok": True,
            "prize": updated.prize,
            "winners": updated.winners,
            "ends_at": updated.ends_at,
            # 保存はできたが Discord の表示を更新できなかった、を画面へ伝える。
            "applied": applied,
        }

    async def web_end(
        self, guild_id: int, message_id: int, *, actor_id: int | None = None, actor_name: str | None = None
    ) -> dict:
        """Web から抽選を締め切る（結果発表・当選者 DM まで `/giveaway end` と同じ）。"""
        current, problem = await self._web_target(guild_id, message_id)
        if problem is not None:
            return problem
        assert current is not None
        if current.ended:
            return {"ok": False, "reason": "この抽選はすでに終了しています。"}
        result = await self._finish(message_id, announce=True)
        if result is None:
            latest = await giveaway_service.get(self.bot.db, message_id)
            if latest is not None and latest.ended:
                # 自動締切や別の操作が先に終えていた。実際の当選者を返す（0 人と報告しない）。
                winners = list(latest.winner_ids)
                await self.record_event(
                    int(guild_id),
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=message_id,
                    summary=f"抽選はすでに終了していました（当選 {len(winners)} 人）",
                )
                return {"ok": True, "winners": winners, "won": len(winners), "already": True}
            return {"ok": False, "reason": "抽選を締め切れませんでした。もう一度お試しください。"}
        winners = result[0]
        await self.record_event(
            int(guild_id),
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=message_id,
            summary=f"抽選を締め切り: 当選 {len(winners)} 人",
        )
        return {"ok": True, "winners": winners, "won": len(winners)}

    async def web_reroll(
        self, guild_id: int, message_id: int, *, actor_id: int | None = None, actor_name: str | None = None
    ) -> dict:
        """Web から再抽選する（既当選者は除外。結果はチャンネルと DM へ）。"""
        current, problem = await self._web_target(guild_id, message_id)
        if problem is not None:
            return problem
        assert current is not None
        if not current.ended:
            return {"ok": False, "reason": "まだ開催中です。先に締め切ってください。"}
        winners = await giveaway_service.reroll(self.bot.db, message_id)
        if not winners:
            return {"ok": False, "reason": "未当選の参加者がいません（全員がすでに当選済みです）。"}
        channel = self.bot.get_channel(current.channel_id)
        notified = False
        if isinstance(channel, discord.abc.Messageable):
            try:
                await channel.send(
                    content="🎉 再抽選の結果！\n" + "\n".join(f"当選: <@{user_id}>" for user_id in winners),
                    allowed_mentions=discord.AllowedMentions(
                        users=[discord.Object(id=user_id) for user_id in winners], roles=False, everyone=False
                    ),
                )
                notified = True
            except discord.HTTPException:
                logger.warning("再抽選の結果を送信できませんでした: %s", message_id)
        await self._notify_winners(current, winners)
        await self.record_event(
            int(guild_id),
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=message_id,
            summary=f"抽選を再抽選: 当選 {len(winners)} 人",
        )
        return {"ok": True, "winners": winners, "won": len(winners), "notified": notified}


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Giveaway(bot))
