"""スティッキーロール（`/stickyroles`）— 退出→再参加時に許可されたロールを自動復元する。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。退出したメンバーのロールのうち、
ギルドが許可したロール（`selected` は対象ロールだけ、`all_safe` は除外ロールを除く安全な
ロールすべて）を保存し、再参加時に Bot が付与できるものだけを復元する。

**安全側の原則（復元の直前に毎回再検証する）**:
- `@everyone`・外部連携（`managed`）・Bot の最上位ロール以上・危険な権限
  （`administrator` / `manage_guild` / `manage_roles` / `ban_members` 等）・チャンネル権限の
  上書きが危険なロール・予約ロール（管理者/Mod・除外・隔離）は、設定に入っていても
  絶対に復元しない。
- 隔離ロールを持っている・タイムアウト中のメンバーは退出時に保存しない
  （退出→再参加で処置を逃れる経路を塞ぐ）。
- 権限不足（`Forbidden`）・HTTP エラー・削除済みロールでも再参加処理を落とさず、
  警告ログと監査ログに理由を残す。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    channel_overwrite_entries,
    ensure_action,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    member_has_permission,
    parse_role_ids,
    parse_toggle_state,
    personal_reply,
    reserved_role_problem,
    role_assign_problem,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import logging as audit_service
from services import sticky_roles as sticky_service
from services.database import Database
from services.guild_settings import GuildSettings
from services.guild_settings import get_settings as get_guild_settings
from services.revision import RevisionConflict, current_revision

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

RESTORE_REASON = "スティッキーロール（再参加時の自動復元）"
MANUAL_RESTORE_REASON = "スティッキーロール（手動復元）"
AUDIT_LIST_LIMIT = 10


def role_label(guild: discord.Guild, role_id: int) -> str:
    """ロール ID を表示用にする（一覧に無ければ ID）。"""
    role = guild.get_role(role_id)
    return role.mention if role is not None else f"`{role_id}`"


def restore_block_problem(
    guild: discord.Guild,
    role: discord.Role,
    guild_settings: GuildSettings | None,
    *,
    channel_entries: dict[int, dict[int, tuple[int, bool]]] | None = None,
) -> str | None:
    """そのロールをスティッキーロールとして復元してはいけない理由（`None` なら安全）。

    既存のロール付与検証（`role_assign_problem`）で `@everyone`・`managed`・Bot の
    最上位ロール以上・危険な権限・チャンネル権限の上書きを確認し、加えて予約ロール
    （管理者/Mod・除外・隔離）を拒否する。`channel_entries` を渡すと上書きの計算を
    共有できる（複数ロールを続けて検証するとき）。
    """
    if guild_settings is not None and (problem := reserved_role_problem(role, guild_settings)):
        return problem
    return role_assign_problem(guild, role, actor=None, allow_dangerous=False, channel_entries=channel_entries)


def build_restore_plan(
    guild: discord.Guild,
    saved_role_ids: list[int],
    settings: sticky_service.StickyRoleSettings,
    guild_settings: GuildSettings | None,
) -> tuple[list[discord.Role], list[tuple[str, str]]]:
    """保存済みロールから、復元するロールと、スキップする（名前, 理由）を返す。

    除外ロール・指定モードの対象外は静かにスキップする（設定どおりなので監査には出さない）。
    削除済み・安全でない・ギルド設定を確認できないロールは理由つきで返す。
    """
    excluded = set(settings.excluded_role_ids)
    allowed = set(settings.role_ids)
    candidate_ids: list[int] = []
    for role_id in saved_role_ids:
        if role_id in excluded:
            continue
        if settings.mode != sticky_service.MODE_ALL_SAFE and role_id not in allowed:
            continue
        candidate_ids.append(role_id)
    eligible: set[int] = set()
    blocked: list[tuple[str, str]] = []
    channel_entries = channel_overwrite_entries(guild)
    for role_id in candidate_ids:
        role = guild.get_role(role_id)
        if role is None:
            blocked.append((f"ID {role_id}", "ロールが削除されたため復元できません。"))
            continue
        if guild_settings is None:
            blocked.append((role.name, "ギルド設定を確認できないため復元しません。"))
            continue
        if problem := restore_block_problem(guild, role, guild_settings, channel_entries=channel_entries):
            blocked.append((role.name, problem.replace("\n", " ")))
            continue
        eligible.add(role_id)
    chosen_ids = sticky_service.select_role_ids(candidate_ids, settings, eligible_role_ids=eligible)
    roles = [role for role_id in chosen_ids if (role := guild.get_role(role_id)) is not None]
    return roles, blocked


def role_warnings(
    guild: discord.Guild,
    settings: sticky_service.StickyRoleSettings,
    guild_settings: GuildSettings | None,
) -> list[str]:
    """設定された対象ロールのうち、いま復元できないもの（設定画面に出す）。"""
    warnings: list[str] = []
    channel_entries = channel_overwrite_entries(guild)
    for role_id in settings.role_ids:
        role = guild.get_role(role_id)
        if role is None:
            warnings.append(f"• ロール `{role_id}` は削除されています。")
            continue
        if problem := restore_block_problem(guild, role, guild_settings, channel_entries=channel_entries):
            warnings.append(f"• {role.mention}: {problem.splitlines()[0]}")
    return warnings


def settings_embed(
    settings: sticky_service.StickyRoleSettings,
    guild: discord.Guild,
    *,
    snapshot_count: int | None = None,
    guild_settings: GuildSettings | None = None,
) -> discord.Embed:
    embed = info_embed(
        "スティッキーロール設定",
        "退出→再参加したメンバーに、許可されたロールを自動で復元します。"
        "危険な権限・管理ロール・Bot より上のロール・隔離ロールは復元しません。",
    )
    field(embed, "状態", "✅ 有効" if settings.enabled else "⏸️ 無効（既定）", inline=True)
    field(embed, "対象モード", sticky_service.MODE_LABELS.get(settings.mode, settings.mode), inline=True)
    field(embed, "保持日数", f"{settings.retention_days} 日", inline=True)
    field(
        embed,
        "対象ロール（指定モード）",
        " ".join(role_label(guild, role_id) for role_id in settings.role_ids) or "未設定",
        inline=False,
    )
    field(
        embed,
        "除外ロール",
        " ".join(role_label(guild, role_id) for role_id in settings.excluded_role_ids) or "なし",
        inline=False,
    )
    if snapshot_count is not None:
        field(embed, "保存中の記録", f"{snapshot_count} 人分", inline=True)
    warnings = role_warnings(guild, settings, guild_settings)
    if warnings:
        field(embed, "⚠️ 復元できないロール", "\n".join(warnings[:AUDIT_LIST_LIMIT]), inline=False)
    field(
        embed,
        "安全上の注意",
        "`@everyone`・外部連携（managed）・Bot の最上位ロール以上・危険な権限"
        "（administrator / manage_guild / manage_roles / ban_members 等）・管理者/除外/隔離ロールは"
        "復元しません。隔離ロールを持っている・タイムアウト中のメンバーは退出時に保存しません。",
        inline=False,
    )
    return embed


def _moderation_active(member: discord.Member, guild_settings: GuildSettings) -> bool:
    """隔離ロールを持っている・タイムアウト中か（退出→再参加で処置を逃れさせない）。"""
    quarantine = guild_settings.quarantine_role_id
    if quarantine is not None and any(role.id == quarantine for role in member.roles):
        return True
    until = getattr(member, "timed_out_until", None)
    if isinstance(until, datetime):
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if until > datetime.now(UTC):
            return True
    return False


async def enable_block_problem(
    db: Database,
    guild: discord.Guild,
    actor: discord.abc.User | discord.Member,
    settings: sticky_service.StickyRoleSettings,
) -> str | None:
    """スティッキーロールを ON にしてよいか（実行者・Bot の権限と対象ロールの検証）。"""
    if not member_has_permission(actor, "manage_roles"):
        return "スティッキーロールを有効にするには、あなたに「ロールの管理」権限が必要です。"
    me = guild.me
    if me is None or not getattr(me.guild_permissions, "manage_roles", False):
        return "Bot に「ロールの管理」権限がありません。権限を付けてから有効にしてください。"
    if settings.mode != sticky_service.MODE_SELECTED or not settings.role_ids:
        return None
    try:
        guild_settings = await get_guild_settings(db, guild.id)
    except Exception:
        logger.exception("ギルド設定を取得できないため、スティッキーロールを有効にできません guild=%s", guild.id)
        return "ギルド設定を読み込めなかったため、有効にできません。もう一度お試しください。"
    channel_entries = channel_overwrite_entries(guild)
    for role_id in settings.role_ids:
        role = guild.get_role(role_id)
        if role is None:
            continue
        if problem := reserved_role_problem(role, guild_settings):
            return f"{role.mention} は{problem}"
        if role_assign_problem(guild, role, actor=actor, allow_dangerous=False, channel_entries=channel_entries):
            # 詳細には実行者が見られない非公開チャンネルの名前が含まれ得るため、種類だけを伝える。
            return (
                f"{role.mention} はあなたでは付与できない設定です"
                "（危険な権限・非公開チャンネルの閲覧・ロールの位置を確認してください）。"
            )
    return None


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
        logger.exception("スティッキーロールの監査記録に失敗しました guild=%s event=%s", guild_id, event_type)


class StickyRolesView(discord.ui.View):
    """スティッキーロール設定パネルの永続 View（`cog_load()` で登録する）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        toggle: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="ON / OFF",
            style=discord.ButtonStyle.secondary,
            emoji="🔁",
            custom_id="stickyroles:toggle",
            row=0,
        )
        toggle.callback = self.toggle_enabled  # type: ignore[method-assign]
        self.add_item(toggle)

    async def toggle_enabled(self, interaction: discord.Interaction) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="設定の変更"):
            return
        if interaction.guild is None:
            return
        db: Database = interaction.client.db  # type: ignore[attr-defined]
        guild = interaction.guild
        current = await sticky_service.get_settings(db, guild.id)
        target = not current.enabled
        if target:
            problem = await enable_block_problem(db, guild, interaction.user, current)
            if problem:
                await interaction.response.send_message(embed=error_embed("有効にできません", problem), ephemeral=True)
                return
        try:
            updated = await sticky_service.update_settings(
                db, guild.id, enabled=target, expected_revision=current_revision(current.updated_at)
            )
        except RevisionConflict:
            await interaction.response.send_message(
                embed=warning_embed(
                    "設定が変わりました",
                    "ほかの操作で設定が変わっています。パネルをもう一度開いてから操作してください。",
                ),
                ephemeral=True,
            )
            return
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("変更できません", str(error)), ephemeral=True)
            return
        count = await sticky_service.count_snapshots(db, guild.id)
        guild_settings: GuildSettings | None = None
        try:
            guild_settings = await get_guild_settings(db, guild.id)
        except Exception:
            logger.exception("ギルド設定を読めませんでした guild=%s", guild.id)
        await interaction.response.edit_message(
            embed=settings_embed(updated, guild, snapshot_count=count, guild_settings=guild_settings),
            view=StickyRolesView(),
        )
        summary = "スティッキーロールを有効にしました。" if updated.enabled else "スティッキーロールを無効にしました。"
        await interaction.followup.send(embed=success_embed("設定を変更しました", summary), ephemeral=True)
        await record_audit_event(
            db,
            guild.id,
            event_type="sticky_role_admin_action",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            detail={"summary": summary, "changes": [summary]},
        )


