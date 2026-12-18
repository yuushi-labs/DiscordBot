"""`/backup delete`・`/backup restore` の確認 UI（永続 View・Modal）と復元結果の記録。

View は `timeout=None` で登録し、押された時点の `guild.owner_id` を毎回検証する。
確認の状態は `view_states` に `message.id` をキーで保存する。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord.ext import commands

from cogs.ui import error_embed, info_embed, snapshot_payload, success_embed, tempvoice_room_ids, warning_embed
from services import backup as backup_service
from services import view_state

from .audit import audit_event, record_backup_deleted
from .constants import DELETE_KIND, RESTORE_KIND, RESTORE_TTL_SECONDS
from .embeds import restore_result_embed
from .formatting import _format_time
from .preview import build_restore_preview
from .restore import RestoreOutcome, _restore_lock, apply_restore_plan
from .values import _payload_int

logger = logging.getLogger(__name__)


class GuildOwnerOnly(commands.CheckFailure):
    """サーバーオーナー以外が実行したときのチェック失敗（`user_message` をそのまま案内する）。

    `commands.CheckFailure` の既定メッセージは英語の内部名を含むため、`main.py` は
    `user_message` がある場合だけそれを表示し、それ以外は日本語の定型文にする。
    """

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


def guild_owner_only(action: str = "削除"):
    """そのサーバーのオーナーだけに許可するチェック。

    Bot オーナー（`@commands.is_owner()`）ではない。押された時点の
    `guild.owner_id` で判定し、スラッシュ・プレフィックスの両方に同じ条件をかける。
    `action` は案内文に使う操作名（削除・復元など）。
    """

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return False
        if ctx.author.id != ctx.guild.owner_id:
            raise GuildOwnerOnly(f"バックアップの{action}はサーバーオーナーだけが行えます。")
        return True

    return commands.check(predicate)


class BackupDeleteView(discord.ui.View):
    """`/backup delete` の確認 Button（永続 View）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="バックアップを削除", style=discord.ButtonStyle.danger, custom_id="backup:delete:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.get(db, interaction.message.id)
        if state is None or state.kind != DELETE_KIND:
            await interaction.response.send_message(
                embed=error_embed(
                    "この確認はすでに処理されています", "`/backup list` で最新の状態を確認してください。"
                ),
                ephemeral=True,
            )
            return
        payload = state.payload or {}
        if _payload_int(payload.get("guild_id")) != interaction.guild.id:
            await interaction.response.send_message(
                embed=error_embed("削除できません", "この確認は別のサーバーのものです。"),
                ephemeral=True,
            )
            return
        try:
            backup_id = int(payload.get("backup_id") or 0)
        except (TypeError, ValueError):
            backup_id = 0
        if backup_id <= 0:
            await interaction.response.send_message(
                embed=error_embed("削除できません", "確認の内容を読み取れませんでした。もう一度やり直してください。"),
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        claimed = await view_state.claim(db, interaction.message.id, DELETE_KIND)
        if claimed is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 取得（DB の待ち）のあいだにオーナーが移譲された場合に備え、削除の直前にもう一度見る。
        if interaction.user.id != interaction.guild.owner_id:
            await view_state.release_claim(db, interaction.message.id, token=claimed.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed("削除できません", "サーバーオーナーが変わったため、削除を中止しました。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            deleted = await backup_service.delete_snapshot(db, interaction.guild.id, backup_id)
        except Exception:
            logger.exception("バックアップを削除できませんでした guild=%s id=%s", interaction.guild.id, backup_id)
            await view_state.release_claim(db, interaction.message.id, token=claimed.payload.get("claim_token"))
            await interaction.edit_original_response(
                embed=error_embed("削除できませんでした", "時間をおいて、もう一度やり直してください。"), view=None
            )
            return
        if deleted is None:
            await view_state.delete(db, interaction.message.id)
            await interaction.edit_original_response(
                embed=info_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` は、この確認を作ったあとに削除されています。`/backup list` で確認してください。",
                ),
                view=None,
            )
            return
        await view_state.delete(db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed(
                "🗑️ バックアップを削除しました",
                f"ID `{deleted.id}`（{deleted.kind_label}・{_format_time(deleted.created_at)}）を削除しました。",
            ),
            view=None,
        )
        await record_backup_deleted(interaction.client, interaction.guild, deleted, interaction.user)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="backup:delete:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        await interaction.response.defer()
        state = await view_state.claim(db, interaction.message.id, DELETE_KIND, status=view_state.STATUS_CANCELED)
        if state is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            await view_state.delete(db, interaction.message.id)
        except Exception:
            logger.exception("削除確認の状態を片付けられませんでした message=%s", interaction.message.id)
        await interaction.edit_original_response(
            embed=info_embed("削除を中止しました", "バックアップはそのまま残しています。"), view=None
        )


async def _ensure_guild_owner(interaction: discord.Interaction, *, action: str = "削除") -> bool:
    """押した人がこのサーバーのオーナーか（毎回、今の `owner_id` で検証する）。

    `guild` が無い（DM など）はサーバーオーナーが存在しないので拒否する。
    """
    if interaction.guild is None:
        await interaction.response.send_message(
            embed=error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"), ephemeral=True
        )
        return False
    if interaction.user.id != interaction.guild.owner_id:
        await interaction.response.send_message(
            embed=error_embed(f"{action}できません", f"バックアップの{action}はサーバーオーナーだけが行えます。"),
            ephemeral=True,
        )
        return False
    return True


def _state_problem(state: view_state.ViewState | None, guild_id: int, backup_id: int) -> str | None:
    """確認の状態が「このサーバー・このバックアップの未処理の確認」かどうか。"""
    if state is None or state.kind != RESTORE_KIND:
        return "この確認はすでに処理されています。必要なら `/backup restore <id>` からやり直してください。"
    if _payload_int(state.payload.get("guild_id")) != int(guild_id):
        return "この確認は別のサーバーのものです。"
    if _payload_int(state.payload.get("backup_id")) != int(backup_id):
        return "この確認は別のバックアップのものです。"
    if view_state.status_of(state) != view_state.STATUS_PENDING:
        return "この確認はすでに処理されています。必要なら `/backup restore <id>` からやり直してください。"
    return None


def _restore_expires_at() -> str:
    return (datetime.now(UTC) + timedelta(seconds=RESTORE_TTL_SECONDS)).isoformat()


def _restore_expired(state: view_state.ViewState) -> bool:
    """確認の期限が切れているか（読めない値は期限切れとして扱う＝fail-closed）。"""
    raw = state.payload.get("expires_at")
    if not raw:
        return True
    try:
        expires = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return True
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return datetime.now(UTC) >= expires


class BackupRestoreModal(discord.ui.Modal):
    """復元の最終確認（バックアップ ID の手入力）。

    Button で開く一時的な Modal。送信時に「まだサーバーオーナーか」「まだ同一ギルドか」
    「ID が一致するか」「確認の期限が切れていないか」をすべて確かめてから実行する。
    """

    def __init__(self, *, guild_id: int, backup_id: int, message_id: int) -> None:
        super().__init__(title="構成バックアップの復元", timeout=RESTORE_TTL_SECONDS)
        self.guild_id = guild_id
        self.backup_id = backup_id
        self.message_id = message_id
        self.confirm_id: discord.ui.TextInput = discord.ui.TextInput(
            label=f"確認のためバックアップ ID（{backup_id}）を入力",
            placeholder=str(backup_id),
            custom_id="backup:restore:id",
            min_length=1,
            max_length=20,
            required=True,
        )
        self.add_item(self.confirm_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        db = interaction.client.db  # type: ignore[attr-defined]
        guild = interaction.guild
        if guild is None or int(guild.id) != int(self.guild_id):
            await interaction.response.send_message(
                embed=error_embed("復元できません", "この確認は別のサーバーのものです。"), ephemeral=True
            )
            return
        if interaction.user.id != guild.owner_id:
            await interaction.response.send_message(
                embed=error_embed("復元できません", "サーバーオーナーが変わったため、復元を中止しました。"),
                ephemeral=True,
            )
            return
        if (self.confirm_id.value or "").strip() != str(self.backup_id):
            await interaction.response.send_message(
                embed=error_embed(
                    "バックアップ ID が一致しません",
                    f"復元を中止しました。実行するには `{self.backup_id}` をそのまま入力してください。",
                ),
                ephemeral=True,
            )
            return
        state = await view_state.get(db, self.message_id)
        problem = _state_problem(state, guild.id, self.backup_id)
        if problem is not None or state is None:
            await interaction.response.send_message(embed=error_embed("復元できません", problem or ""), ephemeral=True)
            return
        if _restore_expired(state):
            await _discard_restore_state(db, self.message_id)
            await interaction.response.send_message(
                embed=error_embed(
                    "確認の期限が切れています",
                    f"確認は {RESTORE_TTL_SECONDS // 60} 分で失効します。`/backup restore {self.backup_id}` からやり直してください。",
                ),
                ephemeral=True,
            )
            return
        # 確認したときと同じ見え方で結果を返す（公開の返信ならチャンネル名を伏せる）。
        masked = not bool(state.payload.get("ephemeral", False))
        expected_digest = str(state.payload.get("plan_digest") or "")

        await interaction.response.defer()
        claimed = await view_state.claim(db, self.message_id, RESTORE_KIND)
        if claimed is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        token = claimed.payload.get("claim_token")
        # 実行中の確認を「中断（結果不明）」と誤認されないようにする。
        view_state.mark_active(db, self.message_id, token=token)
        try:
            outcome = await self._run(interaction, db, guild, token=token, masked=masked, digest=expected_digest)
        finally:
            view_state.unmark_active(db, self.message_id, token=token)
        if outcome is None:
            return
        snapshot, preview, result_outcome = outcome

        # 実行後の後始末（状態の削除・元メッセージのボタン無効化・結果の報告）。
        await _discard_restore_state(db, self.message_id)
        if interaction.message is not None:
            try:
                await interaction.message.edit(view=None)
            except (discord.Forbidden, discord.HTTPException):
                logger.warning("復元の確認メッセージを更新できませんでした message=%s", self.message_id)
        result = restore_result_embed(snapshot, preview, result_outcome)
        # 監査記録は返信より先に残す（返信が届かなくても復元の事実を失わない）。
        await _record_restore(
            interaction.client,
            interaction.guild or guild,
            snapshot,
            preview,
            result_outcome,
            actor=interaction.user,
            result=result,
        )
        try:
            await interaction.followup.send(
                embed=result,
                ephemeral=not masked,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("復元の結果を送れませんでした message=%s", self.message_id)

    async def _run(
        self,
        interaction: discord.Interaction,
        db: Any,
        guild: Any,
        *,
        token: Any,
        masked: bool,
        digest: str,
    ) -> tuple[Any, Any, RestoreOutcome] | None:
        """ロックを取ってから実行直前の検証と復元を行う（失敗時は確認を戻して案内する）。"""
        lock = _restore_lock(interaction.client, guild.id)
        if lock.locked():
            await view_state.release_claim(db, self.message_id, token=token)
            await self._reply(
                interaction,
                warning_embed(
                    "ほかの復元が実行中です", "同じサーバーで復元が実行中です。終わってからやり直してください。"
                ),
            )
            return None
        await lock.acquire()
        try:
            live_guild = interaction.client.get_guild(guild.id) or guild
            try:
                # 実行直前の再検証（オーナー移譲・別ギルド・バックアップ削除に備える）。
                if int(live_guild.id) != int(self.guild_id) or live_guild.owner_id != interaction.user.id:
                    await view_state.release_claim(db, self.message_id, token=token)
                    await self._reply(
                        interaction,
                        error_embed("復元できません", "サーバーオーナーが変わったため、復元を中止しました。"),
                    )
                    return None
                snapshot = await backup_service.get_snapshot(db, live_guild.id, self.backup_id)
                if snapshot is None:
                    await view_state.release_claim(db, self.message_id, token=token)
                    await self._reply(
                        interaction,
                        error_embed(
                            "バックアップが見つかりません",
                            f"ID `{self.backup_id}` は、確認を作ったあとに削除されています。"
                            "`/backup list` で確認してください。",
                        ),
                    )
                    return None
                backup_service.ensure_same_guild(snapshot.payload, live_guild.id)
                links = await backup_service.get_restore_links(db, live_guild.id, snapshot.id)
                current = snapshot_payload(live_guild, exclude_channel_ids=await tempvoice_room_ids(db, live_guild.id))
                preview = build_restore_preview(
                    live_guild,
                    snapshot,
                    interaction.user,
                    links=links,
                    mask_all_channels=masked,
                    current_payload=current,
                )
                plan = preview.plan or backup_service.RestorePlan(guild_id=live_guild.id)
            except backup_service.BackupError as exc:
                await view_state.release_claim(db, self.message_id, token=token)
                await self._reply(interaction, error_embed("復元できません", str(exc)))
                return None
            except Exception:
                logger.exception("復元の事前確認に失敗しました guild=%s id=%s", live_guild.id, self.backup_id)
                await view_state.release_claim(db, self.message_id, token=token)
                await self._reply(
                    interaction,
                    error_embed(
                        "復元できませんでした",
                        "サーバーの状態を確認できませんでした。時間をおいて、もう一度やり直してください。",
                    ),
                )
                return None

            # 見せた差分と実行する内容が同じか（確認のあとに構成が変わっていないか）。
            # 指紋が無い・読めない確認は、見ていない変更を適用しないよう実行しない（fail-closed）。
            if not digest or backup_service.plan_digest(plan, current) != digest:
                await _discard_restore_state(db, self.message_id)
                if interaction.message is not None:
                    try:
                        await interaction.message.edit(view=None)
                    except (discord.Forbidden, discord.HTTPException):
                        logger.warning("復元の確認メッセージを更新できませんでした message=%s", self.message_id)
                await self._reply(
                    interaction,
                    error_embed(
                        "サーバーの構成が変わりました",
                        "確認したときと差分が変わったため、復元を中止しました。"
                        f"`/backup restore {self.backup_id}` で最新の差分を確認してからやり直してください。",
                    ),
                )
                return None

            # 実行の直前に、もう一度オーナーだけが実行していることを確かめる。
            if live_guild.owner_id != interaction.user.id:
                await view_state.release_claim(db, self.message_id, token=token)
                await self._reply(
                    interaction,
                    error_embed("復元できません", "サーバーオーナーが変わったため、復元を中止しました。"),
                )
                return None
            outcome = await apply_restore_plan(
                db, live_guild, plan, backup_id=snapshot.id, actor=interaction.user, mask_names=masked
            )
            return snapshot, preview, outcome
        finally:
            lock.release()

    @staticmethod
    async def _reply(interaction: discord.Interaction, embed: discord.Embed) -> None:
        """実行前の案内を実行者だけに返す（2 回目以降は followup）。"""
        if interaction.response.is_done():
            await interaction.followup.send(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)


async def _discard_restore_state(db: Any, message_id: int) -> None:
    """復元の確認状態を片付ける（失敗してもログだけ残して続ける）。"""
    try:
        await view_state.delete(db, message_id)
    except Exception:
        logger.exception("復元の確認状態を片付けられませんでした message=%s", message_id)


async def _record_restore(
    bot: Any,
    guild: discord.Guild,
    snapshot: backup_service.Backup,
    preview: backup_service.BackupPreview,
    outcome: RestoreOutcome,
    *,
    actor: Any,
    result: discord.Embed,
) -> None:
    """復元を監査記録に残し、管理ログが ON なら通知する（誰が・いつ・どの ID を）。"""
    await audit_event(
        bot,
        guild,
        "backup_restore",
        actor_id=getattr(actor, "id", None),
        actor_name=str(actor),
        detail={
            "backup_id": snapshot.id,
            "kind": snapshot.kind,
            "created": outcome.created,
            "updated": outcome.updated,
            "overwrites": outcome.overwrites,
            "positions": outcome.positions,
            "failed": outcome.failed,
            "failures": list(outcome.failures),
            "link_failures": outcome.link_failures,
            "notes": list(outcome.notes),
            "skipped": len(preview.skips),
            "stripped": preview.stripped_count,
        },
        notify=result,
    )


class BackupRestoreView(discord.ui.View):
    """`/backup restore` の確認 Button（永続 View・実行者は毎回オーナーを検証）。

    View 自体は `timeout=None`（再起動後も押せる）。確認の有効期限は `view_states` の
    `expires_at` で判定し、期限切れなら Modal を開かずにエラーを返す。
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="復元を確認する", style=discord.ButtonStyle.danger, custom_id="backup:restore:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction, action="復元"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.get(db, interaction.message.id)
        if state is None or state.kind != RESTORE_KIND:
            await interaction.response.send_message(
                embed=error_embed(
                    "この確認はすでに処理されています", "必要なら `/backup restore <id>` からやり直してください。"
                ),
                ephemeral=True,
            )
            return
        try:
            backup_id = int(state.payload.get("backup_id") or 0)
        except (TypeError, ValueError):
            backup_id = 0
        problem = (
            _state_problem(state, interaction.guild.id, backup_id)
            if backup_id
            else "確認の内容を読み取れませんでした。"
        )
        if problem is not None:
            await interaction.response.send_message(embed=error_embed("復元できません", problem), ephemeral=True)
            return
        if _restore_expired(state):
            await _discard_restore_state(db, interaction.message.id)
            await interaction.response.edit_message(
                embed=error_embed(
                    "確認の期限が切れています",
                    f"確認は {RESTORE_TTL_SECONDS // 60} 分で失効します。`/backup restore {backup_id}` からやり直してください。",
                ),
                view=None,
            )
            return
        await interaction.response.send_modal(
            BackupRestoreModal(
                guild_id=interaction.guild.id,
                backup_id=backup_id,
                message_id=interaction.message.id,
            )
        )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="backup:restore:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction, action="復元"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        await interaction.response.defer()
        claimed = await view_state.claim(db, interaction.message.id, RESTORE_KIND, status=view_state.STATUS_CANCELED)
        if claimed is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await _discard_restore_state(db, interaction.message.id)
        await interaction.edit_original_response(
            embed=info_embed("復元を中止しました", "サーバーの構成は変更していません。"), view=None
        )
