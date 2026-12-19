"""荒らし対策の状況ページ（ロックダウン・Bot/Webhook 監視の許可リスト）。

Discord の `/panic`・`/antiraid`・`/antibot` と同じ情報を画面でも確認できるようにする。
**処置そのものは Discord のコマンドから行う**（誤操作を避けるため、この画面は読み取り専用）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, bot_guard, guild_settings
from services import lockdown as lockdown_service
from web.auth import Session
from web.deps import WebDeps

# `bot_guard_events.kind` の表示名（`services/bot_guard.py` の定数と対応）。
KIND_LABELS: dict[str, str] = {
    bot_guard.KIND_BOT_ADD: "不正な Bot の追加",
    bot_guard.KIND_WEBHOOK: "外部 Webhook の投稿",
    bot_guard.KIND_BOT_MESSAGE: "外部 Bot の投稿",
}


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/antiraid", response_class=HTMLResponse)
    async def antiraid_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        settings = await guild_settings.get_settings(database, guild_id)
        active_lockdown = await lockdown_service.get_active(database, guild_id)
        events = await bot_guard.recent_events(database, guild_id=guild_id, limit=20)
        status = bot_bridge.snapshot_status()
        bot_online = bool(status["ready"])
        # 切断中・スナップショットが古いときは、キャッシュされた名前を現在の値として出さない。
        snapshot = (bot_bridge.find_guild(guild_id) or {}) if bot_online else {}
        channel_names = {
            int(channel["id"]): str(channel.get("name") or channel["id"])
            for channel in snapshot.get("channels") or []
            if channel.get("id") is not None
        }
        role_names = {
            int(role["id"]): str(role.get("name") or role["id"])
            for role in snapshot.get("roles") or []
            if role.get("id") is not None
        }

        def channel_label(channel_id: Any) -> str:
            try:
                key = int(channel_id)
            except (TypeError, ValueError):
                return "—"
            name = channel_names.get(key)
            return f"#{name}" if name else f"ID {key}"

        def role_label(role_id: Any) -> str:
            try:
                key = int(role_id)
            except (TypeError, ValueError):
                return "—"
            name = role_names.get(key)
            return f"@{name}" if name else f"ID {key}"

        recent = [
            {
                **event,
                "kind_label": KIND_LABELS.get(event["kind"], event["kind"]),
                "channel_label": channel_label(event["channel_id"]) if event.get("channel_id") else "—",
            }
            for event in events
        ]
        return render(
            request,
            "antiraid.html",
            session=session,
            guild=guild,
            active="antiraid",
            settings=settings,
            lockdown=active_lockdown,
            recent=recent,
            allowed_bots=[{"id": bot_id, "label": f"ID {bot_id}"} for bot_id in settings.allowed_bot_ids],
            allowed_webhooks=[
                {"id": webhook_id, "label": f"ID {webhook_id}"} for webhook_id in settings.allowed_webhook_ids
            ],
            exempt_channels=[
                {"id": channel_id, "label": channel_label(channel_id)}
                for channel_id in settings.bot_guard_exempt_channel_ids
            ],
            log_channel_label=channel_label(settings.log_channel_id) if settings.log_channel_id else "未設定",
            bot_online=bot_online,
        )

    return router
