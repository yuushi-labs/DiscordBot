"""キーワード自動応答（`/autorespond`）— 定型文をキーワードに自動返信する。

ギルドごとに明示的に ON にしたときだけ動く（既定 OFF・`services/autoresponder.py`）。
メッセージ受信時の判定は安全第一で作る:

- Bot・Webhook・他 Bot・DM は無視する。対象は通常のメッセージ（返信含む）だけ。
- 1 メッセージにつき最初に一致した 1 ルールだけ（1 メッセージ 1 回）。
- 同じルール・同じチャンネル/ユーザーにクールダウン（既定 10 秒・最大 3600 秒）。
- 除外ロール・除外チャンネル（スレッドは親）は対象外。許可ロールがあればそのいずれかを持つ人だけ。
- 返信は必ず `AllowedMentions.none()`（`@everyone` や他ユーザーを勝手にメンションしない）。
- 全体ドライラン（`guild_settings.dry_run`）中は送信せず、詳細監査ログが ON なら記録だけ残す。
- NGワードフィルタが有効なギルドでは、NGワードに一致する投稿には自動応答しない。
- OFF のギルドはキャッシュ（短時間）でほぼコストゼロで抜ける。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    error_embed,
    group_command,
    hybrid_group,
    info_embed,
    member_is_moderator,
    moderator_only,
    parse_toggle_state,
    personal_reply,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import autoresponder, ngword
from services import logging as audit_service
from services.guild_settings import GuildSettings
from services.guild_settings import get_settings as get_guild_settings
from services.revision import RevisionConflict

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 単調時計（テストでは `cogs.autorespond._monotonic` を差し替える）。
_monotonic = time.monotonic

# 設定・ルールのキャッシュ有効期間（秒）。OFF のギルドはこの間メッセージごとの DB 読み取りをしない。
# コマンドからの変更は即座に `invalidate_cache()` で捨てる。Web からの変更は最大この秒数で反映される。
CACHE_TTL_SECONDS = 10.0
# クールダウン記録の上限（メモリの肥大化を防ぐ）。
MAX_COOLDOWN_ENTRIES = 5000
# キャッシュに載せるギルド数の上限（過剰なメモリ使用を防ぐ）。
MAX_CACHE_GUILDS = 1000

TRIGGER_TYPE_CHOICES: list[app_commands.Choice[str]] = [
    app_commands.Choice(name="部分一致 (contains)", value=autoresponder.TRIGGER_CONTAINS),
    app_commands.Choice(name="完全一致 (exact)", value=autoresponder.TRIGGER_EXACT),
    app_commands.Choice(name="前方一致 (startswith)", value=autoresponder.TRIGGER_STARTSWITH),
    app_commands.Choice(name="正規表現 (regex・安全な構文のみ)", value=autoresponder.TRIGGER_REGEX),
]


@dataclass(slots=True)
class _GuildCache:
    """ギルド単位の判定キャッシュ（有効期限つき）。"""

    expires_at: float
    settings: autoresponder.AutoresponderSettings
    rules: list[autoresponder.AutoresponderRule] = field(default_factory=list)
    ngword_settings: ngword.NgwordSettings | None = None
    ngword_entries: list[ngword.NgwordEntry] = field(default_factory=list)
    guild_settings: GuildSettings | None = None
    # 読み込みに失敗した判定結果（安全側で返信しない）。キャッシュには保存しない。
    lookup_failed: bool = False


def _id_list_mentions(ids: list[int], *, kind: str, limit: int = 10) -> str:
    if not ids:
        return "なし"
    prefix = "@&" if kind == "role" else "#"
    shown = " ".join(f"<{prefix}{item_id}>" for item_id in ids[:limit])
    if len(ids) > limit:
        shown += f" ほか {len(ids) - limit} 件"
    return _clip(shown, 1024)


class Autoresponder(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        self._cache: dict[int, _GuildCache] = {}
        # (("channel"|"user"), rule_id, channel_id|user_id) -> 最後に返信した monotonic 時刻。
        self._cooldowns: dict[tuple[str, int, int], float] = {}

    # -- キャッシュ・クールダウン ---------------------------------------------
    def invalidate_cache(self, guild_id: int | None = None) -> None:
        """設定・ルールのキャッシュを捨てる（コマンド変更直後に呼ぶ）。"""
        if guild_id is None:
            self._cache.clear()
        else:
            self._cache.pop(int(guild_id), None)

    def _store_cache(self, guild_id: int, entry: _GuildCache) -> None:
        self._cache[int(guild_id)] = entry
        if len(self._cache) > MAX_CACHE_GUILDS:
            now = _monotonic()
            for key in [k for k, v in self._cache.items() if v.expires_at <= now]:
                self._cache.pop(key, None)

    async def _cache_entry(self, guild_id: int) -> _GuildCache:
        now = _monotonic()
        cached = self._cache.get(int(guild_id))
        if cached is not None and cached.expires_at > now:
            return cached
        settings = await autoresponder.get_settings(self.bot.db, int(guild_id))
        if not settings.enabled:
            # OFF のギルドはここで抜ける（ルール・NGワードも読まない）。
            entry = _GuildCache(expires_at=now + CACHE_TTL_SECONDS, settings=settings)
            self._store_cache(guild_id, entry)
            return entry
        rules = await autoresponder.list_rules(self.bot.db, int(guild_id))
        try:
            guild_settings = await get_guild_settings(self.bot.db, int(guild_id))
        except Exception:
            # 判断に使う設定を読めないときは自動応答しない（安全側）。失敗をキャッシュしない。
            logger.exception("自動応答の判定でギルド設定を読めませんでした guild=%s", guild_id)
            return _GuildCache(expires_at=now, settings=settings, rules=rules, lookup_failed=True)
        ngword_entries: list[ngword.NgwordEntry] = []
        ngword_settings: ngword.NgwordSettings | None = None
        try:
            ngword_settings = await ngword.get_settings(self.bot.db, int(guild_id))
            if ngword_settings.enabled:
                ngword_entries = await ngword.list_entries(self.bot.db, int(guild_id))
        except Exception:
            # NGワードとの競合回避を判定できないときは自動応答しない（安全側）。失敗をキャッシュしない。
            logger.exception("自動応答の判定で NGワード設定を読めませんでした guild=%s", guild_id)
            return _GuildCache(
                expires_at=now,
                settings=settings,
                rules=rules,
                guild_settings=guild_settings,
                lookup_failed=True,
            )
        entry = _GuildCache(
            expires_at=now + CACHE_TTL_SECONDS,
            settings=settings,
            rules=rules,
            ngword_settings=ngword_settings,
            ngword_entries=ngword_entries,
            guild_settings=guild_settings,
        )
        self._store_cache(guild_id, entry)
        return entry

    def _cooldown_blocks(
        self, rule_id: int, channel_id: int, user_id: int, cooldown: int, now: float
    ) -> tuple[bool, tuple[tuple[str, int, int], ...]]:
        """クールダウン中なら `(True, keys)`。初回はここで予約して `(False, keys)` を返す。

        返信に失敗したとき・ドライラン・空の本文のときは `_release_cooldown()` で予約を外し、
        失敗した返信が後続のメッセージをクールダウンの間抑え込まないようにする。
        """
        keys = (("channel", rule_id, channel_id), ("user", rule_id, user_id))
        if cooldown <= 0:
            return False, keys
        for key in keys:
            last = self._cooldowns.get(key)
            if last is not None and now - last < cooldown:
                return True, keys
        for key in keys:
            self._cooldowns[key] = now
        if len(self._cooldowns) > MAX_COOLDOWN_ENTRIES:
            cutoff = now - autoresponder.MAX_COOLDOWN_SECONDS
            for old_key in [k for k, v in self._cooldowns.items() if v <= cutoff]:
                self._cooldowns.pop(old_key, None)
            if len(self._cooldowns) > MAX_COOLDOWN_ENTRIES:
                overflow = len(self._cooldowns) - MAX_COOLDOWN_ENTRIES + 500
                oldest = sorted(self._cooldowns.items(), key=lambda item: item[1])[:overflow]
                for old_key, _ in oldest:
                    self._cooldowns.pop(old_key, None)
        return False, keys

    def _release_cooldown(self, keys: tuple[tuple[str, int, int], ...], now: float) -> None:
        """この処理で予約したクールダウンだけを外す（別の処理が更新した記録は消さない）。"""
        for key in keys:
            if self._cooldowns.get(key) == now:
                self._cooldowns.pop(key, None)

    def _ngword_suppresses(
        self,
        entry: _GuildCache,
        author: discord.Member,
        role_ids: set[int],
        content: str,
        *,
        channel_id: int,
        parent_id: int | None,
    ) -> bool:
        """NGワードフィルタがこの投稿に実際に適用され、一致するときだけ `True`。

        NGワード側の除外チャンネル（スレッドは親）・除外ロール・管理者/Mod ロール・
        荒らし対策の除外ロールの投稿では NGワードフィルタは何もしないため、
        自動応答も抑し込めない。
        """
        ns = entry.ngword_settings
        if ns is None or not ns.enabled or not entry.ngword_entries:
            return False
        if channel_id in ns.excluded_channel_set or (parent_id is not None and parent_id in ns.excluded_channel_set):
            return False
        if role_ids & ns.excluded_role_set:
            return False
        gs = entry.guild_settings
        if gs is None:
            return False
        if role_ids & gs.exempt_role_set or member_is_moderator(author, gs):
            return False
        return ngword.match_entries(entry.ngword_entries, content) is not None

    # -- 詳細監査ログ ---------------------------------------------------------
    async def _record_event(
        self,
        guild_id: int,
        *,
        event_type: str,
        actor_id: int | None = None,
        actor_name: str | None = None,
        channel_id: int | None = None,
        message_id: int | None = None,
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
                    channel_id=channel_id,
                    message_id=message_id,
                    detail=detail or {},
                ),
            )
        except Exception:
            logger.exception("自動応答の監査記録に失敗しました guild=%s event=%s", guild_id, event_type)

    async def _record_admin(
        self,
        guild: discord.Guild,
        actor: discord.abc.User | discord.Member,
        *,
        summary: str,
        changes: list[str] | None = None,
    ) -> None:
        await self._record_event(
            guild.id,
            event_type="autoresponder_admin_action",
            actor_id=actor.id,
            actor_name=str(actor),
            detail={"summary": summary, "changes": changes or [summary]},
        )

    # -- メッセージ受信時の判定 -----------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        try:
            await self._handle_message(message)
        except Exception:
            logger.exception("自動応答の処理に失敗しました")

    async def _handle_message(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None:
            return
        author = message.author
        if author.bot or message.webhook_id is not None:
            return
        if self.bot.user is not None and author.id == self.bot.user.id:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if not message.content:
            return
        channel_id = getattr(message.channel, "id", None)
        if not isinstance(channel_id, int):
            return
        raw_parent = getattr(message.channel, "parent_id", None)
        parent_id = raw_parent if isinstance(raw_parent, int) else None

        entry = await self._cache_entry(guild.id)
        if entry.lookup_failed:
            # 判断に使う設定・NGワードを読めなかったときは自動応答しない（安全側）。
            return
        settings = entry.settings
        if not settings.enabled or not entry.rules:
            return
        if autoresponder.channel_excluded(settings, channel_id=channel_id, parent_id=parent_id):
            return
        if not isinstance(author, discord.Member):
            return
        role_ids = {role.id for role in author.roles}
        if autoresponder.author_blocked(settings, role_ids):
            return
        # NGワードフィルタがこの投稿に適用され、一致する場合は自動応答しない（削除・警告と競合させない）。
        if self._ngword_suppresses(
            entry, author, role_ids, message.content, channel_id=channel_id, parent_id=parent_id
        ):
            return
        rule = autoresponder.find_match(entry.rules, message.content)
        if rule is None:
            return
        now = _monotonic()
        blocked, cooldown_keys = self._cooldown_blocks(rule.id, channel_id, author.id, settings.cooldown_seconds, now)
        if blocked:
            return
        dry_run = True if entry.guild_settings is None else bool(entry.guild_settings.dry_run)
        if dry_run:
            # 全体ドライラン中は送信しない（詳細監査ログが ON なら記録だけ残す）。クールダウンは消費しない。
            self._release_cooldown(cooldown_keys, now)
            await self._record_event(
                guild.id,
                event_type="autoresponder_dry_run",
                actor_name="自動応答",
                channel_id=channel_id,
                message_id=message.id,
                detail={
                    "summary": f"ドライランのため返信しませんでした（ルール #{rule.id}・{rule.type_label}）",
                    "rule_id": rule.id,
                    "trigger_type": rule.trigger_type,
                    "dry_run": True,
                },
            )
            return
        content = autoresponder.render_reply(
            rule.reply,
            user=author.display_name,
            mention=author.mention,
            server=guild.name,
            channel=getattr(message.channel, "mention", "チャンネル"),
        )
        if not content:
            self._release_cooldown(cooldown_keys, now)
            return
        try:
            await message.reply(
                content,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            # 返信に失敗した場合はクールダウンを消費せず、後続のメッセージで再試行できるようにする。
            self._release_cooldown(cooldown_keys, now)
            logger.warning("自動応答の返信に失敗しました guild=%s channel=%s rule=%s", guild.id, channel_id, rule.id)
            return
        try:
            await autoresponder.increment_hits(self.bot.db, guild.id, rule.id)
        except Exception:
            logger.exception("自動応答のヒット数を更新できませんでした guild=%s rule=%s", guild.id, rule.id)
        await self._record_event(
            guild.id,
            event_type="autoresponder_reply",
            actor_name="自動応答",
            channel_id=channel_id,
            message_id=message.id,
            detail={
                "summary": f"自動応答を返信しました（ルール #{rule.id}・{rule.type_label}）",
                "rule_id": rule.id,
                "trigger_type": rule.trigger_type,
                "dry_run": False,
            },
        )

    # -- 状態 Embed -----------------------------------------------------------
    async def _status_embed(self, guild: discord.Guild) -> discord.Embed:
        settings = await autoresponder.get_settings(self.bot.db, guild.id)
        rules = await autoresponder.list_rules(self.bot.db, guild.id)
        guild_settings = await get_guild_settings(self.bot.db, guild.id)
        active_rules = sum(1 for rule in rules if rule.enabled)
        hits = sum(rule.hits for rule in rules)
        embed = info_embed(
            "自動応答（Auto-Responder）",
            "メッセージのキーワードに一致したら定型文を自動で返信します（ギルドごとの opt-in・既定 OFF）。",
        )
        embed.add_field(
            name="状態",
            value="✅ 有効" if settings.enabled else "⏸️ 無効（既定 OFF）",
            inline=True,
        )
        embed.add_field(
            name="ルール",
            value=f"{len(rules)} / {autoresponder.MAX_RULES_PER_GUILD} 件（有効 {active_rules}・返信 {hits} 回）",
            inline=True,
        )
        embed.add_field(name="クールダウン", value=f"{settings.cooldown_seconds} 秒", inline=True)
        embed.add_field(
            name="除外ロール",
            value=_id_list_mentions(settings.excluded_role_ids, kind="role"),
            inline=True,
        )
        embed.add_field(
            name="除外チャンネル",
            value=_id_list_mentions(settings.excluded_channel_ids, kind="channel"),
            inline=True,
        )
        embed.add_field(
            name="許可ロール",
            value=(
                _id_list_mentions(settings.required_role_ids, kind="role")
                if settings.required_role_ids
                else "なし（全員）"
            ),
            inline=True,
        )
        embed.add_field(
            name="ドライラン（管理設定）",
            value="ON（記録のみ・送信しません）" if guild_settings.dry_run else "OFF（本番）",
            inline=False,
        )
        embed.add_field(
            name="使い方",
            value=(
                "`/autorespond add 種別 トリガー 返信本文` で追加（種別: contains / exact / startswith / regex）、"
                "`/autorespond list` で一覧、`/autorespond remove 番号` で削除、`/autorespond toggle on` で有効化します。\n"
                "返信本文では `{user}` `{mention}` `{server}` `{channel}` が使えます。メンションは飛びません。"
            ),
            inline=False,
        )
        embed.set_footer(text=f"設定の世代: {settings.revision}")
        return embed

    # -- コマンド -------------------------------------------------------------
    @hybrid_group(
        name="autorespond",
        description="キーワード自動応答（ルール・ON/OFF・除外・判定テスト）を管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @moderator_only()
    async def autorespond_group(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        await personal_reply(ctx, embed=await self._status_embed(ctx.guild))

    @group_command(autorespond_group, name="status", description="自動応答の設定とルール数を表示します。")
    @commands.guild_only()
    @moderator_only()
    async def autorespond_status(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        await personal_reply(ctx, embed=await self._status_embed(ctx.guild))

    @group_command(autorespond_group, name="toggle", description="自動応答を ON / OFF にします。")
    @app_commands.describe(state="on で有効、off で無効（省略時は切り替え）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def autorespond_toggle(self, ctx: commands.Context, state: str | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            target = parse_toggle_state(state)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        current = await autoresponder.get_settings(self.bot.db, guild.id)
        enabling = (not current.enabled) if target is None else target
        if enabling == current.enabled:
            body = "すでに ON になっています。" if enabling else "すでに OFF になっています。"
            await ctx.reply(embed=info_embed("変更ありません", body), mention_author=False)
            return
        try:
            updated = await autoresponder.update_settings(
                self.bot.db,
                guild.id,
                enabled=enabling,
                expected_revision=current.revision,
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました",
                    "ほかの操作で設定が変わっています。もう一度 `/autorespond status` で確認してから操作してください。",
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        self.invalidate_cache(guild.id)
        if updated.enabled:
            rules = await autoresponder.list_rules(self.bot.db, guild.id)
            count = len(rules)
            summary = "自動応答を有効にしました。"
            body = summary + (
                f"\n登録済みのルールは {count} 件です。"
                if count
                else "\nルールが 0 件です。`/autorespond add` で追加してください。"
            )
        else:
            summary = "自動応答を無効にしました。"
            body = summary
        await self._record_admin(guild, ctx.author, summary=summary)
        await ctx.reply(embed=success_embed("設定を変更しました", body), mention_author=False)

    @group_command(autorespond_group, name="add", description="キーワード自動応答のルールを追加します。")
    @app_commands.describe(
        trigger_type="トリガー種別（部分一致 / 完全一致 / 前方一致 / 正規表現）",
        trigger="トリガー（一致させたい語句・正規表現。1〜100 文字）",
        reply="一致したときに返信する本文（1800 文字まで・{user} などの変数可）",
    )
    @app_commands.choices(trigger_type=TRIGGER_TYPE_CHOICES)
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def autorespond_add(
        self,
        ctx: commands.Context,
        trigger_type: str,
        trigger: str,
        *,
        reply: str,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        current = await autoresponder.get_settings(self.bot.db, guild.id)
        try:
            rule = await autoresponder.add_rule(
                self.bot.db,
                guild.id,
                trigger_type=trigger_type,
                trigger=trigger,
                reply=reply,
                created_by=ctx.author.id,
                expected_revision=current.revision,
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました",
                    "ほかの操作で設定が変わっています。もう一度 `/autorespond list` で確認してから追加してください。",
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("追加できません", str(error)), mention_author=False)
            return
        self.invalidate_cache(guild.id)
        summary = f"自動応答のルールを追加: #{rule.id}（{rule.type_label}）{rule.trigger}"
        await self._record_admin(guild, ctx.author, summary=summary)
        body = (
            f"#{rule.id}（{rule.type_label}）`{_clip(rule.trigger, 100)}` を追加しました。\n"
            f"返信本文: {_clip(rule.reply, 300)}"
        )
        if not current.enabled:
            body += "\nまだ自動応答は OFF です。`/autorespond toggle on` で有効にしてください。"
        await ctx.reply(embed=success_embed("ルールを追加しました", body), mention_author=False)

    @group_command(autorespond_group, name="remove", description="自動応答のルールを削除します。")
    @app_commands.describe(rule_id="削除するルールの番号（`/autorespond list` で確認）")
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def autorespond_remove(self, ctx: commands.Context, rule_id: int) -> None:
        guild = ctx.guild
        assert guild is not None
        current = await autoresponder.get_settings(self.bot.db, guild.id)
        try:
            removed = await autoresponder.remove_rule(
                self.bot.db,
                guild.id,
                rule_id,
                updated_by=ctx.author.id,
                expected_revision=current.revision,
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/autorespond list` で確認してから削除してください。"
                ),
                mention_author=False,
            )
            return
        if removed is None:
            await ctx.reply(
                embed=error_embed(
                    "見つかりません", "その番号のルールは登録されていません。`/autorespond list` で確認してください。"
                ),
                mention_author=False,
            )
            return
        self.invalidate_cache(guild.id)
        summary = f"自動応答のルールを削除: #{removed.id}（{removed.type_label}）{removed.trigger}"
        await self._record_admin(guild, ctx.author, summary=summary)
        await ctx.reply(
            embed=success_embed(
                "ルールを削除しました",
                f"#{removed.id}（{removed.type_label}）`{_clip(removed.trigger, 100)}` を削除しました。",
            ),
            mention_author=False,
        )

    @group_command(autorespond_group, name="list", description="登録されている自動応答のルール一覧を表示します。")
    @commands.guild_only()
    @moderator_only()
    async def autorespond_list(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        rules = await autoresponder.list_rules(self.bot.db, ctx.guild.id)
        embed = info_embed("自動応答のルール一覧", f"登録数: {len(rules)} / {autoresponder.MAX_RULES_PER_GUILD} 件")
        if not rules:
            embed.add_field(
                name="ルールなし",
                value="`/autorespond add 種別 トリガー 返信本文` で追加できます（種別: contains / exact / startswith / regex）。",
                inline=False,
            )
        for rule in rules[:25]:
            reply_preview = _clip(rule.reply.replace("\n", " "), 200)
            value = (
                f"種別: {rule.type_label} ・ {rule.trigger_type}\n"
                f"トリガー: `{_clip(rule.trigger, 100)}`\n"
                f"返信: {reply_preview}\n"
                f"状態: {'✅ 有効' if rule.enabled else '⏸️ 無効'} ・ 返信 {rule.hits} 回"
            )
            embed.add_field(name=f"#{rule.id}", value=_clip(value, 1024), inline=False)
        if len(rules) > 25:
            embed.set_footer(text=f"25 件まで表示しています（全部で {len(rules)} 件）")
        await personal_reply(ctx, embed=embed, force_ephemeral=True)

    @group_command(
        autorespond_group, name="cooldown", description="同じルールの連続返信を抑えるクールダウン秒数を設定します。"
    )
    @app_commands.describe(seconds="クールダウン秒数（0〜3600・0 で無効・範囲外はクランプ）")
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def autorespond_cooldown(self, ctx: commands.Context, seconds: int) -> None:
        guild = ctx.guild
        assert guild is not None
        current = await autoresponder.get_settings(self.bot.db, guild.id)
        try:
            updated = await autoresponder.update_settings(
                self.bot.db,
                guild.id,
                cooldown_seconds=seconds,
                expected_revision=current.revision,
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/autorespond status` で確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        self.invalidate_cache(guild.id)
        note = ""
        if updated.cooldown_seconds != seconds:
            note = f"\n{autoresponder.MIN_COOLDOWN_SECONDS}〜{autoresponder.MAX_COOLDOWN_SECONDS} 秒の範囲に収まるよう {updated.cooldown_seconds} 秒にクランプしました。"
        summary = f"自動応答のクールダウンを {updated.cooldown_seconds} 秒に変更"
        await self._record_admin(guild, ctx.author, summary=summary)
        await ctx.reply(
            embed=success_embed(
                "設定を変更しました", f"クールダウンを {updated.cooldown_seconds} 秒にしました。{note}"
            ),
            mention_author=False,
        )

    @group_command(
        autorespond_group,
        name="exclude",
        description="自動応答の対象外にするロール・チャンネルを設定します（省略時は現在の除外を表示）。",
    )
    @app_commands.describe(
        role="対象外にするロール",
        channel="対象外にするチャンネル",
        state="on=除外に追加 / off=除外から削除（省略時は切り替え）",
    )
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def autorespond_exclude(
        self,
        ctx: commands.Context,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
        state: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        if role is None and channel is None:
            await personal_reply(ctx, embed=await self._status_embed(guild))
            return
        try:
            target_state = parse_toggle_state(state)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        if role is not None and role.id == guild.id:
            await ctx.reply(
                embed=error_embed(
                    "指定できません", "@everyone は除外ロールに指定できません（全員が対象外になります）。"
                ),
                mention_author=False,
            )
            return
        current = await autoresponder.get_settings(self.bot.db, guild.id)
        roles = list(current.excluded_role_ids)
        channels = list(current.excluded_channel_ids)
        lines: list[str] = []
        if role is not None:
            was = role.id in roles
            want = (not was) if target_state is None else target_state
            if want == was:
                lines.append(f"ロール {role.mention} は{'すでに除外されています' if want else '除外されていません'}。")
            elif want:
                roles.append(role.id)
                lines.append(f"ロール {role.mention} を除外に追加しました。")
            else:
                roles.remove(role.id)
                lines.append(f"ロール {role.mention} を除外から削除しました。")
        if channel is not None:
            was = channel.id in channels
            want = (not was) if target_state is None else target_state
            if want == was:
                lines.append(
                    f"チャンネル {channel.mention} は{'すでに除外されています' if want else '除外されていません'}。"
                )
            elif want:
                channels.append(channel.id)
                lines.append(f"チャンネル {channel.mention} を除外に追加しました。")
            else:
                channels.remove(channel.id)
                lines.append(f"チャンネル {channel.mention} を除外から削除しました。")
        if roles == current.excluded_role_ids and channels == current.excluded_channel_ids:
            await ctx.reply(embed=info_embed("変更ありません", "\n".join(lines)), mention_author=False)
            return
        try:
            await autoresponder.update_settings(
                self.bot.db,
                guild.id,
                excluded_role_ids=roles,
                excluded_channel_ids=channels,
                expected_revision=current.revision,
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/autorespond status` で確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        self.invalidate_cache(guild.id)
        await self._record_admin(guild, ctx.author, summary="自動応答の除外設定を変更", changes=lines)
        await ctx.reply(embed=success_embed("除外設定を変更しました", "\n".join(lines)), mention_author=False)

    @group_command(
        autorespond_group,
        name="allow",
        description="自動応答に反応する許可ロールを設定します（空なら全員・設定するとそのいずれかを持つ人だけ）。",
    )
    @app_commands.describe(
        role="許可ロール（省略時は現在の許可ロールを表示）",
        state="on=許可に追加 / off=許可から削除（省略時は切り替え）",
    )
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @moderator_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def autorespond_allow(
        self,
        ctx: commands.Context,
        role: discord.Role | None = None,
        state: str | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        current = await autoresponder.get_settings(self.bot.db, guild.id)
        if role is None:
            await ctx.reply(
                embed=info_embed(
                    "許可ロール",
                    "現在: " + _id_list_mentions(current.required_role_ids, kind="role"),
                ),
                mention_author=False,
            )
            return
        try:
            target_state = parse_toggle_state(state)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        if role.id == guild.id:
            await ctx.reply(
                embed=error_embed("指定できません", "@everyone は許可ロールに指定できません（役割を絞れません）。"),
                mention_author=False,
            )
            return
        roles = list(current.required_role_ids)
        was = role.id in roles
        want = (not was) if target_state is None else target_state
        if want == was:
            body = f"ロール {role.mention} は{'すでに許可されています' if want else '許可されていません'}。"
            await ctx.reply(embed=info_embed("変更ありません", body), mention_author=False)
            return
        if want:
            roles.append(role.id)
            line = f"ロール {role.mention} を許可に追加しました。"
        else:
            roles.remove(role.id)
            line = f"ロール {role.mention} を許可から削除しました。"
        try:
            await autoresponder.update_settings(
                self.bot.db,
                guild.id,
                required_role_ids=roles,
                expected_revision=current.revision,
            )
        except RevisionConflict:
            await ctx.reply(
                embed=warning_embed(
                    "設定が変わりました", "もう一度 `/autorespond status` で確認してから操作してください。"
                ),
                mention_author=False,
            )
            return
        except ValueError as error:
            await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
            return
        self.invalidate_cache(guild.id)
        if roles:
            line += "\n（許可ロールが設定されている間は、そのいずれかを持つメンバーだけに反応します）"
        else:
            line += "\n（許可ロールが空なので全員に反応します）"
        await self._record_admin(guild, ctx.author, summary="自動応答の許可ロールを変更", changes=[line])
        await ctx.reply(embed=success_embed("許可ロールを変更しました", line), mention_author=False)

    @group_command(
        autorespond_group,
        name="test",
        description="入力した文章が現在の自動応答ルールに一致するかテストします（実行した人だけに表示）。",
    )
    @app_commands.describe(text="判定を試す文章（1000 文字まで）")
    @commands.guild_only()
    @moderator_only()
    async def autorespond_test(self, ctx: commands.Context, *, text: str) -> None:
        guild = ctx.guild
        assert guild is not None
        if len(text) > autoresponder.MAX_TEST_CHARS:
            await ctx.reply(
                embed=error_embed(
                    "文章が長すぎます", f"テストできる文章は {autoresponder.MAX_TEST_CHARS} 文字以内にしてください。"
                ),
                mention_author=False,
            )
            return
        try:
            settings = await autoresponder.get_settings(self.bot.db, guild.id)
            rules = await autoresponder.list_rules(self.bot.db, guild.id)
            guild_settings = await get_guild_settings(self.bot.db, guild.id)
        except Exception:
            logger.exception("自動応答の判定テストに失敗しました guild=%s", guild.id)
            await ctx.reply(
                embed=error_embed(
                    "確認できませんでした",
                    "自動応答の設定を読み込めませんでした。時間をおいてもう一度お試しください。",
                ),
                mention_author=False,
            )
            return
        parent_id = getattr(ctx.channel, "parent_id", None)
        result = autoresponder.preview(
            settings,
            rules,
            text,
            channel_id=getattr(ctx.channel, "id", None),
            parent_id=parent_id if isinstance(parent_id, int) else None,
        )
        rule: autoresponder.AutoresponderRule | None = result["rule"]
        disabled_rule: autoresponder.AutoresponderRule | None = result["disabled_rule"]
        embed = info_embed("自動応答の判定テスト")
        if rule is None and disabled_rule is not None:
            embed.description = (
                f"無効（OFF）のルールに一致しました: #{disabled_rule.id}（{disabled_rule.type_label}）"
                f"`{_clip(disabled_rule.trigger, 100)}`"
            )
            embed.add_field(name="返信本文", value=_clip(disabled_rule.reply, 1024), inline=False)
            embed.add_field(name="動作", value="このルールは無効（OFF）です。有効にすると返信します。", inline=False)
        elif rule is None:
            embed.description = "一致しませんでした。"
        else:
            embed.description = f"一致しました: #{rule.id}（{rule.type_label}）`{_clip(rule.trigger, 100)}`"
            embed.add_field(name="返信本文", value=_clip(rule.reply, 1024), inline=False)
            if not settings.enabled:
                note = "自動応答は無効（OFF）のため、実際には返信しません。"
            elif result["channel_excluded"]:
                note = "このチャンネルは除外チャンネルのため、実際には返信しません。"
            elif guild_settings.dry_run:
                note = "ドライラン ON のため記録のみです（本番なら返信します）。"
            else:
                note = "本番なら返信します。"
            embed.add_field(name="動作", value=note, inline=False)
        embed.add_field(name="正規化した本文", value=_clip(result["normalized"] or "（空）", 1024), inline=False)
        if result["regex_normalized"] != result["normalized"]:
            embed.add_field(
                name="正規化した本文（正規表現用）",
                value=_clip(result["regex_normalized"] or "（空）", 1024),
                inline=False,
            )
        embed.set_footer(text="除外ロール・許可ロールは実行者によって変わるため、このテストでは判定に含めていません。")
        await personal_reply(ctx, embed=embed, force_ephemeral=True)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Autoresponder(bot))
