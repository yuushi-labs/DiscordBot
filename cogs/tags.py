"""カスタムタグ（`/tag`）— サーバーごとの定型文・FAQ を呼び出す。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    error_embed,
    group_command,
    hybrid_group,
    info_embed,
    personal_reply,
    success_embed,
    warning_embed,
)
from services import tags as tag_service

if TYPE_CHECKING:
    from main import DiscordBot


def tag_embed(name: str, content: str, *, uses: int | None = None) -> discord.Embed:
    embed = info_embed(f"タグ: {name}", _clip(content, 4000))
    if uses is not None:
        embed.set_footer(text=f"利用回数: {uses}")
    return embed


# 一覧が空のときに使う値。タグ名としては保存できない（`clean_name` の規則に合わない）ため衝突しない。
_EMPTY_VALUE = "(empty)"


class TagSelectView(discord.ui.View):
    """タグ一覧からワンタップで呼び出すセレクト（永続）。"""

    def __init__(self, tags: list[tag_service.Tag] | None = None) -> None:
        super().__init__(timeout=None)
        options = [
            discord.SelectOption(
                label=tag.name[:100],
                value=tag.name,
                description=_clip(tag.content.replace("\n", " "), 90),
            )
            for tag in (tags or [])[:25]
        ]
        if not options:
            options = [discord.SelectOption(label="タグがありません", value=_EMPTY_VALUE)]
        select: discord.ui.Select[discord.ui.View] = discord.ui.Select(
            placeholder="タグを選んで表示",
            custom_id="tag:select",
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self.show_tag  # type: ignore[method-assign]
        self.add_item(select)

    async def show_tag(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
            )
            return
        raw_data = interaction.data
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
        values = data.get("values")
        name = str(values[0]) if isinstance(values, list) and values else ""
        if not name or name == _EMPTY_VALUE:
            await interaction.response.send_message(
                embed=warning_embed("タグがありません", "`/tag set 名前 内容` で登録できます。"), ephemeral=True
            )
            return
        try:
            tag = await tag_service.get_tag(interaction.client.db, interaction.guild.id, name)  # type: ignore[attr-defined]
        except ValueError as error:
            await interaction.response.send_message(
                embed=error_embed("タグ名が正しくありません", str(error)), ephemeral=True
            )
            return
        if tag is None:
            await interaction.response.send_message(
                embed=error_embed("タグが見つかりません", f"`{name}` は削除された可能性があります。"), ephemeral=True
            )
            return
        await tag_service.increment_uses(interaction.client.db, interaction.guild.id, tag.name)  # type: ignore[attr-defined]
        content = tag_service.render_variables(
            tag.content,
            user=interaction.user.display_name,
            mention=interaction.user.mention,
            server=interaction.guild.name,
            channel=getattr(interaction.channel, "mention", "チャンネル"),
        )
        await interaction.response.send_message(
            embed=tag_embed(tag.name, content, uses=tag.uses + 1),
            allowed_mentions=discord.AllowedMentions.none(),
        )


class Tags(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(TagSelectView())

    @hybrid_group(
        name="tag",
        description="サーバー共通の定型文（タグ）を登録・呼び出しします。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def tag(self, ctx: commands.Context) -> None:
        await personal_reply(
            ctx,
            embed=info_embed(
                "タグの使い方",
                "`/tag set 名前 内容` で登録、`/tag get 名前` で呼び出します。\n"
                "`/tag list` で一覧、`/tag delete 名前` で削除できます。",
            ),
            mention_author=False,
        )

    @group_command(tag, name="set", description="タグを登録・更新します。")
    @app_commands.describe(name="タグ名（英小文字・数字・-・_ の 32 文字以内）", content="表示する内容")
    @commands.guild_only()
    async def set_tag(self, ctx: commands.Context, name: str, *, content: str) -> None:
        assert ctx.guild is not None
        can_overwrite = isinstance(ctx.author, discord.Member) and (
            ctx.author.guild_permissions.administrator or ctx.author.guild_permissions.manage_messages
        )
        try:
            tag = await tag_service.set_tag(
                self.bot.db,
                guild_id=ctx.guild.id,
                name=name,
                content=content,
                author_id=ctx.author.id,
                overwrite_allowed=bool(can_overwrite),
            )
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("登録できません", str(error)), mention_author=False)
            return
        await personal_reply(
            ctx,
            embed=success_embed(
                "タグを保存しました",
                f"`{tag.name}` を登録しました。`/tag get {tag.name}` か `/tag list` のメニューから呼び出せます。\n"
                "本文では `{user}` `{mention}` `{server}` `{channel}` が使えます。",
            ),
            mention_author=False,
        )

    @group_command(tag, name="get", description="登録したタグを表示します。")
    @app_commands.describe(name="タグ名")
    @commands.guild_only()
    async def get_tag(self, ctx: commands.Context, name: str) -> None:
        assert ctx.guild is not None
        try:
            tag = await tag_service.get_tag(self.bot.db, ctx.guild.id, name)
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("タグ名が正しくありません", str(error)), mention_author=False)
            return
        if tag is None:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "タグが見つかりません", f"`{name}` は登録されていません。`/tag list` で確認できます。"
                ),
                mention_author=False,
            )
            return
        await tag_service.increment_uses(self.bot.db, ctx.guild.id, tag.name)
        content = tag_service.render_variables(
            tag.content,
            user=ctx.author.display_name,
            mention=ctx.author.mention,
            server=ctx.guild.name,
            channel=getattr(ctx.channel, "mention", "チャンネル"),
        )
        embed = tag_embed(tag.name, content, uses=tag.uses + 1)
        embed.set_footer(text=f"利用回数: {tag.uses + 1} ・ {{user}} {{mention}} {{server}} {{channel}} が使えます")
        await personal_reply(
            ctx,
            embed=embed,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @group_command(tag, name="list", description="このサーバーのタグ一覧を表示します。")
    @commands.guild_only()
    async def list_tags(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        tags = await tag_service.list_tags(self.bot.db, ctx.guild.id)
        embed = info_embed("タグ一覧", f"登録数: {len(tags)} 件")
        if not tags:
            embed.add_field(name="タグなし", value="`/tag set 名前 内容` で登録できます。", inline=False)
        # 1 フィールド 1024 文字・Embed 全体 6000 文字の上限に収まるよう分割する。
        chunk: list[str] = []
        length = 0
        for tag in tags[:100]:
            item = f"`{tag.name}`"
            if chunk and length + len(item) + 1 > 1000:
                embed.add_field(name="タグ", value=" ".join(chunk), inline=False)
                chunk = []
                length = 0
            chunk.append(item)
            length += len(item) + 1
        if chunk:
            embed.add_field(name="タグ", value=" ".join(chunk), inline=False)
        view = TagSelectView(tags) if tags else None
        if view is not None:
            embed.set_footer(text="下のメニューから選ぶと、その場でタグを表示します。")
        if sum(len(str(field.value)) for field in embed.fields) > 5500:
            # それでも収まらない場合は名前だけの簡易一覧にする。
            embed.clear_fields()
            embed.add_field(
                name="タグ（名前のみ）",
                value=_clip(" ".join(f"`{tag.name}`" for tag in tags[:100]), 1024),
                inline=False,
            )
        await personal_reply(ctx, embed=embed, view=view, mention_author=False)

    @group_command(tag, name="delete", description="タグを削除します（作者またはモデレーターのみ）。")
    @app_commands.describe(name="削除するタグ名")
    @commands.guild_only()
    async def delete_tag(self, ctx: commands.Context, name: str) -> None:
        assert ctx.guild is not None
        try:
            tag = await tag_service.get_tag(self.bot.db, ctx.guild.id, name)
        except ValueError as error:
            await personal_reply(ctx, embed=error_embed("タグ名が正しくありません", str(error)), mention_author=False)
            return
        if tag is None:
            await personal_reply(
                ctx, embed=error_embed("タグが見つかりません", f"`{name}` は登録されていません。"), mention_author=False
            )
            return
        # モデレーターかどうかは実際の権限で決める（作者でも権限があれば無条件に消せる）。
        is_moderator = isinstance(ctx.author, discord.Member) and (
            ctx.author.guild_permissions.administrator or ctx.author.guild_permissions.manage_messages
        )
        can_delete = is_moderator or tag.author_id == ctx.author.id
        if not can_delete:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "削除できません", "削除できるのは登録した本人か「メッセージの管理」権限を持つ人だけです。"
                ),
                mention_author=False,
            )
            return
        # モデレーターは無条件に消せるが、作者本人だけの削除は「読んだときの作者のまま」だけ消す
        # （確認してから削除するまでの間に、モデレーターがタグを差し替えていたら消さない）。
        expected_author = None if is_moderator else tag.author_id
        removed = await tag_service.delete_tag(self.bot.db, ctx.guild.id, tag.name, expected_author_id=expected_author)
        if not removed:
            # 上書きされたのか、すでに削除されていたのかを取り違えないよう、もう一度読む。
            current = await tag_service.get_tag(self.bot.db, ctx.guild.id, tag.name)
            if current is None:
                reason = "確認してから削除するまでの間に、ほかの人がこのタグを削除しました。"
            else:
                reason = (
                    "確認してから削除するまでの間に、ほかの人がこのタグを上書きしました。"
                    "`/tag get 名前` で内容を見てから、もう一度お試しください。"
                )
            await personal_reply(
                ctx,
                embed=error_embed("削除できませんでした", reason),
                mention_author=False,
            )
            return
        await personal_reply(
            ctx, embed=success_embed("タグを削除しました", f"`{tag.name}` を削除しました。"), mention_author=False
        )


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Tags(bot))
