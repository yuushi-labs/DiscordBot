"""`/setup` の機能チェックリスト・一括プリフライト用スナップショットの組み立て。"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import guild_validation_snapshot
from services import announce as announce_service
from services import backup as backup_service
from services import levels as levels_service
from services import logging as audit_service
from services import setup_catalog, setup_state
from services import starboard as starboard_service
from services import sticky as sticky_service
from services import tempvoice as tempvoice_service
from services import tickets as tickets_service
from services import verify as verify_service
from services import welcome as welcome_service
from services.ai_moderation import AiConfig
from services.guild_settings import get_settings, has_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


async def _safe_call(coro: Any, *, label: str, guild_id: int) -> Any:
    """読み取り 1 件の失敗で全体を止めない（できなかったことをログに残して `None`）。"""
    try:
        return await coro
    except Exception:
        logger.exception("%sを読めませんでした guild=%s", label, guild_id)
        return None


def _channel_lookup(guild: discord.Guild) -> Any:
    """キャッシュからチャンネル（スレッドを含む）を引く関数（無ければ `None`）。"""
    getter = getattr(guild, "get_channel_or_thread", None)
    if getter is not None:
        return getter
    return getattr(guild, "get_channel", None)


async def _channel_and_post_present(
    guild: discord.Guild, channel_id: int, message_id: int
) -> tuple[bool | None, bool | None]:
    """`(チャンネルの実在, 投稿の実在)` を返す（`True` / `False`＝無い / `None`＝確認できず）。

    保存済みの ID があるだけでは、「投稿を削除しても完了に見える」ため、読み取りで確かめる。
    **キャッシュに無いことを「削除済み」と決めつけない**: REST で取りに行き、`NotFound` のとき
    だけ「無い」、権限不足（`Forbidden`）・一時エラーは「確認できず」（状態を変えない）にする。
    """
    lookup = _channel_lookup(guild)
    channel: Any = lookup(channel_id) if lookup is not None else None
    if channel is None:
        # キャッシュに無いだけのことがある（再起動直後・未購読のチャンネルなど）。
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.NotFound:
            # チャンネルが無ければ、そこに投稿もしようがない。
            return False, False
        except discord.Forbidden:
            logger.warning(
                "投稿を確認できませんでした（チャンネルを取得する権限がありません）guild=%s channel=%s",
                guild.id,
                channel_id,
            )
            return None, None
        except Exception:
            logger.warning("チャンネルを取得できませんでした guild=%s channel=%s", guild.id, channel_id, exc_info=True)
            return None, None
    try:
        await channel.fetch_message(message_id)
    except discord.NotFound:
        return True, False
    except Exception:
        logger.warning("投稿を確認できませんでした guild=%s channel=%s", guild.id, channel_id, exc_info=True)
        return True, None
    return True, True


async def _message_present(guild: discord.Guild, channel_id: int, message_id: int) -> bool | None:
    """投稿（認証パネル・チケットパネルなど）が実在するか（`True` / `False`＝削除済み / `None`＝確認できず）。"""
    _, present = await _channel_and_post_present(guild, channel_id, message_id)
    return present


async def _panel_states(guild: discord.Guild, panels: Iterable[Any], *, deep: bool) -> list[dict[str, Any]]:
    """パネルごとの `(投稿先, チャンネルの実在, 投稿の実在)` を返す（`deep=False` は実在を確かめない）。

    `deep=False` はダッシュボードの集計用で、投稿の実在確認（`fetch_message()`）をしない
    （キャッシュにあるチャンネルだけ `True`、それ以外は「確認できず」の `None`）。
    1 件ずつ直列に通信するため、画面を開くたびに最大 50 回待つことになり、保存の直後の
    描き直しまで遅くなる（`None` は「確認できず」で、削除とは区別する）。
    `deep=True`（チェックリストを明示的に開いたとき）は、**最後の 1 件まで確認する**。
    1 件でも残っていれば打ち切ると、その後に控えている削除・破損したパネルを見落とし、
    「壊れているものが 1 つでもあれば要対応」という判定に反する（1 件でも投稿が消えて
    いれば開けないため、正常なパネルがあっても「完了」にはできない）。

    **チャンネルの実在もパネルごとに返す**（`channel_present`）: 投稿の実在確認は REST で
    キャッシュ外のチャンネルも見るため、ギルドのチャンネル一覧（スナップショット）に無い
    だけのチャンネルを、判定側が「削除済み」と読み違えないようにする。
    """
    states: list[dict[str, Any]] = []
    lookup = _channel_lookup(guild)
    for panel in panels:
        entry: dict[str, Any] = {"channel_id": panel.channel_id, "present": None, "channel_present": None}
        states.append(entry)
        if not deep:
            # 通信はしない。キャッシュにあることだけを「実在」の根拠にする（無い＝未確認）。
            entry["channel_present"] = True if lookup is not None and lookup(panel.channel_id) is not None else None
            continue
        channel_present, present = await _channel_and_post_present(guild, panel.channel_id, panel.message_id)
        entry["channel_present"] = channel_present
        entry["present"] = present
    return states


async def _catalog_snapshot(bot: DiscordBot, guild: discord.Guild, *, deep: bool = True) -> dict[str, Any]:
    """機能チェックリスト・プリフライト用のスナップショットを作る。

    `services/` は `discord` を import しないため、ギルドのライブ状態（ロール・チャンネル・
    Bot の権限）と、各サービスの設定を `dict` にそろえて渡す（`cogs/ui.py` の
    `guild_validation_snapshot()` を Web と同じ形で使う）。
    """
    guild_id = guild.id
    settings = await get_settings(bot.db, guild_id)
    features: dict[str, dict[str, Any]] = {}

    logging_config = await _safe_call(
        audit_service.get_config(bot.db, guild_id), label="監査ログの設定", guild_id=guild_id
    )
    if logging_config is None:
        features["logging"] = {"unknown": True}
    if logging_config is not None:
        features["logging"] = {
            "configured": logging_config.updated_at is not None,
            "enabled": bool(logging_config.enabled),
            "log_channel_id": logging_config.log_channel_id,
            "retention_days": logging_config.retention_days,
        }

    level_config = await _safe_call(levels_service.get_config(bot.db, guild_id), label="レベル設定", guild_id=guild_id)
    if level_config is None:
        features["levels"] = {"unknown": True}
    if level_config is not None:
        rewards = await _safe_call(
            levels_service.rewards(bot.db, guild_id), label="レベル報酬ロール", guild_id=guild_id
        )
        if rewards is None:
            # 報酬ロールを読めなかったときは「報酬なし」ではなく「読めない」にする（誤って未登録に見せない）。
            features["levels"] = {"unknown": True}
        else:
            features["levels"] = {
                "configured": level_config.updated_at is not None,
                "enabled": bool(level_config.enabled),
                "reward_role_ids": [reward.role_id for reward in rewards],
            }

    welcome_config = await _safe_call(
        welcome_service.get_settings(bot.db, guild_id), label="ウェルカム設定", guild_id=guild_id
    )
    if welcome_config is None:
        features["welcome"] = {"unknown": True}
    if welcome_config is not None:
        features["welcome"] = {
            "configured": welcome_config.updated_at is not None,
            "enabled": bool(welcome_config.enabled),
            "channel_id": welcome_config.channel_id,
            "auto_role_ids": list(welcome_config.auto_role_ids),
        }

    verify_config = await _safe_call(
        verify_service.get_settings(bot.db, guild_id), label="認証パネルの設定", guild_id=guild_id
    )
    if verify_config is None:
        features["verify"] = {"unknown": True}
    if verify_config is not None:
        if (
            deep
            and verify_config.posted
            and verify_config.posted_channel_id is not None
            and verify_config.message_id is not None
        ):
            # 投稿済みでも、パネル（メッセージ）が削除されていればメンバーは押せない。
            # 実在確認はチェックリストを開いたとき（`deep=True`）だけ行う（ダッシュボードの
            # 集計・保存後の描き直しを Discord API の応答待ちに巻き込まない）。
            posted_present = await _message_present(guild, verify_config.posted_channel_id, verify_config.message_id)
        else:
            posted_present = None
        features["verify"] = {
            "configured": bool(verify_config.created_at or verify_config.updated_at or verify_config.verified_role_id),
            "enabled": bool(verify_config.enabled),
            "posted": verify_config.posted,
            "posted_channel_id": verify_config.posted_channel_id,
            "posted_present": posted_present,
            "mode": verify_config.mode,
            "verified_role_id": verify_config.verified_role_id,
            "unverified_role_id": verify_config.unverified_role_id,
        }

    tempvoice_config = await _safe_call(
        tempvoice_service.get_settings(bot.db, guild_id), label="自動ボイスチャンネルの設定", guild_id=guild_id
    )
    if tempvoice_config is None:
        features["tempvoice"] = {"unknown": True}
    if tempvoice_config is not None:
        features["tempvoice"] = {
            # 削除した設定は「意図的OFF」ではなく「未設定」として扱う（行は残るが使っていない）。
            "configured": bool(
                (tempvoice_config.updated_at or tempvoice_config.hub_channel_id) and not tempvoice_config.deleted_at
            ),
            "enabled": bool(tempvoice_config.enabled),
            "hub_channel_id": tempvoice_config.hub_channel_id,
            # 未指定ならハブと同じカテゴリ（指定があるときだけ実在を確かめる）。
            "category_id": tempvoice_config.category_id,
            "panel_channel_id": tempvoice_config.panel_channel_id,
        }

    starboard_config = await _safe_call(
        starboard_service.get_config(bot.db, guild_id), label="スターボードの設定", guild_id=guild_id
    )
    if starboard_config is None:
        features["starboard"] = {"unknown": True}
    if starboard_config is not None:
        allowed = await _safe_call(
            starboard_service.list_allowed(bot.db, guild_id), label="スターボードの転載元", guild_id=guild_id
        )
        if allowed is None:
            # 転載元の一覧を読めなかったときは「0 件（未登録）」ではなく「読めない」にする。
            features["starboard"] = {"unknown": True}
        else:
            features["starboard"] = {
                "configured": starboard_config.updated_at is not None,
                "enabled": bool(starboard_config.enabled),
                "board_channel_id": starboard_config.board_channel_id,
                "allowed_channels": len(allowed),
                # 許可行が残っていても削除・非公開になっていれば転載できない。
                "allowed_channel_ids": list(allowed),
            }

    sticky_config = await _safe_call(
        sticky_service.get_config(bot.db, guild_id), label="固定メッセージの設定", guild_id=guild_id
    )
    if sticky_config is None:
        features["sticky"] = {"unknown": True}
    if sticky_config is not None:
        stickies = await _safe_call(
            sticky_service.list_stickies(bot.db, guild_id), label="固定メッセージ", guild_id=guild_id
        )
        if stickies is None:
            # 一覧を読めなかったときは「0 件（未登録）」ではなく「未読」にする。
            features["sticky"] = {"unknown": True}
        else:
            features["sticky"] = {
                "configured": sticky_config.updated_at is not None,
                "enabled": bool(sticky_config.enabled),
                "count": len(stickies),
                # 停止中の項目は実行側が処理しないため、有効件数と分けて渡す。
                "active": sum(1 for sticky in stickies if sticky.active),
                "paused": sum(1 for sticky in stickies if not sticky.active),
            }

    backup_config = await _safe_call(
        backup_service.get_config(bot.db, guild_id), label="バックアップの設定", guild_id=guild_id
    )
    if backup_config is None:
        features["backup"] = {"unknown": True}
    if backup_config is not None:
        # ダッシュボードの集計は件数しか使わないので、本文（最大 2 MiB）を読まずに数える。
        count = await _safe_call(
            backup_service.count_snapshots(bot.db, guild_id), label="バックアップの件数", guild_id=guild_id
        )
        if count is None:
            # 件数を読めなかったときは「0 件（未設定）」ではなく「未読」にする。
            features["backup"] = {"unknown": True}
        else:
            features["backup"] = {
                "configured": backup_config.updated_at is not None,
                "auto_enabled": bool(backup_config.auto_enabled),
                "count": int(count),
            }

    panels = await _safe_call(
        tickets_service.list_all_panels(bot.db, guild_id), label="チケットパネル", guild_id=guild_id
    )
    if panels is None:
        # パネルを読めなかったときに「パネル 0 件（未設定）」と出さない（未読として扱う）。
        features["tickets"] = {"unknown": True}
    else:
        panel_states = await _panel_states(guild, panels, deep=deep)
        features["tickets"] = {
            "panels": len(panels),
            # 投稿先と投稿そのものが残っているか（メンバーが押せるか）まで確かめる。
            # **パネルごとに組で渡す**（別のパネルの投稿先と存在を組み合わせない）。
            "panel_channel_ids": list(dict.fromkeys(panel.channel_id for panel in panels)),
            "panels_detail": panel_states,
            # 旧来の単一フラグは `panels_detail` から導く（実在確認を二度行わない）。
            "panel_present": (
                True
                if any(entry.get("present") is True for entry in panel_states)
                else (None if any(entry.get("present") is None for entry in panel_states) else False)
            )
            if panels
            else None,
        }

    announcements = await _safe_call(
        announce_service.list_all(bot.db, guild_id), label="定期アナウンス", guild_id=guild_id
    )
    if announcements is None:
        # 登録を読めなかったときに「登録 0 件（未設定）」と出さない（未読として扱う）。
        features["announce"] = {"unknown": True}
    else:
        features["announce"] = {
            "total": len(announcements),
            "enabled": sum(1 for announcement in announcements if announcement.enabled),
            # 有効な登録の投稿先（削除・権限喪失に気付けるように、チェックリストで照合する）。
            "enabled_channel_ids": list(
                dict.fromkeys(announcement.channel_id for announcement in announcements if announcement.enabled)
            ),
        }

    # AI モデレーションが実際に動かせるか（鍵が無ければ ON でも判定しない）。鍵の値は渡さない。
    features["ai"] = {"available": bool(AiConfig.from_env().enabled)}

    exists = await _safe_call(has_settings(bot.db, guild_id), label="ギルド設定の有無", guild_id=guild_id)
    blocked = await _safe_call(
        setup_state.list_blocked(bot.db, guild_id), label="保存できなかった理由", guild_id=guild_id
    )
    assets = await _safe_call(
        setup_state.list_assets(bot.db, guild_id), label="作成したロール・チャンネル", guild_id=guild_id
    )
    live = guild_validation_snapshot(guild)
    return setup_catalog.build_snapshot(
        guild_id=guild_id,
        settings={
            "exists": bool(exists),
            "preset": settings.preset,
            "dry_run": bool(settings.dry_run),
            "log_channel_id": settings.log_channel_id,
            "admin_role_ids": list(settings.admin_role_ids),
            "exempt_role_ids": list(settings.exempt_role_ids),
            "quarantine_role_id": settings.quarantine_role_id,
            "ai_moderation_enabled": bool(settings.ai_moderation_enabled),
            "ai_dry_run": bool(settings.ai_dry_run),
            "ai_gray_threshold": settings.ai_gray_threshold,
            "ai_out_threshold": settings.ai_out_threshold,
            "anti_bot_add_enabled": bool(settings.anti_bot_add_enabled),
            "bot_webhook_guard_enabled": bool(settings.bot_webhook_guard_enabled),
            # Webhook の自動削除は `manage_webhooks` が要る（ON のときだけ権限を数える）。
            "webhook_auto_delete_enabled": bool(settings.webhook_auto_delete_enabled),
            # 監視除外のチャンネルは Webhook の自動削除もしない（診断で数えない）。
            "bot_guard_exempt_channel_ids": list(settings.bot_guard_exempt_channel_ids),
        },
        features=features,
        roles=live.get("roles") or [],
        channels=live.get("channels") or [],
        bot_permissions=int(live.get("bot_permissions") or 0),
        bot_top_role_position=live.get("bot_top_role_position"),
        assets=setup_state.assets_payload(assets or []),
        blocked=blocked or {},
        # 読み取れなかったものを「未設定」「記録なし」と混同しない（取得失敗は否定値と区別する）。
        settings_unknown=exists is None,
        assets_unknown=assets is None,
        blocked_unknown=blocked is None,
    )


async def _build_checklist(bot: DiscordBot, guild: discord.Guild, *, deep: bool = True) -> setup_catalog.Checklist:
    """機能チェックリストを作る（読み取りのみ・何度実行しても同じ）。

    `deep=False` は設定を変えたあとのダッシュボードの集計用で、投稿の実在確認のような
    通信を伴う確認をしない（未確認として扱い、削除とは区別する）。実在確認は、利用者が
    「📋 機能チェックリスト」を明示的に開いたとき（`deep=True`）に行う。
    """
    return setup_catalog.build_checklist(await _catalog_snapshot(bot, guild, deep=deep))
