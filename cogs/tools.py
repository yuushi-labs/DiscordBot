"""便利ツール（`/dice` `/choose` `/coinflip` `/embed`）— 軽い乱数と Embed 作成。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    bot_db,
    ensure_action,
    error_embed,
    group_command,
    hybrid_command,
    hybrid_group,
    info_embed,
    parse_message_id,
    personal_reply,
    success_embed,
)
from services import tools as tools_service
from services import view_state
from services.database import Database

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def _can_post(channel: discord.TextChannel, member: discord.abc.User | discord.Member) -> bool:
    """対象チャンネルに投稿できるか（ギルド全体の権限だけでは判定できない）。"""
    if not isinstance(member, discord.Member):
        return False
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.send_messages


def _can_manage(channel: discord.TextChannel, member: discord.abc.User | discord.Member) -> bool:
    """対象チャンネルのメッセージを管理できるか。"""
    if not isinstance(member, discord.Member):
        return False
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.manage_messages


def _payload_int(value: object) -> int:
    """`view_states` の payload から整数を読む（壊れた値は 0 として扱う）。

    payload は DB の JSON なので、古い形式や手で書き換えられた行では数値でない値が
    入り得る。`int()` は `True` を 1・`12.9` を 12 にし、`Infinity`（JSON に書ける）では
    `OverflowError` を投げるため、bool・小数・読めない値はすべて 0（= 該当なし）として
    扱う。0 が有効な意味を持つ判定（編集を許可する投稿元の照合など）では
    `_payload_channel_id()` を使う。
    """
    if isinstance(value, (bool, float)):
        return 0
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        # `isdigit()` は上付き数字（`²`）も真になり `--5` も通るため、変換自体を捕まえる。
        try:
            return int(value.strip())
        except (TypeError, ValueError, OverflowError):
            return 0
    return 0


def _payload_channel_id(value: object) -> int | None:
    """投稿元チャンネルの記録を読む（未記録は 0、読み取れない値は `None`）。

    `/embed` の編集可否は「記録なし（0）は許す・別チャンネルは許さない」なので、
    読み取れない値を 0 に丸めると、壊れた行で編集を許可してしまう。ここでは区別する。
    """
    if value is None:
        return 0
    if isinstance(value, (bool, float)):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (TypeError, ValueError, OverflowError):
            return None
    return None


async def _editable_message(db: Database, channel_id: int, message_id: int) -> tuple[bool, str]:
    """`/embed edit` で編集してよいメッセージかを判定する。

    `/embed` で投稿したメッセージ（`tools_embed_post`）だけを許可する。状態を持たない
    Bot の投稿には、ロールパネル・抽選・チケット案内なども含まれるため、一律には
    許可しない（確認ボタンやパネルの表示を書き換えて対象をすり替えられてしまう）。
    """
    state = await view_state.get(db, message_id)
    if state is not None and state.kind == "tools_embed_post":
        stored_channel = _payload_channel_id(state.payload.get("channel_id"))
        if stored_channel is None:
            # 壊れた記録を「記録なし」と混同して許可しない（fail-closed）。
            return (
                False,
                "このメッセージの投稿元を読み取れないため編集できません。`/embed` から投稿し直してください。",
            )
        if stored_channel in (0, int(channel_id)):
            return True, ""
    return (
        False,
        "このメッセージは `/embed` で投稿されたものではないため編集できません"
        "（確認・パネルなどの表示を書き換えられないようにしています）。",
    )


class EmbedModal(discord.ui.Modal, title="Embed を作成"):
    """お知らせ用 Embed の入力フォーム。"""

    title_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="タイトル",
        placeholder="お知らせのタイトル",
        max_length=tools_service.MAX_TITLE,
        required=False,
    )
    description_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="本文",
        style=discord.TextStyle.paragraph,
        placeholder="本文（マークダウン可）",
        max_length=tools_service.MAX_DESCRIPTION,
        required=True,
    )
    color_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="色（16 進数・任意）",
        placeholder="#5865F2",
        max_length=8,
        required=False,
    )
    footer_input: discord.ui.TextInput[EmbedModal] = discord.ui.TextInput(
        label="フッター（任意）",
        placeholder="フッターの文字",
        max_length=200,
        required=False,
    )

    def __init__(self, *, channel: discord.TextChannel) -> None:
        super().__init__(timeout=300)
        self.target_channel = channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="Embed の投稿"):
            return
        if not _can_post(self.target_channel, interaction.user):
            await interaction.response.send_message(
                embed=error_embed("投稿できません", f"{self.target_channel.mention} に投稿する権限がありません。"),
                ephemeral=True,
            )
            return
        try:
            content = tools_service.normalize_embed(
                title=str(self.title_input.value or ""),
                description=str(self.description_input.value or ""),
                color=str(self.color_input.value or "") or None,
                footer=str(self.footer_input.value or "") or None,
            )
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("作成できません", str(error)), ephemeral=True)
            return
        embed = discord.Embed(
            title=content.title or None,
            description=content.description or None,
            color=discord.Color(content.color) if content.color is not None else None,
        )
        if content.footer:
            embed.set_footer(text=content.footer)
        try:
            sent = await self.target_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("Embed の投稿に失敗しました")
            await interaction.response.send_message(
                embed=error_embed("投稿できません", "チャンネルの権限を確認してください。"), ephemeral=True
            )
            return
        # `/embed edit` で編集できるのは、ここで投稿したメッセージだけ（保護された表示を書き換えさせない）。
        await view_state.save(
            bot_db(interaction),
            message_id=sent.id,
            guild_id=interaction.guild_id or 0,
            kind="tools_embed_post",
            payload={"channel_id": sent.channel.id, "message_id": sent.id},
        )
        await interaction.response.send_message(
            embed=success_embed("Embed を投稿しました", f"{self.target_channel.mention} に送信しました。"),
            ephemeral=True,
        )

    # discord.py 2.7.1 では `Modal.on_error` が 2 引数で呼ばれる一方、基底の
    # `BaseView.on_error` は 3 引数のため、mypy が override 非互換と判定する（実行時は 2 引数で正しい）。
    async def on_error(  # type: ignore[override]
        self, interaction: discord.Interaction[discord.Client], error: Exception
    ) -> None:
        logger.exception("Embed Modal でエラーが発生しました", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message(
                embed=error_embed("エラーが発生しました", "入力内容を確認して、もう一度お試しください。"),
                ephemeral=True,
            )


class EmbedEditModal(discord.ui.Modal, title="Embed を編集"):
    """Bot が投稿済みの Embed を後から編集するフォーム。"""

    title_input: discord.ui.TextInput[EmbedEditModal] = discord.ui.TextInput(
        label="タイトル",
        max_length=tools_service.MAX_TITLE,
        required=False,
    )
    description_input: discord.ui.TextInput[EmbedEditModal] = discord.ui.TextInput(
        label="本文",
        style=discord.TextStyle.paragraph,
        max_length=tools_service.MAX_DESCRIPTION,
        required=True,
    )
    color_input: discord.ui.TextInput[EmbedEditModal] = discord.ui.TextInput(
        label="色（16 進数・任意）",
        max_length=8,
        required=False,
    )
    footer_input: discord.ui.TextInput[EmbedEditModal] = discord.ui.TextInput(
        label="フッター（任意）",
        max_length=200,
        required=False,
    )

    def __init__(self, *, channel: discord.TextChannel, message_id: int) -> None:
        super().__init__(timeout=300)
        self.target_channel = channel
        self.message_id = message_id

    def prefill(self, embed: discord.Embed | None) -> None:
        if embed is None:
            return
        self.title_input.default = embed.title or ""
        self.description_input.default = embed.description or ""
        if embed.color is not None:
            self.color_input.default = f"#{embed.color.value:06X}"
        self.footer_input.default = embed.footer.text or ""

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="Embed の編集"):
            return
        if not _can_manage(self.target_channel, interaction.user):
            await interaction.response.send_message(
                embed=error_embed(
                    "編集できません", f"{self.target_channel.mention} のメッセージを管理する権限がありません。"
                ),
                ephemeral=True,
            )
            return
        try:
            content = tools_service.normalize_embed(
                title=str(self.title_input.value or ""),
                description=str(self.description_input.value or ""),
                color=str(self.color_input.value or "") or None,
                footer=str(self.footer_input.value or "") or None,
            )
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("保存できません", str(error)), ephemeral=True)
            return
        try:
            message = await self.target_channel.fetch_message(self.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(
                embed=error_embed("編集できません", "メッセージが見つかりません（削除された可能性があります）。"),
                ephemeral=True,
            )
            return
        if message.author.id != interaction.client.user.id:  # type: ignore[union-attr]
            await interaction.response.send_message(
                embed=error_embed("編集できません", "Bot が投稿した Embed だけ編集できます。"), ephemeral=True
            )
            return
        allowed, reason = await _editable_message(
            bot_db(interaction),
            self.target_channel.id,
            self.message_id,
        )
        if not allowed:
            await interaction.response.send_message(embed=error_embed("編集できません", reason), ephemeral=True)
            return
        embed = discord.Embed(
            title=content.title or None,
            description=content.description or None,
            color=discord.Color(content.color) if content.color is not None else None,
        )
        if content.footer:
            embed.set_footer(text=content.footer)
        try:
            await message.edit(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("Embed の編集に失敗しました")
            await interaction.response.send_message(
                embed=error_embed("編集できません", "時間をおいて再試行してください。"), ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=success_embed("Embed を更新しました", f"メッセージ ID: `{self.message_id}`"), ephemeral=True
        )

    # discord.py 2.7.1 では `Modal.on_error` が 2 引数で呼ばれる一方、基底の
    # `BaseView.on_error` は 3 引数のため、mypy が override 非互換と判定する（実行時は 2 引数で正しい）。
    async def on_error(  # type: ignore[override]
        self, interaction: discord.Interaction[discord.Client], error: Exception
    ) -> None:
        logger.exception("Embed 編集 Modal でエラーが発生しました", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message(
                embed=error_embed("エラーが発生しました", "入力内容を確認して、もう一度お試しください。"),
                ephemeral=True,
            )


class EmbedOpenView(discord.ui.View):
    """Embed 作成フォームを開くボタン（永続 View）。"""

    def __init__(self, channel: discord.TextChannel | None = None) -> None:
        super().__init__(timeout=None)
        self.target_channel = channel
        open_modal: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="Embed を作成",
            style=discord.ButtonStyle.primary,
            emoji="🖼️",
            custom_id="tools:embed:open",
        )
        open_modal.callback = self.open_modal  # type: ignore[method-assign, assignment]
        self.add_item(open_modal)

    async def open_modal(self, interaction: discord.Interaction[DiscordBot]) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="Embed の投稿"):
            return
        selected: discord.abc.GuildChannel | None = self.target_channel
        if selected is None and interaction.message is not None:
            # 再起動後も、ボタンを出したときに指定された投稿先を復元する。
            state = await view_state.get(interaction.client.db, interaction.message.id)
            saved = state.payload.get("channel_id") if state is not None else None
            if saved is not None and interaction.guild is not None:
                selected = interaction.guild.get_channel(_payload_int(saved))
                if selected is None:
                    await interaction.response.send_message(
                        embed=error_embed(
                            "投稿先が見つかりません",
                            "指定された投稿先チャンネルが削除されています。`/embed` からやり直してください。",
                        ),
                        ephemeral=True,
                    )
                    return
        channel = selected or interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("作成できません", "テキストチャンネルで実行してください。"), ephemeral=True
            )
            return
        if not _can_post(channel, interaction.user):
            await interaction.response.send_message(
                embed=error_embed("作成できません", f"{channel.mention} に投稿する権限がありません。"), ephemeral=True
            )
            return
        await interaction.response.send_modal(EmbedModal(channel=channel))


class EmbedEditOpenView(discord.ui.View):
    """プレフィックス（`.!embed edit`）から編集フォームを開くボタン（永続）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        button: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="編集フォームを開く",
            style=discord.ButtonStyle.primary,
            emoji="✏️",
            custom_id="tools:embed:edit",
        )
        button.callback = self.open_modal  # type: ignore[method-assign, assignment]
        self.add_item(button)

    async def open_modal(self, interaction: discord.Interaction[DiscordBot]) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="Embed の編集"):
            return
        if interaction.message is None or interaction.guild is None:
            return
        state = await view_state.get(interaction.client.db, interaction.message.id)
        payload = state.payload if state is not None else {}
        channel = interaction.guild.get_channel(_payload_int(payload.get("channel_id")))
        target_id = _payload_int(payload.get("message_id"))
        if not isinstance(channel, discord.TextChannel) or not target_id:
            await interaction.response.send_message(
                embed=error_embed("編集できません", "`/embed edit <メッセージID>` からやり直してください。"),
                ephemeral=True,
            )
            return
        if not _can_manage(channel, interaction.user):
            await interaction.response.send_message(
                embed=error_embed("編集できません", f"{channel.mention} のメッセージを管理する権限がありません。"),
                ephemeral=True,
            )
            return
        try:
            message = await channel.fetch_message(target_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(
                embed=error_embed("編集できません", "メッセージが見つかりません（削除された可能性があります）。"),
                ephemeral=True,
            )
            return
        if interaction.client.user is None or message.author.id != interaction.client.user.id:
            await interaction.response.send_message(
                embed=error_embed("編集できません", "Bot が投稿した Embed だけ編集できます。"), ephemeral=True
            )
            return
        allowed, reason = await _editable_message(interaction.client.db, channel.id, target_id)
        if not allowed:
            await interaction.response.send_message(embed=error_embed("編集できません", reason), ephemeral=True)
            return
        modal = EmbedEditModal(channel=channel, message_id=target_id)
        modal.prefill(message.embeds[0] if message.embeds else None)
        await interaction.response.send_modal(modal)


class Tools(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_load(self) -> None:
        self._views = [EmbedOpenView(), EmbedEditOpenView()]
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        for view in self._views:
            view.stop()
        self._views.clear()

    @hybrid_command(name="dice", description="サイコロを振ります（例: 2d6、1d20+3）。")
    @app_commands.describe(notation="サイコロの指定（省略すると 1d6）")
    async def dice(self, ctx: commands.Context, notation: str = "1d6") -> None:
        try:
            result = tools_service.roll_dice(notation)
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("振れません", str(error)))
            return
        embed = info_embed(f"🎲 {result.notation} の結果: **{result.total}**", f"出目: {result.detail}")
        embed.set_footer(text=f"{ctx.author.display_name} のダイス")
        await personal_reply(ctx, embed=embed)

    @hybrid_command(name="choose", description="候補から 1 つをランダムに選びます。")
    @app_commands.describe(options="候補（`|` または改行で区切り、2〜10 個）")
    async def choose(self, ctx: commands.Context, *, options: str) -> None:
        try:
            picked = tools_service.choose(options)
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("選べません", str(error)))
            return
        await personal_reply(ctx, embed=info_embed("🎯 選んだ結果", f"**{discord.utils.escape_markdown(picked)}**"))

    @hybrid_command(name="coinflip", description="コインを投げて表か裏を返します。")
    async def coinflip(self, ctx: commands.Context) -> None:
        result = tools_service.flip_coin()
        await personal_reply(ctx, embed=info_embed("🪙 コイントス", f"結果は **{result}** です。"))

    @hybrid_group(
        name="embed",
        description="Embed（お知らせ用の装飾メッセージ）を作成・編集します。",
        invoke_without_command=True,
        fallback="create",
    )
    @commands.guild_only()
    @app_commands.describe(channel="投稿先のチャンネル（省略すると実行したチャンネル）")
    @commands.has_guild_permissions(manage_messages=True)
    async def embed(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("作成できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if not _can_post(target, ctx.author):
            await ctx.reply(
                embed=error_embed("作成できません", f"{target.mention} に投稿する権限がありません。"),
                mention_author=False,
            )
            return
        # この View はそのメッセージ限り（`bot.add_view` には登録しない）なので、
        # Cog の停止リストに溜めない（押されるたびに無限に増えてしまう）。
        view = EmbedOpenView(target)
        message = await ctx.reply(
            embed=info_embed(
                "Embed を作成",
                f"下のボタンから入力フォームを開きます。投稿先: {target.mention}\n"
                "投稿済みの Embed を直すときは `/embed edit <メッセージID>` を使います。",
            ),
            view=view,
            mention_author=False,
        )
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id if ctx.guild else 0,
            kind="tools_embed",
            payload={"channel_id": target.id},
        )

    @group_command(embed, name="edit", description="Bot が投稿した Embed を後から編集します。")
    @app_commands.describe(
        message_id="編集する Embed のメッセージ ID",
        channel="Embed があるチャンネル（省略すると実行したチャンネル）",
    )
    @commands.has_guild_permissions(manage_messages=True)
    async def embed_edit(
        self,
        ctx: commands.Context,
        message_id: str,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("編集できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if not _can_manage(target, ctx.author):
            await ctx.reply(
                embed=error_embed("編集できません", f"{target.mention} のメッセージを管理する権限がありません。"),
                mention_author=False,
            )
            return
        try:
            target_id = parse_message_id(message_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("メッセージ ID が正しくありません", str(error)), mention_author=False)
            return
        try:
            message = await target.fetch_message(target_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            await ctx.reply(
                embed=error_embed("編集できません", "メッセージが見つかりません（削除された可能性があります）。"),
                mention_author=False,
            )
            return
        if self.bot.user is None or message.author.id != self.bot.user.id:
            await ctx.reply(
                embed=error_embed("編集できません", "Bot が投稿した Embed だけ編集できます。"), mention_author=False
            )
            return
        allowed, reason = await _editable_message(self.bot.db, target.id, target_id)
        if not allowed:
            await ctx.reply(embed=error_embed("編集できません", reason), mention_author=False)
            return
        if ctx.interaction is None:
            # プレフィックスでは Modal を直接開けないため、ボタン経由でフォームを開く。
            view = EmbedEditOpenView()
            reply = await ctx.reply(
                embed=info_embed(
                    "Embed を編集",
                    f"`{target_id}` の編集フォームを開きます。下のボタンを押してください。",
                ),
                view=view,
                mention_author=False,
            )
            await view_state.save(
                self.bot.db,
                message_id=reply.id,
                guild_id=ctx.guild.id if ctx.guild else 0,
                kind="tools_embed_edit",
                payload={"channel_id": target.id, "message_id": target_id},
            )
            return
        modal = EmbedEditModal(channel=target, message_id=target_id)
        modal.prefill(message.embeds[0] if message.embeds else None)
        await ctx.interaction.response.send_modal(modal)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Tools(bot))
