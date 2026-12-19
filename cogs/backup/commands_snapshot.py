"""`/backup` グループと、スナップショットの作成・一覧・詳細のコマンド。"""

from __future__ import annotations

import logging
import math

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    autocomplete_allowed,
    ephemeral_public_enabled,
    error_embed,
    field,
    hybrid_group,
    info_embed,
    personal_reply,
    snapshot_payload,
    success_embed,
    tempvoice_room_ids,
    warning_embed,
)
from services import backup as backup_service

from .base import BackupMixinBase
from .constants import BACKUP_SUBCOMMANDS, LIST_EMBED_BUDGET, LIST_PAGE_SIZE, SHOW_ROLE_BUDGET, SHOW_ROLE_LIMIT
from .formatting import (
    _channel_breakdown,
    _created_by,
    _format_hash,
    _format_size,
    _format_time,
    _kind_badge,
    _remaining_slots,
    _safe_text,
)

logger = logging.getLogger(__name__)


async def backup_id_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    """保存済みバックアップを ID で補完する（一覧を見てコピーする手間をなくす）。"""
    database = getattr(interaction.client, "db", None)
    command = getattr(interaction, "command", None)
    qualified = str(getattr(command, "qualified_name", ""))
    owner_only = qualified.endswith((" restore", " delete"))
    if interaction.guild is None or database is None or not autocomplete_allowed(interaction, owner_only=owner_only):
        return []
    snapshots = await backup_service.list_snapshots(database, interaction.guild.id)
    needle = current.strip().lower()
    choices: list[app_commands.Choice[int]] = []
    for snapshot in snapshots:
        name = f"#{snapshot.id} {_kind_badge(snapshot.kind)} {_format_time(snapshot.created_at)}"
        if needle and needle not in name.lower() and needle not in str(snapshot.id):
            continue
        choices.append(app_commands.Choice(name=name[:100], value=snapshot.id))
    return choices[:25]


