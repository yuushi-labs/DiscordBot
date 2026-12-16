"""管理: モデレーション・履歴・監査ログ。"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypeVar

import aiohttp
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
    personal_reply,
    private_log_channel_problem,
    store_reason,
    success_embed,
    warning_embed,
)
from services import ai_moderation, guild_settings, moderation, tuning, view_state, warn_escalation
from services import logging as audit_service
from services.guild_settings import get_settings, update_settings
from services.view_state import ViewState

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# 終了処理で、処置後の必須の記録（発動の確定・処罰ログ）の完了を待つ上限（秒）。
FINALIZE_DRAIN_TIMEOUT = 5.0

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


async def _complete_mandatory(task: asyncio.Task[_T]) -> _T:
    """必須の記録のタスクを、中断されても**完了させてから**キャンセルを伝える。

    処置をしたあとの必須の記録（発動 `applied` の確定・処罰ログ）は、`await` の途中で
    `asyncio.CancelledError` が届いても失ってはいけない。`asyncio.shield()` だけだと、
    呼び出し元の `await` はその場で `CancelledError` になり、内側のタスクは走り続けるものの
    呼び出し側は完了を知らない（補完処理で同じタスクを待ち直す必要がある）。ここでは内側の
    タスクが終わるのを待ってから `CancelledError` を伝えるので、呼び出し側は「必須の記録が
    済んだか」を気にせず補完処理を書ける（済んでいれば `finish()` は `claimed` の行を
    更新しないので二重にもならない）。

    キャンセルが**繰り返し**届いても、内側のタスクが終わるまでは待機を続ける（2 回目以降で
    待機を打ち切ると、内側が未完了のまま呼び出し元だけが終わってしまう）。内側のタスク
    そのものがキャンセルされたら（送信の途中で打ち切られた等）、完了としては扱わずに待機を
    終える。内側がキャンセル以外の例外で終わっていた場合は、握りつぶさずログに残す。
    """
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                # 内側のタスクそのものが中断された。これ以上待っても完了しない。
                if not task.cancelled() and task.exception() is not None:
                    logger.error("必須の記録の処理が例外で終わりました", exc_info=task.exception())
                raise
            # 内側はまだ走っている。キャンセルを記録して、完了するまで待機を続ける。
            cancelled = True
            continue
        if cancelled:
            # 必須の記録は済んだ。中断はここで伝える（呼び出し側は同じタスクの完了を待てばよい）。
            raise asyncio.CancelledError
        return result


async def _settle_quietly(awaitable: Awaitable[object], *, action: str) -> None:
    """中断の最中に行う補完処理を実行する（キャンセルは飲み込み、ほかの例外はログに残す）。

    補完処理は「応答を返さない経路」で走るので、ここでの失敗は応答で伝えられない。それでも
    握りつぶさずログに残す（`KeyboardInterrupt` / `SystemExit` は飲み込まない: 補完のために
    プロセスの停止要求を妨げない）。中断中の `asyncio.CancelledError` は呼び出し側が伝える。
    """
    with contextlib.suppress(asyncio.CancelledError):
        try:
            await awaitable
        except Exception:
            logger.exception("%sに失敗しました", action)


# 警告の累積オート処置（`/warnrule`）で使う、処置ごとの Bot 権限。
ESCALATION_PERMISSIONS: dict[str, tuple[str, str]] = {
    action: (permission, warn_escalation.ACTION_PERMISSION_LABELS[action])
    for action, permission in warn_escalation.ACTION_PERMISSIONS.items()
}


def escalation_target_problem(
    guild: discord.Guild,
    member: discord.Member,
    settings: guild_settings.GuildSettings,
) -> str | None:
    """自動処置をしてはいけない相手か（できれば理由を返す。fail-closed）。

    サーバー所有者・Bot 自身・Bot アカウント・Bot 以上/同位のロール・
    管理者/Mod ロール・除外ロール・管理者権限を持つ人は対象にしない。
    判断に迷う場合（Bot のメンバー情報が無い等）も処置しない。
    """
    me = guild.me
    if member.id == guild.owner_id:
        return "サーバー所有者は自動処置の対象外です。"
    if me is None:
        return "Bot のメンバー情報を取得できないため、自動処置を行いません。"
    if member.id == me.id:
        return "Bot 自身は自動処置の対象外です。"
    if member.bot:
        return "Bot アカウントは自動処置の対象外です。"
    if member.top_role >= me.top_role:
        return "対象のロールが Bot 以上に高いため、自動処置を行いません。"
    if member.guild_permissions.administrator:
        return "管理者権限を持つメンバーは自動処置の対象外です。"
    if member.guild_permissions.manage_guild:
        return "「サーバー管理」権限を持つメンバーは自動処置の対象外です。"
    role_ids = {role.id for role in member.roles}
    if role_ids & settings.admin_role_set:
        return "管理者/Mod ロールを持つメンバーは自動処置の対象外です。"
    if role_ids & settings.exempt_role_set:
        return "除外ロールを持つメンバーは自動処置の対象外です。"
    return None


def warn_rule_permission_problem(member: discord.abc.User | discord.Member, action: str) -> str | None:
    """ルールの変更に、その処置と同じ Discord 権限を求める（できなければ理由）。

    自動処置は Bot の権限で動くため、その処置を自分では実行できない人（例: `BAN` の
    権限が無いのに「サーバー管理」だけを持つ人）が BAN のルールを作れてしまうと、
    権限の範囲を超えた処置を Bot に指示できてしまう。
    """
    permission, label = ESCALATION_PERMISSIONS.get(action, ("", "この処置"))
    if not permission or member_has_permission(member, permission):
        return None
    return f"「{label}」の権限がないため、この処置のルールは変更できません（自動処置は Bot の権限で実行されます）。"


def escalation_bot_permission_problem(guild: discord.Guild, action: str) -> str | None:
    """Bot にその処置を行う権限があるか（できれば理由を返す）。"""
    permission, label = ESCALATION_PERMISSIONS.get(action, ("", "この処置"))
    me = guild.me
    if me is None:
        return "Bot のメンバー情報を取得できないため、自動処置を行いません。"
    if not permission or not getattr(me.guild_permissions, permission, False):
        return f"Bot に「{label}」の権限がないため、自動処置を行いません。"
    return None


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
        # 処置後の必須の記録（発動の確定 → 処罰ログ）を書いているタスク。終了処理で
        # 完了を待つために保持する（`/restart` などでプロセスが終わると、`asyncio.run()` が
        # 残りのタスクをキャンセルし、送信中の処罰ログが欠けるため）。
        self._finalize_tasks: set[asyncio.Task[str]] = set()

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
        # 処罰ログ（と発動の確定）を書いている最中なら、DB が閉じる前に片付ける。待ち続けると
        # 終了が遅れるので上限を設け、超えたら記録を諦めたことをログに残す（`applied` は
        # 確定済みなので、次の警告で再処置・再送はしない）。
        pending = {task for task in self._finalize_tasks if not task.done()}
        if pending:
            _done, still_pending = await asyncio.wait(pending, timeout=FINALIZE_DRAIN_TIMEOUT)
            if still_pending:
                logger.warning(
                    "処罰ログの送信を待てませんでした（未完了 %s 件）。サーバーを確認してください。",
                    len(still_pending),
                )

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

    # -- 警告の累積オート処置 -------------------------------------------
    async def _apply_warn_escalation(self, guild: discord.Guild, member: discord.Member) -> str | None:
        """警告の記録後に累積ルールを **1 つだけ** 発動する。

        警告の記録そのものは壊さない（確認・処置のどこで失敗しても `None` を返し、
        警告は残る）。戻り値は応答 Embed に添える 1 行。
        """
        try:
            settings = await get_settings(self.bot.db, guild.id)
            escalation = await warn_escalation.plan(self.bot.db, guild.id, member.id)
        except Exception:
            logger.exception("警告の累積ルールを確認できませんでした guild=%s", guild.id)
            return "自動処置のルールを確認できませんでした（警告は記録済みです。時間をおいて、もう一度お試しください）"
        if escalation is None:
            return None
        rule = escalation.rule
        if settings.dry_run:
            # 予行演習: 本物の処置はせず、発動の権利も確保しない（ドライランを外したあとの
            # 次の警告で発動させる）。予定は応答と監査ログに残す。
            await self._audit_escalation(
                guild.id,
                member,
                escalation=escalation,
                status="dry_run",
                reason="ギルドがドライラン中のため、実際の処置は行いません。",
            )
            return f"ドライラン中のため自動処置は行いません（予定: {rule.label}）"
        # ルールを選んでから処置するまでの間に、ルールの OFF・変更・削除やドライランの
        # 有効化が入り得る。確保（`claim()`）はルールを読み直して一致するときだけ通り、
        # 処置の直前にもドライランと対象の状態を読み直す（古い判定で処置しない）。
        try:
            firing_id = await warn_escalation.claim(
                self.bot.db, escalation, user_id=member.id, expected_revision=rule.revision
            )
        except Exception:
            logger.exception("警告の自動処置を確保できませんでした guild=%s user=%s", guild.id, member.id)
            return "自動処置を開始できませんでした（警告は記録済みです。時間をおいて、もう一度お試しください）"
        if firing_id is None:
            # 同じ段階はすでに発動済み・やり直しの上限・ルールが変わった（同時の警告で
            # 先に確保された場合も含む）。
            return None
        # ここから先は確保済み。結果を必ず `finish()` で残す（例外・キャンセルでも
        # `claimed` のまま放置しない）。ドライランへの切替・ルールの OFF/変更だけで中止した
        # ときは Discord に何も要求していないので、`abandon()` で確保を取り消す（発動の記録も
        # 試行枠も残さず、次の警告でやり直せる）。
        status = warn_escalation.STATUS_FAILED
        reason_text = ""
        finished = False
        # Discord の処置 API を呼んだか。呼んだあとの応答喪失・例外・キャンセルは、処置が
        # 実際に適用されたか分からないので `failed`（自動再試行）ではなく `uncertain` にする。
        action_started = False
        # 処置後の必須の記録（発動 `applied` の確定 → 処罰ログ）のタスク。キャンセルされた
        # ときはこのタスクの完了を待つ（未完了分をここで確実に済ませる）。
        finalize: asyncio.Task[str] | None = None
        try:
            # 確保の直後にもう一度読む（確保の前にドライランが有効化された場合に備える）。
            settings = await get_settings(self.bot.db, guild.id)
            reason_text = rule.reason or f"警告の累積（{escalation.warn_count} 回）"
            if settings.dry_run:
                # 選んだあとにドライランへ切り替わった。処置はせず、確保を取り消しておく
                # （次の警告でやり直せる）。
                finished = True
                kept = await self._abandon_escalation(
                    guild,
                    member,
                    escalation,
                    firing_id,
                    status="dry_run",
                    reason="確認中にドライランへ切り替わったため、処置を行いませんでした。",
                )
                note = "" if kept else "（発動の記録を取り消せませんでした）"
                return f"ドライランに切り替わったため、自動処置を見送りました（予定: {rule.label}）{note}"
            # 対象を最新の状態で取り直し、設定・ルール・保護も確かめる（警告の確認から処置までの
            # 間にロールが付いた・設定が変わった場合に、古い判定で処置しない）。
            line, target = await self._checked_escalation_target(guild, member, escalation, firing_id, rule)
            if line is not None:
                finished = True
                return line
            # キック・BAN はサーバーから外れると DM を送れなくなるため、処置の**前**に知らせる。
            # タイムアウトは（すでに長いタイムアウト中なら処置しないので）成功したあとに知らせる。
            pre_notice = rule.action in (moderation.ACTION_KICK, moderation.ACTION_BAN)
            # 予告 DM は best-effort。送れなくても処置は続け、送れなかったことを応答に添える。
            notice_note = ""
            if pre_notice:
                if not await self._notify_escalation_target(
                    guild, target, rule=rule, escalation=escalation, reason_text=reason_text, upcoming=True
                ):
                    notice_note = "（本人への予告 DM を送れませんでした）"
                # 予告 DM を待つ間に、ドライラン・ルール・対象の保護（除外ロール等）が変わり得る。
                # 処置 API の直前にもう一度、最新の状態で確かめ直す。
                line, target = await self._checked_escalation_target(guild, member, escalation, firing_id, rule)
                if line is not None:
                    finished = True
                    return line + notice_note
            action_started = True
            action_status, failure = await self._run_escalation_action(
                guild, target, rule=rule, reason_text=reason_text
            )
            if action_status is not None:
                status = action_status
                finished = True
                saved = await self._finish_escalation(
                    guild,
                    member,
                    escalation,
                    firing_id,
                    status=status,
                    reason=failure,
                    reason_text=reason_text,
                )
                note = "" if saved else "（発動の記録を保存できませんでした）"
                if status == warn_escalation.STATUS_UNCERTAIN:
                    # 処置に使った理由（ルールの理由、空ならフォールバック）も応答に出す
                    # （発動記録・監査ログ・ログチャンネルの Embed と同じ理由で照合できるように）。
                    return (
                        f"自動処置の結果が不明です: {failure}"
                        f"（予定: {rule.label}。理由: {reason_text}。"
                        f"Discord で実際に行われたか確認してください）{note}{notice_note}"
                    )
                if status == warn_escalation.STATUS_SKIPPED:
                    return f"自動処置は見送りました: {failure}（予定: {rule.label}）{note}{notice_note}"
                return f"自動処置に失敗しました: {failure}（予定: {rule.label}）{note}{notice_note}"
            status = warn_escalation.STATUS_APPLIED
            # 処置を履歴に残す（`/history`・BAN の前提確認にも使う）。実行者はいない（自動）。
            # 履歴の記録に失敗しても処置は取り消せないので、記録できなかったことを応答に残す。
            recorded = await _record_punishment(
                self.bot,
                guild_id=guild.id,
                user_id=target.id,
                moderator_id=None,
                action=rule.action,
                reason=reason_text,
                expires_at=moderation.expiry_after(rule.duration_seconds)
                if rule.action == moderation.ACTION_TIMEOUT
                else None,
            )
            note = "" if recorded else "（処置の履歴に記録できませんでした）"
            # 発動の結果（`applied`）の確定と必須の処罰ログは、1 つのタスクで**確定 → 処罰ログ**
            # の順に 1 回だけ行う（`_finalize_applied()`）。この 2 つは「処置をした」ことの必須の
            # 記録なので、`finished` は両方が済んでから立てる。`await` の途中でキャンセルされても
            # `_complete_mandatory()` が処理を最後まで走らせてから中断を伝えるので、確定だけ済んで
            # `claimed` のまま残る・`applied` なのに処罰ログが欠ける、のどちらも起きない
            # （二重の確定は `finish()` が `claimed` の行だけを更新することで、二重のログは
            # この処理を 1 回しか呼ばないことで防ぐ）。詳細監査ログは任意の後続処理としてあとに回す。
            finalize = asyncio.create_task(
                self._finalize_applied(
                    guild,
                    escalation,
                    firing_id,
                    target_id=target.id,
                    action=rule.action,
                    moderator_id=guild.me.id if guild.me else 0,
                    reason=reason_text + ("（履歴の記録に失敗）" if not recorded else ""),
                    reason_text=reason_text,
                )
            )
            # 終了処理で完了を待てるよう保持する（終わったら外す）。
            self._finalize_tasks.add(finalize)
            finalize.add_done_callback(self._finalize_tasks.discard)
            note += await _complete_mandatory(finalize)
            # ここまでで発動 `applied` と処罰ログは残り終えている。以後のキャンセル（詳細監査ログ・
            # 処置後 DM）は必須の記録を巻き込まない。
            finished = True
            # 詳細監査ログ（と結果不明の通知。`applied` なので通知は出ない）は、必須の処罰ログの
            # あとに回す（ここでのキャンセルは処罰ログを巻き込まない）。
            await self._announce_escalation(
                guild,
                member,
                escalation=escalation,
                status=status,
                reason=reason_text + ("（履歴の記録に失敗）" if not recorded else ""),
                reason_text=reason_text,
            )
            if not pre_notice:
                # タイムアウトは処置できたあとに本人へ知らせる（より長いタイムアウト中で処置を
                # しなかったときに、予告だけが本人に残らないように）。処置と記録と処罰ログが
                # 済んでから送るので、DM の失敗・キャンセルで記録が消えない。
                if not await self._notify_escalation_target(
                    guild, target, rule=rule, escalation=escalation, reason_text=reason_text
                ):
                    note += "（本人への DM を送れませんでした）"
            else:
                note += notice_note
            return f"自動処置を実行しました: 警告 {escalation.warn_count} 回 → {rule.action_text}{note}"
        except asyncio.CancelledError:
            # 処置の途中で中断された（タスクのキャンセル・シャットダウン）。Discord に処置が
            # 届いている可能性があるなら「結果不明」として残し、次の警告で二重に処置しない。
            # 処置を呼ぶ前に止まったなら飛んでいないので「失敗」（やり直し対象）にする。
            if not finished:
                finished = True
                if finalize is not None:
                    # 必須の記録（確定・処罰ログ）の処理中だった。そのタスクの完了を待つ
                    # （`_complete_mandatory()` が中断を後回しにしているので二重には走らず、
                    # キャンセルが繰り返し届いても内側が終わるまで待機を続ける）。
                    with contextlib.suppress(asyncio.CancelledError):
                        await _complete_mandatory(finalize)
                else:
                    await _settle_quietly(
                        self._finish_escalation(
                            guild,
                            member,
                            escalation,
                            firing_id,
                            status=warn_escalation.STATUS_UNCERTAIN
                            if action_started
                            else warn_escalation.STATUS_FAILED,
                            reason="処置の実行中に処理が中断されました（結果不明）。Discord で確認してください。"
                            if action_started
                            else "処置を行う前に処理が中断されました。",
                            reason_text=reason_text,
                        ),
                        action="発動の記録の補完",
                    )
            raise
        except Exception:
            logger.exception("警告の自動処置の途中で失敗しました guild=%s user=%s", guild.id, member.id)
            note = ""
            if not finished:
                finished = True
                saved = await self._finish_escalation(
                    guild,
                    member,
                    escalation,
                    firing_id,
                    status=warn_escalation.STATUS_UNCERTAIN if action_started else warn_escalation.STATUS_FAILED,
                    reason="処置の実行中にエラーが発生しました（結果不明）。Discord で確認してください。"
                    if action_started
                    else "処置を行う前にエラーが発生しました（処置は行っていません）。",
                    reason_text=reason_text,
                )
                note = "" if saved else "（発動の記録を保存できませんでした）"
            # 結果が不明なとき（処置 API を呼んだあと）は、処置に使った理由も応答に添える。
            reason_note = f"理由: {reason_text}。" if action_started and reason_text else ""
            return (
                f"自動処置の実行中にエラーが発生しました（{reason_note}結果は `/history` で確認してください）。{note}"
            )
        finally:
            if not finished:
                # 想定外の経路（キャンセル等）でも `claimed` を残さない。
                finished = True
                await _settle_quietly(
                    self._finish_escalation(
                        guild,
                        member,
                        escalation,
                        firing_id,
                        status=warn_escalation.STATUS_UNCERTAIN if action_started else warn_escalation.STATUS_FAILED,
                        reason=reason_text
                        if not action_started
                        else "結果不明（処理が中断されました）。Discord で確認してください。",
                        reason_text=reason_text,
                    ),
                    action="発動の記録の補完",
                )

    async def _finalize_applied(
        self,
        guild: discord.Guild,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        target_id: int,
        action: str,
        moderator_id: int,
        reason: str,
        reason_text: str = "",
    ) -> str:
        """処置をしたあとの必須の記録（発動 `applied` の確定 → 処罰ログ）を 1 回だけ済ませる。

        戻り値は応答に添える一言（保存できなかったときだけ中身が入る）。
        呼び出し側はこのメソッドをタスクに載せ、`_complete_mandatory()` でキャンセルから守る
        （外部からのキャンセルでは途中で止まらない）。確定は `finish()` が `claimed` の行だけを
        更新するので何度呼ばれても二重にならず、処罰ログはこの処理を 1 回しか呼ばないことで
        二重送信を防ぐ（キャンセル時の補完でもここを呼び直さない）。
        """
        saved = await self._commit_escalation(
            escalation,
            firing_id,
            status=warn_escalation.STATUS_APPLIED,
            reason=reason,
            reason_text=reason_text,
        )
        # 処罰ログは「処置をした」ことの必須の記録。任意の後続処理（詳細監査ログ・処置後 DM）
        # より**先**に、確定の直後に残す。
        await self._log_punishment(
            guild,
            action,
            target_id,
            moderator_id,
            f"警告の累積による自動処置: {reason_text}",
        )
        return "" if saved else "（発動の記録も保存できませんでした）"

    async def _commit_escalation(
        self,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> bool:
        """確保した発動の結果**だけ**を確定する（何度呼ばれても `claimed` の行だけが変わる）。

        `reason_text` は処置に使った理由（ルールの理由、空ならフォールバック）。
        発動記録・詳細監査ログ・ログチャンネルの Embed で同じ理由を出すために渡す。
        戻り値は結果を保存できたか（保存に失敗しても呼び出し側は続ける）。

        状態の確定（`applied` を二重に数えない・やり直さない）は処置の記録の要なので、
        監査ログや通知のような任意の後続処理（`_announce_escalation()`）とは分けて、
        キャンセルされ得る `await` を挟まずに先へ済ませられるようにする。
        """
        try:
            # 結果不明は、処置に使った理由と「何が分からないか」を両方残す（照合できるように）。
            record_reason = (
                f"{reason_text} / {reason}" if status == warn_escalation.STATUS_UNCERTAIN and reason_text else reason
            )
            return await warn_escalation.finish(
                self.bot.db, firing_id, status=status, reason=record_reason, rule_id=escalation.rule.id
            )
        except Exception:
            logger.exception("警告の自動処置の結果を記録できませんでした firing=%s", firing_id)
            return False

    async def _announce_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        escalation: warn_escalation.Escalation,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> None:
        """発動の結果を詳細監査ログに書き、結果不明（`uncertain`）ならログチャンネルにも出す。

        どちらも任意の後続処理（失敗しても処置の結果は変えない）。キャンセルされ得る `await`
        なので、必須の記録（発動の確定・処罰ログ）が済んでから呼ぶ。
        """
        await self._audit_escalation(
            guild.id, member, escalation=escalation, status=status, reason=reason, reason_text=reason_text
        )
        if status == warn_escalation.STATUS_UNCERTAIN:
            await self._notify_uncertain_escalation(
                guild, member, escalation=escalation, reason=reason, reason_text=reason_text
            )

    async def _finish_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> bool:
        """発動の結果を残して監査に書く（結果の確定 → 詳細監査ログ → 結果不明の通知）。

        必須の記録が確定だけの経路（処置を実行した `applied` の経路＝`_apply_warn_escalation()`）は、
        間に必須の処罰ログを挟むため `_commit_escalation()` と `_announce_escalation()` を直接使う。
        ここは見送り・失敗・結果不明のように、ほかに必須の記録が無い経路の入口。
        """
        saved = await self._commit_escalation(
            escalation, firing_id, status=status, reason=reason, reason_text=reason_text
        )
        await self._announce_escalation(
            guild, member, escalation=escalation, status=status, reason=reason, reason_text=reason_text
        )
        return saved

    async def _abandon_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        status: str,
        reason: str,
    ) -> bool:
        """Discord に何も要求せずに中止した確保を取り消す（発動の記録を残さない）。

        ドライランへの切替・ルールの OFF/変更だけで中止したときに使う。記録を残さないので
        次の警告で同じ段階をやり直せる（試行枠も消費しない）。理由は詳細監査ログに残す。
        戻り値は「`claimed` を残さずに済んだか」（取消または代わりの記録ができたか）。
        """
        removed = False
        try:
            removed = await warn_escalation.abandon(self.bot.db, firing_id)
        except Exception:
            logger.exception("警告の自動処置の確保を取り消せませんでした firing=%s", firing_id)
        if not removed:
            # 取り消せなかった（DB の失敗など）。`claimed` を残さないよう、失敗として記録する。
            # ここで失敗したら記録できなかったことをログに残す（`claimed` は呼び出し側の応答と
            # 15 分後の結果不明の確定で扱う）。キャンセルは握りつぶさずそのまま伝える。
            try:
                removed = await warn_escalation.finish(
                    self.bot.db, firing_id, status=warn_escalation.STATUS_FAILED, reason=reason
                )
            except Exception:
                logger.exception("警告の自動処置の確保を失敗として記録できませんでした firing=%s", firing_id)
        await self._audit_escalation(guild.id, member, escalation=escalation, status=status, reason=reason)
        return removed

    async def _checked_escalation_target(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        rule: warn_escalation.WarnRule,
    ) -> tuple[str | None, discord.Member | None]:
        """処置してよい相手かを、最新の設定・ルール・メンバーで確かめる。

        戻り値は `(中止するときの応答の 1 行, 処置するメンバー)`。中止したときは発動の記録を
        残し（`abandon()` または `skipped` / `failed`）、Discord には何も要求しない。
        メンバーと保護設定を取り直した**あと**に設定・ルールを確かめるので、呼び出し側が
        そのまま処置 API を呼んでも、取得・読取の間の変更を見落とさない（予告 DM をする
        キック・BAN では、DM のあとにもう一度呼ぶ）。
        """
        target, missing, retryable = await self._fresh_escalation_target(guild, member.id)
        if target is None:
            # 取得を待つ間にドライラン・ルールが変わっていたら、処置していないので失敗として
            # 試行枠を消費せず、確保を取り消す（次の警告で同じ段階をやり直せる）。
            stopped, stop_reason, _settings = await self._escalation_stop(guild, rule)
            if stopped is not None:
                return (
                    await self._abandon_escalation_line(
                        guild, member, escalation, firing_id, rule, stopped=stopped, stop_reason=stop_reason
                    ),
                    None,
                )
            status = warn_escalation.STATUS_FAILED if retryable else warn_escalation.STATUS_SKIPPED
            saved = await self._finish_escalation(guild, member, escalation, firing_id, status=status, reason=missing)
            # 保存できなかったことを応答に残す（`claimed` のまま残るので、運用側が気付ける）。
            note = "" if saved else "（発動の記録を保存できませんでした）"
            if retryable:
                retry_note = await self._retry_note(guild, rule, member.id, saved=saved)
                return f"自動処置を見送りました: {missing}{retry_note}{note}", None
            return f"自動処置は見送りました: {missing}（予定: {rule.label}）{note}", None
        # 対象の保護も、いまの設定（管理者/除外ロールなど）で判定し直す。
        settings = await get_settings(self.bot.db, guild.id)
        problem = escalation_target_problem(guild, target, settings)
        bot_problem = None if problem else escalation_bot_permission_problem(guild, rule.action)
        if problem or bot_problem:
            # 対象側の理由は「見送り」（やり直さない）。Bot の権限不足は「失敗」
            # （次の警告でもう一度だけ試す）。
            status = warn_escalation.STATUS_FAILED if bot_problem else warn_escalation.STATUS_SKIPPED
            skip_reason = problem or bot_problem or ""
            saved = await self._finish_escalation(
                guild, member, escalation, firing_id, status=status, reason=skip_reason
            )
            note = "" if saved else "（発動の記録を保存できませんでした）"
            if bot_problem:
                return f"自動処置に失敗しました: {skip_reason}（予定: {rule.label}）{note}", None
            return f"自動処置は見送りました: {skip_reason}（予定: {rule.label}）{note}", None
        # 最後に設定とルールを確かめる（メンバー・設定を読んだあとの変更を見落とさない）。
        if (
            line := await self._stop_escalation_if_changed(guild, member, target, escalation, firing_id, rule)
        ) is not None:
            return line, None
        return None, target

    async def _abandon_escalation_line(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        rule: warn_escalation.WarnRule,
        *,
        stopped: str,
        stop_reason: str,
    ) -> str:
        """ドライラン・ルール変更で中止した確保を取り消し、応答の 1 行を作る。"""
        kept = await self._abandon_escalation(
            guild,
            member,
            escalation,
            firing_id,
            status="dry_run" if stopped == "dry_run" else warn_escalation.STATUS_SKIPPED,
            reason=stop_reason,
        )
        # 取消（または代わりの記録）に失敗したら、`claimed` が残ったことを応答にも残す。
        note = "" if kept else "（発動の記録を取り消せませんでした）"
        if stopped == "dry_run":
            return f"ドライランに切り替わったため、自動処置を見送りました（予定: {rule.label}）{note}"
        return f"ルールが変更されたため、自動処置を見送りました（予定: {rule.label}）{note}"

    async def _retry_note(
        self, guild: discord.Guild, rule: warn_escalation.WarnRule, user_id: int, *, saved: bool = True
    ) -> str:
        """「次の警告でやり直せる」と断定してよいかを確かめ、応答に添える一言を返す。

        試行が `MAX_ATTEMPTS` に達した段階は次の警告では選ばれないので、やり直すと言わない。
        発動の記録を保存できなかった（`claimed` のまま残った）ときも、その行は再試行の対象外
        （`failed` 以外は `plan()` が選ばず、15 分後に結果不明として確定する）なのでやり直すと言わない。
        回数を読めないときも、やり直すとも上限に達したとも断定しない。
        """
        if not saved:
            return "（発動の記録を保存できていないため、次の警告で自動ではやり直しません）"
        try:
            attempts = await warn_escalation.attempts_used(self.bot.db, guild.id, rule.id, user_id)
        except Exception:
            logger.exception("警告の自動処置の試行回数を確認できませんでした rule=%s", rule.id)
            return "（処置は行っていません）"
        if attempts < warn_escalation.MAX_ATTEMPTS:
            return "（次の警告でやり直します）"
        return "（試行の上限に達したため、自動ではやり直しません）"

    async def _stop_escalation_if_changed(
        self,
        guild: discord.Guild,
        member: discord.Member,
        target: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        rule: warn_escalation.WarnRule,
    ) -> str | None:
        """処置の直前に設定・ルールが変わっていたら確保を取り消し、応答の 1 行を返す。

        何も変わっていなければ `None`（続行）。中止するときは `abandon()` で確保を取り消す
        ので、Discord には何も要求しておらず、次の警告で同じ段階をやり直せる。
        ドライラン・ルールが変わっていなくても、**同じ読み取りで読んだ管理者/除外ロール**を
        取得済みのメンバーと突き合わせ直し、保護対象になっていれば見送る（fail-closed）。
        """
        stopped, stop_reason, settings = await self._escalation_stop(guild, rule)
        if stopped is None:
            # ドライラン・ルールは変わっていないが、同じ読み取りで読んだ保護設定では見送る相手に
            # なっているかもしれない（設定を読んでから処置するまでの間に Web で
            # 除外/管理者ロールが追加された）。対象側の理由なので「見送り」（やり直さない）。
            problem = escalation_target_problem(guild, target, settings)
            if problem is None:
                return None
            saved = await self._finish_escalation(
                guild, member, escalation, firing_id, status=warn_escalation.STATUS_SKIPPED, reason=problem
            )
            note = "" if saved else "（発動の記録を保存できませんでした）"
            return f"自動処置は見送りました: {problem}（予定: {rule.label}）{note}"
        return await self._abandon_escalation_line(
            guild, member, escalation, firing_id, rule, stopped=stopped, stop_reason=stop_reason
        )

    async def _escalation_stop(
        self, guild: discord.Guild, rule: warn_escalation.WarnRule
    ) -> tuple[str | None, str, guild_settings.GuildSettings]:
        """処置 API を呼ぶ直前に、最新の設定とルールを同じ読み取りで確かめる。

        戻り値は `(中止の種類, 理由, 設定のスナップショット)`。種類は `None`（そのまま実行）/
        `"dry_run"`（ドライランに切り替わった）/ `"rule"`（ルールが OFF・削除・変更された）。
        設定のスナップショットには管理者/除外ロールも含まれる（取得済みのメンバーと
        突き合わせ直すため）。
        """
        return await warn_escalation.recheck(self.bot.db, guild.id, rule)

    async def _notify_uncertain_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        escalation: warn_escalation.Escalation,
        reason: str,
        reason_text: str = "",
    ) -> None:
        """結果不明の自動処置をログチャンネルに出す（対象・処置・理由・確認のお願い）。

        自動ではやり直さないので、スタッフが Discord 側の状態を見て確認できるようにする
        （失敗しても処置結果は変えない）。処置の理由は、処置 API に渡した `reason_text`
        （ルールの理由、空ならフォールバック）を出す（発動記録・監査ログと同じ理由）。
        """
        embed = warning_embed(
            "⚠️ 自動処置の結果不明（要確認）",
            f"対象: {member.mention}（{member.id}）\n"
            f"予定していた処置: {escalation.rule.action_text}\n"
            f"処置の理由: {display_reason(reason_text) or '—'}\n"
            f"警告: {escalation.warn_count} 回（{escalation.rule.window_label}）\n"
            f"状態: {display_reason(reason)}\n\n"
            "Discord 側で実際に処置されたか（タイムアウト・退出・BAN の有無）を確認してください。"
            "結果が分からないため、同じ段階は自動ではやり直しません。",
        )
        # 対象者と処置の理由（非公開の情報）が入るので、送信先は送る直前に Discord から取り直して
        # 非公開かを確かめる（キャッシュの古い権限で公開チャンネルへ送らない。確かめられなければ送らない）。
        try:
            settings = await get_settings(self.bot.db, guild.id)
            if settings.log_channel_id is None:
                return
            channel, problem = await fetch_private_log_channel(
                guild,
                settings.log_channel_id,
                leak_note="結果不明の通知には、対象者と処置の理由が含まれるため、",
            )
            if channel is None:
                logger.warning("結果不明の通知を中止しました guild=%s: %s", guild.id, problem)
                return
            await channel.send(embed=embed)
        except Exception:
            logger.exception("結果不明の通知を送れませんでした guild=%s", guild.id)

    async def _fresh_escalation_target(
        self, guild: discord.Guild, user_id: int
    ) -> tuple[discord.Member | None, str, bool]:
        """処置の直前にメンバーを REST で取り直す（キャッシュには頼らない）。

        戻り値は `(メンバー, 見送りの理由, やり直せるか)`。退出していれば恒久的に見送る。
        REST が一時的な失敗（5xx・ネットワーク断など）を返したら、**キャッシュの Member で
        処置を続けない**（直前の保護ロール・除外ロールの変更を見落とすため）。処置は行わず、
        「やり直せる失敗」として次の警告で確かめ直す（fail-closed）。
        """
        try:
            return await guild.fetch_member(user_id), "", False
        except discord.NotFound:
            # REST が「いない」と答えたら確定（古いキャッシュに残っていても処置しない）。
            return None, "対象がサーバーから退出しているため、自動処置を行いません。", False
        except discord.HTTPException:
            logger.warning("処置の直前にメンバーを取得できませんでした guild=%s user=%s", guild.id, user_id)
            return None, "対象のメンバー情報を取得できないため、自動処置を見送りました。", True
        except Exception:
            logger.exception("処置の直前にメンバーを取得できませんでした guild=%s user=%s", guild.id, user_id)
            return None, "対象のメンバー情報を取得できないため、自動処置を見送りました。", True

    async def _run_escalation_action(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        rule: warn_escalation.WarnRule,
        reason_text: str,
    ) -> tuple[str | None, str]:
        """実際の処置を 1 つ行う。戻り値は `(結果の状態, 理由)`（`None` なら実行できた）。

        Discord が「適用していない」と確かに言える（`Forbidden`・`NotFound`）ときだけ
        `failed` / `skipped` にし、それ以外の `HTTPException`（5xx・ネットワーク断など）は
        処置が成功したあとの応答喪失かもしれないので **`uncertain`（結果不明）** にする
        （自動でやり直して二重に処置しない）。
        """
        try:
            if rule.action == moderation.ACTION_TIMEOUT:
                # すでに長いタイムアウトがかかっている場合は、解除を早めない。
                remaining = getattr(member, "timed_out_until", None)
                new_until = datetime.now(UTC) + timedelta(seconds=rule.duration_seconds)
                if isinstance(remaining, datetime) and remaining > new_until:
                    return warn_escalation.STATUS_FAILED, "すでに、より長いタイムアウトがかかっています。"
                await member.timeout(timedelta(seconds=rule.duration_seconds), reason=reason_text)
            elif rule.action == moderation.ACTION_KICK:
                await member.kick(reason=reason_text)
            else:
                await guild.ban(member, reason=reason_text, delete_message_days=0)
        except discord.Forbidden:
            return (
                warn_escalation.STATUS_FAILED,
                "Bot の権限が足りないため、Discord が処置を受け付けませんでした。",
            )
        except discord.NotFound:
            # REST で確認したあとに退出した。Discord は処置を適用していない（恒久的に見送る）。
            return warn_escalation.STATUS_SKIPPED, "対象がサーバーから退出しているため、自動処置を行いません。"
        except (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError):
            logger.exception("警告の自動処置の結果が不明です guild=%s user=%s", guild.id, member.id)
            return (
                warn_escalation.STATUS_UNCERTAIN,
                "Discord への処置の応答を確認できませんでした（実行された可能性があります）。"
                "Discord で実際に処置されたか確認してください（自動ではやり直しません）。",
            )
        return None, ""

    async def _notify_escalation_target(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        rule: warn_escalation.WarnRule,
        escalation: warn_escalation.Escalation,
        reason_text: str,
        upcoming: bool = False,
    ) -> bool:
        """自動処置の内容を本人へ DM で伝える（best-effort。送れなくても処置はそのまま）。

        キック・BAN はサーバーから外れると DM を送れなくなるため、処置の**前**に
        `upcoming=True` で送る（処置に失敗した場合は監査ログと応答に残す）。

        戻り値は送れたかどうか（呼び出し側が応答に「送れなかった」と添える）。DM は処置そのものでは
        ないので、通信の失敗（`discord.HTTPException` に加えて、`TimeoutError`・`OSError`
        （`ConnectionError` を含む）・`aiohttp.ClientError`（`ServerDisconnectedError` など））
        で処置・記録・応答を止めない。中断（`asyncio.CancelledError`）
        だけは失敗として握りつぶさず、そのまま上位へ渡して現行のキャンセル処理に任せる。
        """
        title = f"{rule.action_label}のお知らせ" if upcoming else f"{rule.action_label}を受けました"
        body = (
            f"サーバー: {guild.name}\n"
            f"理由: 警告が {escalation.warn_count} 回に達したための自動処置です\n"
            f"詳細: {display_reason(reason_text)}"
        )
        if upcoming:
            # 予告のあとに設定が変わると処置されないことがある（未確定であることを伝える）。
            body += "\n\n※ これは予告です。このあとサーバーの設定が変わると、処置は行われないことがあります。"
        try:
            await member.send(embed=warning_embed(title, body))
        except asyncio.CancelledError:
            raise
        except (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError) as error:
            # DM を拒否されたり、通信がタイムアウト・切断しても、処置と後続の記録は続ける。
            logger.warning(
                "自動処置の DM を送れませんでした guild=%s user=%s upcoming=%s: %s",
                guild.id,
                member.id,
                upcoming,
                error,
            )
            return False
        return True

    async def _audit_rule_change(
        self,
        guild_id: int,
        actor: discord.abc.User,
        *,
        summary: str,
        changes: list[str],
    ) -> None:
        """`/warnrule` の変更を詳細監査ログに残す（失敗しても応答は変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="warn_rule_admin_action",
                    actor_id=getattr(actor, "id", None),
                    actor_name=str(actor),
                    detail={"summary": summary, "changes": changes},
                ),
            )
        except Exception:
            logger.exception("警告ルールの変更を監査ログに記録できませんでした guild=%s", guild_id)

    async def _audit_escalation(
        self,
        guild_id: int,
        member: discord.Member,
        *,
        escalation: warn_escalation.Escalation,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> None:
        """詳細監査ログが ON のギルドだけ記録する（記録の失敗で処置結果を変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            notice = f"対象の警告 {escalation.warn_count} 回 / {escalation.rule.window_label}" + (
                f" / 理由: {reason}" if reason else ""
            )
            if reason_text:
                # 処置に使った理由（ルールの理由、空ならフォールバック）も残す。
                notice += f" / 処置の理由: {reason_text}"
            if status == warn_escalation.STATUS_UNCERTAIN:
                # 結果不明は運用側の確認が必要（自動ではやり直さない）。
                notice += " / 確認: Discord で実際に処置されたか確認してください（自動ではやり直しません）"
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="warn_escalation",
                    actor_id=None,
                    actor_name="警告の自動処置",
                    target_id=member.id,
                    target_name=str(member),
                    detail={
                        "summary": f"警告の自動処置（{warn_escalation.STATUS_LABELS.get(status, status)}）: "
                        f"{escalation.rule.label}",
                        "notice": notice,
                    },
                ),
            )
        except Exception:
            logger.exception("警告の自動処置を監査ログに記録できませんでした guild=%s", guild_id)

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
        except asyncio.CancelledError:
            # 中断は通知失敗と区別する（そのまま上位へ渡す。警告の記録は済んでいる）。
            raise
        except (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError) as error:
            # 本人への DM は best-effort。通信のタイムアウト・切断（`OSError` は `ConnectionError`
            # を含む）でも、しきい値に達したときの自動処置・応答・監査ログを止めない。
            # 送れなかったことは応答の「本人への DM」行に出す。
            logger.warning("警告の DM を送れませんでした guild=%s user=%s: %s", ctx.guild.id, member.id, error)
            notified = False
        # 累積ルールに達していれば、この警告のあと 1 つだけ自動処置する。
        # 処置の失敗・見送りはこの 1 行にまとめ、警告の記録（すでに確定）は変えない。
        # 想定外の例外でも警告の応答を壊さない（中の処理もそれぞれ失敗を握りつぶす）。
        try:
            escalation_line = await self._apply_warn_escalation(ctx.guild, member)
        except Exception:
            logger.exception("警告の自動処置を実行できませんでした guild=%s", ctx.guild.id)
            escalation_line = None
        lines = [
            f"対象: {member.mention}",
            f"理由: {display_reason(reason_text)}",
            f"本人への DM: {'送信済み' if notified else '送信できませんでした'}",
        ]
        if escalation_line:
            lines.append(escalation_line)
        await ctx.send(embed=warning_embed("警告を記録しました", "\n".join(lines)))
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

    # -- 警告の累積ルール（`/warnrule`）---------------------------------
    @commands.hybrid_group(
        name="warnrule",
        description="警告の累積オート処置（何回でタイムアウト・キック・BAN にするか）を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @moderator_only()
    async def warnrule(self, ctx: commands.Context) -> None:
        """ルールの概要を表示する（引数なしで実行したとき）。"""
        await self._show_warn_rules(ctx)

    async def _show_warn_rules(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        rules = await warn_escalation.list_rules(self.bot.db, ctx.guild.id)
        settings = await get_settings(self.bot.db, ctx.guild.id)
        embed = info_embed(
            "⚠️ 警告の累積オート処置",
            "警告がたまると、しきい値ごとに 1 回だけ自動でタイムアウト・キック・BAN を行います。\n"
            "`/warnrule add しきい値 action:timeout duration:10分 window:全期間` で追加し、"
            "`/warnrule toggle 番号 on` で有効にします（作成しただけでは OFF）。",
        )
        if settings.dry_run:
            field(
                embed,
                "お試し監視モード（ドライラン）",
                "このサーバーはドライランが ON のため、条件を満たしても実際の処置は行いません"
                "（予定は `/warn` の応答と、詳細監査ログが ON のときの監査ログに残します）。"
                "`/setup` でドライランを OFF にすると発動します。",
                inline=False,
            )
        if not rules:
            field(
                embed,
                "ルール",
                "まだありません（OFF のままなので、警告を記録しても自動処置は行いません）。",
                inline=False,
            )
        else:
            # Embed の 1 フィールドは 1,024 文字まで。ルール数と理由の長さで超えないよう、
            # 1 つのフィールドにまとめて切り詰める（一覧が丸ごと表示されなくなるのを防ぐ）。
            lines: list[str] = []
            for rule in rules:
                reason = f" / 理由: {display_reason(rule.reason)}" if rule.reason else ""
                lines.append(
                    f"• #{rule.id} {'ON' if rule.enabled else 'OFF'} — {rule.label}{reason}（世代 {rule.revision}）"
                )
            text = "\n".join(lines)
            if len(text) > 1000:
                # 黙って途中で切らず、省略したことを伝える（残りは Web の画面で確認できる）。
                text = text[:980] + "\n…（以下省略。残りは Web の「警告ルール」で確認できます）"
            field(embed, f"ルール（{len(rules)} 件）", text, inline=False)
        recent = await warn_escalation.recent_firings(self.bot.db, ctx.guild.id, limit=5)
        if recent:
            field(
                embed,
                "最近の発動",
                "\n".join(
                    f"• {discord.utils.format_dt(datetime.fromisoformat(item.created_at), 'R')} "
                    f"<@{item.user_id}> {item.action_text} — {item.status_label}（しきい値 {item.threshold} 回）"
                    + (
                        # 結果不明は、どの段階を何のために確認するのかが分かるように理由も添える。
                        f"\n　理由: {display_reason(item.reason)[:120]}"
                        if item.status == warn_escalation.STATUS_UNCERTAIN
                        else ""
                    )
                    for item in recent
                )[:1000],
                inline=False,
            )
        # 対象者のメンションと結果不明の理由を含むので、スラッシュ実行では実行者だけに出す
        # （プレフィックス実行は `/warn` などと同じく通常返信になる）。
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @warnrule.command(name="list", description="登録済みの警告ルールを一覧表示します。")
    @commands.guild_only()
    @moderator_only()
    async def warnrule_list(self, ctx: commands.Context) -> None:
        await self._show_warn_rules(ctx)

    @warnrule.command(name="add", description="警告ルールを追加します（作成しただけでは OFF）。")
    @app_commands.describe(
        threshold="何回目の警告で発動するか（1〜50）",
        action="処置（timeout / kick / ban）",
        duration="タイムアウトの長さ（timeout のとき必須。例: 10分 / 1時間 / 30秒）",
        window="警告を数える期間（例: 全期間 / 7日 / 30日。省略すると全期間）",
        reason="自動処置の理由（省略すると「警告の累積（N 回）」）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_add(
        self,
        ctx: commands.Context,
        threshold: int,
        action: str,
        duration: str = "",
        window: str = "全期間",
        reason: str = "",
    ) -> None:
        assert ctx.guild is not None
        if problem := warn_rule_permission_problem(ctx.author, str(action).strip().lower()):
            await ctx.reply(embed=error_embed("追加できません", problem), mention_author=False)
            return
        try:
            seconds = warn_escalation.parse_duration_text(duration) if str(duration or "").strip() else 0
            rule = await warn_escalation.create_rule(
                self.bot.db,
                guild_id=ctx.guild.id,
                threshold=threshold,
                window_days=warn_escalation.parse_window_text(window),
                action=action,
                duration_seconds=seconds,
                reason=reason,
                enabled=False,
                created_by=ctx.author.id,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("追加できません", str(error)), mention_author=False)
            return
        await self._audit_rule_change(
            ctx.guild.id, ctx.author, summary=f"警告ルールを追加: {rule.label}", changes=[f"作成: {rule.label}（OFF）"]
        )
        await ctx.reply(
            embed=success_embed(
                "警告ルールを追加しました（OFF）",
                f"#{rule.id} {rule.label}\n`/warnrule toggle 番号:{rule.id} state:on` で有効にすると発動します。",
            ),
            mention_author=False,
        )

    @warnrule.command(name="edit", description="警告ルールを変更します（指定した項目だけ）。")
    @app_commands.describe(
        rule_id="変更するルールの番号（`/warnrule list` で確認できます）",
        threshold="新しいしきい値（省略すると変更しません）",
        action="新しい処置（timeout / kick / ban）",
        duration="タイムアウトの長さ（例: 10分 / 1時間）",
        window="警告を数える期間（例: 全期間 / 7日）",
        reason="自動処置の理由",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_edit(
        self,
        ctx: commands.Context,
        rule_id: int,
        threshold: int | None = None,
        action: str | None = None,
        duration: str | None = None,
        window: str | None = None,
        reason: str | None = None,
    ) -> None:
        assert ctx.guild is not None
        current_rule = await warn_escalation.get_rule(self.bot.db, ctx.guild.id, rule_id)
        if current_rule is None:
            await ctx.reply(
                embed=error_embed("ルールがありません", f"#{rule_id} のルールは見つかりません。"), mention_author=False
            )
            return
        next_action = str(action).strip().lower() if action else current_rule.action
        if problem := warn_rule_permission_problem(ctx.author, next_action):
            await ctx.reply(embed=error_embed("変更できません", problem), mention_author=False)
            return
        try:
            rule, changes = await warn_escalation.update_rule(
                self.bot.db,
                ctx.guild.id,
                rule_id,
                threshold=threshold,
                action=action,
                duration_seconds=warn_escalation.parse_duration_text(duration) if duration else None,
                window_days=warn_escalation.parse_window_text(window) if window is not None else None,
                reason=reason,
                updated_by=ctx.author.id,
                # 読んだ状態のままのときだけ保存する（別の管理者の変更を上書きしない）。
                expected_revision=current_rule.revision,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        if not changes:
            await ctx.reply(
                embed=info_embed("変更はありません", "指定した内容はすでに同じです。"), mention_author=False
            )
            return
        await self._audit_rule_change(
            ctx.guild.id,
            ctx.author,
            summary=f"警告ルールを変更: #{rule.id}",
            changes=warn_escalation.describe_changes(rule, changes),
        )
        await ctx.reply(
            embed=success_embed("警告ルールを変更しました", f"#{rule.id} {rule.label}"), mention_author=False
        )

    @warnrule.command(name="toggle", description="警告ルールの ON/OFF を切り替えます。")
    @app_commands.describe(
        rule_id="対象のルールの番号（`/warnrule list` で確認できます）",
        state="on / off（省略すると今の逆）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_toggle(self, ctx: commands.Context, rule_id: int, state: str | None = None) -> None:
        assert ctx.guild is not None
        requested = (state or "").strip().lower()
        if requested not in {"", "on", "off"}:
            await ctx.reply(
                embed=error_embed("使い方", "`state` は `on` か `off` で指定してください。"), mention_author=False
            )
            return
        current = await warn_escalation.get_rule(self.bot.db, ctx.guild.id, rule_id)
        if current is None:
            await ctx.reply(
                embed=error_embed(
                    "ルールがありません", f"#{rule_id} のルールは見つかりません（削除された可能性があります）。"
                ),
                mention_author=False,
            )
            return
        if problem := warn_rule_permission_problem(ctx.author, current.action):
            await ctx.reply(embed=error_embed("変更できません", problem), mention_author=False)
            return
        target = (not current.enabled) if requested == "" else requested == "on"
        if target == current.enabled:
            await ctx.reply(
                embed=info_embed(
                    "変更はありません", f"#{current.id} はすでに {'ON' if current.enabled else 'OFF'} です。"
                ),
                mention_author=False,
            )
            return
        try:
            rule, _changes = await warn_escalation.update_rule(
                self.bot.db,
                ctx.guild.id,
                rule_id,
                enabled=target,
                updated_by=ctx.author.id,
                # 読んだ状態のままのときだけ切り替える（同時の変更を打ち消さない）。
                expected_revision=current.revision,
            )
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        await self._audit_rule_change(
            ctx.guild.id,
            ctx.author,
            summary=f"警告ルールを {'ON' if rule.enabled else 'OFF'}: #{rule.id}",
            changes=[f"状態: {'ON' if current.enabled else 'OFF'} → {'ON' if rule.enabled else 'OFF'}"],
        )
        await ctx.reply(
            embed=success_embed(
                "警告ルールを変更しました",
                f"#{rule.id} {rule.label}\n状態: {'ON' if current.enabled else 'OFF'} → {'ON' if rule.enabled else 'OFF'}",
            ),
            mention_author=False,
        )

    @warnrule.command(name="remove", description="警告ルールを削除します（発動の記録は残します）。")
    @app_commands.describe(
        rule_id="削除するルールの番号（`/warnrule list` で確認できます）",
        revision="削除してよい設定の世代（一覧の表示との同時編集を検知。省略すると読み取った世代で消す）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def warnrule_remove(self, ctx: commands.Context, rule_id: int, revision: int | None = None) -> None:
        assert ctx.guild is not None
        current = await warn_escalation.get_rule(self.bot.db, ctx.guild.id, rule_id)
        if current is None:
            await ctx.reply(
                embed=error_embed("ルールがありません", f"#{rule_id} のルールは見つかりません。"), mention_author=False
            )
            return
        # 削除も、その処置を実行できる権限を求める（追加・編集・ON/OFF と同じ。
        # 権限のない人が Bot の権限で動く処置のルールを消せてしまうのを防ぐ）。
        if problem := warn_rule_permission_problem(ctx.author, current.action):
            await ctx.reply(embed=error_embed("削除できません", problem), mention_author=False)
            return
        # 読んだ世代のままのときだけ消す（削除の途中に別の管理者が編集したルールを、
        # 古い削除で消さない）。
        expected_revision = current.revision if revision is None else int(revision)
        if expected_revision != current.revision:
            await ctx.reply(
                embed=error_embed(
                    "削除できません",
                    "ほかの操作でこのルールが変更されました（設定の世代が違います）。"
                    "`/warnrule list` で読み直してから、もう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        removed = await warn_escalation.delete_rule(
            self.bot.db, ctx.guild.id, rule_id, expected_revision=expected_revision
        )
        if not removed:
            await ctx.reply(
                embed=error_embed(
                    "削除できませんでした",
                    "ほかの操作でこのルールが変更・削除された可能性があります。"
                    "`/warnrule list` で読み直してから、もう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        await self._audit_rule_change(
            ctx.guild.id,
            ctx.author,
            summary=f"警告ルールを削除: #{current.id}",
            changes=[f"削除: {current.label}"],
        )
        await ctx.reply(
            embed=success_embed("警告ルールを削除しました", f"#{current.id} {current.label}"), mention_author=False
        )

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
