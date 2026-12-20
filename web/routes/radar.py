"""サーバー防衛レーダー（radar）の画面と API ルート。"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, guild_settings
from services import defense_radar as radar_service
from services import defense_radar_network as radar_network
from services.database import Database
from services.settings_validation import require_id_list as _require_int_list
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    NETWORK_APPEAL_STATUS_LABELS,
    NETWORK_AUDIT_ACTION_LABELS,
    NETWORK_CATEGORY_LABELS,
    NETWORK_SEVERITY_LABELS,
    NETWORK_SIGNAL_STATUS_LABELS,
    _extra_role_options,
    _form_id_list,
    _int_id,
    _json_body,
    _to_int,
    text_channels,
)
from web.redirects import _redirect
from web.route_helpers import ADMIN_ONLY_ERROR, can_manage_server, record_module_change

logger = logging.getLogger(__name__)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    api_session = deps.api_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    def radar_signal_rows(current: radar_service.RadarSettings) -> list[dict[str, Any]]:
        """画面の「シグナル別の重み・ON/OFF」の行（サービス層の定義から作る）。"""
        return [
            {
                "key": spec.key,
                "label": spec.label,
                "category": spec.category,
                "weight": current.weight(spec.key),
                "enabled": current.signal_enabled(spec.key),
                "description": spec.description,
            }
            for spec in radar_service.SIGNALS
        ]

    async def radar_page_data(database: Database, guild_id: int) -> dict[str, Any]:
        """防衛レーダー画面の共通の値（設定・バンド・キュー・監査ログ・候補）。"""
        current = await radar_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        roles = (snapshot or {}).get("roles") or []
        return {
            "settings": current,
            "radar_presets": radar_service.PRESETS,
            "preset_labels": radar_service.PRESET_LABELS,
            "radar_actions": [
                {"value": action, "label": radar_service.ACTION_LABELS[action]} for action in radar_service.ACTIONS
            ],
            "signals": radar_signal_rows(current),
            "bands": current.band_list,
            "channels": text_channels(guild_id),
            "roles": roles,
            "extra_exempt_roles": _extra_role_options(current.exempt_role_ids, roles),
            "extra_notify_roles": _extra_role_options(current.notify_role_ids, roles),
            "queue": await radar_service.list_queue(database, guild_id, limit=20),
            "audit": await radar_service.list_audit(database, guild_id, limit=15),
            "max_grace_seconds": radar_service.MAX_GRACE_SECONDS,
            "max_signal_weight": radar_service.MAX_SIGNAL_WEIGHT,
            "max_duration_seconds": radar_service.MAX_DURATION_SECONDS,
            "category_caps": current.category_caps,
            "cap_labels": {
                "account": "アカウント",
                "velocity": "参加速度",
                "verification": "認証",
                "history": "履歴",
            },
            "network_settings": await radar_network.get_settings(database, guild_id),
            "network_signals": await radar_network.list_signals(database, guild_id=guild_id, limit=15),
            "network_appeals": await radar_network.list_appeals(database, guild_id=guild_id, limit=15),
            "network_audit": await radar_network.list_audit_logs(database, guild_id, limit=15),
            "network_trial": await radar_network.trial_summary(database, guild_id, days=14),
            "network_max_allowed": radar_network.MAX_ALLOWED_EXTERNAL_POINTS,
            "network_source_hash": radar_network.hash_source_guild(guild_id),
            "network_category_labels": NETWORK_CATEGORY_LABELS,
            "network_signal_status_labels": NETWORK_SIGNAL_STATUS_LABELS,
            "network_appeal_status_labels": NETWORK_APPEAL_STATUS_LABELS,
            "network_severity_labels": NETWORK_SEVERITY_LABELS,
            "network_audit_action_labels": NETWORK_AUDIT_ACTION_LABELS,
        }

    def radar_band_payload(form: Any) -> dict[str, dict[str, Any]]:
        """画面のバンド欄をサービスの `bands=` へ渡す形にする。"""
        payload: dict[str, dict[str, Any]] = {}
        for band in radar_service.BANDS:
            payload[band] = {
                "enabled": form.get(f"band_{band}_enabled") == "1",
                "threshold": form.get(f"band_{band}_threshold"),
                "action": form.get(f"band_{band}_action"),
                "duration_seconds": form.get(f"band_{band}_duration_seconds") or None,
                "auto_release": form.get(f"band_{band}_auto_release") == "1",
                "require_mod_approval": form.get(f"band_{band}_require_mod_approval") == "1",
                "notify_channel_id": form.get(f"band_{band}_notify_channel_id") or None,
            }
        return payload

    def radar_weight_payload(form: Any) -> dict[str, dict[str, Any]]:
        """画面のシグナル欄をサービスの `signal_weights=` へ渡す形にする。"""
        return {
            spec.key: {
                "weight": form.get(f"signal_{spec.key}_weight"),
                "enabled": form.get(f"signal_{spec.key}_enabled") == "1",
            }
            for spec in radar_service.SIGNALS
        }

    @router.get("/guilds/{guild_id}/radar", response_class=HTMLResponse)
    async def radar_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """サーバー防衛レーダーの設定画面（`/radar` パネルの全項目＋重み・猶予・通知先・監査ログ）。"""
        guild = await guild_access(session, guild_id)
        return render(
            request,
            "radar.html",
            session=session,
            guild=guild,
            active="radar",
            can_manage=can_manage_server(guild, session),
            **await radar_page_data(db(request), guild_id),
            saved=request.query_params.get("saved"),
            simulated=request.query_params.get("simulated"),
            error=request.query_params.get("error"),
            open_section=request.query_params.get("open", ""),
        )

    @router.post("/guilds/{guild_id}/radar")
    async def radar_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """防衛レーダーの設定を保存する（`/radar` コマンドと同じサービス層の検証を使う）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/radar"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        try:
            try:
                revision = int(str(form.get("revision") or "").strip())
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。"
                ) from error
            preset_value = str(form.get("preset") or current.preset).strip().lower()
            changing_preset = (
                preset_value in {radar_service.PRESET_LOOSE, radar_service.PRESET_STANDARD, radar_service.PRESET_STRICT}
                and preset_value != current.preset
            )
            fields: dict[str, Any] = {
                "enabled": form.get("enabled") == "1",
                "shadow_mode": form.get("shadow_mode") == "1",
                "exempt_role_ids": _form_id_list(form, "exempt_role_ids", field_name="除外ロール"),
                "log_channel_id": form.get("log_channel_id") or None,
                "notify_role_ids": _form_id_list(form, "notify_role_ids", field_name="通知先メンター"),
                "grace_seconds": form.get("grace_seconds"),
                "updated_by": _to_int(session.user_id),
                "expected_revision": revision,
            }
            snapshot = bot_bridge.find_guild(guild_id)
            settings_row = await guild_settings.get_settings(database, guild_id)
            if snapshot is None and form.get("enabled") == "1":
                # Bot が動いていないと、処置を実行できる構成か確かめられない。有効化は fail-closed。
                raise ValueError(
                    "Bot が起動していないため、処置を実行できるか確認できません。"
                    "Bot を起動してからレーダーを有効にしてください（記録のみの設定変更なら保存できます）。"
                )
            if snapshot is not None:
                # 有効なバンドの処置を Bot が実行できる構成か、保存の前に確かめる（fail-closed）。
                roles = snapshot.get("roles") or []
                quarantine_role = next(
                    (role for role in roles if _int_id(role.get("id")) == settings_row.quarantine_role_id), None
                )
                fields.update(
                    {
                        "validate_actions": True,
                        "bot_permissions": snapshot.get("bot_permissions"),
                        "bot_top_role_position": snapshot.get("bot_top_role_position"),
                        "quarantine_role_id": settings_row.quarantine_role_id,
                        "quarantine_role_position": (
                            _int_id(quarantine_role.get("position")) if quarantine_role else None
                        ),
                    }
                )
            if changing_preset:
                # プリセットを変えるときは、そのプリセットのバンド・重みに戻す（画面の古い値を混ぜない）。
                fields["preset"] = preset_value
            else:
                fields["preset"] = (
                    radar_service.PRESET_CUSTOM if preset_value == radar_service.PRESET_CUSTOM else current.preset
                )
                fields["bands"] = radar_band_payload(form)
                fields["signal_weights"] = radar_weight_payload(form)
                # 送られてきた上限だけを変える（欄が無い・空欄のカテゴリは今の値を保つ）。
                fields["category_caps"] = {
                    category: form.get(f"cap_{category}")
                    for category in radar_service.CATEGORY_CAPS
                    if str(form.get(f"cap_{category}") or "").strip()
                }
            saved, changes = await radar_service.update_settings(database, guild_id, **fields)
        except (ValueError, TypeError) as error:
            return _redirect(f"{back}?open=advanced&error={quote(str(error))}")
        if changes:
            await radar_service.record_audit(
                database,
                guild_id,
                action="radar.settings.update",
                summary="防衛レーダーの設定を変更",
                actor_id=_to_int(session.user_id),
                actor_name=session.name,
                changes=radar_service.describe_changes(changes),
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="radar.update",
                event_type="radar_admin_action",
                summary="防衛レーダーの設定を変更",
                changes=radar_service.describe_changes(changes),
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/radar/simulate")
    async def radar_simulate(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """保存済みの設定を直近の参加記録へ当てたプレビュー（Discord には何も送らない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        # 状態は変えないが、POST は権限を問い合わせ直す（古い一覧で実行させない）。
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/radar"
        if not can_manage_server(guild, session):
            # 直近の参加記録とスコアは管理者 / Mod 向けの情報なので、設定と同じ権限を求める。
            return _redirect(f"{back}?error={quote(ADMIN_ONLY_ERROR)}")
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        simulation = await radar_service.simulate(database, guild_id, current)
        return render(
            request,
            "radar.html",
            session=session,
            guild=guild,
            active="radar",
            can_manage=can_manage_server(guild, session),
            **await radar_page_data(database, guild_id),
            simulation=simulation,
            saved=request.query_params.get("saved"),
            simulated="1",
            error=request.query_params.get("error"),
        )

    @router.get("/api/guilds/{guild_id}/radar")
    async def api_radar(guild_id: int, request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        """防衛レーダーの設定・シグナル・キュー・監査ログ（閲覧）。"""
        await guild_access(session, guild_id)
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        return {
            **radar_service.settings_snapshot(current),
            "signals": radar_signal_rows(current),
            "queue": [
                {
                    "id": item.id,
                    "user_id": item.user_id,
                    "score": item.score,
                    "band": item.band,
                    "status": item.status,
                    "action": item.action,
                    "signals": item.signals,
                    "created_at": item.created_at,
                }
                for item in await radar_service.list_queue(database, guild_id, limit=20)
            ],
            "audit": [
                {
                    "id": entry.id,
                    "action": entry.action,
                    "actor_id": entry.actor_id,
                    "actor_name": entry.actor_name,
                    "summary": entry.summary,
                    "changes": entry.changes,
                    "created_at": entry.created_at,
                }
                for entry in await radar_service.list_audit(database, guild_id, limit=15)
            ],
        }

    @router.put("/api/guilds/{guild_id}/radar")
    async def api_radar_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        """防衛レーダーの設定を JSON で保存する（画面と同じ検証・同じ監査ログ）。"""
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        database = db(request)
        current = await radar_service.get_settings(database, guild_id)
        fields: dict[str, Any] = {}
        try:
            for key in ("enabled", "shadow_mode"):
                if key in payload:
                    # 真偽値の解釈はサービス層（`coerce_bool`）に任せる（`"false"` を True にしない）。
                    fields[key] = payload[key]
            if "preset" in payload:
                fields["preset"] = radar_service.validate_preset(payload.get("preset"))
            for key in ("exempt_role_ids", "notify_role_ids"):
                if key in payload:
                    fields[key] = _require_int_list(payload.get(key), field_name=key)
            if "log_channel_id" in payload:
                fields["log_channel_id"] = payload.get("log_channel_id")
            if "grace_seconds" in payload:
                fields["grace_seconds"] = payload.get("grace_seconds")
            if "signal_weights" in payload:
                if not isinstance(payload["signal_weights"], dict):
                    raise ValueError("signal_weights はオブジェクトで指定してください。")
                fields["signal_weights"] = payload["signal_weights"]
            if "bands" in payload:
                if not isinstance(payload["bands"], dict):
                    raise ValueError("bands はオブジェクトで指定してください。")
                fields["bands"] = payload["bands"]
            if "category_caps" in payload:
                if not isinstance(payload["category_caps"], dict):
                    raise ValueError("category_caps はオブジェクトで指定してください。")
                fields["category_caps"] = payload["category_caps"]
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        revision = payload.get("revision")
        expected_revision: int | None = None
        if revision is not None:
            try:
                expected_revision = int(str(revision).strip())
            except (TypeError, ValueError) as error:
                raise HTTPException(status_code=400, detail="revision は整数で指定してください。") from error
        fields["updated_by"] = _to_int(session.user_id)
        fields["expected_revision"] = expected_revision if expected_revision is not None else current.revision
        try:
            saved, changes = await radar_service.update_settings(database, guild_id, **fields)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if changes:
            await radar_service.record_audit(
                database,
                guild_id,
                action="radar.settings.update",
                summary="防衛レーダーの設定を変更（API）",
                actor_id=_to_int(session.user_id),
                actor_name=session.name,
                changes=radar_service.describe_changes(changes),
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="radar.update",
                event_type="radar_admin_action",
                summary="防衛レーダーの設定を変更（API）",
                changes=radar_service.describe_changes(changes),
            )
        return {
            **radar_service.settings_snapshot(saved),
            "changes": radar_service.describe_changes(changes),
        }

    def _parse_network_flag(raw: Any) -> bool:
        if raw is None or str(raw).strip() in ("", "0", "false", "False"):
            return False
        if str(raw).strip() in ("1", "true", "True"):
            return True
        raise ValueError("受信・送信フラグの値が不正です。")

    @router.post("/guilds/{guild_id}/radar/network")
    async def radar_network_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(page_session),
    ) -> Any:
        """共有ネットワーク（第 2 弾）の受信・送信 opt-in 設定を更新する。"""
        form = await request.form()
        check_csrf(request, session, {"csrf": str(form.get("csrf", ""))})
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        actor_id = _to_int(session.user_id)
        if not actor_id:
            raise HTTPException(status_code=403, detail="操作ユーザーを特定できません。")
        try:
            subscribe = _parse_network_flag(form.get("subscribe_enabled"))
            publish = _parse_network_flag(form.get("publish_enabled"))
            max_points = int(str(form.get("max_external_points", radar_network.DEFAULT_MAX_EXTERNAL_POINTS)).strip())
            min_guilds = int(
                str(form.get("min_corroboration_guilds", radar_network.DEFAULT_MIN_CORROBORATION_GUILDS)).strip()
            )
        except (TypeError, ValueError):
            return _redirect(
                f"/guilds/{guild_id}/radar?open=network&error={quote('入力値が正しくありません（フラグ・整数を確認してください）。')}"
            )
        if not (0 <= max_points <= radar_network.MAX_ALLOWED_EXTERNAL_POINTS):
            return _redirect(
                f"/guilds/{guild_id}/radar?open=network&error={quote(f'外部スコア上限は 0〜{radar_network.MAX_ALLOWED_EXTERNAL_POINTS} で入力してください。')}"
            )
        if not (1 <= min_guilds <= 10):
            return _redirect(
                f"/guilds/{guild_id}/radar?open=network&error={quote('最小確認サーバー数は 1〜10 で入力してください。')}"
            )
        database = db(request)
        try:
            saved = await radar_network.update_settings(
                database,
                guild_id,
                actor_id=actor_id,
                subscribe_enabled=subscribe,
                publish_enabled=publish,
                max_external_points=max_points,
                min_corroboration_guilds=min_guilds,
                note="Web設定画面から更新",
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="radar.network.update",
                event_type="radar_admin_action",
                summary="防衛レーダー共有ネットワーク設定を更新",
                changes=[
                    f"受信={int(saved.subscribe_enabled)}",
                    f"送信={int(saved.publish_enabled)}",
                    f"上限={saved.max_external_points}",
                    f"最小確認数={saved.min_corroboration_guilds}",
                ],
            )
        except Exception:
            logger.exception("共有ネットワーク設定の保存に失敗しました guild=%s actor=%s", guild_id, actor_id)
            return _redirect(f"/guilds/{guild_id}/radar?error={quote('共有ネットワーク設定の保存に失敗しました。')}")
        return _redirect(f"/guilds/{guild_id}/radar?saved=1")

    @router.post("/guilds/{guild_id}/radar/network/signals/{signal_id}/retract")
    async def radar_network_retract(
        guild_id: int,
        signal_id: int,
        request: Request,
        session: Session = Depends(page_session),
    ) -> Any:
        """自サーバーが発信した共有シグナルを撤回する。"""
        form = await request.form()
        check_csrf(request, session, {"csrf": str(form.get("csrf", ""))})
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        actor_id = _to_int(session.user_id)
        if not actor_id:
            raise HTTPException(status_code=403, detail="操作ユーザーを特定できません。")
        reason = str(form.get("reason", "")).strip()
        try:
            await radar_network.retract_signal(
                db(request),
                guild_id,
                signal_id,
                actor_id=actor_id,
                reason=reason,
            )
        except LookupError:
            return _redirect(f"/guilds/{guild_id}/radar?error={quote('対象のシグナルが見つかりません。')}")
        except PermissionError:
            return _redirect(
                f"/guilds/{guild_id}/radar?error={quote('自サーバーが発信していないシグナルは撤回できません。')}"
            )
        except Exception:
            logger.exception(
                "共有シグナルの撤回に失敗しました guild=%s signal=%s actor=%s", guild_id, signal_id, actor_id
            )
            return _redirect(f"/guilds/{guild_id}/radar?error={quote('シグナルの撤回に失敗しました。')}")
        return _redirect(f"/guilds/{guild_id}/radar?saved=1")

    @router.post("/guilds/{guild_id}/radar/network/appeals/{appeal_id}")
    async def radar_network_resolve_appeal(
        guild_id: int,
        appeal_id: int,
        request: Request,
        session: Session = Depends(page_session),
    ) -> Any:
        """共有シグナルへの異議申立てを容認 / 却下する（自サーバー発信分のみ）。"""
        form = await request.form()
        check_csrf(request, session, {"csrf": str(form.get("csrf", ""))})
        guild = await write_guild_access(session, guild_id)
        if not can_manage_server(guild, session):
            raise HTTPException(status_code=403, detail=ADMIN_ONLY_ERROR)
        actor_id = _to_int(session.user_id)
        if not actor_id:
            raise HTTPException(status_code=403, detail="操作ユーザーを特定できません。")
        decision = str(form.get("decision", "")).strip().lower()
        if decision not in ("accept", "reject"):
            return _redirect(f"/guilds/{guild_id}/radar?error={quote('裁定は accept / reject を指定してください。')}")
        note = str(form.get("note", "")).strip()
        try:
            await radar_network.resolve_appeal(
                db(request),
                appeal_id,
                resolved_by=actor_id,
                accept=decision == "accept",
                note=note,
                guild_id=guild_id,
            )
        except LookupError:
            return _redirect(f"/guilds/{guild_id}/radar?error={quote('対象の異議申立てが見つかりません。')}")
        except PermissionError:
            return _redirect(
                f"/guilds/{guild_id}/radar?error={quote('自サーバーが発信していないシグナルの異議申立ては裁定できません。')}"
            )
        except ValueError:
            return _redirect(f"/guilds/{guild_id}/radar?error={quote('すでに裁定済みの異議申立てです。')}")
        except Exception:
            logger.exception(
                "異議申立ての裁定に失敗しました guild=%s appeal=%s actor=%s", guild_id, appeal_id, actor_id
            )
            return _redirect(f"/guilds/{guild_id}/radar?error={quote('異議申立ての裁定に失敗しました。')}")
        return _redirect(f"/guilds/{guild_id}/radar?saved=1")

    return router
