"""スティッキーロール（`/guilds/{id}/stickyroles`）の設定画面。

退出→再参加時にロールを自動復元する設定（既定 OFF・管理者限定）を、Discord の
`/stickyroles` と同じ `services/sticky_roles.py` で読み書きする。保存の直前に
Bot のスナップショットで対象ロールを再検証し（危険な権限・チャンネル権限の上書き・
Bot の階層・`@everyone`・`managed`・予約ロールを拒否）、CSRF・権限の再照会・
監査記録を付ける。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, guild_settings, role_validation
from services import sticky_roles as sticky_service
from services.revision import RevisionConflict, current_revision, normalize_revision
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _change_lines, _extra_role_options, _form_id_list, _snapshot_role_map
from web.redirects import _redirect
from web.route_helpers import (
    admin_only_redirect,
    audit_context,
    can_edit_feature,
    record_module_change,
)

STICKY_ROLE_LABELS: dict[str, str] = {
    "enabled": "有効/無効",
    "mode": "対象モード",
    "role_ids": "対象ロール",
    "excluded_role_ids": "除外ロール",
    "retention_days": "保持日数",
}


def _reserved_roles(settings: guild_settings.GuildSettings) -> dict[int, str]:
    """配布を禁止する予約ロール（管理者/Mod・除外・隔離）の表示名。"""
    reserved: dict[int, str] = {}
    for role_id in settings.admin_role_set:
        reserved.setdefault(role_id, "管理者/Mod ロール")
    for role_id in settings.exempt_role_set:
        reserved.setdefault(role_id, "荒らし対策の除外ロール")
    if settings.quarantine_role_id:
        reserved.setdefault(settings.quarantine_role_id, "隔離ロール")
    return reserved


def _revision_value(payload: dict[str, Any]) -> str | None:
    value = payload.pop("revision", None)
    alias = payload.pop("updated_at", None)
    if value is None:
        value = alias
    return normalize_revision(value)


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

    def role_source_problem(snapshot: dict[str, Any] | None, role_id: int, reserved: dict[int, str]) -> str | None:
        """対象ロールに指定できるか（予約ロールと、スナップショットによる付与検証）。

        返す文言には非公開チャンネルの名前を含めない（`sticky_roles.public_problem()`）。
        """
        if role_id in reserved:
            return f"ロール `{role_id}` は{reserved[role_id]}に指定されているため対象ロールにできません。"
        if snapshot is None:
            return f"ロール `{role_id}` を検証できません（Bot が起動していないか、状態が古いため）。Bot の起動後に保存してください。"
        problem = role_validation.grant_role_problem(snapshot, role_id, label="スティッキーロール")
        if problem is None:
            return None
        return f"ロール `{role_id}`: {sticky_service.public_problem(problem)}"

    @router.get("/guilds/{guild_id}/stickyroles", response_class=HTMLResponse)
    async def stickyroles_page(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await sticky_service.get_settings(database, guild_id)
        # 鮮度切れ・ゲートウェイ切断中のスナップショットでは検証しない（古い状態で保存させない）。
        status = bot_bridge.snapshot_status()
        snapshot = bot_bridge.find_guild(guild_id) if status["ready"] else None
        roles = (snapshot or {}).get("roles") or []
        role_map = _snapshot_role_map(snapshot)
        guild_settings_row = await guild_settings.get_settings(database, guild_id)
        reserved = _reserved_roles(guild_settings_row)
        snapshot_count = await sticky_service.count_snapshots(database, guild_id)
        role_views: list[dict[str, Any]] = []
        problems: list[str] = []
        for role_id in current.role_ids:
            role = role_map.get(int(role_id))
            problem: str | None = None
            if snapshot is not None:
                problem = role_source_problem(snapshot, int(role_id), reserved)
            role_views.append(
                {
                    "id": int(role_id),
                    "name": str(role.get("name")) if role else None,
                    "problem": problem,
                }
            )
            if problem:
                problems.append(problem)
        return render(
            request,
            "stickyroles.html",
            session=session,
            guild=guild,
            active="stickyroles",
            can_edit=can_edit_feature(guild, session),
            settings=current,
            snapshot_count=snapshot_count,
            roles=roles,
            role_views=role_views,
            role_problems=problems,
            extra_roles=_extra_role_options(current.role_ids, list(role_map.values())),
            extra_excluded=_extra_role_options(current.excluded_role_ids, list(role_map.values())),
            mode_labels=sticky_service.MODE_LABELS,
            retention_min=sticky_service.MIN_RETENTION_DAYS,
            retention_max=sticky_service.MAX_RETENTION_DAYS,
            max_roles=sticky_service.MAX_ROLES,
            bot_online=snapshot is not None,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/stickyroles")
    async def stickyroles_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "stickyroles")
        database = db(request)
        back = f"/guilds/{guild_id}/stickyroles"
        try:
            current = await sticky_service.get_settings(database, guild_id)
            status = bot_bridge.snapshot_status()
            snapshot = bot_bridge.find_guild(guild_id) if status["ready"] else None
            guild_settings_row = await guild_settings.get_settings(database, guild_id)
            reserved = _reserved_roles(guild_settings_row)
            new_role_ids = _form_id_list(form, "role_ids", field_name="対象ロール")
            new_excluded = _form_id_list(form, "excluded_role_ids", field_name="除外ロール")
            mode = (
                sticky_service.validate_mode(form.get("mode")) if form.get("mode") not in (None, "") else current.mode
            )
            retention_days = (
                sticky_service.validate_retention_days(form.get("retention_days"))
                if form.get("retention_days") not in (None, "")
                else current.retention_days
            )
            enabled = role_validation.flag_enabled(form.get("enabled"))
            role_ids_changed = not role_validation.ids_equal(new_role_ids, current.role_ids)
            enabling = enabled and not current.enabled
            if enabling:
                if snapshot is None:
                    raise ValueError(
                        "有効にするには Bot がオンラインで最新の状態が必要です（Bot を起動してから保存してください）。"
                    )
                if not bot_can_manage_roles(snapshot):
                    raise ValueError("Bot に「ロールの管理」権限がありません。権限を付けてから有効にしてください。")
            if role_ids_changed or (enabling and mode == sticky_service.MODE_SELECTED and new_role_ids):
                problems = [
                    problem
                    for role_id in new_role_ids
                    if (problem := role_source_problem(snapshot, int(role_id), reserved)) is not None
                ]
                if problems:
                    raise ValueError("対象ロールを変更できません: " + " / ".join(problems))
            fields: dict[str, Any] = {
                "enabled": enabled,
                "mode": mode,
                "role_ids": new_role_ids,
                "excluded_role_ids": new_excluded,
                "retention_days": retention_days,
            }
            revision = _revision_value(payload)
            changes: dict[str, tuple[object, object]] = {}
            await sticky_service.update_settings(
                database,
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "stickyroles.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {
                            "enabled": current.enabled,
                            "mode": current.mode,
                            "role_ids": list(current.role_ids),
                            "excluded_role_ids": list(current.excluded_role_ids),
                            "retention_days": current.retention_days,
                        },
                        "changes": fields,
                    },
                },
                expected_revision=revision,
                expect_role_ids=list(current.role_ids),
                expect_enabled=current.enabled,
                changes=changes,
                **fields,
            )
        except RevisionConflict as error:
            latest = await sticky_service.get_settings(database, guild_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=current_revision(latest.updated_at),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            lines = _change_lines(
                STICKY_ROLE_LABELS,
                {key: {"old": before, "new": after} for key, (before, after) in changes.items()},
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="stickyroles.update",
                event_type="sticky_role_admin_action",
                summary="スティッキーロールの設定を変更",
                changes=lines,
                dashboard_log=False,
            )
        return _redirect(f"{back}?saved=1")

    return router
