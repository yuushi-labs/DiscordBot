"""認証パネル（`/verify`）— ボタン／計算問題で認証ロールを付与するパネル。

サーバーに「✅ 認証する」ボタン付きの Embed を 1 枚投稿し、押した人に認証済みロールを
付けます（任意で未認証ロールを外します）。荒らし・セルフボット対策として、ワンクリックの
ほかに「計算問題に正解したら認証」を選べます。ただし `button` 方式は「押すだけで通る
簡易ゲート」であり、本格的な荒らし対策には計算問題か他の検証を併用する前提です
（Web 画面と `SPEC.md` にも明記）。

- ボタンと計算問題の Modal は `timeout=None` ＋ 固定 `custom_id` で登録し、再起動後も反応する。
- ロールを付ける前に、危険な権限・Bot のロール階層・チャンネル権限の上書き・予約ロールとの
  重なりを **保存時と付与時の両方** で検証し、判断できないときは付与しない（fail-closed）。
- 認証の成功・拒否は詳細監査ログ（`logging`）に記録する。
- 設定は `services/verify.py` に保存し、Web ダッシュボード（`/guilds/<id>/verify`）と同じ
  設定を共有する。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    channel_overwrite_entries,
    channel_usable_problem,
    error_embed,
    field,
    info_embed,
    reserved_role_problem,
    role_assign_problem,
    success_embed,
    warning_embed,
)
from services import guild_settings, role_conflicts, role_validation
from services import logging as audit_service
from services import verify as verify_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 計算問題の Modal の見出し（Discord の上限は 45 文字）。
MODAL_TITLE = "認証 — 計算問題"
# 付与結果（`grant()` の戻り値の 1 つ目）。
GRANT_OK = "ok"
GRANT_ALREADY = "already"
GRANT_ERROR = "error"


def panel_embed(settings: verify_service.VerifySettings) -> discord.Embed:
    """パネル本体の Embed（タイトル・説明・認証方式は保存済みの設定）。"""
    title, description = verify_service.panel_text(settings)
    embed = info_embed(_clip(title, 256), _clip(description, 4000))
    embed.add_field(
        name="認証方法",
        value=verify_service.MODE_LABELS.get(settings.mode, settings.mode),
        inline=False,
    )
    embed.add_field(
        name="使い方",
        value=(
            "1. 下の「✅ 認証する」を押す\n2. 出てきた計算問題に答える\n3. 正解すると認証が完了します"
            if settings.mode == "math"
            else "下の「✅ 認証する」を押すと認証が完了します。"
        ),
        inline=False,
    )
    embed.set_footer(text="Moriq 認証パネル")
    return embed


def private_channel_grants(guild: discord.Guild, role: discord.Role) -> list[str]:
    """そのロールが上書きで閲覧できる「非公開チャンネル」の名前（設定時の注意表示）。"""
    entries = channel_overwrite_entries(guild).get(role.id) or {}
    names = {channel.id: channel.name for channel in guild.channels if hasattr(channel, "name")}
    found: list[str] = []
    for channel_id, (allow, is_private) in sorted(entries.items()):
        if is_private and allow & role_validation.VIEW_CHANNEL:
            found.append(f"#{names[channel_id]}" if channel_id in names else f"`{channel_id}`")
    return found


async def fresh_member(guild: discord.Guild, user: discord.abc.User) -> discord.Member | None:
    """操作する人の「今の」ギルドメンバーを返す（取れなければ `None` ＝ fail-closed）。"""
    member = guild.get_member(user.id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user.id)
    except discord.HTTPException:
        return None


class VerifyPanelView(discord.ui.View):
    """認証パネルの永続ボタン（再起動しても反応する）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="✅ 認証する", style=discord.ButtonStyle.success, custom_id="verify:panel:start")
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = interaction.client.get_cog("Verify")
        if not isinstance(cog, Verify):
            await interaction.response.send_message(
                embed=error_embed(
                    "認証できません", "認証の機能が読み込まれていません。時間をおいてもう一度お試しください。"
                ),
                ephemeral=True,
            )
            return
        await cog.handle_panel_press(interaction)