class SnapshotCommandsMixin(BackupMixinBase):
    """`/backup` グループとスナップショットの作成・一覧・詳細。"""

    @hybrid_group(
        name="backup",
        description="サーバー構成のバックアップを保存・確認・削除します（最大3つ）。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def backup_group(self, ctx: commands.Context) -> None:
        """引数なし（`.!backup`）は構成バックアップの作成。

        知らないサブコマンド（例: `.!backup ls` の打ち間違い）では保存しない。
        グループは引数なし実行のために未一致の語も受け取るので、ここで弾く。
        """
        if ctx.subcommand_passed:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "サブコマンドが正しくありません",
                    f"`{_safe_text(ctx.subcommand_passed)}` は見つかりません。"
                    + "・".join(f"`{name}`" for name in BACKUP_SUBCOMMANDS)
                    + " のいずれかを指定してください。（スラッシュは `/backup create` など）",
                ),
            )
            return
        await self._create(ctx)

    @backup_group.command(name="create", description="今のサーバー構成をバックアップします（最大3つ）。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def create_command(self, ctx: commands.Context) -> None:
        await self._create(ctx)

    async def _create(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            return
        ephemeral = await ephemeral_public_enabled(ctx)
        await ctx.defer(ephemeral=ephemeral)
        try:
            snapshot = await backup_service.create_snapshot(
                self.bot.db,
                guild_id=guild.id,
                payload=snapshot_payload(guild, exclude_channel_ids=await tempvoice_room_ids(self.bot.db, guild.id)),
                kind=backup_service.KIND_MANUAL,
                created_by=ctx.author.id,
            )
        except backup_service.BackupLimitReached as exc:
            await personal_reply(ctx, embed=warning_embed("バックアップを作成できません", str(exc)))
            return
        except backup_service.PayloadTooLarge as exc:
            await personal_reply(ctx, embed=error_embed("バックアップを作成できません", str(exc)))
            return
        except Exception:
            logger.exception("構成バックアップを作成できませんでした guild=%s", guild.id)
            await personal_reply(
                ctx,
                embed=error_embed("バックアップを作成できませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return
        # 保存できた時点で監査記録を残す（返信・集計が失敗しても記録を失わない）。
        await backup_service.record_created(
            self.bot.db, guild.id, snapshot, actor_id=ctx.author.id, actor_name=str(ctx.author)
        )
        try:
            manual, auto = await backup_service.slot_counts(self.bot.db, guild.id)
        except Exception:
            logger.exception("バックアップの枠を数えられませんでした guild=%s", guild.id)
            manual = auto = 0
        embed = success_embed(
            "💾 構成バックアップを保存しました",
            f"ID: `{snapshot.id}`（{_kind_badge(snapshot.kind)}）\n"
            f"ロール {snapshot.role_count} 件・チャンネル {snapshot.channel_count} 件・{_format_size(snapshot.size_bytes)}\n"
            f"枠: {_remaining_slots(manual, auto)}",
        )
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)

    @backup_group.command(name="list", description="保存済みのバックアップを一覧します（最大3つ）。")
    @app_commands.describe(page="ページ番号（1 から。1 ページ 10 件）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def list_command(self, ctx: commands.Context, page: int = 1) -> None:
        guild = ctx.guild
        if guild is None:
            return
        # 旧バージョンで 3 件を超えて保存されている場合も、ページで最後までたどれるようにする
        # （表示できないと、`/backup show` / `/backup delete` に渡す ID を知る手段が無くなる）。
        total = await backup_service.count_snapshots(self.bot.db, guild.id)
        pages = max(1, math.ceil(total / LIST_PAGE_SIZE))
        current = min(max(1, int(page)), pages)
        snapshots = await backup_service.list_snapshots(
            self.bot.db,
            guild.id,
            limit=LIST_PAGE_SIZE,
            offset=(current - 1) * LIST_PAGE_SIZE,
        )
        manual, auto = await backup_service.slot_counts(self.bot.db, guild.id)
        embed = info_embed("💾 構成バックアップ一覧", "")
        if not snapshots:
            embed.description = "まだバックアップはありません。`/backup create` で保存できます。"
        else:
            lines: list[str] = []
            for snapshot in snapshots:
                line = (
                    f"`#{snapshot.id}` {_kind_badge(snapshot.kind)} "
                    f"{_format_time(snapshot.created_at)}\n"
                    f"　ロール {snapshot.role_count}・チャンネル {snapshot.channel_count}・"
                    f"{_format_size(snapshot.size_bytes)} / 作成者 {_created_by(snapshot.created_by)}"
                )
                if len("\n".join(lines)) + len(line) > LIST_EMBED_BUDGET:
                    lines.append(f"…このページの残り {len(snapshots) - len(lines)} 件は表示できません。")
                    break
                lines.append(line)
            embed.description = "\n".join(lines)
            if total > backup_service.MAX_SLOTS:
                embed.description = (
                    embed.description + f"\n\n※ 旧バージョンで保存した分を含むため、合計 {total} 件あります。"
                    "不要なものを `/backup delete <id>` で削除すると 3 枠に戻ります。"
                )[:4096]
        field(
            embed,
            "枠",
            _remaining_slots(manual, auto)
            + "\n手動は自動保存で消えません。削除は `/backup delete <id>`（サーバーオーナー）。",
            inline=False,
        )
        field(embed, "詳細", "`/backup show <id>` で内容を確認できます。", inline=False)
        field(
            embed, "ページ", f"{current}/{pages} ページ（合計 {total} 件・1 ページ {LIST_PAGE_SIZE} 件）", inline=False
        )
        if pages > 1:
            field(embed, "次のページ", f"`/backup list page:{min(current + 1, pages)}`", inline=False)
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)

    @backup_group.command(name="show", description="バックアップの詳細を表示します。")
    @app_commands.describe(backup_id="バックアップの ID（`/backup list` で確認できます）")
    @app_commands.autocomplete(backup_id=backup_id_autocomplete)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def show_command(self, ctx: commands.Context, backup_id: int) -> None:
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
        embed = info_embed(
            f"💾 バックアップ #{snapshot.id}",
            f"{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}",
        )
        field(embed, "作成者", _created_by(snapshot.created_by))
        field(embed, "ロール", f"{snapshot.role_count} 件")
        field(embed, "チャンネル", f"{snapshot.channel_count} 件")
        field(embed, "内訳", _channel_breakdown(snapshot.payload))
        field(embed, "サイズ", _format_size(snapshot.size_bytes))
        field(embed, "ハッシュ", _format_hash(snapshot.payload_hash))
        field(embed, "形式", f"v{snapshot.schema_version}" if snapshot.schema_version else "旧形式")
        roles = snapshot.payload.get("roles")
        if isinstance(roles, list) and roles:
            # 並び順は保存時に ID 順へ正規化されるので、表示は position の高い順に直す。
            # 文字数の上限で切られても上位のロールが欠けないよう、高い順に詰める。
            named = [role for role in roles if isinstance(role, dict) and role.get("name")]
            named.sort(key=lambda role: int(role.get("position") or 0), reverse=True)
            shown: list[str] = []
            used = 0
            for role in named:
                name = _safe_text(role["name"])
                cost = len(name) + (1 if shown else 0)  # 区切りの「、」
                if len(shown) >= SHOW_ROLE_LIMIT or used + cost > SHOW_ROLE_BUDGET:
                    break
                shown.append(name)
                used += cost
            label = f"ロール名（{len(named)} 件中 {len(shown)} 件・位置の高い順）"
            field(embed, label, "、".join(shown) or "—", inline=False)
        field(embed, "種別の意味", "手動 = `/backup create`・自動 = 定期自動保存", inline=False)
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)
