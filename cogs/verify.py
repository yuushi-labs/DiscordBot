"""認証パネル（`/verify`）— ボタン／計算問題／Web 認証で認証ロールを付与するパネル。

サーバーに「✅ 認証する」ボタン付きの Embed を 1 枚投稿し、押した人に認証済みロールを
付けます（任意で未認証ロールを外します）。荒らし・セルフボット対策として、ワンクリックの
ほかに「計算問題に正解したら認証」と「Web 認証ページ（Discord ログイン＋確認）」を選べます。
ただし `button` 方式は「押すだけで通る簡易ゲート」であり、本格的な荒らし対策には計算問題か
他の検証を併用する前提です（Web 画面と `SPEC.md` 9.19・9.38 にも明記）。

- Web 認証（`web`）は短命（10 分）・1 回限りの HMAC 署名トークンを発行し、`/verify/<token>` の
  公開認証ページで Discord OAuth2 ログイン（`identify guilds`）と本人確認をしてから
  同じ付与処理を通す。IP アドレス・端末情報は取得・保存しない。発行済みで未完了の人は
  「認証待ち」として `/verify pending`・`/verify bulk_approve`・`/verify bulk_reject` と
  Web の認証パネル画面から確認・一括承認・一括却下できる（承認は管理者限定・確認 Button）。

- ボタンと計算問題の Modal は `timeout=None` ＋ 固定 `custom_id` で登録し、再起動後も反応する。
- ロールを付ける前に、危険な権限・Bot のロール階層・チャンネル権限の上書き・予約ロールとの
  重なりを **保存時と付与時の両方** で検証し、判断できないときは付与しない（fail-closed）。
- 付与は `(ギルド, ユーザー)` 単位のロックで直列化し、ロックの中で設定を読み直して
  「今も有効か」「すでに持っていないか」「隔離されていないか」を確かめる（冪等・古い設定で配らない）。
- 認証の成功・部分成功・拒否は詳細監査ログ（`logging`）に記録する。
- 設定は `services/verify.py` に保存し、Web ダッシュボード（`/guilds/<id>/verify`）と同じ
  設定を共有する。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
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
    group_command,
    hybrid_group,
    info_embed,
    reserved_role_problem,
    role_assign_problem,
    success_embed,
    warning_embed,
)
from config.settings import derive_dashboard_url
from services import guild_settings, role_conflicts, role_validation
from services import logging as audit_service
from services import verify as verify_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 計算問題の Modal の見出し（Discord の上限は 45 文字）。
MODAL_TITLE = "認証 — 計算問題"
# 一括承認・却下の 1 回あたりの上限（既定と最大）。
BULK_DEFAULT_LIMIT = 25
BULK_MAX_LIMIT = 100
BULK_CONFIRM_TIMEOUT_SECONDS = 120
# 付与結果の種類。
GRANT_OK = "ok"
GRANT_ALREADY = "already"
GRANT_PARTIAL = "partial"
GRANT_ERROR = "error"


def _relative_time_label(value: str | None) -> str:
    """ISO 8601 の時刻を Discord の相対時刻（`<t:...:R>`）にする（解釈できなければ空）。"""
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return f"<t:{int(moment.timestamp())}:R>"


@dataclass(slots=True)
class GrantResult:
    """1 回の付与の結果（`status` は `ok` / `already` / `partial` / `error`）。"""

    status: str
    message: str | None = None

    @property
    def granted(self) -> bool:
        return self.status in {GRANT_OK, GRANT_ALREADY, GRANT_PARTIAL}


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
            "1. 下の「✅ 認証する」を押す\n2. 届いたリンクから Web 認証ページを開く\n"
            "3. Discord でログインして「認証する」を押す"
            if settings.mode == "web"
            else (
                "1. 下の「✅ 認証する」を押す\n2. 出てきた計算問題に答える\n3. 正解すると認証が完了します"
                if settings.mode == "math"
                else "下の「✅ 認証する」を押すと認証が完了します。"
            )
        ),
        inline=False,
    )
    embed.set_footer(text="Moriq 認証パネル")
    return embed


def extract_modal_value(components: Any, custom_id: str) -> str | None:
    """Modal 提出の生ペイロード（`interaction.data`）から、部品の値を取り出す。

    Discord は TextInput を `type: 1`（ActionRow）で包む形と、`type: 18`（Label）の
    `component` に入れる形の両方を送ってくるため、入れ子をたどって `custom_id` で探す。
    """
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


def channel_access_problem(channel: discord.abc.GuildChannel, actor: discord.Member) -> str | None:
    """実行者がそのチャンネルを見られるか（見られなければ理由）。"""
    permissions = channel.permissions_for(actor)
    if not permissions.view_channel:
        return f"{channel.mention} はあなたには見えないチャンネルです（このパネルは操作できません）。"
    return None


class VerifyPanelView(discord.ui.View):
    """認証パネルの永続ボタン（再起動しても反応する）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="✅ 認証する", style=discord.ButtonStyle.success, custom_id="verify:panel:start")
    async def start(self, interaction: discord.Interaction[DiscordBot], button: discord.ui.Button) -> None:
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
    """計算問題の入力フォーム（固定 `custom_id`。提出は `on_interaction` で受ける）。

    discord.py の Modal 登録（`add_view`）は `custom_id` ごとに 1 つだけで、提出に
    成功すると `stop()` されて外れる。1 つの登録を共有すると、先に提出した人の処理で
    ほかの人の開いているフォームが無応答になるため、この Cog は **Modal を登録しない**。
    提出は `on_interaction`（Modal 提出の生イベント）で `custom_id` を見て受け、
    出題は DB（`verify_challenges`）から引くので、再起動後も・同時に開いていても
    すべての提出を処理できる。
    """

    def __init__(self, question: str) -> None:
        super().__init__(title=MODAL_TITLE, timeout=None, custom_id="verify:math:answer")
        self.answer_input: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label=_clip(question, 45),
            placeholder="答えを半角数字で入力してください",
            max_length=verify_service.MAX_ANSWER_LENGTH,
            required=True,
            custom_id="verify:math:input",
        )
        self.add_item(self.answer_input)


