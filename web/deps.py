"""Web ダッシュボードの実行時依存（`WebDeps`）。

1 つの FastAPI アプリに紐づく設定・OAuth クライアント・テンプレートと、
セッション読み書き・認可（Discord 権限の再確認）・CSRF・レート制限・テンプレート描画をまとめる。
ルートモジュール（`web/routes/`）は `create_router(deps)` でこれを受け取り、
ハンドラは `Depends(deps.page_session)` のようにバインド済みメソッドを FastAPI の依存に渡す。
"""

from __future__ import annotations

import hmac
import time
from collections import defaultdict
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from services import (
    bot_bridge,
    sessions,
    tuning,
)
from services.database import Database
from web.auth import (
    COOKIE_NAME,
    LEGACY_COOKIE_NAME,
    LEGACY_NEXT_COOKIE_NAME,
    LEGACY_STATE_COOKIE_NAME,
    NEXT_COOKIE_NAME,
    NEXT_TTL_SECONDS,
    SESSION_TTL_SECONDS,
    STATE_COOKIE_NAME,
    STATE_TTL_SECONDS,
    OAuthClient,
    Session,
    load_next_token,
    load_session_id,
    manageable_guilds,
    new_next_token,
    new_session_id,
    safe_next,
    sign_next_token,
    trimmed_guilds,
)
from web.config import WebSettings
from web.helpers import (
    PRESETS,
    STAGE_LABELS,
    avatar_url,
    build_invite_url,
    format_datetime,
    guild_icon_url,
)
from web.log import logger
from web.redirects import _redirect

# ログイン前の戻り先（`next`）をプロセス内に保持する件数の上限。超えたら古いものから捨てる。
PENDING_NEXT_LIMIT = 1024
# 1 クライアント（接続元 IP）が保持できる件数の上限。
# 未ログインの連続リクエストで他人の戻り先を追い出せないように、占有量を分ける。
PENDING_NEXT_PER_CLIENT_LIMIT = 32


def _retry_fields(request: Request, payload: dict[str, Any] | None) -> list[tuple[str, str]]:
    """エラー画面に持ち越すフォーム値を集める（複数選択も落とさない）。"""
    fields: list[tuple[str, str]] = []
    parsed = getattr(request, "_form", None)
    items = parsed.multi_items() if parsed is not None and hasattr(parsed, "multi_items") else (payload or {}).items()
    for key, value in items:
        if key == "csrf" or not isinstance(value, str | int | float) or len(fields) >= 200:
            continue
        fields.append((str(key), str(value)[:2000]))
    return fields


