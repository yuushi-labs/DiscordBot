"""確認 Button の永続 View（BAN / Kick / 一括削除 / ロック）と実行時の状態遷移。"""

from __future__ import annotations

import contextlib
import functools
import logging
from typing import TYPE_CHECKING, Any, cast

import discord

from cogs.ui import channel_usable_problem, ensure_action, error_embed, info_embed, member_outranks, success_embed
from services import moderation, tuning, view_state
from services.view_state import ViewState

from .confirm import ReasonModal
from .records import _log_punishment, _record_punishment
from .validation import _purge_channel_problem

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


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


class BanConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="BAN を実行", style=discord.ButtonStyle.danger, custom_id="admin:ban:execute")
    @_tracks_execution
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "ban_members", action_label="BAN"):
            return
        assert interaction.guild is not None
        state = await _claim(self.bot, interaction, "ban_confirm")
        if state is None:
            return
        assert interaction.message is not None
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
        assert interaction.message is not None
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
        assert interaction.guild is not None
        state = await _claim(self.bot, interaction, "kick_confirm")
        if state is None:
            return
        assert interaction.message is not None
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
        assert interaction.message is not None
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
        assert interaction.guild is not None
        state = await _claim(self.bot, interaction, "purge_confirm")
        if state is None:
            return
        assert interaction.message is not None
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
        assert interaction.guild is not None
        state = await _claim(self.bot, interaction, "lock_confirm")
        if state is None:
            return
        assert interaction.message is not None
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
            cast(Any, overwrite).send_messages = False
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


def _view_for_kind(bot: DiscordBot, kind: str) -> discord.ui.View:
    return {
        "ban_confirm": BanConfirmView,
        "kick_confirm": KickConfirmView,
        "purge_confirm": PurgeConfirmView,
        "lock_confirm": LockConfirmView,
    }[kind](bot)
