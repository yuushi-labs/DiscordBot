"""レベル（levels）・スターボード（starboard）・固定メッセージ（sticky）のルート。"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, guild_settings, role_validation, tuning
from services import levels as levels_service
from services import starboard as starboard_service
from services import sticky as sticky_service
from services.settings_validation import require_id as _require_int
from services.settings_validation import require_id_list as _require_int_list
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    LEVELS_LABELS,
    STARBOARD_LABELS,
    STICKY_LABELS,
    _change_lines,
    _channel_label,
    _to_int,
    channel_id_of,
    require_starboard_source,
    require_text_channel,
    starboard_source_channels,
    text_channels,
)
from web.redirects import _redirect
from web.route_helpers import (
    admin_only_redirect,
    can_edit_feature,
    check_channel_live,
    record_module_change,
    sync_sticky,
    touch_config,
)

logger = logging.getLogger(__name__)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    db = deps.db
    render = deps.render

    @router.get("/guilds/{guild_id}/levels", response_class=HTMLResponse)
    async def levels_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """レベル（`levels`）の設定と報酬ロールの管理画面。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await levels_service.get_config(database, guild_id)
        rewards = await levels_service.rewards(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id) or {}
        roles = snapshot.get("roles") or []
        role_names: dict[int, str] = {}
        for role in roles:
            try:
                role_names[int(role.get("id"))] = str(role.get("name") or role.get("id"))
            except (TypeError, ValueError):
                continue
        settings = await guild_settings.get_settings(database, guild_id)
        reserved: dict[int, str] = {}
        for role_id in settings.admin_role_set:
            reserved.setdefault(role_id, "管理者/Mod ロール")
        for role_id in settings.exempt_role_set:
            reserved.setdefault(role_id, "荒らし対策の除外ロール")
        if settings.quarantine_role_id:
            reserved.setdefault(settings.quarantine_role_id, "隔離ロール")
        channels = text_channels(guild_id)
        known_channels = {channel_id_of(item) for item in channels}
        return render(
            request,
            "levels.html",
            session=session,
            guild=guild,
            active="levels",
            can_edit=can_edit_feature(guild, session),
            settings=current,
            bot_running=bot_bridge.has_action_runner(),
            rewards=[
                {
                    "level": reward.level,
                    "role_id": reward.role_id,
                    "name": role_names.get(reward.role_id),
                    "reserved": reserved.get(reward.role_id),
                }
                for reward in rewards
            ],
            channels=channels,
            roles=[role for role in roles if not role.get("is_default")],
            reserved_roles=reserved,
            extra_excluded=[
                channel_id for channel_id in current.excluded_channel_ids if channel_id not in known_channels
            ],
            cooldown_min=levels_service.MIN_COOLDOWN_SECONDS,
            cooldown_max=levels_service.MAX_COOLDOWN_SECONDS,
            xp_min_limit=levels_service.MIN_XP_PER_MESSAGE,
            xp_max_limit=levels_service.MAX_XP_PER_MESSAGE,
            max_level=levels_service.MAX_LEVEL,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/levels")
    async def levels_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "levels")
        database = db(request)
        current = await levels_service.get_config(database, guild_id)
        toggled_by_bot = False
        try:
            enabled = role_validation.flag_enabled(form.get("enabled"))
            fields: dict[str, Any] = {
                "notify_enabled": role_validation.flag_enabled(form.get("notify_enabled")),
            }
            notify_id = _require_int(form.get("notify_channel_id"), field_name="通知チャンネル")
            fields["notify_channel_id"] = notify_id
            # 既存の通知先（削除済み・未取得を含む）は、ほかの項目の保存で検証し直さない。
            # 新しく指定する通知先は、テキストチャンネルかつ Bot が送信できることを確かめる。
            if notify_id is not None and notify_id != current.notify_channel_id:
                require_text_channel(guild_id, notify_id, label="レベルアップ通知のチャンネル")
                checked, problem = await check_channel_live("channel.check_send", guild_id, notify_id)
                if checked and problem is not None:
                    raise ValueError(problem)
            # 空の入力は「変更しない」（ほかのルートと同じ扱い。空文字を検証に渡さない）。
            cooldown_raw = form.get("cooldown_seconds")
            fields["cooldown_seconds"] = (
                levels_service.validate_cooldown(cooldown_raw)
                if cooldown_raw not in (None, "")
                else current.cooldown_seconds
            )
            xp_min_raw = form.get("xp_min")
            xp_max_raw = form.get("xp_max")
            fields["xp_min"], fields["xp_max"] = levels_service.validate_xp_range(
                xp_min_raw if xp_min_raw not in (None, "") else current.xp_min,
                xp_max_raw if xp_max_raw not in (None, "") else current.xp_max,
            )
            raw_excluded = form.getlist("excluded_channel_ids")
            excluded = _require_int_list(
                raw_excluded[0] if len(raw_excluded) == 1 else raw_excluded,
                field_name="XP の対象から外すチャンネル",
            )
            if sorted(excluded) != sorted(current.excluded_channel_ids):
                # 保存済みの ID はそのまま残せる（削除済み・未取得のチャンネルで保存を詰まらせない）。
                already_saved = set(current.excluded_channel_ids)
                for excluded_id in excluded:
                    if excluded_id in already_saved:
                        continue
                    require_text_channel(
                        guild_id, excluded_id, label="XP の対象から外すチャンネル", require_bot_post=False
                    )
                fields["excluded_channel_ids"] = excluded
            changes: dict[str, dict[str, Any]] = {}
            if enabled != current.enabled:
                # ON/OFF は Bot 側のロック・キャッシュ・バッファ破棄を通す（コマンドと同じ）。
                # OFF にしたときに未確定の XP を残すと、次のフラッシュで加算されてしまう。
                if bot_bridge.has_action_runner():
                    try:
                        result = await bot_bridge.run_action(
                            "levels.set_enabled",
                            {
                                "guild_id": guild_id,
                                "enabled": enabled,
                                "actor_id": _to_int(session.user_id),
                                "actor_name": session.name,
                            },
                        )
                        changes["enabled"] = {"old": result.get("before"), "new": result.get("after")}
                        toggled_by_bot = True
                    except Exception:  # noqa: BLE001 - Bot 側で失敗したら直接保存に切り替える
                        logger.exception("レベルの ON/OFF を Bot に依頼できませんでした guild=%s", guild_id)
                if not toggled_by_bot:
                    _config, enabled_changes = await levels_service.save_config(
                        database, guild_id, updated_by=_to_int(session.user_id), enabled=enabled
                    )
                    changes.update(enabled_changes)
            _config, field_changes = await levels_service.save_config(
                database, guild_id, updated_by=_to_int(session.user_id), **fields
            )
            changes.update(field_changes)
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/levels?error={quote(str(error))}")
        if changes:
            change_lines = _change_lines(LEVELS_LABELS, changes)
            # ON/OFF を Cog に委譲できたときは、Cog も同じ設定変更を監査記録するためイベントでは
            # enabled を除く（同じ保存で変わった他の項目はコマンドと同じように残す）。
            # 直接保存に切り替えたときは Cog が記録しないので、enabled も詳細監査に含める。
            other_lines = _change_lines(
                LEVELS_LABELS,
                {k: v for k, v in changes.items() if not (toggled_by_bot and k == "enabled")},
            )
            await record_module_change(
                database,
                guild_id,
                session,
                action="levels.update",
                changes=change_lines,
                # Cog が enabled を記録したときは重ねない（[]) 。直接保存なら全項目を残す。
                audit_changes=other_lines,
            )
        # Bot 側の設定キャッシュ（30 秒）を捨てて、保存した値をすぐ使わせる。
        await bot_bridge.notify_config_changed("levels", guild_id)
        return _redirect(f"/guilds/{guild_id}/levels?saved=1")

    @router.post("/guilds/{guild_id}/levels/rewards")
    async def levels_reward_add(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """報酬ロールの追加・置き換え（`/levels reward type:add` と同じ検証）。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "levels")
        database = db(request)
        try:
            level = levels_service.validate_level(form.get("level"))
            role_id = _require_int(form.get("role_id"), field_name="報酬ロール")
            if role_id is None:
                raise ValueError("報酬ロールを選んでください。")
            settings = await guild_settings.get_settings(database, guild_id)
            reserved: dict[int, str] = {}
            for item in settings.admin_role_set:
                reserved.setdefault(item, "管理者/Mod ロール")
            for item in settings.exempt_role_set:
                reserved.setdefault(item, "荒らし対策の除外ロール")
            if settings.quarantine_role_id:
                reserved.setdefault(settings.quarantine_role_id, "隔離ロール")
            problem = role_validation.reward_role_problem(
                bot_bridge.find_guild(guild_id), role_id, reserved_role_ids=reserved
            )
            if problem is not None:
                raise ValueError(problem)
            reward, previous = await levels_service.set_reward(
                database, guild_id, level, role_id, created_by=_to_int(session.user_id)
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/levels?error={quote(str(error))}")
        await touch_config(database, "levels", guild_id, session)
        summary = f"Lv{reward.level} の報酬ロールを設定: <@&{reward.role_id}>"
        await record_module_change(
            database,
            guild_id,
            session,
            action="levels.reward_add",
            event_type="level_admin_action",
            summary=summary,
            target_id=role_id,
            changes=[f"{'置き換え' if previous else '追加'}: Lv{reward.level} → ロール {reward.role_id}"],
        )
        return _redirect(f"/guilds/{guild_id}/levels?saved=1")

    @router.post("/guilds/{guild_id}/levels/rewards/{level}/delete")
    async def levels_reward_delete(
        request: Request, guild_id: int, level: int, session: Session = Depends(page_session)
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "levels")
        database = db(request)
        try:
            removed = await levels_service.remove_reward(database, guild_id, level)
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/levels?error={quote(str(error))}")
        if not removed:
            return _redirect(f"/guilds/{guild_id}/levels?error={quote('そのレベルの報酬ロールは設定されていません。')}")
        await touch_config(database, "levels", guild_id, session)
        await record_module_change(
            database,
            guild_id,
            session,
            action="levels.reward_remove",
            event_type="level_admin_action",
            summary=f"Lv{level} の報酬ロールを解除",
            changes=[f"解除: Lv{level}"],
        )
        return _redirect(f"/guilds/{guild_id}/levels?saved=1")

    @router.get("/guilds/{guild_id}/starboard", response_class=HTMLResponse)
    async def starboard_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """スターボード（`starboard`）の設定と転載対象の許可リスト。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await starboard_service.get_config(database, guild_id)
        allowed = await starboard_service.list_allowed(database, guild_id)
        channels = text_channels(guild_id)
        names = {channel_id_of(item): _channel_label(item) for item in channels}
        return render(
            request,
            "starboard.html",
            session=session,
            guild=guild,
            active="starboard",
            can_edit=can_edit_feature(guild, session),
            settings=current,
            bot_running=bot_bridge.has_action_runner(),
            allowed=[
                {"id": channel_id, "label": names.get(channel_id, f"`{channel_id}`（一覧にない）")}
                for channel_id in allowed
            ],
            source_channels=starboard_source_channels(guild_id),
            board_channels=channels,
            entry_count=await starboard_service.count_entries(database, guild_id),
            threshold_min=starboard_service.MIN_THRESHOLD,
            threshold_max=starboard_service.MAX_THRESHOLD,
            max_allowed=starboard_service.MAX_ALLOWED_CHANNELS,
            saved=request.query_params.get("saved"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/starboard")
    async def starboard_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "starboard")
        database = db(request)
        current = await starboard_service.get_config(database, guild_id)
        try:
            enabled = role_validation.flag_enabled(form.get("enabled"))
            board_id = _require_int(form.get("board_channel_id"), field_name="転載先チャンネル")
            # 新しい転載先・ON のまま使う転載先だけ検証する（削除済みの宛先を残したまま OFF にできる）。
            if board_id is not None and (enabled or board_id != current.board_channel_id):
                require_text_channel(guild_id, board_id, label="転載先")
            fields: dict[str, Any] = {"enabled": enabled, "board_channel_id": board_id}
            if form.get("emoji") not in (None, ""):
                fields["emoji"] = starboard_service.normalize_emoji(form.get("emoji"))
            if form.get("threshold") not in (None, ""):
                fields["threshold"] = starboard_service.validate_threshold(form.get("threshold"))
            if enabled and board_id is None:
                if current.enabled and current.board_channel_id is not None:
                    raise ValueError(
                        "転載先を未設定にするには、先にスターボードを OFF にしてください。"
                        "ON のまま転載先を外すことはできません。"
                    )
                raise ValueError("スターボードを ON にするには、先に転載先チャンネルを選んでください。")
            config, changes = await starboard_service.save_config(
                database, guild_id, updated_by=_to_int(session.user_id), **fields
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/starboard?error={quote(str(error))}")
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="starboard.update",
                changes=_change_lines(STARBOARD_LABELS, changes),
            )
        return _redirect(f"/guilds/{guild_id}/starboard?saved=1")

    @router.post("/guilds/{guild_id}/starboard/channels")
    async def starboard_allow(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """転載対象チャンネルの許可（`/starboard allow` と同じ条件）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "starboard")
        database = db(request)
        try:
            channel_id = _require_int(form.get("channel_id"), field_name="転載対象のチャンネル")
            if channel_id is None:
                raise ValueError("転載対象にするチャンネルを選んでください。")
            checked, problem = await check_channel_live("starboard.check_source", guild_id, channel_id)
            if checked:
                if problem is not None:
                    raise ValueError(problem)
            else:
                require_starboard_source(guild_id, channel_id)
            config = await starboard_service.get_config(database, guild_id)
            if config.board_channel_id == channel_id:
                raise ValueError("転載先のチャンネル自身は転載対象にできません（先に別の転載先を指定してください）。")
            created = await starboard_service.allow_channel(
                database, guild_id, channel_id, actor_id=_to_int(session.user_id)
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/starboard?error={quote(str(error))}")
        if not created:
            return _redirect(
                f"/guilds/{guild_id}/starboard?error={quote('そのチャンネルはすでに転載対象に許可されています。')}"
            )
        if created:
            await touch_config(database, "starboard", guild_id, session)
            await record_module_change(
                database,
                guild_id,
                session,
                action="starboard.allow",
                event_type="starboard_admin_action",
                summary=f"転載対象を許可: <#{channel_id}>",
                target_id=channel_id,
                changes=[f"転載対象に追加: {channel_id}"],
            )
        return _redirect(f"/guilds/{guild_id}/starboard?saved=1")

    @router.post("/guilds/{guild_id}/starboard/channels/{channel_id}/delete")
    async def starboard_disallow(
        request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)
    ):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "starboard")
        database = db(request)
        if not 1 <= channel_id <= tuning.MAX_SNOWFLAKE:
            return _redirect(f"/guilds/{guild_id}/starboard?error={quote('チャンネルの ID が正しくありません。')}")
        removed = await starboard_service.disallow_channel(database, guild_id, channel_id)
        if not removed:
            return _redirect(
                f"/guilds/{guild_id}/starboard?error={quote('そのチャンネルは転載対象に許可されていません。')}"
            )
        await touch_config(database, "starboard", guild_id, session)
        await record_module_change(
            database,
            guild_id,
            session,
            action="starboard.disallow",
            event_type="starboard_admin_action",
            summary=f"転載対象の許可を解除: <#{channel_id}>",
            target_id=channel_id,
            changes=[f"転載対象から削除: {channel_id}"],
        )
        return _redirect(f"/guilds/{guild_id}/starboard?saved=1")

    @router.get("/guilds/{guild_id}/sticky", response_class=HTMLResponse)
    async def sticky_page(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """固定メッセージ（`sticky`）の一覧と管理。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await sticky_service.get_config(database, guild_id)
        stickies = await sticky_service.list_stickies(database, guild_id)
        channels = text_channels(guild_id)
        names = {channel_id_of(item): _channel_label(item) for item in channels}
        return render(
            request,
            "sticky.html",
            session=session,
            guild=guild,
            active="sticky",
            can_edit=can_edit_feature(guild, session),
            settings=current,
            bot_running=bot_bridge.has_action_runner(),
            # 本文は非公開チャンネルの内容を含み得るため、管理者（変更できる人）にだけ渡す。
            show_content=can_edit_feature(guild, session),
            stickies=[
                {
                    "channel_id": sticky.channel_id,
                    "label": names.get(sticky.channel_id, f"`{sticky.channel_id}`（一覧にない）"),
                    "content": sticky.content,
                    "paused": sticky.paused,
                    "paused_reason": sticky.paused_reason,
                    "post_count": sticky.post_count,
                    "last_posted_at": sticky.last_posted_at,
                    "created_at": sticky.created_at,
                }
                for sticky in stickies
            ],
            channels=channels,
            max_content=sticky_service.MAX_CONTENT_LENGTH,
            max_stickies=sticky_service.MAX_STICKIES_PER_GUILD,
            debounce_min=sticky_service.MIN_DEBOUNCE_SECONDS,
            debounce_max=sticky_service.MAX_DEBOUNCE_SECONDS,
            interval_min=sticky_service.MIN_REPOST_INTERVAL_SECONDS,
            interval_max=sticky_service.MAX_REPOST_INTERVAL_SECONDS,
            saved=request.query_params.get("saved"),
            warning=request.query_params.get("warning"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/sticky")
    async def sticky_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "sticky")
        database = db(request)
        try:
            fields: dict[str, Any] = {"enabled": role_validation.flag_enabled(form.get("enabled"))}
            if form.get("debounce_seconds") not in (None, ""):
                fields["debounce_seconds"] = sticky_service.validate_debounce(form.get("debounce_seconds"))
            if form.get("min_interval_seconds") not in (None, ""):
                fields["min_interval_seconds"] = sticky_service.validate_interval(form.get("min_interval_seconds"))
            config, changes = await sticky_service.save_config(
                database, guild_id, updated_by=_to_int(session.user_id), **fields
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/sticky?error={quote(str(error))}")
        if changes:
            await record_module_change(
                database, guild_id, session, action="sticky.update", changes=_change_lines(STICKY_LABELS, changes)
            )
        # ON/OFF が変わったときだけ、全登録の貼り直し・予約の取消を行う（コマンドと同じ）。
        # 間隔などの変更で毎回貼り直すと、消して貼り直す回数が増えるだけで意味がない。
        problem = await sync_sticky(guild_id) if "enabled" in changes else None
        await bot_bridge.notify_config_changed("sticky", guild_id)
        if problem is not None:
            # 設定は保存済み。貼り直しだけができなかったことを警告として伝える。
            return _redirect(f"/guilds/{guild_id}/sticky?saved=1&warning={quote(problem)}")
        return _redirect(f"/guilds/{guild_id}/sticky?saved=1")

    @router.post("/guilds/{guild_id}/sticky/{channel_id}")
    async def sticky_save_one(
        request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)
    ):
        """1 チャンネルの固定メッセージを保存・一時停止・再開する。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "sticky")
        database = db(request)
        action = str(form.get("action") or "save")
        if action not in {"save", "pause", "resume"}:
            return _redirect(
                f"/guilds/{guild_id}/sticky?error={quote('操作が正しくありません。画面を再読み込みしてください。')}"
            )
        try:
            # 新規登録はフォームのチャンネル選択を使う（`/sticky/0` で送られてくる）。
            if not channel_id:
                channel_id = _require_int(form.get("channel_id"), field_name="チャンネル") or 0
            if not channel_id:
                raise ValueError("固定メッセージを登録するチャンネルを選んでください。")
            config = await sticky_service.get_config(database, guild_id)
            # 投稿権限の確認は「再開」と「ON のままの登録・本文変更」だけに必要。
            # 一時停止や OFF 中の登録は、権限を失ったチャンネルでも行えるようにする。
            if action == "resume" or (action == "save" and config.enabled):
                checked, problem = await check_channel_live("sticky.check_channel", guild_id, channel_id)
                if checked:
                    if problem is not None:
                        raise ValueError(problem)
                else:
                    require_text_channel(guild_id, channel_id, label="固定メッセージのチャンネル")
            else:
                # 一時停止・OFF 中の登録は投稿しないので、種類だけを確かめる。
                require_text_channel(guild_id, channel_id, label="固定メッセージのチャンネル", require_bot_post=False)
            if action == "pause":
                changed = await sticky_service.set_paused(
                    database, guild_id, channel_id, paused=True, actor_id=_to_int(session.user_id)
                )
                summary = "固定メッセージを一時停止" if changed else None
            elif action == "resume":
                changed = await sticky_service.set_paused(
                    database, guild_id, channel_id, paused=False, actor_id=_to_int(session.user_id)
                )
                summary = "固定メッセージを再開" if changed else None
            else:
                _saved, created, _changes = await sticky_service.upsert_sticky(
                    database,
                    guild_id,
                    channel_id,
                    str(form.get("content") or ""),
                    actor_id=_to_int(session.user_id),
                )
                summary = "固定メッセージを登録" if created else ("固定メッセージの本文を変更" if _changes else None)
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/sticky?error={quote(str(error))}")
        if action in {"pause", "resume"} and summary is None:
            # すでにその状態、または他の管理者が先に削除した（何も変えていないのに成功にしない）。
            return _redirect(
                f"/guilds/{guild_id}/sticky?error={quote('このチャンネルの固定メッセージは見つからないか、すでに同じ状態です。')}"
            )
        if summary is not None:
            await touch_config(database, "sticky", guild_id, session)
            await record_module_change(
                database,
                guild_id,
                session,
                action="sticky.admin",
                event_type="sticky_admin_action",
                summary=f"{summary}: <#{channel_id}>",
                target_id=channel_id,
                changes=[f"{summary}: {channel_id}"],
            )
        problem = None
        if action in {"save", "resume"}:
            # 貼り直しをすぐ予約する（次に誰かが書き込むのを待たない）。
            problem = await sync_sticky(guild_id, channel_id=channel_id)
        await bot_bridge.notify_config_changed("sticky", guild_id)
        if problem is not None:
            return _redirect(f"/guilds/{guild_id}/sticky?saved=1&warning={quote(problem)}")
        return _redirect(f"/guilds/{guild_id}/sticky?saved=1")

    @router.post("/guilds/{guild_id}/sticky/{channel_id}/delete")
    async def sticky_delete(request: Request, guild_id: int, channel_id: int, session: Session = Depends(page_session)):
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not can_edit_feature(guild, session):
            return admin_only_redirect(guild_id, "sticky")
        database = db(request)
        if bot_bridge.has_action_runner():
            # Discord に貼ってある投稿も消す（`/sticky remove` と同じ処理。失敗したら登録は残す）。
            try:
                result = await bot_bridge.run_action(
                    "sticky.delete",
                    {
                        "guild_id": guild_id,
                        "channel_id": channel_id,
                        "actor_id": _to_int(session.user_id),
                        "actor_name": session.name,
                        "expected_created_at": str(form.get("expected_created_at") or "") or None,
                    },
                )
            except Exception:  # noqa: BLE001 - 予期しない失敗は画面に定型文で返す
                logger.exception("Web から固定メッセージを解除できませんでした guild=%s", guild_id)
                result = {"ok": False, "reason": "解除できませんでした。時間をおいて、もう一度やり直してください。"}
            if not result.get("ok"):
                reason = str(result.get("reason") or "解除できませんでした。")
                return _redirect(f"/guilds/{guild_id}/sticky?error={quote(reason)}")
            # Bot 側が登録削除と監査記録まで済ませている。Web の監査行だけ残す。
            await record_module_change(
                database,
                guild_id,
                session,
                action="sticky.delete",
                event_type="sticky_admin_action",
                summary=f"固定メッセージの設定を解除: <#{channel_id}>",
                target_id=channel_id,
                changes=[f"固定メッセージを解除: {channel_id}"],
                audit_event=False,
            )
            return _redirect(f"/guilds/{guild_id}/sticky?saved=1")
        try:
            removed = await sticky_service.remove_sticky(
                database,
                guild_id,
                channel_id,
                expected_created_at=str(form.get("expected_created_at") or "") or None,
            )
        except ValueError as error:
            return _redirect(f"/guilds/{guild_id}/sticky?error={quote(str(error))}")
        if removed is None:
            return _redirect(
                f"/guilds/{guild_id}/sticky?error={quote('そのチャンネルの固定メッセージは登録されていません（作り直された可能性があります）。')}"
            )
        await touch_config(database, "sticky", guild_id, session)
        await record_module_change(
            database,
            guild_id,
            session,
            action="sticky.delete",
            event_type="sticky_admin_action",
            summary=f"固定メッセージの設定を解除: <#{channel_id}>",
            target_id=channel_id,
            changes=[f"固定メッセージを解除: {channel_id}"],
        )
        await bot_bridge.notify_config_changed("sticky", guild_id)
        return _redirect(f"/guilds/{guild_id}/sticky?saved=1")

    return router
