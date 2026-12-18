"""抽選（giveaway）のルート。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, duration
from services import giveaway as giveaway_service
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _channel_label, _snapshot_channel_map, _snapshot_role_map, _to_int, text_channels
from web.redirects import _redirect
from web.route_helpers import ADMIN_ONLY_ERROR, can_manage_server, record_module_change, run_bot_action


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/giveaway", response_class=HTMLResponse)
    async def giveaway_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """抽選（`/giveaway`）の一覧・開始・締切・再抽選。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id)
        channel_map = _snapshot_channel_map(snapshot)
        rows = await giveaway_service.list_recent(database, guild_id, limit=25)
        items: list[dict[str, Any]] = []
        role_map = _snapshot_role_map(snapshot)
        for giveaway in rows:
            entry = channel_map.get(int(giveaway.channel_id)) or {}
            role = role_map.get(giveaway.required_role_id or 0)
            items.append(
                {
                    "message_id": giveaway.message_id,
                    "channel_id": giveaway.channel_id,
                    "channel_label": _channel_label(entry) if entry else f"`{giveaway.channel_id}`",
                    "prize": giveaway.prize,
                    "winners": giveaway.winners,
                    "entries": await giveaway_service.entry_count(database, giveaway.message_id),
                    "ended": giveaway.ended,
                    "ends_at": giveaway.ends_at,
                    "winner_ids": giveaway.winner_ids,
                    "required_role_id": giveaway.required_role_id,
                    "required_role_name": str(role.get("name")) if role else None,
                }
            )
        roles = [
            role
            for role in (snapshot or {}).get("roles") or []
            if not role.get("is_default") and not role.get("managed")
        ]
        return render(
            request,
            "giveaway.html",
            session=session,
            guild=guild,
            active="giveaway",
            can_manage=can_manage_server(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            giveaways=items,
            channels=[channel for channel in text_channels(guild_id) if channel.get("bot_can_send") is True],
            roles=roles,
            max_winners=giveaway_service.MAX_WINNERS,
            saved=request.query_params.get("saved"),
            warning=request.query_params.get("warning"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/giveaway")
    async def giveaway_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """抽選を開始する（`/giveaway start` と同じ検証・投稿を Bot 側で行う）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        try:
            prize = giveaway_service.clean_prize(str(form.get("prize") or ""))
            winner_input = _require_int(form.get("winners"), field_name="当選人数")
            winners = giveaway_service.clean_winners(winner_input if winner_input is not None else 1)
            seconds = duration.parse_duration(str(form.get("when") or ""))
            channel_id = _require_int(form.get("channel_id"), field_name="投稿先")
            required_role_id = _require_int(form.get("required_role_id"), field_name="参加条件のロール")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if channel_id is None:
            return _redirect(f"{back}?error={quote('投稿先のチャンネルを選んでください。')}")
        result = await run_bot_action(
            "giveaway.create",
            {
                "guild_id": guild_id,
                "channel_id": channel_id,
                "prize": prize,
                "winners": winners,
                "seconds": seconds,
                "required_role_id": required_role_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return _redirect(f"{back}?error={quote(str(result.get('reason') or '抽選を開始できませんでした。'))}")
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.create",
            event_type="giveaway_admin_action",
            summary=f"抽選を開始: {prize}",
            target_id=result.get("message_id"),
            changes=[f"抽選を開始: {prize} / 当選 {winners} 人"],
            audit_event=False,
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/giveaway/{message_id}/edit")
    async def giveaway_edit(request: Request, guild_id: int, message_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        try:
            prize = str(form.get("prize") or "").strip() or None
            winner_value = str(form.get("winners") or "").strip()
            winners = _require_int(winner_value, field_name="当選人数") if winner_value else None
            extend_value = str(form.get("extend") or "").strip()
            extend_minutes = _require_int(extend_value, field_name="延長する分数") if extend_value else None
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if prize is None and winners is None and extend_minutes is None:
            return _redirect(f"{back}?error={quote('景品・当選人数・延長分数のどれかを指定してください。')}")
        result = await run_bot_action(
            "giveaway.edit",
            {
                "guild_id": guild_id,
                "message_id": message_id,
                "prize": prize,
                "winners": winners,
                "extend_seconds": extend_minutes * 60 if extend_minutes is not None else None,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return _redirect(f"{back}?error={quote(str(result.get('reason') or '抽選を変更できませんでした。'))}")
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.edit",
            event_type="giveaway_admin_action",
            summary=f"抽選を変更: {result.get('prize')}",
            target_id=message_id,
            changes=[f"抽選を変更: {result.get('prize')} / 当選 {result.get('winners')} 人"],
            audit_event=False,
        )
        if result.get("applied") is False:
            return _redirect(
                f"{back}?warning={quote('設定は保存しましたが、Discord の抽選メッセージを更新できませんでした。Bot の権限とチャンネルを確認してください。')}"
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/giveaway/{message_id}/end")
    async def giveaway_end(request: Request, guild_id: int, message_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        result = await run_bot_action(
            "giveaway.end",
            {
                "guild_id": guild_id,
                "message_id": message_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return _redirect(f"{back}?error={quote(str(result.get('reason') or '抽選を締め切れませんでした。'))}")
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.end",
            event_type="giveaway_admin_action",
            summary=f"抽選を締め切り: 当選 {result.get('won', 0)} 人",
            target_id=message_id,
            changes=[f"抽選を締め切り: 当選 {result.get('won', 0)} 人"],
            audit_event=False,
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/giveaway/{message_id}/reroll")
    async def giveaway_reroll(
        request: Request, guild_id: int, message_id: int, session: Session = Depends(page_session)
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/giveaway"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        result = await run_bot_action(
            "giveaway.reroll",
            {
                "guild_id": guild_id,
                "message_id": message_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return _redirect(f"{back}?error={quote(str(result.get('reason') or '再抽選できませんでした。'))}")
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="giveaway.reroll",
            event_type="giveaway_admin_action",
            summary=f"抽選を再抽選: 当選 {result.get('won', 0)} 人",
            target_id=message_id,
            changes=[f"抽選を再抽選: 当選 {result.get('won', 0)} 人"],
            audit_event=False,
        )
        if result.get("notified") is False:
            return _redirect(
                f"{back}?warning={quote('再抽選は保存しましたが、結果をチャンネルへ投稿できませんでした（当選者への DM は試行済みです）。')}"
            )
        return _redirect(f"{back}?saved=1")

    return router
