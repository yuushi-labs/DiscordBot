"""`/setup` の完了処理（部分適用の保存とダッシュボードへの帰還）。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import error_embed, info_embed, member_has_permission
from services import setup_sessions, setup_state
from services.guild_settings import get_settings

from .apply import _save_draft_partially
from .constants import (
    _AI_KEYS,
    _BASE_KEYS,
    EDITED_KEYS_KEY,
    PENDING_ASSET_KEY,
    RETRY_KEYS_KEY,
    _changed_item_keys,
    _reasons_still_valid,
    _value_saved,
)
from .embeds import partial_result_embed
from .sessions import (
    _drafts_apart,
    _pending_assets,
    _retry_pending_assets,
    _same_draft,
    _setup_lock,
)

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


async def _finish_setup(interaction: discord.Interaction, bot: DiscordBot, session) -> None:
    """下書きを部分適用で保存し、ダッシュボードへ戻る（ウィザード完了・ダッシュボード編集の共通経路）。"""
    assert interaction.guild is not None
    await interaction.response.defer()
    # 設定の適用から理由の確定まではギルド単位で直列化する（同じギルドの別の保存が間に挟まって、
    # 古い失敗理由が新しい成功を「要手動対応」に戻さないようにする）。
    # **画面の描き直しと結果の表示はロックの外で行う**（チェックリストの集計はギルドの
    # ライブ状態を読むため、待たせると他の保存が詰まる）。
    notice: tuple[str, str] | None = None
    result: dict[str, Any] | None = None
    async with _setup_lock(interaction.guild.id):
        # ロック待ちの間に、完了操作の連打や別の保存がセッションを消している・書き換えている
        # ことがある。押下時に読んだ古い下書きで保存すると、その間に別の管理者が変えた値を
        # 古い値へ戻してしまう（結果は「保存しました」と出てしまう）。ロックを取った後に
        # 読み直し、消えている・書き換わっていれば**押したときの下書きは保存しない**。
        try:
            latest = await setup_sessions.get(bot.db, session.message_id)
        except Exception:
            # defer 済みなので、外に出すと無反応になる（読めなかったことを必ず返す）。
            logger.exception("セッションを読み直せませんでした guild=%s", interaction.guild.id)
            latest = None
            notice = (
                "設定を保存できませんでした",
                "この画面の状態を読み直せませんでした。時間をおいて、`/setup` からもう一度お試しください。",
            )
        if notice is None and latest is None:
            # すでに完了している（先の完了操作が保存済み）。古い入力内容は保存しない。
            notice = (
                "この画面の設定はすでに保存が終わっています",
                "押したときの古い入力内容は保存していません。続けるときはダッシュボードからもう一度開いてください。",
            )
        if notice is None and latest is not None and not _same_draft(latest, session):
            # 別の操作が下書きを書き換えている（まだ完了していない入力）。押したときに
            # 見えていた内容ではないので、その人の未確定の入力を代わりに保存しない。
            notice = (
                "ほかの操作でこの画面の設定が変わりました",
                "押したときの古い入力内容は保存していません。ダッシュボードから開き直して、"
                "いまの内容を確認してください。",
            )
        if notice is None and latest is not None:
            result = await _finish_setup_locked(interaction, bot, latest)
    if notice is not None:
        # お知らせはロックの外で送る（送信待ちの間に同じギルドの他の保存を止めない）。
        try:
            await interaction.followup.send(embed=info_embed(*notice), ephemeral=True)
        except Exception:
            logger.exception("保存しなかった理由を送れませんでした guild=%s", interaction.guild.id)
        return
    if result is None:
        # 保存そのものに失敗した（理由は `_finish_setup_locked` が知らせている）。
        return
    # 結果は**先に**返す（ダッシュボードの描き直しは集計を伴い、遅くなり得るため、
    # 「保存できたか」の表示をその待ちに巻き込まない）。
    try:
        await interaction.followup.send(embed=partial_result_embed(**result), ephemeral=True)
    except Exception:
        logger.exception("保存結果を送れませんでした guild=%s", interaction.guild.id)
    try:
        # ダッシュボードの View はウィザード各 View を参照するため、循環 import を避けて
        # 描き直しのときだけ取り込む。
        from .views_dashboard import _dashboard_message

        embed, view = await _dashboard_message(bot, interaction.guild)
        await interaction.edit_original_response(embed=embed, view=view)
    except Exception:
        logger.exception("ダッシュボードを表示できませんでした guild=%s", interaction.guild.id)
        await _setup_error_notice(interaction, "ダッシュボードを表示できませんでした")


async def _finish_setup_locked(interaction: discord.Interaction, bot: DiscordBot, session) -> dict[str, Any] | None:
    """`_finish_setup` の本体（ギルド単位のロックの中だけから呼ぶ）。

    保存の結果を `partial_result_embed()` の引数として返す（画面の描き直しと結果の表示は
    ロックの外で行う）。保存そのものに失敗したときは `None`（理由はここで知らせる）。
    """
    assert interaction.guild is not None
    guild = interaction.guild
    draft = dict(session.draft)
    draft.pop("edit_mode", None)
    # 画面を開いた時点の設定（`_settings_base`）を基準にする。無ければ保存直前に読んだ設定を基準にする。
    base = draft.get("_settings_base")
    if not isinstance(base, Mapping):
        base = None
    attempted: list[str] = []
    applied: list[str] = []
    skipped: dict[str, str] = {}
    # 記録できていない作成物（再試行しても残った件数）。設定の保留と合わせて、両方空のときだけ
    # セッションを消す（作成物の記録待ちを残したまま消さない）。
    remaining_assets: list[dict[str, Any]] = _pending_assets(draft)
    try:
        # 作成済みなのに記録できなかった資産があれば、ここで記録をやり直す。
        remaining_assets = await _retry_pending_assets(bot, guild, session)
        # 設定の読み直し自体も失敗し得る（defer 済みなので、外に出すと無反応になる）。
        settings_now = await get_settings(bot.db, guild.id)
        # 前回の保存で保留になった項目を、利用者が選び直して**現在の値に戻した**場合は、
        # その項目の古い理由を消す（値を書き直す必要はない。控えた値をそのまま送っただけの
        # ときは値が現在と違うので、ここには入らない）。
        # **この画面で選んだ（`EDITED_KEYS_KEY`）項目だけ**を「戻した」とみなす
        # （`_goto()` が補った現在値だけで、触っていない項目の保留理由を消さない）。
        edited = set(draft.get(EDITED_KEYS_KEY) or [])
        reverted = [
            key
            for key in (draft.get(RETRY_KEYS_KEY) or [])
            if key in draft and key in edited and _value_saved(settings_now, key, draft[key])
        ]
        attempted = sorted(set(_changed_item_keys(draft, settings_now, base=base)) | set(reverted))
        applied, skipped = await _save_draft_partially(
            bot, guild, draft, actor=interaction.user, baseline=settings_now, base=base
        )
    except Exception:
        # 予期しない保存の失敗（DB の例外など）。defer 済みなので、何も返さずに終わると
        # 「押しても何も起きない」に見える。理由だけは必ず返す。
        logger.exception("セットアップの設定を保存できませんでした guild=%s", guild.id)
        await _setup_error_notice(interaction, "設定を保存できませんでした")
        return None
    # できなかった理由をギルドに残す（今回の保存で扱った項目だけ置き換え、他の項目の理由は残す）。
    reasons_saved = True
    blocked_keys: set[str] = set(skipped)
    try:
        # この判定の間に、別の管理者の保存で同じ値が入っていれば、古い失敗理由を残さない
        # （先に保存できた値を、あとから来た失敗理由で「要手動対応」に戻さない）。
        latest = await get_settings(bot.db, guild.id)
        still_blocked = _reasons_still_valid(draft, latest, skipped)
        # 案内（「チェックリストに残ります」）は、実際に理由が残った項目だけで出す。
        blocked_keys = set(still_blocked)
        await setup_state.merge_blocked(bot.db, guild.id, attempted=attempted, reasons=still_blocked)
    except Exception:
        # 理由を残せなかったことを結果に明記する（チェックリストに出る、と案内しない）。
        reasons_saved = False
        logger.exception("保存できなかった理由を残せませんでした guild=%s", guild.id)
    retry_draft_lost = False
    draft_kept = False
    # 保存の途中（ロール・チャンネル作成などの `await` の間）に、ほかの管理者が同じ画面の
    # 下書きを書き換えていることがある。こちらが削除・置き換えるとその入力を黙って消すため、
    # 書き換わっていたら**下書きには触らない**（下の削除・置き換えは下書きが同じときだけ行う）。
    expected_draft: dict[str, Any] | None = None
    try:
        stored = await setup_sessions.get(bot.db, session.message_id)
    except Exception:
        stored = None
        logger.exception("下書きの状態を確かめられませんでした guild=%s", guild.id)
    if stored is not None and _drafts_apart(stored.draft, draft):
        draft_kept = True
    elif stored is not None:
        expected_draft = dict(stored.draft)
    if draft_kept:
        logger.info("下書きが別の操作で書き換わったため、完了時の下書きの更新を行いません guild=%s", guild.id)
    elif skipped or remaining_assets:
        # 一部だけ保存できたときも、できなかった項目の入力値（選んだロールや数値）をセッションに残す
        # （理由だけ残して選び直しからにしない。次の保存で直せる）。
        # **下書きはマージではなく置き換える**: 失敗した項目以外の古い値を残すと、画面を開いて
        # いない間に別の管理者が変えた項目を、次の保存で古い値に戻してしまう。基準（`_settings_base` /
        # `_ai_base`）も保存後の値で置き直し、触っていない項目を「変更」と読み違えないようにする。
        try:
            latest = await get_settings(bot.db, guild.id)
            keep = [key for key in skipped if key in draft]
            if not member_has_permission(interaction.user, "administrator"):
                # AI の設定は管理者だけが保存できる。権限のない人の入力を再試行用に残すと、
                # 同じダッシュボードから別の Administrator が**別の項目**を保存したときに、
                # その人が確認していない AI の変更まで一緒に適用され得る。入力は残さず、
                # 権限のある人が AI の画面から入れ直す（結果の理由にもそう出る）。
                keep = [key for key in keep if key not in _AI_KEYS]
            retry_draft = {key: draft[key] for key in keep}
            # どの項目が「前回の保存で保留になった項目」かを控える（利用者が選び直して現在の値に
            # 戻したとき、その項目の古い理由だけを消せるようにする）。
            retry_draft[RETRY_KEYS_KEY] = sorted(skipped)
            retry_draft["_settings_base"] = {key: getattr(latest, key) for key in _BASE_KEYS}
            retry_draft["_ai_base"] = {key: getattr(latest, key) for key in _AI_KEYS}
            # 再試行で記録できた分は残さない（古い `draft` の控えを書き戻さない）。
            retry_draft[PENDING_ASSET_KEY] = remaining_assets
            saved = await setup_sessions.replace_draft(
                bot.db, session.message_id, step="dashboard", draft=retry_draft, expected_draft=expected_draft
            )
            if saved is None:
                try:
                    still = await setup_sessions.get(bot.db, session.message_id)
                except Exception:
                    still = None
                if still is not None:
                    # 置き換える直前に別の操作が書き換えた（その入力を消さない）。
                    logger.info("下書きが書き換わったため再試行用の下書きを置き換えませんでした guild=%s", guild.id)
                    draft_kept = True
                else:
                    # セッションが消えている（完了ボタンの連打など）。古い下書きは無いが、
                    # 再試行の入力も残せていないので、そのまま「次に保存すれば直る」とは案内しない。
                    logger.info("セッションが無いため再試行用の下書きを残せませんでした guild=%s", guild.id)
                    retry_draft_lost = True
        except Exception:
            logger.exception("セッションを残せませんでした guild=%s", guild.id)
            retry_draft_lost = True
            # **古い下書きを残さない**: 置き換えに失敗した古い下書きは、保存済みの値と
            # 現在の設定を混ぜた状態で残り、あとで別の管理者の変更を巻き戻し得る。
            # 再試行の入力は失うが、古い値からの再開より安全側に倒す。
            try:
                if not await setup_sessions.delete(bot.db, session.message_id, expected_draft=expected_draft):
                    draft_kept = True
            except Exception:
                logger.exception("古い下書きを破棄できませんでした guild=%s", guild.id)
    else:
        try:
            if not await setup_sessions.delete(bot.db, session.message_id, expected_draft=expected_draft):
                draft_kept = True
        except Exception:
            logger.exception("セッションを削除できませんでした guild=%s", guild.id)
    return {
        "applied": applied,
        "skipped": skipped,
        "reasons_saved": reasons_saved,
        "pending_assets": remaining_assets,
        "blocked_keys": blocked_keys,
        "retry_draft_lost": retry_draft_lost,
        "draft_kept": draft_kept,
    }


async def _setup_error_notice(interaction: discord.Interaction, title: str) -> None:
    """defer 後の失敗を、押した人にだけ見える形で知らせる（失敗しても例外にしない）。"""
    try:
        await interaction.followup.send(
            embed=error_embed(
                title,
                "一時的なエラーの可能性があります。時間をおいて、`/setup` からもう一度お試しください。",
            ),
            ephemeral=True,
        )
    except Exception:
        logger.exception("セットアップのエラー表示を送れませんでした")


async def _show_dashboard(interaction: discord.Interaction, bot: DiscordBot, session) -> None:
    """ダッシュボードからの項目編集を保存し、ダッシュボードへ戻る（部分適用）。"""
    await _finish_setup(interaction, bot, session)
