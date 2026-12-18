"""検知ログの「誤検知として解除」永続 View（検知の解除と Discord 側の処置解除）。"""

from __future__ import annotations

import logging
from typing import Any, Protocol

import discord

from cogs.ui import ensure_moderator, error_embed, info_embed, success_embed, warning_embed
from services import detections, view_state
from services.guild_settings import get_settings

from .helpers import _payload_id


class ReleaseViewCog(Protocol):
    """`DetectionReleaseView` が使う Cog 側の口（`bot` と段階のリセット）。"""

    bot: Any

    def forget_stage(self, guild_id: int, user_id: int) -> None: ...


logger = logging.getLogger(__name__)


class DetectionReleaseView(discord.ui.View):
    def __init__(self, cog: ReleaseViewCog) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.bot = cog.bot

    @discord.ui.button(
        label="誤検知として解除", style=discord.ButtonStyle.secondary, custom_id="antiraid:alert:release"
    )
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):
            return
        assert interaction.guild is not None
        assert interaction.message is not None
        state = await view_state.get(self.bot.db, interaction.message.id)
        if state is None or state.kind != "detection_alert":
            await interaction.response.send_message(
                embed=error_embed("解除できません", "この検知ログの情報が見つかりません。"), ephemeral=True
            )
            return
        # payload は DB の JSON。値が欠けている・数値でない状態（古い形式・手で書き換えられた
        # 行など）でもボタンを落とさず、日本語でやり直しを案内する。
        detection_id = _payload_id(state.payload.get("detection_id"))
        user_id = _payload_id(state.payload.get("user_id"))
        if detection_id is None or user_id is None:
            logger.warning("検知ログの状態を読み取れませんでした guild=%s", interaction.guild_id)
            await interaction.response.send_message(
                embed=error_embed(
                    "解除できません",
                    "この検知ログの情報を読み取れませんでした。`/antiraid status` で状態を確認してください。",
                ),
                ephemeral=True,
            )
            return
        await interaction.response.defer()

        # 検知の解除（一度きり・guild/user 一致）は最初の 1 回だけ確定する。
        # Web ダッシュボードから先に解除されている（DB は解除済み・このボタンの payload は
        # 未更新）こともあるため、その場合も記録を確かめて先へ進む。
        if not state.payload.get("released"):
            released = await detections.release_and_reset_heat(
                self.bot.db,
                detection_id,
                guild_id=interaction.guild.id,
                user_id=user_id,
                released_by=interaction.user.id,
            )
            if released:
                # Heat は release_and_reset_heat でリセット済み。段階の重複判定も消す。
                self.cog.forget_stage(interaction.guild.id, user_id)
            else:
                existing = await detections.get(self.bot.db, detection_id)
                already_released = (
                    existing is not None
                    and existing.guild_id == interaction.guild.id
                    and existing.user_id == user_id
                    and existing.released_at is not None
                )
                if not already_released:
                    await view_state.delete(self.bot.db, interaction.message.id)
                    await interaction.edit_original_response(
                        embed=info_embed(
                            "解除済みです",
                            "この検知はすでに解除されています（ボタンはもう使えません）。"
                            "現在かかっている処置は、必要ならサーバーのメンバー設定から解除してください。",
                        ),
                        view=None,
                    )
                    return
                # Web の解除は DB の Heat だけを消し、この Cog のメモリ上の「直前に出した段階」は
                # 残る。同じままにすると次の同段階の検知でアラートが抑止されるため、ここでも消す。
                self.cog.forget_stage(interaction.guild.id, user_id)
                # ほかの経路で解除済みの記録を残し、押し直しで検知をもう一度書き換えない。
                await view_state.update_payload(
                    self.bot.db,
                    interaction.message.id,
                    kind="detection_alert",
                    fields={"released": True},
                    require_status=None,
                )

        # 解除済みのアラートは Discord に残り続けるため、その人に**より新しい検知**（実際に
        # タイムアウト・隔離を適用したもの）があると、いまかかっている処置はその検知に
        # よるものかもしれない。誤って処置を消さないよう、そのときは検知の解除だけにして
        # 手動確認を案内する（検知 A の解除は済んでいるので、A の処置はもう残っていない）。
        if await detections.has_newer(self.bot.db, interaction.guild.id, user_id, detection_id):
            await view_state.delete(self.bot.db, interaction.message.id)
            await interaction.edit_original_response(
                embed=warning_embed(
                    "検知は解除しました（処置は残しています）",
                    "この検知は解除して危険度もリセットしましたが、同じ人により新しい検知が"
                    "記録されています。いまかかっているタイムアウト・隔離がその検知によるもの"
                    "かもしれないため、自動では解除しません。\n"
                    "処置を外す場合は、Discord のメンバー設定で対象を確かめてから解除してください。",
                ),
                view=None,
            )
            return

        # Discord 側の処置解除（冪等）。失敗しても「解除済み」の記録は残し、
        # ボタンを残して失敗した処置だけ再試行できるようにする。
        member = interaction.guild.get_member(user_id)
        failures: list[str] = []
        if member is not None:
            settings = await get_settings(self.bot.db, interaction.guild.id)
            if member.is_timed_out():
                try:
                    await member.timeout(None, reason=f"誤検知のため解除（{interaction.user.id}）")
                except discord.HTTPException:
                    failures.append("タイムアウトの解除")
            role_id = settings.quarantine_role_id
            if role_id and member.get_role(role_id) is not None:
                role = interaction.guild.get_role(role_id)
                if role is not None:
                    try:
                        await member.remove_roles(role, reason="誤検知のため解除")
                    except discord.HTTPException:
                        failures.append("隔離ロールの解除")

        if failures:
            await view_state.update_payload(
                self.bot.db,
                interaction.message.id,
                kind="detection_alert",
                fields={"released": True, "pending_failures": failures},
                require_status=None,
            )
            await interaction.edit_original_response(
                embed=error_embed(
                    "一部の処置を解除できませんでした",
                    "次の処置を解除できませんでした: "
                    + "、".join(failures)
                    + "\n検知の解除記録は保存済みです。ボタンをもう一度押すと、失敗した処置だけを再試行します。",
                )
            )
            return

        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed("誤検知として解除しました", f"対象: <@{user_id}> の処置を解除しました。"),
            view=None,
        )
