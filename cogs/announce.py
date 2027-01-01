"""定期アナウンス（`/announce`）— 毎日・毎週の決まった時刻に自動投稿する。

- ギルドごとの**明示的な ON**（作成しただけでは OFF）で動く。投稿するのは、管理者が
  `/announce toggle` か Web ダッシュボードで ON にしたアナウンスだけ。
- 時刻はアナウンスごとのタイムゾーン（既定 `Asia/Tokyo`）で解釈し、保存は UTC で行う。
  夏時間のある地域でも `services/announce.py` が毎回計算し直す。
- **同じ回を二度投稿しない**: 送信の前に `services/announce.claim_slot()` でその回を
  確保する（冪等キー）。再起動・ループの重複・Web からの同時操作でも 1 回だけ。
- 送信は Embed（見出し＝見出し or 名前、本文＝内容）で、`AllowedMentions.none()` を
  明示する（`@everyone`・ロール・ユーザーのメンションを飛ばさない）。
"""

from __future__ import annotations

import logging
from contextlib import suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    autocomplete_allowed,
    channel_usable_problem,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    personal_reply,
    success_embed,
    warning_embed,
)
from services import announce as announce_service
from services import logging as audit_service
from services import view_state
from services.view_state import ViewState

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 確認画面の種類（`view_states`）。
REMOVE_KIND = "announce_remove"
# 1 回のループで送る上限（時計のずれで大量に溜まっても、一度に送りすぎない）。
DUE_LIMIT = 20


def _timestamp(iso: str | None) -> str:
    """Discord の相対時刻表記（解釈できない値はそのまま出す）。"""
    if not iso:
        return "—"
    try:
        moment = datetime.fromisoformat(str(iso))
    except ValueError:
        return str(iso)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return f"<t:{int(moment.timestamp())}:f>（<t:{int(moment.timestamp())}:R>）"


def deliver_embed(announcement: announce_service.Announcement) -> discord.Embed:
    """投稿する Embed（見出し・本文・フッター）。"""
    embed = info_embed(announcement.title or announcement.name, announcement.content)
    embed.set_footer(text=f"定期アナウンス ・ {announcement.parsed_schedule.label}（{announcement.timezone}）")
    return embed


def announcement_embed(
    announcement: announce_service.Announcement,
    *,
    channel_label: str | None = None,
    number: int | None = None,
) -> discord.Embed:
    """/announce list・追加・変更の結果に出す設定の Embed。"""
    state = "🟢 ON" if announcement.enabled else "⚪ OFF"
    title = f"📢 {announcement.name}" + (f" (#{number})" if number is not None else "")
    embed = info_embed(title, announcement.content[:200] + ("…" if len(announcement.content) > 200 else ""))
    field(embed, "状態", state, inline=True)
    field(embed, "投稿先", channel_label or f"<#{announcement.channel_id}>", inline=True)
    field(embed, "タイムゾーン", announcement.timezone, inline=True)
    field(embed, "予定", announcement.parsed_schedule.label, inline=True)
    field(
        embed, "次回", _timestamp(announcement.next_run_at) if announcement.enabled else "OFF のため停止中", inline=True
    )
    field(embed, "送信回数", str(announcement.sent_count), inline=True)
    if announcement.last_sent_at:
        field(embed, "最終送信", _timestamp(announcement.last_sent_at), inline=True)
    if announcement.last_error:
        field(embed, "前回のエラー", announcement.last_error, inline=False)
    if announcement.title:
        field(embed, "見出し", announcement.title, inline=False)
    return embed


