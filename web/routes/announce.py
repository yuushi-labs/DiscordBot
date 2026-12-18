"""定期アナウンス（announce）のルート。"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import announce as announce_service
from services import bot_bridge
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    ANNOUNCE_LABELS,
    _change_lines,
    _channel_label,
    _snapshot_channel_map,
    _to_int,
    require_text_channel,
    text_channels,
)
from web.redirects import _redirect
from web.route_helpers import (
    ADMIN_ONLY_ERROR,
    announce_when_from_form,
    can_manage_server,
    check_channel_live,
    record_module_change,
    run_bot_action,
)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/announce", response_class=HTMLResponse)
    async def announce_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """定期アナウンス（`/announce`）の一覧・作成・編集・ON/OFF・削除・テスト送信。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id)
        channel_map = _snapshot_channel_map(snapshot)
        items = await announce_service.list_all(database, guild_id)
        zones = list(announce_service.COMMON_TIMEZONES)
        for item in items:
            if item.timezone not in zones:
                zones.append(item.timezone)
        return render(
            request,
            "announce.html",
            session=session,
            guild=guild,
            active="announce",
            can_manage=can_manage_server(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            announcements=[
                {
                    "id": item.id,
                    "name": item.name,
                    "channel_id": item.channel_id,
                    "channel_label": _channel_label(channel_map[item.channel_id])
                    if item.channel_id in channel_map
                    else f"`{item.channel_id}`",
                    "schedule": item.schedule,
                    "schedule_label": item.parsed_schedule.label,
                    "kind": item.parsed_schedule.kind,
                    "weekday": item.parsed_schedule.weekday if item.parsed_schedule.weekday is not None else "",
                    "time": f"{item.parsed_schedule.hour:02d}:{item.parsed_schedule.minute:02d}",
                    "timezone": item.timezone,
                    "title": item.title,
                    "content": item.content,
                    "enabled": item.enabled,
                    "revision": item.revision,
                    "next_run_at": item.next_run_at,
                    "last_sent_at": item.last_sent_at,
                    "sent_count": item.sent_count,
                    "last_error": item.last_error,
                }
                for item in items
            ],
            channels=[channel for channel in text_channels(guild_id) if channel.get("bot_can_send") is True],
            timezones=zones,
            weekdays=announce_service.WEEKDAYS,
            weekday_labels=announce_service.WEEKDAY_LABELS,
            max_name=announce_service.MAX_NAME,
            max_title=announce_service.MAX_TITLE,
            max_content=announce_service.MAX_CONTENT,
            max_announcements=announce_service.MAX_ANNOUNCEMENTS_PER_GUILD,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/announce")
    async def announce_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """定期アナウンスを作成する（作成しただけでは OFF。`/announce add` と同じ）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        try:
            channel_id = _require_int(form.get("channel_id"), field_name="投稿先")
            if channel_id is None:
                raise ValueError("投稿先のチャンネルを選んでください。")
            require_text_channel(guild_id, channel_id, label="投稿先")
            item = await announce_service.create(
                database,
                guild_id=guild_id,
                name=str(form.get("name") or ""),
                channel_id=channel_id,
                when=announce_when_from_form(form),
                content=str(form.get("content") or ""),
                title=str(form.get("title") or ""),
                timezone=str(form.get("timezone") or announce_service.DEFAULT_TIMEZONE),
                enabled=False,
                created_by=_to_int(session.user_id),
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="announce.create",
            event_type="announce_admin_action",
            summary=f"定期アナウンスを作成: {item.name}",
            target_id=item.id,
            changes=[f"作成: {item.name} / {item.parsed_schedule.label}（{item.timezone}）"],
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/announce/{announcement_id}")
    async def announce_save(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスの内容を保存する（`/announce edit` と同じ検証）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        current = await announce_service.get(database, guild_id, announcement_id)
        if current is None:
            return _redirect(f"{back}?error={quote('アナウンスが見つかりません（削除された可能性があります）。')}")
        try:
            channel_id = _require_int(form.get("channel_id"), field_name="投稿先")
            if channel_id is None:
                raise ValueError("投稿先のチャンネルを選んでください。")
            if channel_id != current.channel_id or current.enabled:
                # ON のまま投稿先を消さないよう、保存の直前に現在の状態でも確かめる。
                checked, problem = await check_channel_live("channel.check_send", guild_id, channel_id)
                if checked:
                    if problem is not None:
                        raise ValueError(problem)
                else:
                    require_text_channel(guild_id, channel_id, label="投稿先")
            item, changes = await announce_service.update(
                database,
                guild_id,
                announcement_id,
                name=str(form.get("name") or ""),
                channel_id=channel_id,
                when=announce_when_from_form(form),
                content=str(form.get("content") or ""),
                title=str(form.get("title") or ""),
                timezone=str(form.get("timezone") or announce_service.DEFAULT_TIMEZONE),
                updated_by=_to_int(session.user_id),
                # 画面を開いたときの設定の世代。別の管理者が先に保存していたら上書きしない。
                expected_revision=_to_int(form.get("revision")),
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="announce.update",
                event_type="announce_admin_action",
                summary=f"定期アナウンスを変更: {item.name}",
                target_id=item.id,
                changes=_change_lines(
                    ANNOUNCE_LABELS,
                    changes,
                    describe=lambda key, before, after: (
                        f"投稿先: <#{before}> → <#{after}>"
                        if key == "channel_id"
                        else (
                            f"本文を変更（{len(str(before or ''))} → {len(str(after or ''))} 文字）"
                            if key == "content"
                            else None
                        )
                    ),
                ),
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/announce/{announcement_id}/toggle")
    async def announce_toggle(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスの ON/OFF（`/announce toggle` と同じ。ON の前に投稿先を再確認）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        current = await announce_service.get(database, guild_id, announcement_id)
        if current is None:
            return _redirect(f"{back}?error={quote('アナウンスが見つかりません（削除された可能性があります）。')}")
        requested = str(form.get("state") or "").strip().lower()
        if requested not in {"on", "off"}:
            return _redirect(
                f"{back}?error={quote('画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。')}"
            )
        target = requested == "on"
        if target == current.enabled:
            return _redirect(
                f"{back}?error={quote('すでに ' + ('ON' if current.enabled else 'OFF') + ' です（ほかの操作で変更された可能性があります）。画面を再読み込みしてください。')}"
            )
        if target:
            checked, problem = await check_channel_live("channel.check_send", guild_id, current.channel_id)
            if checked:
                if problem is not None:
                    return _redirect(f"{back}?error={quote(problem)}")
            else:
                try:
                    require_text_channel(guild_id, current.channel_id, label="投稿先")
                except ValueError as error:
                    return _redirect(f"{back}?error={quote(str(error))}")
        try:
            item, _changes = await announce_service.update(
                database,
                guild_id,
                announcement_id,
                enabled=target,
                updated_by=_to_int(session.user_id),
                # 画面の世代（無ければ、いま読んだ世代）。ON にする投稿先を確かめてから
                # 保存するまでの間に変更されていたら保存しない。
                expected_revision=_to_int(form.get("revision")) or current.revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="announce.toggle",
            event_type="announce_admin_action",
            summary=f"定期アナウンスを {'ON' if item.enabled else 'OFF'}: {item.name}",
            target_id=item.id,
            changes=[f"状態: {'ON' if current.enabled else 'OFF'} → {'ON' if item.enabled else 'OFF'}"],
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/announce/{announcement_id}/delete")
    async def announce_delete(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスを削除する（投稿済みのメッセージは残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        current = await announce_service.get(database, guild_id, announcement_id)
        if current is None:
            return _redirect(f"{back}?error={quote('アナウンスが見つかりません（削除された可能性があります）。')}")
        removed = await announce_service.delete(database, guild_id, announcement_id)
        if not removed:
            return _redirect(
                f"{back}?error={quote('削除できませんでした（ほかの操作で削除された可能性があります）。')}"
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="announce.delete",
            event_type="announce_admin_action",
            summary=f"定期アナウンスを削除: {current.name}",
            target_id=announcement_id,
            changes=[f"削除: {current.name}"],
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/announce/{announcement_id}/test")
    async def announce_test(
        request: Request, guild_id: int, announcement_id: int, session: Session = Depends(page_session)
    ):
        """定期アナウンスを今すぐ 1 回投稿する（予定の回は消費しない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/announce"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        result = await run_bot_action(
            "announce.test",
            {
                "guild_id": guild_id,
                "announcement_id": announcement_id,
                "actor_id": _to_int(session.user_id),
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            return _redirect(f"{back}?error={quote(str(result.get('reason') or '送信できませんでした。'))}")
        await record_module_change(
            db(request),
            guild_id,
            session,
            action="announce.test",
            event_type="announce_admin_action",
            summary="定期アナウンスを今すぐ送信",
            target_id=announcement_id,
            changes=["テスト送信"],
            audit_event=False,
        )
        return _redirect(f"{back}?saved=1")

    return router
