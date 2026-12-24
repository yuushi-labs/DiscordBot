"""期限付きロール（`/role temp`）— 期限が来たら自動で剥離するロールの付与と管理。

ギルドごとに明示的に ON にしたときだけ使える（既定 OFF）。付与は
`/role temp add`（`manage_roles`＋Bot の `manage_roles`）、取り消しは
`/role temp remove`、一覧は `/role temp list`。

**安全側の原則**:
- 付与の直前（コマンド実行時の最新のギルド状態）で、`@everyone`・外部連携（`managed`）・
  Bot の最上位ロール以上・危険な権限（`administrator` / `manage_guild` / `manage_roles` /
  `ban_members` 等）・チャンネル権限の上書きが危険なロール・予約ロール（管理者/Mod・除外・
  隔離）・実行者より上のロールを拒否する（既存の `role_assign_problem` / `reserved_role_problem`）。
- 期限切れの剥離は 20 秒ごとの `tasks.loop` で行い、再起動後も DB の `expires_at` から
  確実に再開する（`cog_load` / `on_ready` で開始、`cog_unload` で停止）。メンバーが退出済み・
  ロールが削除済み・既に外れている場合はそのまま完了にする。剥離に失敗した場合は記録し、
  間隔を空けて再試行する（上限に達したら `failed` として残す）。
- 機能を OFF にしても、すでに付与した期限付きロールの期限切れ剥離は続ける（期限付きで
  配ったロールが永続化しないように）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    _clip,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    member_has_permission,
    parse_toggle_state,
    reserved_role_problem,
    role_assign_problem,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import duration as duration_service
from services import logging as audit_service
from services import temp_roles as temp_service
from services.database import Database
from services.guild_settings import get_settings as get_guild_settings
from services.revision import RevisionConflict
from services.sticky_roles import public_problem

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

GRANT_REASON = "期限付きロール"
REVOKE_REASON = "期限付きロール（期限切れ）"
MANUAL_REVOKE_REASON = "期限付きロール（取り消し）"
AUDIT_LIST_LIMIT = 10
LOOP_INTERVAL_SECONDS = 20


class RevokeBlocked(Exception):
    """Bot の権限・階層の理由で剥離できないときの内部例外（再試行の対象にする）。"""


class _KeyLock:
    """(ギルド, ユーザー, ロール) ごとのロックと、それを使っている（待っている）人数。"""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


def target_hierarchy_problem(
    guild: discord.Guild,
    actor: discord.abc.User | discord.Member,
    target: discord.Member,
) -> str | None:
    """実行者が対象メンバーを操作できる階層か（自分自身は許可する）。

    実行者より上位（同じ位置を含む）のメンバーとサーバー所有者は対象にしない。
    サーバー所有者と自分自身は例外（Discord の階層制約と同じ）。
    """
    if not isinstance(actor, discord.Member):
        return "この操作はサーバー内でのみ行えます。"
    if target.id == actor.id:
        return None
    if actor.id == guild.owner_id:
        return None
    if target.id == guild.owner_id:
        return "サーバー所有者は対象にできません。"
    if target.top_role.position >= actor.top_role.position:
        return f"{target.mention} はあなたの最上位ロール（`{actor.top_role.name}`）以上にいるため操作できません。"
    return None


# 終わった記録の掃除は 20 秒 × 180 = 1 時間ごと。
PURGE_EVERY_LOOPS = 180


def _expiry_text(expires_at: str) -> str:
    """期限を Discord のタイムスタンプ付きで表示する（読めない値はそのまま返す）。"""
    parsed = temp_service.parse_iso(expires_at)
    if parsed is None:
        return expires_at
    return f"{discord.utils.format_dt(parsed, 'f')}（{discord.utils.format_dt(parsed, 'R')}）"


def _role_label(guild: discord.Guild, role_id: int) -> str:
    role = guild.get_role(role_id)
    return role.mention if role is not None else f"`{role_id}`"


def _user_label(guild: discord.Guild, user_id: int) -> str:
    member = guild.get_member(user_id)
    return member.mention if member is not None else f"<@{user_id}>"


def grant_problem(
    guild: discord.Guild,
    role: discord.Role,
    actor: discord.abc.User | discord.Member | None,
    guild_settings: Any,
) -> str | None:
    """そのロールを期限付きロールとして付与してはいけない理由（`None` なら安全）。

    既存の付与検証（Bot の階層・実行者の階層・危険な権限・チャンネル権限の上書き）に、
    予約ロール（管理者/Mod・除外・隔離）の拒否を加える。実行者が見られない非公開
    チャンネルの名前は含めない（`public_problem()`）。
    """
    if guild_settings is not None and (problem := reserved_role_problem(role, guild_settings)):
        return problem
    problem = role_assign_problem(guild, role, actor=actor, allow_dangerous=False)
    if problem:
        return public_problem(problem)
    return None


async def resolve_member(guild: discord.Guild, user: discord.abc.User | discord.Member | None) -> discord.Member | None:
    """操作する人の「今の」ギルドメンバーを返す（取れなければ `None` ＝ fail-closed）。"""
    user_id = getattr(user, "id", 0)
    if not user_id:
        return None
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


async def _member_has_role(guild: discord.Guild, member: discord.Member, role_id: int) -> bool | None:
    """Discord から取り直してそのロールを持っているかを返す（取得できなければ `None`）。

    付与の API が例外で落ちたとき、実際には付与されていた可能性を確認するために使う。
    キャッシュの `member` は更新前の写しなので使わない。
    """
    try:
        fresh = await guild.fetch_member(member.id)
    except discord.HTTPException:
        return None
    return any(held.id == role_id for held in fresh.roles)


async def record_audit_event(
    db: Database,
    guild_id: int,
    *,
    event_type: str,
    actor_id: int | None,
    actor_name: str | None,
    target_id: int | None = None,
    target_name: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """詳細監査ログが ON のギルドだけ記録する（記録の失敗で結果を変えない）。"""
    try:
        config = await audit_service.get_config(db, guild_id)
        if not config.enabled:
            return
        await audit_service.record_event(
            db,
            config,
            audit_service.LogEvent(
                event_type=event_type,
                actor_id=actor_id,
                actor_name=actor_name,
                target_id=target_id,
                target_name=target_name,
                detail=detail or {},
            ),
        )
    except Exception:
        logger.exception("期限付きロールの監査記録に失敗しました guild=%s event=%s", guild_id, event_type)


def settings_embed(
    settings: temp_service.TempRoleSettings,
    guild: discord.Guild,
    *,
    active_count: int,
    failed_rows: list[temp_service.TempRole] | None = None,
) -> discord.Embed:
    embed = info_embed(
        "期限付きロール設定",
        "付与したロールに期限を付け、期限が来たら Bot が自動で剥離します。"
        "危険な権限・管理ロール・Bot より上のロール・隔離ロールは付与しません。",
    )
    field(embed, "状態", "✅ 有効" if settings.enabled else "⏸️ 無効（既定）", inline=True)
    field(embed, "最大期間", f"{settings.max_days} 日", inline=True)
    field(embed, "有効な期限付きロール", f"{active_count} 件", inline=True)
    if failed_rows:
        lines = [
            f"• {_user_label(guild, row.user_id)} → {_role_label(guild, row.role_id)}"
            f"（{row.attempts} 回失敗: {_clip(row.last_error or '理由不明', 80)}）"
            for row in failed_rows[:AUDIT_LIST_LIMIT]
        ]
        field(embed, "⚠️ 剥離に失敗したまま残っているロール", "\n".join(lines), inline=False)
    field(
        embed,
        "安全上の注意",
        "`@everyone`・外部連携（managed）・Bot の最上位ロール以上・危険な権限"
        "（administrator / manage_guild / manage_roles / ban_members 等）・管理者/除外/隔離ロールは付与しません。"
        "期限切れの剥離に失敗した場合は再試行し、記録を残します。",
        inline=False,
    )
    return embed


class TempRoles(commands.Cog):
    """期限付きロール（付与・取り消し・一覧・期限切れの自動剥離）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._loop_count = 0
        # 付与・取り消し・期限切れ剥離を (ギルド, ユーザー, ロール) 単位で直列化する。
        # Discord API 呼び出しを挟む処理どうしが割り込み、延長した記録を古い処理が閉じるのを防ぐ。
        self._key_locks: dict[tuple[int, int, int], _KeyLock] = {}

    @asynccontextmanager
    async def _role_lock(self, guild_id: int, user_id: int, role_id: int) -> AsyncIterator[None]:
        key = (int(guild_id), int(user_id), int(role_id))
        entry = self._key_locks.get(key)
        if entry is None:
            entry = _KeyLock()
            self._key_locks[key] = entry
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users <= 0 and self._key_locks.get(key) is entry:
                del self._key_locks[key]

    async def cog_load(self) -> None:
        # Cog をリロードしたとき（`on_ready` はもう来ない）も回収ループを再開する。
        if self.bot.is_ready() and not self.expire_loop.is_running():
            self.expire_loop.start()

    async def cog_unload(self) -> None:
        if self.expire_loop.is_running():
            self.expire_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.expire_loop.is_running():
            self.expire_loop.start()

    @tasks.loop(seconds=LOOP_INTERVAL_SECONDS)
    async def expire_loop(self) -> None:
        """20 秒ごとに、期限が来た期限付きロールを剥離する。"""
        try:
            result = await self.process_due()
            if result["revoked"]:
                logger.info("期限付きロールを %s 件剥離しました", result["revoked"])
        except Exception:
            logger.exception("期限付きロールの期限切れ処理に失敗しました")
        self._loop_count += 1
        if self._loop_count % PURGE_EVERY_LOOPS == 0:
            try:
                await temp_service.purge_finished(self.bot.db)
            except Exception:
                logger.exception("期限付きロールの古い記録の掃除に失敗しました")

    @expire_loop.before_loop
    async def before_expire_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def process_due(
        self,
        *,
        now: datetime | None = None,
        guild_lookup=None,
    ) -> dict[str, int]:
        """期限が来た記録を 1 件ずつ剥離する（`cog_load` のループとテストから呼ぶ）。

        戻り値は `{"revoked": 剥離済みの件数, "failed": 失敗を記録した件数}`。
        """
        db = self.bot.db
        moment = now or datetime.now(UTC)
        due = await temp_service.due_roles(db, now=moment, limit=50)
        revoked = 0
        failed = 0
        for row in due:
            guild = (guild_lookup or self.bot.get_guild)(row.guild_id)
            if guild is None:
                await self._fail(db, row, "Bot がこのサーバーに参加していません。", now=moment)
                failed += 1
                continue
            async with self._role_lock(row.guild_id, row.user_id, row.role_id):
                try:
                    if await self._revoke_one(db, guild, row, now=moment):
                        revoked += 1
                except RevokeBlocked as error:
                    await self._fail(db, row, str(error), now=moment)
                    failed += 1
                except discord.NotFound:
                    # メンバーもロールもすでに無い → 剥離は完了しているものとして閉じる。
                    if await temp_service.mark_revoked(db, row.id, now=moment, expected_expires_at=row.expires_at):
                        revoked += 1
                        await self._record_event(
                            db,
                            row.guild_id,
                            event_type="temp_role_revoked",
                            actor_id=self.bot.user.id if self.bot.user is not None else None,
                            actor_name=str(self.bot.user) if self.bot.user is not None else "Moriq",
                            target_id=row.user_id,
                            detail={
                                "summary": "期限切れの期限付きロールを完了しました（対象がすでに退出・削除済み）。",
                                "role": f"`{row.role_id}`",
                            },
                        )
                except discord.Forbidden:
                    await self._fail(
                        db,
                        row,
                        "Bot に「ロールの管理」権限がないか、ロールが Bot の最上位ロール以上です。",
                        now=moment,
                    )
                    failed += 1
                except discord.HTTPException as error:
                    await self._fail(
                        db,
                        row,
                        f"Discord API のエラー（HTTP {getattr(error, 'status', '?')}）",
                        now=moment,
                    )
                    failed += 1
                except Exception as error:  # noqa: BLE001 - 1 件の失敗でループ全体を止めない
                    logger.exception("期限付きロールの剥離で想定外のエラーが発生しました id=%s", row.id)
                    await self._fail(db, row, f"想定外のエラー: {error}", now=moment)
                    failed += 1
        return {"revoked": revoked, "failed": failed}

    async def _revoke_one(
        self,
        db: Database,
        guild: discord.Guild,
        row: temp_service.TempRole,
        *,
        now: datetime,
    ) -> bool:
        """1 件の期限付きロールを剥離する（実際に閉じたときだけ `True`）。

        ロックを持った状態で最新の記録を読み直し、期限が延長されていない・まだ有効な
        記録のときだけ剥離する。閉じる更新も `expires_at` が変わっていない条件付きで行う。
        """
        latest = await temp_service.get_role(db, row.id)
        if latest is None or latest.status != temp_service.STATUS_ACTIVE:
            return False
        expires = temp_service.parse_iso(latest.expires_at)
        if expires is None or expires > now:
            # 待っている間に期限を延長された（付与し直し）・まだ期限が来ていない。
            return False
        me = guild.me
        if me is None or not getattr(me.guild_permissions, "manage_roles", False):
            raise RevokeBlocked("Bot に「ロールの管理」権限がありません。")
        role = guild.get_role(latest.role_id)
        if role is None:
            # ロールが削除されていれば剥離するものは無い。
            return await temp_service.mark_revoked(db, latest.id, now=now, expected_expires_at=latest.expires_at)
        if role.is_default() or role.managed:
            raise RevokeBlocked("このロールは Bot では外せません（@everyone または外部連携のロール）。")
        if role.position >= me.top_role.position:
            raise RevokeBlocked(f"ロールが Bot の最上位ロール（{me.top_role.name}）以上です。")
        member = guild.get_member(latest.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(latest.user_id)
            except discord.NotFound:
                # メンバーが退出済み：ロールはもう付いていないので完了にする。
                return await temp_service.mark_revoked(db, latest.id, now=now, expected_expires_at=latest.expires_at)
        if all(held.id != role.id for held in member.roles):
            # Discord 側で既に手動で外されている。
            return await temp_service.mark_revoked(db, latest.id, now=now, expected_expires_at=latest.expires_at)
        await member.remove_roles(role, reason=REVOKE_REASON)
        if not await temp_service.mark_revoked(db, latest.id, now=now, expected_expires_at=latest.expires_at):
            logger.warning(
                "期限付きロールを剥離しましたが、記録は別の操作で更新されていたため閉じませんでした id=%s",
                latest.id,
            )
            return False
        await self._record_event(
            db,
            latest.guild_id,
            event_type="temp_role_revoked",
            actor_id=self.bot.user.id if self.bot.user is not None else None,
            actor_name=str(self.bot.user) if self.bot.user is not None else "Moriq",
            target_id=latest.user_id,
            target_name=str(member),
            detail={
                "summary": "期限切れの期限付きロールを剥離しました。",
                "role": role.name,
            },
        )
        return True

    async def _fail(
        self,
        db: Database,
        row: temp_service.TempRole,
        error: str,
        *,
        now: datetime,
    ) -> temp_service.TempRole | None:
        """剥離の失敗を記録する（上限に達したら監査ログにも残す）。"""
        updated = await temp_service.record_failure(db, row.id, error, now=now)
        logger.warning(
            "期限付きロールの剥離に失敗しました id=%s guild=%s user=%s role=%s（%s）",
            row.id,
            row.guild_id,
            row.user_id,
            row.role_id,
            error,
        )
        if updated is not None and updated.status == temp_service.STATUS_FAILED:
            await self._record_event(
                db,
                row.guild_id,
                event_type="temp_role_expire_failed",
                actor_id=self.bot.user.id if self.bot.user is not None else None,
                actor_name=str(self.bot.user) if self.bot.user is not None else "Moriq",
                target_id=row.user_id,
                detail={
                    "summary": f"期限付きロールの剥離に {updated.attempts} 回失敗したため、再試行を止めました。",
                    "role": f"`{row.role_id}`",
                    "error": _clip(error, 300),
                },
            )
        return updated

    async def _record_event(
        self,
        db: Database,
        guild_id: int,
        *,
        event_type: str,
        actor_id: int | None,
        actor_name: str | None,
        target_id: int | None = None,
        target_name: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        await record_audit_event(
            db,
            guild_id,
            event_type=event_type,
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=target_id,
            target_name=target_name,
            detail=detail,
        )

    async def _status_embed(self, guild: discord.Guild) -> discord.Embed:
        db = self.bot.db
        settings = await temp_service.get_settings(db, guild.id)
        active_count = await temp_service.count_active(db, guild.id)
        failed_rows = await temp_service.list_failed(db, guild.id)
        return settings_embed(settings, guild, active_count=active_count, failed_rows=failed_rows)

    # ------------------------------------------------------------------ コマンド
    @hybrid_group(
        name="role",
        description="期限付きロール（Temp Role）の付与・剥離・一覧を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def role(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "期限付きロールの使い方",
                "`/role temp status` で設定を確認し、`/role temp toggle state:on` で有効にします（既定 OFF）。\n"
                "`/role temp add メンバー ロール 1d` で期限付きで付与し、期限が来ると Bot が自動で外します。\n"
                "`/role temp remove` で取り消し、`/role temp list` で有効な一覧を確認できます。",
            ),
            mention_author=False,
        )

    @role.group(
        name="temp",
        description="期限付きロール（Temp Role）を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def temp(self, ctx: commands.Context) -> None:
        if not member_has_permission(ctx.author, "manage_guild"):
            await ctx.reply(
                embed=error_embed("確認できません", "設定の確認には「サーバー管理」権限が必要です。"),
                mention_author=False,
            )
            return
        guild = ctx.guild
        assert guild is not None
        await ctx.reply(embed=await self._status_embed(guild), mention_author=False)

    @group_command(temp, name="status", description="期限付きロールの設定と有効件数を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        await ctx.reply(embed=await self._status_embed(guild), mention_author=False)

    @group_command(temp, name="toggle", description="期限付きロールを ON / OFF にします（既定 OFF）。")
    @app_commands.describe(state="on で有効、off で無効（省略時は切り替え）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def toggle(self, ctx: commands.Context, state: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            target = parse_toggle_state(state)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await temp_service.get_settings(self.bot.db, guild.id)
        enabling = (not current.enabled) if target is None else target
        if enabling == current.enabled:
            body = "すでに ON になっています。" if enabling else "すでに OFF になっています。"
            await ctx.reply(embed=info_embed("変更ありません", body), mention_author=False)
            return
        if enabling:
            me = guild.me
            if me is None or not getattr(me.guild_permissions, "manage_roles", False):
                await ctx.reply(
                    embed=error_embed(
                        "有効にできません",
                        "Bot に「ロールの管理」権限がありません。権限を付けてから有効にしてください。",
                    ),
                    mention_author=False,
                )
                return
        try:
            updated = await temp_service.update_settings(
                self.bot.db,
                guild.id,
                enabled=enabling,
                expected_revision=current.revision,
                audit={
                    "actor": str(ctx.author),
                    "action": "roles.settings",
                    "actor_id": ctx.author.id,
                    "detail": {"enabled": enabling},
                },
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "ほかの操作で設定が変わっています。もう一度確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        summary = "期限付きロールを有効にしました。" if updated.enabled else "期限付きロールを無効にしました。"
        await record_audit_event(
            self.bot.db,
            guild.id,
            event_type="temp_role_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={"summary": summary, "changes": [summary]},
        )
        await ctx.reply(embed=success_embed("設定を変更しました", summary), mention_author=False)

    @group_command(temp, name="maxdays", description="付与できる最大期間（1〜365 日）を設定します。")
    @app_commands.describe(days="最大期間（1〜365 の整数・日）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def maxdays(self, ctx: commands.Context, days: int) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            value = temp_service.validate_max_days(days)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await temp_service.get_settings(self.bot.db, guild.id)
        if value == current.max_days:
            await ctx.reply(embed=info_embed("変更ありません", f"すでに {value} 日です。"), mention_author=False)
            return
        try:
            await temp_service.update_settings(
                self.bot.db,
                guild.id,
                max_days=value,
                expected_revision=current.revision,
                audit={
                    "actor": str(ctx.author),
                    "action": "roles.settings",
                    "actor_id": ctx.author.id,
                    "detail": {"max_days": value},
                },
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "ほかの操作で設定が変わっています。もう一度確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        summary = f"最大期間を {current.max_days} 日 → {value} 日に変更しました（次回の付与から適用されます）。"
        await record_audit_event(
            self.bot.db,
            guild.id,
            event_type="temp_role_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={"summary": summary, "changes": [summary]},
        )
        await ctx.reply(embed=success_embed("設定を変更しました", summary), mention_author=False)

    @group_command(
        temp,
        name="add",
        description="メンバーに期限付きでロールを付与します（期限が来たら自動で剥離します）。",
    )
    @app_commands.describe(
        member="ロールを付与するメンバー",
        role="期限付きで付与するロール",
        duration="期間（例: 30m / 2h / 3d / 1d12h。1 分〜最大期間）",
        reason="理由（任意・監査ログに残します）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def add(
        self,
        ctx: commands.Context,
        member: discord.Member,
        role: discord.Role,
        duration: str,
        reason: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        db = self.bot.db
        settings = await temp_service.get_settings(db, guild.id)
        if not settings.enabled:
            await ctx.reply(
                embed=error_embed(
                    "期限付きロールは OFF です",
                    "先に `/role temp toggle state:on` で有効にしてください（既定 OFF）。",
                ),
                mention_author=False,
            )
            return
        actor = await resolve_member(guild, ctx.author)
        if actor is None or not member_has_permission(actor, "manage_roles"):
            await ctx.reply(
                embed=error_embed("付与できません", "「ロールの管理」権限がなくなったため実行できません。"),
                mention_author=False,
            )
            return
        if member.bot:
            await ctx.reply(
                embed=error_embed("付与できません", "Bot に期限付きロールは付与できません。"), mention_author=False
            )
            return
        if problem := target_hierarchy_problem(guild, actor, member):
            await ctx.reply(embed=error_embed("付与できません", problem), mention_author=False)
            return
        fresh_role = guild.get_role(role.id)
        if fresh_role is None:
            await ctx.reply(
                embed=error_embed("付与できません", "ロールが見つかりません（削除された可能性があります）。"),
                mention_author=False,
            )
            return
        try:
            guild_settings = await get_guild_settings(db, guild.id)
        except Exception:
            logger.exception("ギルド設定を取得できないため期限付きロールを付与しません guild=%s", guild.id)
            await ctx.reply(
                embed=error_embed("付与できません", "ギルド設定を読み込めませんでした。もう一度お試しください。"),
                mention_author=False,
            )
            return
        if problem := grant_problem(guild, fresh_role, actor, guild_settings):
            await ctx.reply(
                embed=error_embed("付与できません", f"{fresh_role.mention}: {problem}"), mention_author=False
            )
            return
        try:
            seconds = temp_service.parse_duration(duration, max_days=settings.max_days)
        except ValueError as error:
            await ctx.reply(embed=error_embed("期間を確認してください", str(error)), mention_author=False)
            return
        # 同じ (ギルド, ユーザー, ロール) の付与・取り消し・期限切れ剥離と直列化する
        # （延長した記録を、古い期限切れ処理が閉じてしまうのを防ぐ）。
        async with self._role_lock(guild.id, member.id, fresh_role.id):
            existing = await temp_service.get_active(db, guild.id, member.id, fresh_role.id)
            failed = await temp_service.get_latest_failed(db, guild.id, member.id, fresh_role.id)
            already_has_role = any(held.id == fresh_role.id for held in member.roles)
            if existing is None and failed is None and already_has_role:
                await ctx.reply(
                    embed=error_embed(
                        "付与できません",
                        f"{member.mention} はすでに {fresh_role.mention} を持っています（期限付きロールとして登録されていません）。\n"
                        "期限付きにする場合は、いったんロールを外してから付与してください。",
                    ),
                    mention_author=False,
                )
                return
            new_record = existing is None and failed is None
            try:
                row = await temp_service.grant(
                    db,
                    guild_id=guild.id,
                    user_id=member.id,
                    role_id=fresh_role.id,
                    granted_by=ctx.author.id,
                    duration_seconds=seconds,
                )
            except ValueError as error:
                await ctx.reply(embed=error_embed("付与できません", str(error)), mention_author=False)
                return
            reason_text = f"{GRANT_REASON}（{duration_service.format_duration(seconds)}・実行者: {ctx.author}）"
            if reason:
                reason_text += f": {reason[:200]}"
            if not already_has_role:
                try:
                    await member.add_roles(fresh_role, reason=reason_text[:512])
                except discord.HTTPException:
                    logger.exception(
                        "期限付きロールの付与に失敗しました guild=%s user=%s role=%s",
                        guild.id,
                        member.id,
                        fresh_role.id,
                    )
                    has_role = await _member_has_role(guild, member, fresh_role.id)
                    if new_record and has_role is False:
                        # 実際には付いていないと確認できたときだけ、新しく作った記録を閉じる。
                        await temp_service.mark_revoked(db, row.id)
                    # 付与されていた可能性がある・既存の記録を延長したときは有効のまま残す
                    # （期限が来たら Discord の最新状態を見て剥離・完了する）。
                    await ctx.reply(
                        embed=error_embed(
                            "付与できません",
                            "ロールを付与できませんでした（Bot の権限やロールの位置を確認してください）。"
                            if has_role is False
                            else "ロールを付与したか確認できませんでした。期限が来たら自動で確認し、"
                            "付いていれば剥離します。`/role temp list` で状態を確認できます。",
                        ),
                        mention_author=False,
                    )
                    return
        embed = success_embed(
            "期限付きロールを付与しました",
            f"{member.mention} に {fresh_role.mention} を付けました。\n期限: {_expiry_text(row.expires_at)}",
        )
        if reason:
            field(embed, "理由", _clip(reason, 500), inline=False)
        await ctx.reply(embed=embed, mention_author=False)
        await record_audit_event(
            db,
            guild.id,
            event_type="temp_role_granted",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=member.id,
            target_name=str(member),
            detail={
                "summary": f"{fresh_role.name} を期限付きで付与しました。",
                "role": fresh_role.name,
                "duration": duration_service.format_duration(seconds),
                "reason": reason or "",
            },
        )

    @group_command(temp, name="remove", description="期限付きロールを今すぐ取り消して剥離します。")
    @app_commands.describe(member="取り消すメンバー", role="取り消すロール")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def remove(self, ctx: commands.Context, member: discord.Member, role: discord.Role) -> None:
        guild = ctx.guild
        assert guild is not None
        db = self.bot.db
        actor = await resolve_member(guild, ctx.author)
        if actor is None or not member_has_permission(actor, "manage_roles"):
            await ctx.reply(
                embed=error_embed("取り消せません", "「ロールの管理」権限がなくなったため実行できません。"),
                mention_author=False,
            )
            return
        async with self._role_lock(guild.id, member.id, role.id):
            record = await temp_service.get_active(db, guild.id, member.id, role.id)
            if record is None:
                # 剥離に失敗したまま残っている記録も、手動なら片付けられる。
                record = await temp_service.get_latest_failed(db, guild.id, member.id, role.id)
            if record is None:
                await ctx.reply(
                    embed=error_embed(
                        "取り消せません", "このメンバー・このロールの有効な期限付きロールは登録されていません。"
                    ),
                    mention_author=False,
                )
                return
            if problem := target_hierarchy_problem(guild, actor, member):
                await ctx.reply(embed=error_embed("取り消せません", problem), mention_author=False)
                return
            fresh_role = guild.get_role(role.id)
            if fresh_role is not None and any(held.id == fresh_role.id for held in member.roles):
                # 剥離も実行者・Bot の階層を確認する（危険な権限になったロールは外せる）。
                problem = role_assign_problem(guild, fresh_role, actor=actor, allow_dangerous=True)
                if problem:
                    await ctx.reply(
                        embed=error_embed("取り消せません", public_problem(problem)),
                        mention_author=False,
                    )
                    return
                try:
                    await member.remove_roles(fresh_role, reason=MANUAL_REVOKE_REASON)
                except discord.HTTPException:
                    logger.exception(
                        "期限付きロールの取り消しに失敗しました guild=%s user=%s role=%s",
                        guild.id,
                        member.id,
                        fresh_role.id,
                    )
                    await ctx.reply(
                        embed=error_embed(
                            "取り消せません",
                            "ロールを外せませんでした（Bot の権限やロールの位置を確認してください）。"
                            "記録は残っているため、期限が来たら自動で剥離を再試行します。",
                        ),
                        mention_author=False,
                    )
                    return
            if not await temp_service.mark_revoked(db, record.id, allow_failed=True):
                await ctx.reply(
                    embed=error_embed(
                        "取り消せません",
                        "記録がほかの操作で更新されました。`/role temp list` で状態を確認してください。",
                    ),
                    mention_author=False,
                )
                return
        await ctx.reply(
            embed=success_embed(
                "期限付きロールを取り消しました",
                f"{member.mention} から {role.mention} を外しました。",
            ),
            mention_author=False,
        )
        await record_audit_event(
            db,
            guild.id,
            event_type="temp_role_revoked",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            target_id=member.id,
            target_name=str(member),
            detail={"summary": f"{role.name} の期限付きロールを取り消しました。", "role": role.name},
        )

    @group_command(temp, name="list", description="有効な期限付きロールの一覧を表示します。")
    @app_commands.describe(member="このメンバーの期限付きロールだけを表示（省略するとサーバー全体）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    async def list_roles(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        rows = await temp_service.list_active(
            self.bot.db, guild.id, user_id=member.id if member is not None else None, limit=25
        )
        title = "期限付きロール一覧" + (f" — {member.display_name}" if member is not None else "")
        embed = info_embed(title, f"有効な期限付きロール: {len(rows)} 件（期限が近い順・最大 25 件）")
        if rows:
            lines = [
                f"• {_user_label(guild, row.user_id)} → {_role_label(guild, row.role_id)} ・ 期限 "
                f"{_expiry_text(row.expires_at)}（実行者: <@{row.granted_by}>）"
                for row in rows
            ]
            embed.add_field(name="一覧", value=_clip("\n".join(lines), 1024), inline=False)
        else:
            embed.add_field(name="一覧", value="有効な期限付きロールはありません。", inline=False)
        failed_rows = await temp_service.list_failed(self.bot.db, guild.id)
        if failed_rows:
            embed.add_field(
                name=f"⚠️ 剥離に失敗したまま残っているもの（{len(failed_rows)} 件）",
                value=_clip(
                    "\n".join(
                        f"• {_user_label(guild, row.user_id)} → {_role_label(guild, row.role_id)}"
                        f"（{row.attempts} 回失敗: {_clip(row.last_error or '理由不明', 80)}）"
                        for row in failed_rows[:AUDIT_LIST_LIMIT]
                    ),
                    1024,
                ),
                inline=False,
            )
        await ctx.reply(embed=embed, mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(TempRoles(bot))
