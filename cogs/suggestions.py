"""匿名意見箱 / 目安箱（`/suggest`）— 投票・承認ステータス・自動スレッド対応。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed, info_embed, success_embed, warning_embed
from services import suggestions as suggest_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

STATUS_CHOICES = [
    app_commands.Choice(name="🟡 受付中", value=suggest_service.STATUS_OPEN),
    app_commands.Choice(name="🔵 検討中", value=suggest_service.STATUS_CONSIDERING),
    app_commands.Choice(name="🟢 承認", value=suggest_service.STATUS_APPROVED),
    app_commands.Choice(name="🔴 見送り", value=suggest_service.STATUS_DENIED),
    app_commands.Choice(name="🎉 実装済み", value=suggest_service.STATUS_IMPLEMENTED),
]


def suggestion_embed(
    item: suggest_service.Suggestion,
    *,
    up_count: int = 0,
    down_count: int = 0,
    anonymous: bool = True,
) -> discord.Embed:
    """目安箱投稿の Embed を組み立てる（匿名時は投稿者情報を一切含めない）。"""
    label = suggest_service.STATUS_LABELS.get(item.status, item.status)
    color = suggest_service.STATUS_COLORS.get(item.status, 0xF5B942)
    embed = discord.Embed(
        title=f"📝 意見 #{item.id}",
        description=item.content,
        color=color,
    )
    score = up_count - down_count
    embed.add_field(name="ステータス", value=label, inline=True)
    embed.add_field(name="投票", value=f"👍 {up_count} / 👎 {down_count}（差 {score:+d}）", inline=True)
    if not anonymous:
        embed.add_field(name="投稿者", value=f"<@{item.author_id}>", inline=True)
    if item.staff_note:
        note_header = f"運営メモ（<@{item.staff_id}>）" if item.staff_id else "運営メモ"
        embed.add_field(name=note_header, value=item.staff_note, inline=False)
    embed.set_footer(text="匿名目安箱・ボタンで投票できます" if anonymous else "目安箱・ボタンで投票できます")
    return embed


async def _send_log(
    client: DiscordBot,
    settings: suggest_service.SuggestionSettings,
    embed: discord.Embed,
) -> None:
    if not settings.log_channel_id:
        return
    ch = client.get_channel(settings.log_channel_id)
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("目安箱ログチャンネルへ送信できませんでした: %s", settings.log_channel_id)


async def submit_suggestion(
    interaction: discord.Interaction[Any],
    client: DiscordBot,
    content: str,
) -> None:
    """スラッシュコマンドとモーダルの共通投稿処理。"""
    if interaction.guild is None:
        await interaction.response.send_message(
            embed=error_embed("サーバー内でのみ利用できます", "DM からは意見を送れません。"),
            ephemeral=True,
        )
        return
    db = client.db
    settings = await suggest_service.get_settings(db, interaction.guild.id)
    if settings is None or settings.channel_id is None:
        await interaction.response.send_message(
            embed=warning_embed(
                "目安箱がまだ設定されていません",
                "管理者が `/suggest setup` で投稿先チャンネルを設定すると利用できます。",
            ),
            ephemeral=True,
        )
        return

    wait = await suggest_service.remaining_cooldown(
        db,
        interaction.guild.id,
        interaction.user.id,
        settings.cooldown_seconds,
    )
    if wait > 0:
        await interaction.response.send_message(
            embed=warning_embed(
                "連投クールダウン中です",
                f"あと **{wait} 秒** おいてからもう一度送ってください。",
            ),
            ephemeral=True,
        )
        return

    target = interaction.guild.get_channel(settings.channel_id)
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message(
            embed=error_embed(
                "投稿先チャンネルが見つかりません",
                "管理者が `/suggest setup` でチャンネルを再設定してください。",
            ),
            ephemeral=True,
        )
        return

    try:
        item = await suggest_service.create_suggestion(db, interaction.guild.id, interaction.user.id, content)
    except ValueError as exc:
        await interaction.response.send_message(
            embed=error_embed("投稿できませんでした", str(exc)),
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)
    embed = suggestion_embed(item, up_count=0, down_count=0, anonymous=settings.anonymous)
    view = SuggestionVoteView()
    try:
        posted = await target.send(embed=embed, view=view)
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("目安箱チャンネルへ送信できませんでした: %s", target.id)
        await interaction.followup.send(
            embed=error_embed("送信に失敗しました", f"{target.mention} への投稿権限を確認してください。"),
            ephemeral=True,
        )
        return

    thread_id: int | None = None
    if settings.auto_thread:
        try:
            thread = await posted.create_thread(name=f"意見 #{item.id} の議論", auto_archive_duration=1440)
            thread_id = thread.id
        except (discord.Forbidden, discord.HTTPException):
            logger.info("目安箱スレッドの作成をスキップしました: message=%s", posted.id)

    await suggest_service.attach_message(db, item.id, channel_id=target.id, message_id=posted.id, thread_id=thread_id)
    await _send_log(
        client,
        settings,
        info_embed(
            f"📝 新しい意見 #{item.id}",
            f"投稿先: {posted.jump_url}\n本文:\n{item.content}",
        ),
    )
    anon_note = "（投稿者名は公開されません）" if settings.anonymous else ""
    await interaction.followup.send(
        embed=success_embed(
            f"意見 #{item.id} を投稿しました",
            f"{posted.jump_url} に掲載しました{anon_note}。",
        ),
        ephemeral=True,
    )


class SuggestionModal(discord.ui.Modal, title="📝 目安箱に意見を送る"):
    body: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="ご意見・アイデア",
        placeholder="サーバーの改善案や要望を書いてください（匿名設定時は公開されません）",
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=suggest_service.MAX_CONTENT_LENGTH,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        client: DiscordBot = interaction.client
        await submit_suggestion(interaction, client, str(self.body.value))


class SuggestionPanelView(discord.ui.View):
    """常設パネル上の「意見を送る」ボタン（再起動後も動作）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="意見を送る",
        emoji="📝",
        style=discord.ButtonStyle.primary,
        custom_id="moriq:suggest:open",
    )
    async def open_modal(self, interaction: discord.Interaction[Any], button: discord.ui.Button[Any]) -> None:
        del button
        await interaction.response.send_modal(SuggestionModal())


