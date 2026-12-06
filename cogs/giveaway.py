"""抽選（`/giveaway`）— 参加ボタン付きのプレゼント企画を投稿し、期限で自動抽選する。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import error_embed, field, info_embed, success_embed, warning_embed
from services import duration, view_state
from services import giveaway as giveaway_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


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
    """元の抽選メッセージの Embed（参加者数・当選確率）を最新にする。"""
    channel = client.get_channel(giveaway.channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(giveaway.channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("抽選チャンネルを取得できませんでした: %s", giveaway.channel_id)
            return False
    if channel is None or not hasattr(channel, "fetch_message"):
        return False
    try:
        message = await channel.fetch_message(giveaway.message_id)  # type: ignore[attr-defined]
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
        join = discord.ui.Button(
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
        leave = discord.ui.Button(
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

    async def cog_unload(self) -> None:
        if self.giveaway_loop.is_running():
            self.giveaway_loop.cancel()

    async def cog_load(self) -> None:
        self.bot.add_view(GiveawayView())
        self.bot.add_view(GiveawayLeaveView())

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
            await self._finish(giveaway.message_id, announce=True)

    @giveaway_loop.before_loop
    async def before_giveaway_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _finish(self, message_id: int, *, announce: bool) -> tuple[list[int], int] | None:
        """抽選を締め切って当選者を決め、メッセージを更新する。"""
        finished = await giveaway_service.finish(self.bot.db, message_id)
        giveaway = await giveaway_service.get(self.bot.db, message_id)
        if giveaway is None:
            return None
        candidates = await giveaway_service.entries(self.bot.db, message_id)
        winners = giveaway_service.pick_winners(candidates, giveaway.winners) if finished else []
        if winners:
            await giveaway_service.save_winners(self.bot.db, message_id, winners)
            giveaway.winner_ids = winners
        if not finished and not giveaway.ended:
            return None
        channel = self.bot.get_channel(giveaway.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(giveaway.channel_id)
            except (discord.NotFound, discord.Forbidden):
                return winners, len(candidates)
            except discord.HTTPException:
                logger.exception("抽選チャンネルの取得に失敗しました")
                return winners, len(candidates)
        if not isinstance(channel, discord.abc.Messageable):
            return winners, len(candidates)
        try:
            message = await channel.fetch_message(message_id)  # type: ignore[attr-defined]
            await message.edit(
                embed=giveaway_embed(giveaway, entries=len(candidates), winners=winners, guild=message.guild),
                view=None,
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("抽選メッセージを更新できませんでした: %s", message_id)
        if winners and announce:
            try:
                await channel.send(
                    content="🎉 抽選の結果発表！\n"
                    + "\n".join(f"当選: <@{user_id}>" for user_id in winners)
                    + f"\n景品: **{giveaway.prize}**",
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
            except discord.HTTPException:
                logger.warning("抽選結果を送信できませんでした: %s", message_id)
            await self._notify_winners(giveaway, winners)
        return winners, len(candidates)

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

    @commands.hybrid_group(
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

    @giveaway.command(name="start", description="抽選を開始します。")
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
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("開始できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        message = await target.send(embed=info_embed(f"🎁 {prize}", "抽選を準備しています…"), view=GiveawayView())
        giveaway = await giveaway_service.create(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            channel_id=target.id,
            host_id=ctx.author.id,
            prize=prize,
            seconds=seconds,
            winners=winners,
            required_role_id=required_role.id if required_role else None,
        )
        await message.edit(embed=giveaway_embed(giveaway, entries=0, guild=guild), view=GiveawayView())
        await ctx.reply(
            embed=success_embed(
                "抽選を開始しました",
                f"{target.mention} に投稿しました。{_timestamp(giveaway.ends_at)} に自動抽選します。",
            ),
            mention_author=False,
        )

    @giveaway.command(name="list", description="開催中・終了済みの抽選一覧を表示します。")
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
        await ctx.reply(embed=embed, mention_author=False)

    @giveaway.command(name="end", description="開催中の抽選をすぐに締め切って抽選します。")
    @app_commands.describe(message_id="抽選メッセージの ID")
    @commands.has_guild_permissions(manage_guild=True)
    async def end(self, ctx: commands.Context, message_id: str) -> None:
        try:
            target_id = int(message_id.strip())
        except ValueError:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません"), mention_author=False)
            return
        giveaway = await giveaway_service.get(self.bot.db, target_id)
        if giveaway is None:
            await ctx.reply(
                embed=error_embed("抽選が見つかりません", f"`{target_id}` は登録されていません。"), mention_author=False
            )
            return
        if giveaway.ended:
            await ctx.reply(embed=warning_embed("すでに終了しています"), mention_author=False)
            return
        result = await self._finish(target_id, announce=True)
        winners = result[0] if result else []
        await ctx.reply(
            embed=success_embed("抽選を終了しました", f"当選者: {len(winners)} 人"),
            mention_author=False,
        )

    @giveaway.command(name="edit", description="開催中の抽選の景品・当選人数・締切を変更します。")
    @app_commands.describe(
        message_id="抽選メッセージの ID",
        prize="新しい景品名（変更しないなら省略）",
        winners="新しい当選人数（変更しないなら省略）",
        extend="締切を何分延長するか（変更しないなら省略）",
    )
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
            target_id = int(message_id.strip())
        except ValueError:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません"), mention_author=False)
            return
        if prize is None and winners is None and extend is None:
            await ctx.reply(
                embed=error_embed(
                    "変更内容がありません", "景品・当選人数・延長分数のうち 1 つ以上を指定してください。"
                ),
                mention_author=False,
            )
            return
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
                message = await channel.fetch_message(target_id)  # type: ignore[attr-defined]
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

    @giveaway.command(name="reroll", description="終了した抽選の当選者を選び直します（既当選者は除外）。")
    @app_commands.describe(message_id="抽選メッセージの ID")
    @commands.has_guild_permissions(manage_guild=True)
    async def reroll(self, ctx: commands.Context, message_id: str) -> None:
        try:
            target_id = int(message_id.strip())
        except ValueError:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません"), mention_author=False)
            return
        giveaway = await giveaway_service.get(self.bot.db, target_id)
        if giveaway is None:
            await ctx.reply(embed=error_embed("抽選が見つかりません"), mention_author=False)
            return
        if not giveaway.ended:
            await ctx.reply(
                embed=warning_embed("まだ開催中です", "先に `/giveaway end` で締め切ってください。"),
                mention_author=False,
            )
            return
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
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
            except discord.HTTPException:
                logger.warning("再抽選の結果を送信できませんでした")
        await self._notify_winners(giveaway, winners)
        await ctx.reply(embed=success_embed("再抽選しました", f"当選者: {len(winners)} 人"), mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Giveaway(bot))
