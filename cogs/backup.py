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
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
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
    tempvoice_room_ids,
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
# 復元確認（Button → Modal）の状態（`view_states` の種別）。
RESTORE_KIND = "backup_restore"
# 復元確認の有効期限（秒）。View 自体は永続（timeout=None）にし、押されたときに
# 保存した期限を確かめる（再起動で View が死なないという規約と、短時間で失効させる
# 確認の両方を満たすため）。
RESTORE_TTL_SECONDS = 600
# 復元で Discord API に渡す監査理由。
RESTORE_REASON = "サーバー構成バックアップの復元（/backup restore）"
# 結果の Embed・監査記録に並べる失敗・注意点の上限（多すぎても読めないため）。
RESTORE_FAILURE_LIMIT = 5
RESTORE_NOTE_LIMIT = 5
# `/backup show` でロール名を並べるときの上限（Embed の 1 フィールド 1024 文字対策）。
SHOW_ROLE_LIMIT = 15
SHOW_ROLE_BUDGET = 1000
# 一覧の 1 ページに出す件数（旧バージョンで増えた分もページで全部たどれるようにする）。
LIST_PAGE_SIZE = 10
# 一覧の Embed の合計文字数の目安。
LIST_EMBED_BUDGET = 4000
# `/backup` のサブコマンド（プレフィックスの打ち間違い案内と一致をテストで確認する）。
BACKUP_SUBCOMMANDS = ("create", "list", "show", "preview", "diff", "restore", "delete", "auto")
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


