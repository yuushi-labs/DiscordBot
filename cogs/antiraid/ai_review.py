"""AI モデレーション（Jev AI）による補助判定と、帯に応じた Heat 加算・処置・記録。"""

from __future__ import annotations

import logging

import discord

from cogs.ui import member_is_moderator
from services import ai_moderation, detections, heat
from services.guild_settings import GuildSettings, get_settings

from .base import AntiRaidBase
from .embeds import _ai_alert_embed

logger = logging.getLogger(__name__)


class AiReviewMixin(AntiRaidBase):
    """ローカル判定で何も検知しなかった投稿の AI 判定（`_ai_review`）。"""

    # -- AI モデレーション（補助判定） --------------------------------------
    async def _ai_review(self, message: discord.Message, settings: GuildSettings) -> None:
        """ローカルで何も検知しなかった投稿を Jev AI に回し、帯に応じてログ・Heat・処置を行う。

        - AI 単独で Kick / Ban はしない（アウト帯でも削除＋警告〜タイムアウトまで）。
        - AI ドライラン（既定 ON）と全体ドライラン中は Heat も加算せずログだけ残す。
        - 判断不能・低確信度は何もしない（ローカル判定に委ねる）。
        """
        assert message.guild is not None
        assert isinstance(message.author, discord.Member)
        if not self.ai.available(settings):
            return
        if message.channel.id in settings.ai_excluded_channel_set:
            return
        try:
            outcome = await self.ai.evaluate(message.guild.id, settings, message.content)
        except Exception:
            # AI の失敗でローカル判定・他のイベントを止めない（本文はログに出さない）。
            logger.warning("AI 判定中にエラーが発生しました guild=%s", message.guild.id, exc_info=True)
            return
        if not outcome.judged or outcome.band == "none" or outcome.judgment is None:
            return

        # 判定中に設定が変わっている可能性がある（`/ai off`・ドライラン・除外 CH・しきい値）。
        # 処置の直前に最新設定を取り直し、無効化・除外・免除・しきい値を再確認する。
        latest = await get_settings(self.bot.db, message.guild.id)
        if (
            not self.ai.available(latest)
            or message.channel.id in latest.ai_excluded_channel_set
            or member_is_moderator(message.author, latest)
        ):
            return
        if latest.exempt_role_set and any(role.id in latest.exempt_role_set for role in message.author.roles):
            return
        judgment = outcome.judgment
        band, ai_heat, ai_action, reason = ai_moderation.decide(
            judgment, latest, min_confidence=latest.ai_min_confidence
        )
        if band == "none":
            return
        outcome = ai_moderation.AiOutcome(
            status=outcome.status, judgment=judgment, band=band, heat=ai_heat, action=ai_action, reason=reason
        )
        settings = latest
        dry_run = latest.dry_run or latest.ai_dry_run
        rule = f"ai:{judgment.category}"
        total_heat = await heat.get_heat(
            self.bot.db,
            message.guild.id,
            message.author.id,
            preset=settings.preset,
            overrides=settings.overrides,
        )
        action = "log_only"
        applied = True
        if not dry_run and outcome.heat > 0:
            total_heat, _stage = await heat.register_violation(
                self.bot.db,
                message.guild.id,
                message.author.id,
                outcome.heat,
                preset=settings.preset,
                overrides=settings.overrides,
            )
        if not dry_run and outcome.band == "out":
            # アウト帯の処置は既存のローカル安全策の範囲内（削除＋警告〜タイムアウト）に限る。
            stage = {
                "delete": heat.Stage.DELETE,
                "warn": heat.Stage.WARN,
                "timeout": heat.Stage.TIMEOUT,
            }.get(settings.ai_out_action or "timeout", heat.Stage.TIMEOUT)
            applied_action = await self._apply_action(
                message,
                message.author,
                settings,
                stage,
                rule=rule,
                detail=ai_moderation.outcome_summary(outcome),
                notice=(
                    f"{message.author.mention} AI 判定により不適切な投稿を検知しました。繰り返すと処置が強くなります。"
                ),
            )
            action = applied_action or "failed"
            applied = applied_action is not None
        elif not dry_run:
            action = "ai_heat"

        detection_id = await detections.record(
            self.bot.db,
            guild_id=message.guild.id,
            user_id=message.author.id,
            rule=rule,
            heat=total_heat,
            action=action,
            dry_run=dry_run,
            channel_id=message.channel.id,
            message_id=message.id,
        )
        await ai_moderation.record_judgment(
            self.bot.db,
            guild_id=message.guild.id,
            user_id=message.author.id,
            channel_id=message.channel.id,
            message_id=message.id,
            outcome=outcome,
            action=action,
            heat=outcome.heat,
            dry_run=dry_run,
        )
        if applied:
            stage_text = action
            action_result = ""
        elif settings.ai_out_action == "delete":
            stage_text = "削除に失敗しました"
            action_result = "削除に失敗しました（未処置）"
        else:
            # 削除は先に実行している。追加の処置（タイムアウト等）だけが失敗した可能性がある。
            stage_text = "一部の処置に失敗（削除は実行済みの可能性）"
            action_result = "追加の処置に失敗しました（削除は実行済みの可能性）"
        embed = _ai_alert_embed(
            message.author,
            outcome,
            heat=outcome.heat,
            stage=stage_text,
            dry_run=dry_run,
            action_result=action_result,
        )
        await self._send_alert(
            message.guild,
            settings,
            embed,
            {
                "detection_id": detection_id,
                "user_id": message.author.id,
                "stage": action,
                "channel_id": message.channel.id,
                "ai": True,
            },
        )
