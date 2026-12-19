"""初期セットアップ（`/setup`）を Web から完了するための画面と保存ルート。

Discord の `/setup` がまだ完了していない（`guild_settings` に保存が無い）サーバーに、
管理設定画面から案内バナーで誘導する。ここでは基本セットアップ（厳しさ・お試し監視・
ログチャンネル・管理者/除外ロール・隔離ロール）を保存し、`/setup` 完了と同じ状態にする。
保存は既存の `guild_settings` / `setup_state` の API を通し、監査ログに残す。
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, guild_settings, role_validation, setup_state
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _extra_role_options, _form_id_list, apply_guild_settings, field_from_error
from web.redirects import _redirect
from web.route_helpers import (
    ADMIN_ONLY_ERROR,
    audit_context,
    can_manage_server,
    quarantine_changed,
    record_module_change,
    role_settings_changed,
    settings_snapshot,
)

# この画面で保存する基本セットアップの項目（`setup_state` の保留理由を消す判定にも使う）。
SETUP_KEYS: tuple[str, ...] = (
    "preset",
    "dry_run",
    "log_channel_id",
    "admin_role_ids",
    "exempt_role_ids",
    "quarantine_role_id",
)


def _error_redirect(guild_id: int, message: str):
    field = field_from_error(message)
    suffix = f"&field={field}" if field else ""
    return _redirect(f"/guilds/{guild_id}/setup?error={quote(message)}{suffix}")


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/setup", response_class=HTMLResponse)
    async def setup_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        configured = await guild_settings.has_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        roles = snapshot.get("roles") or []
        return render(
            request,
            "setup.html",
            session=session,
            guild=guild,
            active="setup",
            settings=current,
            configured=configured,
            roles=roles,
            channels=snapshot.get("channels") or [],
            extra_admin_roles=_extra_role_options(current.admin_role_ids, roles),
            extra_exempt_roles=_extra_role_options(current.exempt_role_ids, roles),
            blocked=await setup_state.list_blocked(database, guild_id),
            assets=await setup_state.list_assets(database, guild_id),
            can_change_roles=role_validation.can_change_role_settings(guild, dev=session.dev),
            can_assign_roles=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            can_manage=can_manage_server(guild, session),
            bot_online=bool(snapshot),
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
            error_field=request.query_params.get("field"),
        )

    @router.post("/guilds/{guild_id}/setup")
    async def setup_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        try:
            payload: dict[str, Any] = {
                "preset": str(form.get("preset") or current.preset),
                "dry_run": "1" if form.get("dry_run") else "0",
                "log_channel_id": str(form.get("log_channel_id") or "").strip(),
                "quarantine_role_id": str(form.get("quarantine_role_id") or "").strip(),
                "admin_role_ids": _form_id_list(form, "admin_role_ids", field_name="管理者・モデレーターロール"),
                "exempt_role_ids": _form_id_list(form, "exempt_role_ids", field_name="除外ロール"),
            }
            # ロール系は設定画面と同じ権限基準で認可する（低位の権限保持者が隔離ロール等を変えない）。
            if role_settings_changed(current, payload) and not role_validation.can_change_role_settings(
                guild, dev=session.dev
            ):
                raise ValueError(
                    "ロールの設定変更には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。"
                )
            can_assign = role_validation.can_assign_role_hierarchy(guild, dev=session.dev)
            if quarantine_changed(current, payload) and not can_assign:
                raise ValueError("隔離ロールの変更は管理者（Administrator）だけが行えます。")
            saved = await apply_guild_settings(
                database,
                guild_id,
                payload,
                dry_run_disable_authorized=can_assign,
                audit={
                    "actor": session.name,
                    "action": "setup.complete",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session),
                        "before": settings_snapshot(current),
                        "changes": {key: payload.get(key) for key in SETUP_KEYS},
                    },
                },
            )
        except ValueError as error:
            return _error_redirect(guild_id, str(error))

        # 今回の保存で扱って成功した項目の「保存できなかった理由」を `setup_state` から消す。
        attempted: list[str] = []
        if saved.preset != current.preset:
            attempted.append("preset")
        if saved.dry_run != current.dry_run:
            attempted.append("dry_run")
        if saved.log_channel_id != current.log_channel_id:
            attempted.append("log_channel_id")
        if not role_validation.ids_equal(saved.admin_role_ids, current.admin_role_ids):
            attempted.append("admin_role_ids")
        if not role_validation.ids_equal(saved.exempt_role_ids, current.exempt_role_ids):
            attempted.append("exempt_role_ids")
        if saved.quarantine_role_id != current.quarantine_role_id:
            attempted.append("quarantine_role_id")
        if attempted:
            # 保留理由の整理に失敗しても、設定の保存結果は変えない。
            with suppress(Exception):
                await setup_state.merge_blocked(database, guild_id, attempted=attempted, reasons={})

        changes = [
            f"厳しさ設定: {saved.preset}",
            f"お試し監視: {'ON' if saved.dry_run else 'OFF'}",
            f"ログチャンネル: {saved.log_channel_id or '未設定'}",
            f"管理者・モデレーターロール: {len(saved.admin_role_ids)} 件",
            f"除外ロール: {len(saved.exempt_role_ids)} 件",
            f"隔離ロール: {saved.quarantine_role_id or '未設定'}",
        ]
        await record_module_change(
            database,
            guild_id,
            session,
            action="setup.complete",
            event_type="setup_web_complete",
            summary="Web から初期セットアップを完了",
            changes=changes,
        )
        return _redirect(f"/guilds/{guild_id}/setup?saved=1")

    return router
