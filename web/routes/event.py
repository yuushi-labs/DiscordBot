"""イベント募集（`/event`）の Web ダッシュボードルート。

- `/guilds/{id}/event`: イベント募集の設定（ON/OFF・既定のリマインド・タイムゾーン）、
  イベントの一覧（人数・参加者 ID・状態）、作成フォーム、締切・中止・リマインド。
- 書き込みはすべて CSRF・`write_guild_access()`（キャッシュを使わず毎回照会）・`manage_guild` を
  確認し、`revision` で同時編集を検出する。Bot を呼ぶ操作は `main.web_action` の
  `event.create` / `event.close` / `event.cancel` / `event.remind` を通す。
- 変更は `dashboard_audit_logs` と、詳細監査ログが ON のギルドでは `event_admin_action` にも記録する。
- 作成・操作の POST は IP 単位のレート制限（1 分 20 回）を掛ける。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import announce as announce_service
from services import bot_bridge, role_validation
from services import event as event_service
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    EVENT_LABELS,
    _change_lines,
    _snapshot_channel_map,
    _to_int,
    text_channels,
)
from web.redirects import _redirect
from web.route_helpers import can_manage_server, record_module_change, run_bot_action

MANAGE_ERROR = "この操作には「サーバー管理」権限（または管理者）が必要です。"
RATE_LIMIT_MESSAGE = "リクエストが多すぎます。少し待ってからもう一度お試しください。"


def _revision_from_form(form: Any) -> int:
    raw = form.get("revision")
    try:
        return int(str(raw if raw is not None else "").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。") from exc


def _describe_change(key: str, before: Any, after: Any) -> str | None:
    label = EVENT_LABELS.get(key, key)
    if key == "reminder_minutes":
        return f"{label}: {before} 分前 → {after} 分前"
    if key == "enabled":
        return f"{label}: {'ON' if before else 'OFF'} → {'ON' if after else 'OFF'}"
    return None


def _channel_label(entry: dict[str, Any] | None, channel_id: int) -> str:
    if entry and entry.get("name"):
        return f"#{entry['name']}"
    return f"ID {channel_id}"


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    rate_limited = deps.rate_limited
    client_ip = deps.client_ip
    db = deps.db
    render = deps.render

    def _limit(request: Request) -> None:
        if rate_limited("event-web", client_ip(request), limit=20, window=60):
            raise HTTPException(status_code=429, detail=RATE_LIMIT_MESSAGE)

    @router.get("/guilds/{guild_id}/event", response_class=HTMLResponse)
    async def event_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """イベント募集の設定・一覧・作成。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        settings = await event_service.get_settings(database, guild_id)
        summary = await event_service.summary(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        channel_map = _snapshot_channel_map(snapshot)
        rows = await event_service.list_events(database, guild_id, limit=event_service.MAX_EVENT_LIST)
        items: list[dict[str, Any]] = []
        for event in rows:
            counts = await event_service.counts(database, event.id)
            parts = await event_service.participants(database, event.id)
            items.append(
                {
                    "id": event.id,
                    "title": event.title,
                    "description": event.description,
                    "status": event.status,
                    "status_label": event_service.STATUS_LABELS.get(event.status, event.status),
                    "starts_at": event.starts_at,
                    "capacity": event.capacity,
                    "reminder_minutes": event.reminder_minutes,
                    "host_id": event.host_id,
                    "channel_id": event.channel_id,
                    "channel_label": _channel_label(channel_map.get(event.channel_id), event.channel_id),
                    "revision": event.revision,
                    "going": counts.going,
                    "maybe": counts.maybe,
                    "waitlist": counts.waitlist,
                    "participants": parts,
                    "is_open": event.is_open,
                    "is_cancelled": event.is_cancelled,
                    "message_id": event.message_id,
                }
            )
        timezones = list(announce_service.COMMON_TIMEZONES)
        if settings.timezone not in timezones:
            timezones.insert(0, settings.timezone)
        return render(
            request,
            "event.html",
            session=session,
            guild=guild,
            active="event",
            can_manage=can_manage_server(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            settings=settings,
            summary=summary,
            events=items,
            timezones=timezones,
            channels=[channel for channel in text_channels(guild_id) if channel.get("bot_can_send") is True],
            max_capacity=event_service.MAX_CAPACITY,
            max_reminder_minutes=event_service.MAX_REMINDER_MINUTES,
            saved=request.query_params.get("saved"),
            warning=request.query_params.get("warning"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/event")
    async def event_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """イベント募集の設定（ON/OFF・既定のリマインド・タイムゾーン）を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/event"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        try:
            revision = _revision_from_form(form)
            enabled = role_validation.flag_enabled(form.get("enabled"))
            reminder_minutes = event_service.clean_reminder_minutes(form.get("reminder_minutes"))
            timezone = event_service.validate_timezone(form.get("timezone"))
            _, changes = await event_service.save_settings(
                database,
                guild_id,
                enabled=enabled,
                reminder_minutes=reminder_minutes,
                timezone=timezone,
                updated_by=_to_int(session.user_id),
                expected_revision=revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            lines = _change_lines(EVENT_LABELS, changes, describe=_describe_change)
            await record_module_change(
                database,
                guild_id,
                session,
                action="event.update",
                event_type="event_admin_action",
                summary="イベント募集の設定を変更",
                changes=lines,
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/event/create")
    async def event_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """Web からイベント募集を投稿する（Bot 側で `/event create` と同じ検証・投稿を行う）。"""
        _limit(request)
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/event"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        settings = await event_service.get_settings(database, guild_id)
        try:
            title = event_service.clean_title(form.get("title"))
            starts_at = str(form.get("starts_at") or "")
            # 先に同じ検証を通して、エラーは画面に返す（書式は Bot 側と同じ）。
            event_service.parse_starts_at(starts_at, timezone=settings.timezone)
            capacity = event_service.clean_capacity(form.get("capacity"))
            description = event_service.clean_description(form.get("description"))
            raw_reminder = str(form.get("reminder_minutes") or "").strip()
            reminder_minutes = event_service.clean_reminder_minutes(raw_reminder) if raw_reminder else None
            channel_id = _require_int(form.get("channel_id"), field_name="投稿先チャンネル")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if channel_id is None:
            return _redirect(f"{back}?error={quote('投稿先のチャンネルを選んでください。')}")
        result = await run_bot_action(
            "event.create",
            {
                "guild_id": guild_id,
                "channel_id": channel_id,
                "title": title,
                "starts_at": starts_at,
                "capacity": capacity,
                "reminder_minutes": reminder_minutes,
                "description": description,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return _redirect(f"{back}?error={quote(str(result.get('reason') or 'イベントを作成できませんでした。'))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="event.create",
            event_type="event_admin_action",
            summary=f"イベントを作成: {title}",
            target_id=result.get("event_id"),
            changes=[f"イベントを作成: {title} / 定員 {capacity if capacity else 'なし'}"],
            audit_event=False,
        )
        return _redirect(f"{back}?saved=1")

    async def _event_action(
        request: Request,
        guild_id: int,
        event_id: int,
        session: Session,
        *,
        action: str,
        summary: str,
        need_revision: bool,
    ) -> Any:
        """締切・中止・リマインドの共通処理（CSRF・権限・Bot 呼び出し・監査ログ）。"""
        _limit(request)
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/event"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        action_payload: dict[str, Any] = {
            "guild_id": guild_id,
            "event_id": event_id,
            "actor_id": _to_int(session.user_id),
            "actor_name": session.name,
        }
        if need_revision:
            try:
                action_payload["expected_revision"] = _revision_from_form(form)
            except ValueError as error:
                return _redirect(f"{back}?error={quote(str(error))}")
        result = await run_bot_action(f"event.{action}", action_payload)
        if not result.get("ok"):
            return _redirect(f"{back}?error={quote(str(result.get('reason') or '実行できませんでした。'))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action=f"event.{action}",
            event_type="event_admin_action",
            summary=summary,
            target_id=event_id,
            changes=[summary],
            audit_event=False,
        )
        if result.get("applied") is False:
            return _redirect(
                f"{back}?warning={quote('設定は保存しましたが、Discord の募集メッセージを更新できませんでした。Bot の権限とチャンネルを確認してください。')}"
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/event/{event_id}/close")
    async def event_close(request: Request, guild_id: int, event_id: int, session: Session = Depends(page_session)):
        return await _event_action(
            request,
            guild_id,
            event_id,
            session,
            action="close",
            summary=f"イベント #{event_id} の受付を締切",
            need_revision=True,
        )

    @router.post("/guilds/{guild_id}/event/{event_id}/cancel")
    async def event_cancel(request: Request, guild_id: int, event_id: int, session: Session = Depends(page_session)):
        return await _event_action(
            request,
            guild_id,
            event_id,
            session,
            action="cancel",
            summary=f"イベント #{event_id} を中止",
            need_revision=True,
        )

    @router.post("/guilds/{guild_id}/event/{event_id}/remind")
    async def event_remind(request: Request, guild_id: int, event_id: int, session: Session = Depends(page_session)):
        return await _event_action(
            request,
            guild_id,
            event_id,
            session,
            action="remind",
            summary=f"イベント #{event_id} のリマインドを送信",
            need_revision=False,
        )

    return router
