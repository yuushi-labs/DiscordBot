"""`/setup` のセッション・下書き変換・保存ロック・記録待ちの作成物を扱う。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import error_embed
from services import logging as audit_service
from services import setup_sessions, setup_state
from services.guild_settings import GuildSettings, get_settings

from .constants import _AI_KEYS, _BASE_KEYS, EDITED_KEYS_KEY, PENDING_ASSET_KEY

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# ギルド単位の保存ロック（設定の適用から失敗理由の確定までを直列化する）。
_SETUP_LOCKS: dict[int, asyncio.Lock] = {}


async def _record_setup_change(
    bot: DiscordBot,
    guild: discord.Guild,
    *,
    actor: discord.abc.User | discord.Member,
    changes: list[str],
) -> None:
    """`/setup` からの機能設定の変更を監査記録に残す（詳細監査ログが OFF のギルドでは書かない）。"""
    try:
        config = await audit_service.get_config(bot.db, guild.id)
        if not config.enabled:
            return
        await audit_service.record_event(
            bot.db,
            config,
            audit_service.LogEvent(
                event_type="settings_update",
                actor_id=actor.id,
                actor_name=str(actor),
                detail={"changes": changes},
            ),
        )
    except Exception:
        logger.exception("セットアップ画面の設定変更を監査記録に残せませんでした guild=%s", guild.id)


# --------------------------------------------------------------------------- #
# ヘルパー
# --------------------------------------------------------------------------- #
def _draft_from_settings(settings: GuildSettings) -> dict[str, Any]:
    return {
        "preset": settings.preset,
        "dry_run": settings.dry_run,
        "log_channel_id": settings.log_channel_id,
        "admin_role_ids": list(settings.admin_role_ids),
        "exempt_role_ids": list(settings.exempt_role_ids),
        "quarantine_role_id": settings.quarantine_role_id,
        "ephemeral_public_commands": settings.ephemeral_public_commands,
        "ai_moderation_enabled": settings.ai_moderation_enabled,
        "ai_dry_run": settings.ai_dry_run,
        "ai_excluded_channel_ids": list(settings.ai_excluded_channel_ids),
        "ai_gray_threshold": settings.ai_gray_threshold,
        "ai_out_threshold": settings.ai_out_threshold,
        "ai_gray_heat": settings.ai_gray_heat,
        "ai_out_heat": settings.ai_out_heat,
        "ai_out_action": settings.ai_out_action,
        "ai_min_confidence": settings.ai_min_confidence,
    }


def _ai_changes(draft: dict[str, Any], current: GuildSettings) -> dict[str, Any]:
    """下書きの AI 設定のうち「利用者が実際に変えた」項目だけを返す。

    `_ai_base`（編集開始時の値）があればそれを基準にする。ダッシュボードを開いている間に
    `/ai off` などで別の変更が入っても、触っていない項目を古い値で上書きしない。
    """
    base = draft.get("_ai_base")
    changes: dict[str, Any] = {}
    for key in _AI_KEYS:
        if key not in draft:
            continue
        value = draft[key]
        if isinstance(base, dict) and base.get(key) == value:
            continue
        if isinstance(getattr(current, key), list):
            if sorted(value or []) != sorted(getattr(current, key) or []):
                changes[key] = list(value or [])
        elif value != getattr(current, key):
            changes[key] = value
    return changes


async def _session_not_found(interaction: discord.Interaction) -> None:
    embed = error_embed("セッションが見つかりません", "もう一度 `/setup` を実行してください。")
    # Modal 送信のように応答を保留済みの経路でも、二重応答にしない。
    done = getattr(interaction.response, "is_done", lambda: False)()
    if done and hasattr(interaction, "followup"):
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


def _message_id(interaction: discord.Interaction, message_id: int | None = None) -> int | None:
    if message_id is not None:
        return message_id
    return interaction.message.id if interaction.message is not None else None


async def _load_session(interaction: discord.Interaction, bot: DiscordBot, *, message_id: int | None = None):
    # Modal 送信など `interaction.message` が無い経路でも例外にせず、案内を返して終了する
    # （通常はコンポーネント起点の送信に message が付くが、前提にしない）。
    mid = _message_id(interaction, message_id)
    if mid is None:
        await _session_not_found(interaction)
        return None
    session = await setup_sessions.get(bot.db, mid)
    if session is None:
        await _session_not_found(interaction)
    return session


async def _get_or_create_session(interaction: discord.Interaction, bot: DiscordBot, *, message_id: int | None = None):
    mid = _message_id(interaction, message_id)
    if mid is None:
        await _session_not_found(interaction)
        return None
    session = await setup_sessions.get(bot.db, mid)
    if session is not None:
        return session
    assert interaction.guild is not None
    settings = await get_settings(bot.db, interaction.guild.id)
    draft = _draft_from_settings(settings)
    # 画面を開いた時点の値を基準にする（触っていない項目を「変更」と読み違えない）。
    draft["_settings_base"] = {key: getattr(settings, key) for key in _BASE_KEYS}
    draft["_ai_base"] = {key: getattr(settings, key) for key in _AI_KEYS}
    return await setup_sessions.create(
        bot.db,
        message_id=mid,
        guild_id=interaction.guild.id,
        step="preset",
        draft=draft,
    )


def _drafts_apart(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """下書きが別の操作で書き換わっているか（記録待ちの作成物の控えは比べない）。"""
    left_rest = {key: value for key, value in left.items() if key != PENDING_ASSET_KEY}
    right_rest = {key: value for key, value in right.items() if key != PENDING_ASSET_KEY}
    return left_rest != right_rest


def _same_draft(left: Any, right: Any) -> bool:
    """保存に使う下書きが同じか（ロック待ちの間に別の操作が書き換えていないか）。"""
    left_draft = getattr(left, "draft", None)
    right_draft = getattr(right, "draft", None)
    if not isinstance(left_draft, Mapping) or not isinstance(right_draft, Mapping):
        return False
    return dict(left_draft) == dict(right_draft)


def _edited_marks(draft: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    """利用者が選んだ項目を下書きに控えるための差分（`setup_sessions.update()` に渡す）。"""
    return {EDITED_KEYS_KEY: sorted(set(draft.get(EDITED_KEYS_KEY) or []) | set(keys))}


def _setup_lock(guild_id: int) -> asyncio.Lock:
    """そのギルドの保存ロック（無ければ作る）。"""
    lock = _SETUP_LOCKS.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        _SETUP_LOCKS[guild_id] = lock
    return lock


def _pending_assets(draft: Mapping[str, Any]) -> list[dict[str, Any]]:
    """記録をやり直す作成物（`kind` と `asset_id` を持つものだけ）。"""
    value = draft.get(PENDING_ASSET_KEY) if isinstance(draft, Mapping) else None
    if not isinstance(value, list):
        return []
    return [
        dict(entry)
        for entry in value
        if isinstance(entry, Mapping) and entry.get("kind") in setup_state.KINDS and entry.get("asset_id")
    ]


async def _remember_pending_asset(
    bot: DiscordBot,
    session: Any,
    *,
    kind: str,
    asset_id: int,
    name: str,
    created_by: int | None,
) -> bool:
    """記録に失敗した作成物をセッションに控える（次の保存で記録し直す）。戻り値は控えられたか。

    作成済みの ID を控えるだけで、同名の既存資産を勝手に「Bot が作成した」と記録することはしない。
    """
    if session is None:
        return False
    pending = _pending_assets(session.draft)
    entry = {"kind": kind, "asset_id": int(asset_id), "name": str(name or ""), "created_by": created_by}
    if not any(item.get("kind") == kind and item.get("asset_id") == entry["asset_id"] for item in pending):
        pending.append(entry)
    try:
        # 戻り値を確かめ、**セッションに実際に控えられたときだけ**自動の再試行を案内する。
        updated = await setup_sessions.update(bot.db, session.message_id, draft={PENDING_ASSET_KEY: pending})
    except Exception:
        logger.exception("記録待ちの作成物を控えられませんでした kind=%s", kind)
        return False
    return updated is not None


async def _retry_pending_assets(bot: DiscordBot, guild: discord.Guild, session: Any) -> list[dict[str, Any]]:
    """控えておいた作成物の ID 記録をやり直し、**まだ残った作成物**を返す。"""
    pending = _pending_assets(session.draft)
    if not pending:
        return []
    remaining: list[dict[str, Any]] = []
    for entry in pending:
        try:
            await setup_state.record_asset(
                bot.db,
                guild.id,
                kind=str(entry["kind"]),
                asset_id=int(entry["asset_id"]),
                name=str(entry.get("name") or ""),
                created_by=entry.get("created_by"),
            )
        except Exception:
            logger.exception("作成した資産の記録をやり直せませんでした guild=%s kind=%s", guild.id, entry.get("kind"))
            remaining.append(entry)
    try:
        await setup_sessions.update(bot.db, session.message_id, draft={PENDING_ASSET_KEY: remaining})
    except Exception:
        # 控えを更新できなくても、**記録できた作成物を未記録として返さない**（利用者に
        # 「記録が残っています」と嘘を言わない）。記録できなかった分だけを返し、呼び出し側が
        # 結果の下書きに書き直す（古い控えはその下書きで置き換わる）。
        logger.exception("記録待ちの作成物を更新できませんでした guild=%s", guild.id)
    return remaining
