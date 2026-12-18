"""`/setup` の下書き検証（ロール・ログチャンネル・ドライラン・AI 権限・ウェルカム再開）。"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

import discord

from cogs.ui import (
    member_has_permission,
    private_log_channel_problem,
    role_assign_problem,
    welcome_resume_problem,
)
from services import setup_apply
from services import welcome as welcome_service
from services.guild_settings import GuildSettings, get_settings
from services.role_validation import overlap_problem, overlap_problems

from .constants import _AI_KEYS, _ROLE_KEYS

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)


def welcome_enable_problem(interaction: discord.Interaction, settings: welcome_service.WelcomeSettings) -> str | None:
    """ウェルカムを ON に戻してよいか（自動付与ロールの再開は「ロールの管理」と階層が必要）。

    OFF のあいだも自動付与ロールの設定は残る。ON にすると参加者へロールを配るため、
    ロールを管理できない人（または対象ロールより下位の人）が有効化できないようにする。
    実際の可否は反転トランザクション内でも再確認する（`toggle_enabled(allow_role_resume=...)`）。
    """
    if settings.enabled or not settings.auto_role_ids:
        return None
    assert interaction.guild is not None
    return welcome_resume_problem(interaction.guild, settings.auto_role_ids, interaction.user)


def _reference_role_problem(
    guild: discord.Guild,
    role: discord.Role,
    actor: discord.abc.User | discord.Member,
) -> str | None:
    """参照用ロール（admin_role_ids / exempt_role_ids）の検証。

    Bot が付与するわけではないため、危険な権限（administrator など）は許す。
    拒否するのは `@everyone`（全員をモデレーター／免除にする）、外部連携（managed）
    ロール、実行者より上のロール。Web 側（services/role_validation.py）と同じ規則に
    そろえている。
    """
    if role.is_default():
        return "`@everyone` は指定できません（全員が対象になってしまいます）。"
    if role.managed:
        return f"`{role.name}` は外部連携（Bot・連携ロール）で管理されているため指定できません。"
    if (
        isinstance(actor, discord.Member)
        and actor.id != actor.guild.owner_id
        and role.position >= actor.top_role.position
    ):
        return f"`{role.name}` はあなたの最上位ロール（`{actor.top_role.name}`）以上にあるため指定できません。"
    return None


def _log_draft_problem(
    guild: discord.Guild,
    draft: dict[str, Any],
    current: GuildSettings | None = None,
) -> str | None:
    """ログチャンネルの下書きを保存前に検証する（変わったときだけ）。

    チケットの会話ログ・処罰の記録はログチャンネルへ送られる。`@everyone` が閲覧できる
    公開チャンネルを送信先にすると非公開の会話が全員に見えるため、保存を拒否する。
    送信の直前にも `cogs/tickets.py` が同じ判定で再確認する（後から公開に変えられた場合）。
    """
    raw = draft.get("log_channel_id")
    if not raw:
        return None
    try:
        channel_id = int(raw)
    except (TypeError, ValueError):
        return "ログチャンネルの指定が正しくありません。選び直してください。"
    if current is not None and channel_id == current.log_channel_id:
        # 未変更の値は検証しない（旧データが公開でも、他の項目の保存を止めない）。
        return None
    channel = guild.get_channel(channel_id)
    if channel is None:
        return f"ログチャンネル `{channel_id}` が見つかりません。選び直してください。"
    return private_log_channel_problem(channel, guild, guild.me)


def _dry_run_disable_problem(
    guild: discord.Guild,
    actor: discord.abc.User | discord.Member,
    current: GuildSettings,
) -> str | None:
    """ドライラン OFF（隔離を実発動）にする直前の確認（管理者限定 ＋ 隔離ロールの再検証）。

    `quarantine_role_id` を変えないままドライランだけを解除すると、これまでの「変更された値
    だけを検証する」判定を素通りしてしまう。設定済みの隔離ロールを、本番と同じ基準
    （危険な権限・チャンネル上書き・Bot 階層・admin/exempt との重なり）で再検証する。

    検証するのは**保存後に有効になる設定**（`current`＝ロール群の適用後に読み直した設定）で、
    画面の下書きではない。画面を開いている間に隔離ロールが別のロールへ変わり、そのロールが
    削除されていた場合に、古い下書きのロールを検証して解除してしまうのを避ける。
    """
    quarantine_id = current.quarantine_role_id
    if not quarantine_id:
        return None
    if not member_has_permission(actor, "administrator"):
        return "お試し監視（ドライラン）を OFF にして隔離を実発動するには管理者（Administrator）権限が必要です。"
    role = guild.get_role(int(quarantine_id))
    if role is None:
        return f"隔離ロール `{quarantine_id}` が見つかりません。隔離ロールを選び直してください。"
    if reason := role_assign_problem(guild, role, actor=actor, allow_dangerous=False):
        return f"本番（お試し監視 OFF）に切り替える前に隔離ロールを確認してください。\n{role.mention}: {reason}"

    groups = {
        "admin_role_ids": list(current.admin_role_ids),
        "exempt_role_ids": list(current.exempt_role_ids),
        "quarantine_role_id": [int(quarantine_id)],
    }
    if problem := overlap_problem(groups):
        return f"本番（お試し監視 OFF）に切り替える前に隔離ロールの重なりを確認してください。{problem}"
    return None


def _current_role_ids(current: GuildSettings, key: str) -> list[int]:
    """現在値の ID の並び（`quarantine_role_id` は 0/1 件）。"""
    value = getattr(current, key)
    if key == "quarantine_role_id":
        return [int(value)] if value else []
    return [int(item) for item in (value or [])]


def _role_item_problems(
    guild: discord.Guild,
    draft: dict[str, Any],
    actor: discord.abc.User | discord.Member,
    current: GuildSettings,
    *,
    keys: Iterable[str],
) -> dict[str, str]:
    """ロール項目ごとの「保存できない理由」。

    判定するのは**実際に保存する構成**（変更対象は下書き、それ以外は現在値）で、下書き全体では
    ない。画面を開いた後に別の管理者が隔離ロールを変えた場合に、下書きに残る古い隔離ロールとの
    見かけ上の重なりで保存を止めない。個別の検証で保留にした項目の値は現在値に戻してから
    重なりを判定し、実際に保存する構成に重なりがある場合だけ拒否する。

    重なりは組み合わせの問題なので、重なっている項目のうち変更されたものへ理由を寄せる
    （割り当ては `services/role_validation.py` の `overlap_problems()` に任せる）。
    """
    wanted = [key for key in _ROLE_KEYS if key in keys]
    if not wanted:
        return {}

    def candidate(key: str) -> list[int]:
        """保存する値（変更対象なら下書き、それ以外は現在値）。"""
        if key not in keys:
            return _current_role_ids(current, key)
        value = draft.get(key)
        if key == "quarantine_role_id":
            return [int(value)] if value else []
        return [int(item) for item in (value or [])]

    problems: dict[str, str] = {}
    for key in wanted:
        for role_id in candidate(key):
            role = guild.get_role(role_id)
            if role is None:
                problems.setdefault(key, f"`{role_id}`: ロールが見つかりません。")
                continue
            if key == "quarantine_role_id":
                reason = role_assign_problem(guild, role, actor=actor, allow_dangerous=False)
            else:
                reason = _reference_role_problem(guild, role, actor)
            if reason:
                problems.setdefault(key, f"{role.mention}: {reason}")
    # 個別に保留にした項目は「保存しない」ので、その値は現在値に戻してから重なりを見る。
    groups = {key: (_current_role_ids(current, key) if key in problems else candidate(key)) for key in _ROLE_KEYS}
    # 重なりは「実際に保存する構成」で見るので、**個別に保留にした項目は変更として数えない**
    # （保留にした値を変更不能として重なりを寄せると、その項目は保存しないのに他の項目まで
    # 同じまとまりで拒否される）。変わる項目へ理由を寄せ、残りは保存できるようにする。
    for key, reason in overlap_problems(groups, changed=set(wanted) - set(problems)).items():
        problems.setdefault(key, reason)
    return problems


async def _draft_role_groups(
    bot: DiscordBot, guild_id: int, draft: Mapping[str, Any], *, quarantine: int | None
) -> dict[str, list[int]] | None:
    """重なり判定に使うロール構成（**触っていない項目は現在値**、隔離は指定の ID）。

    画面を開いた時点の下書きをそのまま使うと、開いた後に別の管理者が管理者/除外ロールを
    変えた場合に、古い値との見かけ上の重なりで選べなくなる（保存時は未変更の項目に現在値を
    使うため、実際には重ならない）。保存時と同じ基準（`_settings_base`）で「触った項目」を
    決め、触っていない項目は現在の設定を使う。

    設定を読めなかったときは `None` を返す（ここで例外を外へ出すと、defer していない操作では
    interaction の失敗になるだけで、何も表示されない）。
    """
    try:
        current = await get_settings(bot.db, guild_id)
    except Exception:
        logger.exception("ロールの重なり判定に使う設定を読めませんでした guild=%s", guild_id)
        return None
    base = draft.get("_settings_base")
    changed = setup_apply.changed_item_keys(draft, current, base=base if isinstance(base, Mapping) else None)
    groups: dict[str, list[int]] = {"quarantine_role_id": [quarantine] if quarantine else []}
    for key in ("admin_role_ids", "exempt_role_ids"):
        if key in changed:
            groups[key] = [int(item) for item in (draft.get(key) or [])]
        else:
            groups[key] = list(getattr(current, key))
    return groups


def _item_problems(
    guild: discord.Guild,
    draft: dict[str, Any],
    actor: discord.abc.User | discord.Member,
    current: GuildSettings,
    *,
    keys: Iterable[str],
    skipped: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """項目ごとの「保存できない理由」（部分適用で、他の項目を止めない）。

    `skipped` には、この保存で**すでに保存できなかった項目**を渡す（前のまとまりで
    隔離ロールを保存できていなければ、ドライランの解除も止める）。
    """
    problems: dict[str, str] = {}
    wanted = list(keys)
    already = skipped or {}
    if any(key in _ROLE_KEYS for key in wanted):
        problems.update(_role_item_problems(guild, draft, actor, current, keys=wanted))
    if "log_channel_id" in wanted and (problem := _log_draft_problem(guild, draft, current)):
        problems["log_channel_id"] = problem
    if "dry_run" in wanted and current.dry_run and not draft.get("dry_run", True):
        # 解除（オン → オフ）のときだけ、管理者限定と隔離ロールの再検証を行う。
        # ON に戻すのは安全側なので、同じ検証で止めない。
        if "quarantine_role_id" in problems or "quarantine_role_id" in already:
            # 隔離ロールを保存できないままドライランだけ解除すると、隔離を実発動できない。
            problems["dry_run"] = "隔離ロールの設定を保存できないため、お試し監視（ドライラン）は OFF にしていません。"
        elif problem := _dry_run_disable_problem(guild, actor, current):
            problems["dry_run"] = problem
    if any(key in _AI_KEYS for key in wanted) and not member_has_permission(actor, "administrator"):
        for key in wanted:
            if key in _AI_KEYS:
                problems[key] = "AI モデレーションの設定変更は管理者（Administrator）だけが行えます。"
    return problems
