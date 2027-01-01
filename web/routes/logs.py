"""ログ画面・監査ログ API・誤検知解除のルート。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import analytics, bot_bridge, dashboard, moderation
from services import detections as detection_service
from services.moderation import ACTION_LABELS as PUNISHMENT_LABELS
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _json_body, _to_int, detection_action_label, detection_rule_label, format_audit_detail
from web.redirects import _redirect
from web.route_helpers import audit_context


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    api_session = deps.api_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    LOG_KINDS = {"all": "すべて", "detections": "検知", "punishments": "処罰", "audit": "設定変更"}
    DAY_OPTIONS = {7: "直近 7 日", 30: "直近 30 日", 90: "直近 90 日", 0: "全期間"}
    DETECTIONS_PER_PAGE = 50
    # 処罰履歴・設定変更履歴は新しい順にこの件数までを表示する（画面の注記もこの値に合わせる）。
    RECENT_LIST_LIMIT = 30
    # SQLite の OFFSET は符号付き 64bit。URL の巨大な page をそのまま掛けない。
    MAX_PAGE = 1_000_000

    @router.get("/guilds/{guild_id}/logs", response_class=HTMLResponse)
    async def logs_page(
        request: Request,
        guild_id: int,
        q: str = "",
        kind: str = "all",
        mode: str = "",
        days: str = "",
        page: str = "1",
        session: Session = Depends(page_session),
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        search = q.strip()[:100]
        # `?mode=` を正とし、旧リンクの `?kind=` も受け付ける。
        requested = mode or kind
        active_kind = requested if requested in LOG_KINDS else "all"
        # 期間（7/30/90 日・全期間）。URL は誰でも書き換えられるため、既知の値だけを受け付ける。
        period = _to_int(days)
        period = period if period in DAY_OPTIONS else 0
        since = (datetime.now(UTC) - timedelta(days=period)).isoformat() if period else None
        current_page = min(max(1, _to_int(page) or 1), MAX_PAGE)
        # 種別を絞ったときは、その種別だけ DB から読む（重い画面を軽くする）。
        detection_total = (
            await detection_service.count(database, guild_id, query=search, since=since)
            if active_kind in ("all", "detections")
            else 0
        )
        # 範囲外のページは最後のページへ寄せる（空のページだけを見せない）。
        last_page = max(1, (detection_total + DETECTIONS_PER_PAGE - 1) // DETECTIONS_PER_PAGE)
        if active_kind in ("all", "detections"):
            current_page = min(current_page, last_page)
        offset = (current_page - 1) * DETECTIONS_PER_PAGE
        detections = (
            await detection_service.recent(
                database, guild_id, limit=DETECTIONS_PER_PAGE, query=search, since=since, offset=offset
            )
            if active_kind in ("all", "detections")
            else []
        )
        punishments = (
            await moderation.recent(database, guild_id, limit=RECENT_LIST_LIMIT, query=search, since=since)
            if active_kind in ("all", "punishments")
            else []
        )
        punishments_total = (
            await moderation.count(database, guild_id, query=search, since=since)
            if active_kind in ("all", "punishments")
            else 0
        )
        audit = (
            await dashboard.list_logs(database, guild_id, limit=RECENT_LIST_LIMIT, query=search, since=since)
            if active_kind in ("all", "audit")
            else []
        )
        audit_total = (
            await dashboard.count_logs(database, guild_id, query=search, since=since)
            if active_kind in ("all", "audit")
            else 0
        )
        has_next = offset + len(detections) < detection_total
        return render(
            request,
            "logs.html",
            session=session,
            guild=guild,
            active="logs",
            detections=detections,
            detection_rule_label=detection_rule_label,
            detection_action_label=detection_action_label,
            detection_total=detection_total,
            shown_from=offset + 1 if detections else 0,
            shown_to=offset + len(detections),
            page=current_page,
            has_prev=current_page > 1,
            has_next=has_next,
            per_page=DETECTIONS_PER_PAGE,
            punishments=punishments,
            punishments_total=punishments_total,
            recent_limit=RECENT_LIST_LIMIT,
            tickets=await analytics.ticket_summary(database, guild_id, include_staff=False),
            usage=await analytics.usage_summary(database, guild_id),
            audit=audit,
            audit_total=audit_total,
            audit_details={log.id: format_audit_detail(log.detail) for log in audit},
            audit_action_label=dashboard.action_label,
            channels=snapshot.get("channels") or [],
            punishment_labels=PUNISHMENT_LABELS,
            log_kinds=LOG_KINDS,
            active_kind=active_kind,
            day_options=DAY_OPTIONS,
            period=period,
            search=search,
            released=request.query_params.get("released"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/detections/{detection_id}/release")
    async def release_detection(
        request: Request,
        guild_id: int,
        detection_id: int,
        session: Session = Depends(page_session),
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        await write_guild_access(session, guild_id)
        detection = await detection_service.get(db(request), detection_id)
        if detection is None or detection.guild_id != guild_id:
            return _redirect(f"/guilds/{guild_id}/logs?error=not_found")
        # 検知の解除・危険度のリセット・監査ログを 1 つのトランザクションで行う。
        released_by = _to_int(session.user_id) or 0
        released = await detection_service.release_and_reset_heat(
            db(request),
            detection_id,
            guild_id=guild_id,
            user_id=detection.user_id,
            released_by=released_by,
            audit={
                "actor": session.name,
                "action": "detection.release",
                "detail": {"detection_id": detection_id, "user_id": detection.user_id, **audit_context(session)},
                "actor_id": session.user_id,
                "dev": session.dev,
            },
        )
        if not released:
            return _redirect(f"/guilds/{guild_id}/logs?error=already_released")
        # Web からは Discord 側のタイムアウト・隔離ロールを解除できないため、その旨を明示する。
        return _redirect(f"/guilds/{guild_id}/logs?released=web")

    @router.post("/api/guilds/{guild_id}/detections/{detection_id}/release")
    async def api_release(
        guild_id: int,
        detection_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        await write_guild_access(session, guild_id)
        detection = await detection_service.get(db(request), detection_id)
        if detection is None or detection.guild_id != guild_id:
            raise HTTPException(status_code=404, detail="検知ログが見つかりません。")
        released = await detection_service.release_and_reset_heat(
            db(request),
            detection_id,
            guild_id=guild_id,
            user_id=detection.user_id,
            released_by=_to_int(session.user_id) or 0,
            audit={
                "actor": session.name,
                "action": "detection.release",
                "detail": {"detection_id": detection_id, "user_id": detection.user_id, **audit_context(session)},
                "actor_id": session.user_id,
                "dev": session.dev,
            },
        )
        if not released:
            raise HTTPException(status_code=409, detail="この検知はすでに解除済みです。")
        # Web からは Discord のタイムアウト・隔離ロールを解除しない（Bot のボタンで解除する）。
        return {
            "detection_id": detection_id,
            "released": True,
            "discord_punishment_released": False,
            "note": "検知の解除と危険度のリセットのみ行いました。Discord 上のタイムアウト・隔離は、検知ログの「誤検知として解除」ボタンで解除できます（同じ人にもっと新しい検知があるときは自動では解除しません）。",
        }

    @router.get("/api/guilds/{guild_id}/audit-logs")
    async def api_audit(
        guild_id: int, request: Request, session: Session = Depends(api_session)
    ) -> list[dict[str, Any]]:
        await guild_access(session, guild_id)
        logs = await dashboard.list_logs(db(request), guild_id, limit=50)
        return [
            {
                "id": log.id,
                "guild_id": log.guild_id,
                "actor": log.actor,
                "actor_id": log.actor_id,
                "dev": log.dev,
                "action": log.action,
                "detail": log.detail,
                "created_at": log.created_at,
            }
            for log in logs
        ]

    return router
