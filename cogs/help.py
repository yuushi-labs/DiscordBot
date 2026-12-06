"""`/help`（ハイブリッド）— コマンド一覧を Embed で返す。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from discord.ext import commands

from cogs.ui import field, info_embed

if TYPE_CHECKING:
    from main import DiscordBot


class Help(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="help", description="この Bot のコマンド一覧を表示します。")
    async def help_command(self, ctx: commands.Context) -> None:
        grouped: dict[str, list[str]] = {}
        for command in self.bot.walk_commands():
            if not isinstance(command, (commands.HybridCommand, commands.HybridGroup)):
                continue
            label = f"`/{command.qualified_name}` — {command.description}"
            grouped.setdefault(command.cog_name or "その他", []).append(label)

        embed = info_embed(
            "コマンド一覧",
            "スラッシュ（`/`）と `.!` プレフィックス（例: `.!help`）の両方で実行できます。",
        )
        for cog_name in sorted(grouped):
            field(embed, cog_name, "\n".join(grouped[cog_name]), inline=False)
        await ctx.reply(embed=embed, mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Help(bot))
