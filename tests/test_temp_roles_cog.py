"""期限付きロール Cog（`cogs/temp_roles.py`）の回帰テスト。

期限切れの剥離・失敗時の再試行と `failed` 記録・退会/削除済みの完了・
コマンド（toggle / maxdays / add / remove / list）の検証と付与直前の安全チェックを確かめる。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from cogs.temp_roles import TempRoles, grant_problem
from services import logging as audit_service
from services import temp_roles as temp_service
from services.guild_settings import update_settings as update_guild_settings

from .test_rolepanel_ux import _guild, _member, _role

NOW = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)


def _member_with(member_id: int = 7, *, roles: list | None = None, **kwargs):
    member = _member(member_id, **kwargs)
    member.bot = False
    member.roles = list(roles or [])
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    member.display_name = f"ユーザー{member_id}"
    return member


def _ctx(*, guild, author, channel=None):
    guild.members = [m for m in guild.members if m.id != author.id] + [author]
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        author=author,
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
        interaction=None,
    )


async def _seed_due(bot, *, expires_delta_seconds: int = -1, user_id: int = 7, role_id: int = 50):
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)
    row = await temp_service.grant(
        bot.db,
        guild_id=1,
        user_id=user_id,
        role_id=role_id,
        granted_by=7,
        duration_seconds=3600,
        now=NOW + timedelta(seconds=expires_delta_seconds - 3600),
    )
    return row


async def test_process_due_removes_role_and_marks_revoked(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    await audit_service.save_config(bot.db, 1, updated_by=1, log_channel_id=556, enabled=True)
    role = _role(50)
    member = _member_with(7, roles=[role])
    guild = _guild([role])
    guild.id = 1
    guild.members = [member]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    row = await _seed_due(bot)

    result = await cog.process_due(now=NOW + timedelta(seconds=1), guild_lookup=lambda guild_id: guild)

    assert result == {"revoked": 1, "failed": 0}
    member.remove_roles.assert_awaited_once_with(role, reason="期限付きロール（期限切れ）")
    stored = await temp_service.get_role(bot.db, row.id)
    assert stored is not None and stored.status == temp_service.STATUS_REVOKED
    assert stored.revoked_at is not None
    cursor = await bot.db.conn.execute("SELECT event_type FROM audit_log_events WHERE guild_id = 1")
    events = [r["event_type"] for r in await cursor.fetchall()]
    await cursor.close()
    assert "temp_role_revoked" in events


async def test_process_due_records_failure_and_retries_then_fails(bot, monkeypatch):
    monkeypatch.setattr(temp_service, "MAX_ATTEMPTS", 2)
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    member = _member_with(7, roles=[role])
    member.remove_roles = AsyncMock(
        side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")
    )
    guild = _guild([role])
    guild.id = 1
    guild.members = [member]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    row = await _seed_due(bot)
    moment = NOW + timedelta(seconds=1)

    result = await cog.process_due(now=moment, guild_lookup=lambda guild_id: guild)
    assert result == {"revoked": 0, "failed": 1}
    stored = await temp_service.get_role(bot.db, row.id)
    assert stored is not None
    assert stored.status == temp_service.STATUS_ACTIVE
    assert stored.attempts == 1
    assert stored.next_attempt_at is not None
    assert "ロールの管理" in stored.last_error
    # 再試行待ちのあいだは対象にならない。
    assert await cog.process_due(now=moment + timedelta(seconds=30), guild_lookup=lambda guild_id: guild) == {
        "revoked": 0,
        "failed": 0,
    }
    # 再試行しても失敗し、上限に達したら failed として残す。
    result2 = await cog.process_due(now=moment + timedelta(seconds=61), guild_lookup=lambda guild_id: guild)
    assert result2 == {"revoked": 0, "failed": 1}
    stored = await temp_service.get_role(bot.db, row.id)
    assert stored is not None and stored.status == temp_service.STATUS_FAILED
    assert stored.attempts == 2
    assert [item.id for item in await temp_service.list_failed(bot.db, 1)] == [row.id]


async def test_process_due_completes_when_guild_missing_or_target_gone(bot, monkeypatch):
    monkeypatch.setattr(temp_service, "MAX_ATTEMPTS", 1)
    cog: TempRoles = bot.get_cog("TempRoles")
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)
    row1 = await temp_service.grant(
        bot.db, guild_id=1, user_id=7, role_id=50, granted_by=7, duration_seconds=60, now=NOW - timedelta(seconds=120)
    )
    row2 = await temp_service.grant(
        bot.db, guild_id=2, user_id=7, role_id=50, granted_by=7, duration_seconds=60, now=NOW - timedelta(seconds=120)
    )
    # ギルド 1 は存在しない → 失敗として記録（1 回で上限）。
    result = await cog.process_due(now=NOW, guild_lookup=lambda guild_id: None)
    assert result["failed"] == 2
    assert (await temp_service.get_role(bot.db, row1.id)).status == temp_service.STATUS_FAILED  # type: ignore[union-attr]

    # ギルド 2 はロールが削除済み → 剥離完了として閉じる。
    role_row = await temp_service.grant(
        bot.db, guild_id=3, user_id=7, role_id=50, granted_by=7, duration_seconds=60, now=NOW - timedelta(seconds=120)
    )
    guild = _guild([])
    guild.id = 3
    result2 = await cog.process_due(now=NOW, guild_lookup=lambda guild_id: guild if guild_id == 3 else None)
    assert (await temp_service.get_role(bot.db, row2.id)).status == temp_service.STATUS_FAILED  # type: ignore[union-attr]
    assert (await temp_service.get_role(bot.db, role_row.id)).status == temp_service.STATUS_REVOKED  # type: ignore[union-attr]
    assert result2["revoked"] == 1


async def test_process_due_completes_when_member_left_or_lacks_role(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)
    role = _role(50)
    row_left = await temp_service.grant(
        bot.db, guild_id=1, user_id=8, role_id=50, granted_by=7, duration_seconds=60, now=NOW - timedelta(seconds=120)
    )
    row_without = await temp_service.grant(
        bot.db, guild_id=1, user_id=7, role_id=50, granted_by=7, duration_seconds=60, now=NOW - timedelta(seconds=120)
    )
    assert row_without.user_id == 7
    member_without = _member_with(7, roles=[])
    guild = _guild([role])
    guild.id = 1
    guild.members = [member_without]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    guild.fetch_member = AsyncMock(
        side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")
    )
    result = await cog.process_due(now=NOW, guild_lookup=lambda guild_id: guild)
    assert result == {"revoked": 2, "failed": 0}
    assert (await temp_service.get_role(bot.db, row_left.id)).status == temp_service.STATUS_REVOKED  # type: ignore[union-attr]
    assert (await temp_service.get_role(bot.db, row_without.id)).status == temp_service.STATUS_REVOKED  # type: ignore[union-attr]
    member_without.remove_roles.assert_not_awaited()


def test_grant_problem_rejects_dangerous_reserved_and_above_bot_roles():
    safe = _role(50, position=10)
    dangerous = _role(51, position=11, permissions=discord.Permissions(administrator=True))
    above = _role(52, position=60)
    guild = _guild([safe, dangerous, above], bot_position=50)
    actor = _member_with(7, top_position=30)
    settings = SimpleNamespace(admin_role_set=frozenset({53}), exempt_role_set=frozenset(), quarantine_role_id=None)
    assert grant_problem(guild, safe, actor, settings) is None
    assert "危険な権限" in (grant_problem(guild, dangerous, actor, settings) or "")
    assert "ロール" in (grant_problem(guild, above, actor, settings) or "")


async def test_toggle_and_maxdays_commands(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    guild = _guild([role])
    guild.id = 1
    admin = _member_with(1, top_position=100)
    admin.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    ctx = _ctx(guild=guild, author=admin)

    await cog.toggle.callback(cog, ctx, None)
    assert (await temp_service.get_settings(bot.db, 1)).enabled is True
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "設定を変更しました" in embed.title
    assert "有効にしました" in embed.description

    ctx2 = _ctx(guild=guild, author=admin)
    await cog.maxdays.callback(cog, ctx2, 30)
    settings = await temp_service.get_settings(bot.db, 1)
    assert settings.max_days == 30
    assert "30 日" in ctx2.reply.await_args.kwargs["embed"].description

    # 同じ値なら変更なし。
    ctx3 = _ctx(guild=guild, author=admin)
    await cog.maxdays.callback(cog, ctx3, 30)
    assert "変更ありません" in ctx3.reply.await_args.kwargs["embed"].title
    # 範囲外は拒否。
    ctx4 = _ctx(guild=guild, author=admin)
    await cog.maxdays.callback(cog, ctx4, 400)
    assert "確認してください" in ctx4.reply.await_args.kwargs["embed"].title


async def test_add_remove_and_list_commands(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    guild = _guild([role])
    guild.id = 1
    actor = _member_with(1, top_position=100)
    actor.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    target = _member_with(7, roles=[])
    guild.members = [actor, target]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)

    # OFF のままでは付与しない。
    ctx_off = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx_off, target, role, "1h", None)
    assert "OFF" in ctx_off.reply.await_args.kwargs["embed"].title
    target.add_roles.assert_not_awaited()

    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)

    # 上限を超える期間は拒否。
    ctx_long = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx_long, target, role, "400d", None)
    assert "期間" in ctx_long.reply.await_args.kwargs["embed"].title
    target.add_roles.assert_not_awaited()

    ctx = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx, target, role, "1h", "イベント参加")
    target.add_roles.assert_awaited_once()
    embed = ctx.reply.await_args.kwargs["embed"]
    assert "期限付きロールを付与しました" in embed.title
    active = await temp_service.get_active(bot.db, 1, target.id, role.id)
    assert active is not None
    assert temp_service.remaining_seconds(active.expires_at, now=datetime.now(UTC)) > 3000

    # すでに持っている（登録が無い）ロールは期限付きにしない。
    other_role = _role(51)
    guild.roles.append(other_role)
    guild.get_role = lambda role_id: next((r for r in guild.roles if r.id == role_id), None)
    target.roles = [role, other_role]
    ctx_dup = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx_dup, target, other_role, "1h", None)
    assert "すでに" in ctx_dup.reply.await_args.kwargs["embed"].description

    # 一覧に出る。
    ctx_list = _ctx(guild=guild, author=actor)
    await cog.list_roles.callback(cog, ctx_list, None)
    fields = ctx_list.reply.await_args.kwargs["embed"].fields
    assert role.mention in fields[0].value

    # 取り消しでロールを外して記録を閉じる。
    target.roles = [role]
    ctx_remove = _ctx(guild=guild, author=actor)
    await cog.remove.callback(cog, ctx_remove, target, role)
    target.remove_roles.assert_awaited_once_with(role, reason="期限付きロール（取り消し）")
    assert await temp_service.get_active(bot.db, 1, target.id, role.id) is None
    assert "取り消しました" in ctx_remove.reply.await_args.kwargs["embed"].title

    # 二重の取り消しはできない。
    ctx_remove2 = _ctx(guild=guild, author=actor)
    await cog.remove.callback(cog, ctx_remove2, target, role)
    assert "登録されていません" in ctx_remove2.reply.await_args.kwargs["embed"].description


async def test_add_rejects_dangerous_role_and_reserved_role(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    dangerous = _role(50, permissions=discord.Permissions(administrator=True))
    reserved = _role(51)
    guild = _guild([dangerous, reserved])
    guild.id = 1
    await update_guild_settings(bot.db, 1, admin_role_ids=[51])
    actor = _member_with(1, top_position=100)
    actor.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    target = _member_with(7, roles=[])
    guild.members = [actor, target]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)

    ctx = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx, target, dangerous, "1h", None)
    assert "付与できません" in ctx.reply.await_args.kwargs["embed"].title
    target.add_roles.assert_not_awaited()

    ctx2 = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx2, target, reserved, "1h", None)
    assert "付与できません" in ctx2.reply.await_args.kwargs["embed"].title
    target.add_roles.assert_not_awaited()
    assert await temp_service.count_active(bot.db, 1) == 0


async def test_revoke_one_skips_when_role_was_extended(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    member = _member_with(7, roles=[role])
    guild = _guild([role])
    guild.id = 1
    guild.members = [member]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)
    stale = await temp_service.grant(
        bot.db, guild_id=1, user_id=7, role_id=50, granted_by=7, duration_seconds=60, now=NOW
    )
    # 期限切れ処理が一覧を読んだあとに、付与し直しで期限が延長された。
    await temp_service.grant(
        bot.db, guild_id=1, user_id=7, role_id=50, granted_by=7, duration_seconds=3600, now=NOW + timedelta(seconds=10)
    )

    revoked = await cog._revoke_one(bot.db, guild, stale, now=NOW + timedelta(seconds=61))

    assert revoked is False
    member.remove_roles.assert_not_awaited()
    stored = await temp_service.get_role(bot.db, stale.id)
    assert stored is not None and stored.status == temp_service.STATUS_ACTIVE


async def test_add_uncertain_grant_failure_keeps_active_record(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    guild = _guild([role])
    guild.id = 1
    actor = _member_with(1, top_position=100)
    actor.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    target = _member_with(7, roles=[])
    target.add_roles = AsyncMock(
        side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    )
    guild.members = [actor, target]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    guild.fetch_member = AsyncMock(
        side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    )
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)

    ctx = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx, target, role, "1h", None)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "確認できません" in embed.description
    # 付与された可能性があるので記録は有効のまま残す（期限が来たら Discord を見て剥離する）。
    active = await temp_service.get_active(bot.db, 1, target.id, role.id)
    assert active is not None


async def test_add_confirmed_unapplied_failure_closes_new_record(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    guild = _guild([role])
    guild.id = 1
    actor = _member_with(1, top_position=100)
    actor.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    target = _member_with(7, roles=[])
    target.add_roles = AsyncMock(
        side_effect=discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    )
    guild.members = [actor, target]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    fresh = _member_with(7, roles=[])  # Discord から取り直すと付いていない
    guild.fetch_member = AsyncMock(return_value=fresh)
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)

    ctx = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx, target, role, "1h", None)

    assert "付与できません" in ctx.reply.await_args.kwargs["embed"].title
    assert await temp_service.get_active(bot.db, 1, target.id, role.id) is None


async def test_add_reactivates_failed_record_when_member_still_has_role(bot, monkeypatch):
    monkeypatch.setattr(temp_service, "MAX_ATTEMPTS", 1)
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    guild = _guild([role])
    guild.id = 1
    actor = _member_with(1, top_position=100)
    actor.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    target = _member_with(7, roles=[role])
    guild.members = [actor, target]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)
    old = await temp_service.grant(
        bot.db, guild_id=1, user_id=7, role_id=50, granted_by=1, duration_seconds=60, now=NOW
    )
    await temp_service.record_failure(bot.db, old.id, "HTTP 500", now=NOW + timedelta(seconds=61))

    ctx = _ctx(guild=guild, author=actor)
    await cog.add.callback(cog, ctx, target, role, "2h", None)

    assert "期限付きロールを付与しました" in ctx.reply.await_args.kwargs["embed"].title
    target.add_roles.assert_not_awaited()  # すでに持っているので付与 API は呼ばない
    active = await temp_service.get_active(bot.db, 1, 7, 50)
    assert active is not None and active.id == old.id
    assert await temp_service.get_latest_failed(bot.db, 1, 7, 50) is None


async def test_remove_enforces_actor_and_target_hierarchy(bot):
    cog: TempRoles = bot.get_cog("TempRoles")
    high_role = _role(60, position=60)  # Bot（50）より上 → そもそも剥離できない
    mid_role = _role(40, position=40)  # Bot の下・実行者（30）の上
    low_role = _role(10, position=10)
    guild = _guild([high_role, mid_role, low_role])
    guild.id = 1
    actor = _member_with(1, top_position=30)
    actor.id = 2
    actor.guild = SimpleNamespace(owner_id=999)  # 実行者はオーナーではない
    actor.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    target = _member_with(7, roles=[mid_role, low_role], top_position=10)
    boss = _member_with(8, roles=[low_role], top_position=50)
    guild.members = [actor, target, boss]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)
    for user_id, role_id in ((7, 40), (7, 10), (8, 10)):
        await temp_service.grant(
            bot.db, guild_id=1, user_id=user_id, role_id=role_id, granted_by=1, duration_seconds=3600, now=NOW
        )

    # 実行者（30）より上のロール（40）は取り消せない。
    ctx = _ctx(guild=guild, author=actor)
    await cog.remove.callback(cog, ctx, target, mid_role)
    assert "取り消せません" in ctx.reply.await_args.kwargs["embed"].title
    target.remove_roles.assert_not_awaited()

    # 実行者より上のメンバー（top 50）は対象にできない。
    ctx2 = _ctx(guild=guild, author=actor)
    await cog.remove.callback(cog, ctx2, boss, low_role)
    assert "取り消せません" in ctx2.reply.await_args.kwargs["embed"].title
    assert "最上位ロール" in ctx2.reply.await_args.kwargs["embed"].description
    boss.remove_roles.assert_not_awaited()

    # 自分より下のメンバー・ロールは外せる。
    ctx3 = _ctx(guild=guild, author=actor)
    await cog.remove.callback(cog, ctx3, target, low_role)
    target.remove_roles.assert_awaited_once_with(low_role, reason="期限付きロール（取り消し）")


async def test_remove_can_clean_up_failed_record(bot, monkeypatch):
    monkeypatch.setattr(temp_service, "MAX_ATTEMPTS", 1)
    cog: TempRoles = bot.get_cog("TempRoles")
    role = _role(50)
    guild = _guild([role])
    guild.id = 1
    actor = _member_with(1, top_position=100)
    actor.guild_permissions = SimpleNamespace(administrator=False, manage_roles=True, manage_guild=True)
    target = _member_with(7, roles=[role])
    guild.members = [actor, target]
    guild.get_member = lambda member_id: next((m for m in guild.members if m.id == member_id), None)
    await temp_service.update_settings(bot.db, 1, enabled=True, expected_revision=0)
    row = await temp_service.grant(
        bot.db, guild_id=1, user_id=7, role_id=50, granted_by=1, duration_seconds=60, now=NOW
    )
    await temp_service.record_failure(bot.db, row.id, "HTTP 500", now=NOW + timedelta(seconds=61))
    assert (await temp_service.get_active(bot.db, 1, 7, 50)) is None

    ctx = _ctx(guild=guild, author=actor)
    await cog.remove.callback(cog, ctx, target, role)

    target.remove_roles.assert_awaited_once()
    stored = await temp_service.get_role(bot.db, row.id)
    assert stored is not None and stored.status == temp_service.STATUS_REVOKED
    assert await temp_service.get_latest_failed(bot.db, 1, 7, 50) is None