class SuggestionVoteView(discord.ui.View):
    """目安箱の各投稿に付ける賛成・反対ボタン（再起動後も動作）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _handle_vote(self, interaction: discord.Interaction[Any], vote: int) -> None:
        if interaction.message is None or interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("投票できませんでした", "メッセージ情報を取得できませんでした。"),
                ephemeral=True,
            )
            return
        client: DiscordBot = interaction.client
        db = client.db
        item = await suggest_service.get_by_message(db, interaction.message.id)
        if item is None:
            await interaction.response.send_message(
                embed=error_embed("意見が見つかりません", "この投稿は DB に登録されていません。"),
                ephemeral=True,
            )
            return
        settings = await suggest_service.get_settings(db, interaction.guild.id)
        anonymous = settings.anonymous if settings is not None else True
        up_count, down_count, new_vote = await suggest_service.toggle_vote(db, item.id, interaction.user.id, vote)
        await interaction.message.edit(
            embed=suggestion_embed(item, up_count=up_count, down_count=down_count, anonymous=anonymous),
            view=self,
        )
        if new_vote == 1:
            msg = f"意見 #{item.id} に 👍 賛成しました。"
        elif new_vote == -1:
            msg = f"意見 #{item.id} に 👎 反対しました。"
        else:
            msg = f"意見 #{item.id} の投票を取り消しました。"
        await interaction.response.send_message(embed=info_embed("投票を更新しました", msg), ephemeral=True)

    @discord.ui.button(
        label="賛成",
        emoji="👍",
        style=discord.ButtonStyle.success,
        custom_id="moriq:suggest:up",
    )
    async def upvote(self, interaction: discord.Interaction[Any], button: discord.ui.Button[Any]) -> None:
        del button
        await self._handle_vote(interaction, 1)

    @discord.ui.button(
        label="反対",
        emoji="👎",
        style=discord.ButtonStyle.secondary,
        custom_id="moriq:suggest:down",
    )
    async def downvote(self, interaction: discord.Interaction[Any], button: discord.ui.Button[Any]) -> None:
        del button
        await self._handle_vote(interaction, -1)


PREFIX_ONLY_NOTICE = (
    "プライバシー保護のため、`/suggest` はスラッシュコマンド専用です。送信された内容は保存・投稿されていません。"
)
PREFIX_DELETE_FAILED_NOTE = "メッセージを削除できなかったため、お手数ですがご自身で削除してください。"


async def reject_prefix_suggest(ctx: commands.Context[Any]) -> None:
    """プレフィックスで `.suggest` が実行されたときの案内（入力本文は一切エコーしない）。"""
    deleted = True
    message = getattr(ctx, "message", None)
    if message is not None:
        try:
            await message.delete()
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            deleted = False
            logger.info(
                "プレフィックス suggest のメッセージを削除できませんでした: channel=%s",
                getattr(ctx.channel, "id", None),
            )
    lines = [f"{ctx.author.mention} {PREFIX_ONLY_NOTICE}"]
    if not deleted:
        lines.append(PREFIX_DELETE_FAILED_NOTE)
    try:
        await ctx.channel.send(
            "\n".join(lines),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )
    except (discord.Forbidden, discord.HTTPException):
        logger.warning(
            "プレフィックス suggest の案内を送信できませんでした: channel=%s",
            getattr(ctx.channel, "id", None),
        )


class _SuggestGroup(commands.HybridGroup[Any, ..., None]):
    """`suggest` のグループ。プレフィックス実行だけをここで遮断し、スラッシュはそのまま通す。"""

    async def invoke(self, ctx: commands.Context[Any], /) -> None:
        if ctx.interaction is None:
            await reject_prefix_suggest(ctx)
            return
        await super().invoke(ctx)


def _guarded_hybrid_group(**attrs: Any) -> Any:
    """プレフィックス遮断つきの HybridGroup を作るデコレータ（型付けは Any に任せる）。"""

    def decorator(func: Any) -> Any:
        return _SuggestGroup(func, **attrs)

    return decorator


class _SuggestSubcommand(commands.HybridCommand[Any, ..., None]):
    """`suggest` の各サブコマンド。引数解析より前にプレフィックス実行を遮断する。

    `Command.invoke` は `prepare` → `_parse_arguments` → コールバックの順で動くため、
    コールバック内の `interaction is None` ガードだけでは `.suggest send`（引数なし）や
    `.suggest status abc 秘密メモ`（型変換エラー）、`.suggest setup 存在しないチャンネル`
    （Converter エラー）が解析段階で `on_command_error` へ流れてしまう。
    サブコマンド自身の `invoke` 冒頭で先に止めて、削除＋スラッシュ専用案内へ倒す。
    """

    async def invoke(self, ctx: commands.Context[Any], /) -> None:
        if ctx.interaction is None:
            await reject_prefix_suggest(ctx)
            return
        await super().invoke(ctx)


def _guarded_subcommand(group: commands.HybridGroup[Any, ..., Any], name: str, *, description: str) -> Any:
    """プレフィックス遮断つきの HybridCommand サブコマンドをグループに登録するデコレータ。"""

    def decorator(func: Any) -> Any:
        command = _SuggestSubcommand(func, name=name, description=description, parent=group)
        group.add_command(command)
        return command

    return decorator


class Suggestions(commands.Cog):
    """匿名目安箱の Cog。

    スラッシュコマンド（`/suggest ...`）だけを実際に受け付け、プレフィックス（`.!suggest ...`）で
    実行されたときはメッセージを削除してスラッシュ専用の案内だけを返す（入力本文は保存・エコーしない）。
    """

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(SuggestionPanelView())
        self.bot.add_view(SuggestionVoteView())

    @_guarded_hybrid_group(name="suggest", description="匿名意見箱・目安箱を管理・利用します")
    async def suggest(self, ctx: commands.Context[Any]) -> None:
        # プレフィックス実行は `_SuggestGroup.invoke` で先に遮断する（ここは保険）。
        await reject_prefix_suggest(ctx)

    @_guarded_subcommand(suggest, name="setup", description="目安箱の投稿先・匿名設定・自動スレッドを設定します")
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        channel="意見が投稿されるチャンネル",
        log_channel="運営向けの受付・ステータス更新ログ送信先（省略可）",
        auto_thread="投稿ごとに議論スレッドを自動作成する（既定: はい）",
        anonymous="投稿者名を公開しない匿名モードにする（既定: はい）",
        cooldown_seconds="同じユーザーの連投クールダウン秒数（0〜86400、既定: 60）",
    )
    async def setup_cmd(
        self,
        ctx: commands.Context[Any],
        channel: discord.TextChannel,
        log_channel: discord.TextChannel | None = None,
        auto_thread: bool = True,
        anonymous: bool = True,
        cooldown_seconds: app_commands.Range[int, 0, suggest_service.MAX_COOLDOWN_SECONDS] = 60,
    ) -> None:
        interaction = ctx.interaction
        if interaction is None:
            await reject_prefix_suggest(ctx)
            return
        assert interaction.guild is not None
        db = self.bot.db
        saved = await suggest_service.save_settings(
            db,
            interaction.guild.id,
            channel_id=channel.id,
            log_channel_id=log_channel.id if log_channel else None,
            auto_thread=auto_thread,
            anonymous=anonymous,
            cooldown_seconds=int(cooldown_seconds),
        )
        lines = [
            f"投稿先: {channel.mention}",
            f"ログ先: {log_channel.mention if log_channel else '未設定'}",
            f"自動スレッド: {'オン' if saved.auto_thread else 'オフ'}",
            f"匿名モード: {'オン' if saved.anonymous else 'オフ'}",
            f"クールダウン: {saved.cooldown_seconds} 秒",
        ]
        await interaction.response.send_message(
            embed=success_embed("目安箱を設定しました", "\n".join(lines)),
            ephemeral=True,
        )

    @_guarded_subcommand(suggest, name="panel", description="「意見を送る」ボタン付きの目安箱パネルを設置します")
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(channel="パネルを置くチャンネル（省略時は現在のチャンネル）")
    async def panel_cmd(
        self,
        ctx: commands.Context[Any],
        channel: discord.TextChannel | None = None,
    ) -> None:
        interaction = ctx.interaction
        if interaction is None:
            await reject_prefix_suggest(ctx)
            return
        assert interaction.guild is not None
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("設置できません", "テキストチャンネルを指定してください。"),
                ephemeral=True,
            )
            return
        db = self.bot.db
        settings = await suggest_service.get_settings(db, interaction.guild.id)
        anon_line = (
            "投稿者名は公開されません（匿名モード）。"
            if settings is None or settings.anonymous
            else "投稿者名が Embed に表示されます。"
        )
        embed = discord.Embed(
            title="📝 目安箱・ご意見ボックス",
            description=f"サーバーの改善案や要望を気軽に送ってください！\n{anon_line}",
            color=0xF5B942,
        )
        await target.send(embed=embed, view=SuggestionPanelView())
        await interaction.response.send_message(
            embed=success_embed("パネルを設置しました", f"{target.mention} に目安箱パネルを送信しました。"),
            ephemeral=True,
        )

    @_guarded_subcommand(suggest, name="send", description="目安箱に意見・アイデアを送ります")
    @commands.guild_only()
    @app_commands.describe(content="送る内容（1000文字以内）")
    async def send_cmd(self, ctx: commands.Context[Any], content: str) -> None:
        interaction = ctx.interaction
        if interaction is None:
            await reject_prefix_suggest(ctx)
            return
        await submit_suggestion(interaction, self.bot, content)

    @_guarded_subcommand(suggest, name="status", description="意見のステータスと運営メモを更新します")
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(status=STATUS_CHOICES)
    @app_commands.describe(
        suggestion_id="意見の番号（例: 1）",
        status="新しいステータス",
        note="運営メモ（省略可・400文字以内）",
    )
    async def status_cmd(
        self,
        ctx: commands.Context[Any],
        suggestion_id: app_commands.Range[int, 1, 10**9],
        status: app_commands.Choice[str],
        note: str | None = None,
    ) -> None:
        interaction = ctx.interaction
        if interaction is None:
            await reject_prefix_suggest(ctx)
            return
        assert interaction.guild is not None
        db = self.bot.db
        try:
            updated = await suggest_service.update_status(
                db,
                interaction.guild.id,
                int(suggestion_id),
                status=status.value,
                staff_id=interaction.user.id,
                note=note,
            )
        except ValueError as exc:
            await interaction.response.send_message(
                embed=error_embed("更新できませんでした", str(exc)),
                ephemeral=True,
            )
            return
        if updated is None:
            await interaction.response.send_message(
                embed=error_embed("見つかりませんでした", f"意見 #{suggestion_id} は存在しません。"),
                ephemeral=True,
            )
            return

        settings = await suggest_service.get_settings(db, interaction.guild.id)
        anonymous = settings.anonymous if settings is not None else True
        up_count, down_count = await suggest_service.vote_counts(db, updated.id)
        if updated.channel_id and updated.message_id:
            ch = interaction.guild.get_channel(updated.channel_id)
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(updated.message_id)
                    await msg.edit(
                        embed=suggestion_embed(
                            updated,
                            up_count=up_count,
                            down_count=down_count,
                            anonymous=anonymous,
                        ),
                        view=SuggestionVoteView(),
                    )
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.info("目安箱メッセージの更新をスキップしました: %s", updated.message_id)

        if settings is not None:
            await _send_log(
                self.bot,
                settings,
                info_embed(
                    f"📌 意見 #{updated.id} を更新",
                    f"状態: {status.name}\n担当: {interaction.user.mention}\nメモ: {updated.staff_note or 'なし'}",
                ),
            )
        await interaction.response.send_message(
            embed=success_embed(f"意見 #{updated.id} を更新しました", f"新しいステータス: **{status.name}**"),
            ephemeral=True,
        )

    @_guarded_subcommand(suggest, name="list", description="スコア順の意見一覧を表示します")
    @commands.guild_only()
    @app_commands.choices(status=STATUS_CHOICES)
    @app_commands.describe(status="特定のステータスで絞り込み（省略可）")
    async def list_cmd(
        self,
        ctx: commands.Context[Any],
        status: app_commands.Choice[str] | None = None,
    ) -> None:
        interaction = ctx.interaction
        if interaction is None:
            await reject_prefix_suggest(ctx)
            return
        assert interaction.guild is not None
        db = self.bot.db
        rows = await suggest_service.list_suggestions(
            db,
            interaction.guild.id,
            status=status.value if status else None,
            limit=10,
        )
        if not rows:
            await interaction.response.send_message(
                embed=info_embed("意見はまだありません", "`/suggest send` やパネルから投稿できます。"),
                ephemeral=True,
            )
            return
        lines = []
        for item, up_c, down_c in rows:
            label = suggest_service.STATUS_LABELS.get(item.status, item.status)
            snippet = item.content.replace("\n", " ")
            if len(snippet) > 55:
                snippet = snippet[:54] + "…"
            lines.append(f"**#{item.id}** [{label}] 👍{up_c} / 👎{down_c} — {snippet}")
        title = f"📝 意見一覧（{status.name}）" if status else "📝 意見一覧（上位 10 件）"
        await interaction.response.send_message(
            embed=info_embed(title, "\n".join(lines)),
            ephemeral=True,
        )


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Suggestions(bot))
