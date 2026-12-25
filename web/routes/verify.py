"""認証パネル（verify）のルート（設定画面・Web 認証ページ・認証待ちの一括承認）。"""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from services import bot_bridge, guild_settings, role_conflicts, role_validation, sessions
from services import verify as verify_service
from services.settings_validation import require_id as _require_int
from web.auth import Session
from web.deps import WebDeps
from web.helpers import (
    _change_lines,
    _snapshot_channel,
    _snapshot_channel_map,
    _to_int,
    require_text_channel,
    text_channels,
)
from web.log import logger
from web.redirects import _redirect
from web.route_helpers import record_module_change


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    app = deps.app
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
    rate_limited = deps.rate_limited
    client_ip = deps.client_ip
    templates = deps.templates
    asset_version = deps.version
    db = deps.db
    render = deps.render

    VERIFY_LABELS = {
        "enabled": "認証の受け付け",
        "mode": "認証方式",
        "channel_id": "投稿チャンネル",
        "verified_role_id": "認証済みロール",
        "unverified_role_id": "未認証ロール",
        "title": "パネルのタイトル",
        "description": "パネルの説明文",
    }

    def verify_role_label(roles: list[dict[str, Any]], role_id: int | None) -> str:
        """監査ログ用にロール名（無ければ ID）を返す。"""
        if not role_id:
            return "未設定"
        for role in roles:
            if str(role.get("id")) == str(role_id):
                return f"@{role.get('name')}"
        return f"`{role_id}`"

    def _verify_channel_access_problem(
        session: Session, guild: dict[str, Any], guild_id: int, channel_id: int | None, *, label: str
    ) -> str | None:
        """実行者が見られないチャンネルでパネルを操作させない（Web の認可に合わせる）。

        Web は実行者ごとのチャンネル権限を取得できないため、`@everyone` に非公開の
        チャンネル（`private`）は管理者（`ADMINISTRATOR`＝全チャンネルを見られる）だけに許す。
        公開チャンネルは、操作できるギルド権限を持つ人なら誰でも見られる前提で扱う。
        """
        if channel_id is None:
            return None
        entry = _snapshot_channel(int(guild_id), int(channel_id))
        if entry is None:
            # チャンネルを確認できない（Bot 未接続・一覧に無い）ときは、非公開かを判定できず、
            # 非管理者に見えないチャンネルのパネルを操作させてしまう可能性がある（fail-closed）。
            if role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
                return None
            return (
                f"{label}のチャンネルを確認できません（Bot が接続していない可能性があります）。"
                "この状態で操作するには管理者（Administrator）権限が必要です。"
            )
        if entry.get("private") is not True:
            return None
        if role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
            return None
        return f"{label}のチャンネルは「@everyone」に非公開です。この操作は管理者（Administrator）だけが行えます。"

    def verify_problems(snapshot: dict[str, Any] | None, current: verify_service.VerifySettings) -> list[str]:
        """画面に出す「このままだと動かない」理由（Bot の判定と同じ基準）。"""
        problems: list[str] = []
        if current.verified_role_id is not None:
            problem = role_validation.grant_role_problem(
                snapshot, current.verified_role_id, label="認証済みロール", allow_private_channels=True
            )
            if problem:
                problems.append(problem)
        if current.posted and current.channel_id is not None and snapshot is not None:
            channel = _snapshot_channel_map(snapshot).get(int(current.channel_id))
            if channel is None:
                problems.append(
                    f"投稿先のチャンネル `{current.channel_id}` が見つかりません（削除された可能性があります）。"
                    "設定で選び直してから、送信し直してください。"
                )
        elif not current.posted and current.configured:
            problems.append("パネルがまだ投稿されていません。「パネルを送信 / 更新」を押してください。")
        return problems

    @router.get("/guilds/{guild_id}/verify", response_class=HTMLResponse)
    async def verify_page(request: Request, guild_id: int, session: Session = Depends(page_session)) -> HTMLResponse:
        """認証パネル（`verify`）の設定画面（`/verify setup` と同じ項目）。"""
        guild = await guild_access(session, guild_id)
        database = db(request)
        current = await verify_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        settings_row = await guild_settings.get_settings(database, guild_id)
        roles = (snapshot or {}).get("roles") or []
        # 画面の候補からは、危険な権限・外部連携・Bot より上のロールを外す（保存時にも拒否する）。
        assignable_roles = (
            [
                role
                for role in roles
                if role_validation.grant_role_problem(
                    snapshot, role.get("id"), label="認証ロール", allow_private_channels=True
                )
                is None
            ]
            if snapshot is not None
            else []
        )
        # 未認証ロール（外す側）は、非公開チャンネル閲覧の例外も含めて厳格に扱う。
        removable_roles = (
            [
                role
                for role in roles
                if role_validation.grant_role_problem(snapshot, role.get("id"), label="未認証ロール") is None
            ]
            if snapshot is not None
            else []
        )
        channel_map = _snapshot_channel_map(snapshot)
        channel = channel_map.get(int(current.channel_id)) if current.channel_id else None
        posted_channel = channel_map.get(int(current.posted_channel_id)) if current.posted_channel_id else None
        # Web 認証の待ちリクエスト（表示名は Bot に問い合わせるだけで DB には保存しない）。
        # Discord の `/verify pending`（manage_roles）と同じく、閲覧権限（管理者または
        # 「サーバー管理」＋「ロールの管理」）が無い人には一覧も名前も出さない。
        can_view_pending = role_validation.can_change_role_settings(guild, dev=session.dev)
        pending: list[verify_service.WebVerifyRequest] = []
        pending_count = 0
        pending_cutoff: str | None = None
        pending_names: dict[str, str] = {}
        if can_view_pending:
            pending = await verify_service.list_web_requests(database, guild_id, limit=50)
            pending_count = await verify_service.count_web_requests(database, guild_id)
            pending_cutoff = await verify_service.latest_requested_at(database, guild_id)
            if pending and bot_bridge.has_action_runner():
                try:
                    name_result = await bot_bridge.run_action(
                        "verify.pending_names",
                        {"guild_id": guild_id, "user_ids": [item.user_id for item in pending]},
                    )
                    if name_result.get("ok") and isinstance(name_result.get("names"), dict):
                        pending_names = {str(key): str(value) for key, value in name_result["names"].items()}
                except Exception:  # noqa: BLE001 - 名前が取れなくても ID で表示する
                    logger.warning("認証待ちの表示名を取得できませんでした guild=%s", guild_id)
        now = datetime.now(UTC)
        pending_rows = [
            {
                "user_id": item.user_id,
                "name": pending_names.get(str(item.user_id)),
                "requested_at": item.requested_at,
                "expires_at": item.expires_at,
                "active": verify_service.request_is_active(item, now=now),
            }
            for item in pending
        ]
        return render(
            request,
            "verify.html",
            session=session,
            guild=guild,
            active="verify",
            settings=current,
            mode_labels=verify_service.MODE_LABELS,
            channels=text_channels(guild_id),
            roles=roles,
            assignable_roles=assignable_roles,
            removable_roles=removable_roles,
            version=current.version,
            channel_name=str(channel.get("name")) if channel else None,
            posted=current.posted,
            posted_channel_name=str(posted_channel.get("name")) if posted_channel else None,
            posted_channel_id=current.posted_channel_id,
            message_id=current.message_id,
            verified_role_label=verify_role_label(roles, current.verified_role_id),
            unverified_role_label=verify_role_label(roles, current.unverified_role_id),
            current_unverified_id=current.unverified_role_id,
            unverified_in_candidates=any(
                int(role.get("id") or 0) == int(current.unverified_role_id or 0) for role in removable_roles
            ),
            quarantine_role_id=settings_row.quarantine_role_id,
            bot_online=snapshot is not None,
            bot_running=bot_bridge.has_action_runner(),
            can_manage=role_validation.can_change_role_settings(guild, dev=session.dev),
            can_assign_roles=role_validation.can_assign_role_hierarchy(guild, dev=session.dev),
            problems=verify_problems(snapshot, current),
            private_channel_grants=role_validation.private_channel_grants(snapshot, current.verified_role_id),
            pending_rows=pending_rows,
            pending_count=pending_count,
            pending_cutoff=pending_cutoff,
            can_view_pending=can_view_pending,
            pending_bulk_limit=25,
            saved=request.query_params.get("saved"),
            deleted=request.query_params.get("deleted"),
            error=request.query_params.get("error"),
        )

    @router.post("/guilds/{guild_id}/verify")
    async def verify_save(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """認証パネルの設定（方式・ロール・投稿先・文面・ON/OFF）を保存する。"""
        form = await request.form()
        payload = dict(form)
        check_csrf(request, session, payload)
        guild = await write_guild_access(session, guild_id)
        database = db(request)
        back = f"/guilds/{guild_id}/verify"
        current = await verify_service.get_settings(database, guild_id)
        snapshot = bot_bridge.find_guild(guild_id)
        roles = (snapshot or {}).get("roles") or []
        try:
            mode = verify_service.validate_mode(str(form.get("mode") or current.mode))
            title = verify_service.clean_title(str(form.get("title") or ""))
            description = verify_service.clean_description(str(form.get("description") or ""))
            verified_role_id = _require_int(form.get("verified_role_id"), field_name="認証済みロール")
            raw_unverified = str(form.get("unverified_role_id") or "")
            if raw_unverified == "none":
                unverified_role_id = None
            elif raw_unverified == "":
                # 欄が空＝「変更しない」（候補から外れた保存済みロールを勝手に消さない）。
                unverified_role_id = current.unverified_role_id
            else:
                unverified_role_id = _require_int(raw_unverified, field_name="未認証ロール")
            channel_id = _require_int(form.get("channel_id"), field_name="投稿チャンネル")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if verified_role_id is None:
            return _redirect(f"{back}?error={quote('認証済みロールを選んでください。')}")
        if channel_id is None:
            return _redirect(f"{back}?error={quote('パネルを投稿するテキストチャンネルを選んでください。')}")
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return _redirect(
                f"{back}?error={quote('認証パネルの設定には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}"
            )
        # 危険な権限・Bot の階層・予約ロールとの重なりは、保存時にも必ず検証する（保存が漏れても付与時に再検証）。
        problems = role_validation.grant_role_problems(
            snapshot, [verified_role_id], label="認証済みロール", allow_private_channels=True
        )
        if unverified_role_id is not None:
            # 外す側は「危険な権限を持つロール」「非公開チャンネル閲覧の上書き」も拒否する（厳格側）。
            problems += role_validation.grant_role_problems(snapshot, [unverified_role_id], label="未認証ロール")
        if problems:
            return _redirect(f"{back}?error={quote(' / '.join(problems))}")
        if unverified_role_id is not None and unverified_role_id == verified_role_id:
            return _redirect(f"{back}?error={quote('認証済みロールと未認証ロールに同じロールは指定できません。')}")
        settings_row = await guild_settings.get_settings(database, guild_id)
        if unverified_role_id is not None and unverified_role_id == settings_row.quarantine_role_id:
            return _redirect(
                f"{back}?error={quote('未認証ロールに隔離ロールは指定できません（認証で隔離が解除されてしまうため）。')}"
            )
        try:
            require_text_channel(guild_id, channel_id, label="投稿チャンネル")
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        if (verified_role_id, unverified_role_id) != (
            current.verified_role_id,
            current.unverified_role_id,
        ) and not role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
            # 実行者が対象ロールより上位かを Web からは確認できないため、ロールの変更は管理者（Administrator）だけ。
            return _redirect(f"{back}?error={quote('認証ロールの変更は管理者（Administrator）だけが行えます。')}")
        # 認証済み⇔未認証の入れ替えを誤って拒否しないよう、保存後の組み合わせで判定する。
        if await role_conflicts.verify_pair_conflict_problem(database, guild_id, verified_role_id, unverified_role_id):
            return _redirect(
                f"{back}?error={quote('認証パネルのロールが管理者/Mod・除外・隔離ロールと重なっています。設定を見直してください。')}"
            )
        enabled = role_validation.flag_enabled(form.get("enabled"))
        try:
            settings = await verify_service.save_settings(
                database,
                guild_id,
                mode=mode,
                verified_role_id=verified_role_id,
                unverified_role_id=unverified_role_id,
                channel_id=channel_id,
                title=title,
                description=description,
                enabled=enabled,
                updated_by=_to_int(session.user_id),
                # 画面を開いたときの世代（hidden の version）と保存時の世代を比べる。
                # 別の管理者が後から保存していれば、古い画面の内容で上書きしない。
                expect_updated_at=str(form.get("version") or ""),
            )
        except ValueError as error:
            return _redirect(f"{back}?error={quote(str(error))}")
        changes = _change_lines(
            VERIFY_LABELS,
            {
                key: {"old": before, "new": after}
                for key, before, after in (
                    ("enabled", current.enabled, settings.enabled),
                    ("mode", current.mode, settings.mode),
                    ("channel_id", current.channel_id, settings.channel_id),
                    ("verified_role_id", current.verified_role_id, settings.verified_role_id),
                    ("unverified_role_id", current.unverified_role_id, settings.unverified_role_id),
                    ("title", current.title, settings.title),
                    ("description", current.description, settings.description),
                )
                if before != after
            },
            describe=lambda key, before, after: (
                f"{VERIFY_LABELS[key]}: {verify_role_label(roles, before)} → {verify_role_label(roles, after)}"
                if key in {"verified_role_id", "unverified_role_id"}
                else None
            ),
        )
        if changes:
            await record_module_change(
                database,
                guild_id,
                session,
                action="verify.update",
                event_type="verify_settings_update",
                changes=changes,
            )
        if not settings.enabled:
            # 停止したら、停止前に出題した計算問題と Web 認証の待ちも無効にする（再開後に古いリンクで通さない）。
            await verify_service.clear_guild_challenges(database, guild_id)
            await verify_service.clear_web_requests(database, guild_id)
        return _redirect(f"{back}?saved=1")

    @router.post("/guilds/{guild_id}/verify/panel")
    async def verify_panel_publish(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """保存済みの設定でパネルを送信（同じチャンネルなら同じメッセージを更新）する。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return _redirect(
                f"/guilds/{guild_id}/verify?error={quote('パネルの送信には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}"
            )
        database = db(request)
        current = await verify_service.get_settings(database, guild_id)
        if not current.configured:
            return _redirect(f"/guilds/{guild_id}/verify?error={quote('先に認証済みロールを選んで保存してください。')}")
        if problem := _verify_channel_access_problem(session, guild, guild_id, current.channel_id, label="投稿先"):
            return _redirect(f"/guilds/{guild_id}/verify?error={quote(problem)}")
        # 移動すると旧パネルを削除するため、移動元も見られることを確かめる。
        if (
            current.posted
            and current.posted_channel_id
            and int(current.posted_channel_id) != int(current.channel_id or 0)
            and (
                problem := _verify_channel_access_problem(
                    session, guild, guild_id, current.posted_channel_id, label="いまのパネル"
                )
            )
        ):
            return _redirect(f"/guilds/{guild_id}/verify?error={quote(problem)}")
        if not bot_bridge.has_action_runner():
            return _redirect(
                f"/guilds/{guild_id}/verify?error={quote('Bot が起動していないため、パネルを送信できません。Bot を起動してからもう一度お試しください。')}"
            )
        try:
            result = await bot_bridge.run_action(
                "verify.publish",
                {"guild_id": guild_id, "actor_id": session.user_id, "actor_name": session.name},
            )
        except Exception as error:  # noqa: BLE001 - Bot 側の失敗は画面に理由を出す
            logger.exception("Web から認証パネルを送信できませんでした guild=%s", guild_id)
            return _redirect(f"/guilds/{guild_id}/verify?error={quote(f'パネルを送信できませんでした: {error}')}")
        if not result.get("ok"):
            reason = str(result.get("reason") or "パネルを送信できませんでした。")
            return _redirect(f"/guilds/{guild_id}/verify?error={quote(reason)}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="verify.publish",
            event_type="verify_panel_publish",
            changes=[f"パネルを投稿しました（メッセージ ID `{result.get('message_id')}`）"],
            target_id=_to_int(result.get("message_id")),
            summary="パネルを送信 / 更新",
        )
        return _redirect(f"/guilds/{guild_id}/verify?saved=panel")

    @router.post("/guilds/{guild_id}/verify/delete")
    async def verify_panel_delete(request: Request, guild_id: int, session: Session = Depends(page_session)):
        """投稿したパネルを削除する（Bot がメッセージも消す）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        if not role_validation.can_change_role_settings(guild, dev=session.dev):
            return _redirect(
                f"/guilds/{guild_id}/verify?error={quote('パネルの削除には管理者、または「サーバー管理」と「ロールの管理」の両方の権限が必要です。')}"
            )
        database = db(request)
        current = await verify_service.get_settings(database, guild_id)
        if not current.posted and not current.configured:
            return _redirect(f"/guilds/{guild_id}/verify?error={quote('認証パネルが設置されていません。')}")
        if problem := _verify_channel_access_problem(
            session, guild, guild_id, current.posted_channel_id, label="いまのパネル"
        ):
            return _redirect(f"/guilds/{guild_id}/verify?error={quote(problem)}")
        if bot_bridge.has_action_runner():
            try:
                result = await bot_bridge.run_action(
                    "verify.delete", {"guild_id": guild_id, "actor_id": session.user_id}
                )
            except Exception as error:  # noqa: BLE001 - Bot 側の失敗は画面に理由を出す
                logger.exception("Web から認証パネルを削除できませんでした guild=%s", guild_id)
                return _redirect(f"/guilds/{guild_id}/verify?error={quote(f'パネルを削除できませんでした: {error}')}")
            if not result.get("ok"):
                reason = str(result.get("reason") or "パネルを削除できませんでした。")
                return _redirect(f"/guilds/{guild_id}/verify?error={quote(reason)}")
            warning = str(result.get("warning") or "")
            bot_deleted = True
        else:
            bot_deleted = False
            # Bot が動いていなくても登録は解除できる（Discord 上のメッセージは残る）。
            await verify_service.set_panel_message(database, guild_id, message_id=None, posted_channel_id=None)
            await verify_service.set_enabled(database, guild_id, False)
            await verify_service.clear_guild_challenges(database, guild_id)
            await verify_service.clear_web_requests(database, guild_id)
        changes = [
            "認証パネルを削除しました"
            if bot_deleted
            else "認証パネルの登録を解除しました（Bot が停止中のため Discord 上のメッセージは残っています）"
        ]
        if bot_deleted and warning:
            changes.append(f"Discord 上のメッセージは削除できませんでした: {warning}")
        await record_module_change(
            database,
            guild_id,
            session,
            action="verify.delete",
            event_type="verify_panel_delete",
            changes=changes,
            summary="パネルの削除",
        )
        if not bot_deleted:
            return _redirect(f"/guilds/{guild_id}/verify?deleted=offline")
        url = f"/guilds/{guild_id}/verify?deleted=1"
        if warning:
            url += f"&warning={quote(warning)}"
        return _redirect(url)

    # ------------------------------------------------------------------ 認証待ち（一括承認・却下）
    @router.post("/guilds/{guild_id}/verify/pending/approve")
    async def verify_pending_approve(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> Response:
        """Web 認証の待ち（発行済みで未完了）を一括承認する（管理者限定・CSRF・人数を楽観的に照合）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/verify"
        if not role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
            return _redirect(f"{back}?error={quote('一括承認には管理者（Administrator）権限が必要です。')}")
        database = db(request)
        expected_raw = str(form.get("expected_count") or "").strip()
        expected_count = int(expected_raw) if expected_raw.isdigit() else None
        cutoff = str(form.get("cutoff") or "").strip()
        if expected_count is None or not cutoff or len(cutoff) > 64:
            return _redirect(
                f"{back}?error={quote('認証待ちの人数を確認できませんでした。画面を再読み込みしてから、もう一度お試しください。')}"
            )
        if not bot_bridge.has_action_runner():
            return _redirect(
                f"{back}?error={quote('Bot が起動していないため、一括承認できません。Bot を起動してからもう一度お試しください。')}"
            )
        try:
            result = await bot_bridge.run_action(
                "verify.bulk_approve",
                {
                    "guild_id": guild_id,
                    "actor_id": session.user_id,
                    "actor_name": session.name,
                    "limit": 25,
                    "expected_count": expected_count,
                    "cutoff": cutoff,
                },
            )
        except Exception as error:  # noqa: BLE001 - Bot 側の失敗は画面に理由を出す
            logger.exception("Web から認証待ちを一括承認できませんでした guild=%s", guild_id)
            return _redirect(f"{back}?error={quote(f'一括承認できませんでした: {error}')}")
        if not result.get("ok"):
            reason = str(result.get("reason") or "一括承認できませんでした。")
            return _redirect(f"{back}?error={quote(reason)}")
        changes = [
            f"認証待ちを一括承認しました（承認 {result.get('approved', 0)} 人 / スキップ {result.get('skipped', 0)} 人 / "
            f"失敗 {result.get('failed', 0)} 人）"
        ]
        await record_module_change(
            database,
            guild_id,
            session,
            action="verify.bulk_approve",
            event_type="verify_bulk_approve",
            changes=changes,
            summary="認証待ちの一括承認",
            # 詳細監査ログ（verify_bulk_approve）は Bot 側の実行が実行者付きで記録する。
            audit_event=False,
        )
        return _redirect(f"{back}?saved=bulk_approved")

    @router.post("/guilds/{guild_id}/verify/pending/reject")
    async def verify_pending_reject(
        request: Request, guild_id: int, session: Session = Depends(page_session)
    ) -> Response:
        """Web 認証の待ちを一括却下し、発行済みのリンクを無効にする（ロールは変えない）。"""
        form = await request.form()
        check_csrf(request, session, dict(form))
        guild = await write_guild_access(session, guild_id)
        back = f"/guilds/{guild_id}/verify"
        if not role_validation.can_assign_role_hierarchy(guild, dev=session.dev):
            return _redirect(f"{back}?error={quote('一括却下には管理者（Administrator）権限が必要です。')}")
        database = db(request)
        expected_raw = str(form.get("expected_count") or "").strip()
        expected_count = int(expected_raw) if expected_raw.isdigit() else None
        cutoff = str(form.get("cutoff") or "").strip()
        if expected_count is None or not cutoff or len(cutoff) > 64:
            return _redirect(
                f"{back}?error={quote('認証待ちの人数を確認できませんでした。画面を再読み込みしてから、もう一度お試しください。')}"
            )
        if bot_bridge.has_action_runner():
            try:
                result = await bot_bridge.run_action(
                    "verify.bulk_reject",
                    {
                        "guild_id": guild_id,
                        "actor_id": session.user_id,
                        "actor_name": session.name,
                        "expected_count": expected_count,
                        "cutoff": cutoff,
                    },
                )
            except Exception as error:  # noqa: BLE001
                logger.exception("Web から認証待ちを一括却下できませんでした guild=%s", guild_id)
                return _redirect(f"{back}?error={quote(f'一括却下できませんでした: {error}')}")
            if not result.get("ok"):
                reason = str(result.get("reason") or "一括却下できませんでした。")
                return _redirect(f"{back}?error={quote(reason)}")
            rejected = int(result.get("rejected") or 0)
            via_bot = True
        else:
            # Bot が動いていなくても、待ちリンク（DB）は無効にできる（確認した区切りまで）。
            current = await verify_service.count_web_requests(database, guild_id, before=cutoff)
            if current != expected_count:
                return _redirect(
                    f"{back}?error={quote('認証待ちの人数が変わりました。画面を再読み込みしてから、もう一度お試しください。')}"
                )
            rejected = await verify_service.clear_web_requests(database, guild_id, before=cutoff)
            via_bot = False
        await record_module_change(
            database,
            guild_id,
            session,
            action="verify.bulk_reject",
            event_type="verify_bulk_reject",
            changes=[f"認証待ちを一括却下しました（{rejected} 人分のリンクを無効にしました）"],
            summary="認証待ちの一括却下",
            audit_event=not via_bot,
        )
        return _redirect(f"{back}?saved=bulk_rejected")

    # ------------------------------------------------------------------ Web 認証ページ（公開・ディスコード OAuth ログイン後）
    def _render_verify_web(
        request: Request,
        session: Session,
        *,
        state: str,
        guild_name: str = "",
        role_name: str | None = None,
        message: str = "",
        token: str = "",
        status_code: int = 200,
    ) -> HTMLResponse:
        response = templates.TemplateResponse(
            request=request,
            name="verify_web.html",
            context={
                "state": state,
                "message": message,
                "guild_name": guild_name,
                "role_name": role_name,
                "token": token,
                "csrf": session.csrf,
                "session": session,
                "asset_version": asset_version,
            },
            status_code=status_code,
        )
        # トークンを含む URL のページなのでキャッシュさせない。
        response.headers["Cache-Control"] = "no-store"
        return response

    async def _verify_web_secret(request: Request, database: Any) -> str:
        """Web 認証トークンの署名鍵（Web のセッション鍵と同じもの）。"""
        secret = str(getattr(app.state, "session_secret", "") or "")
        if secret:
            return secret
        return await sessions.resolve_secret(database, deps.web_settings.session_secret)

    def _web_guild_labels(guild_id: int, settings: verify_service.VerifySettings) -> tuple[str, str | None]:
        """Web 認証ページに出すサーバー名と認証済みロール名（スナップショットが無ければ既定値）。"""
        snapshot = bot_bridge.find_guild(guild_id)
        name = "Discord サーバー"
        role_name: str | None = None
        if snapshot:
            if snapshot.get("name"):
                name = str(snapshot["name"])[:100]
            for role in snapshot.get("roles") or []:
                try:
                    if int(role.get("id") or 0) == int(settings.verified_role_id or 0):
                        role_name = str(role.get("name") or "")[:100] or None
                        break
                except (TypeError, ValueError):
                    continue
        return name, role_name

    @router.get("/verify/{token}", response_class=HTMLResponse)
    async def verify_web_page(request: Request, token: str, session: Session = Depends(page_session)) -> Response:
        """Web 認証の確認ページ（Discord ログイン後に開く。未ログインならログインへ戻す）。"""
        if rate_limited("verify-web", client_ip(request), limit=30, window=60):
            raise HTTPException(
                status_code=429, detail="リクエストが多すぎます。少し待ってからもう一度お試しください。"
            )
        database = db(request)
        secret = await _verify_web_secret(request, database)
        claims = await verify_service.validate_web_token(database, token, secret)
        if claims is None:
            return _render_verify_web(
                request,
                session,
                state="error",
                message="この認証リンクは無効か、有効期限が切れています。Discord の認証パネルからもう一度リンクを発行してください。",
                status_code=400,
            )
        if str(session.user_id) != str(claims.user_id):
            return _render_verify_web(
                request,
                session,
                state="error",
                message="この認証リンクは別の Discord アカウント用です。リンクを発行した本人の Discord アカウントでログインしてください。",
                status_code=403,
            )
        settings = await verify_service.get_settings(database, claims.guild_id)
        guild_name, role_name = _web_guild_labels(claims.guild_id, settings)
        if not settings.enabled or not settings.configured or settings.mode != "web":
            return _render_verify_web(
                request,
                session,
                state="error",
                guild_name=guild_name,
                message="このサーバーでは現在 Web 認証を受け付けていません。Discord の認証パネルから最新のリンクを発行してください。",
                status_code=400,
            )
        if settings.version != claims.settings_version:
            return _render_verify_web(
                request,
                session,
                state="error",
                guild_name=guild_name,
                message="認証の設定が変更されたため、このリンクは使えません。Discord の認証パネルからもう一度リンクを発行してください。",
                status_code=400,
            )
        return _render_verify_web(
            request, session, state="confirm", guild_name=guild_name, role_name=role_name, token=token
        )

    @router.post("/verify/{token}", response_class=HTMLResponse)
    async def verify_web_submit(request: Request, token: str, session: Session = Depends(page_session)) -> Response:
        """Web 認証の「認証する」送信（CSRF・本人照合・1 回限りの消費・Bot 側で付与直前の再検証）。"""
        if rate_limited("verify-web", client_ip(request), limit=30, window=60):
            raise HTTPException(
                status_code=429, detail="リクエストが多すぎます。少し待ってからもう一度お試しください。"
            )
        form = await request.form()
        check_csrf(request, session, dict(form))
        database = db(request)
        secret = await _verify_web_secret(request, database)
        claims = await verify_service.validate_web_token(database, token, secret)
        if claims is None:
            return _render_verify_web(
                request,
                session,
                state="error",
                message="この認証リンクは無効か、有効期限が切れています（すでに使われた可能性があります）。Discord の認証パネルからもう一度リンクを発行してください。",
                status_code=400,
            )
        if str(session.user_id) != str(claims.user_id):
            return _render_verify_web(
                request,
                session,
                state="error",
                message="この認証リンクは別の Discord アカウント用です。リンクを発行した本人の Discord アカウントでログインしてください。",
                status_code=403,
            )
        settings = await verify_service.get_settings(database, claims.guild_id)
        guild_name, role_name = _web_guild_labels(claims.guild_id, settings)
        if not settings.enabled or not settings.configured or settings.mode != "web":
            return _render_verify_web(
                request,
                session,
                state="error",
                guild_name=guild_name,
                message="このサーバーでは現在 Web 認証を受け付けていません。Discord の認証パネルから最新のリンクを発行してください。",
                status_code=400,
            )
        if settings.version != claims.settings_version:
            return _render_verify_web(
                request,
                session,
                state="error",
                guild_name=guild_name,
                message="認証の設定が変更されたため、このリンクは使えません。Discord の認証パネルからもう一度リンクを発行してください。",
                status_code=400,
            )
        if not bot_bridge.has_action_runner():
            return _render_verify_web(
                request,
                session,
                state="error",
                guild_name=guild_name,
                message="Bot が起動していないため、いまは認証できません。時間をおいてもう一度お試しください。",
                status_code=503,
            )
        reserved = await verify_service.reserve_web_token(database, token, secret)
        if reserved is None:
            return _render_verify_web(
                request,
                session,
                state="error",
                guild_name=guild_name,
                message="この認証リンクはすでに使われたか、有効期限が切れているか、別の送信を処理中です。少し待ってから、もう一度お試しください。",
                status_code=400,
            )
        try:
            result = await bot_bridge.run_action(
                "verify.web_complete",
                {
                    "guild_id": reserved.guild_id,
                    "user_id": reserved.user_id,
                    "expected_version": reserved.settings_version,
                    "token_hash": reserved.token_hash,
                    "actor_id": session.user_id,
                    "actor_name": session.name,
                },
            )
        except Exception:  # noqa: BLE001 - Bot 側の失敗は画面に理由を出す
            logger.exception("Web 認証の完了処理に失敗しました guild=%s", reserved.guild_id)
            # 失敗したら予約を戻し、リンクがまだ有効なら同じページから再試行できるようにする。
            with suppress(Exception):
                await verify_service.release_web_token(database, token)
            return _render_verify_web(
                request,
                session,
                state="error",
                guild_name=guild_name,
                message="認証の処理で問題が発生しました。時間をおいて、このページからもう一度「認証する」を押してください。",
                status_code=500,
            )
        if result.get("ok"):
            # 認証が通ったときだけ、このトークンの待ちリクエストを消す（予約の確定）。
            with suppress(Exception):
                await verify_service.finalize_web_token(database, token)
            if result.get("status") == "partial":
                return _render_verify_web(
                    request,
                    session,
                    state="partial",
                    guild_name=guild_name,
                    role_name=role_name,
                    message=str(result.get("message") or ""),
                )
            return _render_verify_web(request, session, state="done", guild_name=guild_name, role_name=role_name)
        # 認証できなかったときは予約を戻して、同じリンク（期限内）での再試行を許す。
        with suppress(Exception):
            await verify_service.release_web_token(database, token)
        return _render_verify_web(
            request,
            session,
            state="error",
            guild_name=guild_name,
            message=str(result.get("message") or "認証できませんでした。Discord の認証パネルからやり直してください。"),
        )

    return router
