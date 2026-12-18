"""ルートハンドラ間で共有する純粋な補助関数（設定比較・認可判定・監査記録の組み立て）。

Web ダッシュボードの複数のルートモジュール（`web/routes/`）から使う処理をここに集約する。
アプリの状態（DB 接続やセッション）は引数で受け取り、モジュール全局の可変状態を持たない。
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from fastapi.responses import RedirectResponse

from services import (
    bot_bridge,
    dashboard,
    guild_settings,
    role_validation,
)
from services import (
    levels as levels_service,
)
from services import (
    logging as audit_service,
)
from services import (
    starboard as starboard_service,
)
from services import (
    sticky as sticky_service,
)
from services.database import Database
from services.settings_validation import (
    require_float as _require_float,
)
from services.settings_validation import (
    require_id as _require_int,
)
from services.settings_validation import (
    require_id_list as _require_int_list,
)
from web.auth import Session
from web.helpers import _to_int
from web.redirects import _redirect

logger = logging.getLogger(__name__)


def settings_snapshot(settings: guild_settings.GuildSettings) -> dict[str, Any]:
    """監査ログに残す設定値（秘密情報は含まない）。"""
    return {
        "preset": settings.preset,
        "dry_run": settings.dry_run,
        "log_channel_id": settings.log_channel_id,
        "admin_role_ids": settings.admin_role_ids,
        "exempt_role_ids": settings.exempt_role_ids,
        "quarantine_role_id": settings.quarantine_role_id,
        "overrides": settings.overrides,
        "ephemeral_public_commands": settings.ephemeral_public_commands,
        "ai_moderation_enabled": settings.ai_moderation_enabled,
        "ai_dry_run": settings.ai_dry_run,
        "ai_excluded_channel_ids": settings.ai_excluded_channel_ids,
        "ai_gray_threshold": settings.ai_gray_threshold,
        "ai_out_threshold": settings.ai_out_threshold,
        "ai_gray_heat": settings.ai_gray_heat,
        "ai_out_heat": settings.ai_out_heat,
        "ai_out_action": settings.ai_out_action,
        "ai_min_confidence": settings.ai_min_confidence,
    }


AI_FORM_KEYS = (
    "ai_moderation_enabled",
    "ai_dry_run",
    "ai_excluded_channel_ids",
    "ai_gray_threshold",
    "ai_out_threshold",
    "ai_gray_heat",
    "ai_out_heat",
    "ai_out_action",
    "ai_min_confidence",
)


def ai_settings_changed(current: guild_settings.GuildSettings, payload: dict[str, Any]) -> bool:
    """AI 設定（外部送信・自動処置）が実際に変わるか（変わらない送信で権限を要求しない）。"""
    for key in AI_FORM_KEYS:
        if key not in payload:
            continue
        incoming = payload.get(key)
        if key in {"ai_moderation_enabled", "ai_dry_run"}:
            if role_validation.flag_enabled(incoming) != getattr(current, key):
                return True
            continue
        if key == "ai_excluded_channel_ids":
            if _require_int_list(incoming, field_name="AI 除外チャンネル") != list(current.ai_excluded_channel_ids):
                return True
            continue
        if key == "ai_out_action":
            # 空文字は「変更」として扱う（不正値は保存時に 400。認可判定を飛ばさない）。
            if str(incoming).strip() != current.ai_out_action:
                return True
            continue
        if str(incoming).strip() == "":
            continue
        if key in {"ai_gray_threshold", "ai_out_threshold"}:
            if _require_int(incoming, field_name="AI しきい値") != getattr(current, key):
                return True
            continue
        if _require_float(incoming, field_name="AI の数値") != getattr(current, key):
            return True
    return False


def ai_changes_from_base(form: Any, payload: dict[str, Any]) -> set[str]:
    """フォームに埋めた表示時の値（`ai_base_*`）と比べ、利用者が実際に変えた AI 項目を返す。

    表示後に別の管理者が `/ai` で変えた値を、未編集のフォーム送信で戻さないため。
    """
    changed: set[str] = set()
    for key in AI_FORM_KEYS:
        base = form.get(f"ai_base_{key}")
        if base is None:
            changed.add(key)
            continue
        incoming = payload.get(key)
        if key in {"ai_moderation_enabled", "ai_dry_run"}:
            if role_validation.flag_enabled(incoming) != role_validation.flag_enabled(base):
                changed.add(key)
        elif key == "ai_excluded_channel_ids":
            if sorted(_require_int_list(incoming, field_name="AI 除外チャンネル")) != sorted(
                _require_int_list(base, field_name="AI 除外チャンネル")
            ):
                changed.add(key)
        elif key in {"ai_gray_threshold", "ai_out_threshold", "ai_out_action"}:
            if str(incoming).strip() != str(base).strip():
                changed.add(key)
        else:
            try:
                # フォームの値は `Any | None`。数値にできない値は下の `except` で「変更あり」にする。
                if float(incoming) != float(base):  # type: ignore[arg-type]
                    changed.add(key)
            except (TypeError, ValueError, OverflowError):
                changed.add(key)
    return changed


def role_settings_changed(current: guild_settings.GuildSettings, payload: dict[str, Any]) -> bool:
    """ロール系の値が実際に変わるか（変わらないフォーム送信で権限を要求しない）。"""
    for key in ("admin_role_ids", "exempt_role_ids"):
        # 複数選択は画面の並び順で送られるため、順序だけの違いは変更とみなさない。
        if key in payload and not role_validation.ids_equal(
            _require_int_list(payload.get(key), field_name="ロール"), getattr(current, key)
        ):
            return True
    return bool(
        "quarantine_role_id" in payload
        and _require_int(payload.get("quarantine_role_id"), field_name="隔離ロール") != current.quarantine_role_id
    )


def quarantine_changed(current: guild_settings.GuildSettings, payload: dict[str, Any]) -> bool:
    """隔離ロール（実際に対象者へ付与する）が変わるか。"""
    return (
        "quarantine_role_id" in payload
        and _require_int(payload.get("quarantine_role_id"), field_name="隔離ロール") != current.quarantine_role_id
    )


def audit_context(session: Session, ip: str | None = None) -> dict[str, Any]:
    detail: dict[str, Any] = {"actor_id": session.user_id, "dev": session.dev}
    if ip:
        detail["ip"] = ip
    return detail


ADMIN_ONLY_ERROR = "この設定の変更は管理者（Administrator）だけが行えます（Discord のコマンドと同じ権限です）。"


def can_edit_feature(guild: dict[str, Any], session: Session) -> bool:
    return role_validation.can_assign_role_hierarchy(guild, dev=session.dev)


def admin_only_redirect(guild_id: int, page: str) -> RedirectResponse:
    return _redirect(f"/guilds/{guild_id}/{page}?error={quote(ADMIN_ONLY_ERROR)}")


def can_manage_server(guild: dict[str, Any], session: Session) -> bool:
    """サーバー全体の設定（抽選・定期アナウンス）を変えてよいか（`manage_guild` か管理者）。"""
    return role_validation.can_manage_guild(guild, dev=session.dev)


def can_moderate_tags(guild: dict[str, Any], session: Session) -> bool:
    """他人のタグの上書き・削除をしてよいか（Bot の `/tag` と同じ「メッセージの管理」）。"""
    return role_validation.can_manage_messages(guild, dev=session.dev)


async def run_bot_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Bot 側の操作を呼ぶ（Bot 未起動・想定外の失敗も画面用の理由にする）。"""
    try:
        return await bot_bridge.run_action(action, payload)
    except bot_bridge.BotUnavailable:
        return {
            "ok": False,
            "reason": "Bot が起動していないため実行できません（`python main.py` で起動してください）。",
        }
    except Exception:  # noqa: BLE001 - 予期しない失敗は画面に定型文で返す
        logger.exception("Web から Bot の操作を実行できませんでした action=%s", action)
        return {"ok": False, "reason": "実行できませんでした。時間をおいて、もう一度やり直してください。"}


