"""匿名意見箱 / 目安箱（`/suggest`）の Web ダッシュボードルート。"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge
from services import suggestions as suggest_service
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    _channel_label,
    _snapshot_channel_map,
    _to_int,
    text_channels,
)
from web.redirects import _redirect
from web.route_helpers import ADMIN_ONLY_ERROR, can_manage_server, record_module_change


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/suggestions", response_class=HTMLResponse)
    async def suggestions_page(
        request: Request,
        guild_id: int,
        session: Session = Depends(page_session),
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        settings = await suggest_service.get_settings(database, guild_id)
        raw_status = (request.query_params.get("status") or "").strip()
        status_filter = raw_status if raw_status in suggest_service.VALID_STATUSES else None
        rows = await suggest_service.list_suggestions(
            database,
            guild_id,
            status=status_filter,
            limit=50,
        )
        snapshot = bot_bridge.find_guild(guild_id)
        channel_map = _snapshot_channel_map(snapshot)
        anonymous = settings.anonymous if settings is not None else True

        def _ch_name(ch_id: int | None) -> str:
            if ch_id is None:
                return "未設定"
            if ch_id in channel_map:
                return _channel_label(channel_map[ch_id])
            return f"#{ch_id}"

        return render(
            request,
            "suggestions.html",
            session=session,
            guild=guild,
            active="suggestions",
            can_manage=can_manage_server(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            settings=settings,
            channel_label=_ch_name(settings.channel_id if settings else None),
            log_channel_label=_ch_name(settings.log_channel_id if settings else None),
            channels=[ch for ch in text_channels(guild_id) if ch.get("bot_can_send") is True],
            status_filter=status_filter or "",
            statuses=[{"value": s, "label": suggest_service.STATUS_LABELS[s]} for s in suggest_service.VALID_STATUSES],
            items=[
                {
                    "id": item.id,
                    "content": item.content,
                    "status": item.status,
                    "status_label": suggest_service.STATUS_LABELS.get(item.status, item.status),
                    "up": up_count,
                    "down": down_count,
                    "score": up_count - down_count,
                    "staff_note": item.staff_note or "",
                    "author_label": "匿名" if anonymous else f"User ID: {item.author_id}",
                    "created_at": item.created_at[:16].replace("T", " "),
                }
                for item, up_count, down_count in rows
            ],
            max_note=suggest_service.MAX_NOTE_LENGTH,
            max_cooldown=suggest_service.MAX_COOLDOWN_SECONDS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/suggestions/settings")
    async def save_settings_route(
        request: Request,
        guild_id: int,
        session: Session = Depends(page_session),
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _redirect(f"/guilds/{guild_id}/suggestions?error={quote(ADMIN_ONLY_ERROR)}")
        channel_raw = str(form.get("channel_id") or "").strip()
        log_raw = str(form.get("log_channel_id") or "").strip()
        try:
            channel_id = _require_int(channel_raw, field_name="投稿先チャンネル") if channel_raw else None
            log_channel_id = _require_int(log_raw, field_name="ログチャンネル") if log_raw else None
        except ValueError as exc:
            return _redirect(f"/guilds/{guild_id}/suggestions?error={quote(str(exc))}")
        auto_thread = str(form.get("auto_thread") or "") == "1"
        anonymous = str(form.get("anonymous") or "") == "1"
        cooldown = _to_int(form.get("cooldown_seconds"))
        if cooldown is None:
            cooldown = 60
        database = db(request)
        await suggest_service.save_settings(
            database,
            guild_id,
            channel_id=channel_id,
            log_channel_id=log_channel_id,
            auto_thread=auto_thread,
            anonymous=anonymous,
            cooldown_seconds=cooldown,
        )
        await record_module_change(
            database,
            guild_id,
            session,
            action="suggestions.settings",
            event_type="suggestions_admin_action",
            summary="匿名目安箱の設定を更新",
            changes=[
                f"投稿先: {channel_id or '未設定'} / 自動スレッド: {'オン' if auto_thread else 'オフ'} / 匿名: {'オン' if anonymous else 'オフ'}"
            ],
        )
        return _redirect(f"/guilds/{guild_id}/suggestions?saved=1")

    @router.post("/guilds/{guild_id}/suggestions/{suggestion_id}/status")
    async def update_status_route(
        request: Request,
        guild_id: int,
        suggestion_id: int,
        session: Session = Depends(page_session),
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _redirect(f"/guilds/{guild_id}/suggestions?error={quote(ADMIN_ONLY_ERROR)}")
        new_status = str(form.get("status") or "").strip()
        note = str(form.get("note") or "").strip() or None
        staff_id = _to_int(session.user_id) or 0
        database = db(request)
        try:
            updated = await suggest_service.update_status(
                database,
                guild_id,
                suggestion_id,
                status=new_status,
                staff_id=staff_id,
                note=note,
            )
        except ValueError as exc:
            return _redirect(f"/guilds/{guild_id}/suggestions?error={quote(str(exc))}")
        if updated is None:
            return _redirect(f"/guilds/{guild_id}/suggestions?error={quote('指定した意見が見つかりません。')}")
        status_label = suggest_service.STATUS_LABELS.get(new_status, new_status)
        await record_module_change(
            database,
            guild_id,
            session,
            action="suggestions.status",
            event_type="suggestions_admin_action",
            summary=f"意見 #{suggestion_id} を {status_label} に更新",
            target_id=suggestion_id,
            changes=[f"ステータス: {status_label}" + (f" / メモ: {note}" if note else "")],
        )
        return _redirect(f"/guilds/{guild_id}/suggestions?saved=2")

    return router
