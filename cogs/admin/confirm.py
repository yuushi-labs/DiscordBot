"""破壊的操作の確認 Embed と理由入力 Modal。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import discord

from cogs.ui import display_reason, ensure_action, error_embed, info_embed, store_reason, success_embed, warning_embed
from services import view_state

from .constants import CONFIRM_KINDS

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def _confirm_description(kind: str, payload: dict) -> str:
    reason = display_reason(payload.get("reason"))
    if kind == "purge_confirm":
        member_id = payload.get("member_id")
        target = f"<@{member_id}> の" if member_id else ""
        return (
            f"対象: <#{payload.get('channel_id')}> の{target}直近 {payload.get('count')} 件\n"
            "処置: メッセージを削除\n"
            "理由: 任意（削除の記録に残ります）\n\n"
            "「削除を実行」を押すと削除します。"
        )
    if kind == "lock_confirm":
        return (
            f"対象: <#{payload.get('channel_id')}>\n"
            "処置: `@everyone` の送信権限を剥奪\n\n"
            "「ロックを実行」を押すと実行します。"
        )
    label = CONFIRM_KINDS[kind][0]
    return (
        f"対象: <@{payload.get('user_id')}>\n"
        f"処置: {label}\n"
        f"理由: {reason}\n"
        "理由は任意です（「理由を入力」から変更できます）。\n\n"
        f"「{label}を実行」を押すと実行します。"
    )


def confirm_embed(kind: str, payload: dict) -> discord.Embed:
    label = CONFIRM_KINDS[kind][0]
    return warning_embed(f"{label}の確認", _confirm_description(kind, payload))


class ReasonModal(discord.ui.Modal, title="理由を入力"):
    def __init__(self, bot: DiscordBot, *, message_id: int, label: str, kind: str) -> None:
        super().__init__(timeout=None, custom_id="admin:reason:modal")
        self.bot = bot
        self.message_id = message_id
        self.label = label
        self.kind = kind
        self.reason_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=f"{label} の理由", style=discord.TextStyle.paragraph, required=False, max_length=400
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        permission = CONFIRM_KINDS[self.kind][1]
        if not await ensure_action(interaction, permission, action_label=self.label):
            return
        # Discord の初回応答は 3 秒以内に必要。理由の保存・確認メッセージの取得・編集より先に
        # defer して、遅いネットワーク往復で応答期限を過ぎないようにする。
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.HTTPException:
            logger.warning("理由 Modal の応答に失敗しました message=%s", self.message_id)
            return
        reason = store_reason(str(self.reason_input.value or ""), default="理由なし")
        # 読み取った payload 全体を保存し直すと、その間の状態遷移（executing / canceled）を
        # pending に戻してしまう。理由だけを状態確認付きで原子的に更新する。
        state = await view_state.update_payload(self.bot.db, self.message_id, kind=self.kind, fields={"reason": reason})
        if state is None:
            current = await view_state.get(self.bot.db, self.message_id)
            if current is None:
                embed = error_embed("この確認は無効です", "もう一度コマンドを実行してください。")
            else:
                embed = error_embed("この確認は操作済みです", "すでに実行またはキャンセルされています。")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        result = await self._refresh_confirm_embed(interaction)
        if result == "updated":
            await interaction.followup.send(
                embed=success_embed("理由を更新しました", "「実行」を押すとこの理由で処置します。"), ephemeral=True
            )
        elif result == "finished":
            await interaction.followup.send(
                embed=warning_embed(
                    "理由は保存しましたが、確認はすでに終了しています",
                    "確認画面の表示は更新していません。処置する場合はコマンドからやり直してください。",
                ),
                ephemeral=True,
            )
        else:
            # 理由は保存済みで実行時はそちらを使うが、表示は古い理由のままになる。
            await interaction.followup.send(
                embed=warning_embed(
                    "理由は保存しましたが、確認画面を更新できませんでした",
                    "「実行」を押すと保存した理由で処置します（確認画面の表示は古い理由のままです）。",
                ),
                ephemeral=True,
            )

    async def _refresh_confirm_embed(self, interaction: discord.Interaction) -> str:
        """確認 Embed の理由を新しい理由にそろえる。戻り値は `updated` / `finished` / `failed`。

        - `interaction.message` がある場合はそれを直接編集する（履歴読み取り権限が無くても
          編集できる）。無い経路だけ保持している確認メッセージ ID から取得する。
        - 編集前後に pending を再確認し、取得・編集の間にキャンセル/実行された確認を
          「実行できる」表示で上書きしない。ボタンは付け直さず Embed だけを更新する
          （終了済みメッセージに死んだボタンを復活させないため）。
        """
        current = await view_state.get(self.bot.db, self.message_id)
        if current is None or view_state.status_of(current) != view_state.STATUS_PENDING:
            return "finished"
        message = interaction.message
        try:
            if message is None or message.id != self.message_id:
                if interaction.channel is None:
                    return "failed"
                message = await cast(Any, interaction.channel).fetch_message(self.message_id)
            # 取得の間に確定操作（キャンセル/実行）が入っていたら上書きしない。
            current = await view_state.get(self.bot.db, self.message_id)
            if current is None or view_state.status_of(current) != view_state.STATUS_PENDING:
                return "finished"
            await message.edit(embed=confirm_embed(self.kind, current.payload))
        except (discord.HTTPException, AttributeError):
            logger.warning("確認メッセージの更新に失敗しました message=%s", self.message_id)
            return "failed"
        # 編集の間に終了していた場合は、終了表示に戻して表示と実状態をそろえる。
        current = await view_state.get(self.bot.db, self.message_id)
        if current is None or view_state.status_of(current) != view_state.STATUS_PENDING:
            try:
                await message.edit(
                    embed=info_embed("この確認は終了しました", "すでに実行またはキャンセルされています。"),
                    view=None,
                )
            except (discord.HTTPException, AttributeError):
                logger.warning("終了した確認メッセージの表示復旧に失敗しました message=%s", self.message_id)
            return "finished"
        return "updated"
