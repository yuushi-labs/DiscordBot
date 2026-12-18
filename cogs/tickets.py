"""チケット（`/ticket`）— 問い合わせ用チャンネルをボタンで作成・管理する。"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    bot_client,
    bot_db,
    channel_usable_problem,
    dangerous_role_permissions,
    error_embed,
    fetch_private_log_channel,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_message_id,
    parse_role_ids,
    personal_reply,
    success_embed,
    warning_embed,
)
from services import guild_settings, tuning
from services import tickets as ticket_service

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# ログ送信先の判定で使う「なぜ非公開が必要か」の説明（チケット共通）。
TICKET_LEAK_NOTE = "チケットの会話ログには、利用者の非公開の相談内容が含まれるため、"
# 実行者だけに見えるメニューの寿命（その場の操作だけなので永続化しない）。
EPHEMERAL_UI_TIMEOUT = 900


def _panel_embed(title: str | None, description: str | None) -> discord.Embed:
    """パネル本体の Embed（タイトル・説明文を反映する）。"""
    embed = info_embed(
        ticket_service.clean_title(title),
        (description or "").strip() or ticket_service.DEFAULT_PANEL_DESCRIPTION,
    )
    embed.add_field(
        name="使い方",
        value="1. ボタンを押す\n2. 専用チャンネルで要件を書く\n3. 解決したら「チケットを閉じる」",
        inline=False,
    )
    embed.set_footer(text="チケットは 1 人 1 件まで。開いている間は新しく作れません。")
    return embed


def panel_embed(panel: ticket_service.TicketPanel | None = None) -> discord.Embed:
    """保存済みパネル（未指定なら既定）の見た目を組み立てる。"""
    title, description = ticket_service.panel_text(panel)
    return _panel_embed(title, description)


def _role_state(role: discord.Role) -> dict[str, object]:
    """ロールを、サービス層の判定に渡す辞書へ変換する。"""
    return {
        "id": role.id,
        "exists": True,
        "name": role.name,
        "mention": role.mention,
        "is_default": role.is_default(),
        "managed": role.managed,
        # 危険権限の名前（`services/tuning` の一覧と揃えた判定）。
        "permissions": dangerous_role_permissions(role),
        "position": role.position,
    }


def _support_role_message(code: str, data: dict[str, object]) -> str:
    """サービス層の判定結果 `(コード, 値)` を、利用者向けの日本語にする（文面はサービス側で共有）。"""
    return ticket_service.describe_support_role(code, data)


def support_role_problems(
    guild: discord.Guild,
    role_ids: list[int],
    *,
    actor: discord.abc.User | discord.Member | None = None,
) -> tuple[list[str], list[str]]:
    """サポートロールを「今の」状態で検証する（選択時と確定時の両方で呼ぶ）。

    戻り値は `(保存できない問題, 警告)`。`RoleSelect` を表示してから確定するまでの間に
    ロールの権限・状態は変わり得るので、保存・設置の直前に必ずもう一度通す。
    拒否・警告の判断そのものは `services/tickets.evaluate_support_roles()` に置き、
    Discord オブジェクトの取得と文面の組み立てだけをここで行う。
    """
    if len(role_ids) > ticket_service.MAX_SUPPORT_ROLES:
        return [f"サポートロールは {ticket_service.MAX_SUPPORT_ROLES} 個までです。"], []
    states: list[dict[str, object]] = []
    for role_id in role_ids:
        role = guild.get_role(int(role_id))
        states.append(_role_state(role) if role is not None else {"id": int(role_id), "exists": False})
    me = guild.me
    member = actor if isinstance(actor, discord.Member) else None
    problems, warnings = ticket_service.evaluate_support_roles(
        states,
        bot_top_position=me.top_role.position if me is not None else None,
        bot_top_name=me.top_role.name if me is not None else None,
        actor_top_position=member.top_role.position if member is not None else None,
        actor_top_name=member.top_role.name if member is not None else None,
        actor_is_owner=bool(member is not None and member.id == guild.owner_id),
    )
    return (
        [_support_role_message(code, data) for code, data in problems],
        [_support_role_message(code, data) for code, data in warnings],
    )


async def _fresh_member(guild: discord.Guild, user: discord.abc.User) -> discord.Member | None:
    """操作する人の「今の」ギルドメンバーを返す（取れなければ `None` ＝ fail-closed）。"""
    member = guild.get_member(user.id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user.id)
    except discord.HTTPException:
        return None


def _can_manage_tickets(member: discord.abc.User | discord.Member | None) -> bool:
    """チケットパネルを設置・編集できる人か（コマンド時と押下時の両方で確認する）。"""
    if not isinstance(member, discord.Member):
        return False
    return bool(member.guild_permissions.administrator or member.guild_permissions.manage_channels)


def _publicly_viewable(channel: discord.TextChannel) -> bool:
    """チャンネルが「サーバーの誰でも見られる」か（プレフィックスの公開返信の判定）。

    `@everyone` の権限だけでなく、メンバー個別・ロール個別の閲覧拒否（カテゴリを含む）も
    確認する。拒否された人がいるチャンネルのパネル名を公開返信に出すと、その人に
    見えてはいけない情報が渡るため。
    """
    sources: list[discord.TextChannel | discord.CategoryChannel] = [channel]
    if channel.category is not None:
        sources.append(channel.category)
    for source in sources:
        for overwrite in source.overwrites.values():
            if overwrite.view_channel is False:
                return False
    default_role = channel.guild.default_role
    return bool(channel.permissions_for(default_role).view_channel)


async def _fetch_category(guild: discord.Guild, category_id: int) -> discord.CategoryChannel | None:
    """カテゴリをキャッシュから、無ければ REST で取得する（他の種別は `None`）。"""
    channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(int(category_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(category_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
    return channel if isinstance(channel, discord.CategoryChannel) else None


class ChannelLookupError(Exception):
    """チャンネルの有無を確認できなかった（権限不足・一時的なエラー）。削除とは区別する。"""


async def _text_channel(guild: discord.Guild, channel_id: int | None) -> discord.TextChannel | None:
    """テキストチャンネルをキャッシュから、無ければ REST で取得する（キャッシュ切れを「削除」と誤判定しない）。

    本当に無い（`NotFound`）ときだけ `None`。権限不足や一時的な失敗は `ChannelLookupError` にして、
    呼び出し側が「削除済み」と取り違えて閲覧・編集を許可しないようにする（fail-closed）。
    """
    if channel_id is None:
        return None
    channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except discord.NotFound:
            return None
        except (discord.Forbidden, discord.HTTPException) as error:
            raise ChannelLookupError(str(error)) from error
    return channel if isinstance(channel, discord.TextChannel) else None


async def _panel_view_problem(
    guild: discord.Guild,
    panel: ticket_service.TicketPanel,
    member: discord.abc.User | discord.Member | None,
    *,
    fetch: bool = True,
) -> str | None:
    """パネルの元チャンネルを見られるか（見られない理由を返す）。

    チャンネルが既に無いパネルは「誰にも見えない」ので、管理権限だけで扱えるよう許可する。
    見られるチャンネルなのに閲覧権限が無い場合は、パネルの内容を見せない・変えない。
    """
    channel = guild.get_channel(panel.channel_id)
    if channel is None:
        if not fetch:
            # オートコンプリートは REST を呼ばない（50 件分の取得でレート制限を消費しない）。
            return f"`{panel.channel_id}` のチャンネルがキャッシュにありません。"
        # キャッシュに無いだけかもしれない。取り直して、本当に無いときだけ「削除」として扱う。
        try:
            channel = await _text_channel(guild, panel.channel_id)
        except ChannelLookupError:
            # 権限不足・一時的な失敗は「確認できない」として拒否する（見せてはいけない可能性）。
            return "パネルのチャンネルを確認できませんでした。時間をおいてやり直してください。"
        if channel is None:
            return None
    if not isinstance(channel, discord.TextChannel):
        return f"`{panel.channel_id}` はテキストチャンネルではありません。"
    if not isinstance(member, discord.Member) or not channel.permissions_for(member).view_channel:
        return f"{channel.mention} を見る権限がありません。"
    return None


async def _respond_panel(
    interaction: discord.Interaction,
    embed: discord.Embed,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """実行者だけのメニューを、応答済み・保留中でも更新できるように返す。"""
    if interaction.response.is_done():
        try:
            await interaction.edit_original_response(embed=embed, view=view)
            return
        except discord.HTTPException:
            logger.warning("チケットパネルのメニューを更新できませんでした", exc_info=True)
        extra: dict[str, Any] = {"view": view} if view is not None else {}
        await interaction.followup.send(
            embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **extra
        )
        return
    await interaction.response.edit_message(embed=embed, view=view)


async def _reply_command(ctx: commands.Context, embed: discord.Embed, *, view: discord.ui.View | None = None) -> None:
    """コマンドの結果を返す（スラッシュは defer 済みの実行者だけの応答、`.!` は通常返信）。"""
    if ctx.interaction is not None:
        await ctx.interaction.edit_original_response(embed=embed, view=view)
        return
    if view is None:
        await ctx.reply(embed=embed, mention_author=False)
        return
    await ctx.reply(embed=embed, view=view, mention_author=False)


class TicketPanelTextModal(discord.ui.Modal):
    """パネルのタイトル・説明文を編集する Modal（作成前のプレビュー・`/ticket edit` から開く）。"""

    def __init__(self, *, title_text: str, description_text: str, save) -> None:
        super().__init__(title="パネルのタイトルと説明文", timeout=EPHEMERAL_UI_TIMEOUT)
        self.save = save
        # 開いた時点の値。変わっていない項目は送らない（他の人の同時編集を上書きしない）。
        self.original_title = title_text or ""
        self.original_description = description_text or ""
        self.title_input: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="タイトル（空にすると既定のタイトル）",
            default=self.original_title,
            max_length=ticket_service.MAX_TITLE,
            required=False,
        )
        self.description_input: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="説明文（空にすると既定の案内文）",
            default=self.original_description,
            style=discord.TextStyle.paragraph,
            max_length=ticket_service.MAX_DESCRIPTION,
            required=False,
        )
        self.add_item(self.title_input)
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            title = ticket_service.clean_title(str(self.title_input.value or ""))
            description = ticket_service.clean_description(str(self.description_input.value or ""))
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("保存できません", str(error)), ephemeral=True)
            return
        original_title = ticket_service.clean_title(self.original_title)
        original_description = ticket_service.clean_description(self.original_description)
        # 変えた項目だけを送る（変えていない説明文で、他の人の同時編集を巻き戻さない）。
        changed_title = None if title == original_title else title
        changed_description = None if description == original_description else description
        if changed_title is None and changed_description is None:
            await interaction.response.send_message(
                embed=info_embed("変更はありません", "タイトルも説明文も変わっていません。"), ephemeral=True
            )
            return
        await self.save(interaction, title=changed_title, description=changed_description)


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
        create: discord.ui.Button[discord.ui.View] = discord.ui.Button(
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
        if interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("作成できません", "パネルのメッセージを特定できませんでした。"), ephemeral=True
            )
            return
        panel = await ticket_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/ticket panel` で作り直してください。"), ephemeral=True
            )
            return
        existing = await ticket_service.get_open_by_user(bot_db(interaction), interaction.guild.id, interaction.user.id)
        if existing is None:
            latest = await ticket_service.get_latest_by_user(
                bot_db(interaction),
                interaction.guild.id,
                interaction.user.id,
            )
            if latest is not None and latest.status == "closed":
                # 会話ログの保存に失敗してチャンネルを残している間は、二重作成を許さない。
                # 削除済み（NotFound）のときだけ枠を解放し、確認できない場合も安全側で止める。
                try:
                    await bot_client(interaction).fetch_channel(latest.channel_id)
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
                    await bot_client(interaction).fetch_channel(existing.channel_id)
                    alive = True
                except discord.NotFound:
                    alive = False
                    await ticket_service.close_missing_channel(
                        bot_db(interaction),
                        existing.channel_id,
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
        number = await ticket_service.next_number(bot_db(interaction), panel.message_id)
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
        overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {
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
            # 削除済み・@everyone・Bot 管理ロール（managed）は上書きの対象にしない。
            if role is not None and not role.is_default() and not role.managed:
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
                bot_db(interaction),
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
            settings = await guild_settings.get_settings(bot_db(interaction), interaction.guild.id)
        except Exception:
            logger.exception("ログチャンネル設定の取得に失敗しました")
            return
        log_channel = interaction.guild.get_channel(settings.log_channel_id) if settings.log_channel_id else None
        if not isinstance(log_channel, discord.TextChannel):
            return
        # 公開チャンネルにはチケットの存在（作成者・チャンネル名）も残さない。
        # 権限は送信の直前に Discord から取り直す（キャッシュの遅れで公開先に送らない）。
        fresh, problem = await fetch_private_log_channel(interaction.guild, log_channel.id, leak_note=TICKET_LEAK_NOTE)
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
        claim: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="担当する",
            style=discord.ButtonStyle.success,
            emoji="🙋",
            custom_id="tickets:claim",
        )
        claim.callback = self.claim_ticket  # type: ignore[method-assign]
        self.add_item(claim)

        close: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="チケットを閉じる",
            style=discord.ButtonStyle.danger,
            emoji="🔒",
            custom_id="tickets:close:request",
        )
        close.callback = self.request_close  # type: ignore[method-assign]
        self.add_item(close)

    async def claim_ticket(self, interaction: discord.Interaction) -> None:
        """スタッフが「担当する」を押したとき、Embed の担当者欄を即時更新する。"""
        if interaction.guild is None or not isinstance(
            interaction.channel, (discord.abc.GuildChannel, discord.Thread, discord.PartialMessageable)
        ):
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        ticket = await ticket_service.get_by_channel(bot_db(interaction), interaction.channel.id)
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
        result, updated = await ticket_service.claim(bot_db(interaction), interaction.channel.id, interaction.user.id)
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
            ch_name = getattr(interaction.channel, "name", str(interaction.channel.id))
            ch_mention = getattr(interaction.channel, "mention", f"<#{interaction.channel.id}>")
            try:
                number = _number_from_name(ch_name)
                await interaction.message.edit(
                    embed=ticket_status_embed(updated, number=number, channel_name=ch_name)
                )
            except discord.HTTPException:
                logger.warning("チケット案内メッセージの更新に失敗しました: %s", interaction.channel.id)
            await interaction.response.send_message(
                embed=success_embed(
                    "担当者になりました",
                    f"{ch_mention} の担当者として表示されます。\n"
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
        if interaction.guild is None or not isinstance(
            interaction.channel, (discord.abc.GuildChannel, discord.Thread, discord.PartialMessageable)
        ):
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        ticket = await ticket_service.get_by_channel(bot_db(interaction), interaction.channel.id)
        if ticket is None or ticket.status != "open":
            await interaction.response.send_message(
                embed=error_embed("チケットが見つかりません", "このチャンネルはチケットではありません。"),
                ephemeral=True,
            )
            return
        if not await _can_close(interaction, ticket):
            return
        ch_name = getattr(interaction.channel, "name", str(interaction.channel.id))
        await interaction.response.send_message(
            embed=info_embed(
                "チケットを閉じますか？",
                f"このチャンネル（`{ch_name}`）は削除されます。元に戻せません。\n"
                "会話ログ（Transcript）はログチャンネルへ保存するので、あとから確認できます。",
            ),
            view=TicketCloseView(),
            ephemeral=True,
        )


class TicketUnclaimView(discord.ui.View):
    """担当を外すボタン（永続）。「すでに担当しています」のエフェメラルに出す。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        unclaim: discord.ui.Button[discord.ui.View] = discord.ui.Button(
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
        ticket = await ticket_service.get_by_channel(bot_db(interaction), channel.id)
        if ticket is None or ticket.status != "open":
            await interaction.response.send_message(
                embed=error_embed("担当を外せません", "このチャンネルは対応中のチケットではありません。"),
                ephemeral=True,
            )
            return
        staff = await _member_is_staff(interaction.user, interaction.guild, bot_db(interaction))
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
        result, updated = await ticket_service.unclaim(
            bot_db(interaction), channel.id, interaction.user.id, force=staff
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
        await refresh_status_message(bot_client(interaction), channel, updated)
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
        confirm: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="閉じる",
            style=discord.ButtonStyle.danger,
            custom_id="tickets:close:confirm",
        )
        confirm.callback = self.confirm_close  # type: ignore[method-assign]
        self.add_item(confirm)

        cancel: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="キャンセル",
            style=discord.ButtonStyle.secondary,
            custom_id="tickets:close:cancel",
        )
        cancel.callback = self.cancel_close  # type: ignore[method-assign]
        self.add_item(cancel)

    async def confirm_close(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(
            interaction.channel, (discord.abc.GuildChannel, discord.Thread, discord.PartialMessageable)
        ):
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        channel = interaction.channel
        ticket = await ticket_service.get_by_channel(bot_db(interaction), channel.id)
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
        closed = await ticket_service.close_ticket(bot_db(interaction), channel.id, interaction.user.id)
        if closed is None:
            # すでに閉じている場合は、会話ログ・削除の再試行として続行する。
            latest = await ticket_service.get_by_channel(bot_db(interaction), channel.id)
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
            if isinstance(channel, (discord.abc.GuildChannel, discord.Thread)):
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
    if await _member_is_staff(interaction.user, interaction.guild, bot_db(interaction)):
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
        log_channel, warning = await fetch_private_log_channel(guild, channel_id, leak_note=TICKET_LEAK_NOTE)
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
    recipients: dict[int, discord.User | discord.Member] = {}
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
    channel: discord.abc.GuildChannel | discord.Thread | discord.PartialMessageable | Any,
) -> None:
    """担当者決定をログチャンネルへ残す（未設定なら何もしない）。"""
    if interaction.guild is None:
        return
    try:
        settings = await guild_settings.get_settings(bot_db(interaction), interaction.guild.id)
    except Exception:
        logger.exception("ログチャンネル設定の取得に失敗しました")
        return
    log_channel = interaction.guild.get_channel(settings.log_channel_id) if settings.log_channel_id else None
    if not isinstance(log_channel, discord.TextChannel):
        return
    # 公開チャンネルにはチケットの担当者・作成者も残さない（送信直前に権限を取り直す）。
    fresh, problem = await fetch_private_log_channel(interaction.guild, log_channel.id, leak_note=TICKET_LEAK_NOTE)
    if fresh is None:
        logger.warning("チケット担当ログの送信を中止しました（%s）: %s", problem, log_channel.id)
        return
    embed = info_embed(
        "🙋 チケット担当者決定",
        f"担当者: {interaction.user.mention}\n作成者: <@{ticket.user_id}>\n"
        f"チャンネル: `{getattr(channel, 'name', str(channel.id))}` (`{channel.id}`)\nチケット ID: `{ticket.id}`",
    )
    try:
        await fresh.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        logger.warning("チケット担当ログの送信に失敗しました")


