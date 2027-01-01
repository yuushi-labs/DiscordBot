"""スティッキー削除の確認 View（`timeout=None`・状態は `view_states` の `message.id` キー）。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import ensure_action, error_embed, info_embed, success_embed
from services import view_state

from .constants import REMOVE_KIND
from .formatting import _mention_channel, _safe_text
from .messages import SendingUnresolved

if TYPE_CHECKING:
    from main import DiscordBot

    from .cog import Sticky

logger = logging.getLogger(__name__)


class StickyRemoveView(discord.ui.View):
    """スティッキー削除の確認（`timeout=None`・状態は `view_states` の `message.id` キー）。"""

    def __init__(self, cog: Sticky) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="スティッキーを削除", style=discord.ButtonStyle.danger, custom_id="sticky:remove:confirm")
    async def confirm(self, interaction: discord.Interaction[DiscordBot], button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="スティッキーの削除"):
            return
        if interaction.guild is None or interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このサーバー内でだけ実行できます。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 権限検証の後、状態の確保（DB）より先に応答を保留する（3 秒ルール）。
        await interaction.response.defer()
        db = interaction.client.db
        state = await view_state.claim(db, interaction.message.id, REMOVE_KIND)
        if state is None:
            await interaction.followup.send(
                embed=error_embed(
                    "この確認はすでに処理されています",
                    "もう一度 `/sticky remove` からやり直してください。",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 実行中は `recover_interrupted()` の対象にしない（再読み込みで中断扱いにしない）。
        # 取得ごとのトークンを付け、別の取得の保護を誤って外さないようにする。
        raw_token = state.payload.get("claim_token")
        owner_token = str(raw_token) if raw_token else None
        view_state.mark_active(db, interaction.message.id, token=owner_token)
        try:
            await self._delete(interaction, db, state)
        finally:
            view_state.unmark_active(db, interaction.message.id, token=owner_token)

    async def _delete(self, interaction: discord.Interaction[DiscordBot], db: Any, state: Any) -> None:
        """確認済みの削除を実行し、結果を返す（状態の後始末もここで行う）。"""
        if interaction.guild is None or interaction.message is None:
            return
        try:
            channel_id = int(state.payload["channel_id"])
        except (KeyError, TypeError, ValueError):
            await view_state.release_claim(db, interaction.message.id, token=state.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed("削除できませんでした", "確認の状態が壊れています。もう一度やり直してください。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        raw_created_at = state.payload.get("created_at")
        expected_created_at = str(raw_created_at) if raw_created_at else None
        # 再読み込み前の View が残っていても、いま動いている Cog に削除を委譲する。
        # 拡張の再読み込みでは Cog のクラス自体が作り直されるため、この View が持つ
        # 古いクラスでの isinstance は当てにならない（`None` と、削除の入口があるかで判断する）。
        cog = interaction.client.get_cog("Sticky")
        delete_sticky = getattr(cog, "delete_sticky", None)
        if cog is None or not callable(delete_sticky):
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            hint = "もう一度このボタンを押してください。" if released else "`/sticky remove` からやり直してください。"
            await interaction.followup.send(
                embed=error_embed("スティッキー機能を読み込めませんでした", hint),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            removed = await delete_sticky(
                interaction.guild.id,
                channel_id,
                actor_id=interaction.user.id,
                actor_name=str(interaction.user),
                expected_created_at=expected_created_at,
                allow_unresolved=bool(state.payload.get("force")),
            )
        except SendingUnresolved as exc:
            # 送信途中の投稿が残っているかもしれない。投稿 ID を知らないまま登録を消すと、
            # 孤児の投稿がチャンネルに残る。照合できるまで削除しない。
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            retry = (
                "もう一度このボタンを押してください。"
                if released
                else "この確認は再実行できないため、`/sticky remove` からやり直してください。"
            )
            reason = _safe_text(str(exc)) if str(exc) else "前回の貼り直しの結果を確かめられませんでした。"
            await interaction.followup.send(
                embed=error_embed(
                    "送信の結果を確認できないため、削除しませんでした（登録は残しています）",
                    f"理由: {reason}\n"
                    f"少し待ってから{retry} それでも消せないときは、チャンネルの投稿を確認したうえで "
                    "`/sticky remove ... force: true` を実行すると、登録と送信の印を消せます"
                    "（残った投稿は手動で削除してください）。",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except (discord.Forbidden, discord.HTTPException):
            # 貼ってあるメッセージを消せなかった。登録は残して再試行できるようにする。
            logger.warning(
                "貼ってあったスティッキーを削除できませんでした guild=%s channel=%s", interaction.guild.id, channel_id
            )
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            hint = (
                "`メッセージの管理` 権限を確認して、もう一度このボタンを押してください。"
                if released
                else "この確認は再実行できないため、`/sticky remove` からやり直してください。"
            )
            await interaction.followup.send(
                embed=error_embed(
                    "削除できませんでした（登録は残しています）",
                    f"貼ってあるメッセージを削除できませんでした。{hint}",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception:
            logger.exception("スティッキーの削除に失敗しました guild=%s channel=%s", interaction.guild.id, channel_id)
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            hint = (
                "時間をおいて、もう一度このボタンを押してください。"
                if released
                else "この確認は再実行できないため、`/sticky remove` からやり直してください。"
            )
            await interaction.followup.send(
                embed=error_embed("削除できませんでした", hint),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 削除は確定した。確認行の後始末に失敗しても結果は返す（登録はもう無い）。
        if not await self._finish_state(db, interaction.message.id):
            logger.warning("スティッキー削除の確認状態を片付けられませんでした message=%s", interaction.message.id)
        if removed is None:
            await interaction.edit_original_response(
                embed=info_embed(
                    "登録が見つかりません",
                    f"{_mention_channel(channel_id)} の登録は、この確認を作ったあとに削除・作り直されています。"
                    "最新の状態を確かめて、もう一度 `/sticky remove` から実行してください。",
                ),
                view=None,
            )
            return
        await interaction.edit_original_response(
            embed=success_embed(
                "🗑️ スティッキーを削除しました",
                f"{_mention_channel(channel_id)} の登録と、貼ってあったメッセージを消しました。",
            ),
            view=None,
        )

    async def _finish_state(self, db: Any, message_id: int) -> bool:
        """確定した確認の行を片付ける（消せなければ終了状態にする）。

        `executing` のまま残すと、再起動時の `recover_interrupted()` が「結果不明」に
        変えてしまう（処置はもう確定している）。削除を少し試し、だめなら再取得できない
        終了状態（`canceled`）へ移して、再実行の対象にも中断にもしない。
        """
        for attempt in range(2):
            try:
                await view_state.delete(db, message_id)
                return True
            except Exception:
                logger.exception(
                    "スティッキー削除の確認状態を削除できませんでした message=%s attempt=%s", message_id, attempt + 1
                )
        try:
            finished = await view_state.update_payload(
                db,
                message_id,
                kind=REMOVE_KIND,
                fields={"status": view_state.STATUS_CANCELED, "outcome": "done"},
                require_status=view_state.STATUS_EXECUTING,
            )
        except Exception:
            logger.exception("スティッキー削除の確認状態を終了状態にできませんでした message=%s", message_id)
            return False
        # 終了状態にできたなら後始末は成功（もう中断にも再実行にもならない）。
        return finished is not None

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="sticky:remove:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="スティッキーの削除"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        await interaction.response.defer()
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, REMOVE_KIND, status=view_state.STATUS_CANCELED)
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
            logger.exception("スティッキー削除の中止の状態を削除できませんでした message=%s", interaction.message.id)
        await interaction.edit_original_response(
            embed=info_embed("削除を中止しました", "スティッキーはそのまま残しています。"), view=None
        )
