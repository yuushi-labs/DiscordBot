"""管理: モデレーション・履歴・監査ログ。"""

from __future__ import annotations

import contextlib
import functools
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    channel_usable_problem,
    display_reason,
    ensure_action,
    error_embed,
    fetch_private_log_channel,
    field,
    info_embed,
    member_has_permission,
    member_outranks,
    moderator_only,
    private_log_channel_problem,
    store_reason,
    success_embed,
    warning_embed,
)
from services import ai_moderation, moderation, tuning, view_state
from services.guild_settings import get_settings, update_settings
from services.view_state import ViewState

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

COLOR_DELETE = discord.Color.dark_red()

# 確認の種類 → (見出し, 必要な Discord 権限)
CONFIRM_KINDS: dict[str, tuple[str, str]] = {
    "ban_confirm": ("BAN", "ban_members"),
    "kick_confirm": ("キック", "kick_members"),
    "purge_confirm": ("一括削除", "manage_messages"),
    "lock_confirm": ("ロック", "manage_channels"),
}


def _purge_channel_problem(
    channel: discord.abc.GuildChannel,
    member: discord.abc.User | discord.Member,
    bot_member: discord.abc.User | discord.Member | None = None,
) -> str | None:
    """purge 実行時のチャンネル・権限の再検証。

    `channel_usable_problem` の引数は `(channel, member)` の順。逆に渡すと常に
    「サーバー内のテキストチャンネルでのみ行えます」になり、ボタンが動かなくなる。

    Bot 側の権限も見る。`read_message_history` が無いと Discord は例外ではなく
    空の履歴を返すため、「0 件削除しました」と成功表示してしまう。
    """
    if problem := channel_usable_problem(channel, member, permission="manage_messages"):
        return problem
    if bot_member is not None and isinstance(channel, discord.TextChannel):
        permissions = channel.permissions_for(bot_member)
        missing = [
            label
            for name, label in (
                ("read_message_history", "メッセージ履歴を読む"),
                ("manage_messages", "メッセージの管理"),
            )
            if not getattr(permissions, name, False)
        ]
        if missing:
            return (
                f"Bot に {channel.mention} の「{'」「'.join(missing)}」権限がありません。"
                "チャンネルの権限を修正してから、もう一度「削除を実行」を押してください。"
            )
    return None


def _confirm_description(kind: str, payload: dict) -> str:
    reason = display_reason(payload.get("reason"))
    if kind == "purge_confirm":
        member_id = payload.get("member_id")
        target = f"<@{member_id}> の" if member_id else ""
        return (
            f"対象: <#{payload.get('channel_id')}> の{target}直近 {payload.get('count')} 件\n\n"
            "「削除を実行」を押すと削除します。"
        )
    if kind == "lock_confirm":
        return (
            f"対象: <#{payload.get('channel_id')}>\n"
            "`@everyone` の送信権限を剥奪します。\n\n「ロックを実行」を押すと実行します。"
        )
    label = CONFIRM_KINDS[kind][0]
    return f"対象: <@{payload.get('user_id')}>\n理由: {reason}\n\n「{label}を実行」を押すと実行します。"


def confirm_embed(kind: str, payload: dict) -> discord.Embed:
    label = CONFIRM_KINDS[kind][0]
    return warning_embed(f"{label}の確認", _confirm_description(kind, payload))


def _view_for_kind(bot: DiscordBot, kind: str) -> discord.ui.View:
    return {
        "ban_confirm": BanConfirmView,
        "kick_confirm": KickConfirmView,
        "purge_confirm": PurgeConfirmView,
        "lock_confirm": LockConfirmView,
    }[kind](bot)


async def _log_punishment(
    bot: DiscordBot, guild: discord.Guild, action: str, user_id: int, moderator_id: int, reason: str | None
) -> None:
    """処罰をログチャンネルへ流す。失敗しても呼び出し側の完了処理を止めない。"""
    try:
        settings = await get_settings(bot.db, guild.id)
        if settings.log_channel_id is None:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        # 処罰ログには理由（利用者の入力）が入る。頻度が低いので、送信の直前に Discord から
        # 宛先を取り直して非公開かを確認する（キャッシュの遅れを見ない）。
        channel, problem = await fetch_private_log_channel(
            guild,
            settings.log_channel_id,
            leak_note="処罰の記録には、理由などの非公開の情報が含まれるため、",
        )
        if channel is None:
            logger.warning("処罰ログの送信を中止しました guild=%s: %s", guild.id, problem)
            return
        embed = warning_embed(
            f"処罰: {moderation.ACTION_LABELS.get(action, action)}",
            f"対象: <@{user_id}>\n実行者: <@{moderator_id}>\n理由: {display_reason(reason)}",
        )
        await channel.send(embed=embed)
    except discord.HTTPException:
        logger.warning("処罰ログの送信に失敗しました guild=%s", guild.id)
    except Exception:
        # 設定取得・DB の失敗で確認 View が `executing` のまま残らないようにする。
        logger.exception("処罰ログの記録に失敗しました guild=%s", guild.id)


