"""招待トラッカー（`/invites`）— 誰の招待で参加したか・招待者ランキングを記録する。

- ギルドごとの**明示的な opt-in（既定 OFF）**。OFF のギルドでは `guild.invites()` の取得も
  DB への保存も行わない（軽量に保つ）。
- Bot がサーバーに参加したとき（`on_guild_join`）に、設定の始め方（まず `/setup`）の案内を送信できるチャンネルへ1回送る（招待トラッカー OFF のギルドにも送る）。
- 有効なギルドだけ、起動時（`on_ready`）・Bot がサーバーに参加したとき（`on_guild_join`）・
  招待の作成/削除（`on_invite_create` / `on_invite_delete`）で招待コードと `uses` をキャッシュする。
- メンバー参加時（`on_member_join`）に最新の `guild.invites()` とキャッシュの `uses` を比べ、
  どの招待コード・誰の作成した招待かを特定する。**推測で別の招待に帰属させない**:
  権限不足・レート制限・キャッシュ欠落・複数の候補・一時招待の消失などは `unknown`
  （バニティ URL の使用数が増えた場合は招待者なしの `vanity`）として記録する。
- 退出時（`on_member_remove`）に、参加から `fake_days` 日未満なら `fake`、それ以外は `left` にする。
  新規アカウント（`new_account_days` 未満）は参考指標として別に数える。
- ログ通知は設定された非公開テキストチャンネルへだけ送る（`AllowedMentions.none()`）。

判定・DB 操作は `services/invites.py`（Discord 非依存）。この Cog は Discord のイベント受信・
Embed の組み立て・コマンドだけを持つ。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    ensure_action,
    error_embed,
    fetch_private_log_channel,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_toggle_state,
    private_log_channel_problem,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import invites as invites_service
from services import logging as audit_service
from services import view_state

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 確認 View の状態種別（`view_states.kind`）。
RESET_KIND = "invites_reset"
# `/invites leaderboard` に並べる上限。
LEADERBOARD_LIMIT = 10
# 参加の記録より先に退出イベントを受け取ったとき、参加側で退出を反映するまで覚えておく時間（秒）。
PENDING_LEAVE_TTL_SECONDS = 120

REASON_MESSAGES: dict[str, str] = {
    "no_manage_guild": "Bot に「サーバー管理」権限がないため、招待一覧を取得できませんでした。",
    "rate_limited": "Discord のレート制限（HTTP 429）にかかったため、招待一覧を取得できませんでした。",
    "fetch_failed": "Discord から招待一覧を取得できませんでした。",
}


def _safe_text(value: Any) -> str:
    """利用者由来の文字列を Embed に入れる前に無害化する（メンション・マークダウン）。"""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def _timestamp(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        moment = datetime.fromisoformat(str(iso))
    except ValueError:
        return _safe_text(iso)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return f"<t:{int(moment.timestamp())}:f>"


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days:
        return f"{days} 日 {hours} 時間"
    if hours:
        return f"{hours} 時間 {minutes} 分"
    return f"{minutes} 分"


def _invite_payload(invite: Any) -> dict[str, Any]:
    """Discord の Invite を `services/invites` が扱う辞書にする。"""
    inviter = getattr(invite, "inviter", None)
    channel = getattr(invite, "channel", None)
    created_at = getattr(invite, "created_at", None)
    inviter_name: str | None = None
    if inviter is not None:
        inviter_name = getattr(inviter, "display_name", None) or getattr(inviter, "name", None) or str(inviter)
    return {
        "code": getattr(invite, "code", ""),
        "inviter_id": getattr(inviter, "id", None) if inviter is not None else None,
        "inviter_name": inviter_name,
        "uses": getattr(invite, "uses", 0) or 0,
        "max_uses": getattr(invite, "max_uses", 0) or 0,
        "max_age": getattr(invite, "max_age", 0) or 0,
        "temporary": bool(getattr(invite, "temporary", False)),
        "channel_id": getattr(channel, "id", None) if channel is not None else None,
        "created_at": created_at.isoformat() if created_at is not None and hasattr(created_at, "isoformat") else None,
    }


def _can_list_invites(guild: Any) -> bool:
    """Bot がそのギルドの招待一覧を取得できるか（`manage_guild` または管理者）。"""
    me = getattr(guild, "me", None)
    permissions = getattr(me, "guild_permissions", None)
    if permissions is None:
        return False
    return bool(getattr(permissions, "manage_guild", False) or getattr(permissions, "administrator", False))


def _join_guidance_embed() -> discord.Embed:
    """Bot の参加直後に送る、設定の始め方だけの案内。"""
    embed = info_embed(
        "Moriq を招待してくれてありがとう！",
        "使い始める前に、サーバー管理権限のある人が設定をしてください。",
    )
    field(
        embed,
        "まずやること",
        "`/setup` を実行してください（`.!setup` プレフィックスでも可）。"
        "全7ページのウィザードでプリセットと各項目を選び、基本設定は最後のページの保存ボタンで反映します。",
        inline=False,
    )
    field(
        embed,
        "お試し監視（ドライラン）",
        "初期設定は ON です。ON の間は荒らし検知による自動処罰はせず、検知だけを記録するので安心して試せます。"
        "本番運用に切り替えるときは `/setup` の Page 1 で OFF にしてください。",
        inline=False,
    )
    field(
        embed,
        "困ったときは",
        "`/help`（`.!help`）でコマンドを検索できます。設定の変更や見直しは、いつでも `/setup` を再実行してください。",
        inline=False,
    )
    return embed


def _guidance_channel(guild: Any) -> Any | None:
    """参加直後の案内を送れるチャンネル（システムチャンネル優先）。なければ `None`。"""
    candidates: list[Any] = []
    seen: set[int] = set()
    system_channel = getattr(guild, "system_channel", None)
    if system_channel is not None:
        candidates.append(system_channel)
        seen.add(id(system_channel))
    for channel in getattr(guild, "text_channels", None) or []:
        if id(channel) not in seen:
            candidates.append(channel)
            seen.add(id(channel))
    me = getattr(guild, "me", None)
    if me is None:
        return None
    for channel in candidates:
        permissions_for = getattr(channel, "permissions_for", None)
        if permissions_for is None:
            continue
        try:
            permissions = permissions_for(me)
        except Exception:  # noqa: BLE001 - 権限を確認できないチャンネルは飛ばす
            continue
        if (
            getattr(permissions, "view_channel", False)
            and getattr(permissions, "send_messages", False)
            and getattr(permissions, "embed_links", False)
        ):
            return channel
    return None


def _config_line(config: invites_service.InviteTrackerConfig) -> str:
    state = "🟢 ON" if config.enabled else "⚪ OFF"
    channel = f"<#{config.log_channel_id}>" if config.log_channel_id else "なし"
    new_account = f"{config.new_account_days} 日未満" if config.new_account_days > 0 else "無効（0 日）"
    return (
        f"状態: **{state}** ・ ログ通知: {channel} ・ Fake 判定: {config.fake_days} 日以内の退出"
        f" ・ 新規アカウント: {new_account}"
    )


def _use_summary(use: invites_service.InviteUse) -> str:
    """1 件の参加記録を Embed 用のテキストにする。"""
    lines = [f"招待の判定: {invites_service.resolution_label(use.resolution)}"]
    if use.invite_code:
        lines.append(f"招待コード: `{_safe_text(use.invite_code)}`")
    if use.inviter_id is not None:
        inviter = _safe_text(use.inviter_name or "名前不明")
        lines.append(f"招待者: {inviter}（<@{use.inviter_id}>）")
    if use.resolution_detail:
        lines.append(f"特定できない理由: {invites_service.detail_label(use.resolution_detail)}")
    lines.append(f"参加日時: {_timestamp(use.joined_at)}")
    lines.append(f"状態: {invites_service.state_label(use.state)}")
    if use.left_at:
        lines.append(f"退出日時: {_timestamp(use.left_at)}")
    if use.new_account:
        lines.append("⚠️ 新規アカウント（参考指標）")
    return "\n".join(lines)


class InvitesResetView(discord.ui.View):
    """招待履歴リセットの確認（`timeout=None`・状態は `view_states` の `message.id` キー）。"""

    def __init__(self, cog: Invites) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="招待履歴をリセット", style=discord.ButtonStyle.danger, custom_id="invites:reset:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="招待履歴のリセット"):
            return
        if interaction.guild is None or interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このサーバー内でだけ実行できます。"), ephemeral=True
            )
            return
        # 権限検証の後、状態の確保（DB）より先に応答を保留する（3 秒ルール）。
        await interaction.response.defer()
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, RESET_KIND)
        if state is None or state.guild_id != interaction.guild.id:
            if state is not None:
                await view_state.release_claim(db, interaction.message.id, token=state.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed(
                    "この確認はすでに処理されています",
                    "二重にリセットしないため、もう一度 `/invites reset` からやり直してください。",
                ),
                ephemeral=True,
            )
            return
        try:
            deleted = await invites_service.reset_history(db, interaction.guild.id)
        except Exception:
            logger.exception("招待履歴のリセットに失敗しました guild=%s", interaction.guild.id)
            await view_state.release_claim(db, interaction.message.id, token=state.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed(
                    "リセットできませんでした", "時間をおいて、もう一度 `/invites reset` から実行してください。"
                ),
                ephemeral=True,
            )
            return
        await self.cog.record_event(
            interaction.guild.id,
            event_type="invite_admin_action",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            detail={
                "summary": "招待履歴をリセットした",
                "changes": [f"削除した参加記録: {deleted} 件"],
            },
        )
        await interaction.edit_original_response(
            embed=success_embed(
                "🧹 招待履歴をリセットしました",
                f"参加記録を {deleted} 件削除しました（招待キャッシュと設定は残しています）。",
            ),
            view=None,
        )

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="invites:reset:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="招待履歴のリセット"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        await interaction.response.defer()
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, RESET_KIND, status=view_state.STATUS_CANCELED)
        if state is None:
            await interaction.followup.send(embed=error_embed("この確認はすでに処理されています"), ephemeral=True)
            return
        await interaction.edit_original_response(
            embed=info_embed("リセットを中止しました", "招待履歴は変更していません。"), view=None
        )


class Invites(commands.Cog):
    """招待トラッカー（誰の招待で参加したか・招待者ランキング）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 招待一覧の取得〜キャッシュ更新〜記録をギルド単位で直列化する（同時参加・キャッシュ更新の競合防止）。
        self._locks: dict[int, asyncio.Lock] = {}
        # 参加の記録ができる前に退出イベントが届いたメンバー（(guild_id, user_id) → 単調時計の時刻）。
        self._pending_leaves: dict[tuple[int, int], float] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(InvitesResetView(self))

    async def cog_unload(self) -> None:
        self._locks.clear()
        self._pending_leaves.clear()

    def _lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(int(guild_id))
        if lock is None:
            lock = asyncio.Lock()
            self._locks[int(guild_id)] = lock
        return lock

    def _remember_pending_leave(self, guild_id: int, user_id: int) -> None:
        """参加の記録より先に届いた退出を覚えておく（古い分は掃除する）。"""
        now = time.monotonic()
        for key in [key for key, stamp in self._pending_leaves.items() if now - stamp > PENDING_LEAVE_TTL_SECONDS]:
            self._pending_leaves.pop(key, None)
        self._pending_leaves[(int(guild_id), int(user_id))] = now

    def _take_pending_leave(self, guild_id: int, user_id: int) -> bool:
        """覚えている退出があれば取り出して `True`（時間切れなら捨てて `False`）。"""
        stamp = self._pending_leaves.pop((int(guild_id), int(user_id)), None)
        if stamp is None:
            return False
        return (time.monotonic() - stamp) <= PENDING_LEAVE_TTL_SECONDS

    # -- イベント -------------------------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """有効なギルドの招待キャッシュを用意する（OFF のギルドは触らない）。"""
        try:
            configs = await invites_service.enabled_configs(self.bot.db)
        except Exception:
            logger.exception("招待トラッカーの設定を読み込めませんでした")
            return
        enabled_ids = {int(config.guild_id) for config in configs}
        for guild in self.bot.guilds:
            if int(guild.id) not in enabled_ids:
                continue
            try:
                ok, problem = await self.refresh_cache(guild)
                if not ok:
                    logger.warning("招待キャッシュを用意できませんでした guild=%s: %s", guild.id, problem)
            except Exception:
                logger.exception("招待キャッシュの準備に失敗しました guild=%s", guild.id)

    async def _send_join_guidance(self, guild: discord.Guild) -> None:
        """参加直後の案内を1回送る（招待トラッカーの ON/OFF とは無関係）。"""
        channel = _guidance_channel(guild)
        if channel is None:
            logger.debug("参加直後の案内を送れるチャンネルがありませんでした guild=%s", guild.id)
            return
        try:
            await channel.send(embed=_join_guidance_embed(), allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            logger.warning("参加直後の案内を送れませんでした guild=%s", guild.id, exc_info=True)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        # 案内は設定の有無・トラッカーの ON/OFF によらず、まず1回送る。
        await self._send_join_guidance(guild)
        try:
            config = await invites_service.get_config(self.bot.db, guild.id)
        except Exception:
            logger.exception("招待トラッカーの設定を読み込めませんでした guild=%s", guild.id)
            return
        if not config.enabled:
            return
        try:
            await self.refresh_cache(guild)
        except Exception:
            logger.exception("招待キャッシュの準備に失敗しました guild=%s", guild.id)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        guild = getattr(invite, "guild", None)
        guild_id = getattr(guild, "id", None) if guild is not None else getattr(invite, "guild_id", None)
        if guild_id is None:
            return
        if not await self._enabled(int(guild_id)):
            return
        try:
            async with self._lock(int(guild_id)):
                await invites_service.upsert_cached_invite(self.bot.db, int(guild_id), _invite_payload(invite))
        except Exception:
            logger.exception("招待キャッシュの更新に失敗しました guild=%s", guild_id)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        guild = getattr(invite, "guild", None)
        guild_id = getattr(guild, "id", None) if guild is not None else getattr(invite, "guild_id", None)
        if guild_id is None:
            return
        if not await self._enabled(int(guild_id)):
            return
        try:
            async with self._lock(int(guild_id)):
                await invites_service.delete_cached_invite(
                    self.bot.db, int(guild_id), str(getattr(invite, "code", "") or "")
                )
        except Exception:
            logger.exception("招待キャッシュの削除に失敗しました guild=%s", guild_id)

    async def _enabled(self, guild_id: int) -> bool:
        try:
            config = await invites_service.get_config(self.bot.db, guild_id)
        except Exception:
            logger.exception("招待トラッカーの設定を読み込めませんでした guild=%s", guild_id)
            return False
        return bool(config.enabled)

    # -- 招待一覧の取得 -------------------------------------------------------
    async def _fetch_fresh(self, guild: Any) -> tuple[list[dict[str, Any]] | None, str]:
        """最新の招待一覧を取得する。取得できなければ `(None, 理由)`。"""
        if not _can_list_invites(guild):
            return None, "no_manage_guild"
        try:
            invites = await guild.invites()
        except discord.Forbidden:
            return None, "no_manage_guild"
        except discord.HTTPException as error:
            if getattr(error, "status", None) == 429:
                return None, "rate_limited"
            return None, "fetch_failed"
        except Exception:
            logger.exception("招待一覧の取得で想定外の失敗 guild=%s", getattr(guild, "id", None))
            return None, "fetch_failed"
        payloads = [_invite_payload(invite) for invite in invites]
        # バニティ URL の使用数は通常の招待一覧に含まれないため、別の API で取り直して加える
        # （取れなければ従来どおり unknown として扱う。推測しない）。
        vanity_code = getattr(guild, "vanity_url_code", None)
        fetch_vanity = getattr(guild, "vanity_invite", None)
        if vanity_code and callable(fetch_vanity):
            try:
                vanity = await fetch_vanity()
            except (discord.Forbidden, discord.HTTPException):
                vanity = None
            except Exception:
                logger.warning("バニティ招待の取得で想定外の失敗 guild=%s", getattr(guild, "id", None))
                vanity = None
            if vanity is not None:
                vanity_payload = _invite_payload(vanity)
                codes = {str(item.get("code") or "") for item in payloads}
                if vanity_payload.get("code") and str(vanity_payload["code"]) not in codes:
                    payloads.append(vanity_payload)
        return payloads, ""

    async def refresh_cache(self, guild: Any) -> tuple[bool, str | None]:
        """招待キャッシュを最新の一覧で置き換える（有効化時・起動時・Web から呼ぶ）。"""
        async with self._lock(int(guild.id)):
            fresh, detail = await self._fetch_fresh(guild)
            if fresh is None:
                return False, REASON_MESSAGES.get(detail, REASON_MESSAGES["fetch_failed"])
            await invites_service.replace_cache(self.bot.db, int(guild.id), fresh)
            return True, None

    # -- 参加・退出 -----------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if getattr(member, "bot", False):
            return
        guild = member.guild
        try:
            config = await invites_service.get_config(self.bot.db, guild.id)
        except Exception:
            logger.exception("招待トラッカーの設定を読み込めませんでした guild=%s", guild.id)
            return
        if not config.enabled:
            return
        created_at = getattr(member, "created_at", None)
        try:
            async with self._lock(guild.id):
                fresh, detail = await self._fetch_fresh(guild)
                use = await invites_service.record_join(
                    self.bot.db,
                    guild.id,
                    user_id=member.id,
                    user_name=getattr(member, "display_name", None) or str(member),
                    account_created_at=(
                        created_at.isoformat() if created_at is not None and hasattr(created_at, "isoformat") else None
                    ),
                    fresh_invites=fresh,
                    vanity_code=getattr(guild, "vanity_url_code", None),
                    fetch_detail=detail,
                )
                if use is not None and self._take_pending_leave(guild.id, member.id):
                    # 招待一覧の取得を待っている間に退出した（先に退出イベントが届いた）ため、
                    # 直前の退出として反映する（在籍のまま残さない）。
                    left_use = await invites_service.record_leave(self.bot.db, guild.id, member.id)
                    if left_use is not None:
                        use = left_use
        except Exception:
            logger.exception("招待トラッカーの参加記録に失敗しました guild=%s user=%s", guild.id, member.id)
            return
        if use is None:
            return
        await self._notify_join(guild, member, use, config)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if getattr(member, "bot", False):
            return
        guild = member.guild
        try:
            config = await invites_service.get_config(self.bot.db, guild.id)
        except Exception:
            logger.exception("招待トラッカーの設定を読み込めませんでした guild=%s", guild.id)
            return
        if not config.enabled:
            return
        try:
            async with self._lock(guild.id):
                use = await invites_service.record_leave(self.bot.db, guild.id, member.id)
                if use is None:
                    # 参加の記録がまだ無い（参加イベントの処理中）。参加側で退出を反映できるよう覚えておく。
                    self._remember_pending_leave(guild.id, member.id)
        except Exception:
            logger.exception("招待トラッカーの退出記録に失敗しました guild=%s user=%s", guild.id, member.id)
            return
        if use is None:
            return
        await self._notify_leave(guild, member, use, config)

    # -- ログ通知 -------------------------------------------------------------
    async def _log_channel(self, guild: Any, config: invites_service.InviteTrackerConfig) -> discord.TextChannel | None:
        if config.log_channel_id is None:
            return None
        # キャッシュの権限は公開に変わった直後は古いことがあるため、送信の直前に Discord から
        # 取り直して非公開・権限を確認する（取得できない・確認できないときは送らない = fail-closed）。
        channel, problem = await fetch_private_log_channel(
            guild,
            config.log_channel_id,
            leak_note="招待の記録には参加者の情報が含まれるため、",
        )
        if channel is None:
            logger.warning("招待トラッカーのログ通知を中止しました guild=%s: %s", getattr(guild, "id", None), problem)
            return None
        return channel

    async def _notify_join(
        self,
        guild: Any,
        member: Any,
        use: invites_service.InviteUse,
        config: invites_service.InviteTrackerConfig,
    ) -> None:
        channel = await self._log_channel(guild, config)
        if channel is None:
            return
        name = _safe_text(getattr(member, "display_name", None) or str(member))
        embed = info_embed("📥 メンバー参加（招待トラッカー）", "")
        embed.colour = discord.Color.green()
        field(embed, "参加者", f"{name}（<@{use.user_id}>）", inline=False)
        field(embed, "招待の判定", _use_summary(use), inline=False)
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("招待トラッカーのログ通知に失敗しました guild=%s", getattr(guild, "id", None))

    async def _notify_leave(
        self,
        guild: Any,
        member: Any,
        use: invites_service.InviteUse,
        config: invites_service.InviteTrackerConfig,
    ) -> None:
        channel = await self._log_channel(guild, config)
        if channel is None:
            return
        name = _safe_text(getattr(member, "display_name", None) or str(member))
        fake = use.state == "fake"
        embed = info_embed("📤 メンバー退出（招待トラッカー）", "")
        embed.colour = discord.Color.orange() if fake else discord.Color.dark_grey()
        field(embed, "退出したメンバー", f"{name}（<@{use.user_id}>）", inline=False)
        lines = [f"状態: {invites_service.state_label(use.state)}"]
        joined = _parse_iso(use.joined_at)
        left = _parse_iso(use.left_at)
        if joined is not None and left is not None:
            lines.append(f"在籍期間: {_format_elapsed((left - joined).total_seconds())}")
        if use.invite_code:
            lines.append(f"招待コード: `{_safe_text(use.invite_code)}`")
        if use.inviter_id is not None:
            inviter = _safe_text(use.inviter_name or "名前不明")
            lines.append(f"招待者: {inviter}（<@{use.inviter_id}>）")
        if fake:
            lines.append(f"⚠️ 参加から {config.fake_days} 日以内の退出のため Fake として数えています。")
        field(embed, "記録", "\n".join(lines), inline=False)
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("招待トラッカーのログ通知に失敗しました guild=%s", getattr(guild, "id", None))

    # -- 監査ログ -------------------------------------------------------------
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
        """詳細監査ログが ON のギルドだけ記録する（記録の失敗で結果を変えない）。"""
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
            logger.exception("招待トラッカーの監査記録に失敗しました guild=%s", guild_id)

    # -- 返信ヘルパー ---------------------------------------------------------
    async def _defer(self, ctx: commands.Context) -> None:
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("招待トラッカーの返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # -- コマンド -------------------------------------------------------------
    @hybrid_group(
        name="invites",
        description="招待トラッカー（誰の招待で参加したか・招待ランキング）の状況と設定を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def invites_group(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    async def _show_status(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        config = await invites_service.get_config(self.bot.db, ctx.guild.id)
        summary = await invites_service.summary(self.bot.db, ctx.guild.id)
        embed = info_embed("📨 招待トラッカー", _config_line(config))
        stats = [
            f"記録した参加: {summary.tracked} 件",
            f"招待コードを特定: {summary.attributed} 件 / バニティ URL: {summary.vanity} 件 / 特定できない: {summary.unknown} 件",
            f"在籍: {summary.regular} 件 ・ 退出: {summary.left} 件 ・ Fake: {summary.fake} 件",
            f"新規アカウント（参考）: {summary.new_accounts} 件",
        ]
        field(embed, "集計", "\n".join(stats), inline=False)
        if not config.enabled:
            embed.set_footer(text="招待トラッカーは OFF です。/invites toggle state:on で有効にできます")
        else:
            embed.set_footer(text="招待の帰属は推測しません（特定できない参加は unknown として記録します）")
        await self._reply(ctx, embed)

    @group_command(invites_group, name="status", description="招待トラッカーの設定と集計を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def status_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        await self._show_status(ctx)

    @group_command(invites_group, name="toggle", description="招待トラッカーの ON/OFF を切り替えます。")
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def toggle_command(self, ctx: commands.Context, state: str | None = None) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        try:
            wanted = parse_toggle_state(state)
        except ValueError as error:
            await self._reply(ctx, error_embed("切り替えできません", str(error)))
            return
        config = await invites_service.get_config(self.bot.db, ctx.guild.id)
        target = (not config.enabled) if wanted is None else wanted
        try:
            _, changes = await invites_service.save_config(
                self.bot.db, ctx.guild.id, enabled=target, updated_by=ctx.author.id
            )
        except ValueError as error:
            await self._reply(ctx, error_embed("切り替えできません", str(error)))
            return
        if not changes:
            await self._reply(
                ctx,
                info_embed(
                    "変更はありません",
                    f"招待トラッカーは **{'ON' if target else 'OFF'}** のままです。"
                    "状態を反転させるには `state` を省略して `/invites toggle` を実行してください。",
                ),
            )
            return
        await self.record_event(
            ctx.guild.id,
            event_type="invite_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={
                "summary": f"招待トラッカーを {'ON' if target else 'OFF'} にした",
                "changes": [f"招待トラッカー: {'OFF' if config.enabled else 'ON'} → {'ON' if target else 'OFF'}"],
            },
        )
        if target:
            # 有効化した時点の招待一覧でキャッシュを用意する（最初の参加から差分で特定できるように）。
            try:
                ok, problem = await self.refresh_cache(ctx.guild)
            except Exception:
                logger.exception("招待キャッシュの準備に失敗しました guild=%s", ctx.guild.id)
                ok, problem = False, "招待キャッシュの準備中にエラーが発生しました。"
            lines = ["OFF → ON"]
            if ok:
                lines.append("現在の招待一覧をキャッシュしました。次の参加から招待を特定できます。")
            else:
                lines.append(
                    f"⚠️ 招待キャッシュを用意できませんでした: {_safe_text(problem or '')}\n"
                    "この間の参加は unknown として記録されます（キャッシュは取得できた時点で作られます）。"
                )
            embed = success_embed("📨 招待トラッカーを ON にしました", "\n".join(lines))
        else:
            embed = success_embed(
                "📨 招待トラッカーを OFF にしました",
                "ON → OFF\nOFF の間は招待一覧の取得も参加履歴の記録も行いません（既存の記録は残ります）。",
            )
        await self._reply(ctx, embed)

    @group_command(
        invites_group,
        name="settings",
        description="招待トラッカーの設定（ログ通知チャンネル・Fake 判定日数・新規アカウント日数）を表示・変更します。",
    )
    @app_commands.describe(
        log_channel="参加・退出の通知を送る非公開テキストチャンネル（省略すると変更しません）",
        clear_log_channel="通知先のログチャンネルを解除する（true で解除）",
        fake_days="Fake 判定日数（1〜30 日。この日数以内に退出したら Fake として数える）",
        new_account_days="新規アカウントの参考指標にする日数（0〜90 日。0 で無効）",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_command(
        self,
        ctx: commands.Context,
        log_channel: discord.TextChannel | None = None,
        clear_log_channel: bool = False,
        fake_days: int | None = None,
        new_account_days: int | None = None,
    ) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await invites_service.get_config(self.bot.db, ctx.guild.id)
        if log_channel is None and not clear_log_channel and fake_days is None and new_account_days is None:
            embed = info_embed("📨 招待トラッカーの設定", _config_line(config))
            field(
                embed,
                "変更のしかた",
                "`/invites settings log_channel:#非公開ログ fake_days:1 new_account_days:7`\n"
                "通知先を解除するときは `clear_log_channel:true` を指定します。",
                inline=False,
            )
            await self._reply(ctx, embed)
            return
        if log_channel is not None and clear_log_channel:
            await self._reply(
                ctx,
                error_embed("変更できません", "ログチャンネルの指定と解除（clear_log_channel）は同時にできません。"),
            )
            return
        fields: dict[str, Any] = {}
        if log_channel is not None:
            problem = private_log_channel_problem(
                log_channel,
                ctx.guild,
                ctx.guild.me,
                label="ログチャンネル",
                leak_note="招待の記録には参加者の情報が含まれるため、",
            )
            if problem is not None:
                await self._reply(ctx, error_embed("変更できません", problem))
                return
            fields["log_channel_id"] = log_channel.id
        if clear_log_channel:
            fields["log_channel_id"] = None
        try:
            if fake_days is not None:
                fields["fake_days"] = invites_service.validate_fake_days(fake_days)
            if new_account_days is not None:
                fields["new_account_days"] = invites_service.validate_new_account_days(new_account_days)
            saved, changes = await invites_service.save_config(
                self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
            )
        except ValueError as error:
            await self._reply(ctx, error_embed("変更できません", str(error)))
            return
        if not changes:
            await self._reply(ctx, info_embed("変更はありません", "設定は入力した内容のままです。"))
            return
        lines = _describe_changes(changes)
        await self.record_event(
            ctx.guild.id,
            event_type="invite_admin_action",
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            detail={"summary": "招待トラッカーの設定を変更した", "changes": lines},
        )
        await self._reply(
            ctx,
            success_embed(
                "📨 招待トラッカーの設定を保存しました",
                f"{_config_line(saved)}\n\n" + "\n".join(lines),
            ),
        )

    @group_command(
        invites_group,
        name="who",
        description="指定したメンバーが誰の招待で参加したかを表示します。",
    )
    @app_commands.describe(member="招待元を調べるメンバー")
    @commands.guild_only()
    async def who_command(self, ctx: commands.Context, member: discord.Member) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        use = await invites_service.find_latest_use(self.bot.db, ctx.guild.id, member.id)
        if use is None:
            await self._reply(
                ctx,
                info_embed(
                    "📨 参加記録が見つかりません",
                    f"{_safe_text(str(member))} の参加記録はありません。"
                    "招待トラッカーを有効にする前の参加や、履歴をリセットした後の参加が含まれます。",
                ),
            )
            return
        embed = info_embed("📨 誰の招待で参加したか", "")
        field(embed, "参加者", f"{_safe_text(str(member))}（<@{member.id}>）", inline=False)
        field(embed, "記録", _use_summary(use), inline=False)
        await self._reply(ctx, embed)

    @group_command(
        invites_group,
        name="leaderboard",
        description="招待者ランキング（在籍している招待が多い順）を表示します。",
    )
    @commands.guild_only()
    async def leaderboard_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        config = await invites_service.get_config(self.bot.db, ctx.guild.id)
        if not config.enabled:
            await self._reply(
                ctx,
                warning_embed(
                    "招待トラッカーは OFF です",
                    "`/invites toggle state:on` で ON にすると、次の参加から記録が始まります。",
                ),
            )
            return
        rows = await invites_service.leaderboard(self.bot.db, ctx.guild.id, limit=LEADERBOARD_LIMIT)
        total_inviters = await invites_service.count_inviters(self.bot.db, ctx.guild.id)
        embed = info_embed(
            "🏆 招待者ランキング", f"招待コードを特定できた参加者の集計です（上位 {LEADERBOARD_LIMIT} 人）。"
        )
        if not rows:
            embed.description = (
                "まだ招待を特定できた参加者がいません。"
                "招待トラッカーは推測で帰属しないため、キャッシュが無い間の参加は unknown になります。"
            )
            await self._reply(ctx, embed)
            return
        for index, row in enumerate(rows, start=1):
            name = _safe_text(row.inviter_name or "名前不明")
            who = f"{name}（<@{row.inviter_id}>）" if row.inviter_id else name
            value = (
                f"在籍 {row.regular} ・ 合計 {row.total}（退出 {row.left} / Fake {row.fake}）"
                f" ・ 新規アカウント {row.new_accounts}"
            )
            field(embed, f"{index} 位", f"{who}\n{value}", inline=False)
        embed.set_footer(text=f"招待者 {total_inviters} 人のうち上位 {len(rows)} 人を表示")
        await self._reply(ctx, embed)

    @group_command(
        invites_group,
        name="reset",
        description="このサーバーの招待履歴（参加記録）をリセットします（確認ボタンを押すまで削除しません）。",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def reset_command(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        if ctx.guild is None:
            return
        embed = warning_embed(
            "⚠️ 招待履歴のリセット",
            "このサーバーの招待履歴（参加記録と招待者ランキング）を削除します。**元に戻せません。**\n"
            "招待キャッシュと設定（ログ通知チャンネル・Fake 判定日数など）は残します。\n"
            "実行するには下の「招待履歴をリセット」を押してください（押せるのは「サーバー管理」権限を持つ人だけです）。",
        )
        view = InvitesResetView(self)
        message = await ctx.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind=RESET_KIND,
            payload={"status": view_state.STATUS_PENDING},
        )


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def _describe_changes(changes: dict[str, dict[str, Any]]) -> list[str]:
    labels = {
        "enabled": "招待トラッカー",
        "log_channel_id": "ログ通知チャンネル",
        "fake_days": "Fake 判定日数",
        "new_account_days": "新規アカウント日数",
    }

    def _fmt(key: str, value: Any) -> str:
        if key == "enabled":
            return "ON" if value else "OFF"
        if key == "log_channel_id":
            return f"<#{value}>" if value else "なし"
        if key in {"fake_days", "new_account_days"}:
            return f"{value} 日"
        return str(value)

    return [
        f"{labels.get(key, key)}: {_fmt(key, values.get('old'))} → {_fmt(key, values.get('new'))}"
        for key, values in changes.items()
    ]


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Invites(bot))
