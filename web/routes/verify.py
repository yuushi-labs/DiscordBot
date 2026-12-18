"""認証パネル（verify）のルート。"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from services import bot_bridge, guild_settings, role_conflicts, role_validation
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
from web.redirects import _redirect
from web.route_helpers import record_module_change

logger = logging.getLogger(__name__)


def create_router(deps: WebDeps) -> APIRouter:
    router = APIRouter()
    page_session = deps.page_session
    guild_access = deps.guild_access
    write_guild_access = deps.write_guild_access
    check_csrf = deps.check_csrf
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
            # 停止したら、停止前に出題した計算問題も無効にする（再開後に古い正解で通さない）。
            await verify_service.clear_guild_challenges(database, guild_id)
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

    return router