class AnnounceRemoveConfirmView(discord.ui.View):
    """`/announce remove` の確認 Button（永続）。"""

    def __init__(self, cog: Announce) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    async def _target(self, interaction: discord.Interaction[DiscordBot]) -> tuple[ViewState | None, int, int]:
        """確認対象の状態・アナウンス ID・確認メッセージ ID を返す。"""
        message = interaction.message
        if message is None:
            return None, 0, 0
        state = await view_state.get(interaction.client.db, message.id)
        if state is None:
            return None, 0, message.id
        try:
            return state, int(state.payload.get("announcement_id") or 0), message.id
        except (TypeError, ValueError):
            return state, 0, message.id

    @discord.ui.button(label="アナウンスを削除", style=discord.ButtonStyle.danger, custom_id="announce:remove:confirm")
    async def confirm(self, interaction: discord.Interaction[DiscordBot], button: discord.ui.Button) -> None:
        state, target_id, message_id = await self._target(interaction)
        if state is None or not target_id:
            await interaction.response.send_message(
                embed=error_embed("削除できません", "この確認は期限切れか、すでに処理済みです。"), ephemeral=True
            )
            return
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("削除できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
            )
            return
        member = interaction.user
        if not isinstance(member, discord.Member) or not (
            member.guild_permissions.administrator or member.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                embed=error_embed("削除できません", "削除には「サーバー管理」権限が必要です。"), ephemeral=True
            )
            return
        claimed = await view_state.claim(interaction.client.db, message_id, REMOVE_KIND)
        if claimed is None:
            await interaction.response.send_message(
                embed=warning_embed("すでに処理中です", "この確認はほかの操作で処理されました。"), ephemeral=True
            )
            return
        try:
            removed = await announce_service.delete(interaction.client.db, interaction.guild.id, target_id)
        except Exception:
            await view_state.release_claim(interaction.client.db, message_id)
            logger.exception("定期アナウンスを削除できませんでした guild=%s id=%s", interaction.guild.id, target_id)
            await interaction.response.send_message(
                embed=error_embed("削除できません", "時間をおいて、もう一度やり直してください。"), ephemeral=True
            )
            return
        if not removed:
            await interaction.response.send_message(
                embed=warning_embed("見つかりません", "このアナウンスはすでに削除されています。"), ephemeral=True
            )
            return
        await self.cog.record_event(
            interaction.guild.id,
            event_type="announce_admin_action",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            target_id=target_id,
            detail={"summary": "定期アナウンスを削除", "changes": [f"削除: #{target_id}"]},
        )
        embed = success_embed("定期アナウンスを削除しました", f"#{target_id} の投稿はもう行われません。")
        with suppress(discord.HTTPException):
            await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="announce:remove:cancel")
    async def cancel(self, interaction: discord.Interaction[DiscordBot], button: discord.ui.Button) -> None:
        if interaction.guild is None or interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "この操作はサーバー内でのみ行えます。"), ephemeral=True
            )
            return
        member = interaction.user
        if not isinstance(member, discord.Member) or not (
            member.guild_permissions.administrator or member.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "この確認を操作するには「サーバー管理」権限が必要です。"),
                ephemeral=True,
            )
            return
        # 実行（削除）とキャンセルを排他する。すでに削除が始まっていたら取り消さない。
        claimed = await view_state.claim(
            interaction.client.db,
            interaction.message.id,
            REMOVE_KIND,
            status=view_state.STATUS_CANCELED,
        )
        if claimed is None:
            await interaction.response.send_message(
                embed=warning_embed("すでに処理されています", "この確認はほかの操作で処理されました。"), ephemeral=True
            )
            return
        await view_state.delete(interaction.client.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=warning_embed("削除しませんでした", "設定はそのまま残っています。"), view=None
        )


