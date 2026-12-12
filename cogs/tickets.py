"""チケット（`/ticket`）— 問い合わせ用チャンネルをボタンで作成・管理する。"""

from __future__ import annotations

import io
import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    channel_usable_problem,
    error_embed,
    field,
    info_embed,
    parse_role_ids,
    personal_reply,
    private_log_channel_problem,
    success_embed,
    warning_embed,
)
from services import guild_settings
from services import tickets as ticket_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def panel_embed() -> discord.Embed:
    embed = info_embed(
        "サポートチケット",
        "お問い合わせ・ご相談がある場合は下の **チケットを作成** ボタンを押してください。\n"
        "専用のチャンネルが作成され、スタッフが対応します。",
    )
    embed.add_field(
        name="使い方",
        value="1. ボタンを押す\n2. 専用チャンネルで要件を書く\n3. 解決したら「チケットを閉じる」",
        inline=False,
    )
    embed.set_footer(text="チケットは 1 人 1 件まで。開いている間は新しく作れません。")
    return embed


def closed_embed(ticket: ticket_service.Ticket) -> discord.Embed:
    return info_embed(
        "チケットを閉じました",
        f"作成者: <@{ticket.user_id}>\nチャンネル: `{ticket.channel_id}`",
    ).set_footer(text=f"チケット ID: {ticket.id}")


def ticket_status_embed(
    ticket: ticket_service.Ticket,
    *,
    number: int | None = None,
    channel_name: str | None = None,
) -> discord.Embed:
    """チケット冒頭の案内 Embed（担当者を反映する）。"""
    label = f"チケット #{number:04d}" if number else "サポートチケット"
    embed = info_embed(
        label,
        f"<@{ticket.user_id}> さん、お問い合わせありがとうございます。\n"
        "このチャンネルで要件を書いてください。スタッフが確認します。\n"
        "解決したら下の **チケットを閉じる** を押してください。",
    )
    field(embed, "担当者", f"<@{ticket.claimed_by}> が対応中" if ticket.claimed_by else "🙋 未担当", inline=True)
    field(embed, "状態", "🟢 対応中" if ticket.status == "open" else "🔒 終了", inline=True)
    if channel_name:
        embed.set_footer(text=f"{channel_name} ・ チケット ID: {ticket.id}")
    else:
        embed.set_footer(text=f"チケット ID: {ticket.id}")
    return embed


