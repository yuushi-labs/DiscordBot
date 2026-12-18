"""`/tempvoice` のコマンド群（使い方・設定・状態・有効/無効・削除）と設定削除の確認処理。"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import error_embed, field, hybrid_group, info_embed, success_embed, warning_embed
from services import tempvoice as tempvoice_service
from services import view_state

from .base import TempVoiceBase
from .constants import DEFAULT_HUB_NAME, ChannelLookup
from .views import TempVoiceDeleteConfirmView

logger = logging.getLogger(__name__)


class CommandsMixin(TempVoiceBase):
    """`/tempvoice` グループと、設定の削除の確認ハンドラ。"""

    @hybrid_group(
        name="tempvoice",
        description="自動ボイスチャンネル（ハブ VC に入ると自分の部屋ができる機能）を設定します。",
        invoke_without_command=True,
        fallback="guide",
    )
    @commands.guild_only()
    async def tempvoice(self, ctx: commands.Context) -> None:
        await self.send_guide(ctx)

    async def send_guide(self, ctx: commands.Context) -> None:
        """使い方の案内（`/tempvoice`・`/tempvoice guide`・`.!tempvoice` で共通）。"""
        await ctx.reply(
            embed=info_embed(
                "自動ボイスチャンネルの使い方",
                "`/tempvoice setup` でハブ VC（例: ➕ 部屋を作る）を決めると、その VC に入った人が"
                "自分の部屋を作れるようになります。\n"
                "`/tempvoice status` で状態、`/tempvoice enable` / `disable` で ON/OFF、"
                "`/tempvoice delete` で設定を削除できます。\n\n"
                "部屋主は投稿されたコントロールパネルから、ロック・非表示・人数制限・部屋名の変更・"
                "部屋主の譲渡・メンバーのキックができます。",
            ),
            mention_author=False,
        )

    @tempvoice.command(
        name="setup", description="自動ボイスチャンネルを設置します（ハブ VC に入ると自分の部屋ができます）。"
    )
    @app_commands.describe(
        hub_channel="入室すると部屋が作られるハブのボイスチャンネル（省略すると「➕ 部屋を作る」を作成）",
        category="部屋を作るカテゴリ（省略するとハブ VC と同じカテゴリ）",
        panel_channel="部屋主用のコントロールパネルを投稿するテキストチャンネル（省略すると実行したチャンネル）",
        name_template="部屋名のテンプレート（{user} は表示名・{username} はユーザー名。例: {user} の部屋）",
        user_limit="部屋の既定の人数制限（0 = 無制限・最大 99）",
        max_rooms="サーバー全体で同時に作れる部屋の上限（1〜100・既定 20）",
    )
    @commands.has_guild_permissions(manage_channels=True)
    async def setup(
        self,
        ctx: commands.Context,
        hub_channel: discord.VoiceChannel | None = None,
        category: discord.CategoryChannel | None = None,
        panel_channel: discord.TextChannel | None = None,
        name_template: str | None = None,
        user_limit: int = tempvoice_service.DEFAULT_USER_LIMIT,
        max_rooms: int = tempvoice_service.DEFAULT_MAX_ROOMS,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        problem = self.bot_permission_problem(guild)
        if problem:
            await ctx.reply(embed=error_embed("設置できません", problem), mention_author=False)
            return
        target_category = category or (hub_channel.category if hub_channel is not None else None)
        # 設定には「明示されたカテゴリ」だけを保存する（省略時はハブの現在のカテゴリに追従させる）。
        saved_category = int(category.id) if category is not None else None
        panel = panel_channel or ctx.channel
        if not isinstance(panel, discord.TextChannel):
            await ctx.reply(
                embed=error_embed(
                    "設置できません",
                    "コントロールパネルの投稿先にはテキストチャンネルを指定してください"
                    "（ボイスチャンネルのチャットには Bot から投稿できません）。",
                ),
                mention_author=False,
            )
            return
        panel_permissions = panel.permissions_for(guild.me)
        if not panel_permissions.send_messages or not panel_permissions.embed_links:
            missing = "メッセージを送る" if not panel_permissions.send_messages else "埋め込みリンクを貼る"
            await ctx.reply(
                embed=error_embed("設置できません", f"{panel.mention} に{missing}権限がありません。"),
                mention_author=False,
            )
            return
        try:
            template = tempvoice_service.clean_name_template(name_template)
            limit = tempvoice_service.validate_user_limit(user_limit)
            room_limit = tempvoice_service.validate_max_rooms(max_rooms)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        if hub_channel is not None:
            if await tempvoice_service.get_room(self.bot.db, hub_channel.id) is not None:
                await ctx.reply(
                    embed=error_embed(
                        "設置できません",
                        f"{hub_channel.mention} は自動で作られた部屋です。ハブには別のボイスチャンネルを選んでください。",
                    ),
                    mention_author=False,
                )
                return
            hub = hub_channel
            created_hub: discord.VoiceChannel | None = None
        else:
            try:
                hub = await guild.create_voice_channel(
                    tempvoice_service.sanitize_room_name(DEFAULT_HUB_NAME),
                    category=target_category,
                    reason=f"自動ボイスチャンネルのハブを作成（{ctx.author}）",
                )
            except discord.Forbidden:
                await ctx.reply(
                    embed=error_embed(
                        "設置できません", "ハブ VC を作る権限がありません。ボイスチャンネルを指定してください。"
                    ),
                    mention_author=False,
                )
                return
            except discord.HTTPException:
                logger.exception("ハブ VC を作成できませんでした guild=%s", guild.id)
                await ctx.reply(
                    embed=error_embed(
                        "設置できません", "ハブ VC を作成できませんでした。時間をおいてもう一度お試しください。"
                    ),
                    mention_author=False,
                )
                return
            created_hub = hub
        try:
            settings = await tempvoice_service.save_settings(
                self.bot.db,
                guild.id,
                hub_channel_id=hub.id,
                category_id=saved_category,
                panel_channel_id=panel.id,
                name_template=template,
                default_user_limit=limit,
                max_rooms=room_limit,
                delete_when_empty=True,
                cleanup_on_startup=True,
                enabled=True,
                updated_by=ctx.author.id,
            )
        except ValueError as error:
            await self.remove_unsaved_hub(guild, created_hub)
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        except Exception:  # noqa: BLE001 - 保存できなかったハブを残さない（設定の無い VC を置き去りにしない）
            logger.exception("自動ボイスチャンネルの設定を保存できませんでした guild=%s", guild.id)
            await self.remove_unsaved_hub(guild, created_hub)
            await ctx.reply(
                embed=error_embed(
                    "設置できません",
                    "設定を保存できませんでした。時間をおいてもう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        embed = success_embed("自動ボイスチャンネルを設置しました", f"{hub.mention} に入ると、自分の部屋ができます。")
        field(embed, "ハブ VC", hub.mention, inline=True)
        field(
            embed,
            "部屋のカテゴリ",
            target_category.name if target_category is not None else "指定なし（サーバーの最上位）",
            inline=True,
        )
        field(embed, "コントロールパネル", panel.mention, inline=True)
        field(embed, "部屋名", f"`{settings.name_template}`", inline=True)
        field(embed, "既定の人数制限", "無制限" if not limit else f"{limit} 人", inline=True)
        field(embed, "同時に作れる部屋", f"{room_limit} 室", inline=True)
        field(
            embed,
            "あとから変える",
            "`/tempvoice status` で状態、`/tempvoice disable` で停止、`/tempvoice delete` で削除できます。"
            "Web ダッシュボードの「🧩 機能設定 → 🔊 自動ボイス」からも変更できます。",
            inline=False,
        )
        if problem := self.overwrite_permission_problem(guild):
            # 部屋の作成自体はできるため、設置は止めずに「ロック・非表示が使えない」ことを伝える。
            field(embed, "⚠️ 注意", problem, inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    @tempvoice.command(name="status", description="自動ボイスチャンネルの設定と、動かない原因を表示します。")
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
        viewer = ctx.author if isinstance(ctx.author, discord.Member) else None
        can_manage = viewer is not None and viewer.guild_permissions.manage_channels
        embed = await self.status_embed(guild, settings, rooms, show_rooms=can_manage)
        await ctx.reply(embed=embed, mention_author=False)

    @tempvoice.command(
        name="enable", description="自動ボイスチャンネルを有効にします（ハブ VC への入室で部屋を作ります）。"
    )
    @commands.has_guild_permissions(manage_channels=True)
    async def enable(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        if not settings.configured:
            await ctx.reply(
                embed=error_embed("変更できません", "先に `/tempvoice setup` でハブ VC を設定してください。"),
                mention_author=False,
            )
            return
        problem = self.bot_permission_problem(guild) or self.hub_problem(guild, settings)
        if problem:
            await ctx.reply(embed=error_embed("有効にできません", problem), mention_author=False)
            return
        updated = await tempvoice_service.set_enabled(self.bot.db, guild.id, True, updated_by=ctx.author.id)
        if updated is None:
            await ctx.reply(
                embed=error_embed("変更できません", "先に `/tempvoice setup` で設定してください。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed(
                "自動ボイスチャンネルを有効にしました", f"{self.hub_label(guild, updated)} に入ると部屋ができます。"
            ),
            mention_author=False,
        )

    @tempvoice.command(name="disable", description="自動ボイスチャンネルを停止します（新しい部屋を作らなくします）。")
    @commands.has_guild_permissions(manage_channels=True)
    async def disable(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        if not settings.configured:
            await ctx.reply(
                embed=error_embed("変更できません", "自動ボイスチャンネルが設定されていません。"), mention_author=False
            )
            return
        await tempvoice_service.set_enabled(self.bot.db, guild.id, False, updated_by=ctx.author.id)
        embed = warning_embed(
            "自動ボイスチャンネルを停止しました",
            "ハブ VC に入っても新しい部屋は作りません。すでにある部屋はそのまま使え、"
            "全員が退出すると自動で片付けます。再開するときは `/tempvoice enable` を実行してください。",
        )
        await ctx.reply(embed=embed, mention_author=False)

    @tempvoice.command(
        name="delete", description="自動ボイスチャンネルの設定を削除します（作成した部屋も片付けます）。"
    )
    @commands.has_guild_permissions(manage_channels=True)
    async def delete(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
        if not settings.configured and not rooms:
            await ctx.reply(
                embed=error_embed("削除できません", "自動ボイスチャンネルが設定されていません。"), mention_author=False
            )
            return
        embed = warning_embed(
            "自動ボイスチャンネルを削除しますか？",
            f"設定と、いまある部屋 {len(rooms)} 室・コントロールパネルを削除します。"
            "ハブ VC 自体は残るので、必要なら Discord から手動で削除してください。",
        )
        message = await ctx.reply(embed=embed, view=TempVoiceDeleteConfirmView(), mention_author=False)
        # 確認は「実行した本人・そのときの設定」に結び付ける（古い確認で別の部屋を消さない）。
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind="tempvoice:delete",
            payload={"actor_id": ctx.author.id, "version": settings.version},
        )

    async def handle_delete_confirmation(self, interaction: discord.Interaction, *, confirm: bool) -> None:
        """`/tempvoice delete` の確認ボタン（実行者・設定の世代・1 回だけを検証する）。"""
        guild = interaction.guild
        message = interaction.message
        if guild is None or message is None:
            await self.respond(interaction, error_embed("操作できません", "サーバー内で操作してください。"))
            return
        actor = interaction.user
        if actor.bot or not (isinstance(actor, discord.Member) and actor.guild_permissions.manage_channels):
            await self.respond(
                interaction, error_embed("削除できません", "この操作には「チャンネルを管理」の権限が必要です。")
            )
            return
        await self.defer(interaction)
        settings = await tempvoice_service.get_settings(self.bot.db, guild.id)
        state = await view_state.get(self.bot.db, message.id)
        valid = (
            state is not None
            and state.kind == "tempvoice:delete"
            and int(state.payload.get("actor_id") or 0) == actor.id
            and str(state.payload.get("version") or "") == settings.version
        )
        if not valid:
            await self.respond(
                interaction,
                warning_embed(
                    "この確認は使えません",
                    "確認を作った本人・そのときの設定のときだけ削除できます。"
                    "もう一度 `/tempvoice delete` を実行してください。",
                ),
            )
            return
        if not confirm:
            # キャンセルも同じ取得規則（二重押下で片方が削除へ進まない）。
            if await view_state.claim(self.bot.db, message.id, "tempvoice:delete", status="canceled") is None:
                await self.respond(
                    interaction,
                    warning_embed("この確認は使えません", "この確認はすでに処理が進んでいます。"),
                )
                return
            await view_state.delete(self.bot.db, message.id)
            await self.respond(interaction, info_embed("削除をやめました", "設定はそのまま残っています。"))
            await self.disable_confirmation(interaction)
            return
        # 同じ確認を続けて押されても、取得できた 1 回だけが削除を進める（状態を原子的に遷移させる）。
        claimed = await view_state.claim(self.bot.db, message.id, "tempvoice:delete")
        if claimed is None:
            await self.respond(
                interaction,
                warning_embed("この確認は使えません", "この確認はすでに実行中か、実行済みです。"),
            )
            return
        # 新しい部屋が作られないよう停止してから、作成と同じギルド単位のロックで片付ける。
        # 停止も、確認したときの世代のままのときだけ行う（確かめたあとに保存された設定を止めない）。
        stopped = await tempvoice_service.set_enabled(
            self.bot.db, guild.id, False, updated_by=actor.id, expected_version=settings.version
        )
        if stopped is None:
            latest = await tempvoice_service.get_settings(self.bot.db, guild.id)
            if latest.version != settings.version:
                # 確認のあとに別の人が設定を保存した。新しい設定は止めず、部屋も片付けない。
                await view_state.delete(self.bot.db, message.id)
                await self.respond(
                    interaction,
                    warning_embed(
                        "設定が変わったため削除しませんでした",
                        "確認したあとに別の人が設定を保存しました。画面を開き直して、"
                        "もう一度 `/tempvoice delete` を実行してください。",
                    ),
                )
                await self.disable_confirmation(interaction)
                return
        # 設定が無い（前回の削除で設定だけ消えた・ハブ未設定）再試行では `stopped` が None になる。
        stopped_version = stopped.version if stopped is not None else None
        failed: list[str] = []
        async with self._guild_lock(guild.id):
            rooms = await tempvoice_service.list_rooms(self.bot.db, guild.id)
            for room in rooms:
                lookup_state, channel = await self.lookup_voice_channel(guild, room.channel_id)
                if lookup_state is ChannelLookup.UNKNOWN:
                    # 実在するか確かめられない。行を残して、次の掃除・削除で確かめる。
                    failed.append(room.name or str(room.channel_id))
                    continue
                if lookup_state is ChannelLookup.FOUND and not await self.delete_channel(
                    channel, reason=f"自動ボイスチャンネルの削除（{actor}）"
                ):
                    failed.append(room.name or str(room.channel_id))
                    continue
                await tempvoice_service.remove_room(self.bot.db, room.channel_id)
                self.forget_all_arrivals(room.channel_id)
                await self.delete_panel(guild, room)
            # 削除を始めたあとに別の人が保存した設定は消さない（部屋だけ片付けて設定は残す）。
            live = await tempvoice_service.get_settings(self.bot.db, guild.id)
            if stopped_version is None:
                # 開始時に有効な設定が無かった（削除済み・ハブ未設定）。片付けの間に保存された設定は
                # 消さない。設定の削除も行わない（比較の基準が無いため、消さない側に倒す）。
                settings_changed = await tempvoice_service.has_settings(self.bot.db, guild.id)
            else:
                settings_changed = live.version != stopped_version
                if not settings_changed:
                    # 世代を確かめてから削除するあいだに保存されても消さない（世代を条件に消す）。
                    deleted = await tempvoice_service.delete_settings(
                        self.bot.db, guild.id, expected_version=stopped_version
                    )
                    settings_changed = not deleted
            if settings_changed:
                logger.warning("削除中に設定が更新されたため、設定は残します guild=%s", guild.id)
        cleaned = len(rooms) - len(failed)
        embed = success_embed(
            "自動ボイスチャンネルを削除しました",
            f"設定を削除し、部屋 {cleaned} 室を片付けました。"
            f"{self.hub_label(guild, settings)} は残っているので、必要なら Discord から削除してください。",
        )
        if settings_changed:
            # 設定を残したことと、削除できなかった部屋の両方を伝える（片方を隠さない）。
            description = (
                "削除の途中で設定が保存されたため、新しい設定は消さずに残しました。"
                "必要なら、もう一度 `/tempvoice delete` を実行してください。"
            )
            if failed:
                description += (
                    f"\n\n削除できなかった部屋: {'、'.join(failed[:10])}。権限を確認して Discord から削除してください。"
                )
            # 片付けられなかった部屋があるときに「片付けた」と言わない（部屋が無いだけなら別の見出し）。
            title = "部屋は片付けましたが、設定は残しました"
            if failed and not cleaned:
                title = "設定は残しましたが、部屋を片付けられませんでした"
            elif not rooms:
                title = "設定は残しました"
            embed = warning_embed(title, description)
        elif failed:
            embed = warning_embed(
                "設定は削除しましたが、一部の部屋を削除できませんでした",
                f"削除できなかった部屋: {'、'.join(failed[:10])}。権限を確認して Discord から削除してください。",
            )
        await view_state.delete(self.bot.db, message.id)
        await self.respond(interaction, embed)
        await self.disable_confirmation(interaction)
        await self.record(guild, "tempvoice_delete", actor=actor, detail={"rooms": len(rooms), "failed": len(failed)})

    async def disable_confirmation(self, interaction: discord.Interaction) -> None:
        """使い終わった確認メッセージのボタンを外す（押し直しても何も起きないように）。"""
        message = interaction.message
        if message is None:
            return
        try:
            await message.edit(view=None)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.info("確認メッセージのボタンを外せませんでした")
