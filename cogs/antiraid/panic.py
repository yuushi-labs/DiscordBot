"""緊急ロックダウン（`/panic`・確認/解除パネル）: 権限の復元・解除処理・永続 View・コマンド。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import discord
from discord.ext import commands

from cogs.ui import ensure_action, error_embed, hybrid_group, info_embed, success_embed
from services import lockdown, moderation, view_state

from .base import AntiRaidBase
from .helpers import _payload_id

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


async def _restore_channels(guild: discord.Guild, previous: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """保存済みの送信権限だけを戻す。復元できなかったチャンネルは残して返す。"""
    restored = 0
    remaining: dict[str, Any] = {}
    for channel_id, value in previous.items():
        numeric_id = _payload_id(channel_id)
        if numeric_id is None:
            # 壊れた・手で書き換えられたキーで解除全体が止まらないよう、復元対象から外す。
            logger.warning("読み取れないチャンネル ID を復元対象から除外します channel=%r", channel_id)
            continue
        channel = guild.get_channel(numeric_id)
        if channel is None:
            # ロックダウン中に削除されたチャンネルは復元対象から外す（残すと解除が終わらない）。
            logger.info("削除済みのチャンネルを復元対象から除外します channel=%s", channel_id)
            continue
        if not isinstance(channel, discord.TextChannel):
            remaining[channel_id] = value
            continue
        try:
            # 既存の上書きを残し、send_messages だけを変更前の値へ戻す。
            overwrite = channel.overwrites_for(guild.default_role)
            cast(Any, overwrite).send_messages = value
            await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="緊急ロックダウン解除")
            restored += 1
        except discord.NotFound:
            # 取得後に削除された場合も、復元できないだけで解除の完了を妨げない。
            logger.info("削除済みのチャンネルを復元対象から除外します channel=%s", channel_id)
        except discord.HTTPException:
            logger.warning("チャンネル権限の復元に失敗しました channel=%s", channel_id)
            remaining[channel_id] = value
    return restored, remaining


async def _release_lockdown(bot: DiscordBot, guild: discord.Guild) -> tuple[int, dict[str, Any], bool, int | None]:
    """ロックダウンを解除する（ギルド単位で排他し、世代を照合して復旧情報を消す）。

    パネルのボタンと `/panic off` が同時に走っても、古い解除が新しいロックダウンの
    復旧情報を消さないよう、取得した `started_at` の行だけを `finish()` で更新する。
    戻り値は (復元件数, 復元できなかったチャンネル, 完了したか, パネルのメッセージ ID)。
    """
    async with lockdown.guild_lock(guild.id):
        active = await lockdown.get_active(bot.db, guild.id)
        if active is None:
            return 0, {}, False, None
        restored, remaining = await _restore_channels(guild, active.previous)
        finished = await lockdown.finish(bot.db, guild.id, remaining=remaining, started_at=active.started_at)
        return restored, remaining, finished, active.panel_message_id


class PanicPanelView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="緊急ロックダウンを解除", style=discord.ButtonStyle.success, custom_id="antiraid:panic:off"
    )
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン解除"):
            return
        assert interaction.guild is not None
        assert interaction.message is not None
        await interaction.response.defer()
        restored, remaining, finished, _panel_message_id = await _release_lockdown(self.bot, interaction.guild)
        if finished is False:
            await interaction.edit_original_response(
                embed=info_embed(
                    "解除できませんでした",
                    "ロックダウンは解除済みか、新しいロックダウンが始まっています。`/antiraid status` で確認してください。",
                )
            )
            return
        if remaining:
            await interaction.edit_original_response(
                embed=error_embed(
                    "一部のチャンネルを復元できませんでした",
                    f"{restored} 件を復元し、{len(remaining)} 件は失敗しました。もう一度押すと残りを再試行します。",
                )
            )
            return
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。"),
            view=None,
        )


class PanicConfirmView(discord.ui.View):
    """全チャンネルをロックする前に出す確認パネル（永続）。"""

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="ロックダウンを開始", style=discord.ButtonStyle.danger, custom_id="antiraid:panic:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン"):
            return
        assert interaction.guild is not None
        assert interaction.message is not None
        # 状態を確保する前に defer する（defer の失敗で `executing` が残らないように）。
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            logger.warning("緊急ロックダウンの応答に失敗しました")
            return
        state = await view_state.claim(self.bot.db, interaction.message.id, "panic_confirm")
        if state is None:
            await interaction.followup.send(
                embed=error_embed("この確認は操作済みです", "すでに開始または中止されています。"), ephemeral=True
            )
            return
        guild = interaction.guild
        view_state.mark_active(self.bot.db, interaction.message.id)
        try:
            # 開始（元の権限の取得 → 変更）を解除と排他する。解除中に開始すると、
            # 復旧情報が消えた後に残りのチャンネルをロックしてしまうため。
            async with lockdown.guild_lock(guild.id):
                if await lockdown.get_active(self.bot.db, guild.id) is not None:
                    await interaction.edit_original_response(
                        embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"), view=None
                    )
                    await view_state.delete(self.bot.db, interaction.message.id)
                    return

                # 対象のチャンネルは一度だけ取得し、復旧情報と実際にロックする対象を一致させる。
                channels = list(guild.text_channels)
                previous: dict[str, Any] = {}
                for channel in channels:
                    previous[str(channel.id)] = channel.overwrites_for(guild.default_role).send_messages
                if await lockdown.begin(self.bot.db, guild.id, previous) is None:
                    await interaction.edit_original_response(
                        embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"), view=None
                    )
                    await view_state.delete(self.bot.db, interaction.message.id)
                    return

                locked = 0
                for channel in channels:
                    try:
                        overwrite = channel.overwrites_for(guild.default_role)
                        cast(Any, overwrite).send_messages = False
                        await channel.set_permissions(
                            guild.default_role, overwrite=overwrite, reason="緊急ロックダウン"
                        )
                        locked += 1
                    except discord.HTTPException:
                        logger.warning("チャンネルのロックに失敗しました channel=%s", channel.id)
        finally:
            view_state.unmark_active(self.bot.db, interaction.message.id)

        embed = error_embed(
            "🚨 緊急ロックダウンを開始しました",
            f"{locked} / {len(previous)} 件のテキストチャンネルで `@everyone` の送信を停止しました。\n"
            "解除するには下のボタンか `/panic off` を使います。",
        )
        message = cast(
            discord.WebhookMessage, await interaction.followup.send(embed=embed, view=PanicPanelView(self.bot))
        )
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind="panic_panel",
            payload={"channels": previous},
        )
        await lockdown.set_panel_message(self.bot.db, guild.id, message.id)
        await moderation.record(
            self.bot.db,
            guild_id=guild.id,
            user_id=0,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_LOCK,
            reason="緊急ロックダウン",
        )
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed("ロックダウンを開始しました", f"{locked} 件のチャンネルをロックしました。")
        )

    @discord.ui.button(label="中止", style=discord.ButtonStyle.secondary, custom_id="antiraid:panic:abort")
    async def abort(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン"):
            return
        if interaction.message is None or not await view_state.claim(
            self.bot.db, interaction.message.id, "panic_confirm", status="canceled"
        ):
            await interaction.response.send_message(
                embed=error_embed("この確認は操作済みです", "すでに開始または中止されています。"), ephemeral=True
            )
            return
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=info_embed("中止しました", "チャンネルはロックしていません。"), view=None
        )


class PanicCommandsMixin(AntiRaidBase):
    """`/panic`（on / off）のハイブリッドコマンド。"""

    # -- /panic -------------------------------------------------------------
    @hybrid_group(
        name="panic", description="緊急ロックダウン（新規投稿の遮断）を操作します。", invoke_without_command=True
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def panic(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed("緊急ロックダウン", "`.!panic on` で開始、`.!panic off` で解除します。"),
                mention_author=False,
            )

    @panic.command(name="on", description="全テキストチャンネルをロックし、緊急ロックダウンを開始します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_on(self, ctx: commands.Context) -> None:
        await ctx.defer()
        assert ctx.guild is not None
        active = await lockdown.get_active(self.bot.db, ctx.guild.id)
        if active is not None:
            await ctx.send(embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"))
            return
        embed = error_embed(
            "🚨 緊急ロックダウンの確認",
            f"対象: このサーバーのテキストチャンネル {len(ctx.guild.text_channels)} 件\n"
            "`@everyone` の送信権限を停止します。\n\n「ロックダウンを開始」を押すと実行します。",
        )
        message = await ctx.send(embed=embed, view=PanicConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="panic_confirm",
            payload={"channel_count": len(ctx.guild.text_channels)},
        )

    @panic.command(name="off", description="緊急ロックダウンを解除します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_off(self, ctx: commands.Context) -> None:
        await ctx.defer()
        assert ctx.guild is not None
        restored, remaining, finished, panel_message_id = await _release_lockdown(self.bot, ctx.guild)
        if finished is False:
            await ctx.send(
                embed=info_embed(
                    "解除できませんでした",
                    "ロックダウンは解除済みか、新しいロックダウンが始まっています。`/antiraid status` で確認してください。",
                )
            )
            return
        if panel_message_id is not None:
            await view_state.delete(self.bot.db, panel_message_id)
        if remaining:
            await ctx.send(
                embed=error_embed(
                    "一部のチャンネルを復元できませんでした",
                    f"{restored} 件を復元し、{len(remaining)} 件は失敗しました。`/panic off` をもう一度実行すると残りを再試行します。",
                )
            )
            return
        await ctx.send(embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。"))
