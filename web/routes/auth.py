"""認証・OAuth2 ログイン・セッション Cookie のルート（`/login`・`/auth/*`）。"""

from __future__ import annotations

import hmac
from contextlib import suppress

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from services import bot_bridge, dashboard, sessions
from web.auth import (
    COOKIE_NAME,
    LEGACY_COOKIE_NAME,
    LEGACY_NEXT_COOKIE_NAME,
    LEGACY_STATE_COOKIE_NAME,
    NEXT_COOKIE_NAME,
    NEXT_TTL_SECONDS,
    STATE_COOKIE_NAME,
    Session,
    load_next_path,
    load_session_id,
    manageable_guilds,
    new_state,
    safe_next,
    sign_next_path,
    sign_session_id,
    state_is_valid,
    trimmed_guilds,
)
from web.deps import WebDeps
from web.helpers import _to_int, guild_icon_url
from web.log import logger
from web.redirects import _redirect


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    app = deps.app
    web_settings = deps.web_settings
    oauth = deps.oauth
    templates = deps.templates
    version = deps.version
    current_session = deps.current_session
    store_session = deps.store_session
    cookie_secure = deps.cookie_secure
    state_cookie_kwargs = deps.state_cookie_kwargs
    session_cookie_kwargs = deps.session_cookie_kwargs
    auth_log_context = deps.auth_log_context
    check_csrf = deps.check_csrf
    db = deps.db
    rate_limited = deps.rate_limited
    client_ip = deps.client_ip
    redirect_login_error = deps.redirect_login_error

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(
        request: Request,
        error: str | None = None,
        next: str | None = None,
        resume: bool = False,
    ) -> Response:
        session = await current_session(request)
        if session is not None:
            return _redirect(safe_next(next))
        if next is not None:
            next_path = safe_next(next)
        elif resume:
            next_path = load_next_path(request.cookies.get(NEXT_COOKIE_NAME), app.state.session_secret) or "/"
        else:
            next_path = "/"
        response = templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "oauth_configured": web_settings.oauth_configured,
                "dev_enabled": web_settings.dev_enabled,
                "error": error,
                "next_path": next_path,
                "asset_version": version,
                "guild_icon_url": guild_icon_url,
            },
        )
        response.delete_cookie(LEGACY_NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        if next_path == "/":
            response.delete_cookie(NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        return response

    @router.get("/auth/login")
    async def auth_login(request: Request, next: str | None = None) -> RedirectResponse:
        if not web_settings.oauth_configured:
            return _redirect("/login?error=not_configured")
        state = new_state()
        response = RedirectResponse(oauth.authorize_url(state), status_code=302)
        response.set_cookie(STATE_COOKIE_NAME, state, **state_cookie_kwargs(request))
        target = safe_next(next)
        if target != "/" and app.state.session_secret:
            response.set_cookie(
                NEXT_COOKIE_NAME,
                sign_next_path(target, app.state.session_secret),
                max_age=NEXT_TTL_SECONDS,
                httponly=True,
                samesite="lax",
                secure=cookie_secure(request),
                path="/",
            )
        else:
            # 戻り先がルート、または署名鍵が未解決なら、前回の戻り先を残さない。
            # 未ログイン時の戻り先は、ログイン画面のリンクが `?next=` で明示的に引き継ぐ。
            response.delete_cookie(NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.delete_cookie(LEGACY_NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        logger.info("Discord の認可画面へリダイレクトします（%s）", auth_log_context(request))
        return response

    @router.get("/auth/callback")
    async def auth_callback(request: Request, code: str | None = None, state: str | None = None) -> RedirectResponse:
        """Discord から戻る入口。失敗した理由が分かるよう、段階ごとに別のエラーコードで返す。"""
        context = auth_log_context(request)
        if not app.state.session_secret:
            # `lifespan` 未実行などで鍵が未解決のうちに code を使い捨てると、
            # 既存セッションの削除だけが確定して再ログインもできなくなる。
            # code の交換・セッションの削除より先に、何も変えずに戻す。
            logger.error("セッション秘密が未解決のため、ログインを受け付けません（lifespan 未実行）")
            return redirect_login_error(request, "session_secret")
        if not code:
            logger.warning("OAuth2 コールバックに code がありません（%s）", context)
            return redirect_login_error(request, "missing_code")
        state_candidates = [
            value
            for value in (
                request.cookies.get(STATE_COOKIE_NAME),
                request.cookies.get(LEGACY_STATE_COOKIE_NAME),
            )
            if value
        ]
        if not state_candidates:
            # Cookie が届いていない（ブラウザが保存していない / SameSite で送られていない）。
            logger.warning("OAuth2 の state Cookie が届きませんでした（%s）", context)
            return redirect_login_error(request, "state_missing")
        cookie_state = next((value for value in state_candidates if state_is_valid(value, state)), None)
        if cookie_state is None:
            logger.warning("OAuth2 の state が一致しません（%s）", context)
            return redirect_login_error(request, "state_mismatch")
        try:
            token = await oauth.exchange_code(code)
        except Exception:
            # 主な原因: DISCORD_REDIRECT_URI が Developer Portal の登録値と一致しない / Secret 違い / 期限切れ code。
            logger.exception("Discord のトークン交換に失敗しました（%s）", context)
            return redirect_login_error(request, "token_exchange")
        try:
            user = await oauth.fetch_user(token)
            guilds = await oauth.fetch_guilds(token)
        except Exception:
            logger.exception("Discord のユーザー情報・ギルド一覧を取得できませんでした（%s）", context)
            return redirect_login_error(request, "discord_profile")
        session = Session(
            user_id=str(user.get("id", "")),
            name=str(user.get("global_name") or user.get("username") or "Discord ユーザー"),
            avatar=str(user["avatar"]) if user.get("avatar") else None,
            # セッションは DB に保存するので、Cookie の 4KB を気にせず管理サーバーを全部持てる。
            guilds=trimmed_guilds(manageable_guilds(guilds), limit=200, max_bytes=64_000),
            access_token=token,
        )
        await sessions.cleanup(db(request))
        # 再ログイン時に同じ人の古いセッションを失効させる（盗まれた旧 Cookie を 12 時間使わせない）。
        await sessions.delete_user_sessions(db(request), session.user_id)
        session_id = await store_session(request, session)
        cookie_value = sign_session_id(session_id, app.state.session_secret)
        # ログイン前に開こうとしていたページへ戻す（安全な相対パスだけ）。
        response = _redirect(safe_next(load_next_path(request.cookies.get(NEXT_COOKIE_NAME), app.state.session_secret)))
        response.delete_cookie(STATE_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.delete_cookie(LEGACY_STATE_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.delete_cookie(NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.delete_cookie(LEGACY_NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.set_cookie(COOKIE_NAME, cookie_value, **session_cookie_kwargs(request))
        logger.info(
            "ログインしました: user=%s guilds=%d cookie_bytes=%d secure=%s（%s）",
            session.user_id,
            len(session.guilds),
            len(cookie_value),
            session_cookie_kwargs(request)["secure"],
            context,
        )
        with suppress(Exception):
            await dashboard.record(
                db(request),
                guild_id=None,
                actor=session.name,
                action="auth.login",
                detail={"guilds": len(session.guilds), "ip": client_ip(request)},
                actor_id=session.user_id,
                dev=session.dev,
            )
        return response

    @router.post("/auth/dev")
    async def auth_dev(request: Request) -> RedirectResponse:
        if not web_settings.dev_enabled:
            # 弱い/未設定のトークンは「無効」として扱う（理由は起動ログに残す）。
            if web_settings.dev_token:
                logger.warning(
                    "DASHBOARD_DEV_TOKEN を無効化しました（16 文字未満、または非ループバック公開時に "
                    "DASHBOARD_DEV_TOKEN_ALLOW_REMOTE 未設定）。"
                )
            raise HTTPException(status_code=403, detail="開発用ログインは無効です。")
        if not app.state.session_secret:
            # 既存セッションを削除した後に保存で失敗するより先に、何も変えずに戻す。
            logger.error("セッション秘密が未解決のため、開発用ログインを受け付けません（lifespan 未実行）")
            return redirect_login_error(request, "session_secret")
        ip = client_ip(request)
        if rate_limited("dev-login", ip, limit=5, window=60):
            logger.warning("開発用ログインの試行が多すぎます ip=%s", ip)
            raise HTTPException(
                status_code=429,
                detail="試行回数が多すぎます。1 分ほど待ってください。",
                headers={"Retry-After": "60"},
            )
        form = await request.form()
        token = str(form.get("token", ""))
        if not hmac.compare_digest(token.encode("utf-8"), web_settings.dev_token.encode("utf-8")):
            logger.warning("開発用ログインに失敗しました ip=%s", ip)
            return redirect_login_error(request, "dev_token")
        known = {int(guild_id) for guild_id in bot_bridge.guild_ids()}
        guilds = [
            {"id": str(guild["id"]), "name": str(guild.get("name", "")), "icon": None}
            for guild in (bot_bridge.get_snapshot().get("guilds") or [])
            if int(guild.get("id", 0)) in known
        ]
        session = Session(
            user_id="dev",
            name="開発モード",
            guilds=trimmed_guilds(guilds) or [{"id": "0", "name": "開発用サーバー", "icon": None}],
            dev=True,
        )
        await sessions.delete_user_sessions(db(request), session.user_id)
        session_id = await store_session(request, session)
        audit_db = db(request)
        for guild in session.guilds:
            guild_id = _to_int(guild.get("id"))
            if guild_id:
                await dashboard.record(
                    audit_db,
                    guild_id=guild_id,
                    actor="開発モード",
                    action="auth.dev_login",
                    detail={"ip": ip},
                    actor_id="dev",
                    dev=True,
                )
        response = _redirect(safe_next(str(form.get("next", ""))))
        response.set_cookie(
            COOKIE_NAME,
            sign_session_id(session_id, app.state.session_secret),
            **session_cookie_kwargs(request),
        )
        response.delete_cookie(NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.delete_cookie(LEGACY_NEXT_COOKIE_NAME, path="/", secure=cookie_secure(request))
        return response

    @router.get("/auth/logout", response_class=HTMLResponse)
    async def auth_logout_confirm(request: Request) -> HTMLResponse:
        """GET ではログアウトしない（リンク経由のログアウト CSRF を防ぐ）。

        POST フォーム（CSRF トークン付き）を出すだけにする。
        """
        session = await current_session(request)
        csrf = session.csrf if session is not None else ""
        return templates.TemplateResponse(
            request=request,
            name="logout.html",
            context={"csrf": csrf, "asset_version": version},
        )

    @router.post("/auth/logout")
    async def auth_logout(request: Request) -> RedirectResponse:
        """Cookie を消すだけでなく、DB のセッションも削除する（POST + CSRF）。"""
        session = await current_session(request)
        form = await request.form()
        if session is not None:
            check_csrf(request, session, dict(form))
            await dashboard.record(
                db(request),
                guild_id=None,
                actor=session.name,
                action="auth.logout",
                detail={},
                actor_id=session.user_id,
                dev=session.dev,
            )
        session_ids = {
            session_id
            for cookie in (
                request.cookies.get(COOKIE_NAME),
                request.cookies.get(LEGACY_COOKIE_NAME),
            )
            if (session_id := load_session_id(cookie, app.state.session_secret))
        }
        if request.app.state.db is not None:
            for session_id in session_ids:
                await sessions.delete(request.app.state.db, session_id)
        response = _redirect("/login")
        response.delete_cookie(COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.delete_cookie(LEGACY_COOKIE_NAME, path="/", secure=cookie_secure(request))
        return response

    return router
