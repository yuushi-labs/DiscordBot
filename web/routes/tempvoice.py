"""自動ボイスチャンネル（tempvoice）のルート。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, role_validation
from services import tempvoice as tempvoice_service
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    TEMP_VOICE_LABELS,
    _change_lines,
    _is_text_entry,
    _snapshot_channel_map,
    _snapshot_channels,
    _to_int,
    category_channels,
    require_category_channel,
    require_text_channel,
    require_voice_channel,
    text_channels,
    voice_channels,
)
from web.redirects import _redirect
from web.route_helpers import audit_context, record_module_change


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/tempvoice", response_class=HTMLResponse)
    async def tempvoice_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """自動ボイスチャンネル（`tempvoice`）の設定画面（`/tempvoice setup` と同じ項目）。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await tempvoice_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        channel_map = _snapshot_channel_map(snapshot)
        hub = channel_map.get(int(current.hub_channel_id)) if current.hub_channel_id else None
        category = channel_map.get(int(current.category_id)) if current.category_id else None
        panel = channel_map.get(int(current.panel_channel_id)) if current.panel_channel_id else None
        # 部屋の一覧（部屋名・部屋主・人数・非表示かどうか）は「チャンネルを管理」を持つ人だけに
        # 見せる（Discord の `/tempvoice status` と同じ。非表示の部屋のプライバシーを守る）。
        # ハブの候補から除く ID は、一覧を隠す場合でも必要なので別に持つ。
        tracked_rooms = await tempvoice_service.list_rooms(database, guild_id)
        show_rooms = role_validation.can_manage_channels(guild, dev=session.dev)
        rooms = tracked_rooms if show_rooms else []
        room_rows: list[dict[str, Any]] = []
        for room in rooms:
            entry = channel_map.get(int(room.channel_id)) or {}
            members = [item for item in entry.get("voice_members") or [] if isinstance(item, dict)]
            owner_name = next(
                (str(member.get("name")) for member in members if str(member.get("id")) == str(room.owner_id)),
                None,
            )
            room_rows.append(
                {
                    "channel_id": room.channel_id,
                    "name": str(entry.get("name") or room.name or f"ID {room.channel_id}"),
                    "owner_id": room.owner_id,
                    "owner_name": owner_name,
                    "member_count": len(members),
                    "user_limit": room.user_limit,
                    "locked": room.locked,
                    "hidden": room.hidden,
                    "exists": bool(entry),
                }
            )
        bot_permissions = int((snapshot or {}).get("bot_permissions") or 0)
        missing = [
            label
            for key, label in (
                ("manage_channels", "チャンネルを管理"),
                ("move_members", "メンバーを移動"),
                ("manage_roles", "ロールの管理（ロック・非表示に必要）"),
            )
            if snapshot is not None and not (bot_permissions & role_validation.PERMISSION_BITS.get(key, 0))
        ]
        problems: list[str] = []
        if current.configured and snapshot is not None:
            if hub is None:
                problems.append(
                    "設定されたハブ VC が見つかりません（削除された可能性があります）。選び直してください。"
                )
            if current.category_id is not None and category is None:
                problems.append("設定されたカテゴリが見つかりません。選び直してください。")
            if current.panel_channel_id is not None and panel is None:
                problems.append("コントロールパネルの投稿先が見つかりません。選び直してください。")
        if missing:
            problems.append(
                f"Bot に「{'」「'.join(missing)}」の権限がありません。Discord のサーバー設定で付与してください。"
            )
        return render(
            request,
            "tempvoice.html",
            session=session,
            guild=guild,
            active="tempvoice",
            settings=current,
            version=current.version,
            voice_channels=[
                channel
                for channel in voice_channels(guild_id)
                if str(channel.get("id")) not in {str(room.channel_id) for room in tracked_rooms}
            ],
            categories=category_channels(guild_id),
            # 投稿先には、Bot が実際に投稿できる（権限を確認できた）テキストチャンネルだけを出す。
            text_channels=[channel for channel in text_channels(guild_id) if channel.get("bot_can_send") is True],
            hub_name=str(hub.get("name")) if hub else None,
            category_name=str(category.get("name")) if category else None,
            panel_name=str(panel.get("name")) if panel else None,
            rooms=room_rows,
            bot_online=snapshot is not None,
            can_manage=role_validation.can_manage_channels(guild, dev=session.dev),
            problems=[problem for problem in problems if problem],
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/tempvoice")
    async def tempvoice_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """自動ボイスチャンネルの設定（ON/OFF・ハブ VC・カテゴリ・文面・上限）を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not role_validation.can_manage_channels(guild, dev=session.dev):
            return _redirect(
                f"/guilds/{guild_id}/tempvoice?error={quote('この設定の変更には管理者、または「チャンネルを管理」の権限が必要です。')}"
            )
        database = db(request)
        back = f"/guilds/{guild_id}/tempvoice"
        current = await tempvoice_service.get_settings(database, guild_id)
        try:
            hub_channel_id = _require_int(form.get("hub_channel_id"), field_name="ハブ VC")
            raw_category = str(form.get("category_id") or "")
            category_id = _require_int(raw_category, field_name="部屋のカテゴリ") if raw_category else None
            raw_panel = str(form.get("panel_channel_id") or "")
            panel_channel_id = _require_int(raw_panel, field_name="コントロールパネルの投稿先") if raw_panel else None
            user_limit = tempvoice_service.validate_user_limit(str(form.get("default_user_limit") or "0"))
            max_rooms = tempvoice_service.validate_max_rooms(str(form.get("max_rooms") or ""))
            name_template = tempvoice_service.clean_name_template(str(form.get("name_template") or ""))
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if hub_channel_id is None:
            return _redirect(f"{back}?error={quote('ハブ VC を選んでください。')}")
        want_enabled = role_validation.flag_enabled(form.get("enabled"))
        hub_unchanged = current.hub_channel_id is not None and int(current.hub_channel_id) == int(hub_channel_id)
        hub_entry: dict[str, Any] | None = None
        if want_enabled or not hub_unchanged:
            # 新しく指定する・ON にするときは、ハブが実在するかを確かめる。
            try:
                hub_entry = require_voice_channel(guild_id, hub_channel_id, label="ハブ VC")
            except ValueError as error:
                return _redirect(f"{back}?error={quote(str(error))}")
        if category_id is not None or panel_channel_id is not None:
            # 保存済みのハブを消したあとでも「OFF にする」だけで保存できるように、
            # カテゴリ・投稿先を変えるときだけ実在を確かめる。ただし ON にするときは、
            # 画面を開いたあとに消えた ID でも入室時に失敗しないよう、未変更でも確かめる。
            try:
                if category_id is not None and (want_enabled or str(current.category_id or "") != str(category_id)):
                    require_category_channel(guild_id, category_id, label="部屋のカテゴリ")
                if panel_channel_id is not None and (
                    want_enabled or str(current.panel_channel_id or "") != str(panel_channel_id)
                ):
                    require_text_channel(guild_id, panel_channel_id, label="コントロールパネルの投稿先")
            except ValueError as error:
                return _redirect(f"{back}?error={quote(str(error))}")
        # 自動で作った部屋はハブにできない（片付けたときにハブごと消えるため）。
        if await tempvoice_service.get_room(database, hub_channel_id) is not None:
            return _redirect(
                f"{back}?error={quote('自動で作られた部屋はハブ VC に指定できません。別のボイスチャンネルを選んでください。')}"
            )
        # 投稿先が空なら、ハブのカテゴリに投稿できるテキストチャンネルがあるか確かめる
        # （ハブを確認できない＝停止だけの保存のときは、そのまま保存する）。
        if panel_channel_id is None and hub_entry is not None:
            category_of_hub = hub_entry.get("category_id")
            fallback = any(
                str(channel.get("category_id")) == str(category_of_hub) and channel.get("bot_can_send") is True
                for channel in _snapshot_channels(guild_id)
                if _is_text_entry(channel)
            )
            if category_of_hub is None or not fallback:
                return _redirect(
                    f"{back}?error={quote('コントロールパネルの投稿先を選んでください（ハブ VC のカテゴリにテキストチャンネルがありません）。')}"
                )
        enabled = role_validation.flag_enabled(form.get("enabled"))
        delete_when_empty = role_validation.flag_enabled(form.get("delete_when_empty"))
        cleanup_on_startup = role_validation.flag_enabled(form.get("cleanup_on_startup"))
        channel_map = _snapshot_channel_map(bot_bridge.find_guild(guild_id))

        def channel_label(channel_id: Any) -> str:
            entry = channel_map.get(int(channel_id)) if channel_id else None
            return f"#{entry.get('name')}" if entry else (f"`{channel_id}`" if channel_id else "未設定")

        # 変更点は保存の前に求める（監査ログを設定と同じトランザクションで書くため）。
        changes = _change_lines(
            TEMP_VOICE_LABELS,
            {
                key: {"old": before, "new": after}
                for key, before, after in (
                    ("enabled", current.enabled, enabled),
                    ("hub_channel_id", current.hub_channel_id, hub_channel_id),
                    ("category_id", current.category_id, category_id),
                    ("panel_channel_id", current.panel_channel_id, panel_channel_id),
                    ("name_template", current.name_template, name_template),
                    ("default_user_limit", current.default_user_limit, user_limit),
                    ("max_rooms", current.max_rooms, max_rooms),
                    ("delete_when_empty", current.delete_when_empty, delete_when_empty),
                    ("cleanup_on_startup", current.cleanup_on_startup, cleanup_on_startup),
                )
                if before != after
            },
            describe=lambda key, before, after: (
                f"{TEMP_VOICE_LABELS[key]}: {channel_label(before)} → {channel_label(after)}"
                if key in {"hub_channel_id", "category_id", "panel_channel_id"}
                else None
            ),
        )
        try:
            await tempvoice_service.save_settings(
                database,
                guild_id,
                hub_channel_id=hub_channel_id,
                category_id=category_id,
                panel_channel_id=panel_channel_id,
                name_template=name_template,
                default_user_limit=user_limit,
                max_rooms=max_rooms,
                delete_when_empty=delete_when_empty,
                cleanup_on_startup=cleanup_on_startup,
                enabled=enabled,
                updated_by=_to_int(session.user_id),
                expect_updated_at=str(form.get("version") or ""),
                # Web の監査ログも同じトランザクションで確定する（設定だけ変わって記録が
                # 残らない状態を作らない）。
                audit={
                    "actor": session.name,
                    "action": "tempvoice.update",
                    "detail": {**audit_context(session), "changes": changes},
                    "actor_id": session.user_id,
                    "dev": session.dev,
                },
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if changes:
            # Web の監査ログは `save_settings` が同じトランザクションで書くので、
            # ここでは詳細監査ログ（Discord 側）だけを残す。
            await record_module_change(
                database,
                guild_id,
                session,
                action="tempvoice.update",
                event_type="tempvoice_settings_update",
                changes=changes,
                dashboard_log=False,
            )
        return _redirect(f"{back}?saved=1")

    return router
