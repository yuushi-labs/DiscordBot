"""誤検知解除の Web と Bot の受け渡し（第 3 弾の監査で見つけた不具合）の回帰テスト。

Web ダッシュボードで解除したあとに、Discord の検知ログの「誤検知として解除」を押すと、
「すでに解除済み」としてボタンが消え、タイムアウト・隔離ロールが解除されないままだった。
解除済みの記録を残したうえで、Discord 側の処置だけを冪等に解除できることを固定する。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.antiraid import DetectionReleaseView
from services import detections, heat, view_state

GUILD = 99
USER_ID = 7
MESSAGE_ID = 8100


def _moderator(*, administrator: bool = True) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = 4242
    member.bot = False
    member.guild_permissions = discord.Permissions(administrator=administrator, manage_guild=True)
    member.roles = []
    member.mention = "<@4242>"
    return member


def _target(*, timed_out: bool = True) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = USER_ID
    member.is_timed_out = MagicMock(return_value=timed_out)
    member.timeout = AsyncMock()
    member.get_role = MagicMock(return_value=None)
    return member


def _interaction(bot, *, user, guild, member):
    return SimpleNamespace(
        client=bot,
        user=user,
        guild=guild,
        message=SimpleNamespace(id=MESSAGE_ID),
        channel=None,
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=lambda: False,
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    ), member


async def _seed_alert(db, *, released: bool) -> int:
    detection_id = await detections.record(
        db,
        guild_id=GUILD,
        user_id=USER_ID,
        rule="rapid",
        heat=9.0,
        action="timeout",
        dry_run=False,
        channel_id=555,
    )
    await heat.register_violation(db, GUILD, USER_ID, 9.0)
    if released:
        # Web ダッシュボードからの解除（view_states の payload は更新されない）。
        assert await detections.release_and_reset_heat(db, detection_id, guild_id=GUILD, user_id=USER_ID, released_by=0)
    await view_state.save(
        db,
        message_id=MESSAGE_ID,
        guild_id=GUILD,
        kind="detection_alert",
        payload={"detection_id": detection_id, "user_id": USER_ID},
    )
    return detection_id


async def test_release_after_web_release_removes_discord_punishment(bot, db):
    """Web で解除済みでも、ボタンで Discord 側のタイムアウトを解除できる。"""
    await _seed_alert(db, released=True)
    target = _target()
    guild = SimpleNamespace(id=GUILD, get_member=MagicMock(return_value=target), get_role=MagicMock(return_value=None))
    interaction, _ = _interaction(bot, user=_moderator(), guild=guild, member=target)
    cog = bot.get_cog("AntiRaid")
    cog.forget_stage = MagicMock()
    view = DetectionReleaseView(cog)

    await view.children[0].callback(interaction)

    target.timeout.assert_awaited_once()  # 処置（タイムアウト）が解除される
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "解除できませんでした" not in (embed.description or "")
    assert "解除済み" not in (embed.description or "")
    # 失敗したわけではないので、押し直せるボタン（view）は外す。
    assert interaction.edit_original_response.await_args.kwargs.get("view", "unset") is None
    # 2 回押しても Discord 側の処置解除を繰り返さない（記録で分かる）。
    state = await view_state.get(db, MESSAGE_ID)
    assert state is None or state.payload.get("released") is True
    # メモリ上の「直前に出した段階」も消す（残すと次の同段階のアラートが抑止される）。
    cog.forget_stage.assert_called_once_with(GUILD, USER_ID)


async def test_release_unknown_detection_keeps_safe_message(bot, db):
    """対象の検知が別ギルド・存在しない場合は、従来どおり何もせず案内する。"""
    detection_id = await _seed_alert(db, released=False)
    await db.write(
        "UPDATE detections SET guild_id = ? WHERE id = ?",
        (GUILD + 1, detection_id),
    )
    target = _target()
    guild = SimpleNamespace(id=GUILD, get_member=MagicMock(return_value=target), get_role=MagicMock(return_value=None))
    interaction, _ = _interaction(bot, user=_moderator(), guild=guild, member=target)
    view = DetectionReleaseView(bot.get_cog("AntiRaid"))

    await view.children[0].callback(interaction)

    target.timeout.assert_not_awaited()
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "すでに解除されています" in embed.description


async def test_release_does_not_clear_a_newer_detection_punishment(bot, db):
    """解除済みの古いアラートで、同じ人の「より新しい検知」の処置を消さない。"""
    old_id = await _seed_alert(db, released=True)
    # 同じ人に、あとから新しい検知（＝いまのタイムアウトの原因かもしれない）。
    await detections.record(
        db,
        guild_id=GUILD,
        user_id=USER_ID,
        rule="rapid",
        heat=12.0,
        action="timeout",
        dry_run=False,
        channel_id=555,
    )
    target = _target()
    guild = SimpleNamespace(id=GUILD, get_member=MagicMock(return_value=target), get_role=MagicMock(return_value=None))
    interaction, _ = _interaction(bot, user=_moderator(), guild=guild, member=target)
    cog = bot.get_cog("AntiRaid")
    cog.forget_stage = MagicMock()
    view = DetectionReleaseView(cog)

    await view.children[0].callback(interaction)

    target.timeout.assert_not_awaited()  # 新しい検知のタイムアウトを消さない
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "新しい検知" in embed.description
    assert interaction.edit_original_response.await_args.kwargs.get("view", "unset") is None
    # 押し直しても同じなので、ボタンは残さない（状態は消す）。
    assert await view_state.get(db, MESSAGE_ID) is None
    assert await detections.get(db, old_id) is not None


async def _press(bot, db, *, member_timeout: bool = True):
    target = _target(timed_out=member_timeout)
    guild = SimpleNamespace(id=GUILD, get_member=MagicMock(return_value=target), get_role=MagicMock(return_value=None))
    interaction, _ = _interaction(bot, user=_moderator(), guild=guild, member=target)
    cog = bot.get_cog("AntiRaid")
    cog.forget_stage = MagicMock()
    view = DetectionReleaseView(cog)
    await view.children[0].callback(interaction)
    return target, interaction, cog


async def test_first_release_keeps_a_newer_punishing_detection(bot, db):
    """初回解除でも、より新しい「処置を伴う検知」があるときはタイムアウトを消さない。"""
    old_id = await _seed_alert(db, released=False)
    await detections.record(
        db,
        guild_id=GUILD,
        user_id=USER_ID,
        rule="rapid",
        heat=12.0,
        action="処置: `timeout`",
        dry_run=False,
        channel_id=555,
    )
    target, interaction, _cog = await _press(bot, db)

    target.timeout.assert_not_awaited()
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "検知は解除しました" in embed.title
    assert interaction.edit_original_response.await_args.kwargs.get("view", "unset") is None
    # 検知 A 自体は解除済み（危険度もリセット）。
    old = await detections.get(db, old_id)
    assert old is not None and old.released_at is not None


async def test_newer_detection_without_punishment_does_not_block(bot, db):
    """新しい検知でも、お試し監視・警告だけなら処置解除を止めない。"""
    await _seed_alert(db, released=False)
    for action, dry_run in (("dry_run:timeout", True), ("処置: `warn`", False), ("delete", False)):
        await detections.record(
            db,
            guild_id=GUILD,
            user_id=USER_ID,
            rule="rapid",
            heat=1.0,
            action=action,
            dry_run=dry_run,
            channel_id=555,
        )
    target, interaction, _cog = await _press(bot, db)

    target.timeout.assert_awaited_once()
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "処置を解除しました" in (embed.description or "")
