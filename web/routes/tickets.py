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
from web.route_helpers import audit_context, record_module_change, run_bot_action


def _submitted_form_questions(form: Any) -> list[dict[str, object]]:
    """事前フォームの編集フォームから、質問文が入力された枠だけを順に取り出す。"""
    questions: list[dict[str, object]] = []
    for index in range(1, ticket_service.MAX_FORM_QUESTIONS + 1):
        label = str(form.get(f"form_label_{index}") or "").strip()
        if not label:
            # 質問文が空の枠は「質問なし」として詰める（5 枠のうち使った分だけ保存）。
            continue
        questions.append(
            {
                "label": label,
                "style": str(form.get(f"form_style_{index}") or "short"),
                "required": form.get(f"form_required_{index}") not in (None, ""),
                "max_length": form.get(f"form_max_length_{index}"),
                "placeholder": str(form.get(f"form_placeholder_{index}") or ""),
            }
        )
    return questions


def _submitted_form_draft(form: Any) -> list[dict[str, object] | None]:
    """バリデーション失敗時に送信値を保持して画面へ戻すための、枠ごとの入力（空の枠は None）。"""
    slots: list[dict[str, object] | None] = []
    for index in range(1, ticket_service.MAX_FORM_QUESTIONS + 1):
        label = str(form.get(f"form_label_{index}") or "").strip()
        if not label:
            slots.append(None)
            continue
        raw_max = str(form.get(f"form_max_length_{index}") or "").strip()
        try:
            max_length = int(raw_max) if raw_max else ticket_service.FORM_MAX_LENGTH_DEFAULT["short"]
        except ValueError:
            max_length = ticket_service.FORM_MAX_LENGTH_DEFAULT["short"]
        slots.append(
            {
                "label": label,
                "style": str(form.get(f"form_style_{index}") or "short"),
                "required": form.get(f"form_required_{index}") not in (None, ""),
                "max_length": max_length,
                "placeholder": str(form.get(f"form_placeholder_{index}") or ""),
            }
        )
    return slots


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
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
                    "form_questions": list(panel.form_questions),
                    "revision": panel.revision,
                }
            )
        return rows

    def open_ticket_rows(
        snapshot: dict[str, Any] | None, open_tickets: list[ticket_service.Ticket]
    ) -> list[dict[str, Any]]:
        """Web からの返信に出す対応中チケットの表示用データ。"""
        channel_map = _snapshot_channel_map(snapshot)
        rows: list[dict[str, Any]] = []
        for ticket in open_tickets:
            channel = channel_map.get(int(ticket.channel_id))
            rows.append(
                {
                    "id": ticket.id,
                    "channel_id": ticket.channel_id,
                    "channel_name": str(channel.get("name")) if channel else None,
                    "user_id": ticket.user_id,
                    "claimed_by": ticket.claimed_by,
                    "created_at": ticket.created_at,
                    "last_activity_at": ticket.last_activity_at,
                }
            )
        return rows

    @router.get("/guilds/{guild_id}/tickets", response_class=HTMLResponse)
    async def tickets_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        return await render_tickets_page(request, guild_id, session)

    async def render_tickets_page(
        request: Request,
        guild_id: int,
        session: Session,
        *,
        error: str | None = None,
        draft_form_questions: dict[int, list[dict[str, object] | None]] | None = None,
    ) -> HTMLResponse:
        """チケット画面を描画する（入力保持の差し戻し表示にも使う）。

        非公開チケットの一覧を出す管理者判定に使う権限は、キャッシュ（最大 60 秒）ではなく
        毎回 Discord に問い合わせた最新のものを使う（読み取りでも剥奪を反映する）。
        """
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id)
        current = await guild_settings.get_settings(database, guild_id)
        autoclose = await ticket_service.get_autoclose_settings(database, guild_id)
        web_reply = await ticket_service.get_web_reply_settings(database, guild_id)
        open_tickets_all = await ticket_service.list_open_tickets(database, guild_id)
        # 対応中チケットは非公開チャンネルの情報。実行者がそのチャンネルを閲覧できるものだけを出す。
        # 管理者（Administrator）は Discord の全チャンネルを見られるためそのまま表示し、
        # それ以外は Bot に実効権限を確かめてもらう（Bot 未起動・確認不能なら安全側で隠す）。
        open_tickets: list[ticket_service.Ticket] = open_tickets_all
        open_tickets_unverifiable = False
        if open_tickets_all:
            is_admin = session.dev or bool(role_validation.guild_permissions(guild) & role_validation.ADMINISTRATOR)
            if is_admin:
                open_tickets = open_tickets_all
            elif bot_bridge.has_action_runner():
                visibility = await run_bot_action(
                    "ticket.visible_channels",
                    {
                        "guild_id": int(guild_id),
                        "actor_id": session.user_id,
                        "channel_ids": [ticket.channel_id for ticket in open_tickets_all],
                    },
                )
                if visibility.get("ok"):
                    allowed_channels: set[int] = set()
                    raw_visible = visibility.get("visible")
                    if isinstance(raw_visible, list):
                        for raw in raw_visible:
                            try:
                                allowed_channels.add(int(raw))
                            except (TypeError, ValueError):
                                continue
                    open_tickets = [ticket for ticket in open_tickets_all if int(ticket.channel_id) in allowed_channels]
                else:
                    open_tickets = []
                    open_tickets_unverifiable = True
            else:
                open_tickets = []
                open_tickets_unverifiable = True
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
        rows = ticket_rows(snapshot, panels)
        if draft_form_questions:
            for row in rows:
                draft = draft_form_questions.get(int(row["message_id"]))
                if draft is not None:
                    row["draft_form_questions"] = draft
        return render(
            request,
            "tickets.html",
            session=session,
            guild=guild,
            active="tickets",
            panels=rows,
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
            web_reply_enabled=web_reply.enabled,
            web_reply_revision=web_reply.revision,
            open_tickets=open_ticket_rows(snapshot, open_tickets),
            open_tickets_unverifiable=open_tickets_unverifiable,
            open_ticket_limit=ticket_service.MAX_LISTED_OPEN_TICKETS,
            web_reply_max_length=ticket_service.WEB_REPLY_MAX_LENGTH,
            max_form_questions=ticket_service.MAX_FORM_QUESTIONS,
            form_label_max=ticket_service.MAX_FORM_LABEL,
            form_placeholder_max=ticket_service.MAX_FORM_PLACEHOLDER,
            form_short_max=ticket_service.FORM_MAX_LENGTH_LIMIT["short"],
            form_paragraph_max=ticket_service.FORM_MAX_LENGTH_LIMIT["paragraph"],
            saved=request.query_params.get("saved"),
            error=error if error is not None else request.query_params.get("error"),
            warning=request.query_params.get("warning"),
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

    @router.post("/guilds/{guild_id}/tickets/web-reply")
    async def tickets_web_reply_save(
        request: Request,
        guild_id: int,
        session: Session = Depends(page_session),
    ):
        """Web ダッシュボードからの返信（opt-in・既定 OFF）の ON/OFF を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tickets"
        if not role_validation.can_manage_tickets(guild, dev=session.dev):
            return _redirect(
                f"{back}?error={quote('Web からの返信の設定には管理者（Administrator）または「チャンネルを管理」権限が必要です。')}"
            )
        current = await ticket_service.get_web_reply_settings(database, guild_id)
        try:
            enabled = form.get("enabled") not in (None, "")
            revision_text = str(form.get("revision") or "").strip()
            if not revision_text.isdecimal():
                raise ValueError("画面の情報が古い可能性があります。ページを再読み込みしてから保存してください。")
            expect_revision = int(revision_text)
        except (TypeError, ValueError) as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if enabled == current.enabled:
            return _redirect(f"{back}?saved=unchanged")
        try:
            await ticket_service.update_web_reply_settings(
                database,
                guild_id,
                enabled=enabled,
                expect_revision=expect_revision,
                updated_by=_to_int(session.user_id),
                audit={
                    "actor": session.name,
                    "action": "ticket.web_reply_settings",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "source": "web",
                    },
                },
            )
        except RevisionConflict as error:
            latest = await ticket_service.get_web_reply_settings(database, guild_id)
            deps.set_conflict_retry(request, payload, revision=str(latest.revision), message=str(error))
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        return _redirect(f"{back}?saved=web_reply")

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
        # 画面が revision を送っていれば楽観ロックに使う（旧クライアントの送信は従来どおり）。
        revision_text = str(form.get("revision") or "").strip()
        expect_revision: int | None = None
        if revision_text:
            if not revision_text.isdecimal():
                return _redirect(
                    f"{back}?error={quote('画面の情報が古い可能性があります。ページを再読み込みしてから保存してください。')}"
                )
            expect_revision = int(revision_text)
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
                expect_revision=expect_revision,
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
        except RevisionConflict as error:
            latest = await ticket_service.get_panel(database, panel.message_id)
            if latest is not None:
                deps.set_conflict_retry(request, payload, revision=str(latest.revision), message=str(error))
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if updated is None:
            return _redirect(f"{back}?error={quote('チケットパネルが見つかりません（削除された可能性があります）。')}")
        return _redirect(f"{back}?saved=panel")

    @router.post("/guilds/{guild_id}/tickets/{message_id}/form")
    async def tickets_panel_form_save(
        request: Request,
        guild_id: int,
        message_id: int,
        session: Session = Depends(page_session),
    ):
        """チケットパネルの事前フォーム（作成前の質問）を Web から保存する。"""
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
        revision_text = str(form.get("revision") or "").strip()
        if not revision_text.isdecimal():
            return _redirect(
                f"{back}?error={quote('画面の情報が古い可能性があります。ページを再読み込みしてから保存してください。')}"
            )
        raw_questions = _submitted_form_questions(form)
        draft_questions = _submitted_form_draft(form)
        try:
            questions = ticket_service.clean_form_questions(raw_questions)
            updated = await ticket_service.update_panel(
                database,
                panel.message_id,
                guild_id=guild_id,
                form_questions=questions,
                expect_revision=int(revision_text),
                audit={
                    "actor": session.name,
                    "action": "ticket.form",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "message_id": panel.message_id,
                        "channel_id": panel.channel_id,
                        "question_count": len(questions),
                        "before": {"question_count": len(panel.form_questions)},
                        "changes": {"question_count": len(questions)},
                    },
                },
            )
        except RevisionConflict as error:
            latest = await ticket_service.get_panel(database, panel.message_id)
            if latest is not None:
                deps.set_conflict_retry(request, payload, revision=str(latest.revision), message=str(error))
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            # 検証エラーでも、送信した 5 枠の入力をフォームに残したまま画面へ戻す。
            response = await render_tickets_page(
                request,
                guild_id,
                session,
                error=str(error),
                draft_form_questions={panel.message_id: draft_questions},
            )
            response.status_code = 400
            return response
        if updated is None:
            return _redirect(f"{back}?error={quote('チケットパネルが見つかりません（削除された可能性があります）。')}")
        return _redirect(f"{back}?saved=form#panel-{panel.message_id}")

    @router.post("/guilds/{guild_id}/tickets/{ticket_id}/reply")
    async def tickets_reply(
        request: Request,
        guild_id: int,
        ticket_id: int,
        session: Session = Depends(page_session),
    ):
        """対応中のチケットへ、Web ダッシュボードからスタッフとして返信する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tickets"
        anchor = f"#ticket-{ticket_id}"
        # チケットのスタッフ（「チャンネルを管理」）またはサーバー管理者。「サーバーを管理」も許可するが、
        # 個々の非公開チケットチャンネルを閲覧できるかは Bot 側（`Tickets.web_reply`）が送信直前に
        # Discord の実効権限で確かめる（閲覧できないチャンネルへは書き込めない）。
        if not (
            role_validation.can_manage_tickets(guild, dev=session.dev)
            or role_validation.can_manage_guild(guild, dev=session.dev)
        ):
            return _redirect(
                f"{back}?error={quote('チケットへの返信には管理者（Administrator）・「サーバーを管理」または「チャンネルを管理」権限が必要です。')}{anchor}"
            )
        settings = await ticket_service.get_web_reply_settings(database, guild_id)
        if not settings.enabled:
            return _redirect(
                f"{back}?error={quote('Web からの返信は無効になっています。先に「Web からの返信」を有効にしてください。')}{anchor}"
            )
        ticket = await ticket_service.get_ticket_by_id(database, ticket_id)
        if ticket is None or ticket.guild_id != int(guild_id):
            return _redirect(f"{back}?error={quote('チケットが見つかりません。')}")
        if ticket.status != "open":
            return _redirect(f"{back}?error={quote('このチケットはすでに閉じています。')}{anchor}")
        try:
            body = ticket_service.clean_web_reply_body(form.get("body"))
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}{anchor}")
        if deps.rate_limited(
            "ticket_reply",
            f"{guild_id}:{session.user_id}",
            limit=ticket_service.WEB_REPLY_MAX_PER_WINDOW,
            window=int(ticket_service.WEB_REPLY_WINDOW_SECONDS),
        ):
            return _redirect(
                f"{back}?error={quote('返信が続いています。少し待ってから、もう一度送信してください。')}{anchor}"
            )
        if not bot_bridge.has_action_runner():
            return _redirect(
                f"{back}?error={quote('Bot が起動していないため、チケットへ返信できません。Bot を起動してから、もう一度お試しください。')}{anchor}"
            )
        result = await run_bot_action(
            "ticket.web_reply",
            {
                "guild_id": int(guild_id),
                "ticket_id": ticket.id,
                "body": body,
                "actor_id": session.user_id,
                "actor_name": session.name,
            },
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "返信を送信できませんでした。")
            return _redirect(f"{back}?error={quote(reason)}{anchor}")
        warning = str(result.get("warning") or "")
        activity_note = "・最終活動時刻の更新に失敗" if warning else ""
        # 監査ログには本文そのものは残さず、チケット・長さ・メッセージ ID などのメタデータだけを残す。
        await record_module_change(
            database,
            guild_id,
            session,
            action="ticket.web_reply",
            event_type="ticket_web_reply",
            changes=[
                f"チケット #{ticket.id} に Web から返信しました（{len(body)} 文字・メッセージ ID `{result.get('message_id')}`）"
                f"{activity_note}"
            ],
            summary="チケットへの Web 返信",
            target_id=ticket.id,
            audit_changes=[f"チケット #{ticket.id} に Web から返信しました（{len(body)} 文字）{activity_note}"],
        )
        if warning:
            return _redirect(f"{back}?saved=reply&ticket={ticket.id}&warning={quote(warning)}{anchor}")
        return _redirect(f"{back}?saved=reply&ticket={ticket.id}{anchor}")

    return router
