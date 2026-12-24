"""期限付きロール（`/guilds/{id}/roles`）の設定画面。

期限付きロールの ON/OFF と最大期間（1〜365 日）、有効な期限付きロールの一覧、
「今すぐ終了」（期限を今にして Bot の定期処理に剥離させる）を管理する。付与そのものは
Discord の `/role temp add` から行う。設定は `services/temp_roles.py` を Cog と共有し、
CSRF・権限の再照会・`revision` の楽観ロック・監査記録を付ける。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, role_validation
from services import duration as duration_service
from services import temp_roles as temp_service
from services.revision import RevisionConflict
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _change_lines, _snapshot_role_map
from web.redirects import _redirect
from web.route_helpers import (
    admin_only_redirect,
    audit_context,
    can_edit_feature,
    record_module_change,
)

ROLE_SETTINGS_LABELS: dict[str, str] = {
    "enabled": "有効/無効",
    "max_days": "最大期間（日）",
}


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    client_ip = deps.client_ip
    render = deps.render

    def bot_can_manage_roles(snapshot: dict[str, Any] | None) -> bool:
        if snapshot is None:
            return False
        try:
            permissions = int(snapshot.get("bot_permissions") or 0)
        except (TypeError, ValueError):
            return False
        return bool(permissions & (role_validation.ADMINISTRATOR | role_validation.MANAGE_ROLES))

    def _role_name(role_map: dict[int, dict[str, Any]], role_id: int) -> str | None:
        role = role_map.get(int(role_id))
        return str(role.get("name")) if role else None

    def _local_time(value: str) -> str:
        """ISO 8601 の時刻を日本時間の表示にする（読めなければそのまま返す）。"""
        parsed = temp_service.parse_iso(value)
        if parsed is None:
            return value
        return parsed.astimezone(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M")

    @router.get("/guilds/{guild_id}/roles", response_class=HTMLResponse)
    async def roles_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await temp_service.get_settings(database, guild_id)
        status = bot_bridge.snapshot_status()
        snapshot = bot_bridge.find_guild(guild_id) if status["ready"] else None
        role_map = _snapshot_role_map(snapshot)
        active_rows = await temp_service.list_active(database, guild_id, limit=temp_service.LIST_LIMIT)
        # 一覧は上限で切るが、件数は全件を数える（101 件以上でも「100 件」と誤って出さない）。
        active_total = await temp_service.count_active(database, guild_id)
        failed_rows = await temp_service.list_failed(database, guild_id)
        active_views = [
            {
                "id": row.id,
                "user_id": row.user_id,
                "role_id": row.role_id,
                "role_name": _role_name(role_map, row.role_id),
                "expires_at": _local_time(row.expires_at),
                "granted_by": row.granted_by,
                "granted_at": _local_time(row.granted_at),
                "remaining": temp_service.remaining_seconds(row.expires_at),
                "remaining_text": duration_service.format_duration(temp_service.remaining_seconds(row.expires_at)),
            }
            for row in active_rows
        ]
        failed_views = [
            {
                "id": row.id,
                "user_id": row.user_id,
                "role_id": row.role_id,
                "role_name": _role_name(role_map, row.role_id),
                "attempts": row.attempts,
                "last_error": row.last_error,
            }
            for row in failed_rows
        ]
        return render(
            request,
            "roles.html",
            session=session,
            guild=guild,
            active="roles",
            settings=current,
            active_rows=active_views,
            active_count=active_total,
            active_shown=len(active_views),
            list_limit=temp_service.LIST_LIMIT,
            failed_rows=failed_views,
            can_edit=can_edit_feature(guild, session),
            bot_online=snapshot is not None,
            bot_manage_roles=bot_can_manage_roles(snapshot),
            limits={
                "min_days": temp_service.MIN_MAX_DAYS,
                "max_days": temp_service.MAX_MAX_DAYS,
                "min_duration": temp_service.MIN_DURATION_SECONDS // 60,
            },
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/roles/settings")
    async def roles_settings_save(request: Request, guild_id: int, session: Session = Depends(page_session)) -> Any:
        """期限付きロールの ON/OFF と最大期間を保存する。"""
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "roles")
        database = db(request)
        back = f"/guilds/{guild_id}/roles"
        try:
            current = await temp_service.get_settings(database, guild_id)
            status = bot_bridge.snapshot_status()
            snapshot = bot_bridge.find_guild(guild_id) if status["ready"] else None
            enabled = role_validation.flag_enabled(form.get("enabled"))
            max_days = temp_service.validate_max_days(form.get("max_days"))
            if enabled and not current.enabled:
                if snapshot is None:
                    raise ValueError(
                        "有効にするには Bot がオンラインで最新の状態が必要です（Bot を起動してから保存してください）。"
                    )
                if not bot_can_manage_roles(snapshot):
                    raise ValueError("Bot に「ロールの管理」権限がありません。権限を付けてから有効にしてください。")
            fields: dict[str, Any] = {"enabled": enabled, "max_days": max_days}
            changes: dict[str, tuple[object, object]] = {}
            if enabled != current.enabled:
                changes["enabled"] = (current.enabled, enabled)
            if max_days != current.max_days:
                changes["max_days"] = (current.max_days, max_days)
            if not changes:
                return _redirect(f"{back}?saved=unchanged")
            await temp_service.update_settings(
                database,
                guild_id,
                enabled=enabled,
                max_days=max_days,
                expected_revision=form.get("revision"),
                audit={
                    "actor": session.name,
                    "action": "roles.settings",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {"enabled": current.enabled, "max_days": current.max_days},
                        "changes": fields,
                    },
                },
            )
        except RevisionConflict as error:
            latest = await temp_service.get_settings(database, guild_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=str(latest.revision),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        lines = _change_lines(
            ROLE_SETTINGS_LABELS,
            {key: {"old": before, "new": after} for key, (before, after) in changes.items()},
        )
        await record_module_change(
            database,
            guild_id,
            session,
            action="roles.settings",
            event_type="temp_role_admin_action",
            summary="期限付きロールの設定を変更",
            changes=lines,
            dashboard_log=False,
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/roles/{row_id}/expire")
    async def roles_expire(
        request: Request, guild_id: int, row_id: int, session: Session = Depends(page_session)
    ) -> Any:
        """期限付きロールの期限を「今」にして Bot にすぐ剥離させる（剥離に失敗した記録の再試行にも使う）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/roles"
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "roles")
        database = db(request)
        updated = await temp_service.expire_now(database, guild_id, row_id)
        if updated is None:
            return _redirect(f"{back}?error={quote('対象の期限付きロールが見つかりません（すでに終了しています）。')}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="roles.expire",
            event_type="temp_role_revoked",
            summary="期限付きロールを今すぐ終了にしました",
            changes=[f"対象: ユーザー {updated.user_id} / ロール {updated.role_id}"],
            target_id=updated.user_id,
            audit_event=False,
        )
        return _redirect(f"{back}?saved=expired")

    return router
