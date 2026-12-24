"""ロールパネル（Web）のルート。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, role_validation
from services import rolepanel as rolepanel_service
from services.revision import RevisionConflict
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _extra_role_options, _form_id_list, _snapshot_channel_map, _snapshot_role_map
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

    ROLE_PANEL_MODE_LABELS = {"single": "1 つだけ選べる", "multi": "複数選べる"}
    ROLE_PANEL_STYLE_LABELS = rolepanel_service.STYLE_LABELS

    ROLE_PANEL_LIST_LIMIT = 100

    def rolepanel_rows(
        snapshot: dict[str, Any] | None, panels: list[rolepanel_service.RolePanel]
    ) -> list[dict[str, Any]]:
        """一覧に出すパネルの表示用データ（ロール名・問題点を含む）を作る。"""
        role_map = _snapshot_role_map(snapshot)
        channel_map = _snapshot_channel_map(snapshot)
        rows: list[dict[str, Any]] = []
        for panel in panels:
            channel = channel_map.get(int(panel.channel_id))
            role_views: list[dict[str, Any]] = []
            problems: list[str] = []
            for role_id in panel.role_ids:
                role = role_map.get(int(role_id))
                # Bot のスナップショットが無いときは、ロール 1 つずつに同じ理由を並べない。
                problem = role_validation.grant_role_problem(snapshot, role_id) if snapshot else None
                role_views.append({"id": int(role_id), "name": role.get("name") if role else None, "problem": problem})
                if problem:
                    problems.append(problem)
            if snapshot is not None and channel is None:
                problems.append(
                    f"投稿先のチャンネル `{panel.channel_id}` が見つかりません（削除された可能性があります）。"
                    "投稿し直すには Bot の `/rolepanel repost` を使ってください。"
                )
            rows.append(
                {
                    "short_id": panel.short_id,
                    "message_id": panel.message_id,
                    "channel_id": panel.channel_id,
                    "channel_name": str(channel.get("name")) if channel else None,
                    "title": panel.title,
                    "description": panel.description,
                    "mode": panel.mode,
                    "mode_label": ROLE_PANEL_MODE_LABELS.get(panel.mode, panel.mode),
                    "style": panel.style,
                    "style_label": ROLE_PANEL_STYLE_LABELS.get(panel.style, panel.style),
                    "revision": panel.revision,
                    "role_ids": list(panel.role_ids),
                    "roles": role_views,
                    "role_count": len(panel.role_ids),
                    "updated_at": panel.updated_at,
                    "problems": problems,
                    "extra_roles": _extra_role_options(panel.role_ids, list(role_map.values())),
                }
            )
        return rows

    @router.get("/guilds/{guild_id}/rolepanel", response_class=HTMLResponse)
    async def rolepanel_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        panels = await rolepanel_service.list_panels(db(request), guild_id, limit=ROLE_PANEL_LIST_LIMIT)
        return render(
            request,
            "rolepanel.html",
            session=session,
            guild=guild,
            active="rolepanel",
            panels=rolepanel_rows(snapshot, panels),
            panel_count=len(panels),
            list_limit=ROLE_PANEL_LIST_LIMIT,
            roles=(snapshot or {}).get("roles") or [],
            bot_online=snapshot is not None,
            can_manage=role_validation.can_change_role_settings(guild, dev=session.dev),
            can_distribute=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            mode_labels=ROLE_PANEL_MODE_LABELS,
            style_labels=ROLE_PANEL_STYLE_LABELS,
            max_button_roles=rolepanel_service.MAX_BUTTON_ROLES,
            saved=request.query_params.get("saved"),
            deleted=request.query_params.get("deleted"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/rolepanel/{panel_id}")
    async def rolepanel_save(
        request: Request,
        guild_id: int,
        panel_id: int,
        session: Session = Depends(page_session),
    ):
        """パネルのタイトル・説明文・モード・配布ロールを Web から変更する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        # 本文を受け切って CSRF を確認したあとに、Discord の権限を問い合わせ直す。
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/rolepanel"
        not_found = f"{back}?error={quote('パネルが見つかりません（削除された可能性があります）。')}"
        panel = await rolepanel_service.get_panel_by_short_id(database, guild_id, panel_id)
        if panel is None:
            return _redirect(not_found)
        try:
            title = rolepanel_service.clean_title(str(form.get("title") or ""))
            description = rolepanel_service.clean_description(str(form.get("description") or ""))
            mode = rolepanel_service.validate_mode(str(form.get("mode") or panel.mode))
            style = rolepanel_service.validate_style(str(form.get("style") or panel.style))
            roles_submitted = form.get("roles_present") not in (None, "")
            new_role_ids = _form_id_list(form, "role_ids", field_name="ロール")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if roles_submitted and not new_role_ids:
            return _redirect(
                f"{back}?error={quote('ロールを 1 つ以上選んでください。パネル自体を消すには「パネルを削除」を使ってください。')}"
            )
        roles_changed = roles_submitted and not role_validation.ids_equal(new_role_ids, panel.role_ids)
        text_changed = (title, description, mode, style) != (panel.title, panel.description, panel.mode, panel.style)
        if not roles_changed and not text_changed:
            return _redirect(f"{back}?saved=unchanged")
        if text_changed and not role_validation.can_change_role_settings(guild, dev=session.dev):
            return _redirect(
                f"{back}?error={quote('パネルの編集には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}"
            )
        if roles_changed:
            if not role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
                return _redirect(
                    f"{back}?error={quote('配布するロールの変更は管理者（Administrator）だけが行えます。')}"
                )
            problems = role_validation.grant_role_problems(bot_bridge.find_guild(guild_id), new_role_ids)
            if problems:
                return _redirect(f"{back}?error={quote('ロールを変更できません: ' + ' / '.join(problems))}")
        if style == "button" and len(new_role_ids) > rolepanel_service.MAX_BUTTON_ROLES:
            return _redirect(
                f"{back}?error={quote(f'ボタン式のパネルに設定できるロールは {rolepanel_service.MAX_BUTTON_ROLES} 個までです。')}"
            )
        try:
            updated = await rolepanel_service.update_panel(
                database,
                panel.message_id,
                guild_id=guild_id,
                title=title,
                description=description,
                mode=mode,
                style=style,
                role_ids=new_role_ids if roles_changed else None,
                # 検証に使った一覧を渡し、読み取りから書き込みまでの同時編集（ロール変更を含む）を検知する。
                expect_role_ids=list(panel.role_ids),
                expect_revision=form.get("revision") if form.get("revision") not in (None, "") else panel.revision,
                audit={
                    "actor": session.name,
                    "action": "rolepanel.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "short_id": panel.short_id,
                        "message_id": panel.message_id,
                        "channel_id": panel.channel_id,
                        "before": {
                            "title": panel.title,
                            "description": panel.description,
                            "mode": panel.mode,
                            "style": panel.style,
                            "role_ids": list(panel.role_ids),
                        },
                        "changes": {
                            "title": title,
                            "description": description,
                            "mode": mode,
                            "style": style,
                            "role_ids": new_role_ids if roles_changed else list(panel.role_ids),
                        },
                    },
                },
            )
        except RevisionConflict as error:
            latest = await rolepanel_service.get_panel_by_short_id(database, guild_id, panel_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=str(latest.revision if latest is not None else panel.revision),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if updated is None:
            return _redirect(not_found)
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/rolepanel/{panel_id}/delete")
    async def rolepanel_delete(
        request: Request,
        guild_id: int,
        panel_id: int,
        session: Session = Depends(page_session),
    ):
        """パネルの登録を削除する（Discord 上のメッセージは消さない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/rolepanel"
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return _redirect(
                f"{back}?error={quote('パネルの削除には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}"
            )
        database = db(request)
        panel = await rolepanel_service.get_panel_by_short_id(database, guild_id, panel_id)
        if panel is None:
            return _redirect(f"{back}?error={quote('すでに削除されています（別の操作で消えた可能性があります）。')}")
        deleted = await rolepanel_service.delete_panel(
            database,
            panel.message_id,
            guild_id=guild_id,
            audit={
                "guild_id": guild_id,
                "actor": session.name,
                "action": "rolepanel.delete",
                "actor_id": session.user_id,
                "dev": session.dev,
                "detail": {
                    **audit_context(session, client_ip(request)),
                    "short_id": panel.short_id,
                    "message_id": panel.message_id,
                    "channel_id": panel.channel_id,
                    "title": panel.title,
                    "style": panel.style,
                    "role_ids": list(panel.role_ids),
                },
            },
        )
        if not deleted:
            return _redirect(f"{back}?error={quote('すでに削除されています（別の操作で消えた可能性があります）。')}")
        return _redirect(f"{back}?deleted=1")

    return router
