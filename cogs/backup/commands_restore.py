"""復元プレビュー（`/backup preview`・`/backup diff`）・復元・削除のコマンド。"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    ephemeral_public_enabled,
    error_embed,
    personal_reply,
    snapshot_payload,
    tempvoice_room_ids,
    warning_embed,
)
from services import backup as backup_service
from services import view_state

from .base import BackupMixinBase
from .commands_snapshot import SnapshotCommandsMixin, backup_id_autocomplete
from .constants import DELETE_KIND, RESTORE_KIND, RESTORE_TTL_SECONDS
from .embeds import preview_embed
from .formatting import _format_size, _format_time, _kind_badge
from .preview import build_restore_preview
from .views import BackupDeleteView, BackupRestoreView, _restore_expires_at, guild_owner_only

logger = logging.getLogger(__name__)


class RestoreCommandsMixin(BackupMixinBase):
    """復元プレビュー・復元・削除のコマンド。"""

    @SnapshotCommandsMixin.backup_group.command(
        name="preview", description="バックアップを復元したときの差分を表示します（サーバーは変更しません）。"
    )
    @app_commands.describe(backup_id="バックアップの ID（`/backup list` で確認できます）")
    @app_commands.autocomplete(backup_id=backup_id_autocomplete)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def preview_command(self, ctx: commands.Context, backup_id: int) -> None:
        await self._show_preview(ctx, backup_id)

    @SnapshotCommandsMixin.backup_group.command(
        name="diff", description="復元したときの差分を表示します（preview と同じ・サーバーは変更しません）。"
    )
    @app_commands.describe(backup_id="バックアップの ID（`/backup list` で確認できます）")
    @app_commands.autocomplete(backup_id=backup_id_autocomplete)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def diff_command(self, ctx: commands.Context, backup_id: int) -> None:
        await self._show_preview(ctx, backup_id)

    async def _show_preview(self, ctx: commands.Context, backup_id: int) -> None:
        """ドライラン差分を計算して表示する。**DB にも Discord にも書き込まない**。

        読み取りはバックアップ 1 行とギルドの状態（メモリ上のキャッシュ）だけ。
        `build_preview()` は純粋関数で、Embed を作って返信する以外の処理はしない。
        """
        guild = ctx.guild
        if guild is None:
            return
        # 他ギルドの ID はここで見つからない（`get_snapshot` が guild_id で絞る）。
        snapshot = await backup_service.get_snapshot(self.bot.db, guild.id, backup_id)
        if snapshot is None:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` のバックアップはありません。`/backup list` で確認してください。",
                ),
            )
            return
        try:
            backup_service.ensure_same_guild(snapshot.payload, guild.id)
        except backup_service.BackupError as exc:
            await personal_reply(ctx, embed=error_embed("復元プレビューを表示できません", str(exc)))
            return

        try:
            # 前回の復元で作った項目は、実際の ID に読み替えて「既存」として表示する
            # （実行後と同じ見え方にし、再実行で二重に作らないことを示す）。
            links = await backup_service.get_restore_links(self.bot.db, guild.id, snapshot.id)
            preview = build_restore_preview(guild, snapshot, ctx.author, links=links)
        except backup_service.BackupError as exc:
            await personal_reply(ctx, embed=error_embed("復元プレビューを表示できません", str(exc)))
            return
        except Exception:
            logger.exception("復元プレビューを作れませんでした guild=%s id=%s", guild.id, backup_id)
            await personal_reply(
                ctx,
                embed=error_embed("復元プレビューを表示できませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return
        await personal_reply(ctx, embed=preview_embed(snapshot, preview))

    @SnapshotCommandsMixin.backup_group.command(
        name="restore",
        description="バックアップからサーバー構成を安全モードで復元します（サーバーオーナーのみ）。",
    )
    @app_commands.describe(backup_id="復元するバックアップの ID（`/backup list` で確認できます）")
    @app_commands.autocomplete(backup_id=backup_id_autocomplete)
    @commands.guild_only()
    @guild_owner_only("復元")
    async def restore_command(self, ctx: commands.Context, backup_id: int) -> None:
        """安全モード復元の入口（プレビュー → 確認 Button → ID 入力 → 実行）。

        `administrator` や `manage_guild` では実行できない（サーバーオーナーだけ）。
        実行の直前にもう一度オーナーを確かめ、ギルドごとのロックで二重実行を防ぐ。
        """
        guild = ctx.guild
        if guild is None:
            return
        # スラッシュ実行のチェック失敗は別経路（`main.on_tree_error`）に出ることもあるため、
        # コマンド本体でも今の `owner_id` を確かめる（多層防御）。
        if ctx.author.id != guild.owner_id:
            await personal_reply(
                ctx,
                embed=error_embed("復元できません", "バックアップの復元はサーバーオーナーだけが行えます。"),
            )
            return
        # 他ギルドの ID はここで見つからない（`get_snapshot` が guild_id で絞る）。
        snapshot = await backup_service.get_snapshot(self.bot.db, guild.id, backup_id)
        if snapshot is None:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` のバックアップはありません。`/backup list` で確認してください。",
                ),
            )
            return
        # 復元の確認はサーバーの構成（非公開チャンネルの名前を含む）を出すため、
        # スラッシュ実行では常に実行者だけに表示する。`.!` 実行は公開の返信にしか
        # できないので、チャンネル名を伏せた状態で出す。
        ephemeral = ctx.interaction is not None
        masked = not ephemeral
        try:
            backup_service.ensure_same_guild(snapshot.payload, guild.id)
            links = await backup_service.get_restore_links(self.bot.db, guild.id, snapshot.id)
            current = snapshot_payload(guild, exclude_channel_ids=await tempvoice_room_ids(self.bot.db, guild.id))
            preview = build_restore_preview(
                guild, snapshot, ctx.author, links=links, mask_all_channels=masked, current_payload=current
            )
            plan = preview.plan or backup_service.RestorePlan(guild_id=guild.id)
            digest = backup_service.plan_digest(plan, current)
        except backup_service.BackupError as exc:
            await personal_reply(ctx, embed=error_embed("復元できません", str(exc)))
            return
        except Exception:
            logger.exception("復元の確認を作れませんでした guild=%s id=%s", guild.id, backup_id)
            await personal_reply(
                ctx,
                embed=error_embed("復元できませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return

        await ctx.defer(ephemeral=ephemeral)
        note = (
            f"下の「復元を確認する」を押すと ID の入力に進みます。ID が一致したときだけ実行します"
            f"（確認は {RESTORE_TTL_SECONDS // 60} 分で失効します）。"
        )
        if masked:
            note += "\nチャンネル名は伏せて表示しています（チャンネルへの公開返信のため）。"
        embed = preview_embed(snapshot, preview, title=f"♻️ 復元の確認 #{snapshot.id}", note=note)
        try:
            message = await ctx.send(embed=embed, view=BackupRestoreView(), ephemeral=ephemeral)
        except Exception:
            logger.exception("復元の確認を送れませんでした guild=%s id=%s", guild.id, backup_id)
            await personal_reply(
                ctx,
                embed=error_embed("復元の確認を送れませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return
        try:
            await view_state.save(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                kind=RESTORE_KIND,
                payload={
                    "backup_id": snapshot.id,
                    "guild_id": guild.id,
                    "owner_id": guild.owner_id,
                    "expires_at": _restore_expires_at(),
                    # 確認したときの差分の指紋（実行直前に作り直したプランと比べる）。
                    "plan_digest": digest,
                    # 確認・結果を実行者だけに返すか（`.!` 実行は公開になる）。
                    "ephemeral": ephemeral,
                },
            )
        except Exception:
            # 状態を保存できないとボタンが動かない。押せるままにせず、View を外して案内する。
            logger.exception("復元の確認状態を保存できませんでした guild=%s id=%s", guild.id, backup_id)
            try:
                await message.edit(view=None)
            except (discord.Forbidden, discord.HTTPException):
                logger.warning("復元の確認メッセージを更新できませんでした message=%s", getattr(message, "id", None))
            await personal_reply(
                ctx,
                embed=error_embed("復元の確認を作れませんでした", "時間をおいて、もう一度やり直してください。"),
            )

    @SnapshotCommandsMixin.backup_group.command(
        name="delete", description="バックアップを削除します（サーバーオーナーのみ）。"
    )
    @app_commands.describe(backup_id="削除するバックアップの ID（`/backup list` で確認できます）")
    @app_commands.autocomplete(backup_id=backup_id_autocomplete)
    @commands.guild_only()
    @guild_owner_only()
    async def delete_command(self, ctx: commands.Context, backup_id: int) -> None:
        guild = ctx.guild
        if guild is None:
            return
        snapshot = await backup_service.get_snapshot(self.bot.db, guild.id, backup_id)
        if snapshot is None:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` のバックアップはありません。`/backup list` で確認してください。",
                ),
            )
            return
        ephemeral = await ephemeral_public_enabled(ctx)
        await ctx.defer(ephemeral=ephemeral)
        embed = warning_embed(
            "⚠️ バックアップを削除しますか？",
            f"ID `{snapshot.id}`（{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}）\n"
            f"ロール {snapshot.role_count}・チャンネル {snapshot.channel_count}・{_format_size(snapshot.size_bytes)}\n\n"
            "この操作は取り消せません。下の「バックアップを削除」を押したときだけ削除します。",
        )
        message = await ctx.send(embed=embed, view=BackupDeleteView(), ephemeral=ephemeral)
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind=DELETE_KIND,
            payload={"backup_id": snapshot.id, "guild_id": guild.id, "owner_id": guild.owner_id},
        )
