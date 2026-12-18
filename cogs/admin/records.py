"""処罰履歴・処罰ログの記録と、処置後の必須の記録を守るヘルパー。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable
from typing import TYPE_CHECKING, TypeVar

import discord

from cogs.ui import display_reason, fetch_private_log_channel, warning_embed
from services import moderation
from services.guild_settings import get_settings

if TYPE_CHECKING:
    from main import DiscordBot

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


async def _log_punishment(
    bot: DiscordBot, guild: discord.Guild, action: str, user_id: int, moderator_id: int, reason: str | None
) -> None:
    """処罰をログチャンネルへ流す。失敗しても呼び出し側の完了処理を止めない。"""
    try:
        settings = await get_settings(bot.db, guild.id)
        if settings.log_channel_id is None:
            return
        channel = guild.get_channel(settings.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        # 処罰ログには理由（利用者の入力）が入る。頻度が低いので、送信の直前に Discord から
        # 宛先を取り直して非公開かを確認する（キャッシュの遅れを見ない）。
        channel, problem = await fetch_private_log_channel(
            guild,
            settings.log_channel_id,
            leak_note="処罰の記録には、理由などの非公開の情報が含まれるため、",
        )
        if channel is None:
            logger.warning("処罰ログの送信を中止しました guild=%s: %s", guild.id, problem)
            return
        embed = warning_embed(
            f"処罰: {moderation.ACTION_LABELS.get(action, action)}",
            f"対象: <@{user_id}>\n実行者: <@{moderator_id}>\n理由: {display_reason(reason)}",
        )
        await channel.send(embed=embed)
    except discord.HTTPException:
        logger.warning("処罰ログの送信に失敗しました guild=%s", guild.id)
    except Exception:
        # 設定取得・DB の失敗で確認 View が `executing` のまま残らないようにする。
        logger.exception("処罰ログの記録に失敗しました guild=%s", guild.id)


async def _record_punishment(
    bot: DiscordBot,
    *,
    guild_id: int,
    user_id: int,
    moderator_id: int | None,
    action: str,
    reason: str | None = None,
    expires_at: str | None = None,
    message_id: int | None = None,
) -> bool:
    """処罰履歴を保存する。失敗しても呼び出し側の完了処理を止めない。"""
    try:
        await moderation.record(
            bot.db,
            guild_id=guild_id,
            user_id=user_id,
            moderator_id=moderator_id,
            action=action,
            reason=reason,
            expires_at=expires_at,
            message_id=message_id,
        )
        return True
    except Exception:
        logger.exception("処罰履歴の記録に失敗しました guild=%s action=%s", guild_id, action)
        return False


async def _complete_mandatory(task: asyncio.Task[_T]) -> _T:
    """必須の記録のタスクを、中断されても**完了させてから**キャンセルを伝える。

    処置をしたあとの必須の記録（発動 `applied` の確定・処罰ログ）は、`await` の途中で
    `asyncio.CancelledError` が届いても失ってはいけない。`asyncio.shield()` だけだと、
    呼び出し元の `await` はその場で `CancelledError` になり、内側のタスクは走り続けるものの
    呼び出し側は完了を知らない（補完処理で同じタスクを待ち直す必要がある）。ここでは内側の
    タスクが終わるのを待ってから `CancelledError` を伝えるので、呼び出し側は「必須の記録が
    済んだか」を気にせず補完処理を書ける（済んでいれば `finish()` は `claimed` の行を
    更新しないので二重にもならない）。

    キャンセルが**繰り返し**届いても、内側のタスクが終わるまでは待機を続ける（2 回目以降で
    待機を打ち切ると、内側が未完了のまま呼び出し元だけが終わってしまう）。内側のタスク
    そのものがキャンセルされたら（送信の途中で打ち切られた等）、完了としては扱わずに待機を
    終える。内側がキャンセル以外の例外で終わっていた場合は、握りつぶさずログに残す。
    """
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                # 内側のタスクそのものが中断された。これ以上待っても完了しない。
                if not task.cancelled() and task.exception() is not None:
                    logger.error("必須の記録の処理が例外で終わりました", exc_info=task.exception())
                raise
            # 内側はまだ走っている。キャンセルを記録して、完了するまで待機を続ける。
            cancelled = True
            continue
        if cancelled:
            # 必須の記録は済んだ。中断はここで伝える（呼び出し側は同じタスクの完了を待てばよい）。
            raise asyncio.CancelledError
        return result


async def _settle_quietly(awaitable: Awaitable[object], *, action: str) -> None:
    """中断の最中に行う補完処理を実行する（キャンセルは飲み込み、ほかの例外はログに残す）。

    補完処理は「応答を返さない経路」で走るので、ここでの失敗は応答で伝えられない。それでも
    握りつぶさずログに残す（`KeyboardInterrupt` / `SystemExit` は飲み込まない: 補完のために
    プロセスの停止要求を妨げない）。中断中の `asyncio.CancelledError` は呼び出し側が伝える。
    """
    with contextlib.suppress(asyncio.CancelledError):
        try:
            await awaitable
        except Exception:
            logger.exception("%sに失敗しました", action)
