"""FastAPI 製の Web ダッシュボード（`python main.py` で Bot と同時に起動する）。

- 認証: Discord OAuth2（既定）。`DASHBOARD_DEV_TOKEN` を設定したときだけ開発用ログイン。
- 認可: ログインユーザーが `ADMINISTRATOR` / `MANAGE_GUILD` を持つギルドだけ操作できる。
- データ: Bot と同じ SQLite（WAL）を `services/` 経由で読み書きする。秘密情報は出さない。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from services import analytics, bot_bridge, dashboard, guild_settings, heat, moderation, sessions, tuning, welcome
from services import detections as detection_service
from services.database import Database
from services.moderation import ACTION_LABELS as PUNISHMENT_LABELS
from web.auth import (
    COOKIE_NAME,
    SESSION_TTL_SECONDS,
    STATE_COOKIE_NAME,
    STATE_TTL_SECONDS,
    DiscordOAuthClient,
    OAuthClient,
    Session,
    load_session_id,
    manageable_guilds,
    new_session_id,
    new_state,
    sign_session_id,
    state_is_valid,
    trimmed_guilds,
)
from web.config import WebSettings, load_web_settings

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
PRESETS = {
    "relaxed": "ゆるめ",
    "standard": "標準",
    "strict": "厳格",
}
STAGE_LABELS = {
    "delete": "削除",
    "warn": "警告",
    "timeout": "タイムアウト",
    "quarantine": "隔離",
    "kick": "Kick",
    "ban": "BAN",
}

# Bot 招待 URL で求める権限（管理・荒らし対策・チケット・抽選などに必要なもの）。
# 管理者（Administrator）は要求しない。
INVITE_PERMISSIONS = sum(
    (
        1 << 1,  # KICK_MEMBERS
        1 << 2,  # BAN_MEMBERS
        1 << 4,  # MANAGE_CHANNELS
        1 << 5,  # MANAGE_GUILD
        1 << 6,  # ADD_REACTIONS
        1 << 7,  # VIEW_AUDIT_LOG
        1 << 10,  # VIEW_CHANNEL
        1 << 11,  # SEND_MESSAGES
        1 << 13,  # MANAGE_MESSAGES
        1 << 14,  # EMBED_LINKS
        1 << 15,  # ATTACH_FILES
        1 << 16,  # READ_MESSAGE_HISTORY
        1 << 17,  # MENTION_EVERYONE
        1 << 18,  # USE_EXTERNAL_EMOJIS
        1 << 28,  # MANAGE_ROLES
        1 << 29,  # MANAGE_WEBHOOKS
        1 << 40,  # MODERATE_MEMBERS
    )
)


def asset_version(static_dir: Path | None = None) -> str:
    """CSS / JS の内容からキャッシュバスターの版を作る。

    静的ファイルは `max-age` 付きで配信されるため、内容を変えてもブラウザや CDN に
    古い CSS（ダークモード未対応のもの）が残ることがある。内容が変われば URL も
    変わるよう `?v=<hash>` を付ける。
    """
    directory = static_dir or (BASE_DIR / "static")
    digest = hashlib.sha256()
    for name in ("style.css", "app.js"):
        try:
            digest.update((directory / name).read_bytes())
        except OSError:
            digest.update(name.encode("utf-8"))
    return digest.hexdigest()[:12]


def guild_icon_url(guild_id: Any, icon: Any, *, size: int = 64) -> str | None:
    """ギルドアイコンの CDN URL を作る（アイコン未設定なら `None`）。

    Discord の `icon` はハッシュ文字列。アニメーションアイコン（`a_` で始まる）は
    `png` を要求すると 404 になるため、その場合だけ `gif` を使う。
    """
    value = str(icon or "").strip()
    guild_text = str(guild_id or "").strip()
    if not value or not guild_text.isdigit():
        return None
    extension = "gif" if value.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/icons/{guild_text}/{value}.{extension}?size={int(size)}"


def avatar_url(user_id: Any, avatar: Any, *, size: int = 64) -> str | None:
    """ユーザーのアバター CDN URL を作る（未設定なら `None`）。"""
    value = str(avatar or "").strip()
    user_text = str(user_id or "").strip()
    if not value or not user_text.isdigit():
        return None
    extension = "gif" if value.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_text}/{value}.{extension}?size={int(size)}"


def build_invite_url(client_id: str, guild_id: int | None = None) -> str | None:
    """Bot の OAuth2 招待 URL を作る（`DISCORD_CLIENT_ID` 未設定なら `None`）。

    Client ID は公開値なので画面に出してよい。Client Secret・トークンは出さない。
    """
    value = (client_id or "").strip()
    if not value:
        return None
    params = {
        "client_id": value,
        "scope": "bot applications.commands",
        "permissions": str(INVITE_PERMISSIONS),
    }
    if guild_id is not None:
        params["guild_id"] = str(guild_id)
        params["disable_guild_select"] = "true"
    return "https://discord.com/oauth2/authorize?" + urlencode(params)


async def _json_body(request: Request) -> dict[str, Any]:
    """JSON 本体を読む（不正な JSON は 400 として返す）。"""
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="JSON の形式が正しくありません。") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON オブジェクトを送ってください。")
    return payload


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _to_int_list(value: Any) -> list[int]:
    if value is None:
        return []
    items = value if isinstance(value, list) else str(value).replace("、", ",").replace(" ", ",").split(",")
    result: list[int] = []
    for item in items:
        number = _to_int(item)
        if number is not None and number not in result:
            result.append(number)
    return result


def _clean_overrides(payload: dict[str, Any]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    decay = payload.get("decay_per_minute")
    if decay not in (None, ""):
        overrides["decay_per_minute"] = float(decay)
    weights = payload.get("weights") or {}
    if isinstance(weights, dict):
        cleaned_weights: dict[str, float] = {}
        for key in tuning.HEAT_WEIGHTS:
            value = weights.get(key)
            if value not in (None, ""):
                cleaned_weights[key] = float(value)
        if cleaned_weights:
            overrides["weights"] = cleaned_weights
    thresholds = payload.get("thresholds") or {}
    if isinstance(thresholds, dict):
        cleaned_thresholds: dict[str, float] = {}
        for key in STAGE_LABELS:
            value = thresholds.get(key)
            if value not in (None, ""):
                cleaned_thresholds[key] = float(value)
        if cleaned_thresholds:
            overrides["thresholds"] = cleaned_thresholds
    return overrides


async def apply_guild_settings(
    db: Database,
    guild_id: int,
    payload: dict[str, Any],
    *,
    audit: dict[str, Any] | None = None,
) -> guild_settings.GuildSettings:
    """設定画面・API の入力から `guild_settings.update_settings` を呼ぶ（検証込み）。

    数値の上書きは部分更新として既存値に重ね、監査行は同じトランザクションで記録する。
    """
    fields: dict[str, Any] = {}
    if "preset" in payload:
        preset = str(payload.get("preset") or "standard")
        if preset not in tuning.PRESET_MULTIPLIERS:
            raise ValueError("プリセットは relaxed / standard / strict のいずれかを指定してください。")
        fields["preset"] = preset
    if "dry_run" in payload:
        value = payload.get("dry_run")
        fields["dry_run"] = value in (True, 1, "1", "true", "on", "yes")
    if "log_channel_id" in payload:
        fields["log_channel_id"] = _to_int(payload.get("log_channel_id"))
    if "ephemeral_public_commands" in payload:
        value = payload.get("ephemeral_public_commands")
        fields["ephemeral_public_commands"] = value in (True, 1, "1", "true", "on", "yes")
    if "quarantine_role_id" in payload:
        fields["quarantine_role_id"] = _to_int(payload.get("quarantine_role_id"))
    if "admin_role_ids" in payload:
        fields["admin_role_ids"] = _to_int_list(payload.get("admin_role_ids"))
    if "exempt_role_ids" in payload:
        fields["exempt_role_ids"] = _to_int_list(payload.get("exempt_role_ids"))
    if any(key in payload for key in ("decay_per_minute", "weights", "thresholds")):
        fields["overrides"] = _clean_overrides(payload)
    if not fields:
        raise ValueError("変更する項目を指定してください。")
    return await guild_settings.update_settings(db, guild_id, merge_overrides_flag=True, audit=audit, **fields)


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
        try:
            # `SESSION_SECRET` 未設定でも再起動でセッションが全部壊れないよう、
            # 一度だけ生成した鍵を DB に保存して使う。
            app.state.session_secret = await sessions.resolve_secret(db, web_settings.session_secret)
            removed = await sessions.cleanup(db)
            if removed:
                logger.info("期限切れのダッシュボードセッションを %d 件削除しました", removed)
            yield
        finally:
            await db.close()

    app = FastAPI(title="DiscordBot ダッシュボード", docs_url=None, redoc_url=None, lifespan=lifespan)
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
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

    # ------------------------------------------------------------------ helpers
    async def current_session(request: Request) -> Session | None:
        """署名付き Cookie の `session_id` から DB のセッションを読む。"""
        database = request.app.state.db
        if database is None:
            return None
        session_id = load_session_id(request.cookies.get(COOKIE_NAME), app.state.session_secret)
        if not session_id:
            return None
        stored = await sessions.get(database, session_id)
        if stored is None:
            return None
        return Session(
            user_id=stored.user_id,
            name=stored.name,
            avatar=stored.avatar,
            guilds=stored.guilds,
            dev=stored.dev,
            access_token=stored.access_token,
            issued_at=stored.created_at,
            csrf=stored.csrf,
            session_id=stored.session_id,
        )

    async def store_session(request: Request, session: Session, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
        """セッションを DB に保存し、Cookie に入れる短い `session_id` を返す。"""
        database = db(request)
        session_id = new_session_id()
        await sessions.create(
            database,
            session_id,
            user_id=session.user_id,
            name=session.name,
            avatar=session.avatar,
            guilds=session.guilds,
            access_token=session.access_token,
            csrf=session.csrf,
            dev=session.dev,
            ttl_seconds=ttl_seconds,
        )
        session.issued_at = int(time.time())
        return session_id

    def cookie_secure(request: Request) -> bool:
        """Cookie に `Secure` を付けるか。

        リバースプロキシ（Cloudflare Tunnel など）配下では `request.url.scheme` が
        `http` になることがあるため、公開 URL（`WEB_PUBLIC_URL` / `DISCORD_REDIRECT_URI`）が
        https ならそれに従う。これで「ブラウザから見たスキーム」と Cookie 属性が食い違わない。
        """
        return web_settings.public_is_https() or request.url.scheme == "https"

    def state_cookie_kwargs(request: Request) -> dict[str, Any]:
        """OAuth2 の `state` Cookie 属性。

        Discord から戻るリクエストは「別サイトからのトップレベル遷移」なので、
        `SameSite=Lax` でも Cookie は送られる。ただ環境によっては送られない場合があるため、
        https では `SameSite=None; Secure`（クロスサイトでも送る）にして確実にする。
        """
        secure = cookie_secure(request)
        return {
            "max_age": STATE_TTL_SECONDS,
            "httponly": True,
            "samesite": "none" if secure else "lax",
            "secure": secure,
            "path": "/",
        }

    def session_cookie_kwargs(request: Request, *, max_age: int = SESSION_TTL_SECONDS) -> dict[str, Any]:
        return {
            "max_age": max_age,
            "httponly": True,
            "samesite": "lax",
            "secure": cookie_secure(request),
            "path": "/",
        }

    def auth_log_context(request: Request) -> str:
        """ログイン失敗の原因を追える情報（秘密情報は含めない）。"""
        return (
            f"host={request.headers.get('host', '-')} scheme={request.url.scheme}"
            f" x-forwarded-proto={request.headers.get('x-forwarded-proto', '-')}"
            f" state_cookie={'yes' if request.cookies.get(STATE_COOKIE_NAME) else 'no'}"
        )

    async def page_session(request: Request) -> Session:
        session = await current_session(request)
        if session is None:
            raise HTTPException(status_code=302, headers={"Location": "/login"})
        return session

    async def api_session(request: Request) -> Session:
        session = await current_session(request)
        if session is None:
            raise HTTPException(status_code=401, detail="ログインが必要です。")
        return session

    permission_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    async def current_guilds(session: Session) -> list[dict[str, Any]]:
        """現在の Discord 権限で操作可能なギルドを返す（Cookie は本人の識別だけに使う）。"""
        if session.dev or not session.access_token:
            # 開発ログインでは Discord へ問い合わせない（Bot のギルド一覧を使う）。
            return session.guilds
        cached = permission_cache.get(session.user_id)
        now = time.monotonic()
        if cached is not None and now - cached[0] < 60:
            return cached[1]
        try:
            guilds = await oauth.fetch_guilds(session.access_token)
        except Exception:
            logger.exception("Discord の権限確認に失敗しました")
            raise HTTPException(
                status_code=403, detail="Discord の権限を確認できませんでした。時間をおいて再ログインしてください。"
            ) from None
        manageable = trimmed_guilds(manageable_guilds(guilds), limit=200, max_bytes=64_000)
        if len(permission_cache) >= 512:
            # 長く動かしてもユーザーごとのギルド一覧でメモリが増え続けないようにする。
            permission_cache.clear()
        permission_cache[session.user_id] = (now, manageable)
        # ログイン後に参加サーバーが増減したら、セッションの一覧も更新する
        # （再ログインしなくても新しいサーバーがダッシュボードに出る）。
        if manageable != session.guilds:
            session.guilds = manageable
            database = app.state.db
            if session.session_id and database is not None:
                try:
                    await sessions.update_guilds(database, session.session_id, manageable)
                except Exception:  # noqa: BLE001 - 表示を止めない
                    logger.exception("セッションのギルド一覧を更新できませんでした")
        return manageable

    async def guild_access(session: Session, guild_id: int) -> dict[str, Any]:
        # 現在の Discord 権限で判定する（ログイン後に権限を失ったサーバーは拒否する）。
        live = await current_guilds(session)
        guild = next((item for item in live if str(item.get("id")) == str(guild_id)), None)
        if guild is None:
            raise HTTPException(status_code=403, detail="このサーバーを操作する権限がありません。")
        snapshot = bot_bridge.find_guild(guild_id)
        merged = dict(guild)
        if snapshot:
            merged["bot_present"] = True
            merged["member_count"] = snapshot.get("member_count")
            merged["name"] = snapshot.get("name") or merged.get("name")
        else:
            merged["bot_present"] = False
        return merged

    def check_csrf(request: Request, session: Session, payload: dict[str, Any] | None = None) -> None:
        token = request.headers.get("x-csrf-token") or (payload or {}).get("csrf")
        if not token or token != session.csrf:
            raise HTTPException(
                status_code=403, detail="CSRF トークンが正しくありません。画面を再読み込みしてください。"
            )

    def db(request: Request) -> Database:
        database = request.app.state.db
        assert database is not None
        return database

    def render(
        request: Request,
        template: str,
        *,
        session: Session,
        guild: dict[str, Any] | None = None,
        **context: Any,
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name=template,
            context={
                "session": session,
                "guild": guild,
                "guilds": session.guilds,
                "csrf": session.csrf,
                "presets": PRESETS,
                "stage_labels": STAGE_LABELS,
                "bot_status": bot_bridge.get_snapshot(),
                "uptime": bot_bridge.uptime_seconds(),
                "invite_url": build_invite_url(web_settings.client_id),
                "asset_version": version,
                "guild_icon_url": guild_icon_url,
                "avatar_url": avatar_url(session.user_id, session.avatar),
                **context,
            },
        )

    # -------------------------------------------------------------------- auth
    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, error: str | None = None) -> HTMLResponse:
        session = await current_session(request)
        if session is not None:
            return RedirectResponse("/", status_code=302)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "oauth_configured": web_settings.oauth_configured,
                "dev_enabled": web_settings.dev_enabled,
                "error": error,
                "asset_version": version,
                "guild_icon_url": guild_icon_url,
            },
        )

    @app.get("/auth/login")
    async def auth_login(request: Request) -> RedirectResponse:
        if not web_settings.oauth_configured:
            return RedirectResponse("/login?error=not_configured", status_code=302)
        state = new_state()
        response = RedirectResponse(oauth.authorize_url(state), status_code=302)
        response.set_cookie(STATE_COOKIE_NAME, state, **state_cookie_kwargs(request))
        logger.info("Discord の認可画面へリダイレクトします（%s）", auth_log_context(request))
        return response

    @app.get("/auth/callback")
    async def auth_callback(request: Request, code: str | None = None, state: str | None = None) -> RedirectResponse:
        """Discord から戻る入口。失敗した理由が分かるよう、段階ごとに別のエラーコードで返す。"""
        context = auth_log_context(request)
        if not code:
            logger.warning("OAuth2 コールバックに code がありません（%s）", context)
            return RedirectResponse("/login?error=missing_code", status_code=302)
        cookie_state = request.cookies.get(STATE_COOKIE_NAME)
        if not cookie_state:
            # Cookie が届いていない（ブラウザが保存していない / SameSite で送られていない）。
            logger.warning("OAuth2 の state Cookie が届きませんでした（%s）", context)
            return RedirectResponse("/login?error=state_missing", status_code=302)
        if not state_is_valid(cookie_state, state):
            logger.warning("OAuth2 の state が一致しません（%s）", context)
            return RedirectResponse("/login?error=state_mismatch", status_code=302)
        try:
            token = await oauth.exchange_code(code)
        except Exception:
            # 主な原因: DISCORD_REDIRECT_URI が Developer Portal の登録値と一致しない / Secret 違い / 期限切れ code。
            logger.exception("Discord のトークン交換に失敗しました（%s）", context)
            return RedirectResponse("/login?error=token_exchange", status_code=302)
        try:
            user = await oauth.fetch_user(token)
            guilds = await oauth.fetch_guilds(token)
        except Exception:
            logger.exception("Discord のユーザー情報・ギルド一覧を取得できませんでした（%s）", context)
            return RedirectResponse("/login?error=discord_profile", status_code=302)
        session = Session(
            user_id=str(user.get("id", "")),
            name=str(user.get("global_name") or user.get("username") or "Discord ユーザー"),
            avatar=str(user["avatar"]) if user.get("avatar") else None,
            # セッションは DB に保存するので、Cookie の 4KB を気にせず管理サーバーを全部持てる。
            guilds=trimmed_guilds(manageable_guilds(guilds), limit=200, max_bytes=64_000),
            access_token=token,
        )
        await sessions.cleanup(db(request))
        session_id = await store_session(request, session)
        cookie_value = sign_session_id(session_id, app.state.session_secret)
        response = RedirectResponse("/", status_code=302)
        response.delete_cookie(STATE_COOKIE_NAME, path="/", secure=cookie_secure(request))
        response.set_cookie(COOKIE_NAME, cookie_value, **session_cookie_kwargs(request))
        logger.info(
            "ログインしました: user=%s guilds=%d cookie_bytes=%d secure=%s（%s）",
            session.user_id,
            len(session.guilds),
            len(cookie_value),
            session_cookie_kwargs(request)["secure"],
            context,
        )
        return response

    @app.post("/auth/dev")
    async def auth_dev(request: Request) -> RedirectResponse:
        if not web_settings.dev_enabled:
            raise HTTPException(status_code=403, detail="開発用ログインは無効です。")
        form = await request.form()
        token = str(form.get("token", ""))
        if token != web_settings.dev_token:
            return RedirectResponse("/login?error=dev_token", status_code=302)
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
        session_id = await store_session(request, session)
        response = RedirectResponse("/", status_code=302)
        response.set_cookie(
            COOKIE_NAME,
            sign_session_id(session_id, app.state.session_secret),
            **session_cookie_kwargs(request),
        )
        return response

    @app.get("/auth/logout")
    async def auth_logout(request: Request) -> RedirectResponse:
        """Cookie を消すだけでなく、DB のセッションも削除する。"""
        session_id = load_session_id(request.cookies.get(COOKIE_NAME), app.state.session_secret)
        if session_id and request.app.state.db is not None:
            await sessions.delete(request.app.state.db, session_id)
        response = RedirectResponse("/login", status_code=302)
        response.delete_cookie(COOKIE_NAME, path="/", secure=cookie_secure(request))
        return response

    # -------------------------------------------------------------------- pages
    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request, session: Session = Depends(page_session)) -> HTMLResponse:
        database = db(request)
        cards: list[dict[str, Any]] = []
        try:
            # ログイン後参加したサーバーも出す（60 秒キャッシュ）。Discord が不調なら保存済み一覧を使う。
            guilds = await current_guilds(session)
        except HTTPException:
            guilds = session.guilds
        for guild in guilds:
            guild_id = _to_int(guild.get("id"))
            if guild_id is None:
                continue
            summary = await analytics.summary(database, guild_id, days=7)
            snapshot = bot_bridge.find_guild(guild_id) or {}
            name = snapshot.get("name") or guild.get("name") or "名称不明のサーバー"
            cards.append(
                {
                    "id": guild_id,
                    "name": name,
                    "icon_url": guild_icon_url(guild_id, guild.get("icon")),
                    "initial": str(name)[:1],
                    "bot_present": bool(snapshot),
                    "detections": summary["detections_total"],
                    "released": summary["detections_released"],
                    "punishments": sum(item["total"] for item in summary["punishments"]),
                    "tickets_open": summary["tickets"]["open"],
                    "tickets_closed": summary["tickets"]["closed"],
                    "giveaways_active": summary["usage"]["giveaways_active"],
                    "commands": summary["commands"]["totals"],
                    "members": snapshot.get("member_count"),
                    "invite_url": None if snapshot else build_invite_url(web_settings.client_id, guild_id),
                }
            )
        present = sum(1 for card in cards if card["bot_present"])
        return render(
            request,
            "overview.html",
            session=session,
            active="overview",
            cards=cards,
            guild_total=len(cards),
            present_total=present,
            absent_total=len(cards) - present,
        )

    @app.get("/guilds/{guild_id}/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await guild_settings.get_settings(database, guild_id)
        thresholds = heat.thresholds_for(current.preset, current.overrides)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        return render(
            request,
            "settings.html",
            session=session,
            guild=guild,
            active="settings",
            settings=current,
            thresholds=thresholds,
            weights=heat.weights_for(current.overrides),
            channels=snapshot.get("channels") or [],
            roles=snapshot.get("roles") or [],
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/settings")
    async def settings_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        await guild_access(session, guild_id)
        form = await request.form()
        payload = dict(form)
        # チェックボックスは未チェックだと送信されないため、明示的に真偽を入れる。
        payload["dry_run"] = "1" if form.get("dry_run") else "0"
        payload["ephemeral_public_commands"] = "1" if form.get("ephemeral_public_commands") else "0"
        payload["thresholds"] = {
            key: form.get(f"threshold_{key}") for key in STAGE_LABELS if form.get(f"threshold_{key}") not in (None, "")
        }
        payload["weights"] = {
            key: form.get(f"weight_{key}") for key in tuning.HEAT_WEIGHTS if form.get(f"weight_{key}") not in (None, "")
        }
        check_csrf(request, session, payload)
        try:
            await apply_guild_settings(
                db(request),
                guild_id,
                payload,
                audit={
                    "actor": session.name,
                    "action": "settings.update",
                    "detail": {"preset": payload.get("preset"), "dry_run": payload.get("dry_run")},
                },
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/settings?error={quote(str(error))}", status_code=302)
        return RedirectResponse(f"/guilds/{guild_id}/settings?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/welcome", response_class=HTMLResponse)
    async def welcome_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await welcome.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        return render(
            request,
            "welcome.html",
            session=session,
            guild=guild,
            active="welcome",
            settings=current,
            channels=snapshot.get("channels") or [],
            roles=snapshot.get("roles") or [],
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/welcome")
    async def welcome_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        await guild_access(session, guild_id)
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        fields: dict[str, Any] = {}
        if form.get("channel_id") is not None:
            # 空文字は「未設定」として保存する（既存のチャンネルを残さない）。
            fields["channel_id"] = _to_int(form.get("channel_id"))
        for key in ("join_message", "leave_message", "embed_title"):
            if form.get(key) is not None:
                # 空欄も渡して検証エラーにする（黙って既存値を残さない）。
                fields[key] = form.get(key)
        if form.get("embed_color") not in (None, ""):
            fields["embed_color"] = form.get("embed_color")
        if form.get("auto_role_ids") is not None:
            fields["auto_role_ids"] = _to_int_list(form.get("auto_role_ids"))
        fields["enabled"] = form.get("enabled") in ("1", "true", "on", "yes")
        try:
            await welcome.update_settings(
                db(request),
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "welcome.update",
                    "detail": {"enabled": fields.get("enabled")},
                },
                **fields,
            )
        except ValueError as error:
            return RedirectResponse(f"/guilds/{guild_id}/welcome?error={quote(str(error))}", status_code=302)
        return RedirectResponse(f"/guilds/{guild_id}/welcome?saved=1", status_code=302)

    @app.get("/guilds/{guild_id}/analytics", response_class=HTMLResponse)
    async def analytics_page(
        request: Request,
        guild_id: int,
        days: int = 30,
        session: Session = Depends(page_session),
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        period = max(1, min(int(days or 30), 90))
        data = await analytics.summary(db(request), guild_id, days=period)
        data["status"] = {
            "ready": bool(bot_bridge.get_snapshot().get("ready")),
            "latency_ms": bot_bridge.get_snapshot().get("latency_ms"),
        }
        peak = max((item["total"] for item in data["detections"]), default=0) or 1
        punishment_total = sum(item["total"] for item in data["punishments"]) or 1
        return render(
            request,
            "analytics.html",
            session=session,
            guild=guild,
            active="analytics",
            data=data,
            days=period,
            peak=peak,
            punishment_total=punishment_total,
        )

    LOG_KINDS = {"all": "すべて", "detections": "検知", "punishments": "処罰", "audit": "設定変更"}

    @app.get("/guilds/{guild_id}/logs", response_class=HTMLResponse)
    async def logs_page(
        request: Request,
        guild_id: int,
        q: str = "",
        kind: str = "all",
        session: Session = Depends(page_session),
    ) -> HTMLResponse:
        guild = await guild_access(session, guild_id)
        database = db(request)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        search = q.strip()[:100]
        active_kind = kind if kind in LOG_KINDS else "all"
        # 種別を絞ったときは、その種別だけ DB から読む（重い画面を軽くする）。
        detections = (
            await detection_service.recent(database, guild_id, limit=50, query=search)
            if active_kind in ("all", "detections")
            else []
        )
        punishments = (
            await moderation.recent(database, guild_id, limit=30, query=search)
            if active_kind in ("all", "punishments")
            else []
        )
        audit = (
            await dashboard.list_logs(database, guild_id, limit=30, query=search)
            if active_kind in ("all", "audit")
            else []
        )
        return render(
            request,
            "logs.html",
            session=session,
            guild=guild,
            active="logs",
            detections=detections,
            punishments=punishments,
            tickets=await analytics.ticket_summary(database, guild_id),
            usage=await analytics.usage_summary(database, guild_id),
            audit=audit,
            channels=snapshot.get("channels") or [],
            punishment_labels=PUNISHMENT_LABELS,
            log_kinds=LOG_KINDS,
            active_kind=active_kind,
            search=search,
            released=request.query_params.get("released"),
            error=request.query_params.get("error"),
        )

    @app.post("/guilds/{guild_id}/detections/{detection_id}/release")
    async def release_detection(
        request: Request,
        guild_id: int,
        detection_id: int,
        session: Session = Depends(page_session),
    ):
        await guild_access(session, guild_id)
        form = await request.form()
        check_csrf(request, session, dict(form))
        detection = await detection_service.get(db(request), detection_id)
        if detection is None or detection.guild_id != guild_id:
            return RedirectResponse(f"/guilds/{guild_id}/logs?error=not_found", status_code=302)
        # 検知の解除と Heat のリセットは 1 つのトランザクションで行う。
        released = await detection_service.release_and_reset_heat(
            db(request), detection_id, guild_id=guild_id, user_id=detection.user_id, released_by=0
        )
        if not released:
            return RedirectResponse(f"/guilds/{guild_id}/logs?error=already_released", status_code=302)
        await dashboard.record(
            db(request),
            guild_id=guild_id,
            actor=session.name,
            action="detection.release",
            detail={"detection_id": detection_id, "user_id": detection.user_id},
        )
        # Web からは Discord 側のタイムアウト・隔離ロールを解除できないため、その旨を明示する。
        return RedirectResponse(f"/guilds/{guild_id}/logs?released=web", status_code=302)

    # ---------------------------------------------------------------------- api
    @app.get("/api/me")
    async def api_me(session: Session = Depends(api_session)) -> dict[str, Any]:
        return {
            "user_id": session.user_id,
            "name": session.name,
            "dev": session.dev,
            "csrf": session.csrf,
            "guilds": session.guilds,
        }

    @app.get("/api/status")
    async def api_status(session: Session = Depends(api_session)) -> dict[str, Any]:
        snapshot = bot_bridge.get_snapshot()
        return {
            "ready": bool(snapshot.get("ready")),
            "latency_ms": snapshot.get("latency_ms"),
            "uptime_seconds": bot_bridge.uptime_seconds(),
            "guild_count": len(snapshot.get("guilds") or []),
            "updated_at": snapshot.get("updated_at"),
        }

    @app.get("/api/guilds")
    async def api_guilds(session: Session = Depends(api_session)) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for guild in session.guilds:
            guild_id = _to_int(guild.get("id"))
            snapshot = bot_bridge.find_guild(guild_id) if guild_id is not None else None
            result.append(
                {
                    "id": guild.get("id"),
                    "name": (snapshot or {}).get("name") or guild.get("name"),
                    "icon": guild.get("icon"),
                    "bot_present": snapshot is not None,
                }
            )
        return result

    @app.get("/api/guilds/{guild_id}/settings")
    async def api_settings(guild_id: int, request: Request, session: Session = Depends(api_session)) -> dict[str, Any]:
        await guild_access(session, guild_id)
        current = await guild_settings.get_settings(db(request), guild_id)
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
            "updated_at": current.updated_at,
        }

    @app.put("/api/guilds/{guild_id}/settings")
    async def api_settings_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        await guild_access(session, guild_id)
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        try:
            updated = await apply_guild_settings(
                db(request),
                guild_id,
                payload,
                audit={
                    "actor": session.name,
                    "action": "settings.update",
                    "detail": {"fields": sorted(key for key in payload if key != "csrf")},
                },
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "guild_id": updated.guild_id,
            "preset": updated.preset,
            "dry_run": updated.dry_run,
            "log_channel_id": updated.log_channel_id,
            "admin_role_ids": updated.admin_role_ids,
            "exempt_role_ids": updated.exempt_role_ids,
            "quarantine_role_id": updated.quarantine_role_id,
            "overrides": updated.overrides,
            "ephemeral_public_commands": updated.ephemeral_public_commands,
        }

    @app.get("/api/guilds/{guild_id}/welcome")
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
        }

    @app.put("/api/guilds/{guild_id}/welcome")
    async def api_welcome_update(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        await guild_access(session, guild_id)
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        fields: dict[str, Any] = {}
        for key in (
            "channel_id",
            "join_message",
            "leave_message",
            "embed_title",
            "embed_color",
            "auto_role_ids",
            "enabled",
        ):
            if key in payload:
                fields[key] = payload[key]
        try:
            updated = await welcome.update_settings(
                db(request),
                guild_id,
                audit={
                    "actor": session.name,
                    "action": "welcome.update",
                    "detail": {"fields": sorted(fields)},
                },
                **fields,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "guild_id": updated.guild_id,
            "join_message": updated.join_message,
            "leave_message": updated.leave_message,
            "embed_title": updated.embed_title,
            "embed_color": updated.embed_color,
            "enabled": updated.enabled,
        }

    @app.post("/api/guilds/{guild_id}/welcome/preview")
    async def api_welcome_preview(
        guild_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        guild = await guild_access(session, guild_id)
        payload = await _json_body(request)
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
            "count": "128",
        }
        return {
            "title": welcome.render(title, **values),
            "description": welcome.render(message, **values),
            "color": f"#{color:06X}" if color is not None else None,
        }

    @app.get("/api/guilds/{guild_id}/analytics")
    async def api_analytics(
        guild_id: int,
        request: Request,
        days: int = 30,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        await guild_access(session, guild_id)
        period = max(1, min(int(days or 30), 90))
        data = await analytics.summary(db(request), guild_id, days=period)
        data["status"] = {
            "ready": bool(bot_bridge.get_snapshot().get("ready")),
            "latency_ms": bot_bridge.get_snapshot().get("latency_ms"),
            "uptime_seconds": bot_bridge.uptime_seconds(),
        }
        return data

    @app.post("/api/guilds/{guild_id}/detections/{detection_id}/release")
    async def api_release(
        guild_id: int,
        detection_id: int,
        request: Request,
        session: Session = Depends(api_session),
    ) -> dict[str, Any]:
        await guild_access(session, guild_id)
        payload = await _json_body(request)
        check_csrf(request, session, payload)
        detection = await detection_service.get(db(request), detection_id)
        if detection is None or detection.guild_id != guild_id:
            raise HTTPException(status_code=404, detail="検知ログが見つかりません。")
        released = await detection_service.release_and_reset_heat(
            db(request), detection_id, guild_id=guild_id, user_id=detection.user_id, released_by=0
        )
        if not released:
            raise HTTPException(status_code=409, detail="この検知はすでに解除済みです。")
        await dashboard.record(
            db(request),
            guild_id=guild_id,
            actor=session.name,
            action="detection.release",
            detail={"detection_id": detection_id, "user_id": detection.user_id},
        )
        # Web からは Discord のタイムアウト・隔離ロールを解除しない（Bot のボタンで解除する）。
        return {
            "detection_id": detection_id,
            "released": True,
            "discord_punishment_released": False,
            "note": "検知の解除と Heat のリセットのみ行いました。Discord 上のタイムアウト・隔離は Bot の「誤検知として解除」で解除してください。",
        }

    @app.get("/api/guilds/{guild_id}/audit-logs")
    async def api_audit(
        guild_id: int, request: Request, session: Session = Depends(api_session)
    ) -> list[dict[str, Any]]:
        await guild_access(session, guild_id)
        logs = await dashboard.list_logs(db(request), guild_id, limit=50)
        return [
            {
                "id": log.id,
                "guild_id": log.guild_id,
                "actor": log.actor,
                "action": log.action,
                "detail": log.detail,
                "created_at": log.created_at,
            }
            for log in logs
        ]

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if exc.status_code == 302:
            return RedirectResponse(exc.headers.get("Location", "/login"), status_code=302)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    return app
