"""タグ（tags）管理のルート。"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import tags as tag_service
from web.auth import Session
from web.deps import WebDeps
from web.helpers import _to_int
from web.redirects import _redirect
from web.route_helpers import can_moderate_tags, record_module_change


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/tags", response_class=HTMLResponse)
    async def tags_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """カスタムタグ（`/tag`）の一覧と管理。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        tags = await tag_service.list_tags(database, guild_id)
        can_moderate = can_moderate_tags(guild, session)
        viewer_id = _to_int(session.user_id)
        return render(
            request,
            "tags.html",
            session=session,
            guild=guild,
            active="tags",
            tags=[
                {
                    "name": tag.name,
                    "content": tag.content,
                    "author_id": tag.author_id,
                    "uses": tag.uses,
                    "updated_at": tag.updated_at,
                    "created_at": tag.created_at,
                    "editable": can_moderate or tag.author_id == viewer_id,
                }
                for tag in tags
            ],
            can_moderate=can_moderate,
            max_tags=tag_service.MAX_TAGS_PER_GUILD,
            max_name=tag_service.MAX_NAME,
            max_content=tag_service.MAX_CONTENT,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/tags")
    async def tags_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """タグの作成・上書き（Bot の `/tag set` と同じ規則）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tags"
        try:
            name = tag_service.clean_name(str(form.get("name") or ""))
            content = tag_service.clean_content(str(form.get("content") or ""))
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        author_id = _to_int(session.user_id) or 0
        existing = await tag_service.get_tag(database, guild_id, name)
        if existing is not None and existing.author_id != author_id and not can_moderate_tags(guild, session):
            return _redirect(
                f"{back}?error={quote('`' + name + '` は別の人が登録したタグです。上書きできるのは登録者本人か「メッセージの管理」権限を持つ人だけです。')}"
            )
        try:
            await tag_service.set_tag(
                database,
                guild_id=guild_id,
                name=name,
                content=content,
                author_id=author_id,
                # 事前の確認をすり抜けた同時作成も、サービス側のトランザクション内で断る。
                overwrite_allowed=can_moderate_tags(guild, session),
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        summary = "タグの本文を変更" if existing is not None else "タグを作成"
        await record_module_change(
            database,
            guild_id,
            session,
            action="tag.update",
            event_type="tag_admin_action",
            summary=f"{summary}: {name}",
            changes=[f"{summary}: {name}"],
        )
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/tags/{name}/delete")
    async def tags_delete(request: Request, guild_id: int, name: str, session: Session = Depends(page_session)):
        """タグの削除（登録者本人か「メッセージの管理」だけ）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/tags"
        try:
            clean = tag_service.clean_name(name)
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        tag = await tag_service.get_tag(database, guild_id, clean)
        if tag is None:
            return _redirect(f"{back}?error={quote('そのタグは登録されていません（削除された可能性があります）。')}")
        if tag.author_id != (_to_int(session.user_id) or 0) and not can_moderate_tags(guild, session):
            return _redirect(
                f"{back}?error={quote('削除できるのは登録した本人か「メッセージの管理」権限を持つ人だけです。')}"
            )
        expected_author = None if can_moderate_tags(guild, session) else tag.author_id
        removed = await tag_service.delete_tag(database, guild_id, clean, expected_author_id=expected_author)
        if not removed:
            return _redirect(
                f"{back}?error={quote('削除できませんでした（ほかの人がタグを上書きした可能性があります）。画面を再読み込みしてください。')}"
            )
        await record_module_change(
            database,
            guild_id,
            session,
            action="tag.delete",
            event_type="tag_admin_action",
            summary=f"タグを削除: {clean}",
            changes=[f"タグを削除: {clean}"],
        )
        return _redirect(f"{back}?saved=1")

    return router
