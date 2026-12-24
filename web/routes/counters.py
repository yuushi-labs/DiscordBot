"""サーバー統計カウンター（`/counter`）の Web ダッシュボードルート。

- `/guilds/{id}/counters`: ギルド全体の ON/OFF・更新間隔、登録済みカウンターの一覧（現在値プレビュー・
  直近の結果・エラー・次の編集までの残り秒）、追加・編集・削除・個別 ON/OFF。
- 書き込みはすべて CSRF・`write_guild_access()`（キャッシュを使わず毎回照会）・`manage_guild` を確認し、
  `revision` で同時編集を検出する。変更は `dashboard_audit_logs` と、詳細監査ログが ON のギルドでは
  `counter_admin_action` にも記録する（`/counter` と同じイベント種別）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, role_validation
from services import counters as counters_service
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    COUNTER_LABELS,
    _change_lines,
    _snapshot_channel_map,
    _to_int,
    counter_channels,
)
from web.redirects import _redirect
from web.route_helpers import can_manage_server, check_channel_live, record_module_change

MANAGE_ERROR = "この操作には「サーバー管理」と「チャンネルの管理」権限（または管理者）が必要です。"


def _can_manage_counters(guild: dict[str, Any], session: Session) -> bool:
    """統計カウンターを操作してよいか（Bot が名前を変えるため両方の権限を求める）。"""
    return can_manage_server(guild, session) and role_validation.can_manage_channels(guild, dev=session.dev)


def _revision_from_form(form: Any) -> int:
    """フォームの `revision`（画面を開いた時点の設定の世代）を整数で取り出す。"""
    raw = form.get("revision")
    try:
        return int(str(raw if raw is not None else "").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。") from exc


def _describe_change(key: str, before: Any, after: Any) -> str | None:
    """監査ログ用の差分表示（更新間隔は分、種類は日本語名にする）。"""
    label = COUNTER_LABELS.get(key, key)
    if key == "interval_seconds":
        return (
            f"{label}: {counters_service.format_interval(int(before))} → {counters_service.format_interval(int(after))}"
        )
    if key == "kind":
        return f"{label}: {counters_service.kind_label(str(before))} → {counters_service.kind_label(str(after))}"
    return None


def _snapshot_channel_entry(guild_id: int, channel_id: int) -> dict[str, Any] | None:
    snapshot = bot_bridge.find_guild(guild_id) or {}
    return _snapshot_channel_map(snapshot).get(channel_id)


def _validate_channel_snapshot(guild_id: int, channel_id: int) -> None:
    """Bot 起動中に Discord から確認できないときの代わりに、スナップショットで種別を確かめる。"""
    entry = _snapshot_channel_entry(guild_id, channel_id)
    if entry is None:
        raise ValueError("カウンターにするチャンネルが見つかりません（一覧にない ID は指定できません）。")
    problem = counters_service.channel_type_problem(str(entry.get("type")))
    if problem is not None:
        raise ValueError(problem)
    if entry.get("bot_can_manage_channels") is False:
        raise ValueError("Bot にそのチャンネルの「チャンネルの管理」権限がありません。")


async def _check_channel(guild_id: int, channel_id: int) -> None:
    """保存の直前に、カウンターに使えるチャンネルかを確かめる（使えなければ理由を投げる）。"""
    checked, problem = await check_channel_live("counters.check_channel", guild_id, channel_id)
    if checked:
        if problem is not None:
            raise ValueError(problem)
        return
    _validate_channel_snapshot(guild_id, channel_id)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/counters", response_class=HTMLResponse)
    async def counters_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """統計カウンターの設定・一覧・追加・編集・削除。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        config = await counters_service.get_config(database, guild_id)
        counters = await counters_service.list_counters(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        channel_map = _snapshot_channel_map(snapshot)
        stats = counters_service.stats_from_snapshot(snapshot)
        now = datetime.now(UTC)
        rows: list[dict[str, Any]] = []
        for counter in counters:
            entry = channel_map.get(counter.channel_id)
            channel_label = f"#{entry.get('name')}" if entry and entry.get("name") else f"ID {counter.channel_id}"
            preview_value = stats.get(counter.kind)
            preview_fallback = False
            if preview_value is None:
                preview_value = counter.last_value
                preview_fallback = preview_value is not None
            preview: str | None = None
            if preview_value is not None:
                try:
                    preview = counters_service.preview_name(counter.template, preview_value)
                except ValueError:
                    preview = None
            rows.append(
                {
                    "id": counter.id,
                    "channel_id": counter.channel_id,
                    "channel_label": channel_label,
                    "channel_type_label": (
                        counters_service.CHANNEL_TYPE_LABELS.get(str(entry.get("type")), "チャンネル")
                        if entry
                        else "一覧にない"
                    ),
                    "channel_missing": entry is None,
                    "kind": counter.kind,
                    "kind_label": counters_service.kind_label(counter.kind),
                    "template": counter.template,
                    "preview": preview,
                    "preview_value": preview_value,
                    "preview_fallback": preview_fallback,
                    "enabled": counter.enabled,
                    "auto_disabled": counter.auto_disabled,
                    "last_name": counter.last_name,
                    "last_value": counter.last_value,
                    "last_checked_at": counter.last_checked_at,
                    "last_edit_at": counter.last_edit_at,
                    "last_error": counter.last_error,
                    "failure_count": counter.failure_count,
                    "cooldown_remaining": counters_service.edit_cooldown_remaining(counter, now=now),
                }
            )
        used_channels = {counter.channel_id for counter in counters}
        channels = [channel for channel in counter_channels(guild_id) if channel["id"] not in used_channels]
        return render(
            request,
            "counters.html",
            session=session,
            guild=guild,
            active="counters",
            can_manage=_can_manage_counters(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            settings=config,
            counters=rows,
            kinds=[
                {"value": kind, "label": label, "default_template": counters_service.DEFAULT_TEMPLATES[kind]}
                for kind, label in counters_service.KINDS.items()
            ],
            channels=channels,
            max_counters=counters_service.MAX_COUNTERS_PER_GUILD,
            min_minutes=counters_service.MIN_INTERVAL_MINUTES,
            max_minutes=counters_service.MAX_INTERVAL_MINUTES,
            interval_minutes=counters_service.interval_minutes(config.interval_seconds),
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/counters")
    async def counters_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """ギルド全体の ON/OFF と更新間隔を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/counters"
        if not _can_manage_counters(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        try:
            revision = _revision_from_form(form)
            enabled = role_validation.flag_enabled(form.get("enabled"))
            interval_seconds = counters_service.validate_interval_minutes(form.get("interval_minutes"))
            _, changes = await counters_service.save_config(
                database,
                guild_id,
                enabled=enabled,
                interval_seconds=interval_seconds,
                updated_by=_to_int(session.user_id),
                expected_revision=revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            lines = _change_lines(COUNTER_LABELS, changes, describe=_describe_change)
            await record_module_change(
                database,
                guild_id,
                session,
                action="counters.update",
                event_type="counter_admin_action",
                summary="統計カウンターの設定を変更",
                changes=lines,
            )
        return _redirect(f"{back}?saved=1")

    # `/counters/add` は `/counters/{channel_id}` より先に登録する（`add` が ID として解釈されないように）。
    @router.post("/guilds/{guild_id}/counters/add")
    async def counters_add(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """カウンターを追加する（最大 5 個・同じチャンネルは 1 つ）。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/counters"
        if not _can_manage_counters(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        try:
            revision = _revision_from_form(form)
            channel_id = _require_int(form.get("channel_id"), field_name="カウンターにするチャンネル")
            if channel_id is None:
                raise ValueError("カウンターにするチャンネルを選んでください。")
            kind = counters_service.validate_kind(form.get("kind"))
            raw_template = form.get("template")
            template_text = str(raw_template).strip() if raw_template is not None else ""
            if not template_text:
                template_text = counters_service.DEFAULT_TEMPLATES[kind]
            template_text = counters_service.validate_template(template_text)
            await _check_channel(guild_id, channel_id)
            counter = await counters_service.add_counter(
                database,
                guild_id,
                channel_id,
                kind,
                template_text,
                actor_id=_to_int(session.user_id),
                expected_revision=revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="counters.add",
            event_type="counter_admin_action",
            summary=f"統計カウンターを追加: <#{counter.channel_id}>",
            target_id=counter.channel_id,
            changes=[
                f"チャンネル: <#{counter.channel_id}>",
                f"種類: {counters_service.kind_label(counter.kind)}",
                f"テンプレート: {counter.template}",
            ],
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/counters/{channel_id}")
    async def counters_edit(request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)):
        """カウンターの種類・テンプレートを変更する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/counters"
        if not _can_manage_counters(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        try:
            revision = _revision_from_form(form)
            kind = counters_service.validate_kind(form.get("kind"))
            template_text = counters_service.validate_template(form.get("template"))
            _, changes = await counters_service.update_counter(
                database,
                guild_id,
                channel_id,
                kind=kind,
                template=template_text,
                actor_id=_to_int(session.user_id),
                expected_revision=revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            lines = _change_lines(COUNTER_LABELS, changes, describe=_describe_change)
            await record_module_change(
                database,
                guild_id,
                session,
                action="counters.edit",
                event_type="counter_admin_action",
                summary=f"統計カウンターを変更: <#{channel_id}>",
                target_id=channel_id,
                changes=lines,
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/counters/{channel_id}/toggle")
    async def counters_toggle(
        request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)
    ):
        """カウンター 1 個の ON/OFF を切り替える。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/counters"
        if not _can_manage_counters(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        try:
            revision = _revision_from_form(form)
            requested = str(form.get("state") or "").strip().lower()
            if requested not in {"on", "off"}:
                raise ValueError("切り替える状態（on / off）が正しくありません。")
            enabled = requested == "on"
            _, changes = await counters_service.set_counter_enabled(
                database,
                guild_id,
                channel_id,
                enabled,
                actor_id=_to_int(session.user_id),
                expected_revision=revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="counters.toggle",
                event_type="counter_admin_action",
                summary=f"統計カウンターを{'再開' if enabled else '停止'}: <#{channel_id}>",
                target_id=channel_id,
                changes=_change_lines(COUNTER_LABELS, changes, describe=_describe_change),
            )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/counters/{channel_id}/delete")
    async def counters_delete(
        request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)
    ):
        """カウンターを削除する（チャンネル名はそのまま残る）。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/counters"
        if not _can_manage_counters(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        try:
            revision = _revision_from_form(form)
            removed = await counters_service.remove_counter(
                database,
                guild_id,
                channel_id,
                actor_id=_to_int(session.user_id),
                expected_revision=revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if not removed:
            return _redirect(f"{back}?error={quote('そのチャンネルのカウンターは登録されていません。')}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="counters.remove",
            event_type="counter_admin_action",
            summary=f"統計カウンターを削除: <#{channel_id}>",
            target_id=channel_id,
            changes=[f"削除: <#{channel_id}>"],
        )
        return _redirect(f"{back}?saved=1")

    return router