class Verify(commands.Cog):
    """認証パネルの設置・設定・認証処理。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # パネルの投稿・削除をギルド単位で直列化する（同時実行で 2 枚投稿・削除の取り消しを防ぐ）。
        self._lifecycle_locks: dict[int, asyncio.Lock] = {}
        self._lifecycle_users: dict[int, int] = {}
        # 同じ人の付与を直列化する（連打で二重付与・二重ログを起こさない）。
        self._grant_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._grant_lock_users: dict[tuple[int, int], int] = {}
        # 一括承認・却下をギルド単位で直列化する（同時実行で二重処理・二重ログを防ぐ）。
        self._bulk_locks: dict[int, asyncio.Lock] = {}
        self._bulk_lock_users: dict[int, int] = {}

    @asynccontextmanager
    async def _guild_lock(self, locks: dict[Any, asyncio.Lock], users: dict[Any, int], key: Any) -> AsyncIterator[None]:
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

    def _lifecycle_lock(self, guild_id: int) -> AbstractAsyncContextManager[None]:
        return self._guild_lock(self._lifecycle_locks, self._lifecycle_users, int(guild_id))

    def _user_grant_lock(self, guild_id: int, user_id: int) -> AbstractAsyncContextManager[None]:
        return self._guild_lock(self._grant_locks, self._grant_lock_users, (int(guild_id), int(user_id)))

    async def cog_load(self) -> None:
        self.bot.add_view(VerifyPanelView())
        # 計算問題の Modal は登録しない（提出は on_interaction で受ける。`MathVerifyModal` 参照）。

    # ------------------------------------------------------------------ commands
    @hybrid_group(
        name="verify",
        description="認証パネル（ボタン／計算問題でロールを付与）の設置・設定を行います。",
        invoke_without_command=True,
        # スラッシュの `/verify`（引数なし）は、この fallback のサブコマンドを実行する
        # （`invoke_without_command` だけではプレフィックス実行でしか案内が出ない）。
        fallback="guide",
    )
    @commands.guild_only()
    async def verify(self, ctx: commands.Context) -> None:
        await self.send_guide(ctx)

    async def send_guide(self, ctx: commands.Context) -> None:
        """使い方の案内（`/verify`・`/verify guide`・`.!verify` で共通）。"""
        await ctx.reply(
            embed=info_embed(
                "認証パネルの使い方",
                "`/verify setup` でパネルを設置します（認証済みロールを指定してください）。\n"
                "`/verify status` で現在の設定、`/verify publish` で投稿し直し、"
                "`/verify disable` で一時停止、`/verify delete` でパネルを削除できます。\n\n"
                "ワンクリック方式（`button`）は押すだけで通る簡易的なゲートです。"
                "荒らし・セルフボット対策を強めるなら `mode:math`（計算問題）か "
                "`mode:web`（Web 認証）を使ってください。\n"
                "`/verify pending` で認証待ち、`/verify bulk_approve` / `/verify bulk_reject` で一括承認・却下。",
            ),
            mention_author=False,
        )

    @group_command(verify, name="setup", description="認証パネルを設置（すでにあれば同じメッセージを更新）します。")
    @app_commands.describe(
        verified_role="認証に成功した人へ付けるロール（必須・危険な権限を持つロールは不可）",
        unverified_role="認証に成功した人から外すロール（任意。未認証ロールを運用している場合）",
        channel="パネルを投稿するテキストチャンネル（省略すると実行したチャンネル）",
        mode="認証方式: `button`（ワンクリック・簡易）・`math`（計算問題）・`web`（Web 認証）。省略すると `button`",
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
            await verify_service.save_settings(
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
        publish_problem = await self.publish_panel(guild, target, actor=ctx.author)
        if publish_problem:
            await ctx.reply(embed=error_embed("設置できません", publish_problem), mention_author=False)
            return
        refreshed = await verify_service.get_settings(self.bot.db, guild.id)
        embed = success_embed("認証パネルを設置しました", f"{target.mention} に投稿しました。")
        field(embed, "認証済みロール", verified_role.mention, inline=True)
        field(embed, "認証方式", verify_service.MODE_LABELS.get(refreshed.mode, refreshed.mode), inline=True)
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
        warnings = await self.setup_warnings(guild, refreshed)
        if warnings:
            field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    @group_command(verify, name="status", description="認証パネルの現在の設定と、動かない原因を表示します。")
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        embed = await self.status_embed(guild, settings, viewer=ctx.author)
        await ctx.reply(embed=embed, mention_author=False)

    @group_command(verify, name="publish", description="保存済みの設定で認証パネルを投稿し直します。")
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
        problem = await self.publish_panel(guild, target, actor=ctx.author)
        if problem:
            await ctx.reply(embed=error_embed("投稿できません", problem), mention_author=False)
            return
        refreshed = await verify_service.get_settings(self.bot.db, guild.id)
        embed = success_embed("認証パネルを投稿しました", f"{target.mention} に投稿しました。")
        if refreshed.message_id is not None:
            field(embed, "メッセージ ID", f"`{refreshed.message_id}`", inline=True)
        await ctx.reply(embed=embed, mention_author=False)

    @group_command(verify, name="enable", description="認証パネルを有効にします（ボタンが反応する状態に戻します）。")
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

    @group_command(
        verify, name="disable", description="認証パネルを一時停止します（パネルは残し、押しても反応しません）。"
    )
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
        await verify_service.clear_web_requests(self.bot.db, guild.id)
        await ctx.reply(
            embed=warning_embed(
                "認証を一時停止しました",
                "パネルは残りますが、ボタンを押しても「現在停止しています」と表示されます。"
                "再開するときは `/verify enable` を実行してください。",
            ),
            mention_author=False,
        )

    @group_command(verify, name="delete", description="認証パネルを削除します（投稿したメッセージも消します）。")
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
        deregistered, problem = await self.remove_panel(guild, actor=ctx.author)
        if not deregistered:
            await ctx.reply(
                embed=error_embed("削除できません", problem or "パネルを削除できませんでした。"), mention_author=False
            )
            return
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

    @group_command(verify, name="pending", description="Web 認証の待ち（リンク発行済みで未完了）の人を一覧表示します。")
    @app_commands.describe(limit="表示する最大件数（1〜50・省略すると 20）")
    @commands.has_guild_permissions(manage_roles=True)
    async def pending(self, ctx: commands.Context, limit: int | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        value = 20 if limit is None else limit
        if not 1 <= value <= 50:
            await ctx.reply(
                embed=error_embed("表示できません", "件数は 1〜50 の整数で指定してください。"),
                mention_author=False,
                ephemeral=ctx.interaction is not None,
            )
            return
        total = await verify_service.count_web_requests(self.bot.db, guild.id)
        requests = await verify_service.list_web_requests(self.bot.db, guild.id, limit=value)
        embed = await self.pending_embed(guild, requests, total=total)
        await ctx.reply(
            embed=embed,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @group_command(
        verify,
        name="bulk_approve",
        description="認証待ち（Web 認証リクエスト）の人を一括承認します（管理者限定・確認あり）。",
    )
    @app_commands.describe(limit="1 回で承認する最大人数（1〜100・省略すると 25）")
    @commands.has_guild_permissions(administrator=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def bulk_approve(self, ctx: commands.Context, limit: int | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        limit_value, problem = self._bulk_limit(limit)
        if problem:
            await ctx.reply(
                embed=error_embed("一括承認できません", problem),
                mention_author=False,
                ephemeral=ctx.interaction is not None,
            )
            return
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        if not settings.configured:
            await ctx.reply(
                embed=error_embed("一括承認できません", "先に `/verify setup` で認証済みロールを設定してください。"),
                mention_author=False,
                ephemeral=ctx.interaction is not None,
            )
            return
        if not settings.enabled or not settings.posted:
            await ctx.reply(
                embed=error_embed(
                    "一括承認できません",
                    "認証パネルが有効になっていません（`/verify enable` と `/verify publish` を確認してください）。",
                ),
                mention_author=False,
                ephemeral=ctx.interaction is not None,
            )
            return
        count = await verify_service.count_web_requests(self.bot.db, guild.id)
        cutoff = await verify_service.latest_requested_at(self.bot.db, guild.id)
        if count == 0 or cutoff is None:
            await ctx.reply(
                embed=info_embed("認証待ちの一覧", "いま一括承認できる認証待ちの人はいません。"),
                mention_author=False,
                ephemeral=ctx.interaction is not None,
            )
            return
        target = min(count, limit_value)
        role = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
        role_label = role.mention if role is not None else "（認証済みロールが見つかりません）"
        embed = warning_embed(
            "認証待ちを一括承認しますか？",
            f"いま待っている {count} 人のうち古い順に最大 {target} 人へ認証済みロール {role_label} を付与し、"
            "未認証ロールを外します。実行後にまとめて元に戻すことはできません（ロールは手動で外せます）。",
        )
        field(embed, "承認する最大人数", f"{target} 人", inline=True)
        field(embed, "操作できる人", "このコマンドを実行したあなただけ", inline=True)
        field(
            embed,
            "対象の区切り",
            "いまの待ちの人だけが対象です（確認のあとに新しく待ちに加わった人は、次回に回ります）。",
            inline=False,
        )
        view = self._bulk_confirm_view(
            actor_id=ctx.author.id,
            action="approve",
            limit=limit_value,
            expected_count=count,
            cutoff=cutoff,
        )
        await ctx.reply(
            embed=embed,
            view=view,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @group_command(
        verify,
        name="bulk_reject",
        description="認証待ち（Web 認証リクエスト）を一括却下し、発行済みのリンクを無効にします。",
    )
    @commands.has_guild_permissions(administrator=True)
    async def bulk_reject(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        count = await verify_service.count_web_requests(self.bot.db, guild.id)
        cutoff = await verify_service.latest_requested_at(self.bot.db, guild.id)
        if count == 0 or cutoff is None:
            await ctx.reply(
                embed=info_embed("認証待ちの一覧", "いま却下する認証待ちはありません。"),
                mention_author=False,
                ephemeral=ctx.interaction is not None,
            )
            return
        embed = warning_embed(
            "認証待ちを一括却下しますか？",
            f"いま待っている {count} 人分のリンクを無効にします（確認のあとに新しく待ちに加わった人は残ります）。"
            "メンバーのロールや参加状態は変わりません（キック・BAN は行いません）。",
        )
        field(embed, "操作できる人", "このコマンドを実行したあなただけ", inline=True)
        view = self._bulk_confirm_view(
            actor_id=ctx.author.id,
            action="reject",
            limit=BULK_DEFAULT_LIMIT,
            expected_count=count,
            cutoff=cutoff,
        )
        await ctx.reply(
            embed=embed,
            view=view,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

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
        ロール、`@everyone`・外部連携（`managed`）のロールは、押した人全員に配る／全員から
        外すことになるため保存を拒否する。Web の保存（`web/app.py`）でも同じ判定を通し、
        付与の直前にもう一度確かめる。
        """
        problems: list[str] = []
        if actor is not None and (access := channel_usable_problem(channel, actor)):
            problems.append(access)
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
            # 外す側も「実行者が扱えるか」「Bot が扱えるか」「危険な権限を持たないか」を検証する。
            if problem := role_assign_problem(guild, unverified_role, actor=actor):
                problems.append(f"未認証ロール: {problem}")
            if problem := reserved_role_problem(unverified_role, settings_row):
                problems.append(f"未認証ロール: {problem}")
        try:
            verify_service.validate_mode(mode)
            verify_service.clean_title(title)
            verify_service.clean_description(description)
        except ValueError as error:
            problems.append(str(error))
        # 入れ替え（認証済み⇔未認証）を誤って拒否しないよう、保存後の組み合わせで判定する。
        if reason := await role_conflicts.verify_pair_conflict_problem(
            self.bot.db,
            guild.id,
            verified_role.id,
            unverified_role.id if unverified_role is not None else None,
        ):
            problems.append(reason)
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
        if settings.mode == "web" and not bool(
            getattr(getattr(self.bot, "settings", None), "dashboard_url_is_public", False)
        ):
            warnings.append(
                "Web 認証は Web ダッシュボードの URL を使います。いまはローカル URL のため、"
                "外部のメンバーが開くには `WEB_PUBLIC_URL`（または `DISCORD_REDIRECT_URI`）を公開 URL に設定してください。"
            )
        if private_channels := private_channel_grants(guild, role):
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

    # ------------------------------------------------------------------ 認証待ち（一括承認・却下）
    def _bulk_limit(self, value: int | None) -> tuple[int, str | None]:
        """一括承認の件数（1〜100・省略で 25）を検証する。"""
        if value is None:
            return BULK_DEFAULT_LIMIT, None
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= BULK_MAX_LIMIT:
            return BULK_DEFAULT_LIMIT, f"人数は 1〜{BULK_MAX_LIMIT} の整数で指定してください。"
        return value, None

    async def pending_embed(
        self, guild: discord.Guild, requests: list[verify_service.WebVerifyRequest], *, total: int
    ) -> discord.Embed:
        """`/verify pending` の Embed（待ち人の一覧。名前と時刻だけ）。"""
        if not requests:
            return info_embed("認証待ちの一覧", "いま Web 認証の待ちにいる人はいません。")
        now = datetime.now(UTC)
        lines: list[str] = []
        for request in requests:
            member = guild.get_member(request.user_id)
            label = (
                discord.utils.escape_markdown(member.display_name)
                if member is not None
                else f"ユーザー ID {request.user_id}"
            )
            issued = _relative_time_label(request.requested_at) or "時刻不明"
            status = (
                "リンク有効" if verify_service.request_is_active(request, now=now) else "リンク期限切れ（再発行が必要）"
            )
            lines.append(f"• {label} — {issued} に発行・{status}")
        embed = info_embed("認証待ちの一覧", f"待ち {total} 人（古い順に最大 {len(requests)} 人を表示）")
        field(embed, "待ちの人", _clip("\n".join(lines), 1000), inline=False)
        field(
            embed,
            "操作",
            "`/verify bulk_approve` で一括承認、`/verify bulk_reject` で一括却下できます"
            "（Web の認証パネル画面からも操作できます）。",
            inline=False,
        )
        return embed

    def _bulk_confirm_view(
        self, *, actor_id: int, action: str, limit: int, expected_count: int, cutoff: str | None = None
    ) -> discord.ui.View:
        """一括承認・却下の確認 Button（実行した人だけ・管理者を再確認・120 秒で失効）。"""
        view: discord.ui.View = discord.ui.View(timeout=BULK_CONFIRM_TIMEOUT_SECONDS)
        confirm_label = "一括承認する" if action == "approve" else "一括却下する"
        confirm_style = discord.ButtonStyle.success if action == "approve" else discord.ButtonStyle.danger
        confirm: discord.ui.Button[discord.ui.View] = discord.ui.Button(label=confirm_label, style=confirm_style)
        cancel: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="キャンセル", style=discord.ButtonStyle.secondary
        )

        async def on_confirm(interaction: discord.Interaction) -> None:
            if interaction.user.id != actor_id:
                await interaction.response.send_message(
                    embed=error_embed("操作できません", "この確認はコマンドを実行した人だけが操作できます。"),
                    ephemeral=True,
                )
                return
            guild = interaction.guild
            user = interaction.user
            if guild is None or not isinstance(user, discord.Member):
                await interaction.response.send_message(
                    embed=error_embed("操作できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
                )
                return
            if not user.guild_permissions.administrator:
                await interaction.response.send_message(
                    embed=error_embed("操作できません", "この操作には管理者（Administrator）権限が必要です。"),
                    ephemeral=True,
                )
                return
            try:
                await interaction.response.defer(ephemeral=True, thinking=True)
            except discord.HTTPException:
                logger.warning("一括処理の確認に応答できませんでした guild=%s", guild.id)
                return
            view.stop()
            if action == "approve":
                result = await self.perform_bulk_approve(
                    guild, limit=limit, expected_count=expected_count, cutoff=cutoff, actor=user
                )
            else:
                result = await self.perform_bulk_reject(guild, expected_count=expected_count, cutoff=cutoff, actor=user)
            await interaction.followup.send(
                embed=self._bulk_result_embed(action, result),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if interaction.message is not None:
                with suppress(discord.HTTPException):
                    await interaction.message.edit(view=None)

        async def on_cancel(interaction: discord.Interaction) -> None:
            if interaction.user.id != actor_id:
                await interaction.response.send_message(
                    embed=error_embed("操作できません", "この確認はコマンドを実行した人だけが操作できます。"),
                    ephemeral=True,
                )
                return
            view.stop()
            with suppress(discord.HTTPException):
                await interaction.response.edit_message(
                    embed=info_embed("中止しました", "一括処理をキャンセルしました。"), view=None
                )

        confirm.callback = on_confirm  # type: ignore[method-assign]
        cancel.callback = on_cancel  # type: ignore[method-assign]
        view.add_item(confirm)
        view.add_item(cancel)
        return view

    def _bulk_result_embed(self, action: str, result: dict[str, Any]) -> discord.Embed:
        """一括承認・却下の結果 Embed。"""
        if not result.get("ok"):
            return error_embed("処理できませんでした", str(result.get("reason") or "一括処理に失敗しました。"))
        if action == "approve":
            embed = success_embed(
                "認証待ちを一括承認しました",
                f"対象 {result.get('requested', 0)} 人: 承認 {result.get('approved', 0)} 人 / "
                f"スキップ {result.get('skipped', 0)} 人 / 失敗 {result.get('failed', 0)} 人",
            )
            if result.get("remaining") is not None:
                field(embed, "残りの認証待ち", f"{result.get('remaining')} 人", inline=True)
            return embed
        return success_embed(
            "認証待ちを一括却下しました", f"{result.get('rejected', 0)} 人分のリンクを無効にしました。"
        )

    async def perform_bulk_approve(
        self,
        guild: discord.Guild,
        *,
        limit: int = BULK_DEFAULT_LIMIT,
        expected_count: int | None = None,
        cutoff: str | None = None,
        actor: discord.abc.User | None = None,
    ) -> dict[str, Any]:
        """認証待ちを古い順に最大 `limit` 人まで一括承認する（既存の `grant()` を 1 人ずつ通す）。

        `cutoff`（確認画面を出した時点のいちばん新しい発行時刻）より後に発行された
        リクエストは対象にしない。`cutoff` 以前の件数が `expected_count` と違えば実行しない
        （確認のあとに新しく押された分では失敗しない）。各リクエストの設定の世代が現行と
        違う（設定変更後に古いリンクで申請された）ものは承認せず、失敗として数えて残す。
        各メンバーはロックの中で取り直され、隔離・危険なロール・階層・Bot ユーザー・
        すでに認証済みなどをそのまま `grant()` の検証に従う。
        """
        async with self._guild_lock(self._bulk_locks, self._bulk_lock_users, guild.id):
            settings = await verify_service.get_settings(self.bot.db, guild.id)
            if not settings.configured:
                return {"ok": False, "reason": "認証済みロールが設定されていません。"}
            if not settings.enabled or not settings.posted:
                return {"ok": False, "reason": "認証パネルが有効になっていません。"}
            if settings.mode != "web":
                return {
                    "ok": False,
                    "reason": "いまの認証方式は Web 認証ではありません。Web 認証の待ちだけを一括承認できます。",
                }
            current = await verify_service.count_web_requests(self.bot.db, guild.id, before=cutoff)
            if expected_count is not None and current != expected_count:
                return {
                    "ok": False,
                    "reason": "認証待ちの人数が変わりました。画面またはコマンドを読み込み直してから、もう一度お試しください。",
                }
            if current == 0:
                return {"ok": False, "reason": "認証待ちの人はいません。"}
            limit_value = max(1, min(int(limit), BULK_MAX_LIMIT))
            requests = await verify_service.list_web_requests(self.bot.db, guild.id, limit=limit_value, before=cutoff)
            approved = skipped = failed = 0
            for request in requests:
                # 発行後に設定が変わっていたら、古いリクエストで新しい設定のロールを配らない。
                if request.settings_version != settings.version:
                    failed += 1
                    continue
                member = guild.get_member(request.user_id)
                if member is None:
                    try:
                        member = await guild.fetch_member(request.user_id)
                    except discord.NotFound:
                        # 退会済みと確認できたときだけ待ちから消す。
                        skipped += 1
                        with suppress(Exception):
                            await verify_service.delete_web_request(
                                self.bot.db, guild.id, request.user_id, token_hash=request.token_hash
                            )
                        continue
                    except discord.HTTPException:
                        # レート制限・5xx・権限不足などは退会と決めつけず、待ちに残す。
                        logger.warning(
                            "一括承認でメンバーを取得できませんでした（待ちに残します） guild=%s user=%s",
                            guild.id,
                            request.user_id,
                        )
                        failed += 1
                        continue
                if member is None:
                    failed += 1
                    continue
                if member.bot:
                    skipped += 1
                    with suppress(Exception):
                        await verify_service.delete_web_request(
                            self.bot.db, guild.id, request.user_id, token_hash=request.token_hash
                        )
                    continue
                result = await self.grant(member, expected_version=request.settings_version)
                if result.status in {GRANT_OK, GRANT_ALREADY, GRANT_PARTIAL}:
                    approved += 1
                    # 再発行でトークンが置き換わっていたら、新しいほうは消さない（token_hash で照合）。
                    with suppress(Exception):
                        await verify_service.delete_web_request(
                            self.bot.db, guild.id, request.user_id, token_hash=request.token_hash
                        )
                else:
                    failed += 1
            remaining = await verify_service.count_web_requests(self.bot.db, guild.id)
        await self._record(
            guild,
            event_type="verify_bulk_approve",
            actor=actor,
            settings=settings,
            detail={
                "requested": len(requests),
                "approved": approved,
                "skipped": skipped,
                "failed": failed,
                "limit": limit_value,
                "remaining": remaining,
            },
        )
        logger.info(
            "認証待ちを一括承認しました guild=%s approved=%d skipped=%d failed=%d",
            guild.id,
            approved,
            skipped,
            failed,
        )
        return {
            "ok": True,
            "requested": len(requests),
            "approved": approved,
            "skipped": skipped,
            "failed": failed,
            "remaining": remaining,
        }

    async def perform_bulk_reject(
        self,
        guild: discord.Guild,
        *,
        expected_count: int | None = None,
        cutoff: str | None = None,
        actor: discord.abc.User | None = None,
    ) -> dict[str, Any]:
        """認証待ちを却下し、発行済みのリンクを無効にする（ロール・参加状態は変えない）。

        `cutoff` を渡すと、その発行時刻までのリクエストだけを消す（確認後に新しく
        発行されたリンクは残す）。
        """
        async with self._guild_lock(self._bulk_locks, self._bulk_lock_users, guild.id):
            current = await verify_service.count_web_requests(self.bot.db, guild.id, before=cutoff)
            if expected_count is not None and current != expected_count:
                return {
                    "ok": False,
                    "reason": "認証待ちの人数が変わりました。画面またはコマンドを読み込み直してから、もう一度お試しください。",
                }
            if current == 0:
                return {"ok": False, "reason": "認証待ちの人はいません。"}
            rejected = await verify_service.clear_web_requests(self.bot.db, guild.id, before=cutoff)
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        await self._record(
            guild,
            event_type="verify_bulk_reject",
            actor=actor,
            settings=settings,
            detail={"rejected": rejected},
        )
        logger.info("認証待ちを一括却下しました guild=%s rejected=%d", guild.id, rejected)
        return {"ok": True, "rejected": rejected}

    async def status_embed(
        self,
        guild: discord.Guild,
        settings: verify_service.VerifySettings,
        *,
        viewer: discord.abc.User | None = None,
    ) -> discord.Embed:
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
        pending_count = await verify_service.count_web_requests(self.bot.db, guild.id)
        field(embed, "認証待ち（Web）", f"{pending_count} 人" if pending_count else "なし", inline=True)
        destination = guild.get_channel(settings.channel_id) if settings.channel_id else None
        field(
            embed,
            "投稿先",
            destination.mention if isinstance(destination, discord.TextChannel) else "（未設定・削除済み）",
            inline=True,
        )
        if settings.posted:
            posted = guild.get_channel(settings.posted_channel_id) if settings.posted_channel_id else None
            field(
                embed,
                "パネル",
                f"{posted.mention if isinstance(posted, discord.TextChannel) else '（チャンネルが見つかりません）'}"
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
        if unverified is not None:
            settings_row = await guild_settings.get_settings(self.bot.db, guild.id)
            if problem := reserved_role_problem(unverified, settings_row):
                problems.append(f"未認証ロール: 認証時に外しません（{problem}）")
        if (
            isinstance(destination, discord.TextChannel)
            and guild.me is not None
            and (problem := channel_usable_problem(destination, guild.me))
        ):
            problems.append(f"Bot が投稿先のチャンネルに投稿できません。\n{problem}")
        if problems:
            field(embed, "⚠️ 対応が必要", _clip("\n".join(f"• {problem}" for problem in problems), 1000), inline=False)
        if verified is not None:
            # 未認証の隔離などで認証済みロールが非公開チャンネルを見られる場合に注意表示する。
            # 実行チャンネルは公開のことがあるため、名前は出さず件数だけを表示する
            # （詳細は Web の認証パネル画面で確認する）。
            grants = private_channel_grants(guild, verified)
            if grants:
                field(
                    embed,
                    "ℹ️ 非公開チャンネル",
                    f"認証済みロールは、@everyone に非公開のチャンネル {len(grants)} 件を閲覧できます"
                    "（未認証の隔離のための設定か、Web の認証パネル画面で確認してください）。",
                    inline=False,
                )
        return embed

    async def publish_panel(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        *,
        actor: discord.abc.User | discord.Member | None = None,
    ) -> str | None:
        """パネルを投稿（同じチャンネルなら同じメッセージを更新）する。失敗理由を返す。

        ギルド単位のロックの中で設定を読み直し、いまパネルがある場所
        （`posted_channel_id` / `message_id`）を使って更新・移動する。取得に失敗した
        （権限・一時的なエラー）ときは「消えた」と決めつけず、登録を残して理由を返す。

        `actor` を渡すと、その人がチャンネルを見られるかを確認する。コマンドは実行した
        メンバーを、Web は `web_actor()` で取り直した実行者を渡す（Bot 側でも再確認する）。
        """
        if actor is not None and not isinstance(actor, discord.Member):
            return "この操作はサーバーのメンバーだけが実行できます。"
        if actor is not None and (problem := channel_access_problem(channel, actor)):
            return problem
        async with self._lifecycle_lock(guild.id):
            settings = await verify_service.get_settings(self.bot.db, guild.id)
            if (
                actor is not None
                and settings.posted
                and settings.posted_channel_id is not None
                and settings.posted_channel_id != channel.id
            ):
                # 移動元のパネルを消すことになるため、実行者が移動元を見られるかも確かめる
                # （見えない非公開チャンネルのパネルを、公開チャンネルへの移動で消させない）。
                old_channel = guild.get_channel(int(settings.posted_channel_id))
                if isinstance(old_channel, discord.TextChannel) and (
                    problem := channel_access_problem(old_channel, actor)
                ):
                    return problem
            if not settings.configured:
                return "認証済みロールが設定されていません。先に設定を保存してください。"
            role = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
            if role is None:
                return "認証済みロールが見つかりません（削除された可能性があります）。設定し直してください。"
            if problem := role_assign_problem(guild, role, actor=None, allow_private_channels=True):
                return f"Bot が認証済みロールを付与できません。\n{problem}"
            embed = panel_embed(settings)
            view = VerifyPanelView()
            old_message: discord.Message | None = None
            if settings.posted and settings.posted_channel_id is not None:
                old_channel = guild.get_channel(settings.posted_channel_id)
                if isinstance(old_channel, discord.TextChannel):
                    try:
                        old_message = await old_channel.fetch_message(int(settings.message_id))  # type: ignore[arg-type]
                    except discord.NotFound:
                        old_message = None
                    except discord.Forbidden:
                        return (
                            f"いまのパネル（{old_channel.mention}）を確認する権限が Bot にありません。"
                            "「メッセージ履歴を読む」権限を付けるか、いまのパネルを Discord で削除してから"
                            "もう一度お試しください。"
                        )
                    except discord.HTTPException:
                        logger.warning("認証パネルの既存メッセージを取得できませんでした guild=%s", guild.id)
                        return "いまのパネルを確認できませんでした（Discord 側の一時的なエラー）。時間をおいてお試しください。"
            try:
                if old_message is not None and settings.posted_channel_id == channel.id:
                    # 同じチャンネルの同じメッセージを更新する（パネルを増やさない）。
                    await old_message.edit(embed=embed, view=view)
                    await verify_service.set_panel_message(
                        self.bot.db, guild.id, message_id=old_message.id, posted_channel_id=channel.id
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
            try:
                await verify_service.set_panel_message(
                    self.bot.db, guild.id, message_id=message.id, posted_channel_id=channel.id
                )
            except Exception:
                # 位置を保存できないと誰も辿れないパネルが残るため、作ったメッセージを回収する。
                logger.exception("認証パネルの位置を保存できませんでした guild=%s", guild.id)
                try:
                    await message.delete()
                except discord.HTTPException:
                    logger.warning("回収できなかったパネルが残りました guild=%s message=%s", guild.id, message.id)
                return "パネルの位置を保存できませんでした。時間をおいてもう一度お試しください。"
            if old_message is not None and settings.posted_channel_id != channel.id:
                # 投稿先を変えたときは、古いパネルを消して 2 枚並ばないようにする。
                try:
                    await old_message.delete()
                except discord.HTTPException:
                    logger.warning("移動前の認証パネルを削除できませんでした message=%s", old_message.id)
            return None

    async def remove_panel(
        self, guild: discord.Guild, *, actor: discord.abc.User | discord.Member | None = None
    ) -> tuple[bool, str | None]:
        """投稿したパネルを消して登録を解除する（戻り値は `(登録を解除したか, 消せなかった理由)`）。

        メッセージを消せた（または Discord が「もう無い」と答えた）ときだけ登録を解除する。
        権限や一時的なエラーで消せなかったときは登録を残し、もう一度実行すれば消せるようにする。
        実行者が見られないチャンネルのパネルは操作しない（fail-closed）。
        """
        async with self._lifecycle_lock(guild.id):
            settings = await verify_service.get_settings(self.bot.db, guild.id)
            problem: str | None = None
            if settings.posted and settings.posted_channel_id is not None:
                channel = guild.get_channel(settings.posted_channel_id)
                if isinstance(channel, discord.TextChannel):
                    if actor is not None and not isinstance(actor, discord.Member):
                        return False, "この操作はサーバーのメンバーだけが実行できます。"
                    if actor is not None and (access := channel_access_problem(channel, actor)):
                        return False, access
                    try:
                        message = await channel.fetch_message(int(settings.message_id))  # type: ignore[arg-type]
                        await message.delete()
                    except discord.NotFound:
                        problem = None
                    except discord.Forbidden:
                        # 登録を残し、権限を直してからもう一度削除できるようにする。
                        return False, "Bot に「メッセージの管理」権限がないため、パネルを削除できませんでした。"
                    except discord.HTTPException:
                        logger.exception("認証パネルの削除に失敗しました guild=%s", guild.id)
                        return False, "Discord 側のエラーでパネルを削除できませんでした。時間をおいてお試しください。"
                else:
                    problem = "パネルのチャンネルが見つかりません（削除された可能性があります）。"
            await verify_service.set_panel_message(self.bot.db, guild.id, message_id=None, posted_channel_id=None)
            await verify_service.set_enabled(self.bot.db, guild.id, False)
            await verify_service.clear_guild_challenges(self.bot.db, guild.id)
            await verify_service.clear_web_requests(self.bot.db, guild.id)
            return True, problem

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
        if settings.mode == "web":
            await self._handle_web_press(interaction, guild, member, settings)
            return
        if settings.mode == "math":
            challenge, wait_seconds = await verify_service.start_challenge(
                self.bot.db, guild.id, member.id, settings_version=settings.version
            )
            if challenge is None:
                await interaction.response.send_message(
                    embed=warning_embed(
                        "少し待ってください",
                        f"挑戦回数の上限に達しました。あと約 {max(1, wait_seconds // 60)} 分で、"
                        "もう一度「✅ 認証する」を押せます。",
                    ),
                    ephemeral=True,
                )
                return
            await interaction.response.send_modal(MathVerifyModal(challenge.question))
            return
        # 既に認証済みでも grant() を通す（前回未認証ロールを外せなかった場合のやり直しができる）。
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.grant(member)
        await interaction.followup.send(embed=self.grant_embed(result), ephemeral=True)

    # ------------------------------------------------------------------ Web 認証
    def _web_base_url(self) -> str:
        """Web 認証ページのベース URL（`/dashboard` と同じ導出）。"""
        settings = getattr(self.bot, "settings", None)
        url = getattr(settings, "dashboard_url", None)
        if isinstance(url, str) and url:
            return url.rstrip("/")
        return derive_dashboard_url().rstrip("/")

    def _web_session_secret(self) -> str:
        """設定済みの `SESSION_SECRET`（未設定なら空。解決は `services.sessions` に任せる）。"""
        settings = getattr(self.bot, "settings", None)
        return str(getattr(settings, "session_secret", "") or "")

    async def _handle_web_press(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        member: discord.Member,
        settings: verify_service.VerifySettings,
    ) -> None:
        """Web 認証方式のパネル押下: 短命・1 回限りのリンクを実行者だけに返す。"""
        settings_obj = getattr(self.bot, "settings", None)
        if settings_obj is not None and getattr(settings_obj, "web_enabled", True) is False:
            await interaction.response.send_message(
                embed=error_embed(
                    "認証できません",
                    "Web 認証は Web ダッシュボードが無効（`WEB_ENABLED=false`）のため使えません。"
                    "サーバーの管理者に連絡してください。",
                ),
                ephemeral=True,
            )
            return
        try:
            secret = await verify_service.web_token_secret(self.bot.db, self._web_session_secret())
            token, request = await verify_service.issue_web_request(
                self.bot.db, guild.id, member.id, settings.version, secret
            )
        except Exception:
            logger.exception("Web 認証リンクを発行できませんでした guild=%s user=%s", guild.id, member.id)
            await interaction.response.send_message(
                embed=error_embed(
                    "認証できません", "Web 認証のリンクを発行できませんでした。時間をおいてもう一度お試しください。"
                ),
                ephemeral=True,
            )
            return
        url = f"{self._web_base_url()}/verify/{token}"
        minutes = verify_service.WEB_TOKEN_TTL_SECONDS // 60
        embed = success_embed(
            "Web 認証のリンクを発行しました",
            "下のボタン（またはリンク）から Web 認証ページを開き、Discord でログインして"
            f"「認証する」を押してください。\n\n{url}",
        )
        field(embed, "有効期限", f"{minutes} 分間（1 回だけ使えます）", inline=True)
        field(embed, "対象", discord.utils.escape_markdown(guild.name), inline=True)
        field(
            embed,
            "プライバシー",
            "Discord のログインで確認するのは、あなたの Discord ユーザー ID とこのサーバーの"
            "メンバーであることだけです。IP アドレスや端末情報は取得・保存しません。",
            inline=False,
        )
        view: discord.ui.View = discord.ui.View(timeout=verify_service.WEB_TOKEN_TTL_SECONDS)
        view.add_item(discord.ui.Button(label="Web 認証ページを開く", style=discord.ButtonStyle.link, url=url))
        await interaction.response.send_message(
            embed=embed, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )
        logger.info("Web 認証リンクを発行しました guild=%s user=%s expires=%s", guild.id, member.id, request.expires_at)

    async def handle_math_submit(self, interaction: discord.Interaction, answer: str) -> None:
        """計算問題の答えが送信されたとき。"""
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("認証できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
            )
            return
        # 3 秒の初回応答期限を DB・ロール操作で使い切らないよう、先に保留する。
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        await self._handle_math_submit(interaction, guild, member, answer)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """計算問題の Modal 提出を、登録の寿命に依存せず受け付ける。

        `custom_id` が固定の Modal を `add_view` で登録すると、1 回の提出成功で登録が
        外れ、同時に開いていたほかの人の提出が無応答になる（再起動後の常駐登録も同じ）。
        ここでは Modal を登録せず、提出の生イベントから値を取り出して処理する。
        """
        if interaction.type is not discord.InteractionType.modal_submit:
            return
        raw_data = interaction.data
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
        if data.get("custom_id") != "verify:math:answer":
            return
        answer = extract_modal_value(data.get("components"), "verify:math:input")
        if answer is None:
            return
        await self.handle_math_submit(interaction, answer)

    async def _handle_math_submit(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        member: discord.Member,
        answer: str,
    ) -> None:
        if member.bot:
            await self.deny(interaction, guild, "Bot のアカウントは認証できません。", reason="bot_user")
            return
        settings = await verify_service.get_settings(self.bot.db, guild.id)
        if not settings.enabled or not settings.configured or not settings.posted or settings.mode != "math":
            await self.deny(
                interaction,
                guild,
                "いまは認証を受け付けていません（停止したか、認証方式が変わりました）。"
                "答えの判定はしていません。サーバーの管理者に連絡してください。",
                reason="disabled",
            )
            return
        status, challenge = await verify_service.submit_answer(
            self.bot.db, guild.id, member.id, answer, settings_version=settings.version
        )
        if status == "ok":
            result = await self.grant(member, expected_version=settings.version)
            await interaction.followup.send(embed=self.grant_embed(result), ephemeral=True)
            return
        if status == "wrong":
            await self.record_denied(guild, member, settings, reason="math_wrong")
            remaining = challenge.remaining_attempts if challenge is not None else 0
            await interaction.followup.send(
                embed=error_embed(
                    "答えが違います",
                    f"もう一度「✅ 認証する」を押すと、新しい問題が出ます（あと {remaining} 回）。",
                ),
                ephemeral=True,
            )
            return
        if status == "locked":
            await self.record_denied(guild, member, settings, reason="math_locked")
            wait_seconds = verify_service.seconds_left(challenge) if challenge is not None else 0
            await interaction.followup.send(
                embed=warning_embed(
                    "挑戦回数の上限に達しました",
                    f"あと約 {max(1, wait_seconds // 60)} 分待つと、もう一度「✅ 認証する」を押せます。",
                ),
                ephemeral=True,
            )
            return
        if status == "stale":
            await self.record_denied(guild, member, settings, reason="math_stale")
            await interaction.followup.send(
                embed=warning_embed(
                    "設定が変わったため、やり直してください",
                    "認証の設定が変更されました。もう一度「✅ 認証する」を押してください。",
                ),
                ephemeral=True,
            )
            return
        if status == "expired":
            await self.record_denied(guild, member, settings, reason="math_expired")
            await interaction.followup.send(
                embed=warning_embed("問題の有効期限が切れました", "もう一度「✅ 認証する」を押してください。"),
                ephemeral=True,
            )
            return
        await self.record_denied(guild, member, settings, reason="math_missing")
        await interaction.followup.send(
            embed=warning_embed("問題が見つかりません", "もう一度「✅ 認証する」を押してください。"), ephemeral=True
        )

    def grant_embed(self, result: GrantResult) -> discord.Embed:
        """付与結果を Embed にする（成功・すでに認証済み・部分成功・失敗）。"""
        if result.status == GRANT_OK:
            return success_embed("認証が完了しました", "サーバーのチャンネルを利用できます。ようこそ！")
        if result.status == GRANT_ALREADY:
            return info_embed("すでに認証済みです", result.message or "認証済みロールは付いています。")
        if result.status == GRANT_PARTIAL:
            return warning_embed(
                "認証は完了しましたが、未認証ロールを外せませんでした",
                result.message or "サーバーの管理者に連絡してください。",
            )
        return error_embed("認証できませんでした", result.message or "ロールを付与できませんでした。")

    async def grant(self, member: discord.Member, *, expected_version: str | None = None) -> GrantResult:
        """認証済みロールを付け、未認証ロールを外す（fail-closed・冪等）。

        ロックの中で設定を読み直し、次の順で確かめてから付与する。

        1. 現在も有効・設定済み・投稿済みか（停止・削除された古いリクエストは配らない）
        2. メンバーを取り直し、Bot でないか・隔離されていないか
        3. 認証済みロールが存在し、危険な権限・階層・予約ロールの条件を満たすか
        4. すでに持っているか（持っていれば付与しない。未認証ロールの解除だけ続ける）

        付与の応答が成功でも、取り直したメンバーにロールが付いていなければ失敗として扱う。
        """
        guild = member.guild
        if member.bot:
            return GrantResult(GRANT_ERROR, "Bot のアカウントは認証できません。")
        try:
            async with self._user_grant_lock(guild.id, member.id):
                settings = await verify_service.get_settings(self.bot.db, guild.id)
                if expected_version is not None and settings.version != expected_version:
                    # 出題に正解してから付与までの間に設定が変わった（古い問題の正解で配らない）。
                    await self.record_denied(guild, member, settings, reason="math_stale")
                    return GrantResult(
                        GRANT_ERROR,
                        "正解を確認したあとに認証の設定が変わりました。もう一度「✅ 認証する」を押してください。",
                    )
                if not settings.enabled or not settings.configured or not settings.posted:
                    await self.record_denied(guild, member, settings, reason="disabled")
                    return GrantResult(
                        GRANT_ERROR,
                        "認証は現在受け付けていません（停止したか、パネルが削除されました）。"
                        "サーバーの管理者に連絡してください。",
                    )
                fresh = await fresh_member(guild, member)
                if fresh is None:
                    await self.record_denied(guild, member, settings, reason="member_lookup_failed")
                    return GrantResult(
                        GRANT_ERROR, "サーバーのメンバー情報を取得できませんでした。時間をおいてお試しください。"
                    )
                settings_row = await guild_settings.get_settings(self.bot.db, guild.id)
                if settings_row.quarantine_role_id is not None and any(
                    role.id == settings_row.quarantine_role_id for role in fresh.roles
                ):
                    await self.record_denied(guild, fresh, settings, reason="quarantined")
                    return GrantResult(
                        GRANT_ERROR,
                        "隔離中のため認証できません。サーバーの管理者に連絡してください。",
                    )
                role = guild.get_role(settings.verified_role_id) if settings.verified_role_id else None
                if role is None:
                    await self.record_denied(guild, fresh, settings, reason="role_missing")
                    return GrantResult(
                        GRANT_ERROR,
                        "認証済みロールが見つかりません（削除された可能性があります）。サーバーの管理者に連絡してください。",
                    )
                already = any(held.id == role.id for held in fresh.roles)
                if not already:
                    problem = role_assign_problem(
                        guild, role, actor=None, allow_private_channels=True
                    ) or reserved_role_problem(role, settings_row)
                    if problem:
                        await self.record_denied(guild, fresh, settings, reason="role_not_allowed", detail=problem)
                        return GrantResult(GRANT_ERROR, problem)
                    try:
                        await fresh.add_roles(role, reason="認証パネル（認証完了）")
                    except discord.Forbidden:
                        await self.record_denied(guild, fresh, settings, reason="forbidden")
                        return GrantResult(
                            GRANT_ERROR,
                            "Bot が認証済みロールを付与できません。Bot のロールが対象より下にあるか、"
                            "「ロールの管理」権限がありません。サーバーの管理者に連絡してください。",
                        )
                    except discord.HTTPException:
                        logger.exception("認証ロールの付与に失敗しました guild=%s user=%s", guild.id, fresh.id)
                        await self.record_denied(guild, fresh, settings, reason="http_error")
                        return GrantResult(
                            GRANT_ERROR,
                            "Discord 側のエラーでロールを付与できませんでした。時間をおいてもう一度お試しください。",
                        )
                    # `add_roles()` は API 呼び出しのあとメンバーのロールキャッシュを更新しない
                    # ことがあるため、キャッシュではなく Discord から取り直して確認する。
                    try:
                        confirmed = await guild.fetch_member(fresh.id)
                    except discord.HTTPException:
                        # 確認の取得に失敗しても、付与の REST 呼び出し自体は成功している。
                        logger.warning(
                            "付与後のメンバー確認に失敗しました（付与は成功として扱います） guild=%s user=%s",
                            guild.id,
                            fresh.id,
                        )
                        confirmed = None
                    if confirmed is not None:
                        if not any(held.id == role.id for held in confirmed.roles):
                            # 応答が成功でも実際に付いていない場合は成功として扱わない（fail-closed）。
                            await self.record_denied(guild, fresh, settings, reason="role_not_applied")
                            return GrantResult(
                                GRANT_ERROR,
                                "ロールを付与できたか確認できませんでした。サーバーの管理者に連絡してください。",
                            )
                        fresh = confirmed
                # 未認証ロールは「付与が済んでから」外す。予約ロール（管理者/Mod・除外・隔離）は外さない。
                warning = await self._remove_unverified(guild, fresh, settings, settings_row)
                if warning:
                    await self.record_partial(guild, fresh, settings, warning)
                    return GrantResult(GRANT_PARTIAL, warning)
                if already:
                    return GrantResult(GRANT_ALREADY, None)
                await self.record_verified(guild, fresh, settings)
                return GrantResult(GRANT_OK, None)
        except Exception:
            logger.exception("認証の処理中に例外が発生しました guild=%s user=%s", guild.id, member.id)
            await self.record_denied(guild, member, None, reason="unexpected_error")
            return GrantResult(GRANT_ERROR, "認証の確認中に問題が発生しました。時間をおいてもう一度お試しください。")

    async def _remove_unverified(
        self,
        guild: discord.Guild,
        member: discord.Member,
        settings: verify_service.VerifySettings,
        settings_row: guild_settings.GuildSettings,
    ) -> str | None:
        """未認証ロールを外す（外せない・外してはいけない理由を返す）。"""
        if settings.unverified_role_id is None:
            return None
        unverified = guild.get_role(settings.unverified_role_id)
        if unverified is None or not any(held.id == unverified.id for held in member.roles):
            return None
        # 付与の REST を待つ間に管理者が予約ロール（管理者/Mod・除外・隔離）を変えている
        # 可能性があるため、外す直前に最新の設定で読み直す。
        settings_row = await guild_settings.get_settings(self.bot.db, guild.id)
        if problem := reserved_role_problem(unverified, settings_row):
            logger.warning(
                "未認証ロールが予約ロールと重なるため外しませんでした guild=%s user=%s role=%s",
                guild.id,
                member.id,
                unverified.id,
            )
            return (
                f"未認証ロール `{unverified.name}` を外しませんでした（{problem}）。"
                "認証済みロールは付いています。サーバーの管理者に、認証の設定を見直してもらってください。"
            )
        # 保存後にロールが危険な権限・チャンネル上書き・階層へ変わっていないかを、外す直前に
        # 最新の状態で確かめる（外す側には非公開チャンネル閲覧の例外を付けない）。
        if problem := role_assign_problem(guild, unverified, actor=guild.me, allow_private_channels=False):
            logger.warning(
                "未認証ロールが危険な状態になったため外しませんでした guild=%s user=%s role=%s",
                guild.id,
                member.id,
                unverified.id,
            )
            return (
                f"未認証ロール `{unverified.name}` を外しませんでした（{problem}）。"
                "認証済みロールは付いています。サーバーの管理者に、認証の設定を見直してもらってください。"
            )
        try:
            await member.remove_roles(unverified, reason="認証パネル（未認証ロールの解除）")
        except discord.Forbidden:
            logger.warning(
                "未認証ロールを外せませんでした（権限） guild=%s user=%s role=%s", guild.id, member.id, unverified.id
            )
            return (
                f"未認証ロール `{unverified.name}` を外せませんでした（Bot の権限またはロールの位置）。"
                "認証済みロールは付いています。もう一度押すと、外す処理だけをやり直します。"
            )
        except discord.HTTPException:
            logger.exception(
                "未認証ロールを外せませんでした guild=%s user=%s role=%s", guild.id, member.id, unverified.id
            )
            return (
                f"未認証ロール `{unverified.name}` を外せませんでした（Discord 側のエラー）。"
                "もう一度押すと、外す処理だけをやり直します。"
            )
        return None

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

    async def record_partial(
        self,
        guild: discord.Guild,
        member: discord.Member,
        settings: verify_service.VerifySettings,
        problem: str,
    ) -> None:
        """認証済みロールは付いたが未認証ロールを外せなかったことを残す。"""
        await self._record(
            guild,
            event_type="verify_partial",
            actor=member,
            settings=settings,
            detail={
                "mode": settings.mode,
                "verified_role_id": settings.verified_role_id,
                "unverified_role_id": settings.unverified_role_id,
                "problem": problem,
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
    async def web_complete(
        self,
        guild_id: int,
        user_id: int,
        *,
        expected_version: str | None = None,
        token_hash: str | None = None,
        actor_name: str | None = None,
    ) -> dict[str, Any]:
        """Web 認証ページの確認 POST から呼ばれる（トークンの検証・予約は Web 側で済ませる）。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {
                "ok": False,
                "status": "error",
                "granted": False,
                "message": "Bot がこのサーバーに参加していません。",
            }
        member = guild.get_member(int(user_id))
        if member is None:
            try:
                member = await guild.fetch_member(int(user_id))
            except discord.HTTPException:
                member = None
        if member is None:
            return {
                "ok": False,
                "status": "error",
                "granted": False,
                "message": "サーバーのメンバーが見つかりません（退出した可能性があります）。",
            }
        if not expected_version:
            # 発行時の設定の世代が無いリンクは、設定変更後の古い要求を見分けられないため拒否する。
            return {
                "ok": False,
                "status": "error",
                "granted": False,
                "message": "認証の設定を確認できませんでした。Discord の認証パネルからもう一度リンクを発行してください。",
            }
        result = await self.grant(member, expected_version=expected_version)
        if result.granted and token_hash:
            # 完了した申請のトークンだけを待ちから外す（処理中に再発行された新しいリンクは残す）。
            with suppress(Exception):
                await verify_service.delete_web_request(self.bot.db, guild.id, member.id, token_hash=token_hash)
        logger.info(
            "Web 認証を処理しました guild=%s user=%s status=%s actor=%s",
            guild.id,
            member.id,
            result.status,
            actor_name or "-",
        )
        return {
            "ok": result.granted,
            "status": result.status,
            "granted": result.granted,
            "message": result.message,
        }

    async def _web_actor_admin_problem(self, guild: discord.Guild, actor_id: Any) -> str | None:
        """Web からの一括処理の実行者が管理者（Administrator）か確かめる（fail-closed）。"""
        if actor_id in (None, ""):
            return "実行者を確認できません。"
        try:
            actor_uid = int(actor_id)
        except (TypeError, ValueError):
            return "実行者を確認できません。"
        member = guild.get_member(actor_uid)
        if member is None:
            try:
                member = await guild.fetch_member(actor_uid)
            except discord.HTTPException:
                return "実行者を確認できません（退出したか、Discord 側のエラー）。"
        try:
            is_admin = bool(member.guild_permissions.administrator)
        except Exception:  # noqa: BLE001 - 権限を計算できない偽物・部分的な状態でも止めない
            is_admin = False
        if not is_admin:
            return "一括処理には管理者（Administrator）権限が必要です。"
        return None

    async def web_bulk_approve(
        self,
        guild_id: int,
        *,
        actor_id: Any = None,
        actor_name: str | None = None,
        limit: int = BULK_DEFAULT_LIMIT,
        expected_count: int | None = None,
        cutoff: str | None = None,
    ) -> dict[str, Any]:
        """Web ダッシュボードから一括承認する（Web の認可後も Bot 側で管理者を再確認）。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        problem = await self._web_actor_admin_problem(guild, actor_id)
        if problem:
            return {"ok": False, "reason": problem}
        actor = await self.web_actor(guild, int(actor_id)) if actor_id not in (None, "") else None
        logger.info("Web から認証待ちの一括承認を実行します guild=%s actor=%s", guild.id, actor_name or actor_id or "-")
        return await self.perform_bulk_approve(
            guild, limit=int(limit), expected_count=expected_count, cutoff=cutoff, actor=actor
        )

    async def web_bulk_reject(
        self,
        guild_id: int,
        *,
        actor_id: Any = None,
        actor_name: str | None = None,
        expected_count: int | None = None,
        cutoff: str | None = None,
    ) -> dict[str, Any]:
        """Web ダッシュボードから認証待ちを一括却下する。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        problem = await self._web_actor_admin_problem(guild, actor_id)
        if problem:
            return {"ok": False, "reason": problem}
        actor = await self.web_actor(guild, int(actor_id)) if actor_id not in (None, "") else None
        logger.info("Web から認証待ちの一括却下を実行します guild=%s actor=%s", guild.id, actor_name or actor_id or "-")
        return await self.perform_bulk_reject(guild, expected_count=expected_count, cutoff=cutoff, actor=actor)

    async def web_pending_names(self, guild_id: int, user_ids: Any) -> dict[str, Any]:
        """Web の認証待ち一覧に表示する名前を返す（DB には保存しない）。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "names": {}}
        names: dict[str, str] = {}
        for raw in list(user_ids or [])[:200]:
            try:
                uid = int(raw)
            except (TypeError, ValueError):
                continue
            member = guild.get_member(uid)
            if member is not None:
                names[str(uid)] = member.display_name
        return {"ok": True, "names": names}

    async def web_publish(
        self, guild_id: int, *, actor_id: int | None = None, actor_name: str | None = None
    ) -> dict[str, Any]:
        """Web ダッシュボードからパネルを投稿（または更新）する（実行者は Web 側で認可済み）。"""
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
        if problem := await self.web_actor_channel_problem(guild, channel, actor_id):
            return {"ok": False, "reason": problem}
        problem = await self.publish_panel(guild, channel, actor=await self.web_actor(guild, actor_id))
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
            "channel_id": refreshed.posted_channel_id,
            "created": refreshed.message_id != previous_message_id,
        }

    async def web_delete(self, guild_id: int, *, actor_id: int | None = None) -> dict[str, Any]:
        """Web ダッシュボードからパネルを削除する（登録の解除と Discord の削除を分けて返す）。"""
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        settings = await verify_service.get_settings(self.bot.db, guild_id)
        if not settings.posted and not settings.configured:
            return {"ok": False, "reason": "認証パネルが設置されていません。"}
        if settings.posted and settings.posted_channel_id is not None:
            posted_channel = guild.get_channel(int(settings.posted_channel_id))
            if isinstance(posted_channel, discord.TextChannel) and (
                problem := await self.web_actor_channel_problem(guild, posted_channel, actor_id)
            ):
                return {"ok": False, "reason": problem}
        deregistered, problem = await self.remove_panel(guild, actor=await self.web_actor(guild, actor_id))
        logger.info(
            "Web から認証パネルを削除しました guild=%s actor=%s deregistered=%s",
            guild_id,
            actor_id or "-",
            deregistered,
        )
        result: dict[str, Any] = {"ok": deregistered, "warning": problem}
        if not deregistered:
            result["reason"] = problem or "パネルを削除できませんでした。"
        return result

    async def web_actor(self, guild: discord.Guild, actor_id: int | None) -> discord.Member | None:
        """Web の実行者をサーバーメンバーとして取り出す（取得できなければ `None`）。"""
        if actor_id is None:
            return None
        member = guild.get_member(int(actor_id))
        if member is not None:
            return member
        try:
            return await guild.fetch_member(int(actor_id))
        except discord.HTTPException:
            return None

    async def web_actor_channel_problem(
        self,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel,
        actor_id: int | None,
        *,
        label: str = "この",
    ) -> str | None:
        """Web からの操作者のチャンネル可視性を、Bot 側の最新状態で確かめる。

        Web は画面を開いた時点のスナップショットで認可するため、その後チャンネルが
        非公開になると、権限を持つように見える人が操作できてしまう。Bot 側でも
        実行者を取り直して確認し、`@everyone` に非公開のチャンネルは管理者だけに許す。
        実行者を特定できない（`actor_id` 無し）ときは、Web 側の判定だけを信じる。
        """
        if actor_id is None:
            return None
        member = guild.get_member(int(actor_id))
        if member is None:
            try:
                member = await guild.fetch_member(int(actor_id))
            except discord.HTTPException:
                # 退出済み・取得失敗のときは「見えないチャンネルかもしれない」ため、
                # 管理者以外は拒否する（fail-closed）。
                return (
                    f"{label}のチャンネルで操作する実行者を確認できません（退出したか、Discord 側のエラー）。"
                    "この状態で操作するには管理者（Administrator）権限が必要です。"
                )
        try:
            is_admin = bool(member.guild_permissions.administrator)
        except Exception:  # noqa: BLE001 - 権限を計算できない偽物・部分的な状態でも止めない
            is_admin = False
        if is_admin or getattr(guild, "owner_id", None) == member.id:
            return None
        permissions = channel.permissions_for(member)
        if permissions.view_channel:
            return None
        return (
            f"<#{channel.id}> はあなたには非公開です（Web を開いた後に権限が変わった可能性があります）。"
            "このチャンネルでパネルを操作するには管理者（Administrator）権限が必要です。"
        )

    def forget_config(self, guild_id: int) -> None:
        """Web から設定を変えたときのフック（この Cog はキャッシュを持たない）。"""
        return None


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Verify(bot))
