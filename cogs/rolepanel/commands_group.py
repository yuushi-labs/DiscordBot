"""`/rolepanel` グループのルート（使い方の案内）。"""

from __future__ import annotations

from discord.ext import commands

from cogs.ui import hybrid_group, info_embed

from .base import RolePanelBase


class RolePanelGroupMixin(RolePanelBase):
    """`/rolepanel` のグループ定義。"""

    @hybrid_group(
        name="rolepanel",
        description="ボタン／セレクトでロールを付け外しできるパネルを管理します。",
        aliases=["rp"],
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def rolepanel(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "ロールパネルの使い方",
                "`/rolepanel create` でパネルを作成します（ロールを省略すると選択メニューが出ます）。\n"
                "パネルには専用 ID（Embed 左下の `パネルID: 3`）が付き、`/rolepanel add`・`remove`・"
                "`edit`・`delete`・`repost` はこの ID で操作できます。`/rolepanel list` で一覧を確認できます。",
            ),
            mention_author=False,
        )