class StickyRoles(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(StickyRolesView())
        # Cog をリロードしたとき（`on_ready` はもう来ない）も定期掃除を再開する。
        if self.bot.is_ready() and not self.cleanup_loop.is_running():
            self.cleanup_loop.start()

    async def cog_unload(self) -> None:
        if self.cleanup_loop.is_running():
            self.cleanup_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.cleanup_loop.is_running():
            self.cleanup_loop.start()

    @tasks.loop(hours=1)
    async def cleanup_loop(self) -> None:
        """保持期限を過ぎた退出記録を掃除する（起動後 1 時間ごと）。"""
        try:
            deleted = await sticky_service.purge_expired(self.bot.db)
            if deleted:
                logger.info("期限切れのスティッキーロール保存を %s 件削除しました", deleted)
        except Exception:
            logger.exception("スティッキーロールの期限切れ掃除に失敗しました")

    @cleanup_loop.before_loop
    async def before_cleanup_loop(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ イベント
    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """退出したメンバーのロールを保存する（許可・安全なロールだけ）。"""
        try:
            if member.bot:
                return
            guild = member.guild
            settings = await sticky_service.get_settings(self.bot.db, guild.id)
            if not settings.enabled:
                return
            try:
                guild_settings = await get_guild_settings(self.bot.db, guild.id)
            except Exception:
                logger.exception("ギルド設定を取得できないため、スティッキーロールを保存しません guild=%s", guild.id)
                return
            if _moderation_active(member, guild_settings):
                logger.info(
                    "隔離中またはタイムアウト中のため、スティッキーロールを保存しません guild=%s user=%s",
                    guild.id,
                    member.id,
                )
                return
            excluded = set(settings.excluded_role_ids)
            allowed = set(settings.role_ids)
            candidates = [
                role
                for role in member.roles
                if role.id not in excluded and (settings.mode == sticky_service.MODE_ALL_SAFE or role.id in allowed)
            ]
            if not candidates:
                return
            channel_entries = channel_overwrite_entries(guild)
            role_ids: list[int] = []
            for role in candidates:
                if restore_block_problem(guild, role, guild_settings, channel_entries=channel_entries) is not None:
                    continue
                role_ids.append(role.id)
            if not role_ids:
                return
            await sticky_service.save_snapshot(
                self.bot.db,
                guild.id,
                member.id,
                role_ids,
                retention_days=settings.retention_days,
            )
        except Exception:
            logger.exception("スティッキーロールの保存に失敗しました user=%s", getattr(member, "id", "?"))

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """再参加したメンバーへ保存済みのロールを復元する。"""
        try:
            if member.bot:
                return
            guild = member.guild
            snapshot = await sticky_service.take_snapshot(self.bot.db, guild.id, member.id)
            if snapshot is None:
                return
            settings = await sticky_service.get_settings(self.bot.db, guild.id)
            if not settings.enabled:
                logger.info("スティッキーロールが OFF のため復元しません guild=%s user=%s", guild.id, member.id)
                return
            guild_settings: GuildSettings | None
            try:
                guild_settings = await get_guild_settings(self.bot.db, guild.id)
            except Exception:
                logger.exception("ギルド設定を取得できないため、スティッキーロールを復元しません guild=%s", guild.id)
                guild_settings = None
            restored, blocked, failed = await self._apply_snapshot(
                guild, member, snapshot, settings, guild_settings, reason=RESTORE_REASON
            )
            for name, reason in blocked[:AUDIT_LIST_LIMIT]:
                logger.warning(
                    "スティッキーロールをスキップしました: guild=%s user=%s role=%s（%s）",
                    guild.id,
                    member.id,
                    name,
                    reason,
                )
            for name, reason in failed[:AUDIT_LIST_LIMIT]:
                logger.warning(
                    "スティッキーロールの付与に失敗しました: guild=%s user=%s role=%s（%s）",
                    guild.id,
                    member.id,
                    name,
                    reason,
                )
            await self._record_restore(
                guild.id,
                actor=None,
                target=member,
                restored=restored,
                blocked=blocked,
                failed=failed,
                settings=settings,
                manual=False,
            )
        except Exception:
            logger.exception("スティッキーロールの復元に失敗しました user=%s", getattr(member, "id", "?"))

    async def _apply_snapshot(
        self,
        guild: discord.Guild,
        member: discord.Member,
        snapshot: sticky_service.StickyRoleSnapshot,
        settings: sticky_service.StickyRoleSettings,
        guild_settings: GuildSettings | None,
        *,
        reason: str,
    ) -> tuple[list[discord.Role], list[tuple[str, str]], list[tuple[str, str]]]:
        """スナップショットのロールを 1 件ずつ付与する（失敗しても止めない）。"""
        roles, blocked = build_restore_plan(guild, snapshot.role_ids, settings, guild_settings)
        held = {role.id for role in member.roles}
        restored: list[discord.Role] = []
        failed: list[tuple[str, str]] = []
        for role in roles:
            if role.id in held:
                continue
            try:
                await member.add_roles(role, reason=reason)
                restored.append(role)
            except discord.Forbidden:
                failed.append((role.name, "Bot に「ロールの管理」権限がないか、ロールが Bot の最上位ロール以上です。"))
            except discord.HTTPException as error:
                failed.append((role.name, f"Discord API のエラー（HTTP {getattr(error, 'status', '?')}）"))
        return restored, blocked, failed

    async def _record_restore(
        self,
        guild_id: int,
        *,
        actor: discord.abc.User | None,
        target: discord.Member,
        restored: list[discord.Role],
        blocked: list[tuple[str, str]],
        failed: list[tuple[str, str]],
        settings: sticky_service.StickyRoleSettings,
        manual: bool,
    ) -> None:
        """復元の結果（成功・スキップ・失敗理由）を詳細監査ログへ残す。"""
        if not restored and not blocked and not failed:
            return
        if restored:
            result_text = f"{len(restored)} 件を復元しました。"
            if blocked or failed:
                result_text += f"（スキップ/失敗 {len(blocked) + len(failed)} 件）"
        elif failed:
            result_text = "復元に失敗しました。"
        else:
            result_text = "復元できるロールがありませんでした。"
        detail: dict[str, Any] = {
            "result": result_text,
            "mode": sticky_service.MODE_LABELS.get(settings.mode, settings.mode),
        }
        if restored:
            detail["roles_added"] = [role.name for role in restored]
        if blocked:
            detail["skipped_roles"] = [f"{name}: {reason}" for name, reason in blocked[:AUDIT_LIST_LIMIT]]
        if failed:
            detail["failed_roles"] = [f"{name}: {reason}" for name, reason in failed[:AUDIT_LIST_LIMIT]]
        if manual:
            detail["notice"] = "手動復元（/stickyroles restore）"
        if actor is not None:
            actor_id: int | None = actor.id
            actor_name: str | None = str(actor)
        else:
            bot_user = self.bot.user
            actor_id = bot_user.id if bot_user is not None else None
            actor_name = str(bot_user) if bot_user is not None else "Moriq"
        await self._record_event(
            guild_id,
            event_type="sticky_role_restore",
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=target.id,
            target_name=str(target),
            detail=detail,
        )

    async def _record_event(
        self,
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
            self.bot.db,
            guild_id,
            event_type=event_type,
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=target_id,
            target_name=target_name,
            detail=detail,
        )

    # ------------------------------------------------------------------ コマンド
    async def _panel_embeds(self, guild: discord.Guild) -> tuple[sticky_service.StickyRoleSettings, discord.Embed]:
        settings = await sticky_service.get_settings(self.bot.db, guild.id)
        count = await sticky_service.count_snapshots(self.bot.db, guild.id)
        guild_settings: GuildSettings | None = None
        try:
            guild_settings = await get_guild_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("ギルド設定を読めませんでした guild=%s", guild.id)
        return settings, settings_embed(settings, guild, snapshot_count=count, guild_settings=guild_settings)

    async def _record_admin_action(
        self,
        guild: discord.Guild,
        actor: discord.abc.User | discord.Member,
        *,
        summary: str,
        changes: list[str] | None = None,
    ) -> None:
        await self._record_event(
            guild.id,
            event_type="sticky_role_admin_action",
            actor_id=actor.id,
            actor_name=str(actor),
            detail={"summary": summary, "changes": changes or [summary]},
        )

    @hybrid_group(
        name="stickyroles",
        description="退出→再参加時にロールを自動で復元する「スティッキーロール」を設定します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def stickyroles(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        _settings, embed = await self._panel_embeds(guild)
        await personal_reply(ctx, embed=embed, view=StickyRolesView(), mention_author=False)

    @group_command(stickyroles, name="status", description="スティッキーロールの設定と保存件数を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def status(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        _settings, embed = await self._panel_embeds(guild)
        await personal_reply(ctx, embed=embed, view=StickyRolesView(), mention_author=False)

    @group_command(stickyroles, name="toggle", description="スティッキーロールを ON / OFF にします。")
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
        current = await sticky_service.get_settings(self.bot.db, guild.id)
        enabling = (not current.enabled) if target is None else target
        if enabling == current.enabled:
            body = "すでに ON になっています。" if enabling else "すでに OFF になっています。"
            await ctx.reply(embed=info_embed("変更ありません", body), mention_author=False)
            return
        if enabling:
            problem = await enable_block_problem(self.bot.db, guild, ctx.author, current)
            if problem is not None:
                await ctx.reply(embed=error_embed("有効にできません", problem), mention_author=False)
                return
        try:
            updated = await sticky_service.update_settings(
                self.bot.db,
                guild.id,
                enabled=enabling,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました",
                    "ほかの操作で設定が変わっています。もう一度 `/stickyroles status` で確認してから操作してください。",
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        summary = "スティッキーロールを有効にしました。" if updated.enabled else "スティッキーロールを無効にしました。"
        await self._record_admin_action(guild, ctx.author, summary=summary)
        await ctx.reply(embed=success_embed("設定を変更しました", summary), mention_author=False)

    @group_command(
        stickyroles,
        name="mode",
        description="復元するロールの選び方（指定したロールだけ／安全なロールすべて）を設定します。",
    )
    @app_commands.describe(mode="selected=指定したロールだけ / all_safe=安全なロールすべて（除外ロールは除く）")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="指定したロールだけ (selected)", value=sticky_service.MODE_SELECTED),
            app_commands.Choice(name="安全なロールすべて (all_safe)", value=sticky_service.MODE_ALL_SAFE),
        ]
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def mode(self, ctx: commands.Context, mode: str) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            new_mode = sticky_service.validate_mode(mode)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await sticky_service.get_settings(self.bot.db, guild.id)
        if new_mode == current.mode:
            await ctx.reply(embed=info_embed("変更ありません", "すでにそのモードです。"), mention_author=False)
            return
        if current.enabled and new_mode == sticky_service.MODE_ALL_SAFE:
            if not member_has_permission(ctx.author, "manage_roles"):
                await ctx.reply(
                    embed=error_embed(
                        "変更できません",
                        "有効のまま「安全なロールすべて」へ切り替えるには、あなたに「ロールの管理」権限が必要です。",
                    ),
                    mention_author=False,
                )
                return
            me = guild.me
            if me is None or not me.guild_permissions.manage_roles:
                await ctx.reply(
                    embed=error_embed("変更できません", "Bot に「ロールの管理」権限がありません。"),
                    mention_author=False,
                )
                return
        try:
            await sticky_service.update_settings(
                self.bot.db, guild.id, mode=new_mode, expected_revision=current_revision(current.updated_at)
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/stickyroles status` で確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        label = sticky_service.MODE_LABELS.get(new_mode, new_mode)
        summary = f"対象モードを「{label}」に変更しました。"
        await self._record_admin_action(guild, ctx.author, summary=summary)
        await ctx.reply(embed=success_embed("設定を変更しました", summary), mention_author=False)

    @group_command(stickyroles, name="allow", description="復元を許可するロールを設定します（空にすると解除）。")
    @app_commands.describe(roles="ロールのメンション・ID・名前（カンマかスペース区切り。空で解除）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def allow(self, ctx: commands.Context, roles: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        text = (roles or "").strip()
        found: list[discord.Role] = []
        if text:
            found, missing = parse_role_ids(text, guild)
            if missing:
                await ctx.reply(
                    embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                    mention_author=False,
                )
                return
            if not found:
                await ctx.reply(
                    embed=error_embed("対象ロールを設定できません", "ロールを 1 つ以上指定してください。"),
                    mention_author=False,
                )
                return
            if not member_has_permission(ctx.author, "manage_roles"):
                await ctx.reply(
                    embed=error_embed(
                        "対象ロールを設定できません",
                        "対象ロールを設定するには、あなたに「ロールの管理」権限が必要です。",
                    ),
                    mention_author=False,
                )
                return
            me = guild.me
            if me is None or not me.guild_permissions.manage_roles:
                await ctx.reply(
                    embed=error_embed(
                        "対象ロールを設定できません",
                        "Bot に「ロールの管理」権限がありません。権限を付けてから設定してください。",
                    ),
                    mention_author=False,
                )
                return
            try:
                guild_settings = await get_guild_settings(self.bot.db, guild.id)
            except Exception:
                logger.exception("ギルド設定を読めませんでした guild=%s", guild.id)
                await ctx.reply(
                    embed=error_embed("設定できません", "ギルド設定を読み込めませんでした。もう一度お試しください。"),
                    mention_author=False,
                )
                return
            blocked: list[str] = []
            for role in found:
                if (problem := reserved_role_problem(role, guild_settings)) is not None:
                    blocked.append(f"• {role.name}: {problem}")
                    continue
                if (problem := role_assign_problem(guild, role, actor=ctx.author, allow_dangerous=False)) is not None:
                    blocked.append(f"• {problem.replace(chr(10), ' ')}")
            if blocked:
                await ctx.reply(
                    embed=error_embed(
                        "対象ロールにできないロールがあります",
                        "次のロールは対象にできません（@everyone・外部連携・Bot より上・危険な権限・予約ロール）。\n"
                        + "\n".join(blocked[:AUDIT_LIST_LIMIT]),
                    ),
                    mention_author=False,
                )
                return
        new_ids = [role.id for role in found]
        current = await sticky_service.get_settings(self.bot.db, guild.id)
        if sorted(new_ids) == sorted(current.role_ids):
            await ctx.reply(embed=info_embed("変更ありません", "すでに同じ対象ロールです。"), mention_author=False)
            return
        try:
            await sticky_service.update_settings(
                self.bot.db,
                guild.id,
                role_ids=new_ids,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/stickyroles status` で確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定できません", str(error)), mention_author=False)
            return
        summary = (
            "対象ロールを設定: " + " ".join(role_label(guild, role_id) for role_id in new_ids)
            if new_ids
            else "対象ロールを解除しました。"
        )
        changes = [f"対象ロール: {len(current.role_ids)} 件 → {len(new_ids)} 件"]
        await self._record_admin_action(guild, ctx.author, summary=summary, changes=changes)
        await ctx.reply(embed=success_embed("設定を変更しました", summary[:2000]), mention_author=False)

    @group_command(stickyroles, name="exclude", description="復元しない除外ロールを設定します（空にすると解除）。")
    @app_commands.describe(roles="除外するロールのメンション・ID・名前（カンマかスペース区切り。空で解除）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def exclude(self, ctx: commands.Context, roles: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        text = (roles or "").strip()
        found: list[discord.Role] = []
        if text:
            found, missing = parse_role_ids(text, guild)
            if missing:
                await ctx.reply(
                    embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                    mention_author=False,
                )
                return
        new_ids = [role.id for role in found]
        current = await sticky_service.get_settings(self.bot.db, guild.id)
        if sorted(new_ids) == sorted(current.excluded_role_ids):
            await ctx.reply(embed=info_embed("変更ありません", "すでに同じ除外ロールです。"), mention_author=False)
            return
        try:
            await sticky_service.update_settings(
                self.bot.db,
                guild.id,
                excluded_role_ids=new_ids,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/stickyroles status` で確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定できません", str(error)), mention_author=False)
            return
        summary = (
            "除外ロールを設定: " + " ".join(role_label(guild, role_id) for role_id in new_ids)
            if new_ids
            else "除外ロールを解除しました。"
        )
        changes = [f"除外ロール: {len(current.excluded_role_ids)} 件 → {len(new_ids)} 件"]
        await self._record_admin_action(guild, ctx.author, summary=summary, changes=changes)
        await ctx.reply(embed=success_embed("設定を変更しました", summary[:2000]), mention_author=False)

    @group_command(
        stickyroles,
        name="retention",
        description="退出時にロールを保存しておく日数（1〜90 日）を設定します。",
    )
    @app_commands.describe(days="保存する日数（1〜90。既定 30）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def retention(self, ctx: commands.Context, days: int) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            value = sticky_service.validate_retention_days(days)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await sticky_service.get_settings(self.bot.db, guild.id)
        if value == current.retention_days:
            await ctx.reply(embed=info_embed("変更ありません", f"すでに {value} 日です。"), mention_author=False)
            return
        try:
            await sticky_service.update_settings(
                self.bot.db,
                guild.id,
                retention_days=value,
                expected_revision=current_revision(current.updated_at),
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/stickyroles status` で確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定できません", str(error)), mention_author=False)
            return
        summary = f"保存日数を {current.retention_days} 日 → {value} 日に変更しました（次回の保存から適用されます）。"
        await self._record_admin_action(guild, ctx.author, summary=summary)
        await ctx.reply(embed=success_embed("設定を変更しました", summary), mention_author=False)

    @group_command(
        stickyroles,
        name="restore",
        description="保存済みのロールを、いまサーバーにいるメンバーへ手動で復元します。",
    )
    @app_commands.describe(member="ロールを復元するメンバー")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def restore(self, ctx: commands.Context, member: discord.Member) -> None:
        guild = ctx.guild
        assert guild is not None
        if not member_has_permission(ctx.author, "manage_roles"):
            await ctx.reply(
                embed=error_embed("復元できません", "手動で復元するには、あなたに「ロールの管理」権限が必要です。"),
                mention_author=False,
            )
            return
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles:
            await ctx.reply(
                embed=error_embed("復元できません", "Bot に「ロールの管理」権限がありません。"),
                mention_author=False,
            )
            return
        settings = await sticky_service.get_settings(self.bot.db, guild.id)
        if not settings.enabled:
            await ctx.reply(
                embed=error_embed(
                    "復元できません",
                    "スティッキーロールが OFF です。先に `/stickyroles toggle on` で有効にしてください。",
                ),
                mention_author=False,
            )
            return
        snapshot = await sticky_service.take_snapshot(self.bot.db, guild.id, member.id)
        if snapshot is None:
            await ctx.reply(
                embed=error_embed(
                    "保存済みのロールがありません",
                    "このメンバーの退出時の記録は残っていません（まだ退出後に再参加していない・復元済み・期限切れのいずれかです）。",
                ),
                mention_author=False,
            )
            return
        guild_settings: GuildSettings | None
        try:
            guild_settings = await get_guild_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("ギルド設定を取得できないため、スティッキーロールを復元しません guild=%s", guild.id)
            guild_settings = None
        restored, blocked, failed = await self._apply_snapshot(
            guild, member, snapshot, settings, guild_settings, reason=MANUAL_RESTORE_REASON
        )
        await self._record_restore(
            guild.id,
            actor=ctx.author,
            target=member,
            restored=restored,
            blocked=blocked,
            failed=failed,
            settings=settings,
            manual=True,
        )
        embed = info_embed("スティッキーロールの手動復元", f"対象: {member.mention}")
        field(
            embed,
            "復元したロール",
            " ".join(role.mention for role in restored) or "なし",
            inline=False,
        )
        if blocked:
            field(
                embed,
                "スキップしたロール",
                "\n".join(f"• {name}: {reason}" for name, reason in blocked[:AUDIT_LIST_LIMIT]),
                inline=False,
            )
        if failed:
            field(
                embed,
                "付与に失敗したロール",
                "\n".join(f"• {name}: {reason}" for name, reason in failed[:AUDIT_LIST_LIMIT]),
                inline=False,
            )
        await ctx.reply(embed=embed, mention_author=False)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(StickyRoles(bot))
