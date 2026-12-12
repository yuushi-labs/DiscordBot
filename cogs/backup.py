"""サーバー構成バックアップ（`backup`）: スナップショットの作成・一覧・詳細・削除と定期自動保存。

- 1 ギルドあたり合計 3 枠まで。手動（`manual`）は自動（`auto`）で押し出さない。
  3 枠すべてが手動のときは自動保存を見送り、理由を設定状態と監査ログに残す。
- 定期自動保存はギルドごとの明示 opt-in（既定 OFF・既定 24 時間・下限 6 時間）。
  前回の自動保存と同じ内容なら保存しない（`services/backup.py`）。
- `/backup delete` はサーバーオーナー限定。実行の直前にオーナーを再確認し、
  永続 View の確認 Button を挟む（状態は `view_states` に保存する）。
- メッセージ履歴・メンバーのロール付与・BAN・招待・Webhook・絵文字は対象外。
  対象外の文言は `services/backup.py` の `OUT_OF_SCOPE_TEXT` を唯一の出どころにする。

判定・DB 操作は `services/backup.py` にあり、この Cog は Discord の見せ方と操作、
スナップショットの組み立て（`cogs/ui.py` の `snapshot_payload`）だけを持つ（SPEC 9.15）。
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.ui import (
    ephemeral_public_enabled,
    error_embed,
    field,
    info_embed,
    parse_toggle_state,
    personal_reply,
    snapshot_payload,
    success_embed,
    toggle_state_choices,
    warning_embed,
)
from services import backup as backup_service
from services import logging as audit_service
from services import view_state

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 自動保存の期限チェック間隔（時間）。実際に保存するかはギルドごとの設定で決まる。
AUTO_CHECK_HOURS = 1
# 削除確認 Button の状態（`view_states` の種別）。
DELETE_KIND = "backup_delete"
# `/backup show` でロール名を並べるときの上限（Embed の 1 フィールド 1024 文字対策）。
SHOW_ROLE_LIMIT = 15
SHOW_ROLE_BUDGET = 1000
# 一覧の 1 ページに出す件数（旧バージョンで増えた分もページで全部たどれるようにする）。
LIST_PAGE_SIZE = 10
# 一覧の Embed の合計文字数の目安。
LIST_EMBED_BUDGET = 4000
# `/backup` のサブコマンド（プレフィックスの打ち間違い案内と一致をテストで確認する）。
BACKUP_SUBCOMMANDS = ("create", "list", "show", "preview", "diff", "delete", "auto")
# `/backup preview` の Embed に並べる件数の上限（1024 文字 / 25 フィールド / 6000 文字対策）。
PREVIEW_NAME_LIMIT = 10
PREVIEW_UPDATE_LIMIT = 8
PREVIEW_STRIP_LIMIT = 10
PREVIEW_EMBED_BUDGET = 5200


def _safe_text(value: Any) -> str:
    """利用者由来の表示名を Embed に入れる前に無害化する。"""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def _format_time(value: str | None) -> str:
    if not value:
        return "—"
    try:
        return discord.utils.format_dt(datetime.fromisoformat(value), "f")
    except (TypeError, ValueError):
        return "—"


def _format_size(size: int | None) -> str:
    if size is None:
        return "—"
    if size < 1024:
        return f"{size} B"
    return f"{size / 1024:.1f} KB"


def _format_hash(value: str | None) -> str:
    return f"`{value[:16]}…`" if value else "—（旧形式）"


def _kind_badge(kind: str) -> str:
    return "🖐️ 手動" if kind == backup_service.KIND_MANUAL else "🕒 自動"


def _created_by(value: int | None) -> str:
    return f"<@{value}>" if value else "—（記録なし）"


def _channel_breakdown(payload: dict[str, Any]) -> str:
    """payload のチャンネル種別の件数を「テキスト 3 / ボイス 2」の形にする。"""
    labels = {
        "text": "テキスト",
        "voice": "ボイス",
        "category": "カテゴリ",
        "stage_voice": "ステージ",
        "news": "お知らせ",
        "forum": "フォーラム",
    }
    counts: dict[str, int] = {}
    channels = payload.get("channels")
    if not isinstance(channels, list):
        return "—"
    for channel in channels:
        if not isinstance(channel, dict):
            continue
        kind = str(channel.get("type") or "unknown")
        counts[kind] = counts.get(kind, 0) + 1
    if not counts:
        return "なし"
    return " / ".join(f"{labels.get(kind, kind)} {count}" for kind, count in sorted(counts.items()))


def _remaining_slots(manual: int, auto: int) -> str:
    total = manual + auto
    return f"手動 {manual} / 自動 {auto}（合計 {total}/{backup_service.MAX_SLOTS}）"


# --------------------------------------------------------------------------- #
# 復元プレビュー（ドライラン差分）の表示
# --------------------------------------------------------------------------- #
def _to_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _actor_top_position(ctx: commands.Context, guild: discord.Guild) -> int | None:
    """実行者の最上位ロールの位置（オーナー・管理者は階層の制限なしで `None`）。"""
    author = ctx.author
    if getattr(author, "id", None) == getattr(guild, "owner_id", None):
        return None
    permissions = getattr(author, "guild_permissions", None)
    if permissions is not None and getattr(permissions, "administrator", False):
        return None
    top_role = getattr(author, "top_role", None)
    return _to_int_or_none(getattr(top_role, "position", None))


def _hidden_channel_ids(guild: discord.Guild, author: Any) -> set[int]:
    """実行者が閲覧できないチャンネルの ID（プレビューで名前を伏せる）。

    判定できないときは伏せる（fail-closed）。`manage_guild` を持つだけの人が、自分に見えない
    非公開チャンネルの名前を差分から知ることはできない。
    """
    hidden: set[int] = set()
    for channel in getattr(guild, "channels", None) or []:
        channel_id = getattr(channel, "id", None)
        permissions_for = getattr(channel, "permissions_for", None)
        if channel_id is None:
            continue
        if not callable(permissions_for):
            continue
        try:
            if not permissions_for(author).view_channel:
                hidden.add(int(channel_id))
        except Exception:  # noqa: BLE001 - 判定できないときは伏せる
            hidden.add(int(channel_id))
    return hidden


def _joined_names(names: list[str], limit: int = PREVIEW_NAME_LIMIT) -> str:
    """名前を「A、B、C …ほか N 件」の形にする（多すぎても 1 行に収める）。"""
    shown = [_safe_text(name) for name in names[:limit]]
    text = "、".join(shown)
    if len(names) > limit:
        text += f" …ほか {len(names) - limit} 件"
    return text or "なし"


def _named_list(items: list[Any], limit: int = PREVIEW_NAME_LIMIT) -> str:
    return _joined_names([item.name for item in items], limit)


def _limited_lines(lines: list[str], limit: int) -> str:
    """行を上限まで並べ、残りは「…ほか N 件」にする。"""
    shown = lines[:limit]
    text = "\n".join(shown)
    if len(lines) > len(shown):
        text += f"\n…ほか {len(lines) - len(shown)} 件"
    return text or "なし"


class _EmbedWriter:
    """Embed の上限（1 フィールド 1024 文字・25 フィールド・合計 6000 文字）に収める。"""

    def __init__(self, embed: discord.Embed, budget: int = PREVIEW_EMBED_BUDGET) -> None:
        self.embed = embed
        self.budget = budget
        self.used = len(embed.title or "") + len(embed.description or "")
        self.dropped = False

    def add(self, name: str, value: str) -> bool:
        """1 フィールドを追加する。切り詰めたときは `dropped` にしてフッターで知らせる。"""
        if len(self.embed.fields) >= 25:
            self.dropped = True
            return False
        room = self.budget - self.used - len(name) - 2
        if room <= 20:
            self.dropped = True
            return False
        # `field()` の 1024 文字と残りの予算の小さい方で切る。切ったら必ず知らせる。
        limit = min(1024, room)
        text = value
        if len(text) > limit:
            text = text[: max(0, limit - 1)] + "…"
            self.dropped = True
        field(self.embed, name, text)
        self.used += len(name) + len(text)
        return True


def preview_embed(snapshot: backup_service.Backup, preview: backup_service.BackupPreview) -> discord.Embed:
    """ドライラン差分の Embed を組み立てる（秘密値は表示しない）。

    名前・件数・変更の種類だけを見せ、チャンネルのトピック本文や権限のビット列、
    Webhook URL などは出さない（`services/backup.py` も値を持ち込まない）。
    """
    description = (
        f"バックアップ `#{snapshot.id}`（{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}）を"
        "安全モードで復元したときの差分です。\n"
        f"作成 {len(preview.creates)} 件・更新 {len(preview.updates)} 件・"
        f"変更なし {len(preview.unchanged)} 件・スキップ {len(preview.skips)} 件・"
        f"剥離 {preview.stripped_count} 件\n"
    )
    if preview.has_changes:
        description += "この表示はサーバーにも DB にも何も書き込みません。"
    elif preview.skips:
        description += "復元してもサーバーは変わりません（差分はすべてスキップされます）。"
    else:
        description += "今の構成との差分はありません（このバックアップはサーバーにも DB にも何も変更しません）。"
    embed = info_embed(f"🔍 復元プレビュー（ドライラン）#{snapshot.id}", description)
    writer = _EmbedWriter(embed)

    for kind, label in (
        (backup_service.PREVIEW_KIND_ROLE, "ロール"),
        (backup_service.PREVIEW_KIND_CATEGORY, "カテゴリ"),
        (backup_service.PREVIEW_KIND_CHANNEL, "チャンネル"),
    ):
        items = preview.creates_of(kind)
        writer.add(f"作成（{label}）", f"{len(items)} 件\n{_named_list(items)}" if items else "なし")

    role_updates = [change for change in preview.updates if change.item.kind == backup_service.PREVIEW_KIND_ROLE]
    other_updates = [change for change in preview.updates if change.item.kind != backup_service.PREVIEW_KIND_ROLE]
    for title, entries in (("更新（ロール）", role_updates), ("更新（カテゴリ・チャンネル）", other_updates)):
        if not entries:
            continue
        lines = [f"{_safe_text(entry.item.name)}: {_safe_text(' / '.join(entry.changes))}" for entry in entries]
        writer.add(title, _limited_lines(lines, PREVIEW_UPDATE_LIMIT))

    if preview.stripped:
        lines = []
        for strip in preview.stripped:
            if strip.target_kind == "channel":
                label = f"#{strip.channel_name or strip.channel_id} → {strip.role_name}"
            else:
                label = strip.role_name
            lines.append(f"{_safe_text(label)}: {', '.join(strip.permissions)}")
        writer.add(
            "⚠️ 剥離される危険権限",
            _limited_lines(lines, PREVIEW_STRIP_LIMIT) + "\n" + backup_service.PREVIEW_STRIP_NOTICE,
        )

    if preview.skips:
        lines = []
        for reason, label in backup_service.SKIP_REASON_LABELS.items():
            skips = [skip for skip in preview.skips if skip.reason == reason]
            if not skips:
                continue
            lines.append(f"{label}: {len(skips)} 件（{_joined_names([skip.item.name for skip in skips])}）")
        writer.add("スキップ", _limited_lines(lines, len(lines)))

    writer.add(
        "変更なし",
        f"ロール {len(preview.unchanged_of(backup_service.PREVIEW_KIND_ROLE))} 件・"
        f"カテゴリ {len(preview.unchanged_of(backup_service.PREVIEW_KIND_CATEGORY))} 件・"
        f"チャンネル {len(preview.unchanged_of(backup_service.PREVIEW_KIND_CHANNEL))} 件",
    )
    writer.add("注記", "\n".join(f"・{note}" for note in preview.notes))
    writer.add("対象外", backup_service.OUT_OF_SCOPE_TEXT)
    if writer.dropped:
        embed.set_footer(text="文字数の上限のため、一部の項目は表示を省略しました。")
    return embed


class GuildOwnerOnly(commands.CheckFailure):
    """サーバーオーナー以外が実行したときのチェック失敗（`user_message` をそのまま案内する）。

    `commands.CheckFailure` の既定メッセージは英語の内部名を含むため、`main.py` は
    `user_message` がある場合だけそれを表示し、それ以外は日本語の定型文にする。
    """

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


def guild_owner_only():
    """そのサーバーのオーナーだけに許可するチェック。

    Bot オーナー（`@commands.is_owner()`）ではない。押された時点の
    `guild.owner_id` で判定し、スラッシュ・プレフィックスの両方に同じ条件をかける。
    """

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return False
        if ctx.author.id != ctx.guild.owner_id:
            raise GuildOwnerOnly("バックアップの削除はサーバーオーナーだけが行えます。")
        return True

    return commands.check(predicate)


class BackupDeleteView(discord.ui.View):
    """`/backup delete` の確認 Button（永続 View）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="バックアップを削除", style=discord.ButtonStyle.danger, custom_id="backup:delete:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.get(db, interaction.message.id)
        if state is None or state.kind != DELETE_KIND:
            await interaction.response.send_message(
                embed=error_embed(
                    "この確認はすでに処理されています", "`/backup list` で最新の状態を確認してください。"
                ),
                ephemeral=True,
            )
            return
        payload = state.payload or {}
        if int(payload.get("guild_id") or 0) != interaction.guild.id:
            await interaction.response.send_message(
                embed=error_embed("削除できません", "この確認は別のサーバーのものです。"),
                ephemeral=True,
            )
            return
        try:
            backup_id = int(payload.get("backup_id") or 0)
        except (TypeError, ValueError):
            backup_id = 0
        if backup_id <= 0:
            await interaction.response.send_message(
                embed=error_embed("削除できません", "確認の内容を読み取れませんでした。もう一度やり直してください。"),
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        claimed = await view_state.claim(db, interaction.message.id, DELETE_KIND)
        if claimed is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 取得（DB の待ち）のあいだにオーナーが移譲された場合に備え、削除の直前にもう一度見る。
        if interaction.user.id != interaction.guild.owner_id:
            await view_state.release_claim(db, interaction.message.id, token=claimed.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed("削除できません", "サーバーオーナーが変わったため、削除を中止しました。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            deleted = await backup_service.delete_snapshot(db, interaction.guild.id, backup_id)
        except Exception:
            logger.exception("バックアップを削除できませんでした guild=%s id=%s", interaction.guild.id, backup_id)
            await view_state.release_claim(db, interaction.message.id, token=claimed.payload.get("claim_token"))
            await interaction.edit_original_response(
                embed=error_embed("削除できませんでした", "時間をおいて、もう一度やり直してください。"), view=None
            )
            return
        if deleted is None:
            await view_state.delete(db, interaction.message.id)
            await interaction.edit_original_response(
                embed=info_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` は、この確認を作ったあとに削除されています。`/backup list` で確認してください。",
                ),
                view=None,
            )
            return
        await view_state.delete(db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed(
                "🗑️ バックアップを削除しました",
                f"ID `{deleted.id}`（{deleted.kind_label}・{_format_time(deleted.created_at)}）を削除しました。",
            ),
            view=None,
        )
        await record_backup_deleted(interaction.client, interaction.guild, deleted, interaction.user)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="backup:delete:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        await interaction.response.defer()
        state = await view_state.claim(db, interaction.message.id, DELETE_KIND, status=view_state.STATUS_CANCELED)
        if state is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            await view_state.delete(db, interaction.message.id)
        except Exception:
            logger.exception("削除確認の状態を片付けられませんでした message=%s", interaction.message.id)
        await interaction.edit_original_response(
            embed=info_embed("削除を中止しました", "バックアップはそのまま残しています。"), view=None
        )


async def _ensure_guild_owner(interaction: discord.Interaction) -> bool:
    """押した人がこのサーバーのオーナーか（毎回、今の `owner_id` で検証する）。"""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            embed=error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"), ephemeral=True
        )
        return False
    if interaction.user.id != interaction.guild.owner_id:
        await interaction.response.send_message(
            embed=error_embed("削除できません", "バックアップの削除はサーバーオーナーだけが行えます。"),
            ephemeral=True,
        )
        return False
    return True


async def audit_event(
    bot: Any,
    guild: discord.Guild,
    event_type: str,
    *,
    actor_id: int | None = None,
    actor_name: str | None = None,
    detail: dict[str, Any] | None = None,
    notify: discord.Embed | None = None,
) -> None:
    """詳細監査ログが ON のギルドだけ記録し、必要なら管理ログチャンネルへも送る。

    保存・設定変更・削除のあとは、Discord への返信より先にこれを呼ぶ（返信が失敗しても
    記録が残るように）。バックアップの作成は `/backup create` と `/setup` の
    ダッシュボードの両方から来るため、記録もここに 1 つだけ置く。
    """
    config = await backup_service.record_audit(
        bot.db,
        guild.id,
        event_type,
        actor_id=actor_id,
        actor_name=actor_name,
        detail=detail,
    )
    if config is None or notify is None:
        return
    # 通知の直前に設定を読み直す（記録の後に OFF・送信先変更されても古い宛先へ送らない）。
    try:
        live = await audit_service.get_config(bot.db, guild.id)
    except Exception:
        logger.exception("監査ログの設定を読み直せませんでした guild=%s", guild.id)
        return
    if not live.enabled or live.log_channel_id is None:
        return
    await notify_log_channel(guild, live, notify)


async def notify_log_channel(guild: discord.Guild, config: audit_service.LoggingConfig, embed: discord.Embed) -> None:
    """管理ログチャンネルへ通知する（公開チャンネルに変わっていたら送らない）。"""
    if config.log_channel_id is None:
        return
    channel = guild.get_channel(config.log_channel_id)
    if not isinstance(channel, discord.TextChannel):
        return
    if channel.permissions_for(guild.default_role).view_channel:
        # 詳細監査ログと同じ基準（`@everyone` が見られるチャンネルには送らない）。
        logger.warning("管理ログチャンネルが公開のため通知しません guild=%s channel=%s", guild.id, channel.id)
        return
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        logger.warning("管理ログチャンネルへ通知できませんでした guild=%s channel=%s", guild.id, channel.id)


async def record_backup_deleted(bot: Any, guild: discord.Guild, deleted: backup_service.Backup, actor: Any) -> None:
    """削除を監査記録に残す。"""
    await audit_event(
        bot,
        guild,
        "backup_delete",
        actor_id=getattr(actor, "id", None),
        actor_name=str(actor),
        detail={
            "backup_id": deleted.id,
            "kind": deleted.kind,
            "created_at": deleted.created_at,
            "roles": deleted.role_count,
            "channels": deleted.channel_count,
        },
    )


class Backup(commands.Cog):
    """サーバー構成のバックアップ（最大 3 枠・定期自動保存）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # 定期自動保存の設定を「読んでから反転」する toggle をギルド単位で直列化する
        # （1 サーバーの遅い応答が他のサーバーの設定変更を待たせないように）。
        self._auto_locks: dict[int, asyncio.Lock] = {}

    def _auto_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._auto_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._auto_locks[guild_id] = lock
        return lock

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        # 削除確認 Button は再起動後も押せるように永続 View として登録する。
        self.bot.add_view(BackupDeleteView())
        # Bot の起動前（テスト・リロード）は開始しない。`on_ready` で始める。
        if self.bot.is_ready() and not self.auto_save_loop.is_running():
            self.auto_save_loop.start()

    async def cog_unload(self) -> None:
        if self.auto_save_loop.is_running():
            self.auto_save_loop.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.auto_save_loop.is_running():
            self.auto_save_loop.start()

    @tasks.loop(hours=AUTO_CHECK_HOURS)
    async def auto_save_loop(self) -> None:
        """期限が来たギルドの自動保存を 1 時間おきに確認する（保存可否はギルド設定）。"""
        try:
            due = await backup_service.due_guilds(self.bot.db)
        except Exception:
            logger.exception("自動保存の期限を確認できませんでした")
            return
        for guild_id in due:
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.unavailable:
                # Bot が抜けたギルドの設定は残る（再参加したら再開できる）。触らない。
                continue
            try:
                payload = snapshot_payload(guild)
                result = await backup_service.create_auto_snapshot(self.bot.db, guild_id=guild.id, payload=payload)
            except Exception:
                logger.exception("自動保存に失敗しました guild=%s", guild.id)
                continue
            if result.status == backup_service.AUTO_CREATED:
                logger.info("構成バックアップを自動保存しました guild=%s id=%s", guild.id, result.backup.id)
            elif result.status in (backup_service.AUTO_BLOCKED, backup_service.AUTO_TOO_LARGE):
                logger.warning("自動保存を見送りました guild=%s status=%s", guild.id, result.status)
            await self._record_auto_result(guild, result)

    @auto_save_loop.before_loop
    async def before_auto_save_loop(self) -> None:
        await self.bot.wait_until_ready()

    # -- 監査ログ -------------------------------------------------------------
    async def _record_auto_result(self, guild: discord.Guild, result: backup_service.AutoSaveResult) -> None:
        if result.status == backup_service.AUTO_CREATED and result.backup is not None:
            backup = result.backup
            await audit_event(
                self.bot,
                guild,
                "backup_auto_saved",
                actor_id=self.bot.user.id if self.bot.user else None,
                actor_name=str(self.bot.user) if self.bot.user else None,
                detail={
                    "backup_id": backup.id,
                    "roles": backup.role_count,
                    "channels": backup.channel_count,
                    "size": backup.size_bytes,
                },
            )
            return
        if result.status not in (backup_service.AUTO_BLOCKED, backup_service.AUTO_TOO_LARGE):
            # 変更なし（保存しない）・OFF は通知しない（毎時うるさくなるため）。
            return
        await audit_event(
            self.bot,
            guild,
            "backup_auto_skipped",
            actor_id=self.bot.user.id if self.bot.user else None,
            actor_name=str(self.bot.user) if self.bot.user else None,
            detail={"status": result.status, "reason": result.reason},
            notify=warning_embed(
                "🕒 定期自動保存を見送りました",
                f"サーバー「{_safe_text(guild.name)}」の構成バックアップを自動保存できませんでした。\n\n"
                f"{result.reason or ''}\n\n"
                "`/backup list` と `/backup auto status` で状態を確認できます。",
            ),
        )

    # -- コマンド -------------------------------------------------------------
    @commands.hybrid_group(
        name="backup",
        description="サーバー構成のバックアップを保存・確認・削除します（最大3つ）。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def backup_group(self, ctx: commands.Context) -> None:
        """引数なし（`.!backup`）は構成バックアップの作成。

        知らないサブコマンド（例: `.!backup ls` の打ち間違い）では保存しない。
        グループは引数なし実行のために未一致の語も受け取るので、ここで弾く。
        """
        if ctx.subcommand_passed:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "サブコマンドが正しくありません",
                    f"`{_safe_text(ctx.subcommand_passed)}` は見つかりません。"
                    + "・".join(f"`{name}`" for name in BACKUP_SUBCOMMANDS)
                    + " のいずれかを指定してください。（スラッシュは `/backup create` など）",
                ),
            )
            return
        await self._create(ctx)

    @backup_group.command(name="create", description="今のサーバー構成をバックアップします（最大3つ）。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def create_command(self, ctx: commands.Context) -> None:
        await self._create(ctx)

    async def _create(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            return
        ephemeral = await ephemeral_public_enabled(ctx)
        await ctx.defer(ephemeral=ephemeral)
        try:
            snapshot = await backup_service.create_snapshot(
                self.bot.db,
                guild_id=guild.id,
                payload=snapshot_payload(guild),
                kind=backup_service.KIND_MANUAL,
                created_by=ctx.author.id,
            )
        except backup_service.BackupLimitReached as exc:
            await personal_reply(ctx, embed=warning_embed("バックアップを作成できません", str(exc)))
            return
        except backup_service.PayloadTooLarge as exc:
            await personal_reply(ctx, embed=error_embed("バックアップを作成できません", str(exc)))
            return
        except Exception:
            logger.exception("構成バックアップを作成できませんでした guild=%s", guild.id)
            await personal_reply(
                ctx,
                embed=error_embed("バックアップを作成できませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return
        # 保存できた時点で監査記録を残す（返信・集計が失敗しても記録を失わない）。
        await backup_service.record_created(
            self.bot.db, guild.id, snapshot, actor_id=ctx.author.id, actor_name=str(ctx.author)
        )
        try:
            manual, auto = await backup_service.slot_counts(self.bot.db, guild.id)
        except Exception:
            logger.exception("バックアップの枠を数えられませんでした guild=%s", guild.id)
            manual = auto = 0
        embed = success_embed(
            "💾 構成バックアップを保存しました",
            f"ID: `{snapshot.id}`（{_kind_badge(snapshot.kind)}）\n"
            f"ロール {snapshot.role_count} 件・チャンネル {snapshot.channel_count} 件・{_format_size(snapshot.size_bytes)}\n"
            f"枠: {_remaining_slots(manual, auto)}",
        )
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)

    @backup_group.command(name="list", description="保存済みのバックアップを一覧します（最大3つ）。")
    @app_commands.describe(page="ページ番号（1 から。1 ページ 10 件）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def list_command(self, ctx: commands.Context, page: int = 1) -> None:
        guild = ctx.guild
        if guild is None:
            return
        # 旧バージョンで 3 件を超えて保存されている場合も、ページで最後までたどれるようにする
        # （表示できないと、`/backup show` / `/backup delete` に渡す ID を知る手段が無くなる）。
        total = await backup_service.count_snapshots(self.bot.db, guild.id)
        pages = max(1, math.ceil(total / LIST_PAGE_SIZE))
        current = min(max(1, int(page)), pages)
        snapshots = await backup_service.list_snapshots(
            self.bot.db,
            guild.id,
            limit=LIST_PAGE_SIZE,
            offset=(current - 1) * LIST_PAGE_SIZE,
        )
        manual, auto = await backup_service.slot_counts(self.bot.db, guild.id)
        embed = info_embed("💾 構成バックアップ一覧", "")
        if not snapshots:
            embed.description = "まだバックアップはありません。`/backup create` で保存できます。"
        else:
            lines: list[str] = []
            for snapshot in snapshots:
                line = (
                    f"`#{snapshot.id}` {_kind_badge(snapshot.kind)} "
                    f"{_format_time(snapshot.created_at)}\n"
                    f"　ロール {snapshot.role_count}・チャンネル {snapshot.channel_count}・"
                    f"{_format_size(snapshot.size_bytes)} / 作成者 {_created_by(snapshot.created_by)}"
                )
                if len("\n".join(lines)) + len(line) > LIST_EMBED_BUDGET:
                    lines.append(f"…このページの残り {len(snapshots) - len(lines)} 件は表示できません。")
                    break
                lines.append(line)
            embed.description = "\n".join(lines)
            if total > backup_service.MAX_SLOTS:
                embed.description = (
                    embed.description + f"\n\n※ 旧バージョンで保存した分を含むため、合計 {total} 件あります。"
                    "不要なものを `/backup delete <id>` で削除すると 3 枠に戻ります。"
                )[:4096]
        field(
            embed,
            "枠",
            _remaining_slots(manual, auto)
            + "\n手動は自動保存で消えません。削除は `/backup delete <id>`（サーバーオーナー）。",
            inline=False,
        )
        field(embed, "詳細", "`/backup show <id>` で内容を確認できます。", inline=False)
        field(
            embed, "ページ", f"{current}/{pages} ページ（合計 {total} 件・1 ページ {LIST_PAGE_SIZE} 件）", inline=False
        )
        if pages > 1:
            field(embed, "次のページ", f"`/backup list page:{min(current + 1, pages)}`", inline=False)
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)

    @backup_group.command(name="show", description="バックアップの詳細を表示します。")
    @app_commands.describe(backup_id="バックアップの ID（`/backup list` で確認できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def show_command(self, ctx: commands.Context, backup_id: int) -> None:
        guild = ctx.guild
        if guild is None:
            return
        snapshot = await backup_service.get_snapshot(self.bot.db, guild.id, backup_id)
        if snapshot is None:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` のバックアップはありません。`/backup list` で確認してください。",
                ),
            )
            return
        embed = info_embed(
            f"💾 バックアップ #{snapshot.id}",
            f"{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}",
        )
        field(embed, "作成者", _created_by(snapshot.created_by))
        field(embed, "ロール", f"{snapshot.role_count} 件")
        field(embed, "チャンネル", f"{snapshot.channel_count} 件")
        field(embed, "内訳", _channel_breakdown(snapshot.payload))
        field(embed, "サイズ", _format_size(snapshot.size_bytes))
        field(embed, "ハッシュ", _format_hash(snapshot.payload_hash))
        field(embed, "形式", f"v{snapshot.schema_version}" if snapshot.schema_version else "旧形式")
        roles = snapshot.payload.get("roles")
        if isinstance(roles, list) and roles:
            # 並び順は保存時に ID 順へ正規化されるので、表示は position の高い順に直す。
            # 文字数の上限で切られても上位のロールが欠けないよう、高い順に詰める。
            named = [role for role in roles if isinstance(role, dict) and role.get("name")]
            named.sort(key=lambda role: int(role.get("position") or 0), reverse=True)
            shown: list[str] = []
            used = 0
            for role in named:
                name = _safe_text(role["name"])
                cost = len(name) + (1 if shown else 0)  # 区切りの「、」
                if len(shown) >= SHOW_ROLE_LIMIT or used + cost > SHOW_ROLE_BUDGET:
                    break
                shown.append(name)
                used += cost
            label = f"ロール名（{len(named)} 件中 {len(shown)} 件・位置の高い順）"
            field(embed, label, "、".join(shown) or "—", inline=False)
        field(embed, "種別の意味", "手動 = `/backup create`・自動 = 定期自動保存", inline=False)
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)

    @backup_group.command(
        name="preview", description="バックアップを復元したときの差分を表示します（サーバーは変更しません）。"
    )
    @app_commands.describe(backup_id="バックアップの ID（`/backup list` で確認できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def preview_command(self, ctx: commands.Context, backup_id: int) -> None:
        await self._show_preview(ctx, backup_id)

    @backup_group.command(
        name="diff", description="復元したときの差分を表示します（preview と同じ・サーバーは変更しません）。"
    )
    @app_commands.describe(backup_id="バックアップの ID（`/backup list` で確認できます）")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def diff_command(self, ctx: commands.Context, backup_id: int) -> None:
        await self._show_preview(ctx, backup_id)

    async def _show_preview(self, ctx: commands.Context, backup_id: int) -> None:
        """ドライラン差分を計算して表示する。**DB にも Discord にも書き込まない**。

        読み取りはバックアップ 1 行とギルドの状態（メモリ上のキャッシュ）だけ。
        `build_preview()` は純粋関数で、Embed を作って返信する以外の処理はしない。
        """
        guild = ctx.guild
        if guild is None:
            return
        # 他ギルドの ID はここで見つからない（`get_snapshot` が guild_id で絞る）。
        snapshot = await backup_service.get_snapshot(self.bot.db, guild.id, backup_id)
        if snapshot is None:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` のバックアップはありません。`/backup list` で確認してください。",
                ),
            )
            return
        try:
            backup_service.ensure_same_guild(snapshot.payload, guild.id)
        except backup_service.BackupError as exc:
            await personal_reply(ctx, embed=error_embed("復元プレビューを表示できません", str(exc)))
            return

        me = getattr(guild, "me", None)
        top_role = getattr(me, "top_role", None) if me is not None else None
        bot_top_position = _to_int_or_none(getattr(top_role, "position", None))
        actor_top_position = _actor_top_position(ctx, guild)
        try:
            preview = backup_service.build_preview(
                snapshot.payload,
                snapshot_payload(guild),
                guild_id=guild.id,
                bot_top_position=bot_top_position,
                actor_top_position=actor_top_position,
                default_role_id=guild.id,
                schema_version=snapshot.schema_version,
                hidden_channel_ids=_hidden_channel_ids(guild, ctx.author),
            )
        except backup_service.BackupError as exc:
            await personal_reply(ctx, embed=error_embed("復元プレビューを表示できません", str(exc)))
            return
        except Exception:
            logger.exception("復元プレビューを作れませんでした guild=%s id=%s", guild.id, backup_id)
            await personal_reply(
                ctx,
                embed=error_embed("復元プレビューを表示できませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return
        await personal_reply(ctx, embed=preview_embed(snapshot, preview))

    @backup_group.command(name="delete", description="バックアップを削除します（サーバーオーナーのみ）。")
    @app_commands.describe(backup_id="削除するバックアップの ID（`/backup list` で確認できます）")
    @commands.guild_only()
    @guild_owner_only()
    async def delete_command(self, ctx: commands.Context, backup_id: int) -> None:
        guild = ctx.guild
        if guild is None:
            return
        snapshot = await backup_service.get_snapshot(self.bot.db, guild.id, backup_id)
        if snapshot is None:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "バックアップが見つかりません",
                    f"ID `{backup_id}` のバックアップはありません。`/backup list` で確認してください。",
                ),
            )
            return
        ephemeral = await ephemeral_public_enabled(ctx)
        await ctx.defer(ephemeral=ephemeral)
        embed = warning_embed(
            "⚠️ バックアップを削除しますか？",
            f"ID `{snapshot.id}`（{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}）\n"
            f"ロール {snapshot.role_count}・チャンネル {snapshot.channel_count}・{_format_size(snapshot.size_bytes)}\n\n"
            "この操作は取り消せません。下の「バックアップを削除」を押したときだけ削除します。",
        )
        message = await ctx.send(embed=embed, view=BackupDeleteView(), ephemeral=ephemeral)
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind=DELETE_KIND,
            payload={"backup_id": snapshot.id, "guild_id": guild.id, "owner_id": guild.owner_id},
        )

    # -- 定期自動保存 ---------------------------------------------------------
    @backup_group.group(
        name="auto",
        description="定期自動保存の設定を表示・変更します（既定 OFF・最小6時間）。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_group(self, ctx: commands.Context) -> None:
        if ctx.subcommand_passed:
            await personal_reply(
                ctx,
                embed=error_embed(
                    "サブコマンドが正しくありません",
                    f"`{_safe_text(ctx.subcommand_passed)}` は見つかりません。"
                    "`toggle`・`interval`・`status` のいずれかを指定してください。"
                    "（スラッシュは `/backup auto toggle` など）",
                ),
            )
            return
        await self._show_auto(ctx)

    @auto_group.command(name="status", description="定期自動保存の設定と状態を表示します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_status(self, ctx: commands.Context) -> None:
        await self._show_auto(ctx)

    async def _show_auto(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            return
        config = await backup_service.get_config(self.bot.db, guild.id)
        manual, auto = await backup_service.slot_counts(self.bot.db, guild.id)
        embed = info_embed(
            "🕒 定期自動保存の設定",
            "ON にしたギルドだけ、一定間隔で構成バックアップを自動保存します（変更が無ければ保存しません）。",
        )
        field(embed, "状態", "✅ ON" if config.auto_enabled else "⏸️ OFF（既定）")
        field(embed, "間隔", f"{config.interval_hours} 時間")
        field(embed, "次回の予定", _format_time(config.next_due_at()))
        field(embed, "前回の自動保存", _format_time(config.last_auto_at))
        if config.last_skip_reason:
            reason = {
                backup_service.SKIP_UNCHANGED: "前回から変更なし",
                backup_service.SKIP_MANUAL_FULL: "手動のバックアップで満杯",
                backup_service.SKIP_TOO_LARGE: "サイズ上限超過",
            }.get(config.last_skip_reason, config.last_skip_reason)
            field(embed, "前回の見送り", f"{_format_time(config.last_skip_at)}（{reason}）")
        field(embed, "枠", _remaining_slots(manual, auto))
        if config.updated_at:
            field(embed, "最終変更", f"{_format_time(config.updated_at)} / {_created_by(config.updated_by)}")
        field(
            embed,
            "設定",
            "`/backup auto toggle`（省略で反転）・`/backup auto toggle state:on|off`・`/backup auto interval <時間>`",
            inline=False,
        )
        field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
        await personal_reply(ctx, embed=embed)

    @auto_group.command(
        name="toggle",
        description="定期自動保存の ON/OFF を切り替えます（state を省略すると現在の逆へ切り替えます）。",
    )
    @app_commands.describe(state="on で ON、off で OFF（省略すると現在と逆）")
    @app_commands.choices(state=toggle_state_choices())
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_toggle(self, ctx: commands.Context, state: str | None = None) -> None:
        if ctx.guild is None:
            return
        try:
            target = parse_toggle_state(state)
        except ValueError as exc:
            await personal_reply(ctx, embed=error_embed("切り替えできません", str(exc)))
            return
        # 設定の読み取り→保存で 3 秒を超えても「失敗」に見えないよう、先に応答を保留する。
        await self._defer(ctx)
        # 読み取りと反転先の決定をギルド単位のロックで直列化する（同時操作で変更を失わない）。
        # 応答（Discord への送信）はロックの外で行う（他のサーバーの設定変更を待たせない）。
        read_error = False
        async with self._auto_lock(ctx.guild.id):
            if target is None:
                try:
                    config = await backup_service.get_config(self.bot.db, ctx.guild.id)
                except Exception:
                    logger.exception("自動保存の設定を読めませんでした guild=%s", ctx.guild.id)
                    read_error = True
                else:
                    target = not config.auto_enabled
            result = None if read_error else await self._write_auto(ctx, auto_enabled=target)
        if read_error:
            await personal_reply(
                ctx, embed=error_embed("設定を変更できませんでした", "時間をおいて、もう一度やり直してください。")
            )
            return
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
        elif result is not None:
            await self._reply_auto(ctx, *result)

    @auto_group.command(
        name="on",
        description="定期自動保存を ON にします（互換用。スラッシュは /backup auto toggle state:on）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_on(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        # `auto_toggle` と同じギルド単位のロックで直列化する（反転の読み取りとすれ違わないように）。
        async with self._auto_lock(ctx.guild.id if ctx.guild else 0):
            result = await self._write_auto(ctx, auto_enabled=True)
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
        elif result is not None:
            await self._reply_auto(ctx, *result)

    @auto_group.command(
        name="off",
        description="定期自動保存を OFF にします（互換用。スラッシュは /backup auto toggle state:off）。",
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_off(self, ctx: commands.Context) -> None:
        await self._defer(ctx)
        # `auto_toggle` と同じギルド単位のロックで直列化する（反転の読み取りとすれ違わないように）。
        async with self._auto_lock(ctx.guild.id if ctx.guild else 0):
            result = await self._write_auto(ctx, auto_enabled=False)
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
        elif result is not None:
            await self._reply_auto(ctx, *result)

    @auto_group.command(name="interval", description="定期自動保存の間隔（時間）を変更します。")
    @app_commands.describe(
        hours=f"間隔（時間）。{backup_service.MIN_INTERVAL_HOURS}〜{backup_service.MAX_INTERVAL_HOURS} の整数"
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def auto_interval(self, ctx: commands.Context, hours: int) -> None:
        # ロック待ちを含めて 3 秒を超えても「失敗」に見えないよう、先に応答を保留する。
        await self._defer(ctx)
        await self._save_auto(ctx, interval_hours=hours)

    async def _defer(self, ctx: commands.Context) -> None:
        """スラッシュ実行は 3 秒ルールに間に合わせるため、DB の前に応答を保留する。"""
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=await ephemeral_public_enabled(ctx))

    async def _write_auto(
        self,
        ctx: commands.Context,
        *,
        auto_enabled: bool | None = None,
        interval_hours: int | None = None,
    ) -> tuple[Any, dict[str, dict[str, Any]]] | str:
        """設定を保存して監査記録まで行う（応答はしない）。

        戻り値は（保存後の設定, 変わった項目）か、失敗理由の文字列。
        Discord への送信は呼び出し側がロックの外で行う。
        """
        guild = ctx.guild
        if guild is None:
            return "この操作はサーバー内でだけ実行できます。"
        try:
            config, changes = await backup_service.save_config(
                self.bot.db,
                guild.id,
                auto_enabled=auto_enabled,
                interval_hours=interval_hours,
                updated_by=ctx.author.id,
            )
        except ValueError as exc:
            return str(exc)
        except Exception:
            logger.exception("自動保存の設定を変更できませんでした guild=%s", guild.id)
            return "時間をおいて、もう一度やり直してください。"
        if changes:
            await audit_event(
                self.bot,
                guild,
                "backup_settings_update",
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                detail={"changes": [backup_service.describe_change(key, values) for key, values in changes.items()]},
            )
        return config, changes

    async def _reply_auto(
        self,
        ctx: commands.Context,
        config: Any,
        changes: dict[str, dict[str, Any]],
    ) -> None:
        if not changes:
            await personal_reply(
                ctx,
                embed=info_embed(
                    "変更はありません",
                    f"現在: {'ON' if config.auto_enabled else 'OFF'}・{config.interval_hours} 時間ごとです。"
                    "状態は `/backup auto status` で確認できます。",
                ),
            )
            return
        description = "\n".join(backup_service.describe_change(key, values) for key, values in changes.items())
        await personal_reply(
            ctx,
            embed=success_embed(
                "🕒 定期自動保存の設定を変更しました",
                f"{description}\n現在: {'ON' if config.auto_enabled else 'OFF'}・{config.interval_hours} 時間ごと",
            ),
        )

    async def _save_auto(
        self,
        ctx: commands.Context,
        *,
        auto_enabled: bool | None = None,
        interval_hours: int | None = None,
    ) -> None:
        """設定を保存して結果を返す（`/backup auto interval` などの共通処理）。"""
        if ctx.guild is None:
            return
        async with self._auto_lock(ctx.guild.id):
            result = await self._write_auto(ctx, auto_enabled=auto_enabled, interval_hours=interval_hours)
        if isinstance(result, str):
            await personal_reply(ctx, embed=error_embed("設定を変更できません", result))
            return
        await self._reply_auto(ctx, *result)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Backup(bot))
