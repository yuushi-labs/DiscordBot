"""`/ticket` グループと各サブコマンド。"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    channel_usable_problem,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_message_id,
    parse_role_ids,
    personal_reply,
    success_embed,
)
from services import tickets as ticket_service
from services import tuning

from .embeds import _panel_embed
from .helpers import (
    _member_is_staff,
    _panel_view_problem,
    _publicly_viewable,
    _reply_command,
    panel_autocomplete,
    refresh_status_message,
    support_role_problems,
)
from .panel import TicketPanelMixin
from .views import TicketCloseView, TicketPanelView

logger = logging.getLogger(__name__)


class TicketCommandsMixin(TicketPanelMixin):
    @hybrid_group(
        name="ticket",
        description="サポートチケットのパネル設置・対応を行います。",
        aliases=["t"],
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def ticket(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "チケットの使い方",
                "`/ticket panel` でパネルを設置します。\n"
                "`/ticket add` でメンバーを追加、`/ticket close` でこのチャンネルのチケットを閉じます。",
            ),
            mention_author=False,
        )

    @group_command(
        ticket, name="panel", description="チケット作成ボタン付きのパネルを設置します（スラッシュは選択式）。"
    )
    @app_commands.describe(
        channel="パネルを投稿するチャンネル（省略すると実行したチャンネル）",
        category="作成するチケットのカテゴリ（任意）",
        support_roles="対応スタッフのロール（メンション・ID・名前をカンマかスペース区切り）",
        title="パネルのタイトル（任意。空なら既定の「サポートチケット」）",
        description="パネルの説明文（任意。空なら既定の案内文）",
    )
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        category: discord.CategoryChannel | None = None,
        support_roles: str | None = None,
        title: str | None = None,
        description: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("設置できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author):
            await ctx.reply(embed=error_embed("設置できません", problem), mention_author=False)
            return
        if problem := channel_usable_problem(target, guild.me):
            await ctx.reply(
                embed=error_embed("設置できません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                mention_author=False,
            )
            return
        try:
            ticket_service.clean_title(title)
            ticket_service.clean_description(description)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        if support_roles is None and ctx.interaction is not None:
            # ロールを文字列で書かずに RoleSelect で選ぶ（実行した人だけに見えるプレビュー）。
            view = self._build_panel_view(
                guild=guild,
                owner_id=ctx.author.id,
                channel=target,
                category_id=category.id if category else None,
                title_text=title or "",
                description_text=description or "",
            )
            embed = self._preview_embed(
                guild=guild,
                channel=target,
                category_id=category.id if category else None,
                title_text=title or "",
                description_text=description or "",
                role_ids=[],
                panel=None,
            )
            await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return
        roles, missing = parse_role_ids(support_roles or "", guild)
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        problems, warnings = support_role_problems(guild, [role.id for role in roles], actor=ctx.author)
        if problems:
            await ctx.reply(
                embed=error_embed("サポートロールを設定できません", "\n".join(problems)),
                mention_author=False,
            )
            return
        try:
            clean_title = ticket_service.clean_title(title)
            clean_description = ticket_service.clean_description(description)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        message = await target.send(embed=_panel_embed(clean_title, clean_description), view=TicketPanelView())
        try:
            panel = await ticket_service.create_panel(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                channel_id=target.id,
                category_id=category.id if category else None,
                support_role_ids=[role.id for role in roles],
                title=clean_title,
                description=clean_description,
            )
        except ValueError as error:
            await self._discard_panel_message(message)
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        except Exception:
            # 登録できなかったパネルを残さない（押しても作成できないため）。
            logger.exception("チケットパネルの登録に失敗しました")
            await self._discard_panel_message(message)
            await ctx.reply(
                embed=error_embed("設置できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                mention_author=False,
            )
            return
        embed = success_embed("チケットパネルを設置しました", f"{target.mention} に投稿しました。")
        field(embed, "メッセージ ID", f"`{message.id}`", inline=True)
        field(embed, "カテゴリ", category.name if category else "未指定", inline=True)
        field(embed, "サポートロール", f"{len(panel.support_role_ids)} 個", inline=True)
        field(
            embed,
            "あとから変える",
            "`/ticket edit` でタイトル・説明文・サポートロールを変えられます。",
            inline=False,
        )
        if warnings:
            field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    @group_command(ticket, name="edit", description="チケットパネルのタイトル・説明文・サポートロールを編集します。")
    @app_commands.describe(
        message_id="編集するパネルのメッセージID（省略するとこのチャンネルのパネル。候補から選べます）",
    )
    @app_commands.autocomplete(message_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def edit(self, ctx: commands.Context, message_id: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        if ctx.interaction is not None:
            # DB 検索やチャンネルの REST 取得で 3 秒を超えても応答できるよう、先に保留する。
            await ctx.interaction.response.defer(ephemeral=True)
        panel: ticket_service.TicketPanel | None = None
        if message_id is not None:
            try:
                value = parse_message_id(message_id)
                if value > tuning.MAX_SNOWFLAKE:
                    raise ValueError("メッセージ ID が大きすぎます。")
            except ValueError:
                await _reply_command(
                    ctx, error_embed("パネルが見つかりません", "メッセージIDは数字で指定してください。")
                )
                return
            panel = await ticket_service.get_panel(self.bot.db, value)
            if panel is not None and panel.guild_id != guild.id:
                # 別のサーバーのパネルは内容も操作も見せない。
                panel = None
        else:
            if not isinstance(ctx.channel, discord.TextChannel):
                await _reply_command(
                    ctx,
                    error_embed("操作できません", "パネルのチャンネルで実行するか、メッセージIDを指定してください。"),
                )
                return
            panel = await ticket_service.get_panel_by_channel(self.bot.db, guild.id, ctx.channel.id)
        if panel is None:
            await _reply_command(
                ctx,
                error_embed(
                    "パネルが見つかりません",
                    "このサーバーに登録されたパネルではありません。`/ticket list` で一覧を確認するか、"
                    "パネルのチャンネルで `/ticket edit` を実行してください。",
                ),
            )
            return
        channel = guild.get_channel(panel.channel_id)
        if problem := await _panel_view_problem(guild, panel, ctx.author):
            await _reply_command(ctx, error_embed("操作できません", problem))
            return
        if ctx.interaction is None:
            # プレフィックスの返信は誰でも読めるため、パネルの内容入りのメニューは出さない。
            await _reply_command(
                ctx,
                info_embed(
                    "編集メニューはスラッシュコマンドで開きます",
                    "編集は、パネルの内容を含むメニュー（実行した人だけに表示）で行います。\n"
                    "`/ticket edit` を実行してください。",
                ),
            )
            return
        view = self._build_panel_view(
            guild=guild,
            owner_id=ctx.author.id,
            channel=channel if isinstance(channel, discord.TextChannel) else None,
            category_id=panel.category_id,
            title_text=panel.title,
            description_text=panel.description,
            panel=panel,
        )
        embed = self._preview_embed(
            guild=guild,
            channel=channel if isinstance(channel, discord.TextChannel) else None,
            category_id=panel.category_id,
            title_text=panel.title,
            description_text=panel.description,
            role_ids=list(panel.support_role_ids),
            panel=panel,
        )
        await _reply_command(ctx, embed, view=view)

    @group_command(ticket, name="list", description="このサーバーのチケットパネル一覧を表示します。")
    @commands.has_guild_permissions(manage_channels=True)
    async def list_panels(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        if ctx.interaction is not None:
            await ctx.interaction.response.defer(ephemeral=True)
        panels = await ticket_service.list_panels(self.bot.db, guild.id)
        if not panels:
            await _reply_command(
                ctx, info_embed("チケットパネルはありません", "`/ticket panel` でパネルを設置できます。")
            )
            return
        visible = []
        for panel in panels:
            if await _panel_view_problem(guild, panel, ctx.author) is None:
                visible.append(panel)
        if ctx.interaction is None:
            # プレフィックスの返信はチャンネル全員が読める。非公開チャンネルのパネル名や ID を
            # 流さないよう、`@everyone` が見られるチャンネルのパネルだけを出す。
            visible = [
                panel
                for panel in visible
                if (
                    (channel := guild.get_channel(panel.channel_id)) is not None
                    and isinstance(channel, discord.TextChannel)
                    and _publicly_viewable(channel)
                )
            ]
        if not visible:
            await _reply_command(
                ctx,
                info_embed(
                    "表示できるチケットパネルはありません",
                    "パネルのチャンネルを見る権限がないか、チャンネルが削除されています。\n"
                    "非公開チャンネルのパネルは、スラッシュの `/ticket list` で実行した人だけに表示できます。",
                ),
            )
            return
        embed = info_embed("🎫 チケットパネル一覧", f"{len(visible)} 件（新しい順）")
        for panel in visible:
            channel = guild.get_channel(panel.channel_id)
            title, _ = ticket_service.panel_text(panel)
            where = channel.mention if channel is not None else f"`{panel.channel_id}`（削除済み）"
            if len(embed.fields) >= 24 or len(embed) > 5_200:
                field(embed, "ほか", "一覧が長いため、ここまで表示しています。", inline=False)
                break
            field(
                embed,
                _clip(title, 100),
                f"チャンネル: {where}\nメッセージID: `{panel.message_id}`\n"
                f"サポートロール: {len(panel.support_role_ids)} 個\n編集: `/ticket edit message_id:{panel.message_id}`",
                inline=False,
            )
        # 非公開チャンネルのパネル名・ID をチャンネル全体に流さない（スラッシュは実行者だけに返す）。
        await _reply_command(ctx, embed)

    @group_command(ticket, name="add", description="このチケットにメンバーを追加します。")
    @app_commands.describe(member="追加するメンバー")
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def add(self, ctx: commands.Context, member: discord.Member) -> None:
        if ctx.channel is None:
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if not isinstance(ctx.channel, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("追加できません", "テキストチャンネルではありません。"), mention_author=False
            )
            return
        try:
            await ctx.channel.set_permissions(
                member,
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                reason=f"チケットへ追加（{ctx.author}）",
            )
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("追加できません", "Bot に「チャンネルの管理」権限がありません。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed("メンバーを追加しました", f"{member.mention} がこのチケットを閲覧できます。"),
            mention_author=False,
        )

    @group_command(ticket, name="unclaim", description="このチケットの担当を外します。")
    async def unclaim(self, ctx: commands.Context) -> None:
        if not isinstance(ctx.channel, discord.TextChannel) or not isinstance(ctx.author, discord.Member):
            return
        guild = ctx.guild
        assert guild is not None
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        staff = await _member_is_staff(ctx.author, guild, self.bot.db)
        if ticket.claimed_by is None:
            await ctx.reply(
                embed=info_embed("担当者は未設定です", "このチケットは「🙋 未担当」になっています。"),
                mention_author=False,
            )
            return
        if ticket.claimed_by != ctx.author.id and not staff:
            await ctx.reply(
                embed=error_embed(
                    "権限がありません",
                    "担当を外せるのは担当者本人かスタッフ（「チャンネルの管理」権限または管理者ロール）だけです。\n"
                    f"現在の担当者: <@{ticket.claimed_by}>",
                ),
                mention_author=False,
            )
            return
        result, updated = await ticket_service.unclaim(self.bot.db, ctx.channel.id, ctx.author.id, force=staff)
        if result != "unclaimed" or updated is None:
            await ctx.reply(
                embed=error_embed("担当を外せません", "チケットはすでに終了しています。"), mention_author=False
            )
            return
        await refresh_status_message(ctx.bot, ctx.channel, updated)
        await ctx.reply(
            embed=success_embed(
                "担当を外しました",
                f"<@{ticket.claimed_by}> の担当を解除し、Embed を「🙋 未担当」に戻しました。",
            ),
            mention_author=False,
        )

    @group_command(ticket, name="remove", description="このチケットからメンバーを外します。")
    @app_commands.describe(member="このチケットから外すメンバー")
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def remove(self, ctx: commands.Context, member: discord.Member) -> None:
        if not isinstance(ctx.channel, discord.TextChannel):
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if member.id == ticket.user_id:
            await ctx.reply(
                embed=error_embed(
                    "外せません",
                    "チケットの作成者は外せません。対応を終える場合は「チケットを閉じる」を押してください。",
                ),
                mention_author=False,
            )
            return
        if ctx.guild is not None and member.id == ctx.guild.me.id:
            await ctx.reply(embed=error_embed("外せません", "Bot 自身は外せません。"), mention_author=False)
            return
        if member.id == getattr(ctx.author, "id", 0):
            await ctx.reply(
                embed=error_embed("外せません", "自分自身は外せません。他のスタッフに依頼してください。"),
                mention_author=False,
            )
            return
        try:
            await ctx.channel.set_permissions(member, overwrite=None, reason=f"チケットから削除（{ctx.author}）")
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("外せません", "Bot に「チャンネルの管理」権限がありません。"),
                mention_author=False,
            )
            return
        except discord.HTTPException:
            logger.exception("チケットからメンバーを外せませんでした")
            await ctx.reply(embed=error_embed("外せません", "時間をおいて再試行してください。"), mention_author=False)
            return
        await ctx.reply(
            embed=success_embed(
                "メンバーを外しました",
                f"{member.mention} の個別の閲覧権限を外しました。\n"
                "⚠️ スタッフ用ロールなどで権限を持っている場合は、ロールを外さない限り閲覧できます。",
            ),
            mention_author=False,
        )

    @group_command(ticket, name="close", description="このチャンネルのチケットを閉じます（確認あり）。")
    @commands.guild_only()
    async def close(self, ctx: commands.Context) -> None:
        if ctx.guild is None or not isinstance(
            ctx.channel, (discord.abc.GuildChannel, discord.Thread, discord.PartialMessageable)
        ):
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None:
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if not isinstance(ctx.author, discord.Member):
            return
        if ctx.author.id != ticket.user_id and not await _member_is_staff(ctx.author, ctx.guild, self.bot.db):
            # ボタン（`_can_close`）と同じ基準にする（設定済みの管理者/Mod ロールもスタッフ扱い）。
            await ctx.reply(
                embed=error_embed("権限がありません", "チケットを閉じられるのは作成者かスタッフだけです。"),
                mention_author=False,
            )
            return
        ch_name = getattr(ctx.channel, "name", str(ctx.channel.id))
        await ctx.reply(
            embed=info_embed(
                "チケットを閉じますか？",
                f"このチャンネル（`{ch_name}`）は削除されます。元に戻せません。",
            ),
            view=TicketCloseView(),
            mention_author=False,
        )

    @group_command(ticket, name="status", description="このサーバーのチケット状況を表示します。")
    @commands.has_guild_permissions(manage_channels=True)
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        count = await ticket_service.open_count(self.bot.db, guild.id)
        claimed = await ticket_service.claimed_count(self.bot.db, guild.id)
        embed = info_embed("チケット状況", f"現在開いているチケット: **{count}** 件")
        field(embed, "対応中（担当者あり）", f"{claimed} 件", inline=True)
        field(embed, "未担当", f"{max(0, count - claimed)} 件", inline=True)
        await personal_reply(ctx, embed=embed)

    def _autoclose_summary(self, settings: ticket_service.TicketAutocloseSettings) -> str:
        state = "有効" if settings.enabled else "無効（既定 OFF）"
        return (
            f"状態: **{state}**\n"
            f"無反応とみなす時間: **{settings.inactivity_hours} 時間**\n"
            f"事前通知から閉じるまでの猶予: **{settings.grace_hours} 時間**"
        )

    def _autoclose_embed(self, settings: ticket_service.TicketAutocloseSettings) -> discord.Embed:
        embed = info_embed("チケットの自動クローズ", self._autoclose_summary(settings))
        field(
            embed,
            "仕組み",
            "無反応の時間が過ぎるとチケットに事前通知を送り、猶予時間が過ぎても活動が無ければ自動で閉じます。\n"
            "会話ログの保存は手動で閉じたときと同じです。",
            inline=False,
        )
        field(
            embed,
            "範囲",
            f"どちらの時間も {ticket_service.AUTOCLOSE_MIN_HOURS}〜{ticket_service.AUTOCLOSE_MAX_HOURS} 時間の範囲に丸めます。",
            inline=False,
        )
        field(
            embed,
            "変え方",
            "`/ticket autoclose on hours:24 grace_hours:12` のように指定します。\n"
            "Web の「チケット」画面からも変更できます。",
            inline=False,
        )
        return embed

    @group_command(
        ticket,
        name="autoclose",
        description="無反応なチケットを自動で閉じる設定を確認・変更します（既定 OFF）。",
    )
    @app_commands.describe(
        action="操作（status: 確認 / on: 有効 / off: 無効 / set: 時間だけ変更）",
        hours="無反応とみなす時間（1〜720 時間・省略すると現在の値）",
        grace_hours="事前通知から閉じるまでの猶予時間（1〜720 時間・省略すると現在の値）",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="status（確認）", value="status"),
            app_commands.Choice(name="on（有効にする）", value="on"),
            app_commands.Choice(name="off（無効にする）", value="off"),
            app_commands.Choice(name="set（時間だけ変更）", value="set"),
        ]
    )
    @commands.has_guild_permissions(manage_channels=True)
    async def autoclose(
        self,
        ctx: commands.Context,
        action: str = "status",
        hours: int | None = None,
        grace_hours: int | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        mode = (action or "status").strip().lower()
        if mode not in {"status", "on", "off", "set"}:
            await ctx.reply(
                embed=error_embed(
                    "操作を確認してください",
                    "`status`（確認）・`on`（有効）・`off`（無効）・`set`（時間だけ変更）のいずれかを指定してください。",
                ),
                mention_author=False,
            )
            return
        current = await ticket_service.get_autoclose_settings(self.bot.db, guild.id)
        if mode == "status":
            if hours is not None or grace_hours is not None:
                await ctx.reply(
                    embed=error_embed(
                        "時間は指定できません",
                        "`status` は現在の設定の確認だけです。時間を変えるには `set` か `on` を指定してください。",
                    ),
                    mention_author=False,
                )
                return
            await ctx.reply(embed=self._autoclose_embed(current), mention_author=False)
            return
        if mode == "off":
            if hours is not None or grace_hours is not None:
                await ctx.reply(
                    embed=error_embed(
                        "時間は指定できません",
                        "`off` は無効にするだけです。時間を変えるには `set` か `on` を指定してください。",
                    ),
                    mention_author=False,
                )
                return
            if not current.enabled:
                await ctx.reply(
                    embed=info_embed(
                        "変更はありません",
                        "自動クローズの設定はそのままです。\n" + self._autoclose_summary(current),
                    ),
                    mention_author=False,
                )
                return
            updated = await ticket_service.update_autoclose_settings(
                self.bot.db,
                guild.id,
                enabled=False,
                updated_by=ctx.author.id,
                audit={
                    "actor": str(ctx.author),
                    "actor_id": ctx.author.id,
                    "action": "ticket.autoclose",
                    "detail": {"source": "discord"},
                },
            )
            await ctx.reply(
                embed=success_embed("自動クローズの設定を保存しました", self._autoclose_summary(updated)),
                mention_author=False,
            )
            return
        if mode == "set" and hours is None and grace_hours is None:
            await ctx.reply(
                embed=error_embed(
                    "時間を指定してください",
                    "`hours`（無反応とみなす時間）か `grace_hours`（猶予時間）を指定します。",
                ),
                mention_author=False,
            )
            return
        try:
            new_inactivity = ticket_service.parse_autoclose_hours(
                hours, default=current.inactivity_hours, label="無反応とみなす時間"
            )
            new_grace = ticket_service.parse_autoclose_hours(grace_hours, default=current.grace_hours, label="猶予時間")
        except ValueError as error:
            await ctx.reply(embed=error_embed("時間を確認してください", str(error)), mention_author=False)
            return
        enabled = True if mode == "on" else current.enabled
        changes: dict[str, object] = {}
        if enabled != current.enabled:
            changes["enabled"] = enabled
        if new_inactivity != current.inactivity_hours:
            changes["inactivity_hours"] = new_inactivity
        if new_grace != current.grace_hours:
            changes["grace_hours"] = new_grace
        if not changes:
            await ctx.reply(
                embed=info_embed(
                    "変更はありません",
                    "自動クローズの設定はそのままです。\n" + self._autoclose_summary(current),
                ),
                mention_author=False,
            )
            return
        updated = await ticket_service.update_autoclose_settings(
            self.bot.db,
            guild.id,
            enabled=enabled,
            inactivity_hours=new_inactivity,
            grace_hours=new_grace,
            updated_by=ctx.author.id,
            audit={
                "actor": str(ctx.author),
                "actor_id": ctx.author.id,
                "action": "ticket.autoclose",
                "detail": {"source": "discord"},
            },
        )
        clamped_note = ""
        if hours is not None and hours != new_inactivity:
            clamped_note = (
                f"\n※ 無反応とみなす時間は {ticket_service.AUTOCLOSE_MIN_HOURS}〜"
                f"{ticket_service.AUTOCLOSE_MAX_HOURS} 時間の範囲に丸めました。"
            )
        if grace_hours is not None and grace_hours != new_grace:
            clamped_note += (
                f"\n※ 猶予時間は {ticket_service.AUTOCLOSE_MIN_HOURS}〜"
                f"{ticket_service.AUTOCLOSE_MAX_HOURS} 時間の範囲に丸めました。"
            )
        await ctx.reply(
            embed=success_embed("自動クローズの設定を保存しました", self._autoclose_summary(updated) + clamped_note),
            mention_author=False,
        )
