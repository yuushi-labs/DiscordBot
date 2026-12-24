"""荒らし対策の状況ページ（ロックダウン・Bot/Webhook 監視の許可リスト）。

Discord の `/panic`・`/antiraid`・`/antibot` と同じ情報を画面でも確認できるようにする。
**処置そのものは Discord のコマンドから行う**（誤操作を避けるため、この画面は読み取り専用）。
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import antinuke, bot_bridge, bot_guard, guild_settings, role_validation, tuning
from services import lockdown as lockdown_service
from services.revision import RevisionConflict, current_revision, normalize_revision
from web.auth import Session
from web.deps import WebDeps
from web.redirects import _redirect
from web.route_helpers import ADMIN_ONLY_ERROR, can_manage_server, record_module_change, run_bot_action

# Discord 側の現在値を取りに行く Bot アクションを待つ上限（秒）。固まっても画面は表示する。
INCIDENT_STATUS_TIMEOUT_SECONDS = 2.0

# `bot_guard_events.kind` の表示名（`services/bot_guard.py` の定数と対応）。
KIND_LABELS: dict[str, str] = {
    bot_guard.KIND_BOT_ADD: "不正な Bot の追加",
    bot_guard.KIND_WEBHOOK: "外部 Webhook の投稿",
    bot_guard.KIND_BOT_MESSAGE: "外部 Bot の投稿",
}


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/antiraid", response_class=HTMLResponse)
    async def antiraid_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        settings = await guild_settings.get_settings(database, guild_id)
        active_lockdown = await lockdown_service.get_active(database, guild_id)
        events = await bot_guard.recent_events(database, guild_id=guild_id, limit=20)
        status = bot_bridge.snapshot_status()
        bot_online = bool(status["ready"])
        # 切断中・スナップショットが古いときは、キャッシュされた名前を現在の値として出さない。
        snapshot = (bot_bridge.find_guild(guild_id) or {}) if bot_online else {}
        channel_names = {
            int(channel["id"]): str(channel.get("name") or channel["id"])
            for channel in snapshot.get("channels") or []
            if channel.get("id") is not None
        }
        role_names = {
            int(role["id"]): str(role.get("name") or role["id"])
            for role in snapshot.get("roles") or []
            if role.get("id") is not None
        }

        def channel_label(channel_id: Any) -> str:
            try:
                key = int(channel_id)
            except (TypeError, ValueError):
                return "—"
            name = channel_names.get(key)
            return f"#{name}" if name else f"ID {key}"

        def role_label(role_id: Any) -> str:
            try:
                key = int(role_id)
            except (TypeError, ValueError):
                return "—"
            name = role_names.get(key)
            return f"@{name}" if name else f"ID {key}"

        recent = [
            {
                **event,
                "kind_label": KIND_LABELS.get(event["kind"], event["kind"]),
                "channel_label": channel_label(event["channel_id"]) if event.get("channel_id") else "—",
            }
            for event in events
        ]
        # Discord 側の一時停止・DM 制限の現在値（Bot 起動中にだけ取得する。取れなくても画面は出す）。
        incident_live: dict[str, Any] | None = None
        incident_live_error: str | None = None
        if bot_online and bot_bridge.has_action_runner():
            try:
                status_result = await asyncio.wait_for(
                    run_bot_action("antiraid.incident_status", {"guild_id": guild_id}),
                    timeout=INCIDENT_STATUS_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                status_result = {"ok": False, "reason": "Discord の状態取得がタイムアウトしました。"}
            if status_result.get("ok"):
                incident_live = {
                    "invites_paused_until": status_result.get("invites_paused_until"),
                    "dms_paused_until": status_result.get("dms_paused_until"),
                }
            else:
                incident_live_error = str(status_result.get("reason") or "状態を取得できませんでした。")
        incident_pending = lockdown_service.incident_action_labels(
            active_lockdown.incident_actions.pending if active_lockdown is not None else []
        )
        incident_until = active_lockdown.incident_actions.until if active_lockdown is not None else None
        incident_applied = bool(active_lockdown is not None and active_lockdown.incident_actions.applied)
        # Anti-Nuke 追加トリガーの設定は管理者（Administrator）だけが変更できる（Discord の `/antinuke` と同じ）。
        can_admin = role_validation.can_use_permission(guild, "administrator", dev=session.dev)
        extra_triggers = [
            {
                "action": action,
                "label": antinuke.describe_action(action),
                "threshold": threshold,
                "window": tuning.ANTINUKE_WINDOW_SECONDS,
            }
            for action, threshold in antinuke.EXTRA_THRESHOLDS.items()
        ]
        return render(
            request,
            "antiraid.html",
            session=session,
            guild=guild,
            active="antiraid",
            settings=settings,
            lockdown=active_lockdown,
            recent=recent,
            allowed_bots=[{"id": bot_id, "label": f"ID {bot_id}"} for bot_id in settings.allowed_bot_ids],
            allowed_webhooks=[
                {"id": webhook_id, "label": f"ID {webhook_id}"} for webhook_id in settings.allowed_webhook_ids
            ],
            exempt_channels=[
                {"id": channel_id, "label": channel_label(channel_id)}
                for channel_id in settings.bot_guard_exempt_channel_ids
            ],
            log_channel_label=channel_label(settings.log_channel_id) if settings.log_channel_id else "未設定",
            bot_online=bot_online,
            incident_live=incident_live,
            incident_live_error=incident_live_error,
            incident_pending=incident_pending,
            incident_until=incident_until,
            incident_applied=incident_applied,
            panicked=request.query_params.get("panicked"),
            released=request.query_params.get("released"),
            incident_saved=request.query_params.get("incident_saved"),
            incident_cleared=request.query_params.get("incident_cleared"),
            incident_skipped=request.query_params.get("incident_skipped"),
            incident_nothing=request.query_params.get("incident_nothing"),
            antinuke_saved=request.query_params.get("antinuke_saved"),
            can_admin=can_admin,
            extra_triggers=extra_triggers,
            revision=current_revision(settings.updated_at),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/antiraid/panic")
    async def antiraid_panic(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """Web から緊急ロックダウンを開始する（状態を DB に保存し、監査ログに残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        if not bot_bridge.has_action_runner():
            return _redirect(
                f"/guilds/{guild_id}/antiraid?error={quote('Bot が起動していないため緊急ロックダウンを開始できません。')}"
            )
        # Bot が動いているときは、実際のチャンネル権限も止める（`/panic` と同じ処理）。
        # ギルドが opt-in していれば、Discord 純正の招待停止・DM 制限もあわせて設定される。
        result = await run_bot_action(
            "antiraid.panic",
            {"guild_id": guild_id, "actor_id": session.user_id, "actor_name": session.name},
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "緊急ロックダウンを開始できませんでした。")
            return _redirect(f"/guilds/{guild_id}/antiraid?error={quote(reason)}")
        locked = result.get("locked")
        total = result.get("total")
        incident_error = result.get("incident_error")
        attempted_keys = [
            str(key)
            for key in result.get("incident_attempted") or []
            if str(key) in lockdown_service.INCIDENT_ACTION_KEYS
        ]
        failed_keys = attempted_keys or list(lockdown_service.INCIDENT_ACTION_KEYS)
        failed_text = "・".join(lockdown_service.incident_action_labels(failed_keys)) or "招待の一時停止・DM 制限"
        existing_keys = [key for key in lockdown_service.INCIDENT_ACTION_KEYS if key not in failed_keys]
        existing_text = "・".join(lockdown_service.incident_action_labels(existing_keys))
        changes = ["緊急ロックダウン: 解除済み → 実行中"]
        if isinstance(locked, int) and isinstance(total, int):
            changes.append(f"ロック対象: {locked}/{total} チャンネル")
        if result.get("incident_applied"):
            until = str(result.get("incident_until") or "")
            changes.append(f"招待の一時停止・DM 制限: 設定（{until or '期限不明'} まで）")
        elif incident_error:
            change = f"{failed_text}: 適用できませんでした（{incident_error}）"
            if existing_text:
                change += f" / すでに設定済みの{existing_text}は変更なし"
            changes.append(change)
        elif result.get("incident_skipped"):
            changes.append("招待の一時停止・DM 制限: Discord 側ですでに設定済みのため変更なし")
        await record_module_change(
            database,
            guild_id,
            session,
            action="antiraid.panic",
            event_type="antiraid_panic",
            summary="Web から緊急ロックダウンを開始",
            changes=changes,
        )
        warnings: list[str] = []
        if isinstance(locked, int) and isinstance(total, int) and locked < total:
            warnings.append(
                f"{locked}/{total} チャンネルのみロックしました。残りのチャンネルの権限を確認してください。"
            )
        if incident_error:
            warning = f"{failed_text}は適用できませんでした: {incident_error}"
            if existing_text:
                warning += f"（すでに Discord 側で設定済みの{existing_text}には触れていません）"
            warnings.append(warning)
        if warnings:
            warn = " ".join(warnings)
            return _redirect(f"/guilds/{guild_id}/antiraid?panicked=1&error={quote(warn)}")
        return _redirect(f"/guilds/{guild_id}/antiraid?panicked=1")

    @router.post("/guilds/{guild_id}/antiraid/unpanic")
    async def antiraid_unpanic(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """Web から緊急ロックダウンを解除する（状態を DB に保存し、監査ログに残す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        incident_cleared = False
        incident_cleared_keys: list[str] = []
        incident_skipped_list: list[str] = []
        if bot_bridge.has_action_runner():
            result = await run_bot_action(
                "antiraid.unpanic",
                {"guild_id": guild_id, "actor_id": session.user_id, "actor_name": session.name},
            )
            incident_cleared = bool(result.get("incident_cleared"))
            incident_cleared_keys = [str(key) for key in result.get("incident_cleared_keys") or []]
            incident_skipped_list = [str(key) for key in result.get("incident_skipped") or []]
            if not result.get("ok"):
                if result.get("partial"):
                    partial_changes = [
                        f"復元: {result.get('restored', 0)} 件 / 未復元: {result.get('remaining', 0)} 件",
                    ]
                    if result.get("incident_cleared_keys"):
                        cleared_partial = lockdown_service.incident_action_labels(
                            [str(key) for key in result.get("incident_cleared_keys") or []]
                        )
                        partial_changes.append("招待停止・DM 制限: 解除 " + "・".join(cleared_partial))
                    if result.get("incident_pending"):
                        pending_labels = lockdown_service.incident_action_labels(
                            [str(key) for key in result.get("incident_pending") or []]
                        )
                        partial_changes.append("招待停止・DM 制限: 未解除 " + ("・".join(pending_labels) or "あり"))
                    if incident_skipped_list:
                        skipped_partial = lockdown_service.incident_action_labels(incident_skipped_list)
                        partial_changes.append(
                            "招待停止・DM 制限: 外部で変更/解除されていたため未解除（スキップ） "
                            + "・".join(skipped_partial)
                        )
                    reason_text = str(result.get("reason") or "")
                    if reason_text:
                        partial_changes.append(f"理由: {reason_text}")
                    await record_module_change(
                        database,
                        guild_id,
                        session,
                        action="antiraid.unpanic",
                        event_type="antiraid_panic",
                        summary="Web から緊急ロックダウンを一部解除",
                        changes=partial_changes,
                    )
                reason = str(result.get("reason") or "緊急ロックダウンを解除できませんでした。")
                return _redirect(f"/guilds/{guild_id}/antiraid?error={quote(reason)}")
        else:
            async with lockdown_service.guild_lock(guild_id):
                active = await lockdown_service.get_active(database, guild_id)
                if active is None:
                    return _redirect(
                        f"/guilds/{guild_id}/antiraid?error={quote('緊急ロックダウンは実行されていません。')}"
                    )
                if active.previous or active.incident_actions.pending:
                    return _redirect(
                        f"/guilds/{guild_id}/antiraid?error={quote('復元すべきチャンネル権限か Discord 側の招待停止・DM 制限が残っているため、Bot を起動するか Discord で /panic off を実行してください。')}"
                    )
                await lockdown_service.finish(database, guild_id)
        release_changes = ["緊急ロックダウン: 実行中 → 解除済み"]
        cleared_labels = lockdown_service.incident_action_labels(incident_cleared_keys)
        if cleared_labels:
            release_changes.append("招待の一時停止・DM 制限を解除: " + "・".join(cleared_labels))
        elif incident_cleared:
            release_changes.append("招待の一時停止・DM 制限を解除")
        if incident_skipped_list:
            skipped_labels = lockdown_service.incident_action_labels(incident_skipped_list)
            release_changes.append(
                "招待の一時停止・DM 制限: 外部で変更/解除されていたため未解除（スキップ）: " + "・".join(skipped_labels)
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="antiraid.unpanic",
            event_type="antiraid_panic",
            summary="Web から緊急ロックダウンを解除",
            changes=release_changes,
        )
        redirect_params = ["released=1"]
        if incident_skipped_list:
            redirect_params.append("incident_skipped=1")
        return _redirect(f"/guilds/{guild_id}/antiraid?{'&'.join(redirect_params)}")

    @router.post("/guilds/{guild_id}/antiraid/antinuke-settings")
    async def antiraid_antinuke_settings(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """Anti-Nuke 追加トリガーの検知・自動処罰（opt-in）を保存する（管理者限定）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not role_validation.can_use_permission(guild, "administrator", dev=session.dev):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        back = f"/guilds/{guild_id}/antiraid"
        # 画面を開いた時点の世代（revision）を必須にし、別の管理者やコマンドでの変更を
        # 古いフォームで巻き戻さない（同時編集は RevisionConflict → 読み直しを案内）。
        expected_revision = normalize_revision(form.get("revision"))
        if expected_revision is None:
            return _redirect(
                f"{back}?error={quote('画面の状態を確認できませんでした。読み込み直してから、もう一度お試しください。')}"
            )
        current = await guild_settings.get_settings(database, guild_id)
        try:
            detection = role_validation.flag_enabled(form.get("extra_detection"))
            punish = role_validation.flag_enabled(form.get("extra_punish"))
            await guild_settings.update_settings(
                database,
                guild_id,
                antinuke_extra_detection_enabled=detection,
                antinuke_extra_punish_enabled=punish,
                expected_revision=expected_revision,
            )
        except RevisionConflict as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        # 監査ログの before/after は保存トランザクションが確定した値（current → 保存値）から作る。
        changes: list[str] = []
        if detection != current.antinuke_extra_detection_enabled:
            changes.append(
                f"追加トリガーの検知: {'ON' if current.antinuke_extra_detection_enabled else 'OFF'} → "
                f"{'ON' if detection else 'OFF'}"
            )
        if punish != current.antinuke_extra_punish_enabled:
            changes.append(
                f"追加トリガーの自動処罰: {'ON' if current.antinuke_extra_punish_enabled else 'OFF'} → "
                f"{'ON' if punish else 'OFF'}"
            )
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="antiraid.antinuke_settings",
                event_type="antiraid_antinuke_settings",
                summary="Anti-Nuke 追加トリガーの設定を変更",
                changes=changes,
            )
        return _redirect(f"{back}?antinuke_saved=1")

    @router.post("/guilds/{guild_id}/antiraid/incident-settings")
    async def antiraid_incident_settings(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """パニック時の招待停止・DM 制限（Incident Actions）の opt-in 設定と期限を保存する。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        try:
            enabled = role_validation.flag_enabled(form.get("enabled"))
            raw_hours = form.get("hours")
            if raw_hours in (None, ""):
                hours = current.panic_incident_actions_hours
            else:
                hours = lockdown_service.coerce_incident_hours(raw_hours)
            await guild_settings.update_settings(
                database,
                guild_id,
                panic_incident_actions_enabled=enabled,
                panic_incident_actions_hours=hours,
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/antiraid?error={quote(str(error))}")
        changes = [
            f"パニック時の招待一時停止・DM 制限: "
            f"{'ON' if current.panic_incident_actions_enabled else 'OFF'} → {'ON' if enabled else 'OFF'}",
            f"期限: {current.panic_incident_actions_hours} 時間 → {hours} 時間",
        ]
        await record_module_change(
            database,
            guild_id,
            session,
            action="antiraid.incident_settings",
            event_type="antiraid_incident_settings",
            summary="パニック時の追加アクション（Incident Actions）の設定を変更",
            changes=changes,
        )
        return _redirect(f"/guilds/{guild_id}/antiraid?incident_saved=1")

    @router.post("/guilds/{guild_id}/antiraid/incident-clear")
    async def antiraid_incident_clear(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """Moriq が設定した招待停止・DM 制限だけを Web から手動で解除する（チャンネルは触らない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        if not bot_bridge.has_action_runner():
            return _redirect(
                f"/guilds/{guild_id}/antiraid?error={quote('Bot が起動していないため、招待停止・DM 制限を解除できません。')}"
            )
        result = await run_bot_action(
            "antiraid.incident_clear",
            {"guild_id": guild_id, "actor_id": session.user_id, "actor_name": session.name},
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "招待停止・DM 制限を解除できませんでした。")
            await record_module_change(
                database,
                guild_id,
                session,
                action="antiraid.incident_clear",
                event_type="antiraid_panic",
                summary="Web から招待停止・DM 制限の解除（失敗）",
                changes=[f"失敗: {reason}"],
            )
            return _redirect(f"/guilds/{guild_id}/antiraid?error={quote(reason)}")
        if result.get("nothing"):
            return _redirect(f"/guilds/{guild_id}/antiraid?incident_nothing=1")
        cleared_labels = lockdown_service.incident_action_labels([str(key) for key in result.get("cleared") or []])
        skipped_labels = lockdown_service.incident_action_labels([str(key) for key in result.get("skipped") or []])
        change_lines = [f"解除: {'・'.join(cleared_labels) or 'なし'}"]
        if skipped_labels:
            change_lines.append(f"外部で変更/解除されていたため未解除（スキップ）: {'・'.join(skipped_labels)}")
        if result.get("channels_locked"):
            change_lines.append("チャンネルのロックダウンは継続中")
        await record_module_change(
            database,
            guild_id,
            session,
            action="antiraid.incident_clear",
            event_type="antiraid_panic",
            summary="Web から招待停止・DM 制限を解除",
            changes=change_lines,
        )
        redirect_params = []
        if cleared_labels:
            redirect_params.append("incident_cleared=1")
        if skipped_labels:
            redirect_params.append("incident_skipped=1")
        if not redirect_params:
            redirect_params.append("incident_nothing=1")
        return _redirect(f"/guilds/{guild_id}/antiraid?{'&'.join(redirect_params)}")

    return router
