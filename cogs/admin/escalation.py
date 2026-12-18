"""警告の累積オート処置（`/warn` のあとに 1 ルールだけ発動する）。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

import aiohttp
import discord

from cogs.ui import display_reason, fetch_private_log_channel, warning_embed
from services import guild_settings, moderation, warn_escalation
from services import logging as audit_service
from services.guild_settings import get_settings

from .base import AdminBase
from .records import _complete_mandatory, _record_punishment, _settle_quietly
from .validation import escalation_bot_permission_problem, escalation_target_problem

logger = logging.getLogger(__name__)


class WarnEscalationMixin(AdminBase):
    """警告の累積ルールの発動（確保・再検証・処置・記録・通知）。"""

    async def _apply_warn_escalation(self, guild: discord.Guild, member: discord.Member) -> str | None:
        """警告の記録後に累積ルールを **1 つだけ** 発動する。

        警告の記録そのものは壊さない（確認・処置のどこで失敗しても `None` を返し、
        警告は残る）。戻り値は応答 Embed に添える 1 行。
        """
        try:
            settings = await get_settings(self.bot.db, guild.id)
            escalation = await warn_escalation.plan(self.bot.db, guild.id, member.id)
        except Exception:
            logger.exception("警告の累積ルールを確認できませんでした guild=%s", guild.id)
            return "自動処置のルールを確認できませんでした（警告は記録済みです。時間をおいて、もう一度お試しください）"
        if escalation is None:
            return None
        rule = escalation.rule
        if settings.dry_run:
            # 予行演習: 本物の処置はせず、発動の権利も確保しない（ドライランを外したあとの
            # 次の警告で発動させる）。予定は応答と監査ログに残す。
            await self._audit_escalation(
                guild.id,
                member,
                escalation=escalation,
                status="dry_run",
                reason="ギルドがドライラン中のため、実際の処置は行いません。",
            )
            return f"ドライラン中のため自動処置は行いません（予定: {rule.label}）"
        # ルールを選んでから処置するまでの間に、ルールの OFF・変更・削除やドライランの
        # 有効化が入り得る。確保（`claim()`）はルールを読み直して一致するときだけ通り、
        # 処置の直前にもドライランと対象の状態を読み直す（古い判定で処置しない）。
        try:
            firing_id = await warn_escalation.claim(
                self.bot.db, escalation, user_id=member.id, expected_revision=rule.revision
            )
        except Exception:
            logger.exception("警告の自動処置を確保できませんでした guild=%s user=%s", guild.id, member.id)
            return "自動処置を開始できませんでした（警告は記録済みです。時間をおいて、もう一度お試しください）"
        if firing_id is None:
            # 同じ段階はすでに発動済み・やり直しの上限・ルールが変わった（同時の警告で
            # 先に確保された場合も含む）。
            return None
        # ここから先は確保済み。結果を必ず `finish()` で残す（例外・キャンセルでも
        # `claimed` のまま放置しない）。ドライランへの切替・ルールの OFF/変更だけで中止した
        # ときは Discord に何も要求していないので、`abandon()` で確保を取り消す（発動の記録も
        # 試行枠も残さず、次の警告でやり直せる）。
        status = warn_escalation.STATUS_FAILED
        reason_text = ""
        finished = False
        # Discord の処置 API を呼んだか。呼んだあとの応答喪失・例外・キャンセルは、処置が
        # 実際に適用されたか分からないので `failed`（自動再試行）ではなく `uncertain` にする。
        action_started = False
        # 処置後の必須の記録（発動 `applied` の確定 → 処罰ログ）のタスク。キャンセルされた
        # ときはこのタスクの完了を待つ（未完了分をここで確実に済ませる）。
        finalize: asyncio.Task[str] | None = None
        try:
            # 確保の直後にもう一度読む（確保の前にドライランが有効化された場合に備える）。
            settings = await get_settings(self.bot.db, guild.id)
            reason_text = rule.reason or f"警告の累積（{escalation.warn_count} 回）"
            if settings.dry_run:
                # 選んだあとにドライランへ切り替わった。処置はせず、確保を取り消しておく
                # （次の警告でやり直せる）。
                finished = True
                kept = await self._abandon_escalation(
                    guild,
                    member,
                    escalation,
                    firing_id,
                    status="dry_run",
                    reason="確認中にドライランへ切り替わったため、処置を行いませんでした。",
                )
                note = "" if kept else "（発動の記録を取り消せませんでした）"
                return f"ドライランに切り替わったため、自動処置を見送りました（予定: {rule.label}）{note}"
            # 対象を最新の状態で取り直し、設定・ルール・保護も確かめる（警告の確認から処置までの
            # 間にロールが付いた・設定が変わった場合に、古い判定で処置しない）。
            line, target = await self._checked_escalation_target(guild, member, escalation, firing_id, rule)
            if line is not None:
                finished = True
                return line
            assert target is not None
            # キック・BAN はサーバーから外れると DM を送れなくなるため、処置の**前**に知らせる。
            # タイムアウトは（すでに長いタイムアウト中なら処置しないので）成功したあとに知らせる。
            pre_notice = rule.action in (moderation.ACTION_KICK, moderation.ACTION_BAN)
            # 予告 DM は best-effort。送れなくても処置は続け、送れなかったことを応答に添える。
            notice_note = ""
            if pre_notice:
                if not await self._notify_escalation_target(
                    guild, target, rule=rule, escalation=escalation, reason_text=reason_text, upcoming=True
                ):
                    notice_note = "（本人への予告 DM を送れませんでした）"
                # 予告 DM を待つ間に、ドライラン・ルール・対象の保護（除外ロール等）が変わり得る。
                # 処置 API の直前にもう一度、最新の状態で確かめ直す。
                line, target = await self._checked_escalation_target(guild, member, escalation, firing_id, rule)
                if line is not None:
                    finished = True
                    return line + notice_note
                assert target is not None
            action_started = True
            action_status, failure = await self._run_escalation_action(
                guild, target, rule=rule, reason_text=reason_text
            )
            if action_status is not None:
                status = action_status
                finished = True
                saved = await self._finish_escalation(
                    guild,
                    member,
                    escalation,
                    firing_id,
                    status=status,
                    reason=failure,
                    reason_text=reason_text,
                )
                note = "" if saved else "（発動の記録を保存できませんでした）"
                if status == warn_escalation.STATUS_UNCERTAIN:
                    # 処置に使った理由（ルールの理由、空ならフォールバック）も応答に出す
                    # （発動記録・監査ログ・ログチャンネルの Embed と同じ理由で照合できるように）。
                    return (
                        f"自動処置の結果が不明です: {failure}"
                        f"（予定: {rule.label}。理由: {reason_text}。"
                        f"Discord で実際に行われたか確認してください）{note}{notice_note}"
                    )
                if status == warn_escalation.STATUS_SKIPPED:
                    return f"自動処置は見送りました: {failure}（予定: {rule.label}）{note}{notice_note}"
                return f"自動処置に失敗しました: {failure}（予定: {rule.label}）{note}{notice_note}"
            status = warn_escalation.STATUS_APPLIED
            # 処置を履歴に残す（`/history`・BAN の前提確認にも使う）。実行者はいない（自動）。
            # 履歴の記録に失敗しても処置は取り消せないので、記録できなかったことを応答に残す。
            recorded = await _record_punishment(
                self.bot,
                guild_id=guild.id,
                user_id=target.id,
                moderator_id=None,
                action=rule.action,
                reason=reason_text,
                expires_at=moderation.expiry_after(rule.duration_seconds)
                if rule.action == moderation.ACTION_TIMEOUT
                else None,
            )
            note = "" if recorded else "（処置の履歴に記録できませんでした）"
            # 発動の結果（`applied`）の確定と必須の処罰ログは、1 つのタスクで**確定 → 処罰ログ**
            # の順に 1 回だけ行う（`_finalize_applied()`）。この 2 つは「処置をした」ことの必須の
            # 記録なので、`finished` は両方が済んでから立てる。`await` の途中でキャンセルされても
            # `_complete_mandatory()` が処理を最後まで走らせてから中断を伝えるので、確定だけ済んで
            # `claimed` のまま残る・`applied` なのに処罰ログが欠ける、のどちらも起きない
            # （二重の確定は `finish()` が `claimed` の行だけを更新することで、二重のログは
            # この処理を 1 回しか呼ばないことで防ぐ）。詳細監査ログは任意の後続処理としてあとに回す。
            finalize = asyncio.create_task(
                self._finalize_applied(
                    guild,
                    escalation,
                    firing_id,
                    target_id=target.id,
                    action=rule.action,
                    moderator_id=guild.me.id if guild.me else 0,
                    reason=reason_text + ("（履歴の記録に失敗）" if not recorded else ""),
                    reason_text=reason_text,
                )
            )
            # 終了処理で完了を待てるよう保持する（終わったら外す）。
            self._finalize_tasks.add(finalize)
            finalize.add_done_callback(self._finalize_tasks.discard)
            note += await _complete_mandatory(finalize)
            # ここまでで発動 `applied` と処罰ログは残り終えている。以後のキャンセル（詳細監査ログ・
            # 処置後 DM）は必須の記録を巻き込まない。
            finished = True
            # 詳細監査ログ（と結果不明の通知。`applied` なので通知は出ない）は、必須の処罰ログの
            # あとに回す（ここでのキャンセルは処罰ログを巻き込まない）。
            await self._announce_escalation(
                guild,
                member,
                escalation=escalation,
                status=status,
                reason=reason_text + ("（履歴の記録に失敗）" if not recorded else ""),
                reason_text=reason_text,
            )
            if not pre_notice:
                # タイムアウトは処置できたあとに本人へ知らせる（より長いタイムアウト中で処置を
                # しなかったときに、予告だけが本人に残らないように）。処置と記録と処罰ログが
                # 済んでから送るので、DM の失敗・キャンセルで記録が消えない。
                if not await self._notify_escalation_target(
                    guild, target, rule=rule, escalation=escalation, reason_text=reason_text
                ):
                    note += "（本人への DM を送れませんでした）"
            else:
                note += notice_note
            return f"自動処置を実行しました: 警告 {escalation.warn_count} 回 → {rule.action_text}{note}"
        except asyncio.CancelledError:
            # 処置の途中で中断された（タスクのキャンセル・シャットダウン）。Discord に処置が
            # 届いている可能性があるなら「結果不明」として残し、次の警告で二重に処置しない。
            # 処置を呼ぶ前に止まったなら飛んでいないので「失敗」（やり直し対象）にする。
            if not finished:
                finished = True
                if finalize is not None:
                    # 必須の記録（確定・処罰ログ）の処理中だった。そのタスクの完了を待つ
                    # （`_complete_mandatory()` が中断を後回しにしているので二重には走らず、
                    # キャンセルが繰り返し届いても内側が終わるまで待機を続ける）。
                    with contextlib.suppress(asyncio.CancelledError):
                        await _complete_mandatory(finalize)
                else:
                    await _settle_quietly(
                        self._finish_escalation(
                            guild,
                            member,
                            escalation,
                            firing_id,
                            status=warn_escalation.STATUS_UNCERTAIN
                            if action_started
                            else warn_escalation.STATUS_FAILED,
                            reason="処置の実行中に処理が中断されました（結果不明）。Discord で確認してください。"
                            if action_started
                            else "処置を行う前に処理が中断されました。",
                            reason_text=reason_text,
                        ),
                        action="発動の記録の補完",
                    )
            raise
        except Exception:
            logger.exception("警告の自動処置の途中で失敗しました guild=%s user=%s", guild.id, member.id)
            note = ""
            if not finished:
                finished = True
                saved = await self._finish_escalation(
                    guild,
                    member,
                    escalation,
                    firing_id,
                    status=warn_escalation.STATUS_UNCERTAIN if action_started else warn_escalation.STATUS_FAILED,
                    reason="処置の実行中にエラーが発生しました（結果不明）。Discord で確認してください。"
                    if action_started
                    else "処置を行う前にエラーが発生しました（処置は行っていません）。",
                    reason_text=reason_text,
                )
                note = "" if saved else "（発動の記録を保存できませんでした）"
            # 結果が不明なとき（処置 API を呼んだあと）は、処置に使った理由も応答に添える。
            reason_note = f"理由: {reason_text}。" if action_started and reason_text else ""
            return (
                f"自動処置の実行中にエラーが発生しました（{reason_note}結果は `/history` で確認してください）。{note}"
            )
        finally:
            if not finished:
                # 想定外の経路（キャンセル等）でも `claimed` を残さない。
                finished = True
                await _settle_quietly(
                    self._finish_escalation(
                        guild,
                        member,
                        escalation,
                        firing_id,
                        status=warn_escalation.STATUS_UNCERTAIN if action_started else warn_escalation.STATUS_FAILED,
                        reason=reason_text
                        if not action_started
                        else "結果不明（処理が中断されました）。Discord で確認してください。",
                        reason_text=reason_text,
                    ),
                    action="発動の記録の補完",
                )

    async def _finalize_applied(
        self,
        guild: discord.Guild,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        target_id: int,
        action: str,
        moderator_id: int,
        reason: str,
        reason_text: str = "",
    ) -> str:
        """処置をしたあとの必須の記録（発動 `applied` の確定 → 処罰ログ）を 1 回だけ済ませる。

        戻り値は応答に添える一言（保存できなかったときだけ中身が入る）。
        呼び出し側はこのメソッドをタスクに載せ、`_complete_mandatory()` でキャンセルから守る
        （外部からのキャンセルでは途中で止まらない）。確定は `finish()` が `claimed` の行だけを
        更新するので何度呼ばれても二重にならず、処罰ログはこの処理を 1 回しか呼ばないことで
        二重送信を防ぐ（キャンセル時の補完でもここを呼び直さない）。
        """
        saved = await self._commit_escalation(
            escalation,
            firing_id,
            status=warn_escalation.STATUS_APPLIED,
            reason=reason,
            reason_text=reason_text,
        )
        # 処罰ログは「処置をした」ことの必須の記録。任意の後続処理（詳細監査ログ・処置後 DM）
        # より**先**に、確定の直後に残す。
        await self._log_punishment(
            guild,
            action,
            target_id,
            moderator_id,
            f"警告の累積による自動処置: {reason_text}",
        )
        return "" if saved else "（発動の記録も保存できませんでした）"

    async def _commit_escalation(
        self,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> bool:
        """確保した発動の結果**だけ**を確定する（何度呼ばれても `claimed` の行だけが変わる）。

        `reason_text` は処置に使った理由（ルールの理由、空ならフォールバック）。
        発動記録・詳細監査ログ・ログチャンネルの Embed で同じ理由を出すために渡す。
        戻り値は結果を保存できたか（保存に失敗しても呼び出し側は続ける）。

        状態の確定（`applied` を二重に数えない・やり直さない）は処置の記録の要なので、
        監査ログや通知のような任意の後続処理（`_announce_escalation()`）とは分けて、
        キャンセルされ得る `await` を挟まずに先へ済ませられるようにする。
        """
        try:
            # 結果不明は、処置に使った理由と「何が分からないか」を両方残す（照合できるように）。
            record_reason = (
                f"{reason_text} / {reason}" if status == warn_escalation.STATUS_UNCERTAIN and reason_text else reason
            )
            return await warn_escalation.finish(
                self.bot.db, firing_id, status=status, reason=record_reason, rule_id=escalation.rule.id
            )
        except Exception:
            logger.exception("警告の自動処置の結果を記録できませんでした firing=%s", firing_id)
            return False

    async def _announce_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        escalation: warn_escalation.Escalation,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> None:
        """発動の結果を詳細監査ログに書き、結果不明（`uncertain`）ならログチャンネルにも出す。

        どちらも任意の後続処理（失敗しても処置の結果は変えない）。キャンセルされ得る `await`
        なので、必須の記録（発動の確定・処罰ログ）が済んでから呼ぶ。
        """
        await self._audit_escalation(
            guild.id, member, escalation=escalation, status=status, reason=reason, reason_text=reason_text
        )
        if status == warn_escalation.STATUS_UNCERTAIN:
            await self._notify_uncertain_escalation(
                guild, member, escalation=escalation, reason=reason, reason_text=reason_text
            )

    async def _finish_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> bool:
        """発動の結果を残して監査に書く（結果の確定 → 詳細監査ログ → 結果不明の通知）。

        必須の記録が確定だけの経路（処置を実行した `applied` の経路＝`_apply_warn_escalation()`）は、
        間に必須の処罰ログを挟むため `_commit_escalation()` と `_announce_escalation()` を直接使う。
        ここは見送り・失敗・結果不明のように、ほかに必須の記録が無い経路の入口。
        """
        saved = await self._commit_escalation(
            escalation, firing_id, status=status, reason=reason, reason_text=reason_text
        )
        await self._announce_escalation(
            guild, member, escalation=escalation, status=status, reason=reason, reason_text=reason_text
        )
        return saved

    async def _abandon_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        *,
        status: str,
        reason: str,
    ) -> bool:
        """Discord に何も要求せずに中止した確保を取り消す（発動の記録を残さない）。

        ドライランへの切替・ルールの OFF/変更だけで中止したときに使う。記録を残さないので
        次の警告で同じ段階をやり直せる（試行枠も消費しない）。理由は詳細監査ログに残す。
        戻り値は「`claimed` を残さずに済んだか」（取消または代わりの記録ができたか）。
        """
        removed = False
        try:
            removed = await warn_escalation.abandon(self.bot.db, firing_id)
        except Exception:
            logger.exception("警告の自動処置の確保を取り消せませんでした firing=%s", firing_id)
        if not removed:
            # 取り消せなかった（DB の失敗など）。`claimed` を残さないよう、失敗として記録する。
            # ここで失敗したら記録できなかったことをログに残す（`claimed` は呼び出し側の応答と
            # 15 分後の結果不明の確定で扱う）。キャンセルは握りつぶさずそのまま伝える。
            try:
                removed = await warn_escalation.finish(
                    self.bot.db, firing_id, status=warn_escalation.STATUS_FAILED, reason=reason
                )
            except Exception:
                logger.exception("警告の自動処置の確保を失敗として記録できませんでした firing=%s", firing_id)
        await self._audit_escalation(guild.id, member, escalation=escalation, status=status, reason=reason)
        return removed

    async def _checked_escalation_target(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        rule: warn_escalation.WarnRule,
    ) -> tuple[str | None, discord.Member | None]:
        """処置してよい相手かを、最新の設定・ルール・メンバーで確かめる。

        戻り値は `(中止するときの応答の 1 行, 処置するメンバー)`。中止したときは発動の記録を
        残し（`abandon()` または `skipped` / `failed`）、Discord には何も要求しない。
        メンバーと保護設定を取り直した**あと**に設定・ルールを確かめるので、呼び出し側が
        そのまま処置 API を呼んでも、取得・読取の間の変更を見落とさない（予告 DM をする
        キック・BAN では、DM のあとにもう一度呼ぶ）。
        """
        target, missing, retryable = await self._fresh_escalation_target(guild, member.id)
        if target is None:
            # 取得を待つ間にドライラン・ルールが変わっていたら、処置していないので失敗として
            # 試行枠を消費せず、確保を取り消す（次の警告で同じ段階をやり直せる）。
            stopped, stop_reason, _settings = await self._escalation_stop(guild, rule)
            if stopped is not None:
                return (
                    await self._abandon_escalation_line(
                        guild, member, escalation, firing_id, rule, stopped=stopped, stop_reason=stop_reason
                    ),
                    None,
                )
            status = warn_escalation.STATUS_FAILED if retryable else warn_escalation.STATUS_SKIPPED
            saved = await self._finish_escalation(guild, member, escalation, firing_id, status=status, reason=missing)
            # 保存できなかったことを応答に残す（`claimed` のまま残るので、運用側が気付ける）。
            note = "" if saved else "（発動の記録を保存できませんでした）"
            if retryable:
                retry_note = await self._retry_note(guild, rule, member.id, saved=saved)
                return f"自動処置を見送りました: {missing}{retry_note}{note}", None
            return f"自動処置は見送りました: {missing}（予定: {rule.label}）{note}", None
        # 対象の保護も、いまの設定（管理者/除外ロールなど）で判定し直す。
        settings = await get_settings(self.bot.db, guild.id)
        problem = escalation_target_problem(guild, target, settings)
        bot_problem = None if problem else escalation_bot_permission_problem(guild, rule.action)
        if problem or bot_problem:
            # 対象側の理由は「見送り」（やり直さない）。Bot の権限不足は「失敗」
            # （次の警告でもう一度だけ試す）。
            status = warn_escalation.STATUS_FAILED if bot_problem else warn_escalation.STATUS_SKIPPED
            skip_reason = problem or bot_problem or ""
            saved = await self._finish_escalation(
                guild, member, escalation, firing_id, status=status, reason=skip_reason
            )
            note = "" if saved else "（発動の記録を保存できませんでした）"
            if bot_problem:
                return f"自動処置に失敗しました: {skip_reason}（予定: {rule.label}）{note}", None
            return f"自動処置は見送りました: {skip_reason}（予定: {rule.label}）{note}", None
        # 最後に設定とルールを確かめる（メンバー・設定を読んだあとの変更を見落とさない）。
        if (
            line := await self._stop_escalation_if_changed(guild, member, target, escalation, firing_id, rule)
        ) is not None:
            return line, None
        return None, target

    async def _abandon_escalation_line(
        self,
        guild: discord.Guild,
        member: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        rule: warn_escalation.WarnRule,
        *,
        stopped: str,
        stop_reason: str,
    ) -> str:
        """ドライラン・ルール変更で中止した確保を取り消し、応答の 1 行を作る。"""
        kept = await self._abandon_escalation(
            guild,
            member,
            escalation,
            firing_id,
            status="dry_run" if stopped == "dry_run" else warn_escalation.STATUS_SKIPPED,
            reason=stop_reason,
        )
        # 取消（または代わりの記録）に失敗したら、`claimed` が残ったことを応答にも残す。
        note = "" if kept else "（発動の記録を取り消せませんでした）"
        if stopped == "dry_run":
            return f"ドライランに切り替わったため、自動処置を見送りました（予定: {rule.label}）{note}"
        return f"ルールが変更されたため、自動処置を見送りました（予定: {rule.label}）{note}"

    async def _retry_note(
        self, guild: discord.Guild, rule: warn_escalation.WarnRule, user_id: int, *, saved: bool = True
    ) -> str:
        """「次の警告でやり直せる」と断定してよいかを確かめ、応答に添える一言を返す。

        試行が `MAX_ATTEMPTS` に達した段階は次の警告では選ばれないので、やり直すと言わない。
        発動の記録を保存できなかった（`claimed` のまま残った）ときも、その行は再試行の対象外
        （`failed` 以外は `plan()` が選ばず、15 分後に結果不明として確定する）なのでやり直すと言わない。
        回数を読めないときも、やり直すとも上限に達したとも断定しない。
        """
        if not saved:
            return "（発動の記録を保存できていないため、次の警告で自動ではやり直しません）"
        try:
            attempts = await warn_escalation.attempts_used(self.bot.db, guild.id, rule.id, user_id)
        except Exception:
            logger.exception("警告の自動処置の試行回数を確認できませんでした rule=%s", rule.id)
            return "（処置は行っていません）"
        if attempts < warn_escalation.MAX_ATTEMPTS:
            return "（次の警告でやり直します）"
        return "（試行の上限に達したため、自動ではやり直しません）"

    async def _stop_escalation_if_changed(
        self,
        guild: discord.Guild,
        member: discord.Member,
        target: discord.Member,
        escalation: warn_escalation.Escalation,
        firing_id: int,
        rule: warn_escalation.WarnRule,
    ) -> str | None:
        """処置の直前に設定・ルールが変わっていたら確保を取り消し、応答の 1 行を返す。

        何も変わっていなければ `None`（続行）。中止するときは `abandon()` で確保を取り消す
        ので、Discord には何も要求しておらず、次の警告で同じ段階をやり直せる。
        ドライラン・ルールが変わっていなくても、**同じ読み取りで読んだ管理者/除外ロール**を
        取得済みのメンバーと突き合わせ直し、保護対象になっていれば見送る（fail-closed）。
        """
        stopped, stop_reason, settings = await self._escalation_stop(guild, rule)
        if stopped is None:
            # ドライラン・ルールは変わっていないが、同じ読み取りで読んだ保護設定では見送る相手に
            # なっているかもしれない（設定を読んでから処置するまでの間に Web で
            # 除外/管理者ロールが追加された）。対象側の理由なので「見送り」（やり直さない）。
            problem = escalation_target_problem(guild, target, settings)
            if problem is None:
                return None
            saved = await self._finish_escalation(
                guild, member, escalation, firing_id, status=warn_escalation.STATUS_SKIPPED, reason=problem
            )
            note = "" if saved else "（発動の記録を保存できませんでした）"
            return f"自動処置は見送りました: {problem}（予定: {rule.label}）{note}"
        return await self._abandon_escalation_line(
            guild, member, escalation, firing_id, rule, stopped=stopped, stop_reason=stop_reason
        )

    async def _escalation_stop(
        self, guild: discord.Guild, rule: warn_escalation.WarnRule
    ) -> tuple[str | None, str, guild_settings.GuildSettings]:
        """処置 API を呼ぶ直前に、最新の設定とルールを同じ読み取りで確かめる。

        戻り値は `(中止の種類, 理由, 設定のスナップショット)`。種類は `None`（そのまま実行）/
        `"dry_run"`（ドライランに切り替わった）/ `"rule"`（ルールが OFF・削除・変更された）。
        設定のスナップショットには管理者/除外ロールも含まれる（取得済みのメンバーと
        突き合わせ直すため）。
        """
        return await warn_escalation.recheck(self.bot.db, guild.id, rule)

    async def _notify_uncertain_escalation(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        escalation: warn_escalation.Escalation,
        reason: str,
        reason_text: str = "",
    ) -> None:
        """結果不明の自動処置をログチャンネルに出す（対象・処置・理由・確認のお願い）。

        自動ではやり直さないので、スタッフが Discord 側の状態を見て確認できるようにする
        （失敗しても処置結果は変えない）。処置の理由は、処置 API に渡した `reason_text`
        （ルールの理由、空ならフォールバック）を出す（発動記録・監査ログと同じ理由）。
        """
        embed = warning_embed(
            "⚠️ 自動処置の結果不明（要確認）",
            f"対象: {member.mention}（{member.id}）\n"
            f"予定していた処置: {escalation.rule.action_text}\n"
            f"処置の理由: {display_reason(reason_text) or '—'}\n"
            f"警告: {escalation.warn_count} 回（{escalation.rule.window_label}）\n"
            f"状態: {display_reason(reason)}\n\n"
            "Discord 側で実際に処置されたか（タイムアウト・退出・BAN の有無）を確認してください。"
            "結果が分からないため、同じ段階は自動ではやり直しません。",
        )
        # 対象者と処置の理由（非公開の情報）が入るので、送信先は送る直前に Discord から取り直して
        # 非公開かを確かめる（キャッシュの古い権限で公開チャンネルへ送らない。確かめられなければ送らない）。
        try:
            settings = await get_settings(self.bot.db, guild.id)
            if settings.log_channel_id is None:
                return
            channel, problem = await fetch_private_log_channel(
                guild,
                settings.log_channel_id,
                leak_note="結果不明の通知には、対象者と処置の理由が含まれるため、",
            )
            if channel is None:
                logger.warning("結果不明の通知を中止しました guild=%s: %s", guild.id, problem)
                return
            await channel.send(embed=embed)
        except Exception:
            logger.exception("結果不明の通知を送れませんでした guild=%s", guild.id)

    async def _fresh_escalation_target(
        self, guild: discord.Guild, user_id: int
    ) -> tuple[discord.Member | None, str, bool]:
        """処置の直前にメンバーを REST で取り直す（キャッシュには頼らない）。

        戻り値は `(メンバー, 見送りの理由, やり直せるか)`。退出していれば恒久的に見送る。
        REST が一時的な失敗（5xx・ネットワーク断など）を返したら、**キャッシュの Member で
        処置を続けない**（直前の保護ロール・除外ロールの変更を見落とすため）。処置は行わず、
        「やり直せる失敗」として次の警告で確かめ直す（fail-closed）。
        """
        try:
            return await guild.fetch_member(user_id), "", False
        except discord.NotFound:
            # REST が「いない」と答えたら確定（古いキャッシュに残っていても処置しない）。
            return None, "対象がサーバーから退出しているため、自動処置を行いません。", False
        except discord.HTTPException:
            logger.warning("処置の直前にメンバーを取得できませんでした guild=%s user=%s", guild.id, user_id)
            return None, "対象のメンバー情報を取得できないため、自動処置を見送りました。", True
        except Exception:
            logger.exception("処置の直前にメンバーを取得できませんでした guild=%s user=%s", guild.id, user_id)
            return None, "対象のメンバー情報を取得できないため、自動処置を見送りました。", True

    async def _run_escalation_action(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        rule: warn_escalation.WarnRule,
        reason_text: str,
    ) -> tuple[str | None, str]:
        """実際の処置を 1 つ行う。戻り値は `(結果の状態, 理由)`（`None` なら実行できた）。

        Discord が「適用していない」と確かに言える（`Forbidden`・`NotFound`）ときだけ
        `failed` / `skipped` にし、それ以外の `HTTPException`（5xx・ネットワーク断など）は
        処置が成功したあとの応答喪失かもしれないので **`uncertain`（結果不明）** にする
        （自動でやり直して二重に処置しない）。
        """
        try:
            if rule.action == moderation.ACTION_TIMEOUT:
                # すでに長いタイムアウトがかかっている場合は、解除を早めない。
                remaining = getattr(member, "timed_out_until", None)
                new_until = datetime.now(UTC) + timedelta(seconds=rule.duration_seconds)
                if isinstance(remaining, datetime) and remaining > new_until:
                    return warn_escalation.STATUS_FAILED, "すでに、より長いタイムアウトがかかっています。"
                await member.timeout(timedelta(seconds=rule.duration_seconds), reason=reason_text)
            elif rule.action == moderation.ACTION_KICK:
                await member.kick(reason=reason_text)
            else:
                await guild.ban(member, reason=reason_text, delete_message_days=0)
        except discord.Forbidden:
            return (
                warn_escalation.STATUS_FAILED,
                "Bot の権限が足りないため、Discord が処置を受け付けませんでした。",
            )
        except discord.NotFound:
            # REST で確認したあとに退出した。Discord は処置を適用していない（恒久的に見送る）。
            return warn_escalation.STATUS_SKIPPED, "対象がサーバーから退出しているため、自動処置を行いません。"
        except (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError):
            logger.exception("警告の自動処置の結果が不明です guild=%s user=%s", guild.id, member.id)
            return (
                warn_escalation.STATUS_UNCERTAIN,
                "Discord への処置の応答を確認できませんでした（実行された可能性があります）。"
                "Discord で実際に処置されたか確認してください（自動ではやり直しません）。",
            )
        return None, ""

    async def _notify_escalation_target(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        rule: warn_escalation.WarnRule,
        escalation: warn_escalation.Escalation,
        reason_text: str,
        upcoming: bool = False,
    ) -> bool:
        """自動処置の内容を本人へ DM で伝える（best-effort。送れなくても処置はそのまま）。

        キック・BAN はサーバーから外れると DM を送れなくなるため、処置の**前**に
        `upcoming=True` で送る（処置に失敗した場合は監査ログと応答に残す）。

        戻り値は送れたかどうか（呼び出し側が応答に「送れなかった」と添える）。DM は処置そのものでは
        ないので、通信の失敗（`discord.HTTPException` に加えて、`TimeoutError`・`OSError`
        （`ConnectionError` を含む）・`aiohttp.ClientError`（`ServerDisconnectedError` など））
        で処置・記録・応答を止めない。中断（`asyncio.CancelledError`）
        だけは失敗として握りつぶさず、そのまま上位へ渡して現行のキャンセル処理に任せる。
        """
        title = f"{rule.action_label}のお知らせ" if upcoming else f"{rule.action_label}を受けました"
        body = (
            f"サーバー: {guild.name}\n"
            f"理由: 警告が {escalation.warn_count} 回に達したための自動処置です\n"
            f"詳細: {display_reason(reason_text)}"
        )
        if upcoming:
            # 予告のあとに設定が変わると処置されないことがある（未確定であることを伝える）。
            body += "\n\n※ これは予告です。このあとサーバーの設定が変わると、処置は行われないことがあります。"
        try:
            await member.send(embed=warning_embed(title, body))
        except asyncio.CancelledError:
            raise
        except (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError) as error:
            # DM を拒否されたり、通信がタイムアウト・切断しても、処置と後続の記録は続ける。
            logger.warning(
                "自動処置の DM を送れませんでした guild=%s user=%s upcoming=%s: %s",
                guild.id,
                member.id,
                upcoming,
                error,
            )
            return False
        return True

    async def _audit_escalation(
        self,
        guild_id: int,
        member: discord.Member,
        *,
        escalation: warn_escalation.Escalation,
        status: str,
        reason: str,
        reason_text: str = "",
    ) -> None:
        """詳細監査ログが ON のギルドだけ記録する（記録の失敗で処置結果を変えない）。"""
        try:
            config = await audit_service.get_config(self.bot.db, guild_id)
            if not config.enabled:
                return
            notice = f"対象の警告 {escalation.warn_count} 回 / {escalation.rule.window_label}" + (
                f" / 理由: {reason}" if reason else ""
            )
            if reason_text:
                # 処置に使った理由（ルールの理由、空ならフォールバック）も残す。
                notice += f" / 処置の理由: {reason_text}"
            if status == warn_escalation.STATUS_UNCERTAIN:
                # 結果不明は運用側の確認が必要（自動ではやり直さない）。
                notice += " / 確認: Discord で実際に処置されたか確認してください（自動ではやり直しません）"
            await audit_service.record_event(
                self.bot.db,
                config,
                audit_service.LogEvent(
                    event_type="warn_escalation",
                    actor_id=None,
                    actor_name="警告の自動処置",
                    target_id=member.id,
                    target_name=str(member),
                    detail={
                        "summary": f"警告の自動処置（{warn_escalation.STATUS_LABELS.get(status, status)}）: "
                        f"{escalation.rule.label}",
                        "notice": notice,
                    },
                ),
            )
        except Exception:
            logger.exception("警告の自動処置を監査ログに記録できませんでした guild=%s", guild_id)
