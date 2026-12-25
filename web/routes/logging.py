"""監査ログ設定（logging）とバックアップ（backup）のルート。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import backup as backup_service
from services import bot_bridge, dashboard, role_validation
from services import logging as audit_service
from services.settings_validation import require_id as _require_int
from services.settings_validation import require_id_list as _require_int_list
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    BACKUP_LABELS,
    LOGGING_LABELS,
    _change_lines,
    _display_value,
    _to_int,
    channel_id_of,
    excludable_channels,
    format_bytes,
    private_text_channels,
    require_excludable_channel,
    require_private_channel,
    text_channels,
)
from web.log import logger
from web.redirects import _redirect
from web.route_helpers import (
    admin_only_redirect,
    audit_context,
    can_edit_feature,
    check_channel_live,
    record_module_change,
)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/logging", response_class=HTMLResponse)
    async def logging_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """詳細監査ログ（`logging`）の設定画面（`/logging` と同じ項目）。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await audit_service.get_config(database, guild_id)
        # 保存済みの除外チャンネルが一覧に無い（削除済み・未取得）ものだけを別枠で表示する。
        exclusion_choices = excludable_channels(guild_id)
        known = {channel_id_of(item) for item in exclusion_choices}
        return render(
            request,
            "logging.html",
            session=session,
            guild=guild,
            active="logging",
            settings=current,
            can_edit=can_edit_feature(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            events=await audit_service.count_events(database, guild_id),
            private_channels=private_text_channels(guild_id),
            text_channels=text_channels(guild_id),
            excluded_channels=exclusion_choices,
            extra_excluded=[channel_id for channel_id in current.excluded_channel_ids if channel_id not in known],
            retention_min=audit_service.MIN_RETENTION_DAYS,
            retention_max=audit_service.MAX_RETENTION_DAYS,
            event_categories=audit_service.EVENT_CATEGORIES,
            event_category_labels=audit_service.EVENT_CATEGORY_LABELS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/logging")
    async def logging_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "logging")
        database = db(request)
        current = await audit_service.get_config(database, guild_id)
        try:
            enabled = role_validation.flag_enabled(form.get("enabled"))
            channel_id = _require_int(form.get("log_channel_id"), field_name="ログ送信先チャンネル")
            if enabled and channel_id is None:
                if current.enabled and current.log_channel_id is not None:
                    raise ValueError(
                        "送信先を未設定にするには、先に監査ログを OFF にしてください。"
                        "ON のまま送信先を外すと、記録したイベントの送信先が無くなります。"
                    )
                raise ValueError(
                    "監査ログを ON にするには、先に非公開の送信先チャンネルを選んでください。"
                    "`@everyone` が閲覧できないテキストチャンネルだけを指定できます。"
                )
            # ON のまま保存するときも、送信先が公開に変わっていないかを毎回確かめる（fail-closed）。
            # 新しい送信先は OFF のままでも検証する（不適格な宛先を保存しない）。
            # 既存の送信先を変えずに OFF にする操作は許す（ログを止めるために詰まらせない）。
            if channel_id is not None and (enabled or channel_id != current.log_channel_id):
                checked, problem = await check_channel_live("channel.check_private", guild_id, channel_id)
                if checked:
                    if problem is not None:
                        raise ValueError(problem)
                else:
                    require_private_channel(
                        guild_id,
                        channel_id,
                        label="ログ送信先",
                        leak_note="チケットの会話ログや処罰の記録には非公開の情報が含まれるため、",
                    )
            fields: dict[str, Any] = {"enabled": enabled, "log_channel_id": channel_id}
            fields["record_content"] = role_validation.flag_enabled(form.get("record_content"))
            fields["event_categories"] = audit_service.normalize_event_categories(form.getlist("event_categories"))
            # 画面を開いたときの種別一覧（hidden）。他の管理者が先に変えていたら上書きしない。
            expect_categories: list[str] | None = None
            raw_expect = form.get("expect_event_categories")
            if raw_expect is not None:
                expect_categories = audit_service.normalize_event_categories(
                    [part.strip() for part in str(raw_expect).split(",") if part.strip()]
                )
            if form.get("retention_days") not in (None, ""):
                fields["retention_days"] = audit_service.validate_retention(form.get("retention_days"))
            raw_excluded = form.getlist("excluded_channel_ids")
            excluded = _require_int_list(
                raw_excluded[0] if len(raw_excluded) == 1 else raw_excluded,
                field_name="監視から除外するチャンネル",
            )
            if sorted(excluded) != sorted(current.excluded_channel_ids):
                if channel_id is not None and channel_id in excluded:
                    raise ValueError("ログ送信先のチャンネルは監視対象から自動で外れます（除外には指定できません）。")
                # 保存済みの ID はそのまま残せる（削除済み・未取得のチャンネルで保存を詰まらせない）。
                already_saved = set(current.excluded_channel_ids)
                for excluded_id in excluded:
                    if excluded_id in already_saved:
                        continue
                    require_excludable_channel(guild_id, excluded_id, label="監視から除外するチャンネル")
                fields["excluded_channel_ids"] = excluded
            config, changes = await audit_service.save_config(
                database,
                guild_id,
                updated_by=_to_int(session.user_id),
                expect_event_categories=expect_categories,
                **fields,
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/logging?error={quote(str(error))}")
        if changes:
            change_lines = _change_lines(
                LOGGING_LABELS,
                changes,
                describe=lambda key, before, after: (
                    f"保持日数: {_display_value(before)} 日 → {_display_value(after)} 日"
                    if key == "retention_days"
                    else (
                        f"追加で記録する種別: "
                        f"{audit_service.describe_event_categories(before or [])} → "
                        f"{audit_service.describe_event_categories(after or [])}"
                        if key == "event_categories"
                        else None
                    )
                ),
            )
            await record_module_change(database, guild_id, session, action="logging.update", changes=change_lines)
            if current.enabled and not config.enabled:
                # OFF にした操作自体は、OFF 前の設定（記録が有効）で 1 件だけ残す
                # （コマンドの `/logging toggle state:off` と同じ。`allow_disabled` はこの経路専用）。
                try:
                    await audit_service.record_event(
                        database,
                        current,
                        audit_service.LogEvent(
                            event_type="settings_update",
                            actor_id=_to_int(session.user_id),
                            actor_name=session.name,
                            detail={"changes": change_lines},
                        ),
                        allow_disabled=True,
                    )
                except Exception:  # noqa: BLE001 - 記録の失敗で保存結果を変えない
                    logger.exception("監査ログを OFF にした操作を記録できませんでした guild=%s", guild_id)
        return _redirect(f"/guilds/{guild_id}/logging?saved=1")

    @router.get("/guilds/{guild_id}/backup", response_class=HTMLResponse)
    async def backup_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """サーバー構成バックアップの一覧と定期自動保存の設定。

        復元（`/backup restore`）は破壊的でオーナー限定・二段階確認が必要なため、
        この画面には置かずコマンド案内だけを出す。
        """
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await backup_service.get_config(database, guild_id)
        snapshots = await backup_service.list_snapshots(database, guild_id, limit=backup_service.MAX_SLOTS)
        manual, auto = await backup_service.slot_counts(database, guild_id)
        return render(
            request,
            "backup.html",
            session=session,
            guild=guild,
            active="backup",
            settings=current,
            snapshots=[
                {
                    "id": snapshot.id,
                    "kind": snapshot.kind_label,
                    "created_at": snapshot.created_at,
                    "roles": snapshot.role_count,
                    "channels": snapshot.channel_count,
                    "size": format_bytes(snapshot.size_bytes),
                    "created_by": snapshot.created_by,
                }
                for snapshot in snapshots
            ],
            manual_slots=manual,
            auto_slots=auto,
            max_slots=backup_service.MAX_SLOTS,
            interval_min=backup_service.MIN_INTERVAL_HOURS,
            interval_max=backup_service.MAX_INTERVAL_HOURS,
            can_create=bot_bridge.has_action_runner() and bot_bridge.find_guild(guild_id) is not None,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/backup")
    async def backup_create(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """手動バックアップの作成（`/backup create` と同じく Bot のライブ状態から作る）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        await write_guild_access(session, guild_id)
        database = db(request)
        try:
            result = await bot_bridge.run_action(
                "backup.create",
                {
                    "guild_id": guild_id,
                    "actor_id": _to_int(session.user_id),
                    "actor_name": session.name,
                },
            )
        except bot_bridge.BotUnavailable as error:
            return _redirect(f"/guilds/{guild_id}/backup?error={quote(str(error))}")
        except backup_service.BackupLimitReached as error:
            return _redirect(f"/guilds/{guild_id}/backup?error={quote(str(error))}")
        except backup_service.PayloadTooLarge as error:
            return _redirect(f"/guilds/{guild_id}/backup?error={quote(str(error))}")
        except Exception:  # noqa: BLE001 - 予期しない失敗は画面に定型文で返す
            logger.exception("Web からバックアップを作成できませんでした guild=%s", guild_id)
            return _redirect(
                f"/guilds/{guild_id}/backup?error={quote('バックアップを作成できませんでした。時間をおいて、もう一度やり直してください。')}"
            )
        try:
            await dashboard.record(
                database,
                guild_id=guild_id,
                actor=session.name,
                action="backup.create",
                detail={**audit_context(session), "backup": result},
                actor_id=session.user_id,
                dev=session.dev,
            )
        except Exception:  # noqa: BLE001 - 監査記録の失敗で作成結果を変えない
            logger.exception("Web からのバックアップ作成を監査記録に残せませんでした guild=%s", guild_id)
        return _redirect(f"/guilds/{guild_id}/backup?saved=1")

    @router.post("/guilds/{guild_id}/backup/config")
    async def backup_config_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """定期自動保存の ON/OFF と間隔（`/backup auto` と同じ項目）。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        await write_guild_access(session, guild_id)
        database = db(request)
        try:
            auto_enabled = role_validation.flag_enabled(form.get("auto_enabled"))
            interval: int | None = None
            if form.get("interval_hours") not in (None, ""):
                interval = backup_service.validate_interval(form.get("interval_hours"))
            config, changes = await backup_service.save_config(
                database,
                guild_id,
                auto_enabled=auto_enabled,
                interval_hours=interval,
                updated_by=_to_int(session.user_id),
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/backup?error={quote(str(error))}")
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="backup.config",
                event_type="backup_settings_update",
                changes=_change_lines(
                    BACKUP_LABELS,
                    changes,
                    describe=lambda key, before, after: (
                        f"自動保存の間隔: {_display_value(before)} 時間 → {_display_value(after)} 時間"
                        if key == "interval_hours"
                        else None
                    ),
                ),
            )
        return _redirect(f"/guilds/{guild_id}/backup?saved=1")

    return router
