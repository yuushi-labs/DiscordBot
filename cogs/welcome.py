"""ウェルカムメッセージ（`/welcome`）— 入退室メッセージと自動ロール。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    channel_usable_problem,
    ensure_action,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    member_has_permission,
    parse_role_ids,
    personal_reply,
    reserved_role_problem,
    role_assign_problem,
    role_channel_overwrite_problem,
    role_hierarchy_problem,
    role_is_dangerous,
    success_embed,
    welcome_resume_problem,
)
from services import welcome as welcome_service
from services.guild_settings import get_settings as get_guild_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def welcome_embed(
    settings: welcome_service.WelcomeSettings,
    guild: discord.Guild,
    *,
    body: str,
    title: str | None = None,
    avatar_url: str | None = None,
) -> discord.Embed:
    """実際に投稿するウェルカム Embed（プレビューと本番で同じ見た目にする）。"""
    rendered_title = title or settings.embed_title
    embed = discord.Embed(
        title=rendered_title[:256] or None,
        description=body,
        color=discord.Color(settings.embed_color),
    )
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)
    return embed


def role_hierarchy_warnings(settings: welcome_service.WelcomeSettings, guild: discord.Guild) -> list[str]:
    """自動付与ロールが Bot より上にあるときの警告文を返す（設定画面に出す）。"""
    me = guild.me
    if me is None or not settings.auto_role_ids:
        return []
    warnings: list[str] = []
    for role_id in settings.auto_role_ids:
        role = guild.get_role(role_id)
        if role is None:
            warnings.append(f"• ロール `{role_id}` は削除されています。")
        elif role.position >= me.top_role.position:
            warnings.append(
                f"• {role.mention} は Bot の最上位ロール（`{me.top_role.name}`）以上にあります。"
                "サーバー設定 → ロール で Bot のロールを上へ移動してください。"
            )
        elif role.managed:
            warnings.append(f"• {role.mention} は外部連携のロールなので手動で付与できません。")
    return warnings


def settings_embed(settings: welcome_service.WelcomeSettings, guild: discord.Guild) -> discord.Embed:
    embed = info_embed(
        "ウェルカム設定",
        "入室・退室メッセージと自動ロールの設定です。下のボタンでライブプレビュー・テスト送信・ON/OFF を切り替えられます。",
    )
    channel = guild.get_channel(settings.channel_id) if settings.channel_id else None
    field(embed, "通知チャンネル", channel.mention if channel else "未設定", inline=True)
    field(embed, "状態", "✅ 有効" if settings.enabled else "⏸️ 無効", inline=True)
    field(embed, "Embed タイトル", settings.embed_title, inline=False)
    field(embed, "Embed カラー", f"`#{settings.embed_color:06X}`", inline=True)
    field(
        embed,
        "自動付与ロール",
        " ".join(
            role.mention if (role := guild.get_role(role_id)) else f"`{role_id}`" for role_id in settings.auto_role_ids
        )
        or "なし",
        inline=False,
    )
    warnings = role_hierarchy_warnings(settings, guild)
    if warnings:
        field(embed, "⚠️ 自動付与ロールの設定に問題があります", "\n".join(warnings), inline=False)
    field(embed, "入室メッセージ", settings.join_message, inline=False)
    field(embed, "退室メッセージ", settings.leave_message, inline=False)
    field(
        embed,
        "使えるプレースホルダー",
        "`{user}`（名前） `{mention}`（メンション） `{server}`（サーバー名） `{count}`（メンバー数）",
        inline=False,
    )
    return embed


class WelcomeView(discord.ui.View):
    """ウェルカム設定パネルの永続 View（`cog_load()` で登録する）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

        live: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="プレビュー",
            style=discord.ButtonStyle.primary,
            emoji="👁️",
            custom_id="welcome:live",
            row=0,
        )
        live.callback = self.show_preview  # type: ignore[method-assign]
        self.add_item(live)

        preview: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="テスト送信",
            style=discord.ButtonStyle.secondary,
            emoji="📨",
            custom_id="welcome:preview",
            row=0,
        )
        preview.callback = self.send_preview  # type: ignore[method-assign]
        self.add_item(preview)

        toggle: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="ON / OFF",
            style=discord.ButtonStyle.secondary,
            emoji="🔁",
            custom_id="welcome:toggle",
            row=0,
        )
        toggle.callback = self.toggle_enabled  # type: ignore[method-assign]
        self.add_item(toggle)

    async def show_preview(self, interaction: discord.Interaction) -> None:
        """保存前の見た目を、押した人の情報でエフェメラル表示する（送信はしない）。"""
        if not await ensure_action(interaction, "manage_guild", action_label="設定の確認"):
            return
        if interaction.guild is None:
            return
        settings = await welcome_service.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        text = welcome_service.render(
            settings.join_message,
            user=interaction.user.display_name,
            mention=interaction.user.mention,
            server=interaction.guild.name,
            count=interaction.guild.member_count or len(interaction.guild.members),
        )
        embed = welcome_embed(
            settings,
            interaction.guild,
            body=text,
            title=welcome_service.render(
                settings.embed_title,
                user=interaction.user.display_name,
                mention=interaction.user.mention,
                server=interaction.guild.name,
                count=interaction.guild.member_count or len(interaction.guild.members),
            ),
            avatar_url=interaction.user.display_avatar.url,
        )
        embed.set_footer(text="プレビュー（あなたの情報で表示）— このメッセージは送信されません")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def send_preview(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="設定の変更"):
            return
        if interaction.guild is None:
            return
        settings = await welcome_service.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        channel = interaction.guild.get_channel(settings.channel_id) if settings.channel_id else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("送信できません", "通知チャンネルが未設定か、テキストチャンネルではありません。"),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        text = welcome_service.render(
            settings.join_message,
            user=interaction.user.display_name,
            mention=interaction.user.mention,
            server=interaction.guild.name,
            count=interaction.guild.member_count or len(interaction.guild.members),
        )
        embed = welcome_embed(
            settings,
            interaction.guild,
            body=text,
            title=welcome_service.render(
                settings.embed_title,
                user=interaction.user.display_name,
                mention=interaction.user.mention,
                server=interaction.guild.name,
                count=interaction.guild.member_count or len(interaction.guild.members),
            ),
            avatar_url=interaction.user.display_avatar.url,
        )
        embed.set_footer(text="テスト送信（入室メッセージ）")
        try:
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except discord.HTTPException:
            logger.exception("ウェルカムのテスト送信に失敗しました")
            await interaction.followup.send(
                embed=error_embed("送信できません", "チャンネルの権限を確認してください。"), ephemeral=True
            )
            return
        await interaction.followup.send(
            embed=success_embed("テスト送信しました", f"{channel.mention} に送信しました。"), ephemeral=True
        )

    async def toggle_enabled(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="設定の変更"):
            return
        if interaction.guild is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        current = await welcome_service.get_settings(db, interaction.guild.id)
        # OFF のあいだも自動付与ロールの設定は残る。ON に戻すと参加者へロールを配るため、
        # ロールを管理できる人（かつ対象ロールより上位の人）だけが再開できる。
        problem = (
            welcome_resume_problem(interaction.guild, current.auto_role_ids, interaction.user)
            if not current.enabled and current.auto_role_ids
            else None
        )
        if problem:
            await interaction.response.send_message(embed=error_embed("有効にできません", problem), ephemeral=True)
            return
        approved = list(current.auto_role_ids) if not current.enabled and current.auto_role_ids else []
        try:
            # 反転する瞬間の状態でもう一度確認する（読んでから反転するまでの変化で抜けない）。
            updated, _was_enabled = await welcome_service.toggle_enabled(
                db,
                interaction.guild.id,
                allow_role_resume=problem is None,
                approved_auto_role_ids=approved,
            )
        except ValueError as error:
            # まだ最初の応答をしていないので、`followup` ではなく `response` で返す。
            await interaction.response.send_message(embed=error_embed("有効にできません", str(error)), ephemeral=True)
            return
        await interaction.response.edit_message(embed=settings_embed(updated, interaction.guild))
        body = "ウェルカムを有効にしました。" if updated.enabled else "ウェルカムを無効にしました。"
        if updated.auto_role_ids:
            body += (
                "\n自動付与ロールが設定されているため、参加時のロール付与も再開します。"
                if updated.enabled
                else "\n自動付与ロールが設定されているため、その付与も停止します。"
            )
        await interaction.followup.send(embed=success_embed("設定を変更しました", body), ephemeral=True)


