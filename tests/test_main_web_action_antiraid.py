"""`main.web_action` の荒らし対策 Web 経路（`antiraid.panic` / `antiraid.unpanic`）の統合テスト。

Web のルートは Bot アクションをモックして確認しているが、`main.py` 側の
`web_action` 本体（`/panic` と同じロックダウン処理・Incident Actions の結果返却）を
通しで見るテストがなかった。開始経路のうち Web 側だけが壊れる回帰を拾う。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

import main
from services import lockdown
from services.guild_settings import update_settings

GUILD = 700


def _channel(channel_id: int) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    overwrite = SimpleNamespace(send_messages=True)
    channel.overwrites_for = MagicMock(return_value=overwrite)
    channel.set_permissions = AsyncMock()
    return channel


def _guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "永山テストサーバー"
    guild.text_channels = [_channel(11)]
    guild.default_role = SimpleNamespace(id=GUILD)
    guild.get_channel = MagicMock(
        side_effect=lambda channel_id: next((item for item in guild.text_channels if item.id == channel_id), None)
    )
    guild.me = SimpleNamespace(guild_permissions=discord.Permissions(manage_channels=True))
    guild.invites_paused_until = None
    guild.dms_paused_until = None
    guild.edit = AsyncMock()
    return guild


def _record_edits(guild: MagicMock) -> None:
    """`guild.edit` が Discord 側の現在値（invites_paused_until / dms_paused_until）を更新するようにする。"""

    async def fake_edit(**kwargs):
        if "invites_disabled_until" in kwargs:
            guild.invites_paused_until = kwargs["invites_disabled_until"]
        if "dms_disabled_until" in kwargs:
            guild.dms_paused_until = kwargs["dms_disabled_until"]
        return None

    guild.edit = AsyncMock(side_effect=fake_edit)


def _bot(db, guild: MagicMock) -> SimpleNamespace:
    return SimpleNamespace(
        db=db,
        get_guild=lambda guild_id: guild if guild_id == guild.id else None,
        is_ready=lambda: True,
        fetch_guild=AsyncMock(return_value=guild),
    )


async def test_web_action_panic_applies_incident_actions_and_unpanic_clears_them(db):
    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=6)
    guild = _guild()
    _record_edits(guild)
    bot = _bot(db, guild)

    result = await main.web_action(bot, "antiraid.panic", {"guild_id": GUILD, "actor_id": 1})
    assert result["ok"] is True
    assert result["locked"] == 1 and result["total"] == 1
    assert result["incident_applied"] is True
    assert result["incident_error"] is None
    assert result["incident_skipped"] is False
    assert result["incident_attempted"] == ["invites", "dms"]
    assert result["incident_until"] == guild.invites_paused_until.isoformat()
    active = await lockdown.get_active(db, GUILD)
    assert active is not None
    assert active.incident_actions.pending == ["invites", "dms"]
    assert active.incident_actions.until == result["incident_until"]

    cleared = await main.web_action(bot, "antiraid.unpanic", {"guild_id": GUILD})
    assert cleared == {
        "ok": True,
        "restored": 1,
        "incident_cleared": True,
        "incident_cleared_keys": ["invites", "dms"],
        "incident_skipped": [],
    }
    assert guild.invites_paused_until is None
    assert guild.dms_paused_until is None
    assert await lockdown.get_active(db, GUILD) is None


async def test_web_action_panic_reports_skipped_when_discord_already_paused_both(db):
    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=6)
    guild = _guild()
    existing = datetime.now(UTC) + timedelta(hours=3)
    guild.invites_paused_until = existing
    guild.dms_paused_until = existing
    guild.edit = AsyncMock()
    bot = _bot(db, guild)

    result = await main.web_action(bot, "antiraid.panic", {"guild_id": GUILD, "actor_id": 1})
    assert result["ok"] is True
    assert result["incident_applied"] is False
    assert result["incident_error"] is None
    assert result["incident_skipped"] is True
    assert result["incident_attempted"] == []
    guild.edit.assert_not_awaited()
    active = await lockdown.get_active(db, GUILD)
    assert active is not None
    assert active.incident_actions.applied == []
    assert active.incident_actions.pending == []


async def test_web_action_panic_reports_only_the_failed_key_when_the_other_was_already_paused(db):
    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=6)
    guild = _guild()
    guild.invites_paused_until = datetime.now(UTC) + timedelta(hours=2)
    guild.dms_paused_until = None
    guild.edit = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    bot = _bot(db, guild)

    result = await main.web_action(bot, "antiraid.panic", {"guild_id": GUILD, "actor_id": 1})
    assert result["ok"] is True
    assert result["incident_applied"] is False
    assert result["incident_attempted"] == ["dms"]
    assert "サーバーの管理" in result["incident_error"]
    assert guild.edit.await_args.kwargs.keys() == {"dms_disabled_until"}
    active = await lockdown.get_active(db, GUILD)
    assert active is not None and active.incident_actions.pending == []


async def test_web_action_unpanic_skips_a_pause_extended_by_admin(db):
    await update_settings(db, GUILD, panic_incident_actions_enabled=True, panic_incident_actions_hours=6)
    guild = _guild()
    _record_edits(guild)
    bot = _bot(db, guild)

    started = await main.web_action(bot, "antiraid.panic", {"guild_id": GUILD, "actor_id": 1})
    assert started["incident_applied"] is True
    # 管理者が Discord 側で招待の一時停止だけを延長した。
    guild.invites_paused_until = datetime.fromisoformat(started["incident_until"]) + timedelta(hours=2)
    guild.edit = AsyncMock()

    cleared = await main.web_action(bot, "antiraid.unpanic", {"guild_id": GUILD, "actor_id": 1})
    assert cleared["ok"] is True
    assert cleared["incident_cleared"] is True
    assert cleared["incident_cleared_keys"] == ["dms"]
    assert cleared["incident_skipped"] == ["invites"]
    guild.edit.assert_awaited_once_with(dms_disabled_until=None)
    latest = await lockdown.get_latest(db, GUILD)
    assert latest is not None
    assert latest.incident_actions.pending == []
    assert latest.incident_actions.skipped == ["invites"]
