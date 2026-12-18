"""スティッキーメッセージ（`sticky`）: チャンネルの下部に残る固定メッセージ。

- ギルドごとの明示 opt-in（既定 OFF）。OFF・設定行なしのギルドでは、メッセージを
  受けてもタイマーを立てず DB にも何も書かない。
- 新着のたびに即座に削除・再投稿すると連投でチャンネルが荒れるため、**デバウンス**
  （一定時間メッセージが落ち着いてから実行）と**再投稿間隔の下限**を設ける。
  チャンネルごとのロックとタスク管理で、二重投稿・競合・Bot 自身の投稿による
  再帰トリガーを防ぐ。
- 貼り直したメッセージの ID は DB（`sticky_messages.last_message_id`）に永続化し、
  再起動後も古い 1 件を確実に消す（重複したスティッキーを残さない）。
- 投稿はプレーンテキストではなく Embed（見出し「📌 固定メッセージ」＋フッター）で行い、
  本文を Embed の説明文に収める。チャンネルに流れて見失わないようにするため（SPEC 9.14）。
- 送信・返信はすべて `allowed_mentions=discord.AllowedMentions.none()` を明示し、
  `@everyone` / `@here` / ロール / ユーザーへの誤爆メンションを防ぐ。

判定・DB 操作は `services/sticky.py` にあり、この Cog は Discord のイベント受信・
送信と削除・コマンドだけを持つ（SPEC 9.14）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    ensure_action,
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
from services import logging as audit_service
from services import sticky as sticky_service
from services import view_state
from services.timeutil import parse_datetime

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 設定の短いキャッシュ（毎メッセージの DB 読み取りを避ける）。
CONFIG_TTL_SECONDS = 30
# 再投稿間隔の下限を待つときの 1 回の待ち時間（停止・無効化に早く反応するため刻む）。
MAX_WAIT_CHUNK_SECONDS = 30
# 送信途中の印を照合するときに遡るメッセージ数の上限（これを超えて見つからない場合は
# 印を残して貼り直しを止める＝二重に貼るより安全側に倒す）。
RECONCILE_HISTORY_LIMIT = 200
# 送信前の印（`pending_since`）と投稿時刻の時計のずれを見込む猶予。
RECONCILE_CLOCK_SKEW_SECONDS = 300
# 削除確認 Button の状態（`view_states` の種別）。
REMOVE_KIND = "sticky_remove"
# `/sticky list` の Embed の合計文字数の目安（Discord の上限 6000 文字に余裕を持たせる）。
LIST_EMBED_BUDGET = 5200
# スティッキーを Embed で表示するときの見出しとフッター（固定メッセージだと分かるようにする）。
STICKY_EMBED_TITLE = "📌 固定メッセージ"
STICKY_EMBED_FOOTER = "このメッセージは常に最新の下に表示されます"
# Embed の説明文の上限（Discord の仕様）。本文の上限が将来これを超えても、
# 実際に投稿される文と照合用の記録（`pending_content`）が食い違わないよう clip する。
EMBED_DESCRIPTION_LIMIT = 4096


def sticky_body_text(content: str) -> str:
    """実際に Embed の説明文へ入る本文（投稿と照合で同じ関数を使う）。

    本文の上限（`MAX_CONTENT_LENGTH`）が将来 Embed の説明文の上限を超えても、
    投稿する文と記録する `pending_content` がずれないよう `min()` で丸める（意図した挙動）。
    """
    return _clip(content, min(sticky_service.MAX_CONTENT_LENGTH, EMBED_DESCRIPTION_LIMIT))


def sticky_embed(content: str) -> discord.Embed:
    """スティッキーの本文を Embed に収める（プレーンテキストで流れて見失わないように）。"""
    embed = info_embed(STICKY_EMBED_TITLE, sticky_body_text(content))
    embed.set_footer(text=STICKY_EMBED_FOOTER)
    return embed


def is_sticky_embed(embed: Any) -> bool:
    """その Embed がスティッキーの投稿か（見出しかフッターの固定表示で見分ける）。

    `/embed` など同じ Bot の他の Embed 投稿と本文が一致しても、取り違えて削除しないため。
    """
    if ((getattr(embed, "title", None) or "").strip()) == STICKY_EMBED_TITLE:
        return True
    footer = getattr(embed, "footer", None)
    return ((getattr(footer, "text", None) or "").strip()) == STICKY_EMBED_FOOTER


def message_matches(message: Any, expected: str) -> bool:
    """その投稿が「照合したい本文」のスティッキーか（Embed 送信・旧プレーンテキストの両対応）。

    本文（`content`）はそのまま比較し、Embed は**見出しかフッターがスティッキーのもの**で、
    説明文が一致するときだけ引き継ぐ。Embed 化する前に貼った 1 件が残っているチャンネルでも、
    再起動後に「消すべき 1 件」を見失って二重投稿しないために必要。
    """
    if ((getattr(message, "content", "") or "").strip()) == expected:
        return True
    for embed in getattr(message, "embeds", None) or []:
        if not is_sticky_embed(embed):
            continue
        description = getattr(embed, "description", None) or ""
        if description.strip() == expected:
            return True
    return False


# 送信途中の投稿を照合できないときの例外（再読み込みでも同じ型になるよう `services` 側で定義）。
SendingUnresolved = sticky_service.SendingUnresolved


def _safe_text(value: Any) -> str:
    """利用者由来の表示名・本文を Embed に入れる前に無害化する。"""
    text = discord.utils.escape_mentions(str(value))
    return discord.utils.escape_markdown(text)


def _mention_channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "未設定"


def _preview(content: str, *, limit: int = 60) -> str:
    """本文の 1 行プレビュー（改行は ` / ` にまとめる）。"""
    flattened = " / ".join(part.strip() for part in content.splitlines() if part.strip())
    return _clip(flattened or "（空）", limit)


class StickyRemoveView(discord.ui.View):
    """スティッキー削除の確認（`timeout=None`・状態は `view_states` の `message.id` キー）。"""

    def __init__(self, cog: Sticky) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="削除する", style=discord.ButtonStyle.danger, custom_id="sticky:remove:confirm")
    async def confirm(self, interaction: discord.Interaction[DiscordBot], button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="スティッキーの削除"):
            return
        if interaction.guild is None or interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このサーバー内でだけ実行できます。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 権限検証の後、状態の確保（DB）より先に応答を保留する（3 秒ルール）。
        await interaction.response.defer()
        db = interaction.client.db
        state = await view_state.claim(db, interaction.message.id, REMOVE_KIND)
        if state is None:
            await interaction.followup.send(
                embed=error_embed(
                    "この確認はすでに処理されています",
                    "もう一度 `/sticky remove` からやり直してください。",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 実行中は `recover_interrupted()` の対象にしない（再読み込みで中断扱いにしない）。
        # 取得ごとのトークンを付け、別の取得の保護を誤って外さないようにする。
        raw_token = state.payload.get("claim_token")
        owner_token = str(raw_token) if raw_token else None
        view_state.mark_active(db, interaction.message.id, token=owner_token)
        try:
            await self._delete(interaction, db, state)
        finally:
            view_state.unmark_active(db, interaction.message.id, token=owner_token)

    async def _delete(self, interaction: discord.Interaction[DiscordBot], db: Any, state: Any) -> None:
        """確認済みの削除を実行し、結果を返す（状態の後始末もここで行う）。"""
        if interaction.guild is None or interaction.message is None:
            return
        try:
            channel_id = int(state.payload["channel_id"])
        except (KeyError, TypeError, ValueError):
            await view_state.release_claim(db, interaction.message.id, token=state.payload.get("claim_token"))
            await interaction.followup.send(
                embed=error_embed("削除できませんでした", "確認の状態が壊れています。もう一度やり直してください。"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        raw_created_at = state.payload.get("created_at")
        expected_created_at = str(raw_created_at) if raw_created_at else None
        # 再読み込み前の View が残っていても、いま動いている Cog に削除を委譲する。
        # 拡張の再読み込みでは Cog のクラス自体が作り直されるため、この View が持つ
        # 古いクラスでの isinstance は当てにならない（`None` と、削除の入口があるかで判断する）。
        cog = interaction.client.get_cog("Sticky")
        delete_sticky = getattr(cog, "delete_sticky", None)
        if cog is None or not callable(delete_sticky):
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            hint = "もう一度このボタンを押してください。" if released else "`/sticky remove` からやり直してください。"
            await interaction.followup.send(
                embed=error_embed("スティッキー機能を読み込めませんでした", hint),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            removed = await delete_sticky(
                interaction.guild.id,
                channel_id,
                actor_id=interaction.user.id,
                actor_name=str(interaction.user),
                expected_created_at=expected_created_at,
                allow_unresolved=bool(state.payload.get("force")),
            )
        except SendingUnresolved as exc:
            # 送信途中の投稿が残っているかもしれない。投稿 ID を知らないまま登録を消すと、
            # 孤児の投稿がチャンネルに残る。照合できるまで削除しない。
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            retry = (
                "もう一度このボタンを押してください。"
                if released
                else "この確認は再実行できないため、`/sticky remove` からやり直してください。"
            )
            reason = _safe_text(str(exc)) if str(exc) else "前回の貼り直しの結果を確かめられませんでした。"
            await interaction.followup.send(
                embed=error_embed(
                    "送信の結果を確認できないため、削除しませんでした（登録は残しています）",
                    f"理由: {reason}\n"
                    f"少し待ってから{retry} それでも消せないときは、チャンネルの投稿を確認したうえで "
                    "`/sticky remove ... force: true` を実行すると、登録と送信の印を消せます"
                    "（残った投稿は手動で削除してください）。",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except (discord.Forbidden, discord.HTTPException):
            # 貼ってあるメッセージを消せなかった。登録は残して再試行できるようにする。
            logger.warning(
                "貼ってあったスティッキーを削除できませんでした guild=%s channel=%s", interaction.guild.id, channel_id
            )
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            hint = (
                "`メッセージの管理` 権限を確認して、もう一度このボタンを押してください。"
                if released
                else "この確認は再実行できないため、`/sticky remove` からやり直してください。"
            )
            await interaction.followup.send(
                embed=error_embed(
                    "削除できませんでした（登録は残しています）",
                    f"貼ってあるメッセージを削除できませんでした。{hint}",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception:
            logger.exception("スティッキーの削除に失敗しました guild=%s channel=%s", interaction.guild.id, channel_id)
            released = await view_state.release_claim(
                db, interaction.message.id, token=state.payload.get("claim_token")
            )
            hint = (
                "時間をおいて、もう一度このボタンを押してください。"
                if released
                else "この確認は再実行できないため、`/sticky remove` からやり直してください。"
            )
            await interaction.followup.send(
                embed=error_embed("削除できませんでした", hint),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # 削除は確定した。確認行の後始末に失敗しても結果は返す（登録はもう無い）。
        if not await self._finish_state(db, interaction.message.id):
            logger.warning("スティッキー削除の確認状態を片付けられませんでした message=%s", interaction.message.id)
        if removed is None:
            await interaction.edit_original_response(
                embed=info_embed(
                    "登録が見つかりません",
                    f"{_mention_channel(channel_id)} の登録は、この確認を作ったあとに削除・作り直されています。"
                    "最新の状態を確かめて、もう一度 `/sticky remove` から実行してください。",
                ),
                view=None,
            )
            return
        await interaction.edit_original_response(
            embed=success_embed(
                "🗑️ スティッキーを削除しました",
                f"{_mention_channel(channel_id)} の登録と、貼ってあったメッセージを消しました。",
            ),
            view=None,
        )

    async def _finish_state(self, db: Any, message_id: int) -> bool:
        """確定した確認の行を片付ける（消せなければ終了状態にする）。

        `executing` のまま残すと、再起動時の `recover_interrupted()` が「結果不明」に
        変えてしまう（処置はもう確定している）。削除を少し試し、だめなら再取得できない
        終了状態（`canceled`）へ移して、再実行の対象にも中断にもしない。
        """
        for attempt in range(2):
            try:
                await view_state.delete(db, message_id)
                return True
            except Exception:
                logger.exception(
                    "スティッキー削除の確認状態を削除できませんでした message=%s attempt=%s", message_id, attempt + 1
                )
        try:
            finished = await view_state.update_payload(
                db,
                message_id,
                kind=REMOVE_KIND,
                fields={"status": view_state.STATUS_CANCELED, "outcome": "done"},
                require_status=view_state.STATUS_EXECUTING,
            )
        except Exception:
            logger.exception("スティッキー削除の確認状態を終了状態にできませんでした message=%s", message_id)
            return False
        # 終了状態にできたなら後始末は成功（もう中断にも再実行にもならない）。
        return finished is not None

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary, custom_id="sticky:remove:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "administrator", action_label="スティッキーの削除"):
            return
        if interaction.guild is None or interaction.message is None:
            return
        await interaction.response.defer()
        db = interaction.client.db  # type: ignore[attr-defined]
        state = await view_state.claim(db, interaction.message.id, REMOVE_KIND, status=view_state.STATUS_CANCELED)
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
            logger.exception("スティッキー削除の中止の状態を削除できませんでした message=%s", interaction.message.id)
        await interaction.edit_original_response(
            embed=info_embed("削除を中止しました", "スティッキーはそのまま残しています。"), view=None
        )


class Sticky(commands.Cog):
    """チャンネルの下部に残る固定メッセージ（スティッキー）。"""

    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # チャンネルごとの保留中デバウンスタスク（新しい新着が来たら前のものを取り消す）。
        self._tasks: dict[int, asyncio.Task[None]] = {}
        # 取り消し対象をギルド単位で探すための対応表（チャンネル ID → ギルド ID）。
        self._task_guilds: dict[int, int] = {}
        # チャンネルごとのロック（二重投稿・競合を防ぐ）。
        self._locks: dict[int, asyncio.Lock] = {}
        # 送信中の貼り直し（予約が置き換えられて `_tasks` から外れた分も、終わるまで追跡する）。
        self._inflight: dict[asyncio.Task[discord.Message | None], int] = {}
        # 本文の更新などで「最新メッセージが自分でも貼り直す」予約が残っているチャンネル
        # （予約が新しい新着で置き換えられても、意図を失わないように別に持つ）。
        self._force_channels: set[int] = set()
        # ギルド設定とスティッキーの短いキャッシュ。
        self._cache: dict[int, tuple[sticky_service.GuildStickies, float]] = {}
        # Web からの保存で破棄したあとに古い読み取りが書き戻さないための世代番号。
        self._cache_epoch: dict[int, int] = {}
        # 照合できなかった理由（チャンネル ID → 理由）。削除確認の案内に使う。
        self._reconcile_notes: dict[int, str] = {}
        # ギルドごとの設定変更（ON/OFF）と予約・取消のロック。
        # 「OFF を読む → 別の管理者が ON にして予約 → 古い OFF の処理がその予約を取り消す」
        # という競合を、同じギルドの設定変更を直列化して防ぐ。
        self._config_locks: dict[int, asyncio.Lock] = {}

    # -- ライフサイクル -------------------------------------------------------
    async def cog_load(self) -> None:
        self.bot.add_view(StickyRemoveView(self))

    async def cog_unload(self) -> None:
        """保留中のデバウンスタイマーをクリーンに停止する（再読み込みで二重に走らせない）。"""
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 置き換えられて `_tasks` から外れた送信中の 1 件も、終わるまで待つ
        # （再読み込み後に古い送信と新しい送信が重なって二重にならないように）。
        inflight = list(self._inflight)
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
        self._tasks.clear()
        self._task_guilds.clear()
        self._inflight.clear()
        self._force_channels.clear()
        self._locks.clear()
        self._config_locks.clear()
        self._reconcile_notes.clear()
        self._cache.clear()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # 送信の途中で止まった投稿を照合して引き継ぐ（再起動後に二重に貼らない）。
        await self._reconcile_sending()
        # オフライン中に消えたチャンネルの登録を片付ける（上限と一覧を埋めない）。
        await self._prune_missing_channels()

    async def _prune_missing_channels(self) -> None:
        """起動時に、存在しないチャンネルの登録を解除する（削除イベントを取りこぼした分）。"""
        for guild in list(self.bot.guilds):
            await self._prune_guild_missing_channels(guild)

    async def _prune_guild_missing_channels(self, guild: discord.Guild) -> None:
        """そのギルドの、消えたチャンネルの登録を解除する。"""
        try:
            state = await self._guild_state(guild.id, fresh=True)
        except Exception:
            logger.exception("スティッキーの設定を読めませんでした guild=%s", guild.id)
            return
        for channel_id in list(state.stickies):
            if guild.get_channel(channel_id) is not None:
                continue
            try:
                # キャッシュに無いだけなら、ここで見つかる。
                await guild.fetch_channel(channel_id)
            except discord.NotFound:
                await self._drop_missing_channel(guild, channel_id)
            except Exception:
                logger.warning(
                    "スティッキーのチャンネルを確認できませんでした guild=%s channel=%s", guild.id, channel_id
                )

    async def _reconcile_sending(self) -> None:
        try:
            pending = await sticky_service.pending_channels(self.bot.db)
        except Exception:
            logger.exception("送信途中のスティッキーを読めませんでした")
            return
        for guild_id, channel_id in pending:
            await self._reconcile_channel(guild_id, channel_id)

    async def _reconcile_channel(
        self, guild_id: int, channel_id: int, *, sticky: sticky_service.StickyMessage | None = None
    ) -> bool:
        """送信中の印の照合（チャンネルロックを取る版）。"""
        # 送信中の貼り直しと重ならないように、送信と同じチャンネルロックの中で照合する。
        async with self._lock_for(channel_id):
            return await self._reconcile_channel_locked(guild_id, channel_id, sticky=sticky)

    async def _reconcile_channel_locked(
        self, guild_id: int, channel_id: int, *, sticky: sticky_service.StickyMessage | None = None
    ) -> bool:
        """送信途中の印（`pending_since`）を、チャンネルの投稿と照合する。

        戻り値は「このチャンネルで貼り直してよいか」。照合できたら True（印を引き継ぐか
        消す）。履歴を取れない・遡りきれないときは **印を残して False** を返し、貼り直しを
        止める（二重に貼るより、次に照合できるまで待つほうが安全）。
        """
        if sticky is None:
            try:
                sticky = await sticky_service.get_sticky(self.bot.db, guild_id, channel_id)
            except Exception:
                logger.exception("スティッキーを読めませんでした guild=%s channel=%s", guild_id, channel_id)
                return False
        if sticky is None:
            # 登録が無い（印を保持する行も無い）。
            self._reconcile_notes.pop(channel_id, None)
            return True
        if sticky.pending_since is None:
            self._reconcile_notes.pop(channel_id, None)
            return True
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            # キャッシュに無いだけかもしれない。投稿が残っている可能性を消せないので印は残す。
            logger.warning(
                "送信途中のスティッキーを照合できません（サーバーが見つかりません。印を残します）guild=%s channel=%s",
                guild_id,
                channel_id,
            )
            self._reconcile_notes[channel_id] = "サーバーが見つかりません"
            return False
        channel: Any = guild.get_channel(channel_id)
        if channel is None:
            # キャッシュに無いだけかもしれないので、取り直してから判断する。
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.NotFound:
                await sticky_service.clear_sending(self.bot.db, guild_id, channel_id)
                return True
            except Exception:
                logger.warning(
                    "送信途中のスティッキーのチャンネルを取得できませんでした guild=%s channel=%s", guild_id, channel_id
                )
                self._reconcile_notes[channel_id] = "チャンネルを取得できません"
                return False
        # 履歴を読む権限が無いと、履歴は空で返る。「投稿が無い」と取り違えないよう先に確かめる。
        member = guild.me
        if member is not None and not channel.permissions_for(member).read_message_history:
            logger.warning(
                "送信途中のスティッキーを照合できません（履歴の閲覧権限がありません。印を残します）guild=%s channel=%s",
                guild_id,
                channel_id,
            )
            self._reconcile_notes[channel_id] = "メッセージ履歴を読む権限がありません"
            return False
        since = parse_datetime(sticky.pending_since)
        cutoff = since - timedelta(seconds=RECONCILE_CLOCK_SKEW_SECONDS) if since is not None else None
        # 照合するのは「そのとき送った本文」（送信後に /sticky set で変わっていても見失わない）。
        expected = (sticky.pending_content or sticky.content).strip()
        candidates: list[Any] = []
        examined = 0
        truncated = False
        # 上限より 1 件多く取って、切り詰められた（見きれない）ことを検出できるようにする。
        history_kwargs: dict[str, Any] = {"limit": RECONCILE_HISTORY_LIMIT + 1}
        if since is not None:
            history_kwargs["after"] = cutoff
        try:
            async for message in channel.history(**history_kwargs):
                examined += 1
                if examined > RECONCILE_HISTORY_LIMIT:
                    truncated = True
                    break
                created_at = getattr(message, "created_at", None)
                if cutoff is not None and created_at is not None and created_at < cutoff:
                    # 印より前に投稿されたものまで遡った（これより古いものは対象外）。
                    break
                if message.author.id != getattr(self.bot.user, "id", None):
                    continue
                if not message_matches(message, expected):
                    continue
                candidates.append(message)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "送信途中のスティッキーを照合できませんでした（印を残します）guild=%s channel=%s", guild_id, channel_id
            )
            self._reconcile_notes[channel_id] = "メッセージ履歴を取得できません"
            return False
        except Exception:
            logger.exception(
                "送信途中のスティッキーの照合に失敗しました（印を残します）guild=%s channel=%s", guild_id, channel_id
            )
            self._reconcile_notes[channel_id] = "メッセージ履歴を取得できません"
            return False
        if truncated:
            # 履歴を見きれていない。1 件だけ見つかっても、それが唯一とは限らないので引き継がない。
            logger.warning(
                "送信途中のスティッキーを探しきれませんでした（印を残します）guild=%s channel=%s",
                guild_id,
                channel_id,
            )
            self._reconcile_notes[channel_id] = "履歴が 200 件を超えているため、送信した投稿を特定できませんでした"
            return False
        # 同じ本文の投稿が 1 件だけなら、それを引き継ぐ。複数あるときは、どれが送信した
        # ものか履歴から区別できないので、取り違えて別の投稿を消さないよう印を残して
        # 管理者の確認に回す（`/sticky remove force: true` で片付けられる）。
        if len(candidates) > 1:
            logger.warning(
                "送信途中のスティッキーと本文が同じ投稿が複数あるため、引き継ぎません（印を残します）"
                " guild=%s channel=%s count=%s",
                guild_id,
                channel_id,
                len(candidates),
            )
            self._reconcile_notes[channel_id] = "同じ本文の投稿が複数あり、どれが送ったものか決められません"
            return False
        adopted = candidates[0] if candidates else None
        if adopted is None:
            # 印より後の投稿に見つからなかった＝送信は届いていない。印だけ消す。
            await sticky_service.clear_sending(self.bot.db, guild_id, channel_id)
            self._reconcile_notes.pop(channel_id, None)
            return True
        ok = await sticky_service.adopt_message(
            self.bot.db,
            guild_id,
            channel_id,
            message_id=adopted.id,
            posted_at=adopted.created_at,
            expected_last_message_id=sticky.last_message_id,
            expected_created_at=sticky.created_at,
        )
        self.forget_guild(guild_id)
        if not ok:
            # 登録が作り直された・別経路が先に記録した。取り違えないよう印は残して止める。
            logger.warning(
                "送信途中のスティッキーの投稿を引き継げませんでした（印を残します）guild=%s channel=%s message=%s",
                guild_id,
                channel_id,
                adopted.id,
            )
            return False
        logger.warning(
            "送信途中だったスティッキーの投稿を引き継ぎました guild=%s channel=%s message=%s",
            guild_id,
            channel_id,
            adopted.id,
        )
        self._reconcile_notes.pop(channel_id, None)
        return True

    # -- キャッシュ -----------------------------------------------------------
    def forget_guild(self, guild_id: int) -> None:
        # 破棄したあとに「破棄前に始まった読み取り」が古い値を書き戻さないよう、世代を進める。
        self._cache.pop(guild_id, None)
        self._cache_epoch[guild_id] = self._cache_epoch.get(guild_id, 0) + 1

    async def _guild_state(self, guild_id: int, *, fresh: bool = False) -> sticky_service.GuildStickies:
        now = time.monotonic()
        if not fresh:
            cached = self._cache.get(guild_id)
            if cached is not None and cached[1] > now:
                return cached[0]
        epoch = self._cache_epoch.get(guild_id, 0)
        state = await sticky_service.load_guild(self.bot.db, guild_id)
        if self._cache_epoch.get(guild_id, 0) == epoch:
            self._cache[guild_id] = (state, now + CONFIG_TTL_SECONDS)
        return state

    # -- メッセージ受信 → デバウンス → 再投稿 --------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        channel_id = getattr(message.channel, "id", None)
        if channel_id is None:
            return
        try:
            state = await self._guild_state(message.guild.id)
        except Exception:
            logger.exception("スティッキーの設定を読めませんでした（guild=%s）", message.guild.id)
            return
        if not state.config.enabled:
            return
        sticky = state.stickies.get(channel_id)
        if sticky is None:
            return
        if not sticky_service.should_track(
            state.config,
            sticky,
            is_bot=bool(getattr(message.author, "bot", False)),
            is_webhook=bool(message.webhook_id),
            is_system=bool(message.is_system()),
            message_id=message.id,
        ):
            return
        self._schedule(message.guild, message.channel)

    def _schedule(
        self,
        guild: discord.Guild,
        channel: Any,
        *,
        debounce: bool = True,
        force: bool = False,
    ) -> None:
        """そのチャンネルの再投稿を予約する（前の予約は取り消す）。

        `force=True` は本文を更新した直後など、最新メッセージが自分でも貼り直したいとき。
        """
        channel_id = channel.id
        if force:
            self._force_channels.add(channel_id)
        previous = self._tasks.pop(channel_id, None)
        if previous is not None and not previous.done():
            previous.cancel()
        task = asyncio.create_task(self._debounce_and_post(guild, channel, debounce=debounce))
        self._tasks[channel_id] = task
        self._task_guilds[channel_id] = guild.id
        task.add_done_callback(partial(self._forget_task, channel_id))

    async def _wait_guild_posts(self, guild_id: int) -> None:
        """そのギルドで送信中の貼り直しが終わるまで待つ（OFF の確定を送信と直列化する）。"""
        pending = [task for task, task_guild in list(self._inflight.items()) if task_guild == guild_id]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _forget_task(self, channel_id: int, task: asyncio.Task[None]) -> None:
        if self._tasks.get(channel_id) is task:
            self._tasks.pop(channel_id, None)
            self._task_guilds.pop(channel_id, None)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.error("スティッキーの再投稿タスクが失敗しました channel=%s", channel_id, exc_info=error)
        # 予約が残っていないチャンネルのロックは捨てる（チャンネル数の分だけ溜まらないように）。
        if channel_id not in self._tasks:
            lock = self._locks.get(channel_id)
            if lock is not None and not lock.locked():
                self._locks.pop(channel_id, None)

    def _cancel_guild(self, guild_id: int) -> int:
        """そのギルドの保留中タスクを取り消す（無効化・削除のとき）。"""
        canceled = 0
        for channel_id, task_guild in list(self._task_guilds.items()):
            if task_guild != guild_id:
                continue
            task = self._tasks.pop(channel_id, None)
            self._task_guilds.pop(channel_id, None)
            if task is not None and not task.done():
                task.cancel()
                canceled += 1
        return canceled

    def _lock_for(self, channel_id: int) -> asyncio.Lock:
        lock = self._locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[channel_id] = lock
        return lock

    def _config_lock(self, guild_id: int) -> asyncio.Lock:
        """ギルド単位の設定変更ロック（ON/OFF と予約・取消を直列化する）。"""
        lock = self._config_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._config_locks[guild_id] = lock
        return lock

    async def _debounce_and_post(
        self,
        guild: discord.Guild,
        channel: Any,
        *,
        debounce: bool = True,
    ) -> None:
        try:
            # デバウンス待ちの前に毎回 DB を読み直さない（新着のたびに読むと、すぐ取り消される
            # タスクのために 2 クエリずつ消費する）。待ったあとの判断は下のループで読み直す。
            state = await self._guild_state(guild.id)
            if not state.config.enabled:
                return
            sticky = state.active(channel.id)
            if sticky is None:
                return
            if debounce:
                await asyncio.sleep(state.config.debounce_seconds)
            # 再投稿間隔の下限まで待つ（待っている間に新着が来たら、このタスクは取り消され
            # 新しいタスクが残り時間から待ち直す）。間隔の残りが長くても、設定や停止状態を
            # 確認しながら残り時間がなくなるまで待つ（1 通だけで下部に戻らなくならないように）。
            waited = 0.0
            limit = sticky_service.MAX_REPOST_INTERVAL_SECONDS + sticky_service.MAX_DEBOUNCE_SECONDS
            while True:
                state = await self._guild_state(guild.id, fresh=True)
                if not state.config.enabled:
                    return
                sticky = state.active(channel.id)
                if sticky is None:
                    return
                wait = sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds)
                if wait > 0:
                    if waited >= limit:
                        logger.info(
                            "最短間隔を待ちきれないため、次の新着で貼り直します guild=%s channel=%s",
                            guild.id,
                            channel.id,
                        )
                        return
                    chunk = min(wait, MAX_WAIT_CHUNK_SECONDS)
                    await asyncio.sleep(chunk)
                    waited += chunk
                    continue
                async with self._lock_for(channel.id):
                    # ロック待ちの間に別の送信が済んで間隔が延びた・状態が変わった可能性がある。
                    state = await self._guild_state(guild.id, fresh=True)
                    if not state.config.enabled:
                        return
                    sticky = state.active(channel.id)
                    if sticky is None:
                        return
                    if (
                        sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds)
                        > 0
                    ):
                        # ロックを離して待ち直す（強制予約を捨てない）。
                        continue
                    force = channel.id in self._force_channels
                    # 送信中の 1 件は取り消しで中断しない（削除したのに記録できない、を防ぐ）。
                    post_task = asyncio.create_task(self._post(guild, channel, force=force))
                    self._inflight[post_task] = guild.id
                    post_task.add_done_callback(lambda finished: self._inflight.pop(finished, None))
                    try:
                        await asyncio.shield(post_task)
                    except asyncio.CancelledError:
                        with contextlib.suppress(BaseException):
                            await post_task
                        raise
                    if post_task.result() is None:
                        # 見送りの理由が「最短間隔」なら、強制予約を残して待ち直す
                        # （待っている間に間隔が延びた・設定が変わった場合）。
                        state = await self._guild_state(guild.id, fresh=True)
                        pending = state.active(channel.id) if state.config.enabled else None
                        if pending is not None and (
                            sticky_service.next_wait_seconds(
                                pending, min_interval_seconds=state.config.min_interval_seconds
                            )
                            > 0
                        ):
                            continue
                    # 投稿した・対象が無くなった・権限で止めたので、強制の意図は消費する。
                    self._force_channels.discard(channel.id)
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("スティッキーの再投稿に失敗しました guild=%s channel=%s", guild.id, channel.id)

    async def _auto_pause(self, guild: discord.Guild, channel_id: int, *, reason: str) -> None:
        """貼り直せないチャンネルを自動で一時停止する（新着のたびに失敗し続けない）。

        予約中のタスクは次に状態を読み直した時点で止まるため、ここでは取り消さない
        （実行中の自分自身を取り消してしまうのを避ける）。ログと監査記録を残す。
        """
        try:
            changed = await sticky_service.set_paused(self.bot.db, guild.id, channel_id, paused=True, reason=reason)
        except Exception:
            logger.exception("スティッキーを自動で一時停止できませんでした guild=%s channel=%s", guild.id, channel_id)
            return
        self.forget_guild(guild.id)
        if not changed:
            return
        logger.warning(
            "スティッキーを自動で一時停止しました guild=%s channel=%s reason=%s", guild.id, channel_id, reason
        )
        await self.record_admin_action(
            guild.id,
            actor_id=None,
            actor_name="システム",
            summary=f"{_mention_channel(channel_id)} のスティッキーを自動で一時停止しました（{reason}）。",
            target_id=channel_id,
            detail={"channels": [f"<#{channel_id}>"]},
        )

    async def _drop_missing_channel(self, guild: discord.Guild, channel_id: int) -> None:
        """チャンネルが存在しないとき、そのスティッキーの登録を解除する。"""
        if guild.get_channel(channel_id) is not None:
            # チャンネルは残っている（一時的な失敗）。次の新着で再開する。
            logger.info("スティッキーの投稿先が見つかりませんでした guild=%s channel=%s", guild.id, channel_id)
            return
        try:
            removed = await sticky_service.remove_sticky(self.bot.db, guild.id, channel_id)
        except Exception:
            logger.exception(
                "チャンネル消失に伴うスティッキーの解除に失敗しました guild=%s channel=%s", guild.id, channel_id
            )
            return
        self.forget_guild(guild.id)
        if removed is None:
            return
        logger.warning("チャンネルが存在しないためスティッキーを解除しました guild=%s channel=%s", guild.id, channel_id)
        await self.record_admin_action(
            guild.id,
            actor_id=None,
            actor_name="システム",
            summary=f"{_mention_channel(channel_id)} のスティッキーを、チャンネルが見つからないため解除しました。",
            target_id=channel_id,
            detail={"channels": [f"<#{channel_id}>"]},
        )

    async def _post(
        self, guild: discord.Guild, channel: discord.TextChannel, *, force: bool = False
    ) -> discord.Message | None:
        """現在のスティッキーを貼り直す（古い 1 件を消してから送る）。

        呼び出し側はチャンネルごとのロックを取っていること。`force=True` は本文を更新した
        直後など、最新メッセージが自分でも貼り直すとき（通常の新着では最新 ID を尊重する）。
        """
        state = await self._guild_state(guild.id, fresh=True)
        if not state.config.enabled:
            return None
        sticky = state.active(channel.id)
        if sticky is None:
            return None
        if sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds) > 0:
            # 直前に投稿したばかり。次の新着で再開する（ここで待つとタスクが長く残る）。
            return None
        if sticky.pending_since is not None:
            # 前回の送信が記録まで届いていない。照合できるまで貼り直さない（二重を防ぐ）。
            # 呼び出し側がチャンネルロックを持っているので、ロック内の版を使う。
            if not await self._reconcile_channel_locked(guild.id, channel.id, sticky=sticky):
                logger.warning(
                    "送信途中のスティッキーを照合できないため、貼り直しを見送ります guild=%s channel=%s",
                    guild.id,
                    channel.id,
                )
                return None
            state = await self._guild_state(guild.id, fresh=True)
            if not state.config.enabled:
                return None
            sticky = state.active(channel.id)
            if sticky is None:
                return None
            if sticky_service.next_wait_seconds(sticky, min_interval_seconds=state.config.min_interval_seconds) > 0:
                # 引き継いだ投稿がさっきのもの。最短間隔を空けてから貼り直す（呼び出し側が待つ）。
                return None
        if not force and sticky_service.is_already_last(sticky, latest_message_id=channel.last_message_id):
            return None
        member = guild.me
        if member is None:
            logger.warning("スティッキーを投稿できません（Bot のメンバー情報がありません）guild=%s", guild.id)
            return None
        # 登録・再開と同じ権限検査を投稿前にも行い、足りなければ自動停止する。
        problem = self._post_channel_problem(guild, channel)
        if problem is not None:
            await self._auto_pause(
                guild,
                channel.id,
                reason=f"{problem}（自動停止しました。権限を戻してから `/sticky resume` で再開してください。）",
            )
            return None

        old_id = sticky.last_message_id
        # 記録の compare-and-set に使う「読んだ時点の値」。外部で消えていたら None に戻す。
        expected_id = old_id
        if old_id is not None:
            try:
                await channel.get_partial_message(old_id).delete()
            except discord.NotFound:
                # 外部で消えている。記録を消してから貼り直す。
                await sticky_service.clear_last_message(
                    self.bot.db, guild.id, channel.id, expected_last_message_id=old_id
                )
                expected_id = None
            except discord.Forbidden:
                # 削除できないまま貼ると重複するので、投稿せずに自動で止める。
                await self._auto_pause(
                    guild,
                    channel.id,
                    reason=(
                        "古いスティッキーを削除する権限（メッセージの管理）がないため自動停止しました。"
                        "権限を戻してから `/sticky resume` で再開してください。"
                    ),
                )
                return None
            except discord.HTTPException:
                logger.warning("古いスティッキーの削除に失敗しました guild=%s channel=%s", guild.id, channel.id)
                return None

        # 送信の直前に「送信中」を記録する。送信の途中でプロセスが止まっても、
        # 再起動後にチャンネルの直近メッセージと照合して投稿 ID を引き継げるようにする。
        body = sticky_body_text(sticky.content)
        if not await sticky_service.begin_send(
            self.bot.db,
            guild.id,
            channel.id,
            content=body,
            expected_created_at=sticky.created_at,
        ):
            return None
        try:
            message = await channel.send(
                embed=sticky_embed(sticky.content),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.NotFound:
            # チャンネル自体が消えているなら登録も解除する（孤児を残さない）。
            await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            await self._drop_missing_channel(guild, channel.id)
            return None
        except discord.Forbidden:
            await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            await self._auto_pause(
                guild,
                channel.id,
                reason="スティッキーを送信する権限がないため自動停止しました。権限を戻してから `/sticky resume` で再開してください。",
            )
            return None
        except discord.HTTPException:
            # 5xx などは「届いたか分からない」。印を残して、次に照合してから貼り直す
            # （消してしまうと、届いていた 1 件を見失って二重になる）。
            logger.warning(
                "スティッキーの投稿の結果が分かりません（印を残します）guild=%s channel=%s", guild.id, channel.id
            )
            return None

        try:
            recorded = await sticky_service.record_post(
                self.bot.db,
                guild.id,
                channel.id,
                message_id=message.id,
                expected_last_message_id=expected_id,
                expected_created_at=sticky.created_at,
            )
        except Exception:
            # 記録できなかった（DB エラー等）。古い 1 件はもう消しているので、残すと
            # 次回の貼り直しで二重になる。自分が貼った 1 件を取り消す。
            logger.exception("スティッキーの投稿を記録できませんでした guild=%s channel=%s", guild.id, channel.id)
            if await self._discard_message(guild, channel, message):
                # 貼った 1 件を消せたので、送信の印も残さない（次回の照合で詰まらない）。
                await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            return None
        self.forget_guild(guild.id)
        if not recorded:
            # 別の経路が先に投稿した・一時停止・削除・作り直された。自分が貼った 1 件は消す。
            logger.info("スティッキーの記録が更新されなかったため、貼った 1 件を消します channel=%s", channel.id)
            if await self._discard_message(guild, channel, message):
                await sticky_service.clear_sending(self.bot.db, guild.id, channel.id)
            return None
        return message

    async def _discard_message(
        self, guild: discord.Guild, channel: discord.abc.GuildChannel, message: discord.Message
    ) -> bool:
        """記録できなかった 1 件を消す（残すとスティッキーが二重になる）。

        消せなかった場合は、そのメッセージ ID を理由に残して自動停止し、次の新着で
        別のスティッキーが貼られて二重になるのを防ぐ（一覧の理由から ID を確認できる）。
        """
        try:
            await message.delete()
        except discord.NotFound:
            return True
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "仮に貼ったスティッキーを消せませんでした guild=%s channel=%s message=%s",
                guild.id,
                channel.id,
                message.id,
            )
            await self._auto_pause(
                guild,
                channel.id,
                reason=(
                    f"記録できなかったメッセージ（ID {message.id}）を削除できないため自動停止しました。"
                    "チャンネルを確認して手動で削除し、`/sticky resume` で再開してください。"
                ),
            )
            return False
        return True

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """チャンネルが消えたら登録も消す（孤児の行とタスクを残さない）。"""
        if channel.guild is None:
            return
        task = self._tasks.pop(channel.id, None)
        self._task_guilds.pop(channel.id, None)
        if task is not None and not task.done():
            task.cancel()
        try:
            removed = await sticky_service.remove_sticky(self.bot.db, channel.guild.id, channel.id)
        except Exception:
            logger.exception("チャンネル削除に伴うスティッキーの後始末に失敗しました channel=%s", channel.id)
            return
        if removed is not None:
            self.forget_guild(channel.guild.id)
            logger.warning(
                "チャンネル削除に伴いスティッキーを削除しました guild=%s channel=%s", channel.guild.id, channel.id
            )
            await self.record_admin_action(
                channel.guild.id,
                actor_id=None,
                actor_name="システム",
                summary=f"{_mention_channel(channel.id)} のスティッキーを、チャンネル削除に伴い削除しました。",
                target_id=channel.id,
                detail={"channels": [f"<#{channel.id}>"]},
            )

    # -- 共通 UI -------------------------------------------------------------
    async def _defer(self, ctx: commands.Context) -> None:
        """スラッシュ実行は 3 秒ルールに間に合わせるため、DB・送信の前に応答を保留する。

        `ephemeral=True` で保留する（保留の公開範囲を後続の返信が引き継ぐため、非公開
        チャンネルの本文プレビューが公開側に出ないようにする）。
        """
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

    async def _reply(self, ctx: commands.Context, embed: discord.Embed) -> None:
        """管理向けの返信（スラッシュでは実行者だけに表示する）。

        interaction が期限切れになると `ctx.send()` は通常の公開送信へ落ちるため、
        スラッシュでは followup を直接使い、送れないときは何も投稿しない。
        """
        interaction = ctx.interaction
        if interaction is not None:
            try:
                await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning("スティッキーの返信を送れませんでした（interaction の期限切れ）", exc_info=True)
            return
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _send_admin_prompt(self, ctx: commands.Context, embed: discord.Embed) -> discord.Message | None:
        """確認用のメッセージを送る（スラッシュでは実行者だけに表示し、失敗したら何も出さない）。"""
        interaction = ctx.interaction
        if interaction is not None:
            try:
                return await interaction.followup.send(
                    embed=embed,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                    wait=True,
                )
            except discord.HTTPException:
                logger.warning("スティッキーの確認を送れませんでした（interaction の期限切れ）", exc_info=True)
                return None
        return await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _slash(ctx: commands.Context) -> bool:
        """スラッシュ実行か（本文プレビューを実行者だけに見せられるか）。"""
        return ctx.interaction is not None

    def _target_channel(self, ctx: commands.Context, channel: discord.TextChannel | None) -> discord.TextChannel | None:
        """操作対象のチャンネル（省略時は実行したチャンネル）。テキストチャンネル以外は None。"""
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            return None
        return target

    def _status_embed(
        self,
        config: sticky_service.StickyConfig,
        stickies: list[sticky_service.StickyMessage],
    ) -> discord.Embed:
        embed = info_embed(
            "📌 スティッキーメッセージ（sticky）",
            "チャンネルの下部に残る固定メッセージです（既定 OFF）。",
        )
        field(embed, "状態", "ON（新着のたびに貼り直します）" if config.enabled else "OFF（何もしません）")
        field(embed, "デバウンス", f"{config.debounce_seconds} 秒")
        field(embed, "再投稿間隔の下限", f"{config.min_interval_seconds} 秒")
        paused = sum(1 for sticky in stickies if sticky.paused)
        field(embed, "登録チャンネル", f"{len(stickies)} 件（一時停止 {paused} 件）")
        if config.updated_at:
            who = f"<@{config.updated_by}>" if config.updated_by else "不明"
            field(embed, "最終変更", f"{config.updated_at}\n{who}", inline=False)
        return embed

    async def _show_status(self, ctx: commands.Context) -> None:
        if ctx.guild is None:
            return
        state = await self._guild_state(ctx.guild.id, fresh=True)
        await self._reply(ctx, self._status_embed(state.config, list(state.stickies.values())))

    async def _save(self, ctx: commands.Context, **fields: Any) -> tuple[sticky_service.StickyConfig, dict] | None:
        if ctx.guild is None:
            return None
        try:
            config, changes = await sticky_service.save_config(
                self.bot.db, ctx.guild.id, updated_by=ctx.author.id, **fields
            )
        except ValueError as exc:
            await self._reply(ctx, error_embed("設定を保存できませんでした", str(exc)))
            return None
        self.forget_guild(ctx.guild.id)
        if changes:
            await self._record_settings_change(ctx, changes)
        return config, changes

    def _describe_changes(self, changes: dict[str, dict[str, Any]]) -> list[str]:
        return [sticky_service.describe_change(key, values) for key, values in changes.items()]

    async def _record_settings_change(self, ctx: commands.Context, changes: dict[str, dict[str, Any]]) -> None:
        """設定変更を監査記録に残す（詳細監査ログが OFF のギルドでは書き込まない）。"""
        if ctx.guild is None:
            return
        try:
            config = await audit_service.get_config(self.bot.db, ctx.guild.id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="settings_update",
                    actor_id=ctx.author.id,
                    actor_name=str(ctx.author),
                    detail={"changes": self._describe_changes(changes)},
                ),
            )
        except Exception:
            logger.exception("スティッキー設定の変更を監査記録に残せませんでした guild=%s", ctx.guild.id)

    async def record_admin_action(
        self,
        guild_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None,
        summary: str,
        target_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """設定以外の管理操作（登録・削除・一時停止）を記録する。"""
        if actor_id is not None:
            # 自動の操作（actor_id が None）で最終変更者を NULL に上書きしない。
            try:
                await sticky_service.touch_config(self.bot.db, guild_id, updated_by=actor_id)
            except Exception:
                logger.exception("スティッキーの管理操作の更新者を記録できませんでした guild=%s", guild_id)
        self.forget_guild(guild_id)
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="sticky_admin_action",
                    actor_id=actor_id,
                    actor_name=actor_name,
                    target_id=target_id,
                    detail={"summary": summary, **(detail or {})},
                ),
            )
        except Exception:
            logger.exception("スティッキーの管理操作を監査記録に残せませんでした guild=%s", guild_id)

    async def delete_sticky(
        self,
        guild_id: int,
        channel_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None = None,
        expected_created_at: str | None = None,
        allow_unresolved: bool = False,
    ) -> bool | None:
        """登録を消し、貼ってあったメッセージも消す。

        貼ってあるメッセージの削除を先に確かめてから登録を消す（削除に失敗したときに
        投稿 ID を失わない）。削除できなかった場合は例外（`Forbidden` / `HTTPException`）
        を送出し、登録は残す。登録が無い・確認した登録と違う場合は None。

        `allow_unresolved=True` は、送信途中の投稿を照合できないときでも管理者の指示で
        印ごと消す（残った投稿は手動で確認・削除してもらう）。
        """
        # 進行中の貼り直し（削除→送信）と直列化する。
        async with self._lock_for(channel_id):
            sticky = await sticky_service.get_sticky(self.bot.db, guild_id, channel_id)
            if sticky is None:
                return None
            if expected_created_at is not None and sticky.created_at != expected_created_at:
                # 確認した登録ではない（作り直された）ので、予約にも触らない。
                return None
            if sticky.pending_since is not None:
                # 送信途中の投稿が残っているかもしれない。照合できるまで削除しない
                # （投稿 ID を知らないまま登録を消すと、孤児の投稿が残る）。
                if not allow_unresolved and not await self._reconcile_channel_locked(
                    guild_id, channel_id, sticky=sticky
                ):
                    # 印はそのまま残す（登録を消すときに一緒に消える。途中で失敗しても
                    # 印が残り、次の貼り直しで二重にならない）。
                    note = self._reconcile_notes.get(channel_id, "送信の結果を確認できませんでした")
                    raise SendingUnresolved(note)
                if allow_unresolved:
                    logger.warning(
                        "送信途中の印を残したまま、管理者の指示で削除します guild=%s channel=%s",
                        guild_id,
                        channel_id,
                    )
                sticky = await sticky_service.get_sticky(self.bot.db, guild_id, channel_id)
                if sticky is None:
                    return None
            task = self._tasks.pop(channel_id, None)
            self._task_guilds.pop(channel_id, None)
            if task is not None and not task.done():
                task.cancel()
            if sticky.last_message_id is not None:
                guild = self.bot.get_guild(guild_id)
                channel: Any = guild.get_channel(channel_id) if guild is not None else None
                if channel is None and guild is not None:
                    # キャッシュに無いだけかもしれない。REST で取り直す。
                    try:
                        channel = await guild.fetch_channel(channel_id)
                    except discord.NotFound:
                        channel = None
                # 取り直せないときも、ID だけでメッセージを消せる口を使う
                # （キャッシュに無いことを理由に投稿 ID を失わない）。
                messageable = channel if channel is not None else self.bot.get_partial_messageable(channel_id)
                with contextlib.suppress(discord.NotFound):
                    await messageable.get_partial_message(sticky.last_message_id).delete()
                # Forbidden / HTTPException は呼び出し側で扱う（登録は残す）。
            removed = await sticky_service.remove_sticky(
                self.bot.db, guild_id, channel_id, expected_created_at=sticky.created_at
            )
        self.forget_guild(guild_id)
        if removed is None:
            return None
        await self.record_admin_action(
            guild_id,
            actor_id=actor_id,
            actor_name=actor_name,
            summary=f"{_mention_channel(channel_id)} のスティッキーを削除しました。",
            target_id=channel_id,
            detail={"channels": [f"<#{channel_id}>"]},
        )
        return True

    # -- Web ダッシュボードからの操作 -----------------------------------------
    def web_channel_problem(self, guild_id: int, channel_id: int) -> str | None:
        """Web からの登録・再開の前に、貼り直せるチャンネルかを確かめる（コマンドと同じ条件）。"""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return "Bot がこのサーバーに参加していません。"
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return "固定メッセージを置くテキストチャンネルが見つかりません。"
        return self._post_channel_problem(guild, channel)

    async def web_sync(self, guild_id: int, *, channel_id: int | None = None) -> dict[str, Any]:
        """Web で設定・登録を変えたあと、貼り直しをすぐ反映する（コマンドと同じ手順）。

        `channel_id` ありはそのチャンネルだけ（ON なら強制で貼り直す）、なしはギルド全体
        （ON なら全登録を強制で貼り直し、OFF なら進行中を待って予約を取り消す）。
        戻り値は `{"ok": bool, "reason": str | None}`。
        """
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        if channel_id is not None:
            channel: discord.abc.GuildChannel | discord.Thread | None = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                try:
                    channel = await guild.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden):
                    channel = None
            if not isinstance(channel, discord.TextChannel):
                return {"ok": False, "reason": "固定メッセージを置くテキストチャンネルが見つかりません。"}
            config = await sticky_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                # OFF のあいだは投稿しないので、送信権限を理由に保存を失敗させない。
                self.forget_guild(guild_id)
                return {"ok": True, "reason": None}
            problem = self._post_channel_problem(guild, channel)
            if problem is not None:
                return {"ok": False, "reason": problem}
            self._schedule(guild, channel, debounce=False, force=True)
            self.forget_guild(guild_id)
            return {"ok": True, "reason": None}
        async with self._config_lock(guild_id):
            try:
                # 予約の対象を読む前に、最新の設定・登録を読み直す（失敗を「対象ゼロ」と混同しない）。
                state = await self._guild_state(guild_id, fresh=True)
            except Exception:
                logger.exception("スティッキーの設定を読み直せませんでした guild=%s", guild_id)
                return {"ok": False, "reason": "設定を読み直せませんでした。少し待ってから、もう一度お試しください。"}
            if state.config.enabled:
                await self._prune_guild_missing_channels(guild)
                await self._schedule_guild_stickies(guild, force=True)
            else:
                # OFF を確定してから予約を取り消す（待つ間に ON に戻された予約を消さない）。
                await self._wait_guild_posts(guild_id)
                latest = await sticky_service.get_config(self.bot.db, guild_id)
                if not latest.enabled:
                    self._cancel_guild(guild_id)
        self.forget_guild(guild_id)
        return {"ok": True, "reason": None}

    async def web_delete(
        self,
        guild_id: int,
        channel_id: int,
        *,
        actor_id: int | None,
        actor_name: str | None,
        expected_created_at: str | None = None,
    ) -> dict[str, Any]:
        """Web からの登録解除。Discord に貼ってある投稿も消す（`/sticky remove` と同じ処理）。"""
        try:
            removed = await self.delete_sticky(
                guild_id,
                channel_id,
                actor_id=actor_id,
                actor_name=actor_name,
                expected_created_at=expected_created_at,
            )
        except SendingUnresolved:
            return {
                "ok": False,
                "reason": "送信の結果を確認できないため解除できません。少し待ってから、もう一度お試しください。",
            }
        except (discord.Forbidden, discord.HTTPException):
            return {
                "ok": False,
                "reason": "Discord の固定メッセージを削除できませんでした（Bot の「メッセージの管理」権限を確認してください）。",
            }
        if removed is None:
            return {"ok": False, "reason": "そのチャンネルの固定メッセージは登録されていません。"}
        return {"ok": True, "reason": None}

    def _post_channel_problem(self, guild: discord.Guild, channel: discord.TextChannel) -> str | None:
        member = guild.me
        if member is None:
            return "Bot のメンバー情報を取得できません。少し待ってからやり直してください。"
        permissions = channel.permissions_for(member)
        if not permissions.send_messages:
            return f"{channel.mention} にメッセージを送る権限がありません。"
        if not permissions.embed_links:
            # スティッキーは Embed で投稿するため、この権限が無いと送信が拒否される。
            # 古い 1 件を消したあとに失敗すると見失うので、先に確認して止める。
            return (
                f"{channel.mention} で `リンクの埋め込み` 権限がありません。"
                "スティッキーは Embed で表示するため、権限を付けてから登録してください。"
            )
        if not permissions.manage_messages:
            return (
                f"{channel.mention} で `メッセージの管理` 権限がありません。"
                "古いスティッキーを消せず重複するため、権限を付けてから登録してください。"
            )
        return None

    async def _schedule_guild_stickies(self, guild: discord.Guild, *, force: bool = False) -> int:
        """ギルドの有効なスティッキーをすぐに貼り直す（ON・再開のとき）。

        `force=True` は最新メッセージが自分でも貼り直す（OFF 中に変えた本文を反映する）。
        """
        try:
            state = await self._guild_state(guild.id, fresh=True)
        except Exception:
            logger.exception("スティッキーの設定を読めませんでした guild=%s", guild.id)
            return 0
        if not state.config.enabled:
            return 0
        scheduled = 0
        for channel_id, sticky in state.stickies.items():
            if sticky.paused:
                continue
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            self._schedule(guild, channel, debounce=False, force=force)
            scheduled += 1
        return scheduled

    # -- 管理者向けコマンド ---------------------------------------------------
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
            "\n貼ってあるメッセージも消します。実行するには下の「削除する」を押してください"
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
            await message.edit(view=StickyRemoveView(self))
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


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(Sticky(bot))
