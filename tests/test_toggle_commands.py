"""`toggle` 統合・`/levels` 整理・`/setup` 拡張（UX 第 3 弾）のテスト。

- `enable` / `disable` を `/xxx toggle [state]` に統合（levels・logging・sticky・starboard・backup auto）
  - state 省略で反転、指定で固定
  - 応答に必ず「変更前 → 変更後」を出す
  - ON にする側の事前条件（logging の送信先・starboard の転載先）を省略しない
  - 旧 `.!xxx enable` / `.!xxx disable` はプレフィックス限定の互換として残す
- `/levels channel`（除外のトグル）と `/levels reward type:list|add|remove`
- `/setup` ダッシュボードからの levels / welcome 設定
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import setup as setup_cog
from cogs.setup import views_welcome
from cogs.ui import parse_toggle_state
from services import levels as levels_service
from services import logging as audit_service
from services import starboard as starboard_service
from services import sticky as sticky_service
from services import welcome as welcome_service

GUILD = 700
CHANNEL = 900


class _Ctx:
    """コマンドのテストに必要な範囲だけの `commands.Context`。"""

    def __init__(self, guild, *, author_id: int = 7) -> None:
        self.guild = guild
        self.author = SimpleNamespace(id=author_id, __str__=lambda _self: "管理者")
        self.interaction = None
        self.sent: list[discord.Embed] = []
        self.replied: list[discord.Embed] = []

    async def send(self, content=None, *, embed=None, **kwargs) -> None:
        self.sent.append(embed)

    async def reply(self, content=None, *, embed=None, **kwargs) -> None:
        self.replied.append(embed)

    async def defer(self, *args, **kwargs) -> None:
        return None


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


async def _audit_details(db, guild_id: int) -> str:
    cursor = await db.conn.execute("SELECT detail FROM audit_log_events WHERE guild_id = ?", (guild_id,))
    rows = await cursor.fetchall()
    await cursor.close()
    return "\n".join(str(row["detail"]) for row in rows)


class _PrivateChannel(discord.TextChannel):
    """`isinstance(channel, discord.TextChannel)` を通す非公開（または公開）チャンネル。"""

    def __init__(self, channel_id: int = CHANNEL, *, public: bool = False) -> None:
        self.id = channel_id
        self._public = public
        self.default_role = SimpleNamespace(permissions=SimpleNamespace(view_channel=public))
        self.guild = SimpleNamespace(id=GUILD, default_role=self.default_role)
        self.sent_messages: list[discord.Embed] = []

    async def send(self, *args, **kwargs) -> None:
        self.sent_messages.append(kwargs.get("embed"))

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def permissions_for(self, member) -> SimpleNamespace:
        if member is self.default_role:
            # `@everyone` が見られるか（非公開チャンネルの判定に使う）。
            return SimpleNamespace(view_channel=self._public)
        return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)


def _guild_with_channel(channel):
    """`guild.default_role` をチャンネル側の判定用オブジェクトと共有したギルド。"""
    guild = _guild(get_channel=lambda channel_id: channel if channel_id == CHANNEL else None)
    guild.default_role = channel.default_role
    return guild


def _guild(**kwargs):
    guild = SimpleNamespace(
        id=GUILD,
        name="テスト",
        member_count=3,
        me=None,
        default_role=SimpleNamespace(permissions=SimpleNamespace(view_channel=True)),
        channels=[],
        roles=[],
        get_channel=lambda channel_id: None,
    )
    for key, value in kwargs.items():
        setattr(guild, key, value)
    return guild


# --------------------------------------------------------------------------- #
# state 引数の解釈
# --------------------------------------------------------------------------- #
def test_parse_toggle_state_accepts_on_off_and_omitted():
    assert parse_toggle_state(None) is None
    for value in ("on", "ON", "true", "1", "オン", "有効"):
        assert parse_toggle_state(value) is True
    for value in ("off", "OFF", "false", "0", "オフ", "無効"):
        assert parse_toggle_state(value) is False
    with pytest.raises(ValueError):
        parse_toggle_state("maybe")


# --------------------------------------------------------------------------- #
# スラッシュ一覧とプレフィックス互換
# --------------------------------------------------------------------------- #
def test_slash_tree_exposes_toggle_instead_of_enable_disable(bot):
    for parent in ("levels", "logging", "sticky", "starboard"):
        group = bot.tree.get_command(parent)
        assert group is not None
        names = {command.name for command in group.commands}
        assert "toggle" in names, parent
        assert "enable" not in names, parent
        assert "disable" not in names, parent
    auto = bot.tree.get_command("backup").get_command("auto")
    assert {"toggle", "status", "interval"} <= {command.name for command in auto.commands}
    assert {"on", "off"}.isdisjoint({command.name for command in auto.commands})


def test_legacy_prefix_commands_stay_available_without_slash(bot):
    for name in (
        "levels enable",
        "levels disable",
        "levels exclude",
        "levels include",
        "levels reward_add",
        "levels reward_remove",
        "logging enable",
        "logging disable",
        "sticky enable",
        "sticky disable",
        "starboard enable",
        "starboard disable",
        "backup auto on",
        "backup auto off",
    ):
        command = bot.get_command(name)
        assert command is not None, name
        assert command.app_command is None, name


def test_help_does_not_offer_prefix_only_commands_as_slash(bot):
    from cogs import help as help_cog

    names = {command.qualified_name for command in help_cog.display_commands(bot)}
    assert "levels enable" not in names
    assert "levels toggle" in names
    usage = help_cog.usage_lines(bot.get_command("levels"))
    assert "/levels toggle" in usage
    assert "/levels enable" not in usage


# --------------------------------------------------------------------------- #
# levels
# --------------------------------------------------------------------------- #
async def test_levels_toggle_flips_and_reports_before_after(bot, db):
    cog = bot.get_cog("Levels")
    ctx = _Ctx(_guild())
    await cog.toggle_command(ctx, None)
    assert (await levels_service.get_config(db, GUILD)).enabled is True
    assert "OFF → ON" in _text(ctx.sent[-1])

    await cog.toggle_command(ctx, None)
    assert (await levels_service.get_config(db, GUILD)).enabled is False
    assert "ON → OFF" in _text(ctx.sent[-1])


async def test_levels_toggle_with_explicit_state_does_not_retoggle(bot, db):
    cog = bot.get_cog("Levels")
    ctx = _Ctx(_guild())
    await cog.toggle_command(ctx, "on")
    await cog.toggle_command(ctx, "on")
    assert (await levels_service.get_config(db, GUILD)).enabled is True
    assert "変更はありません" in _text(ctx.sent[-1])

    await cog.toggle_command(ctx, "maybe")
    assert "切り替えできません" in _text(ctx.sent[-1])
    assert (await levels_service.get_config(db, GUILD)).enabled is True


async def test_levels_toggle_clears_pending_xp_when_turned_off(bot, db):
    cog = bot.get_cog("Levels")
    ctx = _Ctx(_guild())
    await cog.toggle_command(ctx, "on")
    cog.buffer.add(GUILD, 1, 80)
    await cog.toggle_command(ctx, "off")
    assert cog.buffer.pending_xp(GUILD, 1) == 0


async def test_levels_channel_command_toggles_exclusion(bot, db):
    cog = bot.get_cog("Levels")
    channel = SimpleNamespace(id=CHANNEL, mention=f"<#{CHANNEL}>")
    ctx = _Ctx(_guild())

    await cog.channel_command(ctx, channel)
    assert (await levels_service.get_config(db, GUILD)).excluded_channel_ids == [CHANNEL]
    assert "対象 → 除外" in _text(ctx.sent[-1])

    await cog.channel_command(ctx, channel)
    assert (await levels_service.get_config(db, GUILD)).excluded_channel_ids == []
    assert "除外中 → 対象" in _text(ctx.sent[-1])


async def test_levels_reward_command_requires_level_and_role(bot, db):
    cog = bot.get_cog("Levels")
    ctx = _Ctx(_guild())

    await cog.reward_command(ctx, "add")
    assert "`level` と `role`" in _text(ctx.sent[-1])
    await cog.reward_command(ctx, "remove")
    assert "`level` が必要" in _text(ctx.sent[-1])
    await cog.reward_command(ctx, "unknown")
    assert "指定が正しくありません" in _text(ctx.sent[-1])

    # type を省略すると一覧（旧 `/levels reward` と同じ）。
    await cog.reward_command(ctx)
    assert "レベル報酬ロール" in _text(ctx.sent[-1])


async def test_levels_reward_command_adds_and_removes_a_role(bot, db):
    cog = bot.get_cog("Levels")
    role = SimpleNamespace(
        id=9001,
        name="Lv5",
        position=1,
        color=SimpleNamespace(value=0),
        permissions=SimpleNamespace(value=0),
        managed=False,
        is_default=lambda: False,
        mention="<@&9001>",
    )
    guild = _guild(
        roles=[role],
        me=SimpleNamespace(top_role=SimpleNamespace(position=5), guild_permissions=SimpleNamespace(value=0)),
        get_role=lambda role_id: role if role_id == role.id else None,
    )
    ctx = _Ctx(guild)

    await cog.reward_command(ctx, "add", 5, role)
    rewards = await levels_service.rewards(db, GUILD)
    assert [(row.level, row.role_id) for row in rewards] == [(5, 9001)]

    await cog.reward_command(ctx, "remove", 5)
    assert await levels_service.rewards(db, GUILD) == []


async def test_levels_setup_toggle_goes_through_the_cog(bot, db):
    """/setup のダッシュボードから切り替えても、キャッシュ・バッファ・監査記録が同じ経路を通る。"""
    cog = bot.get_cog("Levels")
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=CHANNEL, enabled=True)
    await levels_service.save_config(db, GUILD, enabled=False)
    cog.forget_config(GUILD)
    cog.buffer.add(GUILD, 1, 40)

    before, after = await cog.apply_enabled_change(GUILD, enabled=True, actor_id=42, actor_name="管理者")
    assert (before, after) == (False, True)
    assert (await levels_service.get_config(db, GUILD)).enabled is True
    assert cog._config_cache[GUILD][0].enabled is True

    events = await _audit_details(db, GUILD)
    assert "レベル機能: OFF → ON" in events

    before, after = await cog.apply_enabled_change(GUILD, enabled=False, actor_id=42, actor_name="管理者")
    assert (before, after) == (True, False)
    assert cog.buffer.pending_xp(GUILD, 1) == 0

    # 変化が無ければ何も書き換えない。
    before, after = await cog.apply_enabled_change(GUILD, enabled=False, actor_id=42, actor_name="管理者")
    assert (before, after) == (False, False)


# --------------------------------------------------------------------------- #
# logging
# --------------------------------------------------------------------------- #
async def test_logging_toggle_requires_a_usable_channel(bot, db):
    cog = bot.get_cog("AuditLogging")
    ctx = _Ctx(_guild())

    await cog.toggle_command(ctx, "on")
    assert (await audit_service.get_config(db, GUILD)).enabled is False
    assert "ログ送信先が未設定です" in _text(ctx.sent[-1])

    public = _PrivateChannel(public=True)
    public_ctx = _Ctx(_guild_with_channel(public))
    await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=CHANNEL)
    await cog.toggle_command(public_ctx, "on")
    assert (await audit_service.get_config(db, GUILD)).enabled is False
    assert "公開チャンネル" in _text(public_ctx.sent[-1])


async def test_logging_toggle_turns_on_and_off_with_private_channel(bot, db):
    cog = bot.get_cog("AuditLogging")
    private = _PrivateChannel()
    guild = _guild_with_channel(private)
    await audit_service.save_config(db, GUILD, updated_by=7, log_channel_id=CHANNEL)

    ctx = _Ctx(guild)
    await cog.toggle_command(ctx, None)
    assert (await audit_service.get_config(db, GUILD)).enabled is True
    assert "監査ログ: OFF → ON" in _text(ctx.sent[-1])

    await cog.toggle_command(ctx, None)
    assert (await audit_service.get_config(db, GUILD)).enabled is False
    assert "監査ログ: ON → OFF" in _text(ctx.sent[-1])


# --------------------------------------------------------------------------- #
# starboard
# --------------------------------------------------------------------------- #
async def test_starboard_toggle_still_requires_a_board_channel(bot, db):
    cog = bot.get_cog("Starboard")
    ctx = _Ctx(_guild())

    await cog.toggle_command(ctx, None)
    assert (await starboard_service.get_config(db, GUILD)).enabled is False
    assert "転載先が未設定です" in _text(ctx.sent[-1])


# --------------------------------------------------------------------------- #
# sticky
# --------------------------------------------------------------------------- #
async def test_sticky_toggle_passes_the_target_state(bot, db, monkeypatch):
    cog = bot.get_cog("Sticky")
    calls: list[bool | None] = []
    monkeypatch.setattr(cog, "_apply_enabled", AsyncMock(side_effect=lambda ctx, *, enabled: calls.append(enabled)))

    ctx = _Ctx(_guild())
    await cog.toggle_command(ctx, "on")
    await cog.toggle_command(ctx, "off")
    # state を省略したときは「反転」を伝える（反転先はロックの中で決める）。
    await cog.toggle_command(ctx, None)
    assert calls == [True, False, None]

    await cog.toggle_command(ctx, "maybe")
    assert "切り替えできません" in _text(ctx.sent[-1])


async def test_sticky_enable_reports_before_after(bot, db, monkeypatch):
    cog = bot.get_cog("Sticky")
    monkeypatch.setattr(cog, "_prune_guild_missing_channels", AsyncMock(return_value=[]))
    monkeypatch.setattr(cog, "_schedule_guild_stickies", AsyncMock(return_value=0))
    ctx = _Ctx(_guild())

    await cog._apply_enabled(ctx, enabled=None)
    assert (await sticky_service.get_config(db, GUILD)).enabled is True
    assert "スティッキー機能: OFF → ON" in _text(ctx.sent[-1])


# --------------------------------------------------------------------------- #
# backup auto
# --------------------------------------------------------------------------- #
async def test_backup_auto_toggle_reports_before_after(bot, db):
    from services import backup as backup_service

    cog = bot.get_cog("Backup")
    ctx = _Ctx(_guild())

    await cog.auto_toggle(ctx, "on")
    assert (await backup_service.get_config(db, GUILD)).auto_enabled is True
    assert "定期自動保存: OFF → ON" in _text(ctx.replied[-1])

    await cog.auto_toggle(ctx, None)
    assert (await backup_service.get_config(db, GUILD)).auto_enabled is False
    assert "定期自動保存: ON → OFF" in _text(ctx.replied[-1])


# --------------------------------------------------------------------------- #
# /setup
# --------------------------------------------------------------------------- #
def test_dashboard_shows_levels_and_welcome_state():
    embed = setup_cog.dashboard_embed(
        setup_cog.GuildSettings(guild_id=GUILD),
        levels=levels_service.LevelConfig(guild_id=GUILD, enabled=True),
        welcome=welcome_service.WelcomeSettings(guild_id=GUILD, channel_id=CHANNEL, enabled=False),
    )
    text = _text(embed)
    assert "レベル機能" in text and "ON（メッセージで XP を加算）" in text
    assert "ウェルカム" in text and f"<#{CHANNEL}>" in text


def test_dashboard_and_welcome_views_expose_the_new_buttons():
    dashboard = {child.custom_id for child in setup_cog.DashboardView(bot=None).children if child.custom_id}
    assert {"setup:dashboard:levels", "setup:dashboard:welcome"} <= dashboard

    welcome = {child.custom_id for child in setup_cog.WelcomeSetupView(bot=None).children if child.custom_id}
    assert {"setup:welcome:toggle", "setup:welcome:channel", "setup:welcome:message"} <= welcome
    assert "setup:welcome:back" in welcome


def test_welcome_panel_warns_when_enabled_without_channel():
    embed = setup_cog.welcome_panel_embed(
        welcome_service.WelcomeSettings(guild_id=GUILD, enabled=True, channel_id=None), _guild()
    )
    assert "通知先が未設定です" in _text(embed)


def _interaction(guild):
    """モーダル送信のテスト用 Interaction（defer / message.edit / followup）。"""
    return SimpleNamespace(
        guild=guild,
        user=SimpleNamespace(id=7, __str__=lambda _self: "管理者"),
        client=None,
        message=SimpleNamespace(edit=AsyncMock()),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), edit_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def test_setup_welcome_change_updates_settings_and_audit(bot, db):
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=CHANNEL, enabled=True)
    guild = _guild()
    actor = SimpleNamespace(id=42, __str__=lambda _self: "管理者")

    updated = await welcome_service.update_settings(
        db, GUILD, channel_id=CHANNEL, enabled=True, join_message="{user} さん、ようこそ！"
    )
    await setup_cog._record_setup_change(bot, guild, actor=actor, changes=["ウェルカム: OFF → ON"])

    assert updated.enabled is True
    assert updated.join_message == "{user} さん、ようこそ！"
    events = await _audit_details(db, GUILD)
    assert "ウェルカム: OFF → ON" in events

    with pytest.raises(ValueError):
        await welcome_service.update_settings(db, GUILD, join_message="   ")


async def test_setup_welcome_modal_rejects_blank_messages(bot, db):
    guild = _guild()
    modal = setup_cog.WelcomeMessagesModal(bot, welcome_service.WelcomeSettings(guild_id=GUILD))
    modal.join_message._value = " "
    modal.leave_message._value = "またね"
    interaction = _interaction(guild)
    # `ensure_setup_operator` を権限ありとして通す（モーダル側の検証だけを見る）。
    original = views_welcome.ensure_setup_operator
    views_welcome.ensure_setup_operator = AsyncMock(return_value=True)
    try:
        await modal.on_submit(interaction)
    finally:
        views_welcome.ensure_setup_operator = original
    assert interaction.followup.send.await_count == 1
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "保存できません" in (embed.title or "")


async def test_setup_welcome_modal_saves_only_changed_fields(bot, db):
    """入室だけ変えたときに、開いている間の退室の変更（別の管理者）を戻さない。"""
    await welcome_service.update_settings(db, GUILD, join_message="入室（元）", leave_message="退室（元）")
    modal = setup_cog.WelcomeMessagesModal(bot, await welcome_service.get_settings(db, GUILD))
    # 開いている間に別の管理者が退室メッセージを変えた。
    await welcome_service.update_settings(db, GUILD, leave_message="退室（新しい）")
    modal.join_message._value = "入室（新しい）"
    modal.leave_message._value = "退室（元）"

    interaction = _interaction(_guild())
    original = views_welcome.ensure_setup_operator
    views_welcome.ensure_setup_operator = AsyncMock(return_value=True)
    try:
        await modal.on_submit(interaction)
    finally:
        views_welcome.ensure_setup_operator = original

    saved = await welcome_service.get_settings(db, GUILD)
    assert saved.join_message == "入室（新しい）"
    assert saved.leave_message == "退室（新しい）"
    assert interaction.followup.send.await_count == 1


async def test_setup_welcome_modal_skips_audit_and_write_when_unchanged(bot, db):
    await audit_service.save_config(db, GUILD, updated_by=1, log_channel_id=CHANNEL, enabled=True)
    settings = await welcome_service.get_settings(db, GUILD)
    modal = setup_cog.WelcomeMessagesModal(bot, settings)
    interaction = _interaction(_guild())
    original = views_welcome.ensure_setup_operator
    views_welcome.ensure_setup_operator = AsyncMock(return_value=True)
    try:
        await modal.on_submit(interaction)
    finally:
        views_welcome.ensure_setup_operator = original

    assert "変更はありません" in (interaction.followup.send.await_args.kwargs["embed"].title or "")
    assert await _audit_details(db, GUILD) == ""


def test_welcome_modal_does_not_share_a_custom_id():
    """同じ custom_id だと、同時に開いた別の編集へ送信内容が配送される。"""
    settings = welcome_service.WelcomeSettings(guild_id=GUILD)
    first = setup_cog.WelcomeMessagesModal(bot=None, settings=settings)  # type: ignore[arg-type]
    second = setup_cog.WelcomeMessagesModal(bot=None, settings=settings)  # type: ignore[arg-type]
    assert first.custom_id != second.custom_id
    assert first.timeout is not None


# --------------------------------------------------------------------------- #
# Qodo 2 回目の指摘（互換コマンドの直列化・確定した差分・ロール再開の権限）
# --------------------------------------------------------------------------- #
class _RecordingLock:
    def __init__(self, log: list[bool]) -> None:
        self.lock = asyncio.Lock()
        self.log = log

    async def __aenter__(self):
        self.log.append(True)
        await self.lock.acquire()
        return self

    async def __aexit__(self, *exc):
        self.log.append(False)
        self.lock.release()


async def test_backup_legacy_auto_commands_share_the_toggle_lock(bot, db, monkeypatch):
    """`.!backup auto on/off` も toggle と同じギルド単位のロックで直列化する。"""
    from services import backup as backup_service

    cog = bot.get_cog("Backup")
    inside: list[bool] = []
    locks: dict[int, _RecordingLock] = {}
    monkeypatch.setattr(cog, "_auto_lock", lambda guild_id: locks.setdefault(guild_id, _RecordingLock(inside)))

    ctx = _Ctx(_guild())
    await cog.auto_on(ctx)
    assert inside == [True, False]
    assert (await backup_service.get_config(db, GUILD)).auto_enabled is True
    await cog.auto_off(ctx)
    assert inside == [True, False, True, False]
    assert (await backup_service.get_config(db, GUILD)).auto_enabled is False
    # ロックはサーバーごと（別のサーバーの遅い応答でも待たない）。
    other = cog._auto_lock(GUILD + 1)
    assert other is not locks[GUILD]


async def test_backup_auto_reply_happens_outside_the_lock(bot, db, monkeypatch):
    """設定の返信（Discord 送信）はロックの外で行う（1 サーバーで他を止めない）。"""
    cog = bot.get_cog("Backup")
    events: list[str] = []
    monkeypatch.setattr(cog, "_auto_lock", lambda guild_id: _RecordingLock(events))

    ctx = _Ctx(_guild())

    async def reply(content=None, *, embed=None, **kwargs):
        events.append("reply")

    ctx.reply = reply  # type: ignore[method-assign]
    await cog.auto_toggle(ctx, "on")
    assert events[0:2] == [True, False]  # ロックの取得→解放が先
    assert events[2] == "reply"


async def test_welcome_toggle_reports_the_committed_transition(db):
    """commit 後の読み直しではなく、トランザクション内で決めた変更前後を返す。"""
    updated, before = await welcome_service.toggle_enabled(db, GUILD)
    assert (before, updated.enabled) == (False, True)

    # commit の直後に別の操作が ON に戻しても、返した値は自分の変更を表す。
    await welcome_service.update_settings(db, GUILD, enabled=True)
    updated, before = await welcome_service.toggle_enabled(db, GUILD)
    assert (before, updated.enabled) == (True, False)


async def test_welcome_update_settings_reports_committed_changes(db):
    await welcome_service.update_settings(db, GUILD, join_message="入室（元）", leave_message="退室（元）")
    changes: dict[str, tuple[object, object]] = {}
    await welcome_service.update_settings(db, GUILD, changes=changes, join_message="入室（新しい）")
    assert changes == {"join_message": ("入室（元）", "入室（新しい）")}

    # 正規化して同じ文面になる（前後の空白だけ）変更は差分に数えない。
    unchanged: dict[str, tuple[object, object]] = {}
    await welcome_service.update_settings(db, GUILD, changes=unchanged, join_message="  入室（新しい）  ")
    assert unchanged == {}


def test_welcome_resume_requires_permission_and_role_hierarchy():
    """自動付与ロールの再開は「ロールの管理」と、対象ロールより上の階層が必要。"""
    from cogs import ui as ui_module

    role = SimpleNamespace(id=9001, name="Lv5", position=3, mention="<@&9001>")
    guild = _guild(get_role=lambda role_id: role if role_id == role.id else None)
    actor = SimpleNamespace(id=7)

    original_permission = ui_module.member_has_permission
    original_assign = ui_module.role_assign_problem
    try:
        ui_module.member_has_permission = lambda member, permission: False
        problem = ui_module.welcome_resume_problem(guild, [9001], actor)
        assert problem is not None and "ロールの管理" in problem

        ui_module.member_has_permission = lambda member, permission: True
        ui_module.role_assign_problem = lambda guild, role, *, actor, allow_dangerous=False: (
            "非公開 #secret を見られます"
        )
        problem = ui_module.welcome_resume_problem(guild, [9001], actor)
        # 理由の詳細（非公開チャンネル名を含みうる）は出さず、種類だけを伝える。
        assert problem is not None and "#secret" not in problem and "付与できない設定" in problem

        ui_module.role_assign_problem = lambda guild, role, *, actor, allow_dangerous=False: None
        assert ui_module.welcome_resume_problem(guild, [9001], actor) is None
        # 削除済みのロールは付与時にスキップされるため、再開を妨げない。
        assert ui_module.welcome_resume_problem(guild, [1234], actor) is None
    finally:
        ui_module.member_has_permission = original_permission
        ui_module.role_assign_problem = original_assign


async def test_welcome_setup_button_itself_blocks_resume_without_manage_roles(bot, db):
    """実際の ON/OFF ボタン（ハンドラ）がロール再開を止める（ヘルパーだけではない）。"""
    await welcome_service.update_settings(db, GUILD, auto_role_ids=[9001], enabled=False)
    interaction = _interaction(_guild())
    view = setup_cog.WelcomeSetupView(bot)
    original = views_welcome.ensure_setup_operator
    views_welcome.ensure_setup_operator = AsyncMock(return_value=True)
    try:
        await view.toggle.callback(interaction)
    finally:
        views_welcome.ensure_setup_operator = original
    assert interaction.response.send_message.await_count == 1
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "ロールの管理" in (embed.description or "")
    assert (await welcome_service.get_settings(db, GUILD)).enabled is False
    assert interaction.response.defer.await_count == 0


async def test_welcome_toggle_service_refuses_role_resume_at_commit(db):
    """ON に戻す瞬間の状態でロール再開の可否を判定する（読んでから反転するまでの変化で抜けない）。"""
    await welcome_service.update_settings(db, GUILD, auto_role_ids=[9001], enabled=False)
    with pytest.raises(ValueError):
        await welcome_service.toggle_enabled(db, GUILD, allow_role_resume=False)
    # OFF のまま変わらない（ロール付与も再開しない）。
    assert (await welcome_service.get_settings(db, GUILD)).enabled is False

    updated, before = await welcome_service.toggle_enabled(db, GUILD, allow_role_resume=True)
    assert (before, updated.enabled) == (False, True)


async def test_welcome_toggle_rejects_roles_added_after_approval(db):
    """確認した後にロールが増えていたら、権限のある人でも再開しない（確認範囲を超えない）。"""
    await welcome_service.update_settings(db, GUILD, auto_role_ids=[9001], enabled=False)
    with pytest.raises(ValueError):
        await welcome_service.toggle_enabled(db, GUILD, approved_auto_role_ids=[])
    assert (await welcome_service.get_settings(db, GUILD)).enabled is False
    # 確認したロールだけなら再開できる。
    updated, before = await welcome_service.toggle_enabled(db, GUILD, approved_auto_role_ids=[9001])
    assert (before, updated.enabled) == (False, True)


async def test_backup_auto_reports_save_errors_without_crashing(bot, db, monkeypatch):
    from services import backup as backup_service

    cog = bot.get_cog("Backup")
    ctx = _Ctx(_guild())

    async def boom(*args, **kwargs):
        raise ValueError("保存できません")

    monkeypatch.setattr(backup_service, "save_config", boom)
    await cog.auto_toggle(ctx, "on")
    assert "設定を変更できません" in (ctx.replied[-1].title or "")

    await cog.auto_off(ctx)
    assert "設定を変更できません" in (ctx.replied[-1].title or "")


async def test_welcome_button_refusal_uses_the_initial_response(bot, db, monkeypatch):
    """サービスが再開を拒否したら followup ではなく最初の応答で理由を返す。"""
    from cogs import welcome as welcome_cog

    await welcome_service.update_settings(db, GUILD, auto_role_ids=[9001], enabled=False)
    interaction = _interaction(_guild())
    interaction.client = bot

    async def refuse(*args, **kwargs):
        raise ValueError("再開できません")

    monkeypatch.setattr(welcome_service, "toggle_enabled", refuse)
    # 事前チェックは通し、サービス側（トランザクション内）の拒否だけを見る。
    monkeypatch.setattr(welcome_cog, "welcome_resume_problem", lambda *args, **kwargs: None)
    original_action = welcome_cog.ensure_action
    welcome_cog.ensure_action = AsyncMock(return_value=True)
    try:
        await welcome_cog.WelcomeView().toggle_enabled(interaction)
    finally:
        welcome_cog.ensure_action = original_action
    assert interaction.response.send_message.await_count == 1
    assert interaction.followup.send.await_count == 0
    assert "再開できません" in (interaction.response.send_message.await_args.kwargs["embed"].description or "")
