"""概要・サーバー一覧・統計・ステータスの画面と API ルート。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import analytics, bot_bridge, guild_settings
from services.moderation import ACTION_LABELS as PUNISHMENT_LABELS
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    _to_int,
    analytics_period,
    build_invite_url,
    detection_action_label,
    detection_rule_label,
    guild_icon_url,
)
from web.log import logger


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    web_settings = deps.web_settings
    page_session = deps.page_session
    api_session = deps.api_session
    current_guilds = deps.current_guilds
    guild_access = deps.guild_access
    db = deps.db
    render = deps.render

    @router.get("/", response_class=HTMLResponse)
    async def overview(request: Request, session: Session = Depends(page_session)) -> HTMLResponse:
        database = db(request)
        cards: list[dict[str, Any]] = []
        # 概要も fail-closed にする。Discord の権限を再確認できないときは、
        # 保存済み一覧から集計を出さない（権限剥奪後・失効後も見えてしまうため）。
        permission_error = False
        try:
            guilds = await current_guilds(session)
        except HTTPException as error:
            guilds = []
            permission_error = True
            logger.warning(
                "権限を確認できないため、概要の集計を表示しません user=%s detail=%s", session.user_id, error.detail
            )
        for guild in guilds:
            guild_id = _to_int(guild.get("id"))
            if guild_id is None:
                continue
            # 概要は要約だけを出すので、統計画面の全項目は集計しない（サーバーごとに重い）。
            counts = await analytics.overview_counts(database, guild_id, days=7)
            snapshot = bot_bridge.find_guild(guild_id) or {}
            name = snapshot.get("name") or guild.get("name") or "名称不明のサーバー"
            present = bool(snapshot)
            cards.append(
                {
                    "id": guild_id,
                    "name": name,
                    "icon_url": guild_icon_url(guild_id, guild.get("icon")),
                    "initial": str(name)[:1],
                    "bot_present": present,
                    # `/setup` が一度も完了していない（設定が保存されていない）サーバー。
                    "needs_setup": present and not await guild_settings.has_settings(database, guild_id),
                    "detections": counts["detections"],
                    "punishments": counts["punishments"],
                    "tickets_open": counts["tickets_open"],
                    "members": snapshot.get("member_count"),
                    "invite_url": None if snapshot else build_invite_url(web_settings.client_id, guild_id),
                }
            )
        # 既定では Bot が導入済みのサーバーだけを見せる。未導入は折りたたみの中に置く。
        installed_cards = [card for card in cards if card["bot_present"]]
        uninstalled_cards = [card for card in cards if not card["bot_present"]]
        return render(
            request,
            "overview.html",
            session=session,
            active="overview",
            cards=cards,
            installed_cards=installed_cards,
            uninstalled_cards=uninstalled_cards,
            guild_total=len(cards),
            present_total=len(installed_cards),
            absent_total=len(uninstalled_cards),
            permission_error=permission_error,
        )

    @router.get("/guilds/{guild_id}/analytics", response_class=HTMLResponse)
    async def analytics_page(
        request: Request,
        guild_id: int,
        days: str | None = None,
        session: Session = Depends(page_session),
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        # `?days=abc` や空の `?days=` でもページを出す（既定の 30 日で表示する）。
        period = analytics_period(days)
        data = await analytics.summary(db(request), guild_id, days=period)
        status = bot_bridge.snapshot_status()
        data["status"] = {
            "ready": status["ready"],
            "stale": status["stale"],
            "age_seconds": status["age_seconds"],
            "latency_ms": status["latency_ms"],
        }
        peak_total = max((item["total"] for item in data["detections"]), default=0)
        # グラフ全体の読み上げ用に、最多の日とその件数を渡す（0 件のときは空状態を出すので使わない）。
        peak_item = (
            next((item for item in data["detections"] if item["total"] == peak_total), None) if peak_total else None
        )
        peak = peak_total or 1
        punishment_total = sum(item["total"] for item in data["punishments"]) or 1
        return render(
            request,
            "analytics.html",
            session=session,
            guild=guild,
            active="analytics",
            data=data,
            days=period,
            peak=peak,
            peak_total=peak_total,
            peak_day=peak_item["day"] if peak_item else None,
            punishment_total=punishment_total,
            detection_rule_label=detection_rule_label,
            detection_action_label=detection_action_label,
            punishment_labels=PUNISHMENT_LABELS,
        )

    @router.get("/api/me")
    async def api_me(request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        # 保存済みの一覧ではなく、現在の権限で確認したギルドを返す。
        guilds = await current_guilds(session)
        return {
            "user_id": session.user_id,
            "name": session.name,
            "dev": session.dev,
            "csrf": session.csrf,
            "guilds": guilds,
        }

    @router.get("/api/status")
    async def api_status(session: Session = Depends(api_session)) -> dict[str, Any]:
        # `ready` は鮮度（最終更新が TTL 以内）とゲートウェイ接続を反映した実効値。
        # 古い `ready: true` を返し続けないよう、生の値は `snapshot_ready` に分けて返す。
        status = bot_bridge.snapshot_status()
        snapshot = bot_bridge.get_snapshot()
        return {
            **status,
            "uptime_seconds": bot_bridge.uptime_seconds(),
            "guild_count": len(snapshot.get("guilds") or []),
        }

    @router.get("/api/guilds")
    async def api_guilds(request: Request, session: Session = Depends(api_session)) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for guild in await current_guilds(session):
            guild_id = _to_int(guild.get("id"))
            snapshot = bot_bridge.find_guild(guild_id) if guild_id is not None else None
            result.append(
                {
                    "id": guild.get("id"),
                    "name": (snapshot or {}).get("name") or guild.get("name"),
                    "icon": guild.get("icon"),
                    "bot_present": snapshot is not None,
                }
            )
        return result

    @router.get("/api/guilds/{guild_id}/analytics")
    async def api_analytics(
        guild_id: int,
        request: Request,
        days: int = 30,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        await guild_access(session, guild_id)
        period = max(1, min(int(days or 30), 90))
        data = await analytics.summary(db(request), guild_id, days=period)
        status = bot_bridge.snapshot_status()
        data["status"] = {
            "ready": status["ready"],
            "stale": status["stale"],
            "age_seconds": status["age_seconds"],
            "latency_ms": status["latency_ms"],
            "uptime_seconds": bot_bridge.uptime_seconds(),
        }
        return data

    return router