def preview_embed(
    snapshot: backup_service.Backup,
    preview: backup_service.BackupPreview,
    *,
    title: str | None = None,
    note: str | None = None,
) -> discord.Embed:
    """ドライラン差分の Embed を組み立てる（秘密値は表示しない）。

    名前・件数・変更の種類だけを見せ、チャンネルのトピック本文や権限のビット列、
    Webhook URL などは出さない（`services/backup.py` も値を持ち込まない）。
    `title` と `note` は `/backup restore` のように同じ差分を実行の確認に使うときに差し込む。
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
    if note:
        description += f"\n{note}"
    embed = info_embed(title or f"🔍 復元プレビュー（ドライラン）#{snapshot.id}", description)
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


def guild_owner_only(action: str = "削除"):
    """そのサーバーのオーナーだけに許可するチェック。

    Bot オーナー（`@commands.is_owner()`）ではない。押された時点の
    `guild.owner_id` で判定し、スラッシュ・プレフィックスの両方に同じ条件をかける。
    `action` は案内文に使う操作名（削除・復元など）。
    """

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None or not isinstance(ctx.author, discord.Member):
            return False
        if ctx.author.id != ctx.guild.owner_id:
            raise GuildOwnerOnly(f"バックアップの{action}はサーバーオーナーだけが行えます。")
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
        if _payload_int(payload.get("guild_id")) != interaction.guild.id:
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


async def _ensure_guild_owner(interaction: discord.Interaction, *, action: str = "削除") -> bool:
    """押した人がこのサーバーのオーナーか（毎回、今の `owner_id` で検証する）。

    `guild` が無い（DM など）はサーバーオーナーが存在しないので拒否する。
    """
    if interaction.guild is None:
        await interaction.response.send_message(
            embed=error_embed("操作できません", "この操作はサーバー内でのみ実行できます。"), ephemeral=True
        )
        return False
    if interaction.user.id != interaction.guild.owner_id:
        await interaction.response.send_message(
            embed=error_embed(f"{action}できません", f"バックアップの{action}はサーバーオーナーだけが行えます。"),
            ephemeral=True,
        )
        return False
    return True


# --------------------------------------------------------------------------- #
# 安全モード復元（第 3 段階）
# --------------------------------------------------------------------------- #
# 実行は `services/backup.build_preview()` が返す復元プラン（`BackupPreview.plan`）に
# そのまま従う。プレビューと同じ計算を使うので、表示した内容と実際に変わる内容がずれない。
# 1 件失敗しても他を続け、結果（成功・スキップ・失敗）を必ず報告する。再実行では
# `backup_restore_links` で作成済みの項目を既存として扱い、続きから復元する（冪等）。

# 復元で作成できるチャンネル種別（バックアップの `type` と同じ文字列）。
RESTORE_CREATABLE_KINDS = frozenset({"category", "text", "news", "voice", "stage_voice", "forum", "media"})
# トピック・低速モードを持つ種別（それ以外に渡すと Discord 側で無視されるが、意図を明確にする）。
RESTORE_TEXT_KINDS = frozenset({"text", "news", "forum", "media"})
RESTORE_VOICE_KINDS = frozenset({"voice", "stage_voice"})


@dataclass(slots=True)
class RestoreOutcome:
    """復元の実行結果（報告・監査記録に使う件数と失敗の一覧）。"""

    created: int = 0
    updated: int = 0
    overwrites: int = 0
    positions: int = 0
    failed: int = 0
    # 作成できたが対応（リンク）を記録できなかった件数。再実行で重複しうることを伝える。
    link_failures: int = 0
    failures: list[str] = dataclass_field(default_factory=list)
    # 失敗ではないが知らせるべき調整（安全のための制限・位置を動かせなかった など）。
    notes: list[str] = dataclass_field(default_factory=list)

    def add_failure(self, label: str, exc: BaseException | None = None, *, reason: str | None = None) -> None:
        """1 件の失敗を記録する（Embed には上限まで、監査記録にも同じ内容を残す）。"""
        self.failed += 1
        detail = reason or _failure_reason(exc)
        logger.warning("復元に失敗しました: %s（%s）", label, detail)
        if len(self.failures) < RESTORE_FAILURE_LIMIT:
            self.failures.append(f"{label}: {detail}")

    def add_note(self, text: str) -> None:
        """失敗ではない注意点を記録する（同じ文言は 1 回だけ・上限まで）。"""
        if text in self.notes:
            return
        logger.info("復元の注意: %s", text)
        if len(self.notes) < RESTORE_NOTE_LIMIT:
            self.notes.append(text)


def _failure_reason(exc: BaseException | None) -> str:
    """失敗の理由を、内部情報を出さない短い日本語にする。"""
    if exc is None:
        return "理由不明"
    if isinstance(exc, discord.Forbidden):
        return "Bot の権限が足りません"
    if isinstance(exc, discord.NotFound):
        return "対象が見つかりません（削除された可能性）"
    if isinstance(exc, discord.HTTPException):
        return f"Discord のエラー（{getattr(exc, 'status', '不明')}）"
    if isinstance(exc, TimeoutError):
        return "応答がありません（時間切れ）"
    return "予期しないエラー"


def _restore_lock(client: Any, guild_id: int) -> asyncio.Lock:
    """ギルドごとの復元ロック（同じギルドで二重に復元を走らせない）。

    Bot インスタンスに持たせる（Cog の再読み込みや永続 View の再登録でも同じロックを使う）。
    """
    locks = getattr(client, "_backup_restore_locks", None)
    if not isinstance(locks, dict):
        locks = {}
        client._backup_restore_locks = locks  # noqa: SLF001 - Bot インスタンスに持たせる
    lock = locks.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[guild_id] = lock
    return lock


def _payload_int(value: Any) -> int:
    """`view_states` の payload から整数を読む（壊れた値は 0 として扱う＝一致しない）。

    `int()` は `True` を 1・`12.9` を 12 にし、`Infinity`（JSON に書ける）では
    `OverflowError` を投げるため、bool・小数・読めない値はすべて 0 として扱う。
    """
    if isinstance(value, (bool, float)):
        return 0
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        # `isdigit()` は上付き数字（`²`）も真になり `--5` も通るため、変換自体を捕まえる。
        try:
            return int(value.strip())
        except (TypeError, ValueError, OverflowError):
            return 0
    return 0


def _state_problem(state: view_state.ViewState | None, guild_id: int, backup_id: int) -> str | None:
    """確認の状態が「このサーバー・このバックアップの未処理の確認」かどうか。"""
    if state is None or state.kind != RESTORE_KIND:
        return "この確認はすでに処理されています。必要なら `/backup restore <id>` からやり直してください。"
    if _payload_int(state.payload.get("guild_id")) != int(guild_id):
        return "この確認は別のサーバーのものです。"
    if _payload_int(state.payload.get("backup_id")) != int(backup_id):
        return "この確認は別のバックアップのものです。"
    if view_state.status_of(state) != view_state.STATUS_PENDING:
        return "この確認はすでに処理されています。必要なら `/backup restore <id>` からやり直してください。"
    return None


def _restore_expires_at() -> str:
    return (datetime.now(UTC) + timedelta(seconds=RESTORE_TTL_SECONDS)).isoformat()


def _restore_expired(state: view_state.ViewState) -> bool:
    """確認の期限が切れているか（読めない値は期限切れとして扱う＝fail-closed）。"""
    raw = state.payload.get("expires_at")
    if not raw:
        return True
    try:
        expires = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return True
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return datetime.now(UTC) >= expires


def _permissions(value: int | None) -> discord.Permissions:
    return discord.Permissions(int(value or 0))


def _overwrite(allow: int, deny: int) -> discord.PermissionOverwrite:
    return discord.PermissionOverwrite.from_pair(_permissions(allow), _permissions(deny))


def _role_create_kwargs(spec: backup_service.RestoreRole) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"name": spec.name or f"role-{spec.backup_id}", "reason": RESTORE_REASON}
    if spec.permissions is not None:
        kwargs["permissions"] = _permissions(spec.permissions)
    if spec.color is not None:
        kwargs["colour"] = discord.Colour(int(spec.color))
    if spec.hoist is not None:
        kwargs["hoist"] = bool(spec.hoist)
    if spec.mentionable is not None:
        kwargs["mentionable"] = bool(spec.mentionable)
    return kwargs


def _role_edit_kwargs(spec: backup_service.RestoreRole) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if spec.name:
        kwargs["name"] = spec.name
    if spec.permissions is not None:
        kwargs["permissions"] = _permissions(spec.permissions)
    if spec.color is not None:
        kwargs["colour"] = discord.Colour(int(spec.color))
    if spec.hoist is not None:
        kwargs["hoist"] = bool(spec.hoist)
    if spec.mentionable is not None:
        kwargs["mentionable"] = bool(spec.mentionable)
    return kwargs


def _channel_edit_kwargs(spec: backup_service.RestoreChannel) -> dict[str, Any]:
    """既存チャンネルの更新で渡す項目（種別ごとに意味のあるものだけ）。"""
    kwargs: dict[str, Any] = {}
    if spec.name:
        kwargs["name"] = spec.name
    if spec.topic_known and spec.kind in RESTORE_TEXT_KINDS:
        # トピックを消す変更（None）も空文字で反映する。
        kwargs["topic"] = spec.topic or ""
    if spec.slowmode_delay is not None and spec.kind in RESTORE_TEXT_KINDS:
        kwargs["slowmode_delay"] = spec.slowmode_delay
    if spec.nsfw is not None and spec.kind in (RESTORE_TEXT_KINDS | {"voice"}):
        kwargs["nsfw"] = bool(spec.nsfw)
    if spec.bitrate is not None and spec.kind in RESTORE_VOICE_KINDS:
        kwargs["bitrate"] = spec.bitrate
    if spec.user_limit is not None and spec.kind in RESTORE_VOICE_KINDS:
        kwargs["user_limit"] = spec.user_limit
    return kwargs


async def _create_channel(
    guild: Any,
    spec: backup_service.RestoreChannel,
    overwrites: dict[Any, discord.PermissionOverwrite],
    category: Any,
) -> Any:
    """バックアップの種別に合わせてチャンネルを作る。

    権限上書きは作成と同じリクエストで付ける（作った直後に公開される瞬間を作らない）。
    """
    kind = spec.kind
    if kind not in RESTORE_CREATABLE_KINDS:
        raise ValueError(f"種別 {kind} のチャンネルは復元できません")
    base: dict[str, Any] = {"reason": RESTORE_REASON}
    if overwrites:
        base["overwrites"] = overwrites
    if kind == "category":
        return await guild.create_category(spec.name, **base)
    if category is not None:
        base["category"] = category
    if kind in ("text", "news"):
        if spec.topic_known and spec.topic:
            base["topic"] = spec.topic
        if spec.slowmode_delay is not None:
            base["slowmode_delay"] = spec.slowmode_delay
        if spec.nsfw is not None:
            base["nsfw"] = bool(spec.nsfw)
        if kind == "news":
            base["news"] = True
        return await guild.create_text_channel(spec.name, **base)
    if kind in ("voice", "stage_voice"):
        if spec.bitrate is not None:
            base["bitrate"] = spec.bitrate
        if spec.user_limit is not None:
            base["user_limit"] = spec.user_limit
        if spec.nsfw is not None:
            base["nsfw"] = bool(spec.nsfw)
        if kind == "voice":
            return await guild.create_voice_channel(spec.name, **base)
        if spec.topic_known and spec.topic:
            base["topic"] = spec.topic
        return await guild.create_stage_channel(spec.name, **base)
    # forum / media
    if spec.topic_known and spec.topic:
        base["topic"] = spec.topic
    if spec.slowmode_delay is not None:
        base["slowmode_delay"] = spec.slowmode_delay
    if spec.nsfw is not None:
        base["nsfw"] = bool(spec.nsfw)
    # `media=True` は discord.py 2.6 以降。要件は 2.4 からなので、古い版では
    # フォーラムとして作成する（毎回失敗して再実行を繰り返さないため）。
    if kind == "media" and discord.version_info >= (2, 6):
        base["media"] = True
    return await guild.create_forum(spec.name, **base)


async def _save_restore_link(
    db: Any,
    guild_id: int,
    backup_id: int,
    kind: str,
    backup_target_id: int,
    live_id: int,
    outcome: RestoreOutcome,
    label: str,
    created: Any,
) -> bool:
    """作成した項目の対応を残す。残せなければ作ったものも取り消して冪等性を守る。

    対応が無いまま残すと、再実行で同じものを二重に作ってしまう。作ったばかり（中身が無い）
    ロール・チャンネルなので、対応を記録できなかったときは削除して元に戻す。
    戻り値は「作成を確定できたか」。
    """
    try:
        await backup_service.add_restore_link(
            db,
            guild_id,
            backup_id,
            kind=kind,
            backup_target_id=backup_target_id,
            live_id=live_id,
        )
        return True
    except Exception:
        logger.exception("復元した項目の対応を保存できませんでした guild=%s backup=%s", guild_id, backup_id)
        outcome.link_failures += 1
        delete = getattr(created, "delete", None)
        rolled_back = False
        if callable(delete):
            try:
                await delete(reason="復元の対応を記録できなかったため取り消しました")
                rolled_back = True
            except Exception:
                logger.exception("対応を記録できなかった項目を取り消せませんでした guild=%s live=%s", guild_id, live_id)
        reason = (
            "対応を記録できなかったため作成を取り消しました（再実行でやり直せます）"
            if rolled_back
            else "作成しましたが対応を記録できませんでした（再実行で重複する可能性）"
        )
        outcome.add_failure(label, reason=reason)
        return False


async def apply_restore_plan(
    db: Any,
    guild: Any,
    plan: backup_service.RestorePlan,
    *,
    backup_id: int,
    actor: Any = None,
    mask_names: bool = False,
) -> RestoreOutcome:
    """復元プランを Discord に適用する（1 件失敗しても続行し、続きは再実行で復元できる）。

    実行順は ロール → カテゴリ → チャンネル → 権限上書き → 位置調整。Discord の 429 は
    discord.py が自動で待つため、自前のリトライループは書かず、1 件ずつ順番に呼ぶ。
    既存のロール・チャンネルは削除しない（`delete()` は呼ばない）。
    `mask_names` は公開の返信になるときにチャンネル名を伏せる（結果をチャンネルに流さない）。
    """
    outcome = RestoreOutcome()
    roles: dict[int, Any] = {int(role.id): role for role in getattr(guild, "roles", []) or []}
    channels: dict[int, Any] = {int(channel.id): channel for channel in getattr(guild, "channels", []) or []}
    resolved_roles: dict[int, Any] = {}
    resolved_channels: dict[int, Any] = {}

    def bot_top_position() -> int | None:
        """Bot の最上位ロールの位置（毎回取り直す。途中の変更に追随する）。"""
        me = getattr(guild, "me", None)
        return _to_int_or_none(getattr(getattr(me, "top_role", None), "position", None))

    def actor_top_position() -> int | None:
        """実行者の最上位ロールの位置（毎回取り直す）。"""
        return _actor_top_position_for(actor, guild) if actor is not None else None

    def bot_permissions() -> Any:
        return getattr(getattr(guild, "me", None), "guild_permissions", None)

    def can_manage_roles() -> bool:
        """Bot がロールを作成・変更できるか（その時点の権限で判定）。"""
        permissions = bot_permissions()
        return bool(getattr(permissions, "manage_roles", False)) or bool(getattr(permissions, "administrator", False))

    def can_manage_channels(channel: Any = None) -> bool:
        """Bot がチャンネル（と権限上書き）を変更できるか（その時点の権限で判定）。"""
        me = getattr(guild, "me", None)
        if channel is not None and me is not None:
            permissions_for = getattr(channel, "permissions_for", None)
            if callable(permissions_for):
                try:
                    return bool(permissions_for(me).manage_channels)
                except Exception:
                    return False
        permissions = bot_permissions()
        return bool(getattr(permissions, "manage_channels", False)) or bool(
            getattr(permissions, "administrator", False)
        )

    def hierarchy_block(role: Any) -> str | None:
        """既存ロールが Bot・実行者の上にある（触れない）なら理由を返す（その時点の位置で判定）。"""
        if bool(getattr(role, "managed", False)):
            return "Bot 管理・連携ロールのため変更しません"
        position = _to_int_or_none(getattr(role, "position", None))
        if position is None:
            return None
        top = bot_top_position()
        if top is not None and position >= top:
            return f"Bot の最上位ロール以上（位置 {position}）のため変更しません"
        actor_top = actor_top_position()
        if actor_top is not None and position >= actor_top:
            return f"実行者より上のロール（位置 {position}）のため変更しません"
        return None

    def label_of(spec: backup_service.RestoreChannel) -> str:
        return _channel_label(spec, masked=mask_names)

    def role_target(role_id: int) -> Any:
        return resolved_roles.get(role_id) or roles.get(role_id)

    def overwrites_for(spec: backup_service.RestoreChannel) -> dict[Any, discord.PermissionOverwrite]:
        result: dict[Any, discord.PermissionOverwrite] = {}
        for item in spec.overwrites:
            role = role_target(item.role_id)
            if role is None and item.role_backup_id is not None:
                # 前回作った対応先が削除されていても、今回作り直したロールを使う。
                role = resolved_roles.get(item.role_backup_id)
            if role is None:
                outcome.add_failure(f"{label_of(spec)} の権限上書き", reason="対象のロールが見つかりません")
                continue
            result[role] = _overwrite(item.allow, item.deny)
        return result

    # 1. ロールの作成・更新
    for spec in plan.roles:
        label = f"ロール {spec.name or spec.backup_id}"
        if not can_manage_roles():
            outcome.add_failure(
                f"{label} の{'作成' if spec.creates else '更新'}", reason="Bot にロールの管理権限がありません"
            )
            continue
        if spec.creates:
            try:
                created = await guild.create_role(**_role_create_kwargs(spec))
            except Exception as exc:
                logger.exception("復元でロールを作成できませんでした guild=%s", guild.id)
                outcome.add_failure(f"{label} の作成", exc)
                continue
            roles[int(created.id)] = created
            resolved_roles[spec.backup_id] = created
            if not await _save_restore_link(
                db, guild.id, backup_id, "role", spec.backup_id, int(created.id), outcome, label, created
            ):
                roles.pop(int(created.id), None)
                resolved_roles.pop(spec.backup_id, None)
                continue
            outcome.created += 1
            continue
        role = roles.get(int(spec.current_id or 0))
        if role is None:
            outcome.add_failure(label, reason="見つかりません")
            continue
        blocked = hierarchy_block(role)
        if blocked is not None:
            outcome.add_note(f"{label} は{blocked}")
            continue
        resolved_roles[spec.backup_id] = role
        kwargs = _role_edit_kwargs(spec)
        if not kwargs:
            continue
        try:
            await role.edit(**kwargs, reason=RESTORE_REASON)
        except Exception as exc:
            logger.exception("復元でロールを更新できませんでした guild=%s role=%s", guild.id, role.id)
            outcome.add_failure(f"{label} の更新", exc)
            continue
        outcome.updated += 1

    # 2〜4. カテゴリ・チャンネルの作成・更新と権限上書き
    async def apply_channel(spec: backup_service.RestoreChannel) -> None:
        label = label_of(spec)
        category = None
        if spec.category_known and spec.category_id is not None:
            # 親カテゴリは「今回作ったカテゴリ（バックアップ上の ID）」→「実際の ID」の順で探す。
            candidate = resolved_channels.get(int(spec.category_backup_id or spec.category_id))
            if candidate is None:
                candidate = channels.get(int(spec.category_id))
            if candidate is None or getattr(candidate, "type", None) != discord.ChannelType.category:
                outcome.add_failure(
                    f"{label} の{'作成' if spec.creates else '更新'}", reason="カテゴリが見つかりません"
                )
                return
            category = candidate
        if spec.creates:
            if not can_manage_channels():
                outcome.add_failure(f"{label} の作成", reason="Bot にチャンネルの管理権限がありません")
                return
            overwrites = overwrites_for(spec)
            try:
                created = await _create_channel(guild, spec, overwrites, category)
            except Exception as exc:
                logger.exception("復元でチャンネルを作成できませんでした guild=%s", guild.id)
                outcome.add_failure(f"{label} の作成", exc)
                return
            channels[int(created.id)] = created
            resolved_channels[spec.backup_id] = created
            kind = backup_service.RESTORE_LINK_CHANNEL
            if not await _save_restore_link(
                db, guild.id, backup_id, kind, spec.backup_id, int(created.id), outcome, label, created
            ):
                channels.pop(int(created.id), None)
                resolved_channels.pop(spec.backup_id, None)
                return
            outcome.created += 1
            outcome.overwrites += len(overwrites)
            return
        channel = channels.get(int(spec.current_id or 0))
        if channel is None:
            outcome.add_failure(label, reason="見つかりません")
            return
        if not can_manage_channels(channel):
            outcome.add_failure(f"{label} の更新", reason="Bot にチャンネルの管理権限がありません")
            return
        kwargs = _channel_edit_kwargs(spec)
        # カテゴリ自身には親カテゴリを指定しない（指定できるのはチャンネルだけ）。
        if spec.category_known and spec.kind != backup_service.CHANNEL_TYPE_CATEGORY:
            kwargs["category"] = category
        if kwargs:
            try:
                await channel.edit(**kwargs, reason=RESTORE_REASON)
            except Exception as exc:
                logger.exception("復元でチャンネルを更新できませんでした guild=%s channel=%s", guild.id, channel.id)
                outcome.add_failure(f"{label} の更新", exc)
                return
            outcome.updated += 1
        for item in spec.overwrites:
            role = role_target(item.role_id)
            if role is None and item.role_backup_id is not None:
                role = resolved_roles.get(item.role_backup_id)
            if role is None:
                outcome.add_failure(f"{label} の権限上書き", reason="対象のロールが見つかりません")
                continue
            try:
                await channel.set_permissions(role, overwrite=_overwrite(item.allow, item.deny), reason=RESTORE_REASON)
            except Exception as exc:
                logger.exception("復元で権限上書きを適用できませんでした guild=%s channel=%s", guild.id, channel.id)
                outcome.add_failure(f"{label} の権限上書き", exc)
                continue
            outcome.overwrites += 1

    for spec in plan.categories:
        await apply_channel(spec)
    for spec in plan.channels:
        await apply_channel(spec)

    # 5. 位置調整（作成した分も含めて最後にまとめて並べる）
    role_moves: list[tuple[int, Any]] = []
    for spec in plan.roles:
        role = resolved_roles.get(spec.backup_id)
        if role is None or spec.position is None:
            continue
        top = bot_top_position()
        if top is not None and spec.position >= top:
            continue
        if _to_int_or_none(getattr(role, "position", None)) == spec.position:
            continue
        role_moves.append((spec.position, role))
    role_limit = max(0, len(getattr(guild, "roles", []) or []) - 1)
    for position, role in sorted(role_moves, key=lambda item: item[0]):
        if position > role_limit:
            # 置けない位置に無理に動かすと別の位置になり、次の差分が残り続ける。動かさずに伝える。
            outcome.add_note(
                f"ロール {getattr(role, 'name', role.id)} は位置 {position} に置けません"
                f"（現在のロール数では {role_limit} まで）。移動していません"
            )
            continue
        try:
            await role.edit(position=position, reason=RESTORE_REASON)
        except Exception as exc:
            logger.exception("復元でロールの位置を変更できませんでした guild=%s role=%s", guild.id, role.id)
            outcome.add_failure(f"ロール {getattr(role, 'name', role.id)} の位置", exc)
            continue
        outcome.positions += 1

    channel_moves: list[tuple[int, Any]] = []
    for spec in plan.channel_items():
        channel = resolved_channels.get(spec.backup_id)
        if channel is None and spec.current_id is not None:
            channel = channels.get(int(spec.current_id))
        if channel is None or spec.position is None:
            continue
        if _to_int_or_none(getattr(channel, "position", None)) == spec.position:
            continue
        channel_moves.append((spec.position, channel))
    for position, channel in sorted(channel_moves, key=lambda item: item[0]):
        if not can_manage_channels(channel):
            outcome.add_failure("チャンネルの位置", reason="Bot にチャンネルの管理権限がありません")
            continue
        siblings = [
            other
            for other in getattr(guild, "channels", []) or []
            if getattr(other, "category_id", None) == getattr(channel, "category_id", None)
        ]
        limit = max(0, len(siblings) - 1)
        if position > limit:
            name = "非公開チャンネル" if mask_names else getattr(channel, "name", channel.id)
            outcome.add_note(
                f"{name} は位置 {position} に置けません（同じカテゴリのチャンネル数では {limit} まで）。"
                "移動していません"
            )
            continue
        try:
            await channel.edit(position=position, reason=RESTORE_REASON)
        except Exception as exc:
            logger.exception("復元でチャンネルの位置を変更できませんでした guild=%s channel=%s", guild.id, channel.id)
            name = "非公開チャンネル" if mask_names else getattr(channel, "name", channel.id)
            outcome.add_failure(f"{name} の位置", exc)
            continue
        outcome.positions += 1

    return outcome


def _channel_label(spec: backup_service.RestoreChannel, *, masked: bool = False) -> str:
    if masked:
        return "非公開チャンネル"
    return f"#{spec.name or spec.backup_id}"


def _actor_top_position_for(author: Any, guild: Any) -> int | None:
    """実行者（メンバー）の最上位ロールの位置。オーナー・管理者は階層の制限なしで `None`。"""
    if getattr(author, "id", None) == getattr(guild, "owner_id", None):
        return None
    permissions = getattr(author, "guild_permissions", None)
    if permissions is not None and getattr(permissions, "administrator", False):
        return None
    top_role = getattr(author, "top_role", None)
    return _to_int_or_none(getattr(top_role, "position", None))


def live_restore_links(guild: Any, links: dict[tuple[str, int], int] | None) -> dict[tuple[str, int], int]:
    """実際に存在する対応（リンク）だけを残す。

    復元で作った項目が後から削除されていると、保存された対応は存在しない ID を指す。それを
    そのまま使うと「無いもの」として別の項目を作ってしまうため、壊れたリンクは無視して
    バックアップ上の ID で照合し直す（消えていれば作り直す）。
    """
    if not links:
        return {}
    live_roles = {int(role.id) for role in getattr(guild, "roles", []) or [] if getattr(role, "id", None)}
    live_channels = {
        int(channel.id) for channel in getattr(guild, "channels", []) or [] if getattr(channel, "id", None)
    }
    result: dict[tuple[str, int], int] = {}
    for (kind, target), live_id in links.items():
        live = live_roles if kind == backup_service.RESTORE_LINK_ROLE else live_channels
        if int(live_id) in live:
            result[(kind, target)] = int(live_id)
    return result


def build_restore_preview(
    guild: Any,
    snapshot: backup_service.Backup,
    author: Any,
    *,
    links: dict[tuple[str, int], int] | None = None,
    mask_all_channels: bool = False,
    current_payload: dict[str, Any] | None = None,
) -> backup_service.BackupPreview:
    """`/backup preview` と復元の実行が共有する差分計算（プレビューと実行を一致させる）。

    `mask_all_channels` は、チャンネルに公開で返信するとき（実行者以外も読める）に
    すべてのチャンネル名を伏せるための指定。
    """
    me = getattr(guild, "me", None)
    top_role = getattr(me, "top_role", None) if me is not None else None
    hidden = _hidden_channel_ids(guild, author)
    if mask_all_channels:
        hidden |= {int(channel.id) for channel in getattr(guild, "channels", []) or [] if getattr(channel, "id", None)}
    return backup_service.build_preview(
        snapshot.payload,
        current_payload if current_payload is not None else snapshot_payload(guild),
        links=live_restore_links(guild, links),
        guild_id=guild.id,
        bot_top_position=_to_int_or_none(getattr(top_role, "position", None)),
        actor_top_position=_actor_top_position_for(author, guild),
        default_role_id=guild.id,
        schema_version=snapshot.schema_version,
        hidden_channel_ids=hidden,
    )


def restore_result_embed(
    snapshot: backup_service.Backup,
    preview: backup_service.BackupPreview,
    outcome: RestoreOutcome,
) -> discord.Embed:
    """復元の結果を報告する Embed（件数・失敗・スキップ・剥離の案内）。"""
    title = "♻️ 安全モード復元を実行しました" if outcome.failed == 0 else "⚠️ 安全モード復元を実行しました（一部失敗）"
    lines = [
        f"バックアップ `#{snapshot.id}`（{_kind_badge(snapshot.kind)}・{_format_time(snapshot.created_at)}）",
        "",
        f"作成 {outcome.created} 件・更新 {outcome.updated} 件・権限上書き {outcome.overwrites} 件・"
        f"位置調整 {outcome.positions} 件・失敗 {outcome.failed} 件",
        f"スキップ {len(preview.skips)} 件・剥離した危険権限 {preview.stripped_count} 件",
        "",
        "既存のチャンネル・ロールは削除していません。",
    ]
    embed = success_embed(title, "\n".join(lines)) if outcome.failed == 0 else warning_embed(title, "\n".join(lines))
    if outcome.failures:
        retry = (
            f"\n同じバックアップでもう一度 `/backup restore {snapshot.id}` を実行すると、"
            "失敗した分から続きを復元できます（成功した分は作り直しません）。"
        )
        if outcome.link_failures:
            retry = (
                "\n対応を記録できなかった項目は、再実行で同じものがもう 1 つ作られる可能性があります。"
                "サーバーの状態を確認してからやり直してください。"
            )
        field(
            embed,
            "失敗した項目",
            _limited_lines(outcome.failures, RESTORE_FAILURE_LIMIT) + retry,
            inline=False,
        )
    if outcome.notes:
        field(
            embed,
            "注意（自動で調整したこと）",
            _limited_lines(outcome.notes, RESTORE_NOTE_LIMIT),
            inline=False,
        )
    if preview.stripped_count:
        lines = []
        for strip in preview.stripped[:PREVIEW_STRIP_LIMIT]:
            if strip.target_kind == "channel":
                label = f"#{strip.channel_name or strip.channel_id} → {strip.role_name}"
            else:
                label = strip.role_name
            lines.append(f"{_safe_text(label)}: {', '.join(strip.permissions)}")
        field(
            embed,
            "⚠️ 付与しなかった危険権限",
            _limited_lines(lines, PREVIEW_STRIP_LIMIT) + "\n" + backup_service.PREVIEW_STRIP_NOTICE,
            inline=False,
        )
    if preview.skips:
        skip_lines = []
        for reason, label in backup_service.SKIP_REASON_LABELS.items():
            skips = [skip for skip in preview.skips if skip.reason == reason]
            if not skips:
                continue
            skip_lines.append(f"{label}: {len(skips)} 件（{_joined_names([skip.item.name for skip in skips])}）")
        field(embed, "スキップ（変更していません）", _limited_lines(skip_lines, len(skip_lines)), inline=False)
    field(embed, "対象外", backup_service.OUT_OF_SCOPE_TEXT, inline=False)
    return embed


class BackupRestoreModal(discord.ui.Modal):
    """復元の最終確認（バックアップ ID の手入力）。

    Button で開く一時的な Modal。送信時に「まだサーバーオーナーか」「まだ同一ギルドか」
    「ID が一致するか」「確認の期限が切れていないか」をすべて確かめてから実行する。
    """

    def __init__(self, *, guild_id: int, backup_id: int, message_id: int) -> None:
        super().__init__(title="構成バックアップの復元", timeout=RESTORE_TTL_SECONDS)
        self.guild_id = guild_id
        self.backup_id = backup_id
        self.message_id = message_id
        self.confirm_id: discord.ui.TextInput = discord.ui.TextInput(
            label=f"確認のためバックアップ ID（{backup_id}）を入力",
            placeholder=str(backup_id),
            custom_id="backup:restore:id",
            min_length=1,
            max_length=20,
            required=True,
        )
        self.add_item(self.confirm_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        db = interaction.client.db  # type: ignore[attr-defined]
        guild = interaction.guild
        if guild is None or int(guild.id) != int(self.guild_id):
            await interaction.response.send_message(
                embed=error_embed("復元できません", "この確認は別のサーバーのものです。"), ephemeral=True
            )
            return
        if interaction.user.id != guild.owner_id:
            await interaction.response.send_message(
                embed=error_embed("復元できません", "サーバーオーナーが変わったため、復元を中止しました。"),
                ephemeral=True,
            )
            return
        if (self.confirm_id.value or "").strip() != str(self.backup_id):
            await interaction.response.send_message(
                embed=error_embed(
                    "バックアップ ID が一致しません",
                    f"復元を中止しました。実行するには `{self.backup_id}` をそのまま入力してください。",
                ),
                ephemeral=True,
            )
            return
        state = await view_state.get(db, self.message_id)
        problem = _state_problem(state, guild.id, self.backup_id)
        if problem is not None or state is None:
            await interaction.response.send_message(embed=error_embed("復元できません", problem or ""), ephemeral=True)
            return
        if _restore_expired(state):
            await _discard_restore_state(db, self.message_id)
            await interaction.response.send_message(
                embed=error_embed(
                    "確認の期限が切れています",
                    f"確認は {RESTORE_TTL_SECONDS // 60} 分で失効します。`/backup restore {self.backup_id}` からやり直してください。",
                ),
                ephemeral=True,
            )
            return
        # 確認したときと同じ見え方で結果を返す（公開の返信ならチャンネル名を伏せる）。
        masked = not bool(state.payload.get("ephemeral", False))
        expected_digest = str(state.payload.get("plan_digest") or "")

        await interaction.response.defer()
        claimed = await view_state.claim(db, self.message_id, RESTORE_KIND)
        if claimed is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        token = claimed.payload.get("claim_token")
        # 実行中の確認を「中断（結果不明）」と誤認されないようにする。
        view_state.mark_active(db, self.message_id, token=token)
        try:
            outcome = await self._run(interaction, db, guild, token=token, masked=masked, digest=expected_digest)
        finally:
            view_state.unmark_active(db, self.message_id, token=token)
        if outcome is None:
            return
        snapshot, preview, result_outcome = outcome

        # 実行後の後始末（状態の削除・元メッセージのボタン無効化・結果の報告）。
        await _discard_restore_state(db, self.message_id)
        if interaction.message is not None:
            try:
                await interaction.message.edit(view=None)
            except (discord.Forbidden, discord.HTTPException):
                logger.warning("復元の確認メッセージを更新できませんでした message=%s", self.message_id)
        result = restore_result_embed(snapshot, preview, result_outcome)
        # 監査記録は返信より先に残す（返信が届かなくても復元の事実を失わない）。
        await _record_restore(
            interaction.client,
            interaction.guild or guild,
            snapshot,
            preview,
            result_outcome,
            actor=interaction.user,
            result=result,
        )
        try:
            await interaction.followup.send(
                embed=result,
                ephemeral=not masked,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            logger.warning("復元の結果を送れませんでした message=%s", self.message_id)

    async def _run(
        self,
        interaction: discord.Interaction,
        db: Any,
        guild: Any,
        *,
        token: Any,
        masked: bool,
        digest: str,
    ) -> tuple[Any, Any, RestoreOutcome] | None:
        """ロックを取ってから実行直前の検証と復元を行う（失敗時は確認を戻して案内する）。"""
        lock = _restore_lock(interaction.client, guild.id)
        if lock.locked():
            await view_state.release_claim(db, self.message_id, token=token)
            await self._reply(
                interaction,
                warning_embed(
                    "ほかの復元が実行中です", "同じサーバーで復元が実行中です。終わってからやり直してください。"
                ),
            )
            return None
        await lock.acquire()
        try:
            live_guild = interaction.client.get_guild(guild.id) or guild
            try:
                # 実行直前の再検証（オーナー移譲・別ギルド・バックアップ削除に備える）。
                if int(live_guild.id) != int(self.guild_id) or live_guild.owner_id != interaction.user.id:
                    await view_state.release_claim(db, self.message_id, token=token)
                    await self._reply(
                        interaction,
                        error_embed("復元できません", "サーバーオーナーが変わったため、復元を中止しました。"),
                    )
                    return None
                snapshot = await backup_service.get_snapshot(db, live_guild.id, self.backup_id)
                if snapshot is None:
                    await view_state.release_claim(db, self.message_id, token=token)
                    await self._reply(
                        interaction,
                        error_embed(
                            "バックアップが見つかりません",
                            f"ID `{self.backup_id}` は、確認を作ったあとに削除されています。"
                            "`/backup list` で確認してください。",
                        ),
                    )
                    return None
                backup_service.ensure_same_guild(snapshot.payload, live_guild.id)
                links = await backup_service.get_restore_links(db, live_guild.id, snapshot.id)
                current = snapshot_payload(live_guild, exclude_channel_ids=await tempvoice_room_ids(db, live_guild.id))
                preview = build_restore_preview(
                    live_guild,
                    snapshot,
                    interaction.user,
                    links=links,
                    mask_all_channels=masked,
                    current_payload=current,
                )
                plan = preview.plan or backup_service.RestorePlan(guild_id=live_guild.id)
            except backup_service.BackupError as exc:
                await view_state.release_claim(db, self.message_id, token=token)
                await self._reply(interaction, error_embed("復元できません", str(exc)))
                return None
            except Exception:
                logger.exception("復元の事前確認に失敗しました guild=%s id=%s", live_guild.id, self.backup_id)
                await view_state.release_claim(db, self.message_id, token=token)
                await self._reply(
                    interaction,
                    error_embed(
                        "復元できませんでした",
                        "サーバーの状態を確認できませんでした。時間をおいて、もう一度やり直してください。",
                    ),
                )
                return None

            # 見せた差分と実行する内容が同じか（確認のあとに構成が変わっていないか）。
            # 指紋が無い・読めない確認は、見ていない変更を適用しないよう実行しない（fail-closed）。
            if not digest or backup_service.plan_digest(plan, current) != digest:
                await _discard_restore_state(db, self.message_id)
                if interaction.message is not None:
                    try:
                        await interaction.message.edit(view=None)
                    except (discord.Forbidden, discord.HTTPException):
                        logger.warning("復元の確認メッセージを更新できませんでした message=%s", self.message_id)
                await self._reply(
                    interaction,
                    error_embed(
                        "サーバーの構成が変わりました",
                        "確認したときと差分が変わったため、復元を中止しました。"
                        f"`/backup restore {self.backup_id}` で最新の差分を確認してからやり直してください。",
                    ),
                )
                return None

            # 実行の直前に、もう一度オーナーだけが実行していることを確かめる。
            if live_guild.owner_id != interaction.user.id:
                await view_state.release_claim(db, self.message_id, token=token)
                await self._reply(
                    interaction,
                    error_embed("復元できません", "サーバーオーナーが変わったため、復元を中止しました。"),
                )
                return None
            outcome = await apply_restore_plan(
                db, live_guild, plan, backup_id=snapshot.id, actor=interaction.user, mask_names=masked
            )
            return snapshot, preview, outcome
        finally:
            lock.release()

    @staticmethod
    async def _reply(interaction: discord.Interaction, embed: discord.Embed) -> None:
        """実行前の案内を実行者だけに返す（2 回目以降は followup）。"""
        if interaction.response.is_done():
            await interaction.followup.send(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)


async def _discard_restore_state(db: Any, message_id: int) -> None:
    """復元の確認状態を片付ける（失敗してもログだけ残して続ける）。"""
    try:
        await view_state.delete(db, message_id)
    except Exception:
        logger.exception("復元の確認状態を片付けられませんでした message=%s", message_id)


async def _record_restore(
    bot: Any,
    guild: discord.Guild,
    snapshot: backup_service.Backup,
    preview: backup_service.BackupPreview,
    outcome: RestoreOutcome,
    *,
    actor: Any,
    result: discord.Embed,
) -> None:
    """復元を監査記録に残し、管理ログが ON なら通知する（誰が・いつ・どの ID を）。"""
    await audit_event(
        bot,
        guild,
        "backup_restore",
        actor_id=getattr(actor, "id", None),
        actor_name=str(actor),
        detail={
            "backup_id": snapshot.id,
            "kind": snapshot.kind,
            "created": outcome.created,
            "updated": outcome.updated,
            "overwrites": outcome.overwrites,
            "positions": outcome.positions,
            "failed": outcome.failed,
            "failures": list(outcome.failures),
            "link_failures": outcome.link_failures,
            "notes": list(outcome.notes),
            "skipped": len(preview.skips),
            "stripped": preview.stripped_count,
        },
        notify=result,
    )


class BackupRestoreView(discord.ui.View):
    """`/backup restore` の確認 Button（永続 View・実行者は毎回オーナーを検証）。

    View 自体は `timeout=None`（再起動後も押せる）。確認の有効期限は `view_states` の
    `expires_at` で判定し、期限切れなら Modal を開かずにエラーを返す。
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="復元を確認する", style=discord.ButtonStyle.danger, custom_id="backup:restore:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction, action="復元"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.get(db, interaction.message.id)
        if state is None or state.kind != RESTORE_KIND:
            await interaction.response.send_message(
                embed=error_embed(
                    "この確認はすでに処理されています", "必要なら `/backup restore <id>` からやり直してください。"
                ),
                ephemeral=True,
            )
            return
        try:
            backup_id = int(state.payload.get("backup_id") or 0)
        except (TypeError, ValueError):
            backup_id = 0
        problem = (
            _state_problem(state, interaction.guild.id, backup_id)
            if backup_id
            else "確認の内容を読み取れませんでした。"
        )
        if problem is not None:
            await interaction.response.send_message(embed=error_embed("復元できません", problem), ephemeral=True)
            return
        if _restore_expired(state):
            await _discard_restore_state(db, interaction.message.id)
            await interaction.response.edit_message(
                embed=error_embed(
                    "確認の期限が切れています",
                    f"確認は {RESTORE_TTL_SECONDS // 60} 分で失効します。`/backup restore {backup_id}` からやり直してください。",
                ),
                view=None,
            )
            return
        await interaction.response.send_modal(
            BackupRestoreModal(
                guild_id=interaction.guild.id,
                backup_id=backup_id,
                message_id=interaction.message.id,
            )
        )

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary, custom_id="backup:restore:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await _ensure_guild_owner(interaction, action="復元"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        db = interaction.client.db  # type: ignore[attr-defined]
        await interaction.response.defer()
        claimed = await view_state.claim(db, interaction.message.id, RESTORE_KIND, status=view_state.STATUS_CANCELED)
        if claimed is None:
            await interaction.followup.send(
                embed=error_embed("この確認はすでに処理されています"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await _discard_restore_state(db, interaction.message.id)
        await interaction.edit_original_response(
            embed=info_embed("復元を中止しました", "サーバーの構成は変更していません。"), view=None
        )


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
        # 復元の確認 Button（押すと ID 入力の Modal へ進む）も永続 View。
        self.bot.add_view(BackupRestoreView())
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
                payload = snapshot_payload(guild, exclude_channel_ids=await tempvoice_room_ids(self.bot.db, guild.id))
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
                payload=snapshot_payload(guild, exclude_channel_ids=await tempvoice_room_ids(self.bot.db, guild.id)),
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

        try:
            # 前回の復元で作った項目は、実際の ID に読み替えて「既存」として表示する
            # （実行後と同じ見え方にし、再実行で二重に作らないことを示す）。
            links = await backup_service.get_restore_links(self.bot.db, guild.id, snapshot.id)
            preview = build_restore_preview(guild, snapshot, ctx.author, links=links)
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

    @backup_group.command(
        name="restore",
        description="バックアップからサーバー構成を安全モードで復元します（サーバーオーナーのみ）。",
    )
    @app_commands.describe(backup_id="復元するバックアップの ID（`/backup list` で確認できます）")
    @commands.guild_only()
    @guild_owner_only("復元")
    async def restore_command(self, ctx: commands.Context, backup_id: int) -> None:
        """安全モード復元の入口（プレビュー → 確認 Button → ID 入力 → 実行）。

        `administrator` や `manage_guild` では実行できない（サーバーオーナーだけ）。
        実行の直前にもう一度オーナーを確かめ、ギルドごとのロックで二重実行を防ぐ。
        """
        guild = ctx.guild
        if guild is None:
            return
        # スラッシュ実行のチェック失敗は別経路（`main.on_tree_error`）に出ることもあるため、
        # コマンド本体でも今の `owner_id` を確かめる（多層防御）。
        if ctx.author.id != guild.owner_id:
            await personal_reply(
                ctx,
                embed=error_embed("復元できません", "バックアップの復元はサーバーオーナーだけが行えます。"),
            )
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
        # 復元の確認はサーバーの構成（非公開チャンネルの名前を含む）を出すため、
        # スラッシュ実行では常に実行者だけに表示する。`.!` 実行は公開の返信にしか
        # できないので、チャンネル名を伏せた状態で出す。
        ephemeral = ctx.interaction is not None
        masked = not ephemeral
        try:
            backup_service.ensure_same_guild(snapshot.payload, guild.id)
            links = await backup_service.get_restore_links(self.bot.db, guild.id, snapshot.id)
            current = snapshot_payload(guild, exclude_channel_ids=await tempvoice_room_ids(self.bot.db, guild.id))
            preview = build_restore_preview(
                guild, snapshot, ctx.author, links=links, mask_all_channels=masked, current_payload=current
            )
            plan = preview.plan or backup_service.RestorePlan(guild_id=guild.id)
            digest = backup_service.plan_digest(plan, current)
        except backup_service.BackupError as exc:
            await personal_reply(ctx, embed=error_embed("復元できません", str(exc)))
            return
        except Exception:
            logger.exception("復元の確認を作れませんでした guild=%s id=%s", guild.id, backup_id)
            await personal_reply(
                ctx,
                embed=error_embed("復元できませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return

        await ctx.defer(ephemeral=ephemeral)
        note = (
            f"下の「復元を確認する」を押すと ID の入力に進みます。ID が一致したときだけ実行します"
            f"（確認は {RESTORE_TTL_SECONDS // 60} 分で失効します）。"
        )
        if masked:
            note += "\nチャンネル名は伏せて表示しています（チャンネルへの公開返信のため）。"
        embed = preview_embed(snapshot, preview, title=f"♻️ 復元の確認 #{snapshot.id}", note=note)
        try:
            message = await ctx.send(embed=embed, view=BackupRestoreView(), ephemeral=ephemeral)
        except Exception:
            logger.exception("復元の確認を送れませんでした guild=%s id=%s", guild.id, backup_id)
            await personal_reply(
                ctx,
                embed=error_embed("復元の確認を送れませんでした", "時間をおいて、もう一度やり直してください。"),
            )
            return
        try:
            await view_state.save(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                kind=RESTORE_KIND,
                payload={
                    "backup_id": snapshot.id,
                    "guild_id": guild.id,
                    "owner_id": guild.owner_id,
                    "expires_at": _restore_expires_at(),
                    # 確認したときの差分の指紋（実行直前に作り直したプランと比べる）。
                    "plan_digest": digest,
                    # 確認・結果を実行者だけに返すか（`.!` 実行は公開になる）。
                    "ephemeral": ephemeral,
                },
            )
        except Exception:
            # 状態を保存できないとボタンが動かない。押せるままにせず、View を外して案内する。
            logger.exception("復元の確認状態を保存できませんでした guild=%s id=%s", guild.id, backup_id)
            try:
                await message.edit(view=None)
            except (discord.Forbidden, discord.HTTPException):
                logger.warning("復元の確認メッセージを更新できませんでした message=%s", getattr(message, "id", None))
            await personal_reply(
                ctx,
                embed=error_embed("復元の確認を作れませんでした", "時間をおいて、もう一度やり直してください。"),
            )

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
