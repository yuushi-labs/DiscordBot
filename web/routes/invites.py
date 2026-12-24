"""招待トラッカー（`/invites`）の Web ダッシュボードルート。

- `/guilds/{id}/invites`: ギルド全体の ON/OFF・ログ通知チャンネル（非公開のみ）・Fake 判定日数・
  新規アカウントの参考日数、招待者ランキング、最近の参加記録（帰属の判定・状態）、履歴のリセット。
- 書き込みはすべて CSRF・`write_guild_access()`（キャッシュを使わず毎回照会）・`manage_guild` を確認し、
  `revision` で同時編集を検出する。変更は `dashboard_audit_logs` と、詳細監査ログが ON のギルドでは
  `invite_admin_action` にも記録する（`/invites` と同じイベント種別）。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, role_validation
from services import invites as invites_service
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    INVITE_LABELS,
    _change_lines,
    _snapshot_channel_map,
    _to_int,
    private_text_channels,
)
from web.log import logger
from web.redirects import _redirect
from web.route_helpers import can_manage_server, check_channel_live, record_module_change, run_bot_action

MANAGE_ERROR = "この操作には「サーバー管理」権限（または管理者）が必要です。"
LEADERBOARD_LIMIT = 20
RECENT_LIMIT = 20


def _revision_from_form(form: Any) -> int:
    """フォームの `revision`（画面を開いた時点の設定の世代）を整数で取り出す。"""
    raw = form.get("revision")
    try:
        return int(str(raw if raw is not None else "").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("画面の状態が古い可能性があります。再読み込みしてから、もう一度お試しください。") from exc


def _channel_text(channel_id: Any) -> str:
    return f"<#{channel_id}>" if channel_id else "なし"


def _describe_change(key: str, before: Any, after: Any) -> str | None:
    """監査ログ用の差分表示（チャンネルはメンション、日数は「日」付きにする）。"""
    label = INVITE_LABELS.get(key, key)
    if key == "log_channel_id":
        return f"{label}: {_channel_text(before)} → {_channel_text(after)}"
    if key in {"fake_days", "new_account_days"}:
        return f"{label}: {before} 日 → {after} 日"
    return None


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/invites", response_class=HTMLResponse)
    async def invites_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """招待トラッカーの設定・ランキング・最近の参加記録。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        config = await invites_service.get_config(database, guild_id)
        summary = await invites_service.summary(database, guild_id)
        leaders = await invites_service.leaderboard(database, guild_id, limit=LEADERBOARD_LIMIT)
        inviter_total = await invites_service.count_inviters(database, guild_id)
        recent = await invites_service.recent_uses(database, guild_id, limit=RECENT_LIMIT)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        channel_map = _snapshot_channel_map(snapshot)
        current_channel = channel_map.get(config.log_channel_id) if config.log_channel_id else None
        leaderboard_rows = [
            {
                "rank": index,
                "inviter_id": row.inviter_id,
                "inviter_name": row.inviter_name or "名前不明",
                "total": row.total,
                "regular": row.regular,
                "left": row.left,
                "fake": row.fake,
                "new_accounts": row.new_accounts,
            }
            for index, row in enumerate(leaders, start=1)
        ]
        recent_rows = [
            {
                "id": use.id,
                "user_id": use.user_id,
                "user_name": use.user_name or f"ID {use.user_id}",
                "invite_code": use.invite_code,
                "inviter_id": use.inviter_id,
                "inviter_name": use.inviter_name,
                "resolution": use.resolution,
                "resolution_label": invites_service.resolution_label(use.resolution),
                "detail_label": invites_service.detail_label(use.resolution_detail),
                "state": use.state,
                "state_label": invites_service.state_label(use.state),
                "new_account": use.new_account,
                "joined_at": use.joined_at,
                "left_at": use.left_at,
            }
            for use in recent
        ]
        return render(
            request,
            "invites.html",
            session=session,
            guild=guild,
            active="invites",
            can_manage=can_manage_server(guild, session),
            bot_running=bot_bridge.has_action_runner(),
            settings=config,
            summary=summary,
            leaderboard=leaderboard_rows,
            inviter_total=inviter_total,
            recent=recent_rows,
            private_channels=private_text_channels(guild_id),
            current_channel_name=(str(current_channel.get("name")) if current_channel else None),
            fake_days_min=invites_service.MIN_FAKE_DAYS,
            fake_days_max=invites_service.MAX_FAKE_DAYS,
            new_account_days_min=invites_service.MIN_NEW_ACCOUNT_DAYS,
            new_account_days_max=invites_service.MAX_NEW_ACCOUNT_DAYS,
            saved=request.query_params.get("saved"),
            reset=request.query_params.get("reset"),
            cache_warning=request.query_params.get("cache_warning"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/invites")
    async def invites_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """招待トラッカーの設定（ON/OFF・ログ通知チャンネル・Fake 判定日数・新規アカウント日数）を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/invites"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        current = await invites_service.get_config(database, guild_id)
        try:
            revision = _revision_from_form(form)
            enabled = role_validation.flag_enabled(form.get("enabled"))
            fake_days = invites_service.validate_fake_days(form.get("fake_days"))
            new_account_days = invites_service.validate_new_account_days(form.get("new_account_days"))
            raw_channel = str(form.get("log_channel_id") or "").strip()
            channel_id = _require_int(raw_channel, field_name="ログ通知チャンネル") if raw_channel else None
            # 新しい宛先・ON のまま保存するときは、公開に変わっていないかを毎回確かめる（fail-closed）。
            # 既存の宛先を変えずに OFF にする操作は許す（通知を止めるために詰まらせない）。
            if channel_id is not None and (enabled or channel_id != current.log_channel_id):
                checked, problem = await check_channel_live("channel.check_private", guild_id, channel_id)
                if checked:
                    if problem is not None:
                        raise ValueError(problem)
                else:
                    problem = role_validation.private_log_channel_problem(
                        bot_bridge.find_guild(guild_id), channel_id, label="ログ通知チャンネル"
                    )
                    if problem is not None:
                        raise ValueError(problem)
            saved, changes = await invites_service.save_config(
                database,
                guild_id,
                enabled=enabled,
                log_channel_id=channel_id,
                fake_days=fake_days,
                new_account_days=new_account_days,
                updated_by=_to_int(session.user_id),
                expected_revision=revision,
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            lines = _change_lines(INVITE_LABELS, changes, describe=_describe_change)
            await record_module_change(
                database,
                guild_id,
                session,
                action="invites.update",
                event_type="invite_admin_action",
                summary="招待トラッカーの設定を変更",
                changes=lines,
            )
            if saved.enabled and not current.enabled and bot_bridge.has_action_runner():
                # 有効化した時点の招待一覧でキャッシュを用意する（最初の参加から差分で特定できるように）。
                result = await run_bot_action("invites.refresh_cache", {"guild_id": guild_id})
                if not result.get("ok"):
                    logger.warning(
                        "Web からの有効化で招待キャッシュを用意できませんでした guild=%s: %s",
                        guild_id,
                        result.get("reason"),
                    )
                    # キャッシュを作れなかったことを画面でも伝える（次の参加は unknown になる）。
                    return _redirect(f"{back}?saved=1&cache_warning=1")
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/invites/reset")
    async def invites_reset(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """招待履歴（参加記録）をリセットする（招待キャッシュと設定は残す）。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/invites"
        if not can_manage_server(guild, session):
            return _redirect(f"{back}?error={quote(MANAGE_ERROR)}")
        database = db(request)
        try:
            revision = _revision_from_form(form)
            deleted = await invites_service.reset_history(database, guild_id, expected_revision=revision)
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="invites.reset",
            event_type="invite_admin_action",
            summary="招待履歴をリセット",
            changes=[f"削除した参加記録: {deleted} 件"],
        )
        return _redirect(f"{back}?saved=1&reset={deleted}")

    return router
