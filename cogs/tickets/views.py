"""チケットの永続 View（作成・担当・担当解除・閉じる）と編集 Modal。"""

from __future__ import annotations

import logging
from typing import Any

import discord

from cogs.ui import (
    bot_client,
    bot_db,
    error_embed,
    fetch_private_log_channel,
    info_embed,
    success_embed,
    warning_embed,
)
from services import guild_settings
from services import tickets as ticket_service

from .autoclose import forget_ticket_channel, remember_ticket_channel
from .constants import EPHEMERAL_UI_TIMEOUT, TICKET_LEAK_NOTE
from .embeds import ticket_status_embed
from .forms import (
    ANSWER_CUSTOM_IDS,
    FORM_MODAL_ID,
    PendingFormStore,
    TicketFormModal,
    extract_modal_value,
    remember_pending_form,
    take_pending_form,
)
from .helpers import _can_close, _is_staff, _member_is_staff, _number_from_name, refresh_status_message
from .transcript import _log_claim, _log_close

logger = logging.getLogger(__name__)


async def _send_ephemeral(interaction: discord.Interaction, embed: discord.Embed) -> None:
    """defer 後（応答済み）なら followup、未応答なら初期応答で ephemeral に返す。"""
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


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


async def respond_if_existing_ticket(interaction: discord.Interaction, guild: discord.Guild) -> bool:
    """同じ人が既に開いている（または終了処理中の）チケットがあれば案内を返して `True`。

    送信済みの案内（見つけたチャンネル・状態）をそのまま返し、呼び出し側は新しく作らない。
    終了処理中でチャンネルが残っている間は二重作成を許さず、Discord 側で削除済み
    （`NotFound`）のときだけ枠を解放する。確認できない（権限不足・一時的な失敗）ときは
    安全側で止める。
    """
    db = bot_db(interaction)
    existing = await ticket_service.get_open_by_user(db, guild.id, interaction.user.id)
    if existing is None:
        latest = await ticket_service.get_latest_by_user(db, guild.id, interaction.user.id)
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
                await _send_ephemeral(
                    interaction,
                    error_embed(
                        "チケットの状態を確認できません",
                        "前回のチケットの終了処理が残っている可能性があります。少し待ってから、"
                        "もう一度「チケットを作成」を押してください。解決しない場合はサーバー管理者にご連絡ください。",
                    ),
                )
                return True
            else:
                existing = latest
    if existing is not None:
        channel = guild.get_channel(existing.channel_id)
        alive = channel is not None
        if not alive:
            # キャッシュにないだけの可能性があるため、取得して NotFound のときだけ閉じる。
            try:
                await bot_client(interaction).fetch_channel(existing.channel_id)
                alive = True
            except discord.NotFound:
                alive = False
                await ticket_service.close_missing_channel(db, existing.channel_id)
            except (discord.Forbidden, discord.HTTPException):
                alive = True
        if not alive:
            existing = None
    if existing is None:
        return False
    state = "終了処理中のチケット" if existing.status != "open" else "開いているチケット"
    channel = guild.get_channel(existing.channel_id)
    await _send_ephemeral(
        interaction,
        error_embed(
            "すでにチケットがあります",
            f"{state}: {channel.mention if channel else f'`{existing.channel_id}`'}\n"
            "解決したらそのチャンネルで「チケットを閉じる」を押してください。",
        ),
    )
    return True


