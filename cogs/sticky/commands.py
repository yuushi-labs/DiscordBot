"""`/sticky` のハイブリッドコマンド（状態・ON/OFF・登録・削除・一覧・間隔・一時停止）。"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_toggle_state,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import sticky as sticky_service
from services import view_state
from services.timeutil import parse_datetime

from .base import StickyBase
from .constants import LIST_EMBED_BUDGET, REMOVE_KIND
from .formatting import _mention_channel, _preview, _safe_text
from .views import StickyRemoveView

if TYPE_CHECKING:
    from .cog import Sticky

logger = logging.getLogger(__name__)


class CommandsMixin(StickyBase):
    """管理者向けコマンド（すべて `administrator` 限定）。"""

    @hybrid_group(
        name="sticky",
        description="チャンネルの下部に残る固定メッセージ（スティッキー）を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def sticky_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @group_command(sticky_group, name="status", description="スティッキー機能の現在の設定を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    async def _apply_enabled(self, ctx: commands.Context, *, enabled: bool | None) -> None:
        """スティッキー機能の ON/OFF を確定する（`toggle` と互換コマンドの共通処理）。

        `enabled=None` は現在の逆へ反転で、反転先はギルド単位のロックの中で最新の設定から
        決める（同時操作で片方の変更が失われるため）。
        ON では登録済みの固定メッセージを貼り直し、OFF では進行中の貼り直しを待って
        予約を取り消す（従来の `enable` / `disable` と同じ手順）。
        応答には「変更前 → 変更後」を必ず出す。
        """
        if ctx.guild is None:
            return
        # 設定の保存と予約を同じギルドのロックで直列化する（同時の OFF が新品の予約を
        # 取り消さないように）。
        async with self._config_lock(ctx.guild.id):
            current = await sticky_service.get_config(self.bot.db, ctx.guild.id)
            if enabled is None:
                enabled = not current.enabled
            if current.enabled == enabled:
                await self._reply(
                    ctx,
                    info_embed(
                        "変更はありません",
                        f"スティッキー機能は **{'ON' if enabled else 'OFF'}** のままです。"
                        "状態を反転させるには `state` を省略して `/sticky toggle` を実行してください。",
                    ),
                )
                return
            note = sticky_service.describe_change("enabled", {"old": current.enabled, "new": enabled})
            if await self._save(ctx, enabled=enabled) is None:
                return
            if enabled:
                # ON にする前に、消えたチャンネルの登録を片付ける（上限を無駄に使わない）。
                await self._prune_guild_missing_channels(ctx.guild)
                scheduled = await self._schedule_guild_stickies(ctx.guild, force=True)
                detail = (
                    f"{scheduled} 件のチャンネルに貼り直します。"
                    if scheduled
                    else "登録済みのチャンネルがありません。`/sticky set` で登録してください。"
                )
                body = f"{note}\n{detail}"
                await self._reply(
                    ctx,
                    success_embed("📌 スティッキー機能を ON にしました", body)
                    if scheduled
                    else warning_embed("📌 スティッキー機能を ON にしました", body),
                )
                return
            # OFF の保存・進行中の貼り直しの待機・予約の取消を、ギルド単位で直列化する。
            # （待っている間に別の管理者が ON にした予約を、古い OFF の処理が消さないように）
            await self._wait_guild_posts(ctx.guild.id)
            latest = await sticky_service.get_config(self.bot.db, ctx.guild.id)
            if latest.enabled:
                # 待っている間に別の管理者が ON に戻した。OFF の成功としては返さない。
                await self._reply(
                    ctx,
                    warning_embed(
                        "⚠️ 設定が ON に戻っています",
                        "OFF にしたあと、待っている間に別の管理者が ON に戻しました。現在は ON です。"
                        "OFF にする場合は、もう一度 `/sticky toggle state:off` を実行してください。",
                    ),
                )
                return
            # OFF が確定してから予約を取り消す（待っている間に別の管理者が ON にした予約を消さない）。
            canceled = self._cancel_guild(ctx.guild.id)
            await self._reply(
                ctx,
                success_embed(
                    "📌 スティッキー機能を OFF にしました",
                    f"{note}\n"
                    f"貼り直しを停止しました（保留中の予約 {canceled} 件を取り消しました）。"
                    "すでに貼ってあるメッセージはそのまま残しています。",
                ),
            )

    @group_command(
        sticky_group,
        name="toggle",
        description="スティッキー機能の ON/OFF を切り替えます（state を省略すると現在の逆へ切り替えます）。",
    )
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def toggle_command(self, ctx: commands.Context, state: str | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            target = parse_toggle_state(state)
        except ValueError as exc:
            await self._reply(ctx, error_embed("切り替えできません", str(exc)))
            return
        await self._apply_enabled(ctx, enabled=target)

    @group_command(
        sticky_group,
        name="enable",
        description="スティッキー機能を ON にします（互換用。スラッシュは /sticky toggle state:on）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def enable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=True)

    @group_command(
        sticky_group,
        name="disable",
        description="スティッキー機能を OFF にします（互換用。スラッシュは /sticky toggle state:off）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def disable_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._apply_enabled(ctx, enabled=False)

    @group_command(sticky_group, name="set", description="チャンネルに固定メッセージを登録・更新します。")
    @app_commands.describe(
        text=f"固定する本文（最大 {sticky_service.MAX_CONTENT_LENGTH} 文字・改行可）",
        channel="対象のテキストチャンネル（省略すると実行したチャンネル）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def set_command(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        *,
        text: str,
    ) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        target = self._target_channel(ctx, channel)
        if target is None:
            await self._reply(
                ctx,
                error_embed(
                    "チャンネルを指定してください",
                    "固定メッセージを置くテキストチャンネルを指定してください（スレッド・ボイスチャンネルは使えません）。",
                ),
            )
            return
        problem = self._post_channel_problem(ctx.guild, target)
        if problem is not None:
            await self._reply(ctx, error_embed("登録できません", problem))
            return
        try:
            sticky, created, changes = await sticky_service.upsert_sticky(
                self.bot.db, ctx.guild.id, target.id, text, actor_id=ctx.author.id
            )
        except ValueError as exc:
            await self._reply(ctx, error_embed("登録できませんでした", str(exc)))
            return
        self.forget_guild(ctx.guild.id)
        changed = bool(created or changes)
        if changed:
            # 実際に登録・変更したときだけ、最終変更者と監査記録を残す。
            await self.record_admin_action(
                ctx.guild.id,
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                summary=f"{target.mention} のスティッキーを{'登録' if created else '更新'}しました。",
                target_id=target.id,
                detail={"changes": self._describe_changes(changes)},
            )
        config = await sticky_service.get_config(self.bot.db, ctx.guild.id)
        enabled = config.enabled
        if enabled:
            # すぐに反映する（次に誰かが書き込むのを待たない）。本文が同じでも、
            # 貼り直しのやり直しとして強制で貼る（最新メッセージが自分でも反映する）。
            self._schedule(ctx.guild, target, debounce=False, force=True)
        body = f"{target.mention} に固定します。"
        if self._slash(ctx):
            # 本文は非公開チャンネルのこともあるため、実行者にだけ見せる返信に載せる。
            body += f"\n本文: {_safe_text(_preview(sticky.content))}"
        if not enabled:
            body += "\n\n機能が OFF のままなので、貼り直すには `/sticky toggle state:on` を実行してください。"
        title = "📌 スティッキーを登録しました" if created else "📌 スティッキーを更新しました"
        if not changed:
            # 予約していない（OFF）のに「貼り直します」と案内しない。
            title = "📌 同じ本文です（貼り直します）" if enabled else "📌 本文に変更はありません"
        await self._reply(ctx, success_embed(title, body))

    @group_command(
        sticky_group, name="remove", description="チャンネルの固定メッセージを削除します（確認ボタン付き）。"
    )
    @app_commands.describe(
        channel="対象のテキストチャンネル（省略すると実行したチャンネル）",
        force="前回の送信結果を確認できないときも、登録と印を消します（残った投稿は手動で削除）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def remove_command(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        force: bool = False,
    ) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        target = self._target_channel(ctx, channel)
        if target is None:
            await self._reply(
                ctx,
                error_embed("チャンネルを指定してください", "テキストチャンネルを指定してください。"),
            )
            return
        sticky = await sticky_service.get_sticky(self.bot.db, ctx.guild.id, target.id)
        if sticky is None:
            await self._reply(
                ctx, info_embed("登録がありません", f"{target.mention} にはスティッキーが登録されていません。")
            )
            return
        detail = f"{target.mention} の固定メッセージを削除します。\n"
        if self._slash(ctx):
            detail += f"本文: {_safe_text(_preview(sticky.content))}\n"
        detail += (
            "\n貼ってあるメッセージも消します。実行するには下の「スティッキーを削除」を押してください"
            "（押せるのは管理者だけです）。"
        )
        if force:
            detail += (
                "\n\n⚠️ 前回の送信結果を確認できないときも、登録と送信の印を消します。"
                "残った投稿はチャンネルから手動で削除してください。"
            )
        message = await self._send_admin_prompt(ctx, warning_embed("⚠️ スティッキーの削除", detail))
        if message is None:
            return
        try:
            # 押せるボタンを見せる前に確認の状態を保存する（保存できなければ押しても動かない）。
            await view_state.save(
                self.bot.db,
                message_id=message.id,
                guild_id=ctx.guild.id,
                kind=REMOVE_KIND,
                payload={
                    "channel_id": target.id,
                    # この確認を出した時点の登録（世代）。作り直された登録を誤って消さない。
                    "created_at": sticky.created_at,
                    # 送信結果を確認できないときも消すか（管理者が明示したときだけ）。
                    "force": bool(force),
                    "status": view_state.STATUS_PENDING,
                },
            )
            await message.edit(view=StickyRemoveView(cast("Sticky", self)))
        except Exception as error:
            logger.exception("スティッキー削除の確認を用意できませんでした guild=%s", ctx.guild.id)
            if isinstance(error, discord.NotFound):
                # 確認メッセージ自体が消えている。押せない確認の行を残さない。
                with contextlib.suppress(Exception):
                    await view_state.delete(self.bot.db, message.id)
                return
            with contextlib.suppress(discord.HTTPException):
                await message.edit(
                    embed=error_embed(
                        "確認を用意できませんでした", "時間をおいて、もう一度 `/sticky remove` から実行してください。"
                    )
                )

    @group_command(sticky_group, name="list", description="登録されている固定メッセージの一覧を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def list_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        state = await self._guild_state(ctx.guild.id, fresh=True)
        stickies = sorted(state.stickies.values(), key=lambda item: item.channel_id)
        if not stickies:
            await self._reply(
                ctx,
                info_embed("📌 登録されたスティッキーはありません", "`/sticky set` で登録してください。"),
            )
            return
        embed = info_embed(
            "📌 スティッキーの一覧", f"{len(stickies)} 件（上限 {sticky_service.MAX_STICKIES_PER_GUILD} 件）"
        )
        for index, sticky in enumerate(stickies):
            posted_at = parse_datetime(sticky.last_posted_at)
            when = discord.utils.format_dt(posted_at, "R") if posted_at is not None else "未投稿"
            if sticky.paused and sticky.paused_reason:
                status = f"⏸️ 一時停止（自動停止: {_safe_text(_clip(sticky.paused_reason, 80))}）"
            else:
                status = "⏸️ 一時停止" if sticky.paused else "▶️ 有効"
            detail = f"貼り直し: {sticky.post_count} 回 / 最終投稿 {when}"
            if self._slash(ctx):
                # 非公開チャンネルの本文を公開返信に出さない（スラッシュは実行者だけに表示）。
                detail = f"本文: {_safe_text(_preview(sticky.content))}\n{detail}"
            name = f"{_mention_channel(sticky.channel_id)}（{status}）"
            # Embed 全体の上限（6000 文字）とフィールド数（25）に収める。あとに続きが
            # あるときだけ、省略の案内の分も空けておく（最後の 1 件は案内なしで入れる）。
            tail = len(stickies) - index - 1
            notice = f"{tail} 件は表示していません（上限に達しました）。" if tail else ""
            needed = len(embed) + len(name) + len(detail) + len(notice) + (len("ほか") if notice else 0)
            if needed > LIST_EMBED_BUDGET or len(embed.fields) >= 25 - (1 if notice else 0):
                field(embed, "ほか", f"{len(stickies) - index} 件は表示していません（上限に達しました）。")
                break
            field(embed, name, detail, inline=False)
        await self._reply(ctx, embed)

    @group_command(sticky_group, name="interval", description="デバウンスと再投稿間隔の下限（秒）を設定します。")
    @app_commands.describe(
        debounce=f"最後の新着から貼り直すまでの待ち時間（{sticky_service.MIN_DEBOUNCE_SECONDS}〜"
        f"{sticky_service.MAX_DEBOUNCE_SECONDS} 秒）",
        min_interval=f"貼り直しの最短間隔（{sticky_service.MIN_REPOST_INTERVAL_SECONDS}〜"
        f"{sticky_service.MAX_REPOST_INTERVAL_SECONDS} 秒）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def interval_command(
        self,
        ctx: commands.Context,
        debounce: int | None = None,
        min_interval: int | None = None,
    ) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        if debounce is None and min_interval is None:
            await self._reply(
                ctx,
                error_embed(
                    "数値を指定してください",
                    f"デバウンス（{sticky_service.MIN_DEBOUNCE_SECONDS}〜{sticky_service.MAX_DEBOUNCE_SECONDS} 秒）か、"
                    f"再投稿間隔の下限（{sticky_service.MIN_REPOST_INTERVAL_SECONDS}〜"
                    f"{sticky_service.MAX_REPOST_INTERVAL_SECONDS} 秒）を指定してください。",
                ),
            )
            return
        fields: dict[str, Any] = {}
        if debounce is not None:
            fields["debounce_seconds"] = debounce
        if min_interval is not None:
            fields["min_interval_seconds"] = min_interval
        saved = await self._save(ctx, **fields)
        if saved is None:
            return
        config, changes = saved
        if not changes:
            await self._reply(
                ctx,
                info_embed(
                    "変更はありません",
                    f"デバウンス {config.debounce_seconds} 秒 / 再投稿間隔の下限 {config.min_interval_seconds} 秒です。",
                ),
            )
            return
        await self._reply(
            ctx,
            success_embed("⏱️ 間隔を変更しました", "\n".join(self._describe_changes(changes))),
        )

    @group_command(sticky_group, name="pause", description="固定メッセージの貼り直しを一時停止します。")
    @app_commands.describe(channel="対象のテキストチャンネル（省略すると全チャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def pause_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self._defer(ctx)
        await self._set_paused(ctx, channel, paused=True)

    @group_command(sticky_group, name="resume", description="一時停止した固定メッセージの貼り直しを再開します。")
    @app_commands.describe(channel="対象のテキストチャンネル（省略すると全チャンネル）")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def resume_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self._defer(ctx)
        await self._set_paused(ctx, channel, paused=False)

    async def _set_paused(self, ctx: commands.Context, channel: discord.TextChannel | None, *, paused: bool) -> None:
        if ctx.guild is None:
            return
        channel_id = channel.id if channel is not None else None
        if channel_id is None and not isinstance(ctx.channel, discord.TextChannel):
            await self._reply(
                ctx,
                error_embed(
                    "チャンネルを指定してください", "全チャンネルを対象にする場合はチャンネル内で実行してください。"
                ),
            )
            return

        if paused:
            try:
                changed = await sticky_service.set_paused(
                    self.bot.db, ctx.guild.id, channel_id, paused=True, actor_id=ctx.author.id
                )
            except ValueError as exc:
                await self._reply(ctx, error_embed("変更できませんでした", str(exc)))
                return
            self.forget_guild(ctx.guild.id)
            if not changed:
                await self._reply(
                    ctx,
                    info_embed(
                        "変更はありません", "一時停止する対象がありませんでした（すでに一時停止済み・未登録）。"
                    ),
                )
                return
            for paused_id in changed:
                task = self._tasks.pop(paused_id, None)
                self._task_guilds.pop(paused_id, None)
                if task is not None and not task.done():
                    task.cancel()
            summary = (
                f"{' / '.join(_mention_channel(changed_id) for changed_id in changed)} の貼り直しを一時停止しました。"
            )
            await self._record_and_reply(ctx, changed, summary, paused=True)
            return

        # 再開: 権限を先に確認し、再開できるチャンネルだけ状態を変える
        # （権限が足りない行の停止理由を消さず、「一時停止のまま」と正しく伝える）。
        try:
            state = await self._guild_state(ctx.guild.id, fresh=True)
        except Exception:
            logger.exception("スティッキーの設定を読めませんでした guild=%s", ctx.guild.id)
            await self._reply(ctx, error_embed("再開できませんでした", "時間をおいて、もう一度実行してください。"))
            return
        targets = (
            [channel_id]
            if channel_id is not None and channel_id in state.stickies and state.stickies[channel_id].paused
            else ([cid for cid, item in state.stickies.items() if item.paused] if channel_id is None else [])
        )
        if not targets:
            await self._reply(
                ctx, info_embed("変更はありません", "再開する対象がありませんでした（すでに再開済み・未登録）。")
            )
            return
        runnable: list[int] = []
        blocked: list[tuple[int, str]] = []
        for target_id in targets:
            target_channel = channel if channel is not None else ctx.guild.get_channel(target_id)
            if not isinstance(target_channel, discord.TextChannel):
                blocked.append((target_id, "チャンネルが見つかりません"))
                continue
            problem = self._post_channel_problem(ctx.guild, target_channel)
            if problem is not None:
                blocked.append((target_id, problem))
                continue
            runnable.append(target_id)
        resumed: list[int] = []
        for target_id in runnable:
            try:
                resumed.extend(
                    await sticky_service.set_paused(
                        self.bot.db, ctx.guild.id, target_id, paused=False, actor_id=ctx.author.id
                    )
                )
            except Exception:
                logger.exception("スティッキーの再開に失敗しました guild=%s channel=%s", ctx.guild.id, target_id)
                blocked.append((target_id, "再開の保存に失敗しました。時間をおいて再実行してください。"))
        self.forget_guild(ctx.guild.id)
        for target_id in resumed:
            target_channel = channel if channel is not None else ctx.guild.get_channel(target_id)
            if isinstance(target_channel, discord.TextChannel):
                # 一時停止中に変えた本文を反映するため、最新メッセージが自分でも貼り直す
                # （最短間隔は `_debounce_and_post()` の待機で引き続き守る）。
                self._schedule(ctx.guild, target_channel, debounce=False, force=True)
        if not resumed and not blocked:
            await self._reply(ctx, info_embed("変更はありません", "再開する対象がありませんでした。"))
            return
        if not resumed:
            # 状態が変わった行が無いので、設定の最終変更者（sticky_config.updated_by）も動かさない。
            detail = "\n".join(f"{_mention_channel(blocked_id)}: {problem}" for blocked_id, problem in blocked)
            await self._reply(
                ctx,
                warning_embed(
                    "⚠️ 再開できませんでした",
                    "次のチャンネルは再開していません（一時停止のままです。停止の理由もそのまま残しています）:\n"
                    f"{detail}",
                ),
            )
            return
        parts = [f"{' / '.join(_mention_channel(changed_id) for changed_id in resumed)} の貼り直しを再開しました。"]
        if blocked:
            parts.append("次のチャンネルは再開できませんでした（一時停止のままにしています）:")
            parts.extend(f"{_mention_channel(blocked_id)}: {problem}" for blocked_id, problem in blocked)
        await self._record_and_reply(
            ctx,
            resumed,
            "\n".join(parts),
            paused=False,
            warning=bool(blocked),
        )

    async def _record_and_reply(
        self, ctx: commands.Context, channels: list[int], summary: str, *, paused: bool, warning: bool = False
    ) -> None:
        """停止・再開の結果を監査記録に残し、Embed で返す。"""
        if ctx.guild is None:
            return
        await self.record_admin_action(
            ctx.guild.id,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            summary=summary,
            target_id=channels[0] if len(channels) == 1 else None,
            detail={"channels": [f"<#{channel_id}>" for channel_id in channels]},
        )
        embed = (
            warning_embed("⚠️ 一部のチャンネルは再開できませんでした", summary)
            if warning
            else success_embed("⏸️ 一時停止しました" if paused else "▶️ 再開しました", summary)
        )
        await self._reply(ctx, embed)
