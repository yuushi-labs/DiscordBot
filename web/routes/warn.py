"""警告ルール（warn）のルート。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from services import guild_settings, role_validation
from services import warn_escalation as warn_service
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _duration_unit, _duration_value, _to_int
from web.redirects import _redirect
from web.route_helpers import ADMIN_ONLY_ERROR, can_manage_server, record_module_change


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    def warn_rule_form_values(form: Any) -> dict[str, Any]:
        """画面の入力から処置とタイムアウトの長さを取り出す（`action` が timeout のときだけ使う）。"""
        action = str(form.get("action") or "").strip().lower()
        duration = 0
        if action == warn_service.ACTION_TIMEOUT:
            duration = warn_service.parse_duration(form.get("duration_value"), form.get("duration_unit"))
        return {
            "threshold": form.get("threshold"),
            "window_days": form.get("window_days"),
            "action": action,
            "duration_seconds": duration,
            "reason": str(form.get("reason") or ""),
        }

    FORM_VALUE_KEYS = ("threshold", "window_days", "action", "duration_value", "duration_unit", "reason")

    def warn_rule_error(
        back: str, error: Exception, form: Any | None = None, *, rule_id: int | None = None
    ) -> RedirectResponse:
        """エラー時も送信値を戻し、再入力の手間と二重送信を減らす。"""
        params: dict[str, str] = {"error": str(error)}
        if form is not None:
            for key in FORM_VALUE_KEYS:
                value = form.get(key)
                if value is not None:
                    params[key] = str(value)
            if rule_id is not None:
                params["edit_rule_id"] = str(rule_id)
        return _redirect(f"{back}?{urlencode(params)}")

    WARN_REVISION_ERROR = "画面の状態を確認できませんでした。画面を読み込み直してから、もう一度お試しください。"

    def warn_form_revision(form: Any) -> int:
        """画面が送ってきた設定の世代（欠落・不正は受け付けない）。

        世代が無いリクエストを通すと、古い画面からの保存が同時編集の検知をすり抜ける。
        """
        revision = _to_int(form.get("revision"))
        if revision is None or revision < 1:
            raise ValueError(WARN_REVISION_ERROR)
        return revision

    def warn_action_problem(guild: dict[str, Any], session: Session, action: str) -> str | None:
        """その処置のルールを変えてよいか（Discord の権限を実行者にも求める）。"""
        permission = warn_service.ACTION_PERMISSIONS.get(action)
        if permission is None:
            return None
        if role_validation.can_use_permission(guild, permission, dev=session.dev):
            return None
        label = warn_service.ACTION_PERMISSION_LABELS.get(action, action)
        return f"「{label}」の権限がないため、この処置のルールは変更できません（自動処置は Bot の権限で実行されます）。"

    def warn_action_permissions(
        guild: dict[str, Any], session: Session, *, can_manage: bool
    ) -> dict[str, dict[str, Any]]:
        """処置ごとに「この利用者がそのルールを変更できるか」を返す（画面の `disabled` 判定用）。

        サーバー側の判定（`can_manage_server()` と `warn_action_problem()`）と**同じ基準**を使い、
        押すとサーバーに拒否されるボタンを有効にしない。「サーバー管理」は処置によらず共通に必要。
        """
        allowed = {}
        for action, permission in warn_service.ACTION_PERMISSIONS.items():
            allowed[action] = {
                "permission": permission,
                "label": warn_service.ACTION_PERMISSION_LABELS.get(action, permission),
                "allowed": bool(can_manage) and role_validation.can_use_permission(guild, permission, dev=session.dev),
            }
        return allowed

    @router.get("/guilds/{guild_id}/warn", response_class=HTMLResponse)
    async def warn_rules_page(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> HTMLResponse:
        """警告の累積オート処置（`/warnrule`）の一覧・追加・編集・ON/OFF・削除。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        # バリデーションエラーで戻ってきたときは、送信値をフォームに戻す（入力し直しを防ぐ）。
        form_values = {key: request.query_params.get(key) for key in FORM_VALUE_KEYS}
        edit_rule_id = _to_int(request.query_params.get("edit_rule_id"))
        rules = await warn_service.list_rules(database, guild_id)
        firings = await warn_service.recent_firings(database, guild_id, limit=10)
        can_manage = can_manage_server(guild, session)
        # 処置ごとの権限。押すとサーバーに拒否されるボタンは `disabled` にする（表示と認可を揃える）。
        action_permissions = warn_action_permissions(guild, session, can_manage=can_manage)
        # 1 つでも扱える処置があれば、編集フォームの入力欄と処置のセレクトは有効にする。今の処置が未許可でも
        # 「権限のある処置へ変更（例: BAN → タイムアウト）」はサーバー側で許されるため、選べないと行き止まりになる。
        # どの処置も扱えない（`manage_guild` だけ等）ときは、選び直しても全て拒否されるので編集不可のままにする。
        can_edit_rules = any(entry["allowed"] for entry in action_permissions.values())
        # 追加フォームの初期選択は、その処置を作れるもののうち最初の処置（すべて不可なら先頭のまま）。
        add_action = next(
            (action for action in warn_service.ACTIONS if action_permissions[action]["allowed"]),
            warn_service.ACTIONS[0],
        )

        def rule_view(rule: warn_service.WarnRule) -> dict[str, Any]:
            """テンプレートに渡す 1 ルール分の値（処置ごとの権限も添える）。

            知らない処置（手で DB を書き換えた等）は「変更できない」として扱い、画面を壊さない。
            """
            permission = action_permissions.get(rule.action) or {
                "allowed": False,
                "permission": "",
                "label": warn_service.ACTION_LABELS.get(rule.action, rule.action),
            }
            # `allowed` は「**今の**処置の権限があるか」。ON/OFF・削除と、編集フォームの保存ボタンの初期状態
            # （未許可の処置のままでは保存できない）に使う。入力欄・セレクト自体は `can_edit_rules` で出す。
            return {
                "id": rule.id,
                "threshold": rule.threshold,
                "window_days": rule.window_days,
                "window_label": rule.window_label,
                "action": rule.action,
                "action_label": rule.action_label,
                "action_text": rule.action_text,
                "duration_seconds": rule.duration_seconds,
                "duration_value": _duration_value(rule.duration_seconds),
                "duration_unit": _duration_unit(rule.duration_seconds),
                "duration_label": rule.duration_label,
                "reason": rule.reason,
                "enabled": rule.enabled,
                "fire_count": rule.fire_count,
                "last_fired_at": rule.last_fired_at,
                "revision": rule.revision,
                "label": rule.label,
                "allowed": permission["allowed"],
                "permission": permission["permission"],
                "permission_label": permission["label"],
            }

        return render(
            request,
            "warn.html",
            session=session,
            guild=guild,
            active="warn",
            can_manage=can_manage,
            can_edit_rules=can_edit_rules,
            action_permissions=action_permissions,
            add_action=add_action,
            add_allowed=action_permissions[add_action]["allowed"],
            some_actions_missing=any(not entry["allowed"] for entry in action_permissions.values()),
            settings=await guild_settings.get_settings(database, guild_id),
            form_values=form_values,
            edit_rule_id=edit_rule_id,
            rules=[rule_view(rule) for rule in rules],
            firings=[
                {
                    "id": firing.id,
                    "rule_id": firing.rule_id,
                    "user_id": firing.user_id,
                    "warn_count": firing.warn_count,
                    "threshold": firing.threshold,
                    "action_text": firing.action_text,
                    "status": firing.status,
                    "status_label": firing.status_label,
                    "reason": firing.reason,
                    "created_at": firing.created_at,
                }
                for firing in firings
            ],
            actions=[{"value": action, "label": warn_service.ACTION_LABELS[action]} for action in warn_service.ACTIONS],
            duration_units=warn_service.DURATION_UNIT_LABELS,
            min_threshold=warn_service.MIN_THRESHOLD,
            max_threshold=warn_service.MAX_THRESHOLD,
            max_window_days=warn_service.MAX_WINDOW_DAYS,
            max_rules=warn_service.MAX_RULES_PER_GUILD,
            min_timeout_seconds=warn_service.MIN_TIMEOUT_SECONDS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/warn")
    async def warn_rule_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """警告ルールを追加する（作成しただけでは OFF。`/warnrule add` と同じ）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        try:
            values = warn_rule_form_values(form)
            if problem := warn_action_problem(guild, session, str(values["action"])):
                raise ValueError(problem)
            rule = await warn_service.create_rule(
                database,
                guild_id=guild_id,
                threshold=values["threshold"],
                window_days=values["window_days"],
                action=values["action"],
                duration_seconds=values["duration_seconds"],
                reason=values["reason"],
                enabled=False,
                created_by=_to_int(session.user_id),
            )
        except (ValueError, TypeError) as error:
            return warn_rule_error(back, error, form)
        await record_module_change(
            database,
            guild_id,
            session,
            action="warn_rule.create",
            event_type="warn_rule_admin_action",
            summary=f"警告ルールを追加: {rule.label}",
            target_id=rule.id,
            changes=[f"作成: {rule.label}（OFF）"],
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/warn/{rule_id}")
    async def warn_rule_save(request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)):
        """警告ルールを保存する（`/warnrule edit` と同じ検証）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        try:
            revision = warn_form_revision(form)
            values = warn_rule_form_values(form)
            if problem := warn_action_problem(guild, session, str(values["action"])):
                raise ValueError(problem)
            rule, changes = await warn_service.update_rule(
                database,
                guild_id,
                rule_id,
                threshold=values["threshold"],
                window_days=values["window_days"],
                action=values["action"],
                duration_seconds=values["duration_seconds"],
                reason=values["reason"],
                updated_by=_to_int(session.user_id),
                # 画面を開いたときの設定の世代（別の管理者が先に保存していたら上書きしない）。
                expected_revision=revision,
            )
        except (ValueError, TypeError) as error:
            return warn_rule_error(back, error, form, rule_id=rule_id)
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="warn_rule.update",
                event_type="warn_rule_admin_action",
                summary=f"警告ルールを変更: #{rule.id}",
                target_id=rule.id,
                changes=warn_service.describe_changes(rule, changes),
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/warn/{rule_id}/toggle")
    async def warn_rule_toggle(request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)):
        """警告ルールの ON/OFF（`/warnrule toggle` と同じ。画面の状態を送ってもらう）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        current = await warn_service.get_rule(database, guild_id, rule_id)
        if current is None:
            return _redirect(f"{back}?error={quote('ルールが見つかりません（削除された可能性があります）。')}")
        requested = str(form.get("state") or "").strip().lower()
        if requested not in {"on", "off"}:
            return _redirect(
                f"{back}?error={quote('画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。')}"
            )
        if problem := warn_action_problem(guild, session, current.action):
            return _redirect(f"{back}?error={quote(problem)}")
        try:
            # 認可に使った `current` の世代と、送信された世代を一致させる（読み取ったあとに
            # 別の管理者が処置を変えていたら、認可した処置と実際に ON になる処置が食い違う）。
            revision = warn_form_revision(form)
        except ValueError as error:
            return warn_rule_error(back, error)
        target = requested == "on"
        if target == current.enabled:
            return _redirect(
                f"{back}?error={quote('すでに ' + ('ON' if current.enabled else 'OFF') + ' です（ほかの操作で変更された可能性があります）。画面を再読み込みしてください。')}"
            )
        if revision != current.revision:
            return _redirect(
                f"{back}?error={quote('ほかの操作でこのルールが変更されました。画面を読み込み直してから、もう一度お試しください。')}"
            )
        try:
            rule, _changes = await warn_service.update_rule(
                database,
                guild_id,
                rule_id,
                enabled=target,
                updated_by=_to_int(session.user_id),
                expected_revision=current.revision,
            )
        except (ValueError, TypeError) as error:
            return warn_rule_error(back, error)
        await record_module_change(
            database,
            guild_id,
            session,
            action="warn_rule.toggle",
            event_type="warn_rule_admin_action",
            summary=f"警告ルールを {'ON' if rule.enabled else 'OFF'}: #{rule.id}",
            target_id=rule.id,
            changes=[f"状態: {'ON' if current.enabled else 'OFF'} → {'ON' if rule.enabled else 'OFF'}"],
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/warn/{rule_id}/delete")
    async def warn_rule_delete(request: Request, guild_id: int, rule_id: int, session: Session = Depends(page_session)):
        """警告ルールを削除する（発動の記録は残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/warn"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        current = await warn_service.get_rule(database, guild_id, rule_id)
        if current is None:
            return _redirect(f"{back}?error={quote('ルールが見つかりません（削除された可能性があります）。')}")
        # 削除も、追加・編集・ON/OFF と同じくその処置の Discord 権限を求める
        # （`manage_guild` だけの人が、自分では実行できない処置のルールを消せないように）。
        if problem := warn_action_problem(guild, session, current.action):
            return warn_rule_error(back, ValueError(problem))
        try:
            revision = warn_form_revision(form)
        except ValueError as error:
            return warn_rule_error(back, error)
        if revision != current.revision:
            # 削除も、認可に使った `current` の世代と送信された世代を一致させる（読み取った
            # あとに処置が変わっていたら、認可していない処置のルールを消さない）。
            return _redirect(
                f"{back}?error={quote('ほかの操作でこのルールが変更されました。画面を読み込み直してから、もう一度お試しください。')}"
            )
        removed = await warn_service.delete_rule(database, guild_id, rule_id, expected_revision=current.revision)
        if not removed:
            latest = await warn_service.get_rule(database, guild_id, rule_id)
            if latest is not None:
                return _redirect(
                    f"{back}?error={quote('ほかの操作でこのルールが変更されました。画面を読み込み直してから、もう一度お試しください。')}"
                )
            return _redirect(
                f"{back}?error={quote('削除できませんでした（ほかの操作で削除された可能性があります）。')}"
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="warn_rule.delete",
            event_type="warn_rule_admin_action",
            summary=f"警告ルールを削除: #{current.id}",
            target_id=rule_id,
            changes=[f"削除: {current.label}"],
        )
        return _redirect(f"{back}?saved=1")

    return router
