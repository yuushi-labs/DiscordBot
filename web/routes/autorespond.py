"""キーワード自動応答（`/guilds/{id}/autorespond`）の設定画面。

ギルドごとの ON/OFF・クールダウン・除外ロール/チャンネル・許可ロール・
ルールの一覧/追加/編集/削除/判定テストを、Discord の `/autorespond` と同じ
`services/autoresponder.py` で読み書きする。保存は CSRF・権限の再照会・`revision`
楽観ロック・監査記録付き。判定テストの入力は保存しない。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from services import autoresponder as autoresponder_service
from services import bot_bridge, guild_settings, role_validation
from services.revision import RevisionConflict
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    _change_lines,
    _extra_role_options,
    _form_id_list,
    _snapshot_role_map,
    _to_int,
)
from web.redirects import _redirect
from web.route_helpers import (
    audit_context,
    can_manage_server,
    record_module_change,
)

AUTORESPONDER_LABELS: dict[str, str] = {
    "enabled": "有効/無効",
    "cooldown_seconds": "クールダウン（秒）",
    "excluded_role_ids": "除外ロール",
    "excluded_channel_ids": "除外チャンネル",
    "required_role_ids": "許可ロール",
}

MANAGE_ERROR = "この設定の変更は「サーバー管理」または管理者（Administrator）権限が必要です。"


def _revision_from_form(form: Any) -> int:
    """フォームの `revision`（画面を開いた時点の設定の世代）を整数で取り出す。"""
    raw = form.get("revision")
    text = str(raw if raw is not None else "").strip()
    if text in ("", "absent"):
        return 0
    try:
        value = int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。") from exc
    if value < 0:
        raise ValueError("画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。")
    return value


def _channel_options(channels: list[dict[str, Any]], selected_ids: list[int]) -> list[dict[str, Any]]:
    """除外チャンネルの選択肢（テキスト系チャンネル＋保存済みの未知 ID）。"""
    options: list[dict[str, Any]] = []
    seen: set[int] = set()
    for channel in channels:
        if not isinstance(channel, dict):
            continue
        if str(channel.get("type")) not in role_validation.TEXT_CHANNEL_TYPES:
            continue
        channel_id = _to_int(channel.get("id"))
        if channel_id is None or channel_id in seen:
            continue
        seen.add(channel_id)
        options.append({"id": channel_id, "label": "#" + str(channel.get("name") or channel_id)})
    for channel_id in selected_ids:
        if channel_id not in seen:
            options.append({"id": channel_id, "label": f"ID {channel_id}（一覧にないチャンネル）"})
    return options


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    async def page_context(
        request: Request,
        guild: dict[str, Any],
        session: Session,
        guild_id: int,
        *,
        test_result: dict[str, Any] | None = None,
        test_text: str = "",
    ) -> dict[str, Any]:
        database = db(request)
        settings = await autoresponder_service.get_settings(database, guild_id)
        rules = await autoresponder_service.list_rules(database, guild_id)
        guild_settings_row = await guild_settings.get_settings(database, guild_id)
        snapshot = _snapshot(guild_id)
        roles = (snapshot or {}).get("roles") or []
        channels = (snapshot or {}).get("channels") or []
        role_map = _snapshot_role_map(snapshot)
        role_values = list(role_map.values())
        return {
            "session": session,
            "guild": guild,
            "active": "autorespond",
            "can_edit": can_manage_server(guild, session),
            "settings": settings,
            "rules": rules,
            "guild_dry_run": guild_settings_row.dry_run,
            "roles": roles,
            "extra_roles_excluded": _extra_role_options(settings.excluded_role_ids, role_values),
            "extra_roles_required": _extra_role_options(settings.required_role_ids, role_values),
            "channel_options": _channel_options(channels, settings.excluded_channel_ids),
            "trigger_types": autoresponder_service.TRIGGER_TYPES,
            "trigger_labels": autoresponder_service.TRIGGER_LABELS,
            "trigger_descriptions": autoresponder_service.TRIGGER_DESCRIPTIONS,
            "max_rules": autoresponder_service.MAX_RULES_PER_GUILD,
            "max_trigger_length": autoresponder_service.MAX_TRIGGER_LENGTH,
            "min_trigger_length": autoresponder_service.MIN_TRIGGER_LENGTH,
            "max_reply_length": autoresponder_service.MAX_REPLY_LENGTH,
            "default_cooldown": autoresponder_service.DEFAULT_COOLDOWN_SECONDS,
            "min_cooldown": autoresponder_service.MIN_COOLDOWN_SECONDS,
            "max_cooldown": autoresponder_service.MAX_COOLDOWN_SECONDS,
            "max_excluded_roles": autoresponder_service.MAX_EXCLUDED_ROLES,
            "max_excluded_channels": autoresponder_service.MAX_EXCLUDED_CHANNELS,
            "max_required_roles": autoresponder_service.MAX_REQUIRED_ROLES,
            "max_test_chars": autoresponder_service.MAX_TEST_CHARS,
            "test_result": test_result,
            "test_text": test_text,
            "saved": request.query_params.get("saved"),
            "notice": request.query_params.get("notice"),
            "error": request.query_params.get("error"),
            "error_field": request.query_params.get("field"),
        }

    def _snapshot(guild_id: int) -> dict[str, Any] | None:
        status = bot_bridge.snapshot_status()
        if not status["ready"]:
            return None
        return bot_bridge.find_guild(guild_id)

    def _manage_error(guild_id: int) -> RedirectResponse:
        return _redirect(f"/guilds/{guild_id}/autorespond?error={quote(MANAGE_ERROR)}")

    def _with_conflict_retry(request: Request, payload: dict[str, Any], message: str, revision: int) -> HTTPException:
        deps.set_conflict_retry(request, payload, revision=str(revision), message=message)
        return HTTPException(status_code=409, detail=message)

    @router.get("/guilds/{guild_id}/autorespond", response_class=HTMLResponse)
    async def autorespond_page(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> HTMLResponse:
        """キーワード自動応答の設定・ルール一覧・判定テスト。"""
        guild = await guild_access(session, guild_id)
        context = await page_context(request, guild, session, guild_id)
        return render(request, "autorespond.html", **context)

    @router.post("/guilds/{guild_id}/autorespond/settings")
    async def autorespond_settings_save(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/autorespond"
        try:
            current = await autoresponder_service.get_settings(database, guild_id)
            enabled = role_validation.flag_enabled(form.get("enabled"))
            cooldown_raw = form.get("cooldown_seconds")
            cooldown = (
                autoresponder_service.clamp_cooldown(cooldown_raw)
                if cooldown_raw not in (None, "")
                else current.cooldown_seconds
            )
            excluded_roles = _form_id_list(form, "excluded_role_ids", field_name="除外ロール")
            excluded_channels = _form_id_list(form, "excluded_channel_ids", field_name="除外チャンネル")
            required_roles = _form_id_list(form, "required_role_ids", field_name="許可ロール")
            revision = _revision_from_form(form)
            fields: dict[str, Any] = {
                "enabled": enabled,
                "cooldown_seconds": cooldown,
                "excluded_role_ids": excluded_roles,
                "excluded_channel_ids": excluded_channels,
                "required_role_ids": required_roles,
            }
            changes: dict[str, tuple[object, object]] = {}
            await autoresponder_service.update_settings(
                database,
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "autoresponder.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, deps.client_ip(request)),
                        "before": {
                            "enabled": current.enabled,
                            "cooldown_seconds": current.cooldown_seconds,
                            "excluded_role_ids": list(current.excluded_role_ids),
                            "excluded_channel_ids": list(current.excluded_channel_ids),
                            "required_role_ids": list(current.required_role_ids),
                        },
                        # 実際に変化した項目だけをサービス側で `changes` に埋める。
                    },
                },
                expected_revision=revision,
                changes=changes,
                **fields,
            )
        except RevisionConflict as error:
            latest = await autoresponder_service.get_settings(database, guild_id)
            raise _with_conflict_retry(request, payload, str(error), latest.revision) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            lines = _change_lines(
                AUTORESPONDER_LABELS,
                {key: {"old": before, "new": after} for key, (before, after) in changes.items()},
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="autoresponder.update",
                event_type="autoresponder_admin_action",
                summary="自動応答の設定を変更",
                changes=lines,
                dashboard_log=False,
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/autorespond/rules")
    async def autorespond_rule_add(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/autorespond"
        try:
            revision = _revision_from_form(form)
            trigger_type = str(form.get("trigger_type") or autoresponder_service.TRIGGER_CONTAINS)
            trigger = str(form.get("trigger") or "")
            reply = str(form.get("reply") or "")
            enabled = role_validation.flag_enabled(form.get("enabled"))
            rule = await autoresponder_service.add_rule(
                database,
                guild_id,
                trigger_type=trigger_type,
                trigger=trigger,
                reply=reply,
                enabled=enabled,
                created_by=_to_int(session.user_id),
                expected_revision=revision,
                audit={
                    "actor": session.name,
                    "action": "autoresponder.rule_add",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, deps.client_ip(request)),
                        "trigger_type": trigger_type,
                        "trigger": trigger[:100],
                        "changes": [f"ルール追加: {trigger_type} `{trigger[:100]}`"],
                    },
                },
            )
        except RevisionConflict as error:
            latest = await autoresponder_service.get_settings(database, guild_id)
            raise _with_conflict_retry(request, payload, str(error), latest.revision) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="autoresponder.rule_add",
            event_type="autoresponder_admin_action",
            summary=f"自動応答ルールを追加: #{rule.id}",
            changes=[f"ルール追加 #{rule.id}: {rule.type_label} `{rule.trigger}`"],
            dashboard_log=False,
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/autorespond/rules/{rule_id}/edit")
    async def autorespond_rule_edit(
        request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/autorespond"
        try:
            revision = _revision_from_form(form)
            trigger_type = str(form.get("trigger_type") or autoresponder_service.TRIGGER_CONTAINS)
            trigger = str(form.get("trigger") or "")
            reply = str(form.get("reply") or "")
            enabled = role_validation.flag_enabled(form.get("enabled"))
            updated = await autoresponder_service.update_rule(
                database,
                guild_id,
                rule_id,
                trigger_type=trigger_type,
                trigger=trigger,
                reply=reply,
                enabled=enabled,
                updated_by=_to_int(session.user_id),
                expected_revision=revision,
                audit={
                    "actor": session.name,
                    "action": "autoresponder.rule_update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, deps.client_ip(request)),
                        "rule_id": rule_id,
                        "trigger_type": trigger_type,
                        "trigger": trigger[:100],
                        "changes": [f"ルール変更 #{rule_id}: {trigger_type} `{trigger[:100]}`"],
                    },
                },
            )
        except RevisionConflict as error:
            latest = await autoresponder_service.get_settings(database, guild_id)
            raise _with_conflict_retry(request, payload, str(error), latest.revision) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if updated is None:
            return _redirect(
                f"{back}?error={quote('そのルールは見つかりませんでした（削除された可能性があります）。')}"
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="autoresponder.rule_update",
            event_type="autoresponder_admin_action",
            summary=f"自動応答ルールを変更: #{updated.id}",
            changes=[f"ルール変更 #{updated.id}: {updated.type_label} `{updated.trigger}`"],
            dashboard_log=False,
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/autorespond/rules/{rule_id}/delete")
    async def autorespond_rule_delete(
        request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/autorespond"
        try:
            revision = _revision_from_form(form)
            removed = await autoresponder_service.remove_rule(
                database,
                guild_id,
                rule_id,
                updated_by=_to_int(session.user_id),
                expected_revision=revision,
                audit={
                    "actor": session.name,
                    "action": "autoresponder.rule_remove",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, deps.client_ip(request)),
                        "rule_id": rule_id,
                        "changes": [f"ルール削除 #{rule_id}"],
                    },
                },
            )
        except RevisionConflict as error:
            latest = await autoresponder_service.get_settings(database, guild_id)
            raise _with_conflict_retry(request, payload, str(error), latest.revision) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if removed is None:
            return _redirect(
                f"{back}?error={quote('そのルールは見つかりませんでした（すでに削除されている可能性があります）。')}"
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="autoresponder.rule_remove",
            event_type="autoresponder_admin_action",
            summary=f"自動応答ルールを削除: #{removed.id}",
            changes=[f"ルール削除 #{removed.id}: {removed.type_label} `{removed.trigger}`"],
            dashboard_log=False,
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/autorespond/test", response_class=HTMLResponse, response_model=None)
    async def autorespond_test(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> HTMLResponse | RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        text = str(form.get("text") or "")
        back = f"/guilds/{guild_id}/autorespond"
        if len(text) > autoresponder_service.MAX_TEST_CHARS:
            return _redirect(
                f"{back}?error={quote(f'テストできる文章は {autoresponder_service.MAX_TEST_CHARS} 文字以内にしてください。')}"
            )
        database = db(request)
        settings = await autoresponder_service.get_settings(database, guild_id)
        rules = await autoresponder_service.list_rules(database, guild_id)
        guild_settings_row = await guild_settings.get_settings(database, guild_id)
        result = autoresponder_service.preview(settings, rules, text)
        rule = result["rule"]
        disabled_rule = result["disabled_rule"]
        test_result: dict[str, Any] = {
            "matched": rule is not None,
            "rule_id": rule.id if rule is not None else None,
            "rule_type": rule.trigger_type if rule is not None else None,
            "rule_type_label": rule.type_label if rule is not None else "",
            "trigger": rule.trigger if rule is not None else None,
            "reply": rule.reply if rule is not None else None,
            "enabled": settings.enabled,
            "dry_run": bool(guild_settings_row.dry_run),
            "disabled_match": disabled_rule is not None,
            "disabled_rule_id": disabled_rule.id if disabled_rule is not None else None,
            "disabled_rule_type_label": disabled_rule.type_label if disabled_rule is not None else "",
            "disabled_trigger": disabled_rule.trigger if disabled_rule is not None else None,
            "disabled_reply": disabled_rule.reply if disabled_rule is not None else None,
            "normalized": result["normalized"],
            "regex_normalized": result["regex_normalized"],
        }
        context = await page_context(request, guild, session, guild_id, test_result=test_result, test_text=text)
        return render(request, "autorespond.html", **context)

    return router
