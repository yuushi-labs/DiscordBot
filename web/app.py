"""FastAPI 製の Web ダッシュボード（`python main.py` で Bot と同時に起動する）。

- 認証: Discord OAuth2（既定）。`DASHBOARD_DEV_TOKEN` を設定したときだけ開発用ログイン。
- 認可: ログインユーザーが `ADMINISTRATOR` / `MANAGE_GUILD` を持つギルドだけ操作できる。
- データ: Bot と同じ SQLite（WAL）を `services/` 経由で読み書きする。秘密情報は出さない。

このモジュールはアプリ生成（`create_app`）・lifespan・ミドルウェア・共通エラーハンドラ・
ルーター登録だけを持つ。ルート定義は `web/routes/`（機能別の `APIRouter`）、
実行時依存（セッション・認可・CSRF・テンプレート描画）は `web/deps.py`、
共通ヘルパーは `web/helpers.py`・`web/route_helpers.py`・`web/redirects.py` にある。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from services import bot_bridge, sessions
from services.database import Database
from services.settings_validation import (
    require_id as _require_int,
)
from services.settings_validation import (
    require_id_list as _require_int_list,
)
from web.auth import (
    LEGACY_NEXT_COOKIE_NAME,
    DiscordOAuthClient,
    OAuthClient,
)
from web.config import WebSettings, load_web_settings
from web.deps import WebDeps
from web.helpers import (
    ANNOUNCE_LABELS,
    AUDIT_DETAIL_PREVIEW_CHARS,
    BACKUP_LABELS,
    BASE_DIR,
    INVITE_PERMISSIONS,
    LEVELS_LABELS,
    LOGGING_LABELS,
    MANAGE_ROLES,
    MAX_BODY_BYTES,
    PRESETS,
    ROLE_SETTING_KEYS,
    STAGE_LABELS,
    STARBOARD_LABELS,
    STICKY_LABELS,
    TEMP_VOICE_LABELS,
    WEIGHT_LABELS,
    _to_int,
    analytics_period,
    apply_guild_settings,
    asset_version,
    avatar_url,
    build_invite_url,
    channel_id_of,
    format_audit_detail,
    format_bytes,
    guild_icon_url,
    private_text_channels,
    require_category_channel,
    require_private_channel,
    require_starboard_source,
    require_text_channel,
    require_voice_channel,
    starboard_source_channels,
    text_channels,
    voice_channels,
)
from web.log import logger
from web.redirects import (
    _internal_redirect_path,
    _redirect,
    _safe_redirect_url,
)
from web.routes.announce import create_router as create_announce_router
from web.routes.antiraid import create_router as create_antiraid_router
from web.routes.audit import create_router as create_audit_router
from web.routes.auth import create_router as create_auth_router
from web.routes.autorespond import create_router as create_autorespond_router
from web.routes.counters import create_router as create_counters_router
from web.routes.engagement import create_router as create_engagement_router
from web.routes.event import create_router as create_event_router
from web.routes.features import create_router as create_features_router
from web.routes.filter import create_router as create_filter_router
from web.routes.giveaway import create_router as create_giveaway_router
from web.routes.invites import create_router as create_invites_router
from web.routes.logging import create_router as create_logging_router
from web.routes.logs import create_router as create_logs_router
from web.routes.overview import create_router as create_overview_router
from web.routes.radar import create_router as create_radar_router
from web.routes.rolepanel import create_router as create_rolepanel_router
from web.routes.roles import create_router as create_roles_router
from web.routes.settings import create_router as create_settings_router
from web.routes.setup import create_router as create_setup_router
from web.routes.stickyroles import create_router as create_stickyroles_router
from web.routes.suggestions import create_router as create_suggestions_router
from web.routes.tags import create_router as create_tags_router
from web.routes.tempvoice import create_router as create_tempvoice_router
from web.routes.tickets import create_router as create_tickets_router
from web.routes.verify import create_router as create_verify_router
from web.routes.warn import create_router as create_warn_router

# 既存の `from web.app import ...`（テスト・外部参照）との互換のため、切り出し先の名前をここでも公開する。
__all__ = [
    "ANNOUNCE_LABELS",
    "BASE_DIR",
    "AUDIT_DETAIL_PREVIEW_CHARS",
    "BACKUP_LABELS",
    "INVITE_PERMISSIONS",
    "LEVELS_LABELS",
    "LOGGING_LABELS",
    "MANAGE_ROLES",
    "MAX_BODY_BYTES",
    "PRESETS",
    "ROLE_SETTING_KEYS",
    "STAGE_LABELS",
    "STARBOARD_LABELS",
    "STICKY_LABELS",
    "TEMP_VOICE_LABELS",
    "WEIGHT_LABELS",
    "BodyLimitMiddleware",
    "Database",
    "_internal_redirect_path",
    "_redirect",
    "_require_int",
    "_require_int_list",
    "_safe_redirect_url",
    "_to_int",
    "analytics_period",
    "apply_guild_settings",
    "asset_version",
    "avatar_url",
    "build_invite_url",
    "channel_id_of",
    "create_app",
    "format_audit_detail",
    "format_bytes",
    "guild_icon_url",
    "private_text_channels",
    "require_category_channel",
    "require_private_channel",
    "require_starboard_source",
    "require_text_channel",
    "require_voice_channel",
    "starboard_source_channels",
    "text_channels",
    "voice_channels",
]

# レート制限を厳しめに掛ける認証系パスの一覧（総当たり・コールバック連打の抑止）。
AUTH_PATHS = frozenset({"/auth/login", "/auth/callback", "/auth/dev", "/auth/logout"})


class _BodyTooLarge(Exception):
    """受信中に上限を超えた本文（ASGI ミドルウェア内で 413 にする）。"""


class BodyLimitMiddleware:
    """Content-Length が無い（チャンク転送）場合も、受信した本文の累積サイズを制限する。"""

    def __init__(self, app, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        total = 0

        async def limited_receive():
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.max_bytes:
                    raise _BodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _BodyTooLarge:
            with suppress(Exception):
                response = JSONResponse({"detail": "リクエストが大きすぎます。"}, status_code=413)
                await response(scope, receive, send)


def create_app(
    *,
    settings: WebSettings | None = None,
    oauth_client: OAuthClient | None = None,
    ready_event: asyncio.Event | None = None,
) -> FastAPI:
    """ダッシュボードの FastAPI アプリを組み立てる（DB 接続は lifespan で行う）。

    `ready_event` を渡すと、Bot 側の DB 準備（マイグレーション完了）を待ってから
    接続する。Bot と Web が同時に起動してマイグレーションが競合するのを防ぐ。
    """
    web_settings = settings or load_web_settings()
    oauth = oauth_client or DiscordOAuthClient(
        client_id=web_settings.client_id,
        client_secret=web_settings.client_secret,
        redirect_uri=web_settings.redirect_uri,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if ready_event is not None and not ready_event.is_set():
            logger.info("Bot の DB 準備（マイグレーション）を待っています…")
            await ready_event.wait()
        db = Database(web_settings.db_path)
        await db.connect()
        app.state.db = db

        async def cleanup_loop() -> None:
            """期限切れセッションを定期的に削除する（起動時・ログイン時だけでは溜まる）。"""
            while True:
                await asyncio.sleep(3600)
                try:
                    removed = await sessions.cleanup(db)
                    if removed:
                        logger.info("期限切れのダッシュボードセッションを %d 件削除しました", removed)
                except Exception:  # noqa: BLE001 - 掃除の失敗で Web を止めない
                    logger.exception("期限切れセッションの掃除に失敗しました")

        cleanup_task = asyncio.create_task(cleanup_loop(), name="session-cleanup")
        try:
            # `SESSION_SECRET` 未設定でも再起動でセッションが全部壊れないよう、
            # 一度だけ生成した鍵を DB に保存して使う。
            app.state.session_secret = await sessions.resolve_secret(db, web_settings.session_secret)
            removed = await sessions.cleanup(db)
            if removed:
                logger.info("期限切れのダッシュボードセッションを %d 件削除しました", removed)
            yield
        finally:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup_task
            await db.close()

    app = FastAPI(title="Moriq ダッシュボード", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.add_middleware(BodyLimitMiddleware)
    app.state.web_settings = web_settings
    # 明示設定があれば起動前から使える。未設定なら lifespan で DB から解決する。
    app.state.session_secret = web_settings.session_secret or ""
    app.state.oauth = oauth
    app.state.db = None

    static_dir = BASE_DIR / "static"
    version = asset_version(static_dir)
    app.state.asset_version = version
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        """ブラウザが既定で要求する `/favicon.ico` を、静的ディレクトリのアイコンで返す。"""
        icon_path = static_dir / "favicon.ico"
        if not icon_path.is_file():
            raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(
            icon_path,
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

    deps = WebDeps(app=app, web_settings=web_settings, oauth=oauth, templates=templates, version=version)

    @app.middleware("http")
    async def harden(request: Request, call_next):
        ip = deps.client_ip(request)
        if deps.rate_limited("global", ip, limit=600, window=60):
            return JSONResponse(
                {"detail": "リクエストが多すぎます。時間をおいてください。"},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        if request.url.path in AUTH_PATHS and deps.rate_limited(f"auth:{request.url.path}", ip, limit=20, window=60):
            logger.warning("認証エンドポイントへの試行が多すぎます path=%s ip=%s", request.url.path, ip)
            return JSONResponse(
                {"detail": "試行回数が多すぎます。1 分ほど待ってください。"},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        # 本体サイズの上限（Content-Length があれば先に見る）。
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > MAX_BODY_BYTES:
            return JSONResponse({"detail": "リクエストが大きすぎます。"}, status_code=413)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' https://cdn.discordapp.com data:; "
            "style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        if request.url.path.startswith(("/login", "/auth")):
            # 認証画面・コールバックはキャッシュさせない（戻るボタンでの再送・情報残りを防ぐ）。
            response.headers.setdefault("Cache-Control", "no-store")
        if deps.cookie_secure(request):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    # ---------------------------------------------------------------- routers
    # ルートの登録順は分割前の定義順を保つ（FastAPI は登録順に照合する）。
    app.include_router(create_auth_router(deps))
    app.include_router(create_overview_router(deps))
    app.include_router(create_setup_router(deps))
    app.include_router(create_features_router(deps))
    app.include_router(create_audit_router(deps))
    app.include_router(create_antiraid_router(deps))
    app.include_router(create_settings_router(deps))
    app.include_router(create_rolepanel_router(deps))
    app.include_router(create_tickets_router(deps))
    app.include_router(create_logs_router(deps))
    app.include_router(create_logging_router(deps))
    app.include_router(create_engagement_router(deps))
    app.include_router(create_counters_router(deps))
    app.include_router(create_invites_router(deps))
    app.include_router(create_verify_router(deps))
    app.include_router(create_tempvoice_router(deps))
    app.include_router(create_tags_router(deps))
    app.include_router(create_autorespond_router(deps))
    app.include_router(create_giveaway_router(deps))
    app.include_router(create_event_router(deps))
    app.include_router(create_announce_router(deps))
    app.include_router(create_stickyroles_router(deps))
    app.include_router(create_filter_router(deps))
    app.include_router(create_warn_router(deps))
    app.include_router(create_radar_router(deps))
    app.include_router(create_suggestions_router(deps))
    app.include_router(create_roles_router(deps))

    # ---------------------------------------------------------------- errors
    # 画面のページを開いたときのエラーは、JSON をそのまま見せずに読める案内にする
    # （サーバー一覧が古い・権限を剥がされたあとにブックマークから開いた、などで起きる）。
    # `/api/...` は従来どおり JSON を返す（呼び出し側が `detail` を読むため）。
    ERROR_HEADINGS = {
        400: "入力内容を確認してください",
        403: "この操作をする権限がありません",
        404: "ページが見つかりません",
        409: "ほかの操作と重なりました",
        429: "リクエストが多すぎます",
    }
    # フレームワーク既定の英語（"Not Found" など）を画面に出さない。
    ERROR_DETAILS = {
        400: "URL や入力内容を確認してください。",
        403: "このページを表示する権限がありません。",
        404: "ページが見つかりません。",
        405: "このページでは、その操作はできません。",
        409: "ほかの操作と重なりました。",
        429: "リクエストが多すぎます。少し待ってからもう一度お試しください。",
    }
    DEFAULT_GUIDANCE = (
        "この画面は、ダッシュボードのページを開いたときに「表示できない理由」をお知らせするためのものです。"
    )
    # 状態ごとに案内を出し分ける（404 に「権限」の説明を出さない）。
    ERROR_GUIDANCE = {
        403: (
            "操作できるサーバーは、Discord の「管理者」または「サーバー管理」権限を持つサーバーだけです。"
            "権限を変えた直後は、いったんログアウトして入り直すと最新の状態になります。"
        ),
        404: "URL が変わったか、サーバーから外れた可能性があります。ダッシュボードの一覧から開き直してください。",
        409: "ほかの操作と重なりました。画面を再読み込みして、いまの状態を確認してください。",
        429: "短時間に多くの操作がありました。表示された秒数だけ待ってから、もう一度お試しください。",
    }
    ERROR_DETAIL_FALLBACKS = {"Not Found", "Method Not Allowed", "Internal Server Error", "Bad Request"}

    def accepts_html(request: Request) -> bool:
        """ブラウザの画面として開かれたか（API の呼び出しかを分ける）。"""
        if request.url.path.startswith(("/api/", "/static/")):
            return False
        # fetch/axios の既定は `*/*` なので、それも画面として扱う（JSON を期待するのは `/api/`）。
        accept = request.headers.get("accept", "")
        return "application/json" not in accept or "text/html" in accept

    def retry_after_seconds(raw: str | None) -> int | None:
        """`Retry-After` を秒数にする（秒数と RFC 1123 の HTTP-date の両方を受け付ける）。"""
        if raw is None:
            return None
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            pass
        try:
            moment = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return max(0, int((moment - datetime.now(UTC)).total_seconds()))

    async def error_page(
        request: Request,
        *,
        status_code: int,
        detail: str,
        heading: str | None = None,
        guidance: str | None = None,
        retry_after: int | None = None,
    ) -> HTMLResponse:
        """エラーを、ブラウザで読める案内ページにする（JSON をそのまま見せない）。"""
        session = None
        try:
            session = await deps.current_session(request)
        except HTTPException:
            # 未ログイン（＝セッションが無い）は想定内。トレースバックをログに出さない。
            session = None
        except Exception:  # noqa: BLE001 - 案内の表示をセッションの読み取りに依存させない
            logger.exception("エラー画面用のセッションを読めませんでした")
        context: dict[str, Any] = {
            "status_code": status_code,
            "heading": heading or ERROR_HEADINGS.get(status_code, "このページは表示できません"),
            "detail": detail,
            "guidance": guidance or ERROR_GUIDANCE.get(status_code, DEFAULT_GUIDANCE),
            # セッションが無い 403 は「ログインし直す」導線を出す（再ログインすれば直るため）。
            "login_required": session is None and status_code in (401, 403),
            "retry_after": retry_after,
            "csrf_retry": getattr(request.state, "csrf_retry", None),
            "session": session,
            "guild": None,
            "guilds": [],
            "csrf": session.csrf if session is not None else "",
            "presets": PRESETS,
            "stage_labels": STAGE_LABELS,
            "bot_status": bot_bridge.snapshot_status(),
            "uptime": bot_bridge.uptime_seconds(),
            "invite_url": build_invite_url(web_settings.client_id),
            "asset_version": version,
            "guild_icon_url": guild_icon_url,
            "avatar_url": avatar_url(session.user_id, session.avatar) if session is not None else None,
        }
        response = templates.TemplateResponse(
            request=request, name="error.html", context=context, status_code=status_code
        )
        if retry_after is not None:
            response.headers["Retry-After"] = str(retry_after)
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        """パスの ID が数字でない、など型の検証に失敗したときの応答。

        画面のページは読める案内（HTML）にし、`/api/...` は従来どおり 422 の JSON を返す。
        """
        if accepts_html(request):
            return await error_page(
                request,
                status_code=400,
                detail="URL の指定（サーバー ID など）を確認してください。ダッシュボードの一覧から開き直すと確実です。",
            )
        # `errors()` の `ctx` には `ValueError` などのオブジェクトが入るため、
        # そのまま JSON にすると 500 になる（FastAPI 既定と同じ `jsonable_encoder` を通す）。
        return JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)

    # `StarletteHTTPException` で登録する（FastAPI の `HTTPException` はその派生なので、
    # 存在しない URL の 404 も同じ案内になる）。
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 302:
            location = (exc.headers or {}).get("Location", "/login")
            response = _redirect(location, default="/login")
            target = getattr(request.state, "login_next", None)
            if target and location.startswith("/login") and app.state.session_secret:
                response.headers["location"] = "/login?resume=1"
                # 戻り先はサーバー側に一時保存し、Cookie には署名付きトークンだけを入れる。
                deps.issue_next_cookie(request, response, str(target))
                response.delete_cookie(LEGACY_NEXT_COOKIE_NAME, path="/", secure=deps.cookie_secure(request))
            return response
        if exc.status_code >= 400 and accepts_html(request):
            detail = str(exc.detail or "")
            if not detail or detail in ERROR_DETAIL_FALLBACKS:
                detail = ERROR_DETAILS.get(exc.status_code, "このページは表示できません。")
            retry_after = retry_after_seconds((exc.headers or {}).get("Retry-After"))
            heading = None
            guidance = None
            if exc.status_code == 403 and ("再読み込み" in detail or "確認に失敗" in detail):
                # CSRF 切れは権限不足ではない。ログアウトを促さず、再読み込みだけを案内する。
                heading = "もう一度お試しください"
                guidance = (
                    "画面を開いたまま時間が経ち、安全のための確認に失敗しました。"
                    "画面を再読み込みするか、下のボタンで入力内容を保持したまま保存し直してください。"
                )
            return await error_page(
                request,
                status_code=exc.status_code,
                detail=detail,
                heading=heading,
                guidance=guidance,
                retry_after=retry_after,
            )
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    return app
