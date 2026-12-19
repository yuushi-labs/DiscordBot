"""荒らし対策の状況ページ（ロックダウン・Bot/Webhook 監視の許可リスト）。

Discord の `/panic`・`/antiraid`・`/antibot` と同じ情報を画面でも確認できるようにする。
**処置そのものは Discord のコマンドから行う**（誤操作を避けるため、この画面は読み取り専用）。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, bot_guard, guild_settings
from services import lockdown as lockdown_service
from web.auth import Session
from web.deps import WebDeps
from web.redirects import _redirect
from web.route_helpers import ADMIN_ONLY_ERROR, can_manage_server, record_module_change, run_bot_action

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
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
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
            panicked=request.query_params.get("panicked"),
            released=request.query_params.get("released"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/antiraid/panic")
    async def antiraid_panic(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """Web から緊急ロックダウンを開始する（状態を DB に保存し、監査ログに残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        if not bot_bridge.has_action_runner():
            return _redirect(
                f"/guilds/{guild_id}/antiraid?error={quote('Bot が起動していないため緊急ロックダウンを開始できません。')}"
            )
        # Bot が動いているときは、実際のチャンネル権限も止める（`/panic` と同じ処理）。
        result = await run_bot_action("antiraid.panic", {"guild_id": guild_id})
        if not result.get("ok"):
            reason = str(result.get("reason") or "緊急ロックダウンを開始できませんでした。")
            return _redirect(f"/guilds/{guild_id}/antiraid?error={quote(reason)}")
        locked = result.get("locked")
        total = result.get("total")
        changes = ["緊急ロックダウン: 解除済み → 実行中"]
        if isinstance(locked, int) and isinstance(total, int):
            changes.append(f"ロック対象: {locked}/{total} チャンネル")
        await record_module_change(
            database,
            guild_id,
            session,
            action="antiraid.panic",
            event_type="antiraid_panic",
            summary="Web から緊急ロックダウンを開始",
            changes=changes,
        )
        if isinstance(locked, int) and isinstance(total, int) and locked < total:
            warn = f"{locked}/{total} チャンネルのみロックしました。残りのチャンネルの権限を確認してください。"
            return _redirect(f"/guilds/{guild_id}/antiraid?panicked=1&error={quote(warn)}")
        return _redirect(f"/guilds/{guild_id}/antiraid?panicked=1")

    @router.post("/guilds/{guild_id}/antiraid/unpanic")
    async def antiraid_unpanic(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """Web から緊急ロックダウンを解除する（状態を DB に保存し、監査ログに残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        if bot_bridge.has_action_runner():
            result = await run_bot_action("antiraid.unpanic", {"guild_id": guild_id})
            if not result.get("ok"):
                if result.get("partial"):
                    await record_module_change(
                        database,
                        guild_id,
                        session,
                        action="antiraid.unpanic",
                        event_type="antiraid_panic",
                        summary="Web から緊急ロックダウンを一部解除",
                        changes=[
                            f"復元: {result.get('restored', 0)} 件 / 未復元: {result.get('remaining', 0)} 件",
                        ],
                    )
                reason = str(result.get("reason") or "緊急ロックダウンを解除できませんでした。")
                return _redirect(f"/guilds/{guild_id}/antiraid?error={quote(reason)}")
        else:
            async with lockdown_service.guild_lock(guild_id):
                active = await lockdown_service.get_active(database, guild_id)
                if active is None:
                    return _redirect(
                        f"/guilds/{guild_id}/antiraid?error={quote('緊急ロックダウンは実行されていません。')}"
                    )
                if active.previous:
                    return _redirect(
                        f"/guilds/{guild_id}/antiraid?error={quote('復元すべきチャンネル権限が残っているため、Bot を起動するか Discord で /panic off を実行してください。')}"
                    )
                await lockdown_service.finish(database, guild_id)
        await record_module_change(
            database,
            guild_id,
            session,
            action="antiraid.unpanic",
            event_type="antiraid_panic",
            summary="Web から緊急ロックダウンを解除",
            changes=["緊急ロックダウン: 実行中 → 解除済み"],
        )
        return _redirect(f"/guilds/{guild_id}/antiraid?released=1")

    return router
