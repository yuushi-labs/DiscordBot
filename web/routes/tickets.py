"""チケット（Web）のルート。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, guild_settings, role_validation
from services import tickets as ticket_service
from services.revision import RevisionConflict
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _extra_role_options, _form_id_list, _snapshot_channel_map, _snapshot_role_map, _to_int
from web.redirects import _redirect
from web.route_helpers import audit_context


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    client_ip = deps.client_ip
    render = deps.render

    TICKET_LIST_LIMIT = ticket_service.MAX_LISTED_PANELS

    def ticket_rows(snapshot: dict[str, Any] | None, panels: list[ticket_service.TicketPanel]) -> list[dict[str, Any]]:
        """一覧に出すチケットパネルの表示用データ（サポートロールの検証結果を含む）。"""
        role_map = _snapshot_role_map(snapshot)
        channel_map = _snapshot_channel_map(snapshot)
        rows: list[dict[str, Any]] = []
        for panel in panels:
            channel = channel_map.get(int(panel.channel_id))
            display_title, display_description = ticket_service.panel_text(panel)
            problems, warnings = ticket_service.support_role_problems_from_snapshot(snapshot, panel.support_role_ids)
            rows.append(
                {
                    "message_id": panel.message_id,
                    "channel_id": panel.channel_id,
                    "channel_name": str(channel.get("name")) if channel else None,
                    "channel_missing": snapshot is not None and channel is None,
                    "title": panel.title,
                    "description": panel.description,
                    "display_title": display_title,
                    "display_description": display_description,
                    "support_role_ids": list(panel.support_role_ids),
                    "support_roles": [
                        {
                            "id": int(role_id),
                            "name": role_map[int(role_id)].get("name") if int(role_id) in role_map else None,
                        }
                        for role_id in panel.support_role_ids
                    ],
                    "problems": problems,
                    "warnings": warnings,
                    "counter": panel.counter,
                    "extra_roles": _extra_role_options(panel.support_role_ids, list(role_map.values())),
                }
            )
        return rows

    @router.get("/guilds/{guild_id}/tickets", response_class=HTMLResponse)
    async def tickets_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id)
        current = await guild_settings.get_settings(database, guild_id)
        autoclose = await ticket_service.get_autoclose_settings(database, guild_id)
        panels = await ticket_service.list_panels(database, guild_id, limit=TICKET_LIST_LIMIT)
        channel_map = _snapshot_channel_map(snapshot)
        channels = (snapshot or {}).get("channels") or []
        current_channel = channel_map.get(int(current.log_channel_id)) if current.log_channel_id else None
        # 候補は「@everyone が閲覧できない」と確認できたチャンネルだけ。保存済みの値が
        # 候補に無い（公開に変わった・削除済み・確認できない）ときは、画面で選び直しを促す。
        log_channels = [
            channel
            for channel in channels
            if isinstance(channel, dict)
            and str(channel.get("type")) in role_validation.TEXT_CHANNEL_TYPES
            and channel.get("private") is True
        ]
        log_channel_selectable = bool(current.log_channel_id) and any(
            str(channel.get("id")) == str(current.log_channel_id) for channel in log_channels
        )
        return render(
            request,
            "tickets.html",
            session=session,
            guild=guild,
            active="tickets",
            panels=ticket_rows(snapshot, panels),
            panel_count=len(panels),
            list_limit=TICKET_LIST_LIMIT,
            roles=(snapshot or {}).get("roles") or [],
            bot_online=snapshot is not None,
            can_manage=role_validation.can_manage_tickets(guild, dev=session.dev),
            log_channel_id=current.log_channel_id,
            log_channel_name=str(current_channel.get("name")) if current_channel else None,
            log_channels=log_channels,
            log_channel_selectable=log_channel_selectable,
            open_count=await ticket_service.open_count(database, guild_id),
            claimed_count=await ticket_service.claimed_count(database, guild_id),
            support_role_limit=ticket_service.MAX_SUPPORT_ROLES,
            autoclose_enabled=autoclose.enabled,
            autoclose_inactivity_hours=autoclose.inactivity_hours,
            autoclose_grace_hours=autoclose.grace_hours,
            autoclose_revision=autoclose.revision,
            autoclose_min_hours=ticket_service.AUTOCLOSE_MIN_HOURS,
            autoclose_max_hours=ticket_service.AUTOCLOSE_MAX_HOURS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/tickets/log-channel")
    async def tickets_log_channel_save(
        request: Request,
        guild_id: int,
        session: Session = Depends(page_session),
    ):
        """チケットの会話ログの送信先（ギルド設定のログチャンネル）を変える。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/tickets"
        database = db(request)
        try:
            log_channel_id = _require_int(form.get("log_channel_id"), field_name="ログチャンネル")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        current = await guild_settings.get_settings(database, guild_id)
        if log_channel_id is not None:
            # Bot の `private_log_channel_problem()` と同じ規則（公開・確認不能は拒否）。
            problem = role_validation.private_log_channel_problem(bot_bridge.find_guild(guild_id), log_channel_id)
            if problem:
                return _redirect(f"{back}?error={quote(problem)}")
        try:
            await guild_settings.update_settings(
                database,
                guild_id,
                log_channel_id=log_channel_id,
                # 検証した基準の値を渡し、書き込みまでに別の保存が直していたら書かない。
                log_channel_checked_against=current.log_channel_id,
                audit={
                    "actor": session.name,
                    "action": "ticket.log_channel",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {"log_channel_id": current.log_channel_id},
                        "changes": {"log_channel_id": log_channel_id},
                    },
                },
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        return _redirect(f"{back}?saved=log_channel")

    @router.post("/guilds/{guild_id}/tickets/autoclose")
    async def tickets_autoclose_save(
        request: Request,
        guild_id: int,
        session: Session = Depends(page_session),
    ):
        """チケットの自動クローズ設定（ON/OFF・無反応時間・猶予時間）を Web から変更する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tickets"
        if not role_validation.can_manage_tickets(guild, dev=session.dev):
            return _redirect(
                f"{back}?error={quote('チケットの自動クローズ設定には管理者（Administrator）または「チャンネルを管理」権限が必要です。')}"
            )
        current = await ticket_service.get_autoclose_settings(database, guild_id)
        try:
            enabled = form.get("enabled") not in (None, "")
            inactivity_hours = ticket_service.parse_autoclose_hours(
                form.get("inactivity_hours"), default=current.inactivity_hours, label="無反応とみなす時間"
            )
            grace_hours = ticket_service.parse_autoclose_hours(
                form.get("grace_hours"), default=current.grace_hours, label="猶予時間"
            )
            # revision は必須（省略・不正な値で楽観ロックを迂回できないようにする）。
            revision_text = str(form.get("revision") or "").strip()
            if not revision_text.isdecimal():
                raise ValueError("画面の情報が古い可能性があります。ページを再読み込みしてから保存してください。")
            expect_revision = int(revision_text)
        except (TypeError, ValueError) as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if (
            enabled == current.enabled
            and inactivity_hours == current.inactivity_hours
            and grace_hours == current.grace_hours
        ):
            return _redirect(f"{back}?saved=unchanged")
        try:
            await ticket_service.update_autoclose_settings(
                database,
                guild_id,
                enabled=enabled,
                inactivity_hours=inactivity_hours,
                grace_hours=grace_hours,
                expect_revision=expect_revision,
                updated_by=_to_int(session.user_id),
                audit={
                    "actor": session.name,
                    "action": "ticket.autoclose",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "source": "web",
                    },
                },
            )
        except RevisionConflict as error:
            latest = await ticket_service.get_autoclose_settings(database, guild_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=str(latest.revision),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        return _redirect(f"{back}?saved=autoclose")

    @router.post("/guilds/{guild_id}/tickets/{message_id}")
    async def tickets_panel_save(
        request: Request,
        guild_id: int,
        message_id: int,
        session: Session = Depends(page_session),
    ):
        """チケットパネルのタイトル・説明文・サポートロールを Web から変更する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tickets"
        if not role_validation.can_manage_tickets(guild, dev=session.dev):
            return _redirect(
                f"{back}?error={quote('チケットパネルの編集には管理者（Administrator）または「チャンネルを管理」権限が必要です。')}"
            )
        panel = await ticket_service.get_panel(database, message_id)
        if panel is None or panel.guild_id != int(guild_id):
            return _redirect(f"{back}?error={quote('チケットパネルが見つかりません（削除された可能性があります）。')}")
        try:
            original_title = ticket_service.clean_title(panel.title)
            original_description = ticket_service.clean_description(panel.description)
            title = ticket_service.clean_title(str(form.get("title") or ""))
            description = ticket_service.clean_description(str(form.get("description") or ""))
            roles_submitted = form.get("roles_present") not in (None, "")
            new_role_ids = _form_id_list(form, "support_role_ids", field_name="サポートロール")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        support_changed = roles_submitted and not role_validation.ids_equal(new_role_ids, panel.support_role_ids)
        if support_changed:
            problems, _warnings = ticket_service.support_role_problems_from_snapshot(
                bot_bridge.find_guild(guild_id), new_role_ids
            )
            if problems:
                return _redirect(f"{back}?error={quote('サポートロールを変更できません: ' + ' / '.join(problems))}")
        title_value = None if title == original_title else title
        description_value = None if description == original_description else description
        if title_value is None and description_value is None and not support_changed:
            return _redirect(f"{back}?saved=unchanged")
        try:
            updated = await ticket_service.update_panel(
                database,
                panel.message_id,
                guild_id=guild_id,
                title=title_value,
                description=description_value,
                support_role_ids=new_role_ids if support_changed else None,
                # 検証に使った一覧を渡し、書き込みまでの同時編集を検知する。
                expect_support_role_ids=list(panel.support_role_ids),
                audit={
                    "actor": session.name,
                    "action": "ticket.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "message_id": panel.message_id,
                        "channel_id": panel.channel_id,
                        "before": {
                            "title": panel.title,
                            "description": panel.description,
                            "support_role_ids": list(panel.support_role_ids),
                        },
                        "changes": {
                            key: value
                            for key, value in (
                                ("title", title_value),
                                ("description", description_value),
                                ("support_role_ids", new_role_ids if support_changed else None),
                            )
                            if value is not None
                        },
                    },
                },
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if updated is None:
            return _redirect(f"{back}?error={quote('チケットパネルが見つかりません（削除された可能性があります）。')}")
        return _redirect(f"{back}?saved=panel")

    return router
