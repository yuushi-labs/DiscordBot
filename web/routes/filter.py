"""NGワードフィルタ（`/guilds/{id}/filter`）の設定画面。

ギルドごとの ON/OFF・一致したときの処置・除外ロール/チャンネル・単語/フレーズの
一括追加と削除・正規表現の追加・判定テストを、Discord の `/filter` と同じ
`services/ngword.py` で読み書きする。設定の保存は CSRF・権限の再照会・`revision`
楽観ロック・監査記録付き。本文そのものは保存しない（判定テストの入力も保存しない）。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from services import bot_bridge, guild_settings, role_validation
from services import ngword as ngword_service
from services import ngword_automod as automod_service
from services.revision import RevisionConflict, current_revision, normalize_revision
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
    ADMIN_ONLY_ERROR,
    audit_context,
    can_manage_server,
    record_module_change,
    run_bot_action,
)

FILTER_LABELS: dict[str, str] = {
    "enabled": "有効/無効",
    "action": "一致したときの処置",
    "excluded_role_ids": "除外ロール",
    "excluded_channel_ids": "除外チャンネル",
}

AUTOMOD_LABELS: dict[str, str] = {
    "enabled": "Discord AutoMod の自動同期",
}

# 画面の一言メッセージ用（HTML に埋め込む前に Jinja の自動エスケープを通す）。
MAX_WORDS_INPUT_CHARS = 20000


def _revision_value(payload: dict[str, Any]) -> str | None:
    value = payload.pop("revision", None)
    alias = payload.pop("updated_at", None)
    if value is None:
        value = alias
    return normalize_revision(value)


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
    client_ip = deps.client_ip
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
        current = await ngword_service.get_settings(database, guild_id)
        counts = await ngword_service.count_entries(database, guild_id)
        entries = await ngword_service.list_entries(database, guild_id)
        words = [entry for entry in entries if entry.kind == ngword_service.KIND_WORD]
        regexes = [entry for entry in entries if entry.kind == ngword_service.KIND_REGEX]
        guild_settings_row = await guild_settings.get_settings(database, guild_id)
        automod = await automod_service.get_settings(database, guild_id)
        snapshot = _snapshot_for(guild_id)
        roles = (snapshot or {}).get("roles") or []
        channels = (snapshot or {}).get("channels") or []
        role_map = _snapshot_role_map(snapshot)
        return {
            "session": session,
            "guild": guild,
            "active": "filter",
            "can_edit": can_manage_server(guild, session),
            "settings": current,
            "counts": counts,
            "words": words,
            "regexes": regexes,
            "guild_dry_run": guild_settings_row.dry_run,
            "roles": roles,
            "extra_roles": _extra_role_options(current.excluded_role_ids, list(role_map.values())),
            "channel_options": _channel_options(channels, current.excluded_channel_ids),
            "bot_online": snapshot is not None,
            "action_labels": ngword_service.ACTION_LABELS,
            "action_descriptions": ngword_service.ACTION_DESCRIPTIONS,
            "max_words": ngword_service.MAX_WORDS,
            "max_regexes": ngword_service.MAX_REGEXES,
            "max_word_length": ngword_service.MAX_WORD_LENGTH,
            "max_regex_length": ngword_service.MAX_REGEX_LENGTH,
            "min_word_length": ngword_service.MIN_WORD_LENGTH,
            "max_excluded_roles": ngword_service.MAX_EXCLUDED_ROLES,
            "max_excluded_channels": ngword_service.MAX_EXCLUDED_CHANNELS,
            "max_test_chars": ngword_service.MAX_TEST_CHARS,
            "test_result": test_result,
            "test_text": test_text,
            "automod": automod,
            "automod_rule_name": automod_service.AUTOMOD_RULE_NAME,
            "automod_skip_labels": automod_service.SKIP_REASON_LABELS,
            "automod_max_keywords": automod_service.MAX_KEYWORDS_TOTAL,
            "automod_max_keyword_length": automod_service.MAX_KEYWORD_LENGTH,
            "automod_max_exempt_roles": automod_service.MAX_EXEMPT_ROLES,
            "automod_max_exempt_channels": automod_service.MAX_EXEMPT_CHANNELS,
            "bot_running": bot_bridge.has_action_runner(),
            "saved": request.query_params.get("saved"),
            "notice": request.query_params.get("notice"),
            "error": request.query_params.get("error"),
            "error_field": request.query_params.get("field"),
            "sync_notice": request.query_params.get("sync_notice"),
            "sync_error": request.query_params.get("sync_error"),
        }

    def _snapshot_for(guild_id: int) -> dict[str, Any] | None:
        status = bot_bridge.snapshot_status()
        if not status["ready"]:
            return None
        return bot_bridge.find_guild(guild_id)

    def _manage_error(guild_id: int) -> RedirectResponse:
        message = "この設定の変更は「サーバー管理」または管理者（Administrator）権限が必要です。"
        return _redirect(f"/guilds/{guild_id}/filter?error={quote(message)}")

    def _back_with_sync(
        guild_id: int,
        *,
        saved: bool = False,
        notice: str | None = None,
        sync_notice: str | None = None,
        sync_error: str | None = None,
    ) -> str:
        """保存・同期結果をURLのパラメータにして `/filter` 画面へ戻る。"""
        params: dict[str, str] = {}
        if saved:
            params["saved"] = "1"
        if notice:
            params["notice"] = notice
        if sync_notice:
            params["sync_notice"] = sync_notice
        if sync_error:
            params["sync_error"] = sync_error
        query = urlencode(params)
        return f"/guilds/{guild_id}/filter" + (f"?{query}" if query else "")

    async def _auto_sync_after_change(
        request: Request, guild_id: int, session: Session
    ) -> tuple[str | None, str | None]:
        """自動同期が ON のときだけ、Web での変更の後に Bot 側で同期する。

        戻り値は `(通知, エラー)`。保存自体はすでに確定しているため、同期の失敗で保存を
        失敗扱いにはせず、画面に警告として出す。
        """
        database = db(request)
        automod = await automod_service.get_settings(database, guild_id)
        if not automod.enabled:
            return None, None
        if not bot_bridge.has_action_runner():
            return None, "Discord AutoMod の自動同期を実行できませんでした（Bot が起動していません）。"
        result = await run_bot_action(
            "ngword.automod_sync",
            {"guild_id": guild_id, "actor_id": _to_int(session.user_id), "actor_name": session.name},
        )
        if result.get("ok"):
            action = str(result.get("action") or "")
            if action == "deleted":
                return "Discord AutoMod 自動同期: 同期できる単語がないため管理ルールを削除しました。", None
            if action == "unchanged":
                return None, None
            message = f"Discord AutoMod 自動同期: {int(result.get('synced_count') or 0)} 語を同期しました"
            if result.get("skipped_count"):
                message += f"（スキップ {int(result.get('skipped_count') or 0)} 件）"
            return message + "。", None
        return None, f"Discord AutoMod 自動同期に失敗しました: {result.get('reason') or '不明なエラー'}"

    @router.get("/guilds/{guild_id}/filter", response_class=HTMLResponse)
    async def filter_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        context = await page_context(request, guild, session, guild_id)
        return render(request, "filter.html", **context)

    @router.post("/guilds/{guild_id}/filter/settings")
    async def filter_settings_save(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/filter"
        try:
            current = await ngword_service.get_settings(database, guild_id)
            enabled = role_validation.flag_enabled(form.get("enabled"))
            action_raw = form.get("action")
            action = ngword_service.validate_action(action_raw) if action_raw not in (None, "") else current.action
            excluded_roles = _form_id_list(form, "excluded_role_ids", field_name="除外ロール")
            excluded_channels = _form_id_list(form, "excluded_channel_ids", field_name="除外チャンネル")
            fields: dict[str, Any] = {
                "enabled": enabled,
                "action": action,
                "excluded_role_ids": excluded_roles,
                "excluded_channel_ids": excluded_channels,
            }
            revision = _revision_value(payload)
            changes: dict[str, tuple[object, object]] = {}
            await ngword_service.update_settings(
                database,
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "filter.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {
                            "enabled": current.enabled,
                            "action": current.action,
                            "excluded_role_ids": list(current.excluded_role_ids),
                            "excluded_channel_ids": list(current.excluded_channel_ids),
                        },
                        "changes": fields,
                    },
                },
                expected_revision=revision,
                changes=changes,
                **fields,
            )
        except RevisionConflict as error:
            latest = await ngword_service.get_settings(database, guild_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=current_revision(latest.updated_at),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        sync_notice: str | None = None
        sync_error: str | None = None
        if changes:
            lines = _change_lines(
                FILTER_LABELS,
                {key: {"old": before, "new": after} for key, (before, after) in changes.items()},
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="filter.update",
                event_type="ngword_admin_action",
                summary="NGワードフィルタの設定を変更",
                changes=lines,
                dashboard_log=False,
            )
            # ルールの有効状態・除外は Discord AutoMod の内容にも影響する。
            if any(key in changes for key in ("enabled", "excluded_role_ids", "excluded_channel_ids")):
                sync_notice, sync_error = await _auto_sync_after_change(request, guild_id, session)
        return _redirect(_back_with_sync(guild_id, saved=True, sync_notice=sync_notice, sync_error=sync_error))

    @router.post("/guilds/{guild_id}/filter/words")
    async def filter_words_add(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/filter"
        raw_words = str(form.get("words") or "")
        if len(raw_words) > MAX_WORDS_INPUT_CHARS:
            return _redirect(
                f"{back}?error={quote(f'一度に追加できる入力は {MAX_WORDS_INPUT_CHARS} 文字以内にしてください。')}"
            )
        try:
            result = await ngword_service.add_words(
                database,
                guild_id,
                raw_words,
                created_by=_to_int(session.user_id),
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if result.added:
            await record_module_change(
                database,
                guild_id,
                session,
                action="filter.words_add",
                event_type="ngword_admin_action",
                summary=f"NGワードを {len(result.added)} 語追加",
                changes=[f"追加 #{entry.id}: {entry.pattern}" for entry in result.added[:20]],
                dashboard_log=True,
            )
        parts: list[str] = []
        if result.added:
            parts.append(f"{len(result.added)} 語を追加しました")
        if result.duplicates:
            parts.append(f"重複 {len(result.duplicates)} 語")
        if result.rejected:
            reason = result.rejected[0][1]
            parts.append(f"追加できなかったもの {len(result.rejected)} 語（例: {reason}）")
        if result.added:
            notice = "・".join(parts)
            sync_notice, sync_error = await _auto_sync_after_change(request, guild_id, session)
            return _redirect(
                _back_with_sync(guild_id, saved=True, notice=notice, sync_notice=sync_notice, sync_error=sync_error)
            )
        if parts:
            return _redirect(f"{back}?{urlencode({'notice': '・'.join(parts)})}")
        return _redirect(f"{back}?notice={quote('追加できる単語がありませんでした。')}")

    @router.post("/guilds/{guild_id}/filter/regex")
    async def filter_regex_add(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/filter"
        pattern = str(form.get("pattern") or "")
        try:
            entry = await ngword_service.add_regex(
                database,
                guild_id,
                pattern,
                created_by=_to_int(session.user_id),
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="filter.regex_add",
            event_type="ngword_admin_action",
            summary="NGワードの正規表現を追加",
            changes=[f"追加 #{entry.id}: {entry.pattern}"],
            dashboard_log=True,
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/filter/delete")
    async def filter_entry_delete(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/filter"
        entry_id = _to_int(form.get("entry_id"))
        if entry_id is None or entry_id < 1:
            return _redirect(f"{back}?error={quote('削除する項目を確認できませんでした。画面を読み直してください。')}")
        removed = await ngword_service.remove_entry(database, guild_id, entry_id)
        if removed is None:
            return _redirect(
                f"{back}?error={quote('その項目は見つかりませんでした（すでに削除されている可能性があります）。')}"
            )
        label = ngword_service.KIND_LABELS.get(removed.kind, removed.kind)
        await record_module_change(
            database,
            guild_id,
            session,
            action="filter.entry_remove",
            event_type="ngword_admin_action",
            summary=f"NGワードを削除（{label}）",
            changes=[f"削除 #{removed.id}: {removed.pattern}"],
            dashboard_log=True,
        )
        sync_notice: str | None = None
        sync_error: str | None = None
        if removed.kind == ngword_service.KIND_WORD:
            sync_notice, sync_error = await _auto_sync_after_change(request, guild_id, session)
        return _redirect(_back_with_sync(guild_id, saved=True, sync_notice=sync_notice, sync_error=sync_error))

    @router.post("/guilds/{guild_id}/filter/test", response_class=HTMLResponse, response_model=None)
    async def filter_test(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> HTMLResponse | RedirectResponse:
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _redirect(f"/guilds/{guild_id}/filter?error={quote(ADMIN_ONLY_ERROR)}")
        text = str(form.get("text") or "")
        back = f"/guilds/{guild_id}/filter"
        if len(text) > ngword_service.MAX_TEST_CHARS:
            return _redirect(
                f"{back}?error={quote(f'テストできる文章は {ngword_service.MAX_TEST_CHARS} 文字以内にしてください。')}"
            )
        database = db(request)
        current = await ngword_service.get_settings(database, guild_id)
        entries = await ngword_service.list_entries(database, guild_id)
        entry = ngword_service.match_entries(entries, text)
        normalized = ngword_service.normalize_preview(text)
        guild_settings_row = await guild_settings.get_settings(database, guild_id)
        test_result: dict[str, Any] = {
            "matched": entry is not None,
            "entry_id": entry.id if entry is not None else None,
            "kind_label": ngword_service.KIND_LABELS.get(entry.kind, entry.kind) if entry is not None else "",
            "pattern": entry.pattern if entry is not None else None,
            "word_normalized": normalized[0],
            "regex_normalized": normalized[1],
            "enabled": current.enabled,
            "action_label": ngword_service.ACTION_LABELS.get(current.action, current.action),
            "action_description": ngword_service.ACTION_DESCRIPTIONS.get(current.action, ""),
            "dry_run": bool(guild_settings_row.dry_run),
        }
        context = await page_context(request, guild, session, guild_id, test_result=test_result, test_text=text)
        return render(request, "filter.html", **context)

    # -- Discord 純正 AutoMod 同期 -------------------------------------------
    @router.post("/guilds/{guild_id}/filter/automod")
    async def filter_automod_save(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        """自動同期の ON/OFF を保存する（ON にしたときはその場で 1 回同期する）。"""
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/filter"
        try:
            current = await automod_service.get_settings(database, guild_id)
            enabled = role_validation.flag_enabled(form.get("enabled"))
            revision = _revision_value(payload)
            changes: dict[str, tuple[object, object]] = {}
            await automod_service.update_settings(
                database,
                guild_id,
                enabled=enabled,
                audit={
                    "actor": session.name,
                    "action": "filter.automod_toggle",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {"enabled": current.enabled},
                        "changes": {"enabled": enabled},
                    },
                },
                expected_revision=revision,
                changes=changes,
            )
        except RevisionConflict as error:
            latest = await automod_service.get_settings(database, guild_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=current_revision(latest.updated_at),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        sync_notice: str | None = None
        sync_error: str | None = None
        if changes:
            lines = _change_lines(
                AUTOMOD_LABELS,
                {key: {"old": before, "new": after} for key, (before, after) in changes.items()},
            )
            summary = "Discord AutoMod 自動同期の設定を変更"
            await record_module_change(
                database,
                guild_id,
                session,
                action="filter.automod_toggle",
                event_type="ngword_admin_action",
                summary=summary,
                changes=lines,
                dashboard_log=False,
            )
            if enabled:
                if not bot_bridge.has_action_runner():
                    sync_error = "Discord AutoMod の初回同期を実行できませんでした（Bot が起動していません）。"
                else:
                    result = await run_bot_action(
                        "ngword.automod_sync",
                        {"guild_id": guild_id, "actor_id": _to_int(session.user_id), "actor_name": session.name},
                    )
                    if result.get("ok"):
                        action = str(result.get("action") or "")
                        if action == "deleted":
                            sync_notice = "初回同期: 同期できる単語がないため管理ルールを削除しました。"
                        elif action != "unchanged":
                            sync_notice = (
                                f"初回同期: {int(result.get('synced_count') or 0)} 語を Discord AutoMod に同期しました"
                                f"（スキップ {int(result.get('skipped_count') or 0)} 件）。"
                            )
                    else:
                        sync_error = (
                            "初回同期に失敗しました: "
                            + str(result.get("reason") or "不明なエラー")
                            + "（自動同期の設定は保存されています）"
                        )
        return _redirect(_back_with_sync(guild_id, saved=True, sync_notice=sync_notice, sync_error=sync_error))

    @router.post("/guilds/{guild_id}/filter/automod/sync")
    async def filter_automod_sync(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        """NGワードを Discord AutoMod へ今すぐ同期する（Bot 側の同じ処理を呼ぶ）。"""
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        result = await run_bot_action(
            "ngword.automod_sync",
            {"guild_id": guild_id, "actor_id": _to_int(session.user_id), "actor_name": session.name},
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "Discord AutoMod と同期できませんでした。")
            await record_module_change(
                database,
                guild_id,
                session,
                action="filter.automod_sync",
                event_type="ngword_admin_action",
                summary="Web から Discord AutoMod と同期（失敗）",
                changes=[f"失敗: {reason}"],
                dashboard_log=True,
                audit_event=False,
            )
            return _redirect(_back_with_sync(guild_id, sync_error=reason))
        action = str(result.get("action") or "")
        if action == "deleted":
            notice = "照合できる単語がないため、管理ルールを削除しました。"
            lines = [notice]
        elif action == "unchanged":
            notice = "照合できる単語がなく、変更はありません。"
            lines = [notice]
        else:
            synced = int(result.get("synced_count") or 0)
            skipped = int(result.get("skipped_count") or 0)
            notice = f"{synced} 語を Discord AutoMod に同期しました（スキップ {skipped} 件）。"
            lines = [f"同期: {synced} 語（ルール ID {result.get('rule_id')}）", f"スキップ: {skipped} 件"]
            for item in result.get("skipped_detail") or []:
                reason = str(item.get("reason") or "")
                label = automod_service.SKIP_REASON_LABELS.get(reason, reason or "理由不明")
                lines.append(f"{label}: {int(item.get('count') or 0)} 件")
            lines.extend(str(note) for note in (result.get("notes") or []))
        await record_module_change(
            database,
            guild_id,
            session,
            action="filter.automod_sync",
            event_type="ngword_admin_action",
            summary="Web から Discord AutoMod と同期",
            changes=lines,
            dashboard_log=True,
            audit_event=False,
        )
        return _redirect(_back_with_sync(guild_id, sync_notice=notice))

    @router.post("/guilds/{guild_id}/filter/automod/remove")
    async def filter_automod_remove(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> RedirectResponse:
        """Moriq が作成した管理ルールだけを削除する（手動ルールには触れない）。"""
        form = await request.form()
        payload: dict[str, Any] = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            return _manage_error(guild_id)
        database = db(request)
        result = await run_bot_action(
            "ngword.automod_remove",
            {"guild_id": guild_id, "actor_id": _to_int(session.user_id), "actor_name": session.name},
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "Discord AutoMod の管理ルールを削除できませんでした。")
            await record_module_change(
                database,
                guild_id,
                session,
                action="filter.automod_remove",
                event_type="ngword_admin_action",
                summary="Web から Discord AutoMod の管理ルールを削除（失敗）",
                changes=[f"失敗: {reason}"],
                dashboard_log=True,
                audit_event=False,
            )
            return _redirect(_back_with_sync(guild_id, sync_error=reason))
        if result.get("action") == "deleted":
            notice = "Moriq の管理ルールを削除しました（NGワードの登録とフィルタ設定は変わりません）。"
        else:
            notice = "削除する Moriq の管理ルールはありませんでした。"
        await record_module_change(
            database,
            guild_id,
            session,
            action="filter.automod_remove",
            event_type="ngword_admin_action",
            summary="Web から Discord AutoMod の管理ルールを削除",
            changes=[notice],
            dashboard_log=True,
            audit_event=False,
        )
        return _redirect(_back_with_sync(guild_id, sync_notice=notice))

    return router