class Welcome(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(WelcomeView())

    @hybrid_group(
        name="welcome",
        description="入室・退室メッセージと自動ロールを設定します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def welcome(self, ctx: commands.Context) -> None:
        settings = await welcome_service.get_settings(self.bot.db, ctx.guild.id)  # type: ignore[union-attr]
        await personal_reply(
            ctx,
            embed=settings_embed(settings, ctx.guild),  # type: ignore[arg-type]
            view=WelcomeView(),
            mention_author=False,
        )

    @group_command(welcome, name="setup", description="ウェルカムの通知先・メッセージ・自動ロールを設定します。")
    @app_commands.describe(
        channel="入退室メッセージを送るチャンネル",
        join_message="入室メッセージ（{user} {mention} {server} {count} が使えます）",
        leave_message="退室メッセージ（同じプレースホルダーが使えます）",
        auto_roles="自動で付けるロール（メンション・ID・名前をカンマかスペース区切り）",
        enabled="設定した瞬間から有効にするか",
        embed_title="Embed のタイトル（{server} などのプレースホルダーが使えます）",
        embed_color="Embed の色（#57F287 のような 16 進数）",
    )
    @commands.has_guild_permissions(manage_guild=True)
    async def setup(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel,
        join_message: str | None = None,
        leave_message: str | None = None,
        auto_roles: str | None = None,
        enabled: bool = True,
        embed_title: str | None = None,
        embed_color: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        if problem := channel_usable_problem(channel, ctx.author):
            await ctx.reply(embed=error_embed("設定できません", problem), mention_author=False)
            return
        me = guild.me
        if me is not None:
            bot_perms = channel.permissions_for(me)
            if not (bot_perms.view_channel and bot_perms.send_messages and bot_perms.embed_links):
                await ctx.reply(
                    embed=error_embed(
                        "設定できません",
                        f"Bot が {channel.mention} に Embed を投稿できません（閲覧・送信・埋め込みリンクの権限を確認してください）。",
                    ),
                    mention_author=False,
                )
                return
        fields: dict[str, Any] = {"channel_id": channel.id, "enabled": enabled}
        if embed_title:
            fields["embed_title"] = embed_title
        if embed_color:
            try:
                welcome_service.parse_color(embed_color)
            except ValueError as error:
                await ctx.reply(embed=error_embed("色を確認してください", str(error)), mention_author=False)
                return
            fields["embed_color"] = embed_color
        if join_message:
            fields["join_message"] = join_message
        if leave_message:
            fields["leave_message"] = leave_message
        if auto_roles is not None:
            roles, missing = parse_role_ids(auto_roles, guild)
            if missing:
                await ctx.reply(
                    embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                    mention_author=False,
                )
                return
            if roles:
                # 自動ロールは「参加した人」に付くため、実行者の階層・危険権限も必ず検証する。
                # サーバー管理だけを持つ人が、自分より上の管理者ロールを自動付与できないようにする。
                if not member_has_permission(ctx.author, "manage_roles"):
                    await ctx.reply(
                        embed=error_embed(
                            "自動ロールを設定できません",
                            "自動ロールを設定するには、あなたに「ロールの管理」権限が必要です。",
                        ),
                        mention_author=False,
                    )
                    return
                me = guild.me
                if me is None or not me.guild_permissions.manage_roles:
                    # 自動ロールを付けるには「ロールの管理」が必要（メッセージだけの設定は通す）。
                    await ctx.reply(
                        embed=error_embed(
                            "自動ロールを設定できません",
                            "Bot に「ロールの管理」権限がありません。権限を付けるか、`auto_roles` を外して設定してください。",
                        ),
                        mention_author=False,
                    )
                    return
                blocked = [
                    f"{role.name}: {reason}"
                    for role in roles
                    if (reason := role_assign_problem(guild, role, actor=ctx.author, allow_dangerous=False))
                ]
                if blocked:
                    await ctx.reply(
                        embed=error_embed(
                            "自動ロールを設定できません",
                            "次のロールは自動付与に使えません（@everyone・外部連携・自分より上のロール・危険な権限を持つロール）。\n"
                            + "\n".join(blocked),
                        ),
                        mention_author=False,
                    )
                    return
            fields["auto_role_ids"] = [role.id for role in roles]
        try:
            settings = await welcome_service.update_settings(self.bot.db, guild.id, **fields)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        embed = settings_embed(settings, guild)
        if settings.auto_role_ids:
            bot_problem = [
                f"• {role.mention}"
                for role_id in settings.auto_role_ids
                if (role := guild.get_role(role_id)) and role_hierarchy_problem(guild, role)
            ]
            if bot_problem:
                # auto_roles を省いた再設定では既存の設定が残るため、付与できない状態を黙って見逃さない。
                field(
                    embed,
                    "⚠️ 自動ロールを付与できません",
                    "次のロールは Bot の権限・階層の関係で付与できません。\n"
                    + "\n".join(bot_problem)
                    + "\nサーバー設定 → ロール で Bot のロールを上へ移動してください。",
                    inline=False,
                )
        await ctx.reply(
            embed=embed,
            view=WelcomeView(),
            mention_author=False,
        )

    @group_command(welcome, name="status", description="現在のウェルカム設定を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def status(self, ctx: commands.Context) -> None:
        settings = await welcome_service.get_settings(self.bot.db, ctx.guild.id)  # type: ignore[union-attr]
        await ctx.reply(
            embed=settings_embed(settings, ctx.guild),  # type: ignore[arg-type]
            view=WelcomeView(),
            mention_author=False,
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self._announce(member, joined=True)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self._announce(member, joined=False)

    async def _announce(self, member: discord.Member, *, joined: bool) -> None:
        guild = member.guild
        try:
            settings = await welcome_service.get_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("ウェルカム設定の取得に失敗しました")
            return
        if not settings.enabled:
            return

        guild_settings = None
        if joined and settings.auto_role_ids:
            # 管理者/Mod・除外・隔離ロールに指定されていないかを、付与の直前に確認する。
            try:
                guild_settings = await get_guild_settings(self.bot.db, guild.id)
            except Exception:
                # 判定できないときは付与しない（fail-closed）。通知・メッセージは続ける。
                logger.exception("ギルド設定を取得できないため、自動ロールの付与を見送ります guild=%s", guild.id)
            for role_id in settings.auto_role_ids if guild_settings is not None else []:
                role = guild.get_role(role_id)
                if role is None:
                    continue
                # 設定後にロールの位置や権限が変わった場合に、管理者ロールを配らないよう直前に再検証する。
                if (problem := role_hierarchy_problem(guild, role)) is not None:
                    logger.warning(
                        "自動ロールを付与できませんでした: guild=%s role=%s（%s）", guild.id, role_id, problem
                    )
                    continue
                if role_is_dangerous(role):
                    logger.warning("危険な権限を持つ自動ロールをスキップしました: guild=%s role=%s", guild.id, role_id)
                    continue
                if role_channel_overwrite_problem(guild, role) is not None:
                    # ロール全体の権限が安全でも、チャンネル上書きで非公開チャンネルを覗けるなど
                    # 設定後に権限が上がった場合は付与しない（付与直前の再検証）。
                    logger.warning(
                        "チャンネル権限の上書きが危険な自動ロールをスキップしました: guild=%s role=%s",
                        guild.id,
                        role_id,
                    )
                    continue
                if guild_settings is not None and reserved_role_problem(role, guild_settings):
                    # パネル同様、設定後に管理者/除外/隔離ロールへ変わった場合は配らない。
                    logger.warning(
                        "管理者/除外/隔離ロールを自動付与しないためスキップしました: guild=%s role=%s",
                        guild.id,
                        role_id,
                    )
                    continue
                try:
                    await member.add_roles(role, reason="自動付与ロール（ウェルカム設定）")
                except discord.Forbidden:
                    logger.warning("自動ロールを付与できませんでした: guild=%s role=%s", guild.id, role_id)
                except discord.HTTPException:
                    logger.exception("自動ロールの付与に失敗しました: role=%s", role_id)

        channel = guild.get_channel(settings.channel_id) if settings.channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return
        template = settings.join_message if joined else settings.leave_message
        text = welcome_service.render(
            template,
            user=member.display_name,
            mention=member.mention,
            server=guild.name,
            count=guild.member_count or len(guild.members),
        )
        embed = welcome_embed(
            settings,
            guild,
            body=text,
            title=welcome_service.render(
                settings.embed_title,
                user=member.display_name,
                mention=member.mention,
                server=guild.name,
                count=guild.member_count or len(guild.members),
            ),
            avatar_url=member.display_avatar.url,
        )
        try:
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=joined),
            )
        except discord.HTTPException:
            logger.warning("ウェルカムメッセージを送信できませんでした: guild=%s channel=%s", guild.id, channel.id)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Welcome(bot))