def announce_when_from_form(form: Any) -> str:
    """画面の「毎日／毎週・曜日・時刻」から `when` 文字列を組み立てる。

    `when` を直接入力できる欄（テスト・上級者向け）があればそれを優先する。
    """
    raw = str(form.get("when") or "").strip()
    if raw:
        return raw
    kind = str(form.get("schedule_kind") or "daily").strip()
    clock = str(form.get("time") or "").strip()
    if kind == "weekly":
        return f"weekly {str(form.get('weekday') or 'mon').strip()} {clock}"
    return f"daily {clock}"


async def check_channel_live(action: str, guild_id: int, channel_id: int) -> tuple[bool, str | None]:
    """Bot が動いていれば Discord から取り直してチャンネルを検証する。

    戻り値は `(確認できたか, 使えない理由)`。Bot 未起動・Cog 無しのときは
    `(False, None)` を返し、呼び出し側がスナップショットでの検証に切り替える。
    スナップショットは最大 20 秒古いため、保存の直前に現在の状態で確かめる。
    """
    if not bot_bridge.has_action_runner():
        return False, None
    try:
        result = await bot_bridge.run_action(action, {"guild_id": guild_id, "channel_id": channel_id})
    except Exception:  # noqa: BLE001 - 確認できなければスナップショットで検証する
        logger.exception("Bot にチャンネルの確認を依頼できませんでした action=%s guild=%s", action, guild_id)
        return False, None
    if not result.get("checked"):
        return False, None
    problem = result.get("problem")
    return True, str(problem) if problem else None