async def _log_close(
    interaction: discord.Interaction,
    ticket: ticket_service.Ticket,
    channel: discord.abc.GuildChannel | discord.Thread | discord.PartialMessageable | Any,
) -> tuple[bool, str | None]:
    """終了ログと会話ログ（Markdown）を送る。送れたら `(True, 警告)`。"""
    if interaction.guild is None:
        return False, None
    ch_name = getattr(channel, "name", str(channel.id))
    embed = info_embed(
        "🔒 チケット終了",
        f"作成者: <@{ticket.user_id}>\nチャンネル: `{ch_name}` (`{channel.id}`)\n"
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
    text = ticket_service.build_transcript(ticket, messages, channel_name=ch_name, closed_by=interaction.user.id)
    return await _send_transcript(
        bot_db(interaction),
        interaction.client,
        interaction.guild,
        ticket,
        text,
        ticket_service.transcript_filename(ticket, ch_name),
        embed,
    )


async def panel_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """`message_id` の候補（`#チャンネル: タイトル`）を返す。

    オートコンプリートはコマンドの権限チェックを通らないため、ここでも
    「チャンネルの管理」権限と、パネルのチャンネルの閲覧権限を確認する。
    """
    guild = interaction.guild
    db = getattr(interaction.client, "db", None)
    if guild is None or db is None or not isinstance(interaction.user, discord.Member):
        return []
    if not _can_manage_tickets(interaction.user):
        return []
    try:
        panels = await ticket_service.list_panels(db, guild.id)
    except Exception:  # noqa: BLE001 - 候補が出ないだけでコマンド自体は動かす
        logger.exception("チケットパネルの候補を取得できませんでした guild=%s", guild.id)
        return []
    choices: list[app_commands.Choice[str]] = []
    # 入力がメッセージ ID の形なら、一覧の LIMIT より先にその 1 件を直接引く
    # （閲覧できない新しいパネルが 50 件あっても、正しい ID を入力すれば選べる）。
    text = (current or "").strip()
    if text.isdigit() and 5 <= len(text) <= 25:
        try:
            direct_id = parse_message_id(text)
        except ValueError:
            direct_id = 0
        if direct_id and direct_id <= tuning.MAX_SNOWFLAKE:
            direct = await ticket_service.get_panel(db, direct_id)
            if (
                direct is not None
                and direct.guild_id == guild.id
                and await _panel_view_problem(guild, direct, interaction.user) is None
            ):
                channel = await _text_channel(guild, direct.channel_id)
                where = f"#{channel.name}" if channel is not None else "チャンネル削除済み"
                title, _ = ticket_service.panel_text(direct)
                choices.append(app_commands.Choice(name=_clip(f"{where}: {title}", 100), value=str(direct.message_id)))
                return choices
    for panel in panels:
        # 見られない（チャンネルが無い・テキストではない・閲覧権限が無い）パネルは候補に出さない。
        if await _panel_view_problem(guild, panel, interaction.user, fetch=False) is not None:
            continue
        cached = guild.get_channel(panel.channel_id)
        # チャンネルが消えたパネルも整理できるよう候補には出すが、そうと分かる表示にする。
        where = f"#{cached.name}" if isinstance(cached, discord.TextChannel) else "チャンネル削除済み"
        title, _ = ticket_service.panel_text(panel)
        label = f"{where}: {title}"
        if current and current.lower() not in label.lower() and current not in str(panel.message_id):
            continue
        choices.append(app_commands.Choice(name=_clip(label, 100), value=str(panel.message_id)))
        if len(choices) >= 25:
            break
    return choices


class Tickets(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 同じパネルの「保存 → 再描画」を直列化し、古い内容が見た目に残らないようにする。
        self._panel_locks: dict[int, asyncio.Lock] = {}
        # ロックを使っている（待っている）人数。0 になったら辞書から外して増え続けないようにする。
        self._panel_lock_users: dict[int, int] = {}

    @asynccontextmanager
    async def _panel_lock(self, message_id: int) -> AsyncIterator[None]:
        """パネル（メッセージ ID）単位で保存と再描画を直列化する。"""
        key = int(message_id)
        # `setdefault` は 1 回の呼び出しで取得と作成を行う。ここから `async with` までに
        # `await` が無いため、同じイベントループ上で別のタスクが割り込んで別のロックを
        # 作ることはない（取得と作成が分かれていない）。
        lock = self._panel_locks.setdefault(key, asyncio.Lock())
        self._panel_lock_users[key] = self._panel_lock_users.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            # 待っている人がいれば 0 にならないので、解放直後に別の利用者が来ても取り違えない。
            self._panel_lock_users[key] -= 1
            if self._panel_lock_users[key] <= 0:
                self._panel_lock_users.pop(key, None)
                self._panel_locks.pop(key, None)

    async def cog_load(self) -> None:
        self.bot.add_view(TicketPanelView())
        self.bot.add_view(TicketControlView())
        self.bot.add_view(TicketUnclaimView())
        self.bot.add_view(TicketCloseView())

    @hybrid_group(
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

    @group_command(
        ticket, name="panel", description="チケット作成ボタン付きのパネルを設置します（スラッシュは選択式）。"
    )
    @app_commands.describe(
        channel="パネルを投稿するチャンネル（省略すると実行したチャンネル）",
        category="作成するチケットのカテゴリ（任意）",
        support_roles="対応スタッフのロール（メンション・ID・名前をカンマかスペース区切り）",
        title="パネルのタイトル（任意。空なら既定の「サポートチケット」）",
        description="パネルの説明文（任意。空なら既定の案内文）",
    )
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        category: discord.CategoryChannel | None = None,
        support_roles: str | None = None,
        title: str | None = None,
        description: str | None = None,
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
        try:
            ticket_service.clean_title(title)
            ticket_service.clean_description(description)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        if support_roles is None and ctx.interaction is not None:
            # ロールを文字列で書かずに RoleSelect で選ぶ（実行した人だけに見えるプレビュー）。
            view = self._build_panel_view(
                guild=guild,
                owner_id=ctx.author.id,
                channel=target,
                category_id=category.id if category else None,
                title_text=title or "",
                description_text=description or "",
            )
            embed = self._preview_embed(
                guild=guild,
                channel=target,
                category_id=category.id if category else None,
                title_text=title or "",
                description_text=description or "",
                role_ids=[],
                panel=None,
            )
            await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return
        roles, missing = parse_role_ids(support_roles or "", guild)
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        problems, warnings = support_role_problems(guild, [role.id for role in roles], actor=ctx.author)
        if problems:
            await ctx.reply(
                embed=error_embed("サポートロールを設定できません", "\n".join(problems)),
                mention_author=False,
            )
            return
        try:
            clean_title = ticket_service.clean_title(title)
            clean_description = ticket_service.clean_description(description)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        message = await target.send(embed=_panel_embed(clean_title, clean_description), view=TicketPanelView())
        try:
            panel = await ticket_service.create_panel(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                channel_id=target.id,
                category_id=category.id if category else None,
                support_role_ids=[role.id for role in roles],
                title=clean_title,
                description=clean_description,
            )
        except ValueError as error:
            await self._discard_panel_message(message)
            await ctx.reply(embed=error_embed("設置できません", str(error)), mention_author=False)
            return
        except Exception:
            # 登録できなかったパネルを残さない（押しても作成できないため）。
            logger.exception("チケットパネルの登録に失敗しました")
            await self._discard_panel_message(message)
            await ctx.reply(
                embed=error_embed("設置できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                mention_author=False,
            )
            return
        embed = success_embed("チケットパネルを設置しました", f"{target.mention} に投稿しました。")
        field(embed, "メッセージ ID", f"`{message.id}`", inline=True)
        field(embed, "カテゴリ", category.name if category else "未指定", inline=True)
        field(embed, "サポートロール", f"{len(panel.support_role_ids)} 個", inline=True)
        field(
            embed,
            "あとから変える",
            "`/ticket edit` でタイトル・説明文・サポートロールを変えられます。",
            inline=False,
        )
        if warnings:
            field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    async def _discard_panel_message(self, message: discord.Message) -> None:
        """登録できなかったパネルの投稿を消す（残すと押しても作成できない案内になる）。"""
        try:
            await message.delete()
        except discord.HTTPException:
            logger.warning("登録失敗後のパネル削除に失敗しました: %s", message.id)

    def _preview_embed(
        self,
        *,
        guild: discord.Guild,
        channel: discord.TextChannel | None,
        category_id: int | None,
        title_text: str,
        description_text: str,
        role_ids: list[int],
        panel: ticket_service.TicketPanel | None,
    ) -> discord.Embed:
        """パネルの見た目と、いま選んでいる設定を 1 つの Embed にまとめる。"""
        embed = _panel_embed(title_text, description_text)
        category = guild.get_channel(category_id) if category_id else None
        embed.add_field(
            name="チャンネル" if panel is not None else "設置先",
            value=channel.mention if channel is not None else "—",
            inline=True,
        )
        embed.add_field(name="カテゴリ", value=category.name if category is not None else "未指定", inline=True)
        shown: list[str] = []
        for role_id in role_ids:
            role = guild.get_role(role_id)
            shown.append(role.mention if role is not None else f"`{role_id}`")
        embed.add_field(
            name="サポートロール",
            value=_clip("，".join(shown), 1000) if shown else "未設定（作成者と Bot だけが閲覧できます）",
            inline=False,
        )
        if panel is not None:
            embed.set_footer(text=f"パネル ID: {panel.message_id} ・ 変更は「保存」でパネルにすぐ反映されます")
        else:
            embed.set_footer(text="「設置する」を押すと、この内容でパネルを投稿します")
        return embed

    def _build_panel_view(
        self,
        *,
        guild: discord.Guild,
        owner_id: int,
        channel: discord.TextChannel | None,
        category_id: int | None,
        title_text: str = "",
        description_text: str = "",
        panel: ticket_service.TicketPanel | None = None,
    ) -> discord.ui.View:
        """パネルの設定メニュー（実行した人だけ・永続化しない）。作成前と編集で共用する。"""
        editing = panel is not None
        state: dict[str, Any] = {
            "panel": panel,
            "title": title_text,
            "description": description_text,
            "role_ids": list(panel.support_role_ids) if panel is not None else [],
            # メニューを開いた時点のロール一覧。保存時の同時編集の検知に使う。
            "original_role_ids": list(panel.support_role_ids) if panel is not None else [],
            # 設置中の二重実行を防ぐ（連打でパネルが 2 枚できるのを阻止する）。
            "publishing": False,
            # 設置が完了したか。成功応答の編集に失敗しても、残ったボタンから二重設置させない。
            "published": False,
        }

        def current_embed() -> discord.Embed:
            return self._preview_embed(
                guild=guild,
                channel=channel,
                category_id=category_id,
                title_text=str(state["title"]),
                description_text=str(state["description"]),
                role_ids=list(state["role_ids"]),
                panel=state["panel"],
            )

        async def channel_problem() -> str | None:
            """設置先のチャンネルが今も使えるか（権限の取り消しを設置前に知らせる）。"""
            if channel is None:
                return "設置先のチャンネルが見つかりません。"
            try:
                fresh = await _text_channel(guild, channel.id)
            except ChannelLookupError:
                return "設置先のチャンネルを確認できませんでした。時間をおいてやり直してください。"
            if fresh is None:
                return "設置先のチャンネルが見つかりません。"
            return channel_usable_problem(fresh, guild.me)

        async def ensure(interaction: discord.Interaction, *, allow_publishing: bool = False) -> bool:
            """押した人が開始した本人で、今も「チャンネルの管理」を持つか。"""
            if interaction.user.id != owner_id:
                await interaction.response.send_message(
                    embed=error_embed("操作できません", "このメニューは実行した人だけが使えます。"),
                    ephemeral=True,
                )
                return False
            if state["published"]:
                await interaction.response.send_message(
                    embed=info_embed("設置済みです", "このメニューからの設置は完了しています。"),
                    ephemeral=True,
                )
                return False
            if state["publishing"] and not allow_publishing:
                await interaction.response.send_message(
                    embed=info_embed("設置しています", "完了するまでお待ちください。"),
                    ephemeral=True,
                )
                return False
            member = await _fresh_member(guild, interaction.user)
            if not _can_manage_tickets(member):
                await interaction.response.send_message(
                    embed=error_embed(
                        "操作できません",
                        "「チャンネルの管理」権限がなくなったため、この操作は実行できません。",
                    ),
                    ephemeral=True,
                )
                return False
            return True

        async def save(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
            role_ids: list[int] | None = None,
        ) -> None:
            """編集モード: DB に保存して、パネル本体のメッセージを即時更新する。"""
            if not await ensure(interaction):
                return
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            current = state["panel"]
            assert isinstance(current, ticket_service.TicketPanel)
            # 対象ギルドとパネルの存在を DB で確認し直す（古いメニューからの操作を防ぐ）。
            latest = await ticket_service.get_panel(self.bot.db, current.message_id)
            if latest is None or latest.guild_id != guild.id:
                await _respond_panel(
                    interaction,
                    error_embed(
                        "パネルが見つかりません",
                        "削除された可能性があります。`/ticket panel` で作り直してください。",
                    ),
                    view=view,
                )
                return
            # メニューを開いたあとにパネルのチャンネルの閲覧権限を外されていたら、内容を扱わない。
            if problem := await _panel_view_problem(guild, latest, await _fresh_member(guild, interaction.user)):
                await _respond_panel(interaction, error_embed("保存できません", problem), view=view)
                return
            target_ids = list(latest.support_role_ids) if role_ids is None else list(role_ids)
            problems, warnings = support_role_problems(guild, target_ids, actor=interaction.user)
            if problems:
                await _respond_panel(
                    interaction,
                    error_embed("保存できません", _clip("\n".join(problems), 1000)),
                    view=view,
                )
                return
            # 保存と再描画をパネル単位で直列化する（後から保存した内容が先に描画されるのを防ぐ）。
            async with self._panel_lock(latest.message_id):
                # ロック待ちの間に権限を外されていることがある。取得後にもう一度、最新の
                # メンバー・パネル・チャンネル閲覧権限で確認する。
                actor = await _fresh_member(guild, interaction.user)
                if not _can_manage_tickets(actor):
                    await _respond_panel(
                        interaction,
                        error_embed("保存できません", "「チャンネルの管理」権限がなくなったため実行できません。"),
                        view=view,
                    )
                    return
                locked = await ticket_service.get_panel(self.bot.db, latest.message_id)
                if locked is None or locked.guild_id != guild.id:
                    await _respond_panel(
                        interaction,
                        error_embed("パネルが見つかりません", "削除された可能性があります。"),
                        view=view,
                    )
                    return
                if problem := await _panel_view_problem(guild, locked, actor):
                    await _respond_panel(interaction, error_embed("保存できません", problem), view=view)
                    return
                latest = locked
                try:
                    updated = await ticket_service.update_panel(
                        self.bot.db,
                        latest.message_id,
                        guild_id=guild.id,
                        title=title,
                        description=description,
                        support_role_ids=None if role_ids is None else target_ids,
                        # メニューを開いた時点の一覧を期待値にする（開いた後に他の人が変えていたら
                        # 古い画面のまま上書きせず、開き直しを促す）。
                        expect_support_role_ids=list(state["original_role_ids"]),
                    )
                except ValueError as error:
                    await _respond_panel(interaction, error_embed("保存できません", str(error)), view=view)
                    return
                if updated is None:
                    await _respond_panel(
                        interaction,
                        error_embed("パネルが見つかりません", "削除された可能性があります。"),
                        view=view,
                    )
                    return
                state["panel"] = updated
                state["title"] = updated.title
                state["description"] = updated.description
                state["role_ids"] = list(updated.support_role_ids)
                state["original_role_ids"] = list(updated.support_role_ids)
                embed = current_embed()
                if warnings:
                    field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
                if not await self._refresh_panel_message(guild, updated):
                    field(
                        embed,
                        "⚠️ パネルを更新できませんでした",
                        "元のメッセージが削除されたか、権限がありません。`/ticket panel` で設置し直してください。",
                        inline=False,
                    )
            await _respond_panel(interaction, embed, view=view)

        async def save_draft(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
        ) -> None:
            """作成モード: 入力したタイトル・説明文をプレビューに反映する（まだ保存しない）。"""
            if not await ensure(interaction):
                return
            if not editing and (problem := await channel_problem()):
                await _respond_panel(interaction, error_embed("設置できません", problem), view=view)
                return
            if title is not None:
                state["title"] = title
            if description is not None:
                state["description"] = description
            # Modal の送信では `edit_message` を直接返せないため、いったん保留してから更新する。
            if not interaction.response.is_done() and getattr(interaction, "type", None) is (
                discord.InteractionType.modal_submit
            ):
                await interaction.response.defer(ephemeral=True)
            await _respond_panel(interaction, current_embed(), view=view)

        async def publish_locked(interaction: discord.Interaction) -> None:
            """作成モード: 最新の状態で再検証してからパネルを投稿する。"""
            if not await ensure(interaction, allow_publishing=True):
                return
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            if channel is None:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "設置先のチャンネルが見つかりません。"),
                    view=view,
                )
                return
            member = await _fresh_member(guild, interaction.user)
            if member is None:
                await _respond_panel(
                    interaction, error_embed("設置できません", "メンバー情報を取得できませんでした。"), view=view
                )
                return
            # メニューを開いている間にチャンネルやカテゴリが変わっている可能性がある。
            try:
                fresh_channel = await _text_channel(guild, channel.id)
            except ChannelLookupError:
                fresh_channel = None
            if fresh_channel is None:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "設置先のチャンネルが見つかりません。"),
                    view=view,
                )
                return
            problem = channel_usable_problem(fresh_channel, member) or channel_usable_problem(fresh_channel, guild.me)
            if problem:
                await _respond_panel(interaction, error_embed("設置できません", problem), view=view)
                return
            if category_id is not None and await _fetch_category(guild, category_id) is None:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "カテゴリが見つかりません。"),
                    view=view,
                )
                return
            role_ids = list(state["role_ids"])
            problems, warnings = support_role_problems(guild, role_ids, actor=member)
            if problems:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", _clip("\n".join(problems), 1000)),
                    view=view,
                )
                return
            try:
                panel_title = ticket_service.clean_title(str(state["title"]))
                panel_description = ticket_service.clean_description(str(state["description"]))
            except ValueError as error:
                await _respond_panel(interaction, error_embed("設置できません", str(error)), view=view)
                return
            try:
                message = await fresh_channel.send(
                    embed=_panel_embed(panel_title, panel_description), view=TicketPanelView()
                )
            except discord.Forbidden:
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "Bot にこのチャンネルへ投稿する権限がありません。"),
                    view=view,
                )
                return
            except discord.HTTPException:
                logger.exception("チケットパネルの投稿に失敗しました")
                await _respond_panel(
                    interaction, error_embed("設置できません", "時間をおいて再試行してください。"), view=view
                )
                return
            try:
                created = await ticket_service.create_panel(
                    self.bot.db,
                    message_id=message.id,
                    guild_id=guild.id,
                    channel_id=fresh_channel.id,
                    category_id=category_id,
                    support_role_ids=role_ids,
                    title=panel_title,
                    description=panel_description,
                )
            except ValueError as error:
                await self._discard_panel_message(message)
                await _respond_panel(interaction, error_embed("設置できません", str(error)), view=view)
                return
            except Exception:
                logger.exception("チケットパネルの登録に失敗しました")
                await self._discard_panel_message(message)
                await _respond_panel(
                    interaction,
                    error_embed("設置できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                    view=view,
                )
                return
            state["published"] = True
            embed = success_embed("チケットパネルを設置しました", f"{fresh_channel.mention} に投稿しました。")
            field(embed, "メッセージ ID", f"`{message.id}`", inline=True)
            field(embed, "サポートロール", f"{len(created.support_role_ids)} 個", inline=True)
            field(
                embed,
                "あとから変える",
                "`/ticket edit` でタイトル・説明文・サポートロールを変えられます。",
                inline=False,
            )
            if warnings:
                field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
            # 設置できたらメニューは閉じる（ボタンを残すと二重設置の元になる）。
            await _respond_panel(interaction, embed)

        async def publish(interaction: discord.Interaction) -> None:
            """設置ボタン: 連打・二重実行を防いでから投稿する。"""
            if state["published"]:
                await interaction.response.send_message(
                    embed=info_embed("設置済みです", "このメニューからの設置は完了しています。"),
                    ephemeral=True,
                )
                return
            if state["publishing"]:
                await interaction.response.send_message(
                    embed=info_embed("設置しています", "完了するまでお待ちください。"),
                    ephemeral=True,
                )
                return
            state["publishing"] = True
            try:
                await publish_locked(interaction)
            finally:
                state["publishing"] = False

        async def on_roles_selected(interaction: discord.Interaction) -> None:
            if not await ensure(interaction):
                return
            raw_data = interaction.data
            data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
            values = data.get("values")
            role_ids = [int(value) for value in values if value.isdecimal()] if isinstance(values, list) else []
            if not role_ids:
                await interaction.response.send_message(
                    embed=error_embed("ロールを選んでください", "サポートロールを 1 つ以上選んでください。"),
                    ephemeral=True,
                )
                return
            problems, warnings = support_role_problems(guild, role_ids, actor=interaction.user)
            if problems:
                await interaction.response.send_message(
                    embed=error_embed("このロールは選べません", _clip("\n".join(problems), 1000)),
                    ephemeral=True,
                )
                return
            if editing:
                await save(interaction, role_ids=role_ids)
                return
            if problem := await channel_problem():
                await interaction.response.send_message(embed=error_embed("設置できません", problem), ephemeral=True)
                return
            state["role_ids"] = role_ids
            embed = current_embed()
            if warnings:
                field(embed, "⚠️ 注意", _clip("\n".join(warnings), 1000), inline=False)
            await interaction.response.edit_message(embed=embed, view=view)

        select: discord.ui.RoleSelect[discord.ui.View] = discord.ui.RoleSelect(
            placeholder="サポートロールを選ぶ（複数可・選んだロールに置き換えます）",
            min_values=1,
            max_values=ticket_service.MAX_SUPPORT_ROLES,
            row=0,
        )
        select.callback = on_roles_selected  # type: ignore[method-assign]
        view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)
        view.add_item(select)

        text_button: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="タイトル・説明を編集", style=discord.ButtonStyle.primary, emoji="📝", row=1
        )

        async def on_text(interaction: discord.Interaction) -> None:
            if not await ensure(interaction):
                return
            await interaction.response.send_modal(
                TicketPanelTextModal(
                    title_text=str(state["title"]),
                    description_text=str(state["description"]),
                    save=save if editing else save_draft,
                )
            )

        text_button.callback = on_text  # type: ignore[method-assign]
        view.add_item(text_button)

        if editing:
            clear: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="サポートロールを外す", style=discord.ButtonStyle.secondary, emoji="🧹", row=1
            )

            async def on_clear(interaction: discord.Interaction) -> None:
                if not await ensure(interaction):
                    return
                await save(interaction, role_ids=[])

            clear.callback = on_clear  # type: ignore[method-assign]
            view.add_item(clear)
        else:
            install: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="設置する", style=discord.ButtonStyle.success, emoji="🎫", row=1
            )
            install.callback = publish  # type: ignore[method-assign]
            view.add_item(install)

        close: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="閉じる", style=discord.ButtonStyle.secondary, row=2
        )

        async def on_close(interaction: discord.Interaction) -> None:
            if not await ensure(interaction):
                return
            await _respond_panel(interaction, info_embed("設定メニューを閉じました", "パネルはそのまま使えます。"))

        close.callback = on_close  # type: ignore[method-assign]
        view.add_item(close)
        return view

    async def _refresh_panel_message(self, guild: discord.Guild, panel: ticket_service.TicketPanel) -> bool:
        """保存済みパネルのメッセージ（Embed）を最新の内容に更新する。"""
        try:
            channel = await _text_channel(guild, panel.channel_id)
        except ChannelLookupError:
            logger.warning("パネルのチャンネルを取得できませんでした: %s", panel.channel_id)
            return False
        if channel is None:
            logger.warning("パネルのチャンネルが見つかりませんでした: %s", panel.channel_id)
            return False
        try:
            message = channel.get_partial_message(panel.message_id)
            await message.edit(embed=panel_embed(panel), view=TicketPanelView())
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.warning("パネルのメッセージを更新できませんでした: %s", panel.message_id)
            return False
        return True

    @group_command(ticket, name="edit", description="チケットパネルのタイトル・説明文・サポートロールを編集します。")
    @app_commands.describe(
        message_id="編集するパネルのメッセージID（省略するとこのチャンネルのパネル。候補から選べます）",
    )
    @app_commands.autocomplete(message_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def edit(self, ctx: commands.Context, message_id: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        if ctx.interaction is not None:
            # DB 検索やチャンネルの REST 取得で 3 秒を超えても応答できるよう、先に保留する。
            await ctx.interaction.response.defer(ephemeral=True)
        panel: ticket_service.TicketPanel | None = None
        if message_id is not None:
            try:
                value = parse_message_id(message_id)
                if value > tuning.MAX_SNOWFLAKE:
                    raise ValueError("メッセージ ID が大きすぎます。")
            except ValueError:
                await _reply_command(
                    ctx, error_embed("パネルが見つかりません", "メッセージIDは数字で指定してください。")
                )
                return
            panel = await ticket_service.get_panel(self.bot.db, value)
            if panel is not None and panel.guild_id != guild.id:
                # 別のサーバーのパネルは内容も操作も見せない。
                panel = None
        else:
            if not isinstance(ctx.channel, discord.TextChannel):
                await _reply_command(
                    ctx,
                    error_embed("操作できません", "パネルのチャンネルで実行するか、メッセージIDを指定してください。"),
                )
                return
            panel = await ticket_service.get_panel_by_channel(self.bot.db, guild.id, ctx.channel.id)
        if panel is None:
            await _reply_command(
                ctx,
                error_embed(
                    "パネルが見つかりません",
                    "このサーバーに登録されたパネルではありません。`/ticket list` で一覧を確認するか、"
                    "パネルのチャンネルで `/ticket edit` を実行してください。",
                ),
            )
            return
        channel = guild.get_channel(panel.channel_id)
        if problem := await _panel_view_problem(guild, panel, ctx.author):
            await _reply_command(ctx, error_embed("操作できません", problem))
            return
        if ctx.interaction is None:
            # プレフィックスの返信は誰でも読めるため、パネルの内容入りのメニューは出さない。
            await _reply_command(
                ctx,
                info_embed(
                    "編集メニューはスラッシュコマンドで開きます",
                    "編集は、パネルの内容を含むメニュー（実行した人だけに表示）で行います。\n"
                    "`/ticket edit` を実行してください。",
                ),
            )
            return
        view = self._build_panel_view(
            guild=guild,
            owner_id=ctx.author.id,
            channel=channel if isinstance(channel, discord.TextChannel) else None,
            category_id=panel.category_id,
            title_text=panel.title,
            description_text=panel.description,
            panel=panel,
        )
        embed = self._preview_embed(
            guild=guild,
            channel=channel if isinstance(channel, discord.TextChannel) else None,
            category_id=panel.category_id,
            title_text=panel.title,
            description_text=panel.description,
            role_ids=list(panel.support_role_ids),
            panel=panel,
        )
        await _reply_command(ctx, embed, view=view)

    @group_command(ticket, name="list", description="このサーバーのチケットパネル一覧を表示します。")
    @commands.has_guild_permissions(manage_channels=True)
    async def list_panels(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        if ctx.interaction is not None:
            await ctx.interaction.response.defer(ephemeral=True)
        panels = await ticket_service.list_panels(self.bot.db, guild.id)
        if not panels:
            await _reply_command(
                ctx, info_embed("チケットパネルはありません", "`/ticket panel` でパネルを設置できます。")
            )
            return
        visible = []
        for panel in panels:
            if await _panel_view_problem(guild, panel, ctx.author) is None:
                visible.append(panel)
        if ctx.interaction is None:
            # プレフィックスの返信はチャンネル全員が読める。非公開チャンネルのパネル名や ID を
            # 流さないよう、`@everyone` が見られるチャンネルのパネルだけを出す。
            visible = [
                panel
                for panel in visible
                if (
                    (channel := guild.get_channel(panel.channel_id)) is not None
                    and isinstance(channel, discord.TextChannel)
                    and _publicly_viewable(channel)
                )
            ]
        if not visible:
            await _reply_command(
                ctx,
                info_embed(
                    "表示できるチケットパネルはありません",
                    "パネルのチャンネルを見る権限がないか、チャンネルが削除されています。\n"
                    "非公開チャンネルのパネルは、スラッシュの `/ticket list` で実行した人だけに表示できます。",
                ),
            )
            return
        embed = info_embed("🎫 チケットパネル一覧", f"{len(visible)} 件（新しい順）")
        for panel in visible:
            channel = guild.get_channel(panel.channel_id)
            title, _ = ticket_service.panel_text(panel)
            where = channel.mention if channel is not None else f"`{panel.channel_id}`（削除済み）"
            if len(embed.fields) >= 24 or len(embed) > 5_200:
                field(embed, "ほか", "一覧が長いため、ここまで表示しています。", inline=False)
                break
            field(
                embed,
                _clip(title, 100),
                f"チャンネル: {where}\nメッセージID: `{panel.message_id}`\n"
                f"サポートロール: {len(panel.support_role_ids)} 個\n編集: `/ticket edit message_id:{panel.message_id}`",
                inline=False,
            )
        # 非公開チャンネルのパネル名・ID をチャンネル全体に流さない（スラッシュは実行者だけに返す）。
        await _reply_command(ctx, embed)

    @group_command(ticket, name="add", description="このチケットにメンバーを追加します。")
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

    @group_command(ticket, name="unclaim", description="このチケットの担当を外します。")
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

    @group_command(ticket, name="remove", description="このチケットからメンバーを外します。")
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

    @group_command(ticket, name="close", description="このチャンネルのチケットを閉じます（確認あり）。")
    @commands.guild_only()
    async def close(self, ctx: commands.Context) -> None:
        if ctx.guild is None or not isinstance(
            ctx.channel, (discord.abc.GuildChannel, discord.Thread, discord.PartialMessageable)
        ):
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
        ch_name = getattr(ctx.channel, "name", str(ctx.channel.id))
        await ctx.reply(
            embed=info_embed(
                "チケットを閉じますか？",
                f"このチャンネル（`{ch_name}`）は削除されます。元に戻せません。",
            ),
            view=TicketCloseView(),
            mention_author=False,
        )

    @group_command(ticket, name="status", description="このサーバーのチケット状況を表示します。")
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