class MathVerifyModal(discord.ui.Modal):
    """計算問題の入力フォーム（固定 `custom_id` で再起動後も受け付ける）。

    出題は DB（`verify_challenges`）に保存しているため、Bot が再起動して登録済みの
    このインスタンスが受け取っても、押した人の最新の問題で照合できる。
    """

    def __init__(self, question: str) -> None:
        super().__init__(title=MODAL_TITLE, timeout=None, custom_id="verify:math:answer")
        self.answer_input = discord.ui.TextInput(
            label=_clip(question, 45),
            placeholder="答えを半角数字で入力してください",
            max_length=verify_service.MAX_ANSWER_LENGTH,
            required=True,
            custom_id="verify:math:input",
        )
        self.add_item(self.answer_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Verify")
        if not isinstance(cog, Verify):
            await interaction.response.send_message(
                embed=error_embed(
                    "認証できません", "認証の機能が読み込まれていません。時間をおいてもう一度お試しください。"
                ),
                ephemeral=True,
            )
            return
        await cog.handle_math_submit(interaction, str(self.answer_input.value))


class Verify(commands.Cog):
    """認証パネルの設置・設定・認証処理。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # パネルの投稿・更新を直列化する（連打で 2 枚投稿しない）。
        self._publish_lock = asyncio.Lock()
        # 同じ人の付与を直列化する（連打で二重付与・二重ログを起こさない）。
        self._grant_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._grant_lock_users: dict[tuple[int, int], int] = {}

    @asynccontextmanager
    async def _user_grant_lock(self, guild_id: int, user_id: int) -> AsyncIterator[None]:
        """`(ギルド, ユーザー)` 単位のロック（使い終わったら辞書から外す）。"""
        key = (int(guild_id), int(user_id))
        lock = self._grant_locks.setdefault(key, asyncio.Lock())
        self._grant_lock_users[key] = self._grant_lock_users.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self._grant_lock_users[key] -= 1
            if self._grant_lock_users[key] <= 0:
                self._grant_lock_users.pop(key, None)
                self._grant_locks.pop(key, None)

    async def cog_load(self) -> None:
        self.bot.add_view(VerifyPanelView())
        # 計算問題の Modal も固定 custom_id で登録し、再起動後も提出を受け付ける。
        self.bot.add_view(MathVerifyModal(question="計算問題"))

    # ------------------------------------------------------------------ commands
    @commands.hybrid_group(
        name="verify",
        description="認証パネル（ボタン／計算問題でロールを付与）の設置・設定を行います。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def verify(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "認証パネルの使い方",
                "`/verify setup` でパネルを設置します（認証済みロールを指定してください）。\n"
                "`/verify status` で現在の設定、`/verify publish` で投稿し直し、"
                "`/verify disable` で一時停止、`/verify delete` でパネルを削除できます。\n\n"
                "ワンクリック方式（`button`）は押すだけで通る簡易的なゲートです。"
                "荒らし・セルフボット対策を強めるなら `mode:math`（計算問題）を使ってください。",
            ),
            mention_author=False,
        )

    @verify.command(name="setup", description="認証パネルを設置（すでにあれば同じメッセージを更新）します。")
    @app_commands.describe(
        verified_role="認証に成功した人へ付けるロール（必須・危険な権限を持つロールは不可）",
        unverified_role="認証に成功した人から外すロール（任意。未認証ロールを運用している場合）",
        channel="パネルを投稿するテキストチャンネル（省略すると実行したチャンネル）",
        mode="認証方式: `button`（ワンクリック・簡易）か `math`（計算問題）。省略すると `button`",
        title="パネルのタイトル（省略すると既定の「サーバー認証」）",
        description="パネルの説明文（省略すると方式に合わせた既定の案内文）",
    )
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def setup(
        self,
        ctx: commands.Context,
        verified_role: discord.Role | None = None,
        unverified_role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
        mode: str = "button",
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
        if verified_role is None:
            await ctx.reply(
                embed=error_embed(
                    "設置できません",
                    "認証済みロールを指定してください（例: `/verify setup verified_role:@Member`）。",
                ),
                mention_author=False,
            )
            return
        problem = await self.setup_problem(
            guild,
            verified_role=verified_role,
            unverified_role=unverified_role,
            channel=target,
            mode=mode,
            title=title,
            description=description,
            actor=ctx.author,
        )
        if problem:
            await ctx.reply(embed=error_embed("設置できません", problem), mention_author=False)
            return
        try:
            settings = await verify_service.save_settings(
                self.bot.db,
                guild.id,
                mode=mode,
                verified_role_id=verified_role.id,
                unverified_role_id=unverified_role.id if unverified_role is not None else None,
                channel_id=target.id,
                title=title,
                description=description,
                enabled=True,
                updated_by=ctx.author.id,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        publish_problem = await self.publish_panel(guild, target, settings)
        if publish_problem:
            await ctx.reply(embed=error_embed("設置できません", publish_problem), mention_author=False)
            return
        refreshed = await verify_service.get_settings(self.bot.db, guild.id)
        embed = success_embed("認証パネルを設置しました", f"{target.mention} に投稿しました。")
        field(embed, "認証済みロール", verified_role.mention, inline=True)
        field(embed, "認証方式", verify_service.MODE_LABELS.get(settings.mode, settings.mode), inline=True)
        field(
            embed,
            "未認証ロール",
            unverified_role.mention if unverified_role is not None else "指定なし",
            inline=True,
        )
        field(
            embed,
            "あとから変える",
            "`/verify setup` をもう一度実行すると、同じパネルを更新します"
            "（`/verify status` で状態、`/verify disable` で一時停止）。",
            inline=False,
        )
        if not refreshed.enabled:
            field(embed, "⚠️ 注意", "パネルは投稿していますが、認証は停止中です。", inline=False)
        warnings = await self.setup_warnings(guild, settings)
        if warnings:
            field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    @verify.command(name="status", description="認証パネルの現在の設定と、動かない原因を表示します。")
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        embed = await self.status_embed(guild, settings)
        await ctx.reply(embed=embed, mention_author=False)

    @verify.command(name="publish", description="保存済みの設定で認証パネルを投稿し直します。")
    @app_commands.describe(channel="パネルを投稿するテキストチャンネル（省略すると保存済みのチャンネル）")
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def publish(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        if not settings.configured:
            await ctx.reply(
                embed=error_embed("投稿できません", "先に `/verify setup` で認証済みロールを設定してください。"),
                mention_author=False,
            )
            return
        target = channel or (guild.get_channel(settings.channel_id) if settings.channel_id else None) or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("投稿できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        problem = await self.publish_panel(guild, target, settings)
        if problem:
            await ctx.reply(embed=error_embed("投稿できません", problem), mention_author=False)
            return
        refreshed = await verify_service.get_settings(self.bot.db, guild.id)
        embed = success_embed("認証パネルを投稿しました", f"{target.mention} に投稿しました。")
        if refreshed.message_id is not None:
            field(embed, "メッセージ ID", f"`{refreshed.message_id}`", inline=True)
        await ctx.reply(embed=embed, mention_author=False)

    @verify.command(name="enable", description="認証パネルを有効にします（ボタンが反応する状態に戻します）。")
    @commands.has_guild_permissions(manage_roles=True)
    async def enable(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await verify_service.set_enabled(self.bot.db, guild.id, True, updated_by=ctx.author.id)
        if settings is None:
            await ctx.reply(
                embed=error_embed("変更できません", "先に `/verify setup` で認証パネルを設置してください。"),
                mention_author=False,
            )
            return
        embed = success_embed("認証を有効にしました", "パネルの「✅ 認証する」が押せるようになりました。")
        if not settings.posted:
            field(
                embed, "⚠️ 注意", "パネルがまだ投稿されていません。`/verify publish` で投稿してください。", inline=False
            )
        await ctx.reply(embed=embed, mention_author=False)

    @verify.command(name="disable", description="認証パネルを一時停止します（パネルは残し、押しても反応しません）。")
    @commands.has_guild_permissions(manage_roles=True)
    async def disable(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await verify_service.set_enabled(self.bot.db, guild.id, False, updated_by=ctx.author.id)
        if settings is None:
            await ctx.reply(
                embed=error_embed("変更できません", "認証パネルが設置されていません。"), mention_author=False
            )
            return
        await verify_service.clear_guild_challenges(self.bot.db, guild.id)
        await ctx.reply(
            embed=warning_embed(
                "認証を一時停止しました",
                "パネルは残りますが、ボタンを押しても「現在停止しています」と表示されます。"
                "再開するときは `/verify enable` を実行してください。",
            ),
            mention_author=False,
        )

    @verify.command(name="delete", description="認証パネルを削除します（投稿したメッセージも消します）。")
    @commands.has_guild_permissions(manage_roles=True)
    async def delete(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        if not settings.posted and not settings.configured:
            await ctx.reply(
                embed=error_embed("削除できません", "認証パネルが設置されていません。"), mention_author=False
            )
            return
        problem = await self.remove_panel(guild, settings)
        embed = success_embed(
            "認証パネルを削除しました",
            "投稿したパネルを消し、認証を停止しました。ロールの設定は残しているので、"
            "`/verify setup` でいつでも設置し直せます。",
        )
        if problem:
            embed = warning_embed(
                "登録は削除しましたが、パネルのメッセージを消せませんでした",
                f"{problem}\nDiscord 上に残ったパネルのボタンは反応しません（古いパネルとして案内します）。",
            )
        await ctx.reply(embed=embed, mention_author=False)

    # ------------------------------------------------------------------ helpers
    async def setup_problem(
        self,
        guild: discord.Guild,
        *,
        verified_role: discord.Role,
        unverified_role: discord.Role | None,
        channel: discord.TextChannel,
        mode: str,
        title: str | None,
        description: str | None,
        actor: discord.abc.User | discord.Member | None,
    ) -> str | None:
        """`/verify setup` で共有する検証（できない理由を返す）。

        危険な権限（管理者・モデレーション系）を持つロール、Bot の最上位ロール以上にある
        ロール、`@everyone`・外部連携（`managed`）のロールは、押した人全員に配ることになる
        ため保存を拒否する。Web の保存（`web/app.py`）でも同じ `services/role_validation` で
        検証し、付与の直前にもう一度確かめる。
        """
        problems: list[str] = []
        if actor is not None and (problem := channel_usable_problem(channel, actor)):
            problems.append(problem)
        me = guild.me
        if me is None:
            return "Bot のメンバー情報を取得できませんでした。時間をおいてやり直してください。"
        if problem := channel_usable_problem(channel, me):
            problems.append(f"Bot がこのチャンネルに投稿できません。\n{problem}")
        settings_row = await guild_settings.get_settings(self.bot.db, guild.id)
        # 認証済みロールは「非公開チャンネルを見せる」のが目的なので、閲覧の上書きは許可する
        # （危険な権限の上書きは許可しない）。設定画面と status で対象チャンネルを注意表示する。
        if problem := role_assign_problem(guild, verified_role, actor=actor, allow_private_channels=True):
            problems.append(f"認証済みロール: {problem}")
        if problem := reserved_role_problem(verified_role, settings_row):
            problems.append(f"認証済みロール: {problem}")
        if unverified_role is not None:
            if unverified_role.id == verified_role.id:
                problems.append("認証済みロールと未認証ロールに同じロールは指定できません。")
            if unverified_role.id == settings_row.quarantine_role_id:
                problems.append("未認証ロールに隔離ロールは指定できません（認証で隔離が解除されてしまうため）。")
            if unverified_role.position >= me.top_role.position:
                problems.append(
                    f"未認証ロール `{unverified_role.name}` が Bot の最上位ロールより上にあるため、"
                    "認証時に外せません。サーバー設定 → ロール で Bot のロールを上へ移動してください。"
                )
            if problem := reserved_role_problem(unverified_role, settings_row):
                problems.append(f"未認証ロール: {problem}")
        try:
            verify_service.validate_mode(mode)
            verify_service.clean_title(title)
            verify_service.clean_description(description)
        except ValueError as error:
            problems.append(str(error))
        if reason := await role_conflicts.conflict_problem(
            self.bot.db, guild.id, "verify_role_ids", [verified_role.id]
        ):
            problems.append(reason)
        if mode == "button":
            # 押すだけで通る方式であることを、設置した人にも明示する。
            logger.info(
                "認証パネルをワンクリック方式で設置します guild=%s actor=%s", guild.id, getattr(actor, "id", None)
            )
        return "\n".join(problems) if problems else None

    async def setup_warnings(self, guild: discord.Guild, settings: verify_service.VerifySettings) -> list[str]:
        """設置はできるが、あとで止まりやすい点（押した人の付け外しの可否）。"""
        warnings: list[str] = []
        role = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
        if role is None:
            return ["認証済みロールが見つかりません。設定し直してください。"]
        if settings.mode == "button":
            warnings.append(
                "ワンクリック方式は押すだけで認証できる簡易的なゲートです。"
                "荒らし・セルフボット対策を強めるなら `mode:math`（計算問題）にしてください。"
            )
        private_channels = private_channel_grants(guild, role)
        if private_channels:
            shown = "、".join(private_channels[:5])
            if len(private_channels) > 5:
                shown += f" 他{len(private_channels) - 5}件"
            warnings.append(
                f"認証済みロールは非公開チャンネル（{shown}）を閲覧できます。"
                "未認証の隔離（`@everyone` 拒否＋認証済みロール許可）のための設定か確認してください。"
            )
        me = guild.me
        if me is not None and role.position >= me.top_role.position:
            warnings.append(
                f"Bot のロール（`{me.top_role.name}`）が `{role.name}` より下にあります。"
                "サーバー設定 → ロール で Bot のロールを上へ移動しないと、認証時に付与できません。"
            )
        return warnings

    async def status_embed(self, guild: discord.Guild, settings: verify_service.VerifySettings) -> discord.Embed:
        """`/verify status` の Embed（設定と、動かない原因）。"""
        title = "認証パネルの状態"
        if not settings.configured:
            return info_embed(
                title,
                "まだ認証パネルが設置されていません。`/verify setup verified_role:@ロール` で設置できます。",
            )
        embed = info_embed(
            title,
            "有効" if settings.enabled else "一時停止中（`/verify enable` で再開）",
        )
        verified = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
        unverified = guild.get_role(settings.unverified_role_id) if settings.unverified_role_id else None
        field(embed, "認証済みロール", verified.mention if verified else "（削除済み）", inline=True)
        field(embed, "未認証ロール", unverified.mention if unverified else "指定なし", inline=True)
        field(embed, "認証方式", verify_service.MODE_LABELS.get(settings.mode, settings.mode), inline=True)
        channel = guild.get_channel(settings.channel_id) if settings.channel_id else None
        if settings.posted:
            field(
                embed,
                "パネル",
                f"{channel.mention if isinstance(channel, discord.TextChannel) else '（チャンネルが見つかりません）'}"
                f" ・ メッセージ ID `{settings.message_id}`",
                inline=False,
            )
        else:
            field(embed, "パネル", "未投稿です。`/verify publish` で投稿してください。", inline=False)
        problems: list[str] = []
        if verified is None:
            problems.append("認証済みロールが削除されています。`/verify setup` で設定し直してください。")
        else:
            settings_row = await guild_settings.get_settings(self.bot.db, guild.id)
            if problem := role_assign_problem(guild, verified, actor=None, allow_private_channels=True):
                problems.append(problem)
            if problem := reserved_role_problem(verified, settings_row):
                problems.append(problem)
        if (
            isinstance(channel, discord.TextChannel)
            and guild.me is not None
            and (problem := channel_usable_problem(channel, guild.me))
        ):
            problems.append(f"Bot がパネルのチャンネルに投稿できません。\n{problem}")
        if problems:
            field(embed, "⚠️ 対応が必要", _clip("\n".join(f"• {problem}" for problem in problems), 1000), inline=False)
        return embed

    async def publish_panel(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        settings: verify_service.VerifySettings,
    ) -> str | None:
        """パネルを投稿（同じチャンネルなら同じメッセージを更新）する。失敗理由を返す。"""
        if not settings.configured:
            return "認証済みロールが設定されていません。先に設定を保存してください。"
        role = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
        if role is None:
            return "認証済みロールが見つかりません（削除された可能性があります）。設定し直してください。"
        if problem := role_assign_problem(guild, role, actor=None, allow_private_channels=True):
            return f"Bot が認証済みロールを付与できません。\n{problem}"
        embed = panel_embed(settings)
        view = VerifyPanelView()
        async with self._publish_lock:
            old_message: discord.Message | None = None
            old_channel_id = settings.channel_id
            if settings.posted and old_channel_id is not None:
                old_channel = guild.get_channel(old_channel_id)
                if isinstance(old_channel, discord.TextChannel):
                    try:
                        old_message = await old_channel.fetch_message(int(settings.message_id))  # type: ignore[arg-type]
                    except discord.NotFound:
                        old_message = None
                    except (discord.Forbidden, discord.HTTPException):
                        logger.warning("認証パネルの既存メッセージを取得できませんでした guild=%s", guild.id)
                        old_message = None
            try:
                if old_message is not None and old_channel_id == channel.id:
                    # 同じチャンネルの同じメッセージを更新する（パネルを増やさない）。
                    await old_message.edit(embed=embed, view=view)
                    await verify_service.set_panel_message(
                        self.bot.db, guild.id, message_id=old_message.id, channel_id=channel.id
                    )
                    return None
                message = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.Forbidden:
                return (
                    f"{channel.mention} に投稿する権限がありません。"
                    "Bot に「メッセージを送信」と「埋め込みリンク」の権限を付けてください。"
                )
            except discord.HTTPException:
                logger.exception("認証パネルの投稿に失敗しました guild=%s", guild.id)
                return "パネルを投稿できませんでした（Discord 側のエラー）。時間をおいてもう一度お試しください。"
            await verify_service.set_panel_message(self.bot.db, guild.id, message_id=message.id, channel_id=channel.id)
            if old_message is not None and old_channel_id != channel.id:
                # 投稿先を変えたときは、古いパネルを消して 2 枚並ばないようにする。
                try:
                    await old_message.delete()
                except discord.HTTPException:
                    logger.warning("移動前の認証パネルを削除できませんでした message=%s", old_message.id)
        return None

    async def remove_panel(self, guild: discord.Guild, settings: verify_service.VerifySettings) -> str | None:
        """投稿したパネルを消して登録を解除する（消せなかった理由を返す）。"""
        problem: str | None = None
        if settings.posted and settings.channel_id is not None:
            channel = guild.get_channel(settings.channel_id)
            if isinstance(channel, discord.TextChannel):
                try:
                    message = await channel.fetch_message(int(settings.message_id))  # type: ignore[arg-type]
                    await message.delete()
                except discord.NotFound:
                    problem = None
                except discord.Forbidden:
                    problem = "Bot に「メッセージの管理」権限がないため、パネルを削除できませんでした。"
                except discord.HTTPException:
                    logger.exception("認証パネルの削除に失敗しました guild=%s", guild.id)
                    problem = "Discord 側のエラーでパネルを削除できませんでした。"
            elif channel is not None:
                problem = "パネルのチャンネルがテキストチャンネルではありませんでした。"
        await verify_service.set_panel_message(self.bot.db, guild.id, message_id=None, channel_id=None)
        await verify_service.set_enabled(self.bot.db, guild.id, False)
        await verify_service.clear_guild_challenges(self.bot.db, guild.id)
        return problem

    # ------------------------------------------------------------------ 認証処理
    async def handle_panel_press(self, interaction: discord.Interaction) -> None:
        """パネルのボタンが押されたとき（方式に応じて即認証 or 計算問題）。"""
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("認証できません", "このパネルはサーバー内でのみ使えます。"), ephemeral=True
            )
            return
        if member.bot:
            await self.deny(interaction, guild, "Bot のアカウントは認証できません。", reason="bot_user")
            return
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        if not settings.configured or not settings.posted:
            await interaction.response.send_message(
                embed=error_embed(
                    "認証できません", "このパネルは現在使われていません。サーバーの管理者に連絡してください。"
                ),
                ephemeral=True,
            )
            return
        if interaction.message is not None and settings.message_id != interaction.message.id:
            await interaction.response.send_message(
                embed=warning_embed(
                    "古いパネルです",
                    "このパネルは設定し直されています。サーバー内の最新の認証パネルから操作してください。",
                ),
                ephemeral=True,
            )
            return
        if not settings.enabled:
            await self.deny(
                interaction,
                guild,
                "現在このサーバーでは認証を受け付けていません。",
                reason="disabled",
            )
            return
        verified = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
        if verified is not None and verified in member.roles:
            await interaction.response.send_message(
                embed=info_embed("すでに認証済みです", f"{verified.mention} は付いています。"), ephemeral=True
            )
            return
        if settings.mode == "math":
            challenge = await verify_service.create_challenge(self.bot.db, guild.id, member.id)
            await interaction.response.send_modal(MathVerifyModal(challenge.question))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        status, problem = await self.grant(member, settings)
        if status == GRANT_ALREADY:
            await interaction.followup.send(
                embed=info_embed("すでに認証済みです", "認証済みロールは付いています。"), ephemeral=True
            )
            return
        if status != GRANT_OK:
            await interaction.followup.send(
                embed=error_embed("認証できませんでした", problem or "ロールを付与できませんでした。"), ephemeral=True
            )
            return
        await interaction.followup.send(
            embed=success_embed("認証が完了しました", "サーバーのチャンネルを利用できます。ようこそ！"), ephemeral=True
        )

    async def handle_math_submit(self, interaction: discord.Interaction, answer: str) -> None:
        """計算問題の答えが送信されたとき。"""
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("認証できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
            )
            return
        if member.bot:
            await self.deny(interaction, guild, "Bot のアカウントは認証できません。", reason="bot_user")
            return
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        status, challenge = await verify_service.submit_answer(self.bot.db, guild.id, member.id, answer)
        if status == "ok":
            if not settings.enabled or not settings.configured:
                await self.deny(
                    interaction,
                    guild,
                    "正解でしたが、現在は認証を受け付けていません。",
                    reason="disabled",
                )
                return
            grant_status, problem = await self.grant(member, settings)
            if grant_status == GRANT_ALREADY:
                await interaction.response.send_message(
                    embed=info_embed("すでに認証済みです", "認証済みロールは付いています。"), ephemeral=True
                )
                return
            if grant_status != GRANT_OK:
                await interaction.response.send_message(
                    embed=error_embed(
                        "認証できませんでした", f"正解でしたが、ロールを付与できませんでした。\n{problem}"
                    ),
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                embed=success_embed("認証が完了しました", "正解です！サーバーのチャンネルを利用できます。"),
                ephemeral=True,
            )
            return
        if status == "wrong":
            remaining = challenge.remaining_attempts if challenge is not None else 0
            await interaction.response.send_message(
                embed=error_embed(
                    "答えが違います",
                    f"もう一度「✅ 認証する」を押して、新しい問題に答えてください（残り {remaining} 回）。",
                ),
                ephemeral=True,
            )
            return
        if status == "locked":
            await interaction.response.send_message(
                embed=warning_embed(
                    "挑戦回数の上限に達しました",
                    "もう一度「✅ 認証する」を押すと、新しい問題が出ます。",
                ),
                ephemeral=True,
            )
            return
        if status == "expired":
            await interaction.response.send_message(
                embed=warning_embed("問題の有効期限が切れました", "もう一度「✅ 認証する」を押してください。"),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=warning_embed("問題が見つかりません", "もう一度「✅ 認証する」を押してください。"), ephemeral=True
        )

    async def grant(self, member: discord.Member, settings: verify_service.VerifySettings) -> tuple[str, str | None]:
        """認証済みロールを付け、未認証ロールを外す（戻り値は `(結果, 失敗理由)`）。

        同じ人の連打は `(ギルド, ユーザー)` 単位のロックで直列化し、ロック取得後に
        メンバーを取り直して「すでに持っているか」を確かめる（二重付与を防ぐ）。
        検証に失敗したとき・判断できないときは **何も付与しない**（fail-closed）。
        """
        guild = member.guild
        if member.bot:
            return GRANT_ERROR, "Bot のアカウントは認証できません。"
        try:
            async with self._user_grant_lock(guild.id, member.id):
                fresh = await fresh_member(guild, member)
                if fresh is None:
                    await self.record_denied(guild, member, settings, reason="member_lookup_failed")
                    return GRANT_ERROR, "サーバーのメンバー情報を取得できませんでした。時間をおいてお試しください。"
                role = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
                if role is None:
                    await self.record_denied(guild, fresh, settings, reason="role_missing")
                    return GRANT_ERROR, (
                        "認証済みロールが見つかりません（削除された可能性があります）。サーバーの管理者に連絡してください。"
                    )
                if role in fresh.roles:
                    # 連打・別経路の二重実行。付与も記録もしない（冪等）。
                    return GRANT_ALREADY, None
                settings_row = await guild_settings.get_settings(self.bot.db, guild.id)
                # 押した時点の状態で再検証する（設置後にロールの権限・位置が変わり得る）。
                problem = role_assign_problem(
                    guild, role, actor=None, allow_private_channels=True
                ) or reserved_role_problem(role, settings_row)
                if problem:
                    await self.record_denied(guild, fresh, settings, reason="role_not_allowed", detail=problem)
                    return GRANT_ERROR, problem
                try:
                    await fresh.add_roles(role, reason="認証パネル（認証完了）")
                except discord.Forbidden:
                    await self.record_denied(guild, fresh, settings, reason="forbidden")
                    return GRANT_ERROR, (
                        "Bot が認証済みロールを付与できません。Bot のロールが対象より下にあるか、"
                        "「ロールの管理」権限がありません。サーバーの管理者に連絡してください。"
                    )
                except discord.HTTPException:
                    logger.exception("認証ロールの付与に失敗しました guild=%s user=%s", guild.id, fresh.id)
                    await self.record_denied(guild, fresh, settings, reason="http_error")
                    return (
                        GRANT_ERROR,
                        "Discord 側のエラーでロールを付与できませんでした。時間をおいてもう一度お試しください。",
                    )
                if role not in fresh.roles:
                    # 応答が成功でも実際に付いていない場合は成功として扱わない（fail-closed）。
                    await self.record_denied(guild, fresh, settings, reason="role_not_applied")
                    return GRANT_ERROR, "ロールを付与できたか確認できませんでした。管理者に連絡してください。"
                unverified = guild.get_role(settings.unverified_role_id) if settings.unverified_role_id else None
                if (
                    unverified is not None
                    and unverified in fresh.roles
                    and unverified.id != settings_row.quarantine_role_id
                ):
                    try:
                        await fresh.remove_roles(unverified, reason="認証パネル（未認証ロールの解除）")
                    except discord.HTTPException:
                        # 付与は成功している。未認証ロールが残っても認証済みとして扱う（ログに残す）。
                        logger.warning(
                            "未認証ロールを外せませんでした guild=%s user=%s role=%s",
                            guild.id,
                            fresh.id,
                            unverified.id,
                        )
                await self.record_verified(guild, fresh, settings)
                return GRANT_OK, None
        except Exception:
            logger.exception("認証の処理中に例外が発生しました guild=%s user=%s", guild.id, member.id)
            await self.record_denied(guild, member, settings, reason="unexpected_error")
            return GRANT_ERROR, "認証の確認中に問題が発生しました。時間をおいてもう一度お試しください。"

    # ------------------------------------------------------------------ 監査ログ
    async def deny(self, interaction: discord.Interaction, guild: discord.Guild, message: str, *, reason: str) -> None:
        """パネルを押したが受け付けなかったことを案内し、監査ログに残す。"""
        embed = warning_embed("認証を受け付けられません", message)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
        await self.record_denied(guild, interaction.user, None, reason=reason)

    async def _record(
        self,
        guild: discord.Guild,
        *,
        event_type: str,
        actor: discord.abc.User | None,
        settings: verify_service.VerifySettings | None,
        detail: dict[str, Any],
    ) -> None:
        """詳細監査ログに 1 件残す（設定が OFF・記録失敗でも認証の結果は変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type=event_type,
                    actor_id=actor.id if actor is not None else None,
                    actor_name=str(actor) if actor is not None else None,
                    target_id=settings.verified_role_id if settings is not None else detail.get("verified_role_id"),
                    detail=detail,
                ),
            )
        except Exception:
            logger.exception("認証の監査記録に失敗しました guild=%s event=%s", guild.id, event_type)

    async def record_verified(
        self, guild: discord.Guild, member: discord.Member, settings: verify_service.VerifySettings
    ) -> None:
        """認証成功を詳細監査ログに残す。"""
        await self._record(
            guild,
            event_type="verify_success",
            actor=member,
            settings=settings,
            detail={
                "mode": settings.mode,
                "verified_role_id": settings.verified_role_id,
                "unverified_role_id": settings.unverified_role_id,
            },
        )

    async def record_denied(
        self,
        guild: discord.Guild,
        actor: discord.abc.User | discord.Member,
        settings: verify_service.VerifySettings | None,
        *,
        reason: str,
        detail: str | None = None,
    ) -> None:
        """認証を拒否した（検証に失敗した）ことを詳細監査ログに残す。"""
        payload: dict[str, Any] = {
            "reason": reason,
            "mode": settings.mode if settings is not None else None,
            "verified_role_id": settings.verified_role_id if settings is not None else None,
        }
        if detail:
            payload["problem"] = detail
        await self._record(guild, event_type="verify_denied", actor=actor, settings=settings, detail=payload)

    # ------------------------------------------------------------------ Web 用
    async def web_publish(
        self, guild_id: int, *, actor_id: int | None = None, actor_name: str | None = None
    ) -> dict[str, Any]:
        """Web ダッシュボードからパネルを投稿（または更新）する。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        settings = await verify_service.get_settings(self.bot.db, guild_id)
        if not settings.configured:
            return {"ok": False, "reason": "認証済みロールが未設定です。先に設定を保存してください。"}
        previous_message_id = settings.message_id
        channel = guild.get_channel(int(settings.channel_id)) if settings.channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return {
                "ok": False,
                "reason": "投稿先のテキストチャンネルが未設定か、見つかりません。設定を保存し直してください。",
            }
        problem = await self.publish_panel(guild, channel, settings)
        if problem:
            return {"ok": False, "reason": problem}
        refreshed = await verify_service.get_settings(self.bot.db, guild_id)
        logger.info(
            "Web から認証パネルを投稿しました guild=%s actor=%s message=%s",
            guild_id,
            actor_id or actor_name or "-",
            refreshed.message_id,
        )
        return {
            "ok": True,
            "message_id": refreshed.message_id,
            "channel_id": refreshed.channel_id,
            "created": refreshed.message_id != previous_message_id,
        }

    async def web_delete(self, guild_id: int, *, actor_id: int | None = None) -> dict[str, Any]:
        """Web ダッシュボードからパネルを削除する（投稿したメッセージも消す）。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        settings = await verify_service.get_settings(self.bot.db, guild_id)
        if not settings.posted and not settings.configured:
            return {"ok": False, "reason": "認証パネルが設置されていません。"}
        problem = await self.remove_panel(guild, settings)
        logger.info("Web から認証パネルを削除しました guild=%s actor=%s", guild_id, actor_id or "-")
        return {"ok": problem is None, "reason": problem}

    def forget_config(self, guild_id: int) -> None:
        """Web から設定を変えたときのフック（この Cog はキャッシュを持たない）。"""
        return None


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Verify(bot))