class WebDeps:
    """1 つの FastAPI アプリの実行時依存をまとめたもの（`create_app` が 1 インスタンス作る）。"""

    def __init__(
        self,
        *,
        app: FastAPI,
        web_settings: WebSettings,
        oauth: OAuthClient,
        templates: Jinja2Templates,
        version: str,
    ) -> None:
        self.app = app
        self.web_settings = web_settings
        self.oauth = oauth
        self.templates = templates
        self.version = version
        # 同じ人の別セッション（別ブラウザ・別端末）で権限結果を共有しない。
        self.permission_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # 読み取り（画面表示）は最大 60 秒古い一覧を使えるが、状態を変える操作（POST/PUT/PATCH/DELETE）は
        # `fresh=True` で毎回 Discord へ問い合わせる（権限を剥奪された直後に設定を変えられないようにする）。
        self.permission_cache_ttl_seconds = 60
        self.rate_buckets: dict[tuple[str, str], list[float]] = defaultdict(list)
        # ログイン前の戻り先（`next`）。ユーザー入力のパスは Cookie に載せず、
        # ここに一時保存（有効期限付き）した値を引くためのトークンだけを Cookie に預ける。
        # 単一プロセス運用（`main.py`）で完結するプロセス内メモリに置く。
        self._pending_next: dict[str, tuple[float, str, str]] = {}

    async def current_session(self, request: Request) -> Session | None:
        """署名付き Cookie の `session_id` から DB のセッションを読む。

        Discord のアクセストークンが無い（OAuth 前の壊れた行・復号失敗）セッションは
        無効として扱う。復号できないときに保存済みギルド一覧で認可すると、
        権限を剥奪された人・鍵を失った運用でも 12 時間操作できてしまう（fail-open）。
        """
        database = request.app.state.db
        if database is None:
            return None
        # 旧 Cookie からの移行中は、新しい Cookie が壊れていても旧 Cookie の有効な
        # セッションを試す（新しい名前の期限切れ Cookie が残っているだけでログアウトしない）。
        seen: set[str] = set()
        for cookie in (request.cookies.get(COOKIE_NAME), request.cookies.get(LEGACY_COOKIE_NAME)):
            session_id = load_session_id(cookie, self.app.state.session_secret)
            if not session_id or session_id in seen:
                continue
            seen.add(session_id)
            stored = await sessions.get(database, session_id, token_key=self.app.state.session_secret)
            if stored is None:
                continue
            if not stored.dev and not stored.access_token:
                # 開発ログイン（dev）以外は Discord の権限確認ができないため、再ログインを求める。
                logger.warning("アクセストークンが無いセッションを無効化しました user=%s", stored.user_id)
                try:
                    await sessions.delete(database, session_id)
                except Exception:  # noqa: BLE001 - 削除できなくても認可はしない
                    logger.exception("無効なセッションを削除できませんでした")
                continue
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
        return None

    async def store_session(self, request: Request, session: Session, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
        """セッションを DB に保存し、Cookie に入れる短い `session_id` を返す。

        アクセストークンの暗号化にはセッション秘密が必要。`lifespan` が走っていない
        （`resolve_secret` 未実行で `self.app.state.session_secret` が空）ままここへ来ると
        平文保存か 500 の繰り返しになるため、明示的に失敗させて再試行を促す。
        """
        database = self.db(request)
        if not self.app.state.session_secret:
            logger.error("セッション秘密が未解決のため、セッションを保存できません（lifespan 未実行）")
            raise HTTPException(
                status_code=503, detail="サーバーの準備ができていません。少し待って再試行してください。"
            )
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
            token_key=self.app.state.session_secret,
        )
        session.issued_at = int(time.time())
        return session_id

    def cookie_secure(self, request: Request) -> bool:
        """Cookie に `Secure` を付けるか。

        リバースプロキシ（Cloudflare Tunnel など）配下では `request.url.scheme` が
        `http` になることがあるため、公開 URL（`WEB_PUBLIC_URL` / `DISCORD_REDIRECT_URI`）が
        https ならそれに従う。これで「ブラウザから見たスキーム」と Cookie 属性が食い違わない。
        """
        return self.web_settings.public_is_https() or request.url.scheme == "https"

    def state_cookie_kwargs(self, request: Request) -> dict[str, Any]:
        """OAuth2 の `state` Cookie 属性。

        Discord から戻るリクエストは「別サイトからのトップレベル遷移」なので、
        `SameSite=Lax` でも Cookie は送られる。ただ環境によっては送られない場合があるため、
        https では `SameSite=None; Secure`（クロスサイトでも送る）にして確実にする。
        """
        secure = self.cookie_secure(request)
        return {
            "max_age": STATE_TTL_SECONDS,
            "httponly": True,
            "samesite": "none" if secure else "lax",
            "secure": secure,
            "path": "/",
        }

    def session_cookie_kwargs(self, request: Request, *, max_age: int = SESSION_TTL_SECONDS) -> dict[str, Any]:
        return {
            "max_age": max_age,
            "httponly": True,
            "samesite": "lax",
            "secure": self.cookie_secure(request),
            "path": "/",
        }

    def remember_next_path(self, value: str | None, *, client_ip: str = "") -> str | None:
        """`next` を検証してサーバー側に一時保存し、Cookie に入れるトークンを返す。

        ルート（`/`）や不正な値なら保存せず `None`（呼び出し側で Cookie を消す）。
        1 クライアントが占有できる件数（`PENDING_NEXT_PER_CLIENT_LIMIT`）と全体の件数
        （`PENDING_NEXT_LIMIT`）に上限を置き、超えたら同じクライアントの古いもの・全体の古いものから捨てる。
        """
        target = safe_next(value)
        if target == "/":
            return None
        now = time.monotonic()
        self._prune_next_paths(now)
        if client_ip:
            owned = [token for token, (_, _, owner) in self._pending_next.items() if owner == client_ip]
            if len(owned) >= PENDING_NEXT_PER_CLIENT_LIMIT:
                self._pending_next.pop(owned[0])
        if len(self._pending_next) >= PENDING_NEXT_LIMIT:
            # 上限に達したら最も古いものから捨てる（辞書は挿入順を保つ）。
            self._pending_next.pop(next(iter(self._pending_next)))
        token = new_next_token()
        self._pending_next[token] = (now + NEXT_TTL_SECONDS, target, client_ip)
        return token

    def resolve_next_path(self, token: str | None) -> str | None:
        """トークンに対応する検証済みの戻り先を返す（不明・期限切れは `None`）。"""
        if not token:
            return None
        entry = self._pending_next.get(token)
        if entry is None:
            return None
        expires_at, target, _ = entry
        if expires_at <= time.monotonic():
            self._pending_next.pop(token, None)
            return None
        return target

    def forget_next_path(self, token: str | None) -> None:
        """使い終わったトークンを消す。"""
        if token:
            self._pending_next.pop(token, None)

    def _prune_next_paths(self, now: float) -> None:
        expired = [token for token, (expires_at, _, _) in self._pending_next.items() if expires_at <= now]
        for token in expired:
            self._pending_next.pop(token, None)

    def next_cookie_token(self, request: Request) -> str | None:
        """リクエストの NEXT Cookie を検証し、トークンを取り出す（未署名・改ざんは `None`）。"""
        return load_next_token(request.cookies.get(NEXT_COOKIE_NAME), self.app.state.session_secret)

    def current_next_path(self, request: Request) -> str | None:
        """NEXT Cookie（署名付きトークン）から、ログイン前の戻り先を引く。"""
        return self.resolve_next_path(self.next_cookie_token(request))

    def issue_next_cookie(self, request: Request, response: Response, value: str | None) -> bool:
        """`next` の戻り先を Cookie（`NEXT_COOKIE_NAME`）に設定する。

        パスそのものは Cookie に載せず、サーバー側に一時保存した値を引くための
        `n2.<token>.<署名>` だけを HttpOnly / SameSite=Lax で預ける（Cookie インジェクション対策）。
        プライバシーページ → `/login?resume=1` → `/auth/login?next=` の再開フローでは、
        同じ戻り先の有効なトークンが残っていれば再発行せず使い回し、ストアを増やさない。
        ルートや不正値なら Cookie を消して `False` を返す。
        """
        secret = self.app.state.session_secret
        target = safe_next(value)
        token: str | None = None
        if secret and target != "/":
            existing = self.next_cookie_token(request)
            if existing and self.resolve_next_path(existing) == target:
                token = existing
            else:
                # 同じクライアントの古い戻り先は残さない（トークンを差し替えるとき）。
                self.forget_next_path(existing)
                token = self.remember_next_path(target, client_ip=self.client_ip(request))
        if token is None:
            response.delete_cookie(NEXT_COOKIE_NAME, path="/", secure=self.cookie_secure(request))
            return False
        response.set_cookie(
            NEXT_COOKIE_NAME,
            sign_next_token(token, secret),
            max_age=NEXT_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=self.cookie_secure(request),
            path="/",
        )
        return True

    def auth_log_context(self, request: Request) -> str:
        """ログイン失敗の原因を追える情報（秘密情報は含めない）。"""
        return (
            f"host={request.headers.get('host', '-')} scheme={request.url.scheme}"
            f" x-forwarded-proto={request.headers.get('x-forwarded-proto', '-')}"
            f" state_cookie={'yes' if (request.cookies.get(STATE_COOKIE_NAME) or request.cookies.get(LEGACY_STATE_COOKIE_NAME)) else 'no'}"
        )

    async def page_session(self, request: Request) -> Session:
        session = await self.current_session(request)
        if session is None:
            # ログイン後に元のページへ戻れるよう、戻り先を Cookie に預ける
            # （URL に積むと、共有・ブックマーク時に他人の戻り先まで持ち運ばれる）。
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            request.state.login_next = target
            raise HTTPException(status_code=302, headers={"Location": "/login"})
        return session

    async def api_session(self, request: Request) -> Session:
        session = await self.current_session(request)
        if session is None:
            raise HTTPException(status_code=401, detail="ログインが必要です。")
        return session

    def permission_cache_key(self, session: Session) -> str:
        """同じ人の別セッション（別ブラウザ・別端末）で権限結果を共有しない。"""
        return session.session_id or f"user:{session.user_id}"

    async def current_guilds(self, session: Session, *, fresh: bool = False) -> list[dict[str, Any]]:
        """現在の Discord 権限で操作可能なギルドを返す（Cookie は本人の識別だけに使う）。

        `fresh=True` はキャッシュを使わず、Discord へ問い合わせ直す。権限を剥奪された
        直後に、キャッシュ済みの古い権限で状態を変える操作を許さないために使う。
        """
        if session.dev:
            # 開発ログインでは Discord へ問い合わせない（Bot のギルド一覧を使う）。
            return session.guilds
        if not session.access_token:
            # 復号できなかった・OAuth 前のセッションでは保存済み一覧で認可しない。
            raise HTTPException(
                status_code=403, detail="ログイン情報の有効期限が切れました。もう一度ログインしてください。"
            )
        key = self.permission_cache_key(session)
        cached = None if fresh else self.permission_cache.get(key)
        now = time.monotonic()
        if cached is not None and now - cached[0] < self.permission_cache_ttl_seconds:
            return cached[1]
        try:
            guilds = await self.oauth.fetch_guilds(session.access_token)
        except Exception:
            # 問い合わせに失敗したら、古い権限のキャッシュは捨てる（次の操作で再確認する）。
            self.permission_cache.pop(key, None)
            logger.exception("Discord の権限確認に失敗しました")
            raise HTTPException(
                status_code=403, detail="Discord の権限を確認できませんでした。時間をおいて再ログインしてください。"
            ) from None
        manageable = trimmed_guilds(manageable_guilds(guilds), limit=200, max_bytes=64_000)
        if len(self.permission_cache) >= 512:
            # 長く動かしてもユーザーごとのギルド一覧でメモリが増え続けないようにする。
            self.permission_cache.clear()
        self.permission_cache[key] = (now, manageable)
        # ログイン後に参加サーバーが増減したら、セッションの一覧も更新する
        # （再ログインしなくても新しいサーバーがダッシュボードに出る）。
        if manageable != session.guilds:
            session.guilds = manageable
            database = self.app.state.db
            if session.session_id and database is not None:
                try:
                    await sessions.update_guilds(database, session.session_id, manageable)
                except Exception:  # noqa: BLE001 - 表示を止めない
                    logger.exception("セッションのギルド一覧を更新できませんでした")
        return manageable

    async def guild_access(self, session: Session, guild_id: int, *, fresh: bool = False) -> dict[str, Any]:
        # 現在の Discord 権限で判定する（ログイン後に権限を失ったサーバーは拒否する）。
        live = await self.current_guilds(session, fresh=fresh)
        guild = next((item for item in live if str(item.get("id")) == str(guild_id)), None)
        if guild is None:
            # 権限を失った（剥奪された）ので、古い一覧を残さない。
            self.permission_cache.pop(self.permission_cache_key(session), None)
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

    async def write_guild_access(self, session: Session, guild_id: int) -> dict[str, Any]:
        """状態を変える操作の前の認可（キャッシュを使わず、毎回 Discord に問い合わせる）。

        権限剥奪の反映が最大 60 秒遅れると、その間に設定を変えられてしまうため。
        """
        return await self.guild_access(session, guild_id, fresh=True)

    def check_csrf(self, request: Request, session: Session, payload: dict[str, Any] | None = None) -> None:
        token = request.headers.get("x-csrf-token") or (payload or {}).get("csrf")
        if not token or not hmac.compare_digest(str(token).encode("utf-8"), str(session.csrf).encode("utf-8")):
            # 画面のフォームなら、送信値をエラー画面に hidden で持ち越し、
            # 新しい CSRF トークンで「入力し直さずに再送」できるようにする（API は JSON を返す）。
            if not request.url.path.startswith("/api/"):
                request.state.csrf_retry = {
                    "action": request.url.path + (f"?{request.url.query}" if request.url.query else ""),
                    "fields": _retry_fields(request, payload),
                    "label": "入力内容を保持したまま保存し直す",
                    "note": "安全のための確認だけが切れていました。入力内容は消えていません。",
                }
            raise HTTPException(
                status_code=403,
                detail=(
                    "画面を開いたまま時間が経ちました。画面を再読み込みするか、下のボタンで"
                    "入力内容を保持したまま保存し直してください。"
                    "（安全のための確認に失敗しました）"
                ),
            )

    def set_conflict_retry(
        self,
        request: Request,
        payload: dict[str, Any],
        *,
        revision: str,
        message: str,
    ) -> None:
        """競合時に入力値を保持し、最新の revision で明示的に再送できるようにする。"""
        fields = [
            (key, value) for key, value in _retry_fields(request, payload) if key not in {"revision", "updated_at"}
        ]
        fields.append(("revision", revision))
        request.state.csrf_retry = {
            "action": request.url.path + (f"?{request.url.query}" if request.url.query else ""),
            "fields": fields,
            "label": "入力内容で上書き保存",
            "note": f"{message} 下のボタンで、あなたの入力内容を最新の設定に上書き保存できます。",
        }

    def db(self, request: Request) -> Database:
        database = request.app.state.db
        assert database is not None
        return database

    def rate_limited(self, bucket: str, key: str, *, limit: int, window: int) -> bool:
        """短時間の試行を制限する（成功・失敗を問わず記録する）。

        期限切れのバケットは削除し、総数にも上限を置く（任意のパス名で保持量を
        増やされないようにする）。
        """
        now = time.monotonic()
        if len(self.rate_buckets) > 1024:
            for old_key in [k for k, v in self.rate_buckets.items() if not v or now - v[-1] >= window]:
                self.rate_buckets.pop(old_key, None)
        entries = self.rate_buckets[(bucket, key)]
        entries[:] = [stamp for stamp in entries if now - stamp < window]
        entries.append(now)
        return len(entries) > limit

    def client_ip(self, request: Request) -> str:
        # X-Forwarded-For は送信者が自由に付けられるため使わない。
        # リバースプロキシ配下では uvicorn の proxy_headers が client.host を変換する。
        return request.client.host if request.client else "unknown"

    def render(
        self,
        request: Request,
        template: str,
        *,
        session: Session,
        guild: dict[str, Any] | None = None,
        **context: Any,
    ) -> HTMLResponse:
        return self.templates.TemplateResponse(
            request=request,
            name=template,
            context={
                "session": session,
                "guild": guild,
                "guilds": session.guilds,
                "csrf": session.csrf,
                "presets": PRESETS,
                "stage_labels": STAGE_LABELS,
                # 厳しさ設定の倍率と標準のしきい値（設定画面のしきい値自動計算と、
                # サーバー側の正規化が同じ定義を使う。数値を JS 側にも二重に持たない）。
                "preset_multipliers": tuning.PRESET_MULTIPLIERS,
                "standard_thresholds": tuning.STANDARD_THRESHOLDS,
                "bot_status": bot_bridge.snapshot_status(),
                "uptime": bot_bridge.uptime_seconds(),
                "invite_url": build_invite_url(self.web_settings.client_id),
                "asset_version": self.version,
                "guild_icon_url": guild_icon_url,
                "avatar_url": avatar_url(session.user_id, session.avatar),
                "format_dt": format_datetime,
                **context,
            },
        )

    def redirect_login_error(self, request: Request, code: str) -> RedirectResponse:
        """ログイン失敗の戻り先。`state` Cookie は成否にかかわらず消す（再利用させない）。"""
        resume = self.current_next_path(request) is not None
        response = _redirect(f"/login?error={code}&resume=1" if resume else f"/login?error={code}")
        response.delete_cookie(STATE_COOKIE_NAME, path="/", secure=self.cookie_secure(request))
        response.delete_cookie(LEGACY_STATE_COOKIE_NAME, path="/", secure=self.cookie_secure(request))
        response.delete_cookie(LEGACY_NEXT_COOKIE_NAME, path="/", secure=self.cookie_secure(request))
        return response
