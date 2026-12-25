"""権限監査（`/guilds/{id}/audit`）の Web ダッシュボードルート（読み取り専用）。

- `/guilds/{id}/audit`: サーバーのロール・チャンネル権限の上書き・基本設定を、Bot の
  スナップショット（20 秒ごと更新）から `services/perm_audit.analyze()` で診断し、
  0〜100 点の安全度スコア・ランク・改善提案・設定のヒントを表示する。
- 書き込みは一切ない（POST/PUT を持たない）。権限や設定を変更する操作も提供しない。
- 閲覧は `guild_access()`（`ADMINISTRATOR` / `MANAGE_GUILD` / オーナー）だけ。
  Bot が起動していない（スナップショットが無い）ときは理由を画面に出す。
- ゲートウェイが切断中（`gateway_connected` が False）のときは、新しくてもその旨を警告し、
  管理者権限を持つ実人数の取得は行わない。
- スナップショットが古い（90 秒超）のときも警告し、実人数（`perm_audit.member_counts`）の取得は
  Bot の実効 `ready` が True のときだけ行う。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, guild_settings, perm_audit
from services import logging as audit_logging
from web.auth import Session
from web.deps import WebDeps

logger = logging.getLogger(__name__)


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/audit", response_class=HTMLResponse)
    async def audit_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """権限監査スコアと改善提案を表示する（読み取り専用）。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        settings = await guild_settings.get_settings(database, guild_id)
        logging_config = await audit_logging.get_config(database, guild_id)
        logging_channel_id = logging_config.log_channel_id if logging_config.enabled else None

        status = bot_bridge.snapshot_status()
        snapshot = bot_bridge.find_guild(guild_id) if status["snapshot_ready"] else None
        stale = snapshot is not None and bool(status["stale"])
        disconnected = snapshot is not None and status.get("gateway_connected") is False
        age_seconds = status["age_seconds"] if snapshot is not None else None

        admin_members: int | None = None
        admin_bots: int | None = None
        # 人数は Bot が完全に接続している（スナップショットが新しく、ゲートウェイも接続中）ときだけ取る。
        if snapshot is not None and status["ready"] and bot_bridge.has_action_runner():
            try:
                counts = await bot_bridge.run_action("perm_audit.member_counts", {"guild_id": guild_id})
            except Exception:  # noqa: BLE001 - 人数が取れなくても監査は表示する
                logger.warning("権限監査の管理者人数を取得できませんでした guild=%s", guild_id, exc_info=True)
                counts = {}
            if isinstance(counts, dict) and counts.get("ok"):
                admin_members = _int_or_none(counts.get("admin_members"))
                admin_bots = _int_or_none(counts.get("admin_bots"))

        result = perm_audit.analyze(
            snapshot,
            settings,
            admin_members=admin_members,
            admin_bots=admin_bots,
            logging_log_channel_id=logging_channel_id,
        )
        findings = [
            {
                "key": finding.key,
                "severity": finding.severity,
                "severity_label": perm_audit.SEVERITY_LABELS.get(finding.severity, finding.severity),
                "title": finding.title,
                "detail": finding.detail,
                "suggestion": finding.suggestion,
                "deduction": finding.deduction,
            }
            for finding in result.findings
        ]
        hints = [{"key": hint.key, "title": hint.title, "detail": hint.detail} for hint in result.hints]
        return render(
            request,
            "audit.html",
            session=session,
            guild=guild,
            active="audit",
            result=result,
            findings=findings,
            hints=hints,
            stale=stale,
            disconnected=disconnected,
            age_seconds=age_seconds,
            snapshot_ttl=int(bot_bridge.SNAPSHOT_TTL_SECONDS),
        )

    return router
