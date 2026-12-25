"""サーバー設定・ウェルカム設定の画面と API ルート。"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import ai_moderation, bot_bridge, guild_settings, heat, ngword_automod, role_validation, tuning, welcome
from services.revision import ABSENT_REVISION, RevisionConflict, current_revision, normalize_revision
from services.settings_validation import normalize_preset_thresholds
from services.settings_validation import require_id as _require_int
from services.settings_validation import require_id_list as _require_int_list
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    STAGE_LABELS,
    WEIGHT_LABELS,
    _extra_role_options,
    _json_body,
    apply_guild_settings,
    field_from_error,
)
from web.redirects import _redirect
from web.route_helpers import (
    AI_FORM_KEYS,
    ai_changes_from_base,
    ai_settings_changed,
    audit_context,
    quarantine_changed,
    role_settings_changed,
    settings_snapshot,
)

logger = logging.getLogger(__name__)

# 変わると Discord AutoMod 同期の内容（有効/無効・除外・通知先）に影響するギルド設定。
_AUTOMOD_SYNC_KEYS = ("dry_run", "log_channel_id", "admin_role_ids", "exempt_role_ids")


async def _autosync_automod_if_needed(
    database: Any,
    guild_id: int,
    session: Session,
    *,
    before: guild_settings.GuildSettings,
    after: guild_settings.GuildSettings,
) -> None:
    """全体ドライラン等が変わったとき、自動同期が ON なら Bot に同期を依頼する（失敗は保存結果に影響させない）。"""
    if not any(getattr(before, key) != getattr(after, key) for key in _AUTOMOD_SYNC_KEYS):
        return
    try:
        automod = await ngword_automod.get_settings(database, guild_id)
    except Exception:
        logger.exception("Discord AutoMod 同期の設定を読めませんでした guild=%s", guild_id)
        return
    if not automod.enabled or not bot_bridge.has_action_runner():
        return
    try:
        await bot_bridge.run_action(
            "ngword.automod_sync",
            {"guild_id": guild_id, "actor_id": session.user_id, "actor_name": session.name},
        )
    except Exception:
        logger.exception("Discord AutoMod の自動同期を依頼できませんでした guild=%s", guild_id)


def _error_redirect(path: str, guild_id: int, message: str):
    """エラーを URL に載せ、分かる場合は該当フィールド名（`field`）も添える。"""
    field = field_from_error(message)
    suffix = f"&field={field}" if field else ""
    return _redirect(f"/guilds/{guild_id}/{path}?error={quote(message)}{suffix}")


def _revision_value(payload: dict[str, Any]) -> str | None:
    """送信された revision を取り出す（API の `updated_at` エイリアスも受ける）。"""
    value = payload.pop("revision", None)
    alias = payload.pop("updated_at", None)
    if value is None:
        value = alias
    return normalize_revision(value)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    api_session = deps.api_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    client_ip = deps.client_ip
    render = deps.render

    @router.get("/guilds/{guild_id}/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        thresholds = heat.thresholds_for(current.preset, current.overrides)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        ai_config = ai_moderation.AiConfig.from_env()
        ai_usage = await ai_moderation.get_usage(
            database, cycle=ai_moderation.cycle_key(reset_day=ai_config.cycle_reset_day), config=ai_config
        )
        roles = snapshot.get("roles") or []
        # 保存済みなのに一覧に無いロール（既定ロール・削除済み・未取得）も、選んだまま残す。
        extra_admin_roles = _extra_role_options(current.admin_role_ids, roles)
        extra_exempt_roles = _extra_role_options(current.exempt_role_ids, roles)
        return render(
            request,
            "settings.html",
            session=session,
            guild=guild,
            active="settings",
            settings=current,
            # 画面の入力可否の案内に使う（保存時の認可と同じ基準。Discord のコマンドと同じ権限）。
            can_change_roles=role_validation.can_change_role_settings(guild, dev=session.dev),
            can_assign_roles=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            thresholds=thresholds,
            weights=heat.weights_for(current.overrides),
            weight_labels=WEIGHT_LABELS,
            channels=snapshot.get("channels") or [],
            roles=roles,
            extra_admin_roles=extra_admin_roles,
            extra_exempt_roles=extra_exempt_roles,
            ai_usage=ai_usage,
            ai_available=ai_config.enabled,
            extra_excluded_ids=[
                channel_id
                for channel_id in current.ai_excluded_channel_ids
                if str(channel_id)
                not in {
                    str(channel.get("id"))
                    for channel in (snapshot.get("channels") or [])
                    if channel.get("type") != "voice"
                }
            ],
            ai_base_values={
                "ai_moderation_enabled": "1" if current.ai_moderation_enabled else "0",
                "ai_dry_run": "1" if current.ai_dry_run else "0",
                "ai_excluded_channel_ids": ",".join(str(item) for item in current.ai_excluded_channel_ids),
                "ai_gray_threshold": str(current.ai_gray_threshold),
                "ai_out_threshold": str(current.ai_out_threshold),
                "ai_gray_heat": str(current.ai_gray_heat),
                "ai_out_heat": str(current.ai_out_heat),
                "ai_out_action": current.ai_out_action,
                "ai_min_confidence": str(current.ai_min_confidence),
            },
            ai_cycle_label=ai_moderation.cycle_label(ai_usage.cycle_key, reset_day=ai_config.cycle_reset_day),
            ai_usd=ai_moderation.format_usd,
            ai_out_actions=(
                ("delete", "削除のみ"),
                ("warn", "削除＋警告"),
                ("timeout", "削除＋タイムアウト"),
            ),
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
            error_field=request.query_params.get("field"),
            # `/setup` が一度も完了していない（設定が保存されていない）ときは案内を出す。
            setup_required=not await guild_settings.has_settings(database, guild_id),
        )

    @router.post("/guilds/{guild_id}/settings")
    async def settings_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        # しきい値・重みは辞書、ロール・チャンネルは配列として入れ直すため、値は何でも入る型にする。
        payload: dict[str, Any] = dict(form)
        # チェックボックスは未チェックだと送信されないため、明示的に真偽を入れる。
        payload["dry_run"] = "1" if form.get("dry_run") else "0"
        payload["ephemeral_public_commands"] = "1" if form.get("ephemeral_public_commands") else "0"
        # AI 設定はチェックボックスの未送信を明示的な真偽にする（OFF に戻せるように）。
        payload["ai_moderation_enabled"] = "1" if form.get("ai_moderation_enabled") else "0"
        payload["ai_dry_run"] = "1" if form.get("ai_dry_run") else "0"
        # ロールは複数選択（select multiple）とカンマ区切りテキストの両方を受ける。
        # 複数選択では空の hidden 値を先頭に送るため、1 件だけなら文字列として扱う。
        for key in ("admin_role_ids", "exempt_role_ids"):
            raw_role_ids = form.getlist(key)
            if raw_role_ids:
                payload[key] = raw_role_ids[0] if len(raw_role_ids) == 1 else raw_role_ids
        # 除外チャンネルは複数選択（select multiple）とカンマ区切りテキストの両方を受ける。
        raw_channels = form.getlist("ai_excluded_channel_ids")
        payload["ai_excluded_channel_ids"] = raw_channels[0] if len(raw_channels) == 1 else raw_channels
        # 表示時から変わっていない AI 項目は保存対象から外す（編集中の `/ai` 変更を守る）。
        try:
            ai_changed_fields = ai_changes_from_base(form, payload)
        except ValueError as error:
            return _error_redirect("settings", guild_id, str(error))
        payload = {key: value for key, value in payload.items() if key not in AI_FORM_KEYS or key in ai_changed_fields}
        payload["thresholds"] = {
            key: form.get(f"threshold_{key}") for key in STAGE_LABELS if form.get(f"threshold_{key}") not in (None, "")
        }
        payload["weights"] = {
            key: form.get(f"weight_{key}") for key in tuning.HEAT_WEIGHTS if form.get(f"weight_{key}") not in (None, "")
        }
        check_csrf(request, session, payload)
        # 本文を受け切って CSRF を確認したあとに、Discord の権限を問い合わせ直す
        # （受信中の剥奪を、古い認可のまま保存させない）。
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        revision = _revision_value(payload)
        # 厳しさ設定を変える送信では、クライアント JS が書き換えるはずのしきい値を
        # サーバー側でもそろえる（JS が届かない送信で選んだプリセットが効かなくなるのを防ぐ）。
        normalize_preset_thresholds(current, payload)
        # 並び順だけが違うロール送信は「変更なし」として捨てる（書き込みもしない）。
        # 権限のない利用者が、同時に入った管理者の変更を古い並びで上書きしないようにする。
        # ID の解釈は既存の保存経路と同じエラー扱いにする（不正な ID で 500 にしない）。
        try:
            for key in ("admin_role_ids", "exempt_role_ids"):
                if key in payload and role_validation.ids_equal(
                    _require_int_list(payload.get(key), field_name="ロール"), getattr(current, key)
                ):
                    payload.pop(key)
        except ValueError as error:
            return _error_redirect("settings", guild_id, str(error))
        # ドライラン OFF（隔離の実発動）を含め、付与系の設定はここで認可する。
        # 保存トランザクション内でも同じ状態で再確認する（下の dry_run_disable_authorized）。
        can_assign = role_validation.can_assign_role_hierarchy(guild, dev=session.dev)
        if role_settings_changed(current, payload) and not role_validation.can_change_role_settings(
            guild, dev=session.dev
        ):
            return _error_redirect(
                "settings",
                guild_id,
                "ロールの設定変更には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。",
            )
        if quarantine_changed(current, payload) and not can_assign:
            # 隔離ロールは実際に対象者へ付与する。低位の権限保持者が指定すると
            # 自分より上のロール・非公開チャンネル閲覧ロールを隔離という形で配れてしまう。
            return _error_redirect("settings", guild_id, "隔離ロールの変更は管理者（Administrator）だけが行えます。")
        if role_validation.dry_run_disable_needs_admin(current, payload) and not can_assign:
            # 隔離ロールは未変更でも、お試し監視を OFF にすると隔離が実際に動き出す。
            return _error_redirect(
                "settings", guild_id, "お試し監視を OFF にするには管理者（Administrator）だけが行えます。"
            )
        try:
            ai_changed = ai_settings_changed(current, payload)
        except ValueError as error:
            return _error_redirect("settings", guild_id, str(error))
        if ai_changed and not can_assign:
            # AI 監視は外部への本文送信と自動処置を伴うため、管理者だけが切り替えられる。
            return _error_redirect(
                "settings", guild_id, "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。"
            )
        try:
            await apply_guild_settings(
                database,
                guild_id,
                payload,
                dry_run_disable_authorized=can_assign,
                # 非管理者の保存は AI 項目を一切書き換えない（認可後に別の管理者が変えた値を守る）。
                ai_fields_authorized=ai_changed_fields if can_assign else set(),
                expected_revision=revision,
                audit={
                    "actor": session.name,
                    "action": "settings.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": settings_snapshot(current),
                        "changes": {
                            key: payload.get(key)
                            for key in (
                                "preset",
                                "dry_run",
                                "log_channel_id",
                                "admin_role_ids",
                                "exempt_role_ids",
                                "quarantine_role_id",
                                *AI_FORM_KEYS,
                            )
                        },
                    },
                },
            )
        except RevisionConflict as error:
            latest = await guild_settings.get_settings(database, guild_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=current_revision(latest.updated_at),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _error_redirect("settings", guild_id, str(error))
        after = await guild_settings.get_settings(database, guild_id)
        await _autosync_automod_if_needed(database, guild_id, session, before=current, after=after)
        return _redirect(f"/guilds/{guild_id}/settings?saved=1")

    @router.get("/guilds/{guild_id}/welcome", response_class=HTMLResponse)
    async def welcome_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await welcome.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        roles = snapshot.get("roles") or []
        # 保存済みなのに一覧に無いロール（既定ロール・削除済み・未取得）も、選んだまま残す。
        extra_auto_roles = _extra_role_options(current.auto_role_ids, roles)
        return render(
            request,
            "welcome.html",
            session=session,
            guild=guild,
            active="welcome",
            settings=current,
            # 自動付与ロールは参加者全員に付くため、変更と「ON にする」は管理者だけ（保存時の認可と同じ基準）。
            can_assign_roles=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            channels=snapshot.get("channels") or [],
            roles=roles,
            extra_auto_roles=extra_auto_roles,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
            error_field=request.query_params.get("field"),
        )

    @router.post("/guilds/{guild_id}/welcome")
    async def welcome_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        # 自動付与ロールは配列として入れ直すため、値は何でも入る型にする。
        payload: dict[str, Any] = dict(form)
        # 自動付与ロールは複数選択（select multiple）とカンマ区切りテキストの両方を受ける。
        raw_auto_role_ids = form.getlist("auto_role_ids")
        if raw_auto_role_ids:
            payload["auto_role_ids"] = raw_auto_role_ids[0] if len(raw_auto_role_ids) == 1 else raw_auto_role_ids
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        try:
            fields: dict[str, Any] = {}
            if form.get("channel_id") is not None:
                # 空文字は「未設定」として保存する（既存のチャンネルを残さない）。
                fields["channel_id"] = _require_int(form.get("channel_id"), field_name="通知チャンネル")
            for key in ("join_message", "leave_message", "embed_title"):
                if form.get(key) is not None:
                    value = form.get(key)
                    if not isinstance(value, str):
                        raise ValueError("メッセージは文字列で入力してください。")
                    # 空欄も渡して検証エラーにする（黙って既存値を残さない）。
                    fields[key] = value
            if form.get("embed_color") not in (None, ""):
                fields["embed_color"] = form.get("embed_color")
            if "auto_role_ids" in payload:
                fields["auto_role_ids"] = _require_int_list(payload.get("auto_role_ids"), field_name="自動付与ロール")
            fields["enabled"] = form.get("enabled") in ("1", "true", "on", "yes")
            current = await welcome.get_settings(database, guild_id)
            revision = _revision_value(payload)
            # 並び順だけが違う送信は「変更なし」として捨てる（同時に入った変更を上書きしない）。
            if "auto_role_ids" in fields and role_validation.ids_equal(fields["auto_role_ids"], current.auto_role_ids):
                fields.pop("auto_role_ids")
            role_validation.validate_welcome_fields(bot_bridge.find_guild(guild_id), fields, current=current)
            auto_roles = fields.get("auto_role_ids", current.auto_role_ids)
            auto_roles_changed = not role_validation.ids_equal(auto_roles, current.auto_role_ids)
            enabling = bool(fields["enabled"]) and not current.enabled
            if (auto_roles_changed or (enabling and auto_roles)) and not role_validation.can_assign_role_hierarchy(
                guild, dev=session.dev
            ):
                # 自動付与ロールは参加者全員に付く。Web からは実行者の階層を検証できないため、
                # 変更と「自動付与を有効にする」操作は管理者（ADMINISTRATOR）だけに限る。
                raise ValueError(
                    "自動付与ロールの変更と、自動付与を有効にすることは管理者（Administrator）だけが行えます。"
                )
            if enabling and auto_roles:
                # 有効化するときは、送信された（変更後の）ロールで付与可能か検証し直す。
                # 未指定なら既存ロールの再検証になる。
                role_validation.validate_welcome_fields(
                    bot_bridge.find_guild(guild_id), {"auto_role_ids": list(auto_roles)}
                )
            await welcome.update_settings(
                database,
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "welcome.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {
                            "channel_id": current.channel_id,
                            "auto_role_ids": current.auto_role_ids,
                            "enabled": current.enabled,
                        },
                        "changes": {key: fields.get(key) for key in ("channel_id", "auto_role_ids", "enabled")},
                    },
                },
                # 表示・認可に使った自動付与ロールが、書き込みまでに変わっていないか確認する。
                expect_auto_role_ids=list(current.auto_role_ids),
                expect_enabled=current.enabled,
                expected_revision=revision,
                **fields,
            )
        except RevisionConflict as error:
            latest = await welcome.get_settings(database, guild_id)
            deps.set_conflict_retry(
                request,
                payload,
                revision=current_revision(latest.updated_at),
                message=str(error),
            )
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            return _error_redirect("welcome", guild_id, str(error))
        return _redirect(f"/guilds/{guild_id}/welcome?saved=1")

    @router.get("/api/guilds/{guild_id}/settings")
    async def api_settings(guild_id: int, request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        await guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        ai_config = ai_moderation.AiConfig.from_env()
        ai_usage = await ai_moderation.get_usage(
            database, cycle=ai_moderation.cycle_key(reset_day=ai_config.cycle_reset_day), config=ai_config
        )
        return {
            "guild_id": current.guild_id,
            "preset": current.preset,
            "dry_run": current.dry_run,
            "log_channel_id": current.log_channel_id,
            "admin_role_ids": current.admin_role_ids,
            "exempt_role_ids": current.exempt_role_ids,
            "quarantine_role_id": current.quarantine_role_id,
            "overrides": current.overrides,
            "ephemeral_public_commands": current.ephemeral_public_commands,
            "ai_moderation_enabled": current.ai_moderation_enabled,
            "ai_dry_run": current.ai_dry_run,
            "ai_excluded_channel_ids": current.ai_excluded_channel_ids,
            "ai_gray_threshold": current.ai_gray_threshold,
            "ai_out_threshold": current.ai_out_threshold,
            "ai_gray_heat": current.ai_gray_heat,
            "ai_out_heat": current.ai_out_heat,
            "ai_out_action": current.ai_out_action,
            "ai_min_confidence": current.ai_min_confidence,
            "ai_usage": {
                "cycle": ai_usage.cycle_key,
                "estimated_usd": round(ai_usage.estimated_usd, 6),
                "reserved_usd": round(ai_usage.reserved_usd, 6),
                "budget_usd": ai_usage.budget_usd,
                "stopped": ai_usage.stopped,
                "ai_available": ai_config.enabled,
            },
            "updated_at": current.updated_at,
            "revision": current.updated_at or ABSENT_REVISION,
        }

    def settings_api_view(settings: guild_settings.GuildSettings) -> dict[str, Any]:
        """API の応答形（保存後の設定）。"""
        return {
            "guild_id": settings.guild_id,
            "preset": settings.preset,
            "dry_run": settings.dry_run,
            "log_channel_id": settings.log_channel_id,
            "admin_role_ids": settings.admin_role_ids,
            "exempt_role_ids": settings.exempt_role_ids,
            "quarantine_role_id": settings.quarantine_role_id,
            "overrides": settings.overrides,
            "ephemeral_public_commands": settings.ephemeral_public_commands,
            "ai_moderation_enabled": settings.ai_moderation_enabled,
            "ai_dry_run": settings.ai_dry_run,
            "ai_excluded_channel_ids": settings.ai_excluded_channel_ids,
            "ai_gray_threshold": settings.ai_gray_threshold,
            "ai_out_threshold": settings.ai_out_threshold,
            "ai_gray_heat": settings.ai_gray_heat,
            "ai_out_heat": settings.ai_out_heat,
            "ai_out_action": settings.ai_out_action,
            "ai_min_confidence": settings.ai_min_confidence,
            "updated_at": settings.updated_at,
            "revision": settings.updated_at or ABSENT_REVISION,
        }

    @router.put("/api/guilds/{guild_id}/settings")
    async def api_settings_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        # JSON API では配列以外を受け付けない（文字列を 1 文字ずつ分解して保存しない）。
        for key in ("admin_role_ids", "exempt_role_ids", "ai_excluded_channel_ids"):
            if key in payload and not isinstance(payload[key], list | None):
                raise HTTPException(status_code=400, detail=f"{key} は配列で指定してください。")
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        revision = _revision_value(payload)
        # 厳しさ設定を変える送信では、画面の保存と同じく、旧プリセットの値のままで届いた
        # しきい値を上書きとして固定しない（設定を GET して PUT し直す使い方でプリセットが
        # 効かなくなるのを防ぐ）。入力し直した値だけを上書きとして残す。
        normalize_preset_thresholds(current, payload)
        # 並び順だけが違うロール指定は「変更なし」として捨てる（HTML の保存と同じ扱い）。
        # 認可（role_settings_changed）は数値に直した ID で比べるので、ここでも先に数値へ直す。
        # 直さずに比べると `["01"]` のような表記の違いで「変更」と読まれ、
        # 権限のない利用者が書き込みまで通ってしまう。
        dropped_unchanged_roles = False
        for key in ("admin_role_ids", "exempt_role_ids"):
            if key in payload:
                try:
                    # null も「空のリスト」として扱う（認可・保存の解釈にそろえる）。
                    parsed_role_ids = _require_int_list(payload[key], field_name="ロール")
                except ValueError as error:
                    raise HTTPException(status_code=400, detail=str(error)) from error
                payload[key] = parsed_role_ids
                if role_validation.ids_equal(parsed_role_ids, getattr(current, key)):
                    payload.pop(key)
                    dropped_unchanged_roles = True
        if dropped_unchanged_roles and not {key for key in payload if key != "csrf"}:
            # 並び順だけのロール指定で、ほかに変更がない。書き込まずに現在の設定を返す。
            return settings_api_view(current)
        # ドライラン OFF（隔離の実発動）を含め、付与系の設定はここで認可する。
        # 保存トランザクション内でも同じ状態で再確認する（下の dry_run_disable_authorized）。
        can_assign = role_validation.can_assign_role_hierarchy(guild, dev=session.dev)
        if role_settings_changed(current, payload) and not role_validation.can_change_role_settings(
            guild, dev=session.dev
        ):
            raise HTTPException(
                status_code=403,
                detail="ロールの設定変更には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。",
            )
        if quarantine_changed(current, payload) and not can_assign:
            raise HTTPException(
                status_code=403,
                detail="隔離ロールの変更は管理者（Administrator）だけが行えます。",
            )
        if role_validation.dry_run_disable_needs_admin(current, payload) and not can_assign:
            raise HTTPException(
                status_code=403,
                detail="お試し監視を OFF にするには管理者（Administrator）だけが行えます。",
            )
        try:
            ai_changed = ai_settings_changed(current, payload)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if ai_changed and not can_assign:
            raise HTTPException(
                status_code=403,
                detail="AI モデレーションの設定変更は管理者（Administrator）だけが行えます。",
            )
        try:
            updated = await apply_guild_settings(
                database,
                guild_id,
                payload,
                dry_run_disable_authorized=can_assign,
                ai_fields_authorized=set(AI_FORM_KEYS) if can_assign else set(),
                expected_revision=revision,
                audit={
                    "actor": session.name,
                    "action": "settings.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": settings_snapshot(current),
                        "changes": {key: value for key, value in payload.items() if key != "csrf"},
                    },
                },
            )
        except RevisionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        await _autosync_automod_if_needed(database, guild_id, session, before=current, after=updated)
        return settings_api_view(updated)

    @router.get("/api/guilds/{guild_id}/welcome")
    async def api_welcome(guild_id: int, request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        await guild_access(session, guild_id)
        current = await welcome.get_settings(db(request), guild_id)
        return {
            "guild_id": current.guild_id,
            "channel_id": current.channel_id,
            "join_message": current.join_message,
            "leave_message": current.leave_message,
            "embed_title": current.embed_title,
            "embed_color": current.embed_color,
            "auto_role_ids": current.auto_role_ids,
            "enabled": current.enabled,
            "updated_at": current.updated_at,
            "revision": current.updated_at or ABSENT_REVISION,
        }

    @router.put("/api/guilds/{guild_id}/welcome")
    async def api_welcome_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        current = await welcome.get_settings(database, guild_id)
        revision = _revision_value(payload)
        try:
            fields: dict[str, Any] = {}
            if "channel_id" in payload:
                fields["channel_id"] = _require_int(payload.get("channel_id"), field_name="通知チャンネル")
            for key in ("join_message", "leave_message", "embed_title"):
                if key in payload:
                    if not isinstance(payload[key], str):
                        raise ValueError(f"{key} は文字列で指定してください。")
                    fields[key] = payload[key]
            if "embed_color" in payload:
                fields["embed_color"] = payload["embed_color"]
            if "auto_role_ids" in payload:
                if not isinstance(payload["auto_role_ids"], list):
                    raise ValueError("auto_role_ids は配列で指定してください。")
                fields["auto_role_ids"] = _require_int_list(payload.get("auto_role_ids"), field_name="自動付与ロール")
            if "enabled" in payload:
                fields["enabled"] = welcome.strict_bool(payload["enabled"], field_name="enabled")
            # 並び順だけが違う送信は「変更なし」として捨てる（同時に入った変更を上書きしない）。
            if "auto_role_ids" in fields and role_validation.ids_equal(fields["auto_role_ids"], current.auto_role_ids):
                fields.pop("auto_role_ids")
            auto_roles = fields.get("auto_role_ids", current.auto_role_ids)
            auto_roles_changed = not role_validation.ids_equal(auto_roles, current.auto_role_ids)
            enabling = bool(fields.get("enabled", current.enabled)) and not current.enabled
            if (auto_roles_changed or (enabling and auto_roles)) and not role_validation.can_assign_role_hierarchy(
                guild, dev=session.dev
            ):
                raise HTTPException(
                    status_code=403,
                    detail="自動付与ロールの変更と、自動付与を有効にすることは管理者（Administrator）だけが行えます。",
                )
            if enabling and auto_roles:
                # 有効化するときは、送信された（変更後の）ロールで付与可能か検証し直す。
                # 未指定なら既存ロールの再検証になる。
                role_validation.validate_welcome_fields(
                    bot_bridge.find_guild(guild_id), {"auto_role_ids": list(auto_roles)}
                )
            role_validation.validate_welcome_fields(bot_bridge.find_guild(guild_id), fields, current=current)
            updated = await welcome.update_settings(
                database,
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "welcome.update",
                    "actor_id": session.user_id,
                    "dev": session.dev,
                    "detail": {
                        **audit_context(session, client_ip(request)),
                        "before": {
                            "channel_id": current.channel_id,
                            "auto_role_ids": current.auto_role_ids,
                            "enabled": current.enabled,
                        },
                        "changes": {key: fields.get(key) for key in ("channel_id", "auto_role_ids", "enabled")},
                    },
                },
                # 表示・認可に使った自動付与ロールが、書き込みまでに変わっていないか確認する。
                expect_auto_role_ids=list(current.auto_role_ids),
                expect_enabled=current.enabled,
                expected_revision=revision,
                **fields,
            )
        except RevisionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "guild_id": updated.guild_id,
            "join_message": updated.join_message,
            "leave_message": updated.leave_message,
            "embed_title": updated.embed_title,
            "embed_color": updated.embed_color,
            "enabled": updated.enabled,
            "updated_at": updated.updated_at,
            "revision": updated.updated_at or ABSENT_REVISION,
        }

    @router.post("/api/guilds/{guild_id}/welcome/preview")
    async def api_welcome_preview(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        # プレビューは保存しない（本文を受け切ってから、表示用の権限確認だけ行う）。
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await guild_access(session, guild_id)
        message = str(payload.get("join_message") or payload.get("message") or "")
        if not message.strip():
            raise HTTPException(status_code=400, detail="プレビューするメッセージを入力してください。")
        try:
            welcome.validate_message(message)
            title = welcome.clean_embed_title(str(payload.get("embed_title") or welcome.DEFAULT_EMBED_TITLE))
            color = welcome.parse_color(payload.get("embed_color"))
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        values = {
            "user": str(payload.get("user") or "サンプルユーザー"),
            "mention": "@サンプルユーザー",
            "server": str(guild.get("name") or "サンプルサーバー"),
        }
        # 参加人数は `render()` の型（`int`）に合わせる。画面には `str(count)` で出る。
        return {
            "title": welcome.render(title, count=128, **values),
            "description": welcome.render(message, count=128, **values),
            "color": f"#{color:06X}" if color is not None else None,
        }

    return router
