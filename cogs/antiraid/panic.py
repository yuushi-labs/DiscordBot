"""緊急ロックダウン（`/panic`・確認/解除パネル）: 権限の復元・解除処理・永続 View・コマンド。"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    ensure_action,
    error_embed,
    field,
    hybrid_group,
    info_embed,
    success_embed,
)
from services import lockdown, moderation, timeutil, view_state
from services import logging as audit_service
from services.guild_settings import get_settings, update_settings

from .base import AntiRaidBase
from .helpers import _payload_id

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

_INCIDENT_AUDIT_EVENT = "antiraid_panic"
_INCIDENT_SETTINGS_AUDIT_EVENT = "antiraid_incident_settings"
# Discord は一時停止の期限を秒精度に丸めて返すことがあるため、この差までは同じ期限とみなす。
_INCIDENT_UNTIL_TOLERANCE = timedelta(seconds=1)


# --------------------------------------------------------------------------- #
# Discord 純正 Incident Actions（招待の一時停止・DM 制限）の操作
# --------------------------------------------------------------------------- #
def _describe_incident_error(exc: Exception) -> str:
    """Discord API の失敗を、画面に出せる日本語の理由にする。"""
    if isinstance(exc, discord.Forbidden):
        return "Bot に「サーバーの管理」（manage_guild）権限がありません"
    if isinstance(exc, discord.HTTPException):
        status = getattr(exc, "status", None)
        code = getattr(exc, "code", None)
        detail = f"Discord API エラー（HTTP {status}）" if status else "Discord API エラー"
        if code:
            detail += f" code {code}"
        return detail
    return "Discord への通信に失敗しました"


def _incident_labels(keys: list[str] | tuple[str, ...]) -> str:
    labels = lockdown.incident_action_labels(keys)
    return "・".join(labels) if labels else "なし"


def _format_until_iso(value: str | None) -> str:
    moment = timeutil.parse_datetime(value) if value else None
    return discord.utils.format_dt(moment, "f") if moment is not None else "期限不明"


def _discord_paused_text(value: Any) -> str:
    """Guild の `invites_paused_until` / `dms_paused_until` を表示用の文にする。"""
    if isinstance(value, datetime):
        return discord.utils.format_dt(value, "f")
    if value is None:
        return "なし"
    return "不明"


def _discord_time_iso(value: Any) -> str | None:
    """Discord の datetime を Web へ渡す ISO 8601 文字列にする（不明な値は None）。"""
    return value.isoformat() if isinstance(value, datetime) else None


def _incident_until_matches(current: Any, until: str | None) -> bool:
    """Discord 側の現在の期限が、Moriq が設定した記録の `until` と一致するか。

    `Guild.invites_paused_until` / `Guild.dms_paused_until` の現在値と、記録に残した
    `until` を比べる。Discord 側が `None`（すでに解除済み）・記録に期限がない・壊れた値は
    一致しない扱いにして、管理者の保護を外さない。秒精度への丸めによる差は許容する。
    """
    recorded = timeutil.parse_datetime(until) if until else None
    if recorded is None or not isinstance(current, datetime):
        return False
    observed = timeutil.parse_datetime(current)
    if observed is None:
        return False
    return abs(observed - recorded) <= _INCIDENT_UNTIL_TOLERANCE


def _owned_incident_keys(guild: discord.Guild, now: datetime) -> list[str]:
    """Moriq が新たに設定してよい項目（Discord 側ですでに一時停止・制限されていないもの）。"""

    def already_paused(value: Any) -> bool:
        return isinstance(value, datetime) and value > now

    owned: list[str] = []
    if not already_paused(getattr(guild, "invites_paused_until", None)):
        owned.append(lockdown.INCIDENT_ACTION_INVITES)
    if not already_paused(getattr(guild, "dms_paused_until", None)):
        owned.append(lockdown.INCIDENT_ACTION_DMS)
    return owned


async def _apply_panic_incident_actions(
    db: Any,
    guild: discord.Guild,
    settings: Any,
    *,
    started_at: str,
    actor_id: int | None = None,
) -> tuple[lockdown.IncidentActions | None, str | None, list[str]]:
    """緊急ロックダウン開始時に、opt-in されていれば招待停止・DM 制限を設定する。

    失敗しても例外を投げず `(None, 理由, 適用を試みたキー)` を返す（チャンネルのロックは止めない）。
    適用を試みたキーは、すでに Discord 側で設定済みだった項目と失敗を区別して伝えるために返す。
    設定できたときは、解除時に戻す項目を `lockdowns.incident_actions` に記録する。
    """
    if not getattr(settings, "panic_incident_actions_enabled", False):
        return None, None, []
    hours = lockdown.coerce_incident_hours(getattr(settings, "panic_incident_actions_hours", None))
    now = datetime.now(UTC)
    # Discord や管理者がすでに一時停止・DM 制限をしている項目は、Moriq の管理にしない
    # （解除時に、Moriq が設定していない保護まで外さないため）。
    owned = _owned_incident_keys(guild, now)
    if not owned:
        logger.info(
            "招待の一時停止・DM 制限はすでに Discord 側で設定されているため、Moriq は変更しません guild=%s",
            guild.id,
        )
        return None, None, []
    until = lockdown.incident_until(hours, now=now)
    edit_kwargs: dict[str, Any] = {}
    if lockdown.INCIDENT_ACTION_INVITES in owned:
        edit_kwargs["invites_disabled_until"] = until
    if lockdown.INCIDENT_ACTION_DMS in owned:
        edit_kwargs["dms_disabled_until"] = until
    try:
        edited = await guild.edit(**edit_kwargs)
    except Exception as exc:  # noqa: BLE001 - フェイルセーフ: 他のロックは続ける
        reason = _describe_incident_error(exc)
        logger.warning("緊急ロックダウンの招待一時停止・DM 制限を適用できませんでした guild=%s: %s", guild.id, exc)
        return None, reason, owned
    record = lockdown.IncidentActions(
        applied=list(owned),
        pending=list(owned),
        until=until.isoformat(),
        applied_at=now.isoformat(),
        actor_id=actor_id,
    )
    try:
        saved = await lockdown.set_incident_actions(db, guild.id, started_at=started_at, incident_actions=record)
    except Exception:
        logger.exception("緊急ロックダウンの Incident Actions の記録を保存できませんでした guild=%s", guild.id)
        saved = False
    if not saved:
        # 記録できないと解除のときに戻せなくなるため、Discord 側の制限をすぐ元に戻す。
        # いま設定したばかりなので、照合には Discord の応答で返った最新のギルド状態を使う。
        current_guild = edited if isinstance(edited, discord.Guild) else guild
        pending_left, skipped, cleanup_error = await _clear_incident_actions(
            guild, list(owned), until=until.isoformat(), current_guild=current_guild
        )
        if pending_left or skipped:
            detail = cleanup_error or (f"{_incident_labels(skipped)}は外部で変更されていたため元に戻せませんでした")
            return (
                None,
                (
                    f"適用した記録を保存できず、元に戻すことにも失敗しました（{detail}）。"
                    "Discord で招待の一時停止・DM 制限を確認してください"
                ),
                owned,
            )
        return None, "適用した記録を保存できなかったため、招待の一時停止・DM 制限を元に戻しました", owned
    return record, None, owned


async def _clear_incident_actions(
    guild: discord.Guild,
    pending: list[str],
    *,
    until: str | None,
    current_guild: discord.Guild | None = None,
) -> tuple[list[str], list[str], str | None]:
    """Moriq が設定した招待停止・DM 制限だけを `None` で戻す。

    解除の前に Discord 側の現在の期限（`Guild.invites_paused_until` / `Guild.dms_paused_until`）を
    記録の `until` と照合し、一致する項目だけを `None` にする。ロックダウン中に管理者が
    Discord 側で期限を変更・延長・解除していた項目（現在値が `None` の場合を含む）は
    Moriq の管理から外して `skipped` として返し、保護を外さない。
    戻り値は (解除できずに残ったキー, 照合で一致せずスキップしたキー, 失敗理由)。
    """
    keys = [key for key in pending if key in lockdown.INCIDENT_ACTION_KEYS]
    if not keys:
        return [], [], None
    observed = guild if current_guild is None else current_guild
    current_values: dict[str, Any] = {
        lockdown.INCIDENT_ACTION_INVITES: getattr(observed, "invites_paused_until", None),
        lockdown.INCIDENT_ACTION_DMS: getattr(observed, "dms_paused_until", None),
    }
    owned = [key for key in keys if _incident_until_matches(current_values[key], until)]
    skipped = [key for key in keys if key not in owned]
    if not owned:
        return [], skipped, None
    kwargs: dict[str, Any] = {}
    if lockdown.INCIDENT_ACTION_INVITES in owned:
        kwargs["invites_disabled_until"] = None
    if lockdown.INCIDENT_ACTION_DMS in owned:
        kwargs["dms_disabled_until"] = None
    try:
        await guild.edit(**kwargs)
    except Exception as exc:  # noqa: BLE001 - フェイルセーフ: 解除処理を止めない
        reason = _describe_incident_error(exc)
        logger.warning("緊急ロックダウンの招待一時停止・DM 制限を解除できませんでした guild=%s: %s", guild.id, exc)
        return owned, skipped, reason
    return [], skipped, None


async def _record_incident_audit(
    db: Any,
    guild_id: int,
    *,
    event_type: str,
    actor_id: int | None,
    actor_name: str | None,
    reason: str,
    result: str,
    error: str = "",
) -> None:
    """詳細監査ログが ON のギルドにだけ、変更者・理由・実行結果・失敗理由を残す。"""
    try:
        config = await audit_service.get_config(db, guild_id)
        if not config.enabled:
            return
        detail: dict[str, Any] = {"reason": reason, "result": result}
        if error:
            detail["error"] = error
        await audit_service.record_event(
            db,
            config,
            audit_service.LogEvent(
                event_type=event_type,
                actor_id=actor_id,
                actor_name=actor_name,
                detail=detail,
            ),
        )
    except Exception:
        logger.exception("緊急ロックダウンの監査ログを記録できませんでした guild=%s", guild_id)


async def _record_settings_audit(
    db: Any,
    guild_id: int,
    *,
    actor_id: int | None,
    actor_name: str | None,
    changes: list[str],
) -> None:
    """Incident Actions の設定変更を詳細監査ログに残す（`antiraid_incident_settings`＝Web の設定変更と同じ種類）。"""
    try:
        config = await audit_service.get_config(db, guild_id)
        if not config.enabled:
            return
        await audit_service.record_event(
            db,
            config,
            audit_service.LogEvent(
                event_type=_INCIDENT_SETTINGS_AUDIT_EVENT,
                actor_id=actor_id,
                actor_name=actor_name,
                detail={"changes": changes, "summary": "パニック時の追加アクション（Incident Actions）の設定変更"},
            ),
        )
    except Exception:
        logger.exception("緊急ロックダウンの設定変更を監査ログに記録できませんでした guild=%s", guild_id)


async def _restore_channels(guild: discord.Guild, previous: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """保存済みの送信権限だけを戻す。復元できなかったチャンネルは残して返す。"""
    restored = 0
    remaining: dict[str, Any] = {}
    for channel_id, value in previous.items():
        numeric_id = _payload_id(channel_id)
        if numeric_id is None:
            # 壊れた・手で書き換えられたキーで解除全体が止まらないよう、復元対象から外す。
            logger.warning("読み取れないチャンネル ID を復元対象から除外します channel=%r", channel_id)
            continue
        channel = guild.get_channel(numeric_id)
        if channel is None:
            # ロックダウン中に削除されたチャンネルは復元対象から外す（残すと解除が終わらない）。
            logger.info("削除済みのチャンネルを復元対象から除外します channel=%s", channel_id)
            continue
        if not isinstance(channel, discord.TextChannel):
            remaining[channel_id] = value
            continue
        try:
            # 既存の上書きを残し、send_messages だけを変更前の値へ戻す。
            overwrite = channel.overwrites_for(guild.default_role)
            cast(Any, overwrite).send_messages = value
            await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="緊急ロックダウン解除")
            restored += 1
        except discord.NotFound:
            # 取得後に削除された場合も、復元できないだけで解除の完了を妨げない。
            logger.info("削除済みのチャンネルを復元対象から除外します channel=%s", channel_id)
        except discord.HTTPException:
            logger.warning("チャンネル権限の復元に失敗しました channel=%s", channel_id)
            remaining[channel_id] = value
    return restored, remaining


async def _release_lockdown(
    bot: DiscordBot, guild: discord.Guild
) -> tuple[int, dict[str, Any], bool, int | None, list[str]]:
    """ロックダウンを解除する（ギルド単位で排他し、世代を照合して復旧情報を消す）。

    パネルのボタンと `/panic off` が同時に走っても、古い解除が新しいロックダウンの
    復旧情報を消さないよう、取得した `started_at` の行だけを `finish()` で更新する。
    あわせて、そのロックダウンで Moriq が設定した Incident Actions（招待の一時停止・DM 制限）も
    未解除のものが残っていれば、Discord 側の現在の期限が記録の `until` と一致する項目だけを
    `None` で戻す。一致しない（外部で変更・解除された）項目は `skipped` として管理から外す。
    戻せなかった項目は再試行できるよう記録に残す。
    戻り値は (復元件数, 復元できなかったチャンネル, 完了したか, パネルのメッセージ ID,
    外部で変更・解除されていたためスキップした項目)。
    """
    async with lockdown.guild_lock(guild.id):
        active = await lockdown.get_active(bot.db, guild.id)
        if active is None:
            return 0, {}, False, None, []
        restored, remaining = await _restore_channels(guild, active.previous)
        record = active.incident_actions
        skipped: list[str] = []
        if record.pending and lockdown.incident_actions_expired(record):
            # 期限が来ると Discord 側で自動的に解除される。権限が戻らなくても解除を詰まらせない。
            record.pending = []
            record.last_error = ""
            record.cleared_at = datetime.now(UTC).isoformat()
            await lockdown.set_incident_actions(bot.db, guild.id, started_at=active.started_at, incident_actions=record)
        elif record.pending:
            current_guild, lookup_error = await _current_guild_for_incident_check(bot, guild)
            if current_guild is None:
                pending_left, skipped, error = list(record.pending), [], lookup_error
            else:
                pending_left, skipped, error = await _clear_incident_actions(
                    guild, list(record.pending), until=record.until, current_guild=current_guild
                )
            record.pending = pending_left
            if skipped:
                record.skipped = [key for key in lockdown.INCIDENT_ACTION_KEYS if key in {*record.skipped, *skipped}]
            record.last_error = error or ""
            if not pending_left:
                record.cleared_at = datetime.now(UTC).isoformat()
            await lockdown.set_incident_actions(bot.db, guild.id, started_at=active.started_at, incident_actions=record)
        finished = await lockdown.finish(
            bot.db,
            guild.id,
            remaining=remaining,
            started_at=active.started_at,
            keep_active=bool(record.pending),
        )
        return restored, remaining, finished, active.panel_message_id, skipped


async def _release_lockdown_with_result(
    bot: DiscordBot, guild: discord.Guild
) -> tuple[int, dict[str, Any], bool, int | None, list[str], str, list[str]]:
    """`_release_lockdown()` の結果に、未解除・スキップした Incident Actions を添えて返す。

    戻り値は (復元件数, 復元できなかったチャンネル, 完了したか, パネルのメッセージ ID,
    解除できずに残った項目, 失敗理由, 外部で変更・解除されていたためスキップした項目)。
    """
    restored, remaining, finished, panel_message_id, skipped = await _release_lockdown(bot, guild)
    if finished is False:
        return restored, remaining, finished, panel_message_id, [], "", skipped
    after = await lockdown.get_active(bot.db, guild.id)
    pending = list(after.incident_actions.pending) if after is not None else []
    error = after.incident_actions.last_error if after is not None else ""
    return restored, remaining, finished, panel_message_id, pending, error, skipped


async def _current_guild_for_incident_check(bot: Any, guild: discord.Guild) -> tuple[discord.Guild | None, str | None]:
    """解除直前の照合用に、Discord API からギルドの現在状態を読み直す。

    キャッシュの `guild.invites_paused_until` / `guild.dms_paused_until` は
    `GUILD_UPDATE` を取りこぼすと古い値のまま残る。古いキャッシュが記録の `until` と
    一致して見えると、管理者が延長した保護を外してしまうため、解除の判断には
    取得し直した最新の値を使う。取得できないときは解除せず再試行できるよう理由を返す。
    """
    fetch = getattr(bot, "fetch_guild", None)
    if fetch is None:
        return guild, None
    try:
        fresh = await fetch(guild.id)
    except Exception as exc:  # noqa: BLE001 - 取得失敗時は解除せず、理由を返す
        logger.warning(
            "緊急ロックダウンの一時停止期限を確認するためギルドを取得できませんでした guild=%s: %s", guild.id, exc
        )
        return None, f"Discord 側の現在の状態を取得できませんでした（{_describe_incident_error(exc)}）"
    return (fresh, None) if isinstance(fresh, discord.Guild) else (guild, None)


async def _clear_incident_actions_for_guild(bot: DiscordBot, guild: discord.Guild) -> dict[str, Any]:
    """Moriq が設定した招待停止・DM 制限だけを手動で解除する（チャンネルのロックは触らない）。"""
    async with lockdown.guild_lock(guild.id):
        active = await lockdown.get_active(bot.db, guild.id)
        if active is None or not active.incident_actions.pending:
            return {
                "ok": True,
                "nothing": True,
                "cleared": [],
                "skipped": [],
                "pending": [],
                "channels_locked": bool(active is not None and active.previous),
            }
        record = active.incident_actions
        if lockdown.incident_actions_expired(record):
            # 期限切れの項目は Discord 側ですでに自動解除されている。待たせずに記録だけ閉じる。
            cleared_expired = list(record.pending)
            record.pending = []
            record.last_error = ""
            record.cleared_at = datetime.now(UTC).isoformat()
            await lockdown.set_incident_actions(bot.db, guild.id, started_at=active.started_at, incident_actions=record)
            channels_locked = bool(active.previous)
            if not channels_locked:
                await lockdown.finish(bot.db, guild.id, remaining={}, started_at=active.started_at, keep_active=False)
            return {
                "ok": True,
                "nothing": False,
                "expired": True,
                "cleared": cleared_expired,
                "skipped": [],
                "pending": [],
                "channels_locked": channels_locked,
            }
        pending_before = list(record.pending)
        current_guild, lookup_error = await _current_guild_for_incident_check(bot, guild)
        pending_left: list[str]
        skipped: list[str]
        error: str | None
        if current_guild is None:
            pending_left, skipped, error = pending_before, [], lookup_error
        else:
            pending_left, skipped, error = await _clear_incident_actions(
                guild, pending_before, until=record.until, current_guild=current_guild
            )
        cleared = [key for key in pending_before if key not in pending_left and key not in skipped]
        record.pending = pending_left
        if skipped:
            record.skipped = [key for key in lockdown.INCIDENT_ACTION_KEYS if key in {*record.skipped, *skipped}]
        record.last_error = error or ""
        if not pending_left:
            record.cleared_at = datetime.now(UTC).isoformat()
        await lockdown.set_incident_actions(bot.db, guild.id, started_at=active.started_at, incident_actions=record)
        channels_locked = bool(active.previous)
        if pending_left:
            if cleared:
                reason = (
                    f"{_incident_labels(cleared)} は解除しましたが、"
                    f"{_incident_labels(pending_left)} を解除できませんでした: {error}"
                )
            else:
                reason = f"{_incident_labels(pending_left)} を解除できませんでした: {error}"
            if skipped:
                reason += f"（{_incident_labels(skipped)} は外部で変更/解除されていたため未解除・スキップ）"
            return {
                "ok": False,
                "nothing": False,
                "cleared": cleared,
                "skipped": skipped,
                "pending": pending_left,
                "channels_locked": channels_locked,
                "reason": reason,
            }
        if not channels_locked:
            await lockdown.finish(bot.db, guild.id, remaining={}, started_at=active.started_at, keep_active=False)
        return {
            "ok": True,
            "nothing": False,
            "cleared": cleared,
            "skipped": skipped,
            "pending": [],
            "channels_locked": channels_locked,
        }


def _released_incident_note(cleared: list[str], skipped: list[str]) -> str:
    """解除の応答に添える、解除できた項目とスキップした項目の説明。"""
    lines: list[str] = []
    if cleared:
        if set(cleared) == set(lockdown.INCIDENT_ACTION_KEYS):
            lines.append("\n招待の一時停止・DM 制限も解除しました。")
        else:
            lines.append(f"\n{_incident_labels(cleared)}を解除しました。")
    if skipped:
        lines.append(f"\n{_incident_labels(skipped)}は外部で変更/解除されていたため未解除（スキップ）しました。")
    return "".join(lines)


def _release_audit_result(restored: int, cleared: list[str], skipped: list[str], pending: list[str]) -> str:
    """解除の監査ログに残す結果の文（解除・スキップ・未解除）。"""
    parts = [f"チャンネル {restored} 件を復元"]
    if cleared:
        parts.append("招待の一時停止・DM 制限を解除")
    if skipped:
        parts.append(f"外部で変更/解除されていたため未解除（スキップ）: {_incident_labels(skipped)}")
    if pending:
        parts.append(f"未解除: {_incident_labels(pending)}")
    return " / ".join(parts)


def _clear_audit_result(result: dict[str, Any]) -> str:
    """手動解除（成功）の監査ログに残す結果の文。"""
    cleared = list(result.get("cleared") or [])
    skipped = list(result.get("skipped") or [])
    parts = [f"{_incident_labels(cleared)}を解除"] if cleared else ["解除した項目なし"]
    if skipped:
        parts.append(f"外部で変更/解除されていたため未解除（スキップ）: {_incident_labels(skipped)}")
    if result.get("expired"):
        parts.append("期限切れのため Discord 側で自動解除済み")
    return " / ".join(parts)


def _clear_failure_audit_result(result: dict[str, Any]) -> str:
    """手動解除（失敗）の監査ログに残す結果の文。"""
    parts = [f"解除に失敗（残り: {_incident_labels(result.get('pending') or [])}）"]
    skipped = list(result.get("skipped") or [])
    if skipped:
        parts.append(f"外部で変更/解除されていたため未解除（スキップ）: {_incident_labels(skipped)}")
    return " / ".join(parts)


def _release_failure_embed(
    restored: int,
    remaining: dict[str, Any],
    pending: list[str],
    error: str,
    *,
    retry_hint: str,
    skipped: list[str] | tuple[str, ...] = (),
) -> discord.Embed:
    """解除で戻せなかったものがあるときのエラー Embed（チャンネルと Incident Actions の両方）。"""
    lines: list[str] = []
    if remaining:
        lines.append(f"{restored} 件を復元し、{len(remaining)} 件は失敗しました。")
    if pending:
        lines.append(f"{_incident_labels(pending)} を解除できませんでした: {error or '理由不明'}。")
    if skipped:
        lines.append(f"{_incident_labels(list(skipped))}は外部で変更/解除されていたため未解除（スキップ）しました。")
    lines.append(retry_hint)
    title = "一部のチャンネルを復元できませんでした" if remaining else "招待停止・DM制限を解除できませんでした"
    return error_embed(title, "\n".join(lines))


class PanicPanelView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="緊急ロックダウンを解除", style=discord.ButtonStyle.success, custom_id="antiraid:panic:off"
    )
    async def release(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン解除"):
            return
        assert interaction.guild is not None
        assert interaction.message is not None
        await interaction.response.defer()
        before = await lockdown.get_active(self.bot.db, interaction.guild.id)
        before_pending = list(before.incident_actions.pending) if before is not None else []
        (
            restored,
            remaining,
            finished,
            _panel_message_id,
            pending,
            error,
            skipped,
        ) = await _release_lockdown_with_result(self.bot, interaction.guild)
        if finished is False:
            await interaction.edit_original_response(
                embed=info_embed(
                    "解除できませんでした",
                    "ロックダウンは解除済みか、新しいロックダウンが始まっています。`/antiraid status` で確認してください。",
                )
            )
            return
        cleared = [key for key in before_pending if key not in pending and key not in skipped]
        await _record_incident_audit(
            self.bot.db,
            interaction.guild.id,
            event_type=_INCIDENT_AUDIT_EVENT,
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            reason="緊急ロックダウン解除",
            result=_release_audit_result(restored, cleared, skipped, pending),
            error=error if pending else "",
        )
        if remaining or pending:
            await interaction.edit_original_response(
                embed=_release_failure_embed(
                    restored,
                    remaining,
                    pending,
                    error,
                    retry_hint="もう一度押すと残りを再試行します。",
                    skipped=skipped,
                )
            )
            return
        await view_state.delete(self.bot.db, interaction.message.id)
        note = _released_incident_note(cleared, skipped)
        await interaction.edit_original_response(
            embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。{note}"),
            view=None,
        )


class PanicConfirmView(discord.ui.View):
    """全チャンネルをロックする前に出す確認パネル（永続）。"""

    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="ロックダウンを開始", style=discord.ButtonStyle.danger, custom_id="antiraid:panic:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン"):
            return
        assert interaction.guild is not None
        assert interaction.message is not None
        # 状態を確保する前に defer する（defer の失敗で `executing` が残らないように）。
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            logger.warning("緊急ロックダウンの応答に失敗しました")
            return
        state = await view_state.claim(self.bot.db, interaction.message.id, "panic_confirm")
        if state is None:
            await interaction.followup.send(
                embed=error_embed("この確認は操作済みです", "すでに開始または中止されています。"), ephemeral=True
            )
            return
        guild = interaction.guild
        view_state.mark_active(self.bot.db, interaction.message.id)
        incident_record: lockdown.IncidentActions | None = None
        incident_error: str | None = None
        incident_attempted: list[str] = []
        try:
            settings = await get_settings(self.bot.db, guild.id)
            # 開始（元の権限の取得 → 変更）を解除と排他する。解除中に開始すると、
            # 復旧情報が消えた後に残りのチャンネルをロックしてしまうため。
            async with lockdown.guild_lock(guild.id):
                if await lockdown.get_active(self.bot.db, guild.id) is not None:
                    await interaction.edit_original_response(
                        embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"), view=None
                    )
                    await view_state.delete(self.bot.db, interaction.message.id)
                    return

                # 対象のチャンネルは一度だけ取得し、復旧情報と実際にロックする対象を一致させる。
                channels = list(guild.text_channels)
                previous: dict[str, Any] = {}
                for channel in channels:
                    previous[str(channel.id)] = channel.overwrites_for(guild.default_role).send_messages
                started = await lockdown.begin(self.bot.db, guild.id, previous)
                if started is None:
                    await interaction.edit_original_response(
                        embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"), view=None
                    )
                    await view_state.delete(self.bot.db, interaction.message.id)
                    return

                locked = 0
                for channel in channels:
                    try:
                        overwrite = channel.overwrites_for(guild.default_role)
                        cast(Any, overwrite).send_messages = False
                        await channel.set_permissions(
                            guild.default_role, overwrite=overwrite, reason="緊急ロックダウン"
                        )
                        locked += 1
                    except discord.HTTPException:
                        logger.warning("チャンネルのロックに失敗しました channel=%s", channel.id)
                # チャンネルのロックが済んでから、opt-in されていれば Discord 純正の
                # Incident Actions（招待の一時停止・DM 制限）も設定する（失敗しても続行）。
                if getattr(settings, "panic_incident_actions_enabled", False):
                    try:
                        incident_record, incident_error, incident_attempted = await _apply_panic_incident_actions(
                            self.bot.db,
                            guild,
                            settings,
                            started_at=started.started_at,
                            actor_id=interaction.user.id,
                        )
                    except Exception:  # noqa: BLE001 - フェイルセーフ: 想定外でもチャンネルのロックは完了させる
                        logger.exception(
                            "緊急ロックダウンの Incident Actions の適用で予期しない失敗 guild=%s", guild.id
                        )
                        incident_record, incident_error = None, "Discord への通信に失敗しました"
                        incident_attempted = list(lockdown.INCIDENT_ACTION_KEYS)
        finally:
            view_state.unmark_active(self.bot.db, interaction.message.id)

        failed_keys = (incident_attempted or list(lockdown.INCIDENT_ACTION_KEYS)) if incident_error else []
        already_keys = (
            [key for key in lockdown.INCIDENT_ACTION_KEYS if key not in incident_attempted] if incident_error else []
        )
        lines = [f"{locked} / {len(previous)} 件のテキストチャンネルで `@everyone` の送信を停止しました。"]
        if incident_record is not None:
            lines.append(
                f"あわせて{_incident_labels(incident_record.applied)}を設定しました"
                f"（{_format_until_iso(incident_record.until)} まで・最大 24 時間）。"
            )
        elif incident_error:
            failure = f"⚠️ {_incident_labels(failed_keys)}は適用できませんでした: {incident_error}\n"
            if already_keys:
                failure += f"（すでに Discord 側で設定済みの{_incident_labels(already_keys)}には触れていません）\n"
            failure += "チャンネルのロックは完了しています。"
            lines.append(failure)
        lines.append("解除するには下のボタンか `/panic off` を使います。")
        embed = error_embed("🚨 緊急ロックダウンを開始しました", "\n".join(lines))
        message = cast(
            discord.WebhookMessage, await interaction.followup.send(embed=embed, view=PanicPanelView(self.bot))
        )
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=guild.id,
            kind="panic_panel",
            payload={"channels": previous},
        )
        await lockdown.set_panel_message(self.bot.db, guild.id, message.id)
        await moderation.record(
            self.bot.db,
            guild_id=guild.id,
            user_id=0,
            moderator_id=interaction.user.id,
            action=moderation.ACTION_LOCK,
            reason="緊急ロックダウン",
        )
        if incident_record is not None:
            incident_result = (
                f"{_incident_labels(incident_record.applied)}を設定（{_format_until_iso(incident_record.until)} まで）"
            )
        elif incident_error:
            incident_result = f"{_incident_labels(failed_keys)}の適用に失敗（チャンネルのロックは完了）"
            if already_keys:
                incident_result += f"（既存の{_incident_labels(already_keys)}は変更なし）"
        elif getattr(settings, "panic_incident_actions_enabled", False):
            incident_result = "Incident Actions は Discord 側ですでに設定済みのため変更なし"
        else:
            incident_result = "Incident Actions は OFF のため適用なし"
        await _record_incident_audit(
            self.bot.db,
            guild.id,
            event_type=_INCIDENT_AUDIT_EVENT,
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            reason="緊急ロックダウン開始",
            result=f"{locked}/{len(previous)} チャンネルをロック / {incident_result}",
            error=incident_error or "",
        )
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.edit_original_response(
            embed=success_embed("ロックダウンを開始しました", f"{locked} 件のチャンネルをロックしました。")
        )

    @discord.ui.button(label="中止", style=discord.ButtonStyle.secondary, custom_id="antiraid:panic:abort")
    async def abort(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_action(interaction, "manage_guild", action_label="緊急ロックダウン"):
            return
        if interaction.message is None or not await view_state.claim(
            self.bot.db, interaction.message.id, "panic_confirm", status="canceled"
        ):
            await interaction.response.send_message(
                embed=error_embed("この確認は操作済みです", "すでに開始または中止されています。"), ephemeral=True
            )
            return
        await view_state.delete(self.bot.db, interaction.message.id)
        await interaction.response.edit_message(
            embed=info_embed("中止しました", "チャンネルはロックしていません。"), view=None
        )


class PanicCommandsMixin(AntiRaidBase):
    """`/panic`（on / off / incident）のハイブリッドコマンド。"""

    # -- /panic -------------------------------------------------------------
    @hybrid_group(
        name="panic", description="緊急ロックダウン（新規投稿の遮断）を操作します。", invoke_without_command=True
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def panic(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.reply(
                embed=info_embed(
                    "緊急ロックダウン",
                    "`.!panic on` で開始、`.!panic off` で解除します。\n"
                    "`.!panic incident status` で招待の一時停止・DM 制限（Discord 純正）の設定と状態を確認できます。",
                ),
                mention_author=False,
            )

    @panic.command(name="on", description="全テキストチャンネルをロックし、緊急ロックダウンを開始します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_on(self, ctx: commands.Context) -> None:
        await ctx.defer()
        assert ctx.guild is not None
        active = await lockdown.get_active(self.bot.db, ctx.guild.id)
        if active is not None:
            await ctx.send(embed=info_embed("すでにロックダウン中です", "解除してからやり直してください。"))
            return
        settings = await get_settings(self.bot.db, ctx.guild.id)
        lines = [
            f"対象: このサーバーのテキストチャンネル {len(ctx.guild.text_channels)} 件",
            "`@everyone` の送信権限を停止します。",
        ]
        if getattr(settings, "panic_incident_actions_enabled", False):
            hours = lockdown.coerce_incident_hours(getattr(settings, "panic_incident_actions_hours", None))
            lines.append(
                f"あわせて{_incident_labels(lockdown.INCIDENT_ACTION_KEYS)}も設定します"
                f"（{hours} 時間。Discord 側の上限により最大 24 時間）。"
            )
        lines.append("\n「ロックダウンを開始」を押すと実行します。")
        embed = error_embed("🚨 緊急ロックダウンの確認", "\n".join(lines))
        message = await ctx.send(embed=embed, view=PanicConfirmView(self.bot))
        await view_state.save(
            self.bot.db,
            message_id=message.id,
            guild_id=ctx.guild.id,
            kind="panic_confirm",
            payload={"channel_count": len(ctx.guild.text_channels)},
        )

    @panic.command(name="off", description="緊急ロックダウンを解除します。")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def panic_off(self, ctx: commands.Context) -> None:
        await ctx.defer()
        assert ctx.guild is not None
        before = await lockdown.get_active(self.bot.db, ctx.guild.id)
        before_pending = list(before.incident_actions.pending) if before is not None else []
        (
            restored,
            remaining,
            finished,
            panel_message_id,
            pending,
            error,
            skipped,
        ) = await _release_lockdown_with_result(self.bot, ctx.guild)
        if finished is False:
            await ctx.send(
                embed=info_embed(
                    "解除できませんでした",
                    "ロックダウンは解除済みか、新しいロックダウンが始まっています。`/antiraid status` で確認してください。",
                )
            )
            return
        cleared = [key for key in before_pending if key not in pending and key not in skipped]
        await _record_incident_audit(
            self.bot.db,
            ctx.guild.id,
            event_type=_INCIDENT_AUDIT_EVENT,
            actor_id=ctx.author.id,
            actor_name=str(ctx.author),
            reason="緊急ロックダウン解除（/panic off）",
            result=_release_audit_result(restored, cleared, skipped, pending),
            error=error if pending else "",
        )
        if panel_message_id is not None and not remaining and not pending:
            await view_state.delete(self.bot.db, panel_message_id)
        if remaining or pending:
            await ctx.send(
                embed=_release_failure_embed(
                    restored,
                    remaining,
                    pending,
                    error,
                    retry_hint="`/panic off` をもう一度実行すると残りを再試行します。",
                    skipped=skipped,
                )
            )
            return
        note = _released_incident_note(cleared, skipped)
        await ctx.send(
            embed=success_embed("ロックダウンを解除しました", f"{restored} 件のチャンネルを復元しました。{note}")
        )

    @panic.command(
        name="incident",
        description="パニック時の招待一時停止・DM 制限（Discord 純正 Incident Actions）の設定と状態を表示・変更します。",
    )
    @app_commands.describe(
        action="操作: status（状態表示）/ on / off / hours / clear（手動解除）",
        value="hours のときは有効時間（1〜24 時間）。省略時は status を表示します。",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def panic_incident(self, ctx: commands.Context, action: str | None = None, value: str | None = None) -> None:
        assert ctx.guild is not None
        mode = (action or "status").strip().lower()
        settings = await get_settings(self.bot.db, ctx.guild.id)
        if mode == "status":
            embed = info_embed(
                "パニック時の追加アクション（招待の一時停止・DM 制限）",
                "緊急ロックダウン開始時に Discord 純正の Incident Actions を使う設定です（既定 OFF・最大 24 時間）。",
            )
            field(embed, "設定", "ON" if settings.panic_incident_actions_enabled else "OFF", inline=True)
            field(embed, "期限", f"{settings.panic_incident_actions_hours} 時間（最大 24 時間）", inline=True)
            field(
                embed,
                "Discord の招待の一時停止",
                _discord_paused_text(getattr(ctx.guild, "invites_paused_until", None)),
                inline=False,
            )
            field(
                embed,
                "Discord の DM 制限",
                _discord_paused_text(getattr(ctx.guild, "dms_paused_until", None)),
                inline=False,
            )
            active = await lockdown.get_active(self.bot.db, ctx.guild.id)
            pending = list(active.incident_actions.pending) if active is not None else []
            field(embed, "Moriq が設定した未解除", _incident_labels(pending), inline=False)
            await ctx.send(embed=embed)
            return
        await ctx.defer()
        if mode in {"on", "off"}:
            enabled = mode == "on"
            before_value = settings.panic_incident_actions_enabled
            try:
                await update_settings(self.bot.db, ctx.guild.id, panic_incident_actions_enabled=enabled)
            except ValueError as exc:
                await ctx.send(embed=error_embed("設定を保存できません", str(exc)))
                return
            await _record_settings_audit(
                self.bot.db,
                ctx.guild.id,
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                changes=[
                    f"パニック時の招待一時停止・DM 制限: {'ON' if before_value else 'OFF'} → "
                    f"{'ON' if enabled else 'OFF'}"
                ],
            )
            await ctx.send(
                embed=success_embed(
                    "設定を変更しました",
                    f"パニック時の{_incident_labels(lockdown.INCIDENT_ACTION_KEYS)}を "
                    f"**{'ON' if enabled else 'OFF'}** にしました（期限 {settings.panic_incident_actions_hours} 時間）。",
                )
            )
            return
        if mode == "hours":
            try:
                hours = lockdown.coerce_incident_hours(value)
            except ValueError as exc:
                await ctx.send(embed=error_embed("使い方", f"{exc}\n例: `/panic incident hours 12`"))
                return
            before_hours = settings.panic_incident_actions_hours
            try:
                await update_settings(self.bot.db, ctx.guild.id, panic_incident_actions_hours=hours)
            except ValueError as exc:
                await ctx.send(embed=error_embed("設定を保存できません", str(exc)))
                return
            await _record_settings_audit(
                self.bot.db,
                ctx.guild.id,
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                changes=[f"パニック時の追加アクションの期限: {before_hours} 時間 → {hours} 時間"],
            )
            await ctx.send(
                embed=success_embed(
                    "設定を変更しました",
                    f"パニック時の{_incident_labels(lockdown.INCIDENT_ACTION_KEYS)}の期限を "
                    f"**{hours} 時間**（1〜24 時間・最大 24 時間）にしました。",
                )
            )
            return
        if mode == "clear":
            result = await _clear_incident_actions_for_guild(self.bot, ctx.guild)
            if result.get("ok") and result.get("nothing"):
                await ctx.send(
                    embed=info_embed(
                        "解除するものはありません",
                        f"Moriq が設定した{_incident_labels(lockdown.INCIDENT_ACTION_KEYS)}は残っていません。",
                    )
                )
                return
            await _record_incident_audit(
                self.bot.db,
                ctx.guild.id,
                event_type=_INCIDENT_AUDIT_EVENT,
                actor_id=ctx.author.id,
                actor_name=str(ctx.author),
                reason="招待の一時停止・DM 制限を手動解除（/panic incident clear）",
                result=(_clear_audit_result(result) if result.get("ok") else _clear_failure_audit_result(result)),
                error=str(result.get("reason") or "") if not result.get("ok") else "",
            )
            if result.get("ok"):
                cleared = list(result.get("cleared") or [])
                skipped = list(result.get("skipped") or [])
                message_lines: list[str] = []
                if cleared:
                    message_lines.append(f"Moriq が設定した{_incident_labels(cleared)}を解除しました。")
                if skipped:
                    message_lines.append(
                        f"{_incident_labels(skipped)}は外部で変更/解除されていたため未解除（スキップ）しました。"
                    )
                if result.get("expired"):
                    message_lines.append("（期限切れのため、Discord 側ではすでに解除されています）")
                if result.get("channels_locked"):
                    message_lines.append("チャンネルのロックダウンは続いています（解除するには `/panic off`）。")
                clear_title = (
                    "追加アクションを解除しました"
                    if cleared
                    else "外部で変更/解除されていたため未解除（スキップ）しました"
                )
                await ctx.send(embed=success_embed(clear_title, "\n".join(message_lines)))
            else:
                await ctx.send(
                    embed=error_embed("解除できませんでした", str(result.get("reason") or "解除できませんでした。"))
                )
            return
        await ctx.send(
            embed=error_embed(
                "使い方",
                "`/panic incident status | on | off | hours <1〜24> | clear` の形で指定してください。",
            )
        )
