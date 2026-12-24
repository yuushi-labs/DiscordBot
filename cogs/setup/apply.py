"""`/setup` の Discord API 適用アダプター（変わった項目だけの保存と部分適用）。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import member_has_permission
from services import setup_apply
from services.guild_settings import GuildSettings, get_settings, update_settings

from .constants import _ROLE_KEYS, _changed_item_keys, _value_saved
from .sessions import _ai_changes
from .validation import _item_problems

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

# 変わると Discord AutoMod 同期の内容（有効/無効・除外・通知先）に影響するギルド設定。
_AUTOMOD_SYNC_KEYS = ("dry_run", "log_channel_id", "admin_role_ids", "exempt_role_ids")


async def _autosync_automod_if_needed(
    bot: DiscordBot,
    guild: discord.Guild,
    *,
    before: GuildSettings,
    after: GuildSettings,
) -> None:
    """全体ドライラン・ログ・管理者/除外ロールが変わったら、NGワードの AutoMod 同期も合わせる。

    自動同期が OFF のギルドでは何もしない（`automod_autosync_after_change` が判定する）。
    同期の失敗で `/setup` の保存結果は変えない。
    """
    if not any(getattr(before, key) != getattr(after, key) for key in _AUTOMOD_SYNC_KEYS):
        return
    get_cog = getattr(bot, "get_cog", None)
    anti_raid = get_cog("AntiRaid") if callable(get_cog) else None
    if anti_raid is None:
        return
    try:
        await anti_raid.automod_autosync_after_change(guild)
    except Exception:
        logger.exception("Discord AutoMod の自動同期に失敗しました guild=%s", getattr(guild, "id", None))


async def _apply_draft(
    bot: DiscordBot,
    guild_id: int,
    draft: dict[str, Any],
    *,
    actor_is_admin: bool = False,
    current: GuildSettings | None = None,
) -> GuildSettings:
    """下書きのうち、現在の設定から変わった項目だけを保存する。

    下書きに含まれる未変更の値で最新設定を上書きしない（他の操作の変更を守る）。
    `current` は呼び出し側が検証に使った基準を渡す（未指定なら読み直す）。検証した値と
    保存の基準をそろえ、検証の後・保存の前に別の保存が入っても、未検証の値を書き戻さない。
    `actor_is_admin` はドライラン解除の認可（実行者の管理者確認）を保存層へ伝える。
    """
    if current is None:
        current = await get_settings(bot.db, guild_id)
    changes: dict[str, Any] = {}
    if "preset" in draft and draft["preset"] and draft["preset"] != current.preset:
        changes["preset"] = draft["preset"]
    if "dry_run" in draft and bool(draft["dry_run"]) != current.dry_run:
        changes["dry_run"] = bool(draft["dry_run"])
    if (
        "ephemeral_public_commands" in draft
        and bool(draft["ephemeral_public_commands"]) != current.ephemeral_public_commands
    ):
        changes["ephemeral_public_commands"] = bool(draft["ephemeral_public_commands"])
    if "log_channel_id" in draft and draft["log_channel_id"] != current.log_channel_id:
        changes["log_channel_id"] = draft["log_channel_id"]
    if "admin_role_ids" in draft and list(draft["admin_role_ids"] or []) != current.admin_role_ids:
        changes["admin_role_ids"] = list(draft["admin_role_ids"] or [])
    if "exempt_role_ids" in draft and list(draft["exempt_role_ids"] or []) != current.exempt_role_ids:
        changes["exempt_role_ids"] = list(draft["exempt_role_ids"] or [])
    if "quarantine_role_id" in draft and draft["quarantine_role_id"] != current.quarantine_role_id:
        changes["quarantine_role_id"] = draft["quarantine_role_id"]
    for key, value in _ai_changes(draft, current).items():
        changes[key] = bool(value) if key in {"ai_moderation_enabled", "ai_dry_run"} else value
    if not changes:
        return current
    roles_changed = bool(set(changes) & set(_ROLE_KEYS))
    return await update_settings(
        bot.db,
        guild_id,
        dry_run_disable_authorized=actor_is_admin,
        # この経路は呼び出し前に Bot のライブ状態（ギルドのロール）で検証済み。ただし
        # 保存トランザクション内で、**検証した隔離 ID と管理者/除外ロールの構成**が保存対象と
        # 一致するかを比べ、違っていれば再検証する（検証の後に構成が変わったら解除しない）。
        # 同じ保存でロールを変える場合は、検証した構成が保存後の構成と違うため、
        # 保存後の値でトランザクション内の再検証に任せる。
        dry_run_disable_validated_roles=(
            None
            if roles_changed
            else (
                current.quarantine_role_id,
                list(current.admin_role_ids),
                list(current.exempt_role_ids),
            )
        ),
        # 検証した基準のログチャンネル（検証後に別の保存が直していれば上書きしない）。
        log_channel_checked_against=current.log_channel_id,
        # ドライラン ON のまま隔離ロールを設定する保存は、トランザクション内でドライランが
        # OFF に変わっていたら隔離ロールを書かない（別の保存が実処置を有効にしたあとに、
        # 解除の認可・再検証を経ていない値を有効にしない）。
        quarantine_requires_dry_run=("quarantine_role_id" in changes and current.dry_run and "dry_run" not in changes),
        **changes,
    )


async def _save_draft_partially(
    bot: DiscordBot,
    guild: discord.Guild,
    draft: dict[str, Any],
    *,
    actor: discord.abc.User | discord.Member,
    baseline: GuildSettings | None = None,
    base: Mapping[str, Any] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """下書きを「適用できる分だけ」保存し、`(保存した項目, できなかった項目と理由)` を返す。

    項目のまとまりごとに 1 トランザクションで保存する（ロール群 → ログ → 基本設定 → AI）。
    1 つのまとまりが失敗しても他は保存し、理由は呼び出し側が項目ごとに残す。
    読み直しや保存が予期しない例外になっても、**先に確定したまとまりの結果は失わない**
    （そのまとまりだけを「できなかった項目」にして次へ進む）。
    既存の `_apply_draft`（変わった項目だけを保存する冪等性・同時更新を上書きしない）を
    そのまま使い、保存できない項目は下書きから除いて渡す。

    **書き込みの対象は開始時に 1 回だけ決める**（`base`＝画面を開いた時点の値。無ければ
    `baseline`＝呼び出し時に読んだ設定）。まとまりごとの読み直しは検証と同時更新の検出に
    だけ使い、読み直しで増えた差分を「触った項目」として書き戻さない（開いている間の
    別の管理者の変更を巻き戻さない）。
    """
    applied: list[str] = []
    skipped: dict[str, str] = {}
    actor_is_admin = member_has_permission(actor, "administrator")
    if baseline is None:
        baseline = await get_settings(bot.db, guild.id)
    dirty = _changed_item_keys(draft, baseline, base=base)
    # ドライランを OFF → ON にする保存は、**先に `dry_run` を確定**させる（新しい隔離ロール
    # だけが先に保存され、基本設定の保存に失敗して「実処置が動く状態」が残るのを防ぐ）。
    dry_run_first = bool(draft.get("dry_run", baseline.dry_run)) and not baseline.dry_run
    for present in setup_apply.save_groups(dirty, dry_run_first=dry_run_first):
        if dry_run_first and "dry_run" in skipped and any(key in _ROLE_KEYS for key in present):
            # 試験運用への切り替えを確定できなかったので、隔離ロール（と他のロール）は変えない。
            for key in present:
                skipped.setdefault(
                    key,
                    "お試し監視（ドライラン）への切り替えを保存できなかったため、この項目は保存していません。",
                )
            continue
        try:
            # 検証と、保存の直前に別の保存が入っていないかの確認のため読み直す。
            current = await get_settings(bot.db, guild.id)
            problems = _item_problems(guild, draft, actor, current, keys=present, skipped=skipped)
            skipped.update({key: problems[key] for key in present if key in problems})
            subset = {key: draft[key] for key in present if key not in problems}
            if not subset:
                continue
            saved = await _apply_draft(bot, guild.id, subset, actor_is_admin=actor_is_admin, current=current)
        except ValueError as error:
            # サービス層の検査（重なり・しきい値・同時更新など）に合わせて、このまとまりだけ諦める。
            for key in present:
                skipped.setdefault(key, str(error))
            continue
        except Exception:
            # 読み直しや保存の予期しない失敗で、**先に確定したまとまりの結果を失わない**。
            # このまとまりだけを「できなかった項目」にし、次のまとまりへ進む。
            logger.exception("セットアップのまとまりを保存できませんでした guild=%s keys=%s", guild.id, present)
            for key in present:
                skipped.setdefault(
                    key,
                    "設定を読み直せなかったため、この項目は保存していません。時間をおいて、もう一度お試しください。",
                )
            continue
        for key in subset:
            # 同時更新の検出などでサービスが書き込みを見送った場合（例外は出ない）も、
            # 「保存した」と偽らない。
            if _value_saved(saved, key, draft[key]):
                applied.append(key)
            else:
                skipped[key] = (
                    "ほかの操作で設定が変わったため保存しませんでした。画面を読み直して、もう一度お試しください。"
                )
        await _autosync_automod_if_needed(bot, guild, before=current, after=saved)
    return applied, skipped