async def _record_punishment(
    bot: DiscordBot,
    *,
    guild_id: int,
    user_id: int,
    moderator_id: int | None,
    action: str,
    reason: str | None = None,
    expires_at: str | None = None,
    message_id: int | None = None,
) -> bool:
    """処罰履歴を保存する。失敗しても呼び出し側の完了処理を止めない。"""
    try:
        await moderation.record(
            bot.db,
            guild_id=guild_id,
            user_id=user_id,
            moderator_id=moderator_id,
            action=action,
            reason=reason,
            expires_at=expires_at,
            message_id=message_id,
        )
        return True
    except Exception:
        logger.exception("処罰履歴の記録に失敗しました guild=%s action=%s", guild_id, action)
        return False


class ReasonModal(discord.ui.Modal, title="理由を入力"):
    def __init__(self, bot: DiscordBot, *, message_id: int, label: str, kind: str) -> None:
        super().__init__(timeout=None, custom_id="admin:reason:modal")
        self.bot = bot
        self.message_id = message_id
        self.label = label
        self.kind = kind
        self.reason_input = discord.ui.TextInput(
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
                message = await interaction.channel.fetch_message(self.message_id)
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


def _hierarchy_problem(interaction: discord.Interaction, state: ViewState, *, target_id: int) -> str | None:
    """確認の実行時に対象との階層を再検証する（実行した人と確認を作った人の両方）。

    ボタンを押した人が同権限の別モデレーターでも、対象より上位にいなければ実行できない。
    コマンド実行と確認実行の間にロールが変わった場合もここで止まる。
    通知は呼び出し側に任せる（通知が失敗しても claim を解放できるようにするため）。
    """
    if interaction.guild is None:
        return None
    target = interaction.guild.get_member(int(target_id))
    if target is None:
        return None  # 退出済みなどは各処理側の案内に任せる
    actor_id = state.payload.get("actor_id")
    creator = interaction.guild.get_member(int(actor_id)) if isinstance(actor_id, int) else None
    problems: list[str] = []
    for person in (interaction.user, creator):
        if person is None or not isinstance(person, discord.Member):
            continue
        if (problem := member_outranks(person, target)) is not None:
            problems.append(problem)
    return "\n".join(dict.fromkeys(problems)) if problems else None


async def _claim(bot: DiscordBot, interaction: discord.Interaction, kind: str) -> ViewState | None:
    """確認状態を pending から executing へ原子的に移す。失敗時は応答済みで None。"""
    if interaction.message is None:
        await interaction.response.send_message(
            embed=error_embed("この確認は無効です", "もう一度コマンドを実行してください。"), ephemeral=True
        )
        return None
    # Discord の初回応答は 3 秒以内に必要なので、状態を確保する前に defer する。
    # defer が失敗した場合は状態を変えない（実行していないのに `executing` を残さない）。
    try:
        await interaction.response.defer()
    except discord.HTTPException:
        logger.warning("確認操作の応答に失敗しました message=%s", interaction.message.id)
        return None
    state = await view_state.claim(bot.db, interaction.message.id, kind)
    if state is None:
        current = await view_state.get(bot.db, interaction.message.id)
        if current is None:
            title, description = "この確認は無効です", "もう一度コマンドを実行してください。"
        elif view_state.status_of(current) == view_state.STATUS_INTERRUPTED:
            # 結果不明のまま残っている。二重に処置せず、ボタンも外して終了する。
            await interaction.edit_original_response(
                embed=error_embed(
                    "この確認は中断されました",
                    "前回の実行結果を確認できませんでした。処罰履歴（`/history`）やログを確認し、"
                    "必要ならコマンドからやり直してください。",
                ),
                view=None,
            )
            await view_state.delete(bot.db, interaction.message.id)
            return None
        else:
            title, description = "この確認は操作済みです", "すでに実行またはキャンセルされています。"
        await interaction.followup.send(embed=error_embed(title, description), ephemeral=True)
        return None
    view_state.mark_active(bot.db, interaction.message.id)
    return state


async def _finish(bot: DiscordBot, interaction: discord.Interaction, embed: discord.Embed) -> None:
    if interaction.message is not None:
        view_state.unmark_active(bot.db, interaction.message.id)
    try:
        await interaction.edit_original_response(embed=embed, view=None)
    except discord.HTTPException:
        logger.warning("確認メッセージの更新に失敗しました")
    if interaction.message is not None:
        await view_state.delete(bot.db, interaction.message.id)


async def _fail(
    bot: DiscordBot,
    interaction: discord.Interaction,
    kind: str,
    embed: discord.Embed,
    *,
    claim_token: str | None = None,
) -> None:
    """失敗時は状態を pending に戻し、ボタンを残して再試行できるようにする。

    `interrupted` など実行中以外の状態は戻さない。再試行用のボタンも、戻せたときだけ残す。
    戻すのは取得時の世代トークン（`claim_token`）が一致する場合だけ。
    """
    released = False
    if interaction.message is not None:
        # 先に pending へ戻してから active を外す（外した直後に recover_interrupted が
        # 中断扱いにしても、状態が executing のまま残ることがないように）。
        released = await view_state.release_claim(bot.db, interaction.message.id, token=claim_token)
        view_state.unmark_active(bot.db, interaction.message.id)
    try:
        await interaction.edit_original_response(embed=embed, view=_view_for_kind(bot, kind) if released else None)
    except discord.HTTPException:
        logger.warning("確認メッセージの更新に失敗しました")


def _tracks_execution(handler):
    """処置の実行中であることを記録し、例外で終わっても必ず解除する（active_claims の取り残し防止）。"""

    @functools.wraps(handler)
    async def wrapper(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        try:
            await handler(self, interaction, button)
        finally:
            if interaction.message is not None:
                view_state.unmark_active(self.bot.db, interaction.message.id)

    return wrapper


# --------------------------------------------------------------------------- #
# 確認 View（永続）
# --------------------------------------------------------------------------- #
class BanConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="BAN を実行", style=discord.ButtonStyle.danger, custom_id="admin:ban:execute")
    @_tracks_execution
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "ban_members", action_label="BAN"):
            return
        state = await _claim(self.bot, interaction, "ban_confirm")
        if state is None:
            return
        user_id = int(state.payload["user_id"])
        reason = state.payload.get("reason")
        if problem := _hierarchy_problem(interaction, state, target_id=user_id):
            await _fail(
                self.bot,
                interaction,
                "ban_confirm",
                error_embed("BAN できませんでした", problem),
                claim_token=state.payload.get("claim_token"),
            )
            return
        member = interaction.guild.get_member(user_id)
        try:
            if member is not None:
                # 監査ログには保存した理由と同じ文字列を渡す（表示用エスケープを混ぜない）。
                await member.ban(reason=reason)
            else:
                await interaction.guild.ban(discord.Object(id=user_id), reason=reason)
        except discord.HTTPException:
            await _fail(
                self.bot,
                interaction,
                "ban_confirm",
                error_embed("BAN できませんでした", "Bot の権限不足か、対象のロールが Bot より上位です。"),
                claim_token=state.payload.get("claim_token"),
            )
            return
        await _record_punishment(
            self.bot,
            guild_id=interaction.guild.id,
            user_id=user_id,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_BAN,
            reason=reason,
            message_id=interaction.message.id,
        )
        await _log_punishment(self.bot, interaction.guild, moderation.ACTION_BAN, user_id, interaction.user.id, reason)
        await _finish(self.bot, interaction, success_embed("BAN を実行しました", f"対象: <@{user_id}>"))

    @discord.ui.button(label="理由を入力", style=discord.ButtonStyle.secondary, custom_id="admin:ban:reason")
    async def reason(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "ban_members", action_label="BAN"):
            return
        await interaction.response.send_modal(
            ReasonModal(self.bot, message_id=interaction.message.id, label="BAN", kind="ban_confirm")
        )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:ban:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "ban_members", action_label="BAN"):
            return
        if interaction.message is None or not await view_state.claim(
            self.bot.db, interaction.message.id, "ban_confirm", status="canceled"
        ):
            await interaction.response.send_message(
                embed=error_embed("この確認は操作済みです", "すでに実行またはキャンセルされています。"), ephemeral=True
            )
            return
        if interaction.message is not None:
            await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=info_embed("キャンセルしました", "BAN は実行していません。"), view=None
        )


class KickConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="キックを実行", style=discord.ButtonStyle.danger, custom_id="admin:kick:execute")
    @_tracks_execution
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "kick_members", action_label="キック"):
            return
        state = await _claim(self.bot, interaction, "kick_confirm")
        if state is None:
            return
        user_id = int(state.payload["user_id"])
        reason = state.payload.get("reason")
        if problem := _hierarchy_problem(interaction, state, target_id=user_id):
            await _fail(
                self.bot,
                interaction,
                "kick_confirm",
                error_embed("キックできませんでした", problem),
                claim_token=state.payload.get("claim_token"),
            )
            return
        member = interaction.guild.get_member(user_id)
        if member is None:
            await _finish(
                self.bot, interaction, error_embed("キックできませんでした", "対象はすでにサーバーにいません。")
            )
            return
        try:
            await member.kick(reason=reason)
        except discord.HTTPException:
            await _fail(
                self.bot,
                interaction,
                "kick_confirm",
                error_embed("キックできませんでした", "Bot の権限不足か、対象のロールが Bot より上位です。"),
                claim_token=state.payload.get("claim_token"),
            )
            return
        await _record_punishment(
            self.bot,
            guild_id=interaction.guild.id,
            user_id=user_id,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_KICK,
            reason=reason,
            message_id=interaction.message.id,
        )
        await _log_punishment(self.bot, interaction.guild, moderation.ACTION_KICK, user_id, interaction.user.id, reason)
        await _finish(self.bot, interaction, success_embed("キックを実行しました", f"対象: <@{user_id}>"))

    @discord.ui.button(label="理由を入力", style=discord.ButtonStyle.secondary, custom_id="admin:kick:reason")
    async def reason(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "kick_members", action_label="キック"):
            return
        await interaction.response.send_modal(
            ReasonModal(self.bot, message_id=interaction.message.id, label="キック", kind="kick_confirm")
        )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:kick:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "kick_members", action_label="キック"):
            return
        if interaction.message is None or not await view_state.claim(
            self.bot.db, interaction.message.id, "kick_confirm", status="canceled"
        ):
            await interaction.response.send_message(
                embed=error_embed("この確認は操作済みです", "すでに実行またはキャンセルされています。"), ephemeral=True
            )
            return
        if interaction.message is not None:
            await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=info_embed("キャンセルしました", "キックは実行していません。"), view=None
        )


class PurgeConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="削除を実行", style=discord.ButtonStyle.danger, custom_id="admin:purge:execute")
    @_tracks_execution
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="一括削除"):
            return
        state = await _claim(self.bot, interaction, "purge_confirm")
        if state is None:
            return
        channel = interaction.guild.get_channel(int(state.payload["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            await _finish(
                self.bot, interaction, error_embed("削除できませんでした", "対象チャンネルが見つかりません。")
            )
            return
        if problem := _purge_channel_problem(channel, interaction.user, interaction.guild.me):
            await _fail(
                self.bot,
                interaction,
                "purge_confirm",
                error_embed("削除できません", problem),
                claim_token=state.payload.get("claim_token"),
            )
            return
        count = int(state.payload["count"])
        already = int(state.payload.get("deleted_count") or 0)
        remaining = max(0, count - already)
        raw_member_id = state.payload.get("member_id")
        if not isinstance(channel, discord.TextChannel):
            await _finish(
                self.bot, interaction, error_embed("削除できませんでした", "対象チャンネルが見つかりません。")
            )
            return

        member_id = int(raw_member_id) if raw_member_id is not None else None

        def check(message: discord.Message) -> bool:
            # member 省略時は全メッセージを通す（None 呼び出しで落とさない）。
            return member_id is None or message.author.id == member_id

        deleted = 0
        scanned = 0
        truncated = False
        if remaining > 0:
            try:
                # 確認メッセージより前の投稿だけを対象にする（確認メッセージは消さない）。
                # 失敗したときに削除済み件数を保存できるよう、1 件ずつ数える。
                async for message in channel.history(limit=None, before=interaction.message.created_at):
                    # 投稿者指定で一致が少ないときに全履歴を読まないよう、検索件数に上限を置く。
                    scanned += 1
                    if scanned > tuning.PURGE_SCAN_LIMIT:
                        truncated = True
                        break
                    if not check(message):
                        continue
                    with contextlib.suppress(discord.NotFound):
                        # 取得後に消えたメッセージは削除済みとして数える。
                        await message.delete()
                    deleted += 1
                    if deleted >= remaining:
                        break
            except discord.HTTPException:
                total = already + deleted
                # 再試行で確認した件数を超えて削除しないよう、削除済み件数を保存する。
                await view_state.update_payload(
                    self.bot.db,
                    interaction.message.id,
                    kind="purge_confirm",
                    fields={"deleted_count": total},
                    require_status=None,
                )
                await _fail(
                    self.bot,
                    interaction,
                    "purge_confirm",
                    error_embed(
                        "一括削除を中断しました",
                        f"{total} / {count} 件を削除しました。残りは「削除を実行」で再試行できます。"
                        "\nBot に「メッセージの管理」権限があるか確認してください。",
                    ),
                    claim_token=state.payload.get("claim_token"),
                )
                return
        total = already + deleted
        await _record_punishment(
            self.bot,
            guild_id=interaction.guild.id,
            user_id=member_id or 0,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_PURGE,
            reason=f"{channel.mention} から {total} 件",
            message_id=interaction.message.id,
        )
        description = f"{total} 件を削除しました。"
        if truncated:
            description += (
                f"\n確認メッセージから遡って {tuning.PURGE_SCAN_LIMIT} 件を検索した範囲には"
                "対象がこれ以上ありませんでした。それより古い投稿はこのコマンドの対象外です。"
            )
        await _finish(self.bot, interaction, success_embed("一括削除しました", description))

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:purge:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_messages", action_label="一括削除"):
            return
        if interaction.message is None or not await view_state.claim(
            self.bot.db, interaction.message.id, "purge_confirm", status="canceled"
        ):
            await interaction.response.send_message(
                embed=error_embed("この確認は操作済みです", "すでに実行またはキャンセルされています。"), ephemeral=True
            )
            return
        if interaction.message is not None:
            await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=info_embed("キャンセルしました", "削除は実行していません。"), view=None
        )


class LockConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="ロックを実行", style=discord.ButtonStyle.danger, custom_id="admin:lock:execute")
    @_tracks_execution
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_channels", action_label="ロック"):
            return
        state = await _claim(self.bot, interaction, "lock_confirm")
        if state is None:
            return
        channel = interaction.guild.get_channel(int(state.payload["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            await _finish(
                self.bot, interaction, error_embed("ロックできませんでした", "対象チャンネルが見つかりません。")
            )
            return
        # 実行する人のチャンネル単位の権限も再確認する（ギルド単位の権限だけでは、
        # 対象チャンネルで権限を剥奪された人がロックできてしまう）。
        if problem := channel_usable_problem(channel, interaction.user, permission="manage_channels"):
            await _finish(self.bot, interaction, error_embed("ロックできませんでした", problem))
            return
        try:
            # @everyone の既存上書きを残し、send_messages だけを変更する。
            overwrite = channel.overwrites_for(interaction.guild.default_role)
            overwrite.send_messages = False
            await channel.set_permissions(
                interaction.guild.default_role, overwrite=overwrite, reason="チャンネルロック"
            )
        except discord.HTTPException:
            await _fail(
                self.bot,
                interaction,
                "lock_confirm",
                error_embed("ロックできませんでした", "Bot に「チャンネルの管理」権限があるか確認してください。"),
                claim_token=state.payload.get("claim_token"),
            )
            return
        await _record_punishment(
            self.bot,
            guild_id=interaction.guild.id,
            user_id=0,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_LOCK,
            reason=channel.mention,
            message_id=interaction.message.id,
        )
        await _finish(self.bot, interaction, success_embed("ロックしました", f"{channel.mention} をロックしました。"))

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="admin:lock:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_channels", action_label="ロック"):
            return
        if interaction.message is None or not await view_state.claim(
            self.bot.db, interaction.message.id, "lock_confirm", status="canceled"
        ):
            await interaction.response.send_message(
                embed=error_embed("この確認は操作済みです", "すでに実行またはキャンセルされています。"), ephemeral=True
            )
            return
        if interaction.message is not None:
            await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=info_embed("キャンセルしました", "ロックは実行していません。"), view=None
        )


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #
class Admin(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_load(self) -> None:
        # 再起動前に実行中のまま残った確認を `interrupted` へ移し、二重処置を防ぐ。
        moved = await view_state.recover_interrupted(self.bot.db)
        if moved:
            logger.info("中断した確認を %s 件復旧しました", moved)
        self._views = [
            BanConfirmView(self.bot),
            KickConfirmView(self.bot),
            PurgeConfirmView(self.bot),
            LockConfirmView(self.bot),
        ]
        for view in self._views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        # アンロード後に既存のボタンから処置が実行されないよう、確認 View を止める。
        for view in self._views:
            view.stop()
        self._views.clear()

    # -- ログ ---------------------------------------------------------------
    async def _log(self, guild: discord.Guild, embed: discord.Embed) -> None:
        settings = await get_settings(self.bot.db, guild.id)
        if settings.log_channel_id is None:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        # 削除・編集されたメッセージの本文などが入る。公開チャンネルへは送らない。
        if problem := private_log_channel_problem(channel, guild, guild.me):
            logger.warning("ログの送信を中止しました guild=%s: %s", guild.id, problem)
            return
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            logger.warning("ログの送信に失敗しました guild=%s", guild.id)

    async def _log_punishment(
        self, guild: discord.Guild, action: str, user_id: int, moderator_id: int, reason: str
    ) -> None:
        await _log_punishment(self.bot, guild, action, user_id, moderator_id, reason)

    # -- AI モデレーション ---------------------------------------------------
    @commands.hybrid_command(
        name="ai",
        description="AI モデレーション（Jev AI）の状態を表示し、ON/OFF を切り替えます。",
    )
    @app_commands.describe(action="操作（変更は管理者のみ）: status / on / off / dryrun_on / dryrun_off")
    @commands.guild_only()
    async def ai_status(self, ctx: commands.Context, action: str | None = None) -> None:
        """AI 監視の状態と当サイクルの使用額を表示する（切り替えは管理者だけ）。"""
        await ctx.defer()
        settings = await get_settings(self.bot.db, ctx.guild.id)
        mode = (action or "status").strip().lower()
        changes = {
            "on": {"ai_moderation_enabled": True},
            "off": {"ai_moderation_enabled": False},
            "dryrun_on": {"ai_dry_run": True},
            "dryrun_off": {"ai_dry_run": False},
        }
        if mode != "status" and mode not in changes:
            await ctx.send(
                embed=error_embed("使い方", "`/ai status` / `/ai on` / `/ai off` / `/ai dryrun_on` / `/ai dryrun_off`")
            )
            return
        if mode != "status":
            if not member_has_permission(ctx.author, "administrator"):
                await ctx.send(
                    embed=error_embed(
                        "権限がありません", "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。"
                    )
                )
                return
            settings = await update_settings(self.bot.db, ctx.guild.id, **changes[mode])
        moderator = ai_moderation.AiModerator(self.bot.db)
        usage = await moderator.usage()
        configured = moderator.enabled
        embed = info_embed("🤖 AI モデレーション（Jev AI）", "ローカル判定の補助として文章の悪質度を判定します。")
        field(embed, "API キー", "設定済み" if configured else "未設定（AI 判定は動きません）", inline=True)
        field(embed, "このサーバー", "ON" if settings.ai_moderation_enabled else "OFF（既定）", inline=True)
        field(
            embed,
            "AI ドライラン",
            "ON（判定ログのみ）" if settings.ai_dry_run else "OFF（アウト帯で削除＋処置）",
            inline=True,
        )
        field(
            embed,
            "しきい値",
            f"グレー {settings.ai_gray_threshold} / アウト {settings.ai_out_threshold}",
            inline=True,
        )
        field(embed, "アウト時の処置", settings.ai_out_action, inline=True)
        field(
            embed,
            "当サイクルの使用額",
            f"{ai_moderation.format_usd(usage.estimated_usd)} / {ai_moderation.format_usd(usage.budget_usd)}"
            + ("（上限到達のため停止中）" if usage.stopped else ""),
            inline=False,
        )
        field(
            embed,
            "サイクル",
            ai_moderation.cycle_label(usage.cycle_key, reset_day=moderator.config.cycle_reset_day),
            inline=False,
        )
        field(
            embed,
            "外部送信",
            "ON のとき、対象メッセージ 1 件の本文だけを TypeSafe / Jev AI へ送ります"
            "（ユーザー ID・名前・サーバー名は送らず、メンション・URL・メール・電話番号を伏せます）。",
            inline=False,
        )
        await ctx.send(embed=embed)

    # -- モデレーション -----------------------------------------------------
    @commands.hybrid_command(name="warn", description="メンバーに警告を記録し、本人へ通知します。")
    @app_commands.describe(member="対象メンバー", reason="警告の理由")
    @commands.guild_only()
    @moderator_only()
    async def warn(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        await ctx.defer()
        # 警告は履歴に残り、AntiRaid の BAN 前提（enforced_actions）の材料にもなる。
        # 自分より上位の管理者・オーナー・自分自身に記録できないよう、他の処置と同じ階層を要求する。
        me = ctx.guild.me
        if me is not None and member.top_role >= me.top_role:
            await ctx.send(embed=error_embed("警告できません", "対象のロールが Bot 以上に高いため記録できません。"))
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.send(embed=error_embed("警告できません", problem))
            return
        reason_text = store_reason(reason)
        saved = await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=member.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_WARN,
            reason=reason_text,
        )
        if not saved:
            # 警告は履歴の記録自体が主処理。保存できていないのに通知・成功表示はしない。
            await ctx.send(
                embed=error_embed(
                    "警告を記録できませんでした", "履歴の保存に失敗しました。時間をおいて、もう一度実行してください。"
                )
            )
            return
        notified = True
        try:
            await member.send(
                embed=warning_embed(
                    "警告を受けました",
                    f"サーバー: {ctx.guild.name}\n理由: {display_reason(reason_text)}",
                )
            )
        except discord.HTTPException:
            notified = False
        await ctx.send(
            embed=warning_embed(
                "警告を記録しました",
                f"対象: {member.mention}\n理由: {display_reason(reason_text)}\n"
                f"本人への DM: {'送信済み' if notified else '送信できませんでした'}",
            )
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_WARN, member.id, ctx.author.id, reason_text)

    @commands.hybrid_command(name="timeout", description="メンバーにタイムアウト（ミュート）を付与します。")
    @app_commands.describe(member="対象メンバー", minutes="タイムアウトの長さ（分）", reason="理由")
    @commands.guild_only()
    @moderator_only()
    @commands.bot_has_guild_permissions(moderate_members=True)
    async def timeout(
        self,
        ctx: commands.Context,
        member: discord.Member,
        minutes: int,
        reason: str | None = None,
    ) -> None:
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("処置できません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.reply(embed=error_embed("処置できません", problem), mention_author=False)
            return
        if not member_has_permission(ctx.author, "moderate_members"):
            # Mod ロールだけ（manage_guild のみ）の人が、権限のないタイムアウトを実行できないようにする。
            await ctx.reply(
                embed=error_embed(
                    "タイムアウトできません",
                    "この操作には「メンバーをタイムアウト」権限が必要です。",
                ),
                mention_author=False,
            )
            return
        minutes = moderation.clamp_timeout_minutes(minutes)
        if minutes <= 0:
            await ctx.reply(embed=error_embed("期間が不正です", "1 分以上を指定してください。"), mention_author=False)
            return
        await ctx.defer()
        reason_text = store_reason(reason)
        try:
            await member.timeout(timedelta(minutes=minutes), reason=reason_text)
        except discord.HTTPException:
            await ctx.send(embed=error_embed("タイムアウトできませんでした", "Bot の権限を確認してください。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=member.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_TIMEOUT,
            reason=reason_text,
            expires_at=moderation.expiry_after(minutes * 60),
        )
        await ctx.send(
            embed=success_embed(
                "タイムアウトしました",
                f"対象: {member.mention}\n期間: {minutes} 分\n理由: {display_reason(reason_text)}",
            )
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_TIMEOUT, member.id, ctx.author.id, reason_text)

    @commands.hybrid_command(name="kick", description="メンバーをキックします（確認 Button 付き）。")
    @app_commands.describe(member="対象メンバー", reason="理由（あとから Modal でも入力できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(kick_members=True)
    @commands.bot_has_guild_permissions(kick_members=True)
    async def kick(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("キックできません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.reply(embed=error_embed("キックできません", problem), mention_author=False)
            return
        await ctx.defer()
        reason_text = store_reason(reason)
        payload = {"user_id": member.id, "reason": reason_text, "actor_id": ctx.author.id}
        message = await ctx.send(embed=confirm_embed("kick_confirm", payload), view=KickConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="kick_confirm",
            payload=payload,
        )

    @commands.hybrid_command(name="ban", description="メンバーを BAN します（確認 Button 付き）。")
    @app_commands.describe(member="対象メンバー", reason="理由（あとから Modal でも入力できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(ban_members=True)
    @commands.bot_has_guild_permissions(ban_members=True)
    async def ban(
        self,
        ctx: commands.Context,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        if member.top_role >= ctx.guild.me.top_role:
            await ctx.reply(
                embed=error_embed("BAN できません", "対象のロールが Bot 以上に高いため操作できません。"),
                mention_author=False,
            )
            return
        if problem := member_outranks(ctx.author, member):
            await ctx.reply(embed=error_embed("BAN できません", problem), mention_author=False)
            return
        await ctx.defer()
        reason_text = store_reason(reason)
        payload = {"user_id": member.id, "reason": reason_text, "actor_id": ctx.author.id}
        message = await ctx.send(embed=confirm_embed("ban_confirm", payload), view=BanConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="ban_confirm",
            payload=payload,
        )

    @commands.hybrid_command(name="unban", description="BAN を解除します。")
    @app_commands.describe(user="BAN 解除するユーザー", reason="理由")
    @commands.guild_only()
    @commands.has_guild_permissions(ban_members=True)
    @commands.bot_has_guild_permissions(ban_members=True)
    async def unban(
        self,
        ctx: commands.Context,
        user: discord.User,
        reason: str | None = None,
    ) -> None:
        await ctx.defer()
        reason_text = store_reason(reason)
        try:
            await ctx.guild.unban(user, reason=reason_text)
        except discord.NotFound:
            await ctx.send(embed=error_embed("BAN されていません", "このユーザーは BAN されていない可能性があります。"))
            return
        except discord.HTTPException:
            await ctx.send(embed=error_embed("解除できませんでした", "Bot の権限を確認してください。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=user.id,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_UNBAN,
            reason=reason_text,
        )
        await ctx.send(
            embed=success_embed("BAN を解除しました", f"対象: {user.mention}\n理由: {display_reason(reason_text)}")
        )
        await self._log_punishment(ctx.guild, moderation.ACTION_UNBAN, user.id, ctx.author.id, reason_text)

    @commands.hybrid_command(name="purge", description="メッセージを一括削除します（確認 Button 付き）。")
    @app_commands.describe(count="削除する件数（最大 100）", member="このユーザーの発言だけを削除")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @commands.bot_has_guild_permissions(manage_messages=True)
    async def purge(
        self,
        ctx: commands.Context,
        count: int,
        member: discord.Member | None = None,
    ) -> None:
        count = max(1, min(count, tuning.PURGE_MAX))
        await ctx.defer()
        payload = {
            "channel_id": ctx.channel.id,
            "count": count,
            "member_id": member.id if member else None,
        }
        message = await ctx.send(embed=confirm_embed("purge_confirm", payload), view=PurgeConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="purge_confirm",
            payload=payload,
        )

    @commands.hybrid_command(name="slowmode", description="チャンネルの低速モードを設定します。")
    @app_commands.describe(seconds="秒数（0 で解除、最大 21600）", channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def slowmode(
        self,
        ctx: commands.Context,
        seconds: int,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("設定できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author, permission="manage_channels"):
            await ctx.reply(embed=error_embed("設定できません", problem), mention_author=False)
            return
        if problem := channel_usable_problem(target, ctx.guild.me, permission="manage_channels"):
            await ctx.reply(
                embed=error_embed("設定できません", f"Bot がこのチャンネルを操作できません。\n{problem}"),
                mention_author=False,
            )
            return
        seconds = max(0, min(seconds, 21600))
        await ctx.defer()
        try:
            await target.edit(slowmode_delay=seconds, reason=f"低速モード設定（{ctx.author.id}）")
        except discord.HTTPException:
            await ctx.send(embed=error_embed("設定できませんでした", "Bot に「チャンネルの管理」権限がありません。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=0,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_SLOWMODE,
            reason=f"{target.mention}: {seconds} 秒",
        )
        await ctx.send(embed=success_embed("低速モードを設定しました", f"{target.mention}: {seconds} 秒"))

    @commands.hybrid_command(name="lock", description="チャンネルをロックします（確認 Button 付き）。")
    @app_commands.describe(channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def lock(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("ロックできません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author, permission="manage_channels"):
            await ctx.reply(embed=error_embed("ロックできません", problem), mention_author=False)
            return
        await ctx.defer()
        payload = {"channel_id": target.id, "actor_id": ctx.author.id}
        message = await ctx.send(embed=confirm_embed("lock_confirm", payload), view=LockConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="lock_confirm",
            payload=payload,
        )

    @commands.hybrid_command(name="unlock", description="チャンネルのロックを解除します。")
    @app_commands.describe(channel="対象チャンネル（省略時は現在のチャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_channels=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def unlock(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("解除できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author, permission="manage_channels"):
            await ctx.reply(embed=error_embed("解除できません", problem), mention_author=False)
            return
        await ctx.defer()
        try:
            # 既存の上書きを残し、send_messages だけを未設定に戻す。
            overwrite = target.overwrites_for(ctx.guild.default_role)
            overwrite.send_messages = None
            await target.set_permissions(ctx.guild.default_role, overwrite=overwrite, reason="チャンネルロック解除")
        except discord.HTTPException:
            await ctx.send(embed=error_embed("解除できませんでした", "Bot に「チャンネルの管理」権限がありません。"))
            return
        await _record_punishment(
            self.bot,
            guild_id=ctx.guild.id,
            user_id=0,
            moderator_id=ctx.author.id,
            action=moderation.ACTION_UNLOCK,
            reason=target.mention,
        )
        await ctx.send(embed=success_embed("ロックを解除しました", target.mention))

    @commands.hybrid_command(name="history", description="メンバーの警告・処罰履歴を表示します。")
    @app_commands.describe(member="履歴を表示するメンバー")
    @commands.guild_only()
    @moderator_only()
    async def history(self, ctx: commands.Context, member: discord.Member) -> None:
        records = await moderation.history_for_user(self.bot.db, ctx.guild.id, member.id, limit=10)
        if not records:
            await ctx.reply(
                embed=info_embed("履歴なし", f"{member.mention} の履歴はありません。"), mention_author=False
            )
            return
        lines = [
            f"• {discord.utils.format_dt(datetime.fromisoformat(record.created_at), 'f')} "
            f"{moderation.ACTION_LABELS.get(record.action, record.action)} — {display_reason(record.reason)}"
            for record in records
        ]
        embed = info_embed("処罰履歴", f"対象: {member.mention}\n\n" + "\n".join(lines))
        await ctx.reply(embed=embed, mention_author=False)

    # -- 監査ログ -----------------------------------------------------------
    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        embed = discord.Embed(
            title="メッセージ削除",
            description=f"チャンネル: {message.channel.mention}\n投稿者: {message.author.mention}",
            color=COLOR_DELETE,
        )
        if message.content:
            field(embed, "内容", message.content[:1000], inline=False)
        await self._log(message.guild, embed)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        embed = info_embed(
            "メッセージ編集",
            f"チャンネル: {after.channel.mention}\n投稿者: {after.author.mention}\n[メッセージへ飛ぶ]({after.jump_url})",
        )
        field(embed, "変更前", before.content[:1000] or "（なし）", inline=False)
        field(embed, "変更後", after.content[:1000] or "（なし）", inline=False)
        await self._log(after.guild, embed)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        created = discord.utils.format_dt(member.created_at, "f")
        embed = success_embed(
            "メンバー参加", f"{member.mention}（{member}）が参加しました。\nアカウント作成: {created}"
        )
        await self._log(member.guild, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        embed = warning_embed("メンバー退出", f"{member.mention}（{member}）が退出しました。")
        await self._log(member.guild, embed)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, info_embed("チャンネル作成", f"{channel.mention}（{channel.name}）"))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, warning_embed("チャンネル削除", f"`{channel.name}`"))

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        await self._log(role.guild, info_embed("ロール作成", f"{role.mention}（{role.name}）"))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self._log(role.guild, warning_embed("ロール削除", f"`{role.name}`"))

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel) -> None:
        changes: list[str] = []
        for attribute, label in (
            ("name", "名前"),
            ("topic", "トピック"),
            ("category_id", "カテゴリ"),
            ("position", "位置"),
            ("slowmode_delay", "低速モード"),
            ("nsfw", "NSFW"),
        ):
            old, new = getattr(before, attribute, None), getattr(after, attribute, None)
            if old != new:
                changes.append(f"{label}: {old} → {new}")
        if not changes:
            return
        embed = info_embed("チャンネル変更", f"{after.mention}\n" + "\n".join(changes))
        await self._log(after.guild, embed)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        changes: list[str] = []
        for attribute, label in (
            ("name", "名前"),
            ("color", "色"),
            ("hoist", "ホイスト"),
            ("mentionable", "メンション可"),
        ):
            old, new = getattr(before, attribute, None), getattr(after, attribute, None)
            if old != new:
                changes.append(f"{label}: {old} → {new}")
        added = [name for name, value in after.permissions if value and not getattr(before.permissions, name, False)]
        removed = [name for name, value in before.permissions if value and not getattr(after.permissions, name, False)]
        if added:
            changes.append("追加された権限: " + ", ".join(f"`{name}`" for name in added))
        if removed:
            changes.append("剥奪された権限: " + ", ".join(f"`{name}`" for name in removed))
        if not changes:
            return
        embed = info_embed("ロール変更", f"{after.mention}（{after.name}）\n" + "\n".join(changes))
        await self._log(after.guild, embed)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Admin(bot))