class Announce(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._views: list[discord.ui.View] = []

    async def cog_load(self) -> None:
        self._views = [AnnounceRemoveConfirmView(self)]
        for view in self._views:
            self.bot.add_view(view)
        # Cog をリロードしたとき（`on_ready` はもう来ない）も投稿を再開する。
        if self.bot.is_ready() and not self.announce_loop.is_running():
            self.announce_loop.start()

    async def cog_unload(self) -> None:
        if self.announce_loop.is_running():
            self.announce_loop.cancel()
        for view in self._views:
            view.stop()
        self._views.clear()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.announce_loop.is_running():
            self.announce_loop.start()

    # ------------------------------------------------------------------ 送信
    @tasks.loop(seconds=20)
    async def announce_loop(self) -> None:
        try:
            items = await announce_service.due(self.bot.db, limit=DUE_LIMIT)
        except Exception:
            logger.exception("定期アナウンスの予定時刻の確認に失敗しました")
            return
        for item in items:
            try:
                await self.deliver(item)
            except Exception:
                # 1 件の失敗でループ全体を止めない（次の回は既に next_run_at が進んでいる）。
                logger.exception("定期アナウンスを投稿できませんでした id=%s", item.id)

    @announce_loop.before_loop
    async def before_announce_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _resolve_channel(self, channel_id: int) -> discord.abc.Messageable | None:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden):
                return None
            except discord.HTTPException:
                logger.exception("定期アナウンスの投稿先を取得できませんでした channel=%s", channel_id)
                return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def deliver(self, item: announce_service.Announcement) -> bool:
        """1 つのアナウンスの「今回の回」を投稿する（同じ回は 1 回だけ）。

        投稿の前に冪等キー（ローカルの予定時刻）を確保する。確保できなかった
        （別の処理がすでに送った・再起動後の再確認）場合は何もしない。
        確保したあとは、送信の直前に至るまで何度か最新の行を読み直し、送る内容は
        常にその最新の行（見出し・名前・本文・投稿先）から作る。確認と送信の間に
        OFF にされた・投稿先を変えられた場合は送らない。
        """
        schedule = item.parsed_schedule
        slot, next_at = announce_service.slot_key(schedule, item.timezone)
        if not await announce_service.claim_slot(
            self.bot.db,
            item.id,
            slot=slot,
            next_at=next_at,
            expected_next_at=item.next_run_at,
            # 読んだときの設定の世代と違えば確保しない（見出し・名前だけの編集も含む）。
            expected_revision=item.revision,
        ):
            return False
        prepared = await self._prepare(item, next_at=next_at, slot=slot, claimed_channel_id=item.channel_id)
        if prepared is None:
            return False
        channel, item = prepared
        # `channel.send()` を呼ぶ直前にもう一度だけ最新の行を読む（権限の確認から送信までの
        # 間に OFF・削除・投稿先の変更があった回を送らない）。Discord への送信を始めた後に
        # OFF にされた場合は、すでに送信済みのその 1 件を取り消せない（SPEC 9.21）。
        final = await announce_service.get(self.bot.db, item.guild_id, item.id)
        if final is None or not final.enabled or final.channel_id != item.channel_id:
            logger.info("定期アナウンスの送信直前に設定が変わったため見送りました id=%s", item.id)
            return False
        item = final
        schedule = item.parsed_schedule
        # 実際に送る内容の世代。送信の記録もこの世代に対して行う（送った内容と記録を一致させ、
        # 送信を待つ間にさらに関係ない編集があった場合だけ記録をあきらめる）。
        sent_revision = item.revision
        try:
            await channel.send(embed=deliver_embed(item), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("定期アナウンスの送信に失敗しました id=%s", item.id)
            await announce_service.mark_error(
                self.bot.db,
                item.id,
                "Discord への送信に失敗しました。",
                next_at=next_at,
                slot=slot,
                revision=sent_revision,
            )
            return False
        try:
            await announce_service.mark_sent(self.bot.db, item.id, slot=slot, revision=sent_revision)
        except Exception:
            # 送信は成功している。記録の失敗で監査イベントまで落とさない。
            logger.exception("定期アナウンスの送信記録に失敗しました id=%s", item.id)
        await self.record_event(
            item.guild_id,
            event_type="announce_sent",
            actor_id=None,
            actor_name="定期アナウンス",
            target_id=item.id,
            detail={
                "summary": f"定期アナウンスを投稿: {item.name}",
                "channels": [f"<#{item.channel_id}>"],
                "notice": f"予定: {schedule.label}（{item.timezone}）",
            },
        )
        return True

    async def _prepare(
        self,
        item: announce_service.Announcement,
        *,
        next_at: str,
        slot: str,
        claimed_channel_id: int,
    ) -> tuple[discord.abc.Messageable, announce_service.Announcement] | None:
        """確保した回について最新の設定を読み、投稿先の解決と権限の確認をする。

        使えないときは理由を記録して `None` を返す（送信しない）。理由は読んだ時点の
        設定の世代に記録するので、その後にさらに編集された場合は上書きしない。
        確保したときと**投稿先が違っていたらその回は見送る**（送信の直前で見送る場合と
        振る舞いを揃え、次の回から新しい投稿先に送る）。
        """
        latest = await announce_service.get(self.bot.db, item.guild_id, item.id)
        if latest is None or not latest.enabled:
            # 確保と読むの間に停止・削除された。この回は消費済み（次の回から送る）。
            return None
        if latest.channel_id != claimed_channel_id:
            logger.info("定期アナウンスの投稿先が変わったため、この回は見送ります id=%s", item.id)
            return None
        item = latest
        channel = await self._resolve_channel(item.channel_id)
        if channel is None:
            await self._report_failure(
                item,
                "投稿先のチャンネルが見つかりません（削除された可能性があります）。",
                next_at=next_at,
                slot=slot,
                summary="投稿先が見つからず送信できませんでした",
            )
            return None
        guild = getattr(channel, "guild", None)
        member = getattr(guild, "me", None)
        if member is not None and isinstance(channel, discord.TextChannel):
            permissions = channel.permissions_for(member)
            if not (permissions.send_messages and permissions.embed_links):
                reason = "投稿先に「メッセージを送信」「埋め込みリンク」の権限がありません。"
                await self._report_failure(item, reason, next_at=next_at, slot=slot, summary=reason)
                return None
        return channel, item

    async def _report_failure(
        self,
        item: announce_service.Announcement,
        reason: str,
        *,
        next_at: str,
        slot: str,
        summary: str,
    ) -> None:
        """送れなかった理由を残す（その後に設定が変わっていた場合は何も書かない）。"""
        await announce_service.mark_error(
            self.bot.db, item.id, reason, next_at=next_at, slot=slot, revision=item.revision
        )
        await self.record_event(
            item.guild_id,
            event_type="announce_admin_action",
            actor_id=None,
            actor_name="定期アナウンス",
            target_id=item.id,
            detail={"summary": summary},
        )

    async def record_event(
        self,
        guild_id: int,
        *,
        event_type: str,
        actor_id: int | None,
        actor_name: str | None,
        target_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """詳細監査ログが ON のギルドだけ記録する（記録の失敗で送信結果を変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type=event_type,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=target_id,
                    detail=detail or {},
                ),
            )
        except Exception:
            logger.exception("定期アナウンスの監査記録に失敗しました guild=%s", guild_id)

    async def send_now(
        self,
        guild_id: int,
        announcement_id: int,
        *,
        actor_id: int | None = None,
        actor_name: str | None = None,
        source: str = "test",
    ) -> dict[str, Any]:
        """いますぐ 1 回投稿する（予定の回は消費しない。Web と `/announce test` の共通処理）。"""
        item = await announce_service.get(self.bot.db, guild_id, announcement_id)
        if item is None:
            return {"ok": False, "reason": "アナウンスが見つかりません（削除された可能性があります）。"}
        channel = await self._resolve_channel(item.channel_id)
        if channel is None:
            return {"ok": False, "reason": "投稿先のチャンネルが見つかりません。設定を選び直してください。"}
        try:
            await channel.send(embed=deliver_embed(item), allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            return {"ok": False, "reason": "投稿先にメッセージを送る権限がありません。"}
        except discord.HTTPException:
            logger.exception("定期アナウンスのテスト送信に失敗しました id=%s", announcement_id)
            return {"ok": False, "reason": "送信に失敗しました。時間をおいて、もう一度お試しください。"}
        await self.record_event(
            guild_id,
            event_type="announce_admin_action",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=announcement_id,
            detail={
                "summary": f"定期アナウンスを今すぐ送信（{source}）",
                "channels": [f"<#{item.channel_id}>"],
                "changes": [f"テスト送信: {item.name}"],
            },
        )
        return {"ok": True, "channel_id": item.channel_id}

    async def _check_channel(self, ctx: commands.Context, channel: discord.TextChannel) -> str | None:
        assert ctx.guild is not None
        if problem := channel_usable_problem(channel, ctx.author):
            return problem
        if problem := channel_usable_problem(channel, ctx.guild.me):
            return f"Bot がこのチャンネルに投稿できません。\n{problem}"
        if not channel.permissions_for(ctx.guild.me).embed_links:
            return (
                f"Bot に {channel.mention} の「埋め込みリンク」権限がありません"
                "（定期アナウンスは Embed で投稿します）。"
            )
        return None

    def _describe_changes(self, changes: dict[str, dict[str, Any]]) -> list[str]:
        labels = {
            "name": "名前",
            "channel_id": "投稿先",
            "schedule": "予定",
            "timezone": "タイムゾーン",
            "title": "見出し",
            "content": "本文",
            "enabled": "状態",
        }
        lines: list[str] = []
        for key, values in changes.items():
            before, after = values.get("old"), values.get("new")
            if key == "channel_id":
                lines.append(f"投稿先: <#{before}> → <#{after}>")
            elif key == "enabled":
                lines.append(f"状態: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}")
            elif key == "content":
                lines.append(f"本文を変更（{len(str(before or ''))} → {len(str(after or ''))} 文字）")
            else:
                lines.append(f"{labels.get(key, key)}: {before} → {after}")
        return lines

    # ---------------------------------------------------------------- コマンド
    @hybrid_group(
        name="announce",
        description="毎日・毎週の決まった時刻に自動投稿する定期アナウンスを管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def announce(self, ctx: commands.Context) -> None:
        await personal_reply(
            ctx,
            embed=info_embed(
                "定期アナウンスの使い方",
                "`/announce add 名前 #チャンネル 毎日 09:00 本文` で作成します（作成しただけでは OFF）。\n"
                "`/announce toggle 番号 on` で投稿を開始、`/announce list` で一覧、"
                "`/announce test 番号` で今すぐ試せます。\n"
                "時刻はアナウンスごとのタイムゾーン（既定 `Asia/Tokyo`）で解釈し、"
                "夏時間のある地域でもその地域の時刻に合わせて投稿します。"
                "本文のメンションは飛びません（`@everyone` なども通知しません）。",
            ),
            mention_author=False,
        )

    @group_command(announce, name="list", description="このサーバーの定期アナウンス一覧を表示します。")
    @commands.has_guild_permissions(manage_guild=True)
    async def list_announcements(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        items = await announce_service.list_all(self.bot.db, ctx.guild.id)
        embed = info_embed("定期アナウンス一覧", f"登録数: {len(items)} 件（新しい順）")
        if not items:
            embed.add_field(
                name="まだありません",
                value="`/announce add 名前 #チャンネル 毎日 09:00 本文` で作成できます。",
                inline=False,
            )
        for item in items:
            embed.add_field(
                name=f"#{item.id} 📢 {item.name}（{'ON' if item.enabled else 'OFF'}）",
                value=(
                    f"投稿先: <#{item.channel_id}>\n"
                    f"予定: {item.parsed_schedule.label}（{item.timezone}）\n"
                    f"次回: {_timestamp(item.next_run_at) if item.enabled else '停止中'}\n"
                    f"送信回数: {item.sent_count}" + (f" / 前回のエラー: {item.last_error}" if item.last_error else "")
                ),
                inline=False,
            )
        await personal_reply(ctx, embed=embed, mention_author=False)

    @group_command(announce, name="add", description="定期アナウンスを作成します（作成しただけでは OFF）。")
    @app_commands.describe(
        name="アナウンスの名前（一覧で使う 40 文字以内）",
        channel="投稿先のテキストチャンネル",
        when="投稿する時刻（例: 毎日 09:00 / 毎週月曜 09:00 / 09:00）",
        content="投稿する本文（1800 文字以内・メンションは飛びません）",
        title="Embed の見出し（省略すると名前を使います）",
        timezone="時刻を解釈するタイムゾーン（既定 Asia/Tokyo）",
    )
    @commands.has_guild_permissions(manage_guild=True)
    async def add(
        self,
        ctx: commands.Context,
        name: str,
        channel: discord.TextChannel,
        when: str,
        content: str,
        title: str = "",
        timezone: str = announce_service.DEFAULT_TIMEZONE,
    ) -> None:
        assert ctx.guild is not None
        if problem := await self._check_channel(ctx, channel):
            await ctx.reply(embed=error_embed("作成できません", problem), mention_author=False)
            return
        try:
            item = await announce_service.create(
                self.bot.db,
                guild_id=ctx.guild.id,
                name=name,
                channel_id=channel.id,
                when=when,
                content=content,
                title=title,
                timezone=timezone,
                enabled=False,
                created_by=ctx.author.id,
            )
        except announce_service.AnnounceError as error:
            await ctx.reply(embed=error_embed("作成できません", str(error)), mention_author=False)
            return
        await self.record_event(
            ctx.guild.id,
            event_type="announce_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=item.id,
            detail={"summary": f"定期アナウンスを作成: {item.name}", "changes": [f"作成: {item.name}"]},
        )
        embed = announcement_embed(item, channel_label=channel.mention)
        embed.description = (
            f"{embed.description}\n\n**まだ OFF です。** `/announce toggle {item.id} on` で投稿を開始します。"
        )
        await ctx.reply(embed=embed, mention_author=False)

    async def announcement_id_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        """登録済みアナウンスを番号と名前で補完する。"""
        if interaction.guild is None or not autocomplete_allowed(interaction):
            return []
        items = await announce_service.list_all(self.bot.db, interaction.guild.id)
        needle = current.strip().lower()
        choices: list[app_commands.Choice[int]] = []
        for item in items:
            name = f"#{item.id} {item.name}（{'ON' if item.enabled else 'OFF'}）"
            if needle and needle not in name.lower() and needle not in str(item.id):
                continue
            choices.append(app_commands.Choice(name=name[:100], value=item.id))
        return choices[:25]

    @group_command(announce, name="edit", description="定期アナウンスの投稿先・時刻・本文などを変更します。")
    @app_commands.describe(
        announcement_id="変更するアナウンスの番号（/announce list の #番号）",
        channel="新しい投稿先（変更しないなら省略）",
        when="新しい時刻（例: 毎日 09:00 / 毎週月曜 09:00）",
        content="新しい本文（1800 文字以内）",
        title="新しい見出し（空にすると名前を使います）",
        timezone="新しいタイムゾーン（例: Asia/Tokyo）",
    )
    @app_commands.autocomplete(announcement_id=announcement_id_autocomplete)
    @commands.has_guild_permissions(manage_guild=True)
    async def edit(
        self,
        ctx: commands.Context,
        announcement_id: int,
        channel: discord.TextChannel | None = None,
        when: str | None = None,
        content: str | None = None,
        title: str | None = None,
        timezone: str | None = None,
    ) -> None:
        assert ctx.guild is not None
        current = await announce_service.get(self.bot.db, ctx.guild.id, announcement_id)
        if current is None:
            await ctx.reply(
                embed=error_embed(
                    "変更できません", "その番号のアナウンスが見つかりません。`/announce list` で確認してください。"
                ),
                mention_author=False,
            )
            return
        if channel is not None and (problem := await self._check_channel(ctx, channel)):
            await ctx.reply(embed=error_embed("変更できません", problem), mention_author=False)
            return
        if all(value is None for value in (channel, when, content, title, timezone)):
            await ctx.reply(
                embed=error_embed(
                    "変更内容がありません", "投稿先・時刻・本文・見出し・タイムゾーンのどれかを指定してください。"
                ),
                mention_author=False,
            )
            return
        try:
            item, changes = await announce_service.update(
                self.bot.db,
                ctx.guild.id,
                announcement_id,
                channel_id=channel.id if channel is not None else None,
                when=when,
                content=content,
                title=title,
                timezone=timezone,
                updated_by=ctx.author.id,
                # 読み取ってから保存するまでの間に、ほかの操作で変更されていたら保存しない。
                expected_revision=current.revision,
            )
        except announce_service.AnnounceError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        if changes:
            await self.record_event(
                ctx.guild.id,
                event_type="announce_admin_action",
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                target_id=item.id,
                detail={
                    "summary": f"定期アナウンスを変更: {item.name}",
                    "changes": self._describe_changes(changes),
                },
            )
        await ctx.reply(
            embed=announcement_embed(item, channel_label=channel.mention if channel else None),
            mention_author=False,
        )

    @group_command(announce, name="toggle", description="定期アナウンスの投稿を ON / OFF します。")
    @app_commands.describe(
        announcement_id="対象のアナウンスの番号（/announce list の #番号）",
        state="on / off（省略すると今の逆）",
    )
    @app_commands.autocomplete(announcement_id=announcement_id_autocomplete)
    @commands.has_guild_permissions(manage_guild=True)
    async def toggle(self, ctx: commands.Context, announcement_id: int, state: str | None = None) -> None:
        assert ctx.guild is not None
        current = await announce_service.get(self.bot.db, ctx.guild.id, announcement_id)
        if current is None:
            await ctx.reply(
                embed=error_embed(
                    "変更できません", "その番号のアナウンスが見つかりません。`/announce list` で確認してください。"
                ),
                mention_author=False,
            )
            return
        wanted = state.strip().lower() if state else None
        if wanted not in (None, "on", "off", "オン", "オフ"):
            await ctx.reply(
                embed=error_embed("変更できません", "`on` か `off` を指定してください。"), mention_author=False
            )
            return
        target = (not current.enabled) if wanted is None else wanted in ("on", "オン")
        if target == current.enabled:
            await ctx.reply(
                embed=warning_embed("変更はありません", f"すでに {'ON' if current.enabled else 'OFF'} です。"),
                mention_author=False,
            )
            return
        if target:
            # ON にするときは、投稿先が今も使えるかを確かめてから開始する。
            channel = self.bot.get_channel(current.channel_id)
            if not isinstance(channel, discord.TextChannel):
                try:
                    channel = await self.bot.fetch_channel(current.channel_id)
                except (discord.NotFound, discord.Forbidden):
                    channel = None
                except discord.HTTPException:
                    channel = None
            if not isinstance(channel, discord.TextChannel):
                await ctx.reply(
                    embed=error_embed(
                        "ON にできません", "投稿先のチャンネルが見つかりません。`/announce edit` で選び直してください。"
                    ),
                    mention_author=False,
                )
                return
            if problem := channel_usable_problem(channel, ctx.guild.me):
                await ctx.reply(
                    embed=error_embed("ON にできません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                    mention_author=False,
                )
                return
            if not channel.permissions_for(ctx.guild.me).embed_links:
                await ctx.reply(
                    embed=error_embed(
                        "ON にできません",
                        f"Bot に {channel.mention} の「埋め込みリンク」権限がありません（Embed で投稿します）。",
                    ),
                    mention_author=False,
                )
                return
        try:
            item, changes = await announce_service.update(
                self.bot.db,
                ctx.guild.id,
                announcement_id,
                enabled=target,
                updated_by=ctx.author.id,
                # ON にする投稿先を確かめてから保存するまでの間に、投稿先を変えられていたら保存しない。
                expected_revision=current.revision,
            )
        except announce_service.AnnounceError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        await self.record_event(
            ctx.guild.id,
            event_type="announce_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=item.id,
            detail={
                "summary": f"定期アナウンスを {'ON' if item.enabled else 'OFF'}: {item.name}",
                "changes": self._describe_changes(changes),
            },
        )
        detail = (
            f"{'ON' if current.enabled else 'OFF'} → {'ON' if item.enabled else 'OFF'}\n"
            f"投稿先: <#{item.channel_id}> / 予定: {item.parsed_schedule.label}（{item.timezone}）"
        )
        if item.enabled:
            detail += f"\n次回: {_timestamp(item.next_run_at)}"
        await ctx.reply(
            embed=success_embed("定期アナウンスを変更しました", detail),
            mention_author=False,
        )

    @group_command(announce, name="test", description="定期アナウンスをいますぐ 1 回投稿して確認します。")
    @app_commands.describe(announcement_id="試すアナウンスの番号（/announce list の #番号）")
    @app_commands.autocomplete(announcement_id=announcement_id_autocomplete)
    @commands.has_guild_permissions(manage_guild=True)
    async def test(self, ctx: commands.Context, announcement_id: int) -> None:
        assert ctx.guild is not None
        current = await announce_service.get(self.bot.db, ctx.guild.id, announcement_id)
        if current is None:
            await ctx.reply(
                embed=error_embed(
                    "送信できません", "その番号のアナウンスが見つかりません。`/announce list` で確認してください。"
                ),
                mention_author=False,
            )
            return
        await ctx.defer()
        result = await self.send_now(
            ctx.guild.id,
            announcement_id,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            source="/announce test",
        )
        if not result.get("ok"):
            await ctx.reply(
                embed=error_embed("送信できません", str(result.get("reason") or "送信に失敗しました。")),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed(
                "テスト送信しました",
                f"<#{current.channel_id}> に投稿しました。予定の回は消費していません"
                f"（{'ON' if current.enabled else 'OFF'} のまま、次回は {_timestamp(current.next_run_at) if current.enabled else '停止中'}）。",
            ),
            mention_author=False,
        )

    @group_command(announce, name="remove", description="定期アナウンスを削除します（確認ボタン付き）。")
    @app_commands.describe(announcement_id="削除するアナウンスの番号（/announce list の #番号）")
    @app_commands.autocomplete(announcement_id=announcement_id_autocomplete)
    @commands.has_guild_permissions(manage_guild=True)
    async def remove(self, ctx: commands.Context, announcement_id: int) -> None:
        assert ctx.guild is not None
        current = await announce_service.get(self.bot.db, ctx.guild.id, announcement_id)
        if current is None:
            await ctx.reply(
                embed=error_embed(
                    "削除できません", "その番号のアナウンスが見つかりません。`/announce list` で確認してください。"
                ),
                mention_author=False,
            )
            return
        embed = warning_embed(
            "この定期アナウンスを削除しますか？",
            f"**#{announcement_id} 📢 {current.name}**\n"
            f"投稿先: <#{current.channel_id}> / 予定: {current.parsed_schedule.label}（{current.timezone}）\n"
            "削除すると、この設定からの投稿は行われなくなります（投稿済みのメッセージは残ります）。",
        )
        message = await ctx.reply(embed=embed, view=AnnounceRemoveConfirmView(self), mention_author=False)
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind=REMOVE_KIND,
            payload={"announcement_id": announcement_id, "actor_id": ctx.author.id},
        )


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Announce(bot))