class TicketPanelView(discord.ui.View):
    """チケット作成パネルの永続 View。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        create = discord.ui.Button(
            label="チケットを作成",
            style=discord.ButtonStyle.primary,
            emoji="🎫",
            custom_id="tickets:panel:create",
        )
        create.callback = self.create_ticket  # type: ignore[method-assign]
        self.add_item(create)

    async def create_ticket(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("作成できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
            )
            return
        panel = await ticket_service.get_panel(interaction.client.db, interaction.message.id)  # type: ignore[attr-defined]
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/ticket panel` で作り直してください。"), ephemeral=True
            )
            return
        existing = await ticket_service.get_open_by_user(
            interaction.client.db, interaction.guild.id, interaction.user.id
        )  # type: ignore[attr-defined]
        if existing is None:
            latest = await ticket_service.get_latest_by_user(
                interaction.client.db,
                interaction.guild.id,
                interaction.user.id,  # type: ignore[attr-defined]
            )
            if latest is not None and latest.status == "closed":
                # 会話ログの保存に失敗してチャンネルを残している間は、二重作成を許さない。
                # 削除済み（NotFound）のときだけ枠を解放し、確認できない場合も安全側で止める。
                try:
                    await interaction.client.fetch_channel(latest.channel_id)  # type: ignore[attr-defined]
                except discord.NotFound:
                    pass
                except (discord.Forbidden, discord.HTTPException):
                    # 確認できないまま枠を解放すると二重作成になるため、枠を保持して案内する。
                    logger.warning("終了済みチケットのチャンネルを確認できませんでした: %s", latest.channel_id)
                    await interaction.response.send_message(
                        embed=error_embed(
                            "チケットの状態を確認できません",
                            "前回のチケットの終了処理が残っている可能性があります。少し待ってから、"
                            "もう一度「チケットを作成」を押してください。解決しない場合はサーバー管理者にご連絡ください。",
                        ),
                        ephemeral=True,
                    )
                    return
                else:
                    existing = latest
        if existing is not None:
            channel = interaction.guild.get_channel(existing.channel_id)
            alive = channel is not None
            if not alive:
                # キャッシュにないだけの可能性があるため、取得して NotFound のときだけ閉じる。
                try:
                    await interaction.client.fetch_channel(existing.channel_id)  # type: ignore[attr-defined]
                    alive = True
                except discord.NotFound:
                    alive = False
                    await ticket_service.close_missing_channel(
                        interaction.client.db,
                        existing.channel_id,  # type: ignore[attr-defined]
                    )
                except (discord.Forbidden, discord.HTTPException):
                    alive = True
            if not alive:
                existing = None
        if existing is not None:
            state = "終了処理中のチケット" if existing.status != "open" else "開いているチケット"
            await interaction.response.send_message(
                embed=error_embed(
                    "すでにチケットがあります",
                    f"{state}: {channel.mention if channel else f'`{existing.channel_id}`'}\n"
                    "解決したらそのチャンネルで「チケットを閉じる」を押してください。",
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        number = await ticket_service.next_number(interaction.client.db, panel.message_id)  # type: ignore[attr-defined]
        if not number:
            await interaction.followup.send(
                embed=error_embed("作成できません", "パネルの設定が見つかりません。"), ephemeral=True
            )
            return
        if guild.me is None:
            await interaction.followup.send(
                embed=error_embed("作成できません", "Bot のメンバー情報を取得できませんでした。"), ephemeral=True
            )
            return
        category = guild.get_channel(panel.category_id) if panel.category_id else None
        overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True,
                manage_messages=True,
            ),
        }
        for role_id in panel.support_role_ids:
            role = guild.get_role(role_id)
            if role is not None and not role.is_default():
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                )
        try:
            channel = await guild.create_text_channel(
                ticket_service.channel_name(interaction.user.name, number),
                category=category if isinstance(category, discord.CategoryChannel) else None,
                overwrites=overwrites,
                topic=f"サポートチケット #{number} / 作成者: {interaction.user} ({interaction.user.id})",
                reason=f"チケット作成: {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                embed=error_embed("作成できません", "Bot に「チャンネルの管理」権限がありません。"), ephemeral=True
            )
            return
        except discord.HTTPException:
            logger.exception("チケットチャンネルの作成に失敗しました")
            await interaction.followup.send(
                embed=error_embed("作成できません", "時間をおいて再試行してください。"), ephemeral=True
            )
            return

        try:
            ticket = await ticket_service.open_ticket(
                interaction.client.db,  # type: ignore[attr-defined]
                guild_id=guild.id,
                channel_id=channel.id,
                user_id=interaction.user.id,
            )
        except Exception:
            # 登録できなかったチャンネルを残さない（チケットとして扱えないため）。
            logger.exception("チケットの登録に失敗しました")
            try:
                await channel.delete(reason="チケット登録に失敗したため取り消し")
            except discord.HTTPException:
                logger.warning("登録失敗後のチャンネル削除に失敗しました: %s", channel.id)
            await interaction.followup.send(
                embed=error_embed("作成できません", "登録に失敗しました。もう一度お試しください。"), ephemeral=True
            )
            return
        if ticket is None:
            await channel.delete(reason="チケットの重複作成を防ぐため取り消し")
            await interaction.followup.send(
                embed=error_embed("作成できません", "すでに開いているチケットがあります。"), ephemeral=True
            )
            return

        try:
            await channel.send(
                content=interaction.user.mention,
                embed=ticket_status_embed(ticket, number=number, channel_name=channel.name),
                view=TicketControlView(),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except discord.HTTPException:
            logger.warning("チケットの案内メッセージを送信できませんでした: %s", channel.id)

        await self._log(interaction, opened=True, channel=channel, ticket=ticket)
        await interaction.followup.send(
            embed=success_embed("チケットを作成しました", f"{channel.mention} で対応します。"), ephemeral=True
        )

    async def _log(
        self,
        interaction: discord.Interaction,
        *,
        opened: bool,
        channel: discord.TextChannel,
        ticket: ticket_service.Ticket,
    ) -> None:
        if interaction.guild is None:
            return
        try:
            settings = await guild_settings.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("ログチャンネル設定の取得に失敗しました")
            return
        log_channel = interaction.guild.get_channel(settings.log_channel_id) if settings.log_channel_id else None
        if not isinstance(log_channel, discord.TextChannel):
            return
        # 公開チャンネルにはチケットの存在（作成者・チャンネル名）も残さない。
        # 権限は送信の直前に Discord から取り直す（キャッシュの遅れで公開先に送らない）。
        fresh, problem = await _fresh_log_channel(interaction.guild, log_channel.id)
        if fresh is None:
            logger.warning("チケットログの送信を中止しました（%s）: %s", problem, log_channel.id)
            return
        title = "🎫 チケット作成" if opened else "🔒 チケット終了"
        embed = info_embed(
            title,
            f"作成者: <@{ticket.user_id}>\nチャンネル: `{channel.name}` (`{channel.id}`)\nチケット ID: `{ticket.id}`",
        )
        try:
            await fresh.send(embed=embed)
        except discord.HTTPException:
            logger.warning("チケットログの送信に失敗しました")


class TicketControlView(discord.ui.View):
    """チケットチャンネル内の操作ボタン（永続）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        claim = discord.ui.Button(
            label="担当する",
            style=discord.ButtonStyle.success,
            emoji="🙋",
            custom_id="tickets:claim",
        )
        claim.callback = self.claim_ticket  # type: ignore[method-assign]
        self.add_item(claim)

        close = discord.ui.Button(
            label="チケットを閉じる",
            style=discord.ButtonStyle.danger,
            emoji="🔒",
            custom_id="tickets:close:request",
        )
        close.callback = self.request_close  # type: ignore[method-assign]
        self.add_item(close)

    async def claim_ticket(self, interaction: discord.Interaction) -> None:
        """スタッフが「担当する」を押したとき、Embed の担当者欄を即時更新する。"""
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        ticket = await ticket_service.get_by_channel(interaction.client.db, interaction.channel.id)  # type: ignore[attr-defined]
        if ticket is None or ticket.status != "open":
            await interaction.response.send_message(
                embed=error_embed("担当できません", "このチャンネルは対応中のチケットではありません。"), ephemeral=True
            )
            return
        if interaction.user.id == ticket.user_id:
            await interaction.response.send_message(
                embed=error_embed("担当できません", "チケットの作成者は担当者になれません。スタッフが対応します。"),
                ephemeral=True,
            )
            return
        if not await _is_staff(interaction, ticket):
            return
        result, updated = await ticket_service.claim(interaction.client.db, interaction.channel.id, interaction.user.id)  # type: ignore[attr-defined]
        if result == "already":
            who = (
                f"<@{updated.claimed_by}> が担当しています。"
                if updated and updated.claimed_by
                else "他のスタッフが担当しています。"
            )
            await interaction.response.send_message(
                embed=error_embed("別のスタッフが担当しています", f"{who}\n引き継ぐ場合は担当者に相談してください。"),
                ephemeral=True,
            )
            return
        if result == "mine":
            await interaction.response.send_message(
                embed=info_embed(
                    "すでに担当しています",
                    "このチケットはあなたが担当しています。\n担当を外す場合は下の **担当を外す** を押してください。",
                ),
                view=TicketUnclaimView(),
                ephemeral=True,
            )
            return
        if result != "claimed" or updated is None:
            await interaction.response.send_message(
                embed=error_embed("担当できません", "このチケットはすでに終了しています。"), ephemeral=True
            )
            return
        if interaction.message is not None:
            try:
                number = _number_from_name(interaction.channel.name)
                await interaction.message.edit(
                    embed=ticket_status_embed(updated, number=number, channel_name=interaction.channel.name)
                )
            except discord.HTTPException:
                logger.warning("チケット案内メッセージの更新に失敗しました: %s", interaction.channel.id)
            await interaction.response.send_message(
                embed=success_embed(
                    "担当者になりました",
                    f"{interaction.channel.mention} の担当者として表示されます。\n"
                    "このチケットの対応が終わったら「チケットを閉じる」を押してください。",
                ),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                embed=success_embed("担当者になりました", "このチケットの担当者として記録しました。"), ephemeral=True
            )
        await _log_claim(interaction, updated, interaction.channel)

    async def request_close(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        ticket = await ticket_service.get_by_channel(interaction.client.db, interaction.channel.id)  # type: ignore[attr-defined]
        if ticket is None or ticket.status != "open":
            await interaction.response.send_message(
                embed=error_embed("チケットが見つかりません", "このチャンネルはチケットではありません。"),
                ephemeral=True,
            )
            return
        if not await _can_close(interaction, ticket):
            return
        await interaction.response.send_message(
            embed=info_embed(
                "チケットを閉じますか？",
                f"このチャンネル（`{interaction.channel.name}`）は削除されます。元に戻せません。\n"
                "会話ログ（Transcript）はログチャンネルへ保存するので、あとから確認できます。",
            ),
            view=TicketCloseView(),
            ephemeral=True,
        )


class TicketUnclaimView(discord.ui.View):
    """担当を外すボタン（永続）。「すでに担当しています」のエフェメラルに出す。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        unclaim = discord.ui.Button(
            label="担当を外す",
            style=discord.ButtonStyle.secondary,
            emoji="🙋",
            custom_id="tickets:unclaim:confirm",
        )
        unclaim.callback = self.confirm_unclaim  # type: ignore[method-assign]
        self.add_item(unclaim)

    async def confirm_unclaim(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        channel = interaction.channel
        ticket = await ticket_service.get_by_channel(interaction.client.db, channel.id)  # type: ignore[attr-defined]
        if ticket is None or ticket.status != "open":
            await interaction.response.send_message(
                embed=error_embed("担当を外せません", "このチャンネルは対応中のチケットではありません。"),
                ephemeral=True,
            )
            return
        staff = await _member_is_staff(interaction.user, interaction.guild, interaction.client.db)  # type: ignore[attr-defined]
        if ticket.claimed_by != interaction.user.id and not staff:
            await interaction.response.send_message(
                embed=error_embed(
                    "権限がありません",
                    "担当を外せるのは担当者本人かスタッフ（「チャンネルの管理」権限または管理者ロール）だけです。"
                    if ticket.claimed_by
                    else "このチケットはまだ担当者がいません。",
                ),
                ephemeral=True,
            )
            return
        result, updated = await ticket_service.unclaim(  # type: ignore[attr-defined]
            interaction.client.db, channel.id, interaction.user.id, force=staff
        )
        if result == "not_claimed" or updated is None:
            await interaction.response.send_message(
                embed=info_embed("担当者は未設定です", "このチケットは「🙋 未担当」になっています。"), ephemeral=True
            )
            return
        if result != "unclaimed":
            await interaction.response.send_message(
                embed=error_embed("担当を外せません", "チケットはすでに終了しています。"), ephemeral=True
            )
            return
        await refresh_status_message(interaction.client, channel, updated)  # type: ignore[attr-defined]
        who = f"<@{interaction.user.id}> さんが" if staff and ticket.claimed_by != interaction.user.id else ""
        await interaction.response.send_message(
            embed=success_embed(
                "担当を外しました",
                f"{who}担当を外し、Embed を「🙋 未担当」に戻しました。\n"
                "引き続き必要なときは「担当する」を押してください。",
            ),
            ephemeral=True,
        )


class TicketCloseView(discord.ui.View):
    """チケットを閉じる確認（永続）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        confirm = discord.ui.Button(
            label="閉じる",
            style=discord.ButtonStyle.danger,
            custom_id="tickets:close:confirm",
        )
        confirm.callback = self.confirm_close  # type: ignore[method-assign]
        self.add_item(confirm)

        cancel = discord.ui.Button(
            label="キャンセル",
            style=discord.ButtonStyle.secondary,
            custom_id="tickets:close:cancel",
        )
        cancel.callback = self.cancel_close  # type: ignore[method-assign]
        self.add_item(cancel)

    async def confirm_close(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        channel = interaction.channel
        ticket = await ticket_service.get_by_channel(interaction.client.db, channel.id)  # type: ignore[attr-defined]
        if ticket is None:
            await interaction.response.send_message(
                embed=error_embed("チケットではありません", "このチャンネルはチケットとして登録されていません。"),
                ephemeral=True,
            )
            return
        # 会話ログの保存や削除に失敗して「終了済み」のままチャンネルが残っている場合は、
        # もう一度押されたら終了処理（Transcript 保存と削除）を再試行する。
        if not await _can_close(interaction, ticket):
            return

        await interaction.response.defer(ephemeral=True)
        closed = await ticket_service.close_ticket(interaction.client.db, channel.id, interaction.user.id)  # type: ignore[attr-defined]
        if closed is None:
            # すでに閉じている場合は、会話ログ・削除の再試行として続行する。
            latest = await ticket_service.get_by_channel(interaction.client.db, channel.id)  # type: ignore[attr-defined]
            if latest is None or latest.status != "closed":
                await interaction.followup.send(
                    embed=error_embed("閉じられませんでした", "もう一度「チケットを閉じる」を押してください。"),
                    ephemeral=True,
                )
                return
            closed = latest
        transcript_sent, log_warning = await _log_close(interaction, closed, channel)
        if not transcript_sent:
            details = (
                f"設定されているログチャンネルへは送っていません（会話ログはどこにも保存されていません）。\n\n{log_warning}"
                if log_warning
                else "会話ログ（Transcript）を保存できませんでした。ログチャンネルの権限を確認し、"
                "もう一度「チケットを閉じる」で再試行してください（保存できるまでチャンネルは削除しません）。"
            )
            if log_warning:
                details += (
                    "\n\n（保存できるまでチャンネルは削除しません。ログCHと作成者の DM 設定を確認し、"
                    "もう一度「チケットを閉じる」で再試行してください）"
                )
            await interaction.followup.send(
                embed=error_embed("チャンネルは残しました", details),
                ephemeral=True,
            )
            return
        try:
            await channel.delete(reason=f"チケット終了（{interaction.user}）")
        except discord.HTTPException:
            logger.warning("チケットチャンネルを削除できませんでした: %s", channel.id)
            await interaction.followup.send(
                embed=warning_embed(
                    "チャンネルを削除できませんでした",
                    "会話ログは保存済みです。Bot の権限を確認して、もう一度「チケットを閉じる」で削除を再試行してください。",
                ),
                ephemeral=True,
            )
            return
        done_embed = success_embed("チケットを閉じました", "会話ログも保存しました。ご利用ありがとうございました。")
        if log_warning:
            done_embed = warning_embed(
                "チケットを閉じました（ログ送信先を確認してください）",
                "会話ログはチケット作成者へ DM で送りましたが、設定されているログチャンネルには送っていません。\n\n"
                f"{log_warning}\n\n"
                "`/setup` の「ログCH変更」で `@everyone` が閲覧できない非公開チャンネルに変更してください。",
            )
        await interaction.followup.send(embed=done_embed, ephemeral=True)

    async def cancel_close(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            embed=info_embed("キャンセルしました", "チケットはそのまま残っています。"), view=None
        )


def _number_from_name(name: str | None) -> int | None:
    """チャンネル名 `ticket-0012-user` から連番を取り出す（取れなければ `None`）。"""
    match = re.match(r"^ticket-(\d{1,6})-", name or "")
    return int(match.group(1)) if match else None


async def _member_is_staff(member: discord.Member, guild: discord.Guild, db: object) -> bool:
    """チャンネル管理権限か、設定済みの管理者/Mod ロールを持つスタッフか。"""
    if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
        return True
    try:
        settings = await guild_settings.get_settings(db, guild.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("ギルド設定の取得に失敗しました")
        return False
    return any(role.id in settings.admin_role_set for role in member.roles)


async def _is_staff(interaction: discord.Interaction, ticket: ticket_service.Ticket) -> bool:
    """チャンネル管理権限か、設定済みの管理者/Mod ロールを持つスタッフか。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
        return False
    if await _member_is_staff(interaction.user, interaction.guild, interaction.client.db):  # type: ignore[attr-defined]
        return True
    await interaction.response.send_message(
        embed=error_embed(
            "スタッフ専用の操作です",
            "チケットの担当・クローズは「チャンネルの管理」権限か、`/setup` で設定した管理者/Mod ロールを持つ人だけが行えます。",
        ),
        ephemeral=True,
    )
    return False


async def find_status_message(client: discord.Client, channel: discord.TextChannel) -> discord.Message | None:
    """チケット冒頭の案内メッセージ（Bot が「チケット ID」をフッターに入れた Embed）を探す。"""
    try:
        async for message in channel.history(limit=50, oldest_first=True):
            if client.user is None or message.author.id != client.user.id or not message.embeds:
                continue
            embed = message.embeds[0]
            footer = (embed.footer.text if embed.footer else "") or ""
            if "チケット ID" in footer:
                return message
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("チケットの案内メッセージを検索できませんでした: %s", channel.id)
    return None


async def refresh_status_message(
    client: discord.Client,
    channel: discord.TextChannel,
    ticket: ticket_service.Ticket,
) -> bool:
    """チケット冒頭の Embed（担当者欄）を最新の状態にする。"""
    message = await find_status_message(client, channel)
    if message is None:
        return False
    try:
        await message.edit(
            embed=ticket_status_embed(ticket, number=_number_from_name(channel.name), channel_name=channel.name)
        )
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        logger.warning("チケット案内メッセージの更新に失敗しました: %s", channel.id)
        return False
    return True


async def _can_close(interaction: discord.Interaction, ticket: ticket_service.Ticket) -> bool:
    """チケット作成者か、チャンネル管理権限を持つ人だけ閉じられる。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
        return False
    if interaction.user.id == ticket.user_id:
        return True
    return await _is_staff(interaction, ticket)


async def _collect_messages(channel: discord.TextChannel) -> tuple[list[dict[str, object]], bool, bool]:
    """削除前のチャンネルから会話を集める（古い順・最大 500 件）。

    戻り値は `(メッセージ, 最後まで取得できたか, 上限で切り捨てたか)`。取得に失敗した
    場合は `False` を返し、呼び出し側は会話ログの保存成功として扱わない。
    """
    collected: list[dict[str, object]] = []
    complete = True
    me = channel.guild.me
    if me is not None and not channel.permissions_for(me).read_message_history:
        # 履歴を読めないと空の一覧が返り、空の Transcript を保存して削除してしまう。
        logger.warning("チケットの会話履歴を読む権限がありません: %s", channel.id)
        return collected, False, False
    try:
        # 上限より 1 件多く読んで、切り捨てが起きたかを判定する（無言で捨てない）。
        async for message in channel.history(limit=ticket_service.MAX_TRANSCRIPT_MESSAGES + 1, oldest_first=True):
            collected.append(
                {
                    "author": message.author.display_name,
                    "author_id": message.author.id,
                    "created_at": message.created_at.isoformat(timespec="minutes"),
                    "content": message.content,
                    "attachments": [attachment.url for attachment in message.attachments],
                }
            )
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("チケットの会話履歴を取得できませんでした: %s", channel.id)
        complete = False
    truncated = len(collected) > ticket_service.MAX_TRANSCRIPT_MESSAGES
    if truncated:
        collected = collected[: ticket_service.MAX_TRANSCRIPT_MESSAGES]
        logger.warning(
            "チケットの会話が上限（%s 件）を超えたため、古い %s 件だけを保存します: %s",
            ticket_service.MAX_TRANSCRIPT_MESSAGES,
            len(collected),
            channel.id,
        )
    return collected, complete, truncated


async def _send_transcript(
    db: object,
    client: discord.Client,
    guild: discord.Guild,
    ticket: ticket_service.Ticket,
    text: str,
    filename: str,
    closure_embed: discord.Embed,
) -> tuple[bool, str | None]:
    """Transcript をログチャンネル（未設定なら作成者の DM）へ送る。

    戻り値は `(送れたか, ログ送信先についての警告)`。ログチャンネルが `@everyone` から
    閲覧できる公開チャンネル（または確認できない・削除されている）場合、そのチャンネルには
    **絶対に送らない**（警告ログ＋管理者への DM＋作成者への DM に切り替える）。
    会話ログには利用者の非公開の相談内容が含まれるため。
    """
    try:
        settings = await guild_settings.get_settings(db, guild.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("ログチャンネル設定の取得に失敗しました")
        settings = None
    log_channel: discord.TextChannel | None = None
    warning: str | None = None
    channel_id = settings.log_channel_id if settings else None
    if channel_id:
        # キャッシュ（`get_channel`）は権限変更が Gateway で届くまで古いことがあるため、
        # 送信の直前に Discord から取り直す（削除・権限確認不能もここで分かる）。
        log_channel, warning = await _fresh_log_channel(guild, channel_id)
        if warning is not None:
            logger.warning(
                "チケット会話ログの送信を中止しました guild=%s channel=%s: %s", guild.id, channel_id, warning
            )
        elif log_channel is not None:
            # 送信に失敗したときに同じ File を使い回すと中身が空になるため、送信先ごとに作り直す。
            try:
                await log_channel.send(
                    embed=closure_embed,
                    file=discord.File(io.BytesIO(text.encode("utf-8")), filename=filename),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                # 正常に送れたら「同じ理由の警告を送った」印を消す（次に壊れたらまた知らせる）。
                _ADMIN_WARNED.pop((guild.id, channel_id), None)
                return True, None
            except discord.HTTPException:
                logger.warning("チケット終了ログの送信に失敗しました（DM へ切り替えます）")
    # 作成者への DM を先に試し、管理者への警告は実際の結果で作る。
    creator_sent = False
    try:
        user = guild.get_member(ticket.user_id) or await _fetch_user(client, ticket.user_id)
        if user is not None:
            await user.send(embed=closure_embed, file=discord.File(io.BytesIO(text.encode("utf-8")), filename=filename))
            creator_sent = True
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("チケットログを DM で送れませんでした: %s", ticket.user_id)
    if warning is not None and settings is not None and channel_id:
        await _notify_admins(guild, settings, channel_id, warning, creator_sent=creator_sent)
    if creator_sent:
        return True, warning
    return False, warning


async def _fresh_log_channel(guild: discord.Guild, channel_id: int) -> tuple[discord.TextChannel | None, str | None]:
    """ログ送信先を Discord から取り直して検証する（送信の直前にだけ使う）。

    `guild.get_channel()` はキャッシュなので、Discord 側で公開に変えた直後の短い間は
    古い権限を見る。非公開の内容を送る直前だけは REST で取り直し、取得できない・
    種別違い・公開（または判定不能）なら `(None, 理由)` を返す（fail-closed）。
    戻り値の 2 番目が `None` のときだけ、そのチャンネルへ送ってよい。
    """
    try:
        channel = await guild.fetch_channel(channel_id)
    except discord.NotFound:
        return None, f"ログチャンネル `{channel_id}` が見つかりません（削除された可能性があります）。"
    except (discord.Forbidden, discord.HTTPException):
        return None, (f"ログチャンネル `{channel_id}` の権限を確認できませんでした（Discord へ問い合わせできません）。")
    if not isinstance(channel, discord.TextChannel):
        return None, f"ログチャンネル `{channel_id}` はテキストチャンネルではありません。"
    if problem := private_log_channel_problem(
        channel,
        guild,
        guild.me,
        leak_note="チケットの会話ログには、利用者の非公開の相談内容が含まれるため、",
    ):
        return None, problem
    return channel, None


# 送信を止めた理由が変わったときだけ管理者へ DM する（再試行で同じ DM を繰り返さない）。
_ADMIN_WARNED: dict[tuple[int, int], str] = {}


async def _notify_admins(
    guild: discord.Guild,
    settings: guild_settings.GuildSettings,
    log_channel_id: int,
    problem: str,
    *,
    creator_sent: bool,
) -> None:
    """ログ送信先が使えないことを管理者へ DM で知らせる（失敗しても終了処理は続ける）。

    送信先の公開チャンネルには書かない（それ自体が漏えいになるため）。オーナーと、
    管理者権限または管理者/Mod ロールを持つメンバーへ 1 人 1 回だけ送る。同じチャンネルで
    同じ理由の警告は、理由が変わるまで繰り返さない（「閉じる」の再試行で毎回送らない）。
    """
    key = (guild.id, log_channel_id)
    if _ADMIN_WARNED.get(key) == problem:
        return
    if len(_ADMIN_WARNED) >= 256:
        _ADMIN_WARNED.clear()
    _ADMIN_WARNED[key] = problem
    delivery = (
        "会話ログはチケット作成者へ DM で送りました。"
        if creator_sent
        else "会話ログはチケット作成者への DM でも送れませんでした（内容はどこにも保存されていません）。"
    )
    embed = warning_embed(
        "⚠️ チケット会話ログの送信を中止しました",
        f"サーバー「{guild.name}」で、チケットの会話ログを設定済みのログチャンネルへ送れませんでした。\n\n"
        f"{problem}\n\n"
        f"{delivery}\n"
        "`/setup` の「ログCH変更」で `@everyone` が閲覧できない非公開チャンネルを設定し直してください。",
    )
    recipients: dict[int, discord.abc.User] = {}
    owner = guild.owner
    if owner is not None:
        recipients[owner.id] = owner
    admin_role_ids = settings.admin_role_set
    for member in guild.members:
        if member.bot or member.id in recipients:
            continue
        if member.guild_permissions.administrator or any(role.id in admin_role_ids for role in member.roles):
            recipients[member.id] = member
    for user in list(recipients.values())[:10]:
        try:
            await user.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            logger.info("チケットログの警告 DM を送れませんでした: %s", user.id)


async def _fetch_user(client: discord.Client, user_id: int) -> discord.User | None:
    try:
        return await client.fetch_user(user_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


async def _log_claim(
    interaction: discord.Interaction,
    ticket: ticket_service.Ticket,
    channel: discord.abc.GuildChannel,
) -> None:
    """担当者決定をログチャンネルへ残す（未設定なら何もしない）。"""
    if interaction.guild is None:
        return
    try:
        settings = await guild_settings.get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
    except Exception:
        logger.exception("ログチャンネル設定の取得に失敗しました")
        return
    log_channel = interaction.guild.get_channel(settings.log_channel_id) if settings.log_channel_id else None
    if not isinstance(log_channel, discord.TextChannel):
        return
    # 公開チャンネルにはチケットの担当者・作成者も残さない（送信直前に権限を取り直す）。
    fresh, problem = await _fresh_log_channel(interaction.guild, log_channel.id)
    if fresh is None:
        logger.warning("チケット担当ログの送信を中止しました（%s）: %s", problem, log_channel.id)
        return
    embed = info_embed(
        "🙋 チケット担当者決定",
        f"担当者: {interaction.user.mention}\n作成者: <@{ticket.user_id}>\n"
        f"チャンネル: `{channel.name}` (`{channel.id}`)\nチケット ID: `{ticket.id}`",
    )
    try:
        await fresh.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        logger.warning("チケット担当ログの送信に失敗しました")


async def _log_close(
    interaction: discord.Interaction,
    ticket: ticket_service.Ticket,
    channel: discord.abc.GuildChannel,
) -> tuple[bool, str | None]:
    """終了ログと会話ログ（Markdown）を送る。送れたら `(True, 警告)`。"""
    if interaction.guild is None:
        return False, None
    embed = info_embed(
        "🔒 チケット終了",
        f"作成者: <@{ticket.user_id}>\nチャンネル: `{channel.name}` (`{channel.id}`)\n"
        f"閉じた人: {interaction.user.mention}\nチケット ID: `{ticket.id}`\n"
        + (f"担当者: <@{ticket.claimed_by}>" if ticket.claimed_by else "担当者: 未担当"),
    )
    if isinstance(channel, discord.TextChannel):
        messages, complete, truncated = await _collect_messages(channel)
        if not complete:
            logger.warning("会話ログを最後まで取得できなかったため、保存成功として扱いません: %s", channel.id)
            return False, None
        if truncated:
            embed.add_field(
                name="⚠️ 会話ログの上限",
                value=f"会話が {ticket_service.MAX_TRANSCRIPT_MESSAGES} 件を超えたため、古い "
                f"{ticket_service.MAX_TRANSCRIPT_MESSAGES} 件だけを保存しました。",
                inline=False,
            )
    else:
        messages = []
    text = ticket_service.build_transcript(ticket, messages, channel_name=channel.name, closed_by=interaction.user.id)
    return await _send_transcript(
        interaction.client.db,  # type: ignore[attr-defined]
        interaction.client,
        interaction.guild,
        ticket,
        text,
        ticket_service.transcript_filename(ticket, channel.name),
        embed,
    )


class Tickets(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(TicketPanelView())
        self.bot.add_view(TicketControlView())
        self.bot.add_view(TicketUnclaimView())
        self.bot.add_view(TicketCloseView())

    @commands.hybrid_group(
        name="ticket",
        description="サポートチケットのパネル設置・対応を行います。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def ticket(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "チケットの使い方",
                "`/ticket panel` でパネルを設置します。\n"
                "`/ticket add` でメンバーを追加、`/ticket close` でこのチャンネルのチケットを閉じます。",
            ),
            mention_author=False,
        )

    @ticket.command(name="panel", description="チケット作成ボタン付きのパネルを設置します。")
    @app_commands.describe(
        channel="パネルを投稿するチャンネル（省略すると実行したチャンネル）",
        category="作成するチケットのカテゴリ（任意）",
        support_roles="対応スタッフのロール（メンション・ID・名前をカンマかスペース区切り）",
    )
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        category: discord.CategoryChannel | None = None,
        support_roles: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("設置できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author):
            await ctx.reply(embed=error_embed("設置できません", problem), mention_author=False)
            return
        if problem := channel_usable_problem(target, guild.me):
            await ctx.reply(
                embed=error_embed("設置できません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                mention_author=False,
            )
            return
        roles, missing = parse_role_ids(support_roles or "", guild)
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        if any(role.is_default() for role in roles):
            await ctx.reply(
                embed=error_embed(
                    "サポートロールに @everyone は指定できません",
                    "チケットは作成者とスタッフだけが閲覧できる必要があります。@everyone 以外のロールを指定してください。",
                ),
                mention_author=False,
            )
            return
        message = await target.send(embed=panel_embed(), view=TicketPanelView())
        try:
            panel = await ticket_service.create_panel(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                channel_id=target.id,
                category_id=category.id if category else None,
                support_role_ids=[role.id for role in roles],
            )
        except Exception:
            # 登録できなかったパネルを残さない（押しても作成できないため）。
            logger.exception("チケットパネルの登録に失敗しました")
            try:
                await message.delete()
            except discord.HTTPException:
                logger.warning("登録失敗後のパネル削除に失敗しました: %s", message.id)
            await ctx.reply(
                embed=error_embed("設置できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                mention_author=False,
            )
            return
        embed = success_embed("チケットパネルを設置しました", f"{target.mention} に投稿しました。")
        field(embed, "メッセージ ID", f"`{message.id}`", inline=True)
        field(embed, "カテゴリ", category.name if category else "未指定", inline=True)
        field(embed, "サポートロール", f"{len(panel.support_role_ids)} 個", inline=True)
        await ctx.reply(embed=embed, mention_author=False)

    @ticket.command(name="add", description="このチケットにメンバーを追加します。")
    @app_commands.describe(member="追加するメンバー")
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def add(self, ctx: commands.Context, member: discord.Member) -> None:
        if ctx.channel is None:
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if not isinstance(ctx.channel, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("追加できません", "テキストチャンネルではありません。"), mention_author=False
            )
            return
        try:
            await ctx.channel.set_permissions(
                member,
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                reason=f"チケットへ追加（{ctx.author}）",
            )
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("追加できません", "Bot に「チャンネルの管理」権限がありません。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed("メンバーを追加しました", f"{member.mention} がこのチケットを閲覧できます。"),
            mention_author=False,
        )

    @ticket.command(name="unclaim", description="このチケットの担当を外します。")
    async def unclaim(self, ctx: commands.Context) -> None:
        if not isinstance(ctx.channel, discord.TextChannel) or not isinstance(ctx.author, discord.Member):
            return
        guild = ctx.guild
        assert guild is not None
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        staff = await _member_is_staff(ctx.author, guild, self.bot.db)
        if ticket.claimed_by is None:
            await ctx.reply(
                embed=info_embed("担当者は未設定です", "このチケットは「🙋 未担当」になっています。"),
                mention_author=False,
            )
            return
        if ticket.claimed_by != ctx.author.id and not staff:
            await ctx.reply(
                embed=error_embed(
                    "権限がありません",
                    "担当を外せるのは担当者本人かスタッフ（「チャンネルの管理」権限または管理者ロール）だけです。\n"
                    f"現在の担当者: <@{ticket.claimed_by}>",
                ),
                mention_author=False,
            )
            return
        result, updated = await ticket_service.unclaim(self.bot.db, ctx.channel.id, ctx.author.id, force=staff)
        if result != "unclaimed" or updated is None:
            await ctx.reply(
                embed=error_embed("担当を外せません", "チケットはすでに終了しています。"), mention_author=False
            )
            return
        await refresh_status_message(ctx.bot, ctx.channel, updated)
        await ctx.reply(
            embed=success_embed(
                "担当を外しました",
                f"<@{ticket.claimed_by}> の担当を解除し、Embed を「🙋 未担当」に戻しました。",
            ),
            mention_author=False,
        )

    @ticket.command(name="remove", description="このチケットからメンバーを外します。")
    @app_commands.describe(member="このチケットから外すメンバー")
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def remove(self, ctx: commands.Context, member: discord.Member) -> None:
        if not isinstance(ctx.channel, discord.TextChannel):
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None or ticket.status != "open":
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if member.id == ticket.user_id:
            await ctx.reply(
                embed=error_embed(
                    "外せません",
                    "チケットの作成者は外せません。対応を終える場合は「チケットを閉じる」を押してください。",
                ),
                mention_author=False,
            )
            return
        if ctx.guild is not None and member.id == ctx.guild.me.id:
            await ctx.reply(embed=error_embed("外せません", "Bot 自身は外せません。"), mention_author=False)
            return
        if member.id == getattr(ctx.author, "id", 0):
            await ctx.reply(
                embed=error_embed("外せません", "自分自身は外せません。他のスタッフに依頼してください。"),
                mention_author=False,
            )
            return
        try:
            await ctx.channel.set_permissions(member, overwrite=None, reason=f"チケットから削除（{ctx.author}）")
        except discord.Forbidden:
            await ctx.reply(
                embed=error_embed("外せません", "Bot に「チャンネルの管理」権限がありません。"),
                mention_author=False,
            )
            return
        except discord.HTTPException:
            logger.exception("チケットからメンバーを外せませんでした")
            await ctx.reply(embed=error_embed("外せません", "時間をおいて再試行してください。"), mention_author=False)
            return
        await ctx.reply(
            embed=success_embed(
                "メンバーを外しました",
                f"{member.mention} の個別の閲覧権限を外しました。\n"
                "⚠️ スタッフ用ロールなどで権限を持っている場合は、ロールを外さない限り閲覧できます。",
            ),
            mention_author=False,
        )

    @ticket.command(name="close", description="このチャンネルのチケットを閉じます（確認あり）。")
    @commands.guild_only()
    async def close(self, ctx: commands.Context) -> None:
        if ctx.channel is None:
            return
        ticket = await ticket_service.get_by_channel(self.bot.db, ctx.channel.id)
        if ticket is None:
            await ctx.reply(
                embed=error_embed("チケットではありません", "チケットチャンネル内で実行してください。"),
                mention_author=False,
            )
            return
        if not isinstance(ctx.author, discord.Member):
            return
        if ctx.author.id != ticket.user_id and not await _member_is_staff(ctx.author, ctx.guild, self.bot.db):
            # ボタン（`_can_close`）と同じ基準にする（設定済みの管理者/Mod ロールもスタッフ扱い）。
            await ctx.reply(
                embed=error_embed("権限がありません", "チケットを閉じられるのは作成者かスタッフだけです。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=info_embed(
                "チケットを閉じますか？",
                f"このチャンネル（`{ctx.channel.name}`）は削除されます。元に戻せません。",
            ),
            view=TicketCloseView(),
            mention_author=False,
        )

    @ticket.command(name="status", description="このサーバーのチケット状況を表示します。")
    @commands.has_guild_permissions(manage_channels=True)
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        count = await ticket_service.open_count(self.bot.db, guild.id)
        claimed = await ticket_service.claimed_count(self.bot.db, guild.id)
        embed = info_embed("チケット状況", f"現在開いているチケット: **{count}** 件")
        field(embed, "対応中（担当者あり）", f"{claimed} 件", inline=True)
        field(embed, "未担当", f"{max(0, count - claimed)} 件", inline=True)
        await personal_reply(ctx, embed=embed)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Tickets(bot))
