"""`/setup` の 7 ページ構成（前へ/次へ）を組み立てる共通モジュール。

1 つのメッセージを編集して Page 1〜7 を往復する。進行状態は `message.id` をキーに
`setup_sessions` へ保存し、再起動後も続きから再開できる。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import error_embed
from services import levels as levels_service
from services import setup_sessions
from services import welcome as welcome_service
from services.guild_settings import GuildSettings, get_settings

from .catalog import _build_checklist
from .constants import _changed_item_keys
from .embeds import (
    completion_embed,
    features_embed,
    step1_embed,
    step2_embed,
    step3_embed,
    step4_embed,
    step5_embed,
)
from .sessions import _get_or_create_session
from .urls import dashboard_url

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

PAGE_COUNT = 7
PAGE_STEPS: dict[int, str] = {
    1: "preset",
    2: "log",
    3: "roles",
    4: "quarantine",
    5: "ai",
    6: "features",
    7: "finish",
}
PAGE_LABELS: dict[int, str] = {
    1: "基本",
    2: "ログ CH",
    3: "管理者・除外ロール",
    4: "隔離ロール",
    5: "AI 監視",
    6: "便利機能",
    7: "完了",
}


async def _levels_or_none(bot: DiscordBot, guild_id: int) -> levels_service.LevelConfig | None:
    try:
        return await levels_service.get_config(bot.db, guild_id)
    except Exception:
        logger.exception("レベル設定を読めませんでした guild=%s", guild_id)
        return None


async def _welcome_or_none(bot: DiscordBot, guild_id: int) -> welcome_service.WelcomeSettings | None:
    try:
        return await welcome_service.get_settings(bot.db, guild_id)
    except Exception:
        logger.exception("ウェルカム設定を読めませんでした guild=%s", guild_id)
        return None


async def render_page(
    bot: DiscordBot, guild: discord.Guild, page: int, draft: dict[str, Any]
) -> tuple[discord.Embed, discord.ui.View]:
    """指定ページの Embed と View を作る（Discord API は呼ばない）。"""
    if page == 1:
        from .views_wizard import Step1View

        return step1_embed(draft), Step1View(bot, preset=draft.get("preset"))
    if page == 2:
        from .views_wizard import Step2View

        return step2_embed(draft), Step2View(bot)
    if page == 3:
        from .views_wizard import Step3View

        return step3_embed(draft), Step3View(bot)
    if page == 4:
        from .views_wizard import Step4View

        return step4_embed(draft), Step4View(bot)
    if page == 5:
        from .views_ai import Step5View

        return step5_embed(draft), Step5View(bot)
    if page == 6:
        from .views_pages import Step6View

        settings = await get_settings(bot.db, guild.id)
        levels = await _levels_or_none(bot, guild.id)
        welcome = await _welcome_or_none(bot, guild.id)
        return (
            features_embed(settings, levels=levels, welcome=welcome, dashboard_url=dashboard_url(bot)),
            Step6View(bot),
        )
    if page == 7:
        from .views_pages import Step7View

        settings = await get_settings(bot.db, guild.id)
        effective, pending = effective_settings(settings, draft)
        levels = await _levels_or_none(bot, guild.id)
        welcome = await _welcome_or_none(bot, guild.id)
        try:
            summary: str | None = (await _build_checklist(bot, guild, deep=False)).summary()
        except Exception:
            # 集計に失敗しても完了ページは出す（チェックリストはボタンから開き直せる）。
            logger.exception("機能チェックリストを作れませんでした guild=%s", guild.id)
            summary = None
        return (
            completion_embed(
                effective,
                levels=levels,
                welcome=welcome,
                checklist_summary=summary,
                dashboard_url=dashboard_url(bot),
                pending_changes=pending,
            ),
            Step7View(bot),
        )
    raise ValueError(f"不明なページです: {page}")


def effective_settings(settings: GuildSettings, draft: Mapping[str, Any]) -> tuple[GuildSettings, set[str]]:
    """Page 7 の確認表示用に、未保存の下書き変更を現在の設定へ重ねる。

    画面を開いた時点の基準（`_settings_base`）と比べて**変わった項目だけ**を重ねる。
    触っていない項目の古い下書き値で、別の管理者が保存した最新値を隠さない。
    """
    base = draft.get("_settings_base")
    if not isinstance(base, Mapping):
        base = None
    changed = _changed_item_keys(draft, settings, base=base)
    values = {key: draft[key] for key in changed if key in GuildSettings.__dataclass_fields__}
    return (replace(settings, **values) if values else settings), changed


async def _page_error(interaction: discord.Interaction, title: str) -> None:
    """ページ移動に失敗したことを、応答済みかどうかに応じて返す。"""
    embed = error_embed(
        title,
        "画面の状態を保存できませんでした。時間をおいて、もう一度お試しください。",
    )
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except Exception:
        guild_id = interaction.guild.id if interaction.guild is not None else None
        logger.exception("ページ移動のエラーを表示できませんでした guild=%s", guild_id)


async def refresh_message(interaction: discord.Interaction, bot: DiscordBot, page: int, message_id: int) -> bool:
    """Modal 送信など `interaction.message` が無い経路で、元の設定メッセージを更新する。"""
    if interaction.guild is None:
        return False
    session = await setup_sessions.get(bot.db, message_id)
    if session is None:
        return False
    try:
        embed, view = await render_page(bot, interaction.guild, page, session.draft)
    except Exception:
        logger.exception("設定メッセージの内容を作れませんでした guild=%s message=%s", interaction.guild.id, message_id)
        return False
    channel = interaction.channel
    fetch_message = getattr(channel, "fetch_message", None)
    if fetch_message is None:
        return False
    try:
        message = await fetch_message(message_id)
        await message.edit(embed=embed, view=view)
        return True
    except Exception:
        logger.exception("設定メッセージを更新できませんでした guild=%s message=%s", interaction.guild.id, message_id)
        return False


async def show_page(
    interaction: discord.Interaction,
    bot: DiscordBot,
    page: int,
    *,
    session: Any | None = None,
    draft_updates: dict[str, Any] | None = None,
    edit_mode: bool | None = None,
    deferred: bool = False,
    message_id: int | None = None,
) -> bool:
    """ページを表示する（呼び出し側で権限を確認済みであること）。

    ナビゲーションは**ページを変える項目だけ**を保存し、更新後の最新の下書きで描画する。
    下書き全体を送ると、読み込み後に別の操作が入れた変更を古い値で上書きしてしまう。
    `deferred=True` は、呼び出し側が `interaction.response.defer()` 済みのときに使う。
    Page 6/7 は設定の読み取りが多いため、未応答ならここで `defer()` して 3 秒制限を避ける。
    """
    if interaction.guild is None:
        return False
    if page not in PAGE_STEPS:
        raise ValueError(f"不明なページです: {page}")
    session = session or await _get_or_create_session(interaction, bot, message_id=message_id)
    if session is None:
        return False
    if page in (6, 7) and not deferred:
        if not interaction.response.is_done():
            await interaction.response.defer()
        deferred = True
    changes: dict[str, Any] = dict(draft_updates or {})
    if edit_mode is not None:
        changes["edit_mode"] = edit_mode
    try:
        updated = await setup_sessions.update(
            bot.db,
            session.message_id,
            step=PAGE_STEPS[page],
            draft=changes or None,
        )
    except Exception:
        logger.exception("セットアップのページ状態を保存できませんでした guild=%s", interaction.guild.id)
        await _page_error(interaction, "ページを移動できませんでした")
        return False
    if updated is None:
        logger.warning("セットアップのセッションが見つかりません guild=%s", interaction.guild.id)
        await _page_error(interaction, "ページを移動できませんでした")
        return False
    try:
        embed, view = await render_page(bot, interaction.guild, page, updated.draft)
        if deferred:
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.edit_message(embed=embed, view=view)
    except Exception:
        logger.exception("セットアップのページを表示できませんでした guild=%s page=%s", interaction.guild.id, page)
        await _page_error(interaction, "ページを表示できませんでした")
        return False
    return True