async def sync_sticky(guild_id: int, *, channel_id: int | None = None) -> str | None:
    """Web で変えた固定メッセージを Bot 側で貼り直す（理由があれば返す）。"""
    if not bot_bridge.has_action_runner():
        return None
    try:
        result = await bot_bridge.run_action("sticky.sync", {"guild_id": guild_id, "channel_id": channel_id})
    except Exception:  # noqa: BLE001 - 貼り直しの失敗で保存結果を変えない
        logger.exception("固定メッセージの貼り直しを依頼できませんでした guild=%s", guild_id)
        return None
    if result.get("ok"):
        return None
    return str(result.get("reason") or "貼り直しを予約できませんでした。")


async def touch_config(database: Database, module: str, guild_id: int, session: Session) -> None:
    """設定以外の管理操作（報酬・許可・登録）の更新者を残す（失敗しても保存は成功扱い）。"""
    try:
        if module == "levels":
            await levels_service.touch_config(database, guild_id, updated_by=_to_int(session.user_id))
        elif module == "starboard":
            await starboard_service.touch_config(database, guild_id, updated_by=_to_int(session.user_id))
        elif module == "sticky":
            await sticky_service.touch_config(database, guild_id, updated_by=_to_int(session.user_id))
    except Exception:  # noqa: BLE001 - 更新者の記録失敗で保存結果を変えない
        logger.exception("設定の更新者を記録できませんでした module=%s guild=%s", module, guild_id)


async def record_module_change(
    database: Database,
    guild_id: int,
    session: Session,
    *,
    action: str,
    changes: list[str],
    event_type: str = "settings_update",
    summary: str | None = None,
    target_id: int | None = None,
    audit_event: bool = True,
    audit_changes: list[str] | None = None,
    dashboard_log: bool = True,
) -> None:
    """設定変更を Web の監査ログと詳細監査ログ（コマンドと同じ event_type）の両方に残す。

    詳細監査ログはギルドが ON にしているときだけ書かれる（`/logging` と同じ条件）。
    記録の失敗で保存結果を変えない（保存はすでに確定している）。
    """
    detail: dict[str, Any] = {**audit_context(session), "changes": changes}
    if summary:
        detail["summary"] = summary
    if dashboard_log:
        try:
            await dashboard.record(
                database,
                guild_id=guild_id,
                actor=session.name,
                action=action,
                detail=detail,
                actor_id=session.user_id,
                dev=session.dev,
            )
        except Exception:  # noqa: BLE001 - 監査記録の失敗で保存を失敗にしない
            logger.exception("Web の監査ログを記録できませんでした action=%s guild=%s", action, guild_id)
    if not audit_event or audit_changes == []:
        return
    try:
        config = await audit_service.get_config(database, guild_id)
        if not config.enabled:
            return
        event_detail: dict[str, Any] = {"changes": audit_changes if audit_changes is not None else changes}
        if summary:
            event_detail["summary"] = summary
        await audit_service.record_event(
            database,
            config,
            audit_service.LogEvent(
                event_type=event_type,
                actor_id=_to_int(session.user_id),
                actor_name=session.name,
                target_id=target_id,
                detail=event_detail,
            ),
        )
    except Exception:  # noqa: BLE001 - 監査記録の失敗で保存を失敗にしない
        logger.exception("詳細監査ログを記録できませんでした action=%s guild=%s", action, guild_id)