async def create_ticket_after_checks(
    interaction: discord.Interaction,
    *,
    panel: ticket_service.TicketPanel,
    answers: list[ticket_service.TicketFormAnswer] | None = None,
) -> None:
    """既存チケットの確認まで済んだあとの、チャンネル作成・登録・案内送信・ログ。

    通常の「チケットを作成」押下と、事前フォームの Modal 提出の両方から呼ぶ。
    事前フォームの回答はチケット（非公開チャンネル）の初回 Embed と DB にだけ保存する。
    Embed の中身は Discord ではメンションにならないため、メッセージ本文の作成者メンション
    だけは許可し、ロール・@everyone・他のユーザーへのメンションは許可しない
    （`AllowedMentions(users=[member], roles=False, everyone=False)`）。
    """
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        await _send_ephemeral(interaction, error_embed("作成できません", "この操作はサーバー内でのみ行えます。"))
        return
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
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
        member: discord.PermissionOverwrite(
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
            ticket_service.channel_name(member.name, number),
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
            topic=f"サポートチケット #{number} / 作成者: {member} ({member.id})",
            reason=f"チケット作成: {member}",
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
            user_id=member.id,
            form_answers=answers,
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
    remember_ticket_channel(interaction.client, channel.id)

    welcome_kwargs: dict[str, Any] = {
        "content": member.mention,
        "embed": ticket_status_embed(ticket, number=number, channel_name=channel.name),
        "view": TicketControlView(),
        # 事前フォームの回答（利用者の自由入力）は Embed にだけ出すのでメンションにならない。
        # 本文の作成者メンションだけを許可し、ロール・@everyone・他のユーザーは飛ばさない。
        "allowed_mentions": discord.AllowedMentions(users=[member], roles=False, everyone=False)
        if ticket.form_answers
        else discord.AllowedMentions(users=True),
    }
    welcome_sent = False
    for attempt in range(2):
        try:
            await channel.send(**welcome_kwargs)
            welcome_sent = True
            break
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            if attempt == 0 and status == 429:
                # レート制限は一時的なので 1 回だけやり直す。
                logger.warning("チケットの案内メッセージがレート制限されました（再試行します）: %s", channel.id)
                continue
            logger.exception("チケットの案内メッセージを送信できませんでした: %s", channel.id)
            break
    if not welcome_sent:
        # 案内（担当・閉じるボタン）の無いチケットを残さない。チャンネルと登録を取り消す。
        logger.error("チケットの案内メッセージを送信できないため、作成を取り消します: %s", channel.id)
        deleted = True
        try:
            await channel.delete(reason="チケットの案内メッセージを送信できなかったため取り消し")
        except discord.HTTPException:
            deleted = False
            logger.warning("案内失敗後のチャンネル削除に失敗しました: %s", channel.id)
        forget_ticket_channel(interaction.client, channel.id)
        try:
            await ticket_service.close_missing_channel(bot_db(interaction), channel.id)
        except Exception:
            logger.exception("案内失敗後のチケット登録の取り消しに失敗しました: %s", channel.id)
        details = (
            "チケットの案内メッセージを送信できなかったため、作成を取り消しました。"
            "時間をおいて、もう一度お試しください。"
            if deleted
            else f"チケットの案内メッセージを送信できず、作成した {channel.mention} も削除できませんでした。"
            "お手数ですが、チャンネルを削除してから管理者にご連絡ください。"
        )
        await interaction.followup.send(embed=error_embed("作成できません", details), ephemeral=True)
        return

    await _log_ticket_event(interaction, opened=True, channel=channel, ticket=ticket)
    await interaction.followup.send(
        embed=success_embed("チケットを作成しました", f"{channel.mention} で対応します。"), ephemeral=True
    )


async def _log_ticket_event(
    interaction: discord.Interaction,
    *,
    opened: bool,
    channel: discord.TextChannel,
    ticket: ticket_service.Ticket,
) -> None:
    """チケットの作成・終了を非公開のログチャンネルへ残す（公開チャンネルには送らない）。"""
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
        guild = interaction.guild
        if await respond_if_existing_ticket(interaction, guild):
            return
        if panel.form_questions:
            # 事前フォームが設定されているパネルは、回答を待ってから作成する。
            # どのパネルの Modal かは Cog の保留状態（短命・1 回だけ）で覚え、提出は on_interaction で受ける。
            store = getattr(bot_client(interaction).get_cog("Tickets"), "_pending_ticket_forms", None)
            if store is None:
                await interaction.response.send_message(
                    embed=error_embed(
                        "作成できません", "チケットの機能が読み込まれていません。時間をおいてもう一度お試しください。"
                    ),
                    ephemeral=True,
                )
                return
            if not remember_pending_form(
                store,
                guild_id=guild.id,
                user_id=interaction.user.id,
                message_id=panel.message_id,
                channel_id=panel.channel_id,
                questions=list(panel.form_questions),
            ):
                await interaction.response.send_message(
                    embed=warning_embed(
                        "事前フォームを開いています",
                        "別のパネルの事前フォームに回答中です。先にそちらに回答してから、もう一度押してください。",
                    ),
                    ephemeral=True,
                )
                return
            await interaction.response.send_modal(
                TicketFormModal(panel_title=panel.title, questions=list(panel.form_questions))
            )
            return
        await create_ticket_after_checks(interaction, panel=panel)

    async def _log(
        self,
        interaction: discord.Interaction,
        *,
        opened: bool,
        channel: discord.TextChannel,
        ticket: ticket_service.Ticket,
    ) -> None:
        await _log_ticket_event(interaction, opened=opened, channel=channel, ticket=ticket)


async def handle_form_interaction(cog: object, interaction: discord.Interaction) -> bool:
    """事前フォーム Modal の提出を `on_interaction` から受ける（対象外なら `False`）。

    `cog` は Tickets Cog。保留状態は `cog._pending_ticket_forms` から読む（モジュール全体の
    可変状態にしない。拡張の再読み込みで状態が分断されるのを防ぐ）。
    """
    if interaction.type is not discord.InteractionType.modal_submit:
        return False
    raw_data = interaction.data
    data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
    if data.get("custom_id") != FORM_MODAL_ID:
        return False
    store = getattr(cog, "_pending_ticket_forms", None)
    if store is None:
        await _send_ephemeral(
            interaction,
            error_embed("作成できません", "チケットの機能が読み込まれていません。時間をおいてもう一度お試しください。"),
        )
        return True
    await _submit_form(interaction, data, store)
    return True


async def _restore_pending_after_error(
    store: PendingFormStore,
    interaction: discord.Interaction,
    guild: discord.Guild,
    pending: Any,
) -> None:
    """チケットが作られていないときだけ保留を戻し、開き直さずに再提出できるようにする。"""
    try:
        existing = await ticket_service.get_open_by_user(bot_db(interaction), guild.id, interaction.user.id)
    except Exception:
        logger.exception("保留の復元前にチケットの有無を確認できませんでした: guild=%s", guild.id)
        return
    if existing is not None:
        return
    remember_pending_form(
        store,
        guild_id=pending.guild_id,
        user_id=pending.user_id,
        message_id=pending.message_id,
        channel_id=pending.channel_id,
        questions=list(pending.questions),
    )


async def _submit_form(interaction: discord.Interaction, data: dict[str, Any], store: PendingFormStore) -> None:
    """事前フォームの回答を受け取り、検証してチケットを作成する。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            embed=error_embed("作成できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
        )
        return
    # Modal の応答期限（3 秒）を過ぎないよう、DB や Discord の確認より先に defer する。
    # これ以降の案内は followup で返す（`_send_ephemeral`）。
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    pending = take_pending_form(store, guild.id, interaction.user.id)
    if pending is None:
        await _send_ephemeral(
            interaction,
            error_embed(
                "フォームの有効期限が切れました",
                "もう一度パネルの「チケットを作成」を押してください。",
            ),
        )
        return
    if pending.guild_id != guild.id or pending.user_id != interaction.user.id:
        await _send_ephemeral(
            interaction,
            error_embed("作成できません", "フォームの情報を確認できませんでした。もう一度押してください。"),
        )
        return
    # defer 後の処理は想定外の例外でも必ず応答を返す（未応答のまま保留だけ消えるのを防ぐ）。
    try:
        # 提出までの間にパネルが削除された・別ギルドに移った場合に備えて、もう一度 DB で確かめる。
        panel = await ticket_service.get_panel(bot_db(interaction), pending.message_id)
        if panel is None or panel.guild_id != guild.id:
            await _send_ephemeral(
                interaction, error_embed("パネルが見つかりません", "`/ticket panel` で作り直してください。")
            )
            return
        raw_answers = [
            extract_modal_value(data.get("components"), custom_id) or ""
            for custom_id in ANSWER_CUSTOM_IDS[: len(pending.questions)]
        ]
        try:
            answers = ticket_service.clean_form_answers(pending.questions, raw_answers)
        except ValueError as error:
            await _send_ephemeral(interaction, error_embed("回答を確認してください", str(error)))
            return
        if await respond_if_existing_ticket(interaction, guild):
            return
        # 回答は押した時点の質問（pending.questions）に合わせて保存する。パネルの最新設定ではなく、
        # 利用者が実際に見た質問のスナップショットを使う。
        await create_ticket_after_checks(interaction, panel=panel, answers=answers)
    except Exception:
        logger.exception("事前フォームの提出処理に失敗しました: guild=%s", guild.id)
        await _restore_pending_after_error(store, interaction, guild, pending)
        try:
            await _send_ephemeral(
                interaction,
                error_embed("作成できません", "処理に失敗しました。時間をおいて、もう一度お試しください。"),
            )
        except Exception:
            logger.exception("事前フォームのエラー案内を送信できませんでした: guild=%s", guild.id)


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
                await interaction.message.edit(embed=ticket_status_embed(updated, number=number, channel_name=ch_name))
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
            label="チケットを閉じる",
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
            if latest is not None and latest.status == "open" and latest.autoclose_state == "closing":
                await interaction.followup.send(
                    embed=info_embed(
                        "自動クローズで終了処理中です",
                        "このチケットは自動クローズの終了処理中です。少し待ってから、もう一度お試しください。",
                    ),
                    ephemeral=True,
                )
                return
            if latest is None or latest.status != "closed":
                await interaction.followup.send(
                    embed=error_embed("閉じられませんでした", "もう一度「チケットを閉じる」を押してください。"),
                    ephemeral=True,
                )
                return
            if latest.autoclose_state == "pending_delete":
                # 自動クローズで会話ログは保存済み。再送せずチャンネル削除だけ再試行する。
                try:
                    await channel.delete(reason=f"チケット終了（{interaction.user}）")
                except discord.HTTPException:
                    await interaction.followup.send(
                        embed=warning_embed(
                            "チャンネルを削除できませんでした",
                            "会話ログは自動クローズで保存済みです。Bot の権限を確認して、もう一度「チケットを閉じる」で削除を再試行してください。",
                        ),
                        ephemeral=True,
                    )
                    return
                await ticket_service.finish_autoclose_delete(bot_db(interaction), channel.id)
                await interaction.followup.send(
                    embed=success_embed(
                        "チケットを閉じました",
                        "自動クローズで保存済みの会話ログを残して、チャンネルを削除しました。",
                    ),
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
